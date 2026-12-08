"""JARVIS в Kodi: ассистент поверх изображения и команды колонки.

Колонка (программа jarvis-speaker на этой же Raspberry Pi) шлёт по JSON-RPC
JSONRPC.NotifyAll с sender "jarvis":
  overlay {state, heard?, reply?, type?} — состояние ассистента и подписи; type — ответ,
                                   напечатанный к этому моменту (колонка шлёт его в такт речи)
  list {title, items}              — пронумерованный список («включи третий»)
  toast {text}                     — короткая надпись сверху
  builtin {cmd}                    — встроенная команда Kodi (ActivateScreensaver, CEC…)
  install {addon}                  — поставить дополнение из репозитория без вопросов
  ping {}                          — ответить hello (версия, жив ли сервис)
Ответы — тем же NotifyAll с sender "service.jarvis".
"""
import json
import os
import sys
import threading
import time

import xbmc
import xbmcaddon
import xbmcgui
try:
    import xbmcvfs
except ImportError:                      # pragma: no cover
    xbmcvfs = None

ADDON = xbmcaddon.Addon()
PATH = ADDON.getAddonInfo("path")
sys.path.insert(0, os.path.join(PATH, "resources", "lib"))
from ledanim import RingAnim  # noqa: E402 — те же анимации, что у светодиодов колонки
VERSION = ADDON.getAddonInfo("version")
YESNO = 10100                       # окно «да/нет»
LINGER_REPLY = 5.0                  # сколько держать ответ на экране после конца речи
LINGER_EMPTY = 1.2
LIST_SECONDS = 45.0
TOAST_SECONDS = 4.0
ACTIVE = ("wake", "listen", "think", "speak", "error")
LEDS = 12


def log(msg, level=xbmc.LOGINFO):
    """Пишет строку в журнал Kodi с меткой service.jarvis."""
    xbmc.log(f"[service.jarvis] {msg}", level)


def reply(message, data=None):
    """Шлёт ответ колонки через JSONRPC.NotifyAll от имени service.jarvis."""
    req = {"jsonrpc": "2.0", "id": 1, "method": "JSONRPC.NotifyAll",
           "params": {"sender": "service.jarvis", "message": message, "data": data or {}}}
    try:
        xbmc.executeJSONRPC(json.dumps(req))
    except Exception as e:                   # noqa: BLE001
        log(f"ответ {message} не отправлен: {e}", xbmc.LOGWARNING)


def argb(c):
    """Цвет светодиода (r, g, b) -> AARRGGBB для colordiffuse: яркость — в прозрачность."""
    m = max(c)
    if m < 6:
        return "01000000"                # не 00000000: ноль Kodi понимает как «цвет не задан» = белый
    return "%02X%02X%02X%02X" % (m, c[0] * 255 // m, c[1] * 255 // m, c[2] * 255 // m)


# Свой шрифт подписей (колонка 0.10.3, tvfont.py): в нём может не быть каких-то знаков —
# Kodi не подставляет их из другого шрифта, а просто не рисует. Меняем на похожие.
SIMILAR = {"«": '"', "»": '"', "“": '"', "”": '"', "„": '"', "‟": '"', "‘": "'", "’": "'",
           "‚": "'", "–": "-", "—": "-", "−": "-", "‐": "-", "…": "...", "№": "N", "·": "-",
           "•": "-", "×": "x", "ё": "е", "Ё": "Е", "\u00a0": " ", "\u202f": " "}


def _plural(n, forms):
    n = abs(n) % 100
    if 10 < n < 20:
        return forms[2]
    n %= 10
    return forms[0] if n == 1 else forms[1] if 2 <= n <= 4 else forms[2]


def fit_font(text, chars):
    """Текст -> только знаки, которые есть в шрифте (chars — множество символов)."""
    if not chars or not text:
        return text
    import re
    if "%" not in chars:
        text = re.sub(r"(\d+)\s*%", lambda m: m.group(1) + " " + _plural(int(m.group(1)), (
            "процент", "процента", "процентов")), text).replace("%", "")
    if "°" not in chars:
        text = re.sub(r"(\d)\s*°\s*[CС]?", r"\1", text)
    out = []
    for ch in text:
        if ch in chars or ch in " \n":
            out.append(ch)
            continue
        alt = SIMILAR.get(ch, "")
        out.append("".join(c for c in alt if c in chars or c == " "))
    return "".join(out)


def load_chars():
    """Знаки шрифта подписей текущего оформления или None (шрифт оформления по умолчанию)."""
    try:
        if xbmcvfs is None:
            return None
        p = xbmcvfs.translatePath("special://skin/fonts/jarvis-text.chars")
        if not os.path.isfile(p):
            return None
        with open(p, encoding="utf-8") as f:
            return set(f.read())
    except Exception:                        # noqa: BLE001
        return None


def clip(text, n):
    """Схлопывает пробелы и обрезает текст до n символов."""
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


class Model:
    """Что показывать и когда спрятать. Без Kodi: проверяется тестами."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.state = "hidden"
        self.heard = ""
        self.heard_gone = False              # ответ начал печататься: сказанное уходит
        self.reply = ""
        self.hide_at = None
        self.items = []
        self.title = ""
        self.list_until = 0.0
        self.toast = ""
        self.toast_until = 0.0
        self.chars = None                    # знаки своего шрифта подписей (None — шрифт оформления)

    def overlay(self, d):
        """Обновляет состояние, услышанную фразу и печатаемый ответ."""
        st = str(d.get("state") or "")
        now = self.clock()
        if st in ("wake",):
            self.heard, self.reply, self.heard_gone = "", "", False
        if st == "listen" and self.state in ("hidden", "ready"):
            self.heard = ""                  # продолжение разговора: новая реплика
        if "heard" in d:
            self.heard = clip(d["heard"], 160)
            self.heard_gone = False
        if "reply" in d:                     # колонка 0.10.0: весь текст фразы сразу
            r = str(d["reply"] or "")
            self.reply = clip((self.reply + " " + r) if d.get("append") else r, 220)
            self.heard_gone = bool(self.reply)
        if "type" in d:                      # 0.10.2: напечатано к этому моменту речи
            self.reply = " ".join(str(d["type"] or "").split())[-260:]
            self.heard_gone = bool(self.reply)
        if st in ACTIVE:
            self.state = st
            self.hide_at = now + 3.0 if st == "error" else None
            if st in ("wake", "listen"):
                self.list_until = 0.0        # новый разговор: старый список не нужен
        elif st in ("ready", "hide"):
            if self.state != "hidden":
                self.state = "ready"
                linger = 0.0 if st == "hide" else (LINGER_REPLY if self.reply else LINGER_EMPTY)
                self.hide_at = now + linger
        elif st and st not in ACTIVE:
            self.state = "ready"
            self.hide_at = now + LINGER_EMPTY

    def show_list(self, d):
        """Запоминает заголовок и пункты списка до конца отведённого времени."""
        self.title = clip(d.get("title") or "", 80)
        self.items = [clip(x, 70) for x in (d.get("items") or [])][:8]
        self.list_until = self.clock() + float(d.get("seconds") or LIST_SECONDS) if self.items else 0.0

    def show_toast(self, d):
        """Запоминает короткую надпись до конца отведённого времени."""
        self.toast = clip(d.get("text") or "", 80)
        self.toast_until = self.clock() + float(d.get("seconds") or TOAST_SECONDS) if self.toast else 0.0

    def tick(self):
        """Скрывает ответ, список и надпись, когда их время истекло."""
        now = self.clock()
        if self.hide_at is not None and now >= self.hide_at:
            self.state, self.hide_at = "hidden", None
            self.heard = self.reply = ""
            self.heard_gone = False
        if self.items and now >= self.list_until:
            self.items, self.title = [], ""
        if self.toast and now >= self.toast_until:
            self.toast = ""

    def ring_state(self) -> str:
        """Состояние виртуальных светодиодов — как у настоящих на колонке."""
        return self.state if self.state in ACTIVE else "ready"

    def visible(self) -> bool:
        """Возвращает истину, если на экране ассистент, список или надпись."""
        return self.state != "hidden" or bool(self.items) or bool(self.toast)

    def props(self) -> dict:
        """Собирает свойства окна: состояние, подписи, список и надпись."""
        heard, reply = self.heard, self.reply
        if self.chars:
            q = '"' if '"' in self.chars else ""
            heard = q + fit_font(heard, self.chars) + q if heard else ""
            reply = fit_font(reply, self.chars)
        p = {"state": self.state if self.state != "hidden" else "", "heard": heard,
             "heard_gone": "1" if self.heard_gone else "", "reply": reply,
             "jfont": "1" if self.chars else "", "list": "1" if self.items else "", "list_title": self.title,
             "toast": self.toast, "orb": "1" if self.state != "hidden" else ""}
        for i in range(8):
            p[f"item{i + 1}"] = self.items[i] if i < len(self.items) else ""
        return p


class Overlay(xbmcgui.WindowXMLDialog):
    """Диалог ассистента поверх картинки Kodi."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.on_key = None

    def onAction(self, action):
        """Прячет ассистента по нажатию, вызывая on_key."""
        # окно Python в Kodi модальное: первое нажатие пульта прячет ассистента,
        # следующие уже идут в Kodi как обычно
        if self.on_key:
            self.on_key()


class Service(xbmc.Monitor):
    """Принимает команды колонки и показывает ассистента в Kodi."""

    def __init__(self):
        super().__init__()
        self.model = Model()
        self.lock = threading.RLock()
        self.win = None
        self.shown = False
        self.applied = {}
        self.ring = RingAnim(LEDS)
        self.ring.set_state("ready", fade=0)
        self._ring_st = "ready"

    # ---------- окно ----------

    def _window(self):
        if self.win is None:
            self.model.chars = load_chars()      # оформление могли перезагрузить со шрифтом
            self.win = Overlay("jarvis-overlay.xml", PATH, "Default", "1080i")
            self.win.on_key = self._on_key
        return self.win

    def _on_key(self):
        with self.lock:
            self.model.overlay({"state": "hide"})
            self.model.items, self.model.toast = [], ""
            self.model.tick()
            self._apply()

    def _apply(self):
        m = self.model
        if m.visible():
            w = self._window()
            props = m.props()
            if m.state != "hidden":
                rs = m.ring_state()
                if rs != self._ring_st:          # только при смене: set_state перезапускает переход
                    self._ring_st = rs
                    self.ring.set_state(rs)
                for i, c in enumerate(self.ring.frame()):
                    props[f"led{i + 1}"] = argb(c)
            for k, v in props.items():
                if self.applied.get(k) != v:
                    w.setProperty(k, v)
                    self.applied[k] = v
            if not self.shown:
                w.show()
                self.shown = True
        elif self.shown:
            self.win.close()
            self.shown = False
            self.applied = {}
            self.win = None              # новое окно при следующем показе: свойства с нуля

    # ---------- уведомления ----------

    def onNotification(self, sender, method, data):
        """Разбирает уведомление от sender jarvis и передаёт его в handle."""
        if sender != "jarvis":
            return
        msg = method.split(".", 1)[-1]
        try:
            d = json.loads(data) if data else {}
        except ValueError:
            d = {}
        if not isinstance(d, dict):
            d = {}
        try:
            self.handle(msg, d)
        except Exception as e:           # noqa: BLE001 — сервис не должен падать
            log(f"{msg}: {e}", xbmc.LOGERROR)

    def handle(self, msg, d):
        """Обрабатывает overlay, list, toast, builtin, install и ping."""
        if msg == "overlay":
            with self.lock:
                self.model.overlay(d)
                self._apply()
        elif msg == "list":
            with self.lock:
                self.model.show_list(d)
                self._apply()
        elif msg == "toast":
            with self.lock:
                self.model.show_toast(d)
                self._apply()
        elif msg == "builtin":
            cmd = str(d.get("cmd") or "")
            if cmd:
                log(f"команда {cmd}")
                delay = float(d.get("delay") or 0)
                if delay > 0:
                    # после ответа: громкость, вернувшаяся после разговора, будит заставку
                    threading.Timer(min(delay, 30.0), xbmc.executebuiltin, [cmd]).start()
                else:
                    xbmc.executebuiltin(cmd)
        elif msg == "install":
            threading.Thread(target=self.install, args=(str(d.get("addon") or ""),), daemon=True).start()
        elif msg == "ping":
            reply("hello", {"version": VERSION, "id": d.get("id")})

    def install(self, addon):
        """Дополнение из репозитория: InstallAddon спрашивает «установить?» — отвечаем «да»."""
        if not addon or xbmc.getCondVisibility(f"System.HasAddon({addon})"):
            reply("installed", {"addon": addon, "ok": True, "already": True})
            return
        log(f"ставлю {addon}")
        xbmc.executebuiltin(f"InstallAddon({addon})")
        clicked = False
        for _ in range(120):                         # до 60 с: репозиторий может отвечать долго
            if self.waitForAbort(0.5):
                return
            if not clicked and xbmcgui.getCurrentWindowDialogId() == YESNO:
                xbmc.executebuiltin(f"SendClick({YESNO},11)")
                clicked = True
            if xbmc.getCondVisibility(f"System.HasAddon({addon})"):
                reply("installed", {"addon": addon, "ok": True})
                return
        reply("installed", {"addon": addon, "ok": False})

    # ---------- главный цикл ----------

    def dismiss_disabled_prompt(self):
        """Первый запуск Kodi спрашивает про каждое новое дополнение «Включить?». Без
        пульта вопрос висит вечно, а «да» у чужих ещё и открывает их настройки. Своим
        отвечаем «да», остальным «нет»: нужные (inputstream.adaptive для YouTube)
        колонка включает сама, без вопросов."""
        if time.monotonic() < getattr(self, "_next_prompt", 0):
            return
        if xbmcgui.getCurrentWindowDialogId() != YESNO:
            return
        head = xbmc.getInfoLabel("Control.GetLabel(1)")
        body = xbmc.getInfoLabel("Control.GetLabel(9)")
        # вопрос мог появиться ещё по-английски, а колонка тем временем включила русский
        if head in (xbmc.getLocalizedString(24039), "Disabled add-ons") or \
                xbmc.getLocalizedString(24059) in body or "enable this add-on" in body:
            ours = "JARVIS" in body
            log(f"отвечаю «{'да' if ours else 'нет'}» на вопрос о включении дополнения Kodi")
            xbmc.executebuiltin(f"SendClick({YESNO},{11 if ours else 10})")
            self._next_prompt = time.monotonic() + 1.5      # окно закрывается не мгновенно

    def run(self):
        """Сообщает hello и обновляет окно, пока Kodi не завершит сервис."""
        log(f"запущен, версия {VERSION}")
        reply("hello", {"version": VERSION})
        start = time.monotonic()
        while not self.waitForAbort(0.04 if self.model.state != "hidden" else 0.25):
            with self.lock:
                self.model.tick()
                self._apply()
            if time.monotonic() - start < 120:
                self.dismiss_disabled_prompt()
        with self.lock:
            if self.shown and self.win is not None:
                self.win.close()
        log("остановлен")


if __name__ == "__main__":
    Service().run()
