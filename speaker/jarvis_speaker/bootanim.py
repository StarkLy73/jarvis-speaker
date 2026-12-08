#!/usr/bin/env python3
"""Анимация загрузки на кольце APA102 с первых секунд после включения питания.

Запускается отдельной службой jarvis-bootanim в самом начале загрузки системы,
задолго до сети и до основной службы колонки. Поэтому здесь нарочно только
стандартная библиотека и spidev: никаких импортов пакета jarvis_speaker,
numpy и прочего, чтобы старт занимал доли секунды.

Передача кольца основной программе (без мигания):
  * при старте создаётся каталог /run/jarvis-bootanim (в /run, он чистый
    после каждой загрузки);
  * основная программа (leds.Ring) перед первым кадром создаёт в нём файл
    claim и ждёт, пока он исчезнет;
  * этот скрипт видит claim, перестаёт писать в SPI, удаляет claim и выходит,
    не гася светодиоды: последний кадр держится, пока Ring не нарисует свой.
Фаза бегущей точки считается от time.monotonic(), как и в Ring, поэтому точка
продолжает бежать с того же места.

Если основная служба так и не запустилась, через JARVIS_BOOTANIM_MAX секунд
(по умолчанию 180) кольцо плавно гаснет и скрипт завершается.

Запуск вручную для проверки (служба колонки должна быть остановлена):
    sudo python3 bootanim.py            # Ctrl+C — выход
    python3 bootanim.py --simulate      # без железа, кадры в консоль
"""
import math
import os
import shutil
import signal
import subprocess
import sys
import time

CONFIG = os.environ.get("JARVIS_SPEAKER_CONFIG", "/etc/jarvis/speaker.toml")
RUN_DIR = os.environ.get("JARVIS_BOOTANIM_DIR", "/run/jarvis-bootanim")
MAX_SECONDS = float(os.environ.get("JARVIS_BOOTANIM_MAX", "180"))
SPI_WAIT = 20.0          # сколько ждать появления /dev/spidevX.Y (модуль SPI грузит udev)
FADE_IN = 0.6
FADE_OUT = 0.8
FRAME = 0.02

WHITE = (255, 255, 255)

# Значения по умолчанию = профиль rpi4 (плата ReSpeaker 4-Mic / AC108)
DEFAULTS = {"enabled": True, "count": 12, "brightness": 12,
            "spi_bus": 0, "spi_device": 1, "power_gpio": 5}


def log(msg):
    """Печатает сообщение загрузки с префиксом bootanim."""
    print("bootanim: " + msg, flush=True)


def load_settings(path=CONFIG):
    """Читает секцию leds из конфига и ограничивает число светодиодов и яркость."""
    s = dict(DEFAULTS)
    try:
        import tomllib
        with open(path, "rb") as f:
            leds = tomllib.load(f).get("leds", {})
        for k in s:
            if k in leds:
                s[k] = leds[k]
    except FileNotFoundError:
        pass
    except Exception as e:                       # битый конфиг не должен мешать загрузке
        log(f"конфиг {path} не прочитан ({e}), беру значения по умолчанию")
    s["count"] = max(1, int(s["count"]))
    s["brightness"] = max(0, min(31, int(s["brightness"])))
    return s


def boot_frame(n, now, k=1.0):
    """Тот же кадр, что leds.Ring._boot: тусклая белая точка бежит по кругу.

    now — time.monotonic(): так фаза совпадает с Ring и при передаче кольца
    точка не прыгает.
    """
    head = (now * 3) % n
    px = []
    for i in range(n):
        d = abs(i - head) % n
        d = min(d, n - d)
        v = max(0.0, 1.0 - d / 2.0) * 0.25 * k
        px.append(tuple(int(c * v) for c in WHITE))
    return px


def power_on(pin):
    """Включить питание колец. pinctrl пишет в регистры напрямую, и состояние
    пина сохраняется после выхода скрипта (в отличие от gpiozero/lgpio)."""
    if pin is None or int(pin) < 0:
        return
    for tool, args in (("pinctrl", ["set", str(pin), "op", "dh"]),
                       ("raspi-gpio", ["set", str(pin), "op", "dh"])):
        exe = shutil.which(tool) or (f"/usr/bin/{tool}" if os.path.exists(f"/usr/bin/{tool}") else None)
        if exe:
            r = subprocess.run([exe] + args, capture_output=True, text=True)
            if r.returncode == 0:
                return
            log(f"{tool}: {r.stderr.strip()}")
    log(f"не удалось включить питание колец (GPIO{pin}): нет pinctrl/raspi-gpio")


class Spi:
    """Передаёт кадры кольца в устройство SPI."""

    def __init__(self, bus, dev, brightness):
        self.brightness = brightness
        path = f"/dev/spidev{bus}.{dev}"
        deadline = time.monotonic() + SPI_WAIT
        while not os.path.exists(path):
            if _STOP["why"]:
                raise RuntimeError("остановлена до появления SPI")
            if time.monotonic() > deadline:
                raise RuntimeError(f"{path} не появился за {SPI_WAIT:.0f} с (SPI включён?)")
            time.sleep(0.05)
        import spidev
        self.spi = spidev.SpiDev()
        self.spi.open(bus, dev)
        self.spi.max_speed_hz = 4000000

    def write(self, pixels):
        """Собирает кадр APA102 и отправляет его в SPI."""
        data = [0x00] * 4
        for r, g, b in pixels:
            data += [0xE0 | self.brightness, b, g, r]
        data += [0xFF] * 8
        self.spi.xfer2(data)

    def close(self):
        """Закрывает устройство SPI."""
        self.spi.close()


class Console:
    """--simulate: вместо SPI печатаем кольцо символами."""
    def __init__(self):
        self._last = 0.0

    def write(self, pixels):
        """Печатает кольцо символами не чаще, чем раз в 0,2 секунды."""
        if time.monotonic() - self._last < 0.2:
            return
        self._last = time.monotonic()
        chars = " .:o@"
        line = "".join(chars[min(4, sum(p) * 5 // (3 * 64 + 1))] for p in pixels)
        print(f"\r[{line}]", end="", flush=True)

    def close(self):
        """Завершает вывод кольца переводом строки."""
        print()


_STOP = {"why": None}


def _on_signal(signum, frame):
    _STOP["why"] = "signal"


def run(out, n, run_dir=RUN_DIR, max_seconds=MAX_SECONDS):
    """Главный цикл. Возвращает причину выхода: claim | signal | timeout."""
    claim = os.path.join(run_dir, "claim")
    stop = _STOP
    if stop["why"] != "signal":      # сигнал мог прийти, пока ждали SPI
        stop["why"] = None
    t_start = time.monotonic()
    try:
        while stop["why"] is None:
            if os.path.exists(claim):
                stop["why"] = "claim"
                break
            now = time.monotonic()
            el = now - t_start
            if el >= max_seconds + FADE_OUT:
                stop["why"] = "timeout"
                break
            k = min(1.0, el / FADE_IN)
            if el > max_seconds:
                k *= max(0.0, 1.0 - (el - max_seconds) / FADE_OUT)
            out.write(boot_frame(n, now, k))
            time.sleep(FRAME)
        if stop["why"] == "timeout":
            out.write([(0, 0, 0)] * n)
        # claim/signal: кадр не гасим — его заменит основная программа
    finally:
        try:
            os.unlink(claim)       # знак для Ring: SPI свободен
        except OSError:
            pass
        try:
            os.rmdir(run_dir)
        except OSError:
            pass
    return stop["why"]


def main(argv):
    """Настраивает сигналы и питание и крутит анимацию загрузки до передачи кольца."""
    # SIGTERM от systemd = «выйти, не гася кольцо»
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    simulate = "--simulate" in argv
    s = load_settings()
    if not s["enabled"]:
        log("светодиоды выключены в конфиге ([leds] enabled = false)")
        return 0

    try:
        os.makedirs(RUN_DIR, exist_ok=True)
        os.chmod(RUN_DIR, 0o1777)  # служба колонки работает не от root
        try:
            os.unlink(os.path.join(RUN_DIR, "claim"))
        except FileNotFoundError:
            pass
    except OSError as e:
        log(f"нет каталога {RUN_DIR} ({e}): передача кольца будет без синхронизации")

    if simulate:
        out = Console()
    else:
        power_on(s["power_gpio"])
        time.sleep(0.05)
        try:
            out = Spi(s["spi_bus"], s["spi_device"], s["brightness"])
        except Exception as e:
            log(f"светодиоды недоступны: {e}")
            try:
                os.rmdir(RUN_DIR)
            except OSError:
                pass
            return 0           # не ошибка: загрузка системы важнее анимации

    t = time.monotonic()
    why = run(out, s["count"])
    out.close()
    log(f"завершена ({why}) через {time.monotonic() - t:.1f} с")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
