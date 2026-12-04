import numpy as np
import wave

FULL = 2147483648.0


def load(path, channels):
    with wave.open(path) as handle:
        raw = np.frombuffer(handle.readframes(handle.getnframes()), dtype="<i4")
    return raw.reshape(-1, channels).astype(np.float64) / FULL


mic = load("/tmp/loud-erle/mic.wav", 4)
res = load("/tmp/loud-erle/residual.wav", 4)
# со 2-й секунды, 48 кГц
start = 2 * 48000
mic = mic[start:]
res = res[start:]
n = min(len(mic), len(res))
mic, res = mic[:n], res[:n]
for ch in range(4):
    m = np.sqrt(np.mean(mic[:, ch] ** 2))
    r = np.sqrt(np.mean(res[:, ch] ** 2))
    erle = 20 * np.log10((m + 1e-12) / (r + 1e-12))
    print(
        f"ch{ch} mic {20*np.log10(m+1e-12):.1f} dBFS  residual {20*np.log10(r+1e-12):.1f} dBFS  erle {erle:.1f} dB"
    )
