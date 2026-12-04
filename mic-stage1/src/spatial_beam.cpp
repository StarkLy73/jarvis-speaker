// Направление речи и один виртуальный луч поверх четырёх синхронных каналов.
//
// Живой режим listen играет стерео в динамик. В эхоподавление попадают
// левый и правый каналы тех же отсчётов, которые ушли в snd_pcm_writei.
// Луч считается уже по остатку. Команда live по-прежнему без музыки.
//
// Геометрия — квадрат ReSpeaker, сторона 58.298 мм, тот же порядок каналов,
// что в tools/ac108_follow.c. Азимут 0 — ось +x этой геометрии, против часовой
// к +y. Зеркало для светодиодов сюда не подмешано: луч должен смотреть
// туда же, куда смотрит формула задержек.
//
// Оценка — GCC-PHAT 1000–2800 Гц, окно 2×4096 (0.17 с), как на плате.
// Несколько голосов — пики SRP-PHAT по сетке 5°. Наружу один луч,
// delay-and-sum с дробной задержкой. Второй и третий пик только пишутся.
// Тишина и тупой/противоречивый пик луч не двигают.

#include "spsc_ring.hpp"

#include <alsa/asoundlib.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <complex>
#include <csignal>
#include <ctime>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <fstream>
#include <iostream>
#include <sys/file.h>
#include <mutex>
#include <string>
#include <thread>
#include <unistd.h>
#include <vector>

namespace {

constexpr unsigned kRate = 48000;
constexpr int kChannels = 4;
constexpr int kPeriod = 480;
constexpr int kAecFft = 1024;
constexpr int kAecHop = 512;
constexpr int kAecTail = 512;
constexpr double kAecMu = 0.08;
constexpr std::size_t kRefMask = (1U << 18) - 1U;
constexpr int kFft = 4096;
constexpr int kWindow = kFft * 2;
constexpr int kMaxLag = 16;
constexpr int kLagLimitBins = kMaxLag * 2 + 1;
constexpr double kPi = 3.14159265358979323846;
constexpr double kTwoPi = 6.283185307179586;
constexpr double kSpeed = 343.0;
constexpr double kHalf = 0.058298 / 2.0;
constexpr double kFlo = 1000.0;
constexpr double kFhi = 2800.0;
constexpr double kBinKeep = 0.2;
constexpr int kGrid = 72;
constexpr double kSwitchRad = 40.0 * kPi / 180.0;
constexpr double kAgreeRad = 25.0 * kPi / 180.0;

const double kPos[kChannels][2] = {
    {kHalf, kHalf},
    {-kHalf, kHalf},
    {-kHalf, -kHalf},
    {kHalf, -kHalf},
};

const int kPairs[6][2] = {
    {1, 0}, {2, 0}, {3, 0}, {2, 1}, {3, 1}, {3, 2},
};

std::atomic<bool> g_running{true};
std::atomic<bool> g_process_done{false};

void onStop(int) { g_running.store(false); }

void fft(std::complex<double>* a, int n, bool inverse) {
    for (int i = 1, j = 0; i < n; ++i) {
        int bit = n >> 1;
        for (; (j & bit) != 0; bit >>= 1) j ^= bit;
        j ^= bit;
        if (i < j) std::swap(a[i], a[j]);
    }
    for (int len = 2; len <= n; len <<= 1) {
        const double ang = kTwoPi / static_cast<double>(len) * (inverse ? 1.0 : -1.0);
        const std::complex<double> wlen(std::cos(ang), std::sin(ang));
        for (int i = 0; i < n; i += len) {
            std::complex<double> w(1.0, 0.0);
            const int half = len >> 1;
            for (int j = 0; j < half; ++j) {
                const std::complex<double> u = a[i + j];
                const std::complex<double> v = a[i + j + half] * w;
                a[i + j] = u + v;
                a[i + j + half] = u - v;
                w *= wlen;
            }
        }
    }
    if (inverse) {
        const double inv = 1.0 / static_cast<double>(n);
        for (int i = 0; i < n; ++i) a[i] *= inv;
    }
}

double wrapPi(double a) {
    while (a > kPi) a -= kTwoPi;
    while (a < -kPi) a += kTwoPi;
    return a;
}

double wrap360(double deg) {
    deg = std::fmod(deg, 360.0);
    if (deg < 0.0) deg += 360.0;
    return deg;
}

double arrival(int mic, double azimuth) {
    const double ux = std::cos(azimuth);
    const double uy = std::sin(azimuth);
    return -(kPos[mic][0] * ux + kPos[mic][1] * uy) / kSpeed * static_cast<double>(kRate);
}

float sampleAt(const float* x, int n, double idx) {
    if (n <= 1) return 0.0f;
    if (idx <= 0.0) return x[0];
    if (idx >= static_cast<double>(n - 1)) return x[n - 1];
    const int i = static_cast<int>(idx);
    const double f = idx - static_cast<double>(i);
    return static_cast<float>((1.0 - f) * static_cast<double>(x[i]) +
                              f * static_cast<double>(x[i + 1]));
}

double rmsOf(const float* x, int n) {
    if (n <= 0) return 0.0;
    double sum = 0.0;
    for (int i = 0; i < n; ++i) sum += static_cast<double>(x[i]) * x[i];
    return std::sqrt(sum / static_cast<double>(n));
}

double dbOf(double rms) {
    return 20.0 * std::log10(rms + 1e-12);
}

struct DoaResult {
    bool ok{false};
    double azimuth{0.0};
    double confidence{0.0};
    double delays[kChannels]{};
    double lag_err{0.0};
    int voices{0};
    double voice_az[3]{};
    double voice_score[3]{};
};

struct GccAcc {
    std::complex<double> spec[kFft]{};
    int kept{0};
};

class Direction {
public:
    Direction() : time_(static_cast<std::size_t>(kFft), std::complex<double>(0.0, 0.0)) {
        initSpectra();
    }

    DoaResult estimate(const float* const ch[kChannels]) {
        GccAcc acc[6];
        for (int block = 0; block < 2; ++block) {
            for (int c = 0; c < kChannels; ++c) {
                for (int i = 0; i < kFft; ++i) {
                    time_[static_cast<std::size_t>(i)] =
                        std::complex<double>(static_cast<double>(ch[c][block * kFft + i]), 0.0);
                }
                fft(time_.data(), kFft, false);
                std::copy(time_.begin(), time_.end(), spec_[c].begin());
            }
            for (int p = 0; p < 6; ++p) {
                addPair(acc[p], spec_[kPairs[p][0]], spec_[kPairs[p][1]]);
            }
        }

        DoaResult out;
        double lags[6];
        for (int p = 0; p < 6; ++p) lags[p] = lagOf(acc[p]);
        out.delays[0] = 0.0;
        out.delays[1] = lags[0];
        out.delays[2] = lags[1];
        out.delays[3] = lags[2];

        double az = 0.0;
        double err = 0.0;
        const bool fit = fitAzimuth(out.delays, az, err);
        out.lag_err = err;
        bool in_range = true;
        for (int c = 1; c < kChannels; ++c) {
            if (std::fabs(out.delays[c]) > 12.5) in_range = false;
        }

        double scores[kGrid];
        int peaks[kGrid];
        int npeaks = 0;
        double cc[6][kLagLimitBins];
        for (int p = 0; p < 6; ++p) corrOf(acc[p], cc[p]);
        srp(cc, scores, peaks, npeaks);
        out.voices = 0;
        for (int i = 0; i < npeaks && out.voices < 3; ++i) {
            const int k = peaks[i];
            if (out.voices > 0 && scores[k] < 0.72 * scores[peaks[0]]) break;
            bool far = true;
            const double ang = gridAngle(k);
            for (int v = 0; v < out.voices; ++v) {
                if (std::fabs(wrapPi(ang - out.voice_az[v])) < kSwitchRad) far = false;
            }
            if (!far) continue;
            out.voice_az[out.voices] = ang;
            out.voice_score[out.voices] = scores[k];
            ++out.voices;
        }

        const bool agree = out.voices > 0 &&
                           std::fabs(wrapPi(az - out.voice_az[0])) <= (35.0 * kPi / 180.0);
        out.ok = fit && in_range && agree;
        out.azimuth = az;
        if (out.ok) {
            const double conf = 1.0 - err / 2.0;
            out.confidence = std::max(0.0, std::min(1.0, conf));
        }
        return out;
    }

private:
    using Spec = std::vector<std::complex<double>>;

    void addPair(GccAcc& acc, const Spec& a, const Spec& b) {
        double maxmag = 0.0;
        const int klo = static_cast<int>(std::ceil(kFlo * static_cast<double>(kFft) /
                                                   static_cast<double>(kRate)));
        const int khi = static_cast<int>(std::floor(kFhi * static_cast<double>(kFft) /
                                                    static_cast<double>(kRate)));
        for (int k = klo; k <= khi; ++k) {
            const std::complex<double> cross = a[static_cast<std::size_t>(k)] *
                                               std::conj(b[static_cast<std::size_t>(k)]);
            maxmag = std::max(maxmag, std::abs(cross));
        }
        if (maxmag < 1e-8) return;
        const double gate = kBinKeep * maxmag;
        for (int k = klo; k <= khi; ++k) {
            const std::complex<double> cross = a[static_cast<std::size_t>(k)] *
                                               std::conj(b[static_cast<std::size_t>(k)]);
            const double mag = std::abs(cross);
            if (mag < gate) continue;
            const std::complex<double> ph = cross / (mag + 1e-12);
            acc.spec[k] += ph;
            acc.spec[kFft - k] += std::conj(ph);
            ++acc.kept;
        }
    }

    double lagOf(GccAcc& acc) {
        std::copy(acc.spec, acc.spec + kFft, time_.begin());
        fft(time_.data(), kFft, true);
        double seg[kLagLimitBins];
        int best_k = 0;
        double best = -1e300;
        for (int lag = -kMaxLag; lag <= kMaxLag; ++lag) {
            const int idx = lag >= 0 ? lag : kFft + lag;
            const double v = time_[static_cast<std::size_t>(idx)].real();
            seg[lag + kMaxLag] = v;
            if (v > best) {
                best = v;
                best_k = lag + kMaxLag;
            }
        }
        double frac = 0.0;
        if (best_k > 0 && best_k < kLagLimitBins - 1) {
            const double y0 = seg[best_k - 1];
            const double y1 = seg[best_k];
            const double y2 = seg[best_k + 1];
            const double den = y0 - 2.0 * y1 + y2;
            if (den < 0.0) {
                frac = 0.5 * (y0 - y2) / den;
                if (frac > 0.5) frac = 0.5;
                if (frac < -0.5) frac = -0.5;
            }
        }
        return static_cast<double>(best_k - kMaxLag) + frac;
    }

    static bool fitAzimuth(const double delays[kChannels], double& az, double& err) {
        const double scale = static_cast<double>(kRate) / kSpeed;
        double ata00 = 0.0;
        double ata01 = 0.0;
        double ata11 = 0.0;
        double atb0 = 0.0;
        double atb1 = 0.0;
        for (int i = 1; i < kChannels; ++i) {
            if (std::fabs(delays[i]) < 1e-4) continue;
            const double x = -(kPos[i][0] - kPos[0][0]) * scale;
            const double y = -(kPos[i][1] - kPos[0][1]) * scale;
            ata00 += x * x;
            ata01 += x * y;
            ata11 += y * y;
            atb0 += x * delays[i];
            atb1 += y * delays[i];
        }
        if (std::fabs(atb0) + std::fabs(atb1) < 1e-6) return false;
        const double det = ata00 * ata11 - ata01 * ata01;
        if (std::fabs(det) < 1e-9) return false;
        const double ux = (atb0 * ata11 - atb1 * ata01) / det;
        const double uy = (ata00 * atb1 - ata01 * atb0) / det;
        if (std::hypot(ux, uy) < 1e-3) return false;
        double sum = 0.0;
        int n = 0;
        double big = 0.0;
        for (int i = 1; i < kChannels; ++i) {
            const double x = -(kPos[i][0] - kPos[0][0]) * scale;
            const double y = -(kPos[i][1] - kPos[0][1]) * scale;
            const double e = x * ux + y * uy - delays[i];
            big = std::max(big, std::fabs(delays[i]));
            sum += e * e;
            ++n;
        }
        err = n > 0 ? std::sqrt(sum / static_cast<double>(n)) : 0.0;
        if (big < 0.6 || err > 2.0) return false;
        az = std::atan2(uy, ux);
        return true;
    }

    static double gridAngle(int k) {
        return kTwoPi * static_cast<double>(k) / static_cast<double>(kGrid);
    }

    static double gccAt(const double* cc, double lag) {
        const double x = lag + static_cast<double>(kMaxLag);
        if (x <= 0.0) return cc[0];
        if (x >= static_cast<double>(kLagLimitBins - 1)) return cc[kLagLimitBins - 1];
        const int i = static_cast<int>(x);
        const double f = x - static_cast<double>(i);
        return cc[i] * (1.0 - f) + cc[i + 1] * f;
    }

    void srp(const double cc[6][kLagLimitBins], double scores[kGrid], int peaks[kGrid],
             int& npeaks) {
        for (int g = 0; g < kGrid; ++g) {
            const double az = gridAngle(g);
            double d[kChannels];
            for (int c = 0; c < kChannels; ++c) d[c] = arrival(c, az);
            double score = 0.0;
            for (int p = 0; p < 6; ++p) {
                const double lag = d[kPairs[p][0]] - d[kPairs[p][1]];
                score += gccAt(cc[p], lag);
            }
            scores[g] = score;
        }
        npeaks = 0;
        for (int g = 0; g < kGrid; ++g) {
            const int prev = (g + kGrid - 1) % kGrid;
            const int next = (g + 1) % kGrid;
            if (scores[g] >= scores[prev] && scores[g] >= scores[next] && scores[g] > 0.0) {
                peaks[npeaks++] = g;
            }
        }
        std::sort(peaks, peaks + npeaks, [&](int a, int b) { return scores[a] > scores[b]; });
    }

    void corrOf(const GccAcc& acc, double* cc) {
        std::copy(acc.spec, acc.spec + kFft, time_.begin());
        fft(time_.data(), kFft, true);
        for (int lag = -kMaxLag; lag <= kMaxLag; ++lag) {
            const int idx = lag >= 0 ? lag : kFft + lag;
            cc[lag + kMaxLag] = time_[static_cast<std::size_t>(idx)].real();
        }
    }

    std::vector<std::complex<double>> time_;
    std::vector<std::complex<double>> spec_[kChannels];

    void initSpectra() {
        for (int c = 0; c < kChannels; ++c) {
            spec_[c].assign(static_cast<std::size_t>(kFft), std::complex<double>(0.0, 0.0));
        }
    }
};

struct Tracker {
    bool have{false};
    double sux{1.0};
    double suy{0.0};
    double cand{0.0};
    int cand_n{0};
    double noise{0.0};
    bool noise_ready{false};

    double loudness(const float* const ch[kChannels]) {
        double loud = 0.0;
        for (int c = 0; c < kChannels; ++c) loud = std::max(loud, rmsOf(ch[c], kWindow));
        return loud;
    }

    // Как в живом разборе на плате: первое окно — пол, речь должна быть
    // примерно на 12 дБ громче. Комната сама по себе даёт острый пик GCC,
    // поэтому одного направления мало.
    bool voiced(double loud, bool directional) {
        if (!noise_ready) {
            noise = loud;
            noise_ready = true;
            return false;
        }
        if (loud < noise * 2.5) noise = noise * 0.7 + loud * 0.3;
        return directional && loud > 1e-4 && loud > noise * 4.0;
    }

    // Возвращает true, если цель луча изменилась.
    bool steer(const DoaResult& est, bool voice, double& azimuth) {
        if (!voice || !est.ok) {
            cand_n = 0;
            if (!have) return false;
            azimuth = std::atan2(suy, sux);
            return false;
        }
        const double ux = std::cos(est.azimuth);
        const double uy = std::sin(est.azimuth);
        if (!have) {
            sux = ux;
            suy = uy;
            have = true;
            cand_n = 0;
            azimuth = est.azimuth;
            return true;
        }
        const double cur = std::atan2(suy, sux);
        const double jump = std::fabs(wrapPi(est.azimuth - cur));
        if (jump > kSwitchRad) {
            if (cand_n > 0 && std::fabs(wrapPi(est.azimuth - cand)) <= kAgreeRad) {
                ++cand_n;
            } else {
                cand = est.azimuth;
                cand_n = 1;
            }
            if (cand_n >= 2) {
                sux = std::cos(cand);
                suy = std::sin(cand);
                cand_n = 0;
                azimuth = cand;
                return true;
            }
            azimuth = cur;
            return false;
        }
        cand_n = 0;
        sux = sux * 0.35 + ux * 0.65;
        suy = suy * 0.35 + uy * 0.65;
        const double nrm = std::hypot(sux, suy);
        if (nrm < 1e-6) {
            azimuth = cur;
            return false;
        }
        sux /= nrm;
        suy /= nrm;
        azimuth = std::atan2(suy, sux);
        return true;
    }
};

struct Beam {
    static constexpr int kHist = 64;
    float hist[kChannels][kHist]{};
    int write{0};
    int filled{0};
    double delay[kChannels]{};
    double from[kChannels]{};
    double to[kChannels]{};
    int ramp_left{0};
    int ramp_total{1};

    void setTarget(double azimuth) {
        double d[kChannels];
        double dmax = -1e300;
        for (int c = 0; c < kChannels; ++c) {
            d[c] = arrival(c, azimuth);
            dmax = std::max(dmax, d[c]);
        }
        for (int c = 0; c < kChannels; ++c) {
            from[c] = delay[c];
            to[c] = dmax - d[c];
        }
        ramp_total = kPeriod;
        ramp_left = kPeriod;
    }

    float push(const float frame[kChannels]) {
        for (int c = 0; c < kChannels; ++c) hist[c][write] = frame[c];
        write = (write + 1) % kHist;
        if (filled < kHist) ++filled;
        if (ramp_left > 0) {
            const double done =
                1.0 - static_cast<double>(ramp_left) / static_cast<double>(ramp_total);
            for (int c = 0; c < kChannels; ++c) {
                delay[c] = from[c] + (to[c] - from[c]) * done;
            }
            --ramp_left;
            if (ramp_left == 0) {
                for (int c = 0; c < kChannels; ++c) delay[c] = to[c];
            }
        }
        if (filled < 4) return 0.0f;
        double acc = 0.0;
        for (int c = 0; c < kChannels; ++c) acc += static_cast<double>(read(c, delay[c]));
        return static_cast<float>(acc / static_cast<double>(kChannels));
    }

    float read(int c, double samples_back) const {
        double x = samples_back;
        if (x < 0.0) x = 0.0;
        const double limit = static_cast<double>(std::min(filled, kHist) - 2);
        if (x > limit) x = std::max(0.0, limit);
        const int i0 = static_cast<int>(x);
        const double f = x - static_cast<double>(i0);
        return static_cast<float>((1.0 - f) * static_cast<double>(older(c, i0)) +
                                  f * static_cast<double>(older(c, i0 + 1)));
    }

    float older(int c, int back) const {
        int idx = write - 1 - back;
        while (idx < 0) idx += kHist;
        return hist[c][idx];
    }
};

struct Hpf {
    float a{0.0f};
    float z[kChannels]{};
    float prev[kChannels]{};

    Hpf() : a(static_cast<float>(std::exp(-kTwoPi * 80.0 / static_cast<double>(kRate)))) {}

    void process(float frame[kChannels]) {
        for (int c = 0; c < kChannels; ++c) {
            z[c] = a * (z[c] + frame[c] - prev[c]);
            prev[c] = frame[c];
            frame[c] = z[c];
        }
    }
};

int16_t toS16(float x) {
    const double scaled = static_cast<double>(x) * 32768.0;
    if (scaled >= 32767.0) return 32767;
    if (scaled <= -32768.0) return -32768;
    return static_cast<int16_t>(std::lround(scaled));
}

bool writeWavHeader(std::ofstream& out, uint16_t channels, uint16_t bits, uint32_t data_bytes) {
    const uint32_t rate = kRate;
    const uint32_t byte_rate = rate * channels * (bits / 8U);
    const uint16_t align = static_cast<uint16_t>(channels * (bits / 8U));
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

uint32_t readU32(const char* p) {
    uint32_t v = 0;
    std::memcpy(&v, p, 4);
    return v;
}

uint16_t readU16(const char* p) {
    uint16_t v = 0;
    std::memcpy(&v, p, 2);
    return v;
}

bool loadWav(const std::string& path, std::vector<float>& interleaved, int& channels, int& rate,
             int& bits) {
    std::ifstream in(path, std::ios::binary);
    if (!in) return false;
    std::vector<char> file((std::istreambuf_iterator<char>(in)), std::istreambuf_iterator<char>());
    if (file.size() < 44) return false;
    if (std::memcmp(file.data(), "RIFF", 4) != 0 || std::memcmp(file.data() + 8, "WAVE", 4) != 0) {
        return false;
    }
    channels = 0;
    rate = 0;
    bits = 0;
    const char* data = nullptr;
    uint32_t data_bytes = 0;
    std::size_t off = 12;
    while (off + 8 <= file.size()) {
        const char* chunk = file.data() + off;
        const uint32_t size = readU32(chunk + 4);
        const char* body = chunk + 8;
        if (off + 8 + size > file.size()) return false;
        if (std::memcmp(chunk, "fmt ", 4) == 0) {
            if (size < 16 || readU16(body) != 1) return false;
            channels = static_cast<int>(readU16(body + 2));
            rate = static_cast<int>(readU32(body + 4));
            bits = static_cast<int>(readU16(body + 14));
        } else if (std::memcmp(chunk, "data", 4) == 0) {
            data = body;
            data_bytes = size;
        }
        off += 8 + size + (size & 1U);
    }
    if (data == nullptr || channels != kChannels || rate != static_cast<int>(kRate)) return false;
    if (bits != 16 && bits != 32) return false;
    const int bytes = bits / 8;
    const std::size_t frames = data_bytes / static_cast<std::size_t>(bytes * channels);
    interleaved.resize(frames * static_cast<std::size_t>(channels));
    for (std::size_t i = 0; i < frames * static_cast<std::size_t>(channels); ++i) {
        const char* p = data + i * static_cast<std::size_t>(bytes);
        if (bits == 16) {
            int16_t s = 0;
            std::memcpy(&s, p, 2);
            interleaved[i] = static_cast<float>(s) / 32768.0f;
        } else {
            int32_t s = 0;
            std::memcpy(&s, p, 4);
            interleaved[i] = static_cast<float>(static_cast<double>(s) / 2147483648.0);
        }
    }
    return true;
}

struct Stream {
    Direction dir;
    Tracker tracker;
    Beam beam;
    Hpf hpf;
    float mem[kChannels][kWindow]{};
    int mem_pos{0};
    int mem_fill{0};
    int since{0};
    double azimuth{0.0};
    bool steered{false};
    uint64_t samples{0};
    double beam_energy{0.0};
    double mic_energy{0.0};
    int energy_n{0};

    Stream() = default;

    void snapshot(float* dst[kChannels], std::vector<float>& storage) {
        storage.resize(static_cast<std::size_t>(kChannels * kWindow));
        for (int c = 0; c < kChannels; ++c) {
            dst[c] = storage.data() + static_cast<std::size_t>(c * kWindow);
            for (int i = 0; i < kWindow; ++i) {
                const int idx = (mem_pos + i) % kWindow;
                dst[c][i] = mem[c][idx];
            }
        }
    }

    struct Event {
        double t{0.0};
        int voiced{0};
        int ok{0};
        int moved{0};
        double az{0.0};
        double conf{0.0};
        int voices{0};
        double voice_az[3]{};
        double lags[3]{};
        double beam_db{-100.0};
        double mic_db{-100.0};
    };

    bool push(const float raw[kChannels], float& y, Event& ev, bool& have_event) {
        float frame[kChannels];
        for (int c = 0; c < kChannels; ++c) frame[c] = raw[c];
        hpf.process(frame);
        for (int c = 0; c < kChannels; ++c) mem[c][mem_pos] = frame[c];
        mem_pos = (mem_pos + 1) % kWindow;
        if (mem_fill < kWindow) ++mem_fill;
        ++since;
        ++samples;
        y = beam.push(frame);
        beam_energy += static_cast<double>(y) * y;
        mic_energy += static_cast<double>(frame[0]) * frame[0];
        ++energy_n;
        have_event = false;
        if (mem_fill < kWindow || since < kFft) return true;
        since = 0;
        std::vector<float> storage;
        float* ch[kChannels];
        snapshot(ch, storage);
        const double loud = tracker.loudness(ch);
        const DoaResult est = dir.estimate(ch);
        const bool voice = tracker.voiced(loud, est.ok && est.confidence >= 0.45);
        double az = azimuth;
        const bool moved = tracker.steer(est, voice, az);
        if (tracker.have && (moved || !steered)) {
            azimuth = az;
            beam.setTarget(azimuth);
            steered = true;
        } else if (tracker.have) {
            azimuth = az;
        }
        ev.t = static_cast<double>(samples) / static_cast<double>(kRate);
        ev.voiced = voice ? 1 : 0;
        ev.ok = est.ok ? 1 : 0;
        ev.moved = moved ? 1 : 0;
        ev.az = tracker.have ? wrap360(azimuth * 180.0 / kPi) : -1.0;
        ev.conf = est.confidence;
        ev.voices = est.voices;
        for (int v = 0; v < 3; ++v) {
            ev.voice_az[v] = v < est.voices ? wrap360(est.voice_az[v] * 180.0 / kPi) : -1.0;
        }
        ev.lags[0] = est.delays[1];
        ev.lags[1] = est.delays[2];
        ev.lags[2] = est.delays[3];
        ev.beam_db = dbOf(std::sqrt(beam_energy / std::max(1, energy_n)));
        ev.mic_db = dbOf(std::sqrt(mic_energy / std::max(1, energy_n)));
        beam_energy = 0.0;
        mic_energy = 0.0;
        energy_n = 0;
        have_event = true;
        return true;
    }
};

void plant(std::vector<float>& src, int n, uint32_t seed) {
    uint32_t s = seed;
    src.resize(static_cast<std::size_t>(n));
    for (int i = 0; i < n; ++i) {
        s = s * 1664525u + 1013904223u;
        const double u = static_cast<double>(s >> 8) / static_cast<double>(1 << 24) * 2.0 - 1.0;
        src[static_cast<std::size_t>(i)] = static_cast<float>(u);
    }
}

void renderWave(const std::vector<float>& src, double azimuth, float gain, float* ch[kChannels],
                int n, int guard) {
    for (int c = 0; c < kChannels; ++c) {
        const double d = arrival(c, azimuth);
        for (int i = 0; i < n; ++i) {
            const double idx = static_cast<double>(i + guard) - d;
            ch[c][i] += gain * sampleAt(src.data(), static_cast<int>(src.size()), idx);
        }
    }
}

int selftest() {
    Direction dir;
    constexpr int kGuard = 64;
    constexpr int kN = kWindow;
    std::vector<float> src;
    plant(src, kN + kGuard * 2, 0x4a525653u);
    const double angles[] = {0.0, 30.0, 90.0, 135.0, 180.0, 225.0, 270.0, 315.0};
    int failed = 0;
    std::cout << "selftest GCC-PHAT / SRP, допуск 8°\n";
    for (double deg : angles) {
        std::vector<float> storage(static_cast<std::size_t>(kChannels * kN), 0.0f);
        float* ch[kChannels];
        for (int c = 0; c < kChannels; ++c) {
            ch[c] = storage.data() + static_cast<std::size_t>(c * kN);
        }
        renderWave(src, deg * kPi / 180.0, 0.2f, ch, kN, kGuard);
        const DoaResult est = dir.estimate(ch);
        const double got = est.ok ? wrap360(est.azimuth * 180.0 / kPi) : -1.0;
        const double err = est.ok ? std::fabs(wrapPi((got - deg) * kPi / 180.0)) * 180.0 / kPi : 999.0;
        const double srp = est.voices > 0 ? wrap360(est.voice_az[0] * 180.0 / kPi) : -1.0;
        const double srp_err =
            est.voices > 0 ? std::fabs(wrapPi((srp - deg) * kPi / 180.0)) * 180.0 / kPi : 999.0;
        const bool pass = est.ok && err <= 8.0 && srp_err <= 8.0;
        if (!pass) ++failed;
        std::cout << (pass ? "ok  " : "FAIL") << "  цель " << deg << "°  оценка " << got
                  << "°  ошибка " << err << "°  srp " << srp << "°  conf " << est.confidence
                  << "  задержки " << est.delays[1] << " " << est.delays[2] << " " << est.delays[3]
                  << '\n';
    }

    {
        std::vector<float> storage(static_cast<std::size_t>(kChannels * kN), 0.0f);
        float* ch[kChannels];
        for (int c = 0; c < kChannels; ++c) {
            ch[c] = storage.data() + static_cast<std::size_t>(c * kN);
        }
        renderWave(src, 20.0 * kPi / 180.0, 0.25f, ch, kN, kGuard);
        std::vector<float> src2;
        plant(src2, kN + kGuard * 2, 0x0b0eafu);
        renderWave(src2, 200.0 * kPi / 180.0, 0.08f, ch, kN, kGuard);
        const DoaResult est = dir.estimate(ch);
        const double got = est.ok ? wrap360(est.azimuth * 180.0 / kPi) : -1.0;
        const double err = est.ok ? std::fabs(wrapPi((got - 20.0) * kPi / 180.0)) * 180.0 / kPi : 999.0;
        const bool pass = est.ok && err <= 20.0;
        if (!pass) ++failed;
        std::cout << (pass ? "ok  " : "FAIL") << "  два источника, громкий 20°, оценка " << got
                  << "°  голосов " << est.voices;
        for (int v = 0; v < est.voices; ++v) {
            std::cout << "  " << wrap360(est.voice_az[v] * 180.0 / kPi) << "°";
        }
        std::cout << '\n';
    }

    {
        constexpr int kTone = kRate / 5;
        std::vector<float> tone(static_cast<std::size_t>(kTone + 128), 0.0f);
        for (int i = 0; i < kTone + 128; ++i) {
            tone[static_cast<std::size_t>(i)] =
                static_cast<float>(0.2 * std::sin(kTwoPi * 2000.0 * static_cast<double>(i) /
                                                  static_cast<double>(kRate)));
        }
        std::vector<float> storage(static_cast<std::size_t>(kChannels * kTone), 0.0f);
        float* ch[kChannels];
        for (int c = 0; c < kChannels; ++c) {
            ch[c] = storage.data() + static_cast<std::size_t>(c * kTone);
        }
        const double az = 90.0 * kPi / 180.0;
        renderWave(tone, az, 1.0f, ch, kTone, 64);
        auto energyAt = [&](double steer) {
            Beam beam;
            beam.setTarget(steer);
            double sum = 0.0;
            int n = 0;
            for (int i = 0; i < kTone; ++i) {
                float frame[kChannels];
                for (int c = 0; c < kChannels; ++c) frame[c] = ch[c][i];
                const float y = beam.push(frame);
                if (i > kPeriod) {
                    sum += static_cast<double>(y) * y;
                    ++n;
                }
            }
            return sum / static_cast<double>(std::max(1, n));
        };
        const double on = energyAt(az);
        const double off = energyAt(az + kPi);
        const double ratio = on / (off + 1e-18);
        const bool pass = ratio >= 1.5;
        if (!pass) ++failed;
        std::cout << (pass ? "ok  " : "FAIL") << "  луч 2 кГц, свой/противоположный = " << ratio
                  << '\n';
    }

    if (failed != 0) {
        std::cout << "selftest: " << failed << " не сошлось\n";
        return 1;
    }
    std::cout << "selftest: сошлось\n";
    return 0;
}

struct CapBlock {
    int32_t samples[kPeriod * kChannels];
    int64_t time_ns{0};
};

struct BeamBlock {
    int16_t samples[kPeriod];
    int frames{0};
};

struct SideBlock {
    int16_t residual[kPeriod * kChannels];
    int frames{0};
};

struct AecNote {
    double t{0.0};
    int locked{0};
    int64_t acoustic{0};
    double corr{0.0};
    double corr_l{0.0};
    double corr_r{0.0};
    double erle{0.0};
};

struct SharedEvent {
    Stream::Event ev;
};

// Кольцо APA102. Индекс 0 — верх, дальше по часовой, если смотреть сверху.
// Математический азимут на этой плате зеркалится, поворачивается на 180°
// и сдвигается на 90° против часовой — после этого сектор лежит на радиусе
// к источнику. Та же формула, что в tools/ac108_follow.c.
class Ring {
public:
    bool open() {
        lock_fd_ = ::open("/tmp/jarvis-led.lock", O_CREAT | O_RDWR, 0644);
        if (lock_fd_ < 0 || ::flock(lock_fd_, LOCK_EX | LOCK_NB) < 0) {
            std::cerr << "Кольцо уже занято другой программой, сектор не трогаю\n";
            if (lock_fd_ >= 0) {
                ::close(lock_fd_);
                lock_fd_ = -1;
            }
            return false;
        }
        const int power = std::system(
            "pinctrl set 5 op dh >/dev/null 2>&1 || raspi-gpio set 5 op dh >/dev/null 2>&1");
        if (power != 0) std::cerr << "Питание кольца GPIO5 не подтвердилось\n";
        spi_ = ::open("/dev/spidev0.0", O_WRONLY);
        if (spi_ < 0) {
            std::cerr << "Кольцо не открылось: /dev/spidev0.0\n";
            ::flock(lock_fd_, LOCK_UN);
            ::close(lock_fd_);
            lock_fd_ = -1;
            return false;
        }
        off();
        return true;
    }

    void off() { paint(nullptr); }

    void close() {
        if (spi_ >= 0) {
            off();
            ::close(spi_);
            spi_ = -1;
        }
        if (lock_fd_ >= 0) {
            ::flock(lock_fd_, LOCK_UN);
            ::close(lock_fd_);
            lock_fd_ = -1;
        }
    }

    // deg — азимут геометрии микрофонов, 0…360. Отрицательный гасит кольцо.
    void showMathDeg(double deg) {
        if (spi_ < 0 || deg < 0.0) return;
        const double az = kPi - deg * kPi / 180.0 + kPi / 2.0;
        int px[12][3] = {};
        sector(az, px);
        paint(px);
    }

private:
    static double wrapN(double x, double n) {
        double m = std::fmod(x, n);
        if (m < 0.0) m += n;
        return m;
    }

    static void sector(double az, int px[12][3]) {
        constexpr int n = 12;
        const double step = kTwoPi / static_cast<double>(n);
        const double frac = wrapN((kPi / 2.0 - az) / step, static_cast<double>(n));
        const int center = static_cast<int>(std::floor(frac + 0.5)) % n;
        const double delta = wrapN(frac - static_cast<double>(center) + static_cast<double>(n) / 2.0,
                                   static_cast<double>(n)) -
                             static_cast<double>(n) / 2.0;
        if (std::fabs(delta) >= 0.35) {
            const int other = (center + (delta > 0.0 ? 1 : -1) + n) % n;
            const double near = std::max(1e-6, 1.0 - std::fabs(delta));
            const double far = std::fabs(delta);
            const double m = std::max(near, far);
            px[center][1] = static_cast<int>(190.0 * near / m);
            px[center][2] = static_cast<int>(255.0 * near / m);
            px[other][1] = static_cast<int>(190.0 * far / m);
            px[other][2] = static_cast<int>(255.0 * far / m);
            return;
        }
        px[center][1] = 190;
        px[center][2] = 255;
        px[(center + n - 1) % n][1] = 76;
        px[(center + n - 1) % n][2] = 102;
        px[(center + 1) % n][1] = 76;
        px[(center + 1) % n][2] = 102;
    }

    void paint(const int (*px)[3]) {
        if (spi_ < 0) return;
        uint8_t buf[4 + 12 * 4 + 8];
        std::memset(buf, 0, 4);
        int n = 4;
        const int bright = px == nullptr ? 1 : 24;
        for (int i = 0; i < 12; ++i) {
            buf[n++] = static_cast<uint8_t>(0xE0 | bright);
            if (px == nullptr) {
                buf[n++] = 0;
                buf[n++] = 0;
                buf[n++] = 0;
            } else {
                buf[n++] = static_cast<uint8_t>(px[i][2]);
                buf[n++] = static_cast<uint8_t>(px[i][1]);
                buf[n++] = static_cast<uint8_t>(px[i][0]);
            }
        }
        std::memset(buf + n, 0xFF, 8);
        if (::write(spi_, buf, sizeof buf) < 0) {
            std::cerr << "SPI кольца: запись не прошла\n";
        }
    }

    int spi_{-1};
    int lock_fd_{-1};
};

Ring g_ring;

// Сектор только у принятого голоса. Пик музыки и комнаты кольцо не зажигает.
// Два окна подряд должны сойтись в пределах 30°, иначе сектор не прыгает.
class LedAim {
public:
    void onEvent(const Stream::Event& e) {
        if (e.voiced == 0 || e.az < 0.0) {
            if (lit_) {
                lit_ = false;
                armed_ = false;
                g_ring.off();
                std::cerr << "светодиод погашен\n";
            }
            return;
        }
        const double deg = e.az;
        const double jump = std::fabs(wrapPi((deg - cand_) * kPi / 180.0)) * 180.0 / kPi;
        if (!armed_ || jump > 30.0) {
            cand_ = deg;
            hits_ = 1;
            armed_ = true;
        } else {
            ++hits_;
        }
        if (hits_ < 2 && !lit_) return;
        if (!lit_) {
            shown_ = cand_;
            lit_ = true;
        } else {
            const double a = shown_ * kPi / 180.0;
            const double b = cand_ * kPi / 180.0;
            const double ux = 0.4 * std::cos(a) + 0.6 * std::cos(b);
            const double uy = 0.4 * std::sin(a) + 0.6 * std::sin(b);
            shown_ = wrap360(std::atan2(uy, ux) * 180.0 / kPi);
        }
        g_ring.showMathDeg(shown_);
        const double moved = std::fabs(wrapPi((shown_ - printed_) * kPi / 180.0)) * 180.0 / kPi;
        if (!reported_ || moved >= 8.0) {
            std::cerr << "светодиод " << shown_ << "°\n";
            printed_ = shown_;
            reported_ = true;
        }
    }

private:
    bool armed_{false};
    bool lit_{false};
    bool reported_{false};
    int hits_{0};
    double cand_{0.0};
    double shown_{0.0};
    double printed_{0.0};
};

LedAim g_led;

SpscRing<CapBlock, 32> g_cap;
SpscRing<BeamBlock, 32> g_beam;
SpscRing<SharedEvent, 64> g_events;
SpscRing<SideBlock, 32> g_side;
SpscRing<AecNote, 64> g_aec_notes;
std::atomic<bool> g_side_enabled{false};
std::atomic<uint64_t> g_drops{0};

int64_t monotonicNs() {
    timespec ts{};
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return static_cast<int64_t>(ts.tv_sec) * 1000000000LL + ts.tv_nsec;
}

void captureThread(snd_pcm_t* pcm) {
    CapBlock block{};
    while (g_running.load(std::memory_order_relaxed)) {
        int filled = 0;
        while (filled < kPeriod && g_running.load(std::memory_order_relaxed)) {
            const int rc = static_cast<int>(snd_pcm_readi(
                pcm, block.samples + filled * kChannels,
                static_cast<snd_pcm_uframes_t>(kPeriod - filled)));
            if (rc == -EAGAIN || rc == 0) {
                snd_pcm_wait(pcm, 50);
                continue;
            }
            if (rc == -EPIPE) {
                snd_pcm_prepare(pcm);
                continue;
            }
            if (rc < 0) {
                g_running.store(false);
                return;
            }
            filled += rc;
        }
        if (filled < kPeriod) break;
        block.time_ns = monotonicNs() -
                        static_cast<int64_t>(kPeriod) * 1000000000LL / static_cast<int64_t>(kRate);
        if (!g_cap.push(block)) g_drops.fetch_add(1, std::memory_order_relaxed);
    }
}

void processLive(int max_samples) {
    Stream stream;
    CapBlock block{};
    BeamBlock out{};
    int out_n = 0;
    int seen = 0;
    const bool forever = max_samples <= 0;
    while (g_running.load(std::memory_order_relaxed) && (forever || seen < max_samples)) {
        if (!g_cap.pop(block)) {
            std::this_thread::sleep_for(std::chrono::milliseconds(2));
            continue;
        }
        for (int i = 0; i < kPeriod; ++i) {
            float raw[kChannels];
            for (int c = 0; c < kChannels; ++c) {
                raw[c] = static_cast<float>(
                    static_cast<double>(block.samples[i * kChannels + c]) / 2147483648.0);
            }
            float y = 0.0f;
            Stream::Event ev;
            bool have = false;
            stream.push(raw, y, ev, have);
            out.samples[out_n++] = toS16(y);
            if (have) {
                SharedEvent boxed;
                boxed.ev = ev;
                g_events.push(boxed);
            }
            if (out_n == kPeriod) {
                out.frames = out_n;
                if (!g_beam.push(out)) g_drops.fetch_add(1, std::memory_order_relaxed);
                out_n = 0;
            }
            ++seen;
            if (!forever && seen >= max_samples) break;
        }
    }
    if (out_n > 0) {
        out.frames = out_n;
        g_beam.push(out);
    }
    g_process_done.store(true, std::memory_order_release);
}

void writerThread(const std::string& dir, std::atomic<uint32_t>& wav_bytes) {
    std::ofstream wav(dir + "/beam.wav", std::ios::binary | std::ios::trunc);
    std::ofstream csv(dir + "/doa.csv", std::ios::trunc);
    if (!wav || !csv) {
        std::cerr << "Не открыть " << dir << '\n';
        g_running.store(false);
        return;
    }
    writeWavHeader(wav, 1, 16, 0);
    csv << "t_s,voiced,ok,moved,azimuth_deg,confidence,voices,az0,az1,az2,lag1,lag2,lag3,beam_db,mic_db\n";
    csv.flush();
    std::ofstream residual;
    std::ofstream aec;
    uint32_t residual_bytes = 0;
    if (g_side_enabled.load(std::memory_order_acquire)) {
        residual.open(dir + "/residual.wav", std::ios::binary | std::ios::trunc);
        aec.open(dir + "/aec.csv", std::ios::trunc);
        if (!residual || !aec) {
            std::cerr << "Не открыть остаток эха\n";
            g_running.store(false);
            return;
        }
        writeWavHeader(residual, static_cast<uint16_t>(kChannels), 16, 0);
        aec << "t_s,locked,acoustic,corr,corr_l,corr_r,erle\n";
        aec.flush();
    }
    auto writeBeam = [&](const BeamBlock& block) {
        wav.write(reinterpret_cast<const char*>(block.samples),
                  static_cast<std::streamsize>(block.frames * static_cast<int>(sizeof(int16_t))));
        wav_bytes.fetch_add(static_cast<uint32_t>(block.frames * 2), std::memory_order_relaxed);
    };
    auto writeEvent = [&](const SharedEvent& boxed) {
        const Stream::Event& e = boxed.ev;
        csv << e.t << ',' << e.voiced << ',' << e.ok << ',' << e.moved << ',' << e.az << ','
            << e.conf << ',' << e.voices << ',' << e.voice_az[0] << ',' << e.voice_az[1] << ','
            << e.voice_az[2] << ',' << e.lags[0] << ',' << e.lags[1] << ',' << e.lags[2] << ','
            << e.beam_db << ',' << e.mic_db << '\n';
        csv.flush();
        std::cerr << "t=" << e.t << " voiced=" << e.voiced << " az=" << e.az << " conf=" << e.conf
                  << " voices=" << e.voices << " az0=" << e.voice_az[0] << " az1=" << e.voice_az[1]
                  << '\n';
        g_led.onEvent(e);
    };
    auto writeSide = [&](const SideBlock& block) {
        residual.write(reinterpret_cast<const char*>(block.residual),
                       static_cast<std::streamsize>(block.frames * kChannels *
                                                   static_cast<int>(sizeof(int16_t))));
        residual_bytes += static_cast<uint32_t>(block.frames * kChannels * 2);
    };
    auto writeAec = [&](const AecNote& note) {
        aec << note.t << ',' << note.locked << ',' << note.acoustic << ',' << note.corr << ','
            << note.corr_l << ',' << note.corr_r << ',' << note.erle << '\n';
        aec.flush();
        std::cerr << "эхо locked=" << note.locked << " acoustic=" << note.acoustic
                  << " corr=" << note.corr << " cl=" << note.corr_l << " cr=" << note.corr_r
                  << " erle=" << note.erle << '\n';
    };
    while (true) {
        BeamBlock block{};
        SharedEvent ev{};
        SideBlock side{};
        AecNote note{};
        bool progress = false;
        if (g_beam.pop(block)) {
            writeBeam(block);
            progress = true;
        }
        if (g_events.pop(ev)) {
            writeEvent(ev);
            progress = true;
        }
        if (residual && g_side.pop(side)) {
            writeSide(side);
            progress = true;
        }
        if (aec && g_aec_notes.pop(note)) {
            writeAec(note);
            progress = true;
        }
        if (progress) continue;
        if (!g_process_done.load(std::memory_order_acquire)) {
            std::this_thread::sleep_for(std::chrono::milliseconds(2));
            continue;
        }
        bool drained = false;
        if (g_beam.pop(block)) {
            writeBeam(block);
            drained = true;
        }
        if (g_events.pop(ev)) {
            writeEvent(ev);
            drained = true;
        }
        if (residual && g_side.pop(side)) {
            writeSide(side);
            drained = true;
        }
        if (aec && g_aec_notes.pop(note)) {
            writeAec(note);
            drained = true;
        }
        if (!drained) break;
    }
    writeWavHeader(wav, 1, 16, wav_bytes.load());
    wav.flush();
    csv.flush();
    if (residual) {
        writeWavHeader(residual, static_cast<uint16_t>(kChannels), 16, residual_bytes);
        residual.flush();
        aec.flush();
    }
}

int runWav(const std::string& path, const std::string& dir) {
    std::vector<float> interleaved;
    int channels = 0;
    int rate = 0;
    int bits = 0;
    if (!loadWav(path, interleaved, channels, rate, bits)) {
        std::cerr << "Нужен WAV 48 кГц, 4 канала, s16 или s32: " << path << '\n';
        return 1;
    }
    const std::size_t frames = interleaved.size() / static_cast<std::size_t>(kChannels);
    std::ofstream wav(dir + "/beam.wav", std::ios::binary | std::ios::trunc);
    std::ofstream csv(dir + "/doa.csv", std::ios::trunc);
    if (!wav || !csv) {
        std::cerr << "Не открыть " << dir << '\n';
        return 1;
    }
    writeWavHeader(wav, 1, 16, 0);
    csv << "t_s,voiced,ok,moved,azimuth_deg,confidence,voices,az0,az1,az2,lag1,lag2,lag3,beam_db,mic_db\n";
    Stream stream;
    uint32_t bytes = 0;
    for (std::size_t i = 0; i < frames; ++i) {
        float raw[kChannels];
        for (int c = 0; c < kChannels; ++c) {
            raw[c] = interleaved[i * static_cast<std::size_t>(kChannels) + static_cast<std::size_t>(c)];
        }
        float y = 0.0f;
        Stream::Event ev;
        bool have = false;
        stream.push(raw, y, ev, have);
        const int16_t s = toS16(y);
        wav.write(reinterpret_cast<const char*>(&s), sizeof(s));
        bytes += 2;
        if (have) {
            csv << ev.t << ',' << ev.voiced << ',' << ev.ok << ',' << ev.moved << ',' << ev.az << ','
                << ev.conf << ',' << ev.voices << ',' << ev.voice_az[0] << ',' << ev.voice_az[1]
                << ',' << ev.voice_az[2] << ',' << ev.lags[0] << ',' << ev.lags[1] << ','
                << ev.lags[2] << ',' << ev.beam_db << ',' << ev.mic_db << '\n';
        }
    }
    writeWavHeader(wav, 1, 16, bytes);
    std::cout << "кадров " << frames << "  луч " << dir << "/beam.wav  " << dir << "/doa.csv\n";
    return 0;
}

bool configureCapture(snd_pcm_t* pcm) {
    snd_pcm_hw_params_t* hw = nullptr;
    snd_pcm_hw_params_alloca(&hw);
    if (snd_pcm_hw_params_any(pcm, hw) < 0) return false;
    if (snd_pcm_hw_params_set_access(pcm, hw, SND_PCM_ACCESS_RW_INTERLEAVED) < 0) return false;
    if (snd_pcm_hw_params_set_format(pcm, hw, SND_PCM_FORMAT_S32_LE) < 0) return false;
    if (snd_pcm_hw_params_set_channels(pcm, hw, static_cast<unsigned>(kChannels)) < 0) return false;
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

int runLive(const std::string& device, int seconds, const std::string& dir) {
    snd_pcm_t* pcm = nullptr;
    if (snd_pcm_open(&pcm, device.c_str(), SND_PCM_STREAM_CAPTURE, 0) < 0) {
        std::cerr << "Не открыть захват " << device << '\n';
        return 1;
    }
    if (!configureCapture(pcm)) {
        std::cerr << "ALSA не приняла 48 кГц / 4 канала / S32\n";
        snd_pcm_close(pcm);
        return 1;
    }
    std::signal(SIGINT, onStop);
    std::signal(SIGTERM, onStop);
    if (!g_ring.open()) std::cerr << "Сектор на кольце недоступен, угол всё равно пишется\n";
    std::atomic<uint32_t> wav_bytes{0};
    std::thread writer(writerThread, dir, std::ref(wav_bytes));
    std::thread cap(captureThread, pcm);
    processLive(seconds > 0 ? seconds * static_cast<int>(kRate) : 0);
    g_running.store(false);
    cap.join();
    writer.join();
    g_ring.close();
    snd_pcm_close(pcm);
    std::cout << "кадров примерно " << seconds * static_cast<int>(kRate) << "  потери "
              << g_drops.load() << "  луч " << dir << "/beam.wav\n";
    return 0;
}

struct PlayRef {
    float ring[2][kRefMask + 1U]{};
    std::atomic<int64_t> written{0};
    std::atomic<int64_t> acoustic{0};
    std::atomic<int> locked{0};
    std::atomic<uint64_t> xruns{0};
    std::mutex mu;
    int64_t snap_time{0};
    int64_t snap_dac{0};

    void push(const float* left, const float* right, int count, int64_t dac_frame, int64_t time_ns) {
        const int64_t base = written.load(std::memory_order_relaxed);
        for (int i = 0; i < count; ++i) {
            const std::size_t at = static_cast<std::size_t>(base + i) & kRefMask;
            ring[0][at] = left[i];
            ring[1][at] = right[i];
        }
        written.store(base + count, std::memory_order_release);
        std::lock_guard<std::mutex> guard(mu);
        snap_time = time_ns;
        snap_dac = dac_frame;
    }

    int64_t dacAt(int64_t time_ns) {
        std::lock_guard<std::mutex> lock(mu);
        if (snap_time == 0) return -1;
        const double seconds = static_cast<double>(time_ns - snap_time) / 1e9;
        return snap_dac + static_cast<int64_t>(std::llround(seconds * static_cast<double>(kRate)));
    }

    bool gather(int64_t src, float* left, float* right, int count) const {
        const int64_t have = written.load(std::memory_order_acquire);
        if (src < 0 || count <= 0 || src + count > have) return false;
        if (have - src > static_cast<int64_t>(kRefMask)) return false;
        for (int i = 0; i < count; ++i) {
            const std::size_t at = static_cast<std::size_t>(src + i) & kRefMask;
            if (left != nullptr) left[i] = ring[0][at];
            if (right != nullptr) right[i] = ring[1][at];
        }
        return true;
    }
};

PlayRef g_play;

double aecEnergy(const float* p, int n) {
    double sum = 0.0;
    for (int i = 0; i < n; ++i) sum += static_cast<double>(p[i]) * p[i];
    return sum;
}

double aecCorr(const float* a, const float* b, int n) {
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

struct EchoBank {
    std::complex<double> Wl[kChannels][kAecFft]{};
    std::complex<double> Wr[kChannels][kAecFft]{};
    double Pl[kAecFft]{};
    double Pr[kAecFft]{};
    float prev_l[kAecTail]{};
    float prev_r[kAecTail]{};

    void spectrum(const float* prev, const float* hop, std::complex<double>* X) {
        for (int i = 0; i < kAecTail; ++i) X[i] = std::complex<double>(prev[i], 0.0);
        for (int i = 0; i < kAecHop; ++i) X[kAecTail + i] = std::complex<double>(hop[i], 0.0);
        fft(X, kAecFft, false);
    }

    void constrain(std::complex<double>* G) {
        fft(G, kAecFft, true);
        for (int i = kAecTail; i < kAecFft; ++i) G[i] = std::complex<double>(0.0, 0.0);
        fft(G, kAecFft, false);
    }

    void process(const float mic[][kAecHop], const float* ref_l, const float* ref_r,
                 float out[][kAecHop], bool adapt) {
        std::complex<double> X[kAecFft];
        std::complex<double> R[kAecFft];
        spectrum(prev_l, ref_l, X);
        spectrum(prev_r, ref_r, R);
        std::copy(ref_l, ref_l + kAecHop, prev_l);
        std::copy(ref_r, ref_r + kAecHop, prev_r);
        const bool ref_active = aecEnergy(ref_l, kAecHop) + aecEnergy(ref_r, kAecHop) >
                                static_cast<double>(kAecHop) * 1e-8;
        double peak = 0.0;
        for (int k = 0; k < kAecFft; ++k) {
            Pl[k] = 0.9 * Pl[k] + 0.1 * std::norm(X[k]);
            Pr[k] = 0.9 * Pr[k] + 0.1 * std::norm(R[k]);
            peak = std::max(peak, Pl[k] + Pr[k]);
        }
        const double gate = std::max(1e-3 * peak, 1e-6);
        const double floor = 0.02 * peak + 1e-4;
        for (int ch = 0; ch < kChannels; ++ch) {
            std::complex<double> Y[kAecFft];
            for (int k = 0; k < kAecFft; ++k) Y[k] = Wl[ch][k] * X[k] + Wr[ch][k] * R[k];
            fft(Y, kAecFft, true);
            float residual[kAecHop];
            for (int i = 0; i < kAecHop; ++i) {
                residual[i] = mic[ch][i] - static_cast<float>(Y[kAecTail + i].real());
            }
            const double mic_e = aecEnergy(mic[ch], kAecHop);
            const double res_e = aecEnergy(residual, kAecHop);
            if (mic_e > 1e-10 && res_e > mic_e * 2.0) {
                std::copy(mic[ch], mic[ch] + kAecHop, out[ch]);
                for (int k = 0; k < kAecFft; ++k) {
                    Wl[ch][k] *= 0.99;
                    Wr[ch][k] *= 0.99;
                }
                continue;
            }
            std::copy(residual, residual + kAecHop, out[ch]);
            if (!adapt || !ref_active) continue;
            std::complex<double> E[kAecFft];
            std::complex<double> Gl[kAecFft];
            std::complex<double> Gr[kAecFft];
            for (int i = 0; i < kAecTail; ++i) E[i] = std::complex<double>(0.0, 0.0);
            for (int i = 0; i < kAecHop; ++i) E[kAecTail + i] = std::complex<double>(residual[i], 0.0);
            fft(E, kAecFft, false);
            for (int k = 0; k < kAecFft; ++k) {
                const double power = Pl[k] + Pr[k];
                if (power < gate) {
                    Gl[k] = std::complex<double>(0.0, 0.0);
                    Gr[k] = std::complex<double>(0.0, 0.0);
                } else {
                    const std::complex<double> step = (kAecMu * E[k]) / (power + floor);
                    Gl[k] = step * std::conj(X[k]);
                    Gr[k] = step * std::conj(R[k]);
                }
            }
            constrain(Gl);
            constrain(Gr);
            for (int k = 0; k < kAecFft; ++k) {
                Wl[ch][k] = Wl[ch][k] * 0.9999 + Gl[k];
                Wr[ch][k] = Wr[ch][k] * 0.9999 + Gr[k];
            }
        }
    }
};

struct MicHist {
    std::vector<float> sum;
    int64_t time0{0};
    bool armed{false};

    void append(const float* mix, int n, int64_t time_ns) {
        if (!armed) {
            time0 = time_ns;
            armed = true;
        }
        sum.insert(sum.end(), mix, mix + n);
        const int keep = static_cast<int>(kRate);
        if (static_cast<int>(sum.size()) > keep) {
            const int drop = static_cast<int>(sum.size()) - keep;
            sum.erase(sum.begin(), sum.begin() + drop);
            time0 += static_cast<int64_t>(drop) * 1000000000LL / static_cast<int64_t>(kRate);
        }
    }
};

bool searchLag(const MicHist& hist, int64_t from, int64_t to, int step, int window, int64_t& lag_out,
               double& corr_out, double& corr_l, double& corr_r) {
    if (static_cast<int>(hist.sum.size()) < window) return false;
    const int start = static_cast<int>(hist.sum.size()) - window;
    const int64_t cap_time =
        hist.time0 + static_cast<int64_t>(start) * 1000000000LL / static_cast<int64_t>(kRate);
    const int64_t dac0 = g_play.dacAt(cap_time);
    if (dac0 < 0) return false;
    const float* mic = hist.sum.data() + start;
    std::vector<float> left(static_cast<std::size_t>(window));
    std::vector<float> right(static_cast<std::size_t>(window));
    std::vector<float> mid(static_cast<std::size_t>(window));
    double best_rank = 0.0;
    int64_t best_lag = from;
    bool any = false;
    auto score = [&](int64_t lag) {
        if (!g_play.gather(dac0 - lag, left.data(), right.data(), window)) return false;
        for (int i = 0; i < window; ++i) mid[static_cast<std::size_t>(i)] = 0.5f * (left[i] + right[i]);
        const double cm = aecCorr(mic, mid.data(), window);
        const double cl = aecCorr(mic, left.data(), window);
        const double cr = aecCorr(mic, right.data(), window);
        const double rank = std::max(std::fabs(cm), std::max(std::fabs(cl), std::fabs(cr)));
        if (!any || rank > best_rank) {
            best_rank = rank;
            best_lag = lag;
            any = true;
        }
        return true;
    };
    for (int64_t lag = from; lag <= to; lag += step) score(lag);
    if (!any) return false;
    const int64_t fine_from = std::max(from, best_lag - step);
    const int64_t fine_to = std::min(to, best_lag + step);
    for (int64_t lag = fine_from; lag <= fine_to; ++lag) score(lag);
    if (!g_play.gather(dac0 - best_lag, left.data(), right.data(), window)) return false;
    for (int i = 0; i < window; ++i) mid[static_cast<std::size_t>(i)] = 0.5f * (left[i] + right[i]);
    lag_out = best_lag;
    corr_out = aecCorr(mic, mid.data(), window);
    corr_l = aecCorr(mic, left.data(), window);
    corr_r = aecCorr(mic, right.data(), window);
    return true;
}

// Один замер на уже зафиксированной задержке. Соседей не смотрит и задержку не меняет.
bool measureLag(const MicHist& hist, int64_t lag, int window, double& corr_out, double& corr_l,
                double& corr_r) {
    if (static_cast<int>(hist.sum.size()) < window) return false;
    const int start = static_cast<int>(hist.sum.size()) - window;
    const int64_t cap_time =
        hist.time0 + static_cast<int64_t>(start) * 1000000000LL / static_cast<int64_t>(kRate);
    const int64_t dac0 = g_play.dacAt(cap_time);
    if (dac0 < 0) return false;
    const float* mic = hist.sum.data() + start;
    std::vector<float> left(static_cast<std::size_t>(window));
    std::vector<float> right(static_cast<std::size_t>(window));
    std::vector<float> mid(static_cast<std::size_t>(window));
    if (!g_play.gather(dac0 - lag, left.data(), right.data(), window)) return false;
    for (int i = 0; i < window; ++i) mid[static_cast<std::size_t>(i)] = 0.5f * (left[i] + right[i]);
    corr_out = aecCorr(mic, mid.data(), window);
    corr_l = aecCorr(mic, left.data(), window);
    corr_r = aecCorr(mic, right.data(), window);
    return true;
}

bool configurePlaybackStereo(snd_pcm_t* pcm) {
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
    snd_pcm_sw_params_t* sw = nullptr;
    snd_pcm_sw_params_alloca(&sw);
    if (snd_pcm_sw_params_current(pcm, sw) < 0) return false;
    if (snd_pcm_sw_params_set_start_threshold(pcm, sw, period) < 0) return false;
    if (snd_pcm_sw_params_set_avail_min(pcm, sw, period) < 0) return false;
    if (snd_pcm_sw_params(pcm, sw) < 0) return false;
    std::cout << "playback stereo period " << period << " buffer " << buffer << '\n';
    return snd_pcm_prepare(pcm) >= 0;
}

void playbackStereoThread(snd_pcm_t* pcm, const std::string& path) {
    std::ifstream in(path, std::ios::binary);
    if (!in) {
        std::cerr << "Не открыть стерео " << path << '\n';
        g_running.store(false);
        return;
    }
    int16_t stereo[kPeriod * 2];
    float left[kPeriod];
    float right[kPeriod];
    while (g_running.load(std::memory_order_relaxed)) {
        int filled = 0;
        while (filled < kPeriod && g_running.load(std::memory_order_relaxed)) {
            in.read(reinterpret_cast<char*>(stereo + filled * 2),
                    static_cast<std::streamsize>((kPeriod - filled) * 2 * static_cast<int>(sizeof(int16_t))));
            const int n = static_cast<int>(in.gcount() / (2 * static_cast<std::streamsize>(sizeof(int16_t))));
            if (n <= 0) {
                in.clear();
                in.seekg(0);
                continue;
            }
            filled += n;
        }
        if (filled < kPeriod) break;
        for (int i = 0; i < kPeriod; ++i) {
            left[i] = static_cast<float>(static_cast<double>(stereo[i * 2]) / 32768.0);
            right[i] = static_cast<float>(static_cast<double>(stereo[i * 2 + 1]) / 32768.0);
        }
        int sent = 0;
        while (sent < kPeriod && g_running.load(std::memory_order_relaxed)) {
            const int rc = static_cast<int>(snd_pcm_writei(
                pcm, stereo + sent * 2, static_cast<snd_pcm_uframes_t>(kPeriod - sent)));
            if (rc == -EAGAIN || rc == 0) {
                snd_pcm_wait(pcm, 50);
                continue;
            }
            if (rc < 0) {
                g_play.xruns.fetch_add(1, std::memory_order_relaxed);
                snd_pcm_recover(pcm, rc, 1);
                break;
            }
            sent += rc;
        }
        if (sent < kPeriod) continue;
        snd_pcm_sframes_t delay = 0;
        if (snd_pcm_delay(pcm, &delay) < 0 || delay < 0) {
            g_play.xruns.fetch_add(1, std::memory_order_relaxed);
            delay = 0;
        }
        const int64_t written_after = g_play.written.load(std::memory_order_relaxed) + kPeriod;
        const int64_t dac = written_after - static_cast<int64_t>(delay);
        g_play.push(left, right, kPeriod, dac, monotonicNs());
    }
}

void processListen() {
    Stream stream;
    EchoBank bank;
    MicHist hist;
    CapBlock block{};
    BeamBlock out{};
    SideBlock side{};
    int out_n = 0;
    int side_n = 0;
    float pending_mic[kChannels][kAecHop]{};
    float pending_l[kAecHop]{};
    float pending_r[kAecHop]{};
    int pending = 0;
    int64_t pending_time = 0;
    bool pending_valid = false;
    int since_track = 0;
    double last_corr = 0.0;
    double last_corr_l = 0.0;
    double last_corr_r = 0.0;
    double sec_mic = 0.0;
    double sec_res = 0.0;
    int sec_n = 0;
    int64_t produced = 0;

    auto emit = [&](const float frame[kChannels]) {
        float y = 0.0f;
        Stream::Event ev;
        bool have = false;
        stream.push(frame, y, ev, have);
        out.samples[out_n++] = toS16(y);
        for (int c = 0; c < kChannels; ++c) {
            side.residual[side_n * kChannels + c] = toS16(frame[c]);
        }
        ++side_n;
        if (have) {
            SharedEvent boxed;
            boxed.ev = ev;
            g_events.push(boxed);
        }
        if (out_n == kPeriod) {
            out.frames = out_n;
            if (!g_beam.push(out)) g_drops.fetch_add(1, std::memory_order_relaxed);
            out_n = 0;
        }
        if (side_n == kPeriod) {
            side.frames = side_n;
            if (!g_side.push(side)) g_drops.fetch_add(1, std::memory_order_relaxed);
            side_n = 0;
        }
    };

    while (g_running.load(std::memory_order_relaxed)) {
        if (!g_cap.pop(block)) {
            std::this_thread::sleep_for(std::chrono::milliseconds(2));
            continue;
        }
        float mix[kPeriod];
        float raw[kPeriod][kChannels];
        for (int i = 0; i < kPeriod; ++i) {
            double acc = 0.0;
            for (int c = 0; c < kChannels; ++c) {
                raw[i][c] = static_cast<float>(
                    static_cast<double>(block.samples[i * kChannels + c]) / 2147483648.0);
                acc += raw[i][c];
            }
            mix[i] = static_cast<float>(acc / static_cast<double>(kChannels));
        }
        hist.append(mix, kPeriod, block.time_ns);
        for (int i = 0; i < kPeriod; ++i) {
            if (!pending_valid) {
                pending_time = block.time_ns +
                               static_cast<int64_t>(i) * 1000000000LL / static_cast<int64_t>(kRate);
                pending_valid = true;
            }
            for (int c = 0; c < kChannels; ++c) pending_mic[c][pending] = raw[i][c];
            ++pending;
            if (pending != kAecHop) continue;
            float hop_mic[kChannels][kAecHop];
            float hop_out[kChannels][kAecHop];
            for (int c = 0; c < kChannels; ++c) {
                std::copy(pending_mic[c], pending_mic[c] + kAecHop, hop_mic[c]);
            }
            const int64_t dac_hop = g_play.dacAt(pending_time);
            const int64_t lag_hop = g_play.acoustic.load(std::memory_order_relaxed);
            const bool aligned =
                g_play.locked.load(std::memory_order_relaxed) != 0 && dac_hop >= 0 &&
                g_play.gather(dac_hop - lag_hop, pending_l, pending_r, kAecHop);
            if (!aligned) {
                std::fill(pending_l, pending_l + kAecHop, 0.0f);
                std::fill(pending_r, pending_r + kAecHop, 0.0f);
            }
            bank.process(hop_mic, pending_l, pending_r, hop_out, aligned);
            for (int n = 0; n < kAecHop; ++n) {
                float frame[kChannels];
                for (int c = 0; c < kChannels; ++c) {
                    frame[c] = hop_out[c][n];
                    sec_mic += static_cast<double>(hop_mic[c][n]) * hop_mic[c][n];
                    sec_res += static_cast<double>(hop_out[c][n]) * hop_out[c][n];
                }
                emit(frame);
                ++sec_n;
            }
            produced += kAecHop;
            pending = 0;
            pending_valid = false;
            ++since_track;
        }

        if (sec_n >= static_cast<int>(kRate)) {
            AecNote note;
            note.t = static_cast<double>(produced) / static_cast<double>(kRate);
            note.locked = g_play.locked.load();
            note.acoustic = g_play.acoustic.load();
            note.corr = last_corr;
            note.corr_l = last_corr_l;
            note.corr_r = last_corr_r;
            note.erle = (sec_mic > 1e-18 && sec_res > 1e-18) ? 10.0 * std::log10(sec_mic / sec_res) : 0.0;
            g_aec_notes.push(note);
            sec_mic = 0.0;
            sec_res = 0.0;
            sec_n = 0;
        }
        if (since_track < 20) continue;
        since_track = 0;
        int64_t lag = 0;
        double coef = 0.0;
        double coef_l = 0.0;
        double coef_r = 0.0;
        const bool was_locked = g_play.locked.load(std::memory_order_relaxed) != 0;
        bool found = false;
        if (!was_locked) {
            found = searchLag(hist, -480, 72000, 48, 4800, lag, coef, coef_l, coef_r);
            const double rank =
                std::max(std::fabs(coef), std::max(std::fabs(coef_l), std::fabs(coef_r)));
            if (found && rank >= 0.40) {
                g_play.acoustic.store(lag, std::memory_order_relaxed);
                g_play.locked.store(1, std::memory_order_relaxed);
                std::cerr << "lock acoustic_samples=" << lag << " corr=" << coef << " cl=" << coef_l
                          << " cr=" << coef_r << " задержка зафиксирована\n";
            }
        } else {
            const int64_t current = g_play.acoustic.load(std::memory_order_relaxed);
            found = measureLag(hist, current, 4800, coef, coef_l, coef_r);
        }
        if (found) {
            last_corr = coef;
            last_corr_l = coef_l;
            last_corr_r = coef_r;
        }
    }
    if (out_n > 0) {
        out.frames = out_n;
        g_beam.push(out);
    }
    if (side_n > 0) {
        side.frames = side_n;
        g_side.push(side);
    }
    g_process_done.store(true, std::memory_order_release);
}

int runListen(const std::string& capture_dev, const std::string& play_dev, const std::string& stereo,
              const std::string& dir) {
    snd_pcm_t* cap = nullptr;
    snd_pcm_t* play = nullptr;
    if (snd_pcm_open(&cap, capture_dev.c_str(), SND_PCM_STREAM_CAPTURE, 0) < 0 ||
        !configureCapture(cap)) {
        std::cerr << "Захват не открылся: " << capture_dev << '\n';
        return 1;
    }
    if (snd_pcm_open(&play, play_dev.c_str(), SND_PCM_STREAM_PLAYBACK, 0) < 0 ||
        !configurePlaybackStereo(play)) {
        std::cerr << "Стереовоспроизведение не открылось: " << play_dev << '\n';
        snd_pcm_close(cap);
        return 1;
    }
    std::signal(SIGINT, onStop);
    std::signal(SIGTERM, onStop);
    if (!g_ring.open()) std::cerr << "Сектор на кольце недоступен, угол всё равно пишется\n";
    g_side_enabled.store(true, std::memory_order_release);
    std::atomic<uint32_t> wav_bytes{0};
    std::thread writer(writerThread, dir, std::ref(wav_bytes));
    std::thread playback(playbackStereoThread, play, stereo);
    std::thread capture(captureThread, cap);
    std::cerr << "слушаю, стерео крутится, луч по остатку эха\n";
    processListen();
    g_running.store(false);
    capture.join();
    playback.join();
    writer.join();
    g_ring.close();
    snd_pcm_close(play);
    snd_pcm_close(cap);
    std::cout << "стоп потери " << g_drops.load() << " play_xrun " << g_play.xruns.load()
              << " каталог " << dir << '\n';
    return 0;
}

struct FixedEcho {
    int which{2};
    int lag[kChannels]{};
    std::vector<float> h[kChannels];

    bool load(const std::string& path) {
        std::ifstream in(path);
        if (!in) return false;
        std::string name;
        if (!(in >> name)) return false;
        if (name == "L") which = 0;
        else if (name == "R") which = 1;
        else which = 2;
        for (int c = 0; c < kChannels; ++c) {
            int n = 0;
            if (!(in >> lag[c] >> n) || n < 1 || n > 4096) return false;
            h[c].resize(static_cast<std::size_t>(n));
            for (int k = 0; k < n; ++k) {
                if (!(in >> h[c][static_cast<std::size_t>(k)])) return false;
            }
        }
        return true;
    }

    void apply(int64_t dac0, const float raw[][kChannels], int n, float out[][kChannels]) const {
        int span = 1;
        for (int c = 0; c < kChannels; ++c) {
            span = std::max(span, lag[c] + static_cast<int>(h[c].size()));
        }
        const int count = span - 1 + n;
        std::vector<float> left(static_cast<std::size_t>(count));
        std::vector<float> right(static_cast<std::size_t>(count));
        const bool ok = dac0 >= 0 && g_play.gather(dac0 - static_cast<int64_t>(span - 1), left.data(),
                                                   right.data(), count);
        for (int i = 0; i < n; ++i) {
            for (int c = 0; c < kChannels; ++c) {
                if (!ok) {
                    out[i][c] = raw[i][c];
                    continue;
                }
                double echo = 0.0;
                const int len = static_cast<int>(h[c].size());
                const int base = span - 1 + i - lag[c];
                for (int k = 0; k < len; ++k) {
                    const int at = base - k;
                    if (at < 0 || at >= count) continue;
                    const float ref = which == 0   ? left[static_cast<std::size_t>(at)]
                                      : which == 1 ? right[static_cast<std::size_t>(at)]
                                                   : 0.5f * (left[static_cast<std::size_t>(at)] +
                                                             right[static_cast<std::size_t>(at)]);
                    echo += static_cast<double>(h[c][static_cast<std::size_t>(k)]) * static_cast<double>(ref);
                }
                out[i][c] = raw[i][c] - static_cast<float>(echo);
            }
        }
    }
};

void processFollow(const FixedEcho& fx) {
    Stream stream;
    CapBlock block{};
    BeamBlock out{};
    SideBlock side{};
    int out_n = 0;
    int side_n = 0;
    double sec_mic = 0.0;
    double sec_res = 0.0;
    int sec_n = 0;
    int64_t produced = 0;

    auto emit = [&](const float frame[kChannels]) {
        float y = 0.0f;
        Stream::Event ev;
        bool have = false;
        stream.push(frame, y, ev, have);
        out.samples[out_n++] = toS16(y);
        for (int c = 0; c < kChannels; ++c) side.residual[side_n * kChannels + c] = toS16(frame[c]);
        ++side_n;
        if (have) {
            SharedEvent boxed;
            boxed.ev = ev;
            g_events.push(boxed);
        }
        if (out_n == kPeriod) {
            out.frames = out_n;
            if (!g_beam.push(out)) g_drops.fetch_add(1, std::memory_order_relaxed);
            out_n = 0;
        }
        if (side_n == kPeriod) {
            side.frames = side_n;
            if (!g_side.push(side)) g_drops.fetch_add(1, std::memory_order_relaxed);
            side_n = 0;
        }
    };

    while (g_running.load(std::memory_order_relaxed)) {
        if (!g_cap.pop(block)) {
            std::this_thread::sleep_for(std::chrono::milliseconds(2));
            continue;
        }
        float raw[kPeriod][kChannels];
        float cleaned[kPeriod][kChannels];
        for (int i = 0; i < kPeriod; ++i) {
            for (int c = 0; c < kChannels; ++c) {
                raw[i][c] = static_cast<float>(
                    static_cast<double>(block.samples[i * kChannels + c]) / 2147483648.0);
            }
        }
        const int64_t dac0 = g_play.dacAt(block.time_ns);
        fx.apply(dac0, raw, kPeriod, cleaned);
        for (int i = 0; i < kPeriod; ++i) {
            float frame[kChannels];
            for (int c = 0; c < kChannels; ++c) {
                frame[c] = cleaned[i][c];
                sec_mic += static_cast<double>(raw[i][c]) * raw[i][c];
                sec_res += static_cast<double>(cleaned[i][c]) * cleaned[i][c];
            }
            emit(frame);
            ++sec_n;
        }
        produced += kPeriod;
        if (sec_n >= static_cast<int>(kRate)) {
            AecNote note;
            note.t = static_cast<double>(produced) / static_cast<double>(kRate);
            note.locked = 1;
            note.acoustic = fx.lag[0];
            note.corr = 0.0;
            note.corr_l = 0.0;
            note.corr_r = 0.0;
            note.erle = (sec_mic > 1e-18 && sec_res > 1e-18) ? 10.0 * std::log10(sec_mic / sec_res) : 0.0;
            g_aec_notes.push(note);
            sec_mic = 0.0;
            sec_res = 0.0;
            sec_n = 0;
        }
    }
    if (out_n > 0) {
        out.frames = out_n;
        g_beam.push(out);
    }
    if (side_n > 0) {
        side.frames = side_n;
        g_side.push(side);
    }
    g_process_done.store(true, std::memory_order_release);
}

int runFollow(const std::string& capture_dev, const std::string& play_dev, const std::string& stereo,
              const std::string& fir_path, const std::string& dir) {
    FixedEcho fx;
    if (!fx.load(fir_path)) {
        std::cerr << "Не прочитать коэффициенты " << fir_path << '\n';
        return 1;
    }
    for (int c = 0; c < kChannels; ++c) {
        std::cerr << "мик " << (c + 1) << " задержка " << fx.lag[c] << " отсчётов, длина "
                  << fx.h[c].size() << '\n';
    }
    snd_pcm_t* cap = nullptr;
    snd_pcm_t* play = nullptr;
    if (snd_pcm_open(&cap, capture_dev.c_str(), SND_PCM_STREAM_CAPTURE, 0) < 0 ||
        !configureCapture(cap)) {
        std::cerr << "Захват не открылся: " << capture_dev << '\n';
        return 1;
    }
    if (snd_pcm_open(&play, play_dev.c_str(), SND_PCM_STREAM_PLAYBACK, 0) < 0 ||
        !configurePlaybackStereo(play)) {
        std::cerr << "Стереовоспроизведение не открылось: " << play_dev << '\n';
        snd_pcm_close(cap);
        return 1;
    }
    std::signal(SIGINT, onStop);
    std::signal(SIGTERM, onStop);
    if (!g_ring.open()) std::cerr << "Сектор на кольце недоступен, угол всё равно пишется\n";
    g_side_enabled.store(true, std::memory_order_release);
    std::atomic<uint32_t> wav_bytes{0};
    std::thread writer(writerThread, dir, std::ref(wav_bytes));
    std::thread playback(playbackStereoThread, play, stereo);
    std::thread capture(captureThread, cap);
    std::cerr << "слежу за самым громким, эхо зафиксировано, кольцо на голосе\n";
    processFollow(fx);
    g_running.store(false);
    capture.join();
    playback.join();
    writer.join();
    g_ring.close();
    snd_pcm_close(play);
    snd_pcm_close(cap);
    std::cout << "стоп потери " << g_drops.load() << " play_xrun " << g_play.xruns.load()
              << " каталог " << dir << '\n';
    return 0;
}

void usage() {
    std::cerr << "spatial_beam selftest\n"
                 "spatial_beam wav <четыре-канала.wav> <каталог>\n"
                 "spatial_beam live <устройство> <секунды> <каталог>\n"
                 "  секунды 0 — пока не придёт сигнал, кольцо показывает сторону\n"
                 "spatial_beam listen <захват> <воспроизведение> <стерео.s16> <каталог>\n"
                 "  стерео.s16 — сырой s16le, 48 кГц, 2 канала, крутится по кругу\n"
                 "spatial_beam follow <захват> <воспроизведение> <стерео.s16> <fir.txt> <каталог>\n"
                 "  задержки и коэффициенты из fir.txt не двигаются\n";
}

}  // namespace

int main(int argc, char** argv) {
    if (argc < 2) {
        usage();
        return 2;
    }
    const std::string cmd = argv[1];
    if (cmd == "selftest") return selftest();
    if (cmd == "wav") {
        if (argc < 4) {
            usage();
            return 2;
        }
        return runWav(argv[2], argv[3]);
    }
    if (cmd == "live") {
        if (argc < 5) {
            usage();
            return 2;
        }
        return runLive(argv[2], std::atoi(argv[3]), argv[4]);
    }
    if (cmd == "listen") {
        if (argc < 6) {
            usage();
            return 2;
        }
        return runListen(argv[2], argv[3], argv[4], argv[5]);
    }
    if (cmd == "follow") {
        if (argc < 7) {
            usage();
            return 2;
        }
        return runFollow(argv[2], argv[3], argv[4], argv[5], argv[6]);
    }
    usage();
    return 2;
}
