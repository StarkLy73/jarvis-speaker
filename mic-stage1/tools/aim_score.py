"""How wide a fan around the spatial peak still clears every repeat."""
from pathlib import Path

import numpy as np

from mvdr_bank import detector_scores, read_residual

ROOT = Path(__file__).resolve().parents[2]
folder = ROOT / "recordings" / "wake-1m"
residual = read_residual(folder / "residual.wav")
reference = np.fromfile(folder / "aligned_ref.s16", dtype="<i2").astype(np.float32) / 32768.0
n = min(len(residual), len(reference))
words = (7.38, 10.76, 14.13)


def report(name, angles):
    scores = detector_scores(residual[:n], reference[:n], angles=angles)
    step = 1280
    early = float(scores[: int(5.0 * 16000 / step)].max())
    parts = []
    for center in words:
        a = max(0, int((center - 0.9) * 16000 / step))
        b = min(len(scores), int((center + 1.1) * 16000 / step))
        parts.append(f"{float(scores[a:b].max()):.3f}")
    print(name, "early", f"{early:.3f}", " ".join(parts))


report("half", (180.0, 200.0, 220.0, 240.0, 260.0, 280.0, 300.0, 320.0))
