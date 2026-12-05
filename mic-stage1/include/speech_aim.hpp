// Поиск направления речи на остатке после эхоподавления.
//
// Пока фильтр ещё учится, запоминается, с какой стороны динамик держит
// постоянный уровень. Когда поиск речи включён, адаптация AEC снаружи
// останавливается, и луч встаёт на азимут, где уровень вырос сильнее всего
// относительно этого пола и который не совпадает с динамиком.

#pragma once

#include <algorithm>
#include <cmath>
#include <cstring>

namespace jarvis {

struct SpeechAim {
    static constexpr int kChannels = 4;
    static constexpr int kHop = 512;
    static constexpr int kAngles = 18;
    static constexpr int kHist = 24;

    struct Aim {
        float azimuth_deg{0.0f};
        float ratio{1.0f};
        bool listening{false};
    };

    SpeechAim() {
        constexpr double kHalf = 0.058298 / 2.0;
        constexpr double kPos[kChannels][2] = {
            {kHalf, kHalf}, {-kHalf, kHalf}, {-kHalf, -kHalf}, {kHalf, -kHalf},
        };
        for (int a = 0; a < kAngles; ++a) {
            const double az = 6.283185307179586 * static_cast<double>(a) / static_cast<double>(kAngles);
            double delay[kChannels];
            double dmax = -1.0e300;
            for (int c = 0; c < kChannels; ++c) {
                delay[c] = -(kPos[c][0] * std::cos(az) + kPos[c][1] * std::sin(az)) / 343.0 * 48000.0;
                dmax = std::max(dmax, delay[c]);
            }
            for (int c = 0; c < kChannels; ++c) {
                const double samples = dmax - delay[c];
                lag_i_[a][c] = static_cast<int>(samples);
                lag_f_[a][c] = static_cast<float>(samples - static_cast<double>(lag_i_[a][c]));
            }
        }
        for (int a = 0; a < kAngles; ++a) floor_[a] = 1.0e-8f;
        // Полосовой фильтр около 1.8 кГц: там решётка различает угол, а бас музыки нет.
        const double w0 = 6.283185307179586 * 1800.0 / 48000.0;
        const double alpha = std::sin(w0) / (2.0 * 0.7);
        const double a0 = 1.0 + alpha;
        b0_ = static_cast<float>(alpha / a0);
        b2_ = static_cast<float>(-alpha / a0);
        a1_ = static_cast<float>(-2.0 * std::cos(w0) / a0);
        a2_ = static_cast<float>((1.0 - alpha) / a0);
    }

    Aim push(const float in[kChannels][kHop], float* beam, bool tracking_ready) {
        for (int c = 0; c < kChannels; ++c) {
            std::memmove(hist_[c], hist_[c] + kHop, kHist * sizeof(float));
            std::copy(in[c], in[c] + kHop, hist_[c] + kHist);
        }
        if (filled_ < kHist + kHop) filled_ += kHop;

        float energy[kAngles];
        int loud = 0;
        for (int a = 0; a < kAngles; ++a) {
            energy[a] = bandEnergy(a);
            if (energy[a] > energy[loud]) loud = a;
            if (seen_ < 30) {
                floor_[a] = energy[a] + 1.0e-12f;
            } else if (energy[a] < floor_[a]) {
                floor_[a] = 0.80f * floor_[a] + 0.20f * energy[a];
            } else {
                floor_[a] = 0.992f * floor_[a] + 0.008f * energy[a];
            }
        }
        if (seen_ > 20) {
            int peak = 0;
            for (int a = 1; a < kAngles; ++a) {
                if (floor_[a] > floor_[peak]) peak = a;
            }
            echo_ = peak;
        }

        if (tracking_ready) ++ready_;
        const bool listening = ready_ >= 40;
        if (ready_ == 40) speech_ = wrap(echo_ + kAngles / 2);
        int speech = wrap(echo_ + kAngles / 2);
        float best_ratio = 1.0f;
        if (listening) {
            for (int a = 0; a < kAngles; ++a) {
                if (separation(a, echo_) < 3) continue;
                const float ratio = energy[a] / (floor_[a] + 1.0e-12f);
                if (ratio > best_ratio) {
                    best_ratio = ratio;
                    speech = a;
                }
            }
            if (have_speech_ && separation(speech, speech_) <= 1) {
                speech_ = speech;
            } else if (best_ratio > held_ratio_ * 1.12f) {
                ++switch_;
                if (switch_ >= 2 || !have_speech_) {
                    speech_ = speech;
                    have_speech_ = true;
                    switch_ = 0;
                }
            } else {
                switch_ = 0;
                speech = speech_;
            }
            held_ratio_ = best_ratio;
            speech = speech_;
        } else {
            speech_ = speech;
        }

        steer(speech, beam);
        ++seen_;
        Aim aim;
        aim.azimuth_deg = static_cast<float>(speech * (360 / kAngles));
        aim.ratio = best_ratio;
        aim.listening = listening;
        return aim;
    }

private:
    static int wrap(int a) {
        while (a < 0) a += kAngles;
        while (a >= kAngles) a -= kAngles;
        return a;
    }

    static int separation(int a, int b) {
        int d = std::abs(a - b);
        if (d > kAngles / 2) d = kAngles - d;
        return d;
    }

    float bandEnergy(int angle) {
        float z1 = z1_[angle];
        float z2 = z2_[angle];
        double sum = 0.0;
        for (int i = 0; i < kHop; ++i) {
            const float x = sample(angle, i);
            const float y = b0_ * x + z1;
            z1 = -a1_ * y + z2;
            z2 = b2_ * x - a2_ * y;
            sum += static_cast<double>(y) * static_cast<double>(y);
        }
        z1_[angle] = z1;
        z2_[angle] = z2;
        return static_cast<float>(sum / static_cast<double>(kHop));
    }

    float sample(int angle, int index) const {
        float acc = 0.0f;
        for (int c = 0; c < kChannels; ++c) {
            const int back = lag_i_[angle][c];
            const int at = kHist + index - back;
            const float a = hist_[c][at];
            const float b = hist_[c][std::max(0, at - 1)];
            acc += a + lag_f_[angle][c] * (b - a);
        }
        return acc * 0.25f;
    }

    void steer(int angle, float* beam) const {
        if (filled_ < 8) {
            std::fill(beam, beam + kHop, 0.0f);
            return;
        }
        for (int i = 0; i < kHop; ++i) beam[i] = sample(angle, i);
    }

    int lag_i_[kAngles][kChannels]{};
    float lag_f_[kAngles][kChannels]{};
    float hist_[kChannels][kHist + kHop]{};
    float floor_[kAngles]{};
    float z1_[kAngles]{};
    float z2_[kAngles]{};
    float b0_{0};
    float b2_{0};
    float a1_{0};
    float a2_{0};
    int echo_{0};
    int speech_{0};
    int seen_{0};
    int ready_{0};
    int filled_{0};
    int switch_{0};
    float held_ratio_{1.0f};
    bool have_speech_{false};
};

}  // namespace jarvis
