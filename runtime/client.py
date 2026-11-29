"""Подключение модуля к шине."""
from __future__ import annotations

import queue
import socket
import threading
import time

from .layout import bus_addr
from .wire import dump, loads


class Client:
    def __init__(self, name: str, version: str, provides: list[str]):
        self.name = name
        self.version = version
        self.provides = list(provides)
        self.inbox: queue.Queue = queue.Queue()
        self.sock: socket.socket | None = None
        self._write = threading.Lock()
        self._rest = b""

    def start(self) -> None:
        deadline = time.monotonic() + 8
        last: Exception | None = None
        while time.monotonic() < deadline:
            try:
                self.sock = socket.create_connection(bus_addr(), timeout=2)
                break
            except OSError as exc:
                last = exc
                time.sleep(0.15)
        else:
            raise ConnectionError(f"шина недоступна: {last}")
        assert self.sock is not None
        self.sock.settimeout(3)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.send("core", "hello", name=self.name, version=self.version, provides=self.provides)
        line, self._rest = _readline(self.sock, self._rest)
        self.sock.settimeout(None)
        welcome = loads(line)
        if welcome.get("type") != "welcome":
            raise ConnectionError("шина не подтвердила модуль")
        threading.Thread(target=self._read, name=f"bus-{self.name}", daemon=True).start()

    def ready(self) -> None:
        self.send("core", "ready")

    def send(self, dst: str, kind: str, **fields) -> None:
        msg = {"v": 1, "src": self.name, "dst": dst, "type": kind, **fields}
        data = dump(msg)
        sock = self.sock
        if sock is None:
            return
        with self._write:
            try:
                sock.sendall(data)
            except OSError:
                pass

    def poll(self) -> list[dict]:
        out = []
        while True:
            try:
                out.append(self.inbox.get_nowait())
            except queue.Empty:
                return out

    def close(self) -> None:
        sock = self.sock
        self.sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _read(self) -> None:
        buf = bytearray(self._rest)
        sock = self.sock
        if sock is None:
            return
        try:
            while True:
                if b"\n" not in buf:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                    continue
                line, _, buf = buf.partition(b"\n")
                if not line.strip():
                    continue
                self.inbox.put(loads(line))
        except (OSError, ValueError):
            pass


def _readline(sock: socket.socket, rest: bytes) -> tuple[bytes, bytes]:
    buf = bytearray(rest)
    while b"\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("шина закрылась")
        buf += chunk
        if len(buf) > 65536:
            raise ConnectionError("слишком длинная строка шины")
    line, _, tail = bytes(buf).partition(b"\n")
    return line, tail
