"""Клиент WebSocket на стандартной библиотеке. Кадр маскируется, как требует протокол."""
from __future__ import annotations

import base64
import os
import socket
import struct
import threading

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX = 8 * 1024 * 1024


class WebSocket:
    def __init__(self, host: str, port: int, path: str = "/ws", timeout: float = 4):
        self.sock = socket.create_connection((host, port), timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(request.encode("ascii"))
        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise OSError("сервер закрыл рукопожатие")
            buf += chunk
            if len(buf) > 8192:
                raise OSError("рукопожатие слишком длинное")
        head, _, rest = buf.partition(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status:
            raise OSError(status.decode("latin1", "replace"))
        self._buf = bytearray(rest)
        self._write = threading.Lock()
        self.sock.settimeout(None)

    def send(self, data: str | bytes) -> None:
        if isinstance(data, str):
            self._send(0x1, data.encode("utf-8"))
        else:
            self._send(0x2, data)

    def ping(self) -> None:
        self._send(0x9, b"")

    def recv(self, timeout: float | None = None) -> str | bytes | None:
        """Текст, байты или None, если сервер закрыл кадр. Контрольные кадры съедаются."""
        self.sock.settimeout(timeout)
        message = bytearray()
        opcode = 0
        try:
            while True:
                fin, op, payload = self._frame()
                if op == 0x8:
                    return None
                if op == 0x9:
                    self._send(0xA, payload)
                    continue
                if op == 0xA:
                    continue
                if op in (0x1, 0x2):
                    opcode = op
                    message = bytearray(payload)
                elif op == 0x0:
                    message += payload
                if fin and opcode in (0x1, 0x2):
                    if opcode == 0x1:
                        return message.decode("utf-8")
                    return bytes(message)
        except TimeoutError:
            self.sock.settimeout(None)
            raise

    def close(self) -> None:
        try:
            self._send(0x8, b"")
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    def _send(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        header = bytearray([0x80 | opcode])
        size = len(payload)
        if size < 126:
            header.append(0x80 | size)
        elif size < 65536:
            header.append(0x80 | 126)
            header += struct.pack("!H", size)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", size)
        header += mask
        body = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
        with self._write:
            self.sock.sendall(header + body)

    def _frame(self) -> tuple[bool, int, bytes]:
        first, second = self._pull(2)
        fin = bool(first & 0x80)
        opcode = first & 0x0F
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._pull(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._pull(8))[0]
        if length > _MAX:
            raise OSError(f"кадр {length} байт")
        if second & 0x80:
            mask = self._pull(4)
            payload = bytes(byte ^ mask[i % 4] for i, byte in enumerate(self._pull(length)))
        else:
            payload = self._pull(length) if length else b""
        return fin, opcode, payload

    def _pull(self, n: int) -> bytes:
        while len(self._buf) < n:
            self._buf += self._read()
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _read(self) -> bytes:
        chunk = self.sock.recv(65536)
        if not chunk:
            raise OSError("сокет закрыт")
        return chunk
