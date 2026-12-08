"""Команды с Pi через файлы в каталоге состояния (/var/lib/jarvis/*.request)."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import TYPE_CHECKING

from jarvis_speaker.audio.levels import read_wav_16k_mono
from jarvis_speaker.audio.volume import parse_request

if TYPE_CHECKING:
    from .app import App

log = logging.getLogger("app.requests")


class RequestsFs:
    """Выполняет команды, пришедшие файлами в каталог состояния."""
    def __init__(self, app: "App"):
        self.app = app

    def poll_requests(self):
        """Команды из консоли Pi приходят файлами в каталоге состояния
        (как `jarvis-speaker wake`): monitor.request, inject.wav, snapshot.request."""
        app = self.app
        d = app.store.dir
        req = d / "monitor.request"
        if req.exists():
            try:
                arg = req.read_text().strip() or str(app.cfg["debug"]["monitor_minutes"])
                req.unlink()
                url_file = d / "monitor.url"
                if arg in ("off", "0"):
                    app.monitor.stop()
                    url_file.unlink(missing_ok=True)
                else:
                    url = app.monitor.start(float(arg))
                    url_file.write_text(url + "\n")
                    os.chmod(url_file, 0o640)
            except Exception as e:
                log.error("Монитор: %s", e)
                (d / "monitor.url").write_text(f"ошибка: {e}\n")
        mreq = d / "mic.request"
        if mreq.exists():
            try:
                arg = mreq.read_text().strip().split()
                mreq.unlink()
                ch = {}
                if len(arg) >= 2:
                    key = {"pga": "pga_db", "adc": "adc_db", "digital": "adc_db", "gain": "gain_db",
                           "mix": "mix"}.get(arg[0])
                    if key:
                        ch[key] = arg[1] if key == "mix" else float(arg[1].replace(",", "."))
                info = app.mic_ctl.apply(ch) if ch else app.mic_ctl.describe()
                (d / "mic.info").write_text(json.dumps(info, ensure_ascii=False, indent=1))
                if ch:
                    app.link.send_json("event", name="mic", data=info)
            except (OSError, ValueError) as e:
                log.error("jarvis-speaker mic: %s", e)
        if app.training and time.time() - getattr(self, "_mic_sent", 0) > 2:
            # уровни каналов — стенду, пока идёт запись (раз в 2 с)
            app._mic_sent = time.time()
            app.link.send_json("event", name="mic", data=app.mic_ctl.describe())
        treq = d / "training.request"
        if treq.exists():
            try:
                arg = treq.read_text().strip().lower()
                treq.unlink()
                app.set_training(arg not in ("off", "0", "нет", "выкл"), "local")
            except OSError as e:
                log.error("Режим обучения: %s", e)
        if app.training and not app.monitor.running:
            # монитор выключили вручную или он упал: в режиме обучения он нужен стенду
            try:
                app.monitor.start(0)
                app._send_training()
            except Exception as e:
                log.error("Монитор для режима обучения не запустился: %s", e)
        if app.monitor.running is False and (d / "monitor.url").exists():
            (d / "monitor.url").unlink(missing_ok=True)
        inj = d / "inject.wav"
        if inj.exists():
            try:
                app._debug_inject(read_wav_16k_mono(str(inj)))
            except Exception as e:
                log.error("Подстановка записи: %s", e)
            inj.unlink(missing_ok=True)
        vreq = d / "volume.request"
        if vreq.exists():
            try:
                arg = vreq.read_text()
                vreq.unlink()
                v = parse_request(arg, app.volume.value)
                if v is None:
                    log.warning("jarvis-speaker volume: непонятное значение %r", arg.strip())
                else:
                    app.volume.set(v, "local")
            except OSError as e:
                log.error("Громкость: %s", e)
        snap = d / "snapshot.request"
        if snap.exists():
            snap.unlink(missing_ok=True)
            app.clips.save("snap", 10)
        mreq = d / "meteo.request"
        if mreq.exists():
            mreq.unlink(missing_ok=True)
            info = app.meteo.describe()
            info["last"] = app.meteo.last
            try:
                (d / "meteo.info").write_text(json.dumps(info, ensure_ascii=False, indent=1))
            except OSError as e:
                log.error("jarvis-speaker meteo: %s", e)
        app.meteo_tx.flush()            # повтор, если сервер не подтвердил пакет
        areq = d / "aec.request"
        if areq.exists():
            try:
                arg = areq.read_text().strip().lower()
                areq.unlink()
                ch = {"calibrate": {"calibrate": True}, "reset": {"reset": True},
                      "on": {"enabled": True}, "off": {"enabled": False}}.get(arg, {})

                def run(ch=ch):
                    info = app._apply_aec(ch, "local")
                    (d / "aec.info").write_text(json.dumps(info, ensure_ascii=False, indent=1))
                threading.Thread(target=run, daemon=True).start()
            except OSError as e:
                log.error("jarvis-speaker aec: %s", e)
        app.echo.tick()
        app.feed.flush(app._feed_info)
        app._agc_step()
        app.monitor.tick()


    def agc_step(self):
        """Раз в 0,5 с шаг кривой PGA. Фон и сигнал/шум уходят на панель раз в 2 с."""
        app = self.app
        try:
            ch = app.agc.step()
        except Exception:
            log.exception("АРУ")
            return
        if ch:
            app.monitor.add_event("info", {"text": f"АРУ: {app.agc.last_action} ({ch['reason']})"})
        if time.time() - app._agc_sent >= 2:
            app._agc_sent = time.time()
            app.link.send_json("event", name="mic", data=app.mic_ctl.describe())

    # ================= режим обучения =================


