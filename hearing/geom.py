"""Квадрат ReSpeaker 4-Mic и перевод задержек в азимут.

Сторона 58,298 мм. Каналы: (0,029, 0,029), (−0,029, 0,029),
(−0,029, −0,029), (0,029, −0,029) метра. Скорость звука 343 м/с.
Позже слышит тот микрофон, к которому волна идёт дольше.
"""
from __future__ import annotations

import math

import numpy as np

SPEED = 343.0
_SIDE_M = 0.058298
_HALF = _SIDE_M / 2.0
SQUARE_XY = (
    (_HALF, _HALF),
    (-_HALF, _HALF),
    (-_HALF, -_HALF),
    (_HALF, -_HALF),
)


def positions(channels: int = 4) -> np.ndarray:
    """Координаты микрофонов квадрата, дополненные или обрезанные под число каналов."""
    pos = np.asarray(SQUARE_XY, np.float64)
    if channels > len(pos):
        pos = np.concatenate([pos, np.zeros((channels - len(pos), 2))], axis=0)
    return pos[:channels]


def beam_angles() -> np.ndarray:
    """Лучи по кругу.

    Пока играет музыка, слух считает на 16 кГц. Линейная задержка между
    отсчётами различает на этой решётке 72 направления: шаг 5°. Мельче
    соседние углы сдвигают микрофоны меньше чем на четверть отсчёта и
    звучат как один луч. В тишине плата идёт на 48 кГц и различила бы
    около 180, но сетка одна на оба режима.
    """
    return np.deg2rad(np.arange(0, 360, 5, dtype=np.float64))


def arrival_delays(pos: np.ndarray, azimuth: float, rate: int) -> np.ndarray:
    """Задержка прихода плоской волны, отсчёты. Больше — микрофон слышит позже."""
    direction = np.array([math.cos(azimuth), math.sin(azimuth)], np.float64)
    return -pos @ direction / SPEED * float(rate)


def angle_diff(a: float, b: float) -> float:
    """Модуль кратчайшей разницы двух азимутов, радианы."""
    d = (float(a) - float(b) + math.pi) % (2.0 * math.pi) - math.pi
    return abs(d)


def azimuth_of(pos, delays, rate: int):
    """Азимут по задержкам. None, если задержки почти нулевые или противоречат друг другу.

    0 — ось +x геометрии микрофонов, против часовой к +y.
    Порог противоречия взят с живого разбора на плате и масштабируется с частотой.
    """
    pos = np.asarray(pos, np.float64)
    d = np.asarray(delays, np.float64).reshape(-1)
    n = min(len(pos), len(d))
    if n < 2 or rate <= 0:
        return None
    scale = float(rate) / SPEED
    rel_scale = float(rate) / 48000.0
    ata00 = ata01 = ata11 = atb0 = atb1 = 0.0
    for i in range(1, n):
        if abs(float(d[i])) < 1e-4:
            continue
        x = -(float(pos[i, 0]) - float(pos[0, 0])) * scale
        y = -(float(pos[i, 1]) - float(pos[0, 1])) * scale
        ata00 += x * x
        ata01 += x * y
        ata11 += y * y
        atb0 += x * float(d[i])
        atb1 += y * float(d[i])
    if abs(atb0) + abs(atb1) < 1e-6:
        return None
    det = ata00 * ata11 - ata01 * ata01
    if abs(det) < 1e-9:
        return None
    ux = (atb0 * ata11 - atb1 * ata01) / det
    uy = (ata00 * atb1 - ata01 * atb0) / det
    if math.hypot(ux, uy) < 1e-3:
        return None
    err = 0.0
    count = 0
    big = 0.0
    for i in range(1, n):
        x = -(float(pos[i, 0]) - float(pos[0, 0])) * scale
        y = -(float(pos[i, 1]) - float(pos[0, 1])) * scale
        e = x * ux + y * uy - float(d[i])
        big = max(big, abs(float(d[i])))
        err += e * e
        count += 1
    if big < 0.6 * rel_scale or (count and math.sqrt(err / count) > 2.0 * rel_scale):
        return None
    return math.atan2(uy, ux)
