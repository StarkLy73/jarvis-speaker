"""Один линейно-фазовый перевод 48000 → 16000 на все каналы сразу.

Отдельный ресемплер на канал не используется: у них разъехалась бы задержка.
Один и тот же FIR и одна фаза прореживания — взаимный сдвиг каналов не меняется.
"""
from __future__ import annotations

import math

import numpy as np

CAPTURE_RATE = 48000
OUT_RATE = 16000
FACTOR = CAPTURE_RATE // OUT_RATE


def lowpass(taps: int, cutoff: float) -> np.ndarray:
    """Линейно-фазовый ФНЧ, cutoff — доля частоты Найквиста (0..1).

    sinc ждёт долю частоты дискретизации, поэтому доля Найквиста делится на два.
    Иначе срез 0,90/3 пропускает до 14 кГц, и после прореживания они складываются в речь.
    """
    taps = int(taps) | 1
    n = np.arange(taps) - (taps - 1) / 2
    f = 0.5 * float(cutoff)
    h = 2 * f * np.sinc(2 * f * n)
    h *= np.hamming(taps)
    h /= h.sum()
    return h.astype(np.float32)


class LinearPhaseDecimator:
    """Поток (n,) или (n, каналы) → каждый FACTOR-й отсчёт после одного ФНЧ.

    История и фаза общие: каналы не получают разных групповых задержек.
    """

    def __init__(self, factor: int = FACTOR, taps: int = 96, cutoff: float = 0.90 / FACTOR):
        self.factor = int(factor)
        self.h = lowpass(taps, cutoff)
        self.hist = None
        self.phase = 0

    def feed(self, x: np.ndarray) -> np.ndarray:
        """Пропустить кусок через общий ФНЧ и оставить каждый factor-й отсчёт."""
        x = np.asarray(x, np.float32)
        single = x.ndim == 1
        if single:
            x = x[:, None]
        n, ch = x.shape
        if n == 0:
            return x[:, 0] if single else x
        if self.hist is None or self.hist.shape[1] != ch:
            self.hist = np.zeros((len(self.h) - 1, ch), np.float32)
            self.phase = 0
        buf = np.concatenate([self.hist, x], axis=0)
        y = np.empty((n, ch), np.float32)
        for c in range(ch):
            y[:, c] = np.convolve(buf[:, c], self.h, mode="valid")
        self.hist = buf[-(len(self.h) - 1):].copy()
        idx = np.arange(self.phase, n, self.factor)
        self.phase = (self.phase + n) % self.factor
        out = y[idx]
        return out[:, 0] if single else out


def decimate_block(x: np.ndarray, factor: int = FACTOR) -> np.ndarray:
    """Целый фрагмент тем же FIR, без отдельного состояния на канал."""
    dec = LinearPhaseDecimator(factor=factor)
    return dec.feed(x)


class LinearPhaseUpsampler:
    """Одна опора 16 кГц → частота микрофонов. Один фильтр, без сдвига на канал."""

    def __init__(self, factor: int = FACTOR):
        self.factor = int(factor)
        self.dec = LinearPhaseDecimator(factor=factor)

    def feed(self, x: np.ndarray) -> np.ndarray:
        """Вставить нули между отсчётами и пропустить моно через ФНЧ дециматора."""
        x = np.asarray(x, np.float32).reshape(-1)
        if self.factor == 1 or len(x) == 0:
            return x
        up = np.zeros(len(x) * self.factor, np.float32)
        up[::self.factor] = x * self.factor
        # тот же ФНЧ, что у дециматора: фаза одна, это моно-опора
        y = np.convolve(up, self.dec.h, mode="same")
        return y.astype(np.float32)


def fractional_shift(x: np.ndarray, delay: float) -> np.ndarray:
    """Чистая задержка в отсчётах (дробная — коротким sinc). delay > 0 — сигнал позже."""
    x = np.asarray(x, np.float64)
    delay = float(delay)
    if abs(delay) < 1e-8:
        return x.astype(np.float32)
    frac, whole = math.modf(delay)
    if frac < 0:
        frac += 1.0
        whole -= 1.0
    taps = 32
    i = np.arange(-taps, taps + 1, dtype=np.float64)
    h = np.sinc(i - frac)
    h *= np.hamming(len(h))
    s = h.sum()
    if s:
        h /= s
    y = np.convolve(x, h, mode="same")
    w = int(whole)
    if w > 0:
        y = np.concatenate([np.zeros(w), y[:-w]])
    elif w < 0:
        y = np.concatenate([y[-w:], np.zeros(-w)])
    return y.astype(np.float32)
