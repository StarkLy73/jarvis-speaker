"""Общая PGA на четыре канала AC108.

Пик любого канала. Пока он тише −6 дБFS, усиление максимальное, 31 дБ.
Ближе к клипу PGA падает сразу, не больше 3 дБ за шаг, одинаково на всех.
Когда пять секунд подряд пики тише −12 дБFS, усиление возвращается
по 1 дБ раз в пять секунд. Цифровую громкость карты этот контур не двигает.
"""
from __future__ import annotations

import logging
import math
import time

log = logging.getLogger("hearing.pga")

PGA_MIN = 0
PGA_MAX = 31
FULLSCALE = 524288.0          # старшие 20 бит, сырой S32 >> 12
CLIP_PEAK = 262768            # −6 дБFS
QUIET_PEAK = 131696           # −12 дБFS


class Pga:
    """Меняет общее усиление микрофонов по пику кадра."""

    def __init__(self, apply, clock=time.monotonic):
        self.apply = apply
        self.clock = clock
        self.db = PGA_MAX
        self._quiet_from = None
        self._last_move = -1e9
        self.apply(self.db)

    def observe(self, peak: int):
        """Снижает усиление у громкого пика и поднимает на децибел после пяти тихих секунд."""
        t = self.clock()
        peak = int(peak)
        if peak >= CLIP_PEAK and self.db > PGA_MIN:
            pdb = 20.0 * math.log10(max(peak, 1) / FULLSCALE)
            excess = int(pdb - (-6.0) + 0.5)
            drop = 1 if excess < 1 else (3 if excess > 3 else excess)
            self._set(self.db - drop, t)
            self._quiet_from = None
            return
        if peak >= QUIET_PEAK:
            self._quiet_from = None
            return
        if self._quiet_from is None:
            self._quiet_from = t
        if self.db < PGA_MAX and t - self._quiet_from >= 5.0 and t - self._last_move >= 5.0:
            self._set(self.db + 1, t)
            self._quiet_from = t

    def _set(self, db: int, t: float):
        db = max(PGA_MIN, min(PGA_MAX, int(db)))
        if db == self.db:
            return
        self.db = db
        self._last_move = t
        log.info("PGA %d дБ", db)
        self.apply(db)


def amixer_apply(db: int, card: str = "seeed4micvoicec"):
    """Одна и та же PGA на ADC1..4. На машине без карты вызов просто не удаётся."""
    import subprocess
    try:
        for i in range(1, 5):
            subprocess.run(
                ["amixer", "-q", "-c", card, "cset", f"name=ADC{i} PGA gain", str(int(db))],
                check=False, capture_output=True)
    except OSError:
        return


def samples_from_s32(raw: bytes, channels: int = 4):
    """Кадр S32_LE → float −1..1 по старшим 20 битам и пик этих 20 бит."""
    import numpy as np
    x = np.frombuffer(raw, dtype="<i4")
    n = len(x) // channels
    x = x[:n * channels].reshape(n, channels)
    useful = x >> 12
    peak = int(np.max(np.abs(useful))) if useful.size else 0
    return useful.astype(np.float32) / np.float32(FULLSCALE), peak
