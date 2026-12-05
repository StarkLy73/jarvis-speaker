"""Направление на AC108 и сектор из 2–3 светодиодов. Без колонки и без numpy.

Плата отдаёт S32_LE, 4 канала, 8–48 кГц. Младшие 12 бит всегда нули
(данные в старших 20). В расчёт берутся старшие 16 бит, как S16.
"""
import math
import os
import struct
import subprocess
import sys
import time
import wave

RATE = 48000
SPEED = 343.0
HALF = 0.058298 / 2.0
# MIC1..4 по часовой от (+x,+y), как в тракте колонки.
POS = (
    (HALF, HALF),
    (-HALF, HALF),
    (-HALF, -HALF),
    (HALF, -HALF),
)
CYAN = (0, 190, 255)


def record(path, seconds):
    subprocess.check_call([
        "arecord", "-D", "hw:seeed4micvoicec,0", "-f", "S32_LE",
        "-r", str(RATE), "-c", "4", "-d", str(seconds), path,
    ])


def load_s16(path):
    with wave.open(path) as w:
        if w.getnchannels() != 4 or w.getsampwidth() != 4:
            raise SystemExit(f"жду 4×S32, пришло {w.getnchannels()}×{w.getsampwidth()*8}")
        raw = w.readframes(w.getnframes())
    n = len(raw) // 4
    vals = struct.unpack("<" + "i" * n, raw)
    ch = [vals[i::4] for i in range(4)]
    # старшие 16 бит
    return [[s >> 16 for s in c] for c in ch]


def levels(ch):
    out = []
    for s in ch:
        rms = math.sqrt(sum(x * x for x in s) / len(s))
        peak = max(abs(x) for x in s)
        db = 20 * math.log10(rms / 32768.0 + 1e-12)
        out.append((rms, peak, db))
    return out


def delay(a, b, max_lag=12):
    """Задержка a относительно b. a[n] ≈ b[n − lag]."""
    a = [x - sum(a) / len(a) for x in a]
    b = [x - sum(b) / len(b) for x in b]
    n = min(len(a), len(b))
    best_k, best = 0, -1e300
    scores = {}
    for lag in range(-max_lag, max_lag + 1):
        acc = 0.0
        if lag >= 0:
            for i in range(lag, n):
                acc += a[i] * b[i - lag]
        else:
            for i in range(-lag, n):
                acc += a[i + lag] * b[i]
        scores[lag] = acc
        if acc > best:
            best, best_k = acc, lag
    y0 = scores.get(best_k - 1, best)
    y1 = scores[best_k]
    y2 = scores.get(best_k + 1, best)
    den = y0 - 2 * y1 + y2
    frac = 0.0
    if den < 0:
        frac = max(-0.5, min(0.5, 0.5 * (y0 - y2) / den))
    return best_k + frac


def azimuth(delays):
    rel = []
    b = []
    p0 = POS[0]
    scale = RATE / SPEED
    for i in range(1, 4):
        dx = -(POS[i][0] - p0[0]) * scale
        dy = -(POS[i][1] - p0[1]) * scale
        rel.append((dx, dy))
        b.append(delays[i])
    # нормальные уравнения 2×2
    ata = [[0.0, 0.0], [0.0, 0.0]]
    atb = [0.0, 0.0]
    for (x, y), bi in zip(rel, b):
        ata[0][0] += x * x
        ata[0][1] += x * y
        ata[1][0] += y * x
        ata[1][1] += y * y
        atb[0] += x * bi
        atb[1] += y * bi
    det = ata[0][0] * ata[1][1] - ata[0][1] * ata[1][0]
    if abs(det) < 1e-9:
        return None
    ux = (atb[0] * ata[1][1] - atb[1] * ata[0][1]) / det
    uy = (ata[0][0] * atb[1] - ata[1][0] * atb[0]) / det
    if math.hypot(ux, uy) < 1e-3:
        return None
    return math.atan2(uy, ux)


def sector(azimuth_rad, n=12):
    step = 2 * math.pi / n
    frac = ((math.pi / 2 - azimuth_rad) / step) % n
    center = int(math.floor(frac + 0.5)) % n
    delta = (frac - center + n / 2) % n - n / 2
    px = [(0, 0, 0)] * n
    if abs(delta) >= 0.35:
        other = (center + (1 if delta > 0 else -1)) % n
        near = max(1e-6, 1.0 - abs(delta))
        far = abs(delta)
        m = max(near, far)
        px[center] = scale(CYAN, near / m)
        px[other] = scale(CYAN, far / m)
    else:
        px[center] = CYAN
        px[(center - 1) % n] = scale(CYAN, 0.4)
        px[(center + 1) % n] = scale(CYAN, 0.4)
    return px


def scale(color, k):
    k = max(0.0, min(1.0, k))
    return tuple(int(c * k) for c in color)


def show(pixels, brightness=16):
    dev = "/dev/spidev0.0"
    if not os.path.exists(dev):
        print("SPI нет, светодиоды не зажжены", flush=True)
        return
    buf = bytearray(b"\x00" * 4)
    bright = 0xE0 | max(1, min(31, int(brightness)))
    for r, g, b in pixels:
        buf += bytes((bright, b, g, r))
    buf += b"\xff" * 8
    fd = os.open(dev, os.O_WRONLY)
    try:
        os.write(fd, buf)
    finally:
        os.close(fd)


def spin(turns=3, step_s=0.11):
    """Один огонёк по кругу, по часовой, чтобы было видно, что кольцо живо."""
    n = 12
    print("круг по кольцу", flush=True)
    for t in range(turns * n):
        px = [(0, 0, 0)] * n
        i = t % n
        px[i] = (0, 220, 255)
        px[(i - 1) % n] = (0, 50, 70)
        show(px, brightness=31)
        time.sleep(step_s)
    show([(0, 0, 0)] * n, brightness=1)


def main():
    args = [a for a in sys.argv[1:] if a != "--spin"]
    seconds = int(args[0]) if args else 2
    if "--spin" in sys.argv:
        spin()
    path = "/tmp/ac108-dir.wav"
    print(f"запись {seconds} с, говорите сейчас", flush=True)
    record(path, seconds)
    ch = load_s16(path)
    for i, (rms, peak, db) in enumerate(levels(ch), 1):
        print(f"канал {i}: {db:.1f} дБFS, пик {peak}")
    # короче корреляция: середина секунды, чтобы уложиться в процессор
    # Самый громкий кусок 2048 отсчётов: на Pi чистый Python иначе считает десятки секунд.
    win = 2048
    energy = []
    step = 256
    base = ch[0]
    for i in range(0, len(base) - win, step):
        energy.append(sum(x * x for x in base[i:i + win]))
    start = energy.index(max(energy)) * step if energy else 0
    mid = [c[start:start + win] for c in ch]
    delays = [0.0] + [delay(mid[i], mid[0]) for i in range(1, 4)]
    print("задержки, отсчёты:", " ".join(f"{d:+.2f}" for d in delays))
    az = azimuth(delays)
    if az is None:
        print("направления нет")
        return
    az = math.pi - az + math.pi / 2.0
    deg = math.degrees(az) % 360
    print(f"азимут {deg:.0f}°")
    px = sector(az)
    lit = [i for i, c in enumerate(px) if sum(c)]
    print("светодиоды", lit)
    show(px)


if __name__ == "__main__":
    main()
