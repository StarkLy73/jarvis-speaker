"""Отладка: монитор, записи срабатываний, doctor."""
from .monitor import Monitor, local_ip
from .clips import ClipStore

__all__ = ["Monitor", "local_ip", "ClipStore", "run_demo", "run_doctor"]


def __getattr__(name: str):
    if name in ("run_demo", "run_doctor"):
        from . import doctor
        return getattr(doctor, name)
    raise AttributeError(name)
