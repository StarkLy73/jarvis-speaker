// Поканальное эхоподавление. Один комплексный вес на бин, своё у каждого
// микрофона, опора общая. Вес учится, только пока играет опора и детектор
// двойной речи молчит. Бин, который вычитание сделало громче, наружу не идёт.
//
// Микрофон перед фильтром делится на усиление захвата (PGA и цифровая
// громкость канала). Веса описывают акустический путь и не прыгают, когда
// PGA меняется. На выход остаток умножается обратно, чтобы голос рядом
// остался на том же уровне, что и в микрофоне.

#pragma once

#include <algorithm>
#include <cmath>
#include <complex>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <vector>

namespace jarvis {

inline void fft1024(std::complex<double>* a, bool inverse) {
    constexpr int n = 1024;
    constexpr double kTwoPi = 6.283185307179586;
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

// Сдвиг опоры, при котором микрофон совпадает с опорой.
// Положительный сдвиг: в файле опора опаздывает, читать её надо впереди.
// Берётся самый сильный пик корреляции.
inline int findRefShift(const float* mic, const float* ref, int n) {
    if (n < 4800) return 0;
    const int from = -1500;
    const int to = 1500;
    const int step = 8;
    auto corr_at = [&](int shift) {
        int i0 = 0;
        int j0 = 0;
        if (shift >= 0) j0 = shift;
        else i0 = -shift;
        const int len = std::min(n - i0, n - j0);
        if (len < 2400) return 0.0;
        double mean_a = 0.0;
        double mean_b = 0.0;
        for (int i = 0; i < len; i += 2) {
            mean_a += mic[i0 + i];
            mean_b += ref[j0 + i];
        }
        const double count = static_cast<double>(len / 2);
        mean_a /= count;
        mean_b /= count;
        double num = 0.0;
        double da = 0.0;
        double db = 0.0;
        for (int i = 0; i < len; i += 2) {
            const double xa = mic[i0 + i] - mean_a;
            const double xb = ref[j0 + i] - mean_b;
            num += xa * xb;
            da += xa * xa;
            db += xb * xb;
        }
        return num / std::sqrt(da * db + 1e-20);
    };
    double best = 0.0;
    int best_shift = 0;
    bool any = false;
    for (int shift = from; shift <= to; shift += step) {
        const double c = corr_at(shift);
        if (!any || std::fabs(c) > std::fabs(best)) {
            best = c;
            best_shift = shift;
            any = true;
        }
    }
    if (!any) return 0;
    const int fine_from = std::max(from, best_shift - step);
    const int fine_to = std::min(to, best_shift + step);
    double fine_best = 0.0;
    int fine_shift = best_shift;
    bool fine_any = false;
    for (int shift = fine_from; shift <= fine_to; ++shift) {
        const double c = corr_at(shift);
        if (!fine_any || std::fabs(c) > std::fabs(fine_best)) {
            fine_best = c;
            fine_shift = shift;
            fine_any = true;
        }
    }
    return fine_shift;
}

// Детектор двойной речи по уже посчитанному остатку.
// Пока фильтр не сошёлся, он молчит: в этот момент как раз надо учиться.
// После сходимости громкий остаток, не похожий на эхо, замораживает веса.
struct DoubleTalk {
    bool adapted{false};
    int calm{0};

    bool freeze(double mic_power, double err_power, double echo_power, bool ref_active) {
        if (!ref_active || mic_power < 1e-8) {
            calm = 0;
            return false;
        }
        const bool explains = err_power < 0.25 * mic_power && echo_power > 0.3 * mic_power;
        if (explains) {
            calm += 1;
            if (calm >= 4) adapted = true;
        } else {
            calm = 0;
        }
        if (!adapted) return false;
        return err_power > 0.50 * mic_power;
    }

    void reset() {
        adapted = false;
        calm = 0;
    }
};

class SubbandAec {
public:
    static constexpr int kChannels = 4;
    static constexpr int kN = 1024;
    static constexpr int kHop = 256;
    static constexpr int kBins = kN / 2 + 1;
    static constexpr double kMu = 0.40;

    SubbandAec() {
        for (int i = 0; i < kN; ++i) {
            const double phase = 6.283185307179586 * static_cast<double>(i) / static_cast<double>(kN - 1);
            window_[i] = static_cast<float>(0.5 - 0.5 * std::cos(phase));
        }
        reset();
    }

    void reset() {
        for (int ch = 0; ch < kChannels; ++ch) {
            for (int k = 0; k < kBins; ++k) weight_[ch][k] = 0.0;
            talk_[ch].reset();
            adapting_[ch] = false;
            listen_ = false;
            std::fill(hist_mic_[ch], hist_mic_[ch] + kN, 0.0f);
            std::fill(hist_gain_[ch], hist_gain_[ch] + kN, 1.0f);
            std::fill(ola_[ch], ola_[ch] + kN, 0.0f);
        }
        std::fill(hist_ref_, hist_ref_ + kN, 0.0f);
        std::fill(ola_w_, ola_w_ + kN, 0.0f);
        seen_ = 0;
    }

    // Поиск речи останавливает обучение: веса остаются теми, что сошлись на эхе.
    void listen(bool on) { listen_ = on; }
    bool listening() const { return listen_; }

    bool adapting(int channel) const { return adapting_[channel]; }

    int adaptingCount() const {
        int count = 0;
        for (int ch = 0; ch < kChannels; ++ch) {
            if (adapting_[ch]) ++count;
        }
        return count;
    }

    // Фильтр уже объясняет эхо. Пока это так, острый пик — сам динамик, не голос.
    bool echoLearned() const {
        for (int ch = 0; ch < kChannels; ++ch) {
            if (talk_[ch].adapted) return true;
        }
        return false;
    }

    // Кладёт один хоп. Когда хоп уже можно отдать, пишет микрофон и остаток
    // на одной оси времени и возвращает true.
    bool push(const float mic[kChannels][kHop], const float ref[kHop], const float gain[kChannels],
              float out_mic[kChannels][kHop], float out_res[kChannels][kHop]) {
        float emitted_mic[kChannels][kHop];
        float emitted_gain[kChannels][kHop];
        float emitted_w[kHop];
        float emitted_ola[kChannels][kHop];
        const bool emit = seen_ >= kN;
        if (emit) {
            for (int ch = 0; ch < kChannels; ++ch) {
                std::copy(hist_mic_[ch], hist_mic_[ch] + kHop, emitted_mic[ch]);
                std::copy(hist_gain_[ch], hist_gain_[ch] + kHop, emitted_gain[ch]);
                std::copy(ola_[ch], ola_[ch] + kHop, emitted_ola[ch]);
            }
            std::copy(ola_w_, ola_w_ + kHop, emitted_w);
        }
        for (int ch = 0; ch < kChannels; ++ch) {
            std::memmove(hist_mic_[ch], hist_mic_[ch] + kHop, (kN - kHop) * sizeof(float));
            std::memmove(hist_gain_[ch], hist_gain_[ch] + kHop, (kN - kHop) * sizeof(float));
            std::copy(mic[ch], mic[ch] + kHop, hist_mic_[ch] + (kN - kHop));
            std::fill(hist_gain_[ch] + (kN - kHop), hist_gain_[ch] + kN, std::max(gain[ch], 1.0e-4f));
            std::memmove(ola_[ch], ola_[ch] + kHop, (kN - kHop) * sizeof(float));
            std::fill(ola_[ch] + (kN - kHop), ola_[ch] + kN, 0.0f);
        }
        std::memmove(hist_ref_, hist_ref_ + kHop, (kN - kHop) * sizeof(float));
        std::copy(ref, ref + kHop, hist_ref_ + (kN - kHop));
        std::memmove(ola_w_, ola_w_ + kHop, (kN - kHop) * sizeof(float));
        std::fill(ola_w_ + (kN - kHop), ola_w_ + kN, 0.0f);
        seen_ += kHop;

        if (seen_ >= kN) processFrame();

        if (!emit) return false;
        for (int i = 0; i < kHop; ++i) {
            const float norm = emitted_w[i] > 1.0e-3f ? emitted_w[i] : 1.0f;
            for (int ch = 0; ch < kChannels; ++ch) {
                out_mic[ch][i] = emitted_mic[ch][i];
                out_res[ch][i] = (emitted_ola[ch][i] / norm) * emitted_gain[ch][i];
            }
        }
        return true;
    }

private:
    void processFrame() {
        std::complex<double> X[kN];
        double ref_energy = 0.0;
        for (int i = 0; i < kN; ++i) {
            const float s = hist_ref_[i] * window_[i];
            X[i] = std::complex<double>(s, 0.0);
            ref_energy += static_cast<double>(hist_ref_[i]) * hist_ref_[i];
        }
        fft1024(X, false);
        double peak = 0.0;
        double px[kBins];
        for (int k = 0; k < kBins; ++k) {
            px[k] = std::norm(X[k]);
            peak = std::max(peak, px[k]);
        }
        const bool ref_active = ref_energy > static_cast<double>(kN) * 1e-8 && peak > 1e-12;
        bool gain_changed = false;
        for (int ch = 0; ch < kChannels; ++ch) {
            const float g0 = hist_gain_[ch][0];
            const float g1 = hist_gain_[ch][kN - 1];
            if (g1 > g0 * 1.03f || g0 > g1 * 1.03f) gain_changed = true;
        }
        if (gain_changed) hold_adapt_ = 12;

        for (int ch = 0; ch < kChannels; ++ch) {
            std::complex<double> D[kN];
            for (int i = 0; i < kN; ++i) {
                const float g = std::max(hist_gain_[ch][i], 1.0e-4f);
                const float s = (hist_mic_[ch][i] / g) * window_[i];
                D[i] = std::complex<double>(s, 0.0);
            }
            fft1024(D, false);

            std::complex<double> E[kBins];
            double mic_power = 0.0;
            double err_power = 0.0;
            double echo_power = 0.0;
            if (ref_active) {
                for (int k = 0; k < kBins; ++k) {
                    const std::complex<double> Y = weight_[ch][k] * X[k];
                    const std::complex<double> err = D[k] - Y;
                    const bool weak = px[k] < 0.005 * peak;
                    const bool bad = std::abs(err) > std::abs(D[k]) * 1.05;
                    E[k] = (weak || bad) ? D[k] : err;
                    mic_power += std::norm(D[k]);
                    err_power += std::norm(E[k]);
                    echo_power += std::norm(Y);
                }
            } else {
                for (int k = 0; k < kBins; ++k) E[k] = D[k];
            }

            const bool freeze = talk_[ch].freeze(mic_power, err_power, echo_power, ref_active);
            adapting_[ch] = !listen_ && ref_active && !freeze && hold_adapt_ == 0;

            if (adapting_[ch]) {
                const double floor = 0.01 * peak;
                for (int k = 0; k < kBins; ++k) {
                    const std::complex<double> Y = weight_[ch][k] * X[k];
                    const std::complex<double> err = D[k] - Y;
                    const bool weak = px[k] < 0.005 * peak;
                    const bool bad = std::abs(err) > std::abs(D[k]) * 1.05;
                    if (weak) continue;
                    if (bad) {
                        weight_[ch][k] *= 0.5;
                        continue;
                    }
                    weight_[ch][k] += (kMu * std::conj(X[k]) * err) / (px[k] + floor);
                }
            }

            if (hold_adapt_ > 0 && ch == kChannels - 1) hold_adapt_ -= 1;

            std::complex<double> time[kN];
            for (int k = 0; k < kBins; ++k) time[k] = E[k];
            for (int k = kBins; k < kN; ++k) time[k] = 0.0;
            // rfft packing: DC and Nyquist are real and already in [0] and [kN/2].
            // A full inverse FFT needs the conjugate mirror.
            for (int k = 1; k < kBins - 1; ++k) time[kN - k] = std::conj(E[k]);
            fft1024(time, true);
            for (int i = 0; i < kN; ++i) {
                const float y = static_cast<float>(time[i].real()) * window_[i];
                ola_[ch][i] += y;
            }
        }
        for (int i = 0; i < kN; ++i) ola_w_[i] += window_[i] * window_[i];
    }

    float window_[kN]{};
    float hist_mic_[kChannels][kN]{};
    float hist_gain_[kChannels][kN]{};
    float hist_ref_[kN]{};
    float ola_[kChannels][kN]{};
    float ola_w_[kN]{};
    std::complex<double> weight_[kChannels][kBins]{};
    DoubleTalk talk_[kChannels]{};
    bool adapting_[kChannels]{};
    bool listen_{false};
    int seen_{0};
    int hold_adapt_{0};
};

}  // namespace jarvis
