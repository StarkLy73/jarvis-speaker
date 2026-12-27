"""Запуск JARVIS Laptop: один экземпляр, фон, оверлей, CLI-команды."""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import logging
import logging.handlers
import os
import sys
import threading
import time
from pathlib import Path

from . import __version__
from .config import State, load_config, state_dir
from .core import LaptopCore
from .audio_in import MicCapture
from .audio_out import AudioPlayer
from .overlay import Bridge, Overlay
from .wake import WakeDetector

log = logging.getLogger("laptop.app")


def _setup_logging(state: Path, debug: bool):
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if debug else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S")
    try:
        fh = logging.handlers.RotatingFileHandler(state / "laptop.log", maxBytes=1_000_000,
                                                  backupCount=2, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except OSError:
        pass
    if debug or sys.stderr is not None and sys.stderr.isatty():
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)


def _single_instance() -> bool:
    """Именованный мьютекс Windows: второй экземпляр не запускается."""
    if os.name != "nt":
        return True
    try:
        k32 = ctypes.windll.kernel32
        k32.CreateMutexW.restype = ctypes.c_void_p
        handle = k32.CreateMutexW(None, False, "Local\\JarvisLaptopOverlay")
        if not handle:
            return True
        if k32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            return False
        # держим handle до конца процесса
        globals()["_JARVIS_MUTEX"] = handle
        return True
    except Exception:
        return True


def _demo_overlay(cfg: dict):
    """Показать все состояния оверлея без сервера и микрофона (для проверки)."""
    bridge = Bridge()
    ov = Overlay(bridge, cfg)

    def script():
        time.sleep(1.2)
        bridge.update(ring="wake", status="Слушаю…", active=True)
        time.sleep(0.9)
        bridge.update(ring="listen", status="Слушаю…", active=True)
        time.sleep(1.4)
        bridge.update(ring="think", status="Думаю…", heard="Джарвис, какая сегодня погода?")
        time.sleep(1.4)
        bridge.update(ring="speak", status="Отвечаю…",
                      reply="Сегодня в Москве плюс три градуса, облачно с прояснениями. Ветер северо-западный, три метра в секунду.")
        time.sleep(2.4)
        bridge.update(ring="speak", status="Отвечаю…",
                      reply="Сегодня в Москве плюс три градуса, облачно с прояснениями.", action="")
        time.sleep(2.2)
        bridge.update(ring="speak", status="Готово", heard="Тише", reply="", action="Тише · 20%")
        time.sleep(2.4)
        bridge.update(ring="ready", status="Готов", active=False, heard="", reply="", action="")
        time.sleep(1.0)
        bridge.request_quit()

    threading.Thread(target=script, daemon=True).start()
    ov.run()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="jarvis-laptop", description="JARVIS на ноутбуке: кольцо, текст, голос")
    ap.add_argument("--server", action="append", default=[], help="адрес сервера ws://.../ws (можно несколько)")
    ap.add_argument("--cloud", default="", help="облачный адрес wss://.../ws через роутер")
    ap.add_argument("--name", default="", help="имя ноутбука в панели сервера")
    ap.add_argument("--volume", type=float, default=None, help="начальная громкость 0..1")
    ap.add_argument("--no-overlay", action="store_true", help="без окна (только голос)")
    ap.add_argument("--debug", action="store_true", help="подробный журнал")
    ap.add_argument("--stop", action="store_true", help="остановить фоновый клиент")
    ap.add_argument("--wake", action="store_true", help="разбудить без кодового слова")
    ap.add_argument("--demo-overlay", action="store_true", help="показать оверлей без сервера")
    ap.add_argument("--version", action="store_true", help="версия")
    args = ap.parse_args(argv)

    if args.version:
        print(f"jarvis-laptop {__version__}")
        return 0
    state = state_dir()
    if args.stop:
        (state / "STOP").write_text("stop", encoding="utf-8")
        print("JARVIS Laptop: отправлена команда остановки")
        return 0
    if args.wake:
        (state / "wake.request").write_text("wake", encoding="utf-8")
        print("JARVIS Laptop: разбужен")
        return 0

    overrides = {}
    if args.server:
        overrides["server_urls"] = list(args.server)
    if args.cloud:
        overrides["cloud_url"] = args.cloud
    if args.name:
        overrides["name"] = args.name
    if args.volume is not None:
        overrides["volume"] = args.volume
    if args.no_overlay:
        overrides["overlay"] = {"enabled": False}
    cfg = load_config(overrides=overrides)
    _setup_logging(state, args.debug)
    log.info("JARVIS Laptop %s, профиль %s", __version__, state)

    if args.demo_overlay:
        _demo_overlay(cfg)
        return 0

    if not _single_instance():
        log.warning("JARVIS Laptop уже запущен — второй экземпляр не нужен")
        return 0

    st = State(state)
    bridge = Bridge()
    try:
        detector = WakeDetector(cfg.get("wake"), cfg["wake"].get("model_dir") or "",
                            state_dir=cfg["state_dir"])
    except Exception as e:  # noqa: BLE001
        log.exception("Кодовое слово не загрузилось")
        bridge.update(ring="error", status="Нет модели кодового слова", error=str(e), active=True)
        if args.no_overlay:
            print("Ошибка модели кодового слова:", e)
            return 2
        Overlay(bridge, cfg).run()
        return 2
    audio = cfg.get("audio") or {}
    player = AudioPlayer(device=audio.get("output_device") or None,
                         volume=float(cfg.get("volume", 0.5)))
    core = LaptopCore(cfg, st, bridge, detector, player, mic=None)
    mic = MicCapture(core.on_mic_frame, device=audio.get("input_device") or None,
                     gain_db=float(audio.get("input_gain_db", 0.0) or 0.0))
    core.mic = mic

    def core_thread():
        try:
            asyncio.run(core.run())
        except Exception as e:  # noqa: BLE001
            log.exception("Ядро остановилось с ошибкой")
            bridge.update(ring="error", status="Ошибка", error=str(e), active=True)

    th = threading.Thread(target=core_thread, name="jarvis-laptop-core", daemon=True)
    th.start()
    if args.no_overlay:
        try:
            while th.is_alive():
                th.join(0.5)
        except KeyboardInterrupt:
            core.request_stop()
            th.join(4)
        return 0
    ov = Overlay(bridge, cfg)
    try:
        ov.run()
    except KeyboardInterrupt:
        bridge.request_quit()
    finally:
        core.request_stop()
        th.join(4)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
