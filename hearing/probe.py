"""Две живые дорожки, чтобы слышать колонку с компьютера.

/mic.wav — четыре микрофона, сведённые в моно 16 кГц, ещё до эха.
/audio.wav — ровно тот моно, который получает детектор кодового слова.
Страница с обеими дорожками: /?k=ключ. Так же этот адрес забирает стенд сервера.
"""
from __future__ import annotations

import logging
import queue
import secrets
import socket
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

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
    def __init__(self, port: int = PORT):
        self.port = int(port)
        self.key = secrets.token_urlsafe(9)
        self.url = ""
        self._clients: dict[str, list[queue.Queue]] = {"mic": [], "heard": []}
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None

    def start(self) -> str:
        probe = self

        class Handler(_Handler):
            owner = probe

        try:
            self._server = ThreadingHTTPServer(("0.0.0.0", self.port), Handler)
        except OSError as exc:
            log.warning("Прослушивание не открылось: %s", exc)
            return ""
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, name="probe", daemon=True).start()
        self.url = f"http://{_ip()}:{self.port}/?k={self.key}"
        log.info("Слушать микрофоны и детектор: %s", self.url)
        return self.url

    def close(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            threading.Thread(target=server.shutdown, daemon=True).start()
        with self._lock:
            for queues in self._clients.values():
                for item in queues:
                    item.put(None)
                queues.clear()

    def push(self, kind: str, pcm: bytes) -> None:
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
        log.debug("%s %s", self.address_string(), fmt % args)

    def do_GET(self) -> None:
        probe = self.owner
        query = parse_qs(urlparse(self.path).query)
        got = query.get("k", [""])[0]
        if not secrets.compare_digest(got, probe.key):
            self._text(403, b"forbidden\n")
            return
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            page = _PAGE.format(key=probe.key).encode("utf-8")
            self._text(200, page, "text/html; charset=utf-8")
        elif path == "/mic.wav":
            self._audio("mic")
        elif path in ("/audio.wav", "/heard.wav"):
            self._audio("heard")
        else:
            self._text(404, b"not found\n")

    def _text(self, code: int, body: bytes, ctype: str = "text/plain") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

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


_PAGE = """<!doctype html>
<meta charset="utf-8">
<title>Слух колонки</title>
<style>
body {{ font: 16px sans-serif; margin: 24px; background: #111; color: #eee; }}
section {{ margin: 18px 0 28px; }}
audio {{ width: min(640px, 100%); }}
</style>
<h1>Эхоподавление</h1>
<p>Обе дорожки — одна и та же сводка четырёх микрофонов. Вторая без луча и без подъёма громкости.</p>
<section>
  <h2>До эхоподавления</h2>
  <p>Музыка, как её слышат микрофоны.</p>
  <audio controls src="/mic.wav?k={key}"></audio>
</section>
<section>
  <h2>После эхоподавления</h2>
  <p>Тот же звук после вычитания того, что играет колонка.</p>
  <audio controls src="/audio.wav?k={key}"></audio>
</section>
"""
