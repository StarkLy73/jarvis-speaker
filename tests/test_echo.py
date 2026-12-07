"""Колонка 0.13.0: адаптивное эхоподавление на модели комнаты (без железа).

Модель: колонка пишет звук в aplay кусками по 20 мс (первые 200 мс — сразу, дальше в
темпе вывода), динамик начинает звучать через play_ms, звук доходит до микрофона через
импульсную характеристику комнаты (прямой путь + затухающий хвост), к нему добавляется
речь человека и шум. Кадры микрофона по 40 мс приходят с дрожанием до 5 мс.
Запуск:  python3 tests/test_echo.py"""
import json
import math
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "speaker"))

from jarvis_speaker import echo as E  # noqa: E402

R16, R48 = 16000, 48000


def music(sec, seed=0, rate=R48):
    """Широкополосный «музыкальный» сигнал: окрашенный шум с огибающей долей 2 Гц."""
    rng = np.random.default_rng(seed)
    n = int(sec * rate)
    x = rng.standard_normal(n)
    x = np.convolve(x, np.ones(6) / 6, mode="same")           # чуть темнее
    env = 0.6 + 0.4 * np.abs(np.sin(2 * np.pi * 2 * np.arange(n) / rate))
    return (0.25 * x * env).astype(np.float32)


def speech(sec, seed=1, rate=R16, amp=0.08):
    rng = np.random.default_rng(seed)
    n = int(sec * rate)
    env = np.clip(np.sin(2 * np.pi * 3.5 * np.arange(n) / rate), 0, None) ** 2
    x = np.convolve(rng.standard_normal(n), [1, 0.6, 0.3], mode="same")
    return (amp * env * x).astype(np.float32)


def room_ir(ms=150, seed=3, coupling_db=-6.0, direct=16):
    rng = np.random.default_rng(seed)
    n = int(ms * R16 / 1000)
    h = rng.standard_normal(n) * np.exp(-np.arange(n) / (n / 6.9))   # −60 дБ к концу
    h[:direct] = 0
    h[direct] = 3.0
    h *= 10 ** (coupling_db / 20) / np.sqrt(np.sum(h ** 2))
    return h.astype(np.float32)


def down(x48):
    from scipy.signal import resample_poly
    return resample_poly(x48, 1, 3).astype(np.float32)


class Sim:
    """Колонка + комната. streams: [(t_start, сигнал 48 кГц, play_ms)]."""

    def __init__(self, seconds, streams, h, near=None, noise_db=-70, drift_ppm=0.0,
                 cfg=None, state_dir=None, nl=None):
        self.ec = E.EchoCanceller(dict({"enabled": True}, **(cfg or {})), state_dir, "plughw:0,0",
                                  simulate=True)      # замер задержки сразу, без потока
        self.n = int(seconds * R16)
        self.played = np.zeros(self.n + R16, np.float32)    # что реально звучит (16 кГц, абс. время)
        self.parts = []                                       # (t_write, ключ, байты)
        for k, (t0, x48, play_ms) in enumerate(streams):
            pcm = (np.clip(x48, -1, 1) * 32767).astype("<i2")
            step = 960
            for j in range(0, len(pcm), step):
                tw = t0 + max(0.0, j / R48 - 0.2)
                self.parts.append((tw, k, pcm[j:j + step].tobytes()))
            y = down(x48)
            if drift_ppm:                 # часы динамика идут быстрее: звук «сжат» во времени
                from scipy.signal import resample
                y = resample(y, int(round(len(y) / (1 + drift_ppm * 1e-6)))).astype(np.float32)
            s = int(round((t0 + play_ms / 1000) * R16))
            e = min(len(self.played), s + len(y))
            if e > s:
                self.played[s:e] += y[:e - s]
        self.parts.sort(key=lambda p: p[0])
        p = self.played if nl is None else nl(self.played)
        self.echo = np.convolve(p, h)[:self.n].astype(np.float32)
        self.near = np.zeros(self.n, np.float32) if near is None else near[:self.n]
        rng = np.random.default_rng(9)
        self.noise = (10 ** (noise_db / 20) * rng.standard_normal(self.n)).astype(np.float32)
        self.mic = self.echo + self.near + self.noise
        self.out = np.zeros(self.n, np.float32)

    def run(self, until=None, on_frame=None):
        F = 640
        rng = np.random.default_rng(5)
        pi = getattr(self, "_pi", 0)
        k0 = getattr(self, "_k", 0)
        last = (until or self.n) // F
        for k in range(k0, last):
            ta = (k + 1) * F / R16 + rng.uniform(0, 0.005)
            while pi < len(self.parts) and self.parts[pi][0] <= ta:
                tw, key, data = self.parts[pi]
                self.ec.tap(key, R48, 1, 2, data, tw)
                pi += 1
            fr = (np.clip(self.mic[k * F:(k + 1) * F], -1, 1) * 32767).astype("<i2").tobytes()
            o = self.ec.process(fr, ta)
            self.out[k * F:(k + 1) * F] = np.frombuffer(o, "<i2") / 32768.0
            if on_frame:
                on_frame(k)
        self._pi, self._k = pi, last
        return self

    def erle(self, t0, t1):
        """Подавление эха, дБ, на отрезке без речи (выход задержан на 20 мс)."""
        a, b = int(t0 * R16), int(t1 * R16)
        m = self.mic[a:b]
        o = self.out[a + E.N:b + E.N]
        return 10 * math.log10(np.mean(m ** 2) / (np.mean(o ** 2) + 1e-15))


def lag_ms(ec):
    return None if ec.tracker.lag is None else ec.tracker.lag / R16 * 1000


def test_downsampler_continuous_and_delay():
    x = music(1.0)
    whole = E.Downsampler(R48).feed(x)
    ds = E.Downsampler(R48)
    parts = np.concatenate([ds.feed(x[i:i + 701]) for i in range(0, len(x), 701)])
    assert len(parts) == len(whole) and np.allclose(parts, whole, atol=1e-6)
    # полоса: 1 кГц проходит (≈0 дБ), 10 кГц (выше 8 кГц — зеркало) подавлен
    for f, lo, hi in ((1000, -0.5, 0.5), (10000, -200, -35)):
        t = np.arange(R48) / R48
        y = E.Downsampler(R48).feed(np.sin(2 * np.pi * f * t).astype(np.float32))[1000:]
        g = 10 * np.log10(np.mean(y ** 2) / 0.5)
        assert lo < g < hi, (f, g)
    # 44,1 кГц: 1 кГц тоже без потерь (дробный шаг — интерполяция)
    t = np.arange(44100) / 44100
    y = E.Downsampler(44100).feed(np.sin(2 * np.pi * 1000 * t).astype(np.float32))[1000:]
    assert abs(10 * np.log10(np.mean(y ** 2) / 0.5)) < 0.5
    # 44,1 кГц стерео s32 — тоже 16 кГц
    ds2 = E.Downsampler(44100)
    st = (np.stack([x[:44100], x[:44100]], 1) * 2 ** 30).astype("<i4").tobytes()
    y = ds2.feed(E.Downsampler.to_mono(st, 4, 2))
    assert abs(len(y) - 16000) <= 1


def test_gcc_phat_finds_delay():
    rng = np.random.default_rng(0)
    ref = rng.standard_normal(R16 * 3).astype(np.float32)
    lag = 4321
    mic = np.zeros_like(ref)
    mic[lag:] = 0.3 * ref[:-lag]
    mic += 0.01 * rng.standard_normal(len(mic)).astype(np.float32)
    m_end = len(ref)
    W, lo, hi = R16, -1600, 14400
    got, conf = E.gcc_phat(mic[m_end - W:], ref[m_end - W - hi:m_end - lo], lo, hi)
    assert abs(got - lag) < 0.1 and conf > 20


def test_jack_music_converges_and_passes_silence():
    h = room_ir(120)
    sim = Sim(14, [(1.0, music(12), 30)], h).run()
    ec = sim.ec
    assert ec.tracker.lag is not None
    # до музыки — без изменений (только задержка 20 мс)
    a = int(0.3 * R16)
    assert np.max(np.abs(sim.out[a + E.N:a + E.N + 4000] - sim.mic[a:a + 4000])) < 2 / 32768
    e = sim.erle(8, 12)
    assert e > 25, e
    d = ec.describe()
    assert d["state"] in ("ok", "learning") and d["erle_db"] > 20


def test_double_talk_keeps_near_speech():
    """Человек говорит поверх музыки: речь не должна пропасть, фильтр — разойтись."""
    h = room_ir(120)
    near = np.zeros(int(16 * R16), np.float32)
    s = speech(3, amp=0.1)
    near[int(10 * R16):int(13 * R16)] = s
    sim = Sim(16, [(1.0, music(14), 30)], h, near=near).run()
    a, b = int(10 * R16), int(13 * R16)
    o = sim.out[a + E.N:b + E.N]
    resid = o - s                                  # что осталось кроме речи
    keep = 10 * np.log10(np.mean(o * s) / np.mean(s * s))      # речь в выходе (проекция)
    assert keep > -1.5, keep                        # речь почти не тронута (−0,7 дБ)
    # всё, кроме речи (остаток эха + искажение речи подавителем), — на 10+ дБ ниже эха
    assert 10 * np.log10(np.mean(sim.echo[a:b] ** 2) / np.mean(resid ** 2)) > 10
    assert sim.ec.filter.diverged <= 2
    assert sim.erle(14, 15.5) > 20                 # после речи подавление не потеряно


def test_hdmi_long_delay_drift_and_new_stream_jump():
    """ТВ/саундбар: 300 мс задержки и хвост 250 мс, дрейф 40 ppm; новый поток — другая
    задержка буфера: найти за ~1 с, фильтр не переучивать."""
    h = room_ir(250, coupling_db=-12, direct=20)
    st = [(0.5, music(9, seed=1), 330), (10.0, music(8, seed=2), 395)]
    sim = Sim(18, st, h, drift_ppm=40, cfg={"tail_ms": 300})
    sim.run(until=int(9.5 * R16))
    first = lag_ms(sim.ec)
    assert first is not None and 330 < first < 350, first
    assert sim.erle(6, 9.4) > 18
    sim.run()
    second = lag_ms(sim.ec)
    assert abs(second - first - 65) < 2, (first, second)
    assert sim.erle(11.5, 17.5) > 18                # сразу после скачка — без переобучения


def test_calibration_measures_path_and_inits_filter():
    h = room_ir(160, coupling_db=-8)

    class FakeOut:
        """AudioOut: куски свипа — в отвод с моделью буфера, звук — в «комнату»."""
        def __init__(self, sim):
            self.sim, self.buf = sim, []

        def is_busy(self):
            return False

        def start(self, sid, rate, **kw):
            self.sid, self.rate = sid, rate

        def write(self, b):
            self.buf.append(b)

        def end(self):
            pass

    with tempfile.TemporaryDirectory() as d:
        n = 14
        sim = Sim(n, [], h, state_dir=d)
        out = FakeOut(sim)
        clock = {"k": 0}
        t_start = 1.0

        def play_now():
            # свип «записан» в t_start: раскладываем по отводу и в комнату
            pcm = np.frombuffer(b"".join(out.buf), "<i2").astype(np.float32) / 32768
            for j in range(0, len(pcm), 960):
                tw = t_start + max(0.0, j / R48 - 0.2)
                sim.parts.append((tw, "cal", (pcm[j:j + 960] * 32767).astype("<i2").tobytes()))
            y = down(pcm)
            s0 = int((t_start + 0.04) * R16)
            sim.played[s0:s0 + len(y)] += y[:len(sim.played) - s0]
            sim.echo = np.convolve(sim.played, h)[:sim.n].astype(np.float32)
            sim.mic = sim.echo + sim.noise

        def wait(dt):
            if out.buf and not sim.parts:
                play_now()
            sim.run(until=min(sim.n, (sim._k if hasattr(sim, "_k") else 0) * 640 + int(dt * R16) + 640))

        sim.run(until=int(t_start * R16))
        mixer = type("M", (), {"levels": [-60.0, -60.0, -60.0, -60.0]})()
        res = sim.ec.calibrate(out, mixer, wait=wait)
        assert res["ok"], res
        assert abs(res["delay_ms"] - (40 + 1.0)) < 1.5, res               # буфер 40 мс + прямой путь
        assert abs(res["coupling_db"] - (-8)) < 2.5, res
        assert res["ceiling_db"] > 25 and abs(res["loud_gain_db"] - 8) < 1, res
        assert 60 < res["tail_ms"] < 110, res              # RT60 160 мс -> −30 дБ за ~80 мс
        assert sim.ec.filter.adapted and Path(d, "aec", "plughw_0_0.npz").exists()
        assert res["advice"]
        # профиль подхватывается новым запуском: музыка гасится с первых секунд
        sim2 = Sim(6, [(1.0, music(5, seed=4), 40)], h, state_dir=d)
        assert sim2.ec.filter.adapted and sim2.ec.tracker.lag is not None
        sim2.run()
        assert sim2.erle(1.6, 3.0) > 15


def test_calibration_detects_distortion():
    h = room_ir(120)
    clip = lambda p: np.tanh(p * 12) / 12            # перегрузка: громкое сильно искажается
    sim = Sim(1, [], h)
    d = sim.ec.describe()
    assert d["state"] in ("idle", "off")
    r = {"snr_db": 40, "ceiling_db": 28, "ceiling_loud_db": 12, "loud_gain_db": 3,
         "mics_db": [20, 21, 30, 20], "tail_ms": 120}
    adv = " ".join(E.advise(r))
    assert "перегрузка" in adv and "Микрофон 3" in adv and "8 дБ" in adv
    # и на самой модели: предел линейной модели падает на громком
    rng = np.random.default_rng(1)
    x = rng.standard_normal(R16).astype(np.float32) * 0.2
    lin = E.linear_ceiling(np.convolve(x, h)[:R16], x, h)
    dist = E.linear_ceiling(np.convolve(clip(x * 3), h)[:R16], x * 3, h)
    assert lin > 40 and dist < lin - 10


def test_disabled_and_reset():
    h = room_ir(120)
    sim = Sim(6, [(0.5, music(5), 30)], h, cfg={"enabled": False}).run()
    assert sim.erle(3, 5) < 1                       # выключено — эхо как есть
    sim.ec.configure({"enabled": True, "res": 0.5})
    assert sim.ec.enabled and sim.ec.cfg["res"] == 0.5
    sim.ec.reset()
    assert not sim.ec.filter.adapted and sim.ec.tracker.lag is None


def test_delay_measured_in_background_thread():
    """На колонке замер задержки идёт в своём потоке и применяется под замком."""
    h = room_ir(120)
    sim = Sim(4, [(0.5, music(3.5), 30)], h)
    sim.ec.sync = False
    found = []

    def slow(k):
        time.sleep(0.002)                           # даём потоку замера успеть
        if sim.ec.tracker.lag is not None and not found:
            found.append(k)
    sim.run(on_frame=slow)
    assert found and sim.ec.tracker.lag is not None
    assert abs(lag_ms(sim.ec) - 31) < 2


def test_cpu_budget():
    """Кадр 40 мс должен обрабатываться много быстрее реального времени (на Pi 4 ~в 6 раз
    медленнее, чем здесь)."""
    h = room_ir(120)
    sim = Sim(6, [(0.2, music(6), 30)], h, cfg={"tail_ms": 400})
    t = time.perf_counter()
    sim.run()
    per_frame = (time.perf_counter() - t) / (6 * R16 / 640)
    assert per_frame < 0.004, per_frame             # < 10% кадра здесь -> < 60% на Pi


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            t = time.time()
            fn()
            print(f"ok {name} ({time.time() - t:.1f} с)")


def test_app_wiring_settings_and_calibration_report():
    """Колонка целиком (имитация): отвод вывода наполняет опорный, настройки с сервера
    сохраняются, подстройка без эха в микрофоне честно говорит, что не слышит."""
    import os
    with tempfile.TemporaryDirectory() as d:
        os.environ["JARVIS_STATE_DIR"] = d
        from jarvis_speaker import config
        from jarvis_speaker import app as app_mod
        cfg, _ = config.load_config(None)
        cfg["wake"]["engine"] = "stub"
        a = app_mod.App(cfg, simulate=True, no_leds=True)
        sent = []
        a.link.send_json = lambda t, **kw: sent.append((t, kw))
        a.link.send_binary = lambda b: None
        a.resolver.update(booted=True, net_up=True, link="up")
        assert a.link.caps["aec"] == 1 and a.link.hello_extra()["aec"]["available"]
        assert a.mic.echo is a.echo and a.out.tap is a.echo.tap
        a.mic.start()
        time.sleep(0.3)
        # ответ сервера играет -> опорный появился на оси микрофона
        a.out.start("s1", 48000)
        a.out.write((music(0.6) * 32767).astype("<i2").tobytes())
        a.out.end()
        for _ in range(60):
            if a.echo.active():
                break
            time.sleep(0.05)
        assert a.echo.active()
        a._apply_aec({"res": 0.5, "tail_ms": 300}, "server")
        assert json.loads(Path(d, "aec", "settings.json").read_text())["res"] == 0.5
        ev = [m["data"] for t, m in sent if t == "event" and m["name"] == "aec"]
        assert ev and ev[-1]["tail_ms"] == 300
        # подстройка: в имитации микрофон молчит — эха нет, ошибка понятная
        time.sleep(1.0)
        info = a._apply_aec({"calibrate": True}, "server")
        assert info["calib"]["ok"] is False and "не слышно" in info["calib"]["error"], info["calib"]
        assert [m["id"] for t, m in sent if t == "playback_done"] == ["s1"]   # свип серверу не докладывается
        a.mic.stop()
