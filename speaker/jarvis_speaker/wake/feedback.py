"""Обратная связь кодового слова для панели сервера (колонка 0.11.1).

Всегда (редкие события, event wake_feed):
  fire    — сработало: оценка, порог, шагов подряд; номер диалога;
  near    — всплеск выше log_scores_above, но ниже порога;
  short   — выше порога, но меньше шагов подряд, чем нужно (min_patience);
  gate    — сработало, но в звуке нет голоса (wake/gate.py): шорох, стук;
  ignored — сработало, но колонка не могла слушать (говорит, ошибка, режим обучения).
Пока панель смотрит (command wake_watch, ~60 с), раз в 0,5 с — оценки модели
по шагам 80 мс, порог и уровень микрофона (event wake_scores) с текущим состоянием.
"""
import collections
import logging
import threading
import time

log = logging.getLogger("feedback")


class WakeFeed:
    """События кодового слова на сервер и оценки шагов, пока панель смотрит."""

    def __init__(self, send, level_fn=None):
        self._send = send                    # fn(name, data)
        self._level = level_fn or (lambda: None)
        self._lock = threading.Lock()
        self._buf = []                       # [(оценка, порог, уровень)]
        self.until = 0.0
        self._recent = collections.deque(maxlen=10)

    def watch(self, seconds: float):
        """Открыть просмотр оценок на seconds секунд, не дольше 600."""
        self.until = time.time() + max(0.0, min(600.0, float(seconds)))

    @property
    def watching(self) -> bool:
        """Окно просмотра оценок ещё не кончилось."""
        return time.time() < self.until

    def on_detector(self, kind: str, data: dict):
        """Копить шаг оценок, пока панель смотрит; near и short сразу отправить событием."""
        if kind == "scores":
            if not self.watching:
                return
            sc, thr = data.get("scores") or {}, data.get("thresholds") or {}
            if not sc:
                return
            name = max(sc, key=sc.get)
            lvl = self._level()
            with self._lock:
                self._buf.append((round(float(sc[name]), 3), round(float(thr.get(name, 0)), 3),
                                  None if lvl is None else round(float(lvl), 1)))
                del self._buf[:-200]
        elif kind in ("near", "short"):
            self.event(kind, **{k: (round(v, 3) if isinstance(v, float) else v) for k, v in data.items()})

    def event(self, kind: str, **data):
        """Послать wake_feed; near, short и gate — не чаще десяти раз за пять секунд."""
        now = time.time()
        if kind in ("near", "short", "gate"):
            # не больше 10 таких событий за 5 с: шумная комната не должна забить связь
            if len(self._recent) == self._recent.maxlen and now - self._recent[0] < 5:
                return
            self._recent.append(now)
        try:
            self._send("wake_feed", dict(data, kind=kind, at=now))
        except Exception:  # noqa: BLE001
            log.debug("обратная связь не отправлена", exc_info=True)

    def flush(self, info_fn):
        """Отправить накопленные шаги оценок событием wake_scores, пока панель смотрит."""
        if not self.watching:
            return
        with self._lock:
            buf, self._buf = self._buf, []
        try:
            self._send("wake_scores", {"at": time.time(), "step": 0.08,
                                       "s": [b[0] for b in buf], "thr": [b[1] for b in buf],
                                       "lvl": [b[2] for b in buf], "info": info_fn()})
        except Exception:  # noqa: BLE001
            log.debug("оценки не отправлены", exc_info=True)
