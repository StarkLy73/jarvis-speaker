"""Проверка знака GCC-PHAT и отсева источника в центре решётки.

Горизонтальная волна на квадрате 58.3 мм даёт задержку в несколько отсчётов.
Источник в центре (динамик) даёт почти нулевые задержки и не должен считаться речью.
"""
import math
import numpy as np

RATE = 48000
N = 1024
SPEED = 343.0
HALF = 0.058298 / 2.0
POS = np.array([
    [HALF, HALF],
    [-HALF, HALF],
    [-HALF, -HALF],
    [HALF, -HALF],
], dtype=np.float64)
F_LO, F_HI = 1000.0, 2800.0
MAX_LAG = 12


def delays_of(azimuth):
    direction = np.array([math.cos(azimuth), math.sin(azimuth)])
    return -POS @ direction / SPEED * RATE


def gcc_lags(x):
    specs = np.fft.rfft(x, n=N, axis=0)
    freq = np.fft.rfftfreq(N, 1.0 / RATE)
    band = np.where((freq >= F_LO) & (freq <= F_HI))[0]
    lags = np.zeros(4)
    conf = np.zeros(4)
    for c in range(1, 4):
        fa = specs[:, c]
        fb = specs[:, 0]
        cross = fa[band] * np.conj(fb[band])
        mag = np.abs(cross)
        keep = mag > 1e-8
        if keep.sum() < 8:
            continue
        unit = np.zeros(len(band), dtype=np.complex128)
        unit[keep] = cross[keep] / mag[keep]
        best = -1.0
        best_lag = 0.0
        curve = []
        for lag in range(-MAX_LAG, MAX_LAG + 1):
            phase = np.exp(1j * 2.0 * math.pi * band * lag / N)
            value = float(np.real(np.sum(unit * phase)) / keep.sum())
            curve.append(value)
            if value > best:
                best = value
                best_lag = lag
        k = int(best_lag + MAX_LAG)
        frac = 0.0
        if 0 < k < len(curve) - 1:
            y0, y1, y2 = curve[k - 1], curve[k], curve[k + 1]
            den = y0 - 2.0 * y1 + y2
            if den < 0.0:
                frac = max(-0.5, min(0.5, 0.5 * (y0 - y2) / den))
        lags[c] = best_lag + frac
        conf[c] = best
    return lags, conf


def azimuth_of(lags):
    scale = RATE / SPEED
    ata00 = ata01 = ata11 = atb0 = atb1 = 0.0
    for i in range(1, 4):
        x = -(POS[i, 0] - POS[0, 0]) * scale
        y = -(POS[i, 1] - POS[0, 1]) * scale
        ata00 += x * x
        ata01 += x * y
        ata11 += y * y
        atb0 += x * lags[i]
        atb1 += y * lags[i]
    det = ata00 * ata11 - ata01 * ata01
    ux = (atb0 * ata11 - atb1 * ata01) / det
    uy = (ata00 * atb1 - ata01 * atb0) / det
    return math.atan2(uy, ux), math.hypot(ux, uy), float(np.max(np.abs(lags[1:])))


def synth(azimuth, snr_db, rng, center=False):
    noise = rng.normal(size=(N, 4))
    # полоса 800–3200 через грубый FFT-фильтр одной общей реализации
    src = rng.normal(size=N)
    spec = np.fft.rfft(src)
    freq = np.fft.rfftfreq(N, 1.0 / RATE)
    spec[(freq < 800) | (freq > 3200)] = 0
    src = np.fft.irfft(spec, n=N)
    src /= np.sqrt(np.mean(src ** 2) + 1e-12)
    x = np.zeros((N, 4))
    if center:
        x[:] = src[:, None]
    else:
        d = delays_of(azimuth)
        d = d - np.min(d)
        for c in range(4):
            # src delayed by d[c]
            spec_c = np.fft.rfft(src)
            spec_c *= np.exp(-1j * 2.0 * math.pi * freq * d[c] / RATE)
            x[:, c] = np.fft.irfft(spec_c, n=N)
    sig = np.sqrt(np.mean(x ** 2))
    target = sig / (10 ** (snr_db / 20.0))
    x = x + noise * target
    return x


def main():
    rng = np.random.default_rng(1)
    print("azimuth  got  err  conf  maxlag")
    worst = 0.0
    for deg in range(0, 360, 15):
        az = math.radians(deg)
        errs = []
        confs = []
        for _ in range(8):
            x = synth(az, 10.0, rng)
            lags, conf = gcc_lags(x)
            got, norm, mx = azimuth_of(lags)
            err = abs((got - az + math.pi) % (2 * math.pi) - math.pi)
            errs.append(math.degrees(err))
            confs.append(float(conf[1:].mean()))
        mean = float(np.mean(errs))
        worst = max(worst, mean)
        print(f"{deg:6.0f} {math.degrees(azimuth_of(gcc_lags(synth(az, 10, rng))[0])[0]) % 360:7.1f} "
              f"{mean:5.1f} {np.mean(confs):5.2f}")
    x = synth(0.0, 10.0, rng, center=True)
    lags, conf = gcc_lags(x)
    print("center lags", np.round(lags, 2), "conf", np.round(conf, 2), "max", np.max(np.abs(lags)))
    print("worst mean err", worst)


if __name__ == "__main__":
    main()
