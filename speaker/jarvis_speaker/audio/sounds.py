"""Локальные тоны состояний: генерируются сами (wave + math) и играются aplay.

Работают без сервера: «нет сети», «ищу сервер» слышны всегда.
"""
import logging
import math
import queue
import struct
import subprocess
import threading
import time
import wave
from pathlib import Path

from .levels import apply_gain

log = logging.getLogger("sounds")

RATE = 24000

# имя -> [(частота Гц, длительность мс)], частота 0 = пауза
TONES = {
    "boot":      [(523, 90), (659, 90), (784, 150)],        # восходящий аккорд
    "connected": [(659, 90), (880, 150)],                   # вверх
    "link_lost": [(660, 100), (440, 170)],                  # вниз
    "net_lost":  [(330, 120), (247, 210)],                  # низкие два тона
    "pairing":   [(880, 60), (0, 60), (880, 60), (0, 60), (880, 60)],
    "ack":       [(1175, 45)],                              # короткий блип
    "heard":     [(880, 140)],                              # слово сработало, сервер уже слушает
    "error":     [(196, 120), (0, 40), (165, 230)],         # низкий «бзз»
    "muted":     [(440, 80), (330, 120)],
    "done":      [(784, 70), (988, 110)],
    "training":  [(523, 70), (784, 70), (1047, 120)],       # режим обучения: вверх
    "training_off": [(1047, 70), (784, 70), (523, 120)],    # ...и обратно
}


def duration(name: str) -> float:
    """Суммарная длина тона name в секундах."""
    return sum(ms for _, ms in TONES[name]) / 1000.0


def synth(name: str, volume: float, rate: int = RATE) -> bytes:
    """PCM S16_LE моно. Плавное нарастание и спад убирают щелчки."""
    out = bytearray()
    amp = max(0.0, min(1.0, volume)) * 0.8
    for freq, ms in TONES[name]:
        n = int(rate * ms / 1000)
        for i in range(n):
            if freq == 0:
                s = 0.0
            else:
                env = min(1.0, i / (rate * 0.008), (n - 1 - i) / (rate * 0.012))
                s = math.sin(2 * math.pi * freq * i / rate) * env
                if name == "error":      # добавляем гармонику: «бзз»
                    s = 0.7 * s + 0.3 * math.sin(4 * math.pi * freq * i / rate) * env
            out += struct.pack("<h", int(s * amp * 32767))
    return bytes(out)


def write_wav(path: Path, pcm: bytes, rate: int = RATE) -> None:
    """Записать моно PCM 16 бит в WAV."""
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)


# тоны относительно полной шкалы. 0.12.0: было 0,6 — на 11 дБ громче речи. Сервер 0.23.0
# шлёт всё на эталоне −18 LUFS; тон 0,2 — около −16 LUFS (короткий звук на слух тише)
TONE_LEVEL = 0.2
# «heard» чуть тише остальных тонов той же громкости. Сильнее гасить нельзя:
# на 50% громкости −12 дБ уже тонет в комнате.
HEARD_DB = -4.0


class SoundPlayer:
    """Тоны играются через aplay из памяти; громкость колонки накладывается
    при каждом проигрывании, так что тоны всегда звучат на текущей громкости,
    в том числе до подключения к серверу."""

    def __init__(self, device, gain_fn=None, enabled=True, simulate=False,
                 is_busy=None):
        self.device = device
        self.gain_fn = gain_fn or (lambda extra_db=0.0: 1.0)
        self.enabled = enabled
        self.simulate = simulate
        self.is_busy = is_busy                # играет ли сейчас речь
        self.quiet_until = 0.0                # детектор кодового слова ждёт
        self._pcm = {}
        self._q = queue.Queue()
        threading.Thread(target=self._run, daemon=True).start()

    def play(self, name: str, extra_db: float = 0.0, force: bool = False) -> None:
        """extra_db: поправка реплики. force: играть, даже если идёт речь."""
        if not self.enabled or name not in TONES:
            return
        # речь не перебиваем тонами (кроме ошибки)
        if not force and self.is_busy and self.is_busy() and name != "error":
            return
        self.quiet_until = max(self.quiet_until,
                               time.time() + duration(name) + 0.4)
        self._q.put((name, extra_db))

    def pcm(self, name: str, extra_db: float = 0.0) -> bytes:
        """Вернуть тон name, уже умноженный на текущую громкость."""
        if name not in self._pcm:
            self._pcm[name] = synth(name, TONE_LEVEL / 0.8)    # synth умножает на 0,8
        return apply_gain(self._pcm[name], self.gain_fn(extra_db))

    def _run(self):
        while True:
            name, extra_db = self._q.get()
            if self.simulate or not self.device:
                log.info("[SOUND] %s (×%.2f)", name, self.gain_fn(extra_db))
                time.sleep(duration(name))
                continue
            try:
                # хвост тишины: короткий тон короче периода ALSA, и aplay закрывается,
                # не успев его отдать в динамик
                pcm = self.pcm(name, extra_db) + bytes(int(RATE * 0.25) * 2)
                r = subprocess.run(["aplay", "-q", "-D", self.device, "-t", "raw",
                                    "-f", "S16_LE", "-r", str(RATE), "-c", "1", "-"],
                                   input=pcm, timeout=10, stderr=subprocess.PIPE)
                if r.returncode != 0:
                    err = (r.stderr or b"").decode("utf-8", "replace").strip()
                    log.warning("тон %s не сыгран: %s", name, err or f"код {r.returncode}")
            except Exception as e:
                log.warning("тон %s не сыгран: %s", name, e)
