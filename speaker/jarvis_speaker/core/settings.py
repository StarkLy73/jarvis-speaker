"""Настройки с сервера: volume/mic/aec/listen и связанные apply_*."""
from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .app import App

log = logging.getLogger("app.settings")


class Settings:
    """Применяет на колонке настройки, присланные сервером."""
    def __init__(self, app: "App"):
        self.app = app

    def apply_config(self, c: dict):
        """Настройки от сервера (welcome.config, config_update.set)."""
        app = self.app
        if "volume" in c:
            try:
                app.volume.set(c["volume"], "server")
            except (TypeError, ValueError):
                log.warning("Сервер прислал непонятную громкость: %r", c["volume"])
        if "sounds_volume" in c:
            try:
                lv = min(1.0, max(0.0, float(c["sounds_volume"])))
                if lv != app.sounds_level:
                    app.sounds_level = lv
                    app.volume.remember(sounds=lv)
            except (TypeError, ValueError):
                log.warning("Сервер прислал непонятный уровень звуков: %r", c["sounds_volume"])
        if "music_duck" in c:
            # 1.6.0: сервер сам приглушает музыку (wake_heard/wake_heard_end) и паузит
            # радио. Старый сервер этого ключа не шлёт — остаётся локальное приглушение.
            want = str(c.get("music_duck")) == "server"
            if want != app.music_duck_server:
                app.music_duck_server = want
                log.info("Музыку на время слушания приглушает %s",
                         "сервер" if want else "колонка")
        if isinstance(c.get("volume_hw"), dict):
            # amixer — не в потоке связи
            threading.Thread(target=app._apply_volume_hw, args=(c["volume_hw"],), daemon=True).start()
        if "led_brightness" in c:
            app.ring.set_brightness(c["led_brightness"])
        if isinstance(c.get("meteo"), dict):
            app._send_meteo_info(app.meteo.apply(c["meteo"]))
        if c.get("meteo_store"):
            # сервер (0.13.0+) хранит замеры: отдаём накопленное
            threading.Thread(target=app.meteo_tx.server_ready, daemon=True).start()
        if isinstance(c.get("listen"), dict):
            app._apply_listen(c["listen"])
        if isinstance(c.get("aec"), dict):
            # подстройка — ~7 с звука: не в потоке связи
            threading.Thread(target=app._apply_aec, args=(c["aec"], "server"), daemon=True).start()
        if isinstance(c.get("mic"), dict):
            # amixer — до 0,1 с: не в потоке связи под блокировкой
            threading.Thread(target=app._apply_mic, args=(c["mic"],), daemon=True).start()
        log.info("Настройки от сервера: %s", c)


    def apply_listen(self, d: dict):
        """Сервер 0.17.0+: проверка слова и строгость. barge с 0.28.26 всегда 0."""
        app = self.app
        with app._lock:
            app._listen = dict(d)
            app.barge.configure(d.get("barge_cfg") or {})
            pen = d.get("penalty")
            if isinstance(pen, dict):
                app.penalty.configure(**pen)
            elif pen is False:
                app.penalty.configure(enabled=False)
            app._apply_strict()
        if d.get("wake_confirm"):
            log.info("Сервер просит подтверждать кодовое слово — колонка это не делает")
        log.info("Слушание от сервера: перебивание %s, порог не ниже %s, шагов подряд %s",
                 "да" if d.get("barge") else "нет", d.get("min_threshold", "—"),
                 d.get("min_patience", "—"))

    # ================= эхоподавление =================


    def hw_gain(self) -> float:
        """Аппаратная громкость (регулятор платы) множителем: опорный сигнал эхоподавления —
        это то, что реально звучит, а не только программная часть."""
        app = self.app
        hw = app.volume.hw
        if hw is None or not hw.active or hw.hw_db is None:
            return 1.0
        return 10 ** (hw.hw_db / 20) if hw.hw_db > -120 else 0.0


    def aec_busy(self) -> str:
        """Возвращает причину, почему подстройку эха начинать нельзя, или пустую строку."""
        app = self.app
        if app.turn is not None or app.resolver.state not in ("ready",):
            return "колонка занята разговором"
        if app.out.is_busy():
            return "колонка сейчас играет — остановите музыку"
        if app.training:
            return "идёт режим обучения"
        return ""


    def apply_aec(self, d: dict, source: str = "server"):
        """Сервер 0.24.0+ / jarvis-speaker aec: настройки, подстройка, сброс. -> состояние."""
        app = self.app
        ec = app.echo
        if not ec.ok:
            return {"available": False, "reason": ec.reason}
        conf = {k: d[k] for k in ("enabled", "tail_ms", "res", "res_floor_db", "reference") if k in d}
        if conf:
            ec.configure(conf)
            log.info("Эхоподавление: настройки %s (%s)", conf, source)
        if d.get("reset"):
            ec.reset()
        if d.get("calibrate"):
            why = app._aec_busy()
            if why:
                ec.calib = {"ok": False, "error": why, "at": int(time.time())}
            else:
                app.sounds.quiet_until = max(app.sounds.quiet_until, time.time() + 9)
                app.link.send_json("event", name="aec", data=dict(ec.describe(), state="calibrating"))
                res = ec.calibrate(app.out, app.mic.mixer)
                if not res.get("ok"):
                    ec.calib = dict(res, at=int(time.time()))
                    log.warning("Эхоподавление: подстройка не удалась — %s", res.get("error"))
        info = ec.describe()
        app.link.send_json("event", name="aec", data=info)
        return info


    def apply_volume_hw(self, d: dict):
        """Сервер 0.23.0+: потолок аппаратного регулятора и режим (auto | software | имя)."""
        app = self.app
        hw = app.volume.hw
        if hw is None:
            return
        keep = {}
        try:
            if "ceiling_db" in d:
                hw.set_ceiling(float(d["ceiling_db"]))
                keep["hw_ceiling_db"] = hw.ceiling_cfg
            if d.get("mode") and str(d["mode"]) != hw.mode:
                hw.mode = str(d["mode"])[:40]
                hw.refresh()
                keep["hw_mode"] = hw.mode
        except (TypeError, ValueError):
            log.warning("Сервер прислал непонятные настройки регулятора: %r", d)
        app.volume._apply_hw()
        if keep:
            app.volume.remember(**keep)
        log.info("Регулятор громкости: %s", hw.describe())
        app.link.send_json("event", name="volume",
                            data={"volume": app.volume.value, "source": "server", "hw": hw.describe()})


    def apply_mic(self, ch: dict):
        """Применяет настройки микрофона и отправляет их серверу событием mic."""
        app = self.app
        d = app.mic_ctl.apply(ch)
        app.link.send_json("event", name="mic", data=d)


