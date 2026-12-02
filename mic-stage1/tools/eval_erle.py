#!/usr/bin/env python3
"""ERLE: микрофоны против цифровой опоры, которая ушла в aplay.

Опора сдвигается на найденную задержку тракта. Дальше работает тот же
короткий частотный фильтр, что в hearing/aec.py, хвост 80 мс.
"""

from __future__ import annotations

import importlib.util
import math
import sys
import wave
from pathlib import Path

import numpy as np

AEC_PATH = Path("/home/jarvis/hearing-fw/hearing/aec.py")


def load_mics(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path)) as handle:
        channels = handle.getnchannels()
        width = handle.getsampwidth()
        rate = handle.getframerate()
        raw = handle.readframes(handle.getnframes())
    if channels != 4 or width != 4:
        raise SystemExit(f"ожидался S32 4 канала, получено channels={channels} width={width}")
    pcm = np.frombuffer(raw, dtype="<i4").reshape(-1, 4).astype(np.float32)
    return pcm / np.float32(2147483648.0), rate


def load_ref(path: Path) -> np.ndarray:
    raw = path.read_bytes()
    if len(raw) % 2:
        raw = raw[:-1]
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / np.float32(32768.0)


def leading_lag(mic: np.ndarray, ref: np.ndarray, rate: int, max_s: float = 2.0) -> tuple[int, float]:
    """На сколько отсчётов опора раньше микрофона. Шаг 4 мс, затем уточнение."""
    window = min(len(mic), rate)
    mic_w = mic[:window] - np.mean(mic[:window])
    mic_norm = float(np.linalg.norm(mic_w)) + 1e-12
    step = max(1, rate // 250)
    max_lag = min(len(ref) - window - 1, int(max_s * rate))
    best_lag = 0
    best = 0.0
    for lag in range(0, max(1, max_lag), step):
        segment = ref[lag:lag + window]
        segment = segment - np.mean(segment)
        coef = float(np.dot(mic_w, segment)) / (mic_norm * (float(np.linalg.norm(segment)) + 1e-12))
        if abs(coef) > abs(best):
            best = coef
            best_lag = lag
    refine = range(max(0, best_lag - step), min(max_lag, best_lag + step + 1))
    for lag in refine:
        segment = ref[lag:lag + window]
        segment = segment - np.mean(segment)
        coef = float(np.dot(mic_w, segment)) / (mic_norm * (float(np.linalg.norm(segment)) + 1e-12))
        if abs(coef) > abs(best):
            best = coef
            best_lag = lag
    return best_lag, best


def erle_db(mic: np.ndarray, residual: np.ndarray) -> float:
    power_m = float(np.dot(mic, mic))
    power_e = float(np.dot(residual, residual))
    if power_m < 1e-12 or power_e < 1e-18:
        return float("nan")
    return 10.0 * math.log10(power_m / power_e)


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit("usage: eval_erle.py capture.wav ref.s16")
    mics, rate = load_mics(Path(sys.argv[1]))
    ref = load_ref(Path(sys.argv[2]))
    mix = mics.mean(axis=1)
    lag, coef = leading_lag(mix, ref, rate)
    aligned = np.zeros(len(mics), np.float32)
    take = min(len(mics), max(0, len(ref) - lag))
    if take:
        aligned[:take] = ref[lag:lag + take]

    spec = importlib.util.spec_from_file_location("hearing_aec", AEC_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    block = max(1, int(round(rate * 0.020)))
    parts = max(3, min(8, int(math.ceil(80.0 / 20.0))))
    filters = [module.EchoFilter(parts, block, rate) for _ in range(4)]

    linear = np.empty_like(mics)
    emitted = np.empty_like(mics)
    for start in range(0, len(mics) - block + 1, block):
        piece = aligned[start:start + block]
        for channel, flt in enumerate(filters):
            heard = mics[start:start + block, channel]
            out, echo, _active = flt.process(heard, piece, adapt=True)
            emitted[start:start + block, channel] = out
            linear[start:start + block, channel] = heard - echo
    usable = (len(mics) // block) * block
    # Первые 1.5 с фильтр ещё ищет путь. ERLE считаем после этого.
    skip = min(usable, int(1.5 * rate))
    if usable - skip < rate:
        skip = 0
    erle_lin = []
    erle_out = []
    rms = []
    for channel in range(4):
        heard = mics[skip:usable, channel]
        erle_lin.append(erle_db(heard, linear[skip:usable, channel]))
        erle_out.append(erle_db(heard, emitted[skip:usable, channel]))
        rms.append(math.sqrt(float(np.dot(heard, heard)) / max(1, len(heard))))
    print(
        "lag_ms={:.1f} corr={:.3f} rms={} erle_linear_db={} erle_emitted_db={}".format(
            1000.0 * lag / rate,
            coef,
            ",".join(f"{value:.8f}" for value in rms),
            ",".join(f"{value:.2f}" for value in erle_lin),
            ",".join(f"{value:.2f}" for value in erle_out),
        )
    )


if __name__ == "__main__":
    main()
