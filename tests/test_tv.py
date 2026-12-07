"""Телевизор: клиент JSON-RPC Kodi, монитор, дополнения, приглушение, оверлей,
команды сервера, пейзажи; дополнения Kodi (логика без Kodi)."""
import http.server
import importlib.util
import json
import os
import socket
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "speaker"))

from jarvis_speaker import config  # noqa: E402
from jarvis_speaker.kodi_rpc import KodiError, KodiRPC  # noqa: E402
from jarvis_speaker.tv import TV, addon_version, display_status, fmt_home, package_addons_dir  # noqa: E402

ADDONS = Path(HERE).parent / "speaker" / "install" / "tv" / "kodi" / "addons"


# ---------------------------------------------------------------- поддельный Kodi

class FakeKodi:
    """TCP JSON-RPC как у Kodi: объекты подряд без разделителей, ответы кусками."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        self.calls = []
        self.notes = []
        self.volume = 80
        self.addons = {"service.jarvis": False, "screensaver.jarvis": False,
                       "inputstream.adaptive": False, "resource.language.ru_ru": True}
        self.settings = {"audiooutput.audiodevice": "ALSA:@:CARD=Headphones", "locale.language": "resource.language.en_gb"}
        self.player = None
        self.conns = []
        self.split = True
        self.wlock = threading.Lock()                # Kodi не перемешивает ответы в потоке
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        for c in self.conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
                c.close()
            except OSError:
                pass
        self.sock.close()

    def _accept(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            self.conns.append(c)
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def push(self, c, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        with self.wlock:
            try:
                if self.split and len(data) > 6:
                    # куски по границе внутри UTF-8: клиент обязан это пережить
                    c.sendall(data[:5])
                    time.sleep(0.01)
                    c.sendall(data[5:])
                else:
                    c.sendall(data)
            except OSError:
                pass

    def notify_all(self, method, params):
        for c in list(self.conns):
            self.push(c, {"jsonrpc": "2.0", "method": method, "params": params})

    def _serve(self, c):
        dec = json.JSONDecoder()
        buf = ""
        while True:
            try:
                b = c.recv(65536)
            except OSError:
                return
            if not b:
                return
            buf += b.decode()
            while buf.strip():
                buf = buf.lstrip()
                try:
                    obj, end = dec.raw_decode(buf)
                except ValueError:
                    break
                buf = buf[end:]
                self._handle(c, obj)

    def _handle(self, c, m):
        method, p, rid = m.get("method"), m.get("params") or {}, m.get("id")
        self.calls.append((method, p))
        res, err = None, None
        if method == "Application.GetProperties":
            res = {"version": {"major": 20, "minor": 5}, "volume": self.volume, "muted": False}
        elif method == "Addons.GetAddonDetails":
            aid = p["addonid"]
            if aid in self.addons:
                res = {"addon": {"addonid": aid, "enabled": self.addons[aid], "version": "1.0.0"}}
            else:
                err = {"code": -32602, "message": "Invalid params."}
        elif method == "Addons.SetAddonEnabled":
            self.addons[p["addonid"]] = p["enabled"]
            res = "OK"
        elif method == "Settings.SetSettingValue":
            self.settings[p["setting"]] = p["value"]
            res = True
        elif method == "Settings.GetSettingValue":
            res = {"value": self.settings.get(p["setting"], "")}
        elif method == "Settings.GetSettings":
            res = {"settings": [{"id": "audiooutput.audiodevice", "options": [
                {"label": "Headphones", "value": "ALSA:@:CARD=Headphones"},
                {"label": "vc4-hdmi-0", "value": "ALSA:hdmi:CARD=vc4hdmi0,DEV=0"}]}]}
        elif method == "Player.GetActivePlayers":
            res = [{"playerid": 1, "type": "video"}] if self.player else []
        elif method == "Player.GetProperties":
            res = {"speed": self.player["speed"] if self.player else 0, "type": "video",
                   "time": {"hours": 0, "minutes": 1, "seconds": 2},
                   "totaltime": {"hours": 2, "minutes": 49, "seconds": 0}, "percentage": 1.0}
        elif method == "Player.GetItem":
            res = {"item": {"type": "movie", "title": "Интерстеллар", "id": 7, "year": 2014,
                            "file": "/media/i.mkv", "label": "Интерстеллар"}}
        elif method == "Player.Open":
            self.player = {"speed": 1}
            res = "OK"
            threading.Timer(0.05, self.notify_all, ["Player.OnPlay", {"data": {}, "sender": "xbmc"}]).start()
        elif method == "Player.Stop":
            self.player = None
            res = "OK"
            threading.Timer(0.02, self.notify_all, ["Player.OnStop", {"data": {}, "sender": "xbmc"}]).start()
        elif method == "Application.SetVolume":
            self.volume = int(p["volume"])
            res = self.volume
            threading.Timer(0.02, self.notify_all, ["Application.OnVolumeChanged",
                                                    {"data": {"volume": self.volume, "muted": False},
                                                     "sender": "xbmc"}]).start()
        elif method == "XBMC.GetInfoBooleans":
            res = {"System.ScreenSaverActive": False}
        elif method == "JSONRPC.NotifyAll":
            self.notes.append((p.get("message"), p.get("data")))
            if p.get("message") == "ping":
                self.notify_all("Other.hello", {"sender": "service.jarvis", "data": {"version": "1.0.0"}})
            res = "OK"
        else:
            res = "OK"
        if rid is not None:
            out = {"jsonrpc": "2.0", "id": rid}
            if err:
                out["error"] = err
            else:
                out["result"] = res
            self.push(c, out)


def wait(cond, t=5.0):
    end = time.time() + t
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def make_tv(kodi=None, display=True, **over):
    cfg = config.load_config.__globals__["copy"].deepcopy(config.DEFAULTS)
    d = tempfile.mkdtemp()
    drm = Path(d) / "drm"
    (drm / "card1-HDMI-A-1").mkdir(parents=True)
    (drm / "card1-HDMI-A-1" / "status").write_text("connected\n" if display else "disconnected\n")
    cfg["tv"].update(kodi_port=kodi.port if kodi else 1, drm_dir=str(drm),
                     kodi_home=str(Path(d) / "kodi"), install_addons=[], restore_s=0.3, **over)
    sent = []
    tv = TV(cfg, d, send=lambda t, **f: sent.append((t, f)))
    return tv, sent, Path(d)


# ---------------------------------------------------------------- тесты

def test_display_status():
    d = Path(tempfile.mkdtemp())
    assert display_status(str(d)) is None                    # нет DRM: не понять
    (d / "card1-HDMI-A-1").mkdir()
    (d / "card1-HDMI-A-1" / "status").write_text("disconnected\n")
    (d / "card1-HDMI-A-2").mkdir()
    (d / "card1-HDMI-A-2" / "status").write_text("disconnected\n")
    assert display_status(str(d)) is False
    (d / "card1-HDMI-A-2" / "status").write_text("connected\n")
    assert display_status(str(d)) is True


def test_rpc_stream_parsing_and_errors():
    k = FakeKodi()
    notes = []
    r = KodiRPC(port=k.port, on_notify=lambda m, p: notes.append((m, p)))
    try:
        assert r.connect()
        assert r.call("Application.GetProperties", {"properties": ["volume"]})["volume"] == 80
        # ошибка Kodi — исключение с текстом
        try:
            r.call("Addons.GetAddonDetails", {"addonid": "нет.такого"})
            raise AssertionError("ждали ошибку")
        except KodiError as e:
            assert "Invalid params" in str(e)
        r.call("Application.SetVolume", {"volume": 33})
        assert wait(lambda: any(m == "Application.OnVolumeChanged" for m, _ in notes))
        # обрыв: вызов не висит
        k.close()
        assert wait(lambda: not r.connected)
        try:
            r.call("JSONRPC.Version", timeout=1)
            raise AssertionError("ждали ошибку")
        except KodiError:
            pass
    finally:
        r.close()
        k.close()


def test_no_monitor_no_kodi_does_nothing():
    """Нет монитора и Kodi: модуль не падает, команды сервера получают понятный отказ."""
    tv, sent, _ = make_tv(None, display=False)
    tv.start()
    try:
        assert wait(lambda: tv.display is False)
        tv.on_state("wake")
        tv.on_state("ready")
        tv.handle({"t": "tv", "id": "q1", "op": "rpc", "method": "Player.Stop", "params": {}})
        assert wait(lambda: any(t == "tv_reply" for t, _ in sent))
        r = [f for t, f in sent if t == "tv_reply"][0]
        assert r["ok"] is False and "не подключён телевизор" in r["error"]
        st = tv.describe()
        assert st["kodi"] in ("absent", "stopped") and st["display"] is False and not st["ducked"]
    finally:
        tv.stop()


def test_disabled_in_config():
    tv, sent, _ = make_tv(None, enabled=False)
    tv.start()
    assert tv._thread is None
    tv.handle({"id": "x", "op": "status"})
    assert sent and sent[0][1]["ok"] is False
    # имитация без железа: по умолчанию ТВ выключен (не трогает чужой Kodi на машине разработчика)
    cfg = config.load_config.__globals__["copy"].deepcopy(config.DEFAULTS)
    assert TV(cfg, tempfile.mkdtemp(), simulate=True).enabled is False


def test_provision_addons_settings_once():
    k = FakeKodi()
    tv, sent, d = make_tv(k)
    try:
        tv.start()
        assert wait(lambda: tv.kodi == "running" and tv.addon == "1.0.0", 8)
        # дополнения скопированы в ~/.kodi/addons и включены, inputstream.adaptive тоже
        for a in ("service.jarvis", "screensaver.jarvis"):
            assert addon_version(d / "kodi" / "addons" / a) == addon_version(ADDONS / a)
            assert k.addons[a] is True
        assert k.addons["inputstream.adaptive"] is True
        assert k.settings["screensaver.mode"] == "screensaver.jarvis"
        assert k.settings["locale.language"] == "resource.language.ru_ru"
        assert k.settings["audiooutput.audiodevice"] == "ALSA:hdmi:CARD=vc4hdmi0,DEV=0"   # не динамик колонки
        assert any(t == "event" and f.get("name") == "tv" and f["data"]["kodi"] == "running" for t, f in sent)
        # человек поменял заставку — колонка не возвращает своё при переподключении
        k.settings["screensaver.mode"] = "screensaver.xbmc.builtin.dim"
        tv.rpc.close()
        assert wait(lambda: tv.kodi == "stopped")
        assert wait(lambda: tv.kodi == "running", 8)
        time.sleep(0.3)
        assert k.settings["screensaver.mode"] == "screensaver.xbmc.builtin.dim"
    finally:
        tv.stop()
        k.close()


def test_sync_addons_updates_only_changed():
    tv, _, d = make_tv(None)
    src = d / "src"
    (src / "service.jarvis").mkdir(parents=True)
    (src / "service.jarvis" / "addon.xml").write_text('<addon id="service.jarvis" version="1.0.0"/>')
    (src / "other.addon").mkdir()
    (src / "other.addon" / "addon.xml").write_text('<addon id="other.addon" version="1"/>')
    tv.addons_src = src
    assert tv.sync_addons() == ["service.jarvis"]
    assert tv.sync_addons() == []                            # та же версия — не трогаем
    (src / "service.jarvis" / "addon.xml").write_text('<addon id="service.jarvis" version="1.0.1"/>')
    assert tv.sync_addons() == ["service.jarvis"]
    assert not (d / "kodi" / "addons" / "other.addon").exists()   # чужие не копируем
    assert package_addons_dir().is_dir()


def test_duck_and_restore_with_volume_change():
    k = FakeKodi()
    tv, sent, _ = make_tv(k)
    try:
        tv.start()
        assert wait(lambda: tv.kodi == "running" and tv.addon, 8)
        tv.handle({"id": "p", "op": "rpc", "method": "Player.Open", "params": {"item": {"movieid": 7}}})
        assert wait(lambda: tv.player and tv.player["state"] == "playing")
        assert tv.player["title"] == "Интерстеллар" and tv.player["media"] == "movie"
        tv.on_state("wake")
        assert wait(lambda: k.volume == 20 and tv.ducked)    # 80% * 0.25
        assert tv.volume == 80
        # оверлей: состояние ушло дополнению
        assert wait(lambda: ("overlay", {"state": "wake"}) in k.notes)
        tv.on_heard("сделай погромче")
        assert wait(lambda: ("overlay", {"heard": "сделай погромче"}) in k.notes)
        # «громче» во время разговора: звук остаётся тихим, вернётся к новому значению
        tv.handle({"id": "v", "op": "volume", "delta": 10})
        assert wait(lambda: any(f.get("id") == "v" for t, f in sent if t == "tv_reply"))
        assert tv.volume == 90 and k.volume == 22
        tv.on_state("speak")
        tv.on_reply("Готово.", True)
        tv.on_state("ready")
        assert wait(lambda: k.volume == 90, 3)
        assert not tv.ducked
        assert ("overlay", {"state": "ready"}) in k.notes
        assert ("toast", {"text": "Громкость телевизора 90%"}) in k.notes
        # продолжение разговора: ready -> listen быстро — без лишнего «вверх-вниз»
        tv.on_state("wake")
        assert wait(lambda: k.volume == 22 and tv.ducked)
        n = len([c for c in k.calls if c[0] == "Application.SetVolume"])
        tv.on_state("ready")
        time.sleep(0.1)
        tv.on_state("listen")
        time.sleep(0.5)
        assert len([c for c in k.calls if c[0] == "Application.SetVolume"]) == n and tv.ducked
        # громкость поменяли пультом посреди разговора: её и оставляем
        k.calls.clear()
        tv.rpc.call("Application.SetVolume", {"volume": 50})   # как будто пульт
        assert wait(lambda: not tv.ducked and tv.volume == 50)
        tv.on_state("ready")
        time.sleep(0.6)
        assert k.volume == 50
        # на паузе не приглушаем
        k.player["speed"] = 0
        tv.player["state"] = "paused"
        tv.on_state("wake")
        time.sleep(0.4)
        assert not tv.ducked and k.volume == 50
    finally:
        tv.stop()
        k.close()


def test_ops_notify_power_and_bad_input():
    k = FakeKodi()
    tv, sent, _ = make_tv(k)
    try:
        tv.start()
        assert wait(lambda: tv.kodi == "running" and tv.addon, 8)
        tv.handle({"id": "1", "op": "notify", "message": "list", "data": {"title": "Нашёл", "items": ["a", "b"]}})
        tv.handle({"id": "2", "op": "power", "on": False})
        tv.handle({"id": "3", "op": "notify", "message": "rm -rf", "data": {}})
        tv.handle({"id": "4", "op": "rpc", "method": "../etc", "params": {}})
        tv.handle({"id": "5", "op": "status"})
        assert wait(lambda: len([1 for t, _ in sent if t == "tv_reply"]) >= 5)
        rep = {f["id"]: f for t, f in sent if t == "tv_reply"}
        assert rep["1"]["ok"] and rep["2"]["ok"] and not rep["3"]["ok"] and not rep["4"]["ok"]
        assert rep["5"]["result"]["kodi"] == "running"
        assert wait(lambda: ("list", {"title": "Нашёл", "items": ["a", "b"]}) in k.notes)
        assert wait(lambda: ("builtin", {"cmd": "CECStandby"}) in k.notes)
    finally:
        tv.stop()
        k.close()


def test_info_file_for_screensaver():
    tv, _, d = make_tv(None)
    tv._write_info({"home": {"text": fmt_home({"t": 23.44, "rh": 41.2, "co2": 640}), "ts": 1}})
    tv._on_server_info({"weather": {"text": "+5° · облачно"}})
    info = json.loads((d / "tv" / "info.json").read_text())
    assert info["home"]["text"] == "Дома 23,4° · 41% · CO₂ 640"
    assert info["weather"]["text"] == "+5° · облачно"
    assert fmt_home({"co2": 900}) == "Дома CO₂ 900" and fmt_home({}) is None


def test_landscapes_sync_with_token():
    files = {"bing_20261029.jpg": b"\xff\xd8" + b"1" * 1000, "own_cat.png": b"\x89PNG" + b"2" * 500}
    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization"), self.headers.get("X-Jarvis-Speaker")))
            if self.headers.get("Authorization") != "Bearer T":
                self.send_response(401)
                self.end_headers()
                return
            name = self.path.rsplit("/", 1)[-1]
            if name == "index.json":
                body = json.dumps([{"file": n, "size": len(b), "caption": "Подпись " + n}
                                   for n, b in files.items()] + [{"file": "../evil.jpg"}]).encode()
            elif name in files:
                body = files[name]
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    tv, _, d = make_tv(None)
    base = f"http://127.0.0.1:{srv.server_address[1]}/tv/landscapes"
    try:
        folder = d / "tv" / "landscapes"
        folder.mkdir(parents=True)
        (folder / "old.jpg").write_bytes(b"x")              # с сервера пропал — удалить
        tv._sync_landscapes(base, {"Authorization": "Bearer T", "X-Jarvis-Speaker": "sid"}, rev=3)
        names = sorted(p.name for p in folder.iterdir())
        assert names == ["bing_20261029.jpg", "index.json", "own_cat.png"]
        assert (folder / "own_cat.png").read_bytes() == files["own_cat.png"]
        idx = json.loads((folder / "index.json").read_text())
        assert {x["file"]: x["caption"] for x in idx}["own_cat.png"] == "Подпись own_cat.png"
        assert tv._prov["landscapes_rev"] == 3
        n = len(seen)
        tv._sync_landscapes(base, {"Authorization": "Bearer T"}, rev=3)    # всё уже есть
        assert len(seen) == n + 1                                         # только index.json
        # без токена — ничего не ломается и не удаляется
        tv._sync_landscapes(base, {}, rev=4)
        assert (folder / "own_cat.png").exists()
    finally:
        srv.shutdown()


# ---------------------------------------------------------------- колонка целиком

class FakeLink:
    def __init__(self):
        self.json = []
        self.server = None

    def send_json(self, t, **f):
        self.json.append({"t": t, **f})
        return True

    def send_binary(self, b):
        return True

    def stop(self):
        pass


def test_app_with_tv():
    """Колонка с ТВ: состояние — на экран, команды сервера — в Kodi, ответы — серверу."""
    os.environ.setdefault("JARVIS_STATE_DIR", tempfile.mkdtemp())
    from jarvis_speaker.app import App
    k = FakeKodi()
    cfg, _ = config.load_config()
    cfg["wake"]["engine"] = "stub"
    cfg["speaker"]["name"] = "tv-test"
    d = Path(tempfile.mkdtemp())
    (d / "card1-HDMI-A-1").mkdir()
    (d / "card1-HDMI-A-1" / "status").write_text("connected\n")
    cfg["tv"].update(enabled=True, kodi_port=k.port, drm_dir=str(d), kodi_home=str(d / "kodi"),
                     install_addons=[], sim_display=True)
    app = App(cfg, simulate=True, no_leds=True)
    app.link = FakeLink()
    assert app.link is not None and app.tv.enabled
    try:
        app.tv.start()
        app.resolver.update(booted=True, net_up=True, link="up")
        assert wait(lambda: app.tv.addon, 8)
        hello = app._hello_extra()
        assert hello["tv"]["kodi"] == "running"
        with app._lock:
            app._start_turn("hey_jarvis")
        assert wait(lambda: ("overlay", {"state": "wake"}) in k.notes)
        app._on_json({"t": "transcript", "turn": app.turn["id"], "text": "что идёт по телевизору", "final": True})
        assert wait(lambda: ("overlay", {"heard": "что идёт по телевизору"}) in k.notes)
        # 0.10.2: ответ печатается в такт речи — не когда пришла подпись, а когда звучит
        txt1, txt2 = "Ничего не играет.", "Включить что-нибудь?"
        app._on_json({"t": "caption", "turn": app.turn["id"], "text": txt1, "first": True})
        time.sleep(0.4)
        assert not [n for n in k.notes if n[0] == "overlay" and "type" in n[1]]     # звука ещё нет
        app._on_json({"t": "tts_start", "id": "s1", "turn": app.turn["id"], "rate": 48000})
        t0 = time.monotonic()
        app.out.write(bytes(48000 * 2))                                        # 1 с первой фразы
        app._on_json({"t": "caption", "turn": app.turn["id"], "text": txt2})
        app.out.write(bytes(48000 * 2 // 2))                                   # 0,5 с второй
        app._on_json({"t": "tts_end", "id": "s1"})
        assert wait(lambda: ("overlay", {"type": txt1 + " " + txt2}) in k.notes, 4), [n[1].get("type") for n in k.notes if n[0] == "overlay"][-6:]
        typed = [(n[1]["type"]) for n in k.notes if n[0] == "overlay" and "type" in n[1]]
        assert len(typed) >= 5 and all(len(a) <= len(b) for a, b in zip(typed, typed[1:])), typed
        # первая фраза целиком — около секунды звука, вторая — после неё
        assert time.monotonic() - t0 >= 1.2
        assert any(x.startswith(txt1) and len(x) < len(txt1) + 4 for x in typed) or txt1 in typed
        app._on_json({"t": "tv", "id": "r1", "op": "rpc", "method": "Player.GetActivePlayers"})
        assert wait(lambda: any(m["t"] == "tv_reply" and m["id"] == "r1" for m in app.link.json))
        rep = [m for m in app.link.json if m["t"] == "tv_reply"][0]
        assert rep["ok"] and rep["result"] == []
        app._on_json({"t": "tv_info", "data": {"weather": {"text": "+3° · снег"},
                                                "landscapes": {"rev": 1, "path": "/tv/landscapes"}}})
        info = app.store.dir / "tv" / "info.json"
        assert wait(lambda: info.exists() and "снег" in info.read_text())
        app._end_turn()
        assert wait(lambda: ("overlay", {"state": "ready"}) in k.notes)
    finally:
        app.tv.stop()
        k.close()


# ---------------------------------------------------------------- дополнения Kodi без Kodi

def _fake_xbmc():
    xbmc = types.ModuleType("xbmc")
    xbmc.LOGINFO, xbmc.LOGWARNING, xbmc.LOGERROR = 1, 2, 3
    xbmc.log = lambda *a, **k: None
    xbmc.executeJSONRPC = lambda s: "{}"

    class Monitor:
        def __init__(self, *a, **k):
            pass

        def waitForAbort(self, t=0):
            return True
    xbmc.Monitor = Monitor

    class Player:
        def isPlaying(self):
            return False
    xbmc.Player = Player
    xbmcaddon = types.ModuleType("xbmcaddon")

    class Addon:
        def getAddonInfo(self, k):
            return {"path": str(ADDONS / "service.jarvis"), "version": "1.0.0"}[k]
    xbmcaddon.Addon = Addon
    xbmcgui = types.ModuleType("xbmcgui")

    class WindowXMLDialog:
        def __init__(self, *a, **k):
            pass
    xbmcgui.WindowXMLDialog = WindowXMLDialog
    sys.modules.update(xbmc=xbmc, xbmcaddon=xbmcaddon, xbmcgui=xbmcgui)


def _load(path, name):
    _fake_xbmc()
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_overlay_model_timings():
    svc = _load(ADDONS / "service.jarvis" / "service.py", "jarvis_service")
    now = [100.0]
    m = svc.Model(clock=lambda: now[0])
    assert not m.visible()
    m.overlay({"state": "wake"})
    m.overlay({"heard": "включи интерстеллар"})
    m.overlay({"state": "think"})
    m.overlay({"state": "speak", "reply": "Включаю"})
    m.overlay({"reply": "«Интерстеллар».", "append": True})
    p = m.props()
    assert p["state"] == "speak" and p["heard"] == "включи интерстеллар" and p["reply"] == "Включаю «Интерстеллар»."
    m.overlay({"state": "ready"})
    now[0] += 3
    m.tick()
    assert m.visible() and m.props()["state"] == "ready"      # ответ ещё читается
    now[0] += 3
    m.tick()
    assert not m.visible() and m.props()["reply"] == ""
    # продолжение разговора: новая реплика, прежний ответ виден
    m.overlay({"state": "listen"})
    assert m.props()["state"] == "listen"
    m.overlay({"state": "hide"})
    m.tick()
    assert not m.visible()
    # ошибка гаснет сама
    m.overlay({"state": "error"})
    now[0] += 3.5
    m.tick()
    assert not m.visible()
    # список и надпись живут отдельно
    m.show_list({"title": "Нашёл", "items": [f"видео {i}" for i in range(12)]})
    assert m.props()["item8"] == "видео 7" and m.props()["list"] == "1"
    m.overlay({"state": "wake"})                             # новый разговор убирает список
    m.tick()
    assert m.props()["list"] == ""
    m.show_toast({"text": "Громкость 40%"})
    now[0] += 5
    m.tick()
    assert m.props()["toast"] == ""
    assert len(svc.clip("x" * 500, 160)) == 160


def test_screensaver_helpers():
    ss = _load(ADDONS / "screensaver.jarvis" / "screensaver.py", "jarvis_saver")
    t = time.mktime((2026, 10, 29, 16, 0, 0, 0, 0, -1))
    assert ss.ru_date(t) == "четверг, 29 октября"
    d = Path(tempfile.mkdtemp())
    for i in range(3):
        (d / f"p{i}.jpg").write_bytes(b"x")
    (d / "notes.txt").write_text("x")
    (d / "index.json").write_text(json.dumps([{"file": "p1.jpg", "caption": "Лофотены"}], ensure_ascii=False))
    ss.BUILTIN = str(ADDONS / "screensaver.jarvis" / "resources" / "landscapes")
    got = ss.collect([str(d), ss.BUILTIN])
    assert dict(got)[str(d / "p1.jpg")] == "Лофотены"
    assert len(got) == 3 + 8                                  # своих мало — добавлены встроенные
    for i in range(3, 8):
        (d / f"p{i}.jpg").write_bytes(b"x")
    assert len(ss.collect([str(d), ss.BUILTIN])) == 8        # своих хватает
    now = 1_800_000_000
    assert ss.info_line({"weather": {"text": "+5°", "ts": now}, "home": {"text": "Дома 23°", "ts": now}}, now) \
        == "+5°   ·   Дома 23°"
    assert ss.info_line({"weather": {"text": "+5°", "ts": now - 4 * 3600}}, now) == ""   # устарело


def test_screensaver_smooth_zoom():
    """1.0.1: пейзаж — три слоя со сдвигом на 1/3 пикселя (Kodi ставит углы картинки в целые
    пиксели — один слой зумился ступеньками), id слоёв в XML = LAYERS, зум длится весь показ."""
    import re
    import xml.dom.minidom
    ss = _load(ADDONS / "screensaver.jarvis" / "screensaver.py", "jarvis_saver_zoom")
    assert ss.SLIDE_S >= 90
    xml_path = ADDONS / "screensaver.jarvis" / "resources" / "skins" / "Default" / "1080i" / "jarvis-screensaver.xml"
    dom = xml.dom.minidom.parse(str(xml_path))
    groups = {}
    for g in dom.getElementsByTagName("control"):
        if g.getAttribute("type") != "group":
            continue
        vis = [v for v in g.childNodes if v.nodeName == "visible"]
        m = re.fullmatch(r"String\.IsEqual\(Window\.Property\(slot\),(\w)\)", vis[0].firstChild.data) if vis else None
        if m:
            groups[m.group(1)] = g
    assert set(groups) == set(ss.LAYERS) == {"a", "b"}
    for slot, g in groups.items():
        imgs = [c for c in g.childNodes if c.nodeName == "control"]
        assert [int(c.getAttribute("id")) for c in imgs] == list(ss.LAYERS[slot])
        def val(c, tag):
            return c.getElementsByTagName(tag)[0].firstChild.data
        offs = [float(val(c, "left")) for c in imgs]
        assert offs == [float(val(c, "top")) for c in imgs]
        assert offs[0] == 0 and all(0 < b - a < 0.5 for a, b in zip(offs, offs[1:])) and offs[-1] < 1
        # непрозрачный, 1/2, 1/3 — на экране каждый слой с весом 1/3
        alphas = [int(val(c, "colordiffuse")[:2], 16) / 255 for c in imgs]
        assert abs(alphas[0] - 1) < 0.01 and abs(alphas[1] - 1 / 2) < 0.01 and abs(alphas[2] - 1 / 3) < 0.01
        zoom = [e for e in g.getElementsByTagName("effect") if e.getAttribute("type") == "zoom"][0]
        assert int(zoom.getAttribute("time")) == int((ss.SLIDE_S + ss.FADE_S) * 1000)


def test_addon_files_complete():
    """Дополнения: XML разбирается, все картинки из XML на месте, версии совпадают с тем,
    что колонка считает своей версией (sync_addons сравнивает именно их)."""
    import re
    import xml.dom.minidom
    for a in ("service.jarvis", "screensaver.jarvis"):
        root = ADDONS / a
        xml.dom.minidom.parse(str(root / "addon.xml"))
        assert addon_version(root) == {"service.jarvis": "1.0.3", "screensaver.jarvis": "1.0.1"}[a]
        media = root / "resources" / "skins" / "Default" / "media"
        for x in (root / "resources" / "skins" / "Default" / "1080i").glob("*.xml"):
            text = x.read_text("utf-8")
            xml.dom.minidom.parseString(text.encode())
            for tex in set(re.findall(r">(jarvis_[a-z0-9_]+\.png)<|\"(jarvis_[a-z0-9_]+\.png)\"", text)):
                name = tex[0] or tex[1]
                assert (media / name).exists(), f"{a}: нет {name}"
    # 1.0.1: трек своей музыки с названием и обложкой (plugin://service.jarvis/?u=…)
    sj = (ADDONS / "service.jarvis" / "addon.xml").read_text("utf-8")
    assert 'library="play.py"' in sj and (ADDONS / "service.jarvis" / "play.py").exists()
    compile((ADDONS / "service.jarvis" / "play.py").read_text("utf-8"), "play.py", "exec")
    lands = list((ADDONS / "screensaver.jarvis" / "resources" / "landscapes").glob("*.jpg"))
    assert len(lands) == 8
    for i in "0123456789":
        assert (ADDONS / "screensaver.jarvis" / "resources" / "skins" / "Default" / "media" / f"jarvis_d{i}.png").exists()


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))


# ---------------------------------------------------------------- 0.10.2: экран в такт речи

def test_virtual_leds_are_the_real_ones():
    """Виртуальные светодиоды на экране — тот же код, что у кольца колонки."""
    src = Path(__file__).resolve().parent.parent / "speaker" / "jarvis_speaker" / "ui" / "ledanim.py"
    assert (ADDONS / "service.jarvis" / "resources" / "lib" / "ledanim.py").read_bytes() == src.read_bytes()
    svc = _load(ADDONS / "service.jarvis" / "service.py", "jarvis_service2")
    assert svc.argb((255, 110, 0)) == "FFFF6E00" and svc.argb((0, 0, 0)) == "01000000"
    assert svc.argb((0, 95, 127)) == "7F00BEFF"
    xml = (ADDONS / "service.jarvis" / "resources" / "skins" / "Default" / "1080i" / "jarvis-overlay.xml").read_text()
    for i in range(1, 13):
        assert f"Window.Property(led{i})" in xml


def test_overlay_model_typing():
    svc = _load(ADDONS / "service.jarvis" / "service.py", "jarvis_service3")
    m = svc.Model(clock=lambda: 0.0)
    m.overlay({"state": "wake"})
    m.overlay({"heard": "какая погода"})
    m.overlay({"state": "think"})
    assert m.props()["heard_gone"] == "" and m.ring_state() == "think"
    m.overlay({"state": "speak"})
    assert m.props()["heard"] == "какая погода" and m.props()["heard_gone"] == ""   # звука ещё нет
    m.overlay({"type": "Сей"})
    p = m.props()
    assert p["heard_gone"] == "1" and p["reply"] == "Сей"
    m.overlay({"type": "Сейчас плюс шесть."})
    assert m.props()["reply"] == "Сейчас плюс шесть."
    m.overlay({"state": "listen"})                      # продолжение: ответ ещё виден
    m.overlay({"heard": "а завтра"})
    assert m.props()["heard_gone"] == "" and m.props()["heard"] == "а завтра"


class _FakeOut:
    """Позиция звука задаётся тестом."""

    def __init__(self):
        self.id, self.rx, self.pos = None, 0, 0

    def received(self, sid):
        return self.rx if sid == self.id else None

    def position(self, sid):
        return self.pos if sid == self.id else None

    def bytes_per_second(self):
        return 1000


def test_typist_follows_playback_not_text_arrival():
    from jarvis_speaker.tv import Typist, tail_text
    out = _FakeOut()
    t = Typist(out, cps=10, lag_s=0.0)
    t.caption("Раз два три.", first=True)              # 12 букв, звук — 2 с (2000 байт)
    assert t.tick() is None                            # потока ещё нет
    out.id = "s"
    t.stream_start("s")
    out.rx = 2000
    t.caption("Четыре.")                               # начало второй фразы — 2000-й байт
    out.rx = 3000
    t.stream_end("s")
    assert t.tick() is None                            # позиция 0: ничего не прозвучало
    out.pos = 1000
    assert t.tick() == "Раз дв"                        # половина первой фразы (6 из 12 букв)
    out.pos = 2000
    assert t.tick() == "Раз два три."
    out.pos = 2500
    assert t.tick() == "Раз два три. Четы"
    out.pos = 1500
    assert t.tick() is None                            # назад не печатается
    out.id = None                                      # доиграло
    assert t.tick() == "Раз два три. Четыре."
    assert not t.active
    # прервали — печать останавливается
    t.caption("Новый ответ.", first=True)
    t.stop()
    assert t.tick() is None and t.finish() is None
    long = " ".join(["слово"] * 100)
    s = tail_text(long, 60)
    assert s.startswith("…") and len(s) <= 61 and s.endswith("слово")


# ---------------------------------------------------------------- 0.10.3: свой шрифт подписей

def _fake_estuary(root):
    s = root / "sys" / "skin.estuary"
    (s / "xml").mkdir(parents=True)
    (s / "fonts").mkdir()
    (s / "media").mkdir()
    (s / "addon.xml").write_text('<addon id="skin.estuary" version="3.0.10"/>')
    (s / "xml" / "Font.xml").write_text('<fonts>\n\t<fontset id="Default">\n\t\t<font><name>font13</name>'
                                        '<filename>NotoSans-Regular.ttf</filename><size>30</size></font>\n'
                                        '\t</fontset>\n\t<fontset id="Arial">\n\t</fontset>\n</fonts>')
    (s / "xml" / "Home.xml").write_text("<window/>")
    (s / "fonts" / "NotoSans-Regular.ttf").write_bytes(b"x")
    return s


def test_font_skin_build_update_remove(tmp_path):
    from jarvis_speaker import tvfont
    sys_skin = _fake_estuary(tmp_path)
    kodi = tmp_path / "kodi"
    font = Path(__file__).resolve().parent.parent / "speaker" / "install" / "tv" / "fonts" / "KankinRegular.otf"
    assert tvfont.find_font("auto") == font                       # шрифт из пакета колонки
    assert tvfont.find_font("off") is None and tvfont.find_font("/нет/такого.ttf") is None
    assert tvfont.sync_skin(kodi, font, sys_skin)
    home = kodi / "addons" / "skin.estuary"
    fx = (home / "xml" / "Font.xml").read_text()
    assert fx.count("<name>jarvis_heard</name>") == 2 and fx.count("<name>jarvis_reply</name>") == 2
    assert (home / "xml" / "Home.xml").is_symlink() and (home / "media").is_symlink()
    assert (home / "fonts" / "jarvis-text.ttf").read_bytes() == font.read_bytes()   # файл не изменён
    chars = set((home / "fonts" / "jarvis-text.chars").read_text("utf-8"))
    assert {"Д", "ж", "ё", "1", '"'} <= chars and "«" not in chars and "%" not in chars
    assert not tvfont.sync_skin(kodi, font, sys_skin)             # ничего не изменилось
    other = tmp_path / "other.ttf"
    other.write_bytes(Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf").read_bytes()
                      if Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf").exists() else font.read_bytes() + b"0")
    assert tvfont.sync_skin(kodi, other, sys_skin)                # другой шрифт — собрать заново
    (sys_skin / "addon.xml").write_text('<addon id="skin.estuary" version="3.0.11"/>')
    assert tvfont.sync_skin(kodi, other, sys_skin)                # обновился Kodi — тоже
    assert tvfont.sync_skin(kodi, None, sys_skin) and not home.exists()   # font = off
    # своя копия оформления (без нашей метки) не трогается
    home.mkdir(parents=True)
    (home / "addon.xml").write_text("мой скин")
    assert not tvfont.sync_skin(kodi, font, sys_skin)
    assert not tvfont.sync_skin(kodi, None, sys_skin)
    assert (home / "addon.xml").read_text() == "мой скин"


def test_fit_font_replaces_missing_glyphs():
    svc = _load(ADDONS / "service.jarvis" / "service.py", "jarvis_service4")
    chars = set('абвгдеёжзийклмнопрстуфхцчшщъыьэюяВЗУ0123456789 .,-+"\'')
    assert svc.fit_font("Включаю «Утро» — 80%… +5°", chars) == 'Включаю "Утро" - 80 процентов... +5'
    assert svc.fit_font("1% и 3%", chars) == "1 процент и 3 процента"
    assert svc.fit_font("Ёж", set("еЕж")) == "Еж"
    assert svc.fit_font("«x»", None) == "«x»"                      # без своего шрифта — как есть
    m = svc.Model(clock=lambda: 0.0)
    m.chars = chars
    m.overlay({"state": "listen", "heard": "включи «Утро»"})
    assert m.props()["heard"] == '"включи "Утро""' and m.props()["jfont"] == "1"


def _run_watch(tmp_path, default_target, dm_active, kodi_active=False):
    """Сторож телевизора одним проходом с поддельным systemctl: что он сделал."""
    import subprocess
    drm = tmp_path / "drm" / "card1-HDMI-A-1"
    drm.mkdir(parents=True)
    (drm / "status").write_text("connected\n")
    calls = tmp_path / "calls"
    fake = tmp_path / "systemctl"
    fake.write_text(f"""#!/bin/sh
echo "$*" >> {calls}
case "$*" in
  get-default) echo {default_target} ;;
  "is-active --quiet display-manager") exit {0 if dm_active else 3} ;;
  "is-active --quiet jarvis-tv") exit {0 if kodi_active else 3} ;;
  is-failed*) exit 1 ;;
esac
exit 0
""")
    fake.chmod(0o755)
    watch = Path(HERE).parent / "speaker" / "install" / "tv" / "tv-watch.sh"
    env = dict(os.environ, JARVIS_SYSTEMCTL=str(fake), JARVIS_DRM_DIR=str(tmp_path / "drm"),
               JARVIS_TV_OFF=str(tmp_path / "off"))
    out = subprocess.run(["bash", str(watch), "once"], env=env, capture_output=True, text=True, timeout=10)
    return out.stdout, calls.read_text() if calls.exists() else ""


def test_watch_does_not_fight_linux_desktop(tmp_path):
    # Pi загружается в рабочий стол: экран у него, Kodi не запускаем, в журнале — что делать
    out, calls = _run_watch(tmp_path / "a", "graphical.target", dm_active=True)
    assert "start" not in calls and "рабочим столом" in out and "tv desktop off" in out
    # рабочий стол запустили вручную при консольной загрузке — тоже не трогаем
    out, calls = _run_watch(tmp_path / "b", "multi-user.target", dm_active=True)
    assert "start" not in calls
    # консольная загрузка, рабочего стола нет — Kodi запускается
    out, calls = _run_watch(tmp_path / "c", "multi-user.target", dm_active=False)
    assert "start --no-block jarvis-tv" in calls and "запускаю Kodi" in out
