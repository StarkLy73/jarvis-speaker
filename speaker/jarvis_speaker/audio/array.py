"""Четыре синхронных канала: широкие лучи до слова, задержки по слову, один моно 16 кГц.

Кадры каналов уже с одного такта — отдельно по часам их не равняем.
До оценки направления на каналах только общее: ФВЧ, разовые калибровочные
коэффициенты и линейное эхо с одной опорой. Нормализация — один скаляр уже
на моно после 48→16 кГц.
"""
from __future__ import annotations

import logging
import math
import time

import numpy as np

from .decimate import (
    CAPTURE_RATE, OUT_RATE, LinearPhaseDecimator, decimate_block, fractional_shift,
)

log = logging.getLogger("array")

SPEED = 343.0
# ReSpeaker 4-Mic Array for Raspberry Pi (AC108, плата 65×65 мм).
# 58,298 мм между центрами соседних микрофонов — замер DXF Seeed
# (форум Seeed, salman, 27.01.2020). Половина стороны — координата угла.
_SIDE_M = 0.058298
_HALF = _SIDE_M / 2.0
SQUARE_XY = (
    (_HALF, _HALF),
    (-_HALF, _HALF),
    (-_HALF, -_HALF),
    (_HALF, -_HALF),
)


def positions_from(cfg: dict | None, channels: int) -> np.ndarray:
    """Метры, порядок ADC1.. Канал. Явный mic_xy из конфига важнее встроенного квадрата."""
    raw = None if not cfg else cfg.get("mic_xy")
    if raw:
        pos = np.asarray(raw, np.float64).reshape(-1, 2)
    else:
        pos = np.asarray(SQUARE_XY, np.float64)
    if len(pos) < channels:
        extra = np.zeros((channels - len(pos), 2), np.float64)
        pos = np.concatenate([pos, extra], axis=0)
    return pos[:channels]


def layout_of(pos: np.ndarray) -> str:
    """Вернуть «linear», если точки почти на прямой, иначе «square»."""
    c = pos - pos.mean(axis=0)
    if len(pos) < 3:
        return "linear"
    sv = np.linalg.svd(c, compute_uv=False)
    if sv[0] <= 1e-6 or sv[-1] / sv[0] < 0.08:
        return "linear"
    return "square"


def beam_angles(pos: np.ndarray) -> np.ndarray:
    """Квадрат — шаг 45°. Линия — веер вдоль самой решётки."""
    if layout_of(pos) == "linear":
        c = pos - pos.mean(axis=0)
        _, _, vt = np.linalg.svd(c, full_matrices=False)
        base = math.atan2(float(vt[0, 1]), float(vt[0, 0]))
        return base + np.deg2rad(np.arange(-60, 61, 30, dtype=np.float64))
    return np.deg2rad(np.arange(0, 360, 45, dtype=np.float64))


def arrival_delays(pos: np.ndarray, azimuth: float, rate: int) -> np.ndarray:
    """Задержка прихода плоской волны, отсчёты. Больше — микрофон слышит позже."""
    direction = np.array([math.cos(azimuth), math.sin(azimuth)], np.float64)
    # Источник в направлении direction: ближний микрофон слышит раньше.
    return -pos @ direction / SPEED * float(rate)


def azimuth_of(pos, delays, rate: int):
    """Азимут луча по тем же задержкам, что идут в delay-and-sum.

    0 — ось +x геометрии микрофонов, против часовой к +y. None, если задержки
    почти нулевые и направления нет.
    """
    pos = np.asarray(pos, np.float64)
    d = np.asarray(delays, np.float64).reshape(-1)
    n = min(len(pos), len(d))
    if n < 2 or rate <= 0:
        return None
    rel = -(pos[:n] - pos[0]) * (float(rate) / SPEED)
    b = d[:n]
    rel, b = rel[1:], b[1:]
    if not np.any(np.abs(b) > 1e-4):
        return None
    u, *_ = np.linalg.lstsq(rel, b, rcond=None)
    if math.hypot(float(u[0]), float(u[1])) < 1e-3:
        return None
    return math.atan2(float(u[1]), float(u[0]))


def dbfs(x: np.ndarray) -> float:
    """Среднеквадратичный уровень массива в дБ полной шкалы; пустой вход — −100."""
    x = np.asarray(x, np.float64).reshape(-1)
    if not len(x):
        return -100.0
    ms = float(np.dot(x, x)) / len(x)
    return 10.0 * math.log10(ms + 1e-20) if ms > 0 else -100.0


def gcc_phat_delay(a, b, rate: int, max_lag: int) -> float:
    """Задержка a относительно b в отсчётах (дробная). a[n] ≈ b[n − lag].

    PHAT по полосе речи, не одна фаза на всю полосу: пик взаимной корреляции
    и парабола по трём точкам.
    """
    a = np.asarray(a, np.float64).reshape(-1)
    b = np.asarray(b, np.float64).reshape(-1)
    n = 1 << int(math.ceil(math.log2(len(a) + len(b))))
    fa = np.fft.rfft(a, n)
    fb = np.fft.rfft(b, n)
    freq = np.fft.rfftfreq(n, 1.0 / float(rate))
    cross = fa * np.conj(fb)
    cross[(freq < 300.0) | (freq > 3500.0)] = 0
    cross /= np.abs(cross) + 1e-12
    cc = np.fft.irfft(cross, n)
    max_lag = int(max(1, max_lag))
    seg = np.concatenate([cc[-max_lag:], cc[:max_lag + 1]])
    k = int(np.argmax(seg))
    frac = 0.0
    if 0 < k < len(seg) - 1:
        y0, y1, y2 = float(seg[k - 1]), float(seg[k]), float(seg[k + 1])
        den = y0 - 2.0 * y1 + y2
        if den < 0.0:
            frac = max(-0.5, min(0.5, 0.5 * (y0 - y2) / den))
    return float(k - max_lag) + frac


def estimate_delays(x: np.ndarray, rate: int, max_lag: int | None = None) -> np.ndarray:
    """Дробные задержки каналов относительно первого, на частоте этого буфера."""
    x = np.asarray(x, np.float64)
    if max_lag is None:
        max_lag = max(8, int(float(rate) * 0.002))
    out = np.zeros(x.shape[1], np.float64)
    for c in range(1, x.shape[1]):
        out[c] = gcc_phat_delay(x[:, c], x[:, 0], rate, max_lag)
    return out


def delay_and_sum(x: np.ndarray, delays: np.ndarray) -> np.ndarray:
    """Сдвинуть каналы к первому и сложить. delays — насколько канал позже первого."""
    x = np.asarray(x, np.float32)
    delays = np.asarray(delays, np.float64)
    acc = np.zeros(x.shape[0], np.float32)
    for c in range(x.shape[1]):
        acc += fractional_shift(x[:, c], -float(delays[c]))
    return acc / float(x.shape[1])


def band_energy(y: np.ndarray, rate: int) -> float:
    """Сумма энергии спектра в полосе 300–3500 Гц."""
    y = np.asarray(y, np.float64).reshape(-1)
    if len(y) < 8:
        return 0.0
    w = np.hanning(len(y))
    spec = np.fft.rfft(y * w)
    freq = np.fft.rfftfreq(len(y), 1.0 / float(rate))
    m = (freq >= 300.0) & (freq <= 3500.0)
    return float(np.sum(np.abs(spec[m]) ** 2))


class MonoNorm:
    """Один скаляр на моно 16 кГц. Задержек не двигает."""

    def __init__(self, target_db: float = -20.0, max_db: float = 18.0, quiet_db: float = -55.0):
        self.target = float(target_db)
        self.max_db = float(max_db)
        self.quiet = float(quiet_db)
        self.gain_db = 0.0
        self.rate = OUT_RATE

    def _want(self, db: float) -> float:
        if db < self.quiet:
            return 0.0
        return min(self.max_db, max(-12.0, self.target - db))

    def once(self, x: np.ndarray) -> np.ndarray:
        """Один коэффициент на весь фрагмент, состояние потока не трогает."""
        x = np.asarray(x, np.float32).reshape(-1)
        want = self._want(dbfs(x))
        return x * np.float32(10 ** (want / 20.0))

    def apply_float(self, x: np.ndarray) -> np.ndarray:
        """Плавно вести усиление float-моно к цели; усиление меньше 0,4 дБ не применяет."""
        x = np.asarray(x, np.float32).reshape(-1)
        want = self._want(dbfs(x))
        self.gain_db += 0.45 * (want - self.gain_db)
        if abs(self.gain_db) < 0.4:
            return x
        return x * np.float32(10 ** (self.gain_db / 20.0))

    def apply(self, frame: bytes) -> bytes:
        """Усилить кадр S16 тем же коэффициентом и вернуть байты."""
        x = np.frombuffer(frame, dtype="<i2").astype(np.float32) / 32768.0
        y = self.apply_float(x)
        return np.clip(np.round(y * 32768.0), -32768, 32767).astype("<i2").tobytes()


class CommonHPF:
    """Один ФВЧ на все каналы: убирает постоянную, задержки одинаковые."""

    def __init__(self, rate: int, channels: int, fc: float = 80.0):
        self.a = math.exp(-2.0 * math.pi * fc / float(rate))
        self.z = np.zeros(channels, np.float32)
        self.prev = np.zeros(channels, np.float32)

    def __call__(self, x: np.ndarray) -> np.ndarray:
        y = np.empty_like(x, dtype=np.float32)
        a = np.float32(self.a)
        z, prev = self.z, self.prev
        for i in range(x.shape[0]):
            z = a * (z + x[i] - prev)
            prev = x[i].copy()
            y[i] = z
        self.z, self.prev = z, prev
        return y


class ChanRing:
    """Один буфер на все каналы. Столбцы кадра пишутся как пришли, без подравнивания."""

    def __init__(self, channels: int, cap: int):
        self.cap = int(cap)
        self.buf = np.zeros((self.cap, channels), np.float32)
        self.n = 0

    def write(self, x: np.ndarray):
        """Дописать кадры каналов в кольцо; кусок длиннее кольца оставляет только хвост."""
        x = np.asarray(x, np.float32)
        n = len(x)
        if n >= self.cap:
            self.buf[:] = x[-self.cap:]
            self.n += n
            return
        if n:
            self.buf = np.concatenate([self.buf[n - self.cap:], x], axis=0)[-self.cap:]
            self.n += n

    def latest(self, n: int) -> np.ndarray:
        """Вернуть копию последних n отсчётов, не больше уже записанного."""
        n = min(int(n), len(self.buf), self.n)
        if n <= 0:
            return np.zeros((0, self.buf.shape[1]), np.float32)
        return self.buf[-n:].copy()


def _pcm(x: np.ndarray) -> bytes:
    return np.clip(np.round(np.asarray(x, np.float32) * 32768.0), -32768, 32767).astype("<i2").tobytes()


class ArrayFront:
    """Кадр S16 48 кГц, 4 канала → моно 16 кГц для детектора и сервера."""

    def __init__(self, channels: int, cfg: dict | None = None, chunk_ms: int = 40):
        cfg = cfg or {}
        self.channels = int(channels)
        self.cfg = cfg
        self.chunk_s = chunk_ms / 1000.0
        self.capture_rate = CAPTURE_RATE
        self.proc_rate = CAPTURE_RATE
        self.pos = positions_from(cfg, self.channels)
        self.angles = beam_angles(self.pos)
        self.geom = [arrival_delays(self.pos, float(a), self.capture_rate) for a in self.angles]
        cal = cfg.get("mic_cal") or [1.0] * self.channels
        self.cal = np.asarray(list(cal)[:self.channels], np.float32)
        if len(self.cal) < self.channels:
            self.cal = np.pad(self.cal, (0, self.channels - len(self.cal)), constant_values=1.0)
        self.hpf = CommonHPF(self.capture_rate, self.channels)
        self.pre_decim = LinearPhaseDecimator()
        self.mono_decim = LinearPhaseDecimator()
        self.norm = MonoNorm()
        self.ring = ChanRing(self.channels, self.capture_rate * 3)
        self.delays = np.zeros(self.channels, np.float64)
        self.locked = False
        self._ema = None
        self._beam = 0
        self._bank = None
        self._bank_rate = None
        self.fell_back = str(cfg.get("aec_at", "auto")) == "16000"
        self.aec_mode = str(cfg.get("aec_at", "auto"))
        if self.fell_back:
            self.proc_rate = OUT_RATE
        self._track_at = 0.0
        self.last_peak = 0
        self.last_pre_norm_db = -100.0
        self.norm_input_rate = OUT_RATE
        self.enabled = True

    def _ensure_bank(self, echo, rate: int):
        if echo is None or not getattr(echo, "ok", False) or not getattr(echo, "enabled", False):
            return None
        if self._bank is not None and self._bank_rate == rate:
            return self._bank
        from jarvis_speaker.aec.echo import LinearMicBank
        tail = float(getattr(echo, "cfg", {}).get("tail_ms", 250))
        self._bank = LinearMicBank(self.channels, rate, tail)
        self._bank_rate = rate
        return self._bank

    def hold_current(self):
        """Луч, который сейчас слышит детектор, — до конца разговора."""
        self.locked = True

    def hold(self, delays):
        """Зафиксировать луч и запомнить переданные задержки каналов."""
        self.locked = True
        self.delays = np.asarray(delays, np.float64).reshape(-1)[:self.channels]
        az = self.azimuth
        if az is not None:
            log.info("Направление слова: %.0f°", math.degrees(az) % 360.0)

    @property
    def azimuth(self):
        """Радианы, та же ось, что у лучей. None, пока задержки ничего не говорят."""
        return azimuth_of(self.pos, self.delays, self.proc_rate)

    def release(self):
        """Снять фиксацию луча и забыть сглаженные энергии."""
        self.locked = False
        self._ema = None

    def _prepare(self, raw: bytes) -> np.ndarray:
        x = np.frombuffer(raw, dtype="<i2").astype(np.float32).reshape(-1, self.channels) / 32768.0
        self.last_peak = int(np.max(np.abs(x)) * 32768.0) if x.size else 0
        x = self.hpf(x)
        x = x * self.cal
        return x

    def _cancel(self, x: np.ndarray, echo, t) -> np.ndarray:
        if self.aec_mode == "16000":
            self.fell_back = True
        if self.fell_back and self.proc_rate != OUT_RATE:
            self.proc_rate = OUT_RATE
            self.ring = ChanRing(self.channels, OUT_RATE * 3)
            self._bank = None
        if self.fell_back and x.shape[0] and self.capture_rate != self.proc_rate:
            x = self.pre_decim.feed(x)
        bank = self._ensure_bank(echo, self.proc_rate)
        if bank is None:
            return x
        t0 = time.perf_counter()
        ref = echo.reference_at(x.shape[0], self.proc_rate, t)
        y = bank.process(x, ref)
        spent = time.perf_counter() - t0
        if (self.aec_mode == "auto" and not self.fell_back and self.proc_rate > OUT_RATE
                and spent > self.chunk_s * 0.75):
            log.warning("4 канала на 48 кГц не успевают (%.0f мс) — общий дециматор до эхоподавления",
                        spent * 1000)
            self.fell_back = True
        return y

    def _beam_mono(self, x: np.ndarray) -> np.ndarray:
        rate = self.proc_rate
        if self.locked:
            return delay_and_sum(x, self.delays)
        energies = []
        beams = []
        for az, geom in zip(self.angles, self._geom_now(rate)):
            y = delay_and_sum(x, geom - geom[0])
            beams.append(y)
            energies.append(band_energy(y, rate))
        e = np.asarray(energies, np.float64)
        self._ema = e if self._ema is None else 0.8 * self._ema + 0.2 * e
        self._beam = int(np.argmax(self._ema))
        geom = self._geom_now(rate)[self._beam]
        self.delays = geom - geom[0]
        return beams[self._beam]

    def _geom_now(self, rate: int):
        scale = float(rate) / float(self.capture_rate)
        return [g * scale for g in self.geom]

    def _track(self, playing: bool):
        if not self.locked or playing:
            return
        now = time.monotonic()
        if now - self._track_at < 0.5:
            return
        window = self.ring.latest(int(self.proc_rate * 0.25))
        if len(window) < self.proc_rate // 20:
            return
        if band_energy(window.mean(axis=1), self.proc_rate) < 1e-6:
            return
        self._track_at = now
        est = estimate_delays(window, self.proc_rate)
        self.delays = 0.9 * self.delays + 0.1 * est

    def process(self, raw: bytes, echo=None, playing: bool = False, t: float = None) -> bytes:
        """Собрать моно 16 кГц: подготовка каналов, эхо и луч, без нормализации."""
        x = self._prepare(raw)
        x = self._cancel(x, echo, t)
        if self.proc_rate != self.capture_rate and not self.fell_back:
            pass
        self.ring.write(x)
        self._track(playing)
        mono = self._beam_mono(x)
        if self.proc_rate != OUT_RATE:
            mono = self.mono_decim.feed(mono)
        self.norm_input_rate = OUT_RATE
        self.last_pre_norm_db = dbfs(mono)
        return _pcm(mono)

    def render_wake(self, lookback_16: int, post_16: int, gain: float = 1.0):
        """Фрагмент слова на частоте обработки → моно 16 кГц и уровень до нормализации."""
        scale = self.proc_rate / float(OUT_RATE)
        n = int(round((int(lookback_16) + int(post_16)) * scale))
        block = self.ring.latest(n)
        if len(block) < 8:
            return np.zeros(0, np.int16), -100.0
        delays = estimate_delays(block, self.proc_rate)
        self.hold(delays)
        mono = delay_and_sum(block, delays)
        if self.proc_rate != OUT_RATE:
            mono = decimate_block(mono)
        self.norm_input_rate = OUT_RATE
        leveled = mono * np.float32(gain if gain > 0 else 1.0)
        db = dbfs(leveled)
        y = self.norm.once(leveled)
        pcm = np.clip(np.round(y * 32768.0), -32768, 32767).astype(np.int16)
        return pcm, db
