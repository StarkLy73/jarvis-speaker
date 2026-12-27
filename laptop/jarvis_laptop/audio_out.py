"""Звук ответа JARVIS на ноутбуке: очередь PCM -> sounddevice OutputStream."""
from __future__ import annotations

import logging
import queue
import threading
import time

import numpy as np

log = logging.getLogger("laptop.spk")


def level_gain(v: float) -> float:
    """Шкала колонки 1.6.0: 0..1 -> −12…0 дБ (в нуле ≈25% амплитуды)."""
    try:
        v = max(0.0, min(1.0, float(v)))
    except (TypeError, ValueError):
        v = 0.5
    return 10.0 ** (-12.0 * (1.0 - v) / 20.0)


class AudioPlayer:
    """Проигрывает потоки сервера в отдельном потоке.

    События очереди: start / data / end. Поток tts_start открывается при первом
    start, данные пишутся блоками, tts_end доигрывает очередь, abort — гасит.
    """

    def __init__(self, device=None, volume: float = 0.5, on_finished=None,
                 on_error=None):
        self.device = device if device not in (None, "") else None
        self.gain = level_gain(volume)
        self.on_finished = on_finished        # fn(stream_id, aborted: bool)
        self.on_error = on_error              # fn(text)
        self._q: queue.Queue = queue.Queue()
        self._abort = set()
        self._lock = threading.Lock()
        self._thread = None
        self._stop = threading.Event()
        self._busy = False
        self._cur_id = ""

    # ---------- API из потока связи ----------

    def start_stream(self, stream_id: str, rate: int, channels: int = 1,
                     fmt: str = "s16le", media: bool = False):
        with self._lock:
            self._abort.discard(stream_id)
        self._q.put(("start", stream_id, int(rate or 48000), max(1, int(channels or 1)),
                     str(fmt or "s16le"), bool(media)))

    def write(self, pcm: bytes):
        if not pcm:
            return
        self._q.put(("data", pcm))

    def end_stream(self, stream_id: str, abort: bool = False):
        if abort:
            with self._lock:
                self._abort.add(stream_id)
        self._q.put(("end", stream_id, bool(abort)))

    def stop(self):
        self._stop.set()
        self._q.put(("quit",))

    def set_volume(self, volume: float):
        self.gain = level_gain(volume)

    def is_busy(self) -> bool:
        return self._busy

    # ---------- поток воспроизведения ----------

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="jarvis-laptop-out", daemon=True)
        self._thread.start()

    def _is_aborted(self, sid: str) -> bool:
        with self._lock:
            return sid in self._abort

    def _run(self):
        cur = None  # {"id", "rate", "ch", "fmt", "stream"}
        try:
            import sounddevice as sd
        except Exception as e:  # noqa: BLE001
            self._report("sounddevice недоступен: " + str(e))
            return
        while not self._stop.is_set():
            ev = self._q.get()
            kind = ev[0]
            if kind == "quit":
                break
            if kind == "start":
                _, sid, rate, ch, fmt, media = ev
                if cur is not None:
                    self._close(cur, aborted=True)
                    cur = None
                if self._is_aborted(sid):
                    self._finish(sid, True)
                    continue
                try:
                    st = sd.OutputStream(device=self.device, samplerate=rate, channels=ch,
                                         dtype="int16")
                    st.start()
                except Exception as e:  # noqa: BLE001
                    self._report(f"звук не открылся ({rate} Гц, {ch} кан.): {e}")
                    self._finish(sid, True)
                    continue
                cur = {"id": sid, "rate": rate, "ch": ch, "fmt": fmt, "stream": st}
                self._cur_id = sid
                self._busy = True
                log.info("Поток %s: %d Гц, %d кан., %s", sid, rate, ch, fmt)
            elif kind == "data":
                if cur is None:
                    continue
                sid = cur["id"]
                if self._is_aborted(sid):
                    continue
                try:
                    pcm = ev[1]
                    if cur["fmt"] == "s32le":
                        x = np.frombuffer(pcm, dtype="<i4")
                        y = (x >> 16).astype(np.int16)
                    else:
                        y = np.frombuffer(pcm, dtype="<i2")
                    ch = cur["ch"]
                    n = (len(y) // ch) * ch
                    if n <= 0:
                        continue
                    y = y[:n].reshape(-1, ch)
                    if self.gain != 1.0:
                        y = np.clip(y.astype(np.float32) * self.gain, -32768, 32767)
                        y = np.rint(y).astype(np.int16)
                    cur["stream"].write(np.ascontiguousarray(y))
                except Exception as e:  # noqa: BLE001
                    self._report("ошибка воспроизведения: " + str(e))
                    self._close(cur, aborted=True)
                    cur = None
            elif kind == "end":
                _, sid, aborted = ev
                if cur is not None and cur["id"] == sid:
                    self._close(cur, aborted=aborted)
                    cur = None
                elif aborted:
                    self._finish(sid, True)
                with self._lock:
                    self._abort.discard(sid)
        if cur is not None:
            self._close(cur, aborted=True)

    def _close(self, cur, aborted: bool):
        st = cur["stream"]
        try:
            if aborted:
                st.abort()
            else:
                st.stop()
            st.close()
        except Exception:
            pass
        self._busy = False
        self._cur_id = ""
        self._finish(cur["id"], aborted)

    def _finish(self, sid: str, aborted: bool):
        if self.on_finished:
            try:
                self.on_finished(sid, aborted)
            except Exception:
                log.exception("on_finished")

    def _report(self, text: str):
        log.warning("%s", text)
        if self.on_error:
            try:
                self.on_error(text)
            except Exception:
                pass
