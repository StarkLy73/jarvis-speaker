"""Профили плат: SPI и GPIO для светодиодов.

От платы зависят только эти вещи. Звук идёт через ALSA и от платы не зависит.
"""
import logging
import tomllib
from pathlib import Path

log = logging.getLogger("board")
BOARDS_DIR = Path(__file__).resolve().parent.parent / "config" / "boards"


def detect_model() -> str:
    try:
        return Path("/proc/device-tree/model").read_text().strip("\x00\n ")
    except OSError:
        return ""


def select_profile(cfg: dict) -> tuple[str, dict]:
    name = cfg["board"]["profile"]
    if name == "auto":
        name = "rpi4" if "Raspberry Pi" in detect_model() else "generic"
    with open(BOARDS_DIR / f"{name}.toml", "rb") as f:
        profile = tomllib.load(f)
    log.info("Профиль платы: %s (%s)", name, detect_model() or "модель неизвестна")
    return name, profile


class _GpiozeroPin:
    def __init__(self, pin: int):
        from gpiozero import LED
        # Сразу «включено»: питание колец уже подала анимация загрузки
        # (bootanim.py), и выключать его даже на миг нельзя — кольцо мигнёт.
        # Ring всё равно вызывает on() сразу после создания пина.
        self._led = LED(pin, initial_value=True)

    def on(self):
        self._led.on()

    def off(self):
        self._led.off()

    def close(self):
        self._led.close()


class _GpiodPin:
    """libgpiod: версии 2.x и 1.x Python-привязки (не проверялось на железе)."""

    def __init__(self, chip: str, line: int):
        import gpiod
        self._line = line
        try:                                   # libgpiod 2.x
            from gpiod.line import Direction, Value
            self._V = Value
            self._req = gpiod.request_lines(
                chip, consumer="jarvis",
                config={line: gpiod.LineSettings(
                    direction=Direction.OUTPUT, output_value=Value.ACTIVE)})
            self._v2 = True
        except ImportError:                    # libgpiod 1.x
            self._chip = gpiod.Chip(chip)
            self._l = self._chip.get_line(line)
            self._l.request(consumer="jarvis", type=gpiod.LINE_REQ_DIR_OUT,
                            default_vals=[1])
            self._v2 = False

    def on(self):
        if self._v2:
            self._req.set_value(self._line, self._V.ACTIVE)
        else:
            self._l.set_value(1)

    def off(self):
        if self._v2:
            self._req.set_value(self._line, self._V.INACTIVE)
        else:
            self._l.set_value(0)

    def close(self):
        if self._v2:
            self._req.release()
        else:
            self._l.release()
            self._chip.close()


def make_power_pin(profile: dict, cfg: dict):
    """Объект с on/off/close для питания колец или None."""
    gpio = profile.get("gpio", {})
    pin = cfg["leds"].get("power_gpio", gpio.get("power_pin", -1))
    if pin is None or pin < 0:
        return None
    backend = gpio.get("backend", "gpiod")
    if backend == "gpiozero":
        return _GpiozeroPin(pin)
    return _GpiodPin(gpio.get("chip", "/dev/gpiochip0"), pin)


def spi_ids(profile: dict, cfg: dict) -> tuple[int, int]:
    spi = profile.get("spi", {})
    return (cfg["leds"].get("spi_bus", spi.get("bus", 0)),
            cfg["leds"].get("spi_device", spi.get("device", 0)))
