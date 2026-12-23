"""Слух колонки: широкие лучи, кодовое слово, проверка сдвигами, слежение.

Наружу уходит моно 16 кГц. Четыре канала и направление остаются внутри.
Конец разговора, длинная пауза или неудачная проверка отпускают луч.

Отладочные светодиоды включены по умолчанию и гасятся одним флагом leds=False.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass

import numpy as np

from .aec import MicBank
from .confirm import POST_MS
from .delay import RefAlign
from .doa import (
    TalkerSeek,
    analysis_block,
    band_energy,
    beam_speech,
    delay_and_sum,
    delay_and_sum_fast,
    estimate,
    external_energy,
)
from .dsp import (
    CAPTURE_RATE,
    OUT_RATE,
    ChanRing,
    CommonHPF,
    LinearPhaseDecimator,
    MonoNorm,
    WakeBoost,
    dbfs,
    decimate_block,
    pcm16,
)
from .geom import angle_diff, arrival_delays, beam_angles, positions
from .leds import DebugRing
from .refine import AFTER, LEARN, WINDOW, PostFilter, parse_scout, refine_second
from .trace import Trace, erle_db
from .vad import SpeechFinder
from .wake import LoudWake, WakeWord

log = logging.getLogger("hearing")

def crossed_scout(score: float, previous: float, scout: float) -> bool:
    """Один кадр выше порога слабого слова уже повод уточнять.

    Полное слово по-прежнему требует пять кадров подряд. Здесь хватает касания:
    один или два кадра выше обычного порога, либо оценка выше 0.1.
    """
    return float(score) >= float(scout) > float(previous)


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


class Hearing:
    """Ведёт кадр от микрофонов до моно: кодовое слово, проверка и слежение."""

    def __init__(self, detector=None, leds: bool = True, model_dir=None,
                 names=None, loud: bool = False, pause_s: float = PAUSE_S,
                 threshold: float = 0.5, patience: int = 1, scout: float = 0.1):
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
        self.speech = SpeechFinder()
        self._clean_used = False
        self._clean = np.zeros(0, np.float32)
        self._clean_raw = np.zeros(0, np.float32)
        self._clean_ref = None
        self._models_used = False
        self._models_audio = np.zeros(0, np.float32)
        self._models_floor = None
        self.word = ""
        self._echo = False
        self._last_voiced = False
        self._down = LinearPhaseDecimator()
        self._down_ref = LinearPhaseDecimator()
        self.echo_ring = ChanRing(self.channels, OUT_RATE * 8)
        self.raw_ring = ChanRing(self.channels, self.capture_rate * 4)
        self.ref_ring = ChanRing(1, self.capture_rate * 4)
        self.scout = parse_scout(scout)
        self._scout_score = 0.0
        self._hint = 0.0
        self._refine_left = 0
        self._refine_since = 0.0
        self.bank = MicBank(self.channels, OUT_RATE)
        self.align = RefAlign(OUT_RATE)
        self.wake_boost = WakeBoost()
        self.post = PostFilter()
        self._wake_ref = None
        self._echo_deg = None
        self._echo_i = None
        self._beam_state = {}
        self._beam_c = 0.0
        self.seek = TalkerSeek()
        self._side_hold = None
        self._echo_n = 0
        self._erle_hold = 0.0
        self._good_lag = None
        self._probe_down = LinearPhaseDecimator()
        self.ear_mic = b""
        self.ear_heard = b""
        self.ear_live = b""
        self._listen_prev = None
        self._listen_db = None
        self._listen_edge = None
        self.trace = Trace()
        self._traced_step = 0
        self._trace_at = 0.0
        self._hit_t0 = 0.0
        self._hit_at = 0.0
        self._beam_deg = None
        self._drop_asked = False
        self._refine_gen = 0
        self._refine_holder = None
        self._refine_worker = None
        self._det_lock = threading.Lock()
        self._adapt_skip = 0
        self._erle_bad = 0
        self._erle_live = None
        self._wake_db = None
        self._wake_hold = 0.0
        self._wake_ref_e = 1e-9
        self._wake_sig_e = 1e-9
        if self.leds_on:
            self.ring_hw.show_listen()

    def close(self):
        """Гасит кольцо и закрывает его."""
        self.ring_hw.close()

    def release(self):
        """Конец разговора: широкий обзор, кольцо снова просто слушает."""
        self._refine_gen += 1
        self.mode = "listen"
        self.azimuth = None
        self.ema = None
        self.delays = np.zeros(self.channels, np.float64)
        self._got_after = 0
        self._track_fill = 0
        self._wake_until = 0.0
        self.speech.reset()
        self.norm.gain_db = 0.0
        self._listen_prev = None
        try:
            with self._det_lock:
                self.detector.reset()
        except Exception:
            log.exception("сброс детектора")
        self._traced_step = 0
        if self.leds_on:
            self.ring_hw.show_listen()
        log.info("Луч отпущен")

    def ask_release(self) -> None:
        """Колонка закрыла диалог. Луч отпустит звуковой поток, не этот вызов."""
        self._drop_asked = True

    def _take_release(self) -> bool:
        if not self._drop_asked:
            return False
        self._drop_asked = False
        if self.mode == "listen":
            return False
        log.info("Колонка закончила диалог, отпускаю луч")
        self.release()
        return True

    def push(self, mics, ref=None, playing: bool = False) -> Step:
        """Кадр (отсчёты, 4), захват всегда 48 кГц.

        Колонка молчит — этот тракт, 48 кГц, без эха.
        Из колонки идёт звук — четыре канала на 16 кГц, затем эхо, затем направление.
        Проверка и уточнение доигрывают в том тракте, где начались.
        Когда слово уже принято и динамик замолчал, слежение переходит на 48 кГц.
        Ответ или музыка после этого снова включают эхо, веса комнаты те же.
        """
        if self._take_release():
            return Step("listen", rejected=False)
        x = self._float(mics)
        if x.ndim != 2 or x.shape[1] != self.channels or len(x) == 0:
            return Step(self.mode, self.azimuth)
        want = bool(playing) or ref is not None
        if self.mode == "listen" and want != self._echo:
            self._switch(want)
        elif not self._echo and want:
            self._resume_echo()
        elif self.mode == "track" and self._echo and not want:
            self._hear_quiet()
        if self._echo:
            return self._push_echo(x, ref)
        return self._push_quiet(x)

    def _hear_quiet(self) -> None:
        """Слово уже держит направление. Музыки нет — человек слышен на 48 кГц, луч дальше уточняется."""
        scale = float(self.capture_rate) / float(self.proc_rate or OUT_RATE)
        self.delays = np.asarray(self.delays, np.float64) * scale
        az = self.azimuth
        word = self.word
        self._echo = False
        self.proc_rate = self.capture_rate
        self.ema = None
        self._last_voiced = False
        self.speech.reset()
        self.decim.reset()
        self._down.reset()
        self._down_ref.reset()
        self.bank.park()
        self.wake_boost.level = -80.0
        self.wake_boost.gain_db = 0.0
        self._echo_n = 0
        self._erle_hold = 4.0 if self._good_lag is not None else 0.0
        self._probe_down.reset()
        self.ring.n = 0
        self.ring.i = 0
        self.azimuth = az
        self.word = word
        self.mode = "track"
        where = "в прежнем луче" if az is None else f"{math.degrees(az) % 360:.0f}°"
        log.info("Музыка замолчала, слушаю человека %s на 48 кГц", where)

    def _resume_echo(self) -> None:
        """Динамик снова звучит после слова. Комната уже выучена, задержку не ищем заново."""
        if self.proc_rate != OUT_RATE:
            scale = float(OUT_RATE) / float(self.proc_rate or self.capture_rate)
            self.delays = np.asarray(self.delays, np.float64) * scale
        az = self.azimuth
        word = self.word
        mode = self.mode
        self._echo = True
        self.proc_rate = OUT_RATE
        self._down.reset()
        self._down_ref.reset()
        self.align.resume()
        self.seek.reset()
        self._side_hold = None
        self.echo_ring.n = 0
        self.echo_ring.i = 0
        self._echo_n = 0
        self._erle_hold = 4.0 if self._good_lag is not None else 0.0
        self.azimuth = az
        self.word = word
        self.mode = mode
        where = "в прежнем луче" if az is None else f"{math.degrees(az) % 360:.0f}°"
        log.info("Снова звук, эхо с прежними весами, человек %s", where)

    def _switch(self, echo: bool) -> None:
        if self._echo and not echo:
            self.trace.note_erle(None)
            self.trace.note_wake(None)
            self._wake_db = None
            self._wake_hold = 0.0
            self._wake_ref_e = 1e-9
            self._wake_sig_e = 1e-9
        self._echo = bool(echo)
        self.proc_rate = OUT_RATE if self._echo else CAPTURE_RATE
        self.ema = None
        self._last_voiced = False
        self.speech.reset()
        self.decim.reset()
        self._down.reset()
        self._down_ref.reset()
        self.seek.reset()
        self._side_hold = None
        if echo:
            self.align.resume()
        else:
            self.bank.park()
        self.bank.drop_room()
        self.wake_boost.level = -80.0
        self.wake_boost.gain_db = 0.0
        self._echo_n = 0
        self._erle_hold = 0.0
        self._erle_live = None
        self._erle_bad = 0
        self._adapt_skip = 0
        self._good_lag = None
        self._refine_gen += 1
        self._refine_worker = None
        self._refine_holder = None
        self._probe_down.reset()
        self.raw_ring.n = 0
        self.raw_ring.i = 0
        self.ref_ring.n = 0
        self.ref_ring.i = 0
        self._refine_left = 0
        if self.mode == "refine":
            self.mode = "listen"
        if self._echo:
            self.echo_ring.n = 0
            self.echo_ring.i = 0
        else:
            self.ring.n = 0
            self.ring.i = 0
        try:
            with self._det_lock:
                self.detector.reset()
        except Exception:
            log.exception("сброс детектора")
        self._traced_step = 0
        log.info("Слух: %s", "эхо, микрофоны 16 кГц" if self._echo else "тишина, микрофоны 48 кГц")

    def _push_quiet(self, x: np.ndarray) -> Step:
        self._trace_live()
        x = self.hpf(x)
        self.ear_mic = pcm16(self._probe_down.feed(x.mean(axis=1))).tobytes()
        self.ear_heard = self.ear_mic
        self.ring.write(x)
        if self.mode == "listen":
            return self._listen(x)
        if self.mode == "confirm":
            return self._confirm(x)
        return self._track(x)

    def _push_echo(self, x: np.ndarray, ref) -> Step:
        self._trace_live()
        x = self.hpf(x)
        ref_a = self._fit_ref(ref, len(x))
        self.raw_ring.write(x)
        self.ref_ring.write(ref_a.reshape(-1, 1))
        low = self._down.feed(x)
        low_ref = self._down_ref.feed(ref_a)
        n = min(len(low), len(low_ref))
        if n == 0:
            step = self._refine_step(len(x))
            if step is not None:
                return step
            return Step(self.mode, self.azimuth, word=self.word)
        low = low[-n:]
        low_ref = low_ref[-n:]
        self.ear_mic = pcm16(low.mean(axis=1)).tobytes()
        ch = int(np.argmax(np.sum(low * low, axis=0)))
        # Пока вычитание держится, задержку не ищем: ложный пик на музыке
        # сдвигал опору, фильтр вычитал не тот звук и кривая падала в ноль.
        # Голос поверх уже снятого эха тоже не двигает задержку.
        if self._adapt_skip > 0:
            self._erle_bad = 0
        elif self._erle_live is not None and self._erle_live < 2.0:
            self._erle_bad += 1
        else:
            self._erle_bad = 0
        # Хорошая задержка не прыгает от короткой просадки. За эту секунду
        # фильтр успевает вернуть запомненную комнату, и кривая не остаётся у нуля.
        held = self._erle_hold > 3.0 or (self._good_lag is not None and self._erle_bad < 50)
        if not held and self.align.ready:
            for flt in self.bank.filters:
                if flt.double_talk and flt.Smic > 4.0 * flt.Sout:
                    held = True
                    break
        aligned, jumped = self.align.feed(low_ref, low[:, ch], freeze=held)
        low_d = self.align.delay_mics(low)
        if jumped:
            same = self._good_lag is not None and int(self.align.lag) == int(self._good_lag)
            self.bank.forget_reference()
            if not same:
                self.bank.drop_room()
                self._good_lag = None
                self._erle_hold = 0.0
            log.info(
                "Эхо: задержка динамика %d мс",
                int(self.align.lag * 1000 / OUT_RATE),
            )
        # Пока задержка не найдена, фильтр вычитал бы не тот кусок.
        # Двойной разговор останавливает шаг сам. Тишина опоры шаг тоже останавливает.
        adapt = self._adapt_skip <= 0
        if self._adapt_skip > 0:
            self._adapt_skip = max(0, self._adapt_skip - n)
        if self.align.ready:
            clean = self.bank.process(low_d, aligned, adapt=adapt)
        else:
            clean = low
        talk = any(flt.double_talk for flt in self.bank.filters)
        db = erle_db(self.bank) if self.align.ready else None
        if db is not None:
            self._erle_live = db
        if db is not None and not talk:
            if self._erle_hold <= 0.0:
                self._erle_hold = db
            else:
                self._erle_hold += 0.02 * (db - self._erle_hold)
        if self._erle_hold > 4.0 and self.align.ready and self.align.lag is not None:
            self._good_lag = int(self.align.lag)
        if getattr(self.bank, "recovered", False):
            log.info(
                "Эхо просело в ноль, вернул выученную комнату, задержка %d мс",
                int((self.align.lag or 0) * 1000 / OUT_RATE),
            )
        self._echo_n += 1
        if self._echo_n % 5 == 0 and self.align.ready:
            db = erle_db(self.bank)
            if db is not None:
                self.trace.note_erle(db)
        if self._echo_n % 100 == 0:
            mic_db = dbfs(low[:, ch])
            out_db = dbfs(clean[:, ch])
            if self.align.ready:
                if self.azimuth is None:
                    where = "круг"
                else:
                    where = f"{math.degrees(self.azimuth) % 360:.0f}°"
                    if self.seek.holding:
                        where += " держу"
                driver = "—" if self._echo_deg is None else f"{self._echo_deg:.0f}°"
                wake = "—" if self._wake_db is None else f"{self._wake_db:.1f} дБ"
                log.info(
                    "Эхо: задержка %d мс, фильтр %.1f дБ, детектор тише опоры на %s%s, "
                    "луч %s, динамик %s, похожесть %.2f, детектору +%.0f дБ, "
                    "речь %.2f, опора %.2f%s",
                    int(self.align.lag * 1000 / OUT_RATE),
                    mic_db - out_db,
                    wake,
                    ", двойной разговор" if talk else "",
                    where, driver, self._beam_c,
                    self.wake_boost.gain_db,
                    self.speech.p_mic, self.speech.p_ref,
                    ", свой голос" if self.speech.own else "",
                )
            else:
                log.info("Эхо: ещё ищу задержку динамика")
        self.proc_rate = OUT_RATE
        self.ear_heard = pcm16(clean.mean(axis=1)).tobytes()
        self._wake_ref = np.asarray(aligned, np.float32).reshape(-1)
        self.echo_ring.write(clean)
        saved = self.ring
        self.ring = self.echo_ring
        try:
            step = self._refine_step(len(x))
            if step is not None:
                return step
            if self.mode == "listen":
                return self._listen(clean, aligned, low)
            if self.mode == "confirm":
                return self._confirm(clean)
            return self._track(clean)
        finally:
            self.ring = saved

    def _fit_ref(self, ref, n: int) -> np.ndarray:
        if ref is None:
            return np.zeros(n, np.float32)
        got = np.asarray(ref, np.float32).reshape(-1)
        if len(got) == n:
            return got
        if len(got) > n:
            return got[-n:]
        out = np.zeros(n, np.float32)
        out[-len(got):] = got
        return out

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

    def _listen(self, x: np.ndarray, ref=None, raw=None) -> Step:
        n = len(x)
        ref_e = None
        if self._echo and ref is not None:
            coarse = self.seek.coarse
            _scores, echo_i = external_energy(
                x, raw, ref, coarse, self.proc_rate, self._echo_i, self._beam_state,
            )
            self._echo_i = echo_i
            if echo_i is None:
                self._echo_deg = None
            else:
                self._echo_deg = float(math.degrees(coarse[echo_i]) % 360.0)
            got = self._beam_state.get("c")
            if got is not None and echo_i is not None and len(got) > int(echo_i):
                self._beam_c = float(got[int(echo_i)])
            ref_e = band_energy(
                np.asarray(ref, np.float32).reshape(-1), self.proc_rate, 300.0, 3400.0,
            )
        angles = self.seek.probe_angles()
        e = beam_speech(x, angles, self.proc_rate)
        # Сначала речь на том луче, который уже стоит. Silero на круге
        # для голоса в комнате достаточен: по нему сразу выбирается сторона.
        mono = self._mono(self.delays, n)
        self._clean_used = False
        self._models_used = False
        self._last_voiced = self._hear_speech(mono)
        az = self.seek.step(
            angles, e, n, self.proc_rate, ref_e,
            speech=bool(self._last_voiced), require_speech=True,
        )
        self._side_hold = 0 if self.seek.holding else None
        if az is None:
            self.delays = np.zeros(self.channels, np.float64)
            self.azimuth = None
            self.beam = 0
        else:
            delay = arrival_delays(self.pos, float(az), self.proc_rate)
            self.delays = np.asarray(delay - delay[0], np.float64)
            self.azimuth = float(az)
            err = np.arctan2(np.sin(self.angles - self.azimuth), np.cos(self.angles - self.azimuth))
            self.beam = int(np.argmin(np.abs(err)))
        self._mark_aim()
        heard = self._feed_wake(mono)
        hint = float(getattr(self.detector, "live", 0.0) or 0.0)
        rose = self._echo and not heard and crossed_scout(hint, self._hint, self.scout)
        self._hint = hint
        if rose:
            if hasattr(self.detector, "score"):
                self.detector.score = hint
            self._begin_refine(hint)
            return Step("refine", self.azimuth, word=self.word, scores=(hint,))
        if not heard:
            if self.leds_on:
                self.ring_hw.show_listen()
            return Step("listen", self.azimuth)
        score = float(getattr(self.detector, "score", 0.0) or 0.0)
        gate = float(self.detector.threshold(self.word) if self.word else self.detector.threshold())
        if self._echo and score < gate:
            self._begin_refine(score)
            return Step("refine", self.azimuth, word=self.word, scores=(score,))
        self._lock_on_word()
        return Step("confirm", self.azimuth, word=self.word)

    def resync_after_gap(self) -> None:
        """Расчёт не успел за звуком, опора обогнала микрофон.

        Комнату и найденную задержку не забываем. Сбрасывается только спектр
        опоры внутри фильтра: старый кусок к новому звуку не клеится, и вычитание
        не уезжает в ноль. Пока хвост снова наберётся, шаг фильтра стоит.
        """
        if not self._echo:
            return
        self.bank.park()
        self.align.resume()
        self._adapt_skip = int(0.20 * OUT_RATE)
        self._erle_bad = 0

    def _refine_step(self, samples: int):
        """Кадр уточнения. None — сейчас не уточняем."""
        if self.mode != "refine":
            return None
        done = self._take_refine()
        if done is not None:
            return done
        if self._refine_worker is not None:
            return Step("refine", self.azimuth, word=self.word)
        self._refine_left -= int(samples)
        if self._refine_left > 0:
            return Step("refine", self.azimuth, word=self.word)
        return self._finish_refine()

    def _take_refine(self):
        holder = self._refine_holder
        if holder is None or "got" not in holder:
            return None
        score, deg, pcm, compute_s, gen = holder["got"]
        self._refine_holder = None
        self._refine_worker = None
        if gen != self._refine_gen or self.mode != "refine":
            return None
        return self._apply_refine(score, deg, pcm, compute_s)

    def _begin_refine(self, score: float) -> None:
        self.mode = "refine"
        self._scout_score = float(score)
        self._refine_left = AFTER
        self._refine_since = time.monotonic()
        self._stamp_hit()
        self.word = getattr(self.detector, "word", "") or ""
        log.info(
            "Слабое слово «%s»: оценка %.2f при пороге %.2f, уточняю секунду",
            self.word, self._scout_score, self.scout,
        )

    def _finish_refine(self) -> Step:
        """Снимает секунду и считает её рядом со звуком, не останавливая эхо.

        Раньше расчёт шёл в потоке микрофона. Опора за это время уезжала вперёд,
        после решения фильтр вычитал не ту музыку, и подавление падало в ноль.
        """
        block = self.raw_ring.latest(LEARN + WINDOW)
        ref = self.ref_ring.latest(LEARN + WINDOW)
        ref_m = ref[:, 0].copy() if len(ref) else np.zeros(0, np.float32)
        if len(block) > WINDOW:
            noise = block[:-WINDOW].copy()
            clip = block[-WINDOW:].copy()
            ref_clip = ref_m[-WINDOW:].copy()
        else:
            noise, clip, ref_clip = None, block.copy(), ref_m.copy()
        gen = self._refine_gen
        score_fn = self._score_clip
        echo_deg = self._echo_deg
        holder = {}
        self._refine_holder = holder

        def work():
            t_calc = time.monotonic()
            try:
                got = refine_second(clip, ref_clip, noise, score_fn, echo_deg)
            except Exception:
                log.exception("уточнение")
                got = (0.0, 0, None)
            holder["got"] = (got[0], got[1], got[2], time.monotonic() - t_calc, gen)

        worker = threading.Thread(target=work, name="refine", daemon=True)
        self._refine_worker = worker
        worker.start()
        return Step("refine", self.azimuth, word=self.word)

    def _apply_refine(self, score, deg, pcm, compute_s: float) -> Step:
        coarse = self._az_deg()
        accepted = pcm is not None and score > self._scout_score
        ev = self._note_decision(
            "refined" if accepted else "miss",
            score,
            None if pcm is None else deg,
            coarse,
            compute_s,
            self._scout_score,
        )
        log.info(
            "Уточнение: было %.2f, стало %.2f, луч %s°, от первого кадра %d мс "
            "(серия %d, хвост %d, расчёт %d)",
            self._scout_score, score, deg,
            ev["wait_ms"], ev["streak_ms"], ev["tail_ms"], ev["compute_ms"],
        )
        if not accepted:
            log.info("Слабое слово не уточнилось")
            self._abort_refine()
            return Step("listen", scores=(score,), rejected=True, word=self.word)
        azimuth = math.radians(float(deg))
        delays = arrival_delays(self.pos, azimuth, self.proc_rate)
        self.delays = np.asarray(delays - delays[0], np.float64)
        self.azimuth = azimuth
        self.seek.remember(azimuth)
        self.mode = "track"
        self._track_fill = 0
        self._last_voice = time.monotonic()
        self._wake_until = time.monotonic() + 1.0
        self._refine_left = 0
        if self.leds_on:
            self.ring_hw.show_wake(self.seek.coarse, self.seek.coarse_energy)
        self._paint_track()
        log.info("Слабое слово подтверждено уточнением, луч %d°", int(deg))
        return Step("track", self.azimuth, phrase=pcm, scores=(score,), word=self.word)

    def _abort_refine(self) -> None:
        self._refine_left = 0
        self._refine_worker = None
        self._refine_holder = None
        self.release()

    def _score_clip(self, pcm) -> float:
        fn = getattr(self.detector, "peak_score", None) or self.detector.score_pcm
        with self._det_lock:
            return float(fn(pcm))

    def _echo_clean(self, mono: np.ndarray):
        """Один проход постфильтра на кадр. Повтор в этом же кадре его не двигает.

        Возвращает (луч после фильтра, луч до фильтра, опора).
        """
        if self._clean_used:
            return self._clean, self._clean_raw, self._clean_ref
        raw = np.asarray(mono, np.float32).reshape(-1)
        ref = None if self._wake_ref is None else np.asarray(self._wake_ref, np.float32).reshape(-1)
        if ref is not None and len(raw):
            if len(ref) >= len(raw):
                ref = ref[-len(raw):]
            else:
                ref = np.pad(ref, (len(raw) - len(ref), 0))
            clean = self.post.feed(raw, ref)
            self._wake_against_ref(clean, ref)
        else:
            clean = raw
            ref = None
        self._clean = np.asarray(clean, np.float32).reshape(-1)
        self._clean_raw = raw
        self._clean_ref = ref
        self._clean_used = True
        return self._clean, self._clean_raw, self._clean_ref

    def _for_models(self, mono: np.ndarray) -> np.ndarray:
        """Один кадр после нормализации. Его слышат и Silero, и детектор слова.

        Повтор в этом же кадре отдаёт тот же массив: второй проход сдвинул бы усиление.
        Пока играет колонка, это остаток постфильтра, поднятый к уровню слова.
        В тишине — луч на 16 кГц после общего нормализатора.
        """
        if self._models_used:
            return self._models_audio
        if self._echo:
            heard_m, _, _ = self._echo_clean(mono)
            raised = self.wake_boost.apply(heard_m) if len(heard_m) else heard_m
            # Пока весь тракт ещё не приглушил музыку, модели её не слышат:
            # подъём до уровня слова принял бы остаток за речь.
            # Держим уже открытый тракт, когда слово на секунду делает кадр громче.
            live = erle_db(self.bank)
            talk = any(flt.double_talk for flt in self.bank.filters)
            linear_ok = self._erle_hold >= 6.0 and (talk or (live is not None and live >= 4.0))
            if not linear_ok and self._wake_hold < 20.0:
                out = np.zeros_like(heard_m)
                floor = None
            else:
                out = raised
                gate = float(self.detector.threshold(self.word) if self.word else self.detector.threshold())
                floor = min(self.scout, gate)
        else:
            out = self._to16(mono, streaming=True)
            floor = None
        out = np.asarray(out, np.float32).reshape(-1)
        if len(out):
            self.ear_heard = pcm16(out).tobytes()
        self._models_audio = out
        self._models_floor = floor
        self._models_used = True
        return out

    def _feed_wake(self, mono: np.ndarray) -> bool:
        out = self._for_models(mono)
        return self._detector_pcm(out, floor=self._models_floor)

    def _detector_pcm(self, out: np.ndarray, floor=None) -> bool:
        if len(out) == 0:
            return False
        pcm = pcm16(out)
        self.trace.note_wave(pcm)
        try:
            with self._det_lock:
                fired = bool(self.detector.feed(pcm, floor=floor))
        except Exception:
            log.exception("детектор")
            return False
        self._note_score()
        return fired

    def _lock_on_word(self):
        self._stamp_hit()
        self._beam_deg = self._az_deg()
        window = self.ring.latest(analysis_block(self.proc_rate) * 2)
        delays, sharp, az = estimate(window, self.proc_rate)
        beam_az = self.azimuth
        if sharp and az is not None and (beam_az is None or angle_diff(az, beam_az) <= BEAM_HALF):
            self.delays = np.asarray(delays, np.float64)
            self.azimuth = float(az)
            self.seek.remember(float(az))
            log.info("Направление слова: %.0f° (уточнено внутри луча)", math.degrees(az) % 360.0)
        elif beam_az is not None:
            self.azimuth = beam_az
            self.seek.remember(float(beam_az))
            log.info("Направление слова: луч %.0f°", math.degrees(beam_az) % 360.0)
        else:
            self.delays = np.zeros(self.channels, np.float64)
            log.info("Направление слова: круг, острый пик не нашёлся")
        self.mode = "confirm"
        self.word = getattr(self.detector, "word", "") or ""
        self._got_after = 0
        self._post_need = int(POST_MS * self.proc_rate / 1000)
        self._wake_until = time.monotonic() + 1.0
        if self.leds_on:
            self.ring_hw.show_wake(self.seek.coarse, self.seek.coarse_energy)
        n = len(getattr(self.detector, "hit_scores", ()) or ())
        log.info("Кодовое слово «%s»: %d кадра подряд, дослушиваю хвост %d мс",
                 self.word, n or 1, POST_MS)

    def _watch_score(self, x: np.ndarray) -> None:
        """В хвосте проверки модель считается дальше, новое слово здесь не открывается."""
        self._clean_used = False
        self._models_used = False
        self._feed_wake(self._mono(self.delays, len(x)))

    def _again(self, x: np.ndarray) -> bool:
        """Полное кодовое слово в уже открытом луче начинает слушание заново.

        После ответа колонка уже свободна, а луч ещё держится до длинной паузы.
        Детектор слово видит. Раньше ответ выбрасывался, и «слушаю» не включалось.
        Слабый всплеск поверх музыки текущую фразу не обрывает.
        """
        if not self._feed_wake(self._mono(self.delays, len(x))):
            return False
        return self._open_on_score()

    def _open_on_score(self) -> bool:
        score = float(getattr(self.detector, "score", 0.0) or 0.0)
        gate = float(self.detector.threshold(self.word) if self.word else self.detector.threshold())
        if score < gate:
            return False
        self._lock_on_word()
        return True

    def _confirm(self, x: np.ndarray) -> Step:
        self._mark_aim()
        self._watch_score(x)
        self._got_after += len(x)
        if self._got_after < self._post_need:
            return Step("confirm", self.azimuth, word=self.word)
        look = int(getattr(self.detector, "model_window_samples")() * self.proc_rate / OUT_RATE)
        total = look + self._got_after
        block = self.ring.latest(total)
        mono = delay_and_sum(block, self.delays)
        leveled = self._to16(mono, streaming=False)
        pcm = pcm16(leveled)
        scores = tuple(getattr(self.detector, "hit_scores", ()) or ())
        if not scores:
            scores = (float(getattr(self.detector, "score", 0.0) or 0.0),)
        ev = self._note_decision(
            "word", scores[-1] if scores else 0.0, self._az_deg(), self._beam_deg, 0.0, None, scores,
        )
        log.info("Кодовое слово «%s» принято %d кадрами подряд: %s, от первого кадра %d мс (серия %d, хвост %d)",
                 self.word, len(scores), ", ".join(f"{s:.2f}" for s in scores),
                 ev["wait_ms"], ev["streak_ms"], ev["tail_ms"])
        self.mode = "track"
        self._track_fill = 0
        self._last_voice = time.monotonic()
        self._listen_prev = None
        self.decim.reset()
        self._paint_track()
        return Step("track", self.azimuth, phrase=pcm, scores=tuple(scores), word=self.word)

    def _track(self, x: np.ndarray) -> Step:
        mono = self._mono(self.delays, len(x))
        self._clean_used = False
        self._models_used = False
        # В тишине кадр один раз уходит в 16 кГц и этот же кусок слышит детектор.
        # Второй проход тем же прореживателем брал хвост кадра за его начало,
        # и речь после кодового слова щёлкала каждые 20 мс.
        leveled = None
        if self._echo:
            opened = self._again(x)
        else:
            leveled = self._for_models(mono)
            opened = self._detector_pcm(leveled, floor=self._models_floor) and self._open_on_score()
        if opened:
            self._mark_aim()
            return Step("confirm", self.azimuth, word=self.word)
        voiced = self._hear_speech(mono)
        self._last_voiced = voiced
        self._mark_aim()
        now = time.monotonic()
        if voiced:
            self._last_voice = now
            self._follow(mono)
        elif self._pause_elapsed(now):
            return self._release_pause()
        if leveled is None:
            leveled = self._to16(mono, streaming=True)
        live = pcm16(leveled)
        self._note_listen(live)
        self._paint_track()
        if len(live) == 0:
            live = None
        return Step("track", self.azimuth, live=live, word=self.word)

    def _note_listen(self, live: np.ndarray) -> None:
        """Стык кадра, который уходит на сервер после пика. Отдельный звук не считается."""
        y = np.asarray(live, np.int16).reshape(-1)
        if len(y) < 8:
            return
        self.ear_live = y.tobytes()
        sample = y.astype(np.float32)
        inside = float(np.mean(np.abs(np.diff(sample))))
        if self._listen_prev is None:
            edge = 0.0
        else:
            edge = abs(float(sample[0]) - self._listen_prev)
        self._listen_prev = float(sample[-1])
        level = dbfs(sample / np.float32(32768.0))
        ratio = 0.0 if inside < 1.0 else edge / inside
        self._listen_db = level
        self._listen_edge = ratio
        self.trace.note_listen(level, ratio)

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
        if self._take_release():
            return
        if self.mode == "refine" and time.monotonic() - self._refine_since > 1.0:
            ev = self._note_decision(
                "miss", self._scout_score, None, self._az_deg(), 0.0, self._scout_score,
            )
            log.info("Уточнение прервано: микрофон замолчал, от первого кадра %d мс", ev["wait_ms"])
            self._abort_refine()
            return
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

    def _hear_speech(self, mono: np.ndarray) -> bool:
        """Человек на луче. Свой голос из опоры речью не считается.

        Silero слышит тот же кадр, что и детектор кодового слова, уже после
        нормализации. Похожесть на опору считается по лучу до постфильтра.
        """
        heard = self._for_models(mono)
        if not self._echo:
            return self.speech.feed(heard, None, OUT_RATE, False)
        _, raw, ref = self._echo_clean(mono)
        return self.speech.feed(heard, ref, OUT_RATE, self._toward_speaker(), raw=raw)

    def _toward_speaker(self) -> bool:
        """Луч смотрит туда же, откуда приходит звук динамика."""
        if not self._echo or self.azimuth is None or self._echo_deg is None:
            return False
        gap = angle_diff(self.azimuth, math.radians(float(self._echo_deg)))
        return abs(math.degrees(gap)) <= 30.0

    def _mark_aim(self) -> None:
        """Пишет текущий азимут на шкалу страницы. Речь — Silero, не громкость."""
        self.trace.note_beam(self._az_deg(), bool(self._last_voiced))

    def _az_deg(self):
        if self.azimuth is None:
            return None
        return float(math.degrees(self.azimuth) % 360.0)

    def _stamp_hit(self) -> None:
        now = time.monotonic()
        det = self.detector
        t0 = float(getattr(det, "hit_t0", 0.0) or 0.0)
        fired = float(getattr(det, "hit_at", 0.0) or 0.0)
        self._hit_t0 = t0 or now
        self._hit_at = fired or self._hit_t0

    def _note_score(self) -> None:
        det = self.detector
        step = int(getattr(det, "_steps", 0) or 0)
        if step <= 0 or step == self._traced_step:
            return
        self._traced_step = step
        self.trace.note_score(float(getattr(det, "live", 0.0) or 0.0), self._az_deg())

    def _trace_live(self) -> None:
        """Оценка и азимут пишутся и после слова: проверка, уточнение, слежение."""
        now = time.monotonic()
        if now - self._trace_at < 0.1:
            return
        self._trace_at = now
        det = self.detector
        score = float(getattr(det, "live", 0.0) or 0.0)
        self.trace.note_score(score, self._az_deg())
        if self._echo and self.align.ready:
            db = erle_db(self.bank)
            if db is not None:
                self.trace.note_erle(db)
            self.trace.note_wake(self._wake_db)

    def _wake_against_ref(self, heard: np.ndarray, ref: np.ndarray) -> None:
        """Насколько луч после постфильтра тише опоры. Подъём к уровню слова сюда не входит."""
        heard = np.asarray(heard, np.float32).reshape(-1)
        ref = np.asarray(ref, np.float32).reshape(-1)
        n = len(heard)
        if n == 0:
            return
        if len(ref) >= n:
            ref = ref[-n:]
        else:
            ref = np.pad(ref, (n - len(ref), 0))
        a = 0.25
        self._wake_ref_e = (1 - a) * self._wake_ref_e + a * float(np.dot(ref, ref))
        self._wake_sig_e = (1 - a) * self._wake_sig_e + a * float(np.dot(heard, heard))
        if self._wake_ref_e <= 1e-8:
            self._wake_db = None
            return
        self._wake_db = 10.0 * math.log10(self._wake_ref_e / max(self._wake_sig_e, 1e-12))
        if self._wake_hold <= 0.0:
            self._wake_hold = self._wake_db
        elif self._wake_db >= self._wake_hold:
            self._wake_hold += 0.35 * (self._wake_db - self._wake_hold)
        else:
            self._wake_hold += 0.02 * (self._wake_db - self._wake_hold)

    def _note_decision(self, kind, score, azimuth_deg, coarse_deg=None,
                       compute_s: float = 0.0, was=None, frames=()):
        try:
            now = time.monotonic()
            t0 = self._hit_t0 or now
            fired = self._hit_at or t0
            item = {
                "kind": kind,
                "word": self.word,
                "score": round(float(score), 3),
                "wait_ms": int(round(max(0.0, now - t0) * 1000)),
                "streak_ms": int(round(max(0.0, fired - t0) * 1000)),
                "tail_ms": int(round(max(0.0, now - fired - float(compute_s)) * 1000)),
                "compute_ms": int(round(max(0.0, float(compute_s)) * 1000)),
                "t0_ms": self.trace.ms_of(t0),
            }
            if was is not None:
                item["was"] = round(float(was), 3)
            if azimuth_deg is not None:
                item["azimuth"] = round(float(azimuth_deg) % 360.0, 1)
            if coarse_deg is not None:
                item["coarse"] = round(float(coarse_deg) % 360.0, 1)
            got = [round(float(s), 3) for s in frames]
            if got:
                item["frames"] = got
            self.trace.event(**item)
            return item
        except Exception:
            log.exception("след решения")
            return {"wait_ms": 0, "streak_ms": 0, "tail_ms": 0, "compute_ms": 0}

    def glance(self) -> dict:
        """Снимок для страницы. Новых расчётов по звуку здесь нет."""
        det = self.detector
        try:
            thr = float(det.threshold(self.word) if self.word else det.threshold())
        except Exception:
            thr = 0.5
        lag = self.align.lag
        lag_ms = None if lag is None else int(round(lag * 1000 / max(1, self.align.rate)))
        erle = erle_db(self.bank) if self._echo and self.align.ready else None
        az = self._az_deg()
        return self.trace.snapshot({
            "mode": self.mode,
            "echo": bool(self._echo),
            "word": self.word or str(getattr(det, "word", "") or ""),
            "score": round(float(getattr(det, "live", 0.0) or 0.0), 3),
            "scout": round(float(self.scout), 3),
            "threshold": round(thr, 3),
            "azimuth": None if az is None else round(az, 1),
            "speech": bool(self._last_voiced),
            "aims": [round(math.degrees(a) % 360.0, 1) for a in self.seek.memory],
            "beam_count": int(len(self.angles)),
            "beam_step": 5,
            "streak": int(getattr(det, "streak", 0) or 0),
            "patience": int(getattr(det, "patience", 0) or 0),
            "lag_ms": lag_ms,
            "lag_ready": bool(self.align.ready),
            "erle_db": None if erle is None else round(erle, 1),
            "wake_db": None if self._wake_db is None else round(float(self._wake_db), 1),
            "boost_db": round(float(self.wake_boost.gain_db), 1),
            "norm_db": round(float(self.norm.gain_db), 1),
            "rate": int(self.proc_rate),
            "delays": [round(float(v), 2) for v in np.asarray(self.delays).reshape(-1)],
            "listen_db": None if self._listen_db is None else round(float(self._listen_db), 1),
            "listen_edge": None if self._listen_edge is None else round(float(self._listen_edge), 2),
        })

    def _paint_track(self):
        if not self.leds_on:
            return
        if time.monotonic() < self._wake_until:
            return
        self.ring_hw.show_track(self.azimuth if self.azimuth is not None else 0.0)
