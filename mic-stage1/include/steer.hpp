// Направление одного голоса и луч на него.
//
// Оценка — GCC-PHAT по трём парам с первым микрофоном, полоса 1.0–2.8 кГц,
// окно 1024 отсчёта (21 мс), обновление раз в 512 отсчётов. На этой решётке
// задержка между углами квадрата — около 8 отсчётов, выше 2.8 кГц диагональ
// уже путает угол. Дробный пик ищется параболой, без сетки SRP.
//
// Речь — это острый пик в физически допустимой задержке. Источник в центре
// платы (сам динамик и его остаток после эхоподавления) даёт почти нулевые
// задержки и луч не двигает. Тишина и тупой пик тоже не двигают: последний
// уверенный азимут остаётся.
//
// Луч — delay-and-sum с дробной задержкой, пока колонка молчит.
// Пока играет своя музыка, ближние к динамику микрофоны громче на несколько
// децибел, а голос издалека приходит почти одинаково. Тогда луч — это два
// самых тихих канала: у них выше отношение голоса к остатку эха.
// Скачок направления больше 40° принимается только со второго подряд окна.

#pragma once

#include "subband_aec.hpp"

#include <algorithm>
#include <cmath>
#include <complex>
#include <cstdint>
#include <cstring>
#include <iostream>

namespace jarvis {

struct SteerFrame {
    bool voiced{false};
    bool directional{false};
    double azimuth_deg{0.0};
    double raw_deg{-1.0};
    double confidence{0.0};
    double max_lag{0.0};
    double fit_rms{0.0};
    bool moved{false};
    double echo_deg{-1.0};
};

class VoiceSteer {
public:
    static constexpr int kChannels = 4;
    static constexpr int kN = 1024;
    static constexpr int kHop = 512;

    // ref_active — в опоре есть звук. adapting_channels — сколько каналов AEC
    // ещё учится. echo_learned — фильтр уже сошёлся хотя бы на одном канале.
    void setCaptureState(bool ref_active, int adapting_channels, bool echo_learned) {
        ref_active_ = ref_active;
        adapting_n_ = adapting_channels;
        echo_learned_ = echo_learned;
    }

    SteerFrame push(const float in[kChannels][kHop], float* beam) {
        for (int ch = 0; ch < kChannels; ++ch) {
            std::memmove(hist_[ch], hist_[ch] + kHop, (kN - kHop) * sizeof(float));
            std::copy(in[ch], in[ch] + kHop, hist_[ch] + (kN - kHop));
        }
        if (fill_ < kN) fill_ += kHop;

        SteerFrame frame;
        if (fill_ >= kN) {
            measure(frame);
            track(frame);
        }
        if (ref_active_) {
            writeShadow(in, beam);
        } else {
            for (int i = 0; i < kHop; ++i) {
                float sample[kChannels];
                for (int ch = 0; ch < kChannels; ++ch) sample[ch] = in[ch][i];
                beam[i] = beam_.push(sample);
            }
        }
        samples_ += kHop;
        return frame;
    }

    int shadowA() const { return shadow_a_; }
    int shadowB() const { return shadow_b_; }

    int64_t samples() const { return samples_; }

private:
    static constexpr double kPi = 3.14159265358979323846;
    static constexpr double kTwoPi = 6.283185307179586;
    static constexpr double kRate = 48000.0;
    static constexpr double kSpeed = 343.0;
    static constexpr double kHalf = 0.058298 / 2.0;
    static constexpr int kMaxLag = 12;
    static constexpr int kBin0 = 22;
    static constexpr int kBin1 = 59;
    static constexpr double kConf = 0.45;
    static constexpr double kPair = 0.25;
    static constexpr double kMinLag = 1.5;
    static constexpr double kMaxFit = 1.2;
    static constexpr int kAttack = 3;
    static constexpr int kRelease = 30;

    static constexpr double kPos[kChannels][2] = {
        {kHalf, kHalf},
        {-kHalf, kHalf},
        {-kHalf, -kHalf},
        {kHalf, -kHalf},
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

        static double arrival(int mic, double azimuth) {
            const double ux = std::cos(azimuth);
            const double uy = std::sin(azimuth);
            return -(kPos[mic][0] * ux + kPos[mic][1] * uy) / kSpeed * kRate;
        }

        void setTarget(double azimuth) {
            double d[kChannels];
            double dmax = -1.0e300;
            for (int c = 0; c < kChannels; ++c) {
                d[c] = arrival(c, azimuth);
                dmax = std::max(dmax, d[c]);
            }
            for (int c = 0; c < kChannels; ++c) {
                from[c] = delay[c];
                to[c] = dmax - d[c];
            }
            ramp_total = kHop;
            ramp_left = kHop;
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
            for (int c = 0; c < kChannels; ++c) {
                acc += static_cast<double>(read(c, delay[c]));
            }
            return static_cast<float>(acc / static_cast<double>(kChannels));
        }

        float read(int c, double samples_back) const {
            double x = samples_back;
            if (x < 0.0) x = 0.0;
            const double limit = static_cast<double>(std::min(filled, kHist) - 2);
            if (x > limit) x = std::max(0.0, limit);
            const int i0 = static_cast<int>(x);
            const double frac = x - static_cast<double>(i0);
            const double a = static_cast<double>(older(c, i0));
            const double b = static_cast<double>(older(c, i0 + 1));
            return static_cast<float>((1.0 - frac) * a + frac * b);
        }

        float older(int c, int back) const {
            int idx = write - 1 - back;
            while (idx < 0) idx += kHist;
            return hist[c][idx];
        }
    };

    static double wrapPi(double a) {
        while (a > kPi) a -= kTwoPi;
        while (a < -kPi) a += kTwoPi;
        return a;
    }

    // Пол эха по каналам. Всплеск голоса пол не двигает, поэтому выбор
    // не перескакивает на говорящего в середине слова.
    void writeShadow(const float in[kChannels][kHop], float* beam) {
        double power[kChannels];
        for (int c = 0; c < kChannels; ++c) {
            double sum = 0.0;
            for (int i = 0; i < kHop; ++i) {
                const double s = static_cast<double>(in[c][i]);
                sum += s * s;
            }
            power[c] = sum / static_cast<double>(kHop);
        }
        if (shadow_seen_ < 40) {
            for (int c = 0; c < kChannels; ++c) {
                if (shadow_seen_ == 0) echo_floor_[c] = std::max(power[c], 1.0e-12);
                else echo_floor_[c] = 0.8 * echo_floor_[c] + 0.2 * power[c];
            }
            ++shadow_seen_;
        } else {
            for (int c = 0; c < kChannels; ++c) {
                if (power[c] < echo_floor_[c] * 1.8) {
                    echo_floor_[c] = 0.97 * echo_floor_[c] + 0.03 * power[c];
                }
            }
        }
        int first = 0;
        int second = 1;
        if (echo_floor_[second] < echo_floor_[first]) std::swap(first, second);
        for (int c = 2; c < kChannels; ++c) {
            if (echo_floor_[c] < echo_floor_[first]) {
                second = first;
                first = c;
            } else if (echo_floor_[c] < echo_floor_[second]) {
                second = c;
            }
        }
        shadow_a_ = first;
        shadow_b_ = second;
        for (int i = 0; i < kHop; ++i) {
            beam[i] = 0.5f * (in[first][i] + in[second][i]);
        }
    }

    void measure(SteerFrame& frame) {
        std::complex<double> spec[kChannels][kN];
        for (int c = 0; c < kChannels; ++c) {
            for (int i = 0; i < kN; ++i) {
                spec[c][i] = std::complex<double>(static_cast<double>(hist_[c][i]), 0.0);
            }
            fft1024(spec[c], false);
        }

        double bin_pow[kN] = {};
        double peak_pow = 0.0;
        for (int k = kBin0; k <= kBin1; ++k) {
            double power = 0.0;
            for (int c = 0; c < kChannels; ++c) power += std::norm(spec[c][k]);
            bin_pow[k] = power;
            peak_pow = std::max(peak_pow, power);
        }

        double lags[kChannels] = {};
        double pair_conf[kChannels] = {};
        double sum_conf = 0.0;
        double worst = 1.0;
        double max_lag = 0.0;
        for (int c = 1; c < kChannels; ++c) {
            double curve[kMaxLag * 2 + 1];
            int kept = 0;
            for (int k = kBin0; k <= kBin1; ++k) {
                if (bin_pow[k] < 0.1 * peak_pow) continue;
                const double mag = std::abs(spec[c][k] * std::conj(spec[0][k]));
                if (mag > 1.0e-8) ++kept;
            }
            if (kept < 3) {
                worst = 0.0;
                continue;
            }
            const double inv = 1.0 / static_cast<double>(kept);
            int best_i = 0;
            for (int li = 0; li <= kMaxLag * 2; ++li) {
                const int lag = li - kMaxLag;
                double real = 0.0;
                for (int k = kBin0; k <= kBin1; ++k) {
                    if (bin_pow[k] < 0.1 * peak_pow) continue;
                    const std::complex<double> cross = spec[c][k] * std::conj(spec[0][k]);
                    const double mag = std::abs(cross);
                    if (mag <= 1.0e-8) continue;
                    const double phase = kTwoPi * static_cast<double>(k * lag) / static_cast<double>(kN);
                    const std::complex<double> unit = cross / mag;
                    real += unit.real() * std::cos(phase) - unit.imag() * std::sin(phase);
                }
                curve[li] = real * inv;
                if (li == 0 || curve[li] > curve[best_i]) best_i = li;
            }
            double frac = 0.0;
            if (best_i > 0 && best_i < kMaxLag * 2) {
                const double y0 = curve[best_i - 1];
                const double y1 = curve[best_i];
                const double y2 = curve[best_i + 1];
                const double den = y0 - 2.0 * y1 + y2;
                if (den < 0.0) frac = std::max(-0.5, std::min(0.5, 0.5 * (y0 - y2) / den));
            }
            lags[c] = static_cast<double>(best_i - kMaxLag) + frac;
            pair_conf[c] = curve[best_i];
            sum_conf += pair_conf[c];
            worst = std::min(worst, pair_conf[c]);
            max_lag = std::max(max_lag, std::fabs(lags[c]));
        }
        frame.confidence = sum_conf / 3.0;
        frame.max_lag = max_lag;

        const double scale = kRate / kSpeed;
        double ata00 = 0.0;
        double ata01 = 0.0;
        double ata11 = 0.0;
        double atb0 = 0.0;
        double atb1 = 0.0;
        for (int i = 1; i < kChannels; ++i) {
            const double x = -(kPos[i][0] - kPos[0][0]) * scale;
            const double y = -(kPos[i][1] - kPos[0][1]) * scale;
            ata00 += x * x;
            ata01 += x * y;
            ata11 += y * y;
            atb0 += x * lags[i];
            atb1 += y * lags[i];
        }
        const double det = ata00 * ata11 - ata01 * ata01;
        if (std::fabs(det) < 1.0e-9) return;
        const double ux = (atb0 * ata11 - atb1 * ata01) / det;
        const double uy = (ata00 * atb1 - ata01 * atb0) / det;
        const double norm = std::hypot(ux, uy);
        double err2 = 0.0;
        for (int i = 1; i < kChannels; ++i) {
            const double x = -(kPos[i][0] - kPos[0][0]) * scale;
            const double y = -(kPos[i][1] - kPos[0][1]) * scale;
            const double e = x * ux + y * uy - lags[i];
            err2 += e * e;
        }
        frame.fit_rms = std::sqrt(err2 / 3.0);
        const bool sharp = frame.confidence >= kConf && worst >= kPair && max_lag >= kMinLag &&
                           frame.fit_rms <= kMaxFit && norm >= 0.55 && norm <= 1.60;
        if (!sharp) return;
        frame.directional = true;
        double deg = std::atan2(uy, ux) * 180.0 / kPi;
        if (deg < 0.0) deg += 360.0;
        frame.raw_deg = deg;
    }

    void track(SteerFrame& frame) {
        frame.echo_deg = echo_have_ ? echo_deg_ : -1.0;
        // Пока AEC ещё учится, острый пик — динамик или его боковой лепесток.
        // Голос в этот момент не объявляем: его отметит заморозка двойной речи.
        if (frame.directional && ref_active_ && echo_learned_ && adapting_n_ >= 3) {
            double away = 0.0;
            if (echo_have_) {
                away = std::fabs(frame.raw_deg - echo_deg_);
                if (away > 180.0) away = 360.0 - away;
            }
            if (!echo_have_ || away <= 25.0) {
                if (!echo_have_) echo_deg_ = frame.raw_deg;
                else {
                    const double ux = std::cos(echo_deg_ * kPi / 180.0) * 0.8 +
                                      std::cos(frame.raw_deg * kPi / 180.0) * 0.2;
                    const double uy = std::sin(echo_deg_ * kPi / 180.0) * 0.8 +
                                      std::sin(frame.raw_deg * kPi / 180.0) * 0.2;
                    echo_deg_ = std::atan2(uy, ux) * 180.0 / kPi;
                    if (echo_deg_ < 0.0) echo_deg_ += 360.0;
                }
                echo_have_ = true;
            }
            frame.echo_deg = echo_have_ ? echo_deg_ : -1.0;
            frame.directional = false;
        }
        if (ref_active_ && !echo_learned_) frame.directional = false;

        if (frame.directional) {
            ++attack_;
            release_ = kRelease;
        } else {
            attack_ = 0;
            if (release_ > 0) --release_;
        }
        frame.voiced = attack_ >= kAttack || (have_ && release_ > 0 && attack_ > 0);
        // Подтверждённая речь держится ещё kRelease окон после последнего острого кадра.
        if (attack_ >= kAttack) voiced_hold_ = true;
        if (voiced_hold_ && release_ > 0) frame.voiced = true;
        if (release_ == 0) voiced_hold_ = false;

        if (!frame.directional) {
            if (have_) frame.azimuth_deg = held_deg_;
            return;
        }
        if (!frame.voiced) {
            if (have_) frame.azimuth_deg = held_deg_;
            else frame.azimuth_deg = frame.raw_deg;
            return;
        }
        const double az = frame.raw_deg * kPi / 180.0;
        if (!have_) {
            held_ = az;
            held_deg_ = frame.raw_deg;
            have_ = true;
            frame.azimuth_deg = held_deg_;
            frame.moved = true;
            beam_.setTarget(held_);
            return;
        }
        const double jump = std::fabs(wrapPi(az - held_));
        constexpr double kSwitch = 40.0 * kPi / 180.0;
        constexpr double kAgree = 25.0 * kPi / 180.0;
        if (jump > kSwitch) {
            if (cand_n_ > 0 && std::fabs(wrapPi(az - cand_)) <= kAgree) ++cand_n_;
            else {
                cand_ = az;
                cand_n_ = 1;
            }
            if (cand_n_ >= 2 && frame.voiced) {
                held_ = cand_;
                held_deg_ = cand_ * 180.0 / kPi;
                if (held_deg_ < 0.0) held_deg_ += 360.0;
                cand_n_ = 0;
                frame.moved = true;
                beam_.setTarget(held_);
            }
            frame.azimuth_deg = held_deg_;
            return;
        }
        cand_n_ = 0;
        const double ux = std::cos(held_) * 0.75 + std::cos(az) * 0.25;
        const double uy = std::sin(held_) * 0.75 + std::sin(az) * 0.25;
        const double nrm = std::hypot(ux, uy);
        if (nrm > 1.0e-6) {
            held_ = std::atan2(uy, ux);
            held_deg_ = held_ * 180.0 / kPi;
            if (held_deg_ < 0.0) held_deg_ += 360.0;
            beam_.setTarget(held_);
            frame.moved = true;
        }
        frame.azimuth_deg = held_deg_;
    }

    float hist_[kChannels][kN]{};
    int fill_{0};
    int64_t samples_{0};
    int attack_{0};
    int release_{0};
    bool voiced_hold_{false};
    bool have_{false};
    bool ref_active_{false};
    bool echo_learned_{false};
    bool echo_have_{false};
    int adapting_n_{0};
    double echo_deg_{0.0};
    double held_{0.0};
    double held_deg_{0.0};
    double cand_{0.0};
    int cand_n_{0};
    Beam beam_;
    double echo_floor_[kChannels]{};
    int shadow_seen_{0};
    int shadow_a_{0};
    int shadow_b_{1};
};

inline double steerPlaneDelay(int mic, double azimuth) {
    constexpr double kHalf = 0.058298 / 2.0;
    constexpr double kPos[4][2] = {
        {kHalf, kHalf}, {-kHalf, kHalf}, {-kHalf, -kHalf}, {kHalf, -kHalf},
    };
    const double ux = std::cos(azimuth);
    const double uy = std::sin(azimuth);
    return -(kPos[mic][0] * ux + kPos[mic][1] * uy) / 343.0 * 48000.0;
}

inline bool steerSelfTest() {
    constexpr double kPi = 3.14159265358979323846;
    const double angles[] = {0.0, 20.0, 70.0, 130.0, 200.0, 250.0, 310.0, 90.0};
    bool ok = true;
    uint32_t rng = 1U;
    auto noise = [&]() {
        rng = rng * 1664525U + 1013904223U;
        return static_cast<double>(static_cast<int32_t>(rng)) / 2147483648.0;
    };
    const double tones[] = {1200.0, 1600.0, 2000.0, 2400.0};
    for (double deg : angles) {
        const double az = deg * kPi / 180.0;
        double d[4];
        double dmin = 1.0e300;
        for (int c = 0; c < 4; ++c) {
            d[c] = steerPlaneDelay(c, az);
            dmin = std::min(dmin, d[c]);
        }
        for (int c = 0; c < 4; ++c) d[c] -= dmin;
        VoiceSteer steer;
        bool directional = false;
        double got = -1.0;
        double conf = 0.0;
        for (int hop = 0; hop < 4; ++hop) {
            float in[4][VoiceSteer::kHop];
            for (int i = 0; i < VoiceSteer::kHop; ++i) {
                const double t = static_cast<double>(hop * VoiceSteer::kHop + i);
                for (int c = 0; c < 4; ++c) {
                    double s = 0.0;
                    for (double f : tones) {
                        const double phase = 6.283185307179586 * f * (t - d[c]) / 48000.0;
                        s += std::sin(phase);
                    }
                    s = s / 4.0 + noise() * 0.25;
                    in[c][i] = static_cast<float>(s);
                }
            }
            float beam[VoiceSteer::kHop];
            const SteerFrame frame = steer.push(in, beam);
            if (frame.directional) {
                directional = true;
                got = frame.raw_deg;
                conf = frame.confidence;
            }
        }
        double err = 0.0;
        if (directional) {
            err = std::fabs(got - deg);
            if (err > 180.0) err = 360.0 - err;
        }
        const bool pass = directional && err < 8.0;
        std::cout << "selftest az " << deg << " got " << got << " err " << err
                  << " conf " << conf << (pass ? " ok" : " FAIL") << '\n';
        if (!pass) ok = false;
    }

    VoiceSteer center;
    bool center_hit = false;
    for (int hop = 0; hop < 4; ++hop) {
        float in[4][VoiceSteer::kHop];
        for (int i = 0; i < VoiceSteer::kHop; ++i) {
            const double t = static_cast<double>(hop * VoiceSteer::kHop + i);
            double s = 0.0;
            for (double f : tones) s += std::sin(6.283185307179586 * f * t / 48000.0);
            s /= 4.0;
            for (int c = 0; c < 4; ++c) in[c][i] = static_cast<float>(s);
        }
        float beam[VoiceSteer::kHop];
        const SteerFrame frame = center.push(in, beam);
        if (frame.directional || frame.voiced) center_hit = true;
    }
    std::cout << "selftest center " << (center_hit ? "FAIL" : "ok") << '\n';
    if (center_hit) ok = false;
    std::cout << (ok ? "SELFTEST_OK\n" : "SELFTEST_FAIL\n");
    return ok;
}

}  // namespace jarvis
