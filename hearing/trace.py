"""След кодового слова для страницы отладки.

Сюда попадают только числа, которые тракт уже посчитал: оценка модели,
отношение энергий фильтра эха, азимут луча. Отдельного прогона звука нет.
Браузер забирает кольцо раз в четверть секунды и рисует его у себя.
"""
from __future__ import annotations

import math
import threading
import time
from collections import deque

KEEP_MS = 20_000


def erle_db(bank) -> float | None:
    """На сколько децибел остаток тише микрофона. Энергии уже ведёт фильтр."""
    num = den = 0.0
    seen = False
    for flt in getattr(bank, "filters", ()):
        # Smic/Sout — то, что реально ушло дальше. Внутренний остаток фильтра
        # на тихом месте бывает громче микрофона, наружу такой кадр не отдаётся.
        mic = getattr(flt, "Smic", None)
        res = getattr(flt, "Sout", None)
        if mic is None or res is None:
            mic = float(getattr(flt, "Sdd", 0.0) or 0.0)
            res = float(getattr(flt, "Sff", 0.0) or 0.0)
        else:
            mic = float(mic or 0.0)
            res = float(res or 0.0)
        if mic <= 1e-7:
            continue
        seen = True
        num += mic
        den += res if res > 1e-12 else 1e-12
    if not seen or num <= 0.0:
        return None
    return 10.0 * math.log10(num / den)


class Trace:
    """Копит оценки слова, подавление эха и события для страницы отладки."""

    def __init__(self, keep_ms: int = KEEP_MS):
        self.keep_ms = int(keep_ms)
        self.t0 = time.monotonic()
        self.scores = deque()
        self.erle = deque()
        self.wake = deque()
        self.listen = deque()
        self.events = deque(maxlen=8)
        self._lock = threading.Lock()

    def _ms(self, when: float | None = None) -> int:
        if when is None:
            when = time.monotonic()
        return int((when - self.t0) * 1000)

    def ms_of(self, when: float) -> int:
        """Миллисекунды от старта следа до этой метки."""
        return self._ms(when)

    def note_score(self, score: float, azimuth) -> None:
        """Записывает оценку и азимут, а точку ближе 70 мс заменяет."""
        ms = self._ms()
        sc = round(float(score), 3)
        az = None if azimuth is None else round(float(azimuth) % 360.0, 1)
        with self._lock:
            if self.scores and ms - self.scores[-1][0] < 70:
                self.scores[-1] = (self.scores[-1][0], sc, az)
                return
            self.scores.append((ms, sc, az))
            self._trim(self.scores, ms)

    def note_listen(self, level_db: float, edge: float) -> None:
        """Уровень кадра, который уходит в слушание, и скачок на стыке с прошлым."""
        ms = self._ms()
        point = (ms, round(float(level_db), 1), round(float(edge), 2))
        with self._lock:
            self.listen.append(point)
            self._trim(self.listen, ms)

    def note_erle(self, db) -> None:
        """Пишет подавление эха в децибелах на текущей миллисекунде."""
        ms = self._ms()
        point = (ms, None if db is None else round(float(db), 2))
        with self._lock:
            self.erle.append(point)
            self._trim(self.erle, ms)

    def note_wake(self, db) -> None:
        """Пишет, насколько сигнал детектора тише опоры, на текущей миллисекунде."""
        ms = self._ms()
        point = (ms, None if db is None else round(float(db), 2))
        with self._lock:
            self.wake.append(point)
            self._trim(self.wake, ms)

    def event(self, **fields) -> None:
        """Кладёт событие в кольцо и помечает его текущей миллисекундой."""
        fields["ms"] = self._ms()
        with self._lock:
            self.events.append(fields)

    def _trim(self, buf: deque, now: int) -> None:
        cut = now - self.keep_ms
        while buf and buf[0][0] < cut:
            buf.popleft()
        while len(buf) > 800:
            buf.popleft()

    def _last_ms(self) -> int:
        last = self.scores[-1][0] if self.scores else 0
        if self.listen:
            last = max(last, self.listen[-1][0])
        if self.erle:
            last = max(last, self.erle[-1][0])
        if self.wake:
            last = max(last, self.wake[-1][0])
        if self.events:
            last = max(last, int(self.events[-1].get("ms") or 0))
        return last

    def snapshot(self, live: dict) -> dict:
        """Собирает снимок кривых; если точки замерли, окно остаётся на последней."""
        now = self._ms()
        with self._lock:
            last = self._last_ms()
            # После слова новые точки не идут. Окно остаётся на этом моменте,
            # иначе кривые за 20 с уезжают и страница выглядит пустой.
            paused = last > 0 and now - last >= 2500
            view = last if paused else now
            cut = view - self.keep_ms
            scores = [p for p in self.scores if p[0] >= cut]
            erle = [p for p in self.erle if p[0] >= cut]
            wake = [p for p in self.wake if p[0] >= cut]
            listen = [p for p in self.listen if p[0] >= cut]
            events = list(self.events)
        out = dict(live)
        out["now"] = now
        out["view"] = view
        out["paused"] = paused
        out["scores"] = scores
        out["erle"] = erle
        out["wake"] = wake
        out["listen"] = listen
        out["events"] = events
        return out
