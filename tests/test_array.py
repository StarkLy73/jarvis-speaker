"""Четыре канала AC108: задержка, луч, общий PGA, дециматор, нормализация, подтверждение."""
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "speaker"))
sys.path.insert(0, str(HERE))

np = pytest.importorskip("numpy")

from jarvis_speaker.audio.array import (  # noqa: E402
    ArrayFront, MonoNorm, arrival_delays, azimuth_of, band_energy, delay_and_sum, dbfs,
    estimate_delays, gcc_phat_delay, positions_from,
)
from jarvis_speaker.audio.decimate import LinearPhaseDecimator, fractional_shift  # noqa: E402
from jarvis_speaker.wake.confirm import (  # noqa: E402
    SHIFTS_MS, CommandCapture, confirm_pcm, shift_samples,
)
from jarvis_speaker.wake.oww import STYLE_TAIL, model_window_samples  # noqa: E402


def test_fractional_delay_at_48k_is_recovered():
    rng = np.random.default_rng(1)
    n = 16384
    src = rng.normal(0, 0.1, n)
    want = np.array([0.0, 0.35, -1.2, 2.7])
    x = np.stack([fractional_shift(src, d) for d in want], axis=1)
    got = estimate_delays(x[4000:-4000], 48000, max_lag=16)
    assert got == pytest.approx(want, abs=0.12)
    # Одна фаза на всю полосу на тоне 3 кГц свернула бы 30 отсчётов в период (16).
    tone_delay = 30.4
    delayed = fractional_shift(src, tone_delay)
    assert gcc_phat_delay(delayed[4000:-4000], src[4000:-4000], 48000, 64) == pytest.approx(tone_delay, abs=0.15)


def test_raw_sum_nulls_where_the_beam_does_not():
    pos = positions_from({}, 4)
    rate = 48000
    tau = arrival_delays(pos, 0.0, rate)
    n = 4096
    t = np.arange(n) / rate
    f = 3000.0
    x = np.stack([np.sin(2 * np.pi * f * (t - tau[c] / rate)) for c in range(4)], axis=1).astype(np.float32)
    raw = band_energy(x.mean(axis=1), rate)
    beam = band_energy(delay_and_sum(x, tau - tau[0]), rate)
    assert beam > raw * 4


def test_decimator_keeps_speech_and_drops_what_would_fold():
    rate = 48000
    n = rate
    t = np.arange(n) / rate
    speech = np.sin(2 * np.pi * 1000 * t)
    high = np.sin(2 * np.pi * 12000 * t)
    dec = LinearPhaseDecimator()
    low = dec.feed(np.stack([speech, high], axis=1))
    # 12 кГц после каждого третьего отсчёта село бы на 4 кГц.
    assert np.sqrt(np.mean(low[500:-500, 0] ** 2)) > 0.4
    assert np.sqrt(np.mean(low[500:-500, 1] ** 2)) < 0.02


def test_same_decimator_keeps_mutual_delay():
    rng = np.random.default_rng(2)
    n = 48000
    a = rng.normal(0, 0.1, n)
    delay = 1.5
    b = fractional_shift(a, delay)
    x = np.stack([a, b, a, b], axis=1)
    dec = LinearPhaseDecimator()
    parts = [dec.feed(x[i:i + 1920]) for i in range(0, n, 1920)]
    y = np.concatenate(parts, axis=0)
    d48 = gcc_phat_delay(b[8000:-8000], a[8000:-8000], 48000, 8)
    d16 = gcc_phat_delay(y[2000:-2000, 1], y[2000:-2000, 0], 16000, 8)
    assert d48 == pytest.approx(delay, abs=0.12)
    assert d16 == pytest.approx(d48 / 3.0, abs=0.2)


def test_normalization_is_after_16k_and_does_not_shift():
    front = ArrayFront(4, {"aec_at": "16000"}, chunk_ms=40)
    # Принудительно считаем на 48 кГц: нормализация заявлена только после перехода.
    front.fell_back = False
    front.proc_rate = 48000
    rng = np.random.default_rng(3)
    raw = (rng.normal(0, 0.05, (1920, 4)) * 32767).astype("<i2").tobytes()
    out = front.process(raw)
    assert front.norm_input_rate == 16000
    assert len(out) == 640 * 2
    mono = np.frombuffer(out, dtype="<i2").astype(np.float32)
    shifted = fractional_shift(mono, 4.2)
    norm = MonoNorm()
    before = gcc_phat_delay(shifted[200:-200], mono[200:-200], 16000, 12)
    after = gcc_phat_delay(norm.once(shifted)[200:-200], norm.once(mono)[200:-200], 16000, 12)
    assert before == pytest.approx(4.2, abs=0.15)
    assert after == pytest.approx(before, abs=0.05)
    assert norm.rate == 16000
    # Скаляр не меняет взаимную задержку каналов, которые уже сведены: уровень другой, пик корреляции тот же.
    assert abs(dbfs(norm.once(mono / 32768.0)) - dbfs(mono / 32768.0)) > 3


def test_confirmation_shifts_are_milliseconds_and_do_not_block_the_phrase():
    assert SHIFTS_MS == (0, 40, 80)
    assert shift_samples(40) == 640
    assert shift_samples(80) == 1280
    assert model_window_samples(16) == (76 + 15 * 8) * 160
    assert model_window_samples(16) != STYLE_TAIL
    cap = CommandCapture(3200)
    cap.start(b"\x01\x00" * 640)
    seen = []

    def score(chunk):
        cap.push(b"\x02\x00" * 640)
        seen.append(len(chunk))
        return 0.91

    pcm = np.zeros(16000, np.int16)
    ok, scores = confirm_pcm(pcm, score, 0.5)
    assert ok and scores == [0.91, 0.91, 0.91]
    assert seen == [16000, 16000 - 640, 16000 - 1280]
    kept = cap.finish(True)
    assert len(kept) == 4
    lost = CommandCapture(100)
    lost.start(b"aa")
    lost.push(b"bb")
    assert lost.finish(False) == []


def test_turn_level_is_before_norm_and_rate_stays_16000():
    from test_wake import _app
    a, sent = _app()
    assert a.cfg["audio"]["mic_rate"] == 16000
    loud = (np.full(640, 8000, np.int16)).astype("<i2").tobytes()
    for _ in range(5):
        a.mic._pre.append(loud)
    a.mic.wake_level_db = -41.0
    a.wake.score = 0.8
    with a._lock:
        a._start_turn("hey_jarvis")
    starts = [kw for t, kw in sent if t == "turn_start"]
    assert len(starts) == 1
    assert starts[0]["rate"] == 16000
    assert starts[0]["level_db"] == pytest.approx(-41.0, abs=0.2)
    assert starts[0]["level_db"] < -30
    a._cancel_all_timers()


def test_phrase_keeps_arriving_until_confirmation_finishes():
    from test_wake import FRAME, _app
    a, sent = _app()

    class Arr:
        def __init__(self):
            self.held = False

        def hold_current(self):
            self.held = True

        def release(self):
            self.held = False

        def render_wake(self, look, post, gain=1.0):
            return np.zeros(max(look, 8000), np.int16), -37.5

    a.mic.array = Arr()
    a.wake.fire_on = {1}
    a.wake.score_pcm = lambda pcm: 0.92
    a.wake.score = 0.92
    a._on_frame(FRAME)
    assert a.turn is None and a.dialog._pending is not None and a.mic.array.held
    for _ in range(4):
        a._on_frame(FRAME)
        assert a.turn is None
    assert len(a.dialog._pending.frames) == 4
    a._on_frame(FRAME)
    starts = [kw for t, kw in sent if t == "turn_start"]
    assert len(starts) == 1 and starts[0]["rate"] == 16000
    assert starts[0]["level_db"] == pytest.approx(-37.5, abs=0.2)
    assert a.mic.array.held
    a._cancel_all_timers()


def test_azimuth_recovers_the_look_direction():
    import math
    pos = positions_from({}, 4)
    for deg in (0, 20, 45, 90, 135, 200, 270, 350):
        az = math.radians(deg)
        tau = arrival_delays(pos, az, 48000)
        got = azimuth_of(pos, tau - tau[0], 48000)
        err = (got - az + math.pi) % (2 * math.pi) - math.pi
        assert abs(err) < math.radians(2), (deg, math.degrees(got))


def test_listen_sector_points_up_right_and_between():
    import math
    from jarvis_speaker.ui.leds import listen_sector

    def lit(frame):
        return {i for i, px in enumerate(frame) if sum(px) > 0}

    up = listen_sector(12, math.pi / 2)
    assert lit(up) == {11, 0, 1} and sum(up[0]) > sum(up[1])
    right = listen_sector(12, 0.0)
    assert lit(right) == {2, 3, 4} and sum(right[3]) > sum(right[2])
    between = listen_sector(12, math.radians(75))
    assert lit(between) == {0, 1}
    assert listen_sector(12, None) == [(0, 0, 0)] * 12
