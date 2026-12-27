"""Ядро JARVIS Laptop: сеть, кодовое слово, реплика, звук, состояние оверлея.

Работает в отдельном потоке со своим asyncio-loop. Tkinter-оверлей читает
Bridge и никогда не вызывает сеть напрямую; микрофон и звук — свои потоки.
"""
from __future__ import annotations

import asyncio
import collections
import json
import logging
import math
import random
import time
from pathlib import Path

import numpy as np

import jarvis_proto as proto

from . import __version__
from .config import State, normalize_ws_url
from .discovery import discover_broadcast
from .format import format_action
from .wake_deploy import DeployError, WakeReceiver

log = logging.getLogger("laptop.core")

FRAME_MS = 40
RATE = 16000
DEFAULT_PREROLL_MS = 1600
FOLLOWUP_PREROLL_MS = 360

ERROR_TEXT = {
    "stt_failed": "Не удалось распознать речь",
    "llm_failed": "Не удалось получить ответ",
    "tts_failed": "Не удалось озвучить ответ",
    "internal": "Внутренняя ошибка сервера",
    "stt_timeout": "Сервер не услышал речь",
    "listen_timeout": "Слишком долго ждал фразу",
    "turn_timeout": "Сервер не ответил вовремя",
    "timeout": "Сервер не ответил вовремя",
}


class Reject(Exception):
    pass


def _rms_db(frames: list[bytes]) -> float:
    if not frames:
        return -60.0
    raw = b"".join(frames)
    if len(raw) < 2:
        return -60.0
    x = np.frombuffer(raw[: len(raw) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0
    rms = float(np.sqrt(np.mean(x * x))) if len(x) else 0.0
    return max(-90.0, min(0.0, 20.0 * math.log10(max(rms, 1e-6))))


class LaptopCore:
    def __init__(self, cfg: dict, state: State, bridge, detector, player, mic,
                 ws_connect=None, discover=None):
        self.cfg = cfg
        self.state = state
        self.bridge = bridge
        self.detector = detector
        self.player = player
        self.mic = mic
        self._ws_connect = ws_connect
        self._discover = discover or discover_broadcast
        self.ws = None
        self.connected = False
        self.turn = None
        self.ring = "searching_server"
        self.ui_ring_name = "searching_server"
        self.ring_buf = collections.deque(maxlen=100)   # 4 с по 40 мс
        self.frames: asyncio.Queue | None = None
        self.loop = None
        self.stop_event = None
        self._send_lock = None
        self._stream_id = ""
        self._wake_block_until = 0.0
        self._close_task = None
        self._timeout_task = None
        self._wake_anim_task = None
        self._error_task = None
        self._tasks = []
        self._url_idx = 0
        self.last_error = ""
        self.wake_rx = WakeReceiver(cfg["state_dir"])
        self._server_listen = None

    # ================= запуск / остановка =================

    def _threadsafe(self, fn, *args):
        loop = self.loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(lambda: asyncio.create_task(self._call(fn, *args)))

    async def _call(self, fn, *args):
        try:
            await fn(*args)
        except Exception:
            log.exception("фоновая операция")

    def on_mic_frame(self, data: bytes):
        """Вызывается из потока PortAudio."""
        loop = self.loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._push_frame, data)
        except RuntimeError:
            pass

    def _push_frame(self, data: bytes):
        q = self.frames
        if q is None:
            return
        try:
            q.put_nowait(data)
        except asyncio.QueueFull:
            try:
                q.get_nowait()
                q.put_nowait(data)
            except Exception:
                pass

    def request_stop(self):
        loop = self.loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._stop_now)

    def _stop_now(self):
        if self.stop_event is not None:
            self.stop_event.set()
        self.bridge.request_quit()

    async def run(self):
        """Главная корутина (выполняется в фоновом потоке через asyncio.run)."""
        self.loop = asyncio.get_running_loop()
        self.frames = asyncio.Queue(maxsize=120)
        self.stop_event = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self.player.on_finished = lambda sid, aborted: self._threadsafe(
            self._audio_finished, sid, aborted)
        self.player.on_error = lambda text: self.bridge.update(
            error="Звук: " + text, status="Ошибка", ring="error", active=True)
        self.player.start()
        self.mic.on_frame = self.on_mic_frame
        try:
            self.mic.start()
        except Exception as e:  # noqa: BLE001
            log.exception("Микрофон не запустился")
            self.bridge.update(ring="error", status="Нет микрофона", error=str(e), active=True)
            return
        self._ui_ring("searching_server", status="Подключаюсь…", active=True,
                      heard="", reply="", action="", error="")
        self._tasks = [
            asyncio.create_task(self._pump_frames(), name="frames"),
            asyncio.create_task(self._ws_loop(), name="ws"),
            asyncio.create_task(self._watch_files(), name="watch"),
        ]
        try:
            await self.stop_event.wait()
        finally:
            for t in self._tasks:
                if not t.done():
                    t.cancel()
            try:
                await asyncio.gather(*self._tasks, return_exceptions=True)
            except Exception:
                pass
            t = self.turn
            if t is not None and self.ws is not None and self.connected:
                try:
                    await self._send_json("turn_cancel", turn=t["id"], reason="shutdown")
                except Exception:
                    pass
            self.turn = None
            try:
                self.mic.stop()
            except Exception:
                pass
            try:
                self.player.stop()
            except Exception:
                pass

    async def _watch_files(self):
        root = Path(self.cfg["state_dir"])
        stop_file = root / "STOP"
        wake_file = root / "wake.request"
        while not self.stop_event.is_set():
            await asyncio.sleep(0.35)
            if self.bridge.quit:
                self._stop_now()
                return
            if stop_file.exists():
                try:
                    stop_file.unlink()
                except OSError:
                    pass
                log.info("Получен STOP — выключаюсь")
                self._stop_now()
                return
            if wake_file.exists():
                try:
                    wake_file.unlink()
                except OSError:
                    pass
                if self.connected and self.turn is None:
                    log.info("Ручное пробуждение из файла WAKE")
                    await self._begin_turn("panel", 0.0, manual=True)

    # ================= UI / состояние =================

    def _ui_ring(self, name: str, **kw):
        if name != self.ui_ring_name:
            self.ui_ring_name = name
            if self.connected:
                asyncio.create_task(self._send_state(name))
        self.ring = name
        self.bridge.update(ring=name, **kw)

    async def _send_state(self, name: str):
        await self._send_json("state", state=name, since=int(time.time()))

    def _ui_ready(self, brief: bool = True):
        self._ui_ring("ready", status="На связи" if brief else "Готов", active=bool(brief),
                      heard="", reply="", action="", error="")

    def _cancel_task(self, attr: str):
        t = getattr(self, attr, None)
        setattr(self, attr, None)
        if t is not None and not t.done():
            try:
                cur = asyncio.current_task()
            except RuntimeError:
                cur = None
            if t is not cur:
                t.cancel()

    def _new_turn(self, tid: str, wake_word: str, streaming: bool = True,
                  follow_up: bool = False) -> dict:
        self._cancel_task("_close_task")
        self._cancel_task("_timeout_task")
        self._cancel_task("_error_task")
        t = {
            "id": tid, "wake_word": wake_word, "streaming": streaming,
            "preparing": False, "pre_extra": [], "follow_up": follow_up,
            "opened": time.monotonic(), "got_audio": False, "server_ended": False,
            "tts_id": None, "follow_up_id": None, "follow_up_s": 0.0,
            "heard": "", "reply": "", "action": "", "last_audio": 0.0,
        }
        self.turn = t
        return t

    def _end_turn(self):
        if self.turn is None:
            return
        self._cancel_task("_close_task")
        self._cancel_task("_timeout_task")
        self._cancel_task("_wake_anim_task")
        self.turn = None
        self._stream_id = ""
        self._wake_block_until = time.monotonic() + 0.9
        try:
            self.detector.reset()
        except Exception:
            pass
        self.bridge.update(ring="ready", status="Готов", active=False,
                           heard="", reply="", action="", error="")
        self.ring = "ready"
        self.ui_ring_name = "ready"
        if self.connected:
            asyncio.create_task(self._send_state("ready"))

    def _schedule_close(self, turn: dict, delay: float):
        self._cancel_task("_close_task")

        async def later():
            await asyncio.sleep(max(0.0, delay))
            if self.turn is turn:
                self._end_turn()

        self._close_task = asyncio.create_task(later())

    def _fail(self, code: str, message: str = ""):
        self._cancel_task("_close_task")
        self._cancel_task("_timeout_task")
        self._cancel_task("_wake_anim_task")
        self.turn = None
        self._stream_id = ""
        text = ERROR_TEXT.get(code) or message or "Ошибка"
        if message and code in ERROR_TEXT and message not in text and len(message) < 120:
            log.warning("Ошибка сервера %s: %s", code, message)
        self._ui_ring("error", status="Ошибка", active=True, error=text)
        try:
            self.detector.reset()
        except Exception:
            pass

        async def later():
            await asyncio.sleep(2.8)
            if self.turn is None:
                self._wake_block_until = time.monotonic() + 0.8
                self.bridge.update(ring="ready", status="Готов", active=False,
                                   heard="", reply="", action="", error="")
                self.ring = "ready"
                self.ui_ring_name = "ready"

        self._error_task = asyncio.create_task(later())

    # ================= отправка =================

    async def _send_json(self, t: str, **fields) -> bool:
        ws = self.ws
        if ws is None:
            return False
        data = proto.dumps(t, **fields)
        try:
            async with self._send_lock:
                await ws.send(data)
            return True
        except Exception:  # noqa: BLE001
            return False

    async def _send_binary(self, data: bytes) -> bool:
        ws = self.ws
        if ws is None:
            return False
        try:
            async with self._send_lock:
                await ws.send(data)
            return True
        except Exception:  # noqa: BLE001
            return False

    # ================= сеть =================

    def _candidates(self) -> list[str]:
        out = []
        last = normalize_ws_url(self.state.last_url)
        if last:
            out.append(last)
        for u in self.cfg.get("urls") or []:
            nu = normalize_ws_url(u)
            if nu and nu not in out:
                out.append(nu)
        return out

    def _next_url(self) -> str | None:
        cands = self._candidates()
        if self.cfg.get("discover", True):
            try:
                found = self._discover(1.0)
            except Exception:
                found = ""
            if found and found not in cands:
                cands.append(found)
        if not cands:
            return None
        url = cands[self._url_idx % len(cands)]
        self._url_idx += 1
        return url

    async def _ws_loop(self):
        delay = 1.0
        cap = float((self.cfg.get("link") or {}).get("reconnect_max_s", 15.0) or 15.0)
        while not self.stop_event.is_set():
            url = await asyncio.to_thread(self._next_url)
            if url is None:
                self._ui_ring("searching_server", status="Нет адреса сервера", active=True,
                              error="Укажите server_urls в config.toml")
                await asyncio.sleep(min(cap, 5.0))
                continue
            self._ui_ring("searching_server", status="Подключаюсь…", active=True,
                          heard="", reply="", action="", error="")
            reached = False
            try:
                reached = await self._session(url)
            except Reject as e:
                log.warning("Сервер отклонил ноутбук: %s", e)
                if str(e) == "bad_token":
                    self.state.clear_token()
                    delay = 1.0
                else:
                    delay = 5.0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.last_error = str(e)
                log.info("Соединение с %s не удалось: %s", url, e)
            finally:
                self.connected = False
                self.ws = None
                self._stream_id = ""
            if self.stop_event.is_set():
                break
            if self.turn is not None:
                self._cancel_task("_close_task")
                self._cancel_task("_timeout_task")
                self._cancel_task("_wake_anim_task")
                self.turn = None
                try:
                    self.detector.reset()
                except Exception:
                    pass
            self._ui_ring("searching_server", status="Нет связи с сервером…", active=True,
                          heard="", reply="", action="", error="")
            if reached:
                delay = 1.0
            wait = delay * (1 + random.uniform(0, 0.2))
            try:
                await asyncio.wait_for(self.stop_event.wait(), wait)
                break
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 2, cap)

    async def _session(self, url: str) -> bool:
        if self._ws_connect is None:
            from websockets.asyncio.client import connect
            connect = connect
        else:
            connect = self._ws_connect
        timeout = float((self.cfg.get("link") or {}).get("open_timeout_s", 5.0) or 5.0)
        log.info("Подключаюсь к %s", url)
        self.current_url = url
        async with connect(url, open_timeout=timeout, close_timeout=2,
                           max_size=8 * 2 ** 20, ping_interval=10, ping_timeout=5) as ws:
            self.ws = ws
            det = self.detector
            hello = {
                "proto": proto.PROTO, "speaker_id": self.state.speaker_id,
                "name": self.cfg.get("name") or "laptop", "version": __version__,
                "volume": float(self.cfg.get("volume", 0.5) or 0.5),
                "board": "laptop",
                "wake_set": getattr(det, "deployed", None),
                "wake_words": list(getattr(det, "words", []) or []),
                "caps": {
                    "mic_rate": RATE, "spk_rate": proto.TTS_RATE,
                    "volume": "speaker", "volume_scale": "log25",
                    "caption": 1, "wake_confirm": 0, "leds": 0,
                    "board": "laptop",
                    "wake": getattr(det, "caps", "openwakeword:jarvis"),
                    "wake_deploy": 1,   # принимает модели со стенда обучения
                    "wake_pull": 1,     # при подключении забрать свежий набор
                },
            }
            token = self.state.token
            if token:
                hello["token"] = token
            ok = await self._send_json("hello", **hello)
            if not ok:
                return False
            got_any = False
            deadline = self.loop.time() + 10.0
            while not self.stop_event.is_set():
                try:
                    if got_any:
                        raw = await ws.recv()
                    else:
                        left = max(0.1, deadline - self.loop.time())
                        raw = await asyncio.wait_for(ws.recv(), left)
                except asyncio.TimeoutError:
                    raise TimeoutError("нет ответа на hello")
                except Exception as e:  # noqa: BLE001
                    if self.stop_event.is_set():
                        return False
                    log.info("Связь закрыта: %s", e)
                    return False
                if isinstance(raw, bytes):
                    if self.connected:
                        await self._on_binary(raw)
                    continue
                try:
                    m = proto.loads(raw)
                except ValueError:
                    continue
                t = m.get("t")
                if t in ("welcome", "pending", "reject"):
                    got_any = True
                if t == "reject":
                    raise Reject(m.get("reason", "?"))
                await self._on_json(m)
        return False

    def _hello_volume(self):
        try:
            self.player.set_volume(float(self.cfg.get("volume", 0.5)))
        except Exception:
            pass

    async def _on_json(self, m: dict):
        t = m.get("t")
        if t == "welcome":
            token = m.get("token")
            if token:
                self.state.set_token(token)
                log.info("Получен токен сопряжения")
            self.state.set_last_url(self.ws_url_now())
            self.connected = True
            self.current_url = self.ws_url_now()
            conf = m.get("config") or {}
            self._server_listen = conf.get("listen")
            try:
                self.detector.apply_server(conf.get("listen"))
            except Exception:
                pass
            if isinstance(conf.get("volume"), (int, float)):
                self.cfg["volume"] = float(conf["volume"])
                self.player.set_volume(self.cfg["volume"])
            log.info("Сервер на связи: %s", m.get("server_version", "?"))
            self.bridge.update(hint="")
            self._ui_ready(brief=True)
            asyncio.create_task(self._brief_ready())
        elif t == "pending":
            self.connected = False
            self.ring = "pending_approval"
            self.ui_ring_name = "pending_approval"
            self.bridge.update(
                ring="pending_approval", status="Жду одобрения", active=True, heard="", reply="",
                action="", error="",
                hint=f"Панель сервера → Колонки → Одобрить «{self.cfg.get('name') or 'laptop'}»",
            )
        elif t == "wake_file":
            try:
                self.wake_rx.on_file(m)
            except (DeployError, ValueError) as e:
                log.warning("Файл модели не принят: %s", e)
        elif t == "wake_apply":
            await self._on_wake_apply(m)
        elif t == "wake_reset":
            await self._on_wake_reset(m)
        elif not self.connected:
            return
        elif t == "turn_stop":
            turn = self.turn
            if turn and m.get("turn") in (None, turn["id"]):
                turn["streaming"] = False
                if not turn["reply"]:
                    self._ui_ring("think", status="Думаю…")
        elif t == "transcript":
            turn = self.turn
            text = str(m.get("text") or "").strip()
            if turn and m.get("turn") in (None, turn["id"]):
                turn["heard"] = text
                final = bool(m.get("final", True))
                if final:
                    turn["streaming"] = False
                    if text:
                        self._ui_ring("think", status="Думаю…", heard=text)
                elif text:
                    self.bridge.update(heard=text)
        elif t == "caption":
            self._on_caption(m)
        elif t == "phase":
            turn = self.turn
            ph = str(m.get("phase") or "")
            if turn and m.get("turn") in (None, "-", turn["id"]):
                if ph in ("stt", "llm", "think"):
                    if not turn["reply"]:
                        self._ui_ring("think", status="Думаю…")
                elif ph in ("speak", "tts"):
                    self._ui_ring("speak", status="Отвечаю…")
        elif t == "tts_start":
            self._on_tts_start(m)
        elif t == "tts_end":
            self._on_tts_end(m)
        elif t == "turn_end":
            turn = self.turn
            if turn and m.get("turn") == turn["id"]:
                turn["streaming"] = False
                turn["server_ended"] = True
                if m.get("reason") == "no_wake" and not turn["reply"]:
                    turn["heard"] = ""
                    self.bridge.update(error="Сервер не подтвердил кодовое слово")
                if not turn["got_audio"] and not self.player.is_busy():
                    self._ui_ring("ready", status="Готов", active=True)
                    self._schedule_close(turn, 1.2)
                elif not self.player.is_busy():
                    self._ui_ring("ready", status="Готов", active=True)
                    self._schedule_close(turn, 1.5)
        elif t == "error":
            turn = self.turn
            if turn is None or m.get("turn") in (None, turn["id"]):
                self._fail(str(m.get("code") or "error"), str(m.get("message") or ""))
        elif t == "config_update":
            self._on_config(m.get("set") or {})
        elif t == "command":
            if m.get("name") == "wake" and self.turn is None:
                asyncio.create_task(self._begin_manual())
        # state, wake_ok, play_sound, led, tv и прочее ноутбуку не нужны

    def ws_url_now(self) -> str:
        try:
            return self.current_url
        except AttributeError:
            return ""

    async def _brief_ready(self):
        await asyncio.sleep(1.6)
        if self.turn is None and self.connected and self.ring == "ready":
            self.bridge.update(active=False, status="Готов")

    def _make_detector(self):
        from .wake import WakeDetector
        return WakeDetector(self.cfg.get("wake"), state_dir=self.cfg.get("state_dir"))

    async def _on_wake_apply(self, m: dict):
        """Новый обученный набор со стенда: принять, загрузить, ответить серверу."""
        dep = str(m.get("deploy") or "")
        try:
            self.wake_rx.apply(m)
        except (DeployError, OSError, ValueError) as e:
            self.wake_rx.rollback()
            log.error("Набор моделей не применён: %s", e)
            await self._send_json("event", name="wake_models",
                                  data={"ok": False, "deploy": dep, "error": str(e)})
            return
        try:
            det = await asyncio.to_thread(self._make_detector)
        except Exception as e:  # noqa: BLE001
            self.wake_rx.rollback()
            log.exception("Новые модели не загрузились")
            await self._send_json("event", name="wake_models",
                                  data={"ok": False, "deploy": dep, "error": f"не загрузились: {e}"})
            return
        if self._server_listen:
            try:
                det.apply_server(self._server_listen)
            except Exception:
                pass
        self.detector = det
        log.info("Модели со стенда установлены: %s", getattr(det, "deployed", None))
        await self._send_json("event", name="wake_models", data={
            "ok": True, "deploy": dep, "words": list(getattr(det, "words", []) or []),
            "set": getattr(det, "deployed", None), "caps": getattr(det, "caps", "openwakeword"),
        })

    async def _on_wake_reset(self, m: dict):
        """Вернуть локальную модель колонок (hearing/models/jarvis.onnx)."""
        self.wake_rx.reset()
        try:
            det = await asyncio.to_thread(self._make_detector)
        except Exception as e:  # noqa: BLE001
            log.exception("Локальная модель не загрузилась")
            await self._send_json("event", name="wake_models",
                                  data={"ok": False, "deploy": "", "error": str(e)})
            return
        if self._server_listen:
            try:
                det.apply_server(self._server_listen)
            except Exception:
                pass
        self.detector = det
        log.info("Модели со стенда убраны, слушаю %s", ", ".join(getattr(det, "words", []) or []))
        await self._send_json("event", name="wake_models", data={
            "ok": True, "deploy": "", "words": list(getattr(det, "words", []) or []),
            "set": None, "caps": getattr(det, "caps", "openwakeword"),
        })

    def _on_config(self, s: dict):
        if not isinstance(s, dict):
            return
        if "listen" in s:
            try:
                self.detector.apply_server(s.get("listen"))
            except Exception:
                pass
        if isinstance(s.get("volume"), (int, float)):
            try:
                self.cfg["volume"] = float(s["volume"])
                self.player.set_volume(self.cfg["volume"])
            except Exception:
                pass

    def _on_caption(self, m: dict):
        turn = self.turn
        if turn is None:
            return
        if m.get("turn") and m["turn"] != turn["id"]:
            return
        changed = False
        text = str(m.get("text") or "").strip()
        if text:
            if m.get("first"):
                turn["reply"] = ""
            turn["reply"] = (turn["reply"] + " " + text).strip() if turn["reply"] else text
            changed = True
        if m.get("final") and m.get("reply"):
            turn["reply"] = str(m["reply"]).strip()
            changed = True
        if m.get("action"):
            turn["action"] = format_action(m["action"])
            changed = True
        if changed:
            ui = {"reply": turn["reply"], "action": turn["action"]}
            if m.get("final") or turn["reply"] or turn["action"]:
                ui.update(ring="speak", status="Готово" if (m.get("final") and not turn["reply"]) else "Отвечаю…")
            self._ui_ring(ui.pop("ring"), **ui)

    def _on_tts_start(self, m: dict):
        sid = str(m.get("id") or "")
        if not sid:
            return
        rate = int(m.get("rate") or proto.TTS_RATE)
        ch = int(m.get("channels") or 1)
        fmt = str(m.get("fmt") or "s16le")
        media = bool(m.get("media"))
        self.player.start_stream(sid, rate, ch, fmt, media=media)
        self._stream_id = sid
        turn = self.turn
        if turn is not None and not media:
            turn["streaming"] = False
            turn["got_audio"] = True
            turn["tts_id"] = sid
            self._cancel_task("_wake_anim_task")
            self._ui_ring("speak", status="Отвечаю…")

    def _on_tts_end(self, m: dict):
        sid = str(m.get("id") or "")
        abort = bool(m.get("abort"))
        if sid:
            self.player.end_stream(sid, abort=abort)
            if abort and sid == self._stream_id:
                self._stream_id = ""
        turn = self.turn
        if turn is None:
            return
        own = m.get("turn") in (None, "-", turn["id"]) or sid == turn.get("tts_id")
        if not own:
            return
        if abort:
            turn["server_ended"] = True
            turn["streaming"] = False
            self._schedule_close(turn, 0.6)
            return
        if m.get("follow_up"):
            turn["follow_up_id"] = sid
            turn["follow_up_s"] = float(m.get("follow_up_s") or 8.0)
            turn["streaming"] = False
            if not self.player.is_busy():
                asyncio.create_task(self._begin_follow_up(turn))
        else:
            turn["server_ended"] = True
            if not self.player.is_busy():
                self._ui_ring("ready", status="Готов", active=True)
                self._schedule_close(turn, float((self.cfg.get("overlay") or {}).get("linger_s", 4.0)))

    async def _on_binary(self, data: bytes):
        if data:
            self.player.write(data)

    # ================= реплика =================

    async def _begin_turn(self, word: str, score: float, manual: bool = False,
                          follow_up: bool = False):
        if not self.connected or self.ws is None:
            return
        if follow_up:
            pre_n = max(1, int(FOLLOWUP_PREROLL_MS / FRAME_MS))
        elif manual:
            pre_n = 14
        else:
            pre_n = max(1, int(DEFAULT_PREROLL_MS / FRAME_MS))
        pre = list(self.ring_buf)[-pre_n:]
        tid = proto.new_id()
        turn = self._new_turn(tid, word, streaming=True, follow_up=follow_up)
        turn["preparing"] = True
        turn["streaming"] = True
        ui_ring = "listen" if (manual or follow_up) else "wake"
        self._ui_ring(ui_ring, status="Слушаю…", active=True,
                      heard="", reply="", action="", error="")
        msg = {
            "turn": tid, "rate": RATE, "preroll_ms": len(pre) * FRAME_MS,
            "wake_word": "follow_up" if follow_up else ("panel" if manual else word),
        }
        if not follow_up and not manual:
            msg["wake_score"] = round(float(score), 3)
            msg["level_db"] = round(_rms_db(pre[-10:]), 1)
            msg["mic_gain_db"] = 0.0
        # Сначала turn_start, потом уже записанный звук — как колонка.
        await self._send_json("turn_start", **msg)
        for f in pre:
            await self._send_binary(f)
        extra = turn.get("pre_extra") or []
        turn["pre_extra"] = []
        for f in extra:
            await self._send_binary(f)
        turn["preparing"] = False
        if follow_up:
            # новый цикл разговора: сторож на всю реплику
            pass
        self._timeout_task = asyncio.create_task(self._turn_timeout(tid, 35.0))
        if not manual and not follow_up:
            self._wake_anim_task = asyncio.create_task(self._wake_to_listen(tid))
        try:
            self.detector.reset()
        except Exception:
            pass
        log.info("Реплика %s: %s", tid, msg["wake_word"])

    async def _begin_manual(self):
        if self.turn is None and self.connected:
            await self._begin_turn("panel", 0.0, manual=True)

    async def _wake_to_listen(self, tid: str):
        await asyncio.sleep(0.85)
        t = self.turn
        if t is not None and t["id"] == tid and not t["got_audio"]:
            self._ui_ring("listen", status="Слушаю…")

    async def _turn_timeout(self, tid: str, seconds: float):
        await asyncio.sleep(seconds)
        t = self.turn
        if t is not None and t["id"] == tid:
            log.warning("Реплика %s: сторож %.0f с", tid, seconds)
            await self._send_json("turn_cancel", turn=tid, reason="turn_timeout")
            self._fail("turn_timeout")

    async def _begin_follow_up(self, old_turn: dict):
        if old_turn is not self.turn or not self.connected:
            return
        await self._begin_turn("follow_up", 0.0, follow_up=True)

    async def _audio_finished(self, sid: str, aborted: bool):
        await self._send_json("playback_done", id=sid, aborted=bool(aborted))
        if sid == self._stream_id and not aborted:
            self._stream_id = ""
        turn = self.turn
        if turn is None:
            return
        if sid == turn.get("follow_up_id") and not aborted:
            await self._begin_follow_up(turn)
            return
        if turn.get("got_audio") and sid == turn.get("tts_id") and not aborted:
            if turn.get("server_ended"):
                self._ui_ring("ready", status="Готов", active=True)
                self._schedule_close(turn, float((self.cfg.get("overlay") or {}).get("linger_s", 4.0)))

    # ================= поток микрофона =================

    async def _pump_frames(self):
        while not self.stop_event.is_set():
            try:
                frame = await self.frames.get()
            except asyncio.CancelledError:
                raise
            self.ring_buf.append(frame)
            turn = self.turn
            if turn is not None:
                if turn.get("streaming"):
                    if turn.get("preparing"):
                        turn["pre_extra"].append(frame)
                    else:
                        await self._send_binary(frame)
                continue
            if not self.connected or self.ws is None:
                continue
            now = time.monotonic()
            if now < self._wake_block_until:
                continue
            if self.player.is_busy():
                continue
            if self.ring != "ready":
                continue
            if self.detector is None:
                continue
            try:
                fired = self.detector.feed(frame)
            except Exception as e:  # noqa: BLE001
                log.exception("Детектор кодового слова: %s", e)
                self._wake_block_until = now + 2.0
                continue
            if fired:
                word = getattr(self.detector, "word", "") or "hey_jarvis"
                score = float(getattr(self.detector, "score", 0.0) or 0.0)
                log.info("Кодовое слово «%s»: %.2f", word, score)
                await self._begin_turn(word, score)
