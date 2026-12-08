"""Речь человека на луче. Голос из колонки сюда не входит.

Silero VAD, 16 кГц: окно 512 отсчётов и 64 отсчёта предыдущего кадра.
Пока колонка играет, модель слушает луч после постфильтра. Похожесть
на свой голос считается по лучу до постфильтра: после него свой остаток
как раз перестаёт быть похож на опору.
Пока опора сама речевая, человек принимается только если луч тоже
речевой и не похож на опору ни формой волны, ни громкостью.
Модель — hearing/models/silero_vad.onnx (silero-vad, MIT).
"""
from __future__ import annotations

import logging
import math
import os
from collections import deque
from pathlib import Path

import numpy as np

from .dsp import LinearPhaseDecimator

log = logging.getLogger("hearing.vad")

SR = 16000
CHUNK = 512
CONTEXT = 64
# Опора уже говорит. Чужой голос обязан быть заметно непохож.
REF_SPEECH = 0.30
MIC_QUIET = 0.50
MIC_OVER = 0.65
MIC_FRONT = 0.70
CORR_OVER = 0.12
CORR_FRONT = 0.08
ENV_OVER = 0.90
ENV_FRONT = 0.85
# Остаток эха иногда отстаёт от уже выровненной опоры. Ищем совпадение до 20 мс.
OWN_LAG = 320
# Громкий остаток, который повторяет опору, речью не бывает и без голоса в ней.
COPY_CORR = 0.50
COPY_ENV = 0.75
# После своего голоса ещё держим запрет: короткий провал похожести не открывает человека.
OWN_HOLD = 8
USER_HOLD = 4
ENV_WIN = 64
ENV_NEED = 24
ENV_KEEP = 80


def model_path() -> Path | None:
    """Ищет silero_vad.onnx: переменная окружения, каталог слуха, затем обычные места."""
    env = os.environ.get("HEARING_VAD", "").strip()
    dirs = []
    if env:
        p = Path(env)
        if p.is_file():
            return p
        dirs.append(p)
    here = Path(__file__).resolve().parent
    dirs.append(here / "models")
    dirs.append(Path("/etc/jarvis/wake"))
    dirs.append(Path("models"))
    for folder in dirs:
        cand = folder / "silero_vad.onnx"
        if cand.is_file():
            return cand
    return None


def decide(p_mic: float, p_ref: float, corr: float, env: float,
           ref_loud: bool, toward_speaker: bool = False) -> tuple[bool, bool]:
    """Решает, человек это или свой голос.

    Возвращает (человек, свой голос). Пока опора речевая, человек —
    только высокий балл луча и слабая похожесть. Перед динамиком порог
    похожести ещё ниже: оттуда свой голос приходит громче всего.
    """
    p_mic = float(p_mic)
    p_ref = float(p_ref)
    corr = float(corr)
    env = float(env)
    if ref_loud and p_ref >= REF_SPEECH:
        mic_need = MIC_FRONT if toward_speaker else MIC_OVER
        corr_max = CORR_FRONT if toward_speaker else CORR_OVER
        env_max = ENV_FRONT if toward_speaker else ENV_OVER
        like = corr >= corr_max or env >= env_max
        user = p_mic >= mic_need and not like
        # Свой голос — кадр, который и речевой, и похож на опору.
        # Тишина поверх нашей фразы свой голос не включает и чужой не глушит.
        own = p_mic >= 0.40 and like
        return user, own
    if ref_loud and (corr >= COPY_CORR or env >= COPY_ENV):
        return False, False
    return p_mic >= MIC_QUIET, False


def _corr(a, b) -> float:
    a = np.asarray(a, np.float64).reshape(-1)
    b = np.asarray(b, np.float64).reshape(-1)
    n = min(len(a), len(b))
    if n < 32:
        return 0.0
    a = a[:n] - float(a[:n].mean())
    b = b[:n] - float(b[:n].mean())
    aa = float(np.dot(a, a))
    bb = float(np.dot(b, b))
    # Ровная громкость без рисунка похожесть не рисует: иначе две тихие
    # огибающие случайно закрывают чужой голос.
    if aa < 1e-8 or bb < 1e-8:
        return 0.0
    return abs(float(np.dot(a, b)) / math.sqrt(aa * bb))


def _best_corr(a, b, max_lag: int = OWN_LAG) -> float:
    """Максимальная похожесть волны в пределах max_lag отсчётов."""
    a = np.asarray(a, np.float64).reshape(-1)
    b = np.asarray(b, np.float64).reshape(-1)
    n = min(len(a), len(b))
    if n < 64:
        return 0.0
    a = a[:n] - float(a[:n].mean())
    b = b[:n] - float(b[:n].mean())
    aa = float(np.dot(a, a))
    bb = float(np.dot(b, b))
    if aa < 1e-8 or bb < 1e-8:
        return 0.0
    corr = np.correlate(a, b, mode="full")
    mid = n - 1
    lag = max(1, int(max_lag))
    lo = max(0, mid - lag)
    hi = min(len(corr), mid + lag + 1)
    return float(np.max(np.abs(corr[lo:hi])) / math.sqrt(aa * bb))


def _pieces(x: np.ndarray) -> list[float]:
    x = np.abs(np.asarray(x, np.float64).reshape(-1))
    return [float(x[i:i + ENV_WIN].mean()) for i in range(0, len(x) - ENV_WIN + 1, ENV_WIN)]


class _Side:
    """Одно состояние Silero: контекст 64 отсчёта и память LSTM."""

    def __init__(self):
        self.reset()

    def reset(self) -> None:
        self.state = np.zeros((2, 1, 128), np.float32)
        self.context = np.zeros(CONTEXT, np.float32)

    def prob(self, session, chunk: np.ndarray) -> float:
        """Один кадр 512 отсчётов. Состояние остаётся на следующий кадр."""
        audio = np.asarray(chunk, np.float32).reshape(-1)
        window = np.concatenate((self.context, audio))
        window = np.ascontiguousarray(window[None, :])
        out, state = session.run(None, {
            "input": window,
            "state": self.state,
            "sr": np.array(SR, np.int64),
        })
        self.state = np.asarray(state, np.float32)
        self.context = np.array(window[0, -CONTEXT:], dtype=np.float32, copy=True)
        return float(np.asarray(out).reshape(-1)[0])


class SpeechFinder:
    """Поток луча и поток опоры. Пока модель не загружена, речи нет."""

    def __init__(self, path: Path | None = None):
        self.p_mic = 0.0
        self.p_ref = 0.0
        self.corr = 0.0
        self.env = 0.0
        self.user = False
        self.own = False
        self._ready = False
        self._session = None
        self._down = LinearPhaseDecimator()
        self._down_ref = LinearPhaseDecimator()
        self._down_raw = LinearPhaseDecimator()
        self._rate = 0
        self._beam = np.zeros(0, np.float32)
        self._raw = np.zeros(0, np.float32)
        self._ref = np.zeros(0, np.float32)
        self._have_ref = False
        self._have_raw = False
        self._own_left = 0
        self._user_left = 0
        self._logged = False
        self._eb: deque[float] = deque(maxlen=ENV_KEEP)
        self._er: deque[float] = deque(maxlen=ENV_KEEP)
        self.beam = _Side()
        self.echo = _Side()
        self._open(path)

    def _open(self, path: Path | None) -> None:
        found = path if path is not None else model_path()
        if found is None or not Path(found).is_file():
            log.error("Silero VAD не найден, речь не детектируется")
            return
        try:
            import onnxruntime as ort

            opts = ort.SessionOptions()
            opts.inter_op_num_threads = 1
            opts.intra_op_num_threads = 1
            opts.log_severity_level = 3
            self._session = ort.InferenceSession(
                str(found), sess_options=opts, providers=["CPUExecutionProvider"],
            )
        except Exception:
            log.exception("Silero VAD не открылся")
            self._session = None
            return
        self._ready = True
        log.info("Речь: Silero VAD %s", found)

    def reset(self) -> None:
        """Стирает состояние модели, хвост кадра и запрет после своего голоса."""
        self.p_mic = 0.0
        self.p_ref = 0.0
        self.corr = 0.0
        self.env = 0.0
        self.user = False
        self.own = False
        self._rate = 0
        self._beam = np.zeros(0, np.float32)
        self._raw = np.zeros(0, np.float32)
        self._ref = np.zeros(0, np.float32)
        self._have_ref = False
        self._have_raw = False
        self._own_left = 0
        self._user_left = 0
        self._eb.clear()
        self._er.clear()
        self._down.reset()
        self._down_ref.reset()
        self._down_raw.reset()
        self.beam.reset()
        self.echo.reset()

    def feed(self, mono, ref=None, rate: int = SR, toward_speaker: bool = False, raw=None) -> bool:
        """Дописывает кадр, который слышит Silero, и опору.

        raw — луч до постфильтра. Похожесть на опору считается по нему.
        Без raw похожесть считается по тому же звуку, что идёт в модель.
        Опора на той же частоте, что и raw, а если его нет — что и mono.
        """
        if not self._ready or self._session is None:
            if not self._logged:
                self._logged = True
                log.error("Silero VAD выключен, кадр речи не считается")
            return False
        mono = np.asarray(mono, np.float32).reshape(-1)
        got = None if ref is None else np.asarray(ref, np.float32).reshape(-1)
        raw_a = None if raw is None else np.asarray(raw, np.float32).reshape(-1)
        rate = int(rate)
        if rate != self._rate:
            self._down.reset()
            self._down_ref.reset()
            self._down_raw.reset()
            self._beam = np.zeros(0, np.float32)
            self._raw = np.zeros(0, np.float32)
            self._ref = np.zeros(0, np.float32)
            self._eb.clear()
            self._er.clear()
            self.beam.reset()
            self.echo.reset()
            self._rate = rate
        if rate != SR:
            mono = np.asarray(self._down.feed(mono), np.float32).reshape(-1)
            if got is not None:
                got = np.asarray(self._down_ref.feed(got), np.float32).reshape(-1)
            if raw_a is not None:
                raw_a = np.asarray(self._down_raw.feed(raw_a), np.float32).reshape(-1)
        if raw_a is not None:
            self._have_raw = True
            if got is not None:
                n = min(len(raw_a), len(got))
                raw_a = raw_a[-n:] if n else raw_a[:0]
                got = got[-n:] if n else got[:0]
            if len(raw_a):
                self._raw = np.concatenate((self._raw, raw_a))
        else:
            self._have_raw = False
            self._raw = np.zeros(0, np.float32)
            if got is not None:
                n = min(len(mono), len(got))
                mono = mono[-n:] if n else mono[:0]
                got = got[-n:] if n else got[:0]
        if len(mono):
            self._beam = np.concatenate((self._beam, mono))
        if got is None:
            self._have_ref = False
            self._ref = np.zeros(0, np.float32)
        else:
            self._have_ref = True
            if len(got):
                self._ref = np.concatenate((self._ref, got))
        while self._ready_chunk():
            part = self._beam[:CHUNK]
            self._beam = self._beam[CHUNK:]
            echo = None
            if self._have_ref:
                echo = self._ref[:CHUNK]
                self._ref = self._ref[CHUNK:]
            raw_part = None
            if self._have_raw:
                raw_part = self._raw[:CHUNK]
                self._raw = self._raw[CHUNK:]
            self._chunk(part, echo, toward_speaker, raw_part)
        return bool(self.user)

    def _ready_chunk(self) -> bool:
        if len(self._beam) < CHUNK:
            return False
        if self._have_ref and len(self._ref) < CHUNK:
            return False
        if self._have_raw and len(self._raw) < CHUNK:
            return False
        return True

    def _chunk(self, beam: np.ndarray, ref: np.ndarray | None, toward_speaker: bool,
               raw: np.ndarray | None = None) -> None:
        self.p_mic = self.beam.prob(self._session, beam)
        ref_loud = False
        like = beam if raw is None else raw
        if ref is None:
            self.p_ref = 0.0
            self.corr = 0.0
            self.env = 0.0
            self._eb.clear()
            self._er.clear()
        else:
            self.p_ref = self.echo.prob(self._session, ref)
            energy = float(np.dot(ref, ref))
            ref_loud = energy > 1e-6 * max(len(ref), 1)
            if ref_loud:
                self.corr = _best_corr(like, ref)
                self._eb.extend(_pieces(like))
                self._er.extend(_pieces(ref))
                self.env = _corr(self._eb, self._er) if len(self._eb) >= ENV_NEED else 0.0
            else:
                self.corr = 0.0
                self.env = 0.0
                self._eb.clear()
                self._er.clear()
        user, own = decide(
            self.p_mic, self.p_ref, self.corr, self.env, ref_loud, toward_speaker,
        )
        if own:
            self._own_left = OWN_HOLD
            self._user_left = 0
            user = False
        elif self._own_left > 0:
            self._own_left -= 1
            user = False
            own = True
        elif user:
            self._user_left = USER_HOLD
        elif self._user_left > 0:
            self._user_left -= 1
            user = True
        self.user = bool(user)
        self.own = bool(own)
