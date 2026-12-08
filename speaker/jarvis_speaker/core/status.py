"""StatusResolver: показываемое состояние колонки = функция фактов.

Порядок включения устройств не важен: любая последовательность событий
сходится к одному и тому же состоянию (раздел 6 документа).
"""
import logging
import threading
import time

log = logging.getLogger("status")

# verify — кодовое слово услышано, сервер проверяет его Whisper: кольцо и экран
# показывают «ready» (app._on_display_state), тон не звучит
PHASES = ("verify", "wake", "listen", "think", "speak")
_WAITING = {"boot", "no_network", "searching_server", "pending_approval"}


def compute(f: dict, now: float) -> str:
    """Приоритет сверху вниз, побеждает первое совпадение."""
    if not f["booted"]:
        return "boot"
    if not f["net_up"]:
        return "no_network"
    if f["link"] in ("down", "connecting"):
        return "searching_server"
    if f["link"] == "pending":
        return "pending_approval"
    if f["muted"]:
        return "muted"
    if f.get("training"):
        return "training"        # режим обучения: звук идёт на стенд, кодовое слово молчит
    if f["error_until"] > now:
        return "error"
    if f["phase"] in PHASES:
        return f["phase"]
    return "ready"


class StatusResolver:
    """Хранит факты, вычисляет состояние, вызывает on_state и play."""

    def __init__(self, on_state=None, play=None, wake_ack=True):
        self._f = {"booted": False, "net_up": False, "link": "down",
                   "muted": False, "training": False, "error_until": 0.0, "phase": None}
        self._skip_ack = False
        self.state = "boot"
        self._on_state = on_state
        self._play = play
        self._wake_ack = wake_ack
        self._lock = threading.RLock()
        self._net_was_up = False
        self._link_was_up = False

    def facts(self) -> dict:
        """Возвращает копию текущих фактов состояния."""
        with self._lock:
            return dict(self._f)

    def refresh(self) -> None:
        """Заново вычисляет состояние, не меняя факты."""
        self.update()

    def update(self, **facts) -> str:
        """Записывает факты, вычисляет состояние и вызывает смену экрана и тоны."""
        with self._lock:
            self._f.update(facts)
            f = self._f
            if f["net_up"]:
                self._net_was_up = True
            if f["link"] == "up":
                self._link_was_up = True
            old = self.state
            new = compute(f, time.time())
            sounds = []
            if new != old:
                self.state = new
                sounds = self._transition(old, new)
        if new != old:
            log.info("Состояние: %s -> %s", old, new)
            if self._on_state:
                self._on_state(new)
            if self._play:
                for s in sounds:
                    self._play(s)
        return new

    def _transition(self, old: str, new: str) -> list:
        """Какие тоны играть при входе в состояние (раздел 6)."""
        out = []
        if new == "no_network":
            if self._net_was_up:
                out.append("net_lost")
            self._net_was_up = False
            self._link_was_up = False
        elif new == "searching_server":
            if self._link_was_up:
                out.append("link_lost")
            self._link_was_up = False
        elif new == "pending_approval":
            out.append("pairing")
        elif new == "ready":
            if old in _WAITING:
                out.append("connected")
        elif new == "wake":
            if self._wake_ack and not self._skip_ack:
                out.append("ack")
            self._skip_ack = False
        elif new == "error":
            out.append("error")
        elif new == "muted":
            out.append("muted")
        elif new == "training":
            out.append("training")
        if old == "training" and new != "training":
            out.append("training_off")
        return out

    def skip_next_ack(self):
        """Следующее «wake» без тона (интонация «шёпот»: ответить тихо, без сигнала)."""
        with self._lock:
            self._skip_ack = True
