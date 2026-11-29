"""Проверка контрактов, тракта и отката без микрофона и без сервера."""
from __future__ import annotations

import array
import os
import socket
import tempfile
import threading
import time
from pathlib import Path

from runtime.frames import FrameServer
from runtime.layout import up_port
from runtime.slots import UpdateError, installed, load, problems, retreat, save, update_module
from runtime.supervise import Supervisor


def _free() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _ports() -> None:
    os.environ["JARVIS_BUS_PORT"] = str(_free())
    os.environ["JARVIS_UP_PORT"] = str(_free())
    os.environ["JARVIS_DOWN_PORT"] = str(_free())


def _wait(pred, timeout: float, label: str) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return
        time.sleep(0.05)
    raise AssertionError(label)


def test_resample() -> None:
    from playback.player import to_48k_mono

    raw = array.array("h", [1000, -1000]).tobytes()
    out = array.array("h")
    out.frombytes(to_48k_mono(raw, 16000, 1))
    if list(out) != [1000, 1000, 1000, -1000, -1000, -1000]:
        raise AssertionError(list(out))


def test_contracts() -> None:
    bad = problems(installed())
    if bad:
        raise AssertionError("; ".join(bad))
    proposed = installed()
    proposed["link"] = dict(proposed["link"])
    proposed["link"]["requires"] = ["hearing/9", "bus/1"]
    if not problems(proposed):
        raise AssertionError("сломанный контракт прошёл проверку")


def test_state(home: Path) -> None:
    os.environ["JARVIS_HOME"] = str(home)
    rejected = home / "bad-link"
    rejected.mkdir()
    (rejected / "__init__.py").write_text("", encoding="utf-8")
    (rejected / "__main__.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    (rejected / "manifest.json").write_text(
        '{"name":"link","version":"9.0.0","provides":["link/1"],"requires":["hearing/9"]}\n',
        encoding="utf-8",
    )
    try:
        update_module("link", rejected)
    except UpdateError:
        pass
    else:
        raise AssertionError("обновление с чужим контрактом включилось")
    if load()["link"]["current"] is not None:
        raise AssertionError("слот сменился вопреки контракту")

    state = load()
    state["link"]["current"] = "a"
    state["link"]["previous"] = None
    state["link"]["probation"] = True
    save(state)
    if retreat("link") != "tree":
        raise AssertionError("неудачная копия не вернулась к исходному коду")
    if load()["link"]["current"] is not None:
        raise AssertionError("после возврата текущим остался слот")


def test_audio(home: Path) -> None:
    os.environ["JARVIS_HOME"] = str(home)
    _ports()
    ref = home / "ref.raw"
    up = FrameServer(up_port())
    up.start()
    sup = Supervisor(
        names=("link", "playback"),
        extras={
            "link": ["--loopback"],
            "playback": ["--null", "--ref-file", str(ref)],
        },
    )
    thread = threading.Thread(target=sup.serve, daemon=True)
    thread.start()
    try:
        _wait(lambda: _ready(sup, "link") and _ready(sup, "playback"), 8, "модули не готовы")
        _wait(lambda: up.connected.is_set() and _typed(sup, "down"), 8, "потоки звука не сошлись")
        tone = array.array("h", [8000] * 160 + [-8000] * 160)
        up.send_json({
            "type": "turn_open",
            "turn": "t1",
            "word": "jarvis",
            "azimuth_deg": 12.0,
            "rate": 16000,
            "channels": 1,
            "format": "s16le",
        })
        up.send_pcm(tone.tobytes())
        up.send_json({"type": "turn_close", "turn": "t1", "reason": "local"})
        up.send_eos()
        _wait(lambda: _play_done(sup), 8, "воспроизведение не подтвердило конец")
        size = ref.stat().st_size if ref.exists() else 0
        if size < 1500:
            raise AssertionError(f"опора короткая: {size} байт")
    finally:
        up.close()
        sup.shutdown()
        thread.join(timeout=5)


def test_rollback(home: Path) -> None:
    os.environ["JARVIS_HOME"] = str(home)
    _ports()
    sup = Supervisor(names=("link",), extras={"link": ["--loopback"]})
    thread = threading.Thread(target=sup.serve, daemon=True)
    thread.start()
    package = home / "crash-link"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "__main__.py").write_text("import sys\nsys.exit(1)\n", encoding="utf-8")
    (package / "manifest.json").write_text(
        '{"name":"link","version":"0.0.1","provides":["link/1"],'
        '"requires":["bus/1","hearing/1","playback/1"]}\n',
        encoding="utf-8",
    )
    try:
        _wait(lambda: _ready(sup, "link"), 8, "исходная связь не поднялась")
        update_module("link", package)
        _wait(lambda: ("retreat", "link", "tree") in sup.notes, 8, "падающая копия не откатилась")
        _wait(lambda: _ready_count(sup, "link") >= 2, 8, "исходная связь не вернулась")
        if load()["link"]["current"] is not None:
            raise AssertionError(f"текущая копия {load()['link']}")
    finally:
        sup.shutdown()
        thread.join(timeout=5)


def _ready(sup: Supervisor, name: str) -> bool:
    return any(note[:2] == ("ready", name) for note in sup.notes)


def _ready_count(sup: Supervisor, name: str) -> int:
    return sum(1 for note in sup.notes if note[:2] == ("ready", name))


def _typed(sup: Supervisor, kind: str) -> bool:
    return any(msg.get("type") == kind for msg in list(sup.broker.trace))


def _play_done(sup: Supervisor) -> bool:
    return any(
        msg.get("type") == "play_done" and msg.get("play") == "t1" and msg.get("reason") == "eof"
        for msg in list(sup.broker.trace)
    )


def main() -> int:
    test_resample()
    test_contracts()
    with tempfile.TemporaryDirectory() as raw:
        test_state(Path(raw))
    with tempfile.TemporaryDirectory() as raw:
        test_audio(Path(raw))
    with tempfile.TemporaryDirectory() as raw:
        test_rollback(Path(raw))
    print("сходится")
    return 0
