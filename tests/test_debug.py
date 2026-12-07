"""Отладка: уровни и фон, усиление, подстановка записи, поправка порога на шум,
записи (clips) и монитор.  Запуск:  python3 tests/test_debug.py"""
import array
import io
import json
import math
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "speaker"))
os.environ.setdefault("JARVIS_STATE_DIR", str(HERE / "_state"))

from jarvis_speaker import config  # noqa: E402
from jarvis_speaker.audio_in import AudioIn  # noqa: E402
from jarvis_speaker.clips import ClipStore  # noqa: E402
from jarvis_speaker.levels import NoiseMeter, apply_gain, frame_db, read_wav_16k_mono  # noqa: E402
from jarvis_speaker.monitor import Monitor  # noqa: E402

try:
    import numpy  # noqa: F401
    import onnxruntime  # noqa: F401
    HAVE_ORT = True
except ImportError:
    HAVE_ORT = False


def tone(amp, n=640, freq=440):
    return array.array("h", [int(amp * math.sin(2 * math.pi * freq * i / 16000)) for i in range(n)]).tobytes()


def test_frame_db():
    assert frame_db(bytes(1280)) == -96.0
    full = tone(32767)
    assert -3.5 < frame_db(full) < -2.5            # синус полной шкалы: -3 дБ
    assert abs(frame_db(tone(3277)) - (frame_db(full) - 20)) < 0.2


def test_gain_and_clipping():
    f = tone(1000)
    g = apply_gain(f, 2.0)
    assert abs(frame_db(g) - frame_db(f) - 6.02) < 0.1
    clipped = array.array("h", apply_gain(tone(30000), 4.0))
    assert max(clipped) == 32767 and min(clipped) == -32768


def test_noise_floor_ignores_speech_bursts_and_own_voice():
    m = NoiseMeter(window_s=10)
    quiet, loud = tone(30), tone(8000)
    for i in range(250):                            # 10 с: фон тихий, 30% кадров — «речь»
        m.add(loud if i % 10 < 3 else quiet)
    assert m.floor_db is not None and abs(m.floor_db - frame_db(quiet)) < 1
    playing = True
    m.paused = lambda: playing
    for _ in range(250):                            # колонка говорит сама: фон не растёт
        m.add(loud)
    assert abs(m.floor_db - frame_db(quiet)) < 1
    playing = False
    for _ in range(250):                            # постоянный шум: фон растёт
        m.add(loud)
    assert abs(m.floor_db - frame_db(loud)) < 1


def test_read_wav_resamples_and_mixes():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(48000)
        w.writeframes(array.array("h", [1000, 3000] * 48000).tobytes())   # 1 с стерео
    buf.seek(0)
    pcm = array.array("h", read_wav_16k_mono(buf))
    assert abs(len(pcm) - 16000) <= 1 and set(pcm) == {2000}


def test_injection_replaces_mic_then_returns():
    got = []
    mic = AudioIn("sim", 16000, 40, 600, lambda f: got.append(f), simulate=True, gain_db=6)
    mic.taps.append(lambda f, inj: got.append(("tap", inj)))
    secs = mic.inject(tone(1000, n=1600))           # 0,1 с -> 3 кадра (с добивкой) + 0,5 с тишины
    assert abs(secs - 0.12) < 1e-9
    for _ in range(20):
        mic._deliver(tone(500))
    frames = [f for f in got if isinstance(f, bytes)]
    taps = [t for t in got if isinstance(t, tuple)]
    assert [t[1] for t in taps].count(True) == 3 + 12 and not mic.injecting()
    assert frames[0][:200] == tone(1000, n=1600)[:200]          # запись без усиления
    assert abs(frame_db(frames[-1]) - frame_db(tone(500)) - 6) < 0.2   # микрофон с усилением


def test_adaptive_threshold():
    if not HAVE_ORT:
        return
    from jarvis_speaker.wake.oww import OpenWakeWordDetector
    wc = dict(config.DEFAULTS["wake"], manual_trigger=False, log_scores_above=0, min_threshold=0,
              adaptive={"enabled": True, "quiet_db": -60, "loud_db": -40,
                        "quiet_delta": -0.1, "loud_delta": 0.2})
    det = OpenWakeWordDetector(wc, None)
    floor = [None]
    det.noise_fn = lambda: floor[0]
    for f, want in ((None, 0.0), (-70, 0.4), (-60, 0.4), (-50, 0.55), (-40, 0.7), (-20, 0.7)):
        floor[0] = f
        det._update_delta()
        assert abs(det.threshold("hey_jarvis") - (want if f is not None else 0.5)) < 1e-6, (f, det.threshold("hey_jarvis"))
    det.adaptive = False
    det._update_delta()
    assert det.threshold("hey_jarvis") == 0.5


def test_clip_store_modes_trim_and_paths():
    with tempfile.TemporaryDirectory() as d:
        saved = []
        cs = ClipStore(Path(d), "detections", keep=3, on_saved=saved.append)
        for _ in range(100):
            cs.add_frame(tone(1000))
        cs.on_event("near", {"word": "hey_jarvis", "score": 0.4, "threshold": 0.5})
        assert cs.list() == []                       # «почти» сохраняется только в режиме all
        for i in range(5):
            cs.on_event("fire", {"word": "hey_jarvis", "score": 0.9, "threshold": 0.5})
        names = [c["name"] for c in cs.list()]
        assert len(names) == 3 and len(saved) == 5
        with wave.open(str(Path(d) / names[0])) as w:
            assert abs(w.getnframes() / 16000 - 3.0) < 0.05
        assert cs.path(names[0]) and cs.path("../x.wav") is None and cs.path("a/b.wav") is None
        cs.mode = "all"
        cs.on_event("near", {"word": "hey_jarvis", "score": 0.4, "threshold": 0.5})
        assert any("_near_" in c["name"] for c in cs.list())


def test_monitor_requires_key_and_serves_clips():
    with tempfile.TemporaryDirectory() as d:
        cs = ClipStore(Path(d))
        cs.add_frame(tone(1000))
        cs.save("snap", 1)

        class M:
            floor_db = -60.0
            def take_peak(self):
                return -30.0
        mon = Monitor(18770, {"state": lambda: "ready", "info": lambda: {}, "meter": M,
                              "wake": lambda: None, "inject": lambda pcm: len(pcm) / 32000,
                              "snapshot": lambda: "x", "clips": cs})
        mon.start(1)
        base = "http://127.0.0.1:18770"
        try:
            for path in ("/", "/clips", "/pcm"):
                try:
                    urllib.request.urlopen(base + path + "?k=wrong", timeout=3)
                    raise AssertionError("без ключа пускать нельзя: " + path)
                except urllib.error.HTTPError as e:
                    assert e.code == 403
            k = "?k=" + mon.key
            assert b"<canvas" in urllib.request.urlopen(base + "/" + k, timeout=3).read()
            lst = json.loads(urllib.request.urlopen(base + "/clips" + k, timeout=3).read())
            assert len(lst) == 1
            assert urllib.request.urlopen(base + "/clip/" + lst[0]["name"] + k, timeout=3).read()[:4] == b"RIFF"
            try:
                urllib.request.urlopen(base + "/clip/..%2Fsecret.wav" + k, timeout=3)
                raise AssertionError("выход из папки записей")
            except urllib.error.HTTPError as e:
                assert e.code == 404
            buf = io.BytesIO()
            with wave.open(buf, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(16000)
                w.writeframes(bytes(32000))
            r = urllib.request.urlopen(urllib.request.Request(
                base + "/inject" + k, data=buf.getvalue(), method="POST"), timeout=3)
            assert json.loads(r.read())["seconds"] == 1.0
            try:
                urllib.request.urlopen(urllib.request.Request(
                    base + "/inject" + k, data=b"not a wav" * 10, method="POST"), timeout=3)
                raise AssertionError("мусор вместо WAV")
            except urllib.error.HTTPError as e:
                assert e.code == 400
            mon._until = time.time() - 1                 # время вышло
            mon.tick()
            assert not mon.running
        finally:
            mon.stop()


if __name__ == "__main__":
    if not HAVE_ORT:
        print("numpy/onnxruntime нет: тест порога пропущен")
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f()
            print("ok", n)
