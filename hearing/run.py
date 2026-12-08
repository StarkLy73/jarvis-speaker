"""Живой прогон на плате: AC108, общая PGA, модуль слуха, отладочное кольцо.

    python -m hearing                 # модель jarvis.onnx рядом с мел- и эмбеддинг-моделями
    python -m hearing --loud          # без модели, срабатывание по громкости луча
    python -m hearing --no-leds       # та же логика, кольцо погашено
"""
from __future__ import annotations

import argparse
import logging
import math
import os
import queue
import select
import struct
import subprocess
import sys
import threading
import time
import wave

import numpy as np

from .column import load as load_column
from .pga import Pga, amixer_apply, samples_from_s32
from .pipeline import Hearing
from .ref import SpeakerRef
from .refine import scout_from_env

log = logging.getLogger("hearing.run")

DEVICE = "hw:seeed4micvoicec,0"
# Пока лежит этот файл, слух пишет микрофоны и опору, которые сам видит.
CAPTURE_FLAG = "/tmp/jarvis-capture"
CAPTURE_DIR = "/tmp/jarvis-capture-wav"
CAPTURE_S = 600.0


def _ref_path() -> str:
    env = os.environ.get("JARVIS_REF", "")
    if env:
        return env
    default = "/home/jarvis/hearing-fw/test_music/ref.fifo"
    if os.path.exists(default):
        return default
    return ""


RATE = 48000
CHANNELS = 4
CHUNK = 960                 # 20 мс
STALL_S = 0.25              # дольше — микрофон и опора уже разъехались


def release_stall(frames: queue.Queue, speaker, hearing) -> int:
    """Кадры, снятые пока расчёт не успевал за звуком.

    Столько же старой опоры уходит вместе с ними. Остальная опора остаётся
    в своём порядке: вырезать её отдельно значило бы сдвинуть музыку
    относительно микрофона. Комнату фильтр не забывает.
    """
    stale = discard_pending(frames)
    if stale:
        speaker.skip(stale * CHUNK)
        hearing.resync_after_gap()
    return stale


def _capture(device: str):
    cmd = ["arecord", "-D", device, "-f", "S32_LE", "-r", str(RATE),
           "-c", str(CHANNELS), "-t", "raw", "-q", "-B", "400000"]
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)


def discard_pending(frames: queue.Queue) -> int:
    """Кадры, снятые пока слово ещё уточнялось.

    Микрофон в это время не останавливается, очередь держит до 8 с.
    Если отдать их после решения, сервер считает эти секунды уже ожиданием речи.
    """
    n = 0
    while True:
        try:
            frames.get_nowait()
        except queue.Empty:
            return n
        n += 1


def _drain_err(proc):
    if proc.stderr is None:
        return
    try:
        ready, _, _ = select.select([proc.stderr], [], [], 0)
    except (OSError, ValueError):
        return
    if not ready:
        return
    try:
        data = os.read(proc.stderr.fileno(), 4096)
    except OSError:
        return
    text = data.decode("utf-8", "replace").strip()
    if text:
        log.warning("arecord: %s", text)


class _Mic:
    """Читает микрофон непрерывно. Тяжёлая проверка слова не должна его останавливать."""

    def __init__(self, device: str):
        self.device = device
        self.need = CHUNK * CHANNELS * 4
        self.frames = queue.Queue(maxsize=int(8.0 * RATE / CHUNK))
        self._dropped = 0
        self._drop_lock = threading.Lock()
        self._stop = threading.Event()
        self._proc = None
        self._thread = threading.Thread(target=self._run, name="mic", daemon=True)
        self._thread.start()

    def take_dropped(self) -> int:
        """Сколько кадров очередь выкинула с прошлого вопроса. Счётчик после этого нулевой."""
        with self._drop_lock:
            n = self._dropped
            self._dropped = 0
            return n

    def _offer(self, frame: bytes):
        try:
            self.frames.put_nowait(frame)
            return
        except queue.Full:
            pass
        dropped = 0
        try:
            self.frames.get_nowait()
            dropped += 1
        except queue.Empty:
            pass
        try:
            self.frames.put_nowait(frame)
        except queue.Full:
            dropped += 1
            log.warning("Кадр микрофона потерян: обработка не успевает")
        if dropped:
            with self._drop_lock:
                self._dropped += dropped

    def _run(self):
        while not self._stop.is_set():
            proc = _capture(self.device)
            self._proc = proc
            pending = bytearray()
            while not self._stop.is_set() and proc.poll() is None:
                _drain_err(proc)
                try:
                    ready, _, _ = select.select([proc.stdout], [], [], 0.2)
                except (OSError, ValueError):
                    break
                if not ready:
                    continue
                try:
                    chunk = os.read(proc.stdout.fileno(), 65536)
                except OSError:
                    break
                if not chunk:
                    break
                pending += chunk
                while len(pending) >= self.need:
                    self._offer(bytes(pending[:self.need]))
                    del pending[:self.need]
            _drain_err(proc)
            code = proc.poll()
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            if not self._stop.is_set():
                log.warning("Захват микрофона завершился (код %s), запускаю снова", code)
                time.sleep(0.2)

    def close(self):
        """Останавливает захват и дожидается потока чтения."""
        self._stop.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.kill()
        self._thread.join(timeout=2)


def _wav_stream(path: str, channels: int, rate: int):
    """Поток s16 с заголовком «длина неизвестна»: файл можно забрать, не дожидаясь конца."""
    f = open(path, "wb")
    f.write(
        b"RIFF" + struct.pack("<I", 0xFFFFFFFF)
        + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, channels, rate, rate * channels * 2, channels * 2, 16)
        + b"data" + struct.pack("<I", 0xFFFFFFFF - 36)
    )
    return f


class FrameDump:
    """Четыре микрофона и опора кадр в кадр, пока лежит флаг захвата."""

    def __init__(self, rate: int = RATE):
        self.rate = int(rate)
        self._mics = None
        self._ref = None
        self._n = 0
        self._t0 = 0.0
        self._tick = 0

    def offer(self, samples: np.ndarray, ref) -> None:
        """Кладёт очередной кадр, если захват включён. На звуковой тракт не влияет."""
        self._tick += 1
        if self._mics is None:
            if self._tick % 25 != 0 or not os.path.exists(CAPTURE_FLAG):
                return
            try:
                os.makedirs(CAPTURE_DIR, exist_ok=True)
                self._mics = _wav_stream(os.path.join(CAPTURE_DIR, "mics.wav"), 4, self.rate)
                self._ref = _wav_stream(os.path.join(CAPTURE_DIR, "ref.wav"), 1, self.rate)
            except OSError as exc:
                log.warning("Захват не открылся: %s", exc)
                self.close()
                return
            self._n = 0
            self._t0 = time.monotonic()
            log.info("Пишу микрофоны и опору в %s, до %.0f с", CAPTURE_DIR, CAPTURE_S)
        mic16 = np.clip(np.asarray(samples, np.float32), -1.0, 1.0)
        mic16 = (mic16 * 32767.0).astype("<i2")
        if ref is None:
            ref16 = np.zeros(len(samples), np.dtype("<i2"))
        else:
            got = np.asarray(ref, np.float32).reshape(-1)
            if len(got) < len(samples):
                got = np.pad(got, (len(samples) - len(got), 0))
            ref16 = np.clip(got[:len(samples)], -1.0, 1.0)
            ref16 = (ref16 * 32767.0).astype("<i2")
        try:
            self._mics.write(mic16.tobytes())
            self._ref.write(ref16.tobytes())
        except OSError as exc:
            log.warning("Захват оборвался: %s", exc)
            self.close()
            return
        self._n += len(samples)
        if self._n % (self.rate // 2) < len(samples):
            self._mics.flush()
            self._ref.flush()
        if time.monotonic() - self._t0 >= CAPTURE_S or not os.path.exists(CAPTURE_FLAG):
            log.info("Захват закрыт, %.1f с", self._n / self.rate)
            self.close()

    def close(self) -> None:
        """Закрывает оба файла. Повторный вызов ничего не делает."""
        for handle in (self._mics, self._ref):
            if handle is not None:
                try:
                    handle.flush()
                    handle.close()
                except OSError:
                    pass
        self._mics = None
        self._ref = None


def _pin(spec: str) -> None:
    if not spec or not hasattr(os, "sched_setaffinity"):
        return
    try:
        want = {int(x) for x in spec.split(",") if x.strip()}
        use = want & set(os.sched_getaffinity(0))
        if use:
            os.sched_setaffinity(0, use)
            log.info("Слух на ядрах %s", ",".join(str(n) for n in sorted(use)))
    except (OSError, ValueError):
        return


def main(argv=None):
    """Читает микрофон платы, проводит кадры через слух и по флагам пишет фразы или отдаёт их колонке."""
    p = argparse.ArgumentParser(description="Слух колонки на решётке AC108")
    p.add_argument("--config", default=None, help="speaker.toml колонки; без флага ищется сам")
    p.add_argument("--device", default=None)
    p.add_argument("--model-dir", default=None)
    p.add_argument("--word", action="append", default=None, help="имя модели, можно несколько раз")
    p.add_argument("--threshold", type=float, default=None)
    p.add_argument("--patience", type=int, default=None)
    p.add_argument("--loud", action="store_true", help="отладка без модели: слово = громкий луч")
    p.add_argument("--no-leds", action="store_true", help="выключить отладочную индикацию кольца")
    p.add_argument("--card", default=None, help="карта amixer для общей PGA")
    p.add_argument("--out", default="", help="писать моно 16 кГц подтверждённых фраз в wav")
    p.add_argument("--bus", action="store_true",
                   help="отдать фразу на шину колонки и не трогать регулятор карты")
    p.add_argument("--speaker", action="store_true",
                   help="отдать фразы колонке JARVIS и не зажигать своё кольцо")
    p.add_argument("--scout", type=float, default=None,
                   help="порог слабого слова во время музыки, от 0 до 1; иначе из speaker.toml, JARVIS_WAKE_SCOUT или 0.1")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    col = load_column(args.config)
    if args.device is None:
        args.device = col.device or DEVICE
    if args.card is None:
        args.card = col.card or "seeed4micvoicec"
    if args.model_dir is None:
        args.model_dir = col.model_dir
    if not args.word:
        args.word = col.words
    if col.leds is False or args.speaker:
        args.no_leds = True
    if args.speaker:
        args.bus = False
    _pin(os.environ.get("JARVIS_CPU", ""))
    if col.path:
        log.info("Настройки колонки: %s", col.path)
    try:
        scout = args.scout
        if scout is None:
            scout = col.scout if col.scout is not None else scout_from_env()
        threshold = args.threshold if args.threshold is not None else col.threshold
        patience = args.patience if args.patience is not None else col.patience
        hearing = Hearing(
            leds=not args.no_leds, model_dir=args.model_dir,
            names=args.word, loud=args.loud, scout=scout,
            threshold=0.5 if threshold is None else threshold,
            patience=1 if patience is None else patience,
        )
    except ValueError as exc:
        log.error("%s", exc)
        return 1
    pga = Pga(lambda db: amixer_apply(db, args.card))
    wav = None
    if args.out:
        wav = wave.open(args.out, "wb")
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
    speaker = SpeakerRef("" if col.aec is False else _ref_path())
    dump = FrameDump(RATE)
    from .probe import Probe
    probe = Probe()
    probe.glance = hearing.glance
    probe.detector_wav = hearing.trace.wav_bytes
    probe.start()
    edge = None
    feed = None
    if args.speaker:
        from .feed import ColumnFeed
        feed = ColumnFeed()
        feed.on_release = hearing.ask_release
        feed.start()
    elif args.bus:
        from .edge import Edge
        edge = Edge()
        edge.start()
        if probe.url:
            edge.client.send("link", "probe", url=probe.url, port=probe.port)
    mic = None
    try:
        mic = _Mic(args.device)
        log.info(
            "Слушаю %s. Кольцо: %s. Слабое слово во время музыки от %.2f",
            args.device, "выкл" if args.no_leds else "отладка", hearing.scout,
        )
        while True:
            try:
                raw = mic.frames.get(timeout=0.2)
            except queue.Empty:
                hearing.on_idle()
                if edge is not None and hearing.mode == "listen":
                    edge.note_listen()
                if feed is not None and hearing.mode == "listen":
                    feed.note_listen()
                continue
            samples, peak = samples_from_s32(raw, CHANNELS)
            pga.observe(peak)
            lost = mic.take_dropped()
            if lost:
                speaker.skip(lost * CHUNK)
            t_push = time.monotonic()
            ref = speaker.take(len(samples))
            dump.offer(samples, ref)
            step = hearing.push(samples, ref)
            stalled = (time.monotonic() - t_push) >= STALL_S
            probe.push("mic", hearing.ear_mic)
            probe.push("heard", hearing.ear_heard)
            probe.push("live", hearing.ear_live)
            hearing.ear_live = b""
            if edge is not None:
                if edge.observe(step) == "release":
                    hearing.release()
                elif step.mode == "listen":
                    edge.note_listen()
            if feed is not None:
                feed.observe(step)
                if hearing.mode == "listen":
                    feed.note_listen()
            if step.rejected:
                log.info("Сброс кодового слова")
            if step.phrase is not None and wav is not None:
                wav.writeframes(step.phrase.tobytes())
            if step.live is not None and wav is not None:
                wav.writeframes(np.asarray(step.live, np.int16).tobytes())
            if stalled:
                stale = release_stall(mic.frames, speaker, hearing)
                if stale:
                    log.info(
                        "Расчёт не успевал за звуком: выбрасываю %d мс микрофона и столько же опоры, комнату фильтра оставляю",
                        stale * CHUNK * 1000 // RATE,
                    )
            elif step.phrase is not None:
                # Очередь за время решения нельзя слать следом за фразой: сервер примет
                # запас за уже прошедшее ожидание речи. Та же длина уходит из опоры,
                # иначе следующая музыка встанет не напротив микрофона.
                stale = discard_pending(mic.frames)
                if stale:
                    speaker.skip(stale * CHUNK)
                    hearing.resync_after_gap()
                    log.info(
                        "Пока слово уточнялось, микрофон копил %d мс. Этот звук серверу не уходит",
                        stale * CHUNK * 1000 // RATE,
                    )
            if step.phrase is not None:
                az = step.azimuth
                deg = "" if az is None else f", {math.degrees(az) % 360:.0f}°"
                log.info("Фраза «%s» на сервер%s, %d отсчётов", step.word, deg, len(step.phrase))
    except KeyboardInterrupt:
        log.info("Стоп")
    finally:
        probe.close()
        dump.close()
        speaker.close()
        if mic is not None:
            mic.close()
        if edge is not None:
            edge.close()
        if feed is not None:
            feed.close()
        hearing.close()
        if wav is not None:
            wav.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
