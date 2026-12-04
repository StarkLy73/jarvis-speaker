"""Level of a sine in the mic and in the residual, per second."""
import math
import sys
import wave

import numpy as np

path, freq = sys.argv[1], float(sys.argv[2])
w = wave.open(path)
raw = w.readframes(w.getnframes())
x = np.frombuffer(raw, dtype="<i4").astype(np.float64)
x = x[: x.size - x.size % 4].reshape(-1, 4) / 2147483648.0
rate = 48000
print(path, "sec", len(x) / rate)
for s in range(int(len(x) / rate)):
    seg = x[s * rate : (s + 1) * rate]
    t = np.arange(rate) / rate
    parts = []
    for ch in range(4):
        c = np.dot(seg[:, ch], np.cos(2 * math.pi * freq * t))
        sn = np.dot(seg[:, ch], np.sin(2 * math.pi * freq * t))
        amp = math.sqrt(c * c + sn * sn) * 2 / rate
        parts.append("%+.1f" % (20 * math.log10(amp + 1e-12)))
    print("t=%02d  %s" % (s, " ".join(parts)))
