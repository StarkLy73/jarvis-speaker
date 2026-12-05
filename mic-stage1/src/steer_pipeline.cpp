// Конвейер: захват 4 каналов, воспроизведение и эхоподавление на одной шкале времени.
//
// Опора — это ровно те отсчёты, которые ушли в snd_pcm_writei. На каждый блок
// пишется CLOCK_MONOTONIC и snd_pcm_delay: индекс у ЦАП равен
// (сколько записано) − (сколько ещё стоит в буфере ALSA). Так буфер
// наушников не зашит константой 988 мс и не уезжает при XRUN.
// Остаток, которого драйвер не видит (ЦАП, воздух, уход часов), один на все
// четыре канала и ищется корреляцией. Пока пик не найден, микрофоны идут
// наружу как есть: фильтр не вычитает наугад.
//
// Фильтр — отдельный субполосный вес на каждый микрофон. Общая опора
// сдвигается одним числом на все каналы, чтобы не стереть разницу прихода.
// Перед вычитанием микрофон делится на PGA и цифровую громкость канала.

#include "room_beams.hpp"
#include "speech_sector.hpp"
#include "spsc_ring.hpp"
#include "steer.hpp"
#include "subband_aec.hpp"
#include "wake_front.hpp"

#include <alsa/asoundlib.h>

#include <cerrno>
#include <cstddef>
#include <fcntl.h>
#include <pthread.h>
#include <unistd.h>

#include <algorithm>
#include <atomic>
#include <cmath>
#include <complex>
#include <csignal>
#include <cstdio>
#include <ctime>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace {

constexpr unsigned kRate = 48000;
constexpr unsigned kChannels = 4;
constexpr int kPeriod = 480;
constexpr int kHop = 512;
constexpr std::size_t kMask = (1U << 18) - 1U; // 5.46 с опоры

std::atomic<bool> g_running{true};
std::atomic<int> g_speech_led{-1};

void speechLedThread() {
    int shown = -2;
    while (g_running.load(std::memory_order_relaxed) || shown != g_speech_led.load()) {
        const int want = g_speech_led.load(std::memory_order_relaxed);
        if (want != shown) {
            const std::string arg = want < 0 ? "off" : std::to_string(want);
            const std::string cmd =
                "/usr/bin/python3 /home/jarvis/mic-stage1/tools/led_azimuth.py " + arg + " >/dev/null 2>&1";
            std::system(cmd.c_str());
            shown = want;
        }
        if (!g_running.load(std::memory_order_relaxed) && shown == want) break;
        std::this_thread::sleep_for(std::chrono::milliseconds(40));
    }
}

void pinCore(int core) {
    cpu_set_t set;
    CPU_ZERO(&set);
    CPU_SET(core, &set);
    pthread_setaffinity_np(pthread_self(), sizeof(set), &set);
}

int64_t monotonicNs() {
    timespec ts{};
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return static_cast<int64_t>(ts.tv_sec) * 1000000000LL + ts.tv_nsec;
}

double correlation(const float* a, const float* b, int n) {
    double mean_a = 0.0;
    double mean_b = 0.0;
    for (int i = 0; i < n; ++i) {
        mean_a += a[i];
        mean_b += b[i];
    }
    mean_a /= static_cast<double>(n);
    mean_b /= static_cast<double>(n);
    double num = 0.0;
    double da = 0.0;
    double db = 0.0;
    for (int i = 0; i < n; ++i) {
        const double xa = a[i] - mean_a;
        const double xb = b[i] - mean_b;
        num += xa * xb;
        da += xa * xa;
        db += xb * xb;
    }
    return num / std::sqrt(da * db + 1e-20);
}

struct ClockSnap {
    int64_t time_ns{0};
    int64_t dac_frame{0};
    int64_t written{0};
};

// Кольцо опоры. Пишет только поток воспроизведения.
struct Reference {
    float ring[kMask + 1U]{};
    std::atomic<int64_t> written{0};
    std::atomic<int64_t> acoustic{0};
    std::atomic<int> locked{0};
    std::atomic<uint64_t> xruns{0};
    std::mutex snap_mu;
    ClockSnap snap{};

    void push(const float* samples, int count, int64_t dac_frame, int64_t time_ns) {
        const int64_t base = written.load(std::memory_order_relaxed);
        for (int i = 0; i < count; ++i) {
            ring[static_cast<std::size_t>(base + i) & kMask] = samples[i];
        }
        written.store(base + count, std::memory_order_release);
        std::lock_guard<std::mutex> lock(snap_mu);
        snap.time_ns = time_ns;
        snap.dac_frame = dac_frame;
        snap.written = base + count;
    }

    ClockSnap readSnap() {
        std::lock_guard<std::mutex> lock(snap_mu);
        return snap;
    }

    int64_t dacAt(int64_t time_ns) {
        const ClockSnap s = readSnap();
        if (s.time_ns == 0) return -1;
        const double seconds = static_cast<double>(time_ns - s.time_ns) / 1e9;
        return s.dac_frame + static_cast<int64_t>(std::llround(seconds * static_cast<double>(kRate)));
    }

    bool gather(int64_t src, float* dst, int count) const {
        const int64_t have = written.load(std::memory_order_acquire);
        if (src < 0 || count <= 0) return false;
        if (src + count > have) return false;
        if (have - src > static_cast<int64_t>(kMask)) return false;
        for (int i = 0; i < count; ++i) {
            dst[i] = ring[static_cast<std::size_t>(src + i) & kMask];
        }
        return true;
    }
};

// PGA и цифровая громкость каждого канала. Значение в сотых долях децибела.
struct CaptureGain {
    snd_mixer_t* mixer{nullptr};
    snd_mixer_elem_t* pga[kChannels]{};
    snd_mixer_elem_t* digital[kChannels]{};
    float linear[kChannels]{1, 1, 1, 1};
    int pga_db[kChannels]{};

    bool open(const char* card) {
        if (snd_mixer_open(&mixer, 0) < 0) return false;
        if (snd_mixer_attach(mixer, card) < 0) return false;
        if (snd_mixer_selem_register(mixer, nullptr, nullptr) < 0) return false;
        if (snd_mixer_load(mixer) < 0) return false;
        for (snd_mixer_elem_t* el = snd_mixer_first_elem(mixer); el != nullptr; el = snd_mixer_elem_next(el)) {
            const char* name = snd_mixer_selem_get_name(el);
            if (name == nullptr) continue;
            for (int i = 0; i < static_cast<int>(kChannels); ++i) {
                const std::string pga_name = "ADC" + std::to_string(i + 1) + " PGA gain";
                const std::string dig_name = "CH" + std::to_string(i + 1) + " digital volume";
                if (pga_name == name) pga[i] = el;
                if (dig_name == name) digital[i] = el;
            }
        }
        read();
        return pga[0] != nullptr;
    }

    static double dbOf(snd_mixer_elem_t* el) {
        if (el == nullptr) return 0.0;
        long db = 0;
        if (snd_mixer_selem_get_playback_dB(el, SND_MIXER_SCHN_MONO, &db) == 0) {
            return static_cast<double>(db) / 100.0;
        }
        if (snd_mixer_selem_get_capture_dB(el, SND_MIXER_SCHN_MONO, &db) == 0) {
            return static_cast<double>(db) / 100.0;
        }
        long value = 0;
        if (snd_mixer_selem_get_playback_volume(el, SND_MIXER_SCHN_MONO, &value) == 0) {
            return static_cast<double>(value);
        }
        if (snd_mixer_selem_get_capture_volume(el, SND_MIXER_SCHN_MONO, &value) == 0) {
            return static_cast<double>(value);
        }
        return 0.0;
    }

    void read() {
        if (mixer == nullptr) return;
        snd_mixer_handle_events(mixer);
        for (int i = 0; i < static_cast<int>(kChannels); ++i) {
            const double db = dbOf(pga[i]) + dbOf(digital[i]);
            pga_db[i] = static_cast<int>(std::lround(dbOf(pga[i])));
            linear[i] = static_cast<float>(std::pow(10.0, db / 20.0));
        }
    }
};

struct CapBlock {
    int64_t index{0};
    int64_t time_ns{0};
    int32_t samples[kPeriod * kChannels]{};
};

bool writeWavHeader(std::ofstream& out, uint32_t channels, uint32_t data_bytes) {
    const uint16_t bits = 32;
    const uint32_t rate = kRate;
    const uint32_t byte_rate = rate * channels * 4U;
    const uint16_t align = static_cast<uint16_t>(channels * 4U);
    const uint32_t riff = 36U + data_bytes;
    const uint32_t fmt = 16;
    const uint16_t pcm = 1;
    out.seekp(0);
    out.write("RIFF", 4);
    out.write(reinterpret_cast<const char*>(&riff), 4);
    out.write("WAVE", 4);
    out.write("fmt ", 4);
    out.write(reinterpret_cast<const char*>(&fmt), 4);
    out.write(reinterpret_cast<const char*>(&pcm), 2);
    out.write(reinterpret_cast<const char*>(&channels), 2);
    out.write(reinterpret_cast<const char*>(&rate), 4);
    out.write(reinterpret_cast<const char*>(&byte_rate), 4);
    out.write(reinterpret_cast<const char*>(&align), 2);
    out.write(reinterpret_cast<const char*>(&bits), 2);
    out.write("data", 4);
    out.write(reinterpret_cast<const char*>(&data_bytes), 4);
    return static_cast<bool>(out);
}

int32_t clampS32(float value) {
    const double scaled = static_cast<double>(value) * 2147483648.0;
    if (scaled >= 2147483647.0) return 2147483647;
    if (scaled <= -2147483648.0) return static_cast<int32_t>(-2147483647 - 1);
    return static_cast<int32_t>(std::llround(scaled));
}

bool configureCapture(snd_pcm_t* pcm) {
    snd_pcm_hw_params_t* hw = nullptr;
    snd_pcm_hw_params_alloca(&hw);
    if (snd_pcm_hw_params_any(pcm, hw) < 0) return false;
    if (snd_pcm_hw_params_set_access(pcm, hw, SND_PCM_ACCESS_RW_INTERLEAVED) < 0) return false;
    if (snd_pcm_hw_params_set_format(pcm, hw, SND_PCM_FORMAT_S32_LE) < 0) return false;
    if (snd_pcm_hw_params_set_channels(pcm, hw, kChannels) < 0) return false;
    unsigned rate = kRate;
    int dir = 0;
    if (snd_pcm_hw_params_set_rate_near(pcm, hw, &rate, &dir) < 0 || rate != kRate) return false;
    snd_pcm_uframes_t period = static_cast<snd_pcm_uframes_t>(kPeriod);
    dir = 0;
    if (snd_pcm_hw_params_set_period_size_near(pcm, hw, &period, &dir) < 0) return false;
    snd_pcm_uframes_t buffer = period * 4U;
    if (snd_pcm_hw_params_set_buffer_size_near(pcm, hw, &buffer) < 0) return false;
    if (snd_pcm_hw_params(pcm, hw) < 0) return false;
    std::cout << "capture period " << period << " buffer " << buffer << '\n';
    return snd_pcm_prepare(pcm) >= 0;
}

bool configurePlayback(snd_pcm_t* pcm) {
    snd_pcm_hw_params_t* hw = nullptr;
    snd_pcm_hw_params_alloca(&hw);
    if (snd_pcm_hw_params_any(pcm, hw) < 0) return false;
    if (snd_pcm_hw_params_set_access(pcm, hw, SND_PCM_ACCESS_RW_INTERLEAVED) < 0) return false;
    if (snd_pcm_hw_params_set_format(pcm, hw, SND_PCM_FORMAT_S16_LE) < 0) return false;
    if (snd_pcm_hw_params_set_channels(pcm, hw, 1) < 0) return false;
    unsigned rate = kRate;
    int dir = 0;
    if (snd_pcm_hw_params_set_rate_near(pcm, hw, &rate, &dir) < 0 || rate != kRate) return false;
    snd_pcm_uframes_t period = static_cast<snd_pcm_uframes_t>(kPeriod);
    dir = 0;
    if (snd_pcm_hw_params_set_period_size_near(pcm, hw, &period, &dir) < 0) return false;
    snd_pcm_uframes_t buffer = period * 8U;
    if (snd_pcm_hw_params_set_buffer_size_near(pcm, hw, &buffer) < 0) return false;
    if (snd_pcm_hw_params(pcm, hw) < 0) return false;
    snd_pcm_sw_params_t* sw = nullptr;
    snd_pcm_sw_params_alloca(&sw);
    if (snd_pcm_sw_params_current(pcm, sw) < 0) return false;
    if (snd_pcm_sw_params_set_start_threshold(pcm, sw, period) < 0) return false;
    if (snd_pcm_sw_params_set_avail_min(pcm, sw, period) < 0) return false;
    if (snd_pcm_sw_params(pcm, sw) < 0) return false;
    std::cout << "playback period " << period << " buffer " << buffer << '\n';
    return snd_pcm_prepare(pcm) >= 0;
}

Reference g_ref;
std::atomic<uint64_t> g_cap_xruns{0};
std::atomic<uint64_t> g_drops{0};

void playbackThread(snd_pcm_t* pcm, const std::string& path) {
    pinCore(0);
    std::ifstream in(path, std::ios::binary);
    if (!in) {
        std::cerr << "Не открыть опору " << path << '\n';
        g_running.store(false);
        return;
    }
    int16_t pcm16[kPeriod];
    float frame[kPeriod];
    while (g_running.load(std::memory_order_relaxed)) {
        in.read(reinterpret_cast<char*>(pcm16), sizeof(pcm16));
        if (in.gcount() != static_cast<std::streamsize>(sizeof(pcm16))) {
            in.clear();
            in.seekg(0);
            continue;
        }
        for (int i = 0; i < kPeriod; ++i) {
            frame[i] = static_cast<float>(pcm16[i]) / 32768.0f;
        }
        int filled = 0;
        while (filled < kPeriod && g_running.load(std::memory_order_relaxed)) {
            const int rc = static_cast<int>(snd_pcm_writei(pcm, pcm16 + filled,
                                                           static_cast<snd_pcm_uframes_t>(kPeriod - filled)));
            if (rc == -EAGAIN || rc == 0) {
                snd_pcm_wait(pcm, 50);
                continue;
            }
            if (rc < 0) {
                g_ref.xruns.fetch_add(1, std::memory_order_relaxed);
                g_ref.locked.store(0, std::memory_order_relaxed);
                if (snd_pcm_recover(pcm, rc, 1) < 0) {
                    g_running.store(false);
                    return;
                }
                filled = 0;
                continue;
            }
            filled += rc;
        }
        if (filled != kPeriod) break;
        snd_pcm_sframes_t delay = 0;
        if (snd_pcm_delay(pcm, &delay) < 0 || delay < 0) {
            g_ref.xruns.fetch_add(1, std::memory_order_relaxed);
            g_ref.locked.store(0, std::memory_order_relaxed);
            delay = 0;
        }
        const int64_t now = monotonicNs();
        const int64_t written_after = g_ref.written.load(std::memory_order_relaxed) + kPeriod;
        const int64_t dac = written_after - static_cast<int64_t>(delay);
        g_ref.push(frame, kPeriod, dac, now);
    }
}

void captureThread(snd_pcm_t* pcm, SpscRing<CapBlock, 32>& queue) {
    pinCore(0);
    int64_t index = 0;
    int32_t raw[kPeriod * kChannels];
    while (g_running.load(std::memory_order_relaxed)) {
        int got = 0;
        while (got < kPeriod && g_running.load(std::memory_order_relaxed)) {
            const int rc = static_cast<int>(snd_pcm_readi(
                pcm, raw + got * kChannels, static_cast<snd_pcm_uframes_t>(kPeriod - got)));
            if (rc == -EAGAIN) {
                snd_pcm_wait(pcm, 50);
                continue;
            }
            if (rc < 0) {
                g_cap_xruns.fetch_add(1, std::memory_order_relaxed);
                if (snd_pcm_recover(pcm, rc, 1) < 0) {
                    g_running.store(false);
                    return;
                }
                continue;
            }
            got += rc;
        }
        if (got != kPeriod) break;
        const int64_t end = monotonicNs();
        CapBlock block;
        block.index = index;
        block.time_ns = end - static_cast<int64_t>(1000000000LL * kPeriod / kRate);
        std::memcpy(block.samples, raw, sizeof(raw));
        if (!queue.push(block)) g_drops.fetch_add(1, std::memory_order_relaxed);
        index += kPeriod;
    }
}

struct Hist {
    std::vector<float> sum;
    int64_t index0{0};
    int64_t time0{0};
    bool armed{false};

    void append(const CapBlock& block) {
        if (!armed) {
            index0 = block.index;
            time0 = block.time_ns;
            armed = true;
        }
        for (int i = 0; i < kPeriod; ++i) {
            double mixed = 0.0;
            for (int ch = 0; ch < static_cast<int>(kChannels); ++ch) {
                mixed += static_cast<double>(block.samples[i * kChannels + ch]) / 2147483648.0;
            }
            sum.push_back(static_cast<float>(mixed / static_cast<double>(kChannels)));
        }
        const int keep = kRate;
        if (static_cast<int>(sum.size()) > keep) {
            const int drop = static_cast<int>(sum.size()) - keep;
            sum.erase(sum.begin(), sum.begin() + drop);
            index0 += drop;
            time0 += static_cast<int64_t>(drop) * 1000000000LL / kRate;
        }
    }
};

bool loadAligned(Reference& ref, int64_t dac0, int64_t lag, float* dst, int count) {
    return ref.gather(dac0 - lag, dst, count);
}

// Пик корреляции опоры и суммы микрофонов. lag — насколько опора раньше микрофона
// сверх того, что уже сказал snd_pcm_delay.
bool searchLag(Reference& ref, const Hist& hist, int64_t from, int64_t to, int step,
               int window, int64_t& lag_out, double& corr_out) {
    if (static_cast<int>(hist.sum.size()) < window) return false;
    const int start = static_cast<int>(hist.sum.size()) - window;
    const int64_t cap_time = hist.time0 + static_cast<int64_t>(start) * 1000000000LL / kRate;
    const int64_t dac0 = ref.dacAt(cap_time);
    if (dac0 < 0) return false;
    const float* mic = hist.sum.data() + start;
    std::vector<float> probe(static_cast<std::size_t>(window));
    if (!loadAligned(ref, dac0, from, probe.data(), window)) return false;
    double ref_energy = 0.0;
    int ref_n = 0;
    for (int i = 0; i < window; i += 16) {
        ref_energy += static_cast<double>(probe[static_cast<std::size_t>(i)]) * probe[static_cast<std::size_t>(i)];
        ++ref_n;
    }
    if (ref_n > 0 && ref_energy < 1.0e-6 * static_cast<double>(ref_n)) return false;
    double best = 0.0;
    int64_t best_lag = from;
    bool any = false;
    for (int64_t lag = from; lag <= to; lag += step) {
        if (!loadAligned(ref, dac0, lag, probe.data(), window)) continue;
        const double coef = correlation(mic, probe.data(), window);
        if (!any || std::fabs(coef) > std::fabs(best)) {
            best = coef;
            best_lag = lag;
            any = true;
        }
    }
    if (!any) return false;
    const int64_t fine_from = std::max(from, best_lag - step);
    const int64_t fine_to = std::min(to, best_lag + step);
    for (int64_t lag = fine_from; lag <= fine_to; ++lag) {
        if (!loadAligned(ref, dac0, lag, probe.data(), window)) continue;
        const double coef = correlation(mic, probe.data(), window);
        if (std::fabs(coef) > std::fabs(best)) {
            best = coef;
            best_lag = lag;
        }
    }
    lag_out = best_lag;
    corr_out = best;
    return true;
}

void processThread(SpscRing<CapBlock, 32>& queue, const std::string& out_dir, const std::string& capture_dev) {
    pinCore(2);
    std::thread leds(speechLedThread);
    int wake_drops = 0;
    int wake_fd[2] = {-1, -1};
    std::vector<std::int16_t> hold[2];
    auto wakeOpen = [&](int index) {
        if (wake_fd[index] >= 0) return;
        const char* path = index == 0 ? "/tmp/wake-a.fifo" : "/tmp/wake-b.fifo";
        wake_fd[index] = open(path, O_WRONLY | O_NONBLOCK);
        if (wake_fd[index] >= 0) fcntl(wake_fd[index], F_SETPIPE_SZ, 1 << 20);
    };
    auto drain = [&](int index) {
        if (wake_fd[index] < 0) wakeOpen(index);
        if (wake_fd[index] < 0 || hold[index].empty()) return;
        const char* bytes = reinterpret_cast<const char*>(hold[index].data());
        std::size_t left = hold[index].size() * sizeof(std::int16_t);
        std::size_t sent = 0;
        while (left > 0) {
            const ssize_t wrote = write(wake_fd[index], bytes + sent, left);
            if (wrote < 0) {
                if (errno == EAGAIN || errno == EWOULDBLOCK) ++wake_drops;
                else {
                    close(wake_fd[index]);
                    wake_fd[index] = -1;
                }
                break;
            }
            sent += static_cast<std::size_t>(wrote);
            left -= static_cast<std::size_t>(wrote);
        }
        if (sent > 0) {
            hold[index].erase(hold[index].begin(),
                              hold[index].begin() + static_cast<std::ptrdiff_t>(sent / sizeof(std::int16_t)));
        }
        const std::size_t keep = 16000u * 4u;
        if (hold[index].size() > keep) {
            std::size_t drop = hold[index].size() - keep;
            drop -= drop % 4u;
            hold[index].erase(hold[index].begin(), hold[index].begin() + static_cast<std::ptrdiff_t>(drop));
            ++wake_drops;
        }
    };
    std::ofstream mic_wav(out_dir + "/mic.wav", std::ios::binary | std::ios::trunc);
    std::ofstream out_wav(out_dir + "/residual.wav", std::ios::binary | std::ios::trunc);
    std::ofstream beam_wav(out_dir + "/beam.wav", std::ios::binary | std::ios::trunc);
    std::ofstream ref_out(out_dir + "/aligned_ref.s16", std::ios::binary | std::ios::trunc);
    std::ofstream sync(out_dir + "/sync.csv", std::ios::out | std::ios::trunc);
    std::ofstream doa(out_dir + "/doa.csv", std::ios::out | std::ios::trunc);
    if (!mic_wav || !out_wav || !beam_wav || !ref_out || !sync || !doa) {
        std::cerr << "Не открыть каталог результата\n";
        g_running.store(false);
        return;
    }
    writeWavHeader(mic_wav, kChannels, 0);
    writeWavHeader(out_wav, kChannels, 0);
    writeWavHeader(beam_wav, 1, 0);
    sync << "t_s,locked,acoustic,alsa_delay,corr,erle0,erle1,erle2,erle3,play_xrun,cap_xrun,drops,voiced,azimuth,conf\n";
    doa << "t_s,voiced,directional,azimuth_deg,raw_deg,confidence,max_lag,fit_rms,moved,echo_deg\n";
    doa << std::fixed << std::setprecision(3);
    sync << std::fixed << std::setprecision(3);

    jarvis::SubbandAec bank;
    jarvis::SpeechSector sector;
    jarvis::WakeFront wake[jarvis::SpeechSector::kBeams];
    int64_t locked_samples = 0;
    bool music = false;
    int music_on = 0;
    int music_off = 0;
    jarvis::RoomBeams room;
    auto publishMode = [&]() {
        std::ofstream out("/tmp/wake-mode.tmp", std::ios::trunc);
        if (music) out << "music\n180 200 220 240 260 280 300 320\n";
        else out << "room\n0 45 90 135 180 225 270 315\n";
        out.close();
        std::rename("/tmp/wake-mode.tmp", "/tmp/wake-mode");
        std::cout << "mode " << (music ? "music" : "room") << '\n';
    };
    publishMode();
    jarvis::VoiceSteer steer;
    CaptureGain capture_gain;
    std::string mixer_card = capture_dev;
    const auto mixer_comma = mixer_card.find(',');
    if (mixer_comma != std::string::npos) mixer_card.resize(mixer_comma);
    capture_gain.open(mixer_card.c_str());
    std::cout << "pga_db";
    for (unsigned ch = 0; ch < kChannels; ++ch) std::cout << ' ' << capture_gain.pga_db[ch];
    std::cout << " linear";
    for (unsigned ch = 0; ch < kChannels; ++ch) std::cout << ' ' << capture_gain.linear[ch];
    std::cout << '\n';
    Hist hist;
    float pending_mic[kChannels][kHop * 4]{};
    float pending_ref[kHop * 4]{};
    int pending = 0;
    int64_t pending_index = 0;
    int64_t pending_time = 0;
    bool pending_valid = false;
    uint32_t mic_bytes = 0;
    uint32_t out_bytes = 0;
    uint32_t beam_bytes = 0;
    int sec_voiced = 0;
    int sec_frames = 0;
    double sec_az = 0.0;
    double sec_conf = 0.0;
    int64_t sec_steer_us = 0;
    double sec_mic[kChannels]{};
    double sec_out[kChannels]{};
    int sec_samples = 0;
    int since_track = 0;
    int weak_tracks = 0;
    int relock_done = 0;
    double last_corr = 0.0;
    int64_t processed = 0;
    bool weights_saved = false;
    constexpr int kRing = 72000;
    std::vector<float> ring_res(static_cast<std::size_t>(kRing) * kChannels, 0.0f);
    std::vector<float> ring_ref(static_cast<std::size_t>(kRing), 0.0f);
    auto pushRing = [&](const float residual_hop[][kHop], const float* hop_ref) {
        for (int i = 0; i < kHop; ++i) {
            const int at = static_cast<int>((processed + i) % kRing);
            for (unsigned ch = 0; ch < kChannels; ++ch) {
                ring_res[static_cast<std::size_t>(at) * kChannels + ch] = residual_hop[ch][i];
            }
            ring_ref[static_cast<std::size_t>(at)] = hop_ref[i];
        }
    };
    auto serveConfirm = [&]() {
        std::ifstream req("/tmp/wake-confirm.req");
        if (!req) return;
        long long sample16 = 0;
        double scout = 0.0;
        int azimuth = 0;
        if (!(req >> sample16 >> scout >> azimuth)) return;
        req.close();
        const int lag = wake[0].lagSamples();
        if (lag < 0) return;
        const long long at = sample16 * 3 + static_cast<long long>(lag + 384) * 3 + 256 + 48;
        const long long start = at - 38400;
        const long long end = start + 48000;
        if (start < 0) {
            std::remove("/tmp/wake-confirm.req");
            std::ofstream meta("/tmp/wake-snap.meta", std::ios::trunc);
            meta << "MISS early\n";
            std::cout << "confirm miss early\n";
            return;
        }
        if (end > processed) return;
        if (start <= processed - kRing) {
            std::remove("/tmp/wake-confirm.req");
            std::ofstream meta("/tmp/wake-snap.meta", std::ios::trunc);
            meta << "MISS late\n";
            std::cout << "confirm miss late\n";
            return;
        }
        std::ofstream snap("/tmp/wake-snap.f32", std::ios::binary | std::ios::trunc);
        for (long long i = start; i < end; ++i) {
            const int slot = static_cast<int>(i % kRing);
            float frame[5];
            for (unsigned ch = 0; ch < kChannels; ++ch) {
                frame[ch] = ring_res[static_cast<std::size_t>(slot) * kChannels + ch];
            }
            frame[4] = ring_ref[static_cast<std::size_t>(slot)];
            snap.write(reinterpret_cast<const char*>(frame), sizeof(frame));
        }
        snap.close();
        std::remove("/tmp/wake-confirm.req");
        std::ofstream meta("/tmp/wake-snap.meta", std::ios::trunc);
        meta << sample16 << ' ' << scout << ' ' << azimuth << ' ' << (music ? "music" : "room") << '\n';
        meta.close();
        std::cout << "confirm snap n=" << sample16 << " scout=" << scout << " az=" << azimuth << '\n';
    };

    auto flush_hop = [&](const float hop_mic[][kHop], const float* hop_ref, bool aligned) {
        float residual[kChannels][kHop];
        float aligned_mic[kChannels][kHop];
        const bool locked = g_ref.locked.load(std::memory_order_relaxed) != 0;
        capture_gain.read();
        if (locked && aligned) {
            for (int part = 0; part < 2; ++part) {
                float mic_hop[kChannels][jarvis::SubbandAec::kHop];
                float ref_hop[jarvis::SubbandAec::kHop];
                float out_mic[kChannels][jarvis::SubbandAec::kHop];
                float out_res[kChannels][jarvis::SubbandAec::kHop];
                for (int i = 0; i < jarvis::SubbandAec::kHop; ++i) {
                    ref_hop[i] = hop_ref[part * jarvis::SubbandAec::kHop + i];
                    for (unsigned ch = 0; ch < kChannels; ++ch) {
                        mic_hop[ch][i] = hop_mic[ch][part * jarvis::SubbandAec::kHop + i];
                    }
                }
                const bool ready = bank.push(mic_hop, ref_hop, capture_gain.linear, out_mic, out_res);
                for (int i = 0; i < jarvis::SubbandAec::kHop; ++i) {
                    for (unsigned ch = 0; ch < kChannels; ++ch) {
                        const int at = part * jarvis::SubbandAec::kHop + i;
                        aligned_mic[ch][at] = ready ? out_mic[ch][i] : hop_mic[ch][at];
                        residual[ch][at] = ready ? out_res[ch][i] : hop_mic[ch][at];
                    }
                }
            }
        } else {
            for (unsigned ch = 0; ch < kChannels; ++ch) {
                std::copy(hop_mic[ch], hop_mic[ch] + kHop, residual[ch]);
                std::copy(hop_mic[ch], hop_mic[ch] + kHop, aligned_mic[ch]);
            }
        }
        int32_t interleaved[kHop * kChannels];
        int32_t raw_mic[kHop * kChannels];
        int32_t beam32[kHop];
        int16_t ref16[kHop];
        float beam[kHop];
        double ref_energy = 0.0;
        for (int i = 0; i < kHop; ++i) {
            ref_energy += static_cast<double>(hop_ref[i]) * hop_ref[i];
        }
        const bool hot = ref_energy > static_cast<double>(kHop) * 1.0e-6;
        if (hot) {
            ++music_on;
            music_off = 0;
        } else {
            ++music_off;
            music_on = 0;
        }
        if (!music && music_on >= 8) {
            music = true;
            publishMode();
        } else if (music && music_off >= 38) {
            music = false;
            publishMode();
        }
        steer.setCaptureState(music, music ? bank.adaptingCount() : 0, music && bank.echoLearned());
        const auto steer_t0 = std::chrono::steady_clock::now();
        const jarvis::SteerFrame steered = steer.push(residual, beam);
        float sector_beam[jarvis::SpeechSector::kBeams][kHop]{};
        float room_beam[jarvis::RoomBeams::kBeams][kHop]{};
        if (music) {
            g_speech_led.store(-1, std::memory_order_relaxed);
            if (g_ref.locked.load(std::memory_order_relaxed) != 0) locked_samples += kHop;
            const bool learning = locked_samples < static_cast<int64_t>(kRate) * 3;
            sector.push(residual, sector_beam, learning);
            if (!learning) bank.listen(true);
            std::copy(sector_beam[4], sector_beam[4] + kHop, beam);
        } else {
            room.push(residual, room_beam);
            if (steered.voiced) {
                int deg = static_cast<int>(std::lround(steered.azimuth_deg / 30.0)) * 30;
                deg %= 360;
                if (deg < 0) deg += 360;
                g_speech_led.store(deg, std::memory_order_relaxed);
            } else {
                g_speech_led.store(-1, std::memory_order_relaxed);
            }
        }
        {
            std::vector<std::int16_t> ear[jarvis::SpeechSector::kBeams];
            for (int b = 0; b < jarvis::SpeechSector::kBeams; ++b) {
                const float* src = music ? sector_beam[b] : room_beam[b];
                wake[b].push(src, hop_ref, kHop, ear[b]);
            }
            const int count = static_cast<int>(ear[0].size());
            if (count > 0) {
                for (int group = 0; group < 2; ++group) {
                    for (int i = 0; i < count; ++i) {
                        for (int b = 0; b < 4; ++b) {
                            const int beam_i = group * 4 + b;
                            const std::int16_t sample = i < static_cast<int>(ear[beam_i].size())
                                ? ear[beam_i][static_cast<std::size_t>(i)] : static_cast<std::int16_t>(0);
                            hold[group].push_back(sample);
                        }
                    }
                    drain(group);
                }
            }
        }
        sec_steer_us += std::chrono::duration_cast<std::chrono::microseconds>(
                            std::chrono::steady_clock::now() - steer_t0)
                            .count();
        doa << (static_cast<double>(processed) / kRate) << ','
            << (steered.voiced ? 1 : 0) << ','
            << (steered.directional ? 1 : 0) << ','
            << steered.azimuth_deg << ','
            << steered.raw_deg << ','
            << steered.confidence << ','
            << steered.max_lag << ','
            << steered.fit_rms << ','
            << (steered.moved ? 1 : 0) << ','
            << steered.echo_deg << '\n';
        sec_frames += 1;
        if (steered.voiced) {
            sec_voiced += 1;
            sec_az = steered.azimuth_deg;
            sec_conf = steered.confidence;
        }
        for (int i = 0; i < kHop; ++i) {
            const double scaled = static_cast<double>(hop_ref[i]) * 32767.0;
            ref16[i] = static_cast<int16_t>(std::max(-32768.0, std::min(32767.0, std::round(scaled))));
            beam32[i] = clampS32(beam[i]);
            for (int ch = 0; ch < static_cast<int>(kChannels); ++ch) {
                raw_mic[i * kChannels + ch] = clampS32(aligned_mic[ch][i]);
                interleaved[i * kChannels + ch] = clampS32(residual[ch][i]);
                sec_mic[ch] += static_cast<double>(aligned_mic[ch][i]) * aligned_mic[ch][i];
                sec_out[ch] += static_cast<double>(residual[ch][i]) * residual[ch][i];
            }
        }
        mic_wav.write(reinterpret_cast<const char*>(raw_mic), sizeof(raw_mic));
        out_wav.write(reinterpret_cast<const char*>(interleaved), sizeof(interleaved));
        beam_wav.write(reinterpret_cast<const char*>(beam32), sizeof(beam32));
        ref_out.write(reinterpret_cast<const char*>(ref16), sizeof(ref16));
        if ((processed / kHop) % 4 == 0) {
            beam_wav.flush();
            ref_out.flush();
            doa.flush();
        }
        mic_bytes += sizeof(raw_mic);
        out_bytes += sizeof(interleaved);
        beam_bytes += sizeof(beam32);
        sec_samples += kHop;
        pushRing(residual, hop_ref);
        processed += kHop;
        if (sector.frozen() && !weights_saved) {
            weights_saved = sector.writeWeights("/tmp/wake-mvdr.bin");
            if (weights_saved) std::cout << "mvdr_weights saved\n";
        }
        serveConfirm();
        if (sec_samples >= static_cast<int>(kRate)) {
            const ClockSnap s = g_ref.readSnap();
            const int64_t alsa_delay = s.written - s.dac_frame;
            sync << (static_cast<double>(processed) / kRate) << ','
                 << g_ref.locked.load() << ','
                 << g_ref.acoustic.load() << ','
                 << alsa_delay << ','
                 << last_corr;
            for (int ch = 0; ch < static_cast<int>(kChannels); ++ch) {
                const double erle = (sec_out[ch] > 1e-18 && sec_mic[ch] > 1e-18)
                    ? 10.0 * std::log10(sec_mic[ch] / sec_out[ch]) : 0.0;
                sync << ',' << erle;
                sec_mic[ch] = 0.0;
                sec_out[ch] = 0.0;
            }
            sync << ',' << g_ref.xruns.load() << ',' << g_cap_xruns.load() << ','
                 << g_drops.load() << ',' << sec_voiced << ',' << sec_az << ','
                 << sec_conf << '\n';
            std::cout << "t=" << (static_cast<double>(processed) / kRate)
                      << " voiced=" << sec_voiced << "/" << sec_frames
                      << " az=" << sec_az << " conf=" << sec_conf
                      << " adapt=" << bank.adaptingCount()
                      << " listen=" << (bank.listening() ? 1 : 0)
                      << " mode=" << (music ? "music" : "room")
                      << " sector=" << (sector.frozen() ? 1 : 0)
                      << " wake_drops=" << wake_drops
                      << " steer_ms=" << (sec_steer_us / 1000) << '\n';
            sync.flush();
            doa.flush();
            sec_samples = 0;
            sec_voiced = 0;
            sec_frames = 0;
            sec_steer_us = 0;
        }
    };

    CapBlock block{};
    while (g_running.load(std::memory_order_relaxed) || true) {
        if (!queue.pop(block)) {
            if (!g_running.load(std::memory_order_relaxed)) break;
            std::this_thread::sleep_for(std::chrono::milliseconds(2));
            continue;
        }
        if (pending_valid && block.index != pending_index + pending) {
            pending = 0;
            pending_valid = false;
            hist = Hist{};
        }
        hist.append(block);
        for (int i = 0; i < kPeriod; ++i) {
            if (!pending_valid) {
                pending_index = block.index + i;
                pending_time = block.time_ns + static_cast<int64_t>(i) * 1000000000LL / kRate;
                pending_valid = true;
            }
            for (int ch = 0; ch < static_cast<int>(kChannels); ++ch) {
                pending_mic[ch][pending] = static_cast<float>(
                    static_cast<double>(block.samples[i * kChannels + ch]) / 2147483648.0);
            }
            pending += 1;
            if (pending == kHop) {
                float hop_mic[kChannels][kHop];
                for (int ch = 0; ch < static_cast<int>(kChannels); ++ch) {
                    std::copy(pending_mic[ch], pending_mic[ch] + kHop, hop_mic[ch]);
                }
                const int64_t dac_hop = g_ref.dacAt(pending_time);
                const int64_t lag_hop = g_ref.acoustic.load(std::memory_order_relaxed);
                const bool aligned = dac_hop >= 0 &&
                    g_ref.gather(dac_hop - lag_hop, pending_ref, kHop);
                if (!aligned) std::fill(pending_ref, pending_ref + kHop, 0.0f);
                flush_hop(hop_mic, pending_ref, aligned);
                pending_index += kHop;
                pending_time += static_cast<int64_t>(kHop) * 1000000000LL / kRate;
                pending = 0;
                since_track += 1;
            }
        }

        if (since_track < 20) continue;
        since_track = 0;
        int64_t lag = 0;
        double coef = 0.0;
        const bool was_locked = g_ref.locked.load(std::memory_order_relaxed) != 0;
        bool found = false;
        if (!was_locked) {
            // Остаток после snd_pcm_delay — это ЦАП и воздух, десятки миллисекунд,
            // не сотни. Шаг в один отсчёт, иначе острый пик прямого пути пропускается.
            found = searchLag(g_ref, hist, 0, 2500, 1, 16000, lag, coef);
            if (found && std::fabs(coef) >= 0.40) {
                g_ref.acoustic.store(lag, std::memory_order_relaxed);
                g_ref.locked.store(1, std::memory_order_relaxed);
                bank.reset();
                std::cout << "lock acoustic_samples=" << lag
                          << " corr=" << coef << '\n';
            }
        } else {
            const int64_t current = g_ref.acoustic.load(std::memory_order_relaxed);
            int64_t here = current;
            double corr_here = 0.0;
            searchLag(g_ref, hist, current, current, 1, 24000, here, corr_here);
            // Один раз, когда уже есть секунда звука, проверить, не сел ли
            // первый захват на боковой пик. Дальше задержка только ползёт.
            if (relock_done == 0 && processed > static_cast<int64_t>(kRate) * 2) {
                relock_done = 1;
                found = searchLag(g_ref, hist, 200, 1600, 1, 24000, lag, coef);
                if (found && std::fabs(coef) >= 0.80 &&
                    std::fabs(coef) > std::fabs(corr_here) + 0.02 &&
                    std::llabs(lag - current) > 20) {
                    g_ref.acoustic.store(lag, std::memory_order_relaxed);
                    bank.reset();
                    std::cout << "relock acoustic_samples=" << lag
                              << " corr=" << coef << '\n';
                }
            }
            const int64_t now_lag = g_ref.acoustic.load(std::memory_order_relaxed);
            found = searchLag(g_ref, hist, now_lag - 4, now_lag + 4, 1, 12000, lag, coef);
            if (found && std::fabs(coef) >= 0.50) {
                weak_tracks = 0;
                const int64_t now = g_ref.acoustic.load(std::memory_order_relaxed);
                if (lag > now) g_ref.acoustic.store(now + 1, std::memory_order_relaxed);
                else if (lag < now) g_ref.acoustic.store(now - 1, std::memory_order_relaxed);
            }
            if (found && std::fabs(coef) < 0.15) {
                weak_tracks += 1;
            } else {
                weak_tracks = 0;
            }
            (void)weak_tracks;
        }
        if (found) last_corr = coef;
    }

    g_speech_led.store(-1, std::memory_order_relaxed);
    leds.join();
    writeWavHeader(mic_wav, kChannels, mic_bytes);
    writeWavHeader(out_wav, kChannels, out_bytes);
    writeWavHeader(beam_wav, 1, beam_bytes);
    mic_wav.flush();
    out_wav.flush();
    ref_out.flush();
    sync.flush();
}

}  // namespace

int main(int argc, char** argv) {
    if (argc == 2 && std::string(argv[1]) == "selftest") {
        return jarvis::steerSelfTest() ? 0 : 1;
    }
    if (argc != 6) {
        std::cerr << "usage: steer_pipeline selftest\n"
                     "       steer_pipeline <capture> <playback> <ref.s16> <seconds> <out_dir>\n";
        return 2;
    }
    const std::string capture_dev = argv[1];
    const std::string play_dev = argv[2];
    const std::string ref_path = argv[3];
    const int seconds = std::atoi(argv[4]);
    const std::string out_dir = argv[5];
    if (seconds <= 0) return 2;

    std::signal(SIGINT, [](int) { g_running.store(false); });
    std::signal(SIGTERM, [](int) { g_running.store(false); });

    snd_pcm_t* capture = nullptr;
    snd_pcm_t* play = nullptr;
    if (snd_pcm_open(&capture, capture_dev.c_str(), SND_PCM_STREAM_CAPTURE, SND_PCM_NONBLOCK) < 0 ||
        !configureCapture(capture)) {
        std::cerr << "Захват не открылся: " << capture_dev << '\n';
        return 1;
    }
    if (snd_pcm_open(&play, play_dev.c_str(), SND_PCM_STREAM_PLAYBACK, SND_PCM_NONBLOCK) < 0 ||
        !configurePlayback(play)) {
        std::cerr << "Воспроизведение не открылось: " << play_dev << '\n';
        snd_pcm_close(capture);
        return 1;
    }

    SpscRing<CapBlock, 32> queue;
    std::thread play_thread(playbackThread, play, ref_path);
    std::thread cap_thread(captureThread, capture, std::ref(queue));
    std::thread dsp_thread(processThread, std::ref(queue), out_dir, capture_dev);

    const int64_t t0 = monotonicNs();
    while (g_running.load() && monotonicNs() - t0 < static_cast<int64_t>(seconds) * 1000000000LL) {
        std::this_thread::sleep_for(std::chrono::milliseconds(50));
    }
    g_running.store(false);
    play_thread.join();
    cap_thread.join();
    dsp_thread.join();
    snd_pcm_close(play);
    snd_pcm_close(capture);
    std::cout << "done play_xrun=" << g_ref.xruns.load()
              << " cap_xrun=" << g_cap_xruns.load()
              << " drops=" << g_drops.load()
              << " acoustic=" << g_ref.acoustic.load()
              << " locked=" << g_ref.locked.load() << '\n';
    return 0;
}
