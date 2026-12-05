"""Одна громкость колонки: хранение, кривая, команды, применение к ответу и тонам,
сообщение серверу, поправка громкости реплики.  Запуск:  python3 tests/test_volume.py"""
import array
import json
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "speaker"))

from jarvis_speaker.audio_out import AudioOut  # noqa: E402
from jarvis_speaker.levels import frame_db  # noqa: E402
from jarvis_speaker.sounds import SoundPlayer  # noqa: E402
from jarvis_speaker.volume import Volume, parse_request  # noqa: E402


def pcm(value, n):
    return array.array("h", [value] * n).tobytes()


def test_volume_saved_clamped_and_curve():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "volume.json"
        v = Volume(p, default=0.3)
        assert v.value == 0.3 and v.source == "default" and not p.exists()
        seen = []
        v.add_listener(lambda val, src: seen.append((val, src)))
        v.set(0.6, "server")
        v.set(0.6, "local")                     # без изменения: никого не будим
        v.set(7, "local")
        assert seen == [(0.6, "server"), (1.0, "local")]
        assert json.loads(p.read_text()) == {"volume": 1.0}
        v2 = Volume(p, default=0.1)
        assert v2.value == 1.0 and v2.source == "saved"
        v2.set(0.5)
        assert abs(v2.gain() - 0.25) < 1e-9                    # кривая v²
        assert abs(v2.gain(-6.0206) - 0.125) < 1e-4            # поправка реплики
        assert v2.gain(+20) == 1.0                             # громче 100% нельзя
        p.write_text("мусор")
        assert Volume(p, default=0.4).value == 0.4             # битый файл — значение по умолчанию


def test_parse_request():
    cur = 0.5
    cases = {"40": 0.4, "40%": 0.4, "0.4": 0.4, "0,4": 0.4, "100": 1.0, "1": 0.01,
             "+10": 0.6, "-10": 0.4, "-80": 0.0, "+80": 1.0, "250": 1.0}
    for s, want in cases.items():
        assert abs(parse_request(s, cur) - want) < 1e-9, (s, parse_request(s, cur))
    for bad in ("", "громче", "1e"):
        assert parse_request(bad, cur) is None


def test_audio_out_applies_volume_and_keeps_odd_bytes():
    gains = []
    done = []
    v = Volume(None, default=0.5)

    def gain_fn(extra_db=0.0):
        g = v.gain(extra_db)
        gains.append(g)
        return g
    out = AudioOut("sim", prebuffer_ms=0, simulate=True, gain_fn=gain_fn,
                   on_finished=done.append)
    out.start("s1", 48000, extra_db=-6.0206)
    chunk = pcm(20000, 241)                      # 482 байта
    out.write(chunk[:301])                       # нечётные куски: сэмпл не должен разрезаться
    out.write(chunk[301:])
    out.end()
    for _ in range(100):
        if done:
            break
        time.sleep(0.02)
    assert done == ["s1"]
    assert gains and all(abs(g - 0.125) < 1e-4 for g in gains)
    scaled = array.array("h", out._scale(pcm(20000, 4), 0.0))
    assert list(scaled) == [5000] * 4                          # 0,5² = 0,25


def test_tones_follow_volume_and_turn_offset():
    v = Volume(None, default=1.0)
    turn = {"db": 0.0}
    sp = SoundPlayer(None, lambda extra_db=0.0: v.gain(extra_db + turn["db"]), simulate=True)
    loud = frame_db(sp.pcm("connected"))
    v.set(0.5)
    assert abs(frame_db(sp.pcm("connected")) - (loud - 12.04)) < 0.1     # 0,5² = −12 дБ
    turn["db"] = -12
    assert abs(frame_db(sp.pcm("connected")) - (loud - 24.04)) < 0.1
    v.set(0.0)
    assert frame_db(sp.pcm("connected")) == -96.0


# ---------------- связка с приложением ----------------

def _app(tmp, wake_cfg=None):
    os.environ["JARVIS_STATE_DIR"] = tmp
    from jarvis_speaker import config
    from jarvis_speaker import app as app_mod
    cfg, _ = config.load_config(None)
    cfg["wake"]["engine"] = "stub"
    cfg["audio"]["volume"] = 0.4
    cfg["wake"].update(wake_cfg or {})
    a = app_mod.App(cfg, simulate=True, no_leds=True)
    sent = []
    a.link.send_json = lambda t, **kw: sent.append((t, kw))
    a.link.send_binary = lambda b: None
    tones = []
    a.sounds.play = lambda name, extra_db=0.0, force=False: tones.append((name, a._tone_gain(extra_db)))
    starts = []
    real_start = a.out.start
    a.out.start = lambda sid, rate, extra_db=0.0, **kw: (starts.append((sid, extra_db)), real_start(sid, rate, extra_db, **kw))
    a.resolver.update(booted=True, net_up=True, link="up")
    a.sounds.quiet_until = 0
    return a, sent, tones, starts


def test_app_volume_sources_and_server_sync():
    with tempfile.TemporaryDirectory() as d:
        a, sent, tones, _ = _app(d)
        assert a.volume.value == 0.4
        assert a.link.caps["volume"] == "speaker" and a.link.hello_extra()["volume"] == 0.4
        # с сервера: применяется, сохраняется, сервер получает подтверждение, тона нет
        a._on_json({"t": "config_update", "set": {"volume": 0.7}})
        assert a.volume.value == 0.7 and json.loads(Path(d, "volume.json").read_text())["volume"] == 0.7
        assert any(t == "event" and m["name"] == "volume" and m["data"]["volume"] == 0.7
                   and m["data"]["source"] == "server" and "hw" in m["data"] for t, m in sent)
        assert not tones
        # с Pi: jarvis-speaker volume -20
        Path(d, "volume.request").write_text("-20")
        a._poll_requests()
        assert a.volume.value == 0.5 and not Path(d, "volume.request").exists()
        assert any(t == "event" and m["name"] == "volume" and m["data"]["volume"] == 0.5
                   and m["data"]["source"] == "local" and "hw" in m["data"] for t, m in sent)
        assert tones and tones[-1][0] == "ack"               # подтверждение тоном
        # перезапуск колонки: громкость та же, без сервера
        a2, _, _, _ = _app(d)
        assert a2.volume.value == 0.5 and a2.link.hello_extra()["volume"] == 0.5
        a._cancel_all_timers()
        a2._cancel_all_timers()


def test_reply_db_holds_the_jack_then_returns():
    """На время ответа регулятор встаёт на reply_db. Ползунок в файле остаётся."""
    with tempfile.TemporaryDirectory() as d:
        a, _, _, starts = _app(d)
        a.volume.set(0.1, "server")
        a._start_turn("hey_jarvis")
        tid = a.turn["id"]
        a._on_json({"t": "tts_start", "id": "r1", "turn": tid, "rate": 48000, "reply_db": -3})
        assert starts[-1][0] == "r1"
        assert a.volume._held
        assert abs(a.volume.gain() - 10 ** (-3 / 20)) < 1e-3
        assert json.loads(Path(d, "volume.json").read_text())["volume"] == 0.1
        a.out.stop()
        a._end_turn()
        assert not a.volume._held
        assert abs(a.volume.gain() - 0.01) < 1e-3
        a._cancel_all_timers()


def test_app_turn_volume_by_wake_word():
    with tempfile.TemporaryDirectory() as d:
        a, sent, tones, starts = _app(d, {"volume_db": {"hey_jarvis_whisper": -12}})
        a.volume.set(1.0, "server")
        tones.clear()
        a._start_turn("hey_jarvis_whisper")
        tid = a.turn["id"]
        a._on_json({"t": "turn_stop", "turn": tid, "reason": "eos"})
        a._on_json({"t": "tts_start", "id": "r1", "turn": tid, "rate": 48000})
        assert starts[-1] == ("r1", -12.0)
        a._on_json({"t": "play_sound", "name": "done"})
        assert abs(tones[-1][1] - 10 ** (-12 / 20)) < 1e-6     # тон в реплике тоже тише
        a.out.stop()
        a._end_turn()
        a._fail("tts_failed")                                    # тон ошибки сразу после — тихий
        assert abs(a._tone_gain() - 10 ** (-12 / 20)) < 1e-6
        a._turn_db_until = time.time() - 1                       # прошло 3 с
        assert a._tone_gain() == 1.0
        # оповещение сервера без turn — обычная громкость
        a._on_json({"t": "tts_start", "id": "n1", "rate": 48000})
        assert starts[-1] == ("n1", 0.0)
        a.out.stop()
        # обычная фраза — без поправки
        a._start_turn("hey_jarvis")
        tid = a.turn["id"]
        a._on_json({"t": "tts_start", "id": "r2", "turn": tid, "rate": 48000})
        assert starts[-1] == ("r2", 0.0)
        a.out.stop()
        a._cancel_all_timers()


def test_old_sounds_volume_still_used_as_start_value():
    with tempfile.TemporaryDirectory() as d:
        os.environ["JARVIS_STATE_DIR"] = d
        from jarvis_speaker import config
        from jarvis_speaker import app as app_mod
        cfg, _ = config.load_config(None)
        cfg["wake"]["engine"] = "stub"
        cfg["sounds"]["volume"] = 0.8                 # старый конфиг пользователя
        a = app_mod.App(cfg, simulate=True, no_leds=True)
        assert a.volume.value == 0.8
        a._cancel_all_timers()


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f()
            print("ok", n)


def test_app_sounds_volume_and_hw_settings_from_server():
    """0.12.0: уровень своих тонов («Системные звуки» панели) и потолок регулятора — с сервера,
    хранятся в volume.json и переживают перезапуск."""
    with tempfile.TemporaryDirectory() as d:
        a, sent, tones, _ = _app(d)
        assert a.link.caps["sounds_volume"] == 1 and a.link.caps["volume_hw"] == 1
        assert a.link.hello_extra()["volume_hw"]["kind"] == "sw"      # имитация: без регулятора
        g0 = a._tone_gain()
        a._on_json({"t": "config_update", "set": {"sounds_volume": 0.5}})
        assert abs(a._tone_gain() - g0 * 0.5) < 1e-9
        a._apply_volume_hw({"ceiling_db": -6})
        ev = [m for t, m in sent if t == "event" and m["name"] == "volume"][-1]
        assert ev["data"]["hw"]["ceiling_db"] == -6.0
        saved = json.loads(Path(d, "volume.json").read_text())
        assert saved["sounds"] == 0.5 and saved["hw_ceiling_db"] == -6.0
        a2, _, _, _ = _app(d)
        assert a2.sounds_level == 0.5 and a2.volume.hw.ceiling_cfg == -6.0
