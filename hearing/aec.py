"""Короткое линейное эхо: четыре фильтра, одна опора, хвост 80 мс.

Пока динамик молчит, фильтры не вызываются. Спектрально остаток здесь не давится:
лучи и направление считаются по линейному вычитанию. Пока поверх своего звука
говорят, фильтр почти не учится.
"""
from __future__ import annotations

import math

import numpy as np

TAIL_MS = 80.0


class EchoFilter:
    """Частотный NLMS с разбиением: блок около 20 мс, хвост из нескольких блоков."""

    MU_MAX = 0.5
    MU_START = 0.25

    def __init__(self, parts: int, block: int, rate: int):
        self.n = int(block)
        self.rate = int(rate)
        self.K = int(parts)
        b = self.n + 1
        self.X = np.zeros((self.K, b), np.complex64)
        self.W = np.zeros((self.K, b), np.complex64)
        self.Wf = np.zeros((self.K, b), np.complex64)
        self.xprev = np.zeros(self.n, np.float32)
        self.Eh = np.zeros(b, np.float32)
        self.Yh = np.zeros(b, np.float32)
        self.Pey = 0.0
        self.Pyy = 1e-12
        self.leak = 0.5
        self.adapted = False
        self.ref_seen = 0.0
        self.Sff = self.Sbb = self.Sdd = 1e-9
        self._better = 0

    def process(self, d: np.ndarray, x: np.ndarray, adapt: bool = True):
        """Блок микрофона и опоры → (остаток, оценка эха, была ли опора)."""
        n = self.n
        rate = self.rate
        d = np.asarray(d, np.float32).reshape(-1)
        x = np.asarray(x, np.float32).reshape(-1)
        blk = np.concatenate([self.xprev, x])
        self.xprev = x
        self.X[1:] = self.X[:-1]
        self.X[0] = np.fft.rfft(blk)
        xe = float(np.dot(x, x))
        active = xe > n * 1e-8 or bool(np.any(np.abs(self.X[1:]) > 1e-6))
        if not active:
            return d, np.zeros(n, np.float32), False
        if xe > n * 1e-7:
            self.ref_seen += n / rate
        yf = np.fft.irfft(np.einsum("kb,kb->b", self.Wf, self.X))[n:].astype(np.float32)
        yb = np.fft.irfft(np.einsum("kb,kb->b", self.W, self.X))[n:].astype(np.float32)
        ef = d - yf
        eb = d - yb
        a = 0.1
        self.Sff = (1 - a) * self.Sff + a * float(np.dot(ef, ef))
        self.Sbb = (1 - a) * self.Sbb + a * float(np.dot(eb, eb))
        self.Sdd = (1 - a) * self.Sdd + a * float(np.dot(d, d))
        if self.Sbb < 0.7 * self.Sff and self.Sbb < self.Sdd:
            self._better += 1
            if self._better >= 4:
                self.Wf = self.W.copy()
                self.Sff = self.Sbb
                self._better = 0
                ef, yf = eb, yb
        else:
            self._better = 0
            if self.Sbb > 8 * self.Sff and self.Sbb > 2 * self.Sdd:
                self.W = self.Wf.copy()
                self.Sbb = self.Sff
        if self.Sff > 4 * self.Sdd and self.Sdd > 1e-7:
            self.W[:] = 0
            self.Wf[:] = 0
            self.adapted = False
            self.Sff = self.Sbb = self.Sdd
            return d, np.zeros(n, np.float32), True
        if not adapt:
            return self._audible(d, ef), yf, True
        z = np.zeros(n, np.float32)
        err = np.fft.rfft(np.concatenate([z, eb]))
        echo = np.fft.rfft(np.concatenate([z, yb]))
        e2 = (err.real ** 2 + err.imag ** 2).astype(np.float32)
        y2 = (echo.real ** 2 + echo.imag ** 2).astype(np.float32)
        de, dy = e2 - self.Eh, y2 - self.Yh
        sa = n / rate
        self.Eh = (1 - sa) * self.Eh + sa * e2
        self.Yh = (1 - sa) * self.Yh + sa * y2
        pyy = math.sqrt(float(np.dot(dy, dy))) + 1e-20
        pey = float(np.dot(de, dy)) / pyy
        see = float(e2.sum()) + 1e-20
        syy = float(y2.sum())
        alpha = min(2 * n / rate * syy, 0.5 * n / rate * see) / see
        self.Pey = (1 - alpha) * self.Pey + alpha * pey
        self.Pyy = (1 - alpha) * self.Pyy + alpha * pyy
        self.Pyy = max(self.Pyy, 1e-12)
        self.Pey = min(self.Pyy, max(0.005 * self.Pyy, self.Pey))
        self.leak = self.Pey / self.Pyy
        px = np.sum(self.X.real ** 2 + self.X.imag ** 2, axis=0) + 1e-6
        if self.adapted:
            mu = np.minimum(self.MU_MAX, self.leak * y2 / (e2 + 1e-9)).astype(np.float32)
        else:
            mu = np.full(n + 1, self.MU_START, np.float32)
            if self.ref_seen > 0.4 and self.Sdd > 1e-9 and self.Sff < 0.25 * self.Sdd:
                self.adapted = True
        g = np.fft.irfft((mu / px)[None, :] * np.conj(self.X) * err[None, :], axis=1)
        g[:, n:] = 0
        self.W += np.fft.rfft(g, axis=1).astype(np.complex64)
        return self._audible(d, ef), yf, True

    def _audible(self, d: np.ndarray, e: np.ndarray) -> np.ndarray:
        """Кадр, который фильтр сделал громче микрофона, наружу не отдаём."""
        if float(np.dot(e, e)) > float(np.dot(d, d)):
            return d
        return e


class MicBank:
    """По фильтру на канал. Выход совпадает по времени с входом, без спектральной маски."""

    def __init__(self, channels: int, rate: int, tail_ms: float = TAIL_MS):
        self.rate = int(rate)
        self.channels = int(channels)
        self.n = max(1, int(round(self.rate * 0.020)))
        parts = max(3, min(8, int(math.ceil(float(tail_ms) / 20.0))))
        self.filters = [EchoFilter(parts, self.n, self.rate) for _ in range(self.channels)]
        self._pend = np.zeros((0, self.channels), np.float32)
        self._xref = np.zeros(0, np.float32)

    def reset(self) -> None:
        self._pend = np.zeros((0, self.channels), np.float32)
        self._xref = np.zeros(0, np.float32)
        for flt in self.filters:
            flt.X[:] = 0
            flt.W[:] = 0
            flt.Wf[:] = 0
            flt.xprev[:] = 0
            flt.Eh[:] = 0
            flt.Yh[:] = 0
            flt.Pey = 0.0
            flt.Pyy = 1e-12
            flt.adapted = False
            flt.ref_seen = 0.0
            flt.Sff = flt.Sbb = flt.Sdd = 1e-9
            flt._better = 0

    def process(self, mics: np.ndarray, ref: np.ndarray, adapt: bool = True) -> np.ndarray:
        mics = np.asarray(mics, np.float32)
        ref = np.asarray(ref, np.float32).reshape(-1)
        if len(ref) < len(mics):
            ref = np.pad(ref, (0, len(mics) - len(ref)))
        ref = ref[:len(mics)]
        self._pend = np.concatenate([self._pend, mics], axis=0)
        self._xref = np.concatenate([self._xref, ref])
        parts = []
        n = self.n
        while len(self._pend) >= n:
            d = self._pend[:n]
            x = self._xref[:n]
            self._pend = self._pend[n:]
            self._xref = self._xref[n:]
            block = np.empty((n, self.channels), np.float32)
            for c, flt in enumerate(self.filters):
                e, _, _ = flt.process(d[:, c], x, adapt=adapt)
                block[:, c] = e
            parts.append(block)
        if not parts:
            return mics.copy()
        y = np.concatenate(parts, axis=0)
        if len(y) < len(mics):
            y = np.concatenate([mics[:len(mics) - len(y)], y], axis=0)
        return y[:len(mics)]
