"""Кодовое слово на ноутбуке: тот же openWakeWord-исполнитель, что у колонки.

Без набора со стенда слушает обученную модель колонок (hearing/models/jarvis.onnx);
набор, присланный сервером (wake_deploy.WakeReceiver), перекрывает её.
"""
from __future__ import annotations

import logging

from . import ROOT
from .wake_deploy import effective_wake_cfg, read_active

log = logging.getLogger("laptop.wake")


class WakeDetector:
    """Обёртка OpenWakeWordDetector с моделью колонок или набором со стенда."""

    def __init__(self, cfg_wake: dict | None = None, model_dir: str = "",
                 state_dir=None):
        from jarvis_speaker.wake.oww import OpenWakeWordDetector
        wc = effective_wake_cfg(dict(cfg_wake or {}), state_dir, ROOT)
        if model_dir:
            wc["model_dir"] = model_dir
        wc.setdefault("models", ["jarvis"])
        wc.setdefault("threshold", 0.5)
        wc.setdefault("patience", 5)
        wc.setdefault("min_patience", 5)
        wc.setdefault("cooldown_s", 1.5)
        wc["manual_trigger"] = False
        wc.setdefault("log_scores_above", 0.0)
        self.cfg = wc
        self.det = OpenWakeWordDetector(wc, state_dir=state_dir)
        self.words = list(getattr(self.det, "words", []) or ["jarvis"])
        self.word = self.words[0]
        self.score = 0.0
        self.deployed = wc.get("deployed")
        self.active_config = read_active(state_dir) if state_dir else None
        self.caps = f"openwakeword:{'+'.join(self.words)}"
        log.info("Кодовое слово: %s (%s)", ", ".join(self.words),
                 wc.get("model_dir", "?"))

    def feed(self, frame: bytes) -> bool:
        """Кадр 40 мс (16 кГц, s16le, моно). True — слово сработало."""
        ok = bool(self.det.feed(frame))
        if ok:
            self.word = getattr(self.det, "word", self.word)
            self.score = float(getattr(self.det, "score", 0.0) or 0.0)
        return ok

    def reset(self):
        self.det.reset()

    def apply_server(self, listen: dict | None):
        """Порог/терпение из welcome.config.listen, как у колонки."""
        d = listen or {}
        try:
            if "min_threshold" in d or "min_patience" in d:
                self.det.set_strict(d.get("min_threshold"), d.get("min_patience"))
        except Exception as e:  # noqa: BLE001
            log.warning("Настройки кодового слова с сервера не применены: %s", e)

    def describe(self) -> str:
        return getattr(self.det, "describe", lambda: "openwakeword")()
