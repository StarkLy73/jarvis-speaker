"""Block NLMS on the aligned sweep. One partition and a few lengths."""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

RATE = 48000


def load(path: Path):
    raw = (path / "mic.wav").read_bytes()
    pcm = np.frombuffer(raw[44:], dtype="<i4").astype(np.float32) / np.float32(2147483648.0)
    pcm = pcm[: pcm.size - pcm.size % 4].reshape(-1, 4)
    ref = np.frombuffer((path / "aligned_ref.s16").read_bytes(), dtype="<i2").astype(np.float32) / np.float32(32768.0)
    n = min(len(pcm), len(ref))
    return pcm[:n], ref[:n]


def mdf(mic, ref, hop, npart, mu, adapt_after=0):
    nfft = hop * 2
    W = np.zeros((npart, nfft // 2 + 1), np.complex64)
    X = np.zeros((npart, nfft // 2 + 1), np.complex64)
    P = np.zeros(nfft // 2 + 1, np.float32)
    prev = np.zeros(hop, np.float32)
    out = np.empty_like(mic)
    n = len(mic) // hop
    for b in range(n):
        x = ref[b * hop : (b + 1) * hop]
        d = mic[b * hop : (b + 1) * hop]
        frame = np.concatenate([prev, x])
        prev = x
        spec = np.fft.rfft(frame).astype(np.complex64)
        X[1:] = X[:-1]
        X[0] = spec
        Y = np.sum(W * X, axis=0)
        y = np.fft.irfft(Y).real[hop:].astype(np.float32)
        e = d - y
        # diverged block: emit the mic and forget the last update
        out[b * hop : (b + 1) * hop] = e
        if b < adapt_after:
            continue
        if float(np.dot(x, x)) < hop * 1e-8:
            continue
        err = np.fft.rfft(np.concatenate([np.zeros(hop, np.float32), e])).astype(np.complex64)
        inst = (np.abs(spec) ** 2).astype(np.float32)
        P = np.float32(0.8) * P + np.float32(0.2) * inst
        # floor at -26 dB of the peak so a quiet bin cannot take a huge step
        floor = np.float32(0.0025) * float(np.max(P) + 1e-8)
        denom = (np.sum(np.abs(X) ** 2, axis=0) + floor).astype(np.float32)
        # gradient scale: rfft is unnormalized, irfft divides by nfft.
        # mu here is the fraction of the bin error removed per block.
        scale = np.float32(mu)
        for k in range(npart):
            step = (scale * err * np.conj(X[k])) / denom
            step = np.where(P > floor, step, 0).astype(np.complex64)
            g = np.fft.irfft(step)
            g[hop:] = 0
            W[k] += np.fft.rfft(g).astype(np.complex64)
    return out


def synth_check():
    rng = np.random.default_rng(0)
    n = RATE * 3
    ref = rng.normal(0, 0.2, n).astype(np.float32)
    # 6 ms path plus a small reflection
    h = np.zeros(400, np.float32)
    h[80] = 0.4
    h[200] = 0.15
    h[320] = -0.05
    mic = np.convolve(ref, h)[:n].astype(np.float32)
    res = mdf(mic, ref, 512, 2, 0.4)
    print("synth ERLE", erle(mic, res, RATE, n - 512))


def erle(mic, res, a, b):
    m = mic[a:b]
    r = res[a:b]
    return 10 * np.log10((np.sum(m * m) + 1e-20) / (np.sum(r * r) + 1e-20))


def band_erle(mic, res, lo, hi, a, b):
    nfft = 2048
    hop = 512
    window = np.hanning(nfft).astype(np.float32)
    freqs = np.fft.rfftfreq(nfft, 1 / RATE)
    sel = (freqs >= lo) & (freqs < hi)
    pm = pr = 0.0
    x = mic[a:b]
    y = res[a:b]
    for i in range(0, len(x) - nfft, hop):
        M = np.fft.rfft(x[i : i + nfft] * window)
        R = np.fft.rfft(y[i : i + nfft] * window)
        pm += np.sum(np.abs(M[sel]) ** 2)
        pr += np.sum(np.abs(R[sel]) ** 2)
    return 10 * np.log10((pm + 1e-20) / (pr + 1e-20))


def main():
    synth_check()
    mic, ref = load(Path(sys.argv[1]))
    # skip 0.5 s
    mic = mic[RATE // 2 :]
    ref = ref[RATE // 2 :]
    hop = 512
    configs = [
        (1, 0.2),
        (1, 0.6),
        (1, 1.0),
        (2, 0.5),
        (4, 0.4),
        (8, 0.3),
    ]
    print("per-second lag of channel 0 (samples, corr)")
    for s in range(0, len(mic) // RATE):
        d = mic[s * RATE : (s + 1) * RATE, 0]
        x = ref[s * RATE : (s + 1) * RATE]
        best_c, best_l = 0.0, 0
        for lag in range(-30, 31):
            if lag >= 0:
                c = float(np.corrcoef(d[lag:], x[: len(d) - lag])[0, 1])
            else:
                c = float(np.corrcoef(d[: len(d) + lag], x[-lag:])[0, 1])
            if abs(c) > abs(best_c):
                best_c, best_l = c, lag
        print(f"  t={s:02d} lag={best_l:+d} corr={best_c:.2f}")
    a = RATE  # after 1 s of adaptation
    b = len(mic) - hop
    for npart, mu in configs:
        print(f"\n== parts={npart} tail={npart*hop/RATE*1000:.0f}ms mu={mu} ==")
        for ch in range(4):
            res = mdf(mic[:, ch], ref, hop, npart, mu)
            print(
                f"  ch{ch} all={erle(mic[:, ch], res, a, b):.1f} "
                f"300-4k={band_erle(mic[:, ch], res, 300, 4000, a, b):.1f} "
                f"120-8k={band_erle(mic[:, ch], res, 120, 8000, a, b):.1f}"
            )
            if npart == 1 and mu == 0.2 and ch == 0:
                for s in range(0, int(len(res) / RATE)):
                    print(f"    t={s:02d} {erle(mic[:, ch], res, s*RATE, (s+1)*RATE):.1f} dB")


if __name__ == "__main__":
    main()
