"""Мгновенная остановка (колонка 0.10.4): tts_end abort обрывает радио/музыку сразу,
«стоп» телевизора идёт мимо очереди экрана."""
import os
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "speaker"))

from jarvis_speaker import config  # noqa: E402
from jarvis_speaker.audio_out import AudioOut  # noqa: E402

from test_tv import FakeKodi, FakeLink, make_tv, wait  # noqa: E402


def test_audio_out_abort_only_its_stream():
    done = []
    out = AudioOut("sim", simulate=True, on_finished=done.append)
    out.start("m1", 48000)
    out.write(bytes(48000 * 2 * 3))              # 3 с запаса
    time.sleep(0.3)
    assert out.is_busy()
    assert out.abort("другой") is False and out.is_busy()
    t = time.monotonic()
    assert out.abort("m1") is True
    assert not out.is_busy() and time.monotonic() - t < 0.05
    time.sleep(0.2)
    assert done == []                            # оборванный поток — не «доиграл»
    out.write(bytes(4800))                       # запоздавшие кадры старого потока — в никуда
    assert not out.is_busy()


def test_app_tts_end_abort():
    os.environ.setdefault("JARVIS_STATE_DIR", tempfile.mkdtemp())
    from jarvis_speaker.app import App
    cfg, _ = config.load_config()
    cfg["wake"]["engine"] = "stub"
    cfg["tv"]["enabled"] = False
    app = App(cfg, simulate=True, no_leds=True)
    app.link = FakeLink()
    app.resolver.update(booted=True, net_up=True, link="up")
    app._on_json({"t": "tts_start", "id": "m1", "rate": 48000, "media": True})
    app.out.write(bytes(48000 * 2 * 2))
    time.sleep(0.2)
    assert app._media_id == "m1" and app.out.is_busy()
    app._on_json({"t": "tts_end", "id": "m0", "abort": True})       # чужой поток — не трогаем
    assert app.out.is_busy()
    t = time.monotonic()
    app._on_json({"t": "tts_end", "id": "m1", "abort": True})
    assert not app.out.is_busy() and time.monotonic() - t < 0.05
    assert app._media_id is None
    assert {"t": "playback_done", "id": "m1", "aborted": True} in app.link.json
    assert app.resolver.state == "ready"


def test_tv_stop_bypasses_busy_screen_thread():
    k = FakeKodi()
    tv, sent, _ = make_tv(k)
    try:
        tv.start()
        assert wait(lambda: tv.kodi == "running" and tv.addon, 8)
        k.player = {"speed": 1}
        # поток экрана занят чем-то долгим (загрузка пейзажей, настройка Kodi)
        busy = threading.Event()
        orig = tv._do

        def slow(item):
            if item[0] == "info":
                busy.set()
                time.sleep(3)
            return orig(item)
        tv._do = slow
        tv._q.put(("info", {}))
        assert busy.wait(2)
        t = time.monotonic()
        tv.handle({"id": "s1", "op": "stop"})
        assert wait(lambda: any(t_ == "tv_reply" and f["id"] == "s1" for t_, f in sent), 2)
        dt = time.monotonic() - t
        rep = next(f for t_, f in sent if t_ == "tv_reply" and f["id"] == "s1")
        assert rep["ok"] and rep["result"] is True and dt < 0.5, (rep, dt)
        assert k.player is None and ("Player.Stop", {"playerid": 1}) in k.calls
        tv.handle({"id": "s2", "op": "stop"})                     # уже ничего не играет
        assert wait(lambda: any(t_ == "tv_reply" and f["id"] == "s2" for t_, f in sent), 2)
        rep = next(f for t_, f in sent if t_ == "tv_reply" and f["id"] == "s2")
        assert rep["ok"] and rep["result"] is False
    finally:
        tv.stop()
        k.close()
