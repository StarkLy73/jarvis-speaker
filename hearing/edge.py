"""Край слуха к шине. Включается флагом --bus и молчит в обычной проверке.

Поток вверх хранит порядок: сначала описание хода, потом отсчёты, потом конец.
Приглушение уходит в воспроизведение и больше не трогает регулятор карты.
"""
from __future__ import annotations

import logging
import math
import time

from runtime.client import Client
from runtime.frames import FrameServer
from runtime.layout import up_port

log = logging.getLogger("hearing.edge")


def _pcm(buf) -> bytes:
    if hasattr(buf, "tobytes"):
        return buf.tobytes()
    return bytes(buf)


class Edge:
    """Передаёт ход слуха на шину: приглушение, описание фразы и звук."""

    def __init__(self):
        self.client = Client("hearing", "1.0.0", ["hearing/1"])
        self.up = FrameServer(up_port())
        self.up.on_connect = self._on_connect
        self.turn = ""
        self.meta: dict | None = None
        self.ducked = False
        self.resend = False
        self.remote = False

    def start(self) -> None:
        """Запускает поток кадров и клиент шины и сообщает, что слух готов."""
        self.up.start()
        self.client.start()
        self.client.ready()
        log.info("Слух на шине, поток %s", up_port())

    def close(self) -> None:
        """Завершает ход и закрывает поток и клиент."""
        self._end("local")
        self.up.close()
        self.client.close()

    def observe(self, step) -> str | None:
        """Приглушает воспроизведение, шлёт фразу и кадры, а закрытие хода с шины возвращает как отпуск луча."""
        try:
            if self.poll() == "release":
                return "release"
            if step.mode in ("confirm", "track") and not self.ducked:
                self.client.send("playback", "duck", seconds=0.5)
                self.ducked = True
            if self.resend and self.turn and self.meta is not None:
                self.resend = False
                self.up.send_json(self.meta)
            if step.phrase is not None:
                self._open(step)
                self.up.send_pcm(_pcm(step.phrase))
            if self.turn and step.live is not None and len(step.live):
                self.up.send_pcm(_pcm(step.live))
        except Exception:
            log.exception("шина слуха")
        return None

    def poll(self) -> str | None:
        """Если шина закрыла ход или просит остановку, завершает ход и просит отпустить луч."""
        for msg in self.client.poll():
            if msg.get("type") == "turn_close" and msg.get("src") == "link":
                if not msg.get("turn") or msg.get("turn") == self.turn:
                    self.remote = True
            elif msg.get("type") == "shutdown":
                self.remote = True
        if not self.remote:
            return None
        self.remote = False
        self._end("server")
        return "release"

    def note_listen(self) -> None:
        """Луч отпущен: вернуть громкость и закрыть ход. Повторный вызов ничего не шлёт."""
        if not self.ducked and not self.turn:
            return
        try:
            if self.ducked:
                self.client.send("playback", "restore", seconds=1.5)
                self.ducked = False
            self._end("local")
        except Exception:
            log.exception("закрытие хода")

    def _on_connect(self) -> None:
        self.resend = True

    def _open(self, step) -> None:
        azimuth = step.azimuth
        self.turn = f"{int(time.time())}-{time.monotonic_ns() % 100000}"
        self.meta = {
            "type": "turn_open",
            "turn": self.turn,
            "word": step.word or "",
            "azimuth_deg": None if azimuth is None else round(math.degrees(azimuth) % 360.0, 1),
            "rate": 16000,
            "channels": 1,
            "format": "s16le",
        }
        self.up.send_json(self.meta)
        self.resend = False

    def _end(self, reason: str) -> None:
        turn = self.turn
        if not turn:
            return
        self.turn = ""
        self.up.send_json({"type": "turn_close", "turn": turn, "reason": reason})
        self.up.send_eos()
