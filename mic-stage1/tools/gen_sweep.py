#!/usr/bin/env python3
"""Логарифмический свип 120 Гц → 6000 Гц для проверки линейного эха.

Один проход 4 с, четыре повтора. Амплитуда 0.35 от полной шкалы s16.
Края каждого прохода приглушены на 15 мс, чтобы щелчок не становился пиком корреляции.
"""

import math
import struct
from pathlib import Path

RATE = 48000
F0 = 120.0
F1 = 6000.0
SWEEP_S = 4.0
REPEATS = 4
AMP = 0.35
FADE_S = 0.015
OUT = Path("/tmp/sweep.s16")


def sweep() -> bytes:
    count = int(RATE * SWEEP_S)
    fade = int(RATE * FADE_S)
    ratio = math.log(F1 / F0)
    scale = 2.0 * math.pi * F0 * SWEEP_S / ratio
    frames = bytearray()
    peak = 0
    for _ in range(REPEATS):
        for index in range(count):
            env = 1.0
            if index < fade:
                env = index / fade
            elif index > count - fade:
                env = (count - index) / fade
            time_s = index / RATE
            phase = scale * (math.exp(ratio * time_s / SWEEP_S) - 1.0)
            value = int(AMP * 32767.0 * env * math.sin(phase))
            peak = max(peak, abs(value))
            frames += struct.pack("<h", value)
    return bytes(frames), peak


def main() -> None:
    data, peak = sweep()
    OUT.write_bytes(data)
    seconds = len(data) / 2 / RATE
    print(f"wrote {OUT} bytes={len(data)} seconds={seconds:.2f} peak={peak}")


if __name__ == "__main__":
    main()
