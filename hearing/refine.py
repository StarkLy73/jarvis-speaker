"""Уточнение слабого слова, пока играет музыка.

Секунда вокруг метки: 0,8 с до неё и 0,2 с после. Лучи смотрят в сторону от
динамика. Остаток ещё раз чистится опорой, затем слово считается заново.
Новая оценка должна быть выше той, что пришла с потока.
"""
from __future__ import annotations

import math
import os
from collections import deque

import numpy as np

from .dsp import decimate_block
from .geom import SPEED, angle_diff, positions

CAPTURE_RATE = 48000
WINDOW = CAPTURE_RATE          # 1 с
AFTER = int(0.2 * CAPTURE_RATE)
LEARN = int(3.0 * CAPTURE_RATE)
def look_angles(echo_deg=None) -> tuple:
    """Лучи каждые 45°. Луч самого динамика в уточнение не берём.

    Ноль градусов — ось +x решётки. Внешняя речь может быть с любой стороны,
    в том числе под 90° к переду колонки, поэтому дугу «напротив динамика»
    больше не зашиваем.
    """
    base = tuple(range(0, 360, 45))
    if echo_deg is None:
        return base
    echo = math.radians(float(echo_deg) % 360.0)
    kept = tuple(
        deg for deg in base
        if angle_diff(math.radians(deg), echo) > math.radians(22.0)
    )
    return kept or base


# Все широкие лучи. Направление динамика вычитается в look_angles, когда оно известно.
MUSIC_DEG = look_angles()


def parse_scout(value) -> float:
    """Порог слабого слова. Ноль пропускал бы тишину, единица ничего не ловит."""
    try:
        scout = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"порог слабого слова не число: {value}") from exc
    if not 0.0 < scout <= 1.0:
        raise ValueError(f"порог слабого слова должен быть между 0 и 1, сейчас {scout}")
    return scout


def scout_from_env(default: float = 0.1) -> float:
    """Берёт порог слабого слова из окружения или возвращает значение по умолчанию."""
    raw = os.environ.get("JARVIS_WAKE_SCOUT", "").strip()
    if not raw:
        return parse_scout(default)
    return parse_scout(raw)


def align_reference(beam: np.ndarray, ref: np.ndarray, max_lag: int = 800):
    """Сдвигает опору к лучу. lag > 0 — опора позже. Поиск до 50 мс на 16 кГц."""
    beam = np.asarray(beam, np.float32).reshape(-1)
    ref = np.asarray(ref, np.float32).reshape(-1)
    n = min(len(beam), len(ref))
    if n < 4000:
        return ref[:n].copy(), 0, 0.0
    a = beam[:n] - float(beam[:n].mean())
    b = ref[:n] - float(ref[:n].mean())
    step = 4
    best_lag = 0
    best = 0.0
    for lag in range(-max_lag, max_lag + 1, step):
        if lag >= 0:
            aa, bb = a[lag:], b[: n - lag]
        else:
            aa, bb = a[: n + lag], b[-lag:]
        denom = float(np.dot(aa, aa) * np.dot(bb, bb)) ** 0.5 + 1e-12
        corr = float(np.dot(aa, bb)) / denom
        if abs(corr) > abs(best):
            best = corr
            best_lag = lag
    for lag in range(best_lag - step, best_lag + step + 1):
        if lag >= 0:
            aa, bb = a[lag:], b[: n - lag]
        else:
            aa, bb = a[: n + lag], b[-lag:]
        if len(aa) < 2000:
            continue
        denom = float(np.dot(aa, aa) * np.dot(bb, bb)) ** 0.5 + 1e-12
        corr = float(np.dot(aa, bb)) / denom
        if abs(corr) > abs(best):
            best = corr
            best_lag = lag
    if best_lag >= 0:
        aligned = np.concatenate([np.zeros(best_lag, np.float32), ref[: n - best_lag]])
    else:
        aligned = np.concatenate([ref[-best_lag:n], np.zeros(-best_lag, np.float32)])
    return aligned[:n], best_lag, best


def _band_gain(ratios: deque, voice_m: float, voice_r: float, floor: float) -> float:
    """Ослабление всей полосы речи по громкости опоры.

    После линейного фильтра гитара уже не совпадает с опорой по фазе, но её
    громкость за опорой повторяется. Берём нижнюю треть отношения энергий:
    всплеск слова выше этой трети и почти не ослабляется.
    """
    if len(ratios) >= 20:
        beta = float(np.percentile(ratios, 30))
    else:
        beta = None
    if voice_r > 1e-8:
        ratio = voice_m / voice_r
        # Слово громче уже выученной музыки в историю не кладём, иначе оценка
        # эха подтянется к голосу и следующий кадр его съест.
        if beta is None or ratio < beta * 3.0:
            ratios.append(ratio)
    if len(ratios) < 20:
        return 1.0
    beta = float(np.percentile(ratios, 30))
    pred = 1.5 * beta * voice_r
    power = (voice_m - pred) / (voice_m + 1e-12)
    return math.sqrt(max(floor * floor, min(1.0, power)))


def classical_res(beam: np.ndarray, ref: np.ndarray, over: float = 1.0, floor: float = 0.126) -> np.ndarray:
    """Спектральный постфильтр остатка. Пол не даёт выесть тихое слово."""
    beam = np.asarray(beam, np.float32).reshape(-1)
    ref = np.asarray(ref, np.float32).reshape(-1)
    n = min(len(beam), len(ref))
    beam = beam[:n]
    ref = ref[:n]
    nfft = 512
    hop = 128
    window = np.hanning(nfft).astype(np.float32)
    bins = nfft // 2 + 1
    freq = np.fft.rfftfreq(nfft, 1.0 / 16000.0)
    voice_band = ((freq >= 140.0) & (freq <= 4000.0)).astype(np.float32)
    beta = np.full(bins, 1e-3, np.float32)
    py = np.zeros(bins, np.float32)
    px = np.zeros(bins, np.float32)
    cross = np.zeros(bins, np.complex64)
    out = np.zeros(n + nfft, np.float32)
    weight = np.zeros(n + nfft, np.float32)
    buf_b = np.zeros(nfft, np.float32)
    buf_r = np.zeros(nfft, np.float32)
    ratios: deque[float] = deque(maxlen=200)
    frames = 1 + max(0, (n - hop) // hop)
    for i in range(frames):
        start = i * hop
        buf_b[:-hop] = buf_b[hop:]
        buf_r[:-hop] = buf_r[hop:]
        chunk_b = beam[start:start + hop]
        chunk_r = ref[start:start + hop]
        if len(chunk_b) < hop:
            pad = np.zeros(hop, np.float32)
            pad[:len(chunk_b)] = chunk_b
            chunk_b = pad
            pad = np.zeros(hop, np.float32)
            pad[:len(chunk_r)] = chunk_r
            chunk_r = pad
        buf_b[-hop:] = chunk_b
        buf_r[-hop:] = chunk_r
        spec_b = np.fft.rfft(buf_b * window)
        spec_r = np.fft.rfft(buf_r * window)
        if float(np.dot(buf_r, buf_r)) < 1e-6 * nfft:
            restored = np.fft.irfft(spec_b * voice_band, n=nfft).astype(np.float32)
            out[start:start + nfft] += restored * window
            weight[start:start + nfft] += window * window
            continue
        pb = (np.abs(spec_b) ** 2).astype(np.float32)
        pr = (np.abs(spec_r) ** 2).astype(np.float32)
        py[:] = 0.8 * py + 0.2 * pb
        px[:] = 0.8 * px + 0.2 * pr
        cross[:] = 0.8 * cross + 0.2 * (spec_b * np.conj(spec_r))
        coh = (np.abs(cross) ** 2) / (py * px + 1e-12)
        ratio = pb / (px + 1e-12)
        # Высокая похожесть — это музыка. Речь похожесть роняет, и оценку эха
        # в этот момент не поднимаем, чтобы не выесть слово.
        echo_like = (coh > 0.72) & (px > 1e-10)
        beta[echo_like] = 0.95 * beta[echo_like] + 0.05 * np.minimum(ratio[echo_like], 4.0)
        residual = beta * px
        power_gain = (py - over * residual) / (py + 1e-8)
        gain = np.sqrt(np.clip(power_gain, floor * floor, 1.0)).astype(np.float32)
        gain *= voice_band
        voice_m = float(np.sum(pb * voice_band)) + 1e-12
        voice_r = float(np.sum(pr * voice_band)) + 1e-12
        gain *= np.float32(_band_gain(ratios, voice_m, voice_r, floor))
        restored = np.fft.irfft(spec_b * gain, n=nfft).astype(np.float32)
        out[start:start + nfft] += restored * window
        weight[start:start + nfft] += window * window
    weight = np.maximum(weight[:n], 1e-3)
    return (out[:n] / weight).astype(np.float32)


class PostFilter:
    """Тот же постфильтр, кадр за кадром. На вход и выход — 16 кГц.

    Готовый кусок короче входа, пока не набралось 128 отсчётов. Длина за
    секунду сходится: остаток дописывается следующим кадром.
    """

    def __init__(self, over: float = 1.0, floor: float = 0.126):
        self.over = float(over)
        self.floor = float(floor)
        self.nfft = 512
        self.hop = 128
        self.window = np.hanning(self.nfft).astype(np.float32)
        freq = np.fft.rfftfreq(self.nfft, 1.0 / 16000.0)
        self.voice = ((freq >= 140.0) & (freq <= 4000.0)).astype(np.float32)
        bins = self.nfft // 2 + 1
        self.beta = np.full(bins, 1e-3, np.float32)
        self.py = np.zeros(bins, np.float32)
        self.px = np.zeros(bins, np.float32)
        self.cross = np.zeros(bins, np.complex64)
        self.buf_b = np.zeros(self.nfft, np.float32)
        self.buf_r = np.zeros(self.nfft, np.float32)
        self.acc = np.zeros(self.nfft, np.float32)
        self.wsum = np.zeros(self.nfft, np.float32)
        self.hold_b = np.zeros(0, np.float32)
        self.hold_r = np.zeros(0, np.float32)
        self._ratios: deque[float] = deque(maxlen=200)

    def reset(self) -> None:
        """Собирает фильтр заново с теми же запасом и полом."""
        self.__init__(self.over, self.floor)

    def feed(self, beam: np.ndarray, ref: np.ndarray) -> np.ndarray:
        """Чистит очередной кусок луча опорой и отдаёт готовые отрезки по 128 отсчётов."""
        beam = np.asarray(beam, np.float32).reshape(-1)
        ref = np.asarray(ref, np.float32).reshape(-1)
        n = len(beam)
        if n == 0:
            return beam
        if len(ref) < n:
            ref = np.pad(ref, (n - len(ref), 0))
        ref = ref[:n]
        self.hold_b = np.concatenate([self.hold_b, beam])
        self.hold_r = np.concatenate([self.hold_r, ref])
        parts = []
        hop = self.hop
        while len(self.hold_b) >= hop:
            parts.append(self._hop(self.hold_b[:hop], self.hold_r[:hop]))
            self.hold_b = self.hold_b[hop:]
            self.hold_r = self.hold_r[hop:]
        if not parts:
            return np.zeros(0, np.float32)
        return np.concatenate(parts)

    def _hop(self, chunk_b: np.ndarray, chunk_r: np.ndarray) -> np.ndarray:
        hop, nfft = self.hop, self.nfft
        self.buf_b[:-hop] = self.buf_b[hop:]
        self.buf_r[:-hop] = self.buf_r[hop:]
        self.buf_b[-hop:] = chunk_b
        self.buf_r[-hop:] = chunk_r
        spec_b = np.fft.rfft(self.buf_b * self.window)
        spec_r = np.fft.rfft(self.buf_r * self.window)
        if float(np.dot(self.buf_r, self.buf_r)) < 1e-6 * nfft:
            gain = self.voice
        else:
            pb = (np.abs(spec_b) ** 2).astype(np.float32)
            pr = (np.abs(spec_r) ** 2).astype(np.float32)
            self.py[:] = 0.8 * self.py + 0.2 * pb
            self.px[:] = 0.8 * self.px + 0.2 * pr
            self.cross[:] = 0.8 * self.cross + 0.2 * (spec_b * np.conj(spec_r))
            coh = (np.abs(self.cross) ** 2) / (self.py * self.px + 1e-12)
            ratio = pb / (self.px + 1e-12)
            echo_like = (coh > 0.72) & (self.px > 1e-10)
            self.beta[echo_like] = (
                0.95 * self.beta[echo_like] + 0.05 * np.minimum(ratio[echo_like], 4.0)
            )
            residual = self.beta * self.px
            power = (self.py - self.over * residual) / (self.py + 1e-8)
            gain = np.sqrt(np.clip(power, self.floor * self.floor, 1.0)).astype(np.float32)
            gain = gain * self.voice
            voice_m = float(np.sum(pb * self.voice)) + 1e-12
            voice_r = float(np.sum(pr * self.voice)) + 1e-12
            gain = gain * np.float32(_band_gain(self._ratios, voice_m, voice_r, self.floor))
        restored = np.fft.irfft(spec_b * gain, n=nfft).astype(np.float32) * self.window
        self.acc += restored
        self.wsum += self.window * self.window
        ready = (self.acc[:hop] / np.maximum(self.wsum[:hop], 1e-3)).astype(np.float32)
        self.acc[:-hop] = self.acc[hop:]
        self.acc[-hop:] = 0.0
        self.wsum[:-hop] = self.wsum[hop:]
        self.wsum[-hop:] = 0.0
        return ready


def _das(residual: np.ndarray, angles: tuple[int, ...]) -> list[np.ndarray]:
    pos = positions(4)
    n = len(residual)
    grid = np.arange(n)
    out = []
    for azimuth in angles:
        radians = np.deg2rad(azimuth)
        delay = -(pos[:, 0] * np.cos(radians) + pos[:, 1] * np.sin(radians)) / SPEED * CAPTURE_RATE
        delay = delay.max() - delay
        acc = np.zeros(n, np.float32)
        for channel in range(4):
            acc += np.interp(grid - delay[channel], grid, residual[:, channel], left=0.0, right=0.0)
        out.append(acc * np.float32(0.25))
    return out


def _mvdr_weights(noise: np.ndarray, angles: tuple[int, ...]) -> np.ndarray:
    """Веса (лучи, бины, каналы). Ковариация — музыка до слова."""
    noise = np.asarray(noise, np.float32)
    nfft, hop = 512, 256
    window = np.hanning(nfft).astype(np.float32)
    frames = 1 + max(0, (len(noise) - nfft) // hop)
    if frames < 8:
        return np.zeros((0, 0, 0), np.complex64)
    index = np.arange(nfft)[None, :] + np.arange(frames)[:, None] * hop
    spec = np.empty((4, frames, nfft // 2 + 1), np.complex64)
    for channel in range(4):
        spec[channel] = np.fft.rfft(noise[:, channel][index] * window, axis=1)
    observed = np.transpose(spec, (1, 2, 0))
    cov = np.einsum("fbc,fbd->bcd", observed, np.conj(observed)) / frames
    eye = np.eye(4, dtype=np.complex64)
    trace = np.trace(cov, axis1=1, axis2=2).real
    cov = cov + (0.05 * trace / 4.0)[:, None, None] * eye
    inverse = np.linalg.inv(cov)
    pos = positions(4)
    freq = np.fft.rfftfreq(nfft, 1.0 / CAPTURE_RATE)
    weights = np.empty((len(angles), nfft // 2 + 1, 4), np.complex64)
    for beam, azimuth in enumerate(angles):
        radians = np.deg2rad(azimuth)
        delay = -(pos[:, 0] * np.cos(radians) + pos[:, 1] * np.sin(radians)) / SPEED * CAPTURE_RATE
        delay = delay.max() - delay
        phase = -2.0 * np.pi * freq[:, None] * delay[None, :]
        steer = np.exp(1j * phase).astype(np.complex64)
        solved = np.einsum("bij,bj->bi", inverse, steer)
        denom = np.einsum("bi,bi->b", np.conj(steer), solved) + 1e-12
        weights[beam] = solved / denom[:, None]
    return weights


def _apply_weights(residual: np.ndarray, weights: np.ndarray) -> list[np.ndarray]:
    nfft, hop = 512, 256
    window = (0.5 - 0.5 * np.cos(2.0 * np.pi * np.arange(nfft) / (nfft - 1))).astype(np.float32)
    beams = weights.shape[0]
    hist = np.zeros((4, nfft), np.float32)
    acc = np.zeros((beams, nfft), np.float32)
    wsum = np.zeros(nfft, np.float32)
    out = np.zeros((beams, len(residual)), np.float32)
    pos = 0
    bins = weights.shape[1]
    while pos + hop <= len(residual):
        hist[:, : nfft - hop] = hist[:, hop:]
        hist[:, nfft - hop:] = residual[pos:pos + hop].T
        spec = np.fft.fft(hist * window, axis=1).astype(np.complex64)
        folded = np.einsum("bkc,ck->bk", np.conj(weights), spec[:, :bins])
        full = np.zeros((beams, nfft), np.complex64)
        full[:, :bins] = folded
        full[:, bins - 1] = full[:, bins - 1].real
        for k in range(1, bins - 1):
            full[:, nfft - k] = np.conj(full[:, k])
        block = np.fft.ifft(full, axis=1).real.astype(np.float32) * window
        acc += block
        wsum += window * window
        out[:, pos:pos + hop] = acc[:, :hop] / np.maximum(wsum[:hop], 1.0e-3)
        acc[:, : nfft - hop] = acc[:, hop:]
        acc[:, nfft - hop:] = 0.0
        wsum[: nfft - hop] = wsum[hop:]
        wsum[nfft - hop:] = 0.0
        pos += hop
    return [out[i] for i in range(beams)]


def _pcm(cleaned: np.ndarray) -> np.ndarray:
    peak = float(np.percentile(np.abs(cleaned), 99.5)) if len(cleaned) else 0.0
    gain = min(12.0, 0.35 / (peak + 1.0e-5))
    return np.clip(cleaned * gain * 32767.0, -32767, 32767).astype(np.int16)


def refine_second(mics: np.ndarray, ref: np.ndarray, noise: np.ndarray | None, score_fn, echo_deg=None):
    """Возвращает (оценка, азимут в градусах, pcm int16). pcm is None, если секунда пустая."""
    mics = np.asarray(mics, np.float32)
    ref = np.asarray(ref, np.float32).reshape(-1)
    angles = look_angles(echo_deg)
    if mics.ndim != 2 or mics.shape[1] != 4 or len(mics) < 4000:
        return 0.0, angles[0], None
    weights = None
    if noise is not None and len(noise) >= CAPTURE_RATE // 2:
        weights = _mvdr_weights(np.asarray(noise, np.float32), angles)
        if weights.size == 0:
            weights = None
    if weights is None:
        beams = _das(mics, angles)
    else:
        beams = _apply_weights(mics, weights)
    ref16 = decimate_block(ref[:len(mics)])
    best = 0.0
    azimuth = angles[0]
    pcm = None
    for index, beam in enumerate(beams):
        mic16 = decimate_block(beam)
        n = min(len(mic16), len(ref16))
        if n < 1600:
            continue
        aligned, _, _ = align_reference(mic16[:n], ref16[:n])
        cleaned = classical_res(mic16[:n], aligned)
        clip = _pcm(cleaned)
        score = float(score_fn(clip))
        if score > best:
            best = score
            azimuth = angles[index]
            pcm = clip
    return best, azimuth, pcm
