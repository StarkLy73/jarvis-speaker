"""Анимация загрузки (тот же код, что jarvis_speaker/bootanim.py для systemd -I).

Канонический исполняемый файл для службы — ../bootanim.py (без импортов пакета).
Этот модуль подгружает его по пути, чтобы UI-домен и тесты импортировали из ui/.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent / "bootanim.py"
_spec = importlib.util.spec_from_file_location("jarvis_speaker._bootanim_impl", _ROOT)
_mod = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(_mod)
globals().update({k: v for k, v in vars(_mod).items() if not k.startswith("__")})
