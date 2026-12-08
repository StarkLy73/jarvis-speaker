"""Настройки этой колонки для отдельного слуха.

Слух со своими режимами и потоками не встраивается в службу колонки.
При запуске он читает тот же speaker.toml и берёт оттуда микрофон,
модели кодового слова, порог, кольцо и включено ли эхо.
Явный флаг командной строки важнее файла.
"""
from __future__ import annotations

import os
import re
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

_HW = re.compile(r"^(?:plug)?hw:(?:CARD=)?([^,]+)(?:,(?:DEV=)?(\d+))?$", re.I)
_CARD = re.compile(r"card (\d+): (\S+) \[(.*?)\], device (\d+): (.*)")
_MIC_HINTS = ("ac10", "seeed", "voicecard", "4mic", "respeaker")
_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Column:
    """Настройки этой колонки: микрофон, модели, порог, кольцо и эхо."""

    path: str | None = None
    device: str | None = None
    card: str | None = None
    model_dir: str | None = None
    words: list[str] | None = None
    threshold: float | None = None
    patience: int | None = None
    scout: float | None = None
    leds: bool | None = None
    aec: bool | None = None


def hw_device(spec: str) -> tuple[str, str | None]:
    """plughw: или hw: из конфига колонки → устройство захвата S32 и карта amixer."""
    text = (spec or "").strip()
    m = _HW.match(text)
    if not m:
        return text, None
    card, dev = m.group(1), m.group(2) or "0"
    return f"hw:{card},{dev}", card


def _arecord_mic() -> str | None:
    try:
        out = subprocess.run(["arecord", "-l"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    found = []
    for line in out.splitlines():
        m = _CARD.search(line)
        if m:
            found.append((f"hw:{m.group(1)},{m.group(4)}", m.group(1), line.lower()))
    for dev, card, desc in found:
        if any(h in desc for h in _MIC_HINTS):
            return dev
    return found[0][0] if found else None


def _search(explicit: str | None) -> Path | None:
    if explicit:
        path = Path(explicit)
        return path if path.is_file() else None
    env = os.environ.get("JARVIS_SPEAKER_CONFIG", "")
    names = []
    if env:
        names.append(env)
    names.extend((
        "/etc/jarvis/speaker.toml",
        str(_ROOT / "speaker.toml"),
        str(_ROOT / "speaker" / "speaker.toml"),
        "speaker.toml",
    ))
    for name in names:
        path = Path(name)
        if path.is_file():
            return path
    return None


def _wake_dirs(model_dir: str | None) -> list[Path]:
    """Те же каталоги, что слух просматривает сам, без импорта его расчётов."""
    dirs = []
    if model_dir:
        dirs.append(Path(model_dir))
    env = os.environ.get("HEARING_WAKE_DIR")
    if env:
        dirs.append(Path(env))
    dirs.append(Path(__file__).resolve().parent / "models")
    dirs.append(Path("/etc/jarvis/wake"))
    dirs.append(Path("models"))
    return dirs


def _phrase_exists(ref: str, dirs: list[Path]) -> bool:
    path = Path(os.path.expanduser(ref))
    if path.suffix == ".onnx" and path.is_file():
        return True
    stem = path.stem if path.suffix == ".onnx" else ref
    for folder in dirs:
        if (folder / f"{stem}.onnx").is_file():
            return True
        if any(folder.glob(f"{stem}_v*.onnx")):
            return True
    return False


def _bundled_models() -> str | None:
    path = _ROOT / "speaker" / "models"
    if (path / "melspectrogram.onnx").is_file() and (path / "embedding_model.onnx").is_file():
        return str(path)
    return None


def load(explicit: str | None = None) -> Column:
    """Пустой Column, если файла колонки нет: слух остаётся на своих значениях."""
    path = _search(explicit)
    out = Column()
    if path is None:
        out.model_dir = _bundled_models()
        return out
    with path.open("rb") as f:
        cfg = tomllib.load(f)
    audio = cfg.get("audio") or {}
    wake = cfg.get("wake") or {}
    leds = cfg.get("leds") or {}
    aec = cfg.get("aec") or {}
    out.path = str(path)
    mic = str(audio.get("mic") or "auto")
    if mic == "auto":
        out.device = _arecord_mic()
    else:
        dev, card = hw_device(mic)
        out.device = dev or None
        out.card = card
    if out.device and out.card is None:
        _, out.card = hw_device(out.device)
    folder = str(wake.get("model_dir") or "").strip()
    out.model_dir = folder or _bundled_models()
    words = wake.get("models")
    if isinstance(words, str):
        words = [words]
    if words:
        names = [str(w) for w in words if str(w).strip()]
        # Нет файла — не подменяем слово: слух остаётся на своей модели.
        dirs = _wake_dirs(out.model_dir)
        found = [name for name in names if _phrase_exists(name, dirs)]
        out.words = found or None
    thr = wake.get("threshold")
    floor = wake.get("min_threshold")
    if isinstance(thr, (int, float)):
        out.threshold = float(thr)
        if isinstance(floor, (int, float)):
            out.threshold = max(out.threshold, float(floor))
    patience = wake.get("patience")
    least = wake.get("min_patience")
    if isinstance(patience, int) and not isinstance(patience, bool):
        out.patience = patience
        if isinstance(least, int) and not isinstance(least, bool):
            out.patience = max(out.patience, least)
    scout = wake.get("scout")
    if isinstance(scout, (int, float)) and not isinstance(scout, bool):
        out.scout = float(scout)
    if "enabled" in leds:
        out.leds = bool(leds.get("enabled"))
    if "enabled" in aec:
        out.aec = bool(aec.get("enabled"))
    return out
