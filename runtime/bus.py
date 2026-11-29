"""Локальная шина. Модули не импортируют друг друга: строка JSON уходит соседу по имени."""
from __future__ import annotations

import json
import queue
import socket
import threading
from collections import deque

from .layout import bus_addr
from .wire import dump, loads


class Broker:
    def __init__(self):
        self.trace: list[dict] = []
        self._core: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._clients: dict[str, socket.socket] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._held: dict[str, deque] = {}
        host, port = bus_addr()
        self.addr = (host, port)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(self.addr)
        self._sock.listen(8)
        self._sock.settimeout(0.3)

    def start(self) -> None:
        threading.Thread(target=self._accept, name="bus", daemon=True).start()

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        with self._lock:
            socks = list(self._clients.values())
            self._clients.clear()
        for sock in socks:
            try:
                sock.close()
            except OSError:
                pass

    def pull(self) -> list[dict]:
        out = []
        while True:
            try:
                out.append(self._core.get_nowait())
            except queue.Empty:
                return out

    def send(self, dst: str, msg: dict) -> None:
        self._deliver(dst, msg)

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._read, args=(conn,), daemon=True).start()

    def _read(self, conn: socket.socket) -> None:
        buf = bytearray()
        name = ""
        try:
            while not self._stop.is_set():
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, _, buf = buf.partition(b"\n")
                    if len(line) > 65536:
                        return
                    if not line.strip():
                        continue
                    msg = loads(line)
                    if not name:
                        if msg.get("type") != "hello" or not msg.get("name"):
                            return
                        name = str(msg["name"])
                        self._register(name, conn)
                        try:
                            conn.sendall(dump({"v": 1, "src": "core", "dst": name, "type": "welcome"}))
                        except OSError:
                            return
                        continue
                    msg["src"] = name
                    msg.setdefault("v", 1)
                    self.trace.append(dict(msg))
                    dst = str(msg.get("dst") or "")
                    if dst == "core":
                        self._core.put(msg)
                    elif dst:
                        self._deliver(dst, msg)
        except (OSError, ValueError, json.JSONDecodeError):
            pass
        finally:
            self._forget(name, conn)
            try:
                conn.close()
            except OSError:
                pass

    def _register(self, name: str, conn: socket.socket) -> None:
        with self._lock:
            old = self._clients.get(name)
            self._clients[name] = conn
            self._locks.setdefault(name, threading.Lock())
            held = self._held.pop(name, deque())
        if old is not None and old is not conn:
            try:
                old.close()
            except OSError:
                pass
        for msg in held:
            self._deliver(name, msg)

    def _forget(self, name: str, conn: socket.socket) -> None:
        if not name:
            return
        with self._lock:
            if self._clients.get(name) is conn:
                self._clients.pop(name, None)

    def _deliver(self, dst: str, msg: dict) -> None:
        with self._lock:
            sock = self._clients.get(dst)
            lock = self._locks.get(dst)
            if sock is None or lock is None:
                box = self._held.setdefault(dst, deque(maxlen=32))
                box.append(dict(msg))
                return
        try:
            with lock:
                sock.sendall(dump(msg))
        except OSError:
            self._forget(dst, sock)

