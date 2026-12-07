"""Колонка 0.7.0: режим обучения, модели кодового слова с сервера, интонация.

Запуск:  python3 -m pytest tests/test_training.py
"""
import base64
import hashlib
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SPEAKER = HERE.parent / "speaker"
sys.path.insert(0, str(SPEAKER))

from jarvis_speaker import config  # noqa: E402
from jarvis_speaker.status import compute  # noqa: E402

PKG_MODELS = SPEAKER / "models"
try:
    import numpy as np
    import onnxruntime  # noqa: F401
    HAVE_ORT = True
except ImportError:
    HAVE_ORT = False
need_ort = pytest.mark.skipif(not HAVE_ORT, reason="нет numpy/onnxruntime")


def make_app(tmp, wake=None, port=None):
    os.environ["JARVIS_STATE_DIR"] = tmp
    from jarvis_speaker import app as app_mod
    cfg, _ = config.load_config(None)
    cfg["wake"].update(wake or {"engine": "stub"})
    cfg["debug"]["monitor_port"] = port or _free_port()
    a = app_mod.App(cfg, simulate=True, no_leds=True)
    sent = []
    a.link.send_json = lambda t, **kw: sent.append((t, kw)) or True
    a.link.send_binary = lambda b: True
    tones = []
    a.sounds.play = lambda name, extra_db=0.0, force=False: tones.append(name)
    a.resolver._play = a.sounds.play
    a.resolver.update(booted=True, net_up=True, link="up")
    a.sounds.quiet_until = 0
    return a, sent, tones


def _free_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _events(sent, name):
    return [kw["data"] for t, kw in sent if t == "event" and kw.get("name") == name]


def _wait(cond, t=5.0):
    end = time.time() + t
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


# ---------------------------------------------------------------- режим обучения
def test_status_training_priority():
    f = {"booted": True, "net_up": True, "link": "up", "muted": False, "training": True,
         "error_until": 0, "phase": None}
    assert compute(f, 0) == "training"
    assert compute(dict(f, link="down"), 0) == "searching_server"      # без связи — важнее
    assert compute(dict(f, training=False), 0) == "ready"


def test_training_on_off_persists_and_blocks_wake():
    with tempfile.TemporaryDirectory() as d:
        a, sent, tones = make_app(d)
        a._on_json({"t": "command", "name": "training", "on": True})
        # set_training в фоне под RLock: ждём и флаг, и событие на сервер
        assert _wait(lambda: a.training and a.monitor.running and _events(sent, "training"))
        assert a.resolver.state == "training" and "training" in tones
        assert a.monitor.left_s() == -1                  # без автоотключения
        ev = _events(sent, "training")[-1]
        assert ev["on"] and "?k=" in ev["url"] and ev["port"] == a.monitor.port
        # звук идёт: поток /audio.wav монитора отвечает по ключу
        url = ev["url"].replace(ev["url"].split("//")[1].split(":")[0], "127.0.0.1")
        r = urllib.request.urlopen(url.replace("/?k=", "/audio.wav?k="), timeout=3)
        assert r.read(4) == b"RIFF"
        r.close()
        # «разбудить» и кодовое слово в режиме обучения не начинают диалог
        a._remote_wake = True
        a._on_frame(bytes(1280))
        assert a.turn is None
        assert json.loads((Path(d) / "training.json").read_text())["on"] is True
        # hello после переподключения сообщает режим и адрес
        h = a._hello_extra()
        assert h["training"]["on"] and h["training"]["url"] and h["ip"]
        a.monitor.stop()
        a.close()
        # перезапуск колонки: режим восстанавливается сам
        b, sent2, _ = make_app(d)
        assert b.training
        b.set_training(True, "restore")
        assert b.monitor.running and b.resolver.state == "training"
        b._on_json({"t": "command", "name": "training", "on": False})
        assert _wait(lambda: not b.training and not b.monitor.running)
        assert b.resolver.state == "ready" and not (Path(d) / "training.json").exists()
        assert _wait(lambda: _events(sent2, "training")[-1] == {"on": False})
        b.close()


def test_training_request_file_and_monitor_self_heal():
    with tempfile.TemporaryDirectory() as d:
        a, sent, _ = make_app(d)
        (Path(d) / "training.request").write_text("on")
        a._poll_requests()
        assert a.training and a.monitor.running
        assert (Path(d) / "monitor.url").read_text().startswith("http://")
        a.monitor.stop()                         # кто-то выключил монитор вручную
        a._poll_requests()
        assert a.monitor.running                 # в режиме обучения он поднимается снова
        (Path(d) / "training.request").write_text("off")
        a._poll_requests()
        assert not a.training and not a.monitor.running
        a.close()


# ---------------------------------------------------------------- модели с сервера
def _send_file(a, name, blob, chunk=300_000, sha=None):
    parts = [blob[i:i + chunk] for i in range(0, len(blob), chunk)] or [b""]
    for i, p in enumerate(parts):
        a._on_json({"t": "wake_file", "name": name, "part": i, "parts": len(parts),
                    "sha256": sha or hashlib.sha256(blob).hexdigest(),
                    "data": base64.b64encode(p).decode()})


@need_ort
def test_deploy_separate_models_hot_swap_and_reset():
    model = (PKG_MODELS / "hey_jarvis_v0.1.onnx").read_bytes()
    with tempfile.TemporaryDirectory() as d:
        a, sent, tones = make_app(d, wake={"engine": "openwakeword", "models": ["hey_jarvis"]})
        assert a.wake.words == ["hey_jarvis"]
        for n in ("jarvis_whisper", "jarvis_shout"):
            _send_file(a, n + ".onnx", model)
        cfg = {"models": ["jarvis_whisper", "jarvis_shout"], "threshold": 0.6,
               "volume_db": {"jarvis_whisper": -12, "jarvis_shout": 6},
               "styles": {"jarvis_whisper": "whisper", "jarvis_shout": "shout"},
               "style_ack": {"whisper": False}, "label": "run-1", "mode": "separate"}
        a._on_json({"t": "wake_apply", "deploy": "dep1", "config": cfg})
        assert _wait(lambda: _events(sent, "wake_models"))
        ev = _events(sent, "wake_models")[-1]
        assert ev["ok"] and ev["deploy"] == "dep1" and ev["words"] == ["jarvis_whisper", "jarvis_shout"]
        assert a.wake.words == ["jarvis_whisper", "jarvis_shout"]
        assert a.link.caps["wake"] == "openwakeword:jarvis_whisper+jarvis_shout"
        assert a.wake.thresholds["jarvis_shout"] == 0.6
        assert a._hello_extra()["wake_set"]["label"] == "run-1"
        # интонация по имени модели: громкость и тон
        a.wake.word, a.wake.style = "jarvis_whisper", "whisper"
        a._start_turn("jarvis_whisper", style="whisper")
        ts = [kw for t, kw in sent if t == "turn_start"][-1]
        assert ts["wake_word"] == "jarvis_whisper" and ts["wake_style"] == "whisper"
        assert a._turn_db == -12
        assert a.resolver.state == "listen" and "heard" not in tones  # шёпот — без сигнала
        a._abort_turn()
        # перезапуск колонки — набор сервера остаётся
        a.close()
        b, sent2, _ = make_app(d, wake={"engine": "openwakeword", "models": ["hey_jarvis"]})
        assert b.wake.words == ["jarvis_whisper", "jarvis_shout"]
        # вернуть модели конфига
        b._on_json({"t": "wake_reset"})
        assert _wait(lambda: _events(sent2, "wake_models"))
        assert b.wake.words == ["hey_jarvis"] and _events(sent2, "wake_models")[-1]["ok"]
        b.close()


@need_ort
def test_deploy_bad_checksum_missing_file_and_rollback():
    model = (PKG_MODELS / "hey_jarvis_v0.1.onnx").read_bytes()
    with tempfile.TemporaryDirectory() as d:
        a, sent, _ = make_app(d, wake={"engine": "openwakeword", "models": ["hey_jarvis"]})
        _send_file(a, "x.onnx", model, sha="0" * 64)
        assert "контрольная сумма" in _events(sent, "wake_models")[-1]["error"]
        a._on_json({"t": "wake_apply", "deploy": "d2", "config": {"models": ["x"]}})
        assert "нет файла x.onnx" in _events(sent, "wake_models")[-1]["error"]
        _send_file(a, "../evil.onnx", b"1")
        assert "недопустимое имя" in _events(sent, "wake_models")[-1]["error"]
        # битый ONNX: набор не применяется, детектор прежний
        _send_file(a, "broken.onnx", b"not a model")
        a._on_json({"t": "wake_apply", "deploy": "d3", "config": {"models": ["broken"]}})
        assert _wait(lambda: len(_events(sent, "wake_models")) >= 4)
        ev = _events(sent, "wake_models")[-1]
        assert not ev["ok"] and "не загрузились" in ev["error"]
        assert a.wake.words == ["hey_jarvis"]
        assert not (Path(d) / "wake" / "active" / "active.json").exists()
        a.close()


@need_ort
def test_style_classifier_on_speaker():
    """Набор «одна модель + классификатор»: интонация считается на колонке."""
    from jarvis_speaker.wake import style as st  # noqa: F401
    rng = np.random.default_rng(0)
    k = 192 + 10
    js = {"format": "jarvis-style-1", "classes": ["whisper", "shout"], "use_emb": True,
          "acoustic": ["snr_db", "tilt_db_oct", "hf_db", "centroid_oct", "voiced", "f0_med",
                       "f0_p90", "f0_range", "crest_db", "dur_s"],
          "mu": [0.0] * k, "sd": [1.0] * k, "W": rng.normal(0, 0.1, (k, 2)).tolist(), "b": [0, 0]}
    model = (PKG_MODELS / "hey_jarvis_v0.1.onnx").read_bytes()
    with tempfile.TemporaryDirectory() as d:
        a, sent, _ = make_app(d, wake={"engine": "openwakeword", "models": ["hey_jarvis"]})
        _send_file(a, "jarvis.onnx", model)
        _send_file(a, "jarvis.style.json", json.dumps(js).encode())
        a._on_json({"t": "wake_apply", "deploy": "d", "config": {
            "models": ["jarvis"], "style_models": {"jarvis": "jarvis.style.json"},
            "style_volume_db": {"whisper": -12, "shout": 6}, "mode": "single"}})
        assert _wait(lambda: _events(sent, "wake_models")) and _events(sent, "wake_models")[-1]["ok"]
        det = a.wake
        assert "jarvis" in det.style_models
        # слово-«всплеск» в тишине: признаки считаются, класс — один из двух
        t = np.arange(16000) / 16000
        burst = (8000 * np.sin(2 * np.pi * 180 * t) * (np.abs(t - 0.5) < 0.3)).astype(np.int16)
        pcm = np.concatenate([np.zeros(16000, np.int16), burst, np.zeros(4000, np.int16)])
        for i in range(0, len(pcm), 640):
            det.feed(pcm[i:i + 640].tobytes())
        det._classify_style("jarvis")
        assert det.style in ("whisper", "shout") and set(det.style_p) == {"whisper", "shout"}
        assert len(det._tail) == 33120
        a._start_turn("jarvis", style=det.style, style_p=det.style_p)
        ts = [kw for tt, kw in sent if tt == "turn_start"][-1]
        assert ts["wake_style"] == det.style and a._turn_db == (-12 if det.style == "whisper" else 6)

        a._abort_turn()
        a.close()
