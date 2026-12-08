"""Модели кодового слова, установленные с сервера (стенд обучения в панели).

Сервер присылает файлы по уже открытому соединению:
    wake_file  {"name", "part", "parts", "sha256", "data": base64}   — по кускам до 512 КБ
    wake_apply {"deploy", "config": {...}}                            — применить набор
    wake_reset {}                                                     — вернуть конфиг колонки

Файлы складываются в <состояние>/wake/incoming/, при wake_apply проверяются и
одним переименованием становятся <состояние>/wake/active/ с active.json. Пока
active.json есть, он перекрывает [wake] из speaker.toml: models, threshold,
thresholds, volume_db, а также интонации (styles, style_models, style_volume_db,
style_ack). Остальное (patience, cooldown, adaptive…) — из конфига колонки.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path

log = logging.getLogger("wake.deploy")

NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,80}\.(onnx|json)$")
MAX_FILE = 16 * 1024 * 1024
OVERRIDE = ("models", "threshold", "thresholds", "volume_db")


class DeployError(Exception):
    """Ошибка имени, куска, суммы или состава при установке набора моделей."""

    pass


def wake_dir(state_dir) -> Path:
    """Каталог wake внутри каталога состояния."""
    return Path(state_dir) / "wake"


def active_dir(state_dir) -> Path:
    """Каталог активного набора моделей."""
    return wake_dir(state_dir) / "active"


def read_active(state_dir) -> dict | None:
    """Прочитать active.json словарём либо вернуть None, если файла нет или он не словарь."""
    if state_dir is None:
        return None
    p = active_dir(state_dir) / "active.json"
    try:
        d = json.loads(p.read_text("utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def effective_wake_cfg(cfg_wake: dict, state_dir) -> dict:
    """[wake] колонки с поправками от сервера (если набор установлен)."""
    w = copy.deepcopy(cfg_wake)
    act = read_active(state_dir)
    if not act:
        return w
    c = act.get("config") or {}
    for k in OVERRIDE:
        if k in c:
            w[k] = c[k]
    w["engine"] = "openwakeword"
    w["model_dir"] = str(active_dir(state_dir))
    w["styles"] = dict(c.get("styles") or {})                 # модель -> интонация (separate)
    w["style_models"] = dict(c.get("style_models") or {})     # модель -> файл .style.json (single)
    w["style_volume_db"] = dict(c.get("style_volume_db") or {})
    w["style_ack"] = dict(c.get("style_ack") or {})
    w["deployed"] = {"deploy": act.get("deploy", ""), "label": c.get("label", ""),
                     "mode": c.get("mode", ""), "at": act.get("at", 0)}
    return w


class Receiver:
    """Приём файлов и применение набора. Вызывается из потока связи."""

    def __init__(self, state_dir):
        self.state_dir = Path(state_dir)
        self.incoming = wake_dir(state_dir) / "incoming"
        self._parts: dict[str, dict] = {}

    def on_file(self, m: dict):
        """Принять кусок файла и записать его в incoming, когда собраны все куски и сошлась сумма."""
        name = str(m.get("name", ""))
        if not NAME_RE.match(name):
            raise DeployError(f"недопустимое имя файла {name!r}")
        part, parts = int(m.get("part", 0)), int(m.get("parts", 1))
        if not 0 <= part < parts <= 64:
            raise DeployError(f"{name}: неверный номер куска {part}/{parts}")
        rec = self._parts.setdefault(name, {"parts": parts, "chunks": {}, "sha256": m.get("sha256", "")})
        if rec["parts"] != parts:
            raise DeployError(f"{name}: другое число кусков")
        data = base64.b64decode(m.get("data", ""), validate=True)
        rec["chunks"][part] = data
        if sum(len(c) for c in rec["chunks"].values()) > MAX_FILE:
            raise DeployError(f"{name}: файл больше {MAX_FILE // 1024 // 1024} МБ")
        if len(rec["chunks"]) == parts:
            blob = b"".join(rec["chunks"][i] for i in range(parts))
            sha = hashlib.sha256(blob).hexdigest()
            if rec["sha256"] and sha != rec["sha256"]:
                del self._parts[name]
                raise DeployError(f"{name}: контрольная сумма не совпала")
            self.incoming.mkdir(parents=True, exist_ok=True)
            tmp = self.incoming / (name + ".part")
            tmp.write_bytes(blob)
            os.replace(tmp, self.incoming / name)
            del self._parts[name]
            log.info("Получен файл модели %s (%d КБ)", name, len(blob) // 1024)

    def apply(self, m: dict) -> dict:
        """Проверить полученные файлы и сделать их активным набором. -> active.json."""
        cfg = m.get("config") or {}
        models = cfg.get("models") or []
        if not models or not all(isinstance(x, str) for x in models):
            raise DeployError("в наборе нет моделей")
        need = [f"{x}.onnx" for x in models] + list((cfg.get("style_models") or {}).values())
        for f in need:
            if not NAME_RE.match(f):
                raise DeployError(f"недопустимое имя {f!r}")
            if not (self.incoming / f).is_file():
                raise DeployError(f"нет файла {f} (передача прервалась?)")
        wd = wake_dir(self.state_dir)
        new = wd / "active.new"
        shutil.rmtree(new, ignore_errors=True)
        new.mkdir(parents=True)
        for f in need:
            shutil.copy2(self.incoming / f, new / f)
        act = {"deploy": str(m.get("deploy", "")), "at": int(time.time()), "config": cfg,
               "files": sorted(need)}
        (new / "active.json").write_text(json.dumps(act, ensure_ascii=False, indent=1), "utf-8")
        old = wd / "active.old"
        shutil.rmtree(old, ignore_errors=True)
        cur = active_dir(self.state_dir)
        if cur.exists():
            os.replace(cur, old)
        os.replace(new, cur)
        shutil.rmtree(self.incoming, ignore_errors=True)
        return act

    def rollback(self):
        """Новый набор не загрузился: вернуть прежний (если был)."""
        wd = wake_dir(self.state_dir)
        old, cur = wd / "active.old", active_dir(self.state_dir)
        shutil.rmtree(cur, ignore_errors=True)
        if old.exists():
            os.replace(old, cur)

    def reset(self):
        """Удалить набор сервера: колонка снова слушает модели из speaker.toml."""
        wd = wake_dir(self.state_dir)
        for d in (active_dir(self.state_dir), wd / "active.old", self.incoming):
            shutil.rmtree(d, ignore_errors=True)
