"""Порог выше после ложных срабатываний (колонка 0.11.0).

Сервер перепроверяет кодовое слово Whisper и, если слова не было, заканчивает
диалог (turn_end reason=no_wake). Несколько таких подряд — значит, рядом
разговаривают или работает телевизор: колонка на время становится строже.
Каждый отказ прибавляет step к порогу (не больше max), прибавка тает за decay_s.
Подтверждённое кодовое слово снимает половину прибавки.
"""
import threading
import time

DEFAULTS = {"enabled": True, "step": 0.07, "max": 0.21, "decay_s": 240.0}


class RejectPenalty:
    """Прибавка к порогу после отказов: растёт на step, не выше max и тает за decay_s."""

    def __init__(self, cfg: dict = None, clock=time.monotonic):
        self.cfg = dict(DEFAULTS, **(cfg or {}))
        self._clock = clock
        self._value = 0.0
        self._t = clock()
        self._lock = threading.Lock()

    def configure(self, **kw):
        """Обновить поля штрафа, пропуская пустые значения."""
        with self._lock:
            self.cfg.update({k: v for k, v in kw.items() if v is not None})

    def _decayed(self, now) -> float:
        d = float(self.cfg["decay_s"]) or 1.0
        rate = float(self.cfg["max"]) / d
        return max(0.0, self._value - rate * (now - self._t))

    def value(self) -> float:
        """Текущая прибавка с учётом таяния; 0, если штраф выключен."""
        if not self.cfg.get("enabled", True):
            return 0.0
        with self._lock:
            now = self._clock()
            self._value = self._decayed(now)
            self._t = now
            return self._value

    def reject(self) -> float:
        """После отказа прибавить step, не поднимаясь выше max, и вернуть новое значение."""
        with self._lock:
            now = self._clock()
            self._value = min(float(self.cfg["max"]), self._decayed(now) + float(self.cfg["step"]))
            self._t = now
            return self._value

    def confirmed(self) -> None:
        """После подтверждённого слова оставить половину текущей прибавки."""
        with self._lock:
            now = self._clock()
            self._value = self._decayed(now) / 2
            self._t = now
