"""Уровень кадра для модели кодового слова.

Эхоподавление убирает музыку и вместе с ней сажает голос: остаток бывает на 15–18 дБ
тише, чем слово без музыки, и openWakeWord его теряет. Серверу и предзаписи уходит
кадр как есть. Копия для детектора, только пока играет опора (музыка, ответ), поднимается
к −20 дБ, не больше чем на 18 дБ и не из тишины.
"""
from jarvis_speaker.audio.levels import apply_gain, frame_db

TARGET_DB = -20.0
MAX_GAIN_DB = 18.0
QUIET_DB = -60.0


class WakeNorm:
    """Пока играет опора, подтягивать кадр детектора к −20 дБ, не больше чем на 18 и не из тишины."""

    def __init__(self):
        self.level = -80.0
        self.gain_db = 0.0

    def apply(self, frame: bytes, playing: bool) -> bytes:
        """Сгладить уровень кадра и усилить его, только если опора играет и это не тишина."""
        rms = frame_db(frame)
        if rms > self.level:
            self.level = 0.45 * self.level + 0.55 * rms
        else:
            self.level = 0.8 * self.level + 0.2 * rms
        if playing and self.level > QUIET_DB:
            want = min(MAX_GAIN_DB, max(0.0, TARGET_DB - self.level))
        else:
            want = 0.0
        step = 0.55 if want > self.gain_db else 0.25
        self.gain_db += (want - self.gain_db) * step
        if self.gain_db < 0.5:
            return frame
        return apply_gain(frame, 10 ** (self.gain_db / 20.0))
