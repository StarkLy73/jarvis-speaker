"""Пути и порты. Домашняя папка состояния — JARVIS_HOME, иначе var/ в корне репозитория."""
from __future__ import annotations

import os
from pathlib import Path

MODULES = ("hearing", "link", "playback")

# Тот же файл, что читает отдельная проверка слуха. JARVIS_REF перебивает оба места.
REF_FIFO = os.environ.get("JARVIS_REF", "/home/jarvis/hearing-fw/test_music/ref.fifo")


def tree() -> Path:
    return Path(__file__).resolve().parents[1]


def home() -> Path:
    return Path(os.environ.get("JARVIS_HOME", tree() / "var"))


def state_path() -> Path:
    return home() / "state.json"


def control_path() -> Path:
    return home() / "control.json"


def slots_dir() -> Path:
    return home() / "slots"


def bus_addr() -> tuple[str, int]:
    return ("127.0.0.1", int(os.environ.get("JARVIS_BUS_PORT", "47630")))


def up_port() -> int:
    return int(os.environ.get("JARVIS_UP_PORT", "47631"))


def down_port() -> int:
    return int(os.environ.get("JARVIS_DOWN_PORT", "47632"))
