"""Кольцо: зелёный на предполагаемой стороне, красный на противоположной.

Азимут в градусах, 0 — вправо по геометрии микрофонов, против часовой к верху.
Разметка светодиодов та же, что у отладочного кольца: верх — индекс 0,
дальше по часовой, кадр сдвинут на 3 светодиода.
"""
from __future__ import annotations

import math
import os
import shutil
import subprocess
import sys

COUNT = 12
BRIGHT = 12
SHIFT = 3


def gradient(azimuth_deg: float) -> list[tuple[int, int, int]]:
    az = math.radians(float(azimuth_deg))
    board = math.pi - az
    step = 2.0 * math.pi / COUNT
    frac = ((math.pi / 2.0 - board) / step) % COUNT
    pixels = []
    for index in range(COUNT):
        delta = (index - frac + COUNT / 2.0) % COUNT - COUNT / 2.0
        weight = 0.5 + 0.5 * math.cos(delta / COUNT * 2.0 * math.pi)
        red = int(round(255 * (1.0 - weight)))
        green = int(round(255 * weight))
        pixels.append((red, green, 0))
    return pixels[-SHIFT:] + pixels[:-SHIFT]


def point(azimuth_deg: float) -> list[tuple[int, int, int]]:
    """Один яркий светодиод в сторону азимута и два соседних тусклее."""
    pixels = gradient(azimuth_deg)
    best = max(range(COUNT), key=lambda index: pixels[index][1])
    out = [(0, 0, 0)] * COUNT
    out[best] = (0, 255, 0)
    out[(best - 1) % COUNT] = (0, 70, 0)
    out[(best + 1) % COUNT] = (0, 70, 0)
    return out


def power_on() -> None:
    pin = "5"
    for tool, args in (("pinctrl", ["set", pin, "op", "dh"]),
                       ("raspi-gpio", ["set", pin, "op", "dh"])):
        exe = shutil.which(tool)
        if not exe:
            continue
        subprocess.run([exe, *args], capture_output=True, timeout=3)
        return


def write(pixels: list[tuple[int, int, int]]) -> None:
    import fcntl
    import spidev

    power_on()
    lock = os.open("/tmp/wake-led.lock", os.O_CREAT | os.O_RDWR, 0o666)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        spi = spidev.SpiDev()
        spi.open(0, 0)
        spi.max_speed_hz = 4_000_000
        data = [0x00] * 4
        for red, green, blue in pixels:
            data += [0xE0 | BRIGHT, blue, green, red]
        data += [0xFF] * 8
        spi.xfer2(data)
        spi.close()
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        os.close(lock)


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: led_azimuth.py <degrees|off>")
        return 2
    if sys.argv[1] == "off":
        write([(0, 0, 0)] * COUNT)
        print("LED_OFF")
        return 0
    degrees = float(sys.argv[1])
    write(point(degrees))
    print(f"LED {degrees:.0f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
