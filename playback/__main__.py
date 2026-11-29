"""python -m playback [--null] [--ref-file путь]"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time

from runtime.client import Client
from runtime.frames import FrameClient
from runtime.layout import REF_FIFO, down_port

from .player import Player

log = logging.getLogger("playback")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Воспроизведение звука сервера")
    p.add_argument("--null", action="store_true", help="не открывать aplay")
    p.add_argument("--ref", default=REF_FIFO, help="FIFO опоры для слуха, 48 кГц моно")
    p.add_argument("--ref-file", default="", help="писать опору в файл вместо FIFO")
    p.add_argument("--device", default=os.environ.get("JARVIS_PLAYBACK", "plughw:Headphones"))
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    client = Client("playback", "0.1.0", ["playback/1"])
    player = Player(client.send, args.null, args.ref, args.ref_file, args.device)
    frames = None
    try:
        client.start()
        frames = FrameClient(
            down_port(), player.frame, player.on_disconnect,
            on_connect=lambda: client.send("core", "down"))
        client.ready()
        log.info("Воспроизведение готово, поток %s", down_port())
        while True:
            leaving = False
            for msg in client.poll():
                if msg.get("type") == "shutdown":
                    leaving = True
                    break
                player.bus(msg)
            if leaving:
                break
            time.sleep(0.02)
    except KeyboardInterrupt:
        log.info("Воспроизведение остановлено")
    finally:
        if frames is not None:
            frames.close()
        player.close()
        client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
