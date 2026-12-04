"""Per-bin NLMS. A bin that gets louder is passed through and its weight is cut."""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.probe_holdout import load, erle, band, RATE


def run(mic, ref, nfft, hop, mu):
    window = np.hanning(nfft).astype(np.float32)
    norm = np.zeros(len(mic), np.float32)
    for i in range(0, len(mic) - nfft, hop):
        norm[i : i + nfft] += window * window
    norm[norm < 1e-3] = 1.0
    bins = nfft // 2 + 1
    W = np.zeros(bins, np.complex64)
    out = np.zeros(len(mic), np.float32)
    for i in range(0, len(mic) - nfft, hop):
        X = np.fft.rfft(ref[i : i + nfft] * window).astype(np.complex64)
        D = np.fft.rfft(mic[i : i + nfft] * window).astype(np.complex64)
        px = (np.abs(X) ** 2).astype(np.float32)
        peak = float(np.max(px) + 1e-12)
        if peak < 1e-8:
            E = D
        else:
            E = D - W * X
            bad = np.abs(E) > np.abs(D) * np.float32(1.05)
            weak = px < np.float32(0.005) * peak
            E = np.where(bad | weak, D, E).astype(np.complex64)
            step = mu * np.conj(X) * (D - W * X) / (px + np.float32(0.01) * peak)
            step = np.where(bad | weak, 0, step).astype(np.complex64)
            W = np.where(bad, W * np.float32(0.5), W + step).astype(np.complex64)
        e = np.fft.irfft(E).real.astype(np.float32) * window
        out[i : i + nfft] += e
    out /= norm
    return out


def report(name, path, shift):
    mic, ref = load(Path(path))
    if shift:
        ref = np.concatenate([np.zeros(shift, np.float32), ref[:-shift]])
    print(f"\n{name} shift={shift}")
    for nfft, hop, mu in ((1024, 256, 0.2), (1024, 256, 0.4), (2048, 512, 0.25)):
        print(f" nfft={nfft} hop={hop} mu={mu}")
        for ch in range(4):
            res = run(mic[:, ch], ref, nfft, hop, mu)
            a, b = 3 * RATE, len(mic) - nfft
            print(
                f"  ch{ch} all={erle(mic[:, ch], res, a, b):.1f} "
                f"300-800={band(mic[:, ch], res, 300, 800, a, b):.1f}"
            )


def main():
    report("music", "recordings/aec_music", 0)
    report("music", "recordings/aec_music", 450)
    report("sweep", "recordings/aec_sync", 0)


if __name__ == "__main__":
    main()
