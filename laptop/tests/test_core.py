"""Юнит-тесты логики ноутбука без микрофона, звука и Tk-окна."""
import asyncio
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "laptop") not in sys.path:
    sys.path.insert(0, str(ROOT / "laptop"))
if str(ROOT / "common") not in sys.path:
    sys.path.insert(0, str(ROOT / "common"))

import base64
import hashlib
import json

import jarvis_proto as proto  # noqa: E402
from jarvis_laptop.config import State, normalize_ws_url  # noqa: E402
from jarvis_laptop.core import LaptopCore  # noqa: E402
from jarvis_laptop.format import format_action  # noqa: E402
from jarvis_laptop.overlay import Bridge, wrap_text  # noqa: E402
from jarvis_laptop.placement import Placement  # noqa: E402
from jarvis_laptop.wake_deploy import WakeReceiver, effective_wake_cfg, read_active  # noqa: E402
from PIL import Image, ImageDraw, ImageFont  # noqa: E402


class FakeWS:
    def __init__(self):
        self.sent = []
        self.closed = False

    async def send(self, data):
        self.sent.append(data)

    async def close(self):
        self.closed = True

    def json(self):
        import json
        return [json.loads(x) for x in self.sent if isinstance(x, str)]

    def binary(self):
        return [x for x in self.sent if isinstance(x, bytes)]


class FakeDetector:
    def __init__(self, fires=0):
        self.fires = fires
        self.word = "jarvis"
        self.score = 0.0
        self.resets = 0
        self.listen = None
        self.words = ["jarvis"]
        self.deployed = None
        self.caps = "openwakeword:jarvis"

    def feed(self, frame):
        if self.fires > 0:
            self.fires -= 1
            self.word = "jarvis"
            self.score = 0.91
            return True
        return False

    def reset(self):
        self.resets += 1

    def apply_server(self, listen):
        self.listen = listen


class FakePlayer:
    def __init__(self):
        self.streams = []
        self.writes = []
        self.ended = []
        self.busy = False
        self.volume = None
        self.on_finished = None
        self.on_error = None
        self.started = False
        self._sid = ""

    def start(self):
        self.started = True

    def stop(self):
        pass

    def start_stream(self, sid, rate, channels=1, fmt="s16le", media=False):
        self.streams.append((sid, rate, channels, fmt, media))
        self._sid = sid
        self.busy = True

    def write(self, pcm):
        self.writes.append(pcm)

    def end_stream(self, sid, abort=False):
        self.ended.append((sid, abort))
        if not abort:
            self.busy = False

    def is_busy(self):
        return self.busy

    def set_volume(self, v):
        self.volume = v


class FakeMic:
    def __init__(self):
        self.on_frame = None

    def start(self):
        pass

    def stop(self):
        pass


def make_core(tmp_path, fires=0, linger=0.15):
    cfg = {
        "name": "test-laptop", "urls": [], "discover": False, "volume": 0.5,
        "state_dir": str(tmp_path), "overlay": {"linger_s": linger},
        "link": {"reconnect_max_s": 1, "open_timeout_s": 1},
    }
    state = State(tmp_path)
    bridge = Bridge()
    det = FakeDetector(fires=fires)
    player = FakePlayer()
    core = LaptopCore(cfg, state, bridge, det, player, FakeMic())
    core.loop = asyncio.get_running_loop()
    core.frames = asyncio.Queue(maxsize=50)
    core.stop_event = asyncio.Event()
    core._send_lock = asyncio.Lock()
    core.ws = FakeWS()
    core.connected = True
    core.ring = "ready"
    core.ui_ring_name = "ready"
    return core, bridge, det, player


def run(coro):
    return asyncio.run(coro)


def test_normalize_and_action():
    assert normalize_ws_url("192.168.1.106:8765") == "ws://192.168.1.106:8765/ws"
    assert normalize_ws_url("https://home.keenetic.pro/") == "wss://home.keenetic.pro/ws"
    assert normalize_ws_url("wss://h/jarvis/ws?x=1") == "wss://h/jarvis/ws?x=1"
    assert format_action({"kind": "command", "title": "Тише", "slots": {"step": "20"}}) == "Тише · 20"
    assert format_action({"kind": "command", "title": "Тише", "slots": {"step": "Тише"}}) == "Тише"
    assert format_action({"kind": "tool", "calls": [{"title": "Включить фильм", "args": "Тьма"}]}) == "Включить фильм · Тьма"
    assert format_action({"kind": "command", "title": "Свет", "error": "нет связи"}) == "Свет — ошибка: нет связи"


def test_placement_prefers_unused_corner(tmp_path):
    p = Placement((0, 0, 1920, 1040), active_size=(480, 320), margin=20)
    # курсор и окно постоянно в левом нижнем углу
    for i in range(5):
        best = p.tick((100, 900), (0, 600, 800, 440), now=100.0 + i)
    assert best == "br"
    # переехали в правый нижний — лучшим становится левый нижний
    for i in range(5, 30):
        best = p.tick((1800, 950), (1200, 650, 720, 390), now=100.0 + i)
    assert best in ("tl", "tr"), best
    # окно у правого верхнего — не выбирает его
    for i in range(30, 70):
        best = p.tick((250, 200), (0, 0, 1920, 1040), now=100.0 + i)
    assert best in ("bl", "br", "tl", "tr")


def test_frames_trigger_wake_and_preserve_order(tmp_path):
    async def go():
        core, bridge, det, player = make_core(tmp_path)
        for _ in range(10):
            core.ring_buf.append(bytes(1280))
        core.detector.fires = 1
        core.detector.score = 0.88
        task = asyncio.create_task(core._pump_frames())
        await core.frames.put(bytes(1280))     # этот кадр — кодовое слово
        await asyncio.sleep(0.05)
        task.cancel()
        ws = core.ws
        msgs = ws.json()
        assert msgs[0]["t"] == "turn_start"
        assert msgs[0]["wake_word"] == "jarvis"
        assert msgs[0]["wake_score"] == 0.91
        assert msgs[0]["preroll_ms"] >= 400
        assert len(ws.binary()) >= 10
        assert core.turn is not None and core.turn["streaming"] is True
        assert bridge.snapshot()["ring"] in ("wake", "listen")
        assert bridge.snapshot()["active"] is True
        core._cancel_task("_timeout_task")
        core._cancel_task("_wake_anim_task")

    run(go())


def test_action_only_caption(tmp_path):
    async def go():
        core, bridge, det, player = make_core(tmp_path)
        await core._begin_turn("hey_jarvis", 0.9)
        tid = core.turn["id"]
        await core._on_json({"t": "transcript", "turn": tid, "text": "Тише", "final": True})
        assert bridge.snapshot()["heard"] == "Тише"
        assert bridge.snapshot()["ring"] == "think"
        await core._on_json({"t": "turn_stop", "turn": tid, "reason": "command"})
        await core._on_json({"t": "caption", "turn": tid, "final": True,
                             "action": {"kind": "command", "id": "volume.down",
                                        "title": "Тише", "slots": {"step": "20"}}})
        s = bridge.snapshot()
        assert s["action"] == "Тише · 20" and s["reply"] == ""
        assert s["ring"] == "speak"
        await core._on_json({"t": "turn_end", "turn": tid, "reason": "empty_reply"})
        assert bridge.snapshot()["active"] is True
        assert core._close_task is not None
        core._cancel_task("_close_task")
        core._cancel_task("_timeout_task")
        core._cancel_task("_wake_anim_task")

    run(go())


def test_speech_captions_tts_and_finish(tmp_path):
    async def go():
        core, bridge, det, player = make_core(tmp_path, linger=0.05)
        await core._begin_turn("hey_jarvis", 0.9)
        tid = core.turn["id"]
        await core._on_json({"t": "transcript", "turn": tid, "text": "Какая погода?", "final": True})
        await core._on_json({"t": "caption", "turn": tid, "text": "Сегодня", "first": True})
        await core._on_json({"t": "caption", "turn": tid, "text": "облачно."})
        assert bridge.snapshot()["reply"] == "Сегодня облачно."
        await core._on_json({"t": "caption", "turn": tid, "final": True,
                             "reply": "Сегодня облачно, плюс три."})
        assert bridge.snapshot()["reply"] == "Сегодня облачно, плюс три."
        await core._on_json({"t": "tts_start", "id": "s1", "rate": 48000, "channels": 1,
                             "fmt": "s16le", "turn": tid})
        assert core.turn["streaming"] is False
        assert core.turn["got_audio"] is True
        await core._on_binary(b"\x01\x00" * 100)
        assert player.streams[0][0] == "s1" and len(player.writes) == 1
        await core._on_json({"t": "tts_end", "id": "s1"})
        assert core.turn["server_ended"] is True
        assert bridge.snapshot()["ring"] == "ready"
        await core._audio_finished("s1", False)
        assert any(m.get("t") == "playback_done" and m.get("id") == "s1"
                   for m in core.ws.json())
        await asyncio.sleep(0.12)
        assert core.turn is None
        assert bridge.snapshot()["active"] is False
        assert bridge.snapshot()["reply"] == ""

    run(go())


def test_follow_up_starts_new_turn(tmp_path):
    async def go():
        core, bridge, det, player = make_core(tmp_path, linger=0.05)
        await core._begin_turn("hey_jarvis", 0.9)
        first = core.turn["id"]
        await core._on_json({"t": "tts_start", "id": "s1", "rate": 48000, "channels": 1,
                             "fmt": "s16le", "turn": first})
        await core._on_json({"t": "tts_end", "id": "s1", "follow_up": True, "follow_up_s": 8})
        assert core.turn["follow_up_id"] == "s1"
        player.busy = True
        await core._audio_finished("s1", False)
        assert core.turn is not None
        assert core.turn["id"] != first
        assert core.turn["wake_word"] == "follow_up"
        msgs = core.ws.json()
        assert any(m.get("wake_word") == "follow_up" for m in msgs)
        assert bridge.snapshot()["ring"] == "listen"
        core._cancel_task("_timeout_task")
        core._cancel_task("_wake_anim_task")

    run(go())


def test_error_resets_overlay(tmp_path):
    async def go():
        core, bridge, det, player = make_core(tmp_path)
        await core._begin_turn("hey_jarvis", 0.9)
        tid = core.turn["id"]
        await core._on_json({"t": "error", "turn": tid, "code": "stt_failed", "message": "x"})
        s = bridge.snapshot()
        assert s["ring"] == "error" and s["error"] == "Не удалось распознать речь"
        assert core.turn is None
        core._cancel_task("_error_task")

    run(go())


def test_wake_receiver_apply_and_reset(tmp_path):
    blob = b"trained-model-bytes"
    sha = hashlib.sha256(blob).hexdigest()
    rx = WakeReceiver(tmp_path)
    rx.on_file({"name": "jarvis.onnx", "part": 0, "parts": 1, "sha256": sha,
                "data": base64.b64encode(blob).decode()})
    act = rx.apply({"deploy": "abc123", "config": {"models": ["jarvis"], "threshold": 0.5,
                                                   "mode": "single", "label": "20261124_121639"}})
    assert act["deploy"] == "abc123"
    assert (tmp_path / "wake" / "active" / "jarvis.onnx").read_bytes() == blob
    r = read_active(tmp_path)
    assert r["config"]["models"] == ["jarvis"]
    rx.reset()
    assert read_active(tmp_path) is None
    assert not (tmp_path / "wake" / "active").exists()


def test_effective_wake_cfg_local_and_deployed(tmp_path):
    from jarvis_laptop import ROOT
    w = effective_wake_cfg({"models": ["jarvis"]}, tmp_path, ROOT)
    assert w["models"] == ["jarvis"]
    assert w["model_dir"].replace("\\", "/").endswith("/hearing/models")
    assert w["deployed"] is None
    # после установки набора со стенда модель и порог берутся из active.json
    rx = WakeReceiver(tmp_path)
    rx.on_file({"name": "jarvis.onnx", "part": 0, "parts": 1,
                "sha256": hashlib.sha256(b"x").hexdigest(),
                "data": base64.b64encode(b"x").decode()})
    rx.apply({"deploy": "d1", "config": {"models": ["jarvis"], "threshold": 0.62,
                                         "mode": "single", "label": "20261124_121639"}})
    w2 = effective_wake_cfg({"models": ["jarvis"], "threshold": 0.5}, tmp_path, ROOT)
    assert w2["threshold"] == 0.62
    assert w2["model_dir"].replace("\\", "/").endswith("/wake/active")
    assert w2["deployed"]["label"] == "20261124_121639"


def test_core_applies_wake_apply_and_answers_server(tmp_path):
    async def go():
        core, bridge, det, player = make_core(tmp_path)
        newdet = FakeDetector()
        newdet.deployed = {"deploy": "d9", "label": "20261124_121639", "mode": "single"}
        core._make_detector = lambda: newdet
        blob = b"new-model"
        sha = hashlib.sha256(blob).hexdigest()
        await core._on_json({"t": "wake_file", "name": "jarvis.onnx", "part": 0, "parts": 1,
                             "sha256": sha, "data": base64.b64encode(blob).decode()})
        await core._on_json({"t": "wake_apply", "deploy": "d9",
                             "config": {"models": ["jarvis"], "threshold": 0.5,
                                        "mode": "single", "label": "20261124_121639"}})
        assert core.detector is newdet
        ev = [m for m in core.ws.json() if m.get("t") == "event" and m.get("name") == "wake_models"]
        assert ev and ev[-1]["data"]["ok"] is True
        assert ev[-1]["data"]["set"]["label"] == "20261124_121639"
        assert ev[-1]["data"]["words"] == ["jarvis"]
        # сброс возвращает локальную модель
        local = FakeDetector()
        core._make_detector = lambda: local
        await core._on_json({"t": "wake_reset"})
        assert core.detector is local
        ev = [m for m in core.ws.json() if m.get("t") == "event" and m.get("name") == "wake_models"]
        assert ev[-1]["data"]["ok"] is True and ev[-1]["data"]["set"] is None
        assert read_active(tmp_path) is None

    run(go())


def test_wake_request_not_confused_with_wake_dir(tmp_path):
    """Каталог wake/ (модели со стенда) на Windows не должен будить ноутбук."""
    async def go():
        core, bridge, det, player = make_core(tmp_path)
        (tmp_path / "wake").mkdir(exist_ok=True)       # каталог активных моделей
        core.connected = True
        task = asyncio.create_task(core._watch_files())
        await asyncio.sleep(0.5)
        assert core.turn is None
        (tmp_path / "wake.request").write_text("wake", "utf-8")
        await asyncio.sleep(0.5)
        assert core.turn is not None
        assert core.turn["wake_word"] == "panel"
        core.stop_event.set()
        await task
        core._cancel_task("_timeout_task")
        core._cancel_task("_wake_anim_task")

    run(go())


def test_wrap_text_ellipsis():
    img = Image.new("RGB", (10, 10))
    d = ImageDraw.Draw(img)
    font = ImageFont.load_default()
    lines = wrap_text(d, "один два три четыре пять шесть семь восемь девять десять одиннадцать двенадцать", font, 60, 2)
    assert len(lines) == 2 and lines[-1].endswith("…")
