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


if __name__ == "__main__":
    test_track_leaves_echo_and_keeps_the_person()
    test_reply_after_the_word_starts_echo_again()
    test_confirm_does_not_drop_the_echo_path()
    print("ok")
