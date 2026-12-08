"""Клиент JSON-RPC Kodi по TCP (порт 9090, только с этой же машины).

Kodi шлёт ответы и уведомления (Player.OnPlay, Application.OnVolumeChanged…)
сплошным потоком JSON-объектов без разделителей; читаем их в отдельном потоке.
Никаких внешних зависимостей: колонка работает и без Kodi.
"""
import codecs
import itertools
import json
import logging
import socket
import threading

log = logging.getLogger("kodi")


class KodiError(Exception):
    """Ошибка связи с Kodi или его JSON-RPC-ответа."""
    pass


class KodiRPC:
    """Держит сокет JSON-RPC Kodi и выполняет вызовы с ожиданием ответа."""
    def __init__(self, host="127.0.0.1", port=9090, on_notify=None, on_close=None):
        self.host, self.port = host, port
        self.on_notify = on_notify            # (method, params) — в потоке чтения
        self.on_close = on_close
        self._sock = None
        self._ids = itertools.count(1)
        self._wait = {}                       # id -> [Event, ответ]
        self._lock = threading.Lock()         # отправка
        self._wlock = threading.Lock()        # словарь ожиданий

    @property
    def connected(self) -> bool:
        """Возвращает, открыт ли сокет к Kodi."""
        return self._sock is not None

    def connect(self, timeout: float = 1.5) -> bool:
        """Открывает TCP к Kodi и запускает поток чтения ответов."""
        if self._sock is not None:
            return True
        try:
            s = socket.create_connection((self.host, self.port), timeout)
        except OSError:
            return False
        s.settimeout(None)
        self._sock = s
        threading.Thread(target=self._reader, args=(s,), daemon=True, name="kodi-rpc").start()
        return True

    def close(self):
        """Закрывает сокет и будит вызовы, которые ещё ждут ответ."""
        s = self._sock
        if s is not None:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self._drop(s)                       # ожидающие вызовы и on_close — как при обрыве

    # ---------- вызовы ----------

    def call(self, method: str, params=None, timeout: float = 5.0):
        """Вызов с ответом. KodiError — нет связи, ошибка Kodi или таймаут."""
        s = self._sock
        if s is None:
            raise KodiError("нет связи с Kodi")
        rid = next(self._ids)
        slot = [threading.Event(), None]
        with self._wlock:
            self._wait[rid] = slot
        msg = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self._send(s, msg)
            if not slot[0].wait(timeout):
                raise KodiError(f"Kodi не ответил на {method} за {timeout:g} с")
        finally:
            with self._wlock:
                self._wait.pop(rid, None)
        r = slot[1]
        if r is None:
            raise KodiError("связь с Kodi оборвалась")
        if "error" in r:
            e = r["error"] or {}
            data = e.get("data") or {}
            detail = data.get("message") or (data.get("stack") or {}).get("message") or ""
            raise KodiError(f"{method}: {e.get('message', 'ошибка')}" + (f" ({detail})" if detail else ""))
        return r.get("result")

    def notify(self, method: str, params=None) -> bool:
        """Без ожидания ответа (JSONRPC.NotifyAll и т. п.). id всё равно нужен: запрос
        без id Kodi молча не выполняет. Ответ придёт и будет пропущен (его никто не ждёт)."""
        s = self._sock
        if s is None:
            return False
        msg = {"jsonrpc": "2.0", "id": next(self._ids), "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self._send(s, msg)
            return True
        except KodiError:
            return False

    def _send(self, s, msg):
        data = json.dumps(msg, ensure_ascii=False).encode("utf-8")
        try:
            with self._lock:
                s.sendall(data)
        except OSError as e:
            self._drop(s)
            raise KodiError(f"нет связи с Kodi: {e}")

    # ---------- чтение ----------

    def _reader(self, s):
        dec = codecs.getincrementaldecoder("utf-8")("replace")
        parser = json.JSONDecoder()
        buf = ""
        try:
            while True:
                try:
                    chunk = s.recv(65536)
                except OSError:
                    break
                if not chunk:
                    break
                buf += dec.decode(chunk)
                while True:
                    buf = buf.lstrip()
                    if not buf:
                        break
                    try:
                        obj, end = parser.raw_decode(buf)
                    except ValueError:
                        if len(buf) > 8 * 2 ** 20:      # мусор: не копим бесконечно
                            buf = ""
                        break                          # объект пришёл не целиком
                    buf = buf[end:]
                    self._dispatch(obj)
        finally:
            self._drop(s)

    def _dispatch(self, obj):
        if not isinstance(obj, dict):
            return
        if "id" in obj and ("result" in obj or "error" in obj):
            with self._wlock:
                slot = self._wait.get(obj["id"])
            if slot is not None:
                slot[1] = obj
                slot[0].set()
            return
        method = obj.get("method")
        if method and self.on_notify:
            try:
                self.on_notify(method, obj.get("params") or {})
            except Exception:
                log.exception("обработка уведомления Kodi %s", method)

    def _drop(self, s):
        if self._sock is not s:
            return
        self._sock = None
        try:
            s.close()
        except OSError:
            pass
        with self._wlock:
            waits = list(self._wait.values())
        for slot in waits:
            slot[0].set()                       # ответ None = связь оборвалась
        if self.on_close:
            try:
                self.on_close()
            except Exception:
                log.exception("on_close")
