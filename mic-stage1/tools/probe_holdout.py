"""Causal ERLE: weights learned on earlier audio, scored on later audio."""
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


def stft(x, nfft, hop, window):
    cols = []
    for i in range(0, len(x) - nfft, hop):
        cols.append(np.fft.rfft(x[i : i + nfft] * window))
    return np.stack(cols, axis=0)


def ola_residual(mic, ref, nfft, hop, mu, learn_s, score_from_s):
    window = np.hanning(nfft).astype(np.float32)
    # overlap of window**2
    norm = np.zeros(len(mic), np.float32)
    for i in range(0, len(mic) - nfft, hop):
        norm[i : i + nfft] += window ** 2
    norm[norm < 1e-3] = 1
    bins = nfft // 2 + 1
    W = np.zeros(bins, np.complex64)
    P = np.full(bins, 1e-6, np.float32)
    out = np.zeros(len(mic), np.float32)
    learn_frames = int(learn_s * RATE / hop)
    score_i = int(score_from_s * RATE)
    frames = 0
    for i in range(0, len(mic) - nfft, hop):
        x = ref[i : i + nfft] * window
        d = mic[i : i + nfft] * window
        X = np.fft.rfft(x).astype(np.complex64)
        D = np.fft.rfft(d).astype(np.complex64)
        Y = W * X
        E = D - Y
        e = np.fft.irfft(E).real.astype(np.float32) * window
        out[i : i + nfft] += e
        inst = (np.abs(X) ** 2).astype(np.float32)
        P = np.float32(0.9) * P + np.float32(0.1) * inst
        if frames < learn_frames or i >= score_i:
            # adapt on the learning region and also while scoring (causal tracking)
            peak = float(np.max(inst) + 1e-8)
            step = np.where(inst > 0.01 * peak, mu * np.conj(X) * E / (P + 0.01 * peak), 0)
            W += step.astype(np.complex64)
        frames += 1
    out /= norm
    return out


def erle(mic, res, a, b):
    m = mic[a:b].astype(np.float64)
    r = res[a:b].astype(np.float64)
    return 10 * np.log10((np.sum(m * m) + 1e-20) / (np.sum(r * r) + 1e-20))


def band(mic, res, lo, hi, a, b):
    nfft = 2048
    hop = 512
    window = np.hanning(nfft)
    freqs = np.fft.rfftfreq(nfft, 1 / RATE)
    sel = (freqs >= lo) & (freqs < hi)
    pm = pr = 0.0
    x = mic[a:b]
    y = res[a:b]
    for i in range(0, len(x) - nfft, hop):
        M = np.abs(np.fft.rfft(x[i : i + nfft] * window)) ** 2
        R = np.abs(np.fft.rfft(y[i : i + nfft] * window)) ** 2
        pm += np.sum(M[sel])
        pr += np.sum(R[sel])
    return 10 * np.log10((pm + 1e-20) / (pr + 1e-20))


def holdout_wiener(mic, ref, nfft, hop, train_a, train_b, test_a, test_b):
    window = np.hanning(nfft).astype(np.float64)
    bins = nfft // 2 + 1
    xx = np.zeros(bins)
    dx = np.zeros(bins, dtype=np.complex128)
    for i in range(train_a, train_b - nfft, hop):
        X = np.fft.rfft(ref[i : i + nfft] * window)
        D = np.fft.rfft(mic[i : i + nfft] * window)
        xx += np.abs(X) ** 2
        dx += D * np.conj(X)
    H = dx / (xx + 1e-3 * np.max(xx))
    norm = np.zeros(len(mic), np.float64)
    out = np.zeros(len(mic), np.float64)
    for i in range(test_a, test_b - nfft, hop):
        X = np.fft.rfft(ref[i : i + nfft] * window)
        D = np.fft.rfft(mic[i : i + nfft] * window)
        e = np.fft.irfft(D - H * X).real * window
        out[i : i + nfft] += e
        norm[i : i + nfft] += window ** 2
    sel = norm > 1e-3
    out[sel] /= norm[sel]
    return out[test_a:test_b]


def main():
    mic, ref = load(Path(sys.argv[1]))
    print("holdout Wiener: train 4..16 s, test 16..22 s")
    for nfft in (1024, 2048, 4096):
        hop = nfft // 4
        print(f" nfft={nfft}")
        for ch in range(4):
            res = holdout_wiener(mic[:, ch], ref, nfft, hop, 4 * RATE, 16 * RATE, 16 * RATE, 22 * RATE)
            d = mic[16 * RATE : 22 * RATE, ch]
            # res may be shorter by nfft
            m = min(len(d), len(res))
            print(
                f"  ch{ch} all={erle(d, res[:m], 0, m):.1f} "
                f"300-4k={band(d, res[:m], 300, 4000, 0, m):.1f}"
            )

    print("\ncausal subband, adapt always, score 8..22 s")
    for nfft, mu in ((1024, 0.4), (2048, 0.3), (2048, 0.6), (4096, 0.25)):
        hop = nfft // 4
        print(f" nfft={nfft} mu={mu}")
        for ch in range(4):
            res = ola_residual(mic[:, ch], ref, nfft, hop, mu, learn_s=1e9, score_from_s=8)
            a, b = 8 * RATE, 22 * RATE
            print(
                f"  ch{ch} all={erle(mic[:, ch], res, a, b):.1f} "
                f"300-4k={band(mic[:, ch], res, 300, 4000, a, b):.1f}"
            )


if __name__ == "__main__":
    main()
