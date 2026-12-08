"""Создание детектора кодового слова: набор с сервера, openWakeWord или заглушка."""
import logging

from .base import WakeWordDetector

log = logging.getLogger("wake")

ENGINES = ("openwakeword", "stub")


def load_detector(cfg: dict, state_dir=None, fallback=True) -> WakeWordDetector:
    """Создать детектор по [wake].engine. Новые движки добавляются здесь.

    Если настоящий детектор не загрузился (нет numpy/onnxruntime, нет файла модели),
    колонка не падает, а работает с заглушкой: `jarvis-speaker wake` и команда
    «разбудить» из панели по-прежнему действуют. Причина пишется в журнал и видна
    в `jarvis-speaker doctor`.
    """
    from .deploy import effective_wake_cfg
    base = cfg.get("wake", {})
    wc = effective_wake_cfg(base, state_dir) if state_dir is not None else dict(base)
    if wc.get("deployed"):
        try:
            from .oww import OpenWakeWordDetector
            d = OpenWakeWordDetector(wc, state_dir)
            d.cfg_wake = wc
            log.info("Модели с сервера: набор %s (%s)", wc["deployed"].get("label") or "?",
                     wc["deployed"].get("mode") or "?")
            return d
        except Exception as e:
            if not fallback:
                raise
            log.error("Модели с сервера не загрузились (%s): слушаю модели из speaker.toml", e)
            wc = dict(base)
    det = _load(wc, state_dir, fallback)
    det.cfg_wake = wc
    return det


def _load(wc: dict, state_dir, fallback) -> WakeWordDetector:
    engine = wc.get("engine", "openwakeword")
    if engine == "stub":
        from .stub import StubDetector
        return StubDetector(state_dir)
    if engine == "openwakeword":
        try:
            from .oww import OpenWakeWordDetector
            return OpenWakeWordDetector(wc, state_dir)
        except Exception as e:
            if not fallback:
                raise
            log.error("openWakeWord не запустился: %s. Работаю с заглушкой "
                      "(jarvis-speaker wake); подробности: jarvis-speaker doctor", e)
            from .stub import StubDetector
            return StubDetector(state_dir)
    raise ValueError(f"неизвестный движок кодового слова: {engine!r} (есть: {', '.join(ENGINES)})")
