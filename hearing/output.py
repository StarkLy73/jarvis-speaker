"""Громкость выхода на время команды.

После кодового слова уровень уходит в ноль за полсекунды.
Когда фраза кончилась, за полторы секунды возвращается то, что было.
"""
from __future__ import annotations

import logging
import re
import subprocess
import time

log = logging.getLogger("hearing.output")


def _run(args: list[str]) -> str:
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (r.stdout or "") + (r.stderr or "")


def _discover() -> tuple[str, str] | None:
    cards = []
    text = _run(["aplay", "-l"])
    for line in text.splitlines():
        m = re.search(r"card (\d+): (\S+)", line)
        if m:
            cards.append(m.group(2))
    if "Headphones" not in cards:
        cards.insert(0, "Headphones")
    for card in cards:
        body = _run(["amixer", "-c", card, "scontents"])
        found = []
        name = None
        has_play = False
        for line in body.splitlines():
            m = re.match(r"Simple mixer control '([^']+)'", line)
            if m:
                if name and has_play:
                    found.append(name)
                name = m.group(1)
                has_play = False
            elif "pvolume" in line or ("Playback" in line and "%" in line):
                has_play = True
        if name and has_play:
            found.append(name)
        for prefer in ("PCM", "Master", "Headphone", "Playback"):
            if prefer in found:
                return card, prefer
        if found:
            return card, found[0]
    return None


class OutputLevel:
    """Линейный переход аппаратной громкости. Доля 1 — как было до приглушения."""

    def __init__(self):
        found = _discover()
        self.card = found[0] if found else ""
        self.control = found[1] if found else ""
        self.saved: float | None = None
        self.level: float | None = None
        self._from = 0.0
        self._to = 0.0
        self._t0 = 0.0
        self._span = 0.0
        self._moving = False
        if self.card:
            self.level = self._read()
            log.info("Громкость выхода: %s / %s, сейчас %s%%",
                     self.card, self.control,
                     "?" if self.level is None else f"{self.level:.0f}")
        else:
            log.info("Регулятор громкости выхода не найден")

    def _read(self) -> float | None:
        body = _run(["amixer", "-c", self.card, "sget", self.control])
        nums = [int(n) for n in re.findall(r"\[(\d+)%\]", body)]
        if not nums:
            return None
        return float(sum(nums) / len(nums))

    def _write(self, percent: float):
        percent = max(0.0, min(100.0, float(percent)))
        _run(["amixer", "-q", "-c", self.card, "sset", self.control, f"{percent:.0f}%"])
        self.level = percent

    def duck(self, seconds: float = 0.5):
        """Запускает плавный уход громкости выхода в ноль."""
        if not self.card:
            return
        if self.saved is None:
            self.saved = self.level if self.level is not None else self._read()
        self._from = 0.0 if self.level is None else self.level
        self._to = 0.0
        self._t0 = time.monotonic()
        self._span = max(0.05, float(seconds))
        self._moving = True
        log.info("Громкость в ноль за %.1f с, было %s%%",
                 self._span, "?" if self.saved is None else f"{self.saved:.0f}")

    def restore(self, seconds: float = 1.5):
        """Запускает плавный возврат громкости выхода к сохранённой."""
        if not self.card or self.saved is None:
            self._moving = False
            return
        self._from = 0.0 if self.level is None else self.level
        self._to = self.saved
        self._t0 = time.monotonic()
        self._span = max(0.05, float(seconds))
        self._moving = True
        log.info("Громкость обратно к %.0f%% за %.1f с", self._to, self._span)

    def tick(self) -> float:
        """Доля от сохранённого уровня. Ею умножается опора эха."""
        if self._moving and self.card:
            t = (time.monotonic() - self._t0) / self._span
            t = 0.0 if t < 0 else (1.0 if t > 1 else t)
            level = self._from + (self._to - self._from) * t
            if self.level is None or abs(level - self.level) >= 2.0 or t >= 1.0:
                self._write(level)
            if t >= 1.0:
                self._moving = False
                if self._to > 0:
                    self.saved = None
        if not self.saved:
            return 1.0
        cur = 0.0 if self.level is None else self.level
        return max(0.0, min(1.0, cur / self.saved))
