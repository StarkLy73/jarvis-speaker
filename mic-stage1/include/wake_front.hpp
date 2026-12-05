// Постфильтр остатка и нормализация громкости перед openWakeWord.
// Вход 48 кГц, выход моно 16 кГц. Тяжёлый детектор сюда не входит:
// он читает этот поток на другом ядре.

#pragma once

#include <algorithm>
#include <cmath>
#include <complex>
#include <cstdint>
#include <cstring>
#include <vector>

namespace jarvis {

inline void fft512(std::complex<float>* a, bool inverse) {
    constexpr int n = 512;
    constexpr float kTwoPi = 6.283185307179586f;
    for (int i = 1, j = 0; i < n; ++i) {
        int bit = n >> 1;
        for (; (j & bit) != 0; bit >>= 1) j ^= bit;
        j ^= bit;
        if (i < j) std::swap(a[i], a[j]);
    }
    for (int len = 2; len <= n; len <<= 1) {
        const float ang = kTwoPi / static_cast<float>(len) * (inverse ? 1.0f : -1.0f);
        const std::complex<float> wlen(std::cos(ang), std::sin(ang));
        for (int i = 0; i < n; i += len) {
            std::complex<float> w(1.0f, 0.0f);
            const int half = len >> 1;
            for (int j = 0; j < half; ++j) {
                const std::complex<float> u = a[i + j];
                const std::complex<float> v = a[i + j + half] * w;
                a[i + j] = u + v;
                a[i + j + half] = u - v;
                w *= wlen;
            }
        }
    }
    if (inverse) {
        const float inv = 1.0f / static_cast<float>(n);
        for (int i = 0; i < n; ++i) a[i] *= inv;
    }
}

// Задержка опоры около окна AEC (1024 отсчёта на 48 кГц ≈ 341 на 16 кГц).
class WakeFront {
public:
    WakeFront() {
        constexpr int taps = 96;
        constexpr float cutoff = 0.90f / 3.0f;
        float sum = 0.0f;
        for (int i = 0; i < taps; ++i) {
            const float n = static_cast<float>(i) - static_cast<float>(taps - 1) / 2.0f;
            const float window = 0.54f - 0.46f * std::cos(6.2831853f * static_cast<float>(i) / static_cast<float>(taps - 1));
            const float ideal = std::fabs(n) < 1.0e-6f
                ? 2.0f * cutoff
                : std::sin(2.0f * 3.14159265f * cutoff * n) / (3.14159265f * n);
            fir_[i] = ideal * window;
            sum += fir_[i];
        }
        for (int i = 0; i < taps; ++i) fir_[i] /= sum;
        for (int i = 0; i < kBins; ++i) {
            const float freq = 16000.0f * static_cast<float>(i) / 512.0f;
            voice_[i] = (freq >= 140.0f && freq <= 4000.0f) ? 1.0f : 0.0f;
            beta_[i] = 1.0e-3f;
            window_[i] = 0.5f - 0.5f * std::cos(6.2831853f * static_cast<float>(i) / 511.0f);
        }
        for (int i = kBins; i < 512; ++i) {
            window_[i] = 0.5f - 0.5f * std::cos(6.2831853f * static_cast<float>(i) / 511.0f);
        }
    }

    int lagSamples() const { return lag_; }

    void push(const float* beam48, const float* ref48, int n, std::vector<std::int16_t>& pcm) {
        for (int i = 0; i < n; ++i) {
            const float b = decimate(beam48[i], true);
            const float r = decimate(ref48[i], false);
            if (phase_b_ != 0) continue;
            beam16_.push_back(b);
            ref16_.push_back(r);
        }
        if (lag_ < 0) {
            if (static_cast<int>(beam16_.size()) < 5200) return;
            double energy = 0.0;
            for (int i = 0; i < 4000; ++i) {
                const float s = beam16_[static_cast<std::size_t>(i)];
                energy += static_cast<double>(s) * static_cast<double>(s);
            }
            if (energy < 4000.0 * 1.0e-6) {
                if (beam16_.size() > 48000) {
                    beam16_.erase(beam16_.begin(), beam16_.begin() + 16000);
                    ref16_.erase(ref16_.begin(), ref16_.begin() + 16000);
                }
                return;
            }
            lag_ = measureLag();
        }
        const int lag = lag_;
        if (static_cast<int>(ref16_.size()) <= lag) return;
        const int usable = static_cast<int>(beam16_.size()) - lag;
        while (taken_ + 128 <= usable) {
            float hop_b[128];
            float hop_r[128];
            for (int i = 0; i < 128; ++i) {
                hop_b[i] = beam16_[static_cast<std::size_t>(taken_ + lag + i)];
                hop_r[i] = ref16_[static_cast<std::size_t>(taken_ + i)];
            }
            taken_ += 128;
            float block[128];
            filterHop(hop_b, hop_r, block);
            normalize(block, 128, pcm);
        }
        if (taken_ > 16000) {
            beam16_.erase(beam16_.begin(), beam16_.begin() + taken_);
            ref16_.erase(ref16_.begin(), ref16_.begin() + taken_);
            taken_ = 0;
        }
    }

private:
    static constexpr int kBins = 257;

    float decimate(float x, bool beam) {
        float* hist = beam ? hist_b_ : hist_r_;
        std::memmove(hist, hist + 1, 95 * sizeof(float));
        hist[95] = x;
        int& phase = beam ? phase_b_ : phase_r_;
        phase = (phase + 1) % 3;
        if (phase != 0) return 0.0f;
        float y = 0.0f;
        for (int i = 0; i < 96; ++i) y += fir_[i] * hist[i];
        return y;
    }

    void filterHop(const float* beam, const float* ref, float* out) {
        std::memmove(buf_b_, buf_b_ + 128, (512 - 128) * sizeof(float));
        std::memmove(buf_r_, buf_r_ + 128, (512 - 128) * sizeof(float));
        std::copy(beam, beam + 128, buf_b_ + (512 - 128));
        std::copy(ref, ref + 128, buf_r_ + (512 - 128));
        std::complex<float> spec_b[512];
        std::complex<float> spec_r[512];
        for (int i = 0; i < 512; ++i) {
            spec_b[i] = std::complex<float>(buf_b_[i] * window_[i], 0.0f);
            spec_r[i] = std::complex<float>(buf_r_[i] * window_[i], 0.0f);
        }
        fft512(spec_b, false);
        fft512(spec_r, false);
        float ref_energy = 0.0f;
        for (int i = 0; i < 128; ++i) ref_energy += ref[i] * ref[i];
        for (int k = 0; k < kBins; ++k) {
            const float pb = std::norm(spec_b[k]);
            const float pr = std::norm(spec_r[k]);
            py_[k] = 0.8f * py_[k] + 0.2f * pb;
            px_[k] = 0.8f * px_[k] + 0.2f * pr;
            cross_[k] = 0.8f * cross_[k] + 0.2f * (spec_b[k] * std::conj(spec_r[k]));
            const float coh = std::norm(cross_[k]) / (py_[k] * px_[k] + 1.0e-12f);
            if (ref_energy > 1.0e-6f && coh > 0.35f && px_[k] > 1.0e-10f) {
                const float ratio = pb / (px_[k] + 1.0e-12f);
                beta_[k] = 0.98f * beta_[k] + 0.02f * std::min(ratio, 4.0f);
            }
            const float residual = beta_[k] * px_[k];
            float power_gain = (py_[k] - residual) / (py_[k] + 1.0e-8f);
            if (power_gain < 0.126f * 0.126f) power_gain = 0.126f * 0.126f;
            if (power_gain > 1.0f) power_gain = 1.0f;
            const float gain = std::sqrt(power_gain) * voice_[k];
            spec_b[k] *= gain;
        }
        spec_b[256] = std::complex<float>(spec_b[256].real(), 0.0f);
        for (int k = 1; k < 256; ++k) spec_b[512 - k] = std::conj(spec_b[k]);
        fft512(spec_b, true);
        for (int i = 0; i < 512; ++i) {
            const float w = window_[i];
            acc_[i] += spec_b[i].real() * w;
            wacc_[i] += w * w;
        }
        for (int i = 0; i < 128; ++i) {
            const float w = wacc_[i];
            out[i] = acc_[i] / (w > 1.0e-3f ? w : 1.0f);
        }
        std::memmove(acc_, acc_ + 128, (512 - 128) * sizeof(float));
        std::memmove(wacc_, wacc_ + 128, (512 - 128) * sizeof(float));
        std::fill(acc_ + (512 - 128), acc_ + 512, 0.0f);
        std::fill(wacc_ + (512 - 128), wacc_ + 512, 0.0f);
    }

    int measureLag() const {
        int best = 427;
        float best_abs = -1.0f;
        for (int lag = 200; lag <= 900; lag += 4) {
            double cross = 0.0;
            double eb = 0.0;
            double er = 0.0;
            for (int i = 0; i < 4000; i += 4) {
                const float b = beam16_[static_cast<std::size_t>(i + lag)];
                const float r = ref16_[static_cast<std::size_t>(i)];
                cross += static_cast<double>(b) * r;
                eb += static_cast<double>(b) * b;
                er += static_cast<double>(r) * r;
            }
            const float norm = static_cast<float>(std::fabs(cross) / std::sqrt(eb * er + 1.0e-12));
            if (norm > best_abs) {
                best_abs = norm;
                best = lag;
            }
        }
        return best;
    }

    void normalize(const float* x, int n, std::vector<std::int16_t>& pcm) {
        double energy = 0.0;
        float peak = 0.0f;
        for (int i = 0; i < n; ++i) {
            energy += static_cast<double>(x[i]) * x[i];
            peak = std::max(peak, std::fabs(x[i]));
        }
        const double ms = energy / static_cast<double>(n);
        const float db = ms > 0.0 ? static_cast<float>(10.0 * std::log10(ms + 1.0e-20)) : -100.0f;
        if (db > level_) level_ = 0.45f * level_ + 0.55f * db;
        else level_ = 0.80f * level_ + 0.20f * db;
        float want = 0.0f;
        if (level_ > -60.0f) want = std::min(36.0f, std::max(0.0f, -20.0f - level_));
        const float step = want > gain_db_ ? 0.55f : 0.25f;
        gain_db_ += (want - gain_db_) * step;
        float gain_db = gain_db_;
        if (peak > 1.0e-6f) {
            const float room = -3.0f - 20.0f * std::log10(peak);
            if (room < gain_db) gain_db = std::max(0.0f, room);
        }
        const float gain = gain_db < 0.5f ? 1.0f : std::pow(10.0f, gain_db / 20.0f);
        pcm.reserve(pcm.size() + static_cast<std::size_t>(n));
        for (int i = 0; i < n; ++i) {
            const float y = std::max(-1.0f, std::min(1.0f, x[i] * gain));
            pcm.push_back(static_cast<std::int16_t>(std::lrint(y * 32767.0f)));
        }
    }

    float fir_[96]{};
    float hist_b_[96]{};
    float hist_r_[96]{};
    int phase_b_{0};
    int phase_r_{0};
    int lag_{-1};
    float acc_[512]{};
    float wacc_[512]{};
    std::vector<float> beam16_;
    std::vector<float> ref16_;
    int taken_{0};
    float buf_b_[512]{};
    float buf_r_[512]{};
    float window_[512]{};
    float voice_[kBins]{};
    float beta_[kBins]{};
    float py_[kBins]{};
    float px_[kBins]{};
    std::complex<float> cross_[kBins]{};
    float level_{-80.0f};
    float gain_db_{0.0f};
};

}  // namespace jarvis
