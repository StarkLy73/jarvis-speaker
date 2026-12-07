"""Колонка: проверка «это голос», «слушаю» сразу после своего детектора,
строже после ложных, музыка замолкает, перебивание громким голосом."""
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "speaker"))
sys.path.insert(0, str(HERE))
os.environ.setdefault("JARVIS_STATE_DIR", str(HERE / "_state"))

import numpy as np  # noqa: E402

from jarvis_speaker import config  # noqa: E402
from jarvis_speaker.barge import BargeDetector  # noqa: E402
from jarvis_speaker.wake import gate  # noqa: E402
from jarvis_speaker.wake.penalty import RejectPenalty  # noqa: E402
from test_wake import FRAME, FakeDetector, _media  # noqa: E402

SR = 16000
RNG = np.random.default_rng(7)


def _clip(sig, total=2.0):
    out = (RNG.standard_normal(int(SR * total)) * 30).astype(np.float32)
    s = int(SR * 0.7)
    out[s:s + len(sig)] += sig
    return np.clip(out, -32768, 32767).astype(np.int16)


def voice(sec=0.6, f0=140.0, amp=6000):
    t = np.arange(int(SR * sec)) / SR
    ph = 2 * np.pi * np.cumsum(f0 + 15 * np.sin(2 * np.pi * 3 * t)) / SR
    return sum(np.sin(k * ph) / k for k in range(1, 12)) * amp * np.hanning(len(t))


def rustle(sec=0.6, amp=6000):
    return RNG.standard_normal(int(SR * sec)) * amp * np.hanning(int(SR * sec))


def knock():
    k = np.zeros(int(SR * 0.08))
    k[:300] = RNG.standard_normal(300) * 20000 * np.exp(-np.arange(300) / 50)
    return k


# ---------------- «это голос» ----------------

def test_gate_voice_passes_noise_and_knock_do_not():
    assert gate.analyze(_clip(voice()))["ok"]
    assert gate.analyze(_clip(voice(0.35)))["ok"]                    # короткое «Джарвис»
    r = gate.analyze(_clip(rustle()))
    assert not r["ok"] and "голоса" in r["why"], r
    r = gate.analyze(_clip(knock()))
    assert not r["ok"] and "коротк" in r["why"], r
    assert not gate.analyze(_clip(voice() * 0.003))["ok"]             # тише фона
    assert gate.analyze(_clip(rustle()), cfg={"enabled": False})["ok"]


class ClipDetector(FakeDetector):
    score = 0.8

    def __init__(self, tail):
        super().__init__()
        self.fire_tail = tail


def _app(listen=None):
    from jarvis_speaker import app as app_mod
    cfg, _ = config.load_config(None)
    cfg["wake"]["engine"] = "stub"
    a = app_mod.App(cfg, simulate=True, no_leds=True)
    sent, rings, tones = [], [], []
    a.link.send_json = lambda t, **kw: sent.append((t, kw))
    a.link.send_binary = lambda b: sent.append(("bin", len(b)))
    a.ring.set_state = lambda st, fade=None: rings.append(st)
    a.sounds.play = lambda name, *x, **k: tones.append(name)
    a.wake = FakeDetector()
    a.resolver.update(booted=True, net_up=True, link="up")
    a.sounds.quiet_until = 0
    if listen is not None:
        a._apply_config({"listen": listen})
    for _ in range(60):                      # 2,4 с «прошлого» звука в кольце микрофона
        a.mic._pre.append(FRAME)
    return a, sent, rings, tones


def _fire(a, det=None):
    a.wake = det or FakeDetector()
    a.wake.fire_on = {a.wake.n + 1}
    a._on_frame(FRAME)


def starts(sent):
    return [kw for t, kw in sent if t == "turn_start"]


def test_app_drops_fire_without_voice():
    a, sent, _, _ = _app()
    _fire(a, ClipDetector(_clip(rustle())))
    assert a.turn is None and not starts(sent)
    _fire(a, ClipDetector(_clip(voice())))
    assert a.turn is not None and len(starts(sent)) == 1
    a._cancel_all_timers()


# ---------------- подтверждение сервером ----------------

def test_wake_shows_listen_and_quiet_tone_at_once():
    a, sent, rings, tones = _app()
    _fire(a)
    st = starts(sent)
    assert len(st) == 1 and st[0]["preroll_ms"] == 2000, st     # слово целиком в начале записи
    assert a.resolver.state == "listen" and rings[-1] == "listen" and tones == ["heard"]
    assert [s for t, s in sent if t == "state" and s["state"] == "listen"]
    a._on_frame(FRAME)
    assert sent[-1] == ("bin", 1280)                               # звук идёт серверу
    a._on_json({"t": "wake_ok", "turn": a.turn["id"], "quiet": True})
    assert tones == ["heard"]                                      # повторного сигнала нет
    a._cancel_all_timers()


def test_server_flag_does_not_hide_listen():
    a, sent, rings, tones = _app({"wake_confirm": 1})
    _fire(a)
    assert a.resolver.state == "listen" and rings[-1] == "listen" and tones == ["heard"]
    tid = a.turn["id"]
    a._on_json({"t": "turn_stop", "turn": tid, "reason": "eos"})
    assert rings[-1] == "think" and a.turn.get("confirmed")
    a._on_json({"t": "wake_ok", "turn": tid, "quiet": False})
    assert tones == ["heard"]
    a._cancel_all_timers()


def test_rejected_wake_ends_turn_and_raises_threshold():
    a, sent, rings, tones = _app({"wake_confirm": 1})
    _fire(a)
    tid = a.turn["id"]
    p0 = a.penalty.value()
    assert rings[-1] == "listen" and tones == ["heard"]
    a._on_json({"t": "turn_end", "turn": tid, "reason": "no_wake"})
    assert a.turn is None and a.penalty.value() > p0
    assert rings[-1] == "ready"


def test_music_stops_when_word_fires():
    a, sent, rings, _ = _app({"wake_confirm": 1})
    _media(a)
    _fire(a)
    assert a.turn is not None and a._media_id == "m1" and a.out.is_busy()
    assert rings[-1] == "listen"
    ducked = a.out._cur
    assert ducked.env_to == 0.0
    assert ducked.env == 0.0 or abs(ducked.env_dur - 0.5) < 1e-6
    assert not [t for t, _ in sent if t == "playback_done"]
    a._cancel_all_timers()


def test_hearing_phrase_ducks_music_and_the_assistant():
    a, sent, rings, _ = _app()
    a.mic.remember = lambda frame: None
    _media(a)
    a.dialog.cue_heard("jarvis")
    a.dialog.open_from_hearing("jarvis", FRAME * 8, 0.8)
    assert a.resolver.state == "listen" and rings[-1] == "listen"
    assert a._media_id == "m1" and a.out.is_busy()
    assert a.out._cur.env_to == 0.0
    a._cancel_all_timers()

    b, sent_b, rings_b, _ = _app()
    b.mic.remember = lambda frame: None
    _fire(b)
    tid = b.turn["id"]
    b._on_json({"t": "turn_stop", "turn": tid, "reason": "eos"})
    b._on_json({"t": "tts_start", "id": "voice", "rate": 16000, "turn": tid})
    b.out.write(b"\x01\x00" * 1600)
    assert b.resolver.state == "speak" and b.out.is_busy()
    b.dialog.open_from_hearing("jarvis", FRAME * 4, 0.8)
    assert b.resolver.state == "listen"
    assert (not b.out.is_busy()) or b.out._cur.env_to == 0.0
    b._cancel_all_timers()


def test_hearing_cue_ducks_music_and_plays_the_next_server_track():
    a, sent, rings, tones = _app()
    _media(a)
    a.dialog.cue_heard("jarvis")
    assert a.resolver.state == "listen" and tones == ["heard"]
    assert a._media_id == "m1" and a.out.is_busy()
    assert a.out._cur.env_to == 0.0
    assert a.out._cur.env == 0.0 or abs(a.out._cur.env_dur - 0.5) < 1e-6
    assert not [t for t, _ in sent if t == "playback_done"]
    a._on_json({"t": "tts_start", "id": "m2", "rate": 48000, "media": True})
    nxt = a.out._cur
    assert a._media_id == "m2" and nxt.id == "m2"
    assert nxt.env == 0.0 and nxt.env_to == 1.0 and abs(nxt.env_dur - 1.0) < 1e-6
    a._cancel_all_timers()


def test_music_restart_during_listen_keeps_the_turn():
    a, _, rings, _ = _app()
    _media(a)
    _fire(a)
    tid = a.turn["id"]
    assert a.resolver.state == "listen"
    a._on_json({"t": "tts_end", "id": "m1", "abort": True})
    a._on_json({"t": "tts_start", "id": "m2", "rate": 48000, "media": True})
    assert a.turn is not None and a.turn["id"] == tid
    assert a.resolver.state == "listen" and a._media_id == "m2"
    a._on_json({"t": "tts_end", "id": "m2", "abort": True})
    assert a.turn is not None and a.turn["id"] == tid
    assert a.resolver.state == "listen" and rings[-1] == "listen"
    a._cancel_all_timers()


def test_server_strictness_reaches_detector():
    from test_wake import make_det
    a, *_ = _app()
    det = make_det([0.0], threshold=0.5)
    a._hook_detector(det)
    a.wake = det
    assert abs(det.threshold("hey_jarvis") - 0.5) < 1e-6 and det.need_steps() == 2
    a._apply_config({"listen": {"min_threshold": 0.7, "min_patience": 3}})
    assert abs(det.threshold("hey_jarvis") - 0.7) < 1e-6 and det.need_steps() == 3
    a.penalty.reject()
    assert det.threshold("hey_jarvis") > 0.75


def test_penalty_decays_and_caps():
    t = [0.0]
    p = RejectPenalty({"step": 0.07, "max": 0.21, "decay_s": 210}, clock=lambda: t[0])
    for _ in range(5):
        p.reject()
    assert abs(p.value() - 0.21) < 1e-9
    t[0] = 105
    assert abs(p.value() - 0.105) < 1e-6
    t[0] = 400
    assert p.value() == 0.0


# ---------------- перебивание ----------------

def test_barge_detector_loud_vs_room_talk():
    b = BargeDetector({}, 40)
    t = 0.0
    for _ in range(20):                      # начало ответа: эхо колонки -40 при выводе -20
        assert not b.feed(-40, -20, -60, t)
        t += 0.04
    for _ in range(40):                      # разговор в комнате
        assert not b.feed(-34, -20, -60, t)
        t += 0.04
    for _ in range(5):                       # хлопок короче hold_ms
        assert not b.feed(-10, -20, -60, t)
        t += 0.04
    for _ in range(4):
        assert not b.feed(-40, -20, -60, t)
        t += 0.04
    hits = []
    for i in range(10):                      # «Стоп!» громко в колонку
        hits.append(b.feed(-16, -20, -60, t))
        t += 0.04
    assert any(hits) and hits.index(True) >= 6, hits


def test_barge_needs_more_when_assistant_is_loud():
    b = BargeDetector({}, 40)
    t = 0.0
    for _ in range(20):                      # громкая колонка: эхо -22
        b.feed(-22, -10, -60, t)
        t += 0.04
    for _ in range(12):                      # -18 — громче обычного разговора, но не громче эха
        assert not b.feed(-18, -10, -60, t)
        t += 0.04
    assert any(b.feed(-8, -10, -60, t + i * 0.04) for i in range(12))


def _speaking(listen):
    a, sent, rings, tones = _app(listen)
    _fire(a)
    tid = a.turn["id"]
    if listen.get("wake_confirm"):
        a._on_json({"t": "wake_ok", "turn": tid})
    a._on_json({"t": "turn_stop", "turn": tid, "reason": "eos"})
    a._on_json({"t": "tts_start", "id": "r1", "turn": tid, "rate": 48000})
    a.out.write(bytes(48000 * 2 * 3))
    return a, sent, rings, tid


def _talk(a, db, n, out_db=-20.0):
    a.out.recent_db = lambda w=0.5: out_db
    for _ in range(n):
        a.mic.meter.level_db = db
        a._on_frame(FRAME)


def test_wake_word_interrupts_answer_loud_talk_does_not():
    a, sent, rings, tid = _speaking({"wake_confirm": 1, "barge": 1})
    assert rings[-1] == "speak" and a.out.is_busy()
    _talk(a, -10, 30)                        # громкая фраза без кодового слова
    assert len(starts(sent)) == 1 and a.out.is_busy()
    _fire(a)                                 # новое кодовое слово — без порога по громкости
    st = starts(sent)
    assert len(st) == 2 and st[1]["wake_word"] == "hey_jarvis", st
    assert not a.out.is_busy() and a.turn["id"] != tid
    assert ("playback_done", {"id": "r1", "aborted": True}) in sent
    a._cancel_all_timers()


def test_no_barge_with_old_server():
    a, sent, rings, tid = _speaking({})
    _talk(a, -40, 20)
    _talk(a, -10, 20)
    assert len(starts(sent)) == 1 and a.out.is_busy()
    a._cancel_all_timers()
    a.out.stop()


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f()
            print("ok", n)
