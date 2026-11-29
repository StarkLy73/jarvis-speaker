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


def test_inbox(home: Path) -> None:
    import base64
    import hashlib
    import io
    import json
    import zipfile

    from link.inbox import Inbox

    os.environ["JARVIS_HOME"] = str(home)
    blob = _zip({
        "playback/__init__.py": "",
        "playback/__main__.py": "raise SystemExit(0)\n",
        "playback/manifest.json": json.dumps({
            "name": "playback",
            "version": "0.1.1",
            "provides": ["playback/1"],
            "requires": ["bus/1", "hearing/1", "link/1"],
        }),
    })
    box = Inbox(lambda: False)
    if box.begin({"name": "nope"})["state"] != "failed":
        raise AssertionError("чужое имя модуля принято")
    status = box.begin({
        "name": "playback",
        "version": "0.1.1",
        "sha256": hashlib.sha256(blob).hexdigest(),
    })
    if status["state"] != "receiving":
        raise AssertionError(status)
    chunks = [blob[i:i + 400] for i in range(0, len(blob), 400)]
    for index, chunk in enumerate(chunks):
        status = box.part({
            "name": "playback",
            "part": index,
            "parts": len(chunks),
            "data": base64.b64encode(chunk).decode("ascii"),
        })
        if status is None or status["state"] != "receiving":
            raise AssertionError(status)
    status = box.apply({"name": "playback"})
    if status["state"] != "staged" or load()["playback"]["current"] != status["slot"]:
        raise AssertionError(status)

    busy = Inbox(lambda: True)
    if busy.begin({"name": "hearing"})["state"] != "busy":
        raise AssertionError("занятая колонка приняла пакет")

    slipped = _zip({"../evil.txt": "no"})
    bad = Inbox(lambda: False)
    bad.begin({"name": "playback", "sha256": hashlib.sha256(slipped).hexdigest()})
    bad.part({
        "name": "playback",
        "part": 0,
        "parts": 1,
        "data": base64.b64encode(slipped).decode("ascii"),
    })
    status = bad.apply({"name": "playback"})
    if status["state"] != "failed" or load()["playback"]["version"] != "0.1.1":
        raise AssertionError(status)


def _zip(files: dict[str, str]) -> bytes:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buf.getvalue()


def test_jarvis(home: Path) -> None:
    import base64
    import hashlib
    import json
    import queue
    import struct

    from link.session import Identity, JarvisUplink

    os.environ["JARVIS_HOME"] = str(home)
    port = _free()
    seen: list[bytes] = []
    ready = threading.Event()

    def serve() -> None:
        server = socket.socket()
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", port))
        server.listen(1)
        server.settimeout(5)
        conn, _ = server.accept()
        try:
            buf = b""
            while b"\r\n\r\n" not in buf:
                buf += conn.recv(4096)
            key = ""
            for line in buf.decode("latin1").split("\r\n"):
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            digest = hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
            accept = base64.b64encode(digest).decode("ascii")
            conn.sendall(
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n".encode("ascii")
            )
            seen.append(_ws_read(conn))
            _ws_send(conn, 0x1, json.dumps({"t": "welcome", "token": "tok"}).encode())
            seen.append(_ws_read(conn))
            seen.append(_ws_read(conn))
            _ws_send(conn, 0x1, json.dumps({
                "t": "tts_start", "id": "s1", "rate": 16000, "channels": 1, "fmt": "s16le",
            }).encode())
            _ws_send(conn, 0x2, b"\x01\x00")
            _ws_send(conn, 0x1, json.dumps({"t": "tts_end", "id": "s1"}).encode())
            ready.set()
            conn.settimeout(3)
            try:
                while conn.recv(64):
                    pass
            except OSError:
                pass
        finally:
            conn.close()
            server.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    link = JarvisUplink(f"127.0.0.1:{port}", identity=Identity(home))
    try:
        _wait(lambda: link.ready, 4, "сервер не принял колонку")
        if link.identity.token() != "tok":
            raise AssertionError("токен не сохранён")
        link.open_turn({"turn": "t9", "word": "jarvis", "rate": 16000})
        link.write_pcm(b"\x02\x00")
        _wait(ready.is_set, 4, "ход не дошёл до сервера")
        kinds = []
        end = time.monotonic() + 2
        while time.monotonic() < end and kinds != ["play", "pcm", "eos"]:
            try:
                kinds.append(link.events.get(timeout=0.2).get("type"))
            except queue.Empty:
                pass
        if kinds != ["play", "pcm", "eos"]:
            raise AssertionError(kinds)
        hello = json.loads(seen[0])
        turn = json.loads(seen[1])
        if hello.get("t") != "hello" or hello.get("proto") != 1:
            raise AssertionError(hello)
        if turn.get("t") != "turn_start" or turn.get("wake_word") != "jarvis":
            raise AssertionError(turn)
        if seen[2] != b"\x02\x00":
            raise AssertionError(seen[2])
    finally:
        link.stop()
        thread.join(timeout=3)


def _ws_read(conn: socket.socket) -> bytes:
    import struct

    def pull(n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise OSError("кадр оборван")
            buf += chunk
        return bytes(buf)

    first, second = pull(2)
    length = second & 0x7F
    if length == 126:
        length = struct.unpack("!H", pull(2))[0]
    mask = pull(4) if second & 0x80 else b""
    payload = pull(length)
    if mask:
        payload = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
    return payload


def _ws_send(conn: socket.socket, opcode: int, payload: bytes) -> None:
    import struct

    header = bytearray([0x80 | opcode])
    if len(payload) < 126:
        header.append(len(payload))
    else:
        header.append(126)
        header += struct.pack("!H", len(payload))
    conn.sendall(header + payload)


def main() -> int:
    test_resample()
    test_contracts()
    with tempfile.TemporaryDirectory() as raw:
        test_state(Path(raw))
    with tempfile.TemporaryDirectory() as raw:
        test_inbox(Path(raw))
    with tempfile.TemporaryDirectory() as raw:
        test_jarvis(Path(raw))
    with tempfile.TemporaryDirectory() as raw:
        test_audio(Path(raw))
    with tempfile.TemporaryDirectory() as raw:
        test_rollback(Path(raw))
    print("сходится")
    return 0
