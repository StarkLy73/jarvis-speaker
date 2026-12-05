"""Задержка «отдали в динамик → услышали микрофоном».

Короткий фильтр эха видит только хвост около 80 мс. Буфер aplay длиннее,
поэтому опора сдвигается на найденную задержку, а фильтру остаётся путь по воздуху.
"""
from __future__ import annotations

import math

import numpy as np

# Как в рабочей прошивке: опора может прийти чуть позже микрофона и до 0,9 с раньше.
LMIN_S = -0.100
LMAX_S = 0.900
PRE_S = 0.008
WIN_S = 1.0
EVERY_S = 0.5
CONF = 9.0
EARLY_S = 0.025


class RefAlign:
    def __init__(self, rate: int = 16000):
        self.rate = int(rate)
        self.lmin = int(self.rate * LMIN_S)
        self.lmax = int(self.rate * LMAX_S)
        self.pre = int(self.rate * PRE_S)
        self.win = int(self.rate * WIN_S)
        self.lag = None
        self.delay = 0
        self.conf = 0.0
        self.ready = False
        span = self.lmax - self.lmin
        self._keep_mic = self.win + self.rate
        self._keep_ref = self.win + span + self.rate
        self._ref = np.zeros(0, np.float32)
        self._mic = np.zeros(0, np.float32)
        self._fifo = np.zeros(0, np.float32)
        self._seen = 0
        self._every = int(self.rate * EVERY_S)
        self._end = 0

    def reset(self) -> None:
        self.lag = None
        self.delay = 0
        self.conf = 0.0
        self.ready = False
        self._ref = np.zeros(0, np.float32)
        self._mic = np.zeros(0, np.float32)
        self._fifo = np.zeros(0, np.float32)
        self._seen = 0
        self._end = 0

    def feed(self, ref: np.ndarray, mic: np.ndarray) -> tuple[np.ndarray, bool]:
        ref = np.asarray(ref, np.float32).reshape(-1)
        mic = np.asarray(mic, np.float32).reshape(-1)
        n = len(ref)
        self._ref = _keep(np.concatenate([self._ref, ref]), self._keep_ref)
        self._mic = _keep(np.concatenate([self._mic, mic]), self._keep_mic)
        self._fifo = _keep(np.concatenate([self._fifo, ref]), self._keep_ref + n)
        self._end += n
        self._seen += n
        changed = False
        # Отрицательный предел — опора новее микрофона. Её уже приняли, микрофон для замера берём раньше.
        need = self.win + self.lmax - self.lmin
        if self._seen >= self._every and self._end >= need and len(self._mic) >= self.win - self.lmin:
            self._seen = 0
            found, conf = self._estimate()
            self.conf = conf
            if found is not None and conf >= CONF:
                if self.lag is None or abs(found - self.lag) >= int(0.02 * self.rate):
                    self.lag = int(found)
                    self.delay = max(0, self.lag - self.pre)
                    self.ready = True
                    changed = True
                else:
                    self.ready = True
        return self._take(n), changed

    def _estimate(self) -> tuple[int | None, float]:
        ahead = -self.lmin
        span = self.lmax - self.lmin
        ref_n = self.win + span
        if ahead:
            mic = self._mic[-(self.win + ahead):-ahead]
        else:
            mic = self._mic[-self.win:]
        if len(self._ref) < ref_n:
            ref = np.zeros(ref_n, np.float32)
            ref[-len(self._ref):] = self._ref
        else:
            ref = self._ref[-ref_n:]
        if float(np.dot(ref, ref)) < len(ref) * 1e-6:
            return None, 0.0
        if float(np.dot(mic, mic)) < len(mic) * 1e-8:
            return None, 0.0
        return _gcc(mic, ref, self.lmin, self.lmax, self.rate)

    def _take(self, n: int) -> np.ndarray:
        end = len(self._fifo) - self.delay
        start = end - n
        if end <= 0:
            return np.zeros(n, np.float32)
        if start < 0:
            out = np.zeros(n, np.float32)
            out[-end:] = self._fifo[:end]
            return out
        return self._fifo[start:end].copy()


def _gcc(mic: np.ndarray, ref: np.ndarray, lmin: int, lmax: int, rate: int) -> tuple[int | None, float]:
    """mic[t] ≈ ref[t − L]. Окно опоры длиннее и начинается на lmax раньше."""
    w = len(mic)
    n = 1 << math.ceil(math.log2(len(ref) + w))
    cross = np.fft.rfft(mic, n) * np.conj(np.fft.rfft(ref, n))
    freq = np.fft.rfftfreq(n, 1.0 / rate)
    cross[(freq < 200.0) | (freq > 6000.0)] = 0
    cross /= np.abs(cross) + 1e-12
    corr = np.fft.irfft(cross, n)
    span = lmax - lmin
    seg = np.concatenate([corr[n - span:], corr[:1]])
    k = int(np.argmax(seg))
    body = np.delete(seg, slice(max(0, k - 8), k + 9))
    mu = float(body.mean()) if len(body) else 0.0
    sd = float(body.std()) + 1e-12 if len(body) > 10 else 1.0
    peak = float(seg[k])
    conf = (peak - mu) / sd
    thr = max(0.3 * peak, mu + 6 * sd)
    early_n = int(rate * EARLY_S)
    a = max(0, k - early_n)
    early = np.nonzero(seg[a:k + 1] > thr)[0]
    if len(early):
        k = a + int(early[0])
        while k + 1 < len(seg) and seg[k + 1] > seg[k]:
            k += 1
    return lmin + k, conf


def _keep(x: np.ndarray, n: int) -> np.ndarray:
    if len(x) <= n:
        return x
    return x[-n:]
