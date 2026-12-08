"""Отладочное кольцо APA102. Заглушка: один флаг её выключает.

Индекс 0 — верх кольца, дальше по часовой, если смотреть на плату сверху.
Формула азимута уже на 90° по часовой от старой разметки платы.
Поверх неё кадр сдвинут ещё на 3 светодиода по часовой: вместе это 180°.
"""
from __future__ import annotations

import fcntl
import logging
import math
import os
import shutil
import subprocess
import time

log = logging.getLogger("hearing.leds")

COUNT = 12
GREEN = (0, 255, 0)
RED = (255, 0, 0)
WHITE = (255, 255, 255)
LISTEN_BRIGHT = 1
WAKE_BRIGHT = 18
TRACK_BRIGHT = 24


# Дополнительный сдвиг кадра. Плюс — по часовой, минус — против.
# 3: к формуле добавлены ещё 90° по часовой, сектор развёрнут на 180°.
RING_CW = 3


def _clockwise(pixels, steps: int = RING_CW):
    n = len(pixels)
    k = int(steps) % n if n else 0
    if k == 0:
        return list(pixels)
    return list(pixels[-k:]) + list(pixels[:-k])


def board_azimuth(azimuth: float) -> float:
    """Зеркало старой разметки без лишних 90° против часовой.

    Убрать эти 90° — то же самое, что сдвинуть кадр на 3 светодиода по часовой.
    """
    return math.pi - float(azimuth)


def sector(n: int, azimuth: float, color: tuple[int, int, int]) -> list[tuple[int, int, int]]:
    """Сектор как у рабочего кольца: три светодиода, или два, если угол между ними."""
    n = int(n)
    blank = (0, 0, 0)
    if n <= 0 or azimuth is None:
        return [blank] * max(0, n)
    step = 2.0 * math.pi / n
    az = float(azimuth)
    frac = ((math.pi / 2.0 - az) / step) % n
    center = int(math.floor(frac + 0.5)) % n
    delta = (frac - center + n / 2.0) % n - n / 2.0

    def mix(level: float) -> tuple[int, int, int]:
        """Умножает цвет на долю яркости и оставляет каждый канал в пределах 0…255."""
        return tuple(max(0, min(255, int(round(c * level)))) for c in color)

    px = [blank] * n
    if abs(delta) >= 0.35:
        other = (center + (1 if delta > 0 else -1)) % n
        near = max(1e-6, 1.0 - abs(delta))
        far = abs(delta)
        m = max(near, far)
        px[center] = mix(near / m)
        px[other] = mix(far / m)
        return px
    px[center] = color
    px[(center - 1) % n] = mix(0.4)
    px[(center + 1) % n] = mix(0.4)
    return px


def listen_pixels(n: int = COUNT) -> list[tuple[int, int, int]]:
    """Белый кадр на всё кольцо."""
    return [WHITE] * int(n)


def _lerp(weak: tuple[int, int, int], strong: tuple[int, int, int], t: float):
    t = max(0.0, min(1.0, float(t)))
    return tuple(int(round(a + (b - a) * t)) for a, b in zip(weak, strong))


def wake_pixels(angles, energies, n: int = COUNT) -> list[tuple[int, int, int]]:
    """Сильный луч зелёный, слабый красный. Где сектора наезжают, остаётся более сильный."""
    angles = list(angles)
    energy = [float(e) for e in energies]
    px = [(0, 0, 0)] * int(n)
    if not energy:
        return px
    lo, hi = min(energy), max(energy)
    span = hi - lo
    order = sorted(range(len(energy)), key=lambda i: energy[i])
    for i in order:
        t = 1.0 if span < 1e-12 else (energy[i] - lo) / span
        color = _lerp(RED, GREEN, t)
        az = board_azimuth(angles[i])
        for k, pix in enumerate(sector(n, az, color)):
            if pix != (0, 0, 0):
                px[k] = pix
    return _clockwise(px)


def track_pixels(azimuth: float, n: int = COUNT) -> list[tuple[int, int, int]]:
    """Зелёный сектор прилипшего луча."""
    if azimuth is None:
        return [(0, 0, 0)] * int(n)
    return _clockwise(sector(n, board_azimuth(azimuth), GREEN))


def _power_on():
    """Питание кольца — высокий уровень на GPIO5.

    pinctrl пишет уровень в регистр, и он остаётся после выхода.
    sysfs на этом ядре уже нет: после перезагрузки пин — вход и кольцо погашено.
    """
    pin = "5"
    for tool, args in (("pinctrl", ["set", pin, "op", "dh"]),
                       ("raspi-gpio", ["set", pin, "op", "dh"])):
        exe = shutil.which(tool)
        if exe is None and os.path.isfile("/usr/bin/" + tool):
            exe = "/usr/bin/" + tool
        if not exe:
            continue
        try:
            r = subprocess.run([exe, *args], capture_output=True, text=True, timeout=3)
        except (OSError, subprocess.TimeoutExpired) as e:
            log.info("%s: %s", tool, e)
            continue
        if r.returncode == 0:
            log.info("Питание кольца: GPIO%s высокий", pin)
            time.sleep(0.1)
            return
        log.info("%s: %s", tool, (r.stderr or r.stdout).strip())
    path = "/sys/class/gpio/gpio" + pin
    try:
        if not os.path.isdir(path):
            with open("/sys/class/gpio/export", "w", encoding="ascii") as f:
                f.write(pin)
        with open(path + "/direction", "w", encoding="ascii") as f:
            f.write("out")
        with open(path + "/value", "w", encoding="ascii") as f:
            f.write("1")
        log.info("Питание кольца: GPIO%s через sysfs", pin)
        time.sleep(0.1)
    except OSError as e:
        log.info("Питание кольца не включилось: %s", e)


class DebugRing:
    """Рисует три отладочных режима. enabled=False — SPI не открывается и кадры не пишутся."""

    def __init__(self, enabled: bool = True, count: int = COUNT, device: str = "/dev/spidev0.0"):
        self.enabled = bool(enabled)
        self.count = int(count)
        self._fd = None
        self._spi = None
        self._lock_fd = None
        self.mode = ""
        self._wake_px = None
        if not self.enabled:
            return
        try:
            self._lock_fd = os.open("/tmp/jarvis-led.lock", os.O_CREAT | os.O_RDWR, 0o644)
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None
            log.info("Кольцо занято другой программой, сектор не трогаю")
            self.enabled = False
            return
        _power_on()
        try:
            import spidev
            spi = spidev.SpiDev()
            spi.open(0, 0)
            spi.max_speed_hz = 4000000
            self._spi = spi
            log.info("Кольцо: spidev0.0")
            return
        except Exception as e:
            log.info("spidev недоступен (%s), пробую %s", e, device)
        try:
            self._fd = os.open(device, os.O_WRONLY)
            log.info("Кольцо: %s", device)
        except OSError as e:
            log.info("Светодиоды недоступны (%s) — индикация только в журнале", e)

    def close(self):
        """Гасит кольцо, закрывает шину и снимает захват."""
        if not self.enabled:
            return
        self._write([(0, 0, 0)] * self.count, 1)
        if self._spi is not None:
            try:
                self._spi.close()
            except OSError:
                pass
            self._spi = None
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                os.close(self._lock_fd)
            except OSError:
                pass
            self._lock_fd = None

    def show_listen(self):
        """Зажигает белое кольцо слушания и повторно тот же кадр не шлёт."""
        if self.mode == "listen":
            return
        self.mode = "listen"
        self._wake_px = None
        self._write(listen_pixels(self.count), LISTEN_BRIGHT)

    def show_wake(self, angles, energies):
        """Красит лучи слова: сильный зелёным, слабый красным."""
        self.mode = "wake"
        self._wake_px = wake_pixels(angles, energies, self.count)
        self._write(self._wake_px, WAKE_BRIGHT)

    def show_track(self, azimuth: float):
        """Зажигает зелёный сектор направления, за которым следим."""
        self.mode = "track"
        self._write(track_pixels(azimuth, self.count), TRACK_BRIGHT)

    def _write(self, pixels, bright: int):
        if not self.enabled:
            return
        bright = max(0, min(31, int(bright)))
        data = [0x00] * 4
        for r, g, b in pixels:
            data += [0xE0 | bright, int(b), int(g), int(r)]
        data += [0xFF] * 8
        raw = bytes(data)
        if self._spi is not None:
            try:
                self._spi.xfer2(list(raw))
            except OSError as e:
                log.warning("SPI: %s", e)
            return
        if self._fd is None:
            return
        try:
            os.write(self._fd, raw)
        except OSError as e:
            log.warning("SPI: %s", e)
