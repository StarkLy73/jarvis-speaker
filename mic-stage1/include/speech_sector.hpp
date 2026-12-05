// Веер лучей на половине, противоположной динамику.
//
// Один азимут на расстоянии около метра не накрывает каждый повтор:
// остаток музыки сдвигает картинку, и удачный угол гуляет на десятки
// градусов при почти одинаковом уровне. Пока эхоподавление учится,
// здесь копится его пространственная ковариация. Затем веса замирают,
// и каждый кадр отдаёт восемь MVDR-лучей. Детектор кодового слова
// оставляет самый сильный отклик.

#pragma once

#include "wake_front.hpp"

#include <algorithm>
#include <cmath>
#include <complex>
#include <cstdint>
#include <cstdio>
#include <cstring>

namespace jarvis {

struct SpeechSector {
    static constexpr int kChannels = 4;
    static constexpr int kHop = 512;
    static constexpr int kN = 512;
    static constexpr int kBins = kN / 2 + 1;
    static constexpr int kBeams = 8;
    static constexpr int kAngles[kBeams] = {180, 200, 220, 240, 260, 280, 300, 320};

    SpeechSector() {
        constexpr double kHalf = 0.058298 / 2.0;
        constexpr double kPos[kChannels][2] = {
            {kHalf, kHalf}, {-kHalf, kHalf}, {-kHalf, -kHalf}, {kHalf, -kHalf},
        };
        for (int i = 0; i < kN; ++i) {
            window_[i] = 0.5f - 0.5f * std::cos(6.283185307179586f * static_cast<float>(i) / static_cast<float>(kN - 1));
        }
        for (int b = 0; b < kBeams; ++b) {
            const double az = 6.283185307179586 * static_cast<double>(kAngles[b]) / 360.0;
            double delay[kChannels];
            double dmax = -1.0e300;
            for (int c = 0; c < kChannels; ++c) {
                delay[c] = -(kPos[c][0] * std::cos(az) + kPos[c][1] * std::sin(az)) / 343.0 * 48000.0;
                dmax = std::max(dmax, delay[c]);
            }
            for (int c = 0; c < kChannels; ++c) delay[c] = dmax - delay[c];
            for (int k = 0; k < kBins; ++k) {
                const double freq = 48000.0 * static_cast<double>(k) / static_cast<double>(kN);
                for (int c = 0; c < kChannels; ++c) {
                    const double phase = -6.283185307179586 * freq * delay[c];
                    steer_[b][k][c] = std::complex<float>(
                        static_cast<float>(std::cos(phase)), static_cast<float>(std::sin(phase)));
                }
            }
        }
    }

    // allow_learn: ковариация ещё копится. Когда становится false, веса фиксируются.
    bool push(const float in[kChannels][kHop], float out[kBeams][kHop], bool allow_learn) {
        bool ready = frozen_;
        for (int part = 0; part < 2; ++part) {
            float frame[kChannels][kN / 2];
            for (int c = 0; c < kChannels; ++c) {
                for (int i = 0; i < kN / 2; ++i) frame[c][i] = in[c][part * (kN / 2) + i];
            }
            ready = ingest(frame, out, part * (kN / 2), allow_learn);
        }
        return ready;
    }

    bool frozen() const { return frozen_; }

    bool writeWeights(const char* path) const {
        if (!frozen_) return false;
        std::FILE* file = std::fopen(path, "wb");
        if (file == nullptr) return false;
        const std::int32_t dims[3] = {kBeams, kBins, kChannels};
        const bool ok = std::fwrite(dims, sizeof(dims), 1, file) == 1
            && std::fwrite(weight_, sizeof(weight_), 1, file) == 1;
        std::fclose(file);
        return ok;
    }

private:
    bool ingest(const float frame[kChannels][kN / 2], float out[kBeams][kHop], int at, bool allow_learn) {
        for (int c = 0; c < kChannels; ++c) {
            std::memmove(hist_[c], hist_[c] + kN / 2, (kN / 2) * sizeof(float));
            std::copy(frame[c], frame[c] + kN / 2, hist_[c] + kN / 2);
        }
        std::complex<float> spec[kChannels][kN];
        for (int c = 0; c < kChannels; ++c) {
            for (int i = 0; i < kN; ++i) {
                spec[c][i] = std::complex<float>(hist_[c][i] * window_[i], 0.0f);
            }
            fft512(spec[c], false);
        }
        if (!frozen_) {
            if (allow_learn) {
                if (seen_ >= 4) accumulate(spec);
                ++seen_;
            } else if (seen_ >= 8) {
                freeze();
            }
        }
        for (int b = 0; b < kBeams; ++b) {
            std::complex<float> Y[kN];
            if (!frozen_) {
                std::fill(out[b] + at, out[b] + at + kN / 2, 0.0f);
                continue;
            }
            for (int k = 0; k < kBins; ++k) {
                std::complex<float> sum = 0.0f;
                for (int c = 0; c < kChannels; ++c) {
                    sum += std::conj(weight_[b][k][c]) * spec[c][k];
                }
                Y[k] = sum;
            }
            Y[kBins - 1] = std::complex<float>(Y[kBins - 1].real(), 0.0f);
            for (int k = 1; k < kBins - 1; ++k) Y[kN - k] = std::conj(Y[k]);
            fft512(Y, true);
            for (int i = 0; i < kN; ++i) {
                const float w = window_[i];
                ola_[b][i] += Y[i].real() * w;
                if (b == 0) wsum_[i] += w * w;
            }
            for (int i = 0; i < kN / 2; ++i) {
                const float w = wsum_[i];
                out[b][at + i] = ola_[b][i] / (w > 1.0e-3f ? w : 1.0f);
            }
        }
        if (frozen_) {
            for (int b = 0; b < kBeams; ++b) {
                std::memmove(ola_[b], ola_[b] + kN / 2, (kN / 2) * sizeof(float));
                std::fill(ola_[b] + kN / 2, ola_[b] + kN, 0.0f);
            }
            std::memmove(wsum_, wsum_ + kN / 2, (kN / 2) * sizeof(float));
            std::fill(wsum_ + kN / 2, wsum_ + kN, 0.0f);
        }
        return frozen_;
    }

    void accumulate(const std::complex<float> spec[kChannels][kN]) {
        for (int k = 0; k < kBins; ++k) {
            const float freq = 48000.0f * static_cast<float>(k) / static_cast<float>(kN);
            if (freq < 300.0f || freq > 3500.0f) continue;
            for (int r = 0; r < kChannels; ++r) {
                for (int c = 0; c < kChannels; ++c) {
                    cov_[k][r][c] += spec[r][k] * std::conj(spec[c][k]);
                }
            }
            ++cov_n_[k];
        }
    }

    void freeze() {
        for (int k = 0; k < kBins; ++k) {
            std::complex<float> cov[kChannels][kChannels];
            const float inv_n = cov_n_[k] > 0 ? 1.0f / static_cast<float>(cov_n_[k]) : 0.0f;
            float trace = 0.0f;
            for (int r = 0; r < kChannels; ++r) {
                for (int c = 0; c < kChannels; ++c) cov[r][c] = cov_[k][r][c] * inv_n;
                trace += cov[r][r].real();
            }
            const float ridge = 0.05f * trace / static_cast<float>(kChannels) + 1.0e-6f;
            for (int r = 0; r < kChannels; ++r) cov[r][r] += ridge;
            std::complex<float> inverse[kChannels][kChannels];
            if (!invert4(cov, inverse)) {
                for (int r = 0; r < kChannels; ++r) {
                    for (int c = 0; c < kChannels; ++c) inverse[r][c] = 0.0f;
                    inverse[r][r] = 1.0f;
                }
            }
            for (int b = 0; b < kBeams; ++b) {
                std::complex<float> solved[kChannels];
                for (int r = 0; r < kChannels; ++r) {
                    std::complex<float> sum = 0.0f;
                    for (int c = 0; c < kChannels; ++c) sum += inverse[r][c] * steer_[b][k][c];
                    solved[r] = sum;
                }
                std::complex<float> denom = 0.0f;
                for (int c = 0; c < kChannels; ++c) denom += std::conj(steer_[b][k][c]) * solved[c];
                const std::complex<float> gain = 1.0f / (denom + std::complex<float>(1.0e-8f, 0.0f));
                for (int c = 0; c < kChannels; ++c) weight_[b][k][c] = solved[c] * gain;
            }
        }
        frozen_ = true;
    }

    static bool invert4(const std::complex<float> m[kChannels][kChannels],
                        std::complex<float> inv[kChannels][kChannels]) {
        std::complex<float> a[kChannels][kChannels * 2];
        for (int r = 0; r < kChannels; ++r) {
            for (int c = 0; c < kChannels; ++c) a[r][c] = m[r][c];
            for (int c = 0; c < kChannels; ++c) {
                a[r][c + kChannels] = (r == c) ? std::complex<float>(1.0f, 0.0f) : std::complex<float>(0.0f, 0.0f);
            }
        }
        for (int col = 0; col < kChannels; ++col) {
            int pivot = col;
            float best = std::abs(a[col][col]);
            for (int r = col + 1; r < kChannels; ++r) {
                const float mag = std::abs(a[r][col]);
                if (mag > best) {
                    best = mag;
                    pivot = r;
                }
            }
            if (best < 1.0e-12f) return false;
            if (pivot != col) {
                for (int c = 0; c < kChannels * 2; ++c) std::swap(a[col][c], a[pivot][c]);
            }
            const std::complex<float> div = a[col][col];
            for (int c = 0; c < kChannels * 2; ++c) a[col][c] /= div;
            for (int r = 0; r < kChannels; ++r) {
                if (r == col) continue;
                const std::complex<float> factor = a[r][col];
                for (int c = 0; c < kChannels * 2; ++c) a[r][c] -= factor * a[col][c];
            }
        }
        for (int r = 0; r < kChannels; ++r) {
            for (int c = 0; c < kChannels; ++c) inv[r][c] = a[r][c + kChannels];
        }
        return true;
    }

    float window_[kN]{};
    float hist_[kChannels][kN]{};
    float ola_[kBeams][kN]{};
    float wsum_[kN]{};
    std::complex<float> steer_[kBeams][kBins][kChannels]{};
    std::complex<float> cov_[kBins][kChannels][kChannels]{};
    std::complex<float> weight_[kBeams][kBins][kChannels]{};
    int cov_n_[kBins]{};
    int seen_{0};
    bool frozen_{false};
};

}  // namespace jarvis
