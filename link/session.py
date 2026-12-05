"""Сессия с сервером JARVIS. Протокол — common/jarvis_proto.py, транспорт — WebSocket /ws.

Слух и воспроизведение этот модуль не импортируют. Наружу из связи
по-прежнему выходят локальные события play / pcm / eos / turn_close.
"""
from __future__ import annotations

import json
import logging
import queue
import socket
import threading
import time
import uuid
from pathlib import Path

from runtime.layout import home

from . import proto
from .ws import WebSocket

log = logging.getLogger("link.session")


class Reject(Exception):
    pass


class Identity:
    """speaker_id и токен. Если на плате уже есть /var/lib/jarvis, берём оттуда."""

    def __init__(self, directory: Path | None = None):
        self.dir = directory or _identity_dir()
        self.dir.mkdir(parents=True, exist_ok=True)

    def speaker_id(self) -> str:
        path = self.dir / "identity.json"
        try:
            return str(json.loads(path.read_text(encoding="utf-8"))["speaker_id"])
        except (OSError, ValueError, KeyError):
            speaker = str(uuid.uuid4())
            path.write_text(json.dumps({"speaker_id": speaker}), encoding="utf-8")
            log.info("Создан speaker_id %s", speaker)
            return speaker

    def token(self) -> str:
        try:
            return (self.dir / "token").read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def set_token(self, token: str) -> None:
        (self.dir / "token").write_text(token, encoding="utf-8")

    def clear_token(self) -> None:
        (self.dir / "token").unlink(missing_ok=True)


def _identity_dir() -> Path:
    legacy = Path("/var/lib/jarvis")
    if (legacy / "identity.json").is_file() or (legacy / "token").is_file():
        return legacy
    return home()


class JarvisUplink:
    def __init__(self, addr: str, identity: Identity | None = None):
        host, port = addr.rsplit(":", 1)
        self.host = host
        self.port = int(port)
        self.identity = identity or Identity()
        self.events: queue.Queue = queue.Queue()
        self.turn: dict | None = None
        self.playing = ""
        self.ready = False
        self.probe_url = ""
        self.training = False
        self._ws: WebSocket | None = None
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        threading.Thread(target=self._run, name="jarvis", daemon=True).start()
        threading.Thread(target=self._heartbeat, name="jarvis-ping", daemon=True).start()
        log.info("Сервер %s:%s, протокол %s", self.host, self.port, proto.PROTO)

    def open_turn(self, meta: dict) -> None:
        self.turn = dict(meta)
        self._send_turn()

    def write_pcm(self, data: bytes) -> None:
        if self.ready and self.turn and data:
            self._send_raw(data)

    def close_turn(self, reason: str) -> None:
        meta = self.turn
        self.turn = None
        if meta is None or reason == "server" or not self.ready:
            return
        if reason == "reject":
            self._send_text(proto.dumps(
                "turn_cancel", turn=str(meta.get("turn") or ""), reason=reason))
            return
        # Сервер сам закрывает фразу по тишине в потоке. Без этих нулей он ждёт таймаут.
        self._send_raw(b"\x00" * (proto.MIC_RATE * 2 // 2))

    def play_done(self, play: str, reason: str) -> None:
        if play and play == self.playing:
            self.playing = ""
        if not play:
            return
        fields = {"id": play}
        if reason in ("stop", "error"):
            fields["aborted"] = True
        self._send_text(proto.dumps("playback_done", **fields))

    def set_probe(self, url: str) -> None:
        self.probe_url = str(url or "")
        if self.training and self.probe_url:
            self._send_training()

    def report(self, msg: dict) -> None:
        log.info("Статус модуля остаётся на колонке: %s", msg.get("state"))

    def stop(self) -> None:
        self._stop.set()
        ws = self._ws
        if ws is not None:
            ws.close()

    def _send_turn(self) -> None:
        meta = self.turn
        if not self.ready or meta is None:
            return
        self._send_text(proto.dumps(
            "turn_start",
            turn=str(meta.get("turn") or ""),
            rate=int(meta.get("rate") or proto.MIC_RATE),
            wake_word=str(meta.get("word") or "jarvis"),
            preroll_ms=0,
        ))

    def _send_text(self, text: str) -> None:
        ws = self._ws
        if ws is None or not self.ready:
            return
        try:
            with self._send_lock:
                ws.send(text)
        except OSError:
            pass

    def _send_raw(self, data: bytes) -> None:
        ws = self._ws
        if ws is None or not self.ready:
            return
        try:
            with self._send_lock:
                ws.send(data)
        except OSError:
            pass

    def _run(self) -> None:
        delay = 1.0
        while not self._stop.is_set():
            try:
                ws = WebSocket(self.host, self.port)
            except OSError as exc:
                log.info("Соединение с %s:%s не удалось: %s", self.host, self.port, exc)
                if self._stop.wait(delay):
                    return
                delay = min(delay * 2, 10)
                continue
            self._ws = ws
            delay = 1.0
            try:
                self._hello(ws)
                self._read(ws)
            except Reject as exc:
                log.warning("Сервер отклонил колонку: %s", exc)
                if str(exc) == "bad_token":
                    self.identity.clear_token()
                    delay = 1.0
                else:
                    delay = 10.0
            except (OSError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
                log.info("Связь оборвалась: %s", exc)
            finally:
                self.ready = False
                self.playing = ""
                self._ws = None
                ws.close()
            if self._stop.wait(delay):
                return

    def _hello(self, ws: WebSocket) -> None:
        hello = {
            "proto": proto.PROTO,
            "speaker_id": self.identity.speaker_id(),
            "name": socket.gethostname() or "jarvis",
            "version": "0.3.0",
            "caps": {
                "mic_rate": proto.MIC_RATE,
                "spk_rate": proto.TTS_RATE,
                "volume": "speaker",
                "leds": 12,
                "media_abort": 1,
                "training": 1,
            },
        }
        token = self.identity.token()
        if token:
            hello["token"] = token
        try:
            ip = ws.sock.getsockname()[0]
        except OSError:
            ip = ""
        if ip:
            hello["ip"] = ip
        with self._send_lock:
            ws.send(proto.dumps("hello", **hello))

    def _read(self, ws: WebSocket) -> None:
        deadline = time.monotonic() + 10
        answered = False
        while not self._stop.is_set():
            try:
                raw = ws.recv(1)
            except TimeoutError:
                if not answered and not self.ready and time.monotonic() > deadline:
                    raise TimeoutError("нет ответа на hello")
                continue
            if raw is None:
                return
            if isinstance(raw, bytes):
                if self.ready and self.playing:
                    self.events.put({"type": "pcm", "data": raw})
                continue
            msg = proto.loads(raw)
            kind = msg["t"]
            if kind == "welcome":
                if msg.get("token"):
                    self.identity.set_token(str(msg["token"]))
                    log.info("Получен токен сопряжения")
                answered = True
                self.ready = True
                log.info("Сервер принял колонку")
                self._send_turn()
                if self.training:
                    self._send_training()
            elif kind == "pending":
                answered = True
                log.info(
                    "Ждём одобрения в панели: %s (id %s)",
                    msg.get("message", ""),
                    self.identity.speaker_id(),
                )
            elif kind == "reject":
                raise Reject(str(msg.get("reason") or "?"))
            elif self.ready:
                self._server(msg)

    def _server(self, msg: dict) -> None:
        kind = msg["t"]
        if kind == "turn_stop":
            self.turn = None
            self.events.put({
                "type": "turn_close",
                "turn": str(msg.get("turn") or ""),
                "reason": "server",
            })
        elif kind == "tts_start":
            play = str(msg.get("id") or "")
            self.playing = play
            self.events.put({
                "type": "play",
                "play": play,
                "kind": "media" if msg.get("media") else "tts",
                "rate": int(msg.get("rate") or proto.TTS_RATE),
                "channels": int(msg.get("channels") or 1),
                "format": str(msg.get("fmt") or "s16le"),
            })
        elif kind == "tts_end":
            play = str(msg.get("id") or self.playing)
            if msg.get("abort"):
                self.events.put({"type": "stop", "play": play})
            else:
                self.events.put({"type": "eos"})
            self.playing = ""
        elif kind == "turn_end":
            log.info("Диалог закрыт сервером: %s", msg.get("reason") or "")
        elif kind == "command" and msg.get("name") == "training":
            self.training = bool(msg.get("on", True))
            log.info(
                "Прослушивание %s%s",
                "включено" if self.training else "выключено",
                f": {self.probe_url}" if self.training and self.probe_url else "",
            )
            self._send_training()
        else:
            log.debug("Сообщение сервера %s", kind)

    def _send_training(self) -> None:
        data = {"on": self.training}
        if self.training and self.probe_url:
            data["url"] = self.probe_url
            data["port"] = 8770
        self._send_text(proto.dumps("event", name="training", data=data))

    def _heartbeat(self) -> None:
        while not self._stop.wait(10):
            ws = self._ws
            if ws is None or not self.ready:
                continue
            try:
                with self._send_lock:
                    ws.ping()
            except OSError:
                return
