"""Колонка 0.6.0: продолжение разговора и данные для выбора колонки."""
import os
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "speaker"))
os.environ.setdefault("JARVIS_STATE_DIR", tempfile.mkdtemp())

from jarvis_speaker import config  # noqa: E402
from jarvis_speaker.app import App  # noqa: E402


class FakeLink:
    def __init__(self):
        self.json, self.binary = [], 0

    def send_json(self, t, **f):
        self.json.append({"t": t, **f})

    def send_binary(self, b):
        self.binary += 1

    def stop(self):
        pass


def make(**dialog):
    cfg, _ = config.load_config()
    cfg["wake"]["engine"] = "stub"
    cfg["speaker"]["name"] = "test"
    cfg["dialog"].update(dialog)
    app = App(cfg, simulate=True, no_leds=True)
    app.link = FakeLink()
    app.resolver.update(booted=True, net_up=True, link="up")
    assert app.resolver.state == "ready"
    return app


def starts(app):
    return [m for m in app.link.json if m["t"] == "turn_start"]


def answer(app, follow_up):
    """Реплика по кодовому слову → ответ сервера → колонка доиграла."""
    with app._lock:
        app._start_turn("hey_jarvis")
    tid = app.turn["id"]
    app._on_json({"t": "turn_stop", "turn": tid, "reason": "eos"})
    app._on_json({"t": "tts_start", "id": "s1", "turn": tid, "rate": 48000})
    end = {"t": "tts_end", "id": "s1"}
    if follow_up:
        end.update(follow_up=True, follow_up_s=6)
    app._on_json(end)
    app.out.stop()                       # имитация звука не нужна
    app._on_audio_finished("s1")
    return tid


def test_turn_start_carries_wake_quality():
    app = make()
    app.wake.score = 0.93
    for _ in range(5):
        app.mic._pre.append(b"\x00\x10" * 640)       # «громкий» кадр в pre-roll
    with app._lock:
        app._start_turn("hey_jarvis")
    m = starts(app)[0]
    assert m["wake_word"] == "hey_jarvis" and m["wake_score"] == 0.93, m
    assert m["level_db"] > -60 and "preroll_ms" in m, m


def test_follow_up_starts_turn_without_wake_word():
    app = make(follow_up_delay_s=0.1)
    answer(app, follow_up=True)
    assert app.turn is None and app.resolver.state == "ready"
    time.sleep(1.2)                                   # пауза, тихий интервал и тоны обвязки
    s = starts(app)
    assert len(s) == 2 and s[1]["wake_word"] == "follow_up", s
    assert "wake_score" not in s[1]                   # продолжение не участвует в выборе колонки
    assert s[1]["preroll_ms"] <= 200
    assert app.resolver.state == "listen" and app.turn is not None
    # сервер: никто не заговорил — тихо обратно в ready
    app._on_json({"t": "turn_stop", "turn": app.turn["id"], "reason": "timeout"})
    assert app.turn is None and app.resolver.state == "ready"
    time.sleep(0.5)
    assert len(starts(app)) == 2                      # бесконечного цикла нет


def test_no_follow_up_without_flag_or_when_disabled():
    app = make(follow_up_delay_s=0.1)
    answer(app, follow_up=False)
    time.sleep(0.5)
    assert len(starts(app)) == 1
    app = make(follow_up=False, follow_up_delay_s=0.1)
    answer(app, follow_up=True)
    time.sleep(0.5)
    assert len(starts(app)) == 1


def test_follow_up_cancelled_by_link_loss():
    app = make(follow_up_delay_s=0.2)
    answer(app, follow_up=True)
    app._on_link_state("down")
    time.sleep(0.5)
    assert len(starts(app)) == 1


def test_wake_word_stops_alarm_loud_noise_does_not():
    """Звонок таймера обрывает кодовое слово. Громкий шум — нет."""
    app = make()
    app._on_json({"t": "tts_start", "id": "alarm1", "rate": 48000})
    assert app.turn is None and app.resolver.state == "speak"
    app.mic.meter.level_db = -5.0
    app.mic.meter.floor_db = -55.0
    app._on_frame(b"\x00\x10" * 640)
    assert not starts(app)
    app.wake.trigger()
    app._on_frame(b"\x00\x10" * 640)
    starts_ = starts(app)
    assert starts_ and starts_[-1]["wake_word"] != "barge", starts_
    done = [m for m in app.link.json if m["t"] == "playback_done" and m.get("aborted")]
    assert done and done[-1]["id"] == "alarm1", app.link.json


def test_wake_level_subtracts_mic_gain():
    """Кадр уже после усилителей. В журнал уходит уровень без них, как утром: −80…−50."""
    app = make()

    class _Stage:
        def describe(self):
            return {"db": 31.0}

    class _Mixer:
        stages = {"pga": _Stage()}

    app.mic_ctl.mixer = _Mixer()
    app.mic.gain = 10 ** (12.0 / 20)          # цифра колонки +12 дБ
    app.mic.comp_db = 0.8
    for _ in range(5):
        app.mic._pre.append(b"\x00\x10" * 640)
    with app._lock:
        app._start_turn("hey_jarvis")
    m = starts(app)[0]
    # кадр 0x1000: RMS −18,1 дБ; снято 31 + 12 + 0,8
    assert abs(m["mic_gain_db"] - 43.8) < 0.15, m
    assert abs(m["level_db"] - (-18.1 - 43.8)) < 0.4, m


def test_other_speaker_answers():
    app = make()
    with app._lock:
        app._start_turn("hey_jarvis")
    app._on_json({"t": "turn_end", "turn": app.turn["id"], "reason": "other_speaker"})
    assert app.turn is None and app.resolver.state == "ready"


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f()
            print("ok", n)
