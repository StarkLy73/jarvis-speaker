"""JARVIS Laptop — голосовой клиент для ноутбука Windows.

Слушает кодовое слово локально, показывает кольцо и текст поверх рабочего стола.
Общий протокол с сервером — common/jarvis_proto.py, кодовое слово — модель
openWakeWord из speaker/models (тот же исполнитель, что у колонки).
"""
import os
import sys

__version__ = "0.2.0"


def _ensure_paths() -> str:
    """Добавить common/ и speaker/ в sys.path; вернуть корень репозитория."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    for p in (os.path.join(root, "common"), os.path.join(root, "speaker"), root):
        if p not in sys.path:
            sys.path.insert(0, p)
    return root


ROOT = _ensure_paths()
