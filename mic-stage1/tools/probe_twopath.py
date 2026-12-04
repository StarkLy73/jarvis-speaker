"""Two-path subband NLMS. Foreground is copied from background only when it is better."""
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


def run(mic, ref, nfft, hop, mu):
    window = np.hanning(nfft).astype(np.float32)
    norm = np.zeros(len(mic), np.float32)
    for i in range(0, len(mic) - nfft, hop):
        norm[i : i + nfft] += window * window
    norm[norm < 1e-3] = 1.0
    bins = nfft // 2 + 1
    Wb = np.zeros(bins, np.complex64)
    Wf = np.zeros(bins, np.complex64)
    P = np.full(bins, 1e-6, np.float32)
    Sf = 1e-8
    Sb = 1e-8
    Sd = 1e-8
    better = 0
    out = np.zeros(len(mic), np.float32)
    adapt_flag = np.zeros(len(mic) // hop + 1, np.int32)
    fi = 0
    for i in range(0, len(mic) - nfft, hop):
        xframe = ref[i : i + nfft]
        dframe = mic[i : i + nfft]
        X = np.fft.rfft(xframe * window).astype(np.complex64)
        D = np.fft.rfft(dframe * window).astype(np.complex64)
        Yf = Wf * X
        Yb = Wb * X
        Ef = D - Yf
        Eb = D - Yb
        ef = np.fft.irfft(Ef).real.astype(np.float32)
        eb = np.fft.irfft(Eb).real.astype(np.float32)
        pf = float(np.dot(ef, ef))
        pb = float(np.dot(eb, eb))
        pd = float(np.dot(dframe, dframe))
        a = 0.1
        Sf = (1 - a) * Sf + a * pf
        Sb = (1 - a) * Sb + a * pb
        Sd = (1 - a) * Sd + a * pd
        if Sb < 0.85 * Sf and Sb < 0.9 * Sd:
            better += 1
            if better >= 3:
                Wf = Wb.copy()
                Sf = Sb
                better = 0
                Ef = Eb
                ef = eb
        else:
            better = 0
            if Sb > 4 * Sf:
                Wb = Wf.copy()
                Sb = Sf
        out[i : i + nfft] += ef * window
        ref_e = float(np.dot(xframe, xframe))
        if ref_e < nfft * 1e-8:
            adapt_flag[fi] = 0
            fi += 1
            continue
        # double-talk only after the foreground actually explains the mic
        adapted = Sf < 0.5 * Sd and Sd > 1e-6
        double_talk = adapted and pf > 1.5 * max(pd - pf, 1e-8) and pf > 0.4 * pd
        # simpler: near-end if foreground residual is not much smaller than the mic
        # AND residual is incoherent — use power test only once adapted
        double_talk = adapted and pf > 0.7 * pd
        adapt_flag[fi] = 0 if double_talk else 1
        fi += 1
        if double_talk:
            continue
        inst = (np.abs(X) ** 2).astype(np.float32)
        P = np.float32(0.8) * P + np.float32(0.2) * inst
        peak = float(np.max(inst) + 1e-8)
        denom = P + np.float32(0.02 * peak)
        step = np.where(inst > np.float32(0.01) * peak, mu * np.conj(X) * Eb / denom, 0)
        Wb += step.astype(np.complex64)
    out /= norm
    return out, adapt_flag[:fi]


def erle(mic, res, a, b):
    m = mic[a:b].astype(np.float64)
    r = res[a:b].astype(np.float64)
    return 10 * np.log10((np.sum(m * m) + 1e-20) / (np.sum(r * r) + 1e-20))


def main():
    mic, ref = load(Path(sys.argv[1]))
    for nfft, mu in ((1024, 0.3), (1024, 0.4), (1024, 0.5), (2048, 0.25), (2048, 0.35)):
        hop = nfft // 4
        print(f"\nnfft={nfft} mu={mu}")
        for ch in range(4):
            res, flags = run(mic[:, ch], ref, nfft, hop, mu)
            vals = []
            for s in range(4, 22):
                vals.append(erle(mic[:, ch], res, s * RATE, (s + 1) * RATE))
            arr = np.array(vals)
            print(
                f"  ch{ch} mean={erle(mic[:, ch], res, 8*RATE, 22*RATE):.1f} "
                f"per_s min={arr.min():.1f} med={np.median(arr):.1f} "
                f"adapt={flags.mean():.2f}"
            )


if __name__ == "__main__":
    main()
