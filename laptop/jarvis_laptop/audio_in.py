"""Микрофон ноутбука: sounddevice -> кадры 16 кГц, 16 бит, моно, 40 мс."""
from __future__ import annotations

import logging
import threading

import numpy as np

log = logging.getLogger("laptop.mic")

TARGET_RATE = 16000
CHUNK_MS = 40


class _Downsampler:
    """Линейный ресемплер потоковых блоков с сохранением фазы (без щелчков)."""

    def __init__(self, src_rate: int, dst_rate: int = TARGET_RATE):
        self.step = float(src_rate) / float(dst_rate)
        self.pos = 0.0
        self.prev = 0.0

    def process(self, block: np.ndarray) -> np.ndarray:
        if self.step == 1.0:
            return block
        x = np.empty(len(block) + 1, dtype=np.float32)
        x[0] = self.prev
        x[1:] = block
        out = []
        pos = self.pos
        n = len(block)
        while pos < n:
            i = int(pos)
            frac = pos - i
            out.append(x[i] * (1.0 - frac) + x[i + 1] * frac)
            pos += self.step
        self.pos = pos - n
        self.prev = float(block[-1]) if n else self.prev
        if not out:
            return np.zeros(0, dtype=np.int16)
        return np.asarray(out, dtype=np.float32)


def _device_arg(value):
    if value in (None, ""):
        return None
    if isinstance(value, int):
        return value
    s = str(value).strip()
    try:
        return int(s)
    except ValueError:
        return s


class MicCapture:
    """Поток микрофона. on_frame(bytes) вызывается из аудио-потока PortAudio."""

    def __init__(self, on_frame, device=None, gain_db: float = 0.0,
                 on_error=None, block_ms: int = CHUNK_MS):
        self.on_frame = on_frame
        self.device = _device_arg(device)
        self.gain = 10.0 ** (float(gain_db or 0.0) / 20.0)
        self.on_error = on_error
        self.block_ms = max(10, int(block_ms or CHUNK_MS))
        self.rate = TARGET_RATE
        self._stream = None
        self._down = None
        self._stop = threading.Event()
        self._err_reported = False

    def start(self):
        import sounddevice as sd
        errors = []
        for rate in (TARGET_RATE, 48000, 44100):
            try:
                self._open(sd, rate)
                return self
            except Exception as e:  # noqa: BLE001
                errors.append(f"{rate} Гц: {e}")
                self._stream = None
        raise RuntimeError("микрофон не открылся (" + "; ".join(errors) + ")")

    def _open(self, sd, rate: int):
        block = max(160, int(rate * self.block_ms / 1000))
        stream = sd.InputStream(
            device=self.device, channels=1, dtype="int16", samplerate=rate,
            blocksize=block, callback=self._callback,
        )
        stream.start()
        self.rate = rate
        self._down = _Downsampler(rate, TARGET_RATE) if rate != TARGET_RATE else None
        self._stream = stream
        self._err_reported = False
        log.info("Микрофон открыт: %s Гц, %d мс", rate, self.block_ms)

    def _callback(self, indata, frames, time_info, status):
        try:
            data = indata[:, 0]
            if self.gain != 1.0:
                data = np.clip(data.astype(np.float32) * self.gain, -32768, 32767)
            else:
                data = data.astype(np.float32)
            if self._down is not None:
                data = self._down.process(data)
            if data.size:
                out = np.clip(np.rint(data), -32768, 32767).astype(np.int16)
                self.on_frame(out.tobytes())
        except Exception as e:  # noqa: BLE001
            if not self._err_reported:
                self._err_reported = True
                log.exception("Ошибка обработки кадра микрофона: %s", e)
                if self.on_error:
                    try:
                        self.on_error(str(e))
                    except Exception:
                        pass

    def stop(self):
        self._stop.set()
        s = self._stream
        self._stream = None
        if s is not None:
            try:
                s.stop()
                s.close()
            except Exception:
                pass
