"""Три прогона кодового слова: как есть и со сдвигами +40 мс и +80 мс.

Сдвиги — время, не старые 40 и 80 отсчётов 16 кГц. Пока идёт проверка, запись
фразы после порога уже копится и от проверки не зависит.
"""
from __future__ import annotations

OUT_RATE = 16000
SHIFTS_MS = (0, 40, 80)
POST_MS = 200


def shift_samples(ms: float, rate: int = OUT_RATE) -> int:
    """Перевести миллисекунды в число отсчётов частоты rate."""
    return int(round(float(ms) * int(rate) / 1000.0))


def confirm_pcm(pcm, score_fn, threshold: float, shifts_ms=SHIFTS_MS, rate: int = OUT_RATE):
    """score_fn(кусок int16) → оценка. Слово принято, только если все сдвиги не ниже порога.

    Возвращает (принято, список оценок). Запись фразы эта функция не трогает.
    """
    import numpy as np
    pcm = np.asarray(pcm)
    scores = []
    for ms in shifts_ms:
        off = shift_samples(ms, rate)
        chunk = pcm[off:]
        scores.append(float(score_fn(chunk)))
    ok = len(scores) == len(tuple(shifts_ms)) and all(s >= float(threshold) for s in scores)
    return ok, scores


class CommandCapture:
    """Фраза после порога. Подтверждение её не останавливает и не выкидывает само."""

    def __init__(self, post_samples: int):
        self.need = int(post_samples)
        self.after = 0
        self.frames: list[bytes] = []
        self.active = False

    def start(self, frame: bytes):
        """Начать запись фразы с этого кадра."""
        self.active = True
        self.frames = [frame]
        self.after = 0

    def push(self, frame: bytes):
        """Добавить кадр к фразе и посчитать его отсчёты, если запись уже идёт."""
        if not self.active:
            return
        self.frames.append(frame)
        self.after += len(frame) // 2

    def ready(self) -> bool:
        """Запись идёт и после старта набрано не меньше нужных отсчётов."""
        return self.active and self.after >= self.need

    def finish(self, ok: bool) -> list[bytes]:
        """Отдать накопленные кадры и очистить запись; при отказе вернуть пустой список."""
        frames = self.frames
        self.frames = []
        self.active = False
        self.after = 0
        return frames if ok else []
