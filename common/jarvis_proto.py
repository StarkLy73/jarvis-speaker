"""Протокол JARVIS, версия 1 (описан в документе «Этап 0»).

Один WebSocket на колонку: JSON-кадры (поле "t" = тип) и бинарные кадры
с «сырым» PCM. Здесь только константы и мелкие помощники; общие для колонки
и сервера.
"""
import json
import uuid

PROTO = 1
DEFAULT_PORT = 8765          # WebSocket (/ws) и веб-панель (/)
DISCOVERY_PORT = 8766        # UDP-broadcast: запасной способ найти сервер
DISCOVERY_QUERY = b"JARVIS?"

MIC_RATE = 16000             # вверх: 16 бит, моно, little-endian
CHUNK_MS = 40                # размер кадра с микрофона
TTS_RATE = 48000             # вниз по умолчанию (объявляется в tts_start)

# Состояния колонки (раздел 6 документа)
STATES = (
    "boot", "no_network", "searching_server", "pending_approval", "ready",
    "wake", "listen", "think", "speak", "error", "muted",
    "training",              # режим обучения (колонка 0.7.0): звук на стенд, слово не слушает
)


def dumps(t: str, **fields) -> str:
    """Собирает компактное JSON-сообщение с полем t."""
    return json.dumps({"t": t, **fields}, ensure_ascii=False,
                      separators=(",", ":"))


def loads(raw) -> dict:
    """Разбирает сообщение и отклоняет его, если в нём нет поля t."""
    msg = json.loads(raw)
    if not isinstance(msg, dict) or "t" not in msg:
        raise ValueError("не JSON-сообщение протокола")
    return msg


def new_id() -> str:
    """Короткий случайный идентификатор диалога/потока."""
    return uuid.uuid4().hex[:8]
