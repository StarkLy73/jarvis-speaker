"""Заставка JARVIS: пейзажи с медленным приближением, часы, дата, погода и
климат дома; во время музыки — обложка и название.

Картинки: /var/lib/jarvis/tv/landscapes (их привозит колонка с сервера: свои фото
и «фото дня») и встроенные resources/landscapes. Подписи — index.json в тех же папках.
Погоду и климат колонка пишет в /var/lib/jarvis/tv/info.json.
"""
import json
import os
import random
import threading
import time

import xbmc
import xbmcaddon
import xbmcgui

ADDON = xbmcaddon.Addon()
PATH = ADDON.getAddonInfo("path")
MEDIA = os.path.join(PATH, "resources", "skins", "Default", "media")
BUILTIN = os.path.join(PATH, "resources", "landscapes")
TV_DIR = os.environ.get("JARVIS_TV_DIR", "/var/lib/jarvis/tv")
IMG_EXT = (".jpg", ".jpeg", ".png", ".webp")
SLIDE_S = 100                    # сколько держать картинку (до 1.0.1 — 40 с)
FADE_S = 2.5                     # время на подгрузку следующей перед сменой
# Каждый пейзаж — три слоя со сдвигом на 1/3 пикселя: так медленный зум идёт плавно
# (Kodi ставит углы картинки в целые пиксели, один слой зумился бы ступеньками).
LAYERS = {"a": (101, 111, 121), "b": (102, 112, 122)}

DAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
          "сентября", "октября", "ноября", "декабря")


def ru_date(t=None) -> str:
    """Собирает русскую дату: день недели, число и месяц."""
    lt = time.localtime(t)
    return f"{DAYS[lt.tm_wday]}, {lt.tm_mday} {MONTHS[lt.tm_mon - 1]}"


def captions(folder) -> dict:
    """Читает подписи файлов из index.json в папке."""
    try:
        with open(os.path.join(folder, "index.json"), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    out = {}
    for it in data if isinstance(data, list) else []:
        if isinstance(it, dict) and it.get("file"):
            out[str(it["file"])] = str(it.get("caption") or "")
    return out


def collect(folders) -> list:
    """[(путь, подпись)]: сначала свои и с сервера; встроенные — если своих мало."""
    own, builtin = [], []
    for folder in folders:
        caps = captions(folder)
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            continue
        for n in names:
            if n.lower().endswith(IMG_EXT) and not n.startswith("."):
                item = (os.path.join(folder, n), caps.get(n, ""))
                (builtin if folder == BUILTIN else own).append(item)
    if len(own) >= 6:
        return own
    return own + builtin


def read_info() -> dict:
    """Читает словарь погоды и климата из info.json."""
    try:
        with open(os.path.join(TV_DIR, "info.json"), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def info_line(d: dict, now=None) -> str:
    """«+5° · облачно · Дома 23,4° · CO₂ 640». Старые данные (больше 3 ч) не показываем."""
    now = now or time.time()
    bits = []
    w = d.get("weather") or {}
    if isinstance(w, dict) and w.get("text") and now - float(w.get("ts") or now) < 3 * 3600:
        bits.append(str(w["text"]))
    h = d.get("home") or {}
    if isinstance(h, dict) and h.get("text") and now - float(h.get("ts") or now) < 3 * 3600:
        bits.append(str(h["text"]))
    return "   ·   ".join(bits)


class Saver(xbmcgui.WindowXMLDialog):
    """Окно заставки с пейзажами, часами и строкой погоды."""

    class Exit(xbmc.Monitor):
        """Вызывает остановку, когда Kodi выключает заставку."""

        def __init__(self, cb):
            super().__init__()
            self.cb = cb

        def onScreensaverDeactivated(self):
            """Вызывает переданный обработчик выключения заставки."""
            self.cb()

    def onInit(self):
        """Ставит первый слот картинки и запускает цикл заставки."""
        self.stopped = threading.Event()
        self.exit_mon = self.Exit(self.stop)
        self.slot = "a"
        self.setProperty("slot", "a")
        threading.Thread(target=self.loop, daemon=True).start()

    def stop(self):
        """Помечает остановку и закрывает окно заставки."""
        if not self.stopped.is_set():
            self.stopped.set()
            self.close()

    def onAction(self, action):
        """Останавливает заставку по любому действию пульта."""
        self.stop()

    def _clock(self):
        hm = time.strftime("%H%M")
        if hm != getattr(self, "_hm", None):
            self._hm = hm
            for cid, ch in zip((201, 202, 204, 205), hm):
                self.getControl(cid).setImage(os.path.join(MEDIA, f"jarvis_d{ch}.png"), False)
            self.setProperty("date", ru_date())

    def _music(self):
        p = xbmc.Player()
        on = p.isPlayingAudio() if p.isPlaying() else False
        self.setProperty("music", "1" if on else "")

    def loop(self):
        """Обновляет часы, музыку и погоду и сменяет пейзажи по таймеру."""
        images = []
        next_at, info_at, scan_at = 0.0, 0.0, 0.0
        first = True
        while not self.stopped.is_set():
            now = time.time()
            try:
                self._clock()
                self._music()
                if now >= info_at:
                    info_at = now + 30
                    self.setProperty("info", info_line(read_info(), now))
                if now >= scan_at or not images:
                    scan_at = now + 600
                    fresh = collect([os.path.join(TV_DIR, "landscapes"), BUILTIN])
                    random.shuffle(fresh)
                    images = fresh or images
                if images and now >= next_at:
                    path, cap = images.pop(0)
                    images.append((path, cap))
                    nxt = "b" if self.slot == "a" else "a"
                    for cid in LAYERS[nxt]:
                        self.getControl(cid).setImage(path, False)
                    if not first:
                        self.stopped.wait(FADE_S)          # картинка успевает загрузиться
                    self.slot = nxt
                    self.setProperty("slot", nxt)
                    self.setProperty("caption", cap)
                    first = False
                    next_at = time.time() + SLIDE_S
            except Exception as e:                       # noqa: BLE001
                xbmc.log(f"[screensaver.jarvis] {e}", xbmc.LOGWARNING)
            self.stopped.wait(1.0)


if __name__ == "__main__":
    s = Saver("jarvis-screensaver.xml", PATH, "Default", "1080i")
    s.doModal()
    del s
