"""Сквозной тест: настоящий шлюз сервера <-> ядро ноутбука по WebSocket."""
import asyncio
import json
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT.parent / "jarvis-server" / "server"
for p in (ROOT / "laptop", SERVER, ROOT / "common"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))
if not (SERVER / "jarvis_server").is_dir():
    pytest.skip("рядом нет ~/Projects/jarvis-server/server", allow_module_level=True)

from jarvis_laptop.config import State, load_config  # noqa: E402
from jarvis_laptop.core import LaptopCore  # noqa: E402
from jarvis_laptop.overlay import Bridge  # noqa: E402
from jarvis_server.__main__ import Context  # noqa: E402
from jarvis_server.config import load_config as server_config  # noqa: E402
from jarvis_server.gateway import Gateway  # noqa: E402
from jarvis_server.llm import MockLLM  # noqa: E402
from jarvis_server.registry import Registry  # noqa: E402
from jarvis_server.stt import RATE, MockRecognizer  # noqa: E402
from jarvis_server.tts import MockTTS  # noqa: E402
from aiohttp import web  # noqa: E402

FRAME = 640


class AmpSTT(MockRecognizer):
    uses_rms_gate = False

    def __init__(self, phrases):
        self.phrases = phrases

    def vad(self, x):
        loud = np.abs(x) > 0.01
        out, start = [], None
        for i in range(0, len(x), FRAME):
            on = bool(loud[i:i + FRAME].any())
            if on and start is None:
                start = i
            if not on and start is not None:
                out.append({"start": start, "end": i})
                start = None
        if start is not None:
            out.append({"start": start, "end": len(x)})
        return out

    def transcribe(self, audio):
        out = []
        for seg in self.vad(audio) or [{"start": 0, "end": len(audio)}]:
            k = int(round(float(np.abs(audio[seg["start"]:seg["end"]]).max()) * 32768 / 1000))
            if self.phrases.get(k):
                out.append(self.phrases[k])
        return " ".join(out)


class ReplyLLM(MockLLM):
    async def stream(self, messages, tools=None):
        for w in ("Хорошо, ", "отвечаю. ", "Готово."):
            yield w


class FakeDetector:
    def __init__(self):
        self.fires = 1
        self.word = "hey_jarvis"
        self.score = 0.93
        self.resets = 0

    def feed(self, frame):
        if self.fires:
            self.fires -= 1
            return True
        return False

    def reset(self):
        self.resets += 1

    def apply_server(self, listen):
        self.listen = listen


class FakePlayer:
    def __init__(self):
        self.on_finished = None
        self.on_error = None
        self.writes = 0
        self.streams = []
        self.busy = False
        self.ended = []

    def start(self):
        pass

    def stop(self):
        pass

    def start_stream(self, sid, rate, channels=1, fmt="s16le", media=False):
        self.streams.append((sid, rate, channels, fmt, media))
        self.busy = True

    def write(self, pcm):
        self.writes += len(pcm)

    def end_stream(self, sid, abort=False):
        self.ended.append((sid, abort))
        self.busy = False
        if not abort and self.on_finished:
            self.on_finished(sid, False)

    def is_busy(self):
        return self.busy

    def set_volume(self, v):
        pass


class FakeMic:
    def start(self):
        pass

    def stop(self):
        pass


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_full_dialog_with_server(tmp_path):
    phrase = "Расскажи анекдот"
    port = _free_port()
    srv_ready = threading.Event()
    srv_stop_holder = {}
    srv_errors = []

    async def server_main():
        cfg, _ = server_config()
        cfg["pipeline"]["check_ms"] = 50
        cfg["dialog"]["follow_up"] = "off"
        ctx = Context(cfg)
        data_dir = tempfile.mkdtemp()
        ctx.data_dir = data_dir
        ctx.registry = Registry(data_dir)
        ctx.registry.open_pairing(1)
        ctx.recognizer = AmpSTT({1: phrase})
        ctx.tts, ctx.llm = MockTTS(), ReplyLLM()
        ctx.ready = True
        gw = Gateway(ctx)
        runner = web.AppRunner(gw.app())
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", port)
        await site.start()
        stop = asyncio.Event()
        srv_stop_holder["loop"] = asyncio.get_running_loop()
        srv_stop_holder["stop"] = stop
        srv_ready.set()
        try:
            await stop.wait()
        finally:
            await runner.cleanup()

    def srv_thread():
        try:
            asyncio.run(server_main())
        except Exception as e:  # noqa: BLE001
            srv_errors.append(e)

    st = threading.Thread(target=srv_thread, daemon=True)
    st.start()
    assert srv_ready.wait(10), "сервер не стартовал"

    bridge = Bridge()
    cfg = load_config(path=tmp_path / "config.toml", overrides={
        "name": "test-laptop", "server_urls": [f"ws://127.0.0.1:{port}/ws"],
        "discover": False, "volume": 0.5,
        "overlay": {"linger_s": 5.0}, "link": {"open_timeout_s": 3, "reconnect_max_s": 2},
    })
    state = State(tmp_path / "profile")
    core = LaptopCore(cfg, state, bridge, FakeDetector(), FakePlayer(), FakeMic())
    loop_holder = {}
    core_errors = []

    def core_thread():
        async def boot():
            loop_holder["loop"] = asyncio.get_running_loop()
            await core.run()
        try:
            asyncio.run(boot())
        except Exception as e:  # noqa: BLE001
            core_errors.append(e)

    ct = threading.Thread(target=core_thread, daemon=True)
    ct.start()
    try:
        # ждём подключения
        deadline = time.time() + 8
        while time.time() < deadline and not core.connected:
            time.sleep(0.05)
        assert core.connected, core_errors
        assert state.token, "токен сопряжения не сохранён"
        # шлём кадры: первый будит, дальше 1.2 с «речи»
        loop = loop_holder["loop"]
        speech = np.full(FRAME, 1000, dtype=np.int16).tobytes()
        silence = bytes(FRAME * 2)
        for _ in range(30):
            loop.call_soon_threadsafe(core._push_frame, speech)
            time.sleep(0.01)
        for _ in range(80):
            loop.call_soon_threadsafe(core._push_frame, silence)
            time.sleep(0.01)
        deadline = time.time() + 12
        while time.time() < deadline and not (bridge.snapshot()["reply"] or bridge.snapshot()["error"]):
            time.sleep(0.05)
        snap = bridge.snapshot()
        assert not snap["error"], snap
        assert "Хорошо" in snap["reply"], snap
        assert "Расскажи анекдот" in snap["heard"], snap
        # реплика ещё держится на экране (linger_s=5), сворачивание проверим отдельно
        assert bridge.snapshot()["active"] is True
    finally:
        core.request_stop()
        ct.join(4)
        loop = srv_stop_holder.get("loop")
        if loop:
            loop.call_soon_threadsafe(srv_stop_holder["stop"].set)
        st.join(4)
    assert not srv_errors, srv_errors
    assert not core_errors, core_errors
