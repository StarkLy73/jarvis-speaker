"""Выбор самой неиспользуемой части экрана под оверлей.

Считаем четыре угла рабочего стола. Раз в секунду смотрим, где курсор и какое
окно на переднем плане; угол, который чаще перекрыт/под курсором, получает
штраф. Штраф медленно забывается (10 минут), поэтому при смене работы оверлей
сам переезжает в освободившийся угол.
"""
from __future__ import annotations

import math
import time

CORNERS = ("br", "bl", "tr", "tl")


def _intersect(a, b) -> float:
    """Площадь пересечения прямоугольников (x, y, w, h)."""
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    x1, y1 = max(ax, bx), max(ay, by)
    x2, y2 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    return max(0.0, x2 - x1) * max(0.0, y2 - y1)


def _inside(px, py, r) -> bool:
    x, y, w, h = r
    return x <= px < x + w and y <= py < y + h


class Placement:
    """Оценка углов и позиция окна. Чистая логика, без Win32."""

    def __init__(self, work_area, active_size=(460, 300), margin: int = 20,
                 now: float | None = None):
        self.work = tuple(int(v) for v in work_area)       # (x, y, w, h)
        self.active_w, self.active_h = int(active_size[0]), int(active_size[1])
        self.margin = max(0, int(margin))
        self.scores = {k: 0.0 for k in CORNERS}
        self.current = CORNERS[0]
        self.last_tick = 0.0 if now is None else float(now)
        self._decay = 600.0                                # секунд памяти

    def rect(self, key: str, size) -> tuple[int, int, int, int]:
        """Прямоугольник окна размера size у выбранного угла."""
        wx, wy, ww, wh = self.work
        w, h = int(size[0]), int(size[1])
        m = self.margin
        if key in ("tl", "bl"):
            x = wx + m
        else:
            x = wx + ww - w - m
        if key in ("tl", "tr"):
            y = wy + m
        else:
            y = wy + wh - h - m
        # не вылезать за рабочую область на маленьком экране
        x = max(wx, min(x, wx + max(0, ww - w)))
        y = max(wy, min(y, wy + max(0, wh - h)))
        return int(x), int(y), w, h

    def active_rect(self, key: str):
        return self.rect(key, (self.active_w, self.active_h))

    def tick(self, cursor, fg_rect, now: float | None = None) -> str:
        """Добавить наблюдение (курсор, окно на переднем плане). -> выбранный угол."""
        now = time.monotonic() if now is None else float(now)
        dt = max(0.0, now - self.last_tick) if self.last_tick else 1.0
        self.last_tick = now
        k = math.exp(-dt / self._decay)
        for c in CORNERS:
            self.scores[c] *= k
        w, h = self.active_w, self.active_h
        for c in CORNERS:
            r = self.active_rect(c)
            if cursor is not None and _inside(cursor[0], cursor[1], r):
                self.scores[c] += 1.2
            if fg_rect is not None:
                cov = _intersect(r, fg_rect) / max(1.0, w * h)
                if cov > 0.0:
                    self.scores[c] += 3.2 * cov
        # равенство — в пользу правого нижнего (там меньше всего рабочих окон)
        self.current = min(CORNERS, key=lambda c: (round(self.scores[c], 6), CORNERS.index(c)))
        return self.current

    def best(self) -> str:
        return self.current
