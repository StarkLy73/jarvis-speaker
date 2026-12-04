"""Tune the causal subband canceller. All four channels, plus a fake near-end tone."""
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


def run(mic, ref, nfft, hop, mu, taps, gmin, score_a, score_b):
    window = np.hanning(nfft).astype(np.float32)
    norm = np.zeros(len(mic), np.float32)
    for i in range(0, len(mic) - nfft, hop):
        norm[i : i + nfft] += window ** 2
    norm[norm < 1e-3] = 1.0
    bins = nfft // 2 + 1
    W = np.zeros((taps, bins), np.complex64)
    Xh = np.zeros((taps, bins), np.complex64)
    P = np.full(bins, 1e-6, np.float32)
    out = np.zeros(len(mic), np.float32)
    for i in range(0, len(mic) - nfft, hop):
        X = np.fft.rfft(ref[i : i + nfft] * window).astype(np.complex64)
        D = np.fft.rfft(mic[i : i + nfft] * window).astype(np.complex64)
        Xh[1:] = Xh[:-1]
        Xh[0] = X
        Y = np.sum(W * Xh, axis=0)
        E = D - Y
        # residual suppressor only where the echo estimate dominates the mic
        if gmin < 0.99:
            ye = np.abs(Y) ** 2
            de = np.abs(D) ** 2 + 1e-12
            # echo-dominated bins can be pushed down; near-end bins (residual >= echo) stay
            dom = ye > de
            gain = np.ones(bins, np.float32)
            # Wiener on the residual using a fraction of the unexplained echo
            post = np.abs(E) ** 2
            gain = np.maximum(gmin, (post - 0.5 * ye) / (post + 1e-12)).astype(np.float32)
            gain = np.where(dom, gain, np.float32(1.0))
            E = E * gain
        e = np.fft.irfft(E).real.astype(np.float32) * window
        out[i : i + nfft] += e
        inst = (np.abs(X) ** 2).astype(np.float32)
        P = np.float32(0.85) * P + np.float32(0.15) * inst
        ref_e = float(np.dot(ref[i : i + nfft], ref[i : i + nfft]))
        if ref_e < nfft * 1e-8:
            continue
        # double-talk: residual much louder than the echo we already explain, after warmup
        mic_e = float(np.dot(mic[i : i + nfft], mic[i : i + nfft]))
        # use pre-suppressor error power approximately |D-Y|
        err_e = float(np.sum(np.abs(D - Y) ** 2))
        echo_e = float(np.sum(np.abs(Y) ** 2))
        adapted = echo_e > 0.05 * (err_e + echo_e)
        double_talk = adapted and err_e > 1.8 * echo_e and mic_e > 1e-6
        if double_talk:
            continue
        peak = float(np.max(inst) + 1e-8)
        denom = P + np.float32(0.01 * peak)
        mask = inst > np.float32(0.01 * peak)
        for t in range(taps):
            step = np.where(mask, mu * np.conj(Xh[t]) * (D - Y) / denom, 0)
            W[t] += step.astype(np.complex64)
    out /= norm
    return out


def erle(mic, res, a, b):
    m = mic[a:b].astype(np.float64)
    r = res[a:b].astype(np.float64)
    return 10 * np.log10((np.sum(m * m) + 1e-20) / (np.sum(r * r) + 1e-20))


def tone_db(sig, freq, a, b):
    x = sig[a:b].astype(np.float64)
    n = len(x)
    t = np.arange(n) / RATE
    c = np.sum(x * np.cos(2 * np.pi * freq * t))
    s = np.sum(x * np.sin(2 * np.pi * freq * t))
    amp = np.sqrt(c * c + s * s) * 2 / n
    return 20 * np.log10(amp + 1e-12)


def main():
    mic, ref = load(Path(sys.argv[1]))
    a, b = 8 * RATE, 22 * RATE
    # near-end: 1 kHz from second 10, level about a quiet laptop against this echo
    tone = (0.01 * np.sin(2 * np.pi * 1000 * np.arange(len(mic)) / RATE)).astype(np.float32)
    tone[: 10 * RATE] = 0
    print("echo-only grid (erle dB, four channels)")
    best = None
    for nfft in (1024, 2048):
        hop = nfft // 4
        for mu in (0.25, 0.35, 0.45):
            for taps in (1, 2):
                for gmin in (1.0, 0.35):
                    vals = []
                    for ch in range(4):
                        res = run(mic[:, ch], ref, nfft, hop, mu, taps, gmin, a, b)
                        vals.append(erle(mic[:, ch], res, a, b))
                    mark = "OK" if min(vals) >= 15 else "  "
                    print(
                        f" {mark} nfft={nfft} mu={mu} taps={taps} gmin={gmin} "
                        + " ".join(f"{v:.1f}" for v in vals)
                    )
                    if best is None or min(vals) > best[0]:
                        best = (min(vals), nfft, mu, taps, gmin, vals)
    print("best", best)

    nfft, mu, taps, gmin = best[1], best[2], best[3], best[4]
    hop = nfft // 4
    print("\nnear-end 1 kHz at 0.01, same settings")
    for ch in range(4):
        heard = mic[:, ch] + tone
        res = run(heard, ref, nfft, hop, mu, taps, gmin, a, b)
        # tone region 12..18 s, and echo-only region 8..10 s
        print(
            f"  ch{ch} echo_8_10={erle(heard, res, 8*RATE, 10*RATE):.1f} "
            f"during_tone={erle(heard, res, 12*RATE, 18*RATE):.1f} "
            f"tone_in={tone_db(heard, 1000, 12*RATE, 18*RATE):.1f} "
            f"tone_out={tone_db(res, 1000, 12*RATE, 18*RATE):.1f}"
        )


if __name__ == "__main__":
    main()
