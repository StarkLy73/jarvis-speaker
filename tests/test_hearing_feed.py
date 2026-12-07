"""Связка слуха и колонки: кадры и нарезка, без микрофона. python tests/test_hearing_feed.py"""
import base64
import importlib.util
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "speaker"))

spec = importlib.util.spec_from_file_location(
    "hearing_feed", os.path.join(ROOT, "hearing", "feed.py"))
feed = importlib.util.module_from_spec(spec)
sys.modules["hearing_feed"] = feed
spec.loader.exec_module(feed)

from jarvis_speaker.audio.from_hearing import pcm_chunks  # noqa: E402


def test_pack_roundtrip():
    msg = {"t": "az", "az": 1.5, "mode": "track"}
    blob = feed.pack(msg)
    assert int.from_bytes(blob[:4], "big") == len(blob) - 4
    assert feed.unpack(blob[4:]) == msg


def test_chunks_keep_tail():
    frames, rest = pcm_chunks(b"a" * 10, 4)
    assert frames == [b"aaaa", b"aaaa"] and rest == b"aa"


class _Step:
    def __init__(self, mode, azimuth=0.4, word="jarvis"):
        self.mode = mode
        self.azimuth = azimuth
        self.word = word
        self.phrase = None
        self.live = None
        self.scores = ()


def test_fired_once_when_detector_starts():
    ear = feed.ColumnFeed()
    sent = []
    ear.send = sent.append
    ear.observe(_Step("confirm"))
    ear.observe(_Step("confirm"))
    assert [m["t"] for m in sent].count("fired") == 1
    assert sent[0]["t"] == "fired" and sent[0]["word"] == "jarvis"
    ear.note_listen()
    ear.observe(_Step("confirm"))
    assert [m["t"] for m in sent].count("fired") == 2


def test_second_word_while_tracking_wakes_again():
    ear = feed.ColumnFeed()
    sent = []
    ear.send = sent.append
    ear.observe(_Step("confirm"))
    ear.observe(_Step("track"))
    ear.observe(_Step("confirm"))
    assert [m["t"] for m in sent].count("fired") == 2


def test_weak_refine_does_not_open_listen():
    ear = feed.ColumnFeed()
    sent = []
    ear.send = sent.append
    step = _Step("refine")
    step.scores = (0.22,)
    ear.observe(step)
    ear.observe(_Step("refine"))
    assert [m["t"] for m in sent].count("fired") == 0
    weak = [m for m in sent if m["t"] == "weak"]
    assert len(weak) == 1 and weak[0]["score"] == 0.22
    ear.observe(_Step("confirm"))
    assert [m["t"] for m in sent].count("fired") == 1


def test_column_ends_the_listen():
    ear = feed.ColumnFeed()
    got = []
    ear.on_release = lambda: got.append("release")
    ear.take({"t": "release"})
    ear.take({"t": "az"})
    assert got == ["release"]


def test_phrase_carries_pcm():
    msg = {"t": "phrase", "word": "jarvis", "pcm": base64.b64encode(b"\x01\x02").decode()}
    blob = feed.pack(msg)
    back = feed.unpack(blob[4:])
    assert base64.b64decode(back["pcm"]) == b"\x01\x02"


if __name__ == "__main__":
    test_pack_roundtrip()
    test_chunks_keep_tail()
    test_fired_once_when_detector_starts()
    test_second_word_while_tracking_wakes_again()
    test_weak_refine_does_not_open_listen()
    test_column_ends_the_listen()
    test_phrase_carries_pcm()
    print("ok")
