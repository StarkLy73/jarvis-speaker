"""Микрофон: постоянный arecord, кадры по chunk_ms, кольцевой буфер pre-roll.

Для отладки: цифровое усиление (gain_db), подстановка записи вместо микрофона
(inject: запись проходит весь путь, как будто её сказали в комнате), измерение
уровня и фона (meter) и «отводы» (taps) для монитора и сохранения записей.
"""
import collections
import logging
import subprocess
import threading
import time

from .levels import NoiseMeter, apply_gain, apply_ramp
from .mic import ChannelMixer, peak_of

log = logging.getLogger("audio_in")


class AudioIn(threading.Thread):
    """Поток захвата: arecord или тишина, усиление, эхо и отдача кадра в on_frame."""

    def __init__(self, device, rate, chunk_ms, preroll_ms, on_frame,
                 simulate=False, gain_db=0.0, channels=1, mix="mean", array_cfg=None):
        super().__init__(daemon=True)
        self._array_cfg = array_cfg
        self.gain = 10 ** (float(gain_db) / 20)
        # AC108: 4 канала пишутся вместе. Наружу по-прежнему моно `rate` (протокол 16000).
        self.mixer = ChannelMixer(channels, mix)
        self.out_rate = int(rate)
        self.capture_rate = 48000 if int(channels) > 1 else int(rate)
        self.array = None
        self.array_cfg = None
        self.playing_fn = lambda: False
        self.wake_level_db = None
        self._tried_multi = False
        self.agc_hook = None                # fn(raw_peak, mono до усиления, пик после) — АРУ
        # поправка АРУ (дБ): гасит ступеньку усиления и плавно уходит в ноль
        self.comp_db = 0.0
        self._comp_target = 0.0             # куда ведём поправку на ближайших кадрах (рампа)
        self._comp_ramp = 0                 # сколько кадров рампы осталось
        self._comp_lock = threading.Lock()
        self.fade_db_s = 1.5
        self.meter = NoiseMeter(frame_s=chunk_ms / 1000)
        self.taps = []                      # fn(frame, injected): монитор, записи
        self._inject = collections.deque()
        self._inject_lock = threading.Lock()
        self.device = device
        self.rate = self.out_rate
        self.frame_bytes = self.out_rate * 2 * chunk_ms // 1000
        self.chunk_s = chunk_ms / 1000
        self._pre = collections.deque(maxlen=max(1, preroll_ms // chunk_ms))
        self.pre_norm_db = collections.deque(maxlen=self._pre.maxlen)
        self._on_frame = on_frame
        self.simulate = simulate
        self._halt = threading.Event()
        self._proc = None
        self.echo = None                    # echo.EchoCanceller: колонка не слышит саму себя

    def preroll(self) -> list:
        """Снимок последних кадров (включая только что пришедший)."""
        return list(self._pre)

    def inject(self, pcm: bytes) -> float:
        """Подставить запись (16 кГц, 16 бит, моно) вместо микрофона. Возвращает длительность."""
        n = self.frame_bytes
        pcm += bytes((-len(pcm)) % n)
        with self._inject_lock:
            self._inject.clear()
            self._inject.extend(pcm[i:i + n] for i in range(0, len(pcm), n))
            # полсекунды тишины после записи: фраза не обрывается на полуслове
            self._inject.extend(bytes(n) for _ in range(int(0.5 * self.rate * 2 / n)))
        return len(pcm) / (self.rate * 2)

    def compensate(self, delta_db: float, ramp_s: float = 0.0):
        """Добавить поправку delta_db (обычно −шаг усиления АРУ). ramp_s > 0 — ввести её
        плавно за это время (аналоговое усиление платы меняется с задержкой)."""
        with self._comp_lock:
            frames = max(0, int(round(ramp_s / self.chunk_s)))
            base = self._comp_target if self._comp_ramp else self.comp_db
            self._comp_target = max(-24.0, min(24.0, base + delta_db))
            if frames:
                self._comp_ramp = frames
            else:
                self.comp_db, self._comp_ramp = self._comp_target, 0

    def _comp_next(self) -> tuple[float, float]:
        """Поправка на начало и конец текущего кадра (дБ)."""
        with self._comp_lock:
            c0 = self.comp_db
            if self._comp_ramp:
                c1 = c0 + (self._comp_target - c0) / self._comp_ramp
                self._comp_ramp -= 1
            else:
                step = self.fade_db_s * self.chunk_s
                c1 = 0.0 if abs(c0) <= step else c0 - step * (1 if c0 > 0 else -1)
                self._comp_target = c1
            self.comp_db = c1
            return c0, c1

    def injecting(self) -> bool:
        """В очереди ещё есть подставленная запись."""
        return bool(self._inject)

    def _front(self):
        if self.array is None and self.mixer.channels > 1:
            from .array import ArrayFront
            self.array = ArrayFront(self.mixer.channels, self._array_cfg, chunk_ms=int(self.chunk_s * 1000))
        return self.array

    def _deliver(self, frame: bytes, t: float = None, *, raw_peak: int = None, aec_done: bool = False):
        injected = False
        if self._inject:
            with self._inject_lock:
                if self._inject:
                    frame, injected = self._inject.popleft(), True
                    aec_done = False
        pre_level = None
        if not injected:
            pre = frame
            c0, c1 = self._comp_next() if (self.comp_db or self._comp_ramp) else (0.0, 0.0)
            if c0 or c1:
                g0 = self.gain * 10 ** (c0 / 20)
                g1 = self.gain * 10 ** (c1 / 20)
                frame = apply_ramp(frame, g0, g1)       # мягкое ограничение: поправка не обрезает
            elif self.gain != 1.0:
                frame = apply_gain(frame, self.gain)
            if self.agc_hook is not None:
                try:
                    if raw_peak is None:
                        raw_peak = self.mixer.last_peak if self.mixer.channels > 1 else peak_of(pre)
                    self.agc_hook(raw_peak, pre, peak_of(frame) if frame is not pre else raw_peak)
                except Exception:
                    log.exception("АРУ")
            if aec_done:
                from .levels import frame_db
                pre_level = frame_db(frame)
                front = self.array
                if front is not None:
                    frame = front.norm.apply(frame)
        ec = self.echo
        if ec is not None and not aec_done:
            try:
                frame = ec.skip(frame, t) if injected else ec.process(frame, t)
            except Exception:  # noqa: BLE001
                log.exception("эхоподавление: кадр пропущен без обработки")
        self.meter.add(frame)
        for tap in self.taps:
            try:
                tap(frame, injected)
            except Exception:
                log.exception("ошибка в отводе микрофона")
        self._pre.append(frame)
        if pre_level is not None:
            self.pre_norm_db.append(pre_level)
        try:
            self._on_frame(frame)
        except Exception:
            log.exception("ошибка в обработчике кадра")

    def run(self):
        """Читать микрофон кадрами и отдавать их дальше, пока поток не остановят."""
        if self.simulate:
            silence = bytes(self.frame_bytes)
            nxt = time.monotonic()
            while not self._halt.is_set():
                self._deliver(silence, time.monotonic())
                nxt += self.chunk_s
                time.sleep(max(0.0, nxt - time.monotonic()))
            return
        while not self._halt.is_set():
            if not self.device:
                log.error("Микрофон не найден; повтор через 5 с")
                self._halt.wait(5)
                continue
            ch = self.mixer.channels
            cap = self.capture_rate if ch > 1 else self.out_rate
            cmd = ["arecord", "-q", "-D", self.device, "-t", "raw",
                   "-f", "S16_LE", "-r", str(cap), "-c", str(ch), "-"]
            got = 0
            t0 = time.monotonic()
            try:
                self._proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                if self.echo is not None:
                    self.echo.mic_restarted()       # новый arecord — новая привязка ко времени
                log.info("Микрофон открыт: %s, %d Гц, каналов: %d", self.device, cap, ch)
                need = cap * 2 * int(self.chunk_s * 1000) // 1000 * ch
                while not self._halt.is_set():
                    raw = self._proc.stdout.read(need)
                    if len(raw) < need:
                        break
                    got += 1
                    t = time.monotonic()
                    if ch > 1:
                        front = self._front()
                        playing = False
                        try:
                            playing = bool(self.playing_fn())
                        except Exception:
                            playing = False
                        mono = front.process(raw, echo=self.echo, playing=playing, t=t)
                        self.mixer.last_peak = front.last_peak
                        self._deliver(mono, t, raw_peak=front.last_peak, aec_done=True)
                    else:
                        self._deliver(raw, t)
            except OSError as e:
                log.error("arecord: %s", e)
            finally:
                if self._proc:
                    self._proc.kill()
                    self._proc.wait()
            if not self._halt.is_set():
                if ch > 1 and got == 0 and time.monotonic() - t0 < 3:
                    # плата не отдаёт столько каналов (другой драйвер, USB-микрофон)
                    log.warning("Микрофон не открылся с %d каналами — записываю один канал", ch)
                    self.mixer = ChannelMixer(1, "mean")
                    self.capture_rate = self.out_rate
                    self.array = None
                    continue
                log.warning("Поток микрофона оборвался, перезапуск через 1 с")
                self._halt.wait(1)

    def stop(self):
        """Остановить поток и завершить arecord, если он запущен."""
        self._halt.set()
        if self._proc:
            try:
                self._proc.kill()
            except OSError:
                pass
