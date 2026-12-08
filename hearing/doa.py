"""GCC-PHAT как в живом разборе на плате: 1000–2800 Гц, окно около 0,17 с.

Тихий частотный карман (тише сильнейшего больше чем на 14 дБ) в голосовании
не участвует. Пик ищется в пределах задержки, которая на этой решётке вообще
бывает: около 8 отсчётов на 48 кГц, с небольшим запасом.
"""
from __future__ import annotations

import math

import numpy as np

from .dsp import fractional_shift
from .geom import angle_diff, arrival_delays, azimuth_of, positions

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


def external_energy(clean: np.ndarray, raw, ref, angles: np.ndarray, rate: int, hold=None, state=None):
    """Энергия лучей, из которой убрана сама колонка.

    raw — микрофоны до эха: самый громкий и похожий на опору луч и есть динамик.
    Его не слушаем. Остальные лучи берутся уже по остатку, и чем сильнее луч
    похож на опору, тем меньше его вес: это ещё музыка, а не внешняя речь.
    Возвращает (оценки, индекс луча динамика или None).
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
        # Корпус светит вперёд и назад. Глушим обе стороны оси динамика
        # и соседние лучи: сбоку, где сидит человек, луч остаётся.
        echo = float(angles[echo_i])
        back = echo + math.pi
        for i, az in enumerate(angles):
            az = float(az)
            if angle_diff(az, echo) <= math.radians(50.0) or angle_diff(az, back) <= math.radians(50.0):
                scores[i] *= 0.02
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
