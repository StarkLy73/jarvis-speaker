"""Заглушка кодового слова. Срабатывает от:
  * Enter в консоли;
  * файла-триггера <каталог состояния>/wake  (команда `jarvis-speaker wake`);
  * сигнала SIGUSR1 процессу (kill -USR1 <pid>).
"""
import logging
import os
import signal
import sys
import threading
import time

from .base import WakeWordDetector

log = logging.getLogger("wake.stub")


class StubDetector(WakeWordDetector):
    """Детектор без модели: срабатывает от Enter, файла wake или сигнала SIGUSR1."""

    name = "stub"

    def __init__(self, state_dir=None, quiet=False):
        self._flag = threading.Event()
        self._file = os.path.join(str(state_dir), "wake") if state_dir else None
        self._next_check = 0.0
        try:
            signal.signal(signal.SIGUSR1, lambda *_: self.trigger())
        except (ValueError, AttributeError):
            pass
        if sys.stdin is not None and sys.stdin.isatty():
            threading.Thread(target=self._stdin_loop, daemon=True).start()
            if not quiet:
                log.info("Заглушка кодового слова: нажмите Enter")
        elif not quiet:
            log.info("Заглушка кодового слова: команда `jarvis-speaker wake`")
        if self._file:
            self._remove_file()      # старый файл не должен сработать при запуске

    def _stdin_loop(self):
        try:
            for _ in sys.stdin:
                self.trigger()
        except Exception:
            pass

    def trigger(self):
        """Поднять флаг срабатывания."""
        self._flag.set()

    def _remove_file(self) -> bool:
        try:
            os.unlink(self._file)
            return True
        except OSError:
            return False

    def _poll_file(self):
        now = time.monotonic()
        if self._file and now >= self._next_check:
            self._next_check = now + 0.2
            if self._remove_file():
                self._flag.set()

    def pending(self) -> bool:
        """Проверить файл wake и сказать, поднят ли флаг срабатывания."""
        self._poll_file()
        return self._flag.is_set()

    def feed(self, frame: bytes) -> bool:
        """Если флаг поднят, снять его и один раз вернуть True."""
        self._poll_file()
        if self._flag.is_set():
            self._flag.clear()
            return True
        return False

    def reset(self) -> None:
        """Снять флаг срабатывания."""
        self._flag.clear()
