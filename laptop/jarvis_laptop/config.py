"""Настройки и состояние JARVIS Laptop (TOML + JSON в каталоге профиля)."""
from __future__ import annotations

import copy
import json
import os
import threading
import tomllib
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

APP_DIR = "jarvis-laptop"

DEFAULTS = {
    "name": "laptop",
    "server_urls": ["ws://192.168.1.106:8765/ws"],
    "cloud_url": "",
    "discover": True,
    "volume": 0.5,
    "wake": {
        "models": ["jarvis"],
        "threshold": 0.5,
        "patience": 5,
        "model_dir": "",
    },
    "audio": {
        "input_device": "",
        "output_device": "",
        "input_gain_db": 0.0,
    },
    "overlay": {
        "enabled": True,
        "show_idle": True,
        "opacity": 0.96,
        "margin": 20,
        "linger_s": 4.0,
    },
    "link": {
        "reconnect_max_s": 15.0,
        "open_timeout_s": 5.0,
    },
}

EXAMPLE = """# JARVIS Laptop — настройки ноутбука.
name = "laptop"

# Локальный сервер в домашней сети. При недоступности клиент переберёт адреса ниже.
server_urls = ["ws://192.168.1.106:8765/ws"]

# Облачный адрес через роутер (KeenDNS / проброс портов), например:
# cloud_url = "wss://имя.keenetic.pro:8765/ws"
# Путь указывайте тот, по которому снаружи открывается панель JARVIS; если
# сервер опубликован в KeenDNS как веб-сервис, это может быть /ws или /jarvis/ws.
cloud_url = ""

# Искать сервер UDP-широковещанием, если адреса из списка не ответили.
discover = true

# Начальная громкость ответов (0..1). Дальше её можно менять голосом/в панели.
volume = 0.5

[wake]
# Та же обученная модель «Джарвис», что слушают колонки (hearing/models/jarvis.onnx).
# При подключении сервер сам пришлёт свежий набор со стенда обучения, если он новее.
models = ["jarvis"]
threshold = 0.5
patience = 5              # пять кадров по 80 мс подряд, как у колонки 1.5.1
model_dir = ""            # пусто — hearing/models (модель колонок) или набор со стенда

[audio]
input_device = ""         # пусто — устройство по умолчанию Windows
output_device = ""
input_gain_db = 0.0       # усиление микрофона в дБ

[overlay]
enabled = true
show_idle = true          # маленькое кольцо в покое
opacity = 0.96
margin = 20
linger_s = 4.0            # сколько держать ответ на экране после речи

[link]
reconnect_max_s = 15.0
open_timeout_s = 5.0
"""


def state_dir() -> Path:
    """Каталог профиля: %LOCALAPPDATA%\\jarvis-laptop (или JARVIS_LAPTOP_HOME)."""
    env = os.environ.get("JARVIS_LAPTOP_HOME")
    if env:
        p = Path(env).expanduser()
    elif os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        p = Path(os.environ["LOCALAPPDATA"]) / APP_DIR
    else:
        p = Path.home() / ("." + APP_DIR)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        elif v is not None:
            out[k] = v
    return out


def normalize_ws_url(url: str) -> str:
    """ws/http -> ws, wss/https -> wss; пустой путь заменяется на /ws."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "ws://" + raw
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme in ("http", "ws"):
        scheme = "ws"
    elif scheme in ("https", "wss"):
        scheme = "wss"
    else:
        scheme = "ws"
    path = parts.path or ""
    if path in ("", "/"):
        path = "/ws"
    return urlunsplit((scheme, parts.netloc, path, parts.query, ""))


def load_config(path: Path | None = None, overrides: dict | None = None) -> dict:
    """Прочитать config.toml (создать образец при первом запуске) и наложить правки."""
    root = state_dir()
    cfg_path = Path(path) if path else root / "config.toml"
    if not cfg_path.exists():
        cfg_path.write_text(EXAMPLE, encoding="utf-8")
    data = {}
    try:
        with open(cfg_path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as e:
        # битый конфиг не должен ронять фоновый клиент — работаем на значениях по умолчанию
        import logging
        logging.getLogger("laptop.config").warning("config.toml не прочитан (%s): %s", cfg_path, e)
    cfg = _merge(DEFAULTS, data)
    cfg = _merge(cfg, overrides or {})
    urls = []
    for u in (cfg.get("server_urls") or []):
        nu = normalize_ws_url(u)
        if nu and nu not in urls:
            urls.append(nu)
    cloud = normalize_ws_url(cfg.get("cloud_url") or "")
    if cloud and cloud not in urls:
        urls.append(cloud)
    cfg["urls"] = urls
    cfg["path"] = str(cfg_path)
    cfg["state_dir"] = str(root)
    return cfg


class State:
    """Постоянные данные клиента: speaker_id, токен сопряжения, последний адрес."""

    def __init__(self, root: Path | None = None):
        self.dir = Path(root) if root else state_dir()
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "state.json"
        self._lock = threading.RLock()
        self._d = {}
        try:
            self._d = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(self._d, dict):
                self._d = {}
        except (OSError, ValueError):
            self._d = {}
        if not self._d.get("speaker_id"):
            self._d["speaker_id"] = str(uuid.uuid4())
            self._save()

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(self._d, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass

    @property
    def speaker_id(self) -> str:
        return self._d["speaker_id"]

    def get(self, key, default=None):
        with self._lock:
            return self._d.get(key, default)

    def set(self, key, value):
        with self._lock:
            if self._d.get(key) == value:
                return
            self._d[key] = value
            self._save()

    @property
    def token(self) -> str:
        return self.get("token") or ""

    def set_token(self, token: str):
        self.set("token", token or "")

    def clear_token(self):
        self.set("token", "")

    @property
    def last_url(self) -> str:
        return self.get("last_url") or ""

    def set_last_url(self, url: str):
        self.set("last_url", url)
