"""Offline ceiling of the echo path on an aligned capture.

mic.wav is 4ch S32, aligned_ref.s16 is the playback reference on the same
timeline. Reports broadband and band ERLE of a Wiener FIR per channel.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

RATE = 48000


def load(path: Path):
    mic_path = path / "mic.wav"
    ref_path = path / "aligned_ref.s16"
    raw = mic_path.read_bytes()
    # skip 44-byte canonical header written by the pipeline
    pcm = np.frombuffer(raw[44:], dtype="<i4").astype(np.float64) / 2147483648.0
    if pcm.size % 4:
        pcm = pcm[: pcm.size - pcm.size % 4]
    mic = pcm.reshape(-1, 4)
    ref = np.frombuffer(ref_path.read_bytes(), dtype="<i2").astype(np.float64) / 32768.0
    n = min(len(mic), len(ref))
    return mic[:n], ref[:n]


def band_erle(mic, res, rate=RATE):
    # third-octave-ish bands via STFT power
    nfft = 2048
    hop = 512
    window = np.hanning(nfft)
    bands = [(120, 300), (300, 1000), (1000, 2000), (2000, 4000), (4000, 8000), (120, 4000)]
    out = {}
    for lo, hi in bands:
        pm = pr = 0.0
        for i in range(0, len(mic) - nfft, hop):
            M = np.fft.rfft(mic[i : i + nfft] * window)
            R = np.fft.rfft(res[i : i + nfft] * window)
            freqs = np.fft.rfftfreq(nfft, 1 / rate)
            sel = (freqs >= lo) & (freqs < hi)
            pm += np.sum(np.abs(M[sel]) ** 2)
            pr += np.sum(np.abs(R[sel]) ** 2)
        out[f"{lo}-{hi}"] = 10 * np.log10((pm + 1e-20) / (pr + 1e-20))
    return out


def per_bin_ceiling(mic, ref, nfft):
    """Unconstrained per-bin Wiener filter: linear ERLE ceiling at this FFT length."""
    hop = nfft // 2
    window = np.hanning(nfft)
    bins = nfft // 2 + 1
    xx = np.zeros(bins)
    dx = np.zeros(bins, dtype=np.complex128)
    specs_d = []
    specs_x = []
    for i in range(0, len(mic) - nfft, hop):
        D = np.fft.rfft(mic[i : i + nfft] * window)
        X = np.fft.rfft(ref[i : i + nfft] * window)
        xx += np.abs(X) ** 2
        dx += D * np.conj(X)
        specs_d.append(D)
        specs_x.append(X)
    H = dx / (xx + 1e-4 * np.max(xx))
    pm = pr = 0.0
    band_m = {}
    band_r = {}
    bands = [(120, 300), (300, 1000), (1000, 2000), (2000, 4000), (4000, 8000), (120, 4000), (120, 8000)]
    freqs = np.fft.rfftfreq(nfft, 1 / RATE)
    for lo, hi in bands:
        band_m[(lo, hi)] = 0.0
        band_r[(lo, hi)] = 0.0
    for D, X in zip(specs_d, specs_x):
        E = D - H * X
        pm += np.sum(np.abs(D) ** 2)
        pr += np.sum(np.abs(E) ** 2)
        for lo, hi in bands:
            sel = (freqs >= lo) & (freqs < hi)
            band_m[(lo, hi)] += np.sum(np.abs(D[sel]) ** 2)
            band_r[(lo, hi)] += np.sum(np.abs(E[sel]) ** 2)
    erle = 10 * np.log10((pm + 1e-20) / (pr + 1e-20))
    band_erle = {
        f"{lo}-{hi}": 10 * np.log10((band_m[(lo, hi)] + 1e-20) / (band_r[(lo, hi)] + 1e-20))
        for lo, hi in bands
    }
    return erle, band_erle, H


def shift(mic, ref, lag):
    if lag == 0:
        return mic, ref
    if lag > 0:
        return mic[lag:], ref[: len(mic) - lag]
    return mic[: len(mic) + lag], ref[-lag:]


def wiener_fir(mic, ref, taps, delay_search=80):
    """Least-squares FIR. Positive lag means the reference is delayed to meet the mic."""
    best = None
    # coarse search then refine is unnecessary if taps already cover the span;
    # still shift the bulk so the window sits on the impulse.
    ref_f = np.fft.rfft(ref)
    mic_f = np.fft.rfft(mic)
    # cross spectrum, smoothed
    nfft = 4096
    hop = 1024
    acc_xx = np.zeros(nfft // 2 + 1)
    acc_dx = np.zeros(nfft // 2 + 1, dtype=np.complex128)
    window = np.hanning(nfft)
    # try a few bulk delays and keep the one with the best ERLE
    for lag in range(-delay_search, delay_search + 1, 4):
        if lag >= 0:
            x = ref[lag:]
            d = mic[: len(x)]
        else:
            d = mic[-lag:]
            x = ref[: len(d)]
        if len(x) < nfft * 4:
            continue
        xx = np.zeros(nfft // 2 + 1)
        dx = np.zeros(nfft // 2 + 1, dtype=np.complex128)
        for i in range(0, len(x) - nfft, hop):
            X = np.fft.rfft(x[i : i + nfft] * window)
            D = np.fft.rfft(d[i : i + nfft] * window)
            xx += np.abs(X) ** 2
            dx += D * np.conj(X)
        H = dx / (xx + 1e-3 * np.max(xx))
        h = np.fft.irfft(H)
        # keep the taps with the most energy, causal relative to the block
        # irfft impulse is at the start for a causal path if lag is right
        h[:taps] *= np.hanning(taps * 2)[:taps] if False else 1
        kernel = h[:taps].copy()
        echo = np.convolve(x, kernel, mode="full")[: len(d)]
        # skip the filter warmup
        a = taps
        err = np.sum((d[a:] - echo[a:]) ** 2)
        sig = np.sum(d[a:] ** 2)
        erle = 10 * np.log10((sig + 1e-20) / (err + 1e-20))
        if best is None or erle > best[0]:
            best = (erle, lag, kernel, d, echo)
    return best


def nlms_erle(mic, ref, taps, mu, lag, passes=1):
    if lag >= 0:
        x = ref[lag:]
        d = mic[: len(x)].copy()
    else:
        d = mic[-lag:].copy()
        x = ref[: len(d)]
    w = np.zeros(taps)
    hist = np.zeros(taps)
    err = np.zeros(len(d))
    for _ in range(passes):
        for n in range(len(d)):
            hist[1:] = hist[:-1]
            hist[0] = x[n]
            y = np.dot(w, hist)
            e = d[n] - y
            err[n] = e
            p = np.dot(hist, hist) + 1e-6
            w += (mu / p) * e * hist
    a = taps + int(0.5 * RATE)
    sig = np.sum(d[a:] ** 2)
    e2 = np.sum(err[a:] ** 2)
    return 10 * np.log10((sig + 1e-20) / (e2 + 1e-20))


def main():
    path = Path(sys.argv[1])
    mic, ref = load(path)
    print(f"frames={len(mic)} sec={len(mic)/RATE:.2f}")
    # drop the first second: lock happens around 1s and early ref may be zero
    mic = mic[RATE:]
    ref = ref[RATE:]
    print("mic rms", np.round(np.sqrt(np.mean(mic**2, axis=0)), 5))
    print("ref rms", float(np.sqrt(np.mean(ref**2))))
    # correlation vs small lag on channel 0
    for ch in range(4):
        best_c, best_l = 0.0, 0
        for lag in range(-40, 41):
            if lag >= 0:
                c = np.corrcoef(mic[lag:, ch], ref[: len(mic) - lag])[0, 1]
            else:
                c = np.corrcoef(mic[: len(mic) + lag, ch], ref[-lag:])[0, 1]
            if abs(c) > abs(best_c):
                best_c, best_l = c, lag
        print(f"ch{ch} peak corr {best_c:.3f} at lag {best_l}")

    for nfft in (512, 1024, 2048, 4096, 8192):
        print(f"\n== per-bin ceiling nfft={nfft} ({nfft/RATE*1000:.1f} ms) ==")
        for ch in range(4):
            best = None
            for lag in range(-32, 33, 4):
                d, x = shift(mic[:, ch], ref, lag)
                erle, bands, _H = per_bin_ceiling(d, x, nfft)
                if best is None or erle > best[0]:
                    best = (erle, lag, bands)
            erle, lag, bands = best
            band_s = " ".join(f"{k}:{v:.1f}" for k, v in bands.items())
            print(f"  ch{ch} erle={erle:.1f} dB lag={lag}  {band_s}")


if __name__ == "__main__":
    main()
