"""Монитор колонки: страница в браузере компьютера для отладки.

Включается только по команде (`jarvis-speaker monitor`) и сам выключается через
заданное время. Адрес содержит случайный ключ, без него сервер отвечает 403.
Колонка в обычной работе по-прежнему не слушает ни одного порта.

  /               страница: звук, уровень и фон, график оценок, записи, кнопки
  /pcm            живой звук микрофона, сырой PCM 16 кГц (для страницы)
  /audio.wav      живой звук бесконечным WAV (VLC, ffplay, браузер)
  /events         поток состояния (Server-Sent Events)
  /clips          список записей;  /clip/ИМЯ  скачать запись
  POST /inject    подставить WAV вместо микрофона
  POST /snapshot  сохранить последние 10 с
  POST /wake      разбудить колонку
  POST /volume    {"volume": 0..1} — громкость колонки
"""
import collections
import io
import json
import logging
import queue
import secrets
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from jarvis_speaker.audio.levels import read_wav_16k_mono

log = logging.getLogger("monitor")

PAGE = Path(__file__).with_name("monitor.html")
MAX_UPLOAD = 20 * 1024 * 1024
MAX_CLIENTS = 6


def local_ip() -> str:
    """Возвращает локальный IPv4, который сокет выбирает для адреса 192.0.2.1."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


class Monitor:
    """hooks: state() -> str, info() -> dict, wake(), inject(pcm) -> секунды,
    snapshot() -> имя файла, clips: ClipStore."""

    def __init__(self, port: int, hooks: dict, name: str = ""):
        self.port = port
        self.hooks = hooks
        self.name = name
        self.key = secrets.token_urlsafe(9)
        self._server = None
        self._until = 0.0
        self._pcm_clients = []
        self._lock = threading.Lock()
        self._seq = 0
        self._steps = collections.deque(maxlen=400)     # (seq, t, scores, thresholds)
        self._events = collections.deque(maxlen=100)    # (seq, t, kind, data)

    # ---------- вкл/выкл ----------
    @property
    def running(self) -> bool:
        """Возвращает, поднят ли HTTP-сервер монитора."""
        return self._server is not None

    def url(self) -> str:
        """Собирает адрес страницы монитора с ключом доступа."""
        return f"http://{local_ip()}:{self.port}/?k={self.key}"

    def start(self, minutes: float) -> str:
        """Поднимает HTTP-сервер и включает его на заданные минуты, ноль значит без срока."""
        self._until = time.time() + minutes * 60 if minutes > 0 else 0.0
        if not self._server:
            mon = self

            class Handler(_Handler):
                monitor = mon
            self._server = ThreadingHTTPServer(("0.0.0.0", self.port), Handler)
            self._server.daemon_threads = True
            threading.Thread(target=self._server.serve_forever, daemon=True,
                             name="monitor").start()
        log.info("Монитор включён%s: %s", f" на {minutes:g} мин" if minutes > 0 else "", self.url())
        return self.url()

    def stop(self):
        """Останавливает HTTP-сервер и закрывает очереди живого звука."""
        srv, self._server = self._server, None
        if srv:
            # дожидаемся остановки цикла (до 1 с): иначе быстрый повторный запуск
            # (режим обучения поднимает монитор снова) натыкается на занятый порт
            t = threading.Thread(target=srv.shutdown, daemon=True)
            t.start()
            t.join(timeout=1.0)
            srv.server_close()
            log.info("Монитор выключен")
        with self._lock:
            for q in self._pcm_clients:
                q.put(None)
            self._pcm_clients.clear()

    def tick(self):
        """Вызывается раз в полсекунды: автоотключение по времени."""
        if self._server and self._until and time.time() > self._until:
            log.info("Время монитора истекло")
            self.stop()

    def left_s(self) -> int:
        """Возвращает секунды до автоотключения или −1, если срока нет."""
        return max(0, int(self._until - time.time())) if self._until else -1

    # ---------- данные от колонки ----------
    def on_frame(self, frame: bytes, injected: bool):
        """Кладёт кадр микрофона в очереди клиентов живого звука."""
        if not self._pcm_clients:
            return
        with self._lock:
            for q in self._pcm_clients:
                try:
                    q.put_nowait(frame)
                except queue.Full:          # медленный клиент: теряет кадр, остальные нет
                    pass

    def on_wake_event(self, kind: str, data: dict):
        """Запоминает оценки детектора или другое событие для страницы."""
        if not self._server:
            return
        with self._lock:
            self._seq += 1
            if kind == "scores":
                self._steps.append((self._seq, time.time(), data["scores"], data["thresholds"]))
            else:
                self._events.append((self._seq, time.time(), kind, data))

    def add_event(self, kind: str, data: dict):
        """Добавляет событие в ленту монитора."""
        self.on_wake_event(kind, data)

    def _since(self, seq):
        with self._lock:
            steps = [s for s in self._steps if s[0] > seq]
            events = [e for e in self._events if e[0] > seq]
            return self._seq, steps, events

    def _pcm_open(self):
        q = queue.Queue(maxsize=50)                     # ~2 с
        with self._lock:
            if len(self._pcm_clients) >= MAX_CLIENTS:
                return None
            self._pcm_clients.append(q)
        return q

    def _pcm_close(self, q):
        with self._lock:
            if q in self._pcm_clients:
                self._pcm_clients.remove(q)


def wav_header(rate=16000) -> bytes:
    """Заголовок WAV «бесконечной» длины для потока."""
    size = 0xFFFFFFFF - 36
    return (b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVEfmt " +
            struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16) +
            b"data" + struct.pack("<I", size))


class _Handler(BaseHTTPRequestHandler):
    monitor: Monitor = None
    protocol_version = "HTTP/1.0"
    server_version = "jarvis-monitor"

    def log_message(self, fmt, *args):
        """Пишет строку HTTP-запроса в журнал отладки."""
        log.debug("%s %s", self.address_string(), fmt % args)

    # ---------- служебное ----------
    def _authorized(self) -> bool:
        q = parse_qs(urlparse(self.path).query)
        ok = secrets.compare_digest(q.get("k", [""])[0], self.monitor.key)
        if not ok:
            self._send(403, b"forbidden: wrong key\n", "text/plain")
        return ok

    def _send(self, code, body: bytes, ctype="application/json", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode())

    def _stream_headers(self, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

    # ---------- GET ----------
    def do_GET(self):
        """Отдаёт страницу, звук, события или запись, если ключ доступа верный."""
        if not self._authorized():
            return
        path = urlparse(self.path).path
        m = self.monitor
        if path in ("/", "/index.html"):
            self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        elif path in ("/pcm", "/audio.wav"):
            self._audio(wav=path == "/audio.wav")
        elif path == "/events":
            self._events()
        elif path == "/clips":
            self._json(m.hooks["clips"].list())
        elif path.startswith("/clip/"):
            p = m.hooks["clips"].path(unquote(path[6:]))
            if not p:
                self._send(404, b"not found\n", "text/plain")
            else:
                self._send(200, p.read_bytes(), "audio/wav",
                           {"Content-Disposition": f'inline; filename="{p.name}"'})
        else:
            self._send(404, b"not found\n", "text/plain")

    def _audio(self, wav: bool):
        q = self.monitor._pcm_open()
        if q is None:
            self._send(503, b"too many listeners\n", "text/plain")
            return
        try:
            self._stream_headers("audio/wav" if wav else "application/octet-stream")
            if wav:
                self.wfile.write(wav_header())
            while True:
                try:
                    frame = q.get(timeout=5)
                except queue.Empty:
                    if not self.monitor.running:
                        break
                    continue
                if frame is None:
                    break
                self.wfile.write(frame)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.monitor._pcm_close(q)

    def _events(self):
        m = self.monitor
        seq = 0
        try:
            self._stream_headers("text/event-stream")
            while m.running:
                seq, steps, events = m._since(seq)
                meter = m.hooks["meter"]()
                payload = {
                    "state": m.hooks["state"](),
                    "info": m.hooks["info"](),
                    "level": round(meter.take_peak(), 1),
                    "floor": None if meter.floor_db is None else round(meter.floor_db, 1),
                    "left_s": m.left_s(),
                    "steps": [{"t": t, "s": s, "thr": thr} for _, t, s, thr in steps],
                    "events": [{"t": t, "kind": k, **d} for _, t, k, d in events],
                }
                self.wfile.write(b"data: " + json.dumps(payload, ensure_ascii=False).encode() + b"\n\n")
                self.wfile.flush()
                time.sleep(0.2)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    # ---------- POST ----------
    def do_POST(self):
        """Принимает команды разбудить, снимок, громкость и подстановку WAV."""
        if not self._authorized():
            return
        path = urlparse(self.path).path
        hooks = self.monitor.hooks
        if path == "/wake":
            hooks["wake"]()
            self._json({"ok": True})
        elif path == "/snapshot":
            name = hooks["snapshot"]()
            self._json({"ok": bool(name), "name": name})
        elif path == "/volume":
            n = int(self.headers.get("Content-Length") or 0)
            try:
                v = float(json.loads(self.rfile.read(min(n, 1000)) or b"{}")["volume"])
            except (ValueError, KeyError, TypeError):
                self._json({"ok": False, "error": "нужно {\"volume\": 0..1}"}, 400)
                return
            self._json({"ok": True, "volume": hooks["volume"](v)})
        elif path == "/inject":
            n = int(self.headers.get("Content-Length") or 0)
            if not 44 <= n <= MAX_UPLOAD:
                self._json({"ok": False, "error": "нужен WAV-файл до 20 МБ"}, 400)
                return
            body = self.rfile.read(n)
            try:
                pcm = read_wav_16k_mono(io.BytesIO(body))
            except Exception as e:
                self._json({"ok": False, "error": f"не WAV или не тот формат: {e}"}, 400)
                return
            secs = hooks["inject"](pcm)
            self._json({"ok": True, "seconds": round(secs, 2)})
        else:
            self._send(404, b"not found\n", "text/plain")
