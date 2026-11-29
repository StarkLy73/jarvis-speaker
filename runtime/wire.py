"""Одна JSON-строка — одно сообщение шины."""
from __future__ import annotations

import json


def dump(msg: dict) -> bytes:
    return (json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def loads(line: bytes) -> dict:
    data = json.loads(line.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("сообщение шины — объект")
    return data
