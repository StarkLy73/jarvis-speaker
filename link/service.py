"""Слух → сервер → воспроизведение. Карта и микрофон здесь не открываются."""
from __future__ import annotations

import json
import logging
import queue
import time

from runtime.client import Client
from runtime.frames import KIND_EOS, KIND_JSON, KIND_PCM, FrameClient, FrameServer
from runtime.layout import down_port, up_port

from .inbox import Inbox
from .session import JarvisUplink
from .uplink import LoopbackUplink, NullUplink

log = logging.getLogger("link")


class Service:
    def __init__(self, uplink):
        self.uplink = uplink
        self.client = Client("link", "0.3.0", ["link/1"])
        self.turn = ""
        self.play = ""
        self._stop = False
        self._up_q: queue.Queue = queue.Queue()
        self._local: queue.Queue = queue.Queue()
        self.down: FrameServer | None = None
        self.inbox = Inbox(self._busy)

    def run(self) -> None:
        self.client.start()
        self.down = FrameServer(down_port())
        self.down.start()
        FrameClient(up_port(), self._enqueue_up, self._up_gone)
        self.client.ready()
        log.info("Связь готова, вверх %s, вниз %s", up_port(), down_port())
        while not self._stop:
            self._drain_up()
            self._drain_uplink()
            self._drain_bus()
            self._drain_local()
            time.sleep(0.01)
        self.uplink.stop()
        self.client.close()
        if self.down is not None:
            self.down.close()

    def _enqueue_up(self, kind: int, payload: bytes) -> None:
        self._up_q.put((kind, payload))

    def _up_gone(self) -> None:
        self._local.put("up_gone")

    def _drain_local(self) -> None:
        while True:
            try:
                item = self._local.get_nowait()
            except queue.Empty:
                return
            if item == "up_gone" and self.turn:
                log.info("Слух отключился, закрываю ход")
                self.turn = ""
                self.uplink.close_turn("hearing")

    def _drain_up(self) -> None:
        while True:
            try:
                kind, payload = self._up_q.get_nowait()
            except queue.Empty:
                return
            if kind == KIND_JSON:
                self._up_json(payload)
            elif kind == KIND_PCM and self.turn:
                self.uplink.write_pcm(payload)
            elif kind == KIND_EOS and self.turn:
                self.turn = ""
                self.uplink.close_turn("eos")

    def _up_json(self, payload: bytes) -> None:
        try:
            msg = json.loads(payload.decode("utf-8"))
        except json.JSONDecodeError:
            log.warning("битый кадр слуха")
            return
        kind = msg.get("type")
        if kind == "turn_open":
            self.turn = str(msg.get("turn") or "")
            log.info("Ход %s, слово «%s»", self.turn, msg.get("word") or "")
            self.uplink.open_turn(msg)
        elif kind == "turn_close" and self.turn and self.turn == str(msg.get("turn") or self.turn):
            self.turn = ""
            self.uplink.close_turn(str(msg.get("reason") or ""))

    def _drain_uplink(self) -> None:
        assert self.down is not None
        while True:
            try:
                ev = self.uplink.events.get_nowait()
            except queue.Empty:
                return
            kind = ev.get("type")
            if kind == "play":
                self.play = str(ev.get("play") or "")
                self.down.send_json(ev)
            elif kind == "pcm":
                self.down.send_pcm(ev.get("data") or b"")
            elif kind in ("eos", "stop"):
                if kind == "stop":
                    self.down.send_json(ev)
                self.down.send_eos()
                self.play = ""
            elif kind == "turn_close":
                self.client.send(
                    "hearing", "turn_close",
                    turn=str(ev.get("turn") or ""), reason="server")
            elif kind == "volume":
                self.client.send("playback", "volume", value=ev.get("value", 1))
            elif kind in ("module_begin", "module_part", "module_apply", "module_cancel"):
                self._module(ev)

    def _busy(self) -> bool:
        return bool(self.turn or self.play)

    def _module(self, ev: dict) -> None:
        kind = ev.get("type")
        if kind == "module_begin":
            status = self.inbox.begin(ev)
        elif kind == "module_part":
            status = self.inbox.part(ev)
        elif kind == "module_apply":
            status = self.inbox.apply(ev)
        else:
            status = self.inbox.cancel(ev)
        if status is not None:
            log.info("Модуль %s: %s", status.get("name"), status.get("state"))
            self.uplink.report(status)

    def _drain_bus(self) -> None:
        for msg in self.client.poll():
            kind = msg.get("type")
            if kind == "shutdown":
                self._stop = True
            elif kind == "probe":
                url = str(msg.get("url") or "")
                if url and hasattr(self.uplink, "set_probe"):
                    log.info("Сервер сможет слушать колонку: %s", url)
                    self.uplink.set_probe(url)
            elif kind == "play_done":
                play = str(msg.get("play") or "")
                reason = str(msg.get("reason") or "")
                log.info("Звук %s закончился: %s", play, reason)
                self.uplink.play_done(play, reason)
                if play == self.play:
                    self.play = ""
            elif kind == "peer_down" and msg.get("name") == "playback":
                if self.play:
                    self.uplink.play_done(self.play, "error")
                    self.play = ""


def make_uplink(server: str, loopback: bool):
    if loopback:
        log.info("Петля: услышанное вернётся в динамик")
        return LoopbackUplink()
    if server:
        return JarvisUplink(server)
    return NullUplink()
