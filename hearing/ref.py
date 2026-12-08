"""Опора динамика: то, что уже ушло в колонку, 48 кГц, моно, s16le.

Нет данных — динамик молчит, и слух остаётся на своём тихом тракте.
Короткая тишина внутри музыки опору не обрывает: иначе режимы мигали бы.
"""
from __future__ import annotations

import os
import time

import numpy as np

HOLD_S = 0.4


class SpeakerRef:
    """Читает файл опоры и отдаёт кадры, пока колонка звучит или только что замолчала."""

    def __init__(self, path: str):
        self.path = path
        self.fd = None
        self.buf = bytearray()
        self.until = 0.0
        self.dead = not path
        self.skipped = 0

    def take(self, n: int) -> np.ndarray | None:
        """n отсчётов 48 кГц либо None, если колонка молчит."""
        if self.dead or n <= 0:
            return None
        self._fill()
        need = n * 2
        if len(self.buf) < need:
            return self._hold(n)
        raw = bytes(self.buf[:need])
        del self.buf[:need]
        pcm = np.frombuffer(raw, dtype="<i2").astype(np.float32) * np.float32(1.0 / 32768.0)
        # Выше 2 с — часы разъехались. Лишнее запоминаем в skipped:
        # цикл выкинет и микрофон, и эту опору, комнату фильтра не трогая.
        if len(self.buf) > need * 100:
            keep = need * 50
            drop = len(self.buf) - keep
            drop -= drop % 2
            if drop > 0:
                del self.buf[:drop]
                self.skipped += drop // 2
        if float(np.dot(pcm, pcm)) > n * 1e-7:
            self.until = time.monotonic() + HOLD_S
            return pcm
        return self._hold(n)

    def drop_pending(self) -> int:
        """Выбрасывает уже прочитанную опору. Следующий кадр — текущий звук динамика."""
        if self.dead:
            return 0
        self._fill()
        n = len(self.buf) // 2
        del self.buf[:]
        return n

    def close(self) -> None:
        """Закрывает файл опоры, если он был открыт."""
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None

    def _hold(self, n: int) -> np.ndarray | None:
        if time.monotonic() < self.until:
            return np.zeros(n, np.float32)
        return None

    def _fill(self) -> None:
        if self.fd is None:
            self._open()
        if self.fd is None:
            return
        while True:
            try:
                chunk = os.read(self.fd, 8192)
            except BlockingIOError:
                return
            except OSError:
                self.close()
                self.dead = True
                return
            if not chunk:
                return
            self.buf += chunk

    def _open(self) -> None:
        if not self.path:
            self.dead = True
            return
        if not os.path.exists(self.path):
            return
        try:
            self.fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            self.fd = None
