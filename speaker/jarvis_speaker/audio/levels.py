"""Уровень звука и фон (шумовой пол) микрофона, усиление, чтение WAV.

Только стандартная библиотека: работает и без numpy.
"""
import array
import collections
import math
import sys
import time
import wave

FULL = 32768.0
SILENCE_DB = -96.0


def frame_db(frame: bytes) -> float:
    """Среднеквадратичный уровень кадра в дБ относительно полной шкалы (dBFS)."""
    a = array.array("h", frame)
    if sys.byteorder != "little":
        a.byteswap()
    if not a:
        return SILENCE_DB
    ms = sum(x * x for x in a) / len(a)
    return max(SILENCE_DB, 10 * math.log10(ms / (FULL * FULL))) if ms > 0 else SILENCE_DB


try:
    import numpy as _np
except ImportError:          # колонка без numpy (32-битная ОС): медленный, но рабочий путь
    _np = None


def apply_gain(frame: bytes, gain: float, width: int = 2) -> bytes:
    """Цифровое усиление/ослабление PCM S16_LE (width 2) или S32_LE (width 4)
    с ограничением (без переполнения)."""
    if gain == 1.0 or not frame:
        return frame
    if gain <= 0.0:
        return bytes(len(frame))
    lo, hi = (-32768, 32767) if width == 2 else (-2147483648, 2147483647)
    if _np is not None:
        dt = "<i2" if width == 2 else "<i4"
        x = _np.frombuffer(frame, dtype=dt).astype(_np.float32 if width == 2 else _np.float64) * gain
        return _np.clip(x, lo, hi).astype(dt).tobytes()
    a = array.array("h" if width == 2 else "i", frame)
    if sys.byteorder != "little":
        a.byteswap()
    for i, x in enumerate(a):
        y = int(x * gain)
        a[i] = hi if y > hi else (lo if y < lo else y)
    if sys.byteorder != "little":
        a.byteswap()
    return a.tobytes()


def apply_ramp(frame: bytes, g0: float, g1: float, knee: float = 0.89) -> bytes:
    """Усиление, плавно меняющееся от g0 к g1 внутри кадра, с мягким ограничением
    выше knee полной шкалы (поправка АРУ не должна сама обрезать громкий звук)."""
    if not frame:
        return frame
    full = 32767.0
    if _np is not None:
        x = _np.frombuffer(frame, dtype="<i2").astype(_np.float32)
        g = _np.linspace(g0, g1, len(x), endpoint=False, dtype=_np.float32)
        y = x * g / full
        a = _np.abs(y)
        over = a > knee
        if over.any():
            r = 1.0 - knee
            y[over] = _np.sign(y[over]) * (knee + r * _np.tanh((a[over] - knee) / r))
        return _np.clip(y * full, -32768, 32767).astype("<i2").tobytes()
    a = array.array("h", frame)
    if sys.byteorder != "little":
        a.byteswap()
    n = len(a)
    r = 1.0 - knee
    for i, v in enumerate(a):
        y = v * (g0 + (g1 - g0) * i / n) / full
        ay = abs(y)
        if ay > knee:
            y = math.copysign(knee + r * math.tanh((ay - knee) / r), y)
        a[i] = max(-32768, min(32767, int(round(y * full))))
    if sys.byteorder != "little":
        a.byteswap()
    return a.tobytes()


class NoiseMeter:
    """Текущий уровень и фон за последние window_s секунд.

    Фон = 20-й процентиль уровней кадров: речь и короткие звуки его почти не
    поднимают, а постоянный шум (вентилятор, телевизор, улица) поднимает.
    Пока колонка сама играет звук, кадры в фон не идут (paused), иначе
    собственный голос колонки считался бы шумом.
    """

    def __init__(self, window_s=10.0, frame_s=0.04, percentile=0.2):
        self._db = collections.deque(maxlen=max(10, int(window_s / frame_s)))
        self._pct = percentile
        self._n = 0
        self.level_db = SILENCE_DB
        self.peak_db = SILENCE_DB          # максимум с последнего чтения (для индикатора)
        self.floor_db = None               # None, пока не набралось ~2 с
        self.paused = None                 # callable -> True, когда колонка сама звучит

    def add(self, frame: bytes) -> float:
        """Посчитать уровень кадра и, когда колонка молчит, учесть его в фоне."""
        d = frame_db(frame)
        self.level_db = d
        self.peak_db = max(self.peak_db, d)
        if self.paused and self.paused():
            return d
        self._db.append(d)
        self._n += 1
        if self._n % 25 == 0 and len(self._db) >= 50:      # раз в секунду
            s = sorted(self._db)
            self.floor_db = s[int(len(s) * self._pct)]
        return d

    def take_peak(self) -> float:
        """Вернуть максимум с прошлого чтения и сбросить его."""
        p, self.peak_db = self.peak_db, SILENCE_DB
        return p


def read_wav_16k_mono(path_or_file) -> bytes:
    """WAV 8/16 бит, моно или стерео, любая частота -> PCM 16 кГц 16 бит моно."""
    with wave.open(path_or_file, "rb") as w:
        sr, ch, sw = w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if sw == 2:
        a = array.array("h", raw)
        if sys.byteorder != "little":
            a.byteswap()
        samples = list(a)
    elif sw == 1:
        samples = [(b - 128) << 8 for b in raw]
    else:
        raise ValueError(f"нужен WAV 8 или 16 бит (сейчас {8 * sw} бит)")
    if ch > 1:
        samples = [sum(samples[i:i + ch]) // ch for i in range(0, len(samples) - ch + 1, ch)]
    if sr != 16000 and samples:
        n = int(len(samples) * 16000 / sr)
        step = (len(samples) - 1) / max(1, n - 1)
        out = []
        for i in range(n):
            p = i * step
            j = int(p)
            f = p - j
            b = samples[j + 1] if j + 1 < len(samples) else samples[j]
            out.append(int(samples[j] + (b - samples[j]) * f))
        samples = out
    a = array.array("h", samples)
    if sys.byteorder != "little":
        a.byteswap()
    return a.tobytes()


def write_wav(path, pcm: bytes, rate=16000) -> None:
    """Записать моно PCM 16 бит в WAV с заданной частотой."""
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)


def stamp() -> str:
    """Текущие дата и время строкой ГГГГММДД-ЧЧММСС."""
    return time.strftime("%Y%m%d-%H%M%S")
