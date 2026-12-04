"""Subband NLMS that refuses to add energy and only adapts coherent bins."""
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


def run(mic, ref, nfft, hop, mu, coh_min):
    window = np.hanning(nfft).astype(np.float32)
    norm = np.zeros(len(mic), np.float32)
    for i in range(0, len(mic) - nfft, hop):
        norm[i : i + nfft] += window * window
    norm[norm < 1e-3] = 1.0
    bins = nfft // 2 + 1
    W = np.zeros(bins, np.complex64)
    Pxx = np.full(bins, 1e-8, np.float32)
    Pdd = np.full(bins, 1e-8, np.float32)
    Pdx = np.zeros(bins, np.complex64)
    out = np.zeros(len(mic), np.float32)
    for i in range(0, len(mic) - nfft, hop):
        X = np.fft.rfft(ref[i : i + nfft] * window).astype(np.complex64)
        D = np.fft.rfft(mic[i : i + nfft] * window).astype(np.complex64)
        Y = W * X
        E = D - Y
        e = np.fft.irfft(E).real.astype(np.float32)
        dtime = mic[i : i + nfft]
        # If this frame got louder, keep the microphone and do not learn from it.
        if float(np.dot(e, e)) > float(np.dot(dtime, dtime)) * 1.02 + 1e-10:
            e = dtime.astype(np.float32)
            E = D
            Y = np.zeros_like(Y)
        out[i : i + nfft] += e * window
        instx = (np.abs(X) ** 2).astype(np.float32)
        instd = (np.abs(D) ** 2).astype(np.float32)
        b = np.float32(0.7)
        Pxx = b * Pxx + (1 - b) * instx
        Pdd = b * Pdd + (1 - b) * instd
        Pdx = b * Pdx + (1 - b) * (D * np.conj(X))
        ref_e = float(np.dot(ref[i : i + nfft], ref[i : i + nfft]))
        if ref_e < nfft * 1e-7:
            W *= np.float32(0.98)
            continue
        coh = (np.abs(Pdx) ** 2) / (Pdd * Pxx + 1e-12)
        peak = float(np.max(instx) + 1e-12)
        mask = (instx > np.float32(0.02) * peak) & (coh > coh_min)
        denom = Pxx + np.float32(0.05 * peak)
        step = np.where(mask, mu * np.conj(X) * E / denom, 0).astype(np.complex64)
        W += step
        # forget bins that are not coherent so a bad weight cannot linger
        W = np.where(coh > coh_min * 0.5, W, W * np.float32(0.95)).astype(np.complex64)
    out /= norm
    return out


def erle_band(mic, res, lo, hi, a, b):
    nfft = 2048
    hop = 512
    window = np.hanning(nfft)
    freqs = np.fft.rfftfreq(nfft, 1 / RATE)
    if hi <= 0:
        sel = np.ones_like(freqs, dtype=bool)
    else:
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


def report(tag, mic, ref, nfft, hop, mu, coh):
    print(f"\n{tag} nfft={nfft} hop={hop} mu={mu} coh={coh}")
    a = 3 * RATE
    for ch in range(4):
        res = run(mic[:, ch], ref, nfft, hop, mu, coh)
        b = len(res) - nfft
        print(
            f"  ch{ch} all={erle_band(mic[:, ch], res, 0, 0, a, b):.1f} "
            f"120-1k={erle_band(mic[:, ch], res, 120, 1000, a, b):.1f} "
            f"1k-4k={erle_band(mic[:, ch], res, 1000, 4000, a, b):.1f} "
            f"4k-8k={erle_band(mic[:, ch], res, 4000, 8000, a, b):.1f}"
        )


def main():
    sweep_m, sweep_r = load(Path("recordings/aec_sync"))
    music_m, music_r = load(Path("recordings/aec_music"))
    for mu, coh in ((0.25, 0.3), (0.4, 0.4), (0.5, 0.5), (0.35, 0.2)):
        report("SWEEP", sweep_m, sweep_r, 1024, 256, mu, coh)
        report("MUSIC", music_m, music_r, 1024, 256, mu, coh)


if __name__ == "__main__":
    main()
