"""Кольцо APA102: плавные переходы и анимации для 11 состояний колонки.

Основа: ваш jarvis_leds.py. Что изменилось:
  * параметры (число светодиодов, яркость, SPI, пин питания) передаются снаружи;
  * добавлены состояния boot, no_network, searching_server, pending_approval,
    ready, error, muted (имя состояния = имя метода "_<состояние>");
  * автопереход wake -> listen убран: состоянием управляет StatusResolver;
  * без железа (нет spidev или simulate=True) кольцо работает «вхолостую».
"""
import fcntl
import logging
import math
import os
import threading
import time

log = logging.getLogger("leds")

from .ledanim import (AMBER, BLUE, CYAN, DEFAULT_FADE, GREEN, RED, VIOLET, WHITE,  # noqa: F401
                      RingAnim, mix, scale, smoothstep)

BOOTANIM_DIR = os.environ.get("JARVIS_BOOTANIM_DIR", "/run/jarvis-bootanim")


def take_over_from_bootanim(run_dir=BOOTANIM_DIR, timeout=1.0):
    """Попросить службу jarvis-bootanim отдать кольцо и дождаться этого.

    bootanim.py держит каталог run_dir, пока рисует анимацию загрузки. Мы
    создаём в нём файл claim; bootanim перестаёт писать в SPI и удаляет файл.
    Если анимации нет (обычный перезапуск службы) — сразу выходим.
    """
    if not os.path.isdir(run_dir):
        return False
    claim = os.path.join(run_dir, "claim")
    try:
        with open(claim, "w"):
            pass
    except OSError:
        return False
    deadline = time.monotonic() + timeout
    while os.path.exists(claim) and time.monotonic() < deadline:
        time.sleep(0.01)
    done = not os.path.exists(claim)
    try:
        os.unlink(claim)
    except OSError:
        pass
    log.info("Анимация загрузки передала кольцо" if done else
             "Анимация загрузки не ответила за %.1f с, продолжаю" % timeout)
    return done


def listen_sector(n, azimuth, zero_deg=0.0, color=CYAN):
    """Сектор «откуда услышали»: 3 светодиода у центра направления, 2 — если угол между ними.

    Индекс 0 — верх кольца, как у heartbeat. Дальше по часовой, если смотреть
    на плату сверху. Азимут 0 — вправо (+x геометрии микрофонов), +y — вверх.
    zero_deg поворачивает всю шкалу, если сектор на плате смотрит не туда.
    """
    n = int(n)
    if n <= 0 or azimuth is None:
        return [(0, 0, 0)] * max(0, n)
    step = 2.0 * math.pi / n
    az = float(azimuth) + math.radians(float(zero_deg))
    frac = ((math.pi / 2.0 - az) / step) % n
    center = int(math.floor(frac + 0.5)) % n
    delta = (frac - center + n / 2.0) % n - n / 2.0
    px = [(0, 0, 0)] * n
    if abs(delta) >= 0.35:
        other = (center + (1 if delta > 0 else -1)) % n
        near = max(1e-6, 1.0 - abs(delta))
        far = abs(delta)
        px[center] = scale(color, near / max(near, far))
        px[other] = scale(color, far / max(near, far))
        return px
    px[center] = color
    px[(center - 1) % n] = scale(color, 0.4)
    px[(center + 1) % n] = scale(color, 0.4)
    return px


class NullRing:
    """Заглушка, когда светодиоды отключены в конфиге."""
    level = 0.0
    level_fn = None
    bearing = None
    bearing_fn = None
    led_zero_deg = 0.0

    def set_state(self, state, fade=None):
        pass

    def set_brightness(self, value):
        pass

    def flash(self, color=None, decay=0.17):
        pass

    def show_volume(self, value, previous=None):
        pass

    def close(self):
        pass


class Ring(RingAnim):
    def __init__(self, count=12, brightness=12, idle="off",
                 spi=(0, 1), power=None, simulate=False):
        super().__init__(count, idle)
        self.brightness = brightness      # аппаратная яркость APA102, 0..31
        self.power = power
        self.spi = None
        self.bearing = None               # радианы, откуда услышали слово
        self.bearing_fn = None
        self.led_zero_deg = 0.0

        self._lock_fd = None
        if not simulate:
            try:
                self._lock_fd = os.open("/tmp/jarvis-led.lock", os.O_CREAT | os.O_RDWR, 0o644)
                fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                log.info("Кольцо занято другой программой, сектор не трогаю")
                if self._lock_fd is not None:
                    os.close(self._lock_fd)
                    self._lock_fd = None
                simulate = True
        if not simulate:
            take_over_from_bootanim()
            try:
                import spidev
                if self.power:
                    self.power.on()
                    time.sleep(0.1)
                self.spi = spidev.SpiDev()
                self.spi.open(*spi)
                self.spi.max_speed_hz = 4000000
            except Exception as e:        # нет spidev/SPI выключен
                log.warning("Светодиоды недоступны (%s), работаю без них", e)
                self.spi = None
        if self.spi is None:
            log.info("Светодиоды: режим симуляции (состояния пишутся в лог)")

        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def set_brightness(self, value):
        self.brightness = max(0, min(31, int(value)))

    def _on_state(self, state):
        if self.spi is None:
            log.info("[LED] %s", state)

    def _write(self, pixels):
        if self.spi is None:
            return
        data = [0x00] * 4
        for r, g, b in pixels:
            data += [0xE0 | self.brightness, b, g, r]
        data += [0xFF] * 8
        try:
            self.spi.xfer2(data)
        except OSError as e:
            log.warning("Ошибка SPI: %s", e)

    def _run(self):
        while self._running:
            fn = self.level_fn
            if fn is not None:
                try:
                    self.level = float(fn())
                except Exception:  # noqa: BLE001 — уровень не должен гасить кольцо
                    pass
            bf = self.bearing_fn
            if bf is not None:
                try:
                    self.bearing = bf()
                except Exception:  # noqa: BLE001
                    pass
            self._write(self.frame())
            time.sleep(0.02)

    def _listen(self, t):
        """Отладка направления: вместо дыхания — сектор, откуда пришло слово."""
        if self.bearing is None:
            return super()._listen(t)
        return listen_sector(self.n, self.bearing, self.led_zero_deg, CYAN)

    def close(self):
        self.set_state("ready", fade=0.3)
        time.sleep(0.4)
        self._running = False
        self._thread.join(timeout=1)
        self._write(self._blank())
        if self.spi:
            self.spi.close()
        if self.power:
            self.power.off()
            self.power.close()
