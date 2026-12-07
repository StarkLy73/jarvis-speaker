"""Принятое слово: когда музыка замолкает, луч остаётся и слух переходит на 48 кГц."""
import os
import sys
import time
import types

import numpy as np

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
if "fcntl" not in sys.modules:
    _fcntl = types.ModuleType("fcntl")
    _fcntl.fcntl = lambda *args, **kwargs: None
    sys.modules["fcntl"] = _fcntl

from hearing.doa import delay_and_sum  # noqa: E402
from hearing.dsp import fractional_shift  # noqa: E402
from hearing.geom import arrival_delays, positions  # noqa: E402
from hearing.pipeline import Hearing  # noqa: E402


class _Det:
    word = ""
    score = 0.0

    def reset(self):
        pass

    def feed(self, *args, **kwargs):
        return False

    def threshold(self, *args, **kwargs):
        return 0.5


def _ear():
    return Hearing(detector=_Det(), leds=False)


def test_track_leaves_echo_and_keeps_the_person():
    ear = _ear()
    try:
        ear.mode = "track"
        ear._echo = True
        ear.proc_rate = 16000
        ear.azimuth = 1.2
        ear.word = "jarvis"
        ear._last_voice = time.monotonic()
        ear.delays = np.array([0.0, 2.0, 4.0, 6.0])
        step = ear.push(np.zeros((960, 4), np.float32))
        assert step.mode == "track" and step.azimuth == 1.2
        assert ear.proc_rate == 48000 and not ear._echo
        assert ear.word == "jarvis"
        assert np.allclose(ear.delays, [0.0, 6.0, 12.0, 18.0])
    finally:
        ear.close()


def test_reply_after_the_word_starts_echo_again():
    ear = _ear()
    try:
        ear.mode = "track"
        ear._echo = True
        ear.proc_rate = 16000
        ear.azimuth = 1.2
        ear.word = "jarvis"
        ear._last_voice = time.monotonic()
        ear.delays = np.array([0.0, 2.0, 4.0, 6.0])
        ear.align.lag = 2880
        ear.align.delay = 2880 - ear.align.pre
        ear.align.ready = True
        ear.bank.filters[0].ref_seen = 3.5
        ear.push(np.zeros((960, 4), np.float32))
        assert not ear._echo and ear.proc_rate == 48000
        ref = np.full(960, 0.1, np.float32)
        step = ear.push(np.zeros((960, 4), np.float32), ref)
        assert step.mode == "track" and step.azimuth == 1.2
        assert ear._echo and ear.proc_rate == 16000
        assert ear.word == "jarvis"
        assert np.allclose(ear.delays, [0.0, 2.0, 4.0, 6.0])
        assert ear.align.ready and ear.align.lag == 2880
        assert ear.bank.filters[0].ref_seen >= 3.5
    finally:
        ear.close()


def test_confirm_does_not_drop_the_echo_path():
    ear = _ear()
    try:
        ear.mode = "confirm"
        ear._echo = True
        ear.proc_rate = 16000
        ear._post_need = 10**9
        ear.azimuth = 0.4
        ear.word = "jarvis"
        step = ear.push(np.zeros((960, 4), np.float32))
        assert step.mode == "confirm" and ear._echo and ear.proc_rate == 16000
    finally:
        ear.close()


def test_live_beam_does_not_click_every_frame():
    """Конец кадра больше не обнуляется, речь после «пик» не дробит каждые 20 мс."""
    n = 960
    src = np.sin(2 * np.pi * 440 * np.arange(48000) / 48000).astype(np.float32)
    delays = np.array([0.0, 6.5, -3.0, 4.0])
    x = np.stack([fractional_shift(src, d) for d in delays], axis=1)
    parts = []
    for i in range(0, len(src) - n, n):
        block = x[max(0, i - 64):i + n]
        if len(block) < n + 64:
            block = np.pad(block, ((n + 64 - len(block), 0), (0, 0)))
        parts.append(delay_and_sum(block, delays)[-n:])
    y = np.concatenate(parts)
    jump = np.abs(np.diff(y.astype(np.float64)))
    edge = jump[n - 1::n]
    inside = jump.copy()
    inside[n - 1::n] = 0
    assert edge.mean() < inside[inside > 0].mean() * 1.5
    assert float(np.max(np.abs(y))) > 0.9


def _edge_ratio(y, hop):
    y = np.asarray(y, np.float64).reshape(-1)
    d = np.abs(np.diff(y))
    idx = np.arange(hop - 1, len(d), hop)
    interior = np.ones(len(d), dtype=bool)
    interior[idx] = False
    inside = float(d[interior].mean())
    return float(d[idx].mean()) / max(inside, 1e-9)


def test_listen_after_the_word_has_no_frame_clicks():
    """Дорожка после кодового слова — один перевод 48→16 на кадр.

    Повторный проход тем же прореживателем рвал стык каждых 20 мс,
    хотя само слово, собранное одним куском, оставалось чистым.
    """
    n = 960
    rate = 48000
    t = np.arange(rate * 3) / rate
    phase = 2 * np.pi * np.cumsum(140 + 20 * np.sin(2 * np.pi * 3 * t)) / rate
    src = sum(np.sin(k * phase) / k for k in range(1, 8))
    src *= 0.2 * (0.15 + 0.85 * (0.5 + 0.5 * np.sin(2 * np.pi * 4 * t)) ** 2)
    src = src.astype(np.float32)
    delays = arrival_delays(positions(4), 0.7, rate)
    delays = delays - delays[0]
    x = np.stack([fractional_shift(src, d) for d in delays], axis=1)
    ear = _ear()
    try:
        ear.mode = "track"
        ear.proc_rate = rate
        ear._echo = False
        ear.azimuth = 0.7
        ear.word = "jarvis"
        ear.delays = np.asarray(delays, np.float64)
        ear._last_voice = time.monotonic()
        ear.decim.reset()
        lives = []
        for i in range(0, len(src) - n, n):
            step = ear.push(x[i:i + n])
            assert step.mode == "track"
            if step.live is not None and len(step.live):
                lives.append(np.asarray(step.live, np.int16))
        y = np.concatenate(lives)
        assert len(y) > 8000
        assert _edge_ratio(y[320:], 320) < 1.5
        assert float(np.max(np.abs(y))) > 1000
    finally:
        ear.close()


if __name__ == "__main__":
    test_track_leaves_echo_and_keeps_the_person()
    test_reply_after_the_word_starts_echo_again()
    test_confirm_does_not_drop_the_echo_path()
    test_live_beam_does_not_click_every_frame()
    test_listen_after_the_word_has_no_frame_clicks()
    print("ok")
