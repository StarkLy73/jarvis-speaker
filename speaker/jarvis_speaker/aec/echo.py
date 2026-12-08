"""Эхоподавление (колонка 0.13.0): колонка не слышит саму себя — ответ, музыку, звук ТВ.

Устроено как адаптивная система, которой не нужно знать конструкцию колонки:

1. Опорный сигнал. Всё, что колонка отдаёт в динамик (AudioOut), после программной
   громкости и с поправкой на аппаратную (регулятор платы) переводится в 16 кГц моно и
   кладётся на общую ось времени с микрофоном — по номерам отсчётов микрофона
   (RefTimeline). Вместо этого можно читать ALSA-петлю (snd-aloop) — тогда в опорный
   попадает и звук Kodi, который идёт в HDMI мимо колонки ([aec] reference).

2. Задержка «отдали → услышали» (DelayTracker). Каждые полсекунды, пока что-то играет,
   GCC-PHAT между микрофоном и опорным в окне −0,1…+0,9 с: буфер вывода, задержка
   саундбара/ТВ, путь по воздуху. Новый поток вывода, недогрузка, дрейф часов, смена
   джек ↔ HDMI — задержка находится заново за 0,5–1 с, а фильтр не переучивается: он
   описывает только путь по воздуху после найденной задержки.

3. Адаптивный фильтр (EchoFilter): блочный частотный NLMS с разбиением (MDF, как в Speex),
   20 мс блок, хвост 100–400 мс. Шаг по каждой частоте — из оценки «сколько эха ещё
   осталось» (утечка), поэтому, когда в комнате говорят поверх музыки, фильтр почти не
   учится и не портит речь. Два фильтра: фоновый учится, рабочий подменяется им только
   когда тот точно лучше; разошёлся — откат.

4. Подавление остатка (ResidualSuppressor): то, что линейный фильтр не убрал (дребезг
   корпуса, искажения усилителя), — спектральное ослабление по оценке остаточного эха,
   не глубже floor_db. Добавляет 20 мс задержки микрофону.

5. Подстройка звуком (calibrate): два свипа 100 Гц–7,5 кГц на двух громкостях. По ним —
   точная задержка, импульсная характеристика (фильтр начинает сразу с неё, без
   схождения), длина хвоста, связь динамик→микрофон, «предел линейной модели»
   (насколько корпус/усилитель искажают — при перегрузке он падает на громком свипе)
   и слышимость эха каждым из 4 микрофонов. Профиль (фильтр, задержка, хвост) хранится
   по устройству вывода в /var/lib/jarvis/aec/ и подхватывается при запуске.

Пока ничего не играет, звук микрофона проходит без изменений (только задержка 20 мс).
Нужен numpy (он уже стоит для кодового слова).
"""
from __future__ import annotations

import json
import logging
import math
import re
import subprocess
import threading
import time
from pathlib import Path

try:
    import numpy as np
except ImportError:          # 32-битная ОС без numpy: эхоподавления нет
    np = None

log = logging.getLogger("echo")

RATE = 16000
N = 320                       # блок 20 мс
RING = 1 << 18                # 16,4 с истории опорного и микрофона
PRE = 128                     # 8 мс до прямого пути: фильтру видно чуть раньше пика
EARLY = 400                   # прямой путь ищется до 25 мс раньше самого сильного пика
FUTURE = RATE                 # опорный можно положить не дальше 1 с вперёд

DEFAULTS = {"enabled": True,
            "tail_ms": 250,           # длина фильтра (хвост эха комнаты); калибровка уточнит
            "min_delay_ms": -100, "max_delay_ms": 900,
            "res": 1.0,               # подавление остатка: 0 — выкл., 1 — обычно, 2 — сильно
            "res_floor_db": -18.0,    # глубже остаток не давить (речь поверх музыки остаётся)
            "reference": "output",    # "output" — что играет колонка; или ALSA-устройство петли
            "cal_level_db": -16.0}    # громкость первого свипа (второй на 8 дБ громче)


def _hann(n):
    return (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(n) / n)).astype(np.float32)


# ===================================================================== перевод в 16 кГц
class Downsampler:
    """Поток PCM любой частоты (s16/s32, моно/стерео) -> float32 16 кГц моно, без разрывов
    между кусками: ФНЧ 7 кГц на исходной частоте + линейная интерполяция."""

    TAPS = 63

    def __init__(self, rate: int):
        self.rate = int(rate)
        fc = min(0.45, 7000.0 / self.rate)
        n = np.arange(self.TAPS) - (self.TAPS - 1) / 2
        h = 2 * fc * np.sinc(2 * fc * n) * np.hamming(self.TAPS)
        self.h = (h / h.sum()).astype(np.float32)
        self.hist = np.zeros(self.TAPS - 1, np.float32)
        self.step = self.rate / RATE
        self.pos = 0.0                # позиция следующего выходного отсчёта во входном потоке
        self.base = 0                 # сколько входных отсчётов уже пришло
        self.prev = np.zeros(0, np.float32)
        # задержка ФНЧ в выходных отсчётах (вычитается при раскладке на ось)
        self.delay = (self.TAPS - 1) / 2 / self.step

    @staticmethod
    def to_mono(data: bytes, width: int, channels: int) -> "np.ndarray":
        """Перевести кусок s16 или s32 в моно float от −1 до 1."""
        dt = "<i2" if width == 2 else "<i4"
        full = 32768.0 if width == 2 else 2147483648.0
        x = np.frombuffer(data[:len(data) - len(data) % (width * channels)], dtype=dt)
        x = x.astype(np.float32) / full
        if channels > 1:
            x = x.reshape(-1, channels).mean(axis=1)
        return x

    def feed(self, x: "np.ndarray") -> "np.ndarray":
        """Отфильтровать кусок и отдать новые отсчёты 16 кГц без разрыва с прошлым."""
        if not len(x):
            return np.zeros(0, np.float32)
        buf = np.concatenate([self.hist, x])
        y = np.convolve(buf, self.h, mode="valid").astype(np.float32)    # len == len(x)
        self.hist = buf[-(self.TAPS - 1):]
        # y[i] соответствует входному отсчёту base + i
        seg = np.concatenate([self.prev, y])
        start = self.base - len(self.prev)
        end = self.base + len(y)                     # не включительно
        out_pos = []
        p = self.pos
        while p <= end - 1 - 1e-9:
            out_pos.append(p)
            p += self.step
        self.base = end
        if not out_pos:
            self.prev = seg[-1:]
            return np.zeros(0, np.float32)
        q = np.asarray(out_pos) - start
        i0 = np.floor(q).astype(int)
        fr = (q - i0).astype(np.float32)
        i1 = np.minimum(i0 + 1, len(seg) - 1)
        out = seg[i0] * (1 - fr) + seg[i1] * fr
        self.pos = p
        self.prev = seg[-1:]
        return out.astype(np.float32)


# ===================================================================== общая ось времени
class MicClock:
    """Номер отсчёта микрофона <-> time.monotonic(): по самым ранним приходам кадров
    (кадр не может прийти раньше, чем записан), с медленным подтягиванием вверх."""

    def __init__(self):
        self.base = None
        self.count = 0                # отсчётов пришло

    def frame(self, t_arrival: float, n: int):
        """Учесть приход n отсчётов и подтянуть начало оси времени."""
        self.count += n
        cand = t_arrival - self.count / RATE
        if self.base is None or cand < self.base:
            self.base = cand
        else:
            self.base += (cand - self.base) * 0.002

    def index_at(self, t: float):
        """Номер отсчёта микрофона в момент t; None, пока ось не привязана."""
        return None if self.base is None else (t - self.base) * RATE

    def reset(self):
        """Сбросить привязку оси и счётчик отсчётов."""
        self.base, self.count = None, 0


class Ring:
    """Кольцевой буфер float32 по абсолютному номеру отсчёта."""

    def __init__(self, size=RING):
        self.a = np.zeros(size, np.float32)
        self.size = size

    def get(self, start: int, n: int) -> "np.ndarray":
        """Скопировать n отсчётов кольца с абсолютного номера start."""
        i = start % self.size
        if i + n <= self.size:
            return self.a[i:i + n].copy()
        k = self.size - i
        return np.concatenate([self.a[i:], self.a[:n - k]])

    def put(self, start: int, x: "np.ndarray", add=False):
        """Записать блок с номера start; add прибавляет его к тому, что уже лежит."""
        n = len(x)
        i = start % self.size
        k = min(n, self.size - i)
        if add:
            self.a[i:i + k] += x[:k]
            if k < n:
                self.a[:n - k] += x[k:]
        else:
            self.a[i:i + k] = x[:k]
            if k < n:
                self.a[:n - k] = x[k:]

    def zero(self, start: int, n: int):
        """Записать нули с номера start, не длиннее самого кольца."""
        if n > 0:
            self.put(start, np.zeros(min(n, self.size), np.float32))


class RefTimeline:
    """Опорный сигнал на оси номеров отсчётов микрофона. Потоки вывода складываются."""

    def __init__(self, clock: MicClock):
        self.clock = clock
        self.ring = Ring()
        self.lock = threading.Lock()
        self.cleared = 0              # до какого номера (не включ.) кольцо подготовлено
        self.last_write = -10 ** 12   # номер последнего записанного отсчёта (активность)

    def advance(self, mic_end: int):
        """Микрофон дошёл до mic_end: освободить место под будущее."""
        with self.lock:
            want = mic_end + FUTURE
            if want > self.cleared:
                start = max(self.cleared, want - self.ring.size + 4 * RATE)
                self.ring.zero(start, want - start)
                self.cleared = want

    def write(self, idx: int, x: "np.ndarray", mic_now: int):
        """Прибавить опору с номера idx, если она попадает в окно вокруг микрофона."""
        lo = mic_now - (self.ring.size - FUTURE - 2 * RATE)
        hi = mic_now + FUTURE
        if idx + len(x) <= lo or idx >= hi:
            return
        if idx < lo:
            x, idx = x[lo - idx:], lo
        if idx + len(x) > hi:
            x = x[:hi - idx]
        with self.lock:
            self.ring.put(idx, x, add=True)
            self.last_write = max(self.last_write, idx + len(x))

    def get(self, start: int, n: int):
        """Прочитать n отсчётов опоры с номера start."""
        with self.lock:
            return self.ring.get(start, n)


class OutTap:
    """Отвод с вывода колонки: кусок PCM, ушедший в aplay, -> на ось времени.

    Отсчёт n потока звучит в t0 + n/частота: t0 — первая запись (aplay набирает буфер
    почти сразу: сервер шлёт быстрее реального времени). Если кусок записали позже, чем
    он «должен был» прозвучать, — была недогрузка, t0 сдвигается. Остальное (буфер,
    путь по воздуху, саундбар) находит DelayTracker."""

    def __init__(self, timeline: RefTimeline, gain_fn=None):
        self.tl = timeline
        self.gain_fn = gain_fn or (lambda: 1.0)     # аппаратная громкость (множитель)
        self._streams = {}
        self._lock = threading.Lock()

    def __call__(self, key, rate, channels, width, data: bytes, t_write: float):
        if not data:
            return
        with self._lock:
            st = self._streams.get(key)
            if st is None or st["rate"] != rate:
                if len(self._streams) > 8:
                    self._streams.clear()
                st = {"rate": rate, "t0": t_write, "n": 0, "ds": Downsampler(rate),
                      "idx0": None, "out": 0}
                self._streams[key] = st
            x = Downsampler.to_mono(data, width, channels)
            late = t_write - (st["t0"] + st["n"] / rate)
            if late > 0.02:               # недогрузка: звук продолжится с момента записи
                st["t0"] += late
                if st["idx0"] is not None:
                    st["idx0"] += int(round(late * RATE))
            st["n"] += len(x)
            y = st["ds"].feed(x)
            if not len(y):
                return
            if st["idx0"] is None:
                i = self.tl.clock.index_at(st["t0"])
                if i is None:
                    return
                st["idx0"] = int(round(i - st["ds"].delay))
            idx = st["idx0"] + st["out"]
            st["out"] += len(y)
        g = float(self.gain_fn() or 0.0)
        if g != 1.0:
            y = y * np.float32(g)
        self.tl.write(idx, y, self.tl.clock.count)

    def end(self, key):
        """Забыть состояние потока вывода key."""
        with self._lock:
            self._streams.pop(key, None)


class LoopbackRef(threading.Thread):
    """Опорный из ALSA-петли (snd-aloop): всё, что играет система, в т. ч. Kodi в HDMI."""

    def __init__(self, device: str, timeline: RefTimeline):
        super().__init__(daemon=True, name="aec-loopback")
        self.device, self.tl = device, timeline
        self._halt = threading.Event()
        self._proc = None
        self.error = ""

    def run(self):
        """Читать петлю arecord и писать блоки на ось микрофона, пока поток не остановят."""
        n = N * 2
        while not self._halt.is_set():
            try:
                self._proc = subprocess.Popen(
                    ["arecord", "-q", "-D", self.device, "-t", "raw", "-f", "S16_LE",
                     "-r", str(RATE), "-c", "1", "-"], stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE)
                self.error = ""
                while not self._halt.is_set():
                    raw = self._proc.stdout.read(n * 2)
                    if len(raw) < n * 2:
                        break
                    t = time.monotonic()
                    i = self.tl.clock.index_at(t)
                    if i is None:
                        continue
                    x = np.frombuffer(raw, "<i2").astype(np.float32) / 32768.0
                    self.tl.write(int(round(i)) - n, x, self.tl.clock.count)
                err = (self._proc.stderr.read() or b"").decode(errors="replace").strip()
                self.error = err[:200] or "петля закрылась"
            except OSError as e:
                self.error = str(e)
            finally:
                if self._proc:
                    self._proc.kill()
            if not self._halt.is_set():
                log.warning("Эхоподавление: петля %s: %s, повтор через 5 с", self.device, self.error)
                self._halt.wait(5)

    def stop(self):
        """Остановить поток петли и завершить arecord."""
        self._halt.set()
        if self._proc:
            try:
                self._proc.kill()
            except OSError:
                pass


# ===================================================================== задержка
def gcc_phat(mic: "np.ndarray", ref: "np.ndarray", lmin: int, lmax: int):
    """mic — W отсчётов, кончающихся в m_end; ref — отсчёты [m_end − W − lmax, m_end − lmin).
    -> (задержка L: mic[t] ≈ ref[t − L], дробная; уверенность). Полоса 200 Гц–6 кГц."""
    w = len(mic)
    n = 1 << int(math.ceil(math.log2(len(ref) + w)))
    R = np.fft.rfft(ref, n)
    M = np.fft.rfft(mic, n)
    C = M * np.conj(R)
    f = np.fft.rfftfreq(n, 1.0 / RATE)
    C[(f < 200) | (f > 6000)] = 0
    C /= np.abs(C) + 1e-12
    cc = np.fft.irfft(C, n)
    span = lmax - lmin
    seg = np.concatenate([cc[n - span:], cc[:1]])        # k = −span…0 -> L = lmin…lmax
    k = int(np.argmax(seg))
    body = np.delete(seg, slice(max(0, k - 8), k + 9))
    mu, sd = (float(body.mean()), float(body.std()) + 1e-12) if len(body) > 10 else (0.0, 1.0)
    conf = (float(seg[k]) - mu) / sd
    # самый сильный пик — не всегда прямой путь (отражение бывает громче): берём самый
    # ранний заметный пик в 25 мс до него — фильтру нужен весь путь с самого начала
    thr = max(0.3 * float(seg[k]), mu + 6 * sd)
    a = max(0, k - EARLY)
    early = np.nonzero(seg[a:k + 1] > thr)[0]
    if len(early):
        k = a + int(early[0])
        while k + 1 < len(seg) and seg[k + 1] > seg[k]:
            k += 1                                     # вершина этого пика
    frac = 0.0
    if 0 < k < len(seg) - 1:                           # доля отсчёта: парабола по трём точкам
        y0, y1, y2 = float(seg[k - 1]), float(seg[k]), float(seg[k + 1])
        den = y0 - 2 * y1 + y2
        if den < 0:
            frac = max(-0.5, min(0.5, 0.5 * (y0 - y2) / den))
    return lmin + k + frac, conf


class DelayTracker:
    """Где в опорном находится то, что сейчас слышит микрофон: модель задержки
    L(m) = lag + slope·(m − m_ref) (в отсчётах) — прямая по замерам GCC-PHAT (раз в 0,5 с, с
    точностью до доли отсчёта): дрожание замеров сглаживается, дрейф часов (джек, HDMI,
    саундбар) отслеживается плавно — опорный читается с дробным
    сдвигом, и фильтру не приходится переучиваться. Скачок (новый поток, недогрузка, другой
    выход) — сразу новая задержка."""

    WIN = RATE                    # окно 1 с
    EVERY = RATE // 2             # раз в 0,5 с
    CONF = 9.0                    # уверенность пика GCC-PHAT (σ над фоном)
    JUMP = 8                      # расхождение больше 0,5 мс — скачок, а не дрейф
    FIT = 120                     # прямая по последним 60 с замеров

    def __init__(self, lmin: int, lmax: int):
        self.lmin, self.lmax = lmin, lmax
        self.lag = None               # задержка в m_ref, отсчётов (дробная)
        self.slope = 0.0              # изменение задержки на отсчёт (дрейф)
        self.m_ref = 0
        self.conf = 0.0
        self._cand = None
        self._next = 0
        self.history = []             # (время, замер) — для журнала
        self._pts = []                # (номер отсчёта, замер) с последнего скачка
        self.jumps = 0

    def at(self, m: float):
        """Задержка в отсчётах на номере m; None, пока замер не принят."""
        return None if self.lag is None else self.lag + self.slope * (m - self.m_ref)

    def set(self, lag: float, m: int, slope: float = None):
        """Запомнить задержку в точке m и наклон дрейфа, если он передан."""
        self.lag, self.m_ref = float(lag), int(m)
        if slope is not None:
            self.slope = slope

    def due(self, mic_end: int) -> bool:
        """Подошло ли время следующего замера задержки."""
        return mic_end >= self._next

    def snapshot(self, mic_end: int, mic_ring: Ring, ref: RefTimeline):
        """Отрезки для замера (быстро, под замком). None — нечего мерить."""
        self._next = mic_end + self.EVERY
        m = mic_ring.get(mic_end - self.WIN, self.WIN)
        r = ref.get(mic_end - self.WIN - self.lmax, self.WIN + self.lmax - self.lmin)
        if float(np.mean(r * r)) < 1e-7 or float(np.mean(m * m)) < 1e-9:
            return None
        return mic_end, m, r

    def measure(self, snap):
        """Тяжёлая часть (БПФ ~2 с звука) — вне замка, в своём потоке."""
        mic_end, m, r = snap
        est, conf = gcc_phat(m, r, self.lmin, self.lmax)
        return mic_end, est, conf

    def update(self, mic_end: int, mic_ring: Ring, ref: RefTimeline, now: float):
        """Замер и применение сразу (подстройка, тесты)."""
        snap = self.snapshot(mic_end, mic_ring, ref)
        if snap is None:
            return False
        return self.apply(*self.measure(snap), now)

    def apply(self, mic_end: int, est: float, conf: float, now: float):
        """-> True, если задержка скачком сменилась (опорный надо перечитать)."""
        self.conf = conf
        if conf < self.CONF:
            return False
        mid = mic_end - self.WIN // 2             # замер относится к середине окна
        self.history = (self.history + [(now, est)])[-240:]
        if self.lag is None:
            self._pts = [(mid, est)]
            self.set(est, mid, 0.0)
            return True
        err = est - self.at(mid)
        if abs(err) <= self.JUMP:
            self._cand = None
            # прямая по замерам с последнего скачка (до 60 с): задержка и дрейф сразу точно,
            # без раскачки петли; пока замеров мало — без наклона
            self._pts = (self._pts + [(mid, est)])[-self.FIT:]
            ms = np.array([p[0] for p in self._pts], float)
            vs = np.array([p[1] for p in self._pts], float)
            if len(ms) >= 4 and ms[-1] - ms[0] >= 2 * RATE:
                k, c = np.polyfit(ms - ms[-1], vs, 1)
                self.set(c, int(ms[-1]), max(-2e-4, min(2e-4, float(k))))
            else:                                  # мало замеров: наклон прежний, сдвиг — по ним
                self.set(float(np.mean(vs - self.slope * (ms - mid))), mid)
            return False
        # скачок: принять сразу при очень чётком пике, иначе после подтверждения
        if conf > 2 * self.CONF or (self._cand is not None and abs(self._cand - est) <= 2):
            self.set(est, mid)
            self._pts = [(mid, est)]
            self._cand = None
            self.jumps += 1
            return True
        self._cand = est
        return False

    def drift_ppm(self):
        """Наклон дрейфа в миллионных; None без задержки или если замеров меньше 20."""
        return None if self.lag is None or len(self.history) < 20 else self.slope * 1e6


_KERN = {}


FK = 32                       # длина дробного sinc


def frac_kernel(f: float) -> "np.ndarray":
    """sinc с окном Кайзера: значение в позиции i + f (0 ≤ f < 1), шаг 1/128."""
    q = int(round(f * 128)) % 128
    k = _KERN.get(q)
    if k is None:
        t = (FK // 2 - 1) + q / 128 - np.arange(FK)
        k = (np.sinc(t) * np.kaiser(FK, 9.0)).astype(np.float32)
        k /= k.sum()
        _KERN[q] = k
    return k


def read_frac(tl: "RefTimeline", pos: float, n: int) -> "np.ndarray":
    """Опорный с дробной позиции pos (n отсчётов)."""
    i = math.floor(pos)
    f = pos - i
    if f < 1 / 256:
        return tl.get(i, n)
    if f > 1 - 1 / 256:
        return tl.get(i + 1, n)
    seg = tl.get(i - (FK // 2 - 1), n + FK - 1)
    return np.correlate(seg, frac_kernel(f), "valid").astype(np.float32)


# ===================================================================== фильтр
class EchoFilter:
    """Частотный NLMS с разбиением (MDF): блок N, БПФ 2N, K частей. Два фильтра."""

    MU_MAX = 0.5
    MU_START = 0.25

    def __init__(self, parts: int, block: int | None = None, rate: int | None = None):
        self.n = int(N if block is None else block)
        self.rate = int(RATE if rate is None else rate)
        self.K = int(parts)
        b = self.n + 1
        self.X = np.zeros((self.K, b), np.complex64)    # спектры последних блоков опорного
        self.W = np.zeros((self.K, b), np.complex64)    # фоновый (учится)
        self.Wf = np.zeros((self.K, b), np.complex64)   # рабочий (на выход)
        self.xprev = np.zeros(self.n, np.float32)
        self.Eh = np.zeros(b, np.float32)
        self.Yh = np.zeros(b, np.float32)
        self.Pey = 0.0
        self.Pyy = 1e-12
        self.leak = 0.5
        self.adapted = False
        self.ref_seen = 0.0           # секунд опорного со звуком
        self.Sff = self.Sbb = self.Sdd = 1e-9
        self._better = 0
        self.diverged = 0

    def resize(self, parts: int):
        """Изменить число частей фильтра, перенеся уже накопленные коэффициенты."""
        if parts == self.K:
            return
        K = int(parts)
        block_n = self.n
        def fit(a):
            out = np.zeros((K, block_n + 1), np.complex64)
            out[:min(K, self.K)] = a[:min(K, self.K)]
            return out
        self.X, self.W, self.Wf = fit(self.X), fit(self.W), fit(self.Wf)
        self.K = K

    def set_history(self, blocks: "np.ndarray"):
        """Опорный последних K+1 блоков подряд (после смены задержки): (K+1)·N отсчётов."""
        block_n = self.n
        for j in range(self.K):
            seg = blocks[(self.K - 1 - j) * block_n:(self.K + 1 - j) * block_n]
            self.X[j] = np.fft.rfft(seg)
        self.xprev = blocks[-block_n:].copy()

    def load_ir(self, h: "np.ndarray"):
        """Импульсная характеристика (после задержки) -> оба фильтра; схождения не надо."""
        block_n = self.n
        h = np.asarray(h, np.float32)[:self.K * block_n]
        h = np.pad(h, (0, self.K * block_n - len(h)))
        parts = h.reshape(self.K, block_n)
        W = np.fft.rfft(np.concatenate([parts, np.zeros_like(parts)], axis=1), axis=1)
        self.W = W.astype(np.complex64)
        self.Wf = self.W.copy()
        self.adapted = True

    def reset(self):
        """Обнулить оба фильтра и признаки обучения."""
        self.W[:] = 0
        self.Wf[:] = 0
        self.adapted = False
        self.ref_seen = 0.0
        self.leak = 0.5
        self.Pey, self.Pyy = 0.0, 1e-12

    def ir(self) -> "np.ndarray":
        """Импульсная характеристика рабочего фильтра."""
        return np.fft.irfft(self.Wf, axis=1)[:, :self.n].reshape(-1)

    def process(self, d: "np.ndarray", x: "np.ndarray"):
        """Блок микрофона d и опорного x (по N) -> (выход e, оценка эха y, активен ли опорный)."""
        N = self.n
        RATE = self.rate
        blk = np.concatenate([self.xprev, x])
        self.xprev = x
        self.X[1:] = self.X[:-1]
        self.X[0] = np.fft.rfft(blk)
        xe = float(np.dot(x, x))
        active = xe > N * 1e-8 or bool(np.any(np.abs(self.X[1:]) > 1e-6))
        if not active:
            return d, np.zeros(N, np.float32), False
        if xe > N * 1e-7:
            self.ref_seen += N / RATE
        Yf = np.einsum("kb,kb->b", self.Wf, self.X)
        Yb = np.einsum("kb,kb->b", self.W, self.X)
        yf = np.fft.irfft(Yf)[N:].astype(np.float32)
        yb = np.fft.irfft(Yb)[N:].astype(np.float32)
        ef = d - yf
        eb = d - yb
        # --- выбор рабочего фильтра (фоновый — когда стабильно лучше; разошёлся — откат)
        a = 0.1
        self.Sff = (1 - a) * self.Sff + a * float(np.dot(ef, ef))
        self.Sbb = (1 - a) * self.Sbb + a * float(np.dot(eb, eb))
        self.Sdd = (1 - a) * self.Sdd + a * float(np.dot(d, d))
        if self.Sbb < 0.7 * self.Sff and self.Sbb < self.Sdd:
            self._better += 1
            if self._better >= 4:
                self.Wf = self.W.copy()
                self.Sff = self.Sbb
                self._better = 0
                ef, yf = eb, yb
        else:
            self._better = 0
            if self.Sbb > 8 * self.Sff and self.Sbb > 2 * self.Sdd:
                self.W = self.Wf.copy()             # фоновый разошёлся (двойной разговор)
                self.Sbb = self.Sff
                self.diverged += 1
        if self.Sff > 4 * self.Sdd and self.Sdd > 1e-7:
            self.reset()                            # рабочий хуже, чем ничего — с нуля
            self.Sff = self.Sbb = self.Sdd
            return d, np.zeros(N, np.float32), True
        # --- шаг (по Valin: сколько эха ещё осталось в ошибке)
        z = np.zeros(N, np.float32)
        E = np.fft.rfft(np.concatenate([z, eb]))
        Y = np.fft.rfft(np.concatenate([z, yb]))
        e2 = (E.real ** 2 + E.imag ** 2).astype(np.float32)
        y2 = (Y.real ** 2 + Y.imag ** 2).astype(np.float32)
        # утечка (Speex): доля оценки эха, которая всё ещё видна в ошибке
        de, dy = e2 - self.Eh, y2 - self.Yh
        sa = N / RATE
        self.Eh = (1 - sa) * self.Eh + sa * e2
        self.Yh = (1 - sa) * self.Yh + sa * y2
        pyy = math.sqrt(float(np.dot(dy, dy))) + 1e-20
        pey = float(np.dot(de, dy)) / pyy
        see = float(e2.sum()) + 1e-20
        syy = float(y2.sum())
        alpha = min(2 * N / RATE * syy, 0.5 * N / RATE * see) / see
        self.Pey = (1 - alpha) * self.Pey + alpha * pey
        self.Pyy = (1 - alpha) * self.Pyy + alpha * pyy
        self.Pyy = max(self.Pyy, 1e-12)
        self.Pey = min(self.Pyy, max(0.005 * self.Pyy, self.Pey))
        self.leak = self.Pey / self.Pyy
        px = np.sum(self.X.real ** 2 + self.X.imag ** 2, axis=0) + 1e-6
        if self.adapted:
            mu = np.minimum(self.MU_MAX, self.leak * y2 / (e2 + 1e-9)).astype(np.float32)
        else:
            mu = np.full(N + 1, self.MU_START, np.float32)
            if self.ref_seen > 2.0 and self.Sdd > 1e-9 and self.Sff < 0.25 * self.Sdd:
                self.adapted = True                 # подавили хотя бы 6 дБ — дальше по утечке
        G = (mu / px)[None, :] * np.conj(self.X) * E[None, :]
        g = np.fft.irfft(G, axis=1)
        g[:, N:] = 0
        self.W += np.fft.rfft(g, axis=1).astype(np.complex64)
        return ef, yf, True


class LinearMicBank:
    """Отдельный линейный фильтр на микрофон и одна опора.

    Выход каждого канала совпадает по времени с его входом: остаток спектрально
    не давится, каналы не получают разных буферных сдвигов.
    """

    def __init__(self, channels: int, rate: int, tail_ms: float):
        self.rate = int(rate)
        self.channels = int(channels)
        self.n = max(1, int(round(self.rate * 0.020)))
        parts = max(3, min(25, int(math.ceil(float(tail_ms) / 20.0))))
        self.filters = [EchoFilter(parts, block=self.n, rate=self.rate) for _ in range(self.channels)]
        self._pend = np.zeros((0, self.channels), np.float32)
        self._xref = np.zeros(0, np.float32)

    def process(self, mics: "np.ndarray", ref: "np.ndarray") -> "np.ndarray":
        """Вычесть эхо по каналам блоками и вернуть массив той же длины."""
        mics = np.asarray(mics, np.float32)
        ref = np.asarray(ref, np.float32).reshape(-1)
        if len(ref) < len(mics):
            ref = np.pad(ref, (0, len(mics) - len(ref)))
        ref = ref[:len(mics)]
        self._pend = np.concatenate([self._pend, mics], axis=0)
        self._xref = np.concatenate([self._xref, ref])
        parts = []
        n = self.n
        while len(self._pend) >= n:
            d = self._pend[:n]
            x = self._xref[:n]
            self._pend = self._pend[n:]
            self._xref = self._xref[n:]
            block = np.empty((n, self.channels), np.float32)
            for c, flt in enumerate(self.filters):
                e, _, _ = flt.process(d[:, c], x)
                block[:, c] = e
            parts.append(block)
        if not parts:
            return mics.copy()
        y = np.concatenate(parts, axis=0)
        if len(y) < len(mics):
            y = np.concatenate([mics[:len(mics) - len(y)], y], axis=0)
        return y[:len(mics)]


class ResidualSuppressor:
    """Остаток эха после фильтра: спектральное ослабление, STFT 2N с перекрытием 50%."""

    def __init__(self, strength=1.0, floor_db=-18.0):
        self.win = np.sqrt(_hann(2 * N)).astype(np.float32)
        self.eprev = np.zeros(N, np.float32)
        self.yprev = np.zeros(N, np.float32)
        self.tail = np.zeros(N, np.float32)
        self.g = np.ones(N + 1, np.float32)
        self.R = np.zeros(N + 1, np.float32)
        self.set(strength, floor_db)

    def set(self, strength, floor_db):
        """Задать силу подавления остатка и нижнюю границу ослабления."""
        self.strength = max(0.0, float(strength))
        self.floor = 10 ** (float(floor_db) / 20)

    def process(self, e, y, leak: float, active: bool):
        """Спектрально ослабить остаток эха и вернуть блок с перекрытием окон."""
        fe = np.fft.rfft(self.win * np.concatenate([self.eprev, e]))
        if active and self.strength > 0:
            fy = np.fft.rfft(self.win * np.concatenate([self.yprev, y]))
            r = (2.0 * self.strength) * leak * (fy.real ** 2 + fy.imag ** 2)   # leak — доля остатка
            self.R = np.maximum(r, self.R * 0.7)     # остаток гаснет не мгновенно (реверберация)
            p = fe.real ** 2 + fe.imag ** 2 + 1e-12
            gt = np.clip(1.0 - self.R / p, self.floor, 1.0).astype(np.float32)
            # вниз быстро, вверх плавно: без «бульканья»
            self.g = np.where(gt < self.g, gt, 0.6 * self.g + 0.4 * gt).astype(np.float32)
        else:
            self.R *= 0.7
            self.g = (0.6 * self.g + 0.4).astype(np.float32)
        o = np.fft.irfft(fe * self.g).astype(np.float32) * self.win
        out = self.tail + o[:N]
        self.tail = o[N:].copy()
        self.eprev, self.yprev = e, y
        return out


# ===================================================================== подстройка звуком
def sweep(rate: int, seconds: float, f0=100.0, f1=7500.0, amp=0.15) -> "np.ndarray":
    """Экспоненциальный свип с плавными краями."""
    t = np.arange(int(rate * seconds)) / rate
    k = math.log(f1 / f0)
    x = np.sin(2 * math.pi * f0 * seconds / k * (np.exp(t * k / seconds) - 1))
    fade = int(0.02 * rate)
    env = np.ones_like(x)
    env[:fade] = np.linspace(0, 1, fade)
    env[-fade:] = np.linspace(1, 0, fade)
    return (amp * x * env).astype(np.float32)


def estimate_ir(d: "np.ndarray", r: "np.ndarray", length: int) -> "np.ndarray":
    """d ≈ r * h: регуляризованная деконволюция (r уже сдвинут на задержку − PRE)."""
    n = 1 << int(math.ceil(math.log2(len(d) + length)))
    R = np.fft.rfft(r, n)
    D = np.fft.rfft(d, n)
    p = R.real ** 2 + R.imag ** 2
    H = D * np.conj(R) / (p + 1e-3 * float(p.mean()))
    return np.fft.irfft(H, n)[:length].astype(np.float32)


def tail_ms(h: "np.ndarray", db=-30.0) -> float:
    """Время, за которое энергия хвоста (интеграл Шрёдера) падает на db от полной."""
    e = np.cumsum((h.astype(np.float64) ** 2)[::-1])[::-1]
    if e[0] <= 0:
        return 0.0
    lv = 10 * np.log10(e / e[0] + 1e-30)
    idx = np.nonzero(lv < db)[0]
    return (idx[0] if len(idx) else len(h)) / RATE * 1000


def linear_ceiling(d, r, h) -> float:
    """Насколько линейная модель объясняет микрофон (дБ): предел подавления фильтром."""
    y = np.convolve(r, h)[:len(d)]
    res = d - y
    return float(10 * np.log10((np.dot(d, d) + 1e-12) / (np.dot(res, res) + 1e-12)))


def _db(x) -> float:
    return float(10 * np.log10(np.mean(np.asarray(x, np.float64) ** 2) + 1e-12))


# ===================================================================== всё вместе
def _slug(s: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(s or "default"))[:60] or "default"


class EchoCanceller:
    """Встраивается между микрофоном (после сведения каналов и усиления) и всеми, кто его
    слушает: кодовое слово, сервер, монитор, перебивание."""

    def __init__(self, cfg: dict, state_dir, out_device: str, simulate=False):
        self.cfg = dict(DEFAULTS, **(cfg or {}))
        self.dir = Path(state_dir) / "aec" if state_dir else None
        self.out_device = str(out_device or "default")
        self.reason = ""
        self.ok = np is not None
        if not self.ok:
            self.reason = "нет numpy"
        self.lock = threading.RLock()
        self.on_status = None                 # fn(dict): серверу
        self.on_calibrated = None
        self.loopback = None
        self.calibrating = False
        self.calib = None                     # последний результат подстройки
        self._last_save = time.monotonic()
        self._stat_t = 0.0
        if not self.ok:
            return
        self.clock = MicClock()
        self.ref = RefTimeline(self.clock)
        self.mic_ring = Ring()                # микрофон до эхоподавления (для задержки и подстройки)
        rate_lo = int(self.cfg["min_delay_ms"]) * RATE // 1000
        rate_hi = int(self.cfg["max_delay_ms"]) * RATE // 1000
        self.tracker = DelayTracker(rate_lo, rate_hi)
        self.filter = EchoFilter(self._parts(self.cfg["tail_ms"]))
        self.res = ResidualSuppressor(self.cfg["res"], self.cfg["res_floor_db"])
        self.tap = OutTap(self.ref)
        self.enabled = bool(self.cfg["enabled"])
        self._pend = np.zeros(0, np.float32)      # кусок кадра, не кратный блоку
        self._outq = np.zeros(0, np.float32)
        self.mic_idx = 0                          # номер следующего отсчёта микрофона
        self.stats = {"erle": None, "active_s": 0.0}
        self._sd = self._se = 1e-12
        import collections
        self._erle_hist = collections.deque(maxlen=10)
        self._nblk = 0
        # замер задержки — в своём потоке (на Pi БПФ 2 с звука ~20 мс: не тормозить микрофон);
        # sync=True — сразу (тесты)
        self.sync = bool(simulate)
        self._measuring = False
        import queue
        self._jobs = queue.Queue()
        threading.Thread(target=self._worker, daemon=True, name="aec-delay").start()
        self._load_profile()
        self._reference(self.cfg["reference"])

    # ---------------- настройки и профиль ----------------
    @staticmethod
    def _parts(ms) -> int:
        return max(3, min(25, int(math.ceil(float(ms) / (N * 1000 / RATE)))))

    @property
    def profile(self) -> str:
        """Короткое имя профиля по устройству вывода и источнику опоры."""
        src = self.cfg["reference"]
        return _slug(self.out_device if src == "output" else f"{self.out_device}+{src}")

    def _reference(self, src: str):
        if self.loopback is not None:
            self.loopback.stop()
            self.loopback = None
        if src and src != "output":
            self.loopback = LoopbackRef(src, self.ref)
            self.loopback.start()

    def configure(self, d: dict):
        """С сервера: enabled, tail_ms, res, res_floor_db, reference."""
        if not self.ok:
            return
        with self.lock:
            for k in ("enabled", "tail_ms", "res", "res_floor_db", "reference"):
                if k in d and d[k] is not None:
                    self.cfg[k] = d[k]
            self.enabled = bool(self.cfg["enabled"])
            self.filter.resize(self._parts(self.cfg["tail_ms"]))
            self.res.set(self.cfg["res"], self.cfg["res_floor_db"])
            if "reference" in d:
                self._reference(str(self.cfg["reference"] or "output"))
                self._load_profile()
        self._save_settings()

    def _settings_path(self):
        return self.dir / "settings.json" if self.dir else None

    def load_settings(self):
        """Настройки с сервера (aec/settings.json) поверх speaker.toml."""
        p = self._settings_path()
        if not p or not p.exists():
            return
        try:
            d = json.loads(p.read_text())
            if isinstance(d, dict):
                self.configure(d)
        except (OSError, ValueError):
            pass

    def _save_settings(self):
        p = self._settings_path()
        if not p:
            return
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({k: self.cfg[k] for k in
                                     ("enabled", "tail_ms", "res", "res_floor_db", "reference")}))
        except OSError as e:
            log.warning("Эхоподавление: настройки не сохранены: %s", e)

    def _profile_path(self):
        return self.dir / f"{self.profile}.npz" if self.dir else None

    def _load_profile(self):
        p = self._profile_path()
        if not p or not p.exists():
            return
        try:
            z = np.load(p, allow_pickle=False)
            meta = json.loads(str(z["meta"]))
            W = z["W"]
            self.filter.resize(W.shape[0])
            self.cfg["tail_ms"] = W.shape[0] * N * 1000 // RATE
            self.filter.W = W.astype(np.complex64)
            self.filter.Wf = W.astype(np.complex64).copy()
            self.filter.adapted = True
            if meta.get("lag") is not None:
                self.tracker.set(float(meta["lag"]), 0, 0.0)   # номера отсчётов — с нуля
            self.calib = meta.get("calib")
            log.info("Эхоподавление: профиль «%s» (задержка %s мс, хвост %d мс)", self.profile,
                     round(self.tracker.lag / RATE * 1000) if self.tracker.lag is not None else "?",
                     self.cfg["tail_ms"])
        except Exception as e:  # noqa: BLE001 — битый файл: начнём заново
            log.warning("Эхоподавление: профиль не прочитан (%s) — учусь заново", e)

    def save_profile(self):
        """Сохранить рабочий фильтр и задержку в файл профиля, если фильтр уже обучен."""
        p = self._profile_path()
        if not p or not self.filter.adapted:
            return
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            lag = self.tracker.at(self.mic_idx)
            meta = {"lag": lag, "calib": self.calib, "saved": time.time()}
            tmp = p.with_suffix(".tmp.npz")
            np.savez(tmp, W=self.filter.Wf, meta=json.dumps(meta))
            tmp.replace(p)
            self._last_save = time.monotonic()
        except OSError as e:
            log.warning("Эхоподавление: профиль не сохранён: %s", e)

    def reset(self):
        """Забыть фильтр и задержку (конструкцию поменяли)."""
        if not self.ok:
            return
        with self.lock:
            self.filter.reset()
            self.tracker.lag = None
            self.tracker.slope = 0.0
            self.tracker.history = []
            self.tracker._pts = []
            self.calib = None
            self.stats["erle"] = None
            p = self._profile_path()
            if p and p.exists():
                p.unlink()
        log.info("Эхоподавление: профиль «%s» сброшен", self.profile)

    # ---------------- поток микрофона ----------------
    def mic_restarted(self):
        """Сбросить часы микрофона, если эхоподавление доступно."""
        if self.ok:
            with self.lock:
                self.clock.reset()

    def skip(self, frame: bytes, t_arrival: float = None) -> bytes:
        """Подставленная запись вместо микрофона (монитор, inject): ось времени идёт,
        фильтр не учится и не вычитает эхо из записи."""
        if not self.ok:
            return frame
        n = len(frame) // 2
        with self.lock:
            self.clock.frame(t_arrival if t_arrival is not None else time.monotonic(), n)
            self.mic_ring.put(self.mic_idx, np.zeros(n, np.float32))
            self.mic_idx += n
            self.ref.advance(self.mic_idx)
            self._pend = np.zeros(0, np.float32)
            self._outq = np.zeros(0, np.float32)
        return frame

    def reference_at(self, n: int, rate: int, t_arrival: float = None):
        """Опора на частоте микрофонов: один перевод, один общий лаг, без сдвига на канал."""
        if not self.ok:
            return np.zeros(int(n), np.float32)
        n = int(n)
        rate = int(rate)
        n16 = max(1, int(round(n * RATE / float(rate))))
        with self.lock:
            self.clock.frame(t_arrival if t_arrival is not None else time.monotonic(), n16)
            start = self.mic_idx
            self.mic_idx += n16
            self.ref.advance(self.mic_idx)
            lag = self.tracker.at(start)
            lag_i = 0 if lag is None else int(round(lag))
            ref16 = self.ref.get(start - lag_i, n16)
        if rate == RATE:
            y = ref16
        else:
            cached = getattr(self, "_mic_up", None)
            if cached is None or cached[0] != rate:
                from jarvis_speaker.audio.decimate import LinearPhaseUpsampler
                cached = (rate, LinearPhaseUpsampler(max(1, int(round(rate / RATE)))))
                self._mic_up = cached
            y = cached[1].feed(ref16)
        if len(y) < n:
            y = np.pad(y, (0, n - len(y)))
        return np.asarray(y[:n], np.float32)

    def process(self, frame: bytes, t_arrival: float = None) -> bytes:
        """Кадр микрофона S16_LE 16 кГц моно -> кадр той же длины без эха (задержка 20 мс)."""
        if not self.ok:
            return frame
        x = np.frombuffer(frame, "<i2").astype(np.float32) / 32768.0
        with self.lock:
            self.clock.frame(t_arrival if t_arrival is not None else time.monotonic(), len(x))
            start = self.mic_idx
            self.mic_ring.put(start, x)
            self.mic_idx += len(x)
            self.ref.advance(self.mic_idx)
            self._pend = np.concatenate([self._pend, x])
            out = [self._outq]
            while len(self._pend) >= N:
                d = self._pend[:N]
                self._pend = self._pend[N:]
                bstart = self.mic_idx - len(self._pend) - N
                out.append(self._block(d, bstart))
            q = np.concatenate(out)
            if len(q) < len(x):                       # кадр не кратен блоку: в начале тишина
                q = np.concatenate([np.zeros(len(x) - len(q), np.float32), q])
            y, self._outq = q[:len(x)], q[len(x):]
            if self.tracker.due(self.mic_idx) and not self._measuring:
                snap = self.tracker.snapshot(self.mic_idx, self.mic_ring, self.ref)
                if snap is not None:
                    if self.sync:
                        self._measured(self.tracker.measure(snap))
                    else:
                        self._measuring = True
                        self._jobs.put(snap)
        return np.clip(np.round(y * 32768.0), -32768, 32767).astype("<i2").tobytes()

    def _worker(self):
        while True:
            snap = self._jobs.get()
            try:
                res = self.tracker.measure(snap)
                with self.lock:
                    self._measured(res)
            except Exception:  # noqa: BLE001
                log.exception("Эхоподавление: замер задержки")
            finally:
                self._measuring = False

    def _measured(self, res):
        if self.tracker.apply(*res, time.monotonic()):
            self._history_for(self.mic_idx)
            log.debug("Эхоподавление: задержка %.1f мс (уверенность %.0f)",
                      self.tracker.at(self.mic_idx) / RATE * 1000, self.tracker.conf)

    def _history_for(self, mic_end: int):
        k = self.filter.K
        # следующий блок начнётся с mic_end − len(_pend); опорный для него — с этого места − задержка
        nxt = mic_end - len(self._pend)
        lag = self.tracker.at(nxt)
        self.filter.set_history(read_frac(self.ref, nxt - (lag - PRE) - (k + 1) * N, (k + 1) * N))

    def _block(self, d, bstart):
        lag = self.tracker.at(bstart)
        f = self.filter
        if not self.enabled or lag is None:
            return self.res.process(d, np.zeros(N, np.float32), f.leak, False)
        xr = read_frac(self.ref, bstart - (lag - PRE), N)
        e, y, active = f.process(d, xr)
        if active:
            self.stats["active_s"] += N / RATE
            a = 0.02
            self._sd = (1 - a) * self._sd + a * float(np.dot(d, d))
            self._se = (1 - a) * self._se + a * float(np.dot(e, e))
            if self._sd > 1e-8:
                self.stats["erle"] = 10 * math.log10(self._sd / (self._se + 1e-12))
            self._nblk += 1
            if self._nblk % 25 == 0 and self.stats["erle"] is not None:
                self._erle_hist.append(self.stats["erle"])
        # остаток эха после фильтра: по лучшему подавлению за последние ~5 с (во время речи
        # человека ошибка громкая, но остаток эха тот же — иначе давилась бы и речь)
        best = max(self._erle_hist) if self._erle_hist else 0.0
        resid = min(f.leak, 10 ** (-max(0.0, best) / 10))
        out = self.res.process(e, y, resid, active)
        if f.adapted and time.monotonic() - self._last_save > 120:
            threading.Thread(target=self.save_profile, daemon=True).start()
            self._last_save = time.monotonic()
        return out

    # ---------------- состояние ----------------
    def active(self) -> bool:
        """В опоре есть запись не старше двух секунд."""
        return self.ok and self.ref.last_write > self.mic_idx - 2 * RATE

    def describe(self) -> dict:
        """Собрать доступность, задержку, хвост, ERLE, профиль и последнюю подстройку."""
        if not self.ok:
            return {"available": False, "reason": self.reason}
        lag = self.tracker.at(self.mic_idx)
        erle = self.stats.get("erle")
        state = ("off" if not self.enabled else "calibrating" if self.calibrating else
                 "idle" if not self.active() else "searching" if lag is None else
                 "learning" if not self.filter.adapted else "ok")
        d = {"available": True, "enabled": self.enabled, "state": state,
             "profile": self.profile, "reference": self.cfg["reference"],
             "delay_ms": None if lag is None else round(lag / RATE * 1000, 1),
             "lock": round(self.tracker.conf, 1), "jumps": self.tracker.jumps,
             "drift_ppm": None, "tail_ms": self.filter.K * N * 1000 // RATE,
             "erle_db": None if erle is None else round(erle, 1),
             "leak_db": round(10 * math.log10(self.filter.leak), 1),
             "res": self.cfg["res"], "res_floor_db": self.cfg["res_floor_db"],
             "adapted": self.filter.adapted, "active_min": round(self.stats["active_s"] / 60, 1),
             "calib": self.calib}
        dr = self.tracker.drift_ppm()
        if dr is not None:
            d["drift_ppm"] = round(dr, 1)
        if self.loopback is not None and self.loopback.error:
            d["reference_error"] = self.loopback.error
        return d

    def tick(self):
        """Раз в 0,5 с из главного цикла: состояние серверу, пока что-то играет (раз в 2 с)."""
        if not self.ok or self.on_status is None:
            return
        now = time.monotonic()
        busy = self.active() or self.calibrating
        if (busy and now - self._stat_t >= 2) or (not busy and getattr(self, "_was_busy", False)):
            self._stat_t = now
            self.on_status(self.describe())
        self._was_busy = busy

    # ---------------- подстройка звуком ----------------
    def calibrate(self, out, mixer=None, wait=None) -> dict:
        """Сыграть свипы через вывод колонки (out: AudioOut), измерить путь и настроить
        фильтр. Блокирует ~7 с. mixer — ChannelMixer (уровни 4 микрофонов)."""
        if not self.ok:
            return {"ok": False, "error": self.reason}
        if self.calibrating:
            return {"ok": False, "error": "подстройка уже идёт"}
        if out.is_busy():
            return {"ok": False, "error": "колонка сейчас играет — подстройка после"}
        self.calibrating = True
        try:
            return self._calibrate(out, mixer, wait or time.sleep)
        finally:
            self.calibrating = False

    def _calibrate(self, out, mixer, sleep):
        rate = 48000
        a1 = 10 ** (float(self.cfg["cal_level_db"]) / 20)
        a2 = min(0.9, a1 * 10 ** (8 / 20))
        lead, sw, gap = 0.6, 1.6, 0.9
        sig = np.concatenate([np.zeros(int(lead * rate), np.float32), sweep(rate, sw, amp=a1),
                              np.zeros(int(gap * rate), np.float32), sweep(rate, sw, amp=a2),
                              np.zeros(int(gap * rate), np.float32)])
        pcm = (np.clip(sig, -1, 1) * 32767).astype("<i2").tobytes()
        levels = []
        base = list(mixer.levels) if mixer is not None else None
        m0 = self.mic_idx
        sid = f"aec-cal-{int(time.time())}"
        out.start(sid, rate)
        step = rate * 2 // 10
        for i in range(0, len(pcm), step):
            out.write(pcm[i:i + step])
        out.end()
        total = len(sig) / rate + float(self.cfg["max_delay_ms"]) / 1000 + 0.6
        t_end = time.monotonic() + total
        while time.monotonic() < t_end:
            sleep(0.1)
            if mixer is not None:
                levels.append(list(mixer.levels))
        with self.lock:
            m1 = self.mic_idx
            d = self.mic_ring.get(m0, m1 - m0)
            lo, hi = self.tracker.lmin, self.tracker.lmax
            r = self.ref.get(m0 - hi, (m1 - m0) + hi - lo)
        if float(np.mean(r * r)) < 1e-8:
            return {"ok": False, "error": "свип не попал в опорный сигнал (вывод не работает?)"}
        lag, conf = gcc_phat(d, r, lo, hi)
        if conf < 6:
            return {"ok": False, "error": f"эхо свипа не слышно в микрофоне (уверенность {conf:.0f}): "
                                          "громкость колонки на нуле или микрофон выключен"}
        # отрезки по опорному: где играли свипы (в отсчётах микрофона)
        rr = read_frac(self.ref, m0 - (lag - PRE), m1 - m0)
        nz = np.nonzero(np.abs(rr) > 1e-4)[0]
        if len(nz) < RATE:
            return {"ok": False, "error": "свип слишком короткий в опорном"}
        # два свипа: разрыв в середине
        gaps = np.nonzero(np.diff(nz) > RATE * gap * 0.5)[0]
        s1 = (nz[0], nz[gaps[0]] if len(gaps) else nz[-1])
        s2 = (nz[gaps[0] + 1], nz[-1]) if len(gaps) else None
        L = int(0.5 * RATE)
        pad = int(0.35 * RATE)
        d1 = d[s1[0]:min(len(d), s1[1] + pad)]
        r1 = rr[s1[0]:min(len(rr), s1[1] + pad)]
        h = estimate_ir(d1, r1, L)
        peak = int(np.argmax(np.abs(h)))
        noise = d[:max(1, s1[0] - RATE // 10)][-int(0.4 * RATE):]
        res = {"ok": True, "delay_ms": round((lag - PRE + peak) / RATE * 1000, 1),
               "lock": round(conf, 1),
               "tail_ms": round(float(tail_ms(h[peak:]))),
               "coupling_db": round(_db(d1) - _db(r1), 1),
               "noise_db": round(_db(noise), 1), "echo_db": round(_db(d1), 1),
               "ceiling_db": round(linear_ceiling(d1, r1, h), 1)}
        if s2 is not None:
            d2 = d[s2[0]:min(len(d), s2[1] + pad)]
            r2 = rr[s2[0]:min(len(rr), s2[1] + pad)]
            res["ceiling_loud_db"] = round(linear_ceiling(d2, r2, h), 1)
            res["echo_loud_db"] = round(_db(d2), 1)
            res["loud_gain_db"] = round(_db(d2) - _db(d1), 1)   # должно быть ≈ +8
        if base and levels:
            top = np.max(np.array(levels), axis=0)
            res["mics_db"] = [round(float(t - b), 1) for t, b in zip(top, base)]
        res["snr_db"] = round(res["echo_db"] - res["noise_db"], 1)
        res["advice"] = advise(res)
        # хвост: −30 дБ от пика + запас, 100–400 мс
        want = max(100, min(400, int(res["tail_ms"] + PRE * 1000 / RATE + 40)))
        with self.lock:
            self.filter.resize(self._parts(want))
            self.cfg["tail_ms"] = self.filter.K * N * 1000 // RATE
            self.tracker.set(lag, m0, 0.0)
            self.filter.load_ir(h)
            self._history_for(self.mic_idx)
            self.calib = dict(res, at=int(time.time()), tail_set_ms=self.cfg["tail_ms"])
        self.save_profile()
        self._save_settings()
        log.info("Эхоподавление: подстройка — задержка %.1f мс, хвост %d мс, связь %+.1f дБ, "
                 "предел %.1f дБ", res["delay_ms"], self.cfg["tail_ms"], res["coupling_db"],
                 res["ceiling_db"])
        return dict(self.calib)


def advise(r: dict) -> list:
    """Подсказки по результату подстройки — для экспериментов с конструкцией."""
    out = []
    if r.get("snr_db", 99) < 15:
        out.append("Эхо свипа едва громче фона: громкость колонки мала для замера — прибавьте и повторите.")
    c = r.get("ceiling_db")
    if c is not None and c < 15 and r.get("snr_db", 0) >= 20:
        out.append(f"Линейная модель объясняет эхо только на {c:.0f} дБ: корпус дребезжит, "
                   "динамик или усилитель искажают. Проверьте крепления, развяжите плату и динамик "
                   "(поролон, резина), уберите резонансы.")
    cl = r.get("ceiling_loud_db")
    if c is not None and cl is not None and c - cl > 6:
        out.append(f"На громком свипе предел падает на {c - cl:.0f} дБ — перегрузка. "
                   "Опустите «Потолок усилителя» на 6 дБ и повторите.")
    g = r.get("loud_gain_db")
    if g is not None and g < 5:
        out.append("Громкий свип прибавил меньше ожидаемых 8 дБ — ограничение в усилителе или микрофоне.")
    m = r.get("mics_db")
    if m and len(m) > 1:
        lo, hi = min(m), max(m)
        if hi - lo > 6:
            i = m.index(hi) + 1
            out.append(f"Микрофон {i} слышит динамик на {hi - lo:.0f} дБ сильнее остальных — "
                       f"он ближе к динамику или ловит вибрацию корпуса.")
    t = r.get("tail_ms")
    if t and t > 350:
        out.append(f"Длинный хвост эха ({t:.0f} мс): гулкая комната или звук через ТВ/саундбар. "
                   "Фильтр — 400 мс, остаток уберёт подавление остатка.")
    if not out:
        out.append("Всё в порядке: эхо линейное, фильтр начнёт работать сразу.")
    return out
