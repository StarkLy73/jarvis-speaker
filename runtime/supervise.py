"""Запускает три процесса. Падение одного не останавливает остальные.

Только что включённая копия на проверке: первый же выход возвращает предыдущую.
Копия, которая уже работала, перезапускается. Три выхода за минуту — тоже возврат.
"""
from __future__ import annotations

import logging
import subprocess
import sys
import threading
import time

from .bus import Broker
from .layout import MODULES
from .slots import clear_probation, launch_env, load, module_root, retreat, take_control

log = logging.getLogger("runtime")

_PROBATION_S = 3.0
_READY_S = 8.0


class Supervisor:
    def __init__(self, names: tuple[str, ...] = MODULES, extras: dict | None = None):
        self.names = tuple(names)
        self.extras = dict(extras or {})
        self.notes: list[tuple] = []
        self.broker = Broker()
        self.stop = threading.Event()
        self._lock = threading.Lock()
        self.procs: dict[str, subprocess.Popen] = {}
        self.ready: dict[str, float] = {}
        self.crashes: dict[str, list[float]] = {}
        self.gave_up: set[str] = set()
        self.probation_since: dict[str, float] = {}
        self.started: dict[str, float] = {}

    def serve(self) -> None:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
        # Файл перезагрузки мог остаться от обновления до запуска: слот уже записан в состоянии.
        take_control()
        self.broker.start()
        log.info("Шина %s:%s", *self.broker.addr)
        for name in self.names:
            self.start_module(name)
        while not self.stop.is_set():
            self._drain()
            self._watch()
            self._control()
            self.stop.wait(0.1)
        log.info("Ядро остановлено")

    def shutdown(self) -> None:
        self.stop.set()
        for name in list(self.names):
            self._stop_proc(name)
        self.broker.close()

    def start_module(self, name: str) -> None:
        if self.stop.is_set() or name in self.gave_up:
            return
        cmd = [sys.executable, "-m", name]
        if name == "hearing":
            cmd.append("--bus")
        cmd.extend(self.extras.get(name) or [])
        proc = subprocess.Popen(cmd, cwd=str(module_root(name)), env=launch_env(name))
        with self._lock:
            self.procs[name] = proc
        self.started[name] = time.monotonic()
        where = load()[name]["current"] or "исходный код"
        log.info("Запущен %s pid %s (%s)", name, proc.pid, where)
        self.notes.append(("start", name, proc.pid))

    def _stop_proc(self, name: str) -> None:
        with self._lock:
            proc = self.procs.pop(name, None)
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)

    def _drain(self) -> None:
        for msg in self.broker.pull():
            if msg.get("type") != "ready":
                continue
            name = str(msg.get("src") or "")
            self.ready[name] = time.monotonic()
            self.notes.append(("ready", name))
            log.info("%s готов", name)

    def _watch(self) -> None:
        now = time.monotonic()
        for name in self.names:
            if not load()[name]["probation"]:
                self.probation_since.pop(name, None)
                continue
            since = self.probation_since.setdefault(name, now)
            stamp = self.ready.get(name)
            if stamp is None or stamp < since or now - stamp < _PROBATION_S:
                continue
            clear_probation(name)
            self.probation_since.pop(name, None)
            log.info("%s прошёл проверку", name)
        for name in self.names:
            if not load()[name]["probation"] or name in self.ready:
                continue
            with self._lock:
                proc = self.procs.get(name)
            if proc is None or proc.poll() is not None:
                continue
            if now - self.started.get(name, now) < _READY_S:
                continue
            self._stop_proc(name)
            self._retreat(name, "не сообщил готовность")
        with self._lock:
            items = list(self.procs.items())
        for name, proc in items:
            code = proc.poll()
            if code is None:
                continue
            self._on_exit(name, code)

    def _on_exit(self, name: str, code: int) -> None:
        if self.stop.is_set():
            with self._lock:
                self.procs.pop(name, None)
            return
        with self._lock:
            current = self.procs.get(name)
            if current is not None and current.poll() is None:
                return
            self.procs.pop(name, None)
        self.ready.pop(name, None)
        if name in self.gave_up:
            return
        log.warning("%s вышел с кодом %s", name, code)
        self._peers(name)
        state = load()[name]
        if state["probation"]:
            self._retreat(name, "не прошёл проверку")
            return
        recent = [t for t in self.crashes.get(name, []) if time.monotonic() - t < 60]
        recent.append(time.monotonic())
        self.crashes[name] = recent
        if len(recent) >= 3:
            self._retreat(name, "три выхода за минуту")
            return
        self.start_module(name)

    def _retreat(self, name: str, why: str) -> None:
        where = retreat(name)
        self.notes.append(("retreat", name, where))
        log.warning("%s: %s, возврат → %s", name, why, where)
        if where == "stop":
            self.gave_up.add(name)
            log.error("%s остановлен. Остальные модули работают", name)
            return
        self.crashes.pop(name, None)
        self.start_module(name)

    def _control(self) -> None:
        data = take_control()
        if not data or data.get("op") != "reload":
            return
        name = str(data.get("name") or "")
        if name not in self.names:
            return
        log.info("Переключаю %s", name)
        self.gave_up.discard(name)
        self.crashes.pop(name, None)
        self.ready.pop(name, None)
        self.probation_since[name] = time.monotonic()
        self._stop_proc(name)
        self.start_module(name)

    def _peers(self, name: str) -> None:
        # Музыка не зависит от слуха. Обрыв связи гасит недоигранный звук сервера.
        if name == "playback":
            self.tell("link", "peer_down", name="playback")
        elif name == "link":
            self.tell("playback", "stop", play="*")

    def tell(self, dst: str, kind: str, **fields) -> None:
        self.broker.send(dst, {"v": 1, "src": "core", "dst": dst, "type": kind, **fields})
