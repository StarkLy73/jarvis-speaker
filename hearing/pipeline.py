"""Слух колонки: широкие лучи, кодовое слово, проверка сдвигами, слежение.

Наружу уходит моно 16 кГц. Четыре канала и направление остаются внутри.
Конец разговора, длинная пауза или неудачная проверка отпускают луч.

Отладочные светодиоды включены по умолчанию и гасятся одним флагом leds=False.
"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass

import numpy as np

from .confirm import POST_MS, confirm_pcm
from .doa import analysis_block, delay_and_sum, delay_and_sum_fast, estimate
from .dsp import (
    CAPTURE_RATE,
    OUT_RATE,
    ChanRing,
    CommonHPF,
    LinearPhaseDecimator,
    MonoNorm,
    decimate_block,
    pcm16,
)
from .geom import angle_diff, arrival_delays, beam_angles, positions
from .leds import DebugRing
from .wake import LoudWake, WakeWord

log = logging.getLogger("hearing")

PAUSE_S = 8.0
BEAM_HALF = math.radians(32.0)
TRACK_GATE = math.radians(40.0)


@dataclass
class Step:
    """Один входной кадр.

    phrase — вся фраза с кодовым словом, один раз, когда проверка прошла.
    live — следующие кадры моно 16 кГц, пока луч держится за сказавшего.
    """

    mode: str
    azimuth: float | None = None
    phrase: np.ndarray | None = None
    live: np.ndarray | None = None
    scores: tuple = ()
    rejected: bool = False
    word: str = ""


class _Speech:
    """Тишина сектор не двигает. Порог — над своим недавним полом, как на плате."""

    def __init__(self):
        self.noise = None

    def voiced(self, rms: float) -> bool:
        rms = float(rms)
        if self.noise is None:
            self.noise = max(rms, 1e-8)
            return False
        if rms < self.noise * 2.5:
            self.noise = 0.7 * self.noise + 0.3 * rms
        return rms > self.noise * 4.0 and rms > 1e-4

    def reset(self):
        self.noise = None


def _rms(x: np.ndarray) -> float:
    x = np.asarray(x, np.float64).reshape(-1)
    if not len(x):
        return 0.0
    return math.sqrt(float(np.dot(x, x)) / len(x))


class Hearing:
    def __init__(self, detector=None, leds: bool = True, model_dir=None,
                 names=None, loud: bool = False, pause_s: float = PAUSE_S,
                 threshold: float = 0.5, patience: int = 1):
        if detector is not None:
            self.detector = detector
        elif loud:
            self.detector = LoudWake()
        else:
            self.detector = WakeWord(model_dir, names, threshold, patience)
        self.leds_on = bool(leds)
        self.ring_hw = DebugRing(enabled=self.leds_on)
        self.pause_s = float(pause_s)
        self.channels = 4
        self.capture_rate = CAPTURE_RATE
        self.proc_rate = CAPTURE_RATE
        self.pos = positions(self.channels)
        self.angles = beam_angles()
        self._geom48 = [arrival_delays(self.pos, float(a), self.capture_rate) for a in self.angles]
        self.hpf = CommonHPF(self.capture_rate, self.channels)
        self.ring = ChanRing(self.channels, self.capture_rate * 8)
        self.decim = LinearPhaseDecimator()
        self.norm = MonoNorm()
        self.mode = "listen"
        self.delays = np.zeros(self.channels, np.float64)
        self.azimuth = None
        self.beam = 0
        self.ema = None
        self._post_need = 0
        self._got_after = 0
        self._track_fill = 0
        self._last_voice = 0.0
        self._wake_until = 0.0
        self.speech = _Speech()
        self.word = ""
        if self.leds_on:
            self.ring_hw.show_listen()

    def close(self):
        self.ring_hw.close()

    def release(self):
        """Конец разговора: широкий обзор, кольцо снова просто слушает."""
        self.mode = "listen"
        self.azimuth = None
        self.ema = None
        self.delays = np.zeros(self.channels, np.float64)
        self._got_after = 0
        self._track_fill = 0
        self._wake_until = 0.0
        self.speech.reset()
        self.norm.gain_db = 0.0
        try:
            self.detector.reset()
        except Exception:
            log.exception("сброс детектора")
        if self.leds_on:
            self.ring_hw.show_listen()
        log.info("Луч отпущен")

    def push(self, mics, ref=None, playing: bool = False) -> Step:
        """Кадр (отсчёты, 4) float −1..1 или int32 S32_LE. Всегда 48 кГц, без эха."""
        del ref, playing
        x = self._float(mics)
        if x.ndim != 2 or x.shape[1] != self.channels or len(x) == 0:
            return Step(self.mode, self.azimuth)
        x = self.hpf(x)
        self.ring.write(x)
        if self.mode == "listen":
            return self._listen(x)
        if self.mode == "confirm":
            return self._confirm(x)
        return self._track(x)

    def _float(self, mics) -> np.ndarray:
        x = np.asarray(mics)
        if x.dtype == np.int32 or x.dtype == np.int64:
            x = (x >> 12).astype(np.float32) / np.float32(524288.0)
        else:
            x = x.astype(np.float32)
        if x.ndim == 1:
            x = x.reshape(-1, self.channels)
        return x

    def _geom(self):
        scale = float(self.proc_rate) / float(self.capture_rate)
        return [g * scale for g in self._geom48]

    def _mono(self, delays, n: int) -> np.ndarray:
        block = self.ring.latest(int(n) + 64)
        if len(block) == 0:
            return np.zeros(0, np.float32)
        y = delay_and_sum(block, delays)
        if len(y) <= n:
            return y
        return y[-n:]

    def _to16(self, mono: np.ndarray, streaming: bool) -> np.ndarray:
        if self.proc_rate != OUT_RATE:
            if streaming:
                mono = self.decim.feed(mono)
            else:
                mono = decimate_block(mono)
        if streaming:
            return self.norm.apply(mono)
        return self.norm.once(mono)

    def _listen(self, x: np.ndarray) -> Step:
        energies = []
        n = len(x)
        for geom in self._geom():
            delays = geom - geom[0]
            y = delay_and_sum_fast(x, delays)
            energies.append(float(np.dot(y, y)))
        e = np.asarray(energies, np.float64)
        self.ema = e if self.ema is None else 0.8 * self.ema + 0.2 * e
        self.beam = int(np.argmax(self.ema))
        geom = self._geom()[self.beam]
        self.delays = np.asarray(geom - geom[0], np.float64)
        self.azimuth = float(self.angles[self.beam])
        mono = self._mono(self.delays, n)
        self.speech.voiced(_rms(mono))
        heard = self._feed_wake(mono)
        if not heard:
            if self.leds_on:
                self.ring_hw.show_listen()
            return Step("listen", self.azimuth)
        self._lock_on_word()
        return Step("confirm", self.azimuth, word=self.word)

    def _feed_wake(self, mono: np.ndarray) -> bool:
        out = self._to16(mono, streaming=True)
        if len(out) == 0:
            return False
        try:
            return bool(self.detector.feed(pcm16(out)))
        except Exception:
            log.exception("детектор")
            return False

    def _lock_on_word(self):
        window = self.ring.latest(analysis_block(self.proc_rate) * 2)
        delays, sharp, az = estimate(window, self.proc_rate)
        beam_az = float(self.angles[self.beam])
        if sharp and az is not None and angle_diff(az, beam_az) <= BEAM_HALF:
            self.delays = np.asarray(delays, np.float64)
            self.azimuth = float(az)
            log.info("Направление слова: %.0f° (уточнено внутри луча)", math.degrees(az) % 360.0)
        else:
            self.azimuth = beam_az
            log.info("Направление слова: широкий луч %.0f°", math.degrees(beam_az) % 360.0)
        self.mode = "confirm"
        self.word = getattr(self.detector, "word", "") or ""
        self._got_after = 0
        self._post_need = int(POST_MS * self.proc_rate / 1000)
        self._wake_until = time.monotonic() + 1.0
        if self.leds_on:
            self.ring_hw.show_wake(self.angles, self.ema if self.ema is not None else [])
        log.info("Кодовое слово «%s»: держу луч, проверяю сдвиги 0/+40/+80 мс", self.word)

    def _confirm(self, x: np.ndarray) -> Step:
        self._got_after += len(x)
        if self._got_after < self._post_need:
            return Step("confirm", self.azimuth, word=self.word)
        look = int(getattr(self.detector, "model_window_samples")() * self.proc_rate / OUT_RATE)
        total = look + self._got_after
        block = self.ring.latest(total)
        mono = delay_and_sum(block, self.delays)
        leveled = self._to16(mono, streaming=False)
        pcm = pcm16(leveled)
        thr = float(self.detector.threshold(self.word) if self.word else self.detector.threshold())
        try:
            ok, scores = confirm_pcm(pcm, self.detector.score_pcm, thr)
        except Exception:
            log.exception("проверка сдвигов")
            ok, scores = False, []
        if not ok:
            log.info("Кодовое слово не подтвердилось: %s", ", ".join(f"{s:.2f}" for s in scores))
            self.release()
            return Step("listen", scores=tuple(scores), rejected=True, word=self.word)
        log.info("Кодовое слово подтверждено: %s", ", ".join(f"{s:.2f}" for s in scores))
        self.mode = "track"
        self._track_fill = 0
        self._last_voice = time.monotonic()
        self.decim.reset()
        self._paint_track()
        return Step("track", self.azimuth, phrase=pcm, scores=tuple(scores), word=self.word)

    def _track(self, x: np.ndarray) -> Step:
        mono = self._mono(self.delays, len(x))
        voiced = self.speech.voiced(_rms(mono))
        now = time.monotonic()
        if voiced:
            self._last_voice = now
            self._follow(mono)
        elif self._pause_elapsed(now):
            return self._release_pause()
        live = pcm16(self._to16(mono, streaming=True))
        self._paint_track()
        if len(live) == 0:
            live = None
        return Step("track", self.azimuth, live=live, word=self.word)

    def _follow(self, mono: np.ndarray):
        self._track_fill += len(mono)
        need = analysis_block(self.proc_rate) * 2
        if self._track_fill < need:
            return
        self._track_fill = 0
        delays, sharp, az = estimate(self.ring.latest(need), self.proc_rate)
        if not sharp or az is None:
            return
        if self.azimuth is not None and angle_diff(az, self.azimuth) > TRACK_GATE:
            return
        self.delays = np.asarray(delays, np.float64)
        self.azimuth = float(az)

    def on_idle(self):
        """Пауза по часам, даже если микрофон завис и новых кадров нет."""
        if self._pause_elapsed():
            self._release_pause()

    def _pause_elapsed(self, now: float | None = None) -> bool:
        if self.mode != "track":
            return False
        now = time.monotonic() if now is None else now
        return now - self._last_voice >= self.pause_s

    def _release_pause(self) -> Step:
        log.info("Длинная пауза, отпускаю луч")
        self.release()
        return Step("listen", rejected=False)

    def _paint_track(self):
        if not self.leds_on:
            return
        if time.monotonic() < self._wake_until:
            return
        self.ring_hw.show_track(self.azimuth if self.azimuth is not None else 0.0)
