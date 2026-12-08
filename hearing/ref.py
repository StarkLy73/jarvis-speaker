"""Опора динамика: то, что уже ушло в колонку, 48 кГц, моно, s16le.

Нет данных — динамик молчит, и слух остаётся на своём тихом тракте.
Короткая тишина внутри музыки опору не обрывает: иначе режимы мигали бы.

Байты из трубы не вырезаются сами по себе. Микрофон и опора приходят разными
часами, но пока оба потока целые, их можно поставить кадр к кадру. Дыра только
в одной дорожке сдвигает следующую музыку относительно микрофона, и фильтр
эха вычитает не тот кусок. Если очередь микрофона выбросила кадры, ровно
столько же старых отсчётов опоры убирает skip: обе дорожки теряют один интервал.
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
        self._owe = 0

    def take(self, n: int) -> np.ndarray | None:
        """n отсчётов 48 кГц либо None, если колонка молчит.

        Кусок короче кадра остаётся в буфере и не выбрасывается. Пока кадр
        не собрался, наружу идёт тишина удержания.
        """
        if self.dead or n <= 0:
            return None
        self._fill()
        self._pay()
        need = n * 2
        if len(self.buf) < need:
            return self._hold(n)
        raw = bytes(self.buf[:need])
        del self.buf[:need]
        pcm = np.frombuffer(raw, dtype="<i2").astype(np.float32) * np.float32(1.0 / 32768.0)
        if float(np.dot(pcm, pcm)) > n * 1e-7:
            self.until = time.monotonic() + HOLD_S
            return pcm
        return self._hold(n)

    def skip(self, samples: int) -> int:
        """Убрать самые старые отсчёты: микрофон уже выбросил те же миллисекунды.

        Если этих байт ещё нет в буфере, долг гасится следующим чтением трубы,
        раньше чем кадр попадёт в фильтр.
        """
        self._owe += max(0, int(samples))
        if self.dead or self._owe <= 0:
            return 0
        self._fill()
        return self._pay()

    def close(self) -> None:
        """Закрывает файл опоры, если он был открыт."""
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None

    def _pay(self) -> int:
        if self._owe <= 0 or not self.buf:
            return 0
        need = self._owe * 2
        have = len(self.buf) - len(self.buf) % 2
        take = min(need, have)
        if take <= 0:
            return 0
        del self.buf[:take]
        done = take // 2
        self._owe -= done
        return done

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
