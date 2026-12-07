"""Звук, снятый во время уточнения, не должен уходить на сервер следом за фразой."""
import os
import queue
import sys
import types

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
if "fcntl" not in sys.modules:
    _fcntl = types.ModuleType("fcntl")
    _fcntl.fcntl = lambda *args, **kwargs: None
    sys.modules["fcntl"] = _fcntl

from hearing.run import CHUNK, RATE, discard_pending  # noqa: E402


def test_discard_pending_drops_audio_recorded_during_refine():
    frames = queue.Queue()
    for _ in range(150):
        frames.put(b"old")
    dropped = discard_pending(frames)
    assert dropped == 150
    assert frames.empty()
    assert dropped * CHUNK * 1000 // RATE == 3000


def test_discard_pending_leaves_a_frame_that_arrives_after():
    frames = queue.Queue()
    frames.put(b"during")
    assert discard_pending(frames) == 1
    frames.put(b"now")
    assert frames.get_nowait() == b"now"


if __name__ == "__main__":
    test_discard_pending_drops_audio_recorded_during_refine()
    test_discard_pending_leaves_a_frame_that_arrives_after()
    print("ok")
