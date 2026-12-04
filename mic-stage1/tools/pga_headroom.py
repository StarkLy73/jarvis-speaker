"""Пик и RMS микрофона при двух PGA. Тишина и музыка."""
import os
import subprocess
import wave

import numpy as np

FULL = 524288.0


def set_pga(db: int) -> None:
    for i in range(1, 5):
        subprocess.check_call(
            ["amixer", "-q", "-c", "seeed4micvoicec", "cset", f"name=ADC{i} PGA gain", str(db)]
        )


def measure(path: str):
    with wave.open(path) as handle:
        frames = handle.readframes(handle.getnframes())
        channels = handle.getnchannels()
    useful = np.frombuffer(frames, dtype="<i4").reshape(-1, channels) >> 12
    peak = int(np.max(np.abs(useful)))
    rms = float(np.sqrt(np.mean(useful.astype(np.float64) ** 2)))
    return peak, rms


def db(value: float) -> float:
    return 20.0 * np.log10(max(value, 1.0) / FULL)


def capture(tag: str, db_value: int, ref: str) -> None:
    set_pga(db_value)
    out = f"/tmp/pga-{tag}-{db_value}"
    os.makedirs(out, exist_ok=True)
    subprocess.check_call(
        ["./build/steer_pipeline", "hw:1,0", "plughw:Headphones", ref, "4", out],
        cwd="/home/jarvis/mic-stage1",
    )
    peak, rms = measure(out + "/mic.wav")
    print(
        f"{tag} pga {db_value} peak_dbfs {db(peak):.1f} rms_dbfs {db(rms):.1f}",
        flush=True,
    )


if __name__ == "__main__":
    for gain in (24, 31):
        capture("silence", gain, "/tmp/silence.s16")
    for gain in (24, 31):
        capture("music", gain, "/tmp/music.s16")
    set_pga(24)
    print("PGA_RESTORED 24", flush=True)
