"""Телевизор: Kodi на этой же Raspberry Pi (колонка 0.10.0+).

Что делает модуль:
  * следит, подключён ли монитор (HDMI) и запущен ли Kodi; без них ничего не делает;
  * при первом подключении к Kodi ставит и включает дополнения JARVIS (ассистент
    поверх изображения, заставка-пейзажи) и один раз выставляет настройки;
  * приглушает звук Kodi, пока идёт разговор, и возвращает его после;
  * показывает на экране, что колонка слушает, думает, что распознала и что ответила;
  * выполняет команды сервера (поиск, воспроизведение, громкость, CEC) через JSON-RPC;
  * пишет погоду и климат дома для заставки, привозит пейзажи с сервера.

Всё общение с Kodi — в одном своём потоке: колонка не ждёт Kodi ни в разговоре,
ни при обрыве связи. Монитора нет — модуль раз в несколько секунд проверяет
/sys/class/drm и больше ничего не делает.
"""
import glob
import json
import logging
import os
import queue
import re
import shutil
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from . import tvfont
from .kodi_rpc import KodiError, KodiRPC

log = logging.getLogger("tv")

FAST_OPS = ("rpc", "stop")              # команды сервера мимо очереди экрана

ADDONS = ("service.jarvis", "screensaver.jarvis")
ACTIVE = ("wake", "listen", "think", "speak")
SHOWN = ACTIVE + ("error",)
SETTINGS_V = 1                      # версия набора настроек, которые колонка ставит один раз
PLAYER_PROPS = ["speed", "time", "totaltime", "type", "percentage"]
ITEM_PROPS = ["title", "showtitle", "season", "episode", "artist", "album", "file", "year"]
NAME_RX = re.compile(r"^[A-Za-z0-9_.-]{1,80}\.(jpg|jpeg|png|webp)$")
MAX_LANDSCAPES = 200
MAX_IMAGE = 12 * 2 ** 20


def display_status(drm_dir="/sys/class/drm"):
    """True — монитор/ТВ подключён к HDMI, False — нет, None — не понять (нет DRM)."""
    found = None
    for p in sorted(glob.glob(os.path.join(drm_dir, "card*-HDMI-A-*", "status"))):
        try:
            st = Path(p).read_text().strip()
        except OSError:
            continue
        if st == "connected":
            return True
        found = False
    return found


def addon_version(addon_dir: Path):
    """Читает атрибут version из addon.xml или возвращает None."""
    try:
        x = (addon_dir / "addon.xml").read_text("utf-8")
    except OSError:
        return None
    m = re.search(r'<addon\b[^>]*\bversion="([^"]+)"', x)
    return m.group(1) if m else None


def package_addons_dir() -> Path:
    """Дополнения Kodi лежат в пакете колонки: speaker/install/tv/kodi/addons."""
    return Path(__file__).resolve().parents[3] / "install" / "tv" / "kodi" / "addons"


def fmt_home(row: dict):
    """Замер метеостанции -> «Дома 23,4° · 45% · CO₂ 640»."""
    if not isinstance(row, dict):
        return None
    bits = []
    t = row.get("t")
    if isinstance(t, (int, float)):
        bits.append(f"Дома {t:.1f}°".replace(".", ","))
    rh = row.get("rh")
    if isinstance(rh, (int, float)):
        bits.append(f"{rh:.0f}%")
    co2 = row.get("co2")
    if isinstance(co2, (int, float)):
        bits.append(f"CO₂ {co2:.0f}")
    if not bits:
        return None
    if not bits[0].startswith("Дома"):
        bits[0] = "Дома " + bits[0]
    return " · ".join(bits)


def tail_text(text: str, n: int = 240) -> str:
    """Последние n знаков по границе слова: длинный ответ на экране «прокручивается»."""
    text = " ".join(str(text or "").split())
    if len(text) <= n:
        return text
    cut = text[-n:]
    sp = cut.find(" ")
    return "…" + (cut[sp + 1:] if 0 <= sp < 40 else cut)


class Typist:
    """Ответ на экране печатается вместе с речью колонки, а не когда его написала LLM.

    Сервер шлёт подпись (caption) перед звуком каждой фразы. Начало фразы в потоке —
    сколько байт этого потока пришло к этому моменту; конец — начало следующей фразы
    или конец потока. Позицию звучания даёт AudioOut.position(): доля прозвучавшего
    из фразы = доля напечатанных букв."""

    NEXT = "next"                        # фраза для потока, который ещё не начался

    def __init__(self, out=None, cps=14.0, lag_s=0.12):
        self.out = out
        self.cps = float(cps)            # запасная скорость, пока конец фразы неизвестен
        self.lag_s = float(lag_s)        # задержка звука в aplay/ALSA
        self._lock = threading.Lock()
        self.reset()

    def reset(self):
        """Очищает поток, накопленные фразы и уже показанный текст."""
        self.stream = None
        self.done = ""                   # фразы прошлых потоков этого ответа: целиком
        self.phrases = []                # [[поток, начало в байтах, текст]]
        self.ended = None                # байт в потоке, когда пришёл tts_end
        self.shown = 0
        self.sent = ""
        self.active = False

    # ---- события колонки (любые потоки) ----
    def caption(self, text, first=False):
        """Добавляет фразу ответа к текущему потоку или помечает её как следующую."""
        text = " ".join(str(text or "").split())
        if not text:
            return
        with self._lock:
            if first:
                self.reset()
            key, at = self.NEXT, 0
            if self.stream is not None and self.ended is None and self.out is not None:
                rx = self.out.received(self.stream)
                if rx is not None:
                    key, at = self.stream, rx
            self.phrases.append([key, at, text])
            self.active = True

    def stream_start(self, stream_id):
        """Привязывает ещё не начатые фразы к потоку, который только что стартовал."""
        with self._lock:
            old = [p for p in self.phrases if p[0] not in (self.NEXT, stream_id)]
            if old:                      # прошлый поток этого ответа: его фразы — целиком
                self.done = " ".join(x for x in [self.done] + [p[2] for p in old] if x)
                self.phrases = [p for p in self.phrases if p not in old]
                self.shown = 0
            for p in self.phrases:
                if p[0] == self.NEXT:
                    p[0] = stream_id
            self.stream, self.ended = stream_id, None

    def stream_end(self, stream_id):
        """Запоминает, сколько байт этого потока уже принято к моменту tts_end."""
        with self._lock:
            if stream_id == self.stream and self.out is not None:
                rx = self.out.received(stream_id)
                self.ended = rx if rx is not None else 0

    def finish(self):
        """Колонка доиграла ответ: допечатать всё, что звучало. -> текст или None."""
        with self._lock:
            if not self.active:
                return None
            self.active = False
            mine = [p[2] for p in self.phrases if p[0] == self.stream and self.stream is not None]
            text = " ".join(x for x in [self.done] + mine if x)
            if not text or text == self.sent:
                return None
            self.sent = text
            return text

    def stop(self):
        """Ответ прервали (кодовое слово, ошибка): печатать дальше нечего."""
        with self._lock:
            self.active = False

    # ---- поток ТВ: что показать сейчас -> текст или None (не изменилось) ----
    def tick(self):
        """По позиции звука возвращает новый видимый текст ответа или None."""
        with self._lock:
            mine = [p for p in self.phrases if p[0] == self.stream and self.stream is not None]
            if not self.active or not mine:
                return None
            full = " ".join(p[2] for p in mine)
            pos = self.out.position(self.stream) if self.out is not None else None
            if pos is None:
                n = len(full)            # поток доиграл (или его прервали): всё целиком
                if not [p for p in self.phrases if p[0] == self.NEXT]:
                    self.active = False
            else:
                bps = max(1, self.out.bytes_per_second())
                head = pos - self.lag_s * bps
                rx = self.out.received(self.stream) or 0
                n = 0
                for i, (_, at, t) in enumerate(mine):
                    if head <= at:
                        break
                    if i + 1 < len(mine):
                        end = mine[i + 1][1]
                    elif self.ended is not None:
                        end = self.ended
                    else:
                        end = max(rx, at + len(t) / self.cps * bps)
                    frac = 1.0 if end <= at else min(1.0, (head - at) / (end - at))
                    n += (1 if i else 0) + int(round(frac * len(t)))
                    if frac < 1.0:
                        break
            n = max(self.shown, min(n, len(full)))
            self.shown = n
            text = " ".join(x for x in (self.done, full[:n]) if x)
            if not text or text == self.sent:
                return None
            self.sent = text
            return text


class TV:
    """Следит за Kodi, приглушает его на время разговора и показывает оверлей."""
    def __init__(self, cfg: dict, state_dir, send=None, simulate=False):
        tc = dict(cfg.get("tv") or {})
        self.cfg = tc
        en = tc.get("enabled", "auto")
        self.enabled = en is True or str(en).lower() in ("auto", "true", "yes", "1", "on")
        if simulate and en == "auto":
            self.enabled = False                          # имитация без железа: ТВ только явно
        self.simulate = simulate
        self.dir = Path(state_dir) / "tv"
        self.send = send or (lambda *a, **k: None)        # (t, **fields) -> серверу
        self.drm_dir = tc.get("drm_dir") or "/sys/class/drm"
        self.kodi_home = Path(os.path.expanduser(tc.get("kodi_home") or "~/.kodi"))
        self.addons_src = Path(tc.get("addons_src") or package_addons_dir())
        self.duck = float(tc.get("duck", 0.25))           # доля громкости Kodi на время разговора
        self.rpc = KodiRPC(port=int(tc.get("kodi_port", 9090)),
                           on_notify=self._on_notify, on_close=self._on_close)
        self._q = queue.Queue()
        # управление плеером (стоп, пауза, RPC сервера) — своим потоком: основной поток ТВ
        # бывает занят (настройка Kodi, загрузка пейзажей), а «стоп» ждать не должен
        self._ctl = queue.Queue()
        self._ctl_thread = None
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.RLock()
        self.display = None
        self.kodi = "absent"
        self.version = ""
        self.addon = None                                 # версия service.jarvis, если ответил
        self.player = None
        self.volume = None                                # громкость Kodi без приглушения
        self.muted = False
        self.screensaver = False
        self.ducked = False
        self._duck_set = None                             # что поставили сами при приглушении
        self._own = []                                    # [(громкость, время)] — наши SetVolume
        self._restore_at = None
        self.state = "ready"                              # состояние колонки (для оверлея)
        self._overlay_on = False
        self._next_try = 0.0
        self._sent = None
        self._sent_at = 0.0
        self._said_absent = False
        self._prov = self._load_prov()
        self.info = {}
        self.error = ""
        self._pending_addons, self._pending_font = [], False
        self.typist = Typist(cps=float(tc.get("caption_cps", 14.0)),
                             lag_s=float(tc.get("caption_lag_s", 0.12)))

    # ================= жизненный цикл =================

    def start(self):
        """Создаёт каталог состояния телевизора и запускает его поток, если телевизор включён."""
        if not self.enabled or self._thread is not None:
            return
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            log.warning("Каталог ТВ %s недоступен: %s", self.dir, e)
        self._thread = threading.Thread(target=self._run, daemon=True, name="tv")
        self._thread.start()

    def stop(self):
        """Останавливает поток телевизора, возвращает громкость Kodi и закрывает RPC."""
        self._stop.set()
        self._q.put(("stop",))
        self._ctl.put(None)
        if self.ducked:
            try:
                self._restore()
            except Exception:                              # noqa: BLE001
                pass
        self.rpc.close()

    @property
    def running(self) -> bool:
        """Возвращает, подключено ли сейчас соединение JSON-RPC к Kodi."""
        return self.rpc.connected

    def describe(self) -> dict:
        """Возвращает состояние монитора, Kodi, плеера и громкости."""
        p = dict(self.player) if self.player else None
        return {"enabled": self.enabled, "display": self.display, "kodi": self.kodi,
                "version": self.version, "addon": self.addon, "player": p,
                "volume": self.volume, "muted": self.muted, "screensaver": self.screensaver,
                "ducked": self.ducked, "error": self.error}

    # ================= вызовы из колонки (любые потоки) =================

    def on_state(self, state: str):
        """Кладёт новое состояние колонки в очередь потока телевизора."""
        if self.enabled:
            self._q.put(("state", state))

    def on_heard(self, text: str):
        """Кладёт распознанную фразу в очередь оверлея."""
        if self.enabled and text:
            self._q.put(("overlay", {"heard": text}))

    def on_reply(self, text: str, first: bool = False):
        """Подпись фразы ответа: печатается на экране, когда колонка её произносит."""
        if self.enabled and text:
            self.typist.caption(text, first)
            self._q.put(("typing",))

    def attach_out(self, out):
        """Передаёт наборщику текста выход звука, чтобы печать шла по позиции речи."""
        self.typist.out = out

    def on_stream(self, stream_id, own: bool):
        """tts_start: own — поток ответа этому разговору (с подписями)."""
        if self.enabled and own:
            self.typist.stream_start(stream_id)
            self._q.put(("typing",))

    def on_stream_end(self, stream_id):
        """Сообщает наборщику, что поток звука закончился."""
        if self.enabled:
            self.typist.stream_end(stream_id)

    def on_interrupt(self):
        """Останавливает печать ответа на экране."""
        if self.enabled:
            self.typist.stop()

    def on_meteo(self, row: dict):
        """Кладёт строку климата дома в очередь сведений для заставки."""
        txt = fmt_home(row)
        if txt and self.enabled:
            self._q.put(("info", {"home": {"text": txt, "ts": time.time()}}))

    def on_info(self, data: dict):
        """tv_info от сервера: погода для заставки, ревизия пейзажей."""
        if self.enabled and isinstance(data, dict):
            self._q.put(("server_info", data))

    def handle(self, m: dict):
        """Команда сервера {t: "tv", id, op, ...} -> ответ tv_reply."""
        if not self.enabled:
            self.send("tv_reply", id=m.get("id"), ok=False, error="телевизор выключен в настройках колонки")
            return
        if m.get("op") in FAST_OPS:
            with self._lock:
                if self._ctl_thread is None:
                    self._ctl_thread = threading.Thread(target=self._ctl_run, daemon=True, name="tv-ctl")
                    self._ctl_thread.start()
            self._ctl.put(m)
            return
        self._q.put(("op", m))

    def _ctl_run(self):
        while not self._stop.is_set():
            m = self._ctl.get()
            if m is None:
                break
            try:
                self._op(m)
            except Exception:                              # noqa: BLE001 — ТВ не роняет колонку
                log.exception("ТВ: команда %s", m.get("op"))

    def sync_landscapes(self, base_url: str, headers: dict, rev=None):
        """Кладёт загрузку пейзажей с сервера в очередь потока телевизора."""
        if self.enabled:
            self._q.put(("landscapes", base_url, headers, rev))

    # ================= поток ТВ =================

    def _run(self):
        log.info("ТВ: слежу за монитором и Kodi (порт %s)", self.rpc.port)
        try:
            # до запуска Kodi: тогда он сразу увидит новые версии. Если Kodi уже работает
            # (обновили только колонку), перечитать их он должен при подключении — помним, что менялось
            self._pending_addons = self.sync_addons()
            self._pending_font = self.sync_font()
        except Exception:                    # noqa: BLE001
            log.exception("ТВ: дополнения Kodi")
        last_check = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            wait = 0.5
            if self.typist.active and self.rpc.connected:
                wait = 0.06                  # ~15 раз в секунду: текст печатается плавно
            if self._restore_at is not None:
                wait = max(0.05, min(wait, self._restore_at - now))
            try:
                item = self._q.get(timeout=wait)
            except queue.Empty:
                item = None
            try:
                if item is not None:
                    if item[0] == "stop":
                        break
                    self._do(item)
                if self.typist.active and (self.state in SHOWN or self.overlay_shown):
                    txt = self.typist.tick()
                    if txt is not None:
                        self._notify("overlay", {"type": tail_text(txt)})
                now = time.monotonic()
                if self._restore_at is not None and now >= self._restore_at:
                    self._restore_at = None
                    self._restore()
                if now - last_check >= 2.0:
                    last_check = now
                    self._check()
            except Exception:                              # noqa: BLE001 — ТВ не роняет колонку
                log.exception("ТВ")

    def _check(self):
        disp = display_status(self.drm_dir) if not self.simulate else self.cfg.get("sim_display", True)
        if disp != self.display:
            if self.display is not None or disp:
                log.info("ТВ: монитор %s", {True: "подключён", False: "не подключён", None: "не определить"}[disp])
            self.display = disp
            self._changed()
        if not self.rpc.connected and time.monotonic() >= self._next_try:
            # без монитора Kodi не запускается: спрашиваем редко
            self._next_try = time.monotonic() + (3.0 if disp is not False else 15.0)
            if self.rpc.connect():
                self._on_connect()
            else:
                kodi = "stopped" if self._installed() else "absent"
                if kodi != self.kodi:
                    self.kodi = kodi
                    self._changed()

    def _installed(self) -> bool:
        return bool(shutil.which("kodi") or os.path.exists("/usr/bin/kodi")) or self.simulate

    def _do(self, item):
        kind = item[0]
        if kind == "state":
            self._on_state(item[1])
        elif kind == "overlay":
            if self.state in SHOWN or self.overlay_shown:
                self._notify("overlay", item[1])
        elif kind == "info":
            self._write_info(item[1])
        elif kind == "server_info":
            self._on_server_info(item[1])
        elif kind == "op":
            self._op(item[1])
        elif kind == "landscapes":
            self._sync_landscapes(*item[1:])
        elif kind == "player":
            self._refresh_player()
        elif kind == "volume_event":
            self._on_volume_event(item[1])
        elif kind == "typing":
            pass                             # просто разбудить цикл: печатаем в _run

    # ================= Kodi: подключение =================

    def _on_connect(self):
        self.kodi = "running"
        self.error = ""
        try:
            r = self.rpc.call("Application.GetProperties", {"properties": ["version", "volume", "muted"]})
            v = r.get("version") or {}
            self.version = f"{v.get('major', '?')}.{v.get('minor', '?')}"
            self.volume, self.muted = int(r.get("volume", 100)), bool(r.get("muted"))
            self.ducked, self._duck_set = False, None
            log.info("ТВ: Kodi %s на связи, громкость %s%%", self.version, self.volume)
        except KodiError as e:
            log.warning("ТВ: Kodi не ответил: %s", e)
            self.rpc.close()
            return
        try:
            self._provision()
        except KodiError as e:
            self.error = f"настройка Kodi: {e}"
            log.warning("ТВ: %s", self.error)
        self._refresh_player()
        try:
            self.screensaver = bool((self.rpc.call("XBMC.GetInfoBooleans", {
                "booleans": ["System.ScreenSaverActive"]}) or {}).get("System.ScreenSaverActive"))
        except KodiError:
            pass
        self._notify("ping", {})
        self._changed(force=True)

    def _on_close(self):
        # из потока чтения: только отметка, дальше разберётся поток ТВ
        if self.kodi == "running":
            log.info("ТВ: связь с Kodi закрыта")
        self.kodi = "stopped"
        self.player = None
        self.ducked = False
        self.addon = None
        self._next_try = time.monotonic() + 3.0
        self._changed()

    # ================= дополнения и настройки =================

    def _load_prov(self) -> dict:
        try:
            return json.loads((self.dir / "provisioned.json").read_text())
        except (OSError, ValueError):
            return {}

    def _save_prov(self):
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            (self.dir / "provisioned.json").write_text(json.dumps(self._prov, ensure_ascii=False, indent=1))
        except OSError as e:
            log.warning("ТВ: %s", e)

    def sync_font(self) -> bool:
        """Свой шрифт подписей ассистента (tvfont.py). -> True, если оформление Kodi изменилось."""
        try:
            return tvfont.sync_skin(self.kodi_home, tvfont.find_font(self.cfg.get("font", "auto")),
                                    self.cfg.get("skin_src") or None)
        except Exception:                    # noqa: BLE001 — шрифт не должен мешать телевизору
            log.exception("ТВ: шрифт подписей")
            return False

    def sync_addons(self) -> list:
        """Копирует дополнения из пакета колонки в ~/.kodi/addons, если версия другая.
        -> список обновлённых. Kodi и колонка работают от одного пользователя."""
        done = []
        if not self.addons_src.is_dir():
            return done
        dst_root = self.kodi_home / "addons"
        for src in sorted(self.addons_src.iterdir()):
            if not src.is_dir() or src.name not in ADDONS:
                continue
            ver = addon_version(src)
            dst = dst_root / src.name
            if ver and addon_version(dst) == ver:
                continue
            try:
                dst_root.mkdir(parents=True, exist_ok=True)
                tmp = dst_root / f".{src.name}.new"
                shutil.rmtree(tmp, ignore_errors=True)
                shutil.copytree(src, tmp)
                shutil.rmtree(dst, ignore_errors=True)
                tmp.rename(dst)
                done.append(src.name)
                log.info("ТВ: дополнение %s %s скопировано в Kodi", src.name, ver)
            except OSError as e:
                log.warning("ТВ: не удалось скопировать %s: %s", src.name, e)
        return done

    def _addon(self, aid):
        try:
            return (self.rpc.call("Addons.GetAddonDetails", {"addonid": aid,
                                                              "properties": ["enabled", "version"]}) or {}).get("addon")
        except KodiError:
            return None

    def _provision(self):
        updated = sorted(set(self.sync_addons()) | set(self._pending_addons))
        font_changed = self.sync_font() or self._pending_font
        self._pending_addons, self._pending_font = [], False
        if updated:
            # Kodi перечитывает папку дополнений; сервис перезапускается выключением-включением
            self._notify("builtin", {"cmd": "UpdateLocalAddons"})
            time.sleep(1.5)
        if font_changed:
            # оформление со своим шрифтом подписей: Kodi перечитывает дополнения и оформление
            if not updated:
                self._notify("builtin", {"cmd": "UpdateLocalAddons"})
            time.sleep(2.0)
            self._notify("builtin", {"cmd": "ReloadSkin()"})
            log.info("ТВ: оформление Kodi перезагружено (шрифт подписей)")
        for aid in ADDONS + tuple(self.cfg.get("enable_addons") or ()):
            a = self._addon(aid)
            if a is None:
                continue
            if aid in updated and a.get("enabled"):
                self.rpc.call("Addons.SetAddonEnabled", {"addonid": aid, "enabled": False})
                a["enabled"] = False
            if not a.get("enabled"):
                self.rpc.call("Addons.SetAddonEnabled", {"addonid": aid, "enabled": True})
                log.info("ТВ: дополнение %s включено", aid)
        if not self._prov.get("language_done") and self.cfg.get("language", "ru") == "ru":
            self._russian()
        if self._prov.get("settings_v") != SETTINGS_V:
            self._apply_settings()
            self._prov["settings_v"] = SETTINGS_V
            self._save_prov()
        self._install_wanted()

    def _set(self, key, value) -> bool:
        try:
            # смена языка или аудиовыхода перезапускает часть Kodi: ответ бывает небыстрым
            self.rpc.call("Settings.SetSettingValue", {"setting": key, "value": value}, timeout=20)
            return True
        except KodiError as e:
            log.info("ТВ: настройка %s не поставлена: %s", key, e)
            return False

    def _apply_settings(self):
        """Один раз (дальше — как настроил человек): заставка-пейзажи и аудиовыход."""
        mins = int(self.cfg.get("screensaver_min", 3))
        if self.cfg.get("screensaver", True):
            self._set("screensaver.mode", "screensaver.jarvis")
            self._set("screensaver.time", max(1, mins))
            self._set("screensaver.usemusicvisinstead", False)
        self._audio_device()
        log.info("ТВ: настройки Kodi выставлены (заставка JARVIS через %d мин)", mins)

    def _audio_device(self):
        """Kodi должен играть в HDMI, а не в динамик колонки: две программы на одной
        звуковой карте ALSA мешают друг другу."""
        want = str(self.cfg.get("audio_device") or "auto")
        try:
            cur = self.rpc.call("Settings.GetSettingValue", {"setting": "audiooutput.audiodevice"},
                                timeout=20).get("value", "")
        except KodiError:
            return
        if want != "auto":
            if cur != want:
                self._set("audiooutput.audiodevice", want)
            return
        if "hdmi" in str(cur).lower():
            return
        try:
            res = self.rpc.call("Settings.GetSettings", {"filter": {"section": "system", "category": "audio"}},
                                timeout=20)
        except KodiError:
            return
        for s in (res or {}).get("settings", []):
            if s.get("id") == "audiooutput.audiodevice":
                for opt in s.get("options") or []:
                    v = str(opt.get("value", ""))
                    if "hdmi" in v.lower():
                        if self._set("audiooutput.audiodevice", v):
                            log.info("ТВ: звук Kodi — в HDMI (%s)", opt.get("label") or v)
                        return

    def _russian(self):
        a = self._addon("resource.language.ru_ru")
        if a is None:
            if not self._prov.get("language_asked"):
                self._prov["language_asked"] = time.time()
                self._save_prov()
                self._notify("install", {"addon": "resource.language.ru_ru"})
            return
        if not a.get("enabled"):
            self.rpc.call("Addons.SetAddonEnabled", {"addonid": "resource.language.ru_ru", "enabled": True})
        if self._set("locale.language", "resource.language.ru_ru"):
            time.sleep(1.0)                               # Kodi перезагружает интерфейс
            if self.cfg.get("country"):                   # регион (формат даты и часов) — по языку сам
                self._set("locale.country", self.cfg["country"])
            self._prov["language_done"] = True
            self._save_prov()
            log.info("ТВ: язык Kodi — русский")

    def _install_wanted(self):
        """YouTube и Jellyfin: из репозиториев Kodi (нужен интернет на Pi). Не чаще раза в сутки."""
        tried = self._prov.setdefault("install_tried", {})
        for aid in self.cfg.get("install_addons") or ():
            if self._addon(aid) is not None:
                continue
            if aid == "plugin.video.jellyfin" and self._addon("repository.jellyfin.kodi") is None:
                continue                                  # репозиторий ставит install.sh --tv
            if time.time() - float(tried.get(aid, 0)) < 86400:
                continue
            tried[aid] = time.time()
            self._save_prov()
            log.info("ТВ: ставлю %s из репозитория Kodi", aid)
            self._notify("install", {"addon": aid})

    # ================= уведомления Kodi (поток чтения!) =================

    def _on_notify(self, method, params):
        data = params.get("data") if isinstance(params, dict) else None
        if method in ("Player.OnPlay", "Player.OnResume", "Player.OnAVStart"):
            self._q.put(("player",))
        elif method == "Player.OnPause":
            if self.player:
                self.player["state"] = "paused"
                self._changed()
        elif method == "Player.OnStop":
            self.player = None
            self._changed()
        elif method == "Application.OnVolumeChanged" and isinstance(data, dict):
            self._q.put(("volume_event", data))
        elif method == "GUI.OnScreensaverActivated":
            self.screensaver = True
            self._changed()
        elif method == "GUI.OnScreensaverDeactivated":
            self.screensaver = False
            self._changed()
        elif method == "Other.hello" and params.get("sender") == "service.jarvis":
            self.addon = str((data or {}).get("version") or "?")
            self._changed()
        elif method == "Other.installed" and params.get("sender") == "service.jarvis":
            d = data or {}
            log.info("ТВ: дополнение %s %s", d.get("addon"), "установлено" if d.get("ok") else "не установилось")
            self.send("event", name="tv_addon", data=d)
            if d.get("ok") and d.get("addon") == "resource.language.ru_ru":
                self._prov.pop("language_asked", None)
                self._q.put(("op", {"op": "_reprovision"}))

    def _set_volume(self, v: int, timeout=2.0):
        """SetVolume с отметкой: уведомление Kodi о нём придёт позже, его не путаем с пультом."""
        now = time.monotonic()
        self._own = [(x, t) for x, t in self._own if now - t < 3.0] + [(int(v), now)]
        self.rpc.call("Application.SetVolume", {"volume": int(v)}, timeout=timeout)

    def _on_volume_event(self, d):
        try:
            v = int(round(float(d.get("volume"))))
        except (TypeError, ValueError):
            return
        self.muted = bool(d.get("muted", self.muted))
        now = time.monotonic()
        if any(abs(v - x) <= 1 and now - t < 3.0 for x, t in self._own):
            return                                        # наше же изменение (может прийти с опозданием)
        # человек поменял громкость с пульта: это и есть громкость «после разговора»
        self.volume = v
        self.ducked, self._duck_set = False, None
        self._changed()

    def _refresh_player(self):
        try:
            act = self.rpc.call("Player.GetActivePlayers") or []
        except KodiError:
            return
        if not act:
            self.player = None
            self._changed()
            return
        p = act[0]
        pid = p.get("playerid")
        try:
            pr = self.rpc.call("Player.GetProperties", {"playerid": pid, "properties": PLAYER_PROPS})
            it = (self.rpc.call("Player.GetItem", {"playerid": pid, "properties": ITEM_PROPS}) or {}).get("item") or {}
        except KodiError:
            return
        self.player = {"id": pid, "kind": p.get("type"),
                       "state": "playing" if pr.get("speed") else "paused",
                       "media": it.get("type"), "title": it.get("title") or it.get("label") or "",
                       "show": it.get("showtitle") or "", "season": it.get("season"),
                       "episode": it.get("episode"), "artist": ", ".join(it.get("artist") or []),
                       "album": it.get("album") or "", "year": it.get("year"),
                       "libid": it.get("id"), "file": it.get("file") or "",
                       "total": _secs(pr.get("totaltime")), "time": _secs(pr.get("time"))}
        self._changed()

    # ================= состояние колонки: приглушение и оверлей =================

    @property
    def overlay_shown(self) -> bool:
        """Возвращает, включён ли сейчас оверлей ассистента."""
        return self._overlay_on

    def _on_state(self, st):
        prev, self.state = self.state, st
        if st in ACTIVE:
            self._restore_at = None
            if not self.ducked:
                self._duck_now()
        elif self.ducked and self._restore_at is None:
            # не сразу: после ответа колонка может слушать продолжение разговора
            self._restore_at = time.monotonic() + float(self.cfg.get("restore_s", 1.2))
        if not self.rpc.connected:
            return
        if st in SHOWN:
            if st == "listen":           # ответ доиграл, колонка слушает продолжение
                txt = self.typist.finish()
                if txt:
                    self._notify("overlay", {"type": tail_text(txt)})
            self._overlay_on = True
            self._notify("overlay", {"state": st})
        elif self.overlay_shown:
            if st == "ready":
                txt = self.typist.finish()
                if txt:
                    self._notify("overlay", {"type": tail_text(txt)})
            self._overlay_on = False
            hide = st not in ("ready", "training")
            self._notify("overlay", {"state": "hide" if hide else "ready"})

    def _duck_now(self):
        if not self.rpc.connected or self.duck >= 1.0:
            return
        if not self.player or self.player.get("state") != "playing" or self.muted:
            return
        v = self.volume
        if v is None or v <= 0:
            return
        target = int(round(v * max(0.0, self.duck)))
        try:
            self._set_volume(target)
        except KodiError as e:
            log.debug("ТВ: приглушение не вышло: %s", e)
            return
        self.ducked, self._duck_set = True, target
        log.info("ТВ: звук Kodi %d%% -> %d%% на время разговора", v, target)
        self._changed()

    def _restore(self):
        if not self.ducked:
            return
        self.ducked = False
        v, self._duck_set = self.volume, None
        if v is not None and self.rpc.connected:
            try:
                self._set_volume(int(v))
                log.info("ТВ: звук Kodi снова %d%%", v)
            except KodiError as e:
                log.debug("ТВ: громкость не вернулась: %s", e)
        self._changed()

    def _notify(self, message, data):
        if self.rpc.connected:
            self.rpc.notify("JSONRPC.NotifyAll", {"sender": "jarvis", "message": message, "data": data})

    # ================= команды сервера =================

    def _op(self, m):
        op = m.get("op")
        if op == "_reprovision":
            if self.rpc.connected:
                self._provision()
            return
        rid = m.get("id")
        try:
            res = self._run_op(op, m)
            self.send("tv_reply", id=rid, ok=True, result=res)
        except (KodiError, ValueError) as e:
            self.send("tv_reply", id=rid, ok=False, error=str(e))

    def _need(self):
        if not self.rpc.connected:
            if self.display is False:
                raise KodiError("к колонке не подключён телевизор")
            raise KodiError("Kodi не запущен" if self.kodi == "stopped" else "на колонке нет Kodi")

    def _run_op(self, op, m):
        if op == "status":
            return self.describe()
        self._need()
        if op == "stop":
            return self._stop_players()
        if op == "rpc":
            method = str(m.get("method") or "")
            if not re.match(r"^[A-Za-z]+\.[A-Za-z]+$", method):
                raise ValueError("неверный метод")
            res = self.rpc.call(method, m.get("params"), timeout=float(m.get("timeout") or 8))
            if method == "Player.Open":
                self._q.put(("player",))
            return res
        if op == "volume":
            return self._volume(m)
        if op == "notify":
            msg = str(m.get("message") or "")
            if msg not in ("list", "toast", "builtin", "install", "overlay"):
                raise ValueError("неизвестное сообщение")
            self._notify(msg, m.get("data") or {})
            return True
        if op == "power":
            self._notify("builtin", {"cmd": "CECActivateSource" if m.get("on") else "CECStandby"})
            return True
        raise ValueError(f"неизвестная команда {op}")

    def _stop_players(self) -> bool:
        """Остановить всё, что играет в Kodi, одним заходом. -> играло ли что-то."""
        act = self.rpc.call("Player.GetActivePlayers", timeout=3) or []
        for p in act:
            self.rpc.call("Player.Stop", {"playerid": p.get("playerid")}, timeout=3)
        if act:
            self.player = None
            self._changed()
        return bool(act)

    def _volume(self, m):
        """Громкость Kodi с учётом приглушения: меняется громкость «после разговора»."""
        cur = self.volume if self.volume is not None else 100
        if "set" in m:
            new = int(m["set"])
        else:
            new = cur + int(m.get("delta") or 0)
        new = max(0, min(100, new))
        self.volume = new
        if self.ducked:
            # во время разговора звук остаётся тихим; вернётся уже к новому значению
            self._duck_set = int(round(new * self.duck))
            self._set_volume(self._duck_set)
        else:
            self._set_volume(new)
        if m.get("toast", True):
            self._notify("toast", {"text": f"Громкость телевизора {new}%"})
        self._changed()
        return {"volume": new}

    # ================= сведения для заставки =================

    def _write_info(self, upd: dict):
        self.info.update(upd)
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = self.dir / "info.json.tmp"
            tmp.write_text(json.dumps(self.info, ensure_ascii=False))
            os.replace(tmp, self.dir / "info.json")
        except OSError as e:
            log.debug("ТВ: info.json: %s", e)

    def _on_server_info(self, d):
        w = d.get("weather")
        if isinstance(w, dict) and w.get("text"):
            self._write_info({"weather": {"text": str(w["text"])[:80], "ts": time.time()}})
        land = d.get("landscapes")
        if isinstance(land, dict) and land.get("url"):
            if str(land.get("rev")) != str(self._prov.get("landscapes_rev")):
                self._sync_landscapes(land["url"], land.get("headers") or {}, land.get("rev"))

    def _sync_landscapes(self, base, headers, rev=None):
        """Пейзажи с сервера: index.json и картинки, лишние удаляются."""
        folder = self.dir / "landscapes"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            idx = json.loads(_get(base.rstrip("/") + "/index.json", headers, 2 ** 20))
        except (OSError, ValueError) as e:
            log.info("ТВ: пейзажи с сервера не получены: %s", e)
            return
        items = [x for x in idx if isinstance(x, dict) and NAME_RX.match(str(x.get("file") or ""))]
        items = items[:MAX_LANDSCAPES]
        want = {x["file"] for x in items}
        got = 0
        for x in items:
            p = folder / x["file"]
            if p.exists() and (not x.get("size") or p.stat().st_size == int(x["size"])):
                continue
            try:
                data = _get(base.rstrip("/") + "/" + urllib.parse.quote(x["file"]), headers, MAX_IMAGE)
                tmp = folder / (".part-" + x["file"])
                tmp.write_bytes(data)
                os.replace(tmp, p)
                got += 1
            except OSError as e:
                log.info("ТВ: пейзаж %s не скачан: %s", x["file"], e)
        removed = 0
        for p in folder.iterdir():
            if p.is_file() and p.name != "index.json" and p.name not in want:
                p.unlink(missing_ok=True)
                removed += 1
        (folder / "index.json").write_text(json.dumps(
            [{"file": x["file"], "caption": str(x.get("caption") or "")[:120]} for x in items],
            ensure_ascii=False), "utf-8")
        if rev is not None:
            self._prov["landscapes_rev"] = rev
            self._save_prov()
        log.info("ТВ: пейзажи с сервера: %d всего, скачано %d, удалено %d", len(items), got, removed)

    # ================= серверу: состояние =================

    def _changed(self, force=False):
        d = self.describe()
        if d.get("player"):
            d["player"] = {k: v for k, v in d["player"].items() if k != "time"}
        key = json.dumps(d, sort_keys=True, ensure_ascii=False, default=str)
        if not force and key == self._sent:
            return
        self._sent = key
        self.send("event", name="tv", data=self.describe())


def _secs(t):
    if not isinstance(t, dict):
        return None
    return int(t.get("hours", 0)) * 3600 + int(t.get("minutes", 0)) * 60 + int(t.get("seconds", 0))


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # сервер в домашней сети: без прокси


def _get(url, headers, limit) -> bytes:
    req = urllib.request.Request(url, headers=dict(headers or {}))
    with _OPENER.open(req, timeout=20) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise OSError("файл слишком большой")
    return data
