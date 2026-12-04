// Прогон фильтра по уже записанным микрофонам и опоре.
// usage: aec_offline mic.wav aligned_ref.s16

#include "subband_aec.hpp"

#include <cstdint>
#include <fstream>
#include <iostream>
#include <string>
#include <vector>

namespace {

constexpr int kCh = 4;

bool loadWavS32(const std::string& path, std::vector<float>& interleaved) {
    std::ifstream in(path, std::ios::binary);
    if (!in) return false;
    in.seekg(0, std::ios::end);
    const std::streamoff bytes = in.tellg();
    if (bytes < 44) return false;
    in.seekg(44);
    const std::size_t n = static_cast<std::size_t>(bytes - 44) / sizeof(int32_t);
    std::vector<int32_t> raw(n);
    in.read(reinterpret_cast<char*>(raw.data()), static_cast<std::streamsize>(n * sizeof(int32_t)));
    interleaved.resize(n);
    for (std::size_t i = 0; i < n; ++i) {
        interleaved[i] = static_cast<float>(static_cast<double>(raw[i]) / 2147483648.0);
    }
    return true;
}

bool loadS16(const std::string& path, std::vector<float>& samples) {
    std::ifstream in(path, std::ios::binary);
    if (!in) return false;
    in.seekg(0, std::ios::end);
    const auto bytes = in.tellg();
    in.seekg(0);
    const std::size_t n = static_cast<std::size_t>(bytes) / sizeof(int16_t);
    std::vector<int16_t> raw(n);
    in.read(reinterpret_cast<char*>(raw.data()), static_cast<std::streamsize>(n * sizeof(int16_t)));
    samples.resize(n);
    for (std::size_t i = 0; i < n; ++i) samples[i] = static_cast<float>(raw[i]) / 32768.0f;
    return true;
}

double erle(const std::vector<float>& mic, const std::vector<float>& res, int ch, int a, int b) {
    double m = 0.0;
    double r = 0.0;
    for (int i = a; i < b; ++i) {
        const double xm = mic[static_cast<std::size_t>(i) * kCh + ch];
        const double xr = res[static_cast<std::size_t>(i) * kCh + ch];
        m += xm * xm;
        r += xr * xr;
    }
    return 10.0 * std::log10((m + 1e-20) / (r + 1e-20));
}

}  // namespace

int main(int argc, char** argv) {
    if (argc < 3) {
        std::cerr << "usage: aec_offline mic.wav ref.s16\n";
        return 2;
    }
    std::vector<float> mic;
    std::vector<float> ref;
    if (!loadWavS32(argv[1], mic) || !loadS16(argv[2], ref)) {
        std::cerr << "не прочитать запись\n";
        return 1;
    }
    int frames = static_cast<int>(std::min(mic.size() / kCh, ref.size()));
    frames -= frames % jarvis::SubbandAec::kHop;
    std::vector<float> sum(static_cast<std::size_t>(frames));
    for (int i = 0; i < frames; ++i) {
        double s = 0.0;
        for (int c = 0; c < kCh; ++c) s += mic[static_cast<std::size_t>(i) * kCh + c];
        sum[static_cast<std::size_t>(i)] = static_cast<float>(s / kCh);
    }
    const int shift = jarvis::findRefShift(sum.data(), ref.data(), frames);
    std::cout << "ref_shift=" << shift << "\n";

    jarvis::SubbandAec aec;
    std::vector<float> out_mic;
    std::vector<float> out_res;
    const float gain[kCh] = {1, 1, 1, 1};
    for (int i = 0; i < frames; i += jarvis::SubbandAec::kHop) {
        float hop_mic[kCh][jarvis::SubbandAec::kHop];
        float hop_ref[jarvis::SubbandAec::kHop];
        for (int k = 0; k < jarvis::SubbandAec::kHop; ++k) {
            const int src = i + k + shift;
            hop_ref[k] = (src >= 0 && src < frames) ? ref[static_cast<std::size_t>(src)] : 0.0f;
            for (int c = 0; c < kCh; ++c) {
                hop_mic[c][k] = mic[static_cast<std::size_t>(i + k) * kCh + c];
            }
        }
        float got_mic[kCh][jarvis::SubbandAec::kHop];
        float got_res[kCh][jarvis::SubbandAec::kHop];
        if (!aec.push(hop_mic, hop_ref, gain, got_mic, got_res)) continue;
        for (int k = 0; k < jarvis::SubbandAec::kHop; ++k) {
            for (int c = 0; c < kCh; ++c) {
                out_mic.push_back(got_mic[c][k]);
                out_res.push_back(got_res[c][k]);
            }
        }
    }
    const int out_frames = static_cast<int>(out_mic.size() / kCh);
    const int a = std::min(out_frames, 3 * 48000);
    const int b = out_frames - 1024;
    if (b <= a) {
        std::cerr << "слишком коротко\n";
        return 1;
    }
    std::cout << "out_frames=" << out_frames << "\n";
    for (int c = 0; c < kCh; ++c) {
        std::cout << "ch" << c << " erle=" << erle(out_mic, out_res, c, a, b) << "\n";
    }
    return 0;
}
