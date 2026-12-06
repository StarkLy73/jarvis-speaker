"""Задержка «отдали в динамик → услышали микрофоном».

Фильтр эха видит хвост около 160 мс. Буфер aplay длиннее,
поэтому опора сдвигается на найденную задержку, а фильтру остаётся путь по воздуху.
"""
from __future__ import annotations

import math

import numpy as np

# Опора может прийти чуть позже микрофона. Буфер aplay на этой колонке
# длиннее 0,9 с: более ранний предел ловил ложный пик, и фильтр вычитал не тот звук.
LMIN_S = -0.100
LMAX_S = 2.000
PRE_S = 0.008
WIN_S = 1.0
EVERY_S = 0.5
CONF = 8.0
EARLY_S = 0.025
# После первой привязки задержку двигаем не больше чем на 4 мс за замер.
# Скачок на десятки миллисекунд стирал опору фильтра, и подавление падало в ноль.
SLEW_S = 0.004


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
        self.mic_delay = 0
        self._seen = 0
        self._end = 0
        self._cand = None
        self._md = np.zeros((0, 1), np.float32)

    def reset(self) -> None:
        self.lag = None
        self.delay = 0
        self.mic_delay = 0
        self.conf = 0.0
        self.ready = False
        self._ref = np.zeros(0, np.float32)
        self._mic = np.zeros(0, np.float32)
        self._fifo = np.zeros(0, np.float32)
        self._seen = 0
        self._end = 0
        self._cand = None
        self._md = np.zeros((0, 1), np.float32)

    def resume(self) -> None:
        """Новый кусок после тишины. Найденная задержка остаётся, история — тишина."""
        keep = max(0, int(self.delay))
        self._ref = np.zeros(0, np.float32)
        self._mic = np.zeros(0, np.float32)
        self._fifo = np.zeros(keep, np.float32)
        self._seen = 0
        self._end = keep
        self._cand = None
        self._md = np.zeros((0, 1), np.float32)

    def delay_mics(self, mics: np.ndarray) -> np.ndarray:
        """Если опора позже микрофона, микрофон подождать, чтобы фильтр остался причинным."""
        mics = np.asarray(mics, np.float32)
        if mics.ndim == 1:
            mics = mics[:, None]
            flat = True
        else:
            flat = False
        dly = int(self.mic_delay)
        if dly <= 0:
            return mics[:, 0] if flat else mics
        if self._md.shape[1] != mics.shape[1]:
            self._md = np.zeros((0, mics.shape[1]), np.float32)
        self._md = np.concatenate([self._md, mics], axis=0)
        cap = dly + len(mics)
        if len(self._md) > cap:
            self._md = self._md[-cap:]
        end = len(self._md) - dly
        start = end - len(mics)
        if end <= 0:
            out = np.zeros_like(mics)
        elif start < 0:
            out = np.zeros_like(mics)
            out[-end:] = self._md[:end]
        else:
            out = self._md[start:end].copy()
        return out[:, 0] if flat else out

    def feed(self, ref: np.ndarray, mic: np.ndarray, freeze: bool = False) -> tuple[np.ndarray, bool]:
        ref = np.asarray(ref, np.float32).reshape(-1)
        mic = np.asarray(mic, np.float32).reshape(-1)
        n = len(ref)
        self._ref = _keep(np.concatenate([self._ref, ref]), self._keep_ref)
        self._mic = _keep(np.concatenate([self._mic, mic]), self._keep_mic)
        self._fifo = _keep(np.concatenate([self._fifo, ref]), self._keep_ref + n)
        self._end += n
        self._seen += n
        changed = False
        # Секунды истории хватает, чтобы начать искать. Длинный путь появится в окне сам,
        # когда опора до него дойдёт: до этого недостающий кусок — тишина.
        every = int(self.rate * (0.2 if not self.ready else EVERY_S))
        need_mic = self.win + max(0, -self.lmin)
        if (
            not freeze
            and self._seen >= every
            and len(self._mic) >= need_mic
            and len(self._ref) >= self.win // 2
        ):
            self._seen = 0
            found, conf = self._estimate()
            self.conf = conf
            changed = self._take_lag(found, conf)
        return self._take(n), changed

    def _apply(self, found: int) -> None:
        self.lag = int(found)
        if self.lag >= self.pre:
            self.delay = self.lag - self.pre
            self.mic_delay = 0
        else:
            self.delay = 0
            self.mic_delay = self.pre - self.lag
        self.ready = True

    def _take_lag(self, found: int | None, conf: float) -> bool:
        """Крупный скачок — только после повторного замера. Мелкий дрейф подхватывается сразу."""
        if found is None or conf < CONF:
            return False
        jump = int(0.02 * self.rate)
        if self.lag is None:
            self._apply(found)
            self._cand = None
            return True
        # Дрожание оценки на 2–3 мс разваливает уже найденную комнату.
        # Пока расхождение меньше 8 мс, задержку не трогаем: хвост фильтра это перекрывает.
        if abs(found - self.lag) <= int(0.008 * self.rate):
            self._cand = None
            return False
        if abs(found - self.lag) < jump:
            self._cand = None
            self._step_toward(found)
            return False
        if self._cand is not None and abs(self._cand - found) <= int(0.004 * self.rate):
            self._step_toward(found)
            self._cand = None if abs(found - self.lag) <= int(self.rate * SLEW_S) else int(found)
            return False
        self._cand = int(found)
        return False

    def _step_toward(self, found: int) -> None:
        slew = max(2, int(self.rate * SLEW_S))
        delta = int(found) - int(self.lag)
        if abs(delta) < 2:
            self.ready = True
            return
        if abs(delta) > slew:
            found = int(self.lag) + (slew if delta > 0 else -slew)
        self._apply(found)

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
        if float(np.dot(ref, ref)) < len(ref) * 1e-10:
            return None, 0.0
        if float(np.dot(mic, mic)) < len(mic) * 1e-12:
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
