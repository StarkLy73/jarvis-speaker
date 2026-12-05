#include "spsc_ring.hpp"

#include <alsa/asoundlib.h>

#include <array>
#include <algorithm>
#include <cmath>
#include <ctime>
#include <atomic>
#include <chrono>
#include <csignal>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <limits>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

namespace {
constexpr unsigned kRate = 48000;
constexpr unsigned kChannels = 4;
constexpr unsigned kFramesPerBlock = 480;
constexpr std::size_t kQueueCapacity = 65; // 64 usable slots
constexpr std::size_t kSamplesPerBlock =
    static_cast<std::size_t>(kFramesPerBlock) * kChannels;

std::atomic<bool> g_running{true};

void signalHandler(int) { g_running.store(false, std::memory_order_relaxed); }

int64_t monotonicNs() {
    timespec ts{};
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return 0;
    return static_cast<int64_t>(ts.tv_sec) * 1000000000LL + ts.tv_nsec;
}

struct AudioBlock {
    uint64_t sequence{};
    int64_t timestamp_ns{}; // estimated timestamp of first frame, CLOCK_MONOTONIC
    uint32_t frames{};
    uint32_t channels{};
    uint32_t sample_rate{};
    uint32_t bytes_per_sample{};
    std::array<int32_t, kSamplesPerBlock> samples{};
    uint64_t xruns_total{};
};

struct SharedStats {
    std::atomic<uint64_t> queue_drops{0};
    std::atomic<uint64_t> xruns{0};
    std::atomic<uint64_t> read_errors{0};
    std::atomic<uint64_t> captured_blocks{0};
};

bool writeWavHeader(std::ofstream& out, uint32_t channels,
                    uint32_t rate, uint16_t bits, uint32_t dataBytes) {
    const uint32_t byteRate = rate * channels * (bits / 8U);
    const uint16_t blockAlign = static_cast<uint16_t>(channels * (bits / 8U));
    const uint32_t riffSize = 36U + dataBytes;
    out.seekp(0);
    out.write("RIFF", 4);
    out.write(reinterpret_cast<const char*>(&riffSize), 4);
    out.write("WAVE", 4);
    out.write("fmt ", 4);
    const uint32_t fmtSize = 16;
    const uint16_t pcm = 1;
    out.write(reinterpret_cast<const char*>(&fmtSize), 4);
    out.write(reinterpret_cast<const char*>(&pcm), 2);
    out.write(reinterpret_cast<const char*>(&channels), 2);
    out.write(reinterpret_cast<const char*>(&rate), 4);
    out.write(reinterpret_cast<const char*>(&byteRate), 4);
    out.write(reinterpret_cast<const char*>(&blockAlign), 2);
    out.write(reinterpret_cast<const char*>(&bits), 2);
    out.write("data", 4);
    out.write(reinterpret_cast<const char*>(&dataBytes), 4);
    return static_cast<bool>(out);
}

struct AlsaConfig {
    snd_pcm_format_t format{SND_PCM_FORMAT_UNKNOWN};
    unsigned actual_rate{};
    snd_pcm_uframes_t period{};
    snd_pcm_uframes_t buffer{};
    unsigned bits{};
};

bool configureCapture(snd_pcm_t* pcm, AlsaConfig& cfg) {
    snd_pcm_hw_params_t* hw = nullptr;
    snd_pcm_hw_params_alloca(&hw);

    int rc = snd_pcm_hw_params_any(pcm, hw);
    if (rc < 0) {
        std::cerr << "snd_pcm_hw_params_any: " << snd_strerror(rc) << '\n';
        return false;
    }

    unsigned channels = kChannels;
    unsigned rate = kRate;
    int dir = 0;

    if ((rc = snd_pcm_hw_params_set_access(pcm, hw,
            SND_PCM_ACCESS_RW_INTERLEAVED)) < 0) {
        std::cerr << "Interleaved access unsupported: " << snd_strerror(rc) << '\n';
        return false;
    }
    if ((rc = snd_pcm_hw_params_set_channels(pcm, hw, channels)) < 0) {
        std::cerr << "Cannot set 4 channels: " << snd_strerror(rc) << '\n';
        return false;
    }

    // Prefer S32_LE; fall back only to S16_LE. We do not silently reinterpret samples.
    snd_pcm_format_t chosen = SND_PCM_FORMAT_UNKNOWN;
    for (const auto candidate : {SND_PCM_FORMAT_S32_LE, SND_PCM_FORMAT_S16_LE}) {
        snd_pcm_hw_params_t* trial = nullptr;
        snd_pcm_hw_params_alloca(&trial);
        snd_pcm_hw_params_copy(trial, hw);
        if (snd_pcm_hw_params_set_format(pcm, trial, candidate) >= 0) {
            chosen = candidate;
            snd_pcm_hw_params_copy(hw, trial);
            break;
        }
    }
    if (chosen == SND_PCM_FORMAT_UNKNOWN) {
        std::cerr << "Neither S32_LE nor S16_LE is supported by this device\n";
        return false;
    }

    if ((rc = snd_pcm_hw_params_set_rate_near(pcm, hw, &rate, &dir)) < 0) {
        std::cerr << "Cannot set sample rate: " << snd_strerror(rc) << '\n';
        return false;
    }

    snd_pcm_uframes_t period = kFramesPerBlock;
    dir = 0;
    if ((rc = snd_pcm_hw_params_set_period_size_near(pcm, hw, &period, &dir)) < 0) {
        std::cerr << "Cannot set period: " << snd_strerror(rc) << '\n';
        return false;
    }

    snd_pcm_uframes_t buffer = period * 4U;
    if ((rc = snd_pcm_hw_params_set_buffer_size_near(pcm, hw, &buffer)) < 0) {
        std::cerr << "Cannot set buffer size: " << snd_strerror(rc) << '\n';
        return false;
    }

    if ((rc = snd_pcm_hw_params(pcm, hw)) < 0) {
        std::cerr << "Applying ALSA parameters failed: " << snd_strerror(rc) << '\n';
        return false;
    }

    // Read back the actual negotiated hardware parameters.
    snd_pcm_hw_params_t* actual = nullptr;
    snd_pcm_hw_params_alloca(&actual);
    if ((rc = snd_pcm_hw_params_current(pcm, actual)) < 0) {
        std::cerr << "Reading actual ALSA parameters failed: " << snd_strerror(rc) << '\n';
        return false;
    }
    unsigned actualChannels = 0;
    snd_pcm_format_t actualFormat{};
    snd_pcm_uframes_t actualPeriod = 0, actualBuffer = 0;
    dir = 0;
    snd_pcm_hw_params_get_channels(actual, &actualChannels);
    snd_pcm_hw_params_get_format(actual, &actualFormat);
    snd_pcm_hw_params_get_rate(actual, &cfg.actual_rate, &dir);
    snd_pcm_hw_params_get_period_size(actual, &actualPeriod, &dir);
    snd_pcm_hw_params_get_buffer_size(actual, &actualBuffer);

    if (actualChannels != kChannels || cfg.actual_rate != kRate ||
        actualFormat != chosen) {
        std::cerr << "Negotiated configuration differs from required: channels="
                  << actualChannels << ", rate=" << cfg.actual_rate
                  << ", format=" << snd_pcm_format_name(actualFormat) << '\n';
        return false;
    }

    cfg.format = actualFormat;
    cfg.period = actualPeriod;
    cfg.buffer = actualBuffer;
    cfg.bits = static_cast<unsigned>(snd_pcm_format_physical_width(actualFormat));
    std::cout << "ALSA actual configuration:\n"
              << "  channels: " << actualChannels << '\n'
              << "  rate: " << cfg.actual_rate << '\n'
              << "  format: " << snd_pcm_format_name(cfg.format) << '\n'
              << "  period: " << cfg.period << " frames ("
              << (1000.0 * static_cast<double>(cfg.period) / cfg.actual_rate)
              << " ms)\n"
              << "  buffer: " << cfg.buffer << " frames ("
              << (1000.0 * static_cast<double>(cfg.buffer) / cfg.actual_rate)
              << " ms)\n";
    return true;
}

void writerThread(SpscRing<AudioBlock, kQueueCapacity>& queue,
                  const SharedStats& stats, const std::string& wavPath,
                  const std::string& csvPath, unsigned bits) {
    std::ofstream wav(wavPath, std::ios::binary | std::ios::trunc);
    std::ofstream csv(csvPath, std::ios::out | std::ios::trunc);
    if (!wav || !csv) {
        std::cerr << "Cannot open output files\n";
        g_running.store(false);
        return;
    }
    writeWavHeader(wav, kChannels, kRate, static_cast<uint16_t>(bits), 0);
    csv << "sequence,timestamp_monotonic_ns,frames,rms_m1,rms_m2,rms_m3,rms_m4,"
           "peak_m1,peak_m2,peak_m3,peak_m4,xruns_total,queue_drops_total\n";

    uint64_t dataBytes = 0;
    AudioBlock block{};
    for (;;) {
        if (!queue.pop(block)) {
            if (!g_running.load(std::memory_order_relaxed)) break;
            std::this_thread::sleep_for(std::chrono::milliseconds(1));
            continue;
        }

        const std::size_t n = static_cast<std::size_t>(block.frames) * kChannels;
        const std::size_t bytes = n * (bits / 8U);
        if (bits == 32U) {
            wav.write(reinterpret_cast<const char*>(block.samples.data()),
                      static_cast<std::streamsize>(bytes));
        } else {
            std::array<int16_t, kSamplesPerBlock> pcm16{};
            for (std::size_t i = 0; i < n; ++i)
                pcm16[i] = static_cast<int16_t>(block.samples[i]);
            wav.write(reinterpret_cast<const char*>(pcm16.data()),
                      static_cast<std::streamsize>(bytes));
        }
        dataBytes += bytes;

        std::array<double, kChannels> sumSq{};
        std::array<int64_t, kChannels> peak{};
        for (uint32_t f = 0; f < block.frames; ++f) {
            for (uint32_t ch = 0; ch < kChannels; ++ch) {
                const int32_t raw = block.samples[static_cast<std::size_t>(f) * kChannels + ch];
                int64_t value = raw;
                if (bits == 16U) value = static_cast<int16_t>(raw);
                const double normalized = bits == 16U
                    ? static_cast<double>(value) / 32768.0
                    : static_cast<double>(value) / 2147483648.0;
                sumSq[ch] += normalized * normalized;
                const int64_t absValue = value < 0 ? -value : value;
                if (absValue > peak[ch]) peak[ch] = absValue;
            }
        }

        csv << block.sequence << ',' << block.timestamp_ns << ',' << block.frames;
        for (uint32_t ch = 0; ch < kChannels; ++ch) {
            const double rms = std::sqrt(sumSq[ch] / block.frames);
            csv << ',' << std::setprecision(7) << rms;
        }
        for (uint32_t ch = 0; ch < kChannels; ++ch) {
            const double peakNorm = bits == 16U
                ? static_cast<double>(peak[ch]) / 32768.0
                : static_cast<double>(peak[ch]) / 2147483648.0;
            csv << ',' << std::setprecision(7) << peakNorm;
        }
        csv << ',' << block.xruns_total << ','
            << stats.queue_drops.load(std::memory_order_relaxed) << '\n';

        if (!wav || !csv) {
            std::cerr << "Disk write error\n";
            g_running.store(false);
            break;
        }
    }

    if (dataBytes <= std::numeric_limits<uint32_t>::max()) {
        writeWavHeader(wav, kChannels, kRate, static_cast<uint16_t>(bits),
                       static_cast<uint32_t>(dataBytes));
    } else {
        std::cerr << "WAV exceeded classic RIFF 4 GiB limit; header size is truncated\n";
    }
    wav.flush();
    csv.flush();
}

void captureThread(snd_pcm_t* pcm, const AlsaConfig& cfg,
                   SpscRing<AudioBlock, kQueueCapacity>& queue,
                   SharedStats& stats) {
    AudioBlock block{};
    block.frames = kFramesPerBlock;
    block.channels = kChannels;
    block.sample_rate = kRate;
    block.bytes_per_sample = cfg.bits / 8U;

    std::vector<uint8_t> rawBuffer(kSamplesPerBlock * (cfg.bits / 8U));
    uint64_t sequence = 0;
    uint64_t xrunCount = 0;

    while (g_running.load(std::memory_order_relaxed)) {
        snd_pcm_uframes_t received = 0;
        const int64_t readStart = monotonicNs();
        while (received < kFramesPerBlock && g_running.load(std::memory_order_relaxed)) {
            const snd_pcm_uframes_t remaining = kFramesPerBlock - received;
            const auto offset = static_cast<std::size_t>(received) * kChannels *
                                (cfg.bits / 8U);
            void* destination = rawBuffer.data() + offset;
            const snd_pcm_sframes_t rc = snd_pcm_readi(pcm, destination, remaining);

            if (rc == -EINTR) continue;
            if (rc < 0) {
                const int recovered = snd_pcm_recover(pcm, static_cast<int>(rc), 1);
                if (rc == -EPIPE || rc == -ESTRPIPE) {
                    ++xrunCount;
                    stats.xruns.fetch_add(1, std::memory_order_relaxed);
                }
                if (recovered < 0) {
                    std::cerr << "ALSA recovery failed: " << snd_strerror(recovered) << '\n';
                    stats.read_errors.fetch_add(1, std::memory_order_relaxed);
                    g_running.store(false);
                    break;
                }
                continue;
            }
            if (rc == 0) continue;
            received += static_cast<snd_pcm_uframes_t>(rc);
        }
        if (!g_running.load(std::memory_order_relaxed) || received != kFramesPerBlock) break;

        // Capture timestamp is an estimate for the first frame in this block.
        // It is based on monotonic time after read minus block duration; precise
        // ALSA hardware timestamps are a follow-up calibration item.
        const int64_t readEnd = monotonicNs();
        block.timestamp_ns = readEnd -
            static_cast<int64_t>(1000000000LL * kFramesPerBlock / kRate);
        (void)readStart;

        if (cfg.bits == 32U) {
            std::memcpy(block.samples.data(), rawBuffer.data(),
                        kSamplesPerBlock * sizeof(int32_t));
        } else {
            const auto* pcm16 = reinterpret_cast<const int16_t*>(rawBuffer.data());
            for (std::size_t i = 0; i < kSamplesPerBlock; ++i)
                block.samples[i] = pcm16[i];
        }
        block.sequence = sequence++;
        block.xruns_total = xrunCount;

        if (!queue.push(block)) {
            stats.queue_drops.fetch_add(1, std::memory_order_relaxed);
        } else {
            stats.captured_blocks.fetch_add(1, std::memory_order_relaxed);
        }
    }
}
} // namespace

int main(int argc, char** argv) {
    std::string device = "default";
    std::string wavPath = "capture.wav";
    std::string csvPath = "metrics.csv";
    if (argc > 1) device = argv[1];
    if (argc > 2) wavPath = argv[2];
    if (argc > 3) csvPath = argv[3];

    std::signal(SIGINT, signalHandler);
    std::signal(SIGTERM, signalHandler);

    snd_pcm_t* pcm = nullptr;
    int rc = snd_pcm_open(&pcm, device.c_str(), SND_PCM_STREAM_CAPTURE, 0);
    if (rc < 0) {
        std::cerr << "Cannot open ALSA capture device '" << device
                  << "': " << snd_strerror(rc) << '\n';
        return 1;
    }

    AlsaConfig cfg{};
    if (!configureCapture(pcm, cfg)) {
        snd_pcm_close(pcm);
        return 2;
    }

    rc = snd_pcm_prepare(pcm);
    if (rc < 0) {
        std::cerr << "snd_pcm_prepare: " << snd_strerror(rc) << '\n';
        snd_pcm_close(pcm);
        return 3;
    }

    SpscRing<AudioBlock, kQueueCapacity> queue;
    SharedStats stats;
    std::thread writer(writerThread, std::ref(queue), std::cref(stats),
                       wavPath, csvPath, cfg.bits);
    std::thread capture(captureThread, pcm, std::cref(cfg),
                        std::ref(queue), std::ref(stats));

    std::cout << "Recording. Press Ctrl+C to stop.\n"
              << "WAV: " << wavPath << "\nCSV: " << csvPath << '\n';

    capture.join();
    g_running.store(false);
    writer.join();

    snd_pcm_drop(pcm);
    snd_pcm_close(pcm);

    std::cout << "\nCapture summary:\n"
              << "  queued blocks: " << stats.captured_blocks.load() << '\n'
              << "  queue drops: " << stats.queue_drops.load() << '\n'
              << "  XRUNs: " << stats.xruns.load() << '\n'
              << "  read errors: " << stats.read_errors.load() << '\n';
    return stats.read_errors.load() == 0 ? 0 : 4;
}
