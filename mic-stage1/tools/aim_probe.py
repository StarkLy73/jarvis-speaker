"""Where the whitened spectrum points before the first word."""
from pathlib import Path

import numpy as np

from mvdr_bank import read_residual

residual = read_residual(Path(__file__).resolve().parents[2] / "recordings" / "wake-1m" / "residual.wav")
half = 0.058298 / 2.0
pos = np.array([[half, half], [-half, half], [-half, -half], [half, -half]])
angles = np.arange(0, 360, 20)
nfft, hop = 1024, 256
window = np.hanning(nfft).astype(np.float32)
frames = 1 + (len(residual) - nfft) // hop
freq = np.fft.rfftfreq(nfft, 1 / 48000.0)
band = (freq >= 300) & (freq <= 3500)
spec = np.empty((frames, band.sum(), 4), np.complex64)
for ch in range(4):
    index = np.arange(nfft)[None, :] + np.arange(frames)[:, None] * hop
    spec[:, :, ch] = np.fft.rfft(residual[:, ch][index] * window, axis=1)[:, band]
learn = int(4.0 * 48000 / hop)
cov = np.einsum("fbc,fbd->bcd", spec[:learn], np.conj(spec[:learn])) / learn
eye = np.eye(4, dtype=np.complex64)
trace = np.trace(cov, axis1=1, axis2=2).real
cov = cov + (0.05 * trace / 4.0)[:, None, None] * eye
inverse = np.linalg.inv(cov)
steer = []
for az in angles:
    rad = np.deg2rad(float(az))
    delay = -(pos[:, 0] * np.cos(rad) + pos[:, 1] * np.sin(rad)) / 343.0 * 48000.0
    delay = delay.max() - delay
    phase = np.exp(-2j * np.pi * freq[band][:, None] * delay[None, :]).astype(np.complex64)
    steer.append(phase)
steer = np.stack(steer)
t = np.arange(frames) * hop / 48000.0


def peak(mask, title):
    sl = spec[mask]
    white = np.einsum("bij,tbj->tbi", inverse, sl)
    das = np.einsum("abj,tbj->tab", np.conj(steer), white)
    level = np.mean(np.abs(das) ** 2, axis=(0, 2))
    order = np.argsort(level)[::-1][:3]
    print(title, [(int(angles[i]), round(float(level[i] / level.mean()), 2)) for i in order])


peak((t > 4.2) & (t < 6.5), "before word")
peak((t > 7.1) & (t < 7.7), "word1")
peak((t > 10.5) & (t < 11.1), "word2")
peak((t > 13.8) & (t < 14.5), "word3")
