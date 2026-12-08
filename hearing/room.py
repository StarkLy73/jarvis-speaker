"""Один раз снять комнату тестовым звуком и больше не учить её на музыке.

Звук идёт тем же трактом, что музыка с сервера: колонка пишет его в aplay,
опора слуха — тот же отвод. Комната и положение колонки не зависят от песни,
поэтому импульс и доля остатка сохраняются. После этого фильтр меняет только
общую громкость эха, а постфильтр держит снятую долю.
"""
from __future__ import annotations

import base64
import logging
import math
import os
import time
from collections import deque
from pathlib import Path

import numpy as np

from .aec import MicBank
from .dsp import OUT_RATE, decimate_block

log = logging.getLogger("hearing.room")

RATE = 48000
PRE_S = 0.45
SWEEP_S = 1.2
NOISE_S = 2.8
TAIL_S = 0.30
PRE_ALIGN = 0.008
CORR_NEED = 0.72
ERLE_NEED = 10.0
ASK_AGAIN_S = 40.0


def _fade(x: np.ndarray, rate: int) -> np.ndarray:
    n = len(x)
    fade = min(n // 4, int(0.02 * rate))
    if fade < 2:
        return x
    env = np.ones(n, np.float32)
    env[:fade] = np.linspace(0.0, 1.0, fade, dtype=np.float32)
    env[-fade:] = np.linspace(1.0, 0.0, fade, dtype=np.float32)
    return x * env


def _tone(rate: int, seconds: float, f0: float, f1: float, amp: float, logarithmic: bool) -> np.ndarray:
    n = int(round(rate * seconds))
    t = np.arange(n, dtype=np.float64) / rate
    if logarithmic:
        k = math.log(f1 / f0)
        phase = 2.0 * math.pi * f0 * seconds / k * (np.exp(t * k / seconds) - 1.0)
    else:
        phase = 2.0 * math.pi * (f0 * t + (f1 - f0) * t * t / (2.0 * seconds))
    return _fade((amp * np.sin(phase)).astype(np.float32), rate)


def _noise(rate: int, seconds: float, amp: float) -> np.ndarray:
    """Ровный шум без глубоких провалов: на нём фильтр доходит до комнаты и останавливается."""
    n = int(round(rate * seconds))
    rng = np.random.default_rng(1)
    x = rng.standard_normal(n)
    x = np.convolve(x, np.ones(5) / 5.0, mode="same")
    t = np.arange(n) / float(rate)
    env = 0.75 + 0.25 * np.sin(2.0 * math.pi * 0.7 * t)
    y = (x * env).astype(np.float32)
    y *= np.float32(amp / (np.sqrt(float(np.mean(y * y))) + 1e-8))
    return _fade(y, rate)


def make_probe(rate: int = RATE) -> np.ndarray:
    """Позывной, свип на импульс, шум на остаток, короткий хвост тишины."""
    pre = _tone(rate, PRE_S, 500.0, 1700.0, 0.22, logarithmic=False)
    sweep = _tone(rate, SWEEP_S, 100.0, 7000.0, 0.20, logarithmic=True)
    noise = _noise(rate, NOISE_S, 0.16)
    tail = np.zeros(int(round(rate * TAIL_S)), np.float32)
    return np.concatenate([pre, sweep, noise, tail])


def probe_pcm(rate: int = RATE) -> tuple[bytes, int]:
    """Тестовый звук 16-битными отсчётами и его частота."""
    x = np.clip(np.round(make_probe(rate) * 32767.0), -32767, 32767).astype(np.int16)
    return x.tobytes(), rate


def measure_lag(mic: np.ndarray, ref: np.ndarray, rate: int = OUT_RATE) -> int | None:
    """Задержка по всей записи, без медленного подползания живого поисковика.

    Живой поисковик сдвигается на 4 мс за замер и за пять секунд тона
    не доходит от ложного края окна до настоящего буфера aplay.
    """
    from .delay import _gcc

    mic = np.asarray(mic, np.float32).reshape(-1)
    ref = np.asarray(ref, np.float32).reshape(-1)
    n = min(len(mic), len(ref))
    if n < int(rate * 2.5):
        return None
    mic = mic[:n]
    ref = ref[:n]
    lmin = int(rate * -0.100)
    lmax = int(rate * 2.000)
    win = int(rate * 1.0)
    ahead = -lmin
    span = lmax - lmin
    end = n - int(round(TAIL_S * rate))
    if end < win + span:
        end = n
    mic_w = mic[end - win - ahead: end - ahead]
    ref_w = ref[end - win - span: end]
    if len(mic_w) != win or len(ref_w) != win + span:
        return None
    found, conf = _gcc(mic_w, ref_w, lmin, lmax, rate)
    if found is None or conf < 6.0:
        return None
    return int(found)


def align_ref(ref: np.ndarray, lag: int, rate: int = OUT_RATE) -> tuple[np.ndarray, int]:
    """Тот же сдвиг, что у поисковика задержки: пик импульса остаётся внутри хвоста.

    Второй возврат — насколько задержать микрофон, если опора пришла позже.
    """
    ref = np.asarray(ref, np.float32).reshape(-1)
    pre = int(round(PRE_ALIGN * rate))
    lag = int(lag)
    if lag >= pre:
        delay = lag - pre
        out = np.zeros_like(ref)
        if delay < len(ref):
            out[delay:] = ref[: len(ref) - delay]
        return out, 0
    return ref.copy(), pre - lag


def _corr(a: np.ndarray, b: np.ndarray) -> float:
    a = np.asarray(a, np.float64).reshape(-1)
    b = np.asarray(b, np.float64).reshape(-1)
    n = min(len(a), len(b))
    if n < 400:
        return 0.0
    a = a[:n] - float(a[:n].mean())
    b = b[:n] - float(b[:n].mean())
    denom = math.sqrt(float(np.dot(a, a) * np.dot(b, b))) + 1e-12
    return float(np.dot(a, b)) / denom


def _room_file() -> Path:
    env = os.environ.get("JARVIS_ROOM", "").strip()
    if env:
        return Path(env)
    for raw in (
        os.environ.get("JARVIS_STATE_DIR", ""),
        "/var/lib/jarvis",
        str(Path.home() / ".local" / "state" / "jarvis"),
    ):
        if not raw:
            continue
        folder = Path(raw)
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        if os.access(folder, os.W_OK):
            return folder / "hearing-room.npz"
    return Path.home() / ".local" / "state" / "jarvis" / "hearing-room.npz"


class Room:
    """Ждёт тестовый звук в опоре, снимает импульс и замораживает его."""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else _room_file()
        self.probe = make_probe(RATE)
        self.pre_n = int(round(RATE * PRE_S))
        self.template = decimate_block(self.probe)
        self.pre = decimate_block(self.probe[: self.pre_n])
        self._chunks_m: deque = deque()
        self._chunks_r: deque = deque()
        self._n = 0
        self._seek = 0
        self.mics = np.zeros((0, 4), np.float32)
        self.refs = np.zeros(0, np.float32)
        self.start: int | None = None
        self.due = False
        self.locked = False
        self.capturing = True
        self.redo = False
        self.fails = 0
        self._asked_until = 0.0
        self._mark_at = 0.0
        self._bad = 0
        self._redos = 0
        self.lag_used = 0
        self._msg: dict | None = None
        self._reported = False

    def attach(self, bank, post, align) -> bool:
        """Подхватить сохранённую комнату. Нет файла — ждём тестовый звук."""
        return self._load(bank, post, align)

    def wants_probe(self) -> bool:
        """Всегда отвечает, что тестовый звук сейчас не нужен."""
        # Модель с тестового тона на музыке не глушила. Пока эхо учится на самой
        # песне, тон не просим и сохранённую комнату не подменяем новым тоном.
        return False
        # Позывной уже слышен, а хвост звука так и не дошёл — колонка замолчала.
        if self.start is not None and time.monotonic() - self._mark_at > 8.0:
            self._fail("тестовый звук оборвался")
        if self.start is not None or self.due:
            return False
        if time.monotonic() < self._asked_until:
            return False
        if self.fails >= 3:
            return False
        if self.locked and not self.redo:
            return False
        return self.capturing or self.redo

    def asked(self) -> None:
        """Откладывает следующий запрос тестового звука на сорок секунд."""
        self._asked_until = time.monotonic() + ASK_AGAIN_S

    def message(self) -> dict:
        """Один раз собирает сообщение с тестовым звуком и дальше возвращает его же."""
        if self._msg is None:
            pcm, rate = probe_pcm()
            self._msg = {
                "t": "play_probe",
                "rate": rate,
                "pcm": base64.b64encode(pcm).decode("ascii"),
            }
        return self._msg

    def hear(self, mics: np.ndarray, ref: np.ndarray) -> None:
        """Копит микрофоны и опору, ищет позывной и помечает тест готовым, когда он записан целиком."""
        if self.locked and not self.capturing:
            return
        if self.due:
            return
        mics = np.asarray(mics, np.float32)
        ref = np.asarray(ref, np.float32).reshape(-1)
        n = min(len(mics), len(ref))
        if n <= 0 or mics.ndim != 2:
            return
        self._chunks_m.append(np.ascontiguousarray(mics[:n]))
        self._chunks_r.append(np.ascontiguousarray(ref[:n]))
        self._n += n
        keep = int(8.0 * OUT_RATE)
        while self._n > keep and self._chunks_r:
            drop = len(self._chunks_r[0])
            if self.start is not None and self.start < drop:
                break
            self._chunks_m.popleft()
            self._chunks_r.popleft()
            self._n -= drop
            if self.start is not None:
                self.start -= drop
        if self.start is None:
            self._seek += 1
            if self._seek % 4 == 0:
                found = self._find_preamble()
                if found is not None:
                    self.start = found
                    self._mark_at = time.monotonic()
                    log.info("Слышу настройку комнаты, снимаю тракт")
        if self.start is not None and self._n - self.start >= len(self.template):
            self._assemble()
            self.due = True

    def watch(self, erle_db: float | None, double_talk: bool) -> None:
        """Сохранённая комната не вычитает совсем ничего — один раз снять заново."""
        if not self.locked or self.redo or self._redos >= 1:
            return
        if double_talk or erle_db is None:
            self._bad = 0
            return
        if erle_db < 1.5:
            self._bad += 1
        else:
            self._bad = 0
        if self._bad >= 120:
            self._redos += 1
            self.redo = True
            self.capturing = True
            self.start = None
            self.due = False
            self._clear()
            self._bad = 0
            self._asked_until = 0.0
            log.info("Сохранённая комната почти не глушит эхо, сниму тракт ещё раз")

    def solve(self, bank, post, lag: int | None) -> bool:
        """Снимает импульс комнаты с записи теста и замораживает его, если на шуме подавление достаточное."""
        self.due = False
        if lag is None or self.start is None:
            self._fail("задержка динамика так и не нашлась")
            return False
        a = int(self.start)
        b = a + len(self.template)
        if b > len(self.refs) or self.mics.shape[1] != bank.channels:
            self._fail("записи настройки не хватило")
            return False
        mics = self.mics[a:b]
        raw_ref = self.refs[a:b]
        measured = measure_lag(mics.mean(axis=1), raw_ref, OUT_RATE)
        if measured is not None:
            log.info(
                "Задержка по тестовому звуку %d мс (живой поисковик давал %s)",
                int(measured * 1000 / OUT_RATE),
                "—" if lag is None else f"{int(lag * 1000 / OUT_RATE)} мс",
            )
            lag = measured
        ref, mic_delay = align_ref(raw_ref, int(lag), OUT_RATE)
        if mic_delay:
            held = np.zeros_like(mics)
            if mic_delay < len(mics):
                held[mic_delay:] = mics[:-mic_delay]
            mics = held
        pre = int(round(PRE_S * OUT_RATE))
        sweep_n = int(round(SWEEP_S * OUT_RATE))
        noise_n = int(round(NOISE_S * OUT_RATE))
        if float(np.max(np.abs(mics))) < 1e-5:
            self._fail("в микрофонах нет отклика на тестовый звук")
            return False
        # Учимся на копии. Живой фильтр не трогаем, пока шум не подтвердит комнату.
        fresh = MicBank(bank.channels, bank.rate)
        fresh.process(mics, ref, adapt=True)
        for flt in fresh.filters:
            flt.Wf = flt.W.copy()
            flt.locked = True
            flt.adapted = True
            flt.room_gain = 1.0
            flt.scale = 1.0
        fresh.park()
        clean = fresh.process(mics, ref, adapt=False)
        noise = slice(pre + sweep_n, min(len(clean), pre + sweep_n + noise_n))
        erle = _band_erle(mics[noise], clean[noise])
        if erle < ERLE_NEED:
            self._fail(f"подавление {erle:.1f} дБ, мало для фиксации")
            return False
        for live, src in zip(bank.filters, fresh.filters):
            live.W = src.W.copy()
            live.Wf = src.Wf.copy()
            live.locked = True
            live.adapted = True
            live.room_gain = 1.0
            live.scale = 1.0
        bank.park()
        mono = clean[noise].mean(axis=1)
        post.reset()
        post.feed(mono, ref[noise])
        beta = post.track.beta.copy()
        hold = post.track.hold.copy()
        post.reset()
        post.restore(beta, hold)
        bank.park()
        self._save(bank, beta, hold, int(lag), erle)
        self.lag_used = int(lag)
        self.locked = True
        self.capturing = False
        self.redo = False
        self.fails = 0
        self.start = None
        self._clear()
        log.info(
            "Комната снята: задержка %d мс, на шуме %.1f дБ. Дальше только громкость эха",
            int(lag * 1000 / OUT_RATE), erle,
        )
        return True

    def _clear(self) -> None:
        self._chunks_m.clear()
        self._chunks_r.clear()
        self._n = 0
        self.mics = np.zeros((0, 4), np.float32)
        self.refs = np.zeros(0, np.float32)

    def _assemble(self) -> None:
        self.mics = np.concatenate(list(self._chunks_m), axis=0) if self._chunks_m else np.zeros((0, 4), np.float32)
        self.refs = np.concatenate(list(self._chunks_r)) if self._chunks_r else np.zeros(0, np.float32)

    def _find_preamble(self) -> int | None:
        need = len(self.pre)
        extra = int(0.20 * OUT_RATE)
        if self._n < need:
            return None
        got = 0
        parts = []
        for chunk in reversed(self._chunks_r):
            parts.append(chunk)
            got += len(chunk)
            if got >= need + extra:
                break
        window = np.concatenate(parts[::-1])
        if len(window) > need + extra:
            window = window[-(need + extra):]
        best = 0.0
        at = 0
        step = 8
        last = len(window) - need
        for lag in range(0, last + 1, step):
            score = _corr(window[lag:lag + need], self.pre)
            if score > best:
                best = score
                at = lag
        if best < CORR_NEED:
            return None
        return self._n - len(window) + at

    def _fail(self, why: str) -> None:
        self.fails += 1
        self.start = None
        self.due = False
        self.capturing = True
        self._clear()
        self._asked_until = 0.0
        log.info("Настройка комнаты не вышла (%s). Попробую ещё раз", why)

    def _save(self, bank, beta, hold, lag: int, erle: float) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            np.savez(
                self.path,
                version=np.int32(1),
                rate=np.int32(OUT_RATE),
                lag=np.int32(lag),
                erle=np.float32(erle),
                weights=np.stack([flt.Wf for flt in bank.filters]),
                beta=np.asarray(beta, np.float32),
                hold=np.asarray(hold, np.float32),
            )
        except OSError as exc:
            log.warning("Комнату не записал (%s): %s", self.path, exc)

    def _load(self, bank, post, align) -> bool:
        if not self.path.is_file():
            return False
        try:
            with np.load(self.path) as blob:
                weights = blob["weights"]
                beta = blob["beta"]
                hold = blob["hold"]
                lag = int(blob["lag"])
                erle = float(blob["erle"]) if "erle" in blob.files else 0.0
        except (OSError, ValueError, KeyError) as exc:
            log.warning("Файл комнаты не читается (%s): %s", self.path, exc)
            return False
        if weights.shape[0] != bank.channels or weights.shape[1:] != bank.filters[0].W.shape:
            log.info("Сохранённая комната другого размера, сниму заново")
            return False
        if beta.shape != post.track.beta.shape or hold.shape != post.track.hold.shape:
            log.info("Сохранённый постфильтр другого размера, сниму заново")
            return False
        for flt, W in zip(bank.filters, weights):
            flt.W = np.asarray(W, np.complex64).copy()
            flt.Wf = flt.W.copy()
            flt.locked = True
            flt.adapted = True
            flt.room_gain = 1.0
            flt.scale = 1.0
        post.restore(beta, hold)
        align.seed(lag)
        self.locked = True
        self.capturing = False
        log.info(
            "Комната из %s, задержка %d мс, тогда было %.1f дБ. Учу только громкость",
            self.path, int(lag * 1000 / OUT_RATE), erle,
        )
        return True


def _band_erle(mic: np.ndarray, out: np.ndarray) -> float:
    mic = np.asarray(mic, np.float64)
    out = np.asarray(out, np.float64)
    n = min(len(mic), len(out))
    if n < 400:
        return 0.0
    num = float(np.mean(mic[:n] ** 2)) + 1e-15
    den = float(np.mean(out[:n] ** 2)) + 1e-15
    return 10.0 * math.log10(num / den)
