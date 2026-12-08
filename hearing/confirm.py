"""Три прогона кодового слова: как есть и со сдвигами +40 мс и +80 мс.

Сдвиги — время. Слово принято, только если все три оценки не ниже порога.
"""
from __future__ import annotations

import numpy as np

OUT_RATE = 16000
SHIFTS_MS = (0, 40, 80)
POST_MS = 200


def shift_samples(ms: float, rate: int = OUT_RATE) -> int:
    """Переводит миллисекунды сдвига в число отсчётов."""
    return int(round(float(ms) * int(rate) / 1000.0))


def confirm_pcm(pcm, score_fn, threshold: float, shifts_ms=SHIFTS_MS, rate: int = OUT_RATE):
    """score_fn(кусок int16) → оценка. Возвращает (принято, список оценок)."""
    pcm = np.asarray(pcm)
    scores = []
    for ms in shifts_ms:
        off = shift_samples(ms, rate)
        if off >= len(pcm):
            scores.append(0.0)
            continue
        scores.append(float(score_fn(pcm[off:])))
    ok = len(scores) == len(tuple(shifts_ms)) and all(s >= float(threshold) for s in scores)
    return ok, scores
