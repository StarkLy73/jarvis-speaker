"""Фразы слуха для колонки JARVIS, без шины runtime.

Слух по-прежнему сам считает лучи и эхо. Сюда уходит только результат:
направление, подтверждённая фраза и следующие кадры. Кольцо слух не трогает.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import socket
import threading

log = logging.getLogger("hearing.feed")

SOCK = os.environ.get("JARVIS_HEARING_SOCK", "/run/jarvis/hearing.sock")


def _pcm(buf) -> bytes:
    if hasattr(buf, "tobytes"):
        return buf.tobytes()
    return bytes(buf)


def pack(msg: dict) -> bytes:
    """Ставит перед текстом сообщения четыре байта его длины."""
    raw = json.dumps(msg, ensure_ascii=False).encode("utf-8")
    return len(raw).to_bytes(4, "big") + raw


def unpack(blob: bytes) -> dict:
    """Превращает текст сообщения в словарь."""
    return json.loads(blob.decode("utf-8"))


class ColumnFeed:
    """Слушает одно подключение колонки и шлёт ей кадры."""

    def __init__(self, path: str = SOCK):
        self.path = path
        self._srv = None
        self._conn = None
        self._lock = threading.Lock()
        self._busy = False
        self._cue = False
        self._prev = ""
        self.on_release = None

    def start(self) -> None:
        """Создаёт локальное соединение и в фоне ждёт колонку."""
        folder = os.path.dirname(self.path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.path)
        os.chmod(self.path, 0o666)
        srv.listen(1)
        srv.settimeout(0.5)
        self._srv = srv
        threading.Thread(target=self._accept, name="column-feed", daemon=True).start()
        log.info("Колонка забирает фразы из %s", self.path)

    def close(self) -> None:
        """Закрывает соединение и удаляет файл, через который колонка подключалась."""
        with self._lock:
            conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        srv = self._srv
        self._srv = None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        try:
            os.unlink(self.path)
        except OSError:
            pass

    def observe(self, step) -> None:
        """Шлёт колонке слабое слово, срабатывание, направление, фразу и живые кадры."""
        # «Уточняю» — ещё не слово. Раньше этот кадр сразу включал колонке «слушаю»
        # и приглушал музыку, хотя детектор порог так и не перешёл.
        fresh = step.mode == "confirm" and self._prev != "confirm"
        weak = step.mode == "refine" and self._prev != "refine"
        self._prev = step.mode
        if step.mode in ("confirm", "track", "refine"):
            self._busy = True
        if weak:
            score = float(step.scores[0]) if getattr(step, "scores", None) else 0.0
            self.send({
                "t": "weak",
                "word": step.word or "",
                "score": score,
                "az": None if step.azimuth is None else float(step.azimuth),
            })
        if fresh:
            self._cue = True
            self.send({
                "t": "fired",
                "word": step.word or "",
                "az": None if step.azimuth is None else float(step.azimuth),
            })
        if step.azimuth is not None:
            self.send({"t": "az", "az": float(step.azimuth), "mode": step.mode or ""})
        if step.phrase is not None and len(step.phrase):
            score = float(step.scores[0]) if getattr(step, "scores", None) else 0.0
            self.send({
                "t": "phrase",
                "word": step.word or "",
                "az": None if step.azimuth is None else float(step.azimuth),
                "score": score,
                "pcm": base64.b64encode(_pcm(step.phrase)).decode("ascii"),
            })
        if step.live is not None and len(step.live):
            self.send({"t": "pcm", "pcm": base64.b64encode(_pcm(step.live)).decode("ascii")})

    def note_listen(self) -> None:
        """Если фраза ещё шла, сообщает колонке, что луч отпущен."""
        self._cue = False
        self._prev = "listen"
        if not self._busy:
            return
        self._busy = False
        self.send({"t": "release"})

    def send(self, msg: dict) -> None:
        """Отправляет сообщение колонке и забывает соединение, если запись не удалась."""
        blob = pack(msg)
        with self._lock:
            conn = self._conn
            if conn is None:
                return
            try:
                conn.sendall(blob)
            except OSError:
                self._conn = None
                try:
                    conn.close()
                except OSError:
                    pass

    def _accept(self) -> None:
        while self._srv is not None:
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            conn.settimeout(None)
            with self._lock:
                old, self._conn = self._conn, conn
            if old is not None:
                try:
                    old.close()
                except OSError:
                    pass
            threading.Thread(target=self._read, args=(conn,), name="column-read", daemon=True).start()
            log.info("Колонка подключилась к слуху")
            # Перезапуск слуха обрывает фразу. Без этого колонка так и сидит
            # в «слушаю», а музыка остаётся приглушённой.
            self.send({"t": "release"})

    def take(self, msg: dict) -> None:
        """Кадр от колонки. Сейчас это только «диалог кончился, отпусти луч»."""
        if msg.get("t") == "release":
            fn = self.on_release
            if fn is not None:
                fn()

    def _read(self, conn) -> None:
        buf = b""
        while True:
            try:
                chunk = conn.recv(65536)
            except OSError:
                return
            if not chunk:
                return
            buf += chunk
            while len(buf) >= 4:
                n = int.from_bytes(buf[:4], "big")
                if n <= 0 or n > 1_000_000:
                    return
                if len(buf) < 4 + n:
                    break
                raw, buf = buf[4:4 + n], buf[4 + n:]
                try:
                    self.take(json.loads(raw.decode("utf-8")))
                except ValueError:
                    continue
