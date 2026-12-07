"""След для страницы: уже посчитанные числа и время до решения."""
import math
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

from hearing.pipeline import Hearing, crossed_scout  # noqa: E402
from hearing.trace import Trace, erle_db  # noqa: E402


class _Flt:
    def __init__(self, mic, res):
        self.Sdd = mic
        self.Sff = res


class _Bank:
    def __init__(self, filters):
        self.filters = filters


class _Det:
    word = "jarvis"
    score = 0.0
    live = 0.0

    def reset(self):
        pass

    def feed(self, *args, **kwargs):
        return False

    def threshold(self, *args, **kwargs):
        return 0.5


def test_erle_is_the_ratio_the_filter_already_has():
    bank = _Bank([_Flt(10.0, 1.0), _Flt(10.0, 1.0)])
    assert abs(erle_db(bank) - 10.0) < 0.01
    assert erle_db(_Bank([_Flt(0.0, 1.0)])) is None


def test_trace_keeps_only_the_recent_window():
    tr = Trace(keep_ms=1000)
    now = tr._ms()
    tr.scores.append((now - 5000, 0.2, 10.0))
    tr.note_score(0.4, 20)
    snap = tr.snapshot({"mode": "listen"})
    assert snap["scores"]
    assert all(p[0] >= snap["now"] - 1000 for p in snap["scores"])
    assert snap["scores"][-1][1] == 0.4
    assert snap["mode"] == "listen"


def test_silence_keeps_the_episode_on_the_page():
    tr = Trace(keep_ms=1000)
    tr.t0 = time.monotonic() - 5
    tr.note_score(0.42, 180)
    tr.note_erle(6.5)
    tr.event(kind="refined", score=0.9)
    tr.t0 -= 30
    snap = tr.snapshot({"echo": False})
    assert snap["paused"] is True
    assert snap["scores"][-1][1] == 0.42
    assert snap["erle"][-1][1] == 6.5
    assert snap["view"] < snap["now"] - 20000
    assert snap["events"][-1]["kind"] == "refined"


def _ear():
    ear = Hearing(detector=_Det(), leds=False, scout=0.1)
    ear.word = "jarvis"
    ear._scout_score = 0.22
    ear.azimuth = math.radians(200)
    now = time.monotonic()
    ear._hit_t0 = now - 0.50
    ear._hit_at = now - 0.34
    return ear


def test_tracking_asks_the_detector_again():
    ear = _ear()
    seen = []

    def feed(pcm, floor=None):
        seen.append(len(pcm))
        ear.detector.live = 0.07
        return True

    ear.detector.feed = feed
    try:
        ear.mode = "track"
        ear._last_voice = time.monotonic()
        ear.detector.live = 0.93
        ear.push(np.zeros((960, 4), np.float32))
        assert ear.mode == "track"
        assert seen
        time.sleep(0.12)
        ear.push(np.zeros((960, 4), np.float32))
        assert ear.glance()["scores"][-1][1] == 0.07
    finally:
        ear.close()


def test_full_word_during_track_starts_again():
    ear = _ear()
    ear.detector.score = 0.91

    def feed(*args, **kwargs):
        return True

    ear.detector.feed = feed
    ear.mode = "track"
    ear._last_voice = time.monotonic()
    try:
        step = ear.push(np.zeros((960, 4), np.float32))
        assert step.mode == "confirm"
        assert ear.mode == "confirm"
    finally:
        ear.close()


def test_listen_edge_reaches_the_page():
    ear = _ear()
    try:
        ear._note_listen(np.array([100, 120, 110, 130, 100, 120, 110, 130], np.int16))
        ear._note_listen(np.array([4000, 120, 110, 130, 100, 120, 110, 130], np.int16))
        snap = ear.glance()
        assert snap["listen_edge"] > 2
        assert snap["listen"][-1][2] == snap["listen_edge"]
        assert snap["rate"] == 48000
        assert "norm_db" in snap and len(snap["delays"]) == 4
    finally:
        ear.close()


def test_after_the_word_the_trace_keeps_moving():
    ear = _ear()
    try:
        ear.mode = "track"
        ear._last_voice = time.monotonic()
        ear.azimuth = math.radians(40)
        ear.detector.live = 0.31
        ear.push(np.zeros((960, 4), np.float32))
        first = ear.glance()["scores"][-1][0]
        time.sleep(0.12)
        ear.azimuth = math.radians(55)
        ear.detector.live = 0.12
        ear.push(np.zeros((960, 4), np.float32))
        snap = ear.glance()
        assert snap["paused"] is False
        assert snap["mode"] == "track"
        assert snap["scores"][-1][0] > first
        assert snap["scores"][-1][1] == 0.12
        assert abs(snap["scores"][-1][2] - 55.0) < 1.0
    finally:
        ear.close()


def test_refine_records_wait_and_both_azimuths():
    import hearing.pipeline as pipeline

    ear = _ear()
    old = pipeline.refine_second
    pipeline.refine_second = lambda *args: (0.71, 40, np.ones(320, np.int16))
    try:
        step = ear._finish_refine()
    finally:
        pipeline.refine_second = old
        ear.close()
    assert step.mode == "track"
    ev = ear.glance()["events"][-1]
    assert ev["kind"] == "refined"
    assert ev["was"] == 0.22
    assert ev["score"] == 0.71
    assert ev["coarse"] == 200.0
    assert ev["azimuth"] == 40.0
    assert ev["wait_ms"] >= 480
    assert 120 <= ev["streak_ms"] <= 200
    assert ev["tail_ms"] >= 200
    assert ev["compute_ms"] >= 0
    assert ev["wait_ms"] + 3 >= ev["streak_ms"] + ev["tail_ms"]


def test_failed_refine_does_not_look_like_a_direction():
    import hearing.pipeline as pipeline

    ear = _ear()
    old = pipeline.refine_second
    pipeline.refine_second = lambda *args: (0.1, 10, np.ones(32, np.int16))
    try:
        step = ear._finish_refine()
    finally:
        pipeline.refine_second = old
        ear.close()
    assert step.rejected and step.mode == "listen"
    ev = ear.trace.snapshot({})["events"][-1]
    assert ev["kind"] == "miss"
    assert ev["was"] == 0.22
    assert ev["score"] == 0.1
    assert "azimuth" not in ev or ev["azimuth"] == 10.0


def test_one_frame_above_scout_is_enough_to_refine():
    assert crossed_scout(0.12, 0.04, 0.1)
    assert crossed_scout(0.9, 0.0, 0.1)
    assert not crossed_scout(0.12, 0.2, 0.1)
    assert not crossed_scout(0.09, 0.0, 0.1)


if __name__ == "__main__":
    test_erle_is_the_ratio_the_filter_already_has()
    test_trace_keeps_only_the_recent_window()
    test_tracking_asks_the_detector_again()
    test_after_the_word_the_trace_keeps_moving()
    test_refine_records_wait_and_both_azimuths()
    test_failed_refine_does_not_look_like_a_direction()
    test_one_frame_above_scout_is_enough_to_refine()
    print("ok")
