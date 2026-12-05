"""Обратная связь: светодиоды и анимация загрузки."""

__all__ = ["NullRing", "Ring", "ledanim", "bootanim"]


def __getattr__(name: str):
    if name in ("NullRing", "Ring"):
        from .leds import NullRing, Ring
        return {"NullRing": NullRing, "Ring": Ring}[name]
    if name == "ledanim":
        from . import ledanim
        return ledanim
    if name == "bootanim":
        from . import bootanim
        return bootanim
    raise AttributeError(name)
