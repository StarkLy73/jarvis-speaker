"""Short-time coherence and a nonlinear multi-reference ceiling.

Coherence near 1 means a linear filter can cancel that band.
ERLE ceiling is -10*log10(1-coherence).
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

RATE = 48000


def load(path: Path):
    raw = (path / "mic.wav").read_bytes()
    pcm = np.frombuffer(raw[44:], dtype="<i4").astype(np.float64) / 2147483648.0
    pcm = pcm[: pcm.size - pcm.size % 4].reshape(-1, 4)
    ref = np.frombuffer((path / "aligned_ref.s16").read_bytes(), dtype="<i2").astype(np.float64) / 32768.0
    n = min(len(pcm), len(ref))
    return pcm[RATE:n], ref[RATE:n]


def stft(x, nfft, hop):
    window = np.hanning(nfft)
    cols = []
    for i in range(0, len(x) - nfft, hop):
        cols.append(np.fft.rfft(x[i : i + nfft] * window))
    return np.stack(cols, axis=0)


def band_mask(nfft, lo, hi):
    freqs = np.fft.rfftfreq(nfft, 1 / RATE)
    return (freqs >= lo) & (freqs < hi)


def coherence_erle(D, X, mask):
    # average over time and selected bins
    dx = np.sum(D[:, mask] * np.conj(X[:, mask]))
    dd = np.sum(np.abs(D[:, mask]) ** 2)
    xx = np.sum(np.abs(X[:, mask]) ** 2)
    coh = (np.abs(dx) ** 2) / (dd * xx + 1e-20)
    # proper MSC averaged: mean over bins of |Sdx|^2/(Sdd Sxx) with time smoothing already in the sums
    # Use per-bin MSC then power-weighted
    Sdx = np.mean(D[:, mask] * np.conj(X[:, mask]), axis=0)
    Sdd = np.mean(np.abs(D[:, mask]) ** 2, axis=0)
    Sxx = np.mean(np.abs(X[:, mask]) ** 2, axis=0)
    msc = (np.abs(Sdx) ** 2) / (Sdd * Sxx + 1e-20)
    # ERLE of the per-bin Wiener filter
    H = Sdx / (Sxx + 1e-6 * np.max(Sxx))
    E = D[:, mask] - X[:, mask] * H
    erle = 10 * np.log10((np.sum(np.abs(D[:, mask]) ** 2) + 1e-20) / (np.sum(np.abs(E) ** 2) + 1e-20))
    return float(np.average(msc, weights=Sdd + 1e-20)), float(erle)


def multi_erle(D, refs, mask):
    """Per-bin least squares with several reference spectra. refs: list of (T, F)."""
    # solve on the masked bins independently, chunked
    num = D[:, mask]
    cols = [R[:, mask] for R in refs]
    # normal equations per bin
    t, b = num.shape
    A = np.stack(cols, axis=2)  # T, B, K
    # AhA: K,K,B and Ahd: K,B
    k = A.shape[2]
    ata = np.einsum("tbk,tbl->kbl", A.conj(), A)
    atd = np.einsum("tbk,tb->kb", A.conj(), num)
    # regularize
    for i in range(k):
        ata[i, i] += 1e-3 * np.max(np.real(ata[i, i]))
    # solve KxK for each bin
    H = np.zeros((k, b), dtype=np.complex128)
    for i in range(b):
        H[:, i] = np.linalg.solve(ata[:, :, i], atd[:, i])
    echo = np.zeros_like(num)
    for j in range(k):
        echo += A[:, :, j] * H[j]
    err = num - echo
    return 10 * np.log10((np.sum(np.abs(num) ** 2) + 1e-20) / (np.sum(np.abs(err) ** 2) + 1e-20))


def main():
    mic, ref = load(Path(sys.argv[1]))
    nfft = 2048
    hop = 512
    bands = [(120, 300), (300, 700), (700, 1500), (1500, 3000), (3000, 6000), (300, 4000)]
    print("short-time (1 s blocks) coherence / wiener ERLE, channel 0")
    block = RATE
    rows = []
    for t0 in range(0, len(mic) - block, block):
        D = stft(mic[t0 : t0 + block, 0], nfft, hop)
        X = stft(ref[t0 : t0 + block], nfft, hop)
        parts = []
        for lo, hi in bands:
            msc, erle = coherence_erle(D, X, band_mask(nfft, lo, hi))
            parts.append(f"{lo}-{hi}:{erle:.1f}(c={msc:.2f})")
        print(f"  t={t0/RATE:.0f}s " + " ".join(parts))

    print("\nwhole-file nonlinear ceiling, per channel, bands 300-4000 and 120-8000")
    bases = {
        "lin": lambda x: [x],
        "odd": lambda x: [x, x ** 3],
        "poly3": lambda x: [x, x ** 2, x ** 3],
        "clip": lambda x: [x, np.tanh(3 * x), np.tanh(8 * x)],
        "abs": lambda x: [x, x * np.abs(x), x ** 3],
    }
    for name, fn in bases.items():
        print(f"\n== {name} ==")
        for ch in range(4):
            sigs = fn(ref)
            specs_x = [stft(s, nfft, hop) for s in sigs]
            D = stft(mic[:, ch], nfft, hop)
            t = min(D.shape[0], *(s.shape[0] for s in specs_x))
            D = D[:t]
            specs_x = [s[:t] for s in specs_x]
            e_speech = multi_erle(D, specs_x, band_mask(nfft, 300, 4000))
            e_all = multi_erle(D, specs_x, band_mask(nfft, 120, 8000))
            print(f"  ch{ch} speech={e_speech:.1f} dB  120-8k={e_all:.1f} dB")


if __name__ == "__main__":
    main()
