"""GCC-PHAT как в живом разборе на плате: 1000–2800 Гц, окно около 0,17 с.

Тихий частотный карман (тише сильнейшего больше чем на 14 дБ) в голосовании
не участвует. Пик ищется в пределах задержки, которая на этой решётке вообще
бывает: около 8 отсчётов на 48 кГц, с небольшим запасом.
"""
from __future__ import annotations

import math

import numpy as np

from .dsp import fractional_shift
from .geom import SPEED, angle_diff, arrival_delays, azimuth_of, positions

F_LO = 1000.0
F_HI = 2800.0
BIN_KEEP = 0.2          # −14 дБ от сильнейшего бина полосы
# На один блок идеально согласованная пара даёт около 1. Шум — около 0,1.
SHARP_COH = 0.55


def analysis_block(rate: int) -> int:
    """Длина блока разбора: 4096 отсчётов от 32 кГц и 2048 ниже."""
    return 4096 if int(rate) >= 32000 else 2048


def max_lag_of(rate: int) -> int:
    """На 48 кГц между микрофонами около 8 отсчётов. Ищем до 16, дальше — уже не решётка."""
    if int(rate) >= 32000:
        return 16
    return 6


def _parabolic(seg: np.ndarray, k: int) -> float:
    frac = 0.0
    if 0 < k < len(seg) - 1:
        y0, y1, y2 = float(seg[k - 1]), float(seg[k]), float(seg[k + 1])
        den = y0 - 2.0 * y1 + y2
        if den < 0.0:
            frac = max(-0.5, min(0.5, 0.5 * (y0 - y2) / den))
    return frac


def _phat(a: np.ndarray, b: np.ndarray, rate: int, n: int):
    """PHAT-спектр пары в полосе речи и сколько бинов в нём участвовало.

    Тихие бины обнулены. Возвращает (спектр, число бинов).
    """
    fa = np.fft.rfft(np.asarray(a, np.float64), n)
    fb = np.fft.rfft(np.asarray(b, np.float64), n)
    freq = np.fft.rfftfreq(n, 1.0 / float(rate))
    cross = fa * np.conj(fb)
    mag = np.abs(cross)
    band = (freq >= F_LO) & (freq <= F_HI)
    band_mag = np.where(band, mag, 0.0)
    maxmag = float(band_mag.max()) if band_mag.size else 0.0
    if maxmag < 1e-8:
        return np.zeros(cross.shape, np.complex128), 0
    keep = band & (mag >= BIN_KEEP * maxmag)
    return np.where(keep, cross / (mag + 1e-12), 0.0), int(np.count_nonzero(keep))


def _lag_of(acc: np.ndarray, n: int, max_lag: int, kept: int, parts: int):
    """Задержка, острота, значение пика.

    Острый пик — локальный максимум с высокой согласованностью каналов.
    Тупой (шум, два несвязанных источника) согласованности не набирает.
    Пик на самом краю окна поиска не считается: туда сваливается не решётка.
    """
    cc = np.fft.irfft(acc, n)
    seg = np.concatenate([cc[-max_lag:], cc[:max_lag + 1]])
    k = int(np.argmax(seg))
    peak = float(seg[k])
    local = 0 < k < len(seg) - 1 and peak >= float(seg[k - 1]) and peak >= float(seg[k + 1])
    coh = peak * float(n) / float(max(kept, 1))
    sharp = bool(local and coh >= SHARP_COH * max(1, parts))
    return float(k - max_lag) + _parabolic(seg, k), sharp


def estimate(x: np.ndarray, rate: int):
    """Задержки каналов относительно первого, острота и азимут.

    Окно — два блока, как на плате (на 48 кГц это 2×4096 ≈ 0,17 с):
    спектры PHAT складываются, и уже по сумме ищется один пик.
    Возвращает (delays, sharp, azimuth | None).
    """
    x = np.asarray(x, np.float64)
    rate = int(rate)
    channels = x.shape[1]
    delays = np.zeros(channels, np.float64)
    block = analysis_block(rate)
    if len(x) < block:
        return delays, False, None
    need = block * 2
    if len(x) < need:
        parts = [x[-block:]]
    else:
        window = x[-need:]
        parts = [window[:block], window[block:]]
    n = 1 << int(math.ceil(math.log2(block * 2)))
    max_lag = max_lag_of(rate)
    limit = 12.5 * rate / 48000.0
    sharps = []
    ok = True
    for c in range(1, channels):
        acc = np.zeros(n // 2 + 1, np.complex128)
        kept = 0
        for part in parts:
            spec, n_keep = _phat(part[:, c], part[:, 0], rate, n)
            acc += spec
            kept += n_keep
        lag, sharp = _lag_of(acc, n, max_lag, kept, len(parts))
        delays[c] = lag
        sharps.append(sharp)
        if abs(lag) > limit:
            ok = False
    sharp = bool(sharps) and all(sharps)
    if not ok:
        return delays, False, None
    return delays, sharp, azimuth_of(positions(channels), delays, rate)


def delay_and_sum_fast(x: np.ndarray, delays: np.ndarray) -> np.ndarray:
    """Сложение по целым отсчётам. Для выбора широкого луча этого хватает и это успевает в кадре."""
    x = np.asarray(x, np.float32)
    delays = np.asarray(delays, np.float64).reshape(-1)
    n = x.shape[0]
    acc = np.zeros(n, np.float32)
    for c in range(x.shape[1]):
        shift = int(round(-float(delays[c] if c < len(delays) else 0.0)))
        col = x[:, c]
        if shift == 0 or n == 0:
            acc += col
        elif shift > 0:
            if shift < n:
                acc[shift:] += col[:-shift]
        elif -shift < n:
            acc[:shift] += col[-shift:]
    return acc / float(x.shape[1])


def delay_and_sum(x: np.ndarray, delays: np.ndarray) -> np.ndarray:
    """Сдвинуть каналы к первому и сложить. delays — насколько канал позже первого.

    Сдвиг делается только назад, от самого позднего канала. Иначе конец каждого
    кадра обнуляется там, где нужен ещё не пришедший отсчёт, и речь щёлкает
    каждые 20 мс.
    """
    x = np.asarray(x, np.float32)
    delays = np.asarray(delays, np.float64).reshape(-1)
    if len(delays) < x.shape[1]:
        delays = np.pad(delays, (0, x.shape[1] - len(delays)))
    delays = delays - float(delays.max())
    acc = np.zeros(x.shape[0], np.float32)
    for c in range(x.shape[1]):
        acc += fractional_shift(x[:, c], -float(delays[c]))
    return acc / float(x.shape[1])


def _abs_corr(a: np.ndarray, b: np.ndarray) -> float:
    n = min(len(a), len(b))
    if n < 32:
        return 0.0
    aa = np.asarray(a[:n], np.float64)
    bb = np.asarray(b[:n], np.float64)
    aa = aa - float(aa.mean())
    bb = bb - float(bb.mean())
    den = math.sqrt(float(np.dot(aa, aa)) * float(np.dot(bb, bb))) + 1e-12
    return abs(float(np.dot(aa, bb)) / den)


def beam_speech(x: np.ndarray, angles: np.ndarray, rate: int) -> np.ndarray:
    """Энергия полосы речи в каждом луче.

    Задержка дробная, как у звука, который потом уходит в детектор: иначе
    шаги по 5° на 16 кГц схлопываются в один и тот же целый отсчёт.
    Низ музыки в оценку не входит.
    """
    x = np.asarray(x, np.float32)
    angles = np.asarray(angles, np.float64).reshape(-1)
    if x.ndim != 2 or x.shape[0] < 8 or angles.size == 0:
        return np.zeros(angles.size, np.float64)
    # Выбор луча не требует 48 кГц: полоса речи уже ниже 4 кГц.
    # Сам звук детектора по-прежнему собирается на частоте тракта.
    if int(rate) >= 32000:
        x = x[::3]
        rate = int(rate) // 3
    n, ch = x.shape
    if n < 8:
        return np.zeros(angles.size, np.float64)
    pos = positions(ch)
    rate = int(rate)
    direction = np.stack((np.cos(angles), np.sin(angles)), axis=1)
    delays = -direction @ pos.T / SPEED * float(rate)
    delays = delays - delays.max(axis=1, keepdims=True)
    times = np.arange(n, dtype=np.float32)
    idx = times[None, None, :] + delays.astype(np.float32)[:, :, None]
    i0 = np.floor(idx).astype(np.int32)
    frac = (idx - i0).astype(np.float32)
    valid = (i0 >= 0) & (i0 < n - 1)
    i0c = np.clip(i0, 0, n - 1)
    i1c = np.clip(i0 + 1, 0, n - 1)
    chan = np.arange(ch, dtype=np.int32)[None, :, None]
    y0 = x[i0c, chan]
    y1 = x[i1c, chan]
    y = np.where(valid, y0 * (1.0 - frac) + y1 * frac, np.float32(0.0))
    mono = y.mean(axis=1)
    window = np.hanning(n).astype(np.float32)
    spec = np.fft.rfft(mono * window, axis=1)
    freq = np.fft.rfftfreq(n, 1.0 / float(rate))
    band = (freq >= 300.0) & (freq <= 3400.0)
    energy = np.sum(np.abs(spec[:, band]) ** 2, axis=1)
    # Щелчок — один отсчёт на тихий кадр, пик к среднему больше 12.
    # Речь за 20 мс заполняет кадр, и этот вес её не трогает.
    peak = np.max(np.abs(mono), axis=1)
    rms = np.sqrt(np.mean(mono * mono, axis=1) + 1e-12)
    crest = peak / rms
    weight = np.where(crest > 12.0, np.clip((18.0 - crest) / 6.0, 0.0, 1.0), 1.0)
    return (energy * weight).astype(np.float64)


class TalkerSeek:
    """Пока речи нет, микрофоны складываются кругом.

    Речь — сектор, который громче дальней половины комнаты и длится дольше
    щелчка. Тогда луч сразу смотрит на уже запомненный источник, если он
    снова заговорил, иначе на грубую сторону, и за несколько кадров сужает
    шаг вдвое, пока не останется около 5°. Направление запоминается, таких
    азимутов не больше десяти. С опорой сравнивается рост над опорой:
    музыка громкая со всех сторон сразу. Так же без опоры, на чистой речи.
    """

    ONSET = 1.7
    QUIET_ONSET = 1.45
    # Silero уже сказал «речь». Сторона чуть громче остальных — этого хватает:
    # голос в комнате с полутора метров редко даёт контраст 1.45.
    VOICE_ONSET = 1.08
    RELEASE = 1.20
    SILENCE_S = 0.40
    SPEECH_S = 0.12
    FAST = 0.35
    BASE = 0.01
    MAX_KEEP = 10
    MERGE_DEG = 25.0
    MEMORY_KEEP = 0.85

    def __init__(self):
        self._coarse = np.deg2rad(np.arange(0, 360, 45, dtype=np.float64))
        self.memory: list[float] = []
        self.coarse_energy = np.ones(len(self._coarse), np.float64)
        self.reset()

    @property
    def coarse(self) -> np.ndarray:
        """Восемь сторон, по которым слышно, что речь вообще есть."""
        return self._coarse

    def reset(self) -> None:
        """Стирает поиск и пол музыки. Запомненные азимуты остаются."""
        self.base = None
        self.azimuth = None
        self.holding = False
        self._phase = "idle"
        self._center = None
        self._step = 45.0
        self._quiet = 0
        self._ref = 0.0
        self._ref_peak = 0.0
        self._use_ref = False
        self._run = 0
        self._run_i = None
        self._miss = 0
        self._above = 0
        self._hold = 0
        self._mean = None
        self._err = 0.0

    @staticmethod
    def _circ(a: int, b: int, n: int) -> int:
        d = abs(int(a) - int(b)) % int(n)
        return min(d, int(n) - d)

    def _near(self, n: int) -> int:
        """Полсектора речи: около 15° в обе стороны."""
        return max(1, int(round(int(n) / 24.0)))

    def _contrast(self, values: np.ndarray, center: int) -> float:
        """Медиана сектора вокруг центра к медиане дальней половины комнаты.

        Соседние лучи в медиану «остальных» не входят: при шаге 5° они
        слышат того же человека, и речь тонет. Один горячий луч тоже не
        проходит — у речи сектор шире щелчка.
        """
        n = len(values)
        if n < 3:
            return 1.0
        near_r = self._near(n)
        far_r = max(near_r + 1, int(round(n / 8.0)))
        idx = np.arange(n)
        dist = np.minimum((idx - int(center)) % n, (int(center) - idx) % n)
        near = values[dist <= near_r]
        far = values[dist > far_r]
        near_m = float(np.median(near)) if near.size else 0.0
        far_m = float(np.median(far)) if far.size else float(np.median(values))
        return near_m / max(far_m, 1e-12)

    def probe_angles(self) -> np.ndarray:
        """Куда смотреть в этом кадре: грубые стороны, шаг уточнения и память."""
        out = [float(a) % (2.0 * math.pi) for a in self._coarse]
        extra: list[float] = []
        if self._phase != "idle" and self._center is not None:
            step = math.radians(max(float(self._step), 5.0))
            for k in (-2.0, -1.0, -0.5, 0.5, 1.0, 2.0):
                extra.append((float(self._center) + k * step) % (2.0 * math.pi))
        extra.extend(float(a) for a in self.memory)
        for az in extra:
            if all(abs(math.degrees(angle_diff(az, have))) > 2.0 for have in out):
                out.append(az % (2.0 * math.pi))
        return np.asarray(out, np.float64)

    def remember(self, azimuth: float) -> None:
        """Кладёт азимут в память. Близкий обновляет старый, лишние сверх десяти стираются."""
        az = float(azimuth) % (2.0 * math.pi)
        for i, old in enumerate(self.memory):
            if abs(math.degrees(angle_diff(old, az))) <= self.MERGE_DEG:
                self.memory.pop(i)
                self.memory.append(az)
                return
        self.memory.append(az)
        if len(self.memory) > self.MAX_KEEP:
            self.memory.pop(0)

    def _nearest(self, angles: np.ndarray, azimuth: float) -> int:
        err = np.abs(np.arctan2(np.sin(angles - azimuth), np.cos(angles - azimuth)))
        return int(np.argmin(err))

    def _snap5(self, azimuth: float) -> float:
        deg = round(math.degrees(float(azimuth)) / 5.0) * 5.0
        return math.radians(deg % 360.0)

    def _coarse_field(self, angles: np.ndarray, field: np.ndarray) -> np.ndarray:
        out = np.zeros(len(self._coarse), np.float64)
        for k, az in enumerate(self._coarse):
            out[k] = float(field[self._nearest(angles, float(az))])
        return out

    def _begin(self, angles: np.ndarray, field: np.ndarray, coarse_field: np.ndarray) -> None:
        """Первый кадр речи: знакомый азимут сразу, иначе грубая сторона."""
        k = int(np.argmax(coarse_field))
        best = float(coarse_field[k])
        center = float(self._coarse[k])
        step = 22.5
        # Память уточняет только ту же сторону. Чужой запомненный азимут
        # при слабом контрасте комнаты громкий почти так же и уводил луч.
        if self.memory and best > 0.0:
            near = []
            for az in self.memory:
                if abs(math.degrees(angle_diff(az, center))) <= 40.0:
                    near.append((float(field[self._nearest(angles, az)]), float(az)))
            if near:
                mv, ma = max(near)
                if mv >= self.MEMORY_KEEP * best:
                    center = ma
                    step = 10.0
        self._center = center
        self._step = step
        self._phase = "refine"
        self.azimuth = center
        self._quiet = 0
        self._hold = 0
        self._mean = center
        self._err = 0.0

    def _local_best(self, angles: np.ndarray, field: np.ndarray, limit: float) -> int:
        """Самый громкий луч не дальше limit от текущего центра."""
        cands = [
            i for i in range(len(angles))
            if angle_diff(float(angles[i]), float(self._center)) <= limit
        ]
        if not cands:
            cands = [self._nearest(angles, float(self._center))]
        return max(
            cands,
            key=lambda i: (float(field[i]), -angle_diff(float(angles[i]), float(self._center))),
        )

    def _approach(self, angles: np.ndarray, field: np.ndarray) -> None:
        """Подходит к речи внутри текущего шага. Шаг делится пополам не каждый кадр.

        Иначе уточнение заканчивается за 40 мс, и на странице виден только прыжок.
        """
        limit = math.radians(self._step + 1.0)
        best = self._local_best(angles, field, limit)
        self._center = float(angles[best]) % (2.0 * math.pi)
        self.azimuth = self._center
        self._hold += 1
        if self._hold < 4:
            return
        self._hold = 0
        self._step *= 0.5
        if self._step <= 6.0:
            snapped = self._snap5(self._center)
            self._center = snapped
            self.azimuth = snapped
            self.remember(snapped)
            self._phase = "lock"

    def _accumulate(self, angles: np.ndarray, field: np.ndarray) -> None:
        """Средняя точка внутри текущего шага. Шаг сужается, когда оценки сходятся.

        Каждый кадр речи сдвигает среднюю к лучшему лучу в окне, не дальше
        самого шага. Далёкий всплеск в среднее не входит. Средняя может
        медленно ехать, если человек перешёл.
        """
        if self._mean is None:
            self._mean = float(self._center)
        limit = math.radians(max(float(self._step), 5.0))
        best = self._local_best(angles, field, limit)
        target = float(angles[best])
        delta = (target - float(self._mean) + math.pi) % (2.0 * math.pi) - math.pi
        if abs(delta) > limit:
            delta = math.copysign(limit, delta)
        self._mean = (float(self._mean) + 0.30 * delta) % (2.0 * math.pi)
        self._center = self._mean
        self.azimuth = self._mean
        self._err = 0.85 * float(self._err) + 0.15 * abs(delta)
        self._hold += 1
        if self._hold < 5 or self._err >= math.radians(max(self._step, 5.0) * 0.55):
            return
        self._hold = 0
        if self._step <= 5.0:
            self.remember(self._snap5(self._mean))
            self._phase = "lock"
            return
        self._step = max(5.0, float(self._step) * 0.5)
        if self._step <= 5.0:
            self.remember(self._snap5(self._mean))
            self._phase = "lock"

    def _to_idle(self) -> None:
        self._phase = "idle"
        self.azimuth = None
        self._center = None
        self._step = 45.0
        self._quiet = 0
        self._run = 0
        self._run_i = None
        self._miss = 0
        self._above = 0
        self._hold = 0
        self._mean = None
        self._err = 0.0

    def loosen(self) -> None:
        """Кадр не человек. Захват снимается, запомненные азимуты остаются."""
        self._to_idle()
        self.holding = False

    def step(self, angles: np.ndarray, energy: np.ndarray, n: int, rate: int,
             ref_energy: float | None = None, speech: bool = False,
             require_speech: bool = False):
        """Азимут луча или None, если кадр всенаправленный.

        angles и energy — одна и та же сетка, которую отдал probe_angles.
        ref_energy — полоса речи опоры. С ней громкость трека не выглядит речью.
        speech — Silero уже слышит человека. Тогда сторона берётся с этого
        кадра, без ожидания 120 мс и без порога для щелчка.
        require_speech — круг, пока модели нет речи. Одинаково с эхом и без.
        """
        angles = np.asarray(angles, np.float64).reshape(-1)
        energy = np.asarray(energy, np.float64).reshape(-1)
        n = int(n)
        rate = max(int(rate), 1)
        if energy.size == 0 or angles.size == 0 or energy.size != angles.size:
            self.holding = False
            self.azimuth = None
            return None
        use_ref = ref_energy is not None
        coarse_e = self._coarse_field(angles, energy)
        self.coarse_energy = coarse_e
        if self.base is None or len(self.base) != len(self._coarse) or use_ref != self._use_ref:
            self._ref = float(ref_energy or 0.0)
            self._ref_peak = self._ref
            if use_ref:
                self.base = coarse_e / (self._ref + 1e-8)
            else:
                self.base = np.maximum(coarse_e, 1e-8)
            self._to_idle()
            self._use_ref = use_ref
            self.holding = False
            return None
        if use_ref:
            self._ref = (1.0 - self.FAST) * self._ref + self.FAST * float(ref_energy)
            self._ref_peak = max(self._ref, 0.999 * self._ref_peak)
            music = self._ref > 0.08 * max(self._ref_peak, 1e-12)
            pred = np.empty(len(energy), np.float64)
            for i, az in enumerate(angles):
                pred[i] = float(self.base[self._nearest(self._coarse, float(az))]) * (self._ref + 1e-12)
            field = energy / (pred + 1e-12)
        else:
            music = True
            field = energy
        coarse_field = self._coarse_field(angles, field)
        best = int(np.argmax(coarse_field))
        need = self.ONSET if use_ref else self.QUIET_ONSET
        if speech:
            need = min(need, self.VOICE_ONSET)
        voice = bool(
            self._contrast(coarse_field, best) >= need
            and (speech or not use_ref or music)
        )
        if voice:
            self._miss = 0
            if self._run_i is None or self._circ(best, self._run_i, len(coarse_field)) > self._near(len(coarse_field)):
                self._run_i = best
                self._run = 0
            self._run += n
        else:
            self._miss += 1
            if self._miss > 1:
                self._run = 0
                self._run_i = None
        if self._phase == "idle":
            wait = n if speech else int(self.SPEECH_S * rate)
            # Без речи круг и в тишине, и при эхе. Громкий угол комнаты
            # сам по себе направление не открывает.
            allow = speech or not require_speech
            if allow and voice and self._run >= wait:
                self._begin(angles, field, coarse_field)
            else:
                self.azimuth = None
        elif self._phase == "refine":
            if speech:
                self._quiet = 0
                self._accumulate(angles, field)
            elif require_speech:
                self._quiet += n
                if self._quiet >= int(self.SILENCE_S * rate):
                    self._to_idle()
            elif not voice and self._miss > 10:
                self._to_idle()
            else:
                self._approach(angles, field)
        else:
            held = self._nearest(self._coarse, float(self._center if self._center is not None else 0.0))
            live = self._contrast(coarse_field, held)
            if speech:
                live_ok = True
                self._accumulate(angles, field)
            elif require_speech:
                live_ok = False
            elif use_ref:
                live_ok = bool(music and live >= self.RELEASE and float(coarse_field[held]) >= self.RELEASE)
            else:
                live_ok = bool(live >= self.RELEASE)
            # Один громкий кадр тишины таймер не обнуляет, одна дырка речи его не копит.
            if live_ok:
                self._above += 1
                if self._above >= 3:
                    self._quiet = 0
            else:
                self._above = 0
                self._quiet += n
                if self._quiet >= int(self.SILENCE_S * rate):
                    if use_ref:
                        self.base[held] = float(coarse_e[held]) / (self._ref + 1e-12)
                    else:
                        self.base[held] = float(coarse_e[held])
                    self._to_idle()
        self.holding = self._phase != "idle"
        if self._phase == "idle" and music:
            learned = coarse_e / (self._ref + 1e-12) if use_ref else coarse_e
            self.base = (1.0 - self.BASE) * self.base + self.BASE * learned
        return self.azimuth


def external_energy(clean: np.ndarray, raw, ref, angles: np.ndarray, rate: int, hold=None, state=None):
    """Энергия лучей и индекс луча динамика.

    raw — микрофоны до эха: самый громкий луч и есть динамик. Куда смотреть,
    пока ищем кодовое слово, решает TalkerSeek, не эта громкость: остаток
    музыки всегда громче человека. Чем сильнее луч похож на опору, тем меньше
    его вес. Возвращает (оценки, индекс луча динамика или None).
    """
    clean = np.asarray(clean, np.float32)
    angles = np.asarray(angles, np.float64).reshape(-1)
    pos = positions(clean.shape[1])
    rate = int(rate)
    ref_v = None if ref is None else np.asarray(ref, np.float32).reshape(-1)
    ref_loud = ref_v is not None and float(np.dot(ref_v, ref_v)) > 1e-8 * max(len(ref_v), 1)
    raw_m = None if raw is None else np.asarray(raw, np.float32)
    if raw_m is not None and (raw_m.shape != clean.shape):
        raw_m = None
    scores = np.zeros(len(angles), np.float64)
    coh = np.zeros(len(angles), np.float64)
    raw_e = np.zeros(len(angles), np.float64)
    for i, az in enumerate(angles):
        delay = arrival_delays(pos, float(az), rate)
        delay = delay - delay[0]
        y = delay_and_sum_fast(clean, delay)
        energy = float(np.dot(y, y)) + 1e-12
        c = _abs_corr(y, ref_v) if ref_loud else 0.0
        coh[i] = c
        scores[i] = energy * (1.0 - min(c, 0.98))
        if raw_m is not None:
            yr = delay_and_sum_fast(raw_m, delay)
            raw_e[i] = float(np.dot(yr, yr))
            if ref_loud:
                coh[i] = max(coh[i], _abs_corr(yr, ref_v))
    echo_i = None
    if ref_loud and raw_m is not None and float(raw_e.max()) > 0.0:
        echo_i = int(np.argmax(raw_e))
        if hold is not None and 0 <= int(hold) < len(raw_e):
            held = int(hold)
            # Один громкий кадр речи не перетягивает «динамик» на человека.
            if float(raw_e[echo_i]) < 1.5 * float(raw_e[held]):
                echo_i = held
    if state is not None and ref_loud and ref_v is not None:
        # Короткий кадр плохо похож на опору даже когда это эхо.
        # Накопление за доли секунды отличает отражение динамика от речи.
        a = 0.96
        yy = state.get("yy")
        yr = state.get("yr")
        if yy is None or len(yy) != len(angles):
            yy = np.zeros(len(angles), np.float64)
            yr = np.zeros(len(angles), np.float64)
            state["rr"] = 0.0
        rr = a * float(state.get("rr", 0.0)) + float(np.dot(ref_v, ref_v))
        # Повтор лучей здесь сознательный: их всего восемь, кадр короткий.
        for i, az in enumerate(angles):
            delay = arrival_delays(pos, float(az), rate)
            delay = delay - delay[0]
            y = delay_and_sum_fast(clean, delay)
            yy[i] = a * float(yy[i]) + float(np.dot(y, y))
            n = min(len(y), len(ref_v))
            yr[i] = a * float(yr[i]) + float(np.dot(y[:n], ref_v[:n]))
            long_c = abs(float(yr[i])) / math.sqrt(yy[i] * rr + 1e-12)
            scores[i] *= 1.0 - min(long_c, 0.95)
        state["yy"] = yy
        state["yr"] = yr
        state["rr"] = rr
        state["c"] = np.abs(yr) / np.sqrt(yy * rr + 1e-12)
    return scores, echo_i


def band_energy(y: np.ndarray, rate: int, lo: float = 300.0, hi: float = 3500.0) -> float:
    """Суммирует энергию спектра в заданной полосе частот."""
    y = np.asarray(y, np.float64).reshape(-1)
    if len(y) < 8:
        return 0.0
    w = np.hanning(len(y))
    spec = np.fft.rfft(y * w)
    freq = np.fft.rfftfreq(len(y), 1.0 / float(rate))
    m = (freq >= lo) & (freq <= hi)
    return float(np.sum(np.abs(spec[m]) ** 2))
