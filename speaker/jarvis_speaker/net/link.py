"""Связь с сервером: поиск, одно WebSocket-соединение, переподключение.

Состояния link: down, connecting, pending, up.
"""
import json
import logging
import random
import socket
import threading
import time

import jarvis_proto as proto

log = logging.getLogger("link")


class Reject(Exception):
    """Сервер отклонил колонку при рукопожатии."""
    pass


def discover_broadcast(timeout=1.5):
    """Запасной способ найти сервер: UDP-broadcast «JARVIS?»."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.settimeout(timeout)
        s.sendto(proto.DISCOVERY_QUERY,
                 ("255.255.255.255", proto.DISCOVERY_PORT))
        data, addr = s.recvfrom(1024)
        info = json.loads(data)
        return addr[0], int(info.get("port", proto.DEFAULT_PORT))
    except (OSError, ValueError):
        return None
    finally:
        s.close()


class Link(threading.Thread):
    """Ищет сервер, держит одно WebSocket-соединение и переподключается."""
    def __init__(self, cfg, speaker_id, name, store, caps, version,
                 on_json, on_binary, on_state, apply_config):
        super().__init__(daemon=True)
        self.cfg, self.speaker_id, self.name = cfg, speaker_id, name
        self.store, self.caps, self.version = store, caps, version
        self.hello_extra = lambda: {}
        self._on_json, self._on_binary = on_json, on_binary
        self._on_state, self._apply_config = on_state, apply_config
        self.state = "down"
        self.server = None
        self._ws = None
        self._send_lock = threading.Lock()
        self._halt = threading.Event()

    # ---------- публичное ----------

    def send_json(self, t: str, **fields) -> bool:
        """Отправляет JSON, пока связь в состоянии up или pending."""
        if self.state not in ("up", "pending"):
            return False
        return self._send(proto.dumps(t, **fields))

    def send_binary(self, data: bytes) -> bool:
        """Отправляет байты, только когда связь в состоянии up."""
        if self.state != "up":
            return False
        return self._send(data)

    def stop(self):
        """Просит поток остановиться и закрывает WebSocket."""
        self._halt.set()
        ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    # ---------- внутреннее ----------

    def _send(self, payload) -> bool:
        ws = self._ws
        if ws is None:
            return False
        try:
            with self._send_lock:
                ws.send(payload)
            return True
        except Exception:
            return False

    def _set(self, state: str):
        if state != self.state:
            self.state = state
            log.info("Связь: %s", state)
            self._on_state(state)

    def _candidates(self):
        """Порядок поиска: конфиг, последний удачный, broadcast."""
        host = self.cfg["server"]["host"]
        port = self.cfg["server"]["port"]
        if host:
            yield host, port
            return
        last = self.store.get_last()
        if last:
            yield last
        found = discover_broadcast()
        if found and found != last:
            yield found

    def run(self):
        """В цикле ищет сервер и держит сессию, пока не попросят остановиться."""
        delay = 1.0
        cap = self.cfg["timeouts"]["reconnect_max_s"]
        while not self._halt.is_set():
            try:
                from .lanroute import ensure_lan_via_router
                note = ensure_lan_via_router()
                if note:
                    log.info("Локальная сеть через роутер: %s", note)
            except Exception:
                log.debug("маршрут локальной сети", exc_info=True)
            reached = False
            self._set("connecting")
            for host, port in self._candidates():
                if self._halt.is_set():
                    return
                try:
                    reached = self._session(host, port)
                except Reject as e:
                    log.warning("Сервер отклонил колонку: %s", e)
                    delay = 10.0 if str(e) != "bad_token" else 1.0
                    reached = False
                except Exception as e:
                    log.info("Соединение с %s:%s не удалось: %s", host, port, e)
                    if not self.cfg["server"]["host"]:
                        self.store.clear_last()
                else:
                    pass
                if reached:
                    break
            self._set("down")
            if reached:
                delay = 1.0
            wait = delay * (1 + random.uniform(0, 0.2))
            self._halt.wait(wait)
            delay = min(delay * 2, cap)

    def _session(self, host, port) -> bool:
        """Одно соединение. True, если дошли до welcome/pending."""
        from websockets.exceptions import ConnectionClosed
        from websockets.sync.client import connect

        log.info("Подключаюсь к %s:%s", host, port)
        self.server = (host, port)           # адрес для HTTP (пейзажи для ТВ)
        # 8 МБ: сервер присылает модели кодового слова кусками по 512 КБ (base64)
        ws = connect(f"ws://{host}:{port}/ws", open_timeout=4,
                     close_timeout=2, max_size=8 * 2 ** 20)
        self._ws = ws
        reached = False
        try:
            hello = {"proto": proto.PROTO, "speaker_id": self.speaker_id,
                     "name": self.name, "version": self.version,
                     "caps": self.caps}
            try:
                hello.update(self.hello_extra())     # текущая громкость и т. п.
            except Exception:
                log.exception("hello_extra")
            token = self.store.get_token()
            if token:
                hello["token"] = token
            with self._send_lock:
                ws.send(proto.dumps("hello", **hello))

            threading.Thread(target=self._heartbeat, args=(ws,),
                             daemon=True).start()
            deadline = time.time() + 10
            while not self._halt.is_set():
                try:
                    raw = ws.recv(timeout=1)
                except TimeoutError:
                    if not reached and time.time() > deadline:
                        raise TimeoutError("нет ответа на hello")
                    continue
                except ConnectionClosed:
                    break
                if isinstance(raw, bytes):
                    if self.state == "up":
                        self._on_binary(raw)
                    continue
                try:
                    msg = proto.loads(raw)
                except ValueError:
                    continue
                t = msg["t"]
                if t == "welcome":
                    if msg.get("token"):
                        self.store.set_token(msg["token"])
                        log.info("Получен токен сопряжения")
                    self.store.set_last(host, port)
                    if msg.get("config"):
                        self._apply_config(msg["config"])
                    reached = True
                    self._set("up")
                elif t == "pending":
                    self.store.set_last(host, port)
                    reached = True
                    log.info("Ждём одобрения в панели: %s", msg.get("message", ""))
                    self._set("pending")
                elif t == "reject":
                    reason = msg.get("reason", "?")
                    if reason == "bad_token":
                        self.store.clear_token()
                    raise Reject(reason)
                elif self.state == "up":
                    self._on_json(msg)
        finally:
            self._ws = None
            try:
                ws.close()
            except Exception:
                pass
        return reached

    def _heartbeat(self, ws):
        """Пинг каждые 10 с, ответ ждём 5 с; нет ответа = связь потеряна."""
        while self._ws is ws and not self._halt.is_set():
            if self._halt.wait(10):
                return
            if self._ws is not ws:
                return
            try:
                pong = ws.ping()
                if not pong.wait(5):
                    log.warning("Нет ответа на ping, закрываю соединение")
                    ws.close()
                    return
            except Exception:
                return
