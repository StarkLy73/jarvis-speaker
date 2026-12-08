"""Запуск:  python -m jarvis_speaker [--config файл] [--server адрес] [--simulate]
         python -m jarvis_speaker --wake-test | --wake-file a.wav b.wav"""
import argparse
import logging
import os
import signal

from . import config
from .audio.from_hearing import pin_cores
from .core.app import App


def main():
    """Разбирает аргументы командной строки и запускает колонку, проверку или демо."""
    ap = argparse.ArgumentParser(prog="jarvis_speaker")
    ap.add_argument("--config", help="путь к speaker.toml")
    ap.add_argument("--server", help="адрес сервера (иначе автопоиск)")
    ap.add_argument("--simulate", action="store_true",
                    help="без железа: звук, светодиоды и сеть-проверка имитируются")
    ap.add_argument("--no-leds", action="store_true")
    ap.add_argument("--doctor", action="store_true",
                    help="проверить установку (звук, SPI, сеть, сервер) и выйти")
    ap.add_argument("--demo", action="store_true",
                    help="показать все состояния светодиодов и тоны (остановите службу)")
    ap.add_argument("--wake-test", action="store_true",
                    help="живые оценки кодового слова с микрофона (остановите службу)")
    ap.add_argument("--wake-file", nargs="+", metavar="WAV",
                    help="прогнать WAV-записи через детектор кодового слова")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname).1s %(name)s: %(message)s",
        datefmt="%H:%M:%S")

    pin_cores(os.environ.get("JARVIS_CPU", ""))
    cfg, used = config.load_config(args.config)
    if args.server:
        host, _, port = args.server.partition(":")
        cfg["server"]["host"] = host
        if port:
            cfg["server"]["port"] = int(port)
    logging.getLogger("config").info("Конфиг: %s", used or "по умолчанию")

    if args.doctor:
        from .debug.doctor import run_doctor
        raise SystemExit(run_doctor(cfg, used))
    if args.wake_test or args.wake_file:
        from .wake.tool import main as wake_tool
        raise SystemExit(wake_tool(cfg, args.wake_file))
    if args.demo:
        from .debug.doctor import run_demo
        raise SystemExit(run_demo(cfg, simulate=args.simulate))

    app = App(cfg, simulate=args.simulate, no_leds=args.no_leds)
    signal.signal(signal.SIGTERM, lambda *_: app.request_stop())
    app.run()


if __name__ == "__main__":
    main()
