"""Динамик и опора эха. В опору уходит тот же звук, что в aplay, уже после громкости.

Частота опоры всегда 48 кГц, моно, s16le — её читает слух из FIFO.
"""
from __future__ import annotations

import array
import json
import logging
import os
import shutil
import stat
import subprocess
import threading
import time

from runtime.frames import KIND_EOS, KIND_JSON, KIND_PCM

log = logging.getLogger("playback")


class Ramp:
    def __init__(self):
        self._from = 1.0
        self._to = 1.0
        self._t0 = 0.0
        self._span = 0.0

    def move(self, target: float, seconds: float) -> None:
        self._from = self.value()
        self._to = float(target)
        self._t0 = time.monotonic()
        self._span = max(0.0, float(seconds))

    def value(self) -> float:
        if self._span <= 0:
            return self._to
        done = (time.monotonic() - self._t0) / self._span
        if done >= 1:
            return self._to
        return self._from + (self._to - self._from) * done


class RefOut:
    def __init__(self, fifo: str, file_path: str):
        self.fd = None
        self.file = None
        if file_path:
            parent = os.path.dirname(file_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            self.file = open(file_path, "wb")
            log.info("Опора пишется в файл %s", file_path)
            return
        if os.name != "posix":
            log.info("FIFO опоры включается на колонке")
            return
        parent = os.path.dirname(fifo)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if not os.path.exists(fifo):
            os.mkfifo(fifo)
        elif not stat.S_ISFIFO(os.stat(fifo).st_mode):
            log.warning("%s не FIFO, опору не пишу", fifo)
            return
        self.fd = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
        log.info("Опора эха: %s", fifo)

    def write(self, data: bytes) -> None:
        if self.file is not None:
            self.file.write(data)
            self.file.flush()
            return
        fd = self.fd
        if fd is None or not data:
            return
        view = data
        while view:
            try:
                n = os.write(fd, view)
            except BlockingIOError:
                return
            except OSError:
                return
            if n <= 0:
                return
            view = view[n:]

    def close(self) -> None:
        if self.file is not None:
            self.file.close()
            self.file = None
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


def scale_s16(pcm: bytes, gain: float) -> bytes:
    pcm = pcm[: len(pcm) - (len(pcm) % 2)]
    if gain >= 0.999:
        return pcm
    samples = array.array("h")
    samples.frombytes(pcm)
    for i, sample in enumerate(samples):
        value = int(sample * gain)
        if value > 32767:
            value = 32767
        elif value < -32768:
            value = -32768
        samples[i] = value
    return samples.tobytes()


def to_48k_mono(pcm: bytes, rate: int, channels: int) -> bytes:
    pcm = pcm[: len(pcm) - (len(pcm) % 2)]
    samples = array.array("h")
    samples.frombytes(pcm)
    channels = max(1, int(channels))
    if channels > 1:
        mixed = array.array("h")
        count = len(samples) // channels
        for i in range(count):
            base = i * channels
            mixed.append(int(sum(samples[base:base + channels]) / channels))
        samples = mixed
    rate = int(rate)
    if rate <= 0 or rate == 48000 or len(samples) == 0:
        return samples.tobytes()
    if 48000 % rate == 0:
        factor = 48000 // rate
        out = array.array("h")
        for sample in samples:
            out.extend((sample,) * factor)
        return out.tobytes()
    out_n = int(len(samples) * 48000 / rate)
    out = array.array("h")
    last = len(samples) - 1
    for i in range(out_n):
        pos = i * rate / 48000
        left = int(pos)
        frac = pos - left
        right = left if left >= last else left + 1
        out.append(int(samples[left] + (samples[right] - samples[left]) * frac))
    return out.tobytes()


class Player:
    def __init__(self, send, null: bool, ref_fifo: str, ref_file: str, device: str):
        self.send = send
        self.null = bool(null)
        self.device = device
        self.user = 1.0
        self.ramp = Ramp()
        self.lock = threading.RLock()
        self.play_id = ""
        self.rate = 16000
        self.channels = 1
        self.proc: subprocess.Popen | None = None
        self.ref = RefOut(ref_fifo, ref_file)
        self._warned = False

    def close(self) -> None:
        self.finish("stop")
        self.ref.close()

    def bus(self, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "duck":
            self.ramp.move(0.0, float(msg.get("seconds") or 0.5))
            log.info("Приглушаю за %.1f с", float(msg.get("seconds") or 0.5))
        elif kind == "restore":
            self.ramp.move(1.0, float(msg.get("seconds") or 1.5))
            log.info("Возвращаю громкость за %.1f с", float(msg.get("seconds") or 1.5))
        elif kind == "volume":
            self.user = min(1.0, max(0.0, float(msg.get("value") or 0)))
        elif kind == "stop":
            self.finish("stop")

    def frame(self, kind: int, payload: bytes) -> None:
        if kind == KIND_JSON:
            self._command(payload)
        elif kind == KIND_PCM:
            self._pcm(payload)
        elif kind == KIND_EOS:
            self.finish("eof")

    def on_disconnect(self) -> None:
        self.finish("error")

    def _command(self, payload: bytes) -> None:
        try:
            msg = json.loads(payload.decode("utf-8"))
        except json.JSONDecodeError:
            log.warning("битая команда звука")
            return
        if msg.get("type") == "play":
            self._begin(msg)
        elif msg.get("type") == "stop":
            self.finish("stop")

    def _begin(self, msg: dict) -> None:
        self.finish("next")
        play = str(msg.get("play") or "")
        fmt = str(msg.get("format") or "s16le")
        if fmt != "s16le":
            log.warning("Формат %s не играю", fmt)
            self.send("link", "play_done", play=play, reason="error")
            return
        with self.lock:
            self.play_id = play
            self.rate = int(msg.get("rate") or 16000)
            self.channels = max(1, int(msg.get("channels") or 1))
            self.proc = self._spawn()
        log.info("Играю %s, %s Гц, %s кан.", play, self.rate, self.channels)

    def _spawn(self) -> subprocess.Popen | None:
        if self.null:
            return None
        if shutil.which("aplay") is None:
            if not self._warned:
                log.info("aplay нет, звук уходит только в опору")
                self._warned = True
            return None
        return subprocess.Popen(
            ["aplay", "-q", "-D", self.device, "-f", "S16_LE",
             "-r", str(self.rate), "-c", str(self.channels), "-t", "raw"],
            stdin=subprocess.PIPE,
        )

    def _pcm(self, payload: bytes) -> None:
        with self.lock:
            if not self.play_id:
                return
            rate = self.rate
            channels = self.channels
            proc = self.proc
            gain = self.user * self.ramp.value()
        scaled = scale_s16(payload, gain)
        self.ref.write(to_48k_mono(scaled, rate, channels))
        if proc is None or proc.stdin is None:
            return
        try:
            proc.stdin.write(scaled)
            proc.stdin.flush()
        except (OSError, ValueError):
            self.finish("error")

    def finish(self, reason: str) -> None:
        with self.lock:
            play = self.play_id
            proc = self.proc
            if not play:
                return
            self.play_id = ""
            self.proc = None
        if proc is not None and proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
        if play:
            self.send("link", "play_done", play=play, reason=reason)
