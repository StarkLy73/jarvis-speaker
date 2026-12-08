"""Страница слуха и две живые дорожки.

/ — уверенность детектора, подавление эха, азимут и задержка решения.
/trace.json — эти же числа, их рисует браузер.
/mic.wav — четыре микрофона, сведённые в моно 16 кГц, ещё до эха.
/audio.wav — моно после эха, луча, постфильтра и подъёма к уровню слова.
/det.wav — те же 20 с, что на графиках: звук, который пришёл в детектор.
/listen.wav — моно, которое после пика уходит на сервер: луч и нормализатор.
Тот же адрес забирает стенд сервера.
"""
from __future__ import annotations

import json
import logging
import queue
import socket
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger("hearing.probe")

PORT = 8770


def _ip() -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 9))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


def _wav_header(rate: int = 16000) -> bytes:
    return (
        b"RIFF" + struct.pack("<I", 0xFFFFFFFF)
        + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
        + b"data" + struct.pack("<I", 0xFFFFFFFF - 36)
    )


class Probe:
    """Поднимает страницу отладки и раздаёт с неё график и три звуковые дорожки."""

    def __init__(self, port: int = PORT):
        self.port = int(port)
        self.url = ""
        self._clients: dict[str, list[queue.Queue]] = {"mic": [], "heard": [], "live": []}
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None

    def start(self) -> str:
        """Запускает раздачу страницы и возвращает её адрес, а если порт занят — пустую строку."""
        probe = self

        class Handler(_Handler):
            """Обработчик запросов, привязанный к этому прослушиванию."""

            owner = probe

        try:
            self._server = ThreadingHTTPServer(("0.0.0.0", self.port), Handler)
        except OSError as exc:
            log.warning("Прослушивание не открылось: %s", exc)
            return ""
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, name="probe", daemon=True).start()
        self.url = f"http://{_ip()}:{self.port}/"
        log.info("Слух, микрофоны и график слова: %s", self.url)
        return self.url

    def close(self) -> None:
        """Останавливает раздачу и закрывает открытые дорожки."""
        server, self._server = self._server, None
        if server is not None:
            threading.Thread(target=server.shutdown, daemon=True).start()
        with self._lock:
            for queues in self._clients.values():
                for item in queues:
                    item.put(None)
                queues.clear()

    def push(self, kind: str, pcm: bytes) -> None:
        """Отдаёт кусок звука тем, кто сейчас слушает эту дорожку."""
        if not pcm:
            return
        with self._lock:
            queues = list(self._clients.get(kind, ()))
        for item in queues:
            try:
                item.put_nowait(pcm)
            except queue.Full:
                pass

    def _open(self, kind: str) -> queue.Queue | None:
        item: queue.Queue = queue.Queue(maxsize=50)
        with self._lock:
            if len(self._clients[kind]) >= 4:
                return None
            self._clients[kind].append(item)
        return item

    def _close(self, kind: str, item: queue.Queue) -> None:
        with self._lock:
            queues = self._clients[kind]
            if item in queues:
                queues.remove(item)


class _Handler(BaseHTTPRequestHandler):
    owner: Probe
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        """Пишет строку запроса в отладочный журнал."""
        log.debug("%s %s", self.address_string(), fmt % args)

    def do_GET(self) -> None:
        """Отдаёт страницу, числа графика или дорожку, на неизвестный путь отвечает отказом."""
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._text(200, _PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/trace.json":
            self._json(self.owner)
        elif path == "/mic.wav":
            self._audio("mic")
        elif path in ("/audio.wav", "/heard.wav"):
            self._audio("heard")
        elif path == "/listen.wav":
            self._audio("live")
        elif path == "/det.wav":
            fn = getattr(self.owner, "detector_wav", None)
            body = b"" if fn is None else fn()
            if not body:
                self._text(204, b"")
                return
            self._text(200, body, "audio/wav")
        else:
            self._text(404, b"not found\n")

    def _text(self, code: int, body: bytes, ctype: str = "text/plain") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, probe: Probe) -> None:
        fn = getattr(probe, "glance", None)
        try:
            payload = {} if fn is None else fn()
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except Exception:
            log.exception("график")
            body = b"{}"
        self._text(200, body, "application/json")

    def _audio(self, kind: str) -> None:
        item = self.owner._open(kind)
        if item is None:
            self._text(503, b"too many\n")
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.write(_wav_header())
            self.wfile.flush()
            while self.owner._server is not None:
                try:
                    frame = item.get(timeout=5)
                except queue.Empty:
                    continue
                if frame is None:
                    break
                self.wfile.write(frame)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.owner._close(kind, item)


_PAGE = Path(__file__).with_name("trace.html").read_text(encoding="utf-8")
