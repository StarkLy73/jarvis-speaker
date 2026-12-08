"""Воспроизведение ответа, радио и музыки: PCM-кадры -> aplay.

* Громкость колонки применяется здесь к каждому куску (сервер шлёт звук без
  масштабирования): изменение громкости слышно сразу, даже посреди радио.
* Формат потока объявляет сервер в tts_start: частота, каналы, s16le или s32le
  (музыка в качестве файла — колонка 0.10.5+; речь — 48 кГц моно s16le).
* Буфер вывода небольшой (out_buffer_ms, канал к aplay — 4 КБ): по команде «стоп»
  (abort) звук плавно затихает за stop_fade_ms, а не доигрывает секунды запаса.
* Поток, который закончился сам (tts_end) или затухает, не обрывается следующим:
  новый поток ждёт, пока прошлый доиграет (смена частоты между треками без потерь).
"""
import logging
import math
import queue
import subprocess
import sys
import threading
import time

from .levels import apply_gain

log = logging.getLogger("audio_out")

FADE = object()                           # метка в очереди: затухание
FORMATS = {"s16le": ("S16_LE", 2), "s32le": ("S32_LE", 4)}
F_SETPIPE_SZ = 1031                       # Linux: размер канала (fcntl)

try:
    import numpy as _np
except ImportError:
    _np = None


def _ease(src: float, dst: float, p: float) -> float:
    """Косинус от src к dst. p = 0 и p = 1 без скачка наклона."""
    k = 0.5 * (1.0 - math.cos(math.pi * min(1.0, max(0.0, p))))
    return src + (dst - src) * k


def gain_ramp(data: bytes, src: float, dst: float, p0: float, p1: float,
              width: int, channels: int) -> bytes:
    """Множитель по кадрам: косинус от p0 к p1 между src и dst."""
    frame = width * max(1, channels)
    n = len(data) // frame
    if n <= 0:
        return b""
    data = data[:n * frame]
    if src <= 0.0 and dst <= 0.0 and p1 >= 1.0 and p0 >= 1.0:
        return bytes(n * frame)
    if _np is not None:
        dt = "<i2" if width == 2 else "<i4"
        info = _np.iinfo(_np.int16 if width == 2 else _np.int32)
        x = _np.frombuffer(data, dtype=dt).reshape(n, channels).astype(_np.float64)
        p = _np.linspace(p0, p1, n, endpoint=False)
        k = 0.5 * (1.0 - _np.cos(_np.pi * _np.clip(p, 0.0, 1.0)))
        g = src + (dst - src) * k
        y = _np.clip(_np.rint(x * g[:, None]), info.min, info.max).astype(dt)
        return y.tobytes()
    import array
    a = array.array("h" if width == 2 else "i", data)
    if sys.byteorder != "little":
        a.byteswap()
    lo, hi = (-32768, 32767) if width == 2 else (-2147483648, 2147483647)
    for i in range(0, len(a), channels):
        frame_i = i // channels
        p = p0 + (p1 - p0) * frame_i / n
        g = _ease(src, dst, p)
        for c in range(channels):
            y = int(round(a[i + c] * g))
            a[i + c] = hi if y > hi else (lo if y < lo else y)
    if sys.byteorder != "little":
        a.byteswap()
    return a.tobytes()


def fade_out(data: bytes, width: int, channels: int) -> bytes:
    """Плавное затухание до тишины по всей длине куска (косинус: без щелчка в конце)."""
    frame = width * channels
    n = len(data) // frame
    if n <= 0:
        return b""
    data = data[:n * frame]
    if _np is not None:
        dt = "<i2" if width == 2 else "<i4"
        x = _np.frombuffer(data, dtype=dt).reshape(n, channels)
        g = 0.5 * (1.0 + _np.cos(_np.linspace(0.0, math.pi, n)))
        return (x.astype(_np.float64) * g[:, None]).round().astype(dt).tobytes()
    import array
    a = array.array("h" if width == 2 else "i", data)
    if sys.byteorder != "little":
        a.byteswap()
    for i in range(len(a)):
        k = i // channels
        a[i] = int(round(a[i] * 0.5 * (1.0 + math.cos(math.pi * k / max(1, n - 1)))))
    if sys.byteorder != "little":
        a.byteswap()
    return a.tobytes()


def stretch_pcm(data: bytes, width: int, channels: int, ratio: float) -> bytes:
    """ratio — сколько отсчётов выйдет на один входной. Больше 1: песня звучит медленнее."""
    frame = width * max(1, channels)
    n = len(data) // frame
    if n <= 1 or abs(ratio - 1.0) < 0.002 or _np is None:
        return data[:n * frame]
    out_n = max(1, int(round(n * ratio)))
    if out_n == n:
        return data[:n * frame]
    dt = _np.int16 if width == 2 else _np.int32
    x = _np.frombuffer(data[:n * frame], dtype=dt).reshape(n, channels).astype(_np.float64)
    idx = _np.linspace(0, n - 1, out_n)
    i0 = _np.floor(idx).astype(_np.int64)
    i1 = _np.minimum(i0 + 1, n - 1)
    frac = (idx - i0)[:, None]
    y = x[i0] * (1.0 - frac) + x[i1] * frac
    info = _np.iinfo(dt)
    return _np.clip(_np.rint(y), info.min, info.max).astype(dt).tobytes()


class _Stream:
    def __init__(self, sid, rate, channels, fmt, extra_db, prev):
        """Запомнить формат потока, очередь кадров и нулевую позицию воспроизведения."""
        self.id = sid
        self.rate, self.ch, self.fmt = int(rate), int(channels), fmt
        self.alsa, self.width = FORMATS[fmt]
        self.frame = self.width * self.ch
        self.bps = self.rate * self.frame
        self.extra_db = extra_db
        self.prev = prev                  # прошлый поток, который ещё доигрывает
        self.q = queue.Queue()
        self.proc = None
        self.killed = False
        self.ended = False                # пришёл tts_end: доиграть
        self.fading = False               # пришёл abort: затухнуть
        self.done = threading.Event()
        self.hold = threading.Event()
        self.hold.set()
        self.ratio = 1.0                 # >1 — играть чуть медленнее (колонка впереди остальных)
        self.env = 1.0                   # текущий множитель приглушения музыки
        self.env_from = 1.0
        self.env_to = 1.0
        self.env_dur = 0.0               # секунды плавного перехода; 0 — держим env
        self.env_pos = 0.0
        self.rx = 0                       # байт пришло
        self.wr = 0                       # байт отдано в aplay
        self.in_wr = 0                    # байт песни, уже отданные в aplay (до растяжения)
        self.head = 0.0                   # байт прозвучало (оценка)
        self.t = None                     # когда оценка head обновлялась
        self.song_at = 0.0                # байт песни, прозвучавшие на момент song_t
        self.song_t = None

    def live(self) -> bool:
        """Поток ещё не закончен и его не оборвали."""
        return not (self.done.is_set() or self.killed)

    def kill(self):
        """Пометить поток оборванным, разбудить очередь и убить aplay."""
        self.killed = True
        self.q.put(None)
        p = self.proc
        if p is not None:
            try:
                p.kill()
            except OSError:
                pass


class AudioOut:
    """Воспроизведение потоков PCM через aplay с громкостью колонки."""

    def __init__(self, device, prebuffer_ms=150, simulate=False,
                 on_finished=None, gain_fn=None, buffer_ms=200, fade_ms=500):
        self.device = device
        self.gain_fn = gain_fn                # extra_db -> множитель (громкость колонки)
        self.last_gain = 1.0
        self.prebuffer_ms = prebuffer_ms
        self.buffer_ms = int(buffer_ms)       # буфер aplay (0 — как решит aplay)
        self.fade_ms = int(fade_ms)           # затухание по «стопу» (0 — оборвать)
        self.simulate = simulate
        self.on_finished = on_finished        # вызывается, когда доиграли
        self._lock = threading.Lock()
        self._cur = None                      # поток, в который идут кадры
        self._all = []                        # все ещё звучащие потоки (текущий и хвосты)
        self.duck_db = 0.0                    # приглушить музыку, пока сервер проверяет слово
        # отвод для эхоподавления (echo.OutTap): fn(ключ потока, частота, каналы, ширина,
        # кусок после громкости, время записи) — что и когда ушло в динамик
        self.tap = None
        # уровень отданного в динамик (время, дБ) — для перебивания голосом (barge.py)
        import collections
        self._levels = collections.deque(maxlen=400)

    # ---------------- состояние ----------------

    def is_busy(self) -> bool:
        """Играет поток, который не обрывают (затухающий хвост — уже не «занято»)."""
        s = self._cur
        return s is not None and s.live() and not s.fading

    def playing_id(self) -> str:
        """Id звука, который сейчас играет. Пусто, если динамик молчит."""
        s = self._cur
        return s.id if s is not None and s.live() else ""

    def _find(self, stream_id):
        for s in list(self._all):
            if s.id == stream_id and s.live():
                return s
        return None

    def received(self, stream_id) -> int | None:
        """Сколько байт потока пришло от сервера (None — этот поток не играет)."""
        s = self._find(stream_id)
        return s.rx if s is not None else None

    def position(self, stream_id):
        """Сколько байт потока уже прозвучало (оценка). None — поток не играет.

        Звук идёт в aplay без обратной связи, поэтому считаем так: с первой записи
        позиция идёт в реальном времени, но не дальше записанного."""
        s = self._find(stream_id)
        if s is None:
            return None
        with self._lock:
            if s.t is None:
                return 0
            now = time.monotonic()
            s.head = min(float(s.wr), s.head + (now - s.t) * s.bps)
            s.t = now
            return int(s.head)

    def song_s(self, stream_id):
        """Секунды песни, которые уже должны были прозвучать (без растяжения темпа)."""
        s = self._find(stream_id)
        if s is None:
            return None
        with self._lock:
            if s.song_t is None:
                return 0.0
            now = time.monotonic()
            heard = min(float(s.in_wr), s.song_at + (now - s.song_t) * s.bps / max(0.5, s.ratio))
            return heard / s.bps

    def release(self, stream_id: str = "") -> None:
        """media_go: колонки, которые ждали общую отмашку, начинают играть."""
        with self._lock:
            streams = list(self._all)
        for s in streams:
            if s.live() and (not stream_id or s.id == stream_id):
                s.hold.set()

    def nudge(self, stream_id: str, error_s: float) -> None:
        """error_s > 0 — эта колонка впереди остальных, чуть замедлить. < 0 — ускорить."""
        s = self._find(stream_id)
        if s is None:
            return
        try:
            err = float(error_s)
        except (TypeError, ValueError):
            return
        if abs(err) > 0.25 or abs(err) < 0.015:
            s.ratio = 1.0
            return
        s.ratio = 1.0 + max(-0.012, min(0.012, err / 4.0))

    def bytes_per_second(self) -> int:
        """Байт в секунду текущего потока или 96000, если потока нет."""
        s = self._cur
        return s.bps if s is not None else 96000

    def _note_level(self, part: bytes, width: int):
        if _np is None or not part:
            return
        try:
            x = _np.frombuffer(part, dtype="<i2" if width == 2 else "<i4").astype(_np.float64)
            full = 32768.0 if width == 2 else 2147483648.0
            ms = float(_np.mean(x * x)) / (full * full)
            db = 10 * math.log10(ms) if ms > 1e-10 else -96.0
        except (ValueError, TypeError):
            return
        self._levels.append((time.monotonic(), db))

    def recent_db(self, window_s: float = 0.5):
        """Самый громкий звук, отданный в динамик за window_s (дБ полной шкалы).
        None — неизвестно (нет numpy). Звук звучит позже записи на буфер aplay,
        поэтому окно берётся с запасом."""
        if _np is None:
            return None
        now = time.monotonic()
        best = -96.0
        for t, db in reversed(self._levels):
            if now - t > window_s:
                break
            best = max(best, db)
        return best

    # ---------------- управление ----------------

    def start(self, stream_id: str, rate: int, extra_db: float = 0.0,
              channels: int = 1, fmt: str = "s16le", hold: bool = False) -> None:
        """extra_db: поправка громкости этого потока (реплики) к громкости колонки.
        hold: не открывать aplay, пока не придёт release (общий старт нескольких колонок)."""
        if fmt not in FORMATS:
            log.warning("Формат %s не поддерживается, играю как s16le", fmt)
            fmt = "s16le"
        with self._lock:
            old = self._cur
            if old is not None and old.live() and not (old.ended or old.fading):
                old.kill()                    # прервали на полуслове: новый поток сразу
            prev = old if old is not None and not old.done.is_set() else None
            s = _Stream(stream_id, rate, max(1, int(channels)), fmt, extra_db, prev)
            if hold:
                s.hold.clear()
            self._cur = s
            self._all = [x for x in self._all if not x.done.is_set()] + [s]
        threading.Thread(target=self._run, args=(s,), daemon=True, name="audio-out").start()

    def fade_gain(self, target: float, seconds: float, stream_id: str = "", start=None) -> None:
        """Плавно вести множитель потока к target за seconds. start задаёт начало, если оно не текущее."""
        target = 0.0 if target < 0.0 else (1.0 if target > 1.0 else float(target))
        seconds = max(0.0, float(seconds))
        with self._lock:
            s = self._cur if not stream_id else self._find(stream_id)
            if s is None:
                return
            if start is not None:
                s.env = 0.0 if start < 0.0 else (1.0 if start > 1.0 else float(start))
            if seconds <= 0.0:
                s.env = s.env_from = s.env_to = target
                s.env_dur = 0.0
                s.env_pos = 0.0
                return
            s.env_from = s.env
            s.env_to = target
            s.env_dur = seconds
            s.env_pos = 0.0

    def _take_env(self, stream: _Stream, dur: float):
        """Концы куска на кривой приглушения: (src, dst, p0, p1)."""
        with self._lock:
            src, dst = stream.env_from, stream.env_to
            if stream.env_dur <= 0.0 or dur <= 0.0:
                g = stream.env
                return g, g, 1.0, 1.0
            p0 = min(1.0, stream.env_pos / stream.env_dur)
            stream.env_pos += dur
            p1 = min(1.0, stream.env_pos / stream.env_dur)
            stream.env = _ease(src, dst, p1)
            if p1 >= 1.0:
                stream.env = dst
                stream.env_dur = 0.0
                stream.env_pos = 0.0
            return src, dst, p0, p1

    def _scale(self, chunk: bytes, extra_db: float, width: int = 2, stream: _Stream = None) -> bytes:
        base = 1.0
        if self.gain_fn:
            base = self.gain_fn(extra_db + self.duck_db)
            self.last_gain = base
        if stream is None:
            return chunk if base == 1.0 else apply_gain(chunk, base, width)
        dur = len(chunk) / stream.bps if stream.bps else 0.0
        src, dst, p0, p1 = self._take_env(stream, dur)
        if base == 1.0 and src == 1.0 and dst == 1.0:
            return chunk
        if abs((dst - src) * (p1 - p0)) < 1e-6:
            g = base * _ease(src, dst, p1)
            return chunk if abs(g - 1.0) < 1e-6 else apply_gain(chunk, g, width)
        return gain_ramp(chunk, base * src, base * dst, p0, p1, width, stream.ch)

    def write(self, data: bytes) -> None:
        """Поставить байты в текущий поток, если он ещё принимает звук."""
        s = self._cur
        if s is not None and s.live() and not s.fading and not s.ended:
            s.rx += len(data)
            s.q.put(data)

    def end(self) -> None:
        """Сообщить текущему потоку, что байты кончились и его надо доиграть."""
        s = self._cur
        if s is not None and s.live() and not s.fading and not s.ended:
            s.ended = True
            s.q.put(None)

    def abort(self, stream_id) -> bool:
        """«Стоп» с сервера: поток stream_id плавно затихает за fade_ms (запас не
        доигрывается). -> True, если этот поток и играл."""
        s = self._cur
        if s is None or s.id != stream_id or not s.live() or s.fading:
            return False
        if self.fade_ms <= 0:
            s.kill()
        else:
            s.fading = True
            s.q.put(FADE)
        return True

    def stop(self) -> None:
        """Прервать всё сразу (кодовое слово, обрыв связи, ошибка)."""
        with self._lock:
            streams = list(self._all)
        for s in streams:
            if s.live():
                s.kill()

    # ---------------- поток вывода ----------------

    def _open(self, s):
        if self.simulate:
            return None
        cmd = ["aplay", "-q", "-D", self.device or "default", "-t", "raw", "-f", s.alsa,
               "-r", str(s.rate), "-c", str(s.ch)]
        if self.buffer_ms > 0:
            cmd += ["-B", str(self.buffer_ms * 1000)]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:                              # в канале не должны копиться секунды звука
            import fcntl
            fcntl.fcntl(proc.stdin.fileno(), F_SETPIPE_SZ, 4096)
        except (ImportError, OSError):
            pass
        s.proc = proc
        if s.killed:                      # убили, пока запускали
            proc.kill()
        return proc

    def _note_song(self, s, src_n: int) -> None:
        """src_n — байты песни до растяжения темпа."""
        with self._lock:
            now = time.monotonic()
            if s.song_t is not None:
                s.song_at = min(float(s.in_wr),
                                s.song_at + (now - s.song_t) * s.bps / max(0.5, s.ratio))
            s.song_t = now
            s.in_wr += src_n

    def _out(self, s, proc, data: bytes, fading_ok=False, gain=True) -> int:
        """Отдать кусок в aplay частями по ~20 мс, чтобы «стоп» был слышен сразу.

        Громкость считается здесь, на каждом куске. Запас сервера не выбрасывается:
        музыка играет дальше, только тише или громче.
        -> сколько байт отдано (меньше длины — прервали)."""
        step = max(s.frame, (s.bps // 50) // s.frame * s.frame)
        done = 0
        for i in range(0, len(data), step):
            if s.killed or (s.fading and not fading_ok):
                break
            part = data[i:i + step]
            if gain:
                part = self._scale(part, s.extra_db, s.width, s)
            if self.simulate:
                time.sleep(len(part) / s.bps)
            else:
                try:
                    proc.stdin.write(part)
                    proc.stdin.flush()
                except (BrokenPipeError, OSError, ValueError):
                    break
            done += len(part)
            self._note_level(part, s.width)
            tap = self.tap
            if tap is not None:
                try:
                    tap(id(s), s.rate, s.ch, s.width, part, time.monotonic())
                except Exception:  # noqa: BLE001 — эхоподавление не должно ломать вывод
                    log.exception("отвод эхоподавления")
            with self._lock:
                if s.t is None:
                    s.t = time.monotonic()
                s.wr += len(part)
        return done

    def _run(self, s: _Stream):
        if s.prev is not None:
            # прошлый поток доигрывает или затухает: одно устройство — по очереди
            s.prev.done.wait(5.0)
        prebuf = s.bps * self.prebuffer_ms // 1000
        pending, size, proc, ended, fade = [], 0, None, False, False
        carry = b""                       # неполный кадр между кусками
        completed = False
        try:
            while not s.killed:
                item = s.q.get()
                if s.killed:
                    break
                if item is None:
                    ended = True
                elif item is FADE:
                    fade = True
                    break
                else:
                    item = carry + item
                    cut = len(item) - len(item) % s.frame
                    item, carry = item[:cut], item[cut:]
                    if item:
                        pending.append(item)
                        size += len(item)
                if proc is None and pending and (self.simulate or size >= prebuf or ended):
                    deadline = time.monotonic() + 2.0
                    while not s.hold.is_set() and not s.killed and time.monotonic() < deadline:
                        s.hold.wait(0.05)
                    if s.killed:
                        break
                    if not self.simulate:
                        proc = self._open(s)
                if pending and (proc is not None or self.simulate):
                    while pending:
                        chunk = pending.pop(0)
                        src_n = len(chunk)
                        if abs(s.ratio - 1.0) > 0.002:
                            chunk = stretch_pcm(chunk, s.width, s.ch, s.ratio)
                        self._note_song(s, src_n)
                        n = self._out(s, proc, chunk)
                        if n < len(chunk):
                            pending.insert(0, chunk[n:])
                            break
                    if s.fading:
                        fade = True
                        break
                    if s.killed or pending:
                        break             # aplay закрылся
                if ended:
                    break
            if fade and not s.killed:
                self._fade(s, proc, pending)
            completed = ended and not s.killed and not fade
        finally:
            proc = s.proc
            if proc is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
                if s.killed:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                else:
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            s.done.set()
            if self.tap is not None and hasattr(self.tap, "end"):
                self.tap.end(id(s))
        if self.simulate and completed:
            log.info("[PLAY] %.1f с звука", s.wr / s.bps)
        if completed and self.on_finished:
            self.on_finished(s.id)

    def _fade(self, s, proc, pending):
        """Затухание: следующие fade_ms из того, что пришло, — с плавным спадом."""
        need = s.bps * self.fade_ms // 1000
        need -= need % s.frame
        buf = b"".join(pending)
        while len(buf) < need:
            try:
                item = s.q.get_nowait()
            except queue.Empty:
                break
            if item is None or item is FADE:
                continue
            buf += item[:len(item) - len(item) % s.frame]
        tail = fade_out(buf[:need], s.width, s.ch)
        if not tail:
            return
        if proc is None and not self.simulate:
            proc = self._open(s)
        self._out(s, proc, tail, fading_ok=True, gain=False)
