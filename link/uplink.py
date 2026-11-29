"""Край сервера. Соседи колонки этот файл не импортируют.

Локальные модули говорят кадрами. Наружу уходит тот же кадр:
вид 1 — JSON, вид 2 — PCM s16le, вид 3 — конец.
Другой протокол сервера меняется здесь и только здесь.
"""
from __future__ import annotations

import json
import logging
import queue
import socket
import threading

from runtime.frames import KIND_EOS, KIND_JSON, KIND_PCM, read_frame, write_frame

log = logging.getLogger("link.uplink")


class NullUplink:
    """Сервер не задан. Ходы принимаются, чтобы слух не ждал сеть."""

    def __init__(self):
        self.events: queue.Queue = queue.Queue()
        self._said = False

    def open_turn(self, meta: dict) -> None:
        if not self._said:
            log.info("Сервер не задан, ход остаётся на колонке")
            self._said = True

    def write_pcm(self, data: bytes) -> None:
        return

    def close_turn(self, reason: str) -> None:
        return

    def play_done(self, play: str, reason: str) -> None:
        return

    def report(self, msg: dict) -> None:
        return

    def stop(self) -> None:
        return


class LoopbackUplink:
    """Вместо сервера возвращает услышанное в воспроизведение. Для проверки тракта."""

    def __init__(self):
        self.events: queue.Queue = queue.Queue()
        self.started = False
        self.play = ""

    def open_turn(self, meta: dict) -> None:
        self.started = False
        self.play = str(meta.get("turn") or "loop")

    def write_pcm(self, data: bytes) -> None:
        if not self.started:
            self.started = True
            self.events.put({
                "type": "play",
                "play": self.play,
                "kind": "tts",
                "rate": 16000,
                "channels": 1,
                "format": "s16le",
            })
        self.events.put({"type": "pcm", "data": data})

    def close_turn(self, reason: str) -> None:
        self.events.put({"type": "eos"})
        self.started = False

    def play_done(self, play: str, reason: str) -> None:
        return

    def report(self, msg: dict) -> None:
        return

    def stop(self) -> None:
        return


class TcpUplink:
    def __init__(self, addr: str):
        host, port = addr.rsplit(":", 1)
        self.host = host
        self.port = int(port)
        self.events: queue.Queue = queue.Queue()
        self.turn: dict | None = None
        self._sock: socket.socket | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        threading.Thread(target=self._run, name="uplink", daemon=True).start()
        log.info("Сервер %s:%s", self.host, self.port)

    def open_turn(self, meta: dict) -> None:
        self.turn = dict(meta)
        self._send_json({"type": "turn_open", **self.turn})

    def write_pcm(self, data: bytes) -> None:
        self._send(KIND_PCM, data)

    def close_turn(self, reason: str) -> None:
        meta = self.turn or {}
        self.turn = None
        self._send_json({
            "type": "turn_close",
            "turn": meta.get("turn", ""),
            "reason": reason,
        })

    def play_done(self, play: str, reason: str) -> None:
        self._send_json({"type": "play_done", "play": play, "reason": reason})

    def report(self, msg: dict) -> None:
        self._send_json(msg)

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                sock = socket.create_connection((self.host, self.port), timeout=5)
            except OSError:
                if self._stop.wait(1):
                    return
                continue
            sock.settimeout(None)
            with self._lock:
                self._sock = sock
            if self.turn:
                self._send_json({"type": "turn_open", **self.turn})
            try:
                while not self._stop.is_set():
                    frame = read_frame(sock)
                    if frame is None:
                        break
                    kind, payload = frame
                    if kind == KIND_JSON:
                        self.events.put(json.loads(payload.decode("utf-8")))
                    elif kind == KIND_PCM:
                        self.events.put({"type": "pcm", "data": payload})
                    elif kind == KIND_EOS:
                        self.events.put({"type": "eos"})
            except (OSError, ValueError, json.JSONDecodeError):
                log.warning("Сервер оборвал кадр")
            finally:
                with self._lock:
                    if self._sock is sock:
                        self._sock = None
                try:
                    sock.close()
                except OSError:
                    pass

    def _send_json(self, obj: dict) -> None:
        self._send(KIND_JSON, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _send(self, kind: int, payload: bytes) -> None:
        with self._lock:
            sock = self._sock
        if sock is None:
            return
        try:
            write_frame(sock, kind, payload)
        except OSError:
            pass
