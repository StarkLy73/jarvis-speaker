import sys
sys.path.insert(0, "/opt/py64/usr/lib/python3.13/site-packages")
import numpy as np
import wave

with wave.open("/tmp/wake-live/residual.wav", "rb") as handle:
    raw = handle.readframes(handle.getnframes())
    ch = handle.getnchannels()
x = np.frombuffer(raw, dtype="<i4").astype(np.float32).reshape(-1, ch) / 2147483648.0
hop = 24000
print("seconds", round(len(x) / 48000, 2))
for i in range(0, len(x) - hop, hop):
    block = x[i:i + hop]
    db = 10 * np.log10(np.mean(block ** 2) + 1e-12)
    quiet = 10 * np.log10(np.mean(block[:, 1:3] ** 2) + 1e-12)
    print(f"{i / 48000:5.1f} all {db:6.1f} quiet {quiet:6.1f}")
