"""Кадры звука. Порядок внутри одного сокета сохраняется.

4 байта длины (big-endian), затем байт вида и тело.
Вид 1 — JSON, вид 2 — PCM s16le, вид 3 — конец потока.
"""
from __future__ import annotations

import json
import queue
import socket
import struct
import threading

KIND_JSON = 1
KIND_PCM = 2
KIND_EOS = 3
_MAX = 1_000_000


def write_frame(sock: socket.socket, kind: int, payload: bytes) -> None:
    body = bytes((kind,)) + payload
    sock.sendall(struct.pack(">I", len(body)) + body)


def read_exact(sock: socket.socket, n: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return bytes(buf)


def read_frame(sock: socket.socket) -> tuple[int, bytes] | None:
    header = read_exact(sock, 4)
    if header is None:
        return None
    n = struct.unpack(">I", header)[0]
    if n < 1 or n > _MAX:
        raise ValueError(f"кадр длиной {n}")
    body = read_exact(sock, n)
    if body is None:
        return None
    return body[0], body[1:]


class FrameServer:
    """Слушает порт. Пишет кадры в единственного клиента. Поток микрофона здесь не блокируется."""

    def __init__(self, port: int):
        self.port = int(port)
        self.connected = threading.Event()
        self.on_connect = None
        self._stop = threading.Event()
        self._q: queue.Queue = queue.Queue(maxsize=64)
        self._lock = threading.Lock()
        self._conn: socket.socket | None = None
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", self.port))
        self._sock.listen(2)
        self._sock.settimeout(0.3)

    def start(self) -> None:
        threading.Thread(target=self._accept, name=f"frames-{self.port}", daemon=True).start()
        threading.Thread(target=self._write, name=f"frames-w-{self.port}", daemon=True).start()

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        with self._lock:
            conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    def send_json(self, obj: dict) -> None:
        self._put(KIND_JSON, json.dumps(obj, ensure_ascii=False).encode("utf-8"), force=True)

    def send_pcm(self, data: bytes) -> None:
        self._put(KIND_PCM, data, force=False)

    def send_eos(self) -> None:
        self._put(KIND_EOS, b"", force=True)

    def _put(self, kind: int, payload: bytes, force: bool) -> None:
        item = (kind, payload)
        try:
            self._q.put_nowait(item)
            return
        except queue.Full:
            pass
        if not force:
            return
        try:
            self._q.get_nowait()
        except queue.Empty:
            pass
        try:
            self._q.put_nowait(item)
        except queue.Full:
            pass

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self._lock:
                old, self._conn = self._conn, conn
            if old is not None:
                try:
                    old.close()
                except OSError:
                    pass
            self.connected.set()
            hook = self.on_connect
            if hook is not None:
                hook()

    def _write(self) -> None:
        while not self._stop.is_set():
            try:
                kind, payload = self._q.get(timeout=0.2)
            except queue.Empty:
                continue
            with self._lock:
                conn = self._conn
            if conn is None:
                self._put(kind, payload, force=True)
                if self._stop.wait(0.05):
                    return
                continue
            try:
                write_frame(conn, kind, payload)
            except OSError:
                with self._lock:
                    if self._conn is conn:
                        self._conn = None
                        self.connected.clear()
                try:
                    conn.close()
                except OSError:
                    pass


class FrameClient:
    """Подключается к порту и зовёт on_frame по порядку кадров. После обрыва пробует снова."""

    def __init__(self, port: int, on_frame, on_disconnect=None, on_connect=None):
        self.port = int(port)
        self.on_frame = on_frame
        self.on_disconnect = on_disconnect
        self.on_connect = on_connect
        self._stop = threading.Event()
        threading.Thread(target=self._run, name=f"framec-{port}", daemon=True).start()

    def close(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                sock = socket.create_connection(("127.0.0.1", self.port), timeout=2)
            except OSError:
                if self._stop.wait(0.2):
                    return
                continue
            if self.on_connect is not None:
                self.on_connect()
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                while not self._stop.is_set():
                    frame = read_frame(sock)
                    if frame is None:
                        break
                    self.on_frame(frame[0], frame[1])
            except (OSError, ValueError):
                pass
            finally:
                try:
                    sock.close()
                except OSError:
                    pass
                if self.on_disconnect is not None:
                    self.on_disconnect()
            if self._stop.wait(0.2):
                return
