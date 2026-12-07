"""Колонка 0.11.1: обратная связь кодового слова для панели сервера."""
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "speaker"))
sys.path.insert(0, str(HERE))
os.environ.setdefault("JARVIS_STATE_DIR", str(HERE / "_state"))

from test_listen import ClipDetector, _app, _clip, _fire, rustle  # noqa: E402
from test_wake import FRAME, feed_steps, make_det  # noqa: E402


def feeds(sent, name="wake_feed"):
    return [kw["data"] for t, kw in sent if t == "event" and kw.get("name") == name]


def test_short_streak_and_near_reported():
    got = []
    det = make_det([0.0] * 6 + [0.7, 0.2, 0.0, 0.45, 0.1, 0.0], min_patience=2, log_scores_above=0.3)
    det.add_listener(lambda k, d: got.append((k, d)))
    assert feed_steps(det, 12) == []
    kinds = [k for k, _ in got if k != "scores"]
    assert "short" in kinds and "near" in kinds, kinds
    short = next(d for k, d in got if k == "short")
    assert short["steps"] == 1 and short["need"] == 2 and short["score"] == 0.7


def test_app_reports_fire_gate_and_scores_when_watched():
    a, sent, _, _ = _app({"wake_confirm": 1})
    _fire(a, ClipDetector(_clip(rustle())))
    g = feeds(sent)
    assert g and g[-1]["kind"] == "gate" and "голоса" in g[-1]["why"], g
    _fire(a)
    f = feeds(sent)[-1]
    assert f["kind"] == "fire" and f["turn"] == a.turn["id"] and f["verify"] is False, f
    # оценки — только пока панель смотрит
    a._on_json({"t": "turn_end", "turn": a.turn["id"], "reason": "no_wake"})
    det = make_det([0.1] * 30)
    a._hook_detector(det)
    a.wake = det
    a.feed.flush(a._feed_info)
    assert not feeds(sent, "wake_scores")
    a._on_json({"t": "command", "name": "wake_watch", "s": 60})
    a._mic_quiet_until = 0                     # пауза после диалога прошла
    for _ in range(20):
        a._on_frame(FRAME)
    a.feed.flush(a._feed_info)
    sc = feeds(sent, "wake_scores")[-1]
    assert sc["s"] and len(sc["s"]) == len(sc["thr"]) and sc["info"]["listening"] is True
    assert sc["info"]["need"] == 2 and "penalty" in sc["info"], sc["info"]
    a._cancel_all_timers()


def test_info_says_why_not_listening():
    a, sent, _, _ = _app()
    a._on_json({"t": "tts_start", "id": "r1", "rate": 48000})
    a.out.write(bytes(48000))
    i = a._feed_info()
    assert i["listening"] is False and "говорит" in i["why"], i
    a.out.stop()
