"""Линейное эхо: по фильтру на микрофон, одна опора, хвост 160 мс.

Пока в опоре тишина, веса не трогаются и не забываются. Как только звук
возвращается, вычитание продолжается с теми же весами. Обучение идёт всегда
и стремится уменьшить остаток, кроме двойного разговора: тогда шаг замирает,
а уже выученное вычитание остаётся.
"""
from __future__ import annotations

import math

import numpy as np

TAIL_MS = 160.0


class EchoFilter:
    """Частотный NLMS с разбиением: блок около 20 мс, хвост из нескольких блоков.

    Два фильтра. Фоновый учится, рабочий подменяется им, когда остаток стабильно меньше.
    Разошёлся фоновый — откат к рабочему, веса не обнуляются.
    """

    MU_MAX = 1.0
    MU_FAST = 0.85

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
        self.double_talk = False
        self._dt_hold = 0
        self._dt_arm = 0
        self.updates = 0
        self.ref_env = 0.0
        self.Sout = 1e-9
        self.Smic = 1e-9
        self.quiet_ref = False
        self.scale = 0.0
        self._kept = None
        self._kept_scale = 1.0
        self._lost = 0
        self.recovered = False
        self._warm = 0
        self.dprev = np.zeros(self.n, np.float32)
        self.Cxx = np.full(b, 1e-8, np.float32)
        self.Cdd = np.full(b, 1e-8, np.float32)
        self.Cxd = np.zeros(b, np.complex64)
        self._coh_frames = 0

    def park(self) -> None:
        """Опора замолчала или оборвалась: спектры сбросить, импульс комнаты оставить.

        Пока хвост опоры набирается заново, долю вычитания не трогаем.
        Иначе первые пустые кадры роняют её в ноль, и кривая на странице падает.
        """
        self.X[:] = 0
        self.xprev[:] = 0
        self._better = 0
        self.double_talk = False
        self._dt_hold = 0
        self._dt_arm = 0
        self._warm = self.K
        self.dprev[:] = 0

    def process(self, d: np.ndarray, x: np.ndarray, adapt: bool = True):
        """Блок микрофона и опоры → (остаток, оценка эха, была ли опора)."""
        n = self.n
        rate = self.rate
        d = np.asarray(d, np.float32).reshape(-1)
        x = np.asarray(x, np.float32).reshape(-1)
        prev_d = self.dprev
        self.dprev = d.copy()
        blk = np.concatenate([self.xprev, x])
        self.xprev = x.copy()
        self.X[1:] = self.X[:-1]
        self.X[0] = np.fft.rfft(blk)
        xe = float(np.dot(x, x))
        self._follow_ref(xe)
        loud = xe > n * 1e-10
        history = bool(np.any(np.abs(self.X[1:]) > 1e-7))
        if not loud and not history:
            self.double_talk = False
            self._dt_hold = 0
            self._dt_arm = 0
            self.quiet_ref = False
            self._note_out(d, d)
            self.recovered = self._guard(False)
            return d, np.zeros(n, np.float32), False
        if loud:
            self.ref_seen += n / rate
        yf = np.fft.irfft(np.einsum("kb,kb->b", self.Wf, self.X))[n:].astype(np.float32)
        yb = np.fft.irfft(np.einsum("kb,kb->b", self.W, self.X))[n:].astype(np.float32)
        if self._warm:
            self._warm -= 1
            heard = d if self.scale <= 1e-4 else d - np.float32(self.scale) * yf
            self.recovered = self._guard(bool(loud))
            return heard, yf, True
        ef = d - yf
        eb = d - yb
        a = 0.2
        self.Sff = (1 - a) * self.Sff + a * float(np.dot(ef, ef))
        self.Sbb = (1 - a) * self.Sbb + a * float(np.dot(eb, eb))
        self.Sdd = (1 - a) * self.Sdd + a * float(np.dot(d, d))
        # Тихий провал музыки: модель, снятая на громком, легко перечитается.
        # Шаг там не делаем. Вычитание ниже само уменьшит оценку, если она слишком большая.
        # В динамик идёт только рабочий фильтр. Фоновый учится быстро,
        # но подменяет рабочий лишь когда несколько кадров подряд он явно лучше.
        # Один удачный кадр настройку не переписывает.
        if self.Sbb < 0.85 * self.Sff and self.Sbb < self.Sdd and not self.quiet_ref:
            self._better += 1
            if self._better >= 3:
                self.Wf = self.W.copy()
                self.Sff = self.Sbb
                self._better = 0
                yf = yb
        else:
            self._better = 0
            if self.Sbb > 6 * self.Sff and self.Sbb > 1.5 * self.Sdd:
                self.W = self.Wf.copy()
                self.Sbb = self.Sff
        self._talk(d, yf)
        heard = self._project(d, yf)
        if not adapt or not loud or self.double_talk or self.quiet_ref:
            self.recovered = self._guard(bool(loud))
            return heard, yf, loud or history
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
        self.Pey = min(self.Pyy, max(0.02 * self.Pyy, self.Pey))
        self.leak = self.Pey / self.Pyy
        px = np.sum(self.X.real ** 2 + self.X.imag ** 2, axis=0).astype(np.float32)
        peak = float(px.max()) + 1e-8
        # Громкий низ закрывает шаг на всём, что тише его на 30 дБ.
        # Гармоника гитары часто именно там, поэтому для неё порог ниже.
        floor = np.float32(1e-3 * peak)
        alive = px > floor
        present = px > np.float32(1e-5 * peak)
        px = np.maximum(px, floor)
        spec_d = np.fft.rfft(np.concatenate([prev_d, d])).astype(np.complex64)
        xr = self.X[0]
        ca = np.float32(0.25)
        self.Cxx = (1 - ca) * self.Cxx + ca * (xr.real ** 2 + xr.imag ** 2)
        self.Cdd = (1 - ca) * self.Cdd + ca * (spec_d.real ** 2 + spec_d.imag ** 2)
        self.Cxd = ((1 - ca) * self.Cxd + ca * (xr * np.conj(spec_d))).astype(np.complex64)
        coh = (self.Cxd.real ** 2 + self.Cxd.imag ** 2) / (self.Cxx * self.Cdd + np.float32(1e-12))
        coh = np.clip(coh, 0.0, 1.0).astype(np.float32)
        self._coh_frames = min(self._coh_frames + 1, 8)
        trust = np.float32(self._coh_frames / 8.0)
        # Большой остаток при маленькой оценке — бин ещё не вычтен.
        ratio = e2 / (y2 + np.float32(1e-9))
        still = np.clip((ratio - np.float32(0.05)) / np.float32(0.2), 0.0, 1.0).astype(np.float32)
        # Совпадение с опорой в квадрате: чужая речь совпадает слабо и шаг не разгоняет.
        boost = (np.float32(0.75) * trust * coh * coh * still).astype(np.float32)
        if self.Sff < 0.5 * self.Sdd and self.ref_seen > 0.2:
            self.adapted = True
        if self.adapted and self.Sff < 0.15 * self.Sdd:
            # Уже хорошо вычитаем: шаг маленький, чтобы не раскачать рабочий фильтр.
            mu = np.minimum(0.2, 0.02 + 0.35 * self.leak * y2 / (e2 + 1e-9)).astype(np.float32)
        elif self.adapted:
            mu = np.minimum(self.MU_MAX, 0.06 + self.leak * y2 / (e2 + 1e-9)).astype(np.float32)
        else:
            mu = np.full(n + 1, self.MU_FAST, np.float32)
        mu = np.where(alive, mu, np.float32(0.0))
        # Гармоника, которая ещё слышна и совпадает с опорой, доучивается сама,
        # даже если по всему кадру подавление уже хорошее.
        mu = np.maximum(mu, np.where(present, boost, np.float32(0.0)))
        g = np.fft.irfft((mu / px)[None, :] * np.conj(self.X) * err[None, :], axis=1)
        g[:, n:] = 0
        self.W += np.fft.rfft(g, axis=1).astype(np.complex64)
        self.updates += 1
        self.recovered = self._guard(True)
        return heard, yf, True

    def _guard(self, loud: bool) -> bool:
        """Рабочая комната, которая уже глушила эхо, не остаётся в нуле.

        Пока вычитание держится, веса запоминаем. Если при громкой опоре
        остаток снова равен микрофону и так продолжается около секунды —
        возвращаем те веса. Тишина и тихий провал музыки сюда не входят.
        """
        ratio = self.Smic / max(self.Sout, 1e-12)
        if (
            self.adapted and loud and not self.quiet_ref and not self.double_talk
            and self.scale > 0.2 and ratio > 10 ** (4.0 / 10.0)
        ):
            self._kept = self.Wf.copy()
            self._kept_scale = float(max(self.scale, 0.35))
            self._lost = 0
            return False
        if self._kept is None:
            return False
        if not loud or self.quiet_ref:
            # Короткий провал громкости не обнуляет набор. Иначе песня с перепадами
            # никогда не копится в секунду, запомненная комната не возвращается,
            # и подавление так и лежит у нуля, пока музыку не перезапустят.
            return False
        if ratio < 10 ** (1.0 / 10.0):
            self._lost += 1
        else:
            self._lost = max(0, self._lost - 2)
        if self._lost < 40:
            return False
        self.W = self._kept.copy()
        self.Wf = self._kept.copy()
        self.scale = self._kept_scale
        self.Sff = max(self.Sdd * 0.25, 1e-6)
        self.Sbb = self.Sff
        self.Sout = max(self.Smic * 10 ** (-6.0 / 10.0), 1e-9)
        self._lost = 0
        self.double_talk = False
        self._dt_hold = 0
        self._better = 0
        return True

    def _follow_ref(self, xe: float) -> None:
        """Огибающая опоры: громкое запоминается сразу, тишина отпускает около секунды."""
        if xe >= self.ref_env:
            self.ref_env = xe
        else:
            self.ref_env *= math.exp(-(self.n / self.rate) / 1.5)
        # На 12 дБ тише недавнего громкого места модель уже не учим:
        # иначе шаг по шуму раздувает оценку, и остаток становится громче микрофона.
        self.quiet_ref = self.ref_env > self.n * 1e-8 and xe < self.ref_env * 10 ** (-12 / 10)

    def _project(self, d: np.ndarray, y: np.ndarray) -> np.ndarray:
        """Вычесть из оценки только ту долю, которая реально уменьшает кадр.

        Доля от 0 до 1: отрицательная похожесть и слишком большая оценка
        не добавляют звук к микрофону.
        """
        ye = float(np.dot(y, y))
        de = float(np.dot(d, d))
        if ye < 1e-8 * max(de, 1e-12):
            raw = 0.0
        else:
            raw = min(1.0, max(0.0, float(np.dot(d, y)) / ye))
        # Вверх быстро, вниз плавно. Резкий сброс доли в ноль как раз рисовал
        # пики до 19 дБ и провалы: один непохожий кадр возвращал всю музыку.
        if raw >= self.scale:
            self.scale += 0.6 * (raw - self.scale)
        else:
            # Уже есть комната: долю не роняем в ноль на одном непохожем такте.
            down = 0.08 if self._kept is not None else 0.25
            self.scale += down * (raw - self.scale)
        if self.scale <= 1e-4:
            out = d
        else:
            out = d - np.float32(self.scale) * y
        self._note_out(d, out)
        return out

    def _note_out(self, d: np.ndarray, out: np.ndarray) -> None:
        b = 0.25
        self.Smic = (1 - b) * self.Smic + b * float(np.dot(d, d))
        self.Sout = (1 - b) * self.Sout + b * float(np.dot(out, out))

    def _talk(self, d: np.ndarray, y: np.ndarray) -> None:
        """Речь поверх эха: микрофон заметно громче оценки, и они слабо похожи."""
        de = float(np.dot(d, d))
        ye = float(np.dot(y, y))
        hold = False
        # Пока рабочий фильтр ещё не держит эхо, «двойной разговор» — это просто
        # слабая оценка. То же самое, если вычитание уже разъехалось:
        # заморозка в этот момент больше не пускает шаг, и кривая остаётся у нуля,
        # пока колонку не заставить замолчать и заговорить снова.
        cancelling = self.Smic > self.Sout * (10 ** (3.0 / 10.0))
        if self.adapted and cancelling and ye > 0.02 * de and de > 4.0 * ye and ye > 1e-10:
            corr = float(np.dot(d, y)) / math.sqrt(de * ye)
            hold = corr < 0.35
        if hold:
            self._dt_hold = 12
        elif self._dt_hold:
            self._dt_hold -= 1
        self.double_talk = self._dt_hold > 0

class MicBank:
    """По фильтру на канал. Выход совпадает по времени с входом, без спектральной маски."""

    def __init__(self, channels: int, rate: int, tail_ms: float = TAIL_MS):
        self.rate = int(rate)
        self.channels = int(channels)
        self.n = max(1, int(round(self.rate * 0.020)))
        parts = max(3, min(16, int(math.ceil(float(tail_ms) / 20.0))))
        self.filters = [EchoFilter(parts, self.n, self.rate) for _ in range(self.channels)]
        self._pend = np.zeros((0, self.channels), np.float32)
        self._xref = np.zeros(0, np.float32)

    def park(self) -> None:
        """Динамик молчит. Веса комнаты остаются, незакрытый блок и спектры опоры — нет."""
        self._pend = np.zeros((0, self.channels), np.float32)
        self._xref = np.zeros(0, np.float32)
        for flt in self.filters:
            flt.park()

    def forget_reference(self) -> None:
        """Задержка скачком сменилась: комнату не забываем, старую опору в фильтре — да."""
        self.park()

    def reset(self) -> None:
        """Обнуляет веса и память фильтров и выбрасывает незакрытый блок."""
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
            flt.double_talk = False
            flt._dt_hold = 0
            flt._dt_arm = 0
            flt.scale = 0.0
            flt.updates = 0
            flt.Pey = 0.0
            flt.Pyy = 1e-12
            flt.leak = 0.5
            flt.ref_env = 0.0
            flt.Sout = 1e-9
            flt.Smic = 1e-9
            flt.quiet_ref = False
            flt._kept = None
            flt._kept_scale = 1.0
            flt._lost = 0
            flt.recovered = False
            flt._warm = 0
            flt.dprev[:] = 0
            flt.Cxx[:] = np.float32(1e-8)
            flt.Cdd[:] = np.float32(1e-8)
            flt.Cxd[:] = 0
            flt._coh_frames = 0

    def drop_room(self) -> None:
        """Новая задержка: запомненную комнату не возвращать поверх другого сдвига."""
        for flt in self.filters:
            flt._kept = None
            flt._lost = 0

    def process(self, mics: np.ndarray, ref: np.ndarray, adapt: bool = True) -> np.ndarray:
        """Вычитает эхо по каждому каналу и возвращает остаток той же длины, что пришёл."""
        mics = np.asarray(mics, np.float32)
        ref = np.asarray(ref, np.float32).reshape(-1)
        if len(ref) < len(mics):
            ref = np.pad(ref, (0, len(mics) - len(ref)))
        ref = ref[:len(mics)]
        self._pend = np.concatenate([self._pend, mics], axis=0)
        self._xref = np.concatenate([self._xref, ref])
        parts = []
        n = self.n
        self.recovered = False
        while len(self._pend) >= n:
            d = self._pend[:n]
            x = self._xref[:n]
            self._pend = self._pend[n:]
            self._xref = self._xref[n:]
            block = np.empty((n, self.channels), np.float32)
            for c, flt in enumerate(self.filters):
                e, _, _ = flt.process(d[:, c], x, adapt=adapt)
                block[:, c] = e
                if flt.recovered:
                    self.recovered = True
            parts.append(block)
        if not parts:
            return mics.copy()
        y = np.concatenate(parts, axis=0)
        if len(y) < len(mics):
            y = np.concatenate([mics[:len(mics) - len(y)], y], axis=0)
        return y[:len(mics)]
