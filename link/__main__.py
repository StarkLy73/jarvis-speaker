"""python -m link [--server host:port] [--loopback]"""
from __future__ import annotations

import argparse
import logging
import os
import sys

from .service import Service, make_uplink


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Связь колонки с сервером")
    p.add_argument("--server", default=os.environ.get("JARVIS_SERVER", ""),
                   help="host:port сервера")
    p.add_argument("--loopback", action="store_true",
                   help="вернуть услышанное в воспроизведение, без сервера")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    service = Service(make_uplink(args.server, args.loopback))
    try:
        service.run()
    except KeyboardInterrupt:
        logging.info("Связь остановлена")
    return 0


if __name__ == "__main__":
    sys.exit(main())
