"""Конфиг колонки (TOML), идентификатор, токен и «последний сервер»."""
import copy
import json
import logging
import os
import socket
import tomllib
from pathlib import Path

log = logging.getLogger("config")

DEFAULTS = {
    "speaker": {"name": "", "room": ""},
    "server": {"host": "", "port": 8765},
    "audio": {"mic": "auto", "speaker": "auto", "source": "mic", "mic_rate": 16000,
              "chunk_ms": 40, "preroll_ms": 600, "prebuffer_ms": 150, "gain_db": 0.0,
              "volume": 0.5,
              # 0.12.0: системная громкость — регулятор карты вывода ("auto" | "software" | имя,
              # напр. "Speaker"); потолок регулятора, дБ (панель сервера его переопределяет)
              "volume_control": "auto", "hw_max_db": 0.0,
              "out_buffer_ms": 200,     # буфер aplay: столько звука не затухает по «стопу»
              "stop_fade_ms": 500,      # плавное затухание по «стопу» радио и музыки (0 — оборвать)
              "media_max_rate": 0,      # предел частоты музыки, Гц (0 — что умеет выход)
              "media_bits": 32,         # 32 — 24-битные файлы без потерь, если выход умеет; 16 — всегда 16
              # каналы микрофона: "auto" (AC108 — 4), число; сведение: "mean" или "1".."4"
              "mic_channels": "auto", "mic_mix": "mean",
              # Захват AC108 — 48000, 4 канала. aec_at: "auto" (48 кГц, при нехватке
              # времени один общий дециматор до эха), "48000" или "16000".
              # mic_rate протокола не меняется: наружу по-прежнему 16000.
              # mic_xy — метры, ADC1..4, центр массива. Пусто: квадрат ReSpeaker
              # 4-Mic Array, 58,298 мм между центрами соседних микрофонов
              # (DXF Seeed, форум 27.01.2020). Линейная решётка — свои mic_xy.
              "aec_at": "auto",
              "mic_xy": [[0.029149, 0.029149], [-0.029149, 0.029149],
                         [-0.029149, -0.029149], [0.029149, -0.029149]],
              "mic_cal": [1.0, 1.0, 1.0, 1.0],
              "auto_gain": True},   # с 0.13.15 не выключает защиту PGA: пик −6 dBFS, общая на ADC1..4
    "leds": {"enabled": True, "count": 12, "brightness": 12, "idle": "off",
             "zero_deg": 0},
    "board": {"profile": "auto"},
    "sounds": {"enabled": True, "wake_ack": True},
    "wake": {"engine": "openwakeword", "models": ["hey_jarvis"], "threshold": 0.5,
             "thresholds": {}, "patience": 1, "cooldown_s": 1.5, "threads": 1,
             "log_scores_above": 0.3, "model_dir": "", "manual_trigger": True,
             "volume_db": {},
             "during_media": True,      # слушать кодовое слово, пока играет радио или своя музыка
             # 0.11.0: строгость поверх модели (сервер 0.17.0+ присылает свои значения)
             "min_threshold": 0.0, "min_patience": 2,
             "preroll_ms": 2000,        # звук до срабатывания в начале реплики (слово целиком)
             "duck_db": -18.0,          # музыка тише, пока сервер проверяет слово
             "gate": {},                # проверка «это голос» (wake/gate.py)
             "penalty": {},             # строже после ложных (wake/penalty.py)
             "adaptive": {"enabled": False, "quiet_db": -60.0, "loud_db": -35.0,
                          "quiet_delta": 0.0, "loud_delta": 0.2}},
    # перебить ответ громким голосом (barge.py); включает сервер 0.17.0+
    "barge": {},
    # эхоподавление (echo.py, 0.13.0); панель сервера 0.24.0+ переопределяет (aec/settings.json)
    "aec": {"enabled": True, "tail_ms": 250, "res": 1.0, "res_floor_db": -18.0,
            "reference": "output", "min_delay_ms": -100, "max_delay_ms": 900},
    "debug": {"monitor_port": 8770, "monitor_minutes": 30,
              "clips": "detections", "clips_keep": 100},
    # продолжение разговора: сервер помечает ответ (tts_end.follow_up), и колонка
    # после него сама слушает без кодового слова
    "dialog": {"follow_up": True, "follow_up_delay_s": 0.35, "follow_up_preroll_ms": 200},
    # метеостанция (meteo.py): датчики I2C, раз в interval_s — замер серверу
    "meteo": {"enabled": True, "bus": 1, "interval_s": 30, "read_s": 5, "queue_days": 30,
              "pressure_to_scd40": True, "calib": {},
              # 0.11.2: заглушка без датчиков — true (все величины) или список, напр. ["co2", "p"]
              "stub": False, "stub_base": {}},
    # телевизор (tv.py): Kodi на этой Pi. "auto" — следить за HDMI и Kodi; без них ничего не делает
    "tv": {"enabled": "auto", "kodi_port": 9090, "kodi_home": "", "duck": 0.25, "restore_s": 0.5, "caption_lag_s": 0.12, "font": "auto",
           "screensaver": True, "screensaver_min": 3, "language": "ru", "country": "",
           "audio_device": "auto", "enable_addons": ["inputstream.adaptive", "repository.jellyfin.kodi"],
           "install_addons": ["plugin.video.youtube", "plugin.video.jellyfin"]},
    "timeouts": {"think_s": 40, "turn_s": 30, "listen_max_s": 30, "reconnect_max_s": 10},
}

SEARCH_PATHS = ("/etc/jarvis/speaker.toml", "speaker.toml")


def _merge(base: dict, over: dict) -> dict:
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def load_config(path: str | None = None) -> tuple[dict, str | None]:
    """Возвращает (конфиг, путь_к_файлу_или_None)."""
    cands = [path] if path else []
    env = os.environ.get("JARVIS_SPEAKER_CONFIG")
    if env:
        cands.append(env)
    cands += SEARCH_PATHS
    cfg = copy.deepcopy(DEFAULTS)
    for p in cands:
        if p and os.path.isfile(p):
            with open(p, "rb") as f:
                _merge(cfg, tomllib.load(f))
            used = p
            break
    else:
        used = None
        if path:
            raise FileNotFoundError(path)
    if not cfg["speaker"]["name"]:
        cfg["speaker"]["name"] = socket.gethostname()
    return cfg, used


def state_dir() -> Path:
    """Каталог для identity, токена и звуков (первый доступный на запись)."""
    for d in (os.environ.get("JARVIS_STATE_DIR"), "/var/lib/jarvis",
              str(Path.home() / ".local" / "state" / "jarvis")):
        if not d:
            continue
        try:
            Path(d).mkdir(parents=True, exist_ok=True)
            if os.access(d, os.W_OK):
                return Path(d)
        except OSError:
            continue
    raise RuntimeError("нет каталога для состояния (нужен /var/lib/jarvis)")


class Store:
    """Хранилище в state_dir: speaker_id, токен, последний найденный сервер."""

    def __init__(self, directory: Path):
        self.dir = directory

    # --- speaker_id: создаётся один раз и больше не меняется ---
    def speaker_id(self) -> str:
        """Читает speaker_id из identity.json или создаёт новый и записывает его."""
        p = self.dir / "identity.json"
        try:
            return json.loads(p.read_text())["speaker_id"]
        except (OSError, ValueError, KeyError):
            import uuid
            sid = str(uuid.uuid4())
            p.write_text(json.dumps({"speaker_id": sid}))
            log.info("Создан speaker_id %s", sid)
            return sid

    # --- токен сопряжения: права 600 ---
    def get_token(self) -> str:
        """Читает токен сопряжения из файла или возвращает пустую строку."""
        try:
            return (self.dir / "token").read_text().strip()
        except OSError:
            return ""

    def set_token(self, token: str) -> None:
        """Записывает токен сопряжения в файл с правами 600."""
        p = self.dir / "token"
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(token)

    def clear_token(self) -> None:
        """Удаляет файл токена сопряжения."""
        try:
            (self.dir / "token").unlink()
        except OSError:
            pass

    # --- последний удачный сервер ---
    def get_last(self) -> tuple[str, int] | None:
        """Читает последний удачный адрес сервера или возвращает None."""
        try:
            d = json.loads((self.dir / "last_server.json").read_text())
            return d["host"], int(d["port"])
        except (OSError, ValueError, KeyError):
            return None

    def set_last(self, host: str, port: int) -> None:
        """Записывает последний удачный адрес сервера в last_server.json."""
        try:
            (self.dir / "last_server.json").write_text(
                json.dumps({"host": host, "port": port}))
        except OSError:
            pass

    def clear_last(self) -> None:
        """Удаляет файл последнего удачного сервера."""
        try:
            (self.dir / "last_server.json").unlink()
        except OSError:
            pass
