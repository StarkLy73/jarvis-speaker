"""Кадры от отдельного слуха: колонка не открывает микрофоны сама.

Слух уже подтвердил кодовое слово и держит луч. Здесь только приём
направления, фразы и дальнейшей речи, плюс опора динамика для его эха.
Опора пишется в fifo целиком: хвост, который ядро не приняло сразу,
дописывается следующим разом. Кольцо рисует сама колонка.
"""
from __future__ import annotations

import array
import base64
import collections
import json
import logging
import os
import socket
import threading

from .levels import NoiseMeter

log = logging.getLogger("hearing_in")

SOCK = os.environ.get("JARVIS_HEARING_SOCK", "/run/jarvis/hearing.sock")
REF = os.environ.get("JARVIS_REF", "/run/jarvis/ref.fifo")


def pack_msg(msg: dict) -> bytes:
    """Упаковать сообщение: четыре байта длины и JSON в UTF-8."""
    raw = json.dumps(msg, ensure_ascii=False).encode("utf-8")
    return len(raw).to_bytes(4, "big") + raw


def pin_cores(spec: str) -> None:
    """Оставить процессу только перечисленные ядра. Пусто или чужие номера — не трогать."""
    if not spec or not hasattr(os, "sched_setaffinity"):
        return
    try:
        want = {int(x) for x in spec.split(",") if x.strip()}
        have = set(os.sched_getaffinity(0))
    except (OSError, ValueError):
        return
    use = want & have
    if not use:
        return
    try:
        os.sched_setaffinity(0, use)
    except OSError:
        return
    log.info("Процесс на ядрах %s", ",".join(str(n) for n in sorted(use)))


class Beam:
    """Направление, которое прислал слух. Кольцо читает locked и azimuth."""

    def __init__(self):
        self.locked = False
        self.azimuth = None

    def hold_current(self):
        """Удержать луч, если азимут уже известен."""
        self.locked = self.azimuth is not None

    def release(self):
        """Снять луч и забыть азимут."""
        self.locked = False
        self.azimuth = None


class HearingMic:
    """Заглушка микрофона: кадров с карты нет, уровень и луч — от слуха."""

    def __init__(self, chunk_ms: int = 40, rate: int = 16000):
        self.meter = NoiseMeter(frame_s=chunk_ms / 1000)
        self.gain = 1.0
        self.comp_db = 0.0
        self.wake_level_db = None
        self.mixer = None
        self.taps = []
        self.echo = None
        self.agc_hook = None
        self.playing_fn = lambda: False
        self.array = Beam()
        self.rate = rate
        self.chunk_ms = chunk_ms
        self.frame_bytes = rate * 2 * chunk_ms // 1000
        self._pre = collections.deque(maxlen=max(1, 4000 // chunk_ms))

    def preroll(self):
        """Вернуть накопленные кадры предыстории."""
        return list(self._pre)

    def inject(self, pcm: bytes) -> float:
        """Подстановку записи не выполняет и возвращает 0."""
        return 0.0

    def injecting(self) -> bool:
        """Всегда ложь: запись вместо микрофона не идёт."""
        return False

    def start(self):
        """Ничего не делает: своего захвата нет."""
        pass

    def stop(self):
        """Ничего не делает: своего захвата нет."""
        pass

    def remember(self, frame: bytes):
        """Отдать кадр измерителю уровня, предыстории и отводам."""
        self.meter.add(frame)
        self._pre.append(frame)
        for tap in self.taps:
            try:
                tap(frame, False)
            except Exception:
                log.exception("отвод кадра слуха")


def pcm_chunks(pcm: bytes, size: int) -> tuple[list[bytes], bytes]:
    """Разрезать PCM на куски size и вернуть хвост короче куска."""
    if size <= 0:
        return [], pcm
    out = []
    i = 0
    while i + size <= len(pcm):
        out.append(pcm[i:i + size])
        i += size
    return out, pcm[i:]


class HearingIn(threading.Thread):
    """Читает сокет слуха и отдаёт фразы диалогу."""

    def __init__(self, app, path: str = SOCK):
        super().__init__(daemon=True, name="hearing-in")
        self.app = app
        self.path = path
        self._stop = threading.Event()
        self._rest = b""
        self._conn = None
        self._io = threading.Lock()

    def stop(self):
        """Попросить поток приёма остановиться."""
        self._stop.set()

    def run(self):
        """Держать сессию сокета слуха, пока поток не остановят, и повторять после ошибки."""
        while not self._stop.is_set():
            try:
                self._session()
            except Exception:
                log.exception("приём слуха")
            self._stop.wait(0.5)

    def _session(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(self.path)
        except OSError:
            sock.close()
            return
        log.info("Слух подключён: %s", self.path)
        sock.settimeout(0.5)
        with self._io:
            self._conn = sock
        buf = b""
        try:
            while not self._stop.is_set():
                try:
                    chunk = sock.recv(65536)
                except socket.timeout:
                    continue
                if not chunk:
                    return
                buf += chunk
                while len(buf) >= 4:
                    n = int.from_bytes(buf[:4], "big")
                    if n <= 0 or n > 8_000_000 or len(buf) < 4 + n:
                        break
                    raw, buf = buf[4:4 + n], buf[4 + n:]
                    self._on(json.loads(raw.decode("utf-8")))
        finally:
            with self._io:
                if self._conn is sock:
                    self._conn = None
            sock.close()

    def ask_release(self) -> None:
        """Диалог на колонке кончился: слух должен погасить луч вместе с кольцом."""
        blob = pack_msg({"t": "release"})
        with self._io:
            conn = self._conn
            if conn is None:
                return
            try:
                conn.sendall(blob)
            except OSError:
                pass

    def _on(self, msg: dict):
        kind = msg.get("t")
        mic = self.app.mic
        if kind == "az":
            az = msg.get("az")
            mic.array.azimuth = None if az is None else float(az)
            mic.array.locked = mic.array.azimuth is not None and msg.get("mode") in (
                "confirm", "track", "refine")
            return
        if kind == "weak":
            self.app.dialog.show_weak(float(msg.get("score") or 0.0))
            return
        if kind == "fired":
            az = msg.get("az")
            if az is not None:
                mic.array.azimuth = float(az)
                mic.array.locked = True
            self.app.dialog.cue_heard(str(msg.get("word") or ""))
            return
        if kind == "release":
            mic.array.release()
            self._rest = b""
            self.app.dialog.drop_heard_cue()
            self.app.dialog.clear_scout()
            return
        if kind == "phrase":
            az = msg.get("az")
            if az is not None:
                mic.array.azimuth = float(az)
                mic.array.locked = True
            pcm = base64.b64decode(msg.get("pcm") or "")
            self._rest = b""
            self.app.dialog.open_from_hearing(
                str(msg.get("word") or ""), pcm, float(msg.get("score") or 0.0))
            return
        if kind == "pcm":
            pcm = self._rest + base64.b64decode(msg.get("pcm") or "")
            frames, self._rest = pcm_chunks(pcm, mic.frame_bytes)
            turn = getattr(self.app, "turn", None)
            for frame in frames:
                mic.remember(frame)
                if turn is not None and turn.get("streaming"):
                    self.app.link.send_binary(frame)


class RefFifo:
    """То, что ушло в динамик, — в fifo слуха: 48 кГц, моно, s16le.

    Труба неблокирующая, поэтому одна запись часто принимает только начало куска.
    Хвост остаётся в `_unsent` и дописывается следующим разом, в том же порядке.
    Выбросить его нельзя: микрофон эти миллисекунды уже слышит, а дыра в опоре
    навсегда сдвигает дорожки, и подавление падает в ноль.

    Пока fifo никто не читает, копить нечего: слух ещё не пишет и микрофон.
    Если читатель закрылся, недописанный хвост тоже выбрасывается — новой сессии
    нужен звук с этого момента, а не конец прошлой.
    """

    def __init__(self, path: str = REF):
        self.path = path
        self.fd = None
        self._pend = array.array("h")
        self._pos = 0.0
        self._unsent = bytearray()
        self._warned = False

    def __call__(self, key, rate, channels, width, data: bytes, t_write: float):
        pcm = self._to_48(data, int(rate), int(channels), int(width))
        if not pcm:
            return
        if self.fd is None:
            self._open()
        if self.fd is None:
            return
        self._unsent.extend(pcm)
        self._flush()

    def _open(self):
        if not os.path.exists(self.path):
            return
        try:
            self.fd = os.open(self.path, os.O_WRONLY | os.O_NONBLOCK)
        except OSError:
            self.fd = None
            return
        # Запас около десяти секунд. Иначе ядро принимает лишь долю кадра,
        # и хвост пришлось бы держать на каждом шаге.
        try:
            import fcntl
            fcntl.fcntl(self.fd, 1031, 1 << 20)  # F_SETPIPE_SZ
        except (ImportError, OSError):
            pass

    def _close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None

    def _flush(self) -> None:
        """Пишет всё, что уже переведено в 48 кГц. Короткий приём ядра хвост не выбрасывает."""
        while self._unsent and self.fd is not None:
            try:
                n = os.write(self.fd, self._unsent)
            except BlockingIOError:
                break
            except OSError:
                self._close()
                self._unsent.clear()
                self._warned = False
                return
            if n <= 0:
                break
            del self._unsent[:n]
        waiting = len(self._unsent) // 2
        if waiting > 48000 and not self._warned:
            self._warned = True
            log.warning("Опора ждёт слух: %d мс ещё не вошли в трубу", waiting * 1000 // 48000)
        elif waiting == 0:
            self._warned = False

    def _to_48(self, data: bytes, rate: int, channels: int, width: int) -> bytes:
        if width == 4:
            src = array.array("i")
            src.frombytes(data[:len(data) - len(data) % 4])
            mono = array.array("h", ((x >> 16) for x in src))
        elif width == 2:
            mono = array.array("h")
            mono.frombytes(data[:len(data) - len(data) % 2])
        else:
            return b""
        if channels > 1:
            folded = array.array("h")
            for i in range(0, len(mono) - channels + 1, channels):
                folded.append(int(sum(mono[i:i + channels]) / channels))
            mono = folded
        if rate <= 0 or not mono:
            return b""
        if rate == 48000:
            self._pend = array.array("h")
            self._pos = 0.0
            return mono.tobytes()
        # Линейная интерполяция без потерянного отсчёта на границе куска:
        # один отброшенный отсчёт на кадр уводил задержку примерно на миллисекунду в секунду,
        # фильтр вычитал уже другой кусок музыки и эхо оставалось.
        self._pend.extend(mono)
        step = rate / 48000.0
        pos = self._pos
        out = array.array("h")
        n = len(self._pend)
        while pos + 1 < n:
            i = int(pos)
            frac = pos - i
            sample = self._pend[i] * (1 - frac) + self._pend[i + 1] * frac
            out.append(int(max(-32768, min(32767, round(sample)))))
            pos += step
        drop = int(pos)
        if drop > 0:
            del self._pend[:drop]
            pos -= drop
        self._pos = pos
        return out.tobytes()
