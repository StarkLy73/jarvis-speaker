"""Три кадра модели подряд принимают слово. Два подряд и разрыв — нет."""
import importlib.util
import os
import sys

import numpy as np

ROOT = os.path.join(os.path.dirname(__file__), "..")
spec = importlib.util.spec_from_file_location(
    "hearing_wake", os.path.join(ROOT, "hearing", "wake.py"))
wake = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wake)

STEP = wake.STEP
WARMUP_STEPS = wake.WARMUP_STEPS
WakeWord = wake.WakeWord


class _Engine:
    def __init__(self, scores):
        self.scores = list(scores)
        self.models = {"jarvis": (None, "in", 16)}

    def process(self, chunk):
        return {"jarvis": self.scores.pop(0)}

    def reset(self):
        pass


def detector(scores, patience=1):
    ear = WakeWord(model_dir=os.devnull, names=["missing"], threshold=0.5, patience=patience)
    ear.ready = True
    ear.engine = _Engine(scores)
    ear.words = ["jarvis"]
    ear.word = "jarvis"
    ear.thresholds = {"jarvis": 0.5}
    ear._open = {"jarvis": []}
    return ear


def push(ear, n):
    return ear.feed(np.zeros(STEP * n, np.int16))


def test_patience_is_never_below_three():
    ear = WakeWord(model_dir=os.devnull, names=["missing"], patience=1)
    assert ear.patience == 3


def test_two_frames_do_not_fire_and_a_gap_resets():
    scores = [0.0] * WARMUP_STEPS + [0.9, 0.91, 0.2, 0.8, 0.82, 0.95]
    ear = detector(scores)
    assert push(ear, WARMUP_STEPS + 2) is False
    assert ear.streak == 2
    assert push(ear, 1) is False
    assert ear._open["jarvis"] == []
    assert ear.streak == 0
    assert push(ear, 3) is True
    assert ear.hit_scores == (0.8, 0.82, 0.95)
    assert ear.live == 0.95
    assert 0 < ear.hit_t0 <= ear.hit_at


def test_after_the_hit_the_score_follows_the_model():
    scores = [0.1] * WARMUP_STEPS + [0.6, 0.7, 0.8, 0.2, 0.05]
    ear = detector(scores)
    assert push(ear, WARMUP_STEPS + 3) is True
    assert ear.live == 0.8
    assert push(ear, 1) is False
    assert ear.live == 0.2
    assert push(ear, 1) is False
    assert ear.live == 0.05


def test_three_frames_fire_once():
    scores = [0.1] * WARMUP_STEPS + [0.6, 0.7, 0.8, 0.9]
    ear = detector(scores, patience=2)
    assert ear.patience == 3
    assert push(ear, WARMUP_STEPS + 3) is True
    assert ear.hit_scores == (0.6, 0.7, 0.8)
    assert ear.live == 0.8
    assert ear.streak == 0
    assert push(ear, 1) is False


if __name__ == "__main__":
    test_patience_is_never_below_three()
    test_two_frames_do_not_fire_and_a_gap_resets()
    test_after_the_hit_the_score_follows_the_model()
    test_three_frames_fire_once()
    print("ok")
