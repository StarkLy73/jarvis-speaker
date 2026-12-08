"""Общие операции тракта: один ФВЧ, одна передискретизация, дробный сдвиг.

Отдельный фильтр на канал не используется. У каналов разъехалась бы задержка,
и луч развалится.
"""
from __future__ import annotations

import math

import numpy as np

CAPTURE_RATE = 48000
OUT_RATE = 16000
FACTOR = CAPTURE_RATE // OUT_RATE


def lowpass(taps: int, cutoff: float) -> np.ndarray:
    """Линейно-фазовый ФНЧ. cutoff — доля частоты Найквиста (0..1).

    Для 48→16 кГц это 0,90/3: срез на 7,2 кГц, ниже новой Найквиста 8 кГц.
    sinc ждёт долю частоты дискретизации, поэтому доля Найквиста делится на два.
    """
    taps = int(taps) | 1
    n = np.arange(taps) - (taps - 1) / 2
    f = 0.5 * float(cutoff)
    h = 2 * f * np.sinc(2 * f * n)
    h *= np.hamming(taps)
    h /= h.sum()
    return h.astype(np.float32)


class LinearPhaseDecimator:
    """Поток (n,) или (n, каналы) → каждый factor-й отсчёт после одного ФНЧ.

    История и фаза общие: каналы не получают разных групповых задержек.
    """

    def __init__(self, factor: int = FACTOR, taps: int = 96, cutoff: float | None = None):
        self.factor = int(factor)
        if cutoff is None:
            cutoff = 0.90 / self.factor
        self.h = lowpass(taps, cutoff)
        self.hist = None
        self.phase = 0

    def reset(self):
        """Стирает хвост фильтра и фазу выбора отсчётов."""
        self.hist = None
        self.phase = 0

    def feed(self, x: np.ndarray) -> np.ndarray:
        """Фильтрует блок одним фильтром на все каналы и оставляет каждый n-й отсчёт."""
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
    if factor == 1:
        return np.asarray(x, np.float32)
    return LinearPhaseDecimator(factor=factor).feed(x)


def fractional_shift(x: np.ndarray, delay: float) -> np.ndarray:
    """Задержка в отсчётах, линейная между соседними. delay > 0 — сигнал позже.

    На этой решётке сдвиг между микрофонами — единицы отсчётов, длинный sinc
    на каждый луч не успевает в кадре 20 мс.
    """
    x = np.asarray(x, np.float32).reshape(-1)
    delay = float(delay)
    n = x.shape[0]
    if n == 0 or abs(delay) < 1e-4:
        return x
    idx = np.arange(n, dtype=np.float32) - np.float32(delay)
    i0 = np.floor(idx).astype(np.int32)
    frac = idx - i0
    valid = (i0 >= 0) & (i0 < n - 1)
    i0c = np.clip(i0, 0, n - 1)
    i1c = np.clip(i0 + 1, 0, n - 1)
    y = x[i0c] * (1.0 - frac) + x[i1c] * frac
    y = np.where(valid, y, np.float32(0.0))
    return y.astype(np.float32)


class CommonHPF:
    """Один ФВЧ на все каналы: постоянная уходит, взаимные задержки не двигаются."""

    def __init__(self, rate: int, channels: int, fc: float = 80.0):
        self.a = math.exp(-2.0 * math.pi * fc / float(rate))
        self.z = np.zeros(channels, np.float32)
        self.prev = np.zeros(channels, np.float32)

    def __call__(self, x: np.ndarray) -> np.ndarray:
        """Тот же ФВЧ, сразу на весь кадр: по отсчёту в Python кадр 20 мс не успевал."""
        x = np.asarray(x, np.float32)
        n, ch = x.shape
        y = np.empty((n, ch), np.float32)
        if n == 0:
            return y
        a = float(self.a)
        for c in range(ch):
            col = x[:, c].astype(np.float64)
            b = np.empty(n, np.float64)
            b[0] = a * (col[0] - float(self.prev[c]))
            if n > 1:
                b[1:] = a * (col[1:] - col[:-1])
            steps = np.arange(1, n + 1, dtype=np.float64)
            amp = a ** steps
            acc = float(self.z[c]) + np.cumsum(b / amp)
            out = acc * amp
            y[:, c] = out.astype(np.float32)
            self.z[c] = out[-1]
            self.prev[c] = col[-1]
        return y

    def reset(self, channels: int | None = None):
        """Обнуляет память фильтра и при необходимости меняет число каналов."""
        n = self.z.shape[0] if channels is None else int(channels)
        self.z = np.zeros(n, np.float32)
        self.prev = np.zeros(n, np.float32)


class ChanRing:
    """Один кольцевой буфер на все каналы. Столбцы пишутся как пришли."""

    def __init__(self, channels: int, cap: int):
        self.cap = int(cap)
        self.buf = np.zeros((self.cap, channels), np.float32)
        self.n = 0
        self.i = 0

    def write(self, x: np.ndarray):
        """Дописывает блок в кольцо; если он длиннее кольца, остаётся только хвост."""
        x = np.asarray(x, np.float32)
        n = len(x)
        if n <= 0:
            return
        if n >= self.cap:
            self.buf[:] = x[-self.cap:]
            self.n += n
            self.i = 0
            return
        end = self.i + n
        if end <= self.cap:
            self.buf[self.i:end] = x
        else:
            first = self.cap - self.i
            self.buf[self.i:] = x[:first]
            self.buf[:end - self.cap] = x[first:]
        self.i = end % self.cap
        self.n += n

    def latest(self, n: int) -> np.ndarray:
        """Отдаёт последние отсчёты кольца по порядку, не больше уже записанного."""
        n = min(int(n), self.cap, self.n)
        if n <= 0:
            return np.zeros((0, self.buf.shape[1]), np.float32)
        start = (self.i - n) % self.cap
        if start + n <= self.cap:
            return self.buf[start:start + n].copy()
        return np.concatenate([self.buf[start:], self.buf[:start + n - self.cap]], axis=0)


def pcm16(x: np.ndarray) -> np.ndarray:
    """Округляет дробный звук до 16-битных целых отсчётов."""
    y = np.asarray(x, np.float32).reshape(-1)
    return np.clip(np.round(y * 32768.0), -32768, 32767).astype(np.int16)


def dbfs(x: np.ndarray) -> float:
    """Уровень блока в децибелах к полной шкале; пустой блок считает тишиной −100."""
    x = np.asarray(x, np.float64).reshape(-1)
    if not len(x):
        return -100.0
    ms = float(np.dot(x, x)) / len(x)
    return 10.0 * math.log10(ms + 1e-20) if ms > 0 else -100.0


class WakeBoost:
    """Копия для детектора, пока играет колонка.

    После эха слово тише обычного. Модель получает кадр, поднятый к −20 дБ,
    не больше чем на 36 дБ и не из тишины. Пик кадра выше −3 дБ не задирается.
    """

    def __init__(self, target_db: float = -20.0, max_db: float = 36.0, quiet_db: float = -60.0):
        self.target = float(target_db)
        self.max_db = float(max_db)
        self.quiet = float(quiet_db)
        self.level = -80.0
        self.gain_db = 0.0

    def apply(self, x: np.ndarray) -> np.ndarray:
        """Плавно поднимает тихий кадр к целевому уровню и не даёт пику перейти −3 дБ."""
        x = np.asarray(x, np.float32).reshape(-1)
        db = dbfs(x)
        if db > self.level:
            self.level = 0.45 * self.level + 0.55 * db
        else:
            self.level = 0.8 * self.level + 0.2 * db
        if self.level > self.quiet:
            want = min(self.max_db, max(0.0, self.target - self.level))
        else:
            want = 0.0
        step = 0.55 if want > self.gain_db else 0.25
        self.gain_db += (want - self.gain_db) * step
        gain_db = self.gain_db
        peak = float(np.max(np.abs(x))) if len(x) else 0.0
        if peak > 1e-6:
            room = -3.0 - 20.0 * math.log10(peak)
            if room < gain_db:
                gain_db = max(0.0, room)
        if gain_db < 0.5:
            return x
        return x * np.float32(10 ** (gain_db / 20.0))


class MonoNorm:
    """Один скаляр на моно 16 кГц. Задержек не двигает.

    В потоке усиление догоняет кадр плавно, от прежнего значения к новому.
    Скачок одним числом на весь кадр щёлкал на стыке каждых 20 мс.
    """

    def __init__(self, target_db: float = -20.0, max_db: float = 18.0, quiet_db: float = -55.0):
        self.target = float(target_db)
        self.max_db = float(max_db)
        self.quiet = float(quiet_db)
        self.gain_db = 0.0

    def _want(self, db: float) -> float:
        if db < self.quiet:
            return 0.0
        return min(self.max_db, max(-12.0, self.target - db))

    def once(self, x: np.ndarray) -> np.ndarray:
        """Умножает весь блок на усиление к целевому уровню и это усиление не запоминает."""
        x = np.asarray(x, np.float32).reshape(-1)
        return x * np.float32(10 ** (self._want(dbfs(x)) / 20.0))

    def apply(self, x: np.ndarray) -> np.ndarray:
        """Плавно ведёт усиление от прошлого значения к новому вдоль блока."""
        x = np.asarray(x, np.float32).reshape(-1)
        prev = float(self.gain_db)
        want = self._want(dbfs(x))
        self.gain_db += 0.45 * (want - self.gain_db)
        if len(x) == 0 or (abs(prev) < 0.4 and abs(self.gain_db) < 0.4):
            return x
        g0 = np.float32(10 ** (prev / 20.0))
        g1 = np.float32(10 ** (self.gain_db / 20.0))
        if len(x) == 1:
            return x * g1
        ramp = np.linspace(g0, g1, len(x), dtype=np.float32)
        return x * ramp
