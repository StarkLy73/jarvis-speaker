// Восемь лучей по всему кругу, когда колонка молчит.
// Задержки фиксированы: учить их не на чем, опора пустая.

#pragma once

#include <algorithm>
#include <cmath>

namespace jarvis {

class RoomBeams {
public:
    static constexpr int kChannels = 4;
    static constexpr int kBeams = 8;
    static constexpr int kHop = 512;
    static constexpr int kAngles[kBeams] = {0, 45, 90, 135, 180, 225, 270, 315};

    RoomBeams() {
        constexpr double kHalf = 0.058298 / 2.0;
        constexpr double kPos[kChannels][2] = {
            {kHalf, kHalf}, {-kHalf, kHalf}, {-kHalf, -kHalf}, {kHalf, -kHalf},
        };
        for (int b = 0; b < kBeams; ++b) {
            const double az = 6.283185307179586 * static_cast<double>(kAngles[b]) / 360.0;
            double delay[kChannels];
            double dmax = -1.0e300;
            for (int c = 0; c < kChannels; ++c) {
                delay[c] = -(kPos[c][0] * std::cos(az) + kPos[c][1] * std::sin(az)) / 343.0 * 48000.0;
                dmax = std::max(dmax, delay[c]);
            }
            for (int c = 0; c < kChannels; ++c) {
                delay_[b][c] = static_cast<float>(dmax - delay[c]);
            }
        }
    }

    void push(const float in[kChannels][kHop], float out[kBeams][kHop]) {
        for (int i = 0; i < kHop; ++i) {
            for (int c = 0; c < kChannels; ++c) hist_[c][write_] = in[c][i];
            write_ = (write_ + 1) % kHist;
            if (filled_ < kHist) ++filled_;
            for (int b = 0; b < kBeams; ++b) {
                float acc = 0.0f;
                for (int c = 0; c < kChannels; ++c) acc += read(c, delay_[b][c]);
                out[b][i] = acc * 0.25f;
            }
        }
    }

private:
    static constexpr int kHist = 64;

    float read(int channel, float back) const {
        float x = back;
        if (x < 0.0f) x = 0.0f;
        const float limit = static_cast<float>(std::min(filled_, kHist) - 2);
        if (x > limit) x = std::max(0.0f, limit);
        const int i0 = static_cast<int>(x);
        const float frac = x - static_cast<float>(i0);
        const float a = older(channel, i0);
        const float b = older(channel, i0 + 1);
        return (1.0f - frac) * a + frac * b;
    }

    float older(int channel, int back) const {
        int idx = write_ - 1 - back;
        while (idx < 0) idx += kHist;
        return hist_[channel][idx];
    }

    float delay_[kBeams][kChannels]{};
    float hist_[kChannels][kHist]{};
    int write_{0};
    int filled_{0};
};

}  // namespace jarvis
