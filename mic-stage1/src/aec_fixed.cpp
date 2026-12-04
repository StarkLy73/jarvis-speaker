// Фиксированное эхоподавление: на синтетике ищется своя задержка и свой
// коэффициент каждого микрофона, затем они замораживаются и проверяются на музыке.
// Микрофон во времени не сдвигается: вычитается только задержанная опора.

#include <alsa/asoundlib.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <complex>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <iostream>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace {

constexpr unsigned kRate = 48000;
constexpr int kCh = 4;
constexpr int kPeriod = 480;
constexpr int kSweep = 4 * static_cast<int>(kRate);
constexpr int kSynthL = kSweep;
constexpr int kSynthR = kSweep;
constexpr int kSynthBoth = 2 * kSweep;
constexpr int kMusicSeconds = 20;
constexpr double kSweepF0 = 300.0;
constexpr double kSweepF1 = 6000.0;
constexpr double kSweepAmp = 0.35;

int64_t monotonicNs() {
    timespec ts{};
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return static_cast<int64_t>(ts.tv_sec) * 1000000000LL + ts.tv_nsec;
}

struct PlayRef {
    std::vector<float> left;
    std::vector<float> right;
    std::mutex mu;
    int64_t snap_time{0};
    int64_t snap_dac{0};
    std::atomic<int64_t> written{0};

    void push(const float* l, const float* r, int n, int64_t dac, int64_t time_ns) {
        left.insert(left.end(), l, l + n);
        right.insert(right.end(), r, r + n);
        written.store(static_cast<int64_t>(left.size()), std::memory_order_release);
        std::lock_guard<std::mutex> guard(mu);
        snap_time = time_ns;
        snap_dac = dac;
    }

    void reset() {
        left.clear();
        right.clear();
        written.store(0, std::memory_order_relaxed);
        std::lock_guard<std::mutex> guard(mu);
        snap_time = 0;
        snap_dac = 0;
    }

    int64_t dacAt(int64_t time_ns) {
        std::lock_guard<std::mutex> guard(mu);
        if (snap_time == 0) return -1;
        const double sec = static_cast<double>(time_ns - snap_time) / 1e9;
        return snap_dac + static_cast<int64_t>(std::llround(sec * static_cast<double>(kRate)));
    }
};

struct Chunk {
    float mic[kCh][kPeriod]{};
    int64_t dac0{-1};
    int n{0};
};

bool configureCapture(snd_pcm_t* pcm) {
    snd_pcm_hw_params_t* hw = nullptr;
    snd_pcm_hw_params_alloca(&hw);
    if (snd_pcm_hw_params_any(pcm, hw) < 0) return false;
    if (snd_pcm_hw_params_set_access(pcm, hw, SND_PCM_ACCESS_RW_INTERLEAVED) < 0) return false;
    if (snd_pcm_hw_params_set_format(pcm, hw, SND_PCM_FORMAT_S32_LE) < 0) return false;
    if (snd_pcm_hw_params_set_channels(pcm, hw, static_cast<unsigned>(kCh)) < 0) return false;
    unsigned rate = kRate;
    int dir = 0;
    if (snd_pcm_hw_params_set_rate_near(pcm, hw, &rate, &dir) < 0 || rate != kRate) return false;
    snd_pcm_uframes_t period = static_cast<snd_pcm_uframes_t>(kPeriod);
    dir = 0;
    if (snd_pcm_hw_params_set_period_size_near(pcm, hw, &period, &dir) < 0) return false;
    snd_pcm_uframes_t buffer = period * 4U;
    if (snd_pcm_hw_params_set_buffer_size_near(pcm, hw, &buffer) < 0) return false;
    if (snd_pcm_hw_params(pcm, hw) < 0) return false;
    return snd_pcm_prepare(pcm) >= 0;
}

bool configurePlayback(snd_pcm_t* pcm) {
    snd_pcm_hw_params_t* hw = nullptr;
    snd_pcm_hw_params_alloca(&hw);
    if (snd_pcm_hw_params_any(pcm, hw) < 0) return false;
    if (snd_pcm_hw_params_set_access(pcm, hw, SND_PCM_ACCESS_RW_INTERLEAVED) < 0) return false;
    if (snd_pcm_hw_params_set_format(pcm, hw, SND_PCM_FORMAT_S16_LE) < 0) return false;
    if (snd_pcm_hw_params_set_channels(pcm, hw, 2) < 0) return false;
    unsigned rate = kRate;
    int dir = 0;
    if (snd_pcm_hw_params_set_rate_near(pcm, hw, &rate, &dir) < 0 || rate != kRate) return false;
    snd_pcm_uframes_t period = static_cast<snd_pcm_uframes_t>(kPeriod);
    dir = 0;
    if (snd_pcm_hw_params_set_period_size_near(pcm, hw, &period, &dir) < 0) return false;
    snd_pcm_uframes_t buffer = period * 8U;
    if (snd_pcm_hw_params_set_buffer_size_near(pcm, hw, &buffer) < 0) return false;
    if (snd_pcm_hw_params(pcm, hw) < 0) return false;
    return snd_pcm_prepare(pcm) >= 0;
}

void playThread(snd_pcm_t* pcm, const std::vector<int16_t>& stereo, PlayRef& pref, std::atomic<bool>& run) {
    int frame = 0;
    const int total = static_cast<int>(stereo.size() / 2);
    int16_t buf[kPeriod * 2];
    float left[kPeriod];
    float right[kPeriod];
    while (run.load(std::memory_order_relaxed) && frame < total) {
        const int n = std::min(kPeriod, total - frame);
        for (int i = 0; i < n; ++i) {
            buf[i * 2] = stereo[static_cast<std::size_t>(frame + i) * 2];
            buf[i * 2 + 1] = stereo[static_cast<std::size_t>(frame + i) * 2 + 1];
            left[i] = static_cast<float>(buf[i * 2]) / 32768.0f;
            right[i] = static_cast<float>(buf[i * 2 + 1]) / 32768.0f;
        }
        int sent = 0;
        while (sent < n && run.load(std::memory_order_relaxed)) {
            const int rc = static_cast<int>(snd_pcm_writei(pcm, buf + sent * 2,
                                                           static_cast<snd_pcm_uframes_t>(n - sent)));
            if (rc == -EAGAIN || rc == 0) {
                snd_pcm_wait(pcm, 50);
                continue;
            }
            if (rc < 0) {
                snd_pcm_recover(pcm, rc, 1);
                break;
            }
            sent += rc;
        }
        if (sent <= 0) break;
        frame += sent;
        snd_pcm_sframes_t delay = 0;
        if (snd_pcm_delay(pcm, &delay) < 0 || delay < 0) delay = 0;
        const int64_t dac = static_cast<int64_t>(frame) - static_cast<int64_t>(delay);
        pref.push(left, right, sent, dac, monotonicNs());
    }
    run.store(false, std::memory_order_relaxed);
}

void capThread(snd_pcm_t* pcm, PlayRef& pref, std::vector<Chunk>& out, std::mutex& out_mu,
               std::atomic<bool>& run) {
    while (run.load(std::memory_order_relaxed)) {
        int32_t raw[kPeriod * kCh];
        int got = 0;
        while (got < kPeriod && run.load(std::memory_order_relaxed)) {
            const int rc = static_cast<int>(snd_pcm_readi(pcm, raw + got * kCh,
                                                          static_cast<snd_pcm_uframes_t>(kPeriod - got)));
            if (rc == -EAGAIN || rc == 0) {
                snd_pcm_wait(pcm, 50);
                continue;
            }
            if (rc == -EPIPE) {
                snd_pcm_prepare(pcm);
                continue;
            }
            if (rc < 0) {
                run.store(false, std::memory_order_relaxed);
                return;
            }
            got += rc;
        }
        if (got <= 0) break;
        const int64_t t0 = monotonicNs() - static_cast<int64_t>(got) * 1000000000LL / static_cast<int64_t>(kRate);
        Chunk chunk;
        chunk.n = got;
        chunk.dac0 = pref.dacAt(t0);
        for (int i = 0; i < got; ++i) {
            for (int c = 0; c < kCh; ++c) {
                chunk.mic[c][i] = static_cast<float>(
                    static_cast<double>(raw[i * kCh + c]) / 2147483648.0);
            }
        }
        std::lock_guard<std::mutex> guard(out_mu);
        out.push_back(chunk);
    }
}

struct Sample {
    float mic[kCh];
    int64_t dac{-1};
};

void flatten(const std::vector<Chunk>& chunks, std::vector<Sample>& dst) {
    dst.clear();
    for (const Chunk& chunk : chunks) {
        for (int i = 0; i < chunk.n; ++i) {
            Sample s;
            for (int c = 0; c < kCh; ++c) s.mic[c] = chunk.mic[c][i];
            s.dac = (chunk.dac0 < 0) ? -1 : chunk.dac0 + i;
            dst.push_back(s);
        }
    }
}

float refOf(const PlayRef& pref, int which, int64_t index) {
    if (index < 0 || index >= static_cast<int64_t>(pref.left.size())) return 0.0f;
    const std::size_t at = static_cast<std::size_t>(index);
    if (which == 0) return pref.left[at];
    if (which == 1) return pref.right[at];
    return 0.5f * (pref.left[at] + pref.right[at]);
}

double energyRange(const std::vector<Sample>& s, int c, int64_t dac_from, int64_t dac_to) {
    double e = 0.0;
    int n = 0;
    for (const Sample& sample : s) {
        if (sample.dac < dac_from || sample.dac >= dac_to) continue;
        e += static_cast<double>(sample.mic[c]) * sample.mic[c];
        ++n;
    }
    return n > 0 ? e / static_cast<double>(n) : 0.0;
}

struct TapFit {
    int lag{0};
    float gain{0.0f};
    double erle{0.0};
};

TapFit fitTap(const std::vector<Sample>& samples, const PlayRef& pref, int mic, int which,
              int64_t dac_from, int64_t dac_to) {
    const int d = 16;
    const int coarse_to = static_cast<int>(kRate) * 2 / d;
    std::vector<double> mic_d;
    std::vector<double> ref_d;
    mic_d.reserve(static_cast<std::size_t>((dac_to - dac_from) / d + 8));
    ref_d.reserve(mic_d.capacity());
    double acc_m = 0.0;
    double acc_r = 0.0;
    int acc_n = 0;
    int64_t expect = -1;
    auto flush = [&]() {
        if (acc_n == d) {
            mic_d.push_back(acc_m / static_cast<double>(d));
            ref_d.push_back(acc_r / static_cast<double>(d));
        }
        acc_m = 0.0;
        acc_r = 0.0;
        acc_n = 0;
    };
    for (const Sample& sample : samples) {
        if (sample.dac < dac_from || sample.dac >= dac_to) continue;
        if (expect >= 0 && sample.dac != expect) flush();
        acc_m += sample.mic[mic];
        acc_r += refOf(pref, which, sample.dac);
        ++acc_n;
        expect = sample.dac + 1;
        if (acc_n == d) flush();
    }
    flush();
    const int n = static_cast<int>(std::min(mic_d.size(), ref_d.size()));
    int best_lag_d = 0;
    double best_abs = -1.0;
    for (int lag = 0; lag <= coarse_to && lag + 64 < n; ++lag) {
        double num = 0.0;
        double da = 0.0;
        double db = 0.0;
        const int len = n - lag;
        for (int i = 0; i < len; i += 2) {
            const double a = mic_d[static_cast<std::size_t>(i + lag)];
            const double b = ref_d[static_cast<std::size_t>(i)];
            num += a * b;
            da += a * a;
            db += b * b;
        }
        const double corr = num / std::sqrt(da * db + 1e-18);
        if (std::fabs(corr) > best_abs) {
            best_abs = std::fabs(corr);
            best_lag_d = lag;
        }
    }
    const int center = best_lag_d * d;
    int best_lag = center;
    double best_num = 0.0;
    double best_db = 0.0;
    double best_da = 0.0;
    for (int lag = std::max(0, center - d); lag <= center + d; ++lag) {
        double num = 0.0;
        double da = 0.0;
        double db = 0.0;
        for (const Sample& sample : samples) {
            if (sample.dac < dac_from || sample.dac >= dac_to) continue;
            const int64_t at = sample.dac - lag;
            if (at < dac_from || at >= dac_to) continue;
            const double a = sample.mic[mic];
            const double b = refOf(pref, which, at);
            num += a * b;
            da += a * a;
            db += b * b;
        }
        if (db < 1e-12) continue;
        const double score = (num * num) / db;
        if (score > best_num * best_num / (best_db + 1e-18) || best_db == 0.0) {
            best_lag = lag;
            best_num = num;
            best_db = db;
            best_da = da;
        }
    }
    TapFit fit;
    fit.lag = best_lag;
    fit.gain = (best_db > 1e-12) ? static_cast<float>(best_num / best_db) : 0.0f;
    const double err = std::max(0.0, best_da - static_cast<double>(fit.gain) * best_num);
    fit.erle = (best_da > 1e-18) ? 10.0 * std::log10((best_da + 1e-20) / (err + 1e-20)) : 0.0;
    return fit;
}

struct FirFit {
    int lag{0};
    int length{1};
    std::vector<float> h;
    double erle{0.0};
};

double applyEnergy(const std::vector<Sample>& samples, const PlayRef& pref, int mic, int which,
                   int64_t dac_from, int64_t dac_to, int lag, const std::vector<float>& h,
                   double& mic_e) {
    double res_e = 0.0;
    mic_e = 0.0;
    const int len = static_cast<int>(h.size());
    for (const Sample& sample : samples) {
        if (sample.dac < dac_from || sample.dac >= dac_to) continue;
        double echo = 0.0;
        bool ok = true;
        for (int k = 0; k < len; ++k) {
            const int64_t at = sample.dac - lag - k;
            if (at < 0 || at >= static_cast<int64_t>(pref.left.size())) {
                ok = false;
                break;
            }
            echo += static_cast<double>(h[static_cast<std::size_t>(k)]) * refOf(pref, which, at);
        }
        if (!ok) continue;
        const double m = sample.mic[mic];
        const double r = m - echo;
        mic_e += m * m;
        res_e += r * r;
    }
    return res_e;
}

void fftRadix(std::vector<std::complex<double>>& a, bool inverse) {
    const int n = static_cast<int>(a.size());
    for (int i = 1, j = 0; i < n; ++i) {
        int bit = n >> 1;
        for (; (j & bit) != 0; bit >>= 1) j ^= bit;
        j ^= bit;
        if (i < j) std::swap(a[static_cast<std::size_t>(i)], a[static_cast<std::size_t>(j)]);
    }
    for (int len = 2; len <= n; len <<= 1) {
        const double ang = (inverse ? 2.0 : -2.0) * 3.14159265358979323846 / static_cast<double>(len);
        const std::complex<double> wlen(std::cos(ang), std::sin(ang));
        for (int i = 0; i < n; i += len) {
            std::complex<double> w(1.0, 0.0);
            for (int j = 0; j < len / 2; ++j) {
                const std::complex<double> u = a[static_cast<std::size_t>(i + j)];
                const std::complex<double> v = a[static_cast<std::size_t>(i + j + len / 2)] * w;
                a[static_cast<std::size_t>(i + j)] = u + v;
                a[static_cast<std::size_t>(i + j + len / 2)] = u - v;
                w *= wlen;
            }
        }
    }
    if (inverse) {
        for (std::complex<double>& bin : a) bin /= static_cast<double>(n);
    }
}

// Свип не белый, поэтому импульс — регуляризованная деконволюция, не корреляция.
FirFit fitFir(const std::vector<Sample>& samples, const PlayRef& pref, int mic, int which,
              int64_t fit_from, int64_t fit_to, int64_t score_from, int64_t score_to, int peak_lag,
              int length) {
    std::vector<double> mic_v;
    std::vector<double> ref_v;
    for (const Sample& sample : samples) {
        if (sample.dac < fit_from || sample.dac >= fit_to) continue;
        const int64_t at = sample.dac - peak_lag;
        if (at < 0 || at >= static_cast<int64_t>(pref.left.size())) continue;
        mic_v.push_back(sample.mic[mic]);
        ref_v.push_back(refOf(pref, which, at));
    }
    FirFit fit;
    fit.lag = peak_lag;
    fit.length = length;
    fit.h.assign(static_cast<std::size_t>(length), 0.0f);
    if (mic_v.size() < static_cast<std::size_t>(length) * 4U) return fit;
    int nfft = 1;
    while (nfft < static_cast<int>(mic_v.size()) + length) nfft <<= 1;
    std::vector<std::complex<double>> R(static_cast<std::size_t>(nfft));
    std::vector<std::complex<double>> D(static_cast<std::size_t>(nfft));
    for (std::size_t i = 0; i < mic_v.size(); ++i) {
        R[i] = ref_v[i];
        D[i] = mic_v[i];
    }
    fftRadix(R, false);
    fftRadix(D, false);
    double peak_p = 0.0;
    for (const std::complex<double>& bin : R) peak_p = std::max(peak_p, std::norm(bin));
    // Логарифмический свип слаб наверху. Порог от пика не даёт делению разгонять эти бины.
    const double floor = 0.05 * peak_p;
    for (int i = 0; i < nfft; ++i) {
        const double power = std::norm(R[static_cast<std::size_t>(i)]);
        if (power < floor) {
            D[static_cast<std::size_t>(i)] = 0.0;
        } else {
            D[static_cast<std::size_t>(i)] =
                D[static_cast<std::size_t>(i)] * std::conj(R[static_cast<std::size_t>(i)]) / (power + floor);
        }
    }
    fftRadix(D, true);
    for (int k = 0; k < length; ++k) fit.h[static_cast<std::size_t>(k)] = static_cast<float>(D[static_cast<std::size_t>(k)].real());
    double mic_e = 0.0;
    const double res_e = applyEnergy(samples, pref, mic, which, score_from, score_to, fit.lag, fit.h, mic_e);
    fit.erle = (mic_e > 1e-18) ? 10.0 * std::log10((mic_e + 1e-20) / (res_e + 1e-20)) : 0.0;
    return fit;
}

int16_t toS16(float x) {
    const double scaled = static_cast<double>(x) * 32768.0;
    if (scaled >= 32767.0) return 32767;
    if (scaled <= -32768.0) return -32768;
    return static_cast<int16_t>(std::lround(scaled));
}

void writeWav(const std::string& path, const std::vector<int16_t>& mono) {
    std::ofstream out(path, std::ios::binary | std::ios::trunc);
    const uint32_t data_bytes = static_cast<uint32_t>(mono.size() * 2);
    const uint32_t riff = 36U + data_bytes;
    const uint32_t fmt = 16;
    const uint16_t pcm = 1;
    const uint16_t channels = 1;
    const uint32_t rate = kRate;
    const uint32_t byte_rate = rate * 2U;
    const uint16_t align = 2;
    const uint16_t bits = 16;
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
    out.write(reinterpret_cast<const char*>(mono.data()), static_cast<std::streamsize>(data_bytes));
}

int16_t sweepAt(int index) {
    const int pos = index % kSweep;
    const double sweep_s = static_cast<double>(kSweep) / static_cast<double>(kRate);
    const double ratio = std::log(kSweepF1 / kSweepF0);
    const double scale = 2.0 * 3.14159265358979323846 * kSweepF0 * sweep_s / ratio;
    const int fade = static_cast<int>(0.015 * static_cast<double>(kRate));
    double env = 1.0;
    if (pos < fade) env = static_cast<double>(pos) / static_cast<double>(fade);
    else if (pos > kSweep - fade) env = static_cast<double>(kSweep - pos) / static_cast<double>(fade);
    const double time_s = static_cast<double>(pos) / static_cast<double>(kRate);
    const double phase = scale * (std::exp(ratio * time_s / sweep_s) - 1.0);
    return toS16(static_cast<float>(kSweepAmp * env * std::sin(phase)));
}

std::vector<int16_t> makeSynth() {
    const int total = kSynthL + kSynthR + kSynthBoth;
    std::vector<int16_t> stereo(static_cast<std::size_t>(total) * 2);
    for (int i = 0; i < total; ++i) {
        const int16_t s = sweepAt(i);
        int16_t l = 0;
        int16_t r = 0;
        if (i < kSynthL) {
            l = s;
        } else if (i < kSynthL + kSynthR) {
            r = s;
        } else {
            l = s;
            r = s;
        }
        stereo[static_cast<std::size_t>(i) * 2] = l;
        stereo[static_cast<std::size_t>(i) * 2 + 1] = r;
    }
    return stereo;
}

bool record(snd_pcm_t* cap, snd_pcm_t* play, const std::vector<int16_t>& stereo, PlayRef& pref,
            std::vector<Chunk>& chunks) {
    pref.reset();
    chunks.clear();
    std::mutex mu;
    std::atomic<bool> run{true};
    std::thread playback(playThread, play, std::cref(stereo), std::ref(pref), std::ref(run));
    std::thread capture(capThread, cap, std::ref(pref), std::ref(chunks), std::ref(mu), std::ref(run));
    playback.join();
    std::this_thread::sleep_for(std::chrono::milliseconds(400));
    run.store(false, std::memory_order_relaxed);
    capture.join();
    snd_pcm_drop(play);
    snd_pcm_prepare(play);
    snd_pcm_prepare(cap);
    return !chunks.empty() && !pref.left.empty();
}

}  // namespace

int main(int argc, char** argv) {
    if (argc != 5) {
        std::cerr << "aec_fixed <захват> <воспроизведение> <музыка.s16> <каталог>\n";
        return 1;
    }
    const std::string cap_dev = argv[1];
    const std::string play_dev = argv[2];
    const std::string music_path = argv[3];
    const std::string dir = argv[4];
    const bool music_on = music_path != "-";
    const int music_frames = kMusicSeconds * static_cast<int>(kRate);
    std::vector<int16_t> music(static_cast<std::size_t>(music_frames) * 2);
    if (music_on) {
    std::ifstream music_in(music_path, std::ios::binary);
    if (!music_in) {
        std::cerr << "Нет музыки " << music_path << '\n';
        return 1;
    }
    music_in.read(reinterpret_cast<char*>(music.data()),
                  static_cast<std::streamsize>(music.size() * sizeof(int16_t)));
    if (music_in.gcount() < static_cast<std::streamsize>(music.size() * sizeof(int16_t))) {
        std::cerr << "Музыка короче " << kMusicSeconds << " с\n";
        return 1;
    }
    }

    snd_pcm_t* cap = nullptr;
    snd_pcm_t* play = nullptr;
    if (snd_pcm_open(&cap, cap_dev.c_str(), SND_PCM_STREAM_CAPTURE, 0) < 0 || !configureCapture(cap)) {
        std::cerr << "Захват не открылся\n";
        return 1;
    }
    if (snd_pcm_open(&play, play_dev.c_str(), SND_PCM_STREAM_PLAYBACK, 0) < 0 || !configurePlayback(play)) {
        std::cerr << "Воспроизведение не открылось\n";
        return 1;
    }

    std::cerr << "свип 300–6000 Гц: левый, правый, затем оба\n";
    PlayRef synth_ref;
    std::vector<Chunk> synth_chunks;
    if (!record(cap, play, makeSynth(), synth_ref, synth_chunks)) {
        std::cerr << "Синтетика не записалась\n";
        return 1;
    }
    std::vector<Sample> synth;
    flatten(synth_chunks, synth);
    const int64_t both_start = static_cast<int64_t>(kSynthL + kSynthR);
    const int64_t both0 = both_start + static_cast<int64_t>(kRate) / 10;
    const int64_t fit_to = both_start + static_cast<int64_t>(kSweep);
    const int64_t score0 = fit_to + static_cast<int64_t>(kRate) / 10;
    const int64_t both1 = both_start + static_cast<int64_t>(kSynthBoth) - static_cast<int64_t>(kRate) / 10;
    double e_l = 0.0;
    double e_r = 0.0;
    for (int c = 0; c < kCh; ++c) {
        e_l += energyRange(synth, c, static_cast<int64_t>(kRate) / 5, static_cast<int64_t>(kSynthL));
        e_r += energyRange(synth, c, static_cast<int64_t>(kSynthL) + static_cast<int64_t>(kRate) / 5,
                           static_cast<int64_t>(kSynthL + kSynthR));
    }
    int which = 2;
    const char* which_name = "mid";
    if (e_l > e_r * 2.0) {
        which = 0;
        which_name = "L";
    } else if (e_r > e_l * 2.0) {
        which = 1;
        which_name = "R";
    }
    std::cerr << "опора " << which_name << " энергия_L " << e_l << " энергия_R " << e_r << '\n';

    const int lengths[] = {1, 32, 128, 512};
    FirFit chosen[kCh];
    for (int c = 0; c < kCh; ++c) {
        const TapFit tap = fitTap(synth, synth_ref, c, which, both0, both1);
        std::cerr << "мик " << (c + 1) << " одиночный lag=" << tap.lag << " gain=" << tap.gain
                  << " erle=" << tap.erle << '\n';
        chosen[c].lag = tap.lag;
        chosen[c].length = 1;
        chosen[c].h = {tap.gain};
        chosen[c].erle = tap.erle;
        for (int length : lengths) {
            if (length == 1) continue;
            const FirFit fir = fitFir(synth, synth_ref, c, which, both0, fit_to, score0, both1, tap.lag, length);
            std::cerr << "мик " << (c + 1) << " fir" << length << " lag=" << fir.lag
                      << " erle_holdout=" << fir.erle << '\n';
            if (fir.erle > chosen[c].erle) chosen[c] = fir;
        }
        std::cerr << "мик " << (c + 1) << " фиксирую lag=" << chosen[c].lag
                  << " длина=" << chosen[c].length << " erle=" << chosen[c].erle << '\n';
    }

    {
        std::ofstream fir(dir + "/fir.txt", std::ios::trunc);
        fir.precision(9);
        fir << which_name << '\n';
        for (int c = 0; c < kCh; ++c) {
            fir << chosen[c].lag << ' ' << chosen[c].h.size() << '\n';
            for (float tap : chosen[c].h) fir << tap << '\n';
        }
        std::cerr << "коэффициенты " << dir << "/fir.txt\n";
    }
    if (!music_on) {
        snd_pcm_close(play);
        snd_pcm_close(cap);
        std::cout << "готово " << dir << '\n';
        return 0;
    }

    std::cerr << "музыка " << kMusicSeconds << " с, параметры заморожены\n";
    PlayRef music_ref;
    std::vector<Chunk> music_chunks;
    if (!record(cap, play, music, music_ref, music_chunks)) {
        std::cerr << "Музыка не записалась\n";
        return 1;
    }
    std::vector<Sample> heard;
    flatten(music_chunks, heard);

    std::vector<int16_t> wavs[kCh];
    double mic_e[kCh]{};
    double res_e[kCh]{};
    for (const Sample& sample : heard) {
        if (sample.dac < static_cast<int64_t>(kRate) / 2) continue;
        for (int c = 0; c < kCh; ++c) {
            double echo = 0.0;
            const int len = static_cast<int>(chosen[c].h.size());
            for (int k = 0; k < len; ++k) {
                echo += static_cast<double>(chosen[c].h[static_cast<std::size_t>(k)]) *
                        refOf(music_ref, which, sample.dac - chosen[c].lag - k);
            }
            const double y = static_cast<double>(sample.mic[c]) - echo;
            mic_e[c] += static_cast<double>(sample.mic[c]) * sample.mic[c];
            res_e[c] += y * y;
            wavs[c].push_back(toS16(static_cast<float>(y)));
        }
    }

    std::ofstream report(dir + "/report.txt", std::ios::trunc);
    report << "опора " << which_name << "\n";
    report << "энергия_левого_куска " << e_l << "\n";
    report << "энергия_правого_куска " << e_r << "\n";
    for (int c = 0; c < kCh; ++c) {
        const double erle =
            (mic_e[c] > 1e-18) ? 10.0 * std::log10((mic_e[c] + 1e-20) / (res_e[c] + 1e-20)) : 0.0;
        const std::string path = dir + "/mic" + std::to_string(c + 1) + ".wav";
        writeWav(path, wavs[c]);
        report << "mic" << (c + 1) << " lag=" << chosen[c].lag << " taps=" << chosen[c].length
               << " synth_erle=" << chosen[c].erle << " music_erle=" << erle << "\n";
        std::cerr << "музыка mic" << (c + 1) << " erle=" << erle << " дБ  файл " << path << '\n';
    }
    snd_pcm_close(play);
    snd_pcm_close(cap);
    std::cout << "готово " << dir << '\n';
    return 0;
}
