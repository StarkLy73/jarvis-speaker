"""Разбор JSON-сообщений сервера (поле t) и маршрутизация в подсистемы."""
from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING

import jarvis_proto as proto

from jarvis_speaker import update as upd
from jarvis_speaker.core.dialog import DUCK_S, RESTORE_S
from jarvis_speaker.wake.deploy import DeployError

if TYPE_CHECKING:
    from .app import App

log = logging.getLogger("app.protocol")


class Protocol:
    """Разбирает JSON-сообщения сервера и передаёт их частям колонки."""
    def __init__(self, app: "App"):
        self.app = app

    def on_json(self, m: dict):
        """Обрабатывает одно сообщение сервера по полю t."""
        app = self.app
        t = m["t"]
        with app._lock:
            if t == "turn_stop":
                app._on_turn_stop(m)
            elif t == "tts_start":
                app._cancel_timer("think")
                own = bool(app.turn and m.get("turn") == app.turn["id"])
                if own:
                    app.turn["confirmed"] = True        # ответ на «Что случилось?» и т. п.
                    app._cancel_timer("verify")
                    app.out.duck_db = 0.0
                    app._own_stream = m.get("id", "")
                    app.barge.reset()
                app.out.start(m.get("id", ""), int(m.get("rate", proto.TTS_RATE)),
                               extra_db=app._turn_db if own else 0.0,
                               channels=int(m.get("channels") or 1), fmt=str(m.get("fmt") or "s16le"),
                               hold=bool(m.get("hold")))
                # Сервер шлёт полную шкалу и reply_db — куда поставить регулятор
                # на эту фразу. Ползунок и volume.json не меняются; после фразы
                # release() возвращает базовую громкость. Так звучали ответы,
                # когда слово было −80…−50 дБ (регулятор около −3 дБ, не 10%).
                db = m.get("reply_db")
                if own and isinstance(db, (int, float)):
                    app.volume.hold_target(float(db))
                elif app.volume._held:
                    app.volume.release()
                app.tv.on_stream(m.get("id", ""), own)
                if m.get("media") and not own:
                    # Радио и своя музыка. Открытый диалог их не превращает в ответ:
                    # иначе обрыв трека гасит «слушаю» сразу после слова.
                    app._media_id = m.get("id", "")
                    app._ensure_song_report()
                    if app.music_duck_server:
                        # 1.6.0: приглушение ведёт локальный env потока по команде сервера
                        app._media_ducked = None
                        if app.music_duck_on:
                            # музыка продолжается/началась во время диалога — сразу тише
                            app.out.fade_gain(app.dialog.music_duck_gain(), 0.0, app._media_id)
                            app._music_restore_pending = False
                        elif app._music_restore_pending:
                            # диалог закончился, пока музыка была на паузе:
                            # новый поток начинаем тихим и плавно поднимаем за 0,5 с
                            app.out.fade_gain(1.0, RESTORE_S, app._media_id,
                                              start=app.dialog.music_duck_gain())
                            app._music_restore_pending = False
                    elif app.turn is not None:
                        app._media_ducked = app._media_id
                        app.out.fade_gain(0.0, DUCK_S, app._media_id)
                    elif app._media_ducked:
                        # прошлый трек приглушали. Этот сервер снова прислал музыку:
                        # громкость поднимается к обычной за 0,5 с.
                        app.out.fade_gain(1.0, RESTORE_S, app._media_id, start=0.0)
                        app._media_ducked = None
                else:
                    app._media_id = None
                    app.barge.reset()
                    app.resolver.update(phase="speak")
            elif t == "tts_end" and m.get("abort"):
                # стоп, пауза, другой трек (сервер 0.15.1+): не доигрываем запас
                sid_ = m.get("id", "")
                app.tv.on_stream_end(sid_)
                if sid_ and sid_ == app._media_id:
                    app._media_id = None
                if sid_ and sid_ == app._media_ducked:
                    app._media_ducked = None
                if app.out.abort(sid_):
                    log.info("Звук остановлен по команде сервера (затухание %d мс)", app.out.fade_ms)
                    app.link.send_json("playback_done", id=sid_, aborted=True)
                    # Обрыв музыки во время «слушаю» диалог не закрывает.
                    # Закрывает только обрыв собственного ответа.
                    if sid_ and sid_ == app._own_stream and app.resolver.facts()["phase"] == "speak":
                        app._end_turn()
            elif t == "tts_end":
                app.tv.on_stream_end(m.get("id", ""))
                app.out.end()
                if m.get("follow_up") and app.turn is not None \
                        and app.cfg["dialog"].get("follow_up", True):
                    app._follow_stream = m.get("id")
            elif t == "wake_ok":
                app._on_wake_ok(m)
            elif t == "turn_end":
                # сервер закончил диалог без ответа (нет текста, пустой ответ)
                if app.turn and m.get("turn") == app.turn["id"]:
                    if m.get("reason") == "no_wake":
                        p = app.penalty.reject()
                        log.info("Сервер не услышал кодового слова — диалог отменён; порог "
                                 "на время выше на %.2f", p)
                    else:
                        log.info("Диалог завершён без ответа: %s", m.get("reason"))
                    if app._media_id is None:
                        app.out.stop()          # музыка, уже идущая своим потоком, остаётся
                    app._end_turn()
            elif t == "error":
                log.warning("Ошибка сервера: %s %s", m.get("code"), m.get("message", ""))
                app.out.stop()
                app._fail(m.get("code", "server_error"))
            elif t == "play_sound":
                app.sounds.play(m.get("name", ""))      # поправка реплики учтётся сама
            elif t == "meteo_ack":
                app.meteo_tx.on_ack(m)
            elif t == "config_update":
                app._apply_config(m.get("set", {}))
            elif t == "transcript":
                log.info("Распознано: %r", m.get("text", ""))
                app.tv.on_heard(m.get("text", ""))
            elif t == "caption":
                app.tv.on_reply(m.get("text", ""), bool(m.get("first")))
            elif t == "tv":
                app.tv.handle(m)
            elif t == "tv_info":
                app._on_tv_info(m)
            elif t == "command":
                if m.get("name") == "wake":
                    log.info("Команда с сервера: разбудить")
                    app._remote_wake = True
                elif m.get("name") == "music_duck":
                    # 1.6.0: сервер приглушает/возвращает музыку на диалоге (0,1 / 0,5 с)
                    app.dialog.server_music_duck(bool(m.get("on")), m.get("seconds"))
                elif m.get("name") == "meteo_frc":
                    try:
                        app.meteo.request_frc(int(m.get("ppm", 420)))
                    except (TypeError, ValueError):
                        log.warning("Калибровка CO2: непонятное значение %r", m.get("ppm"))
                elif m.get("name") == "wake_watch":
                    app.feed.watch(float(m.get("s") or 60))   # панель смотрит обратную связь
                elif m.get("name") == "training":
                    # монитор и звук — вне общей блокировки (set_training берёт её сам)
                    threading.Thread(target=app.set_training, args=(bool(m.get("on")), "server"),
                                     daemon=True).start()
                else:
                    log.debug("Неизвестная команда сервера: %s", m.get("name"))
            elif t in ("wake_file", "wake_apply", "wake_reset"):
                app._on_wake_deploy(m)
            elif t in ("update_file", "update_apply", "update_cancel"):
                app._on_update(m)
            elif t == "led":
                if "mode" in m:
                    app.set_dance(str(m.get("mode") or "") == "dance")
                if m.get("at") is not None:
                    app.schedule_beat(m.get("at"), (m.get("r", 255), m.get("g", 255), m.get("b", 255)))
                elif m.get("beat") is not None and hasattr(app.ring, "flash"):
                    app.ring.flash((m.get("r", 255), m.get("g", 255), m.get("b", 255)))
            elif t == "media_go":
                app.out.release(str(m.get("id") or ""))
            elif t == "media_nudge":
                try:
                    app.out.nudge(str(m.get("id") or ""), float(m.get("error_s") or 0))
                except (TypeError, ValueError):
                    pass
            elif t == "phase":
                # Сервер сообщает фазу реплики: «думаю» держится, пока считается ответ
                # (в том числе после короткого подтверждения), а «говорю» включается
                # только по настоящему звуку (tts_start) или явной фазе speak.
                ph = str(m.get("phase") or "")
                tr = app.turn
                if tr is not None and m.get("turn") in (None, "-", tr.get("id")) \
                        and tr.get("confirmed", True):
                    if ph in ("stt", "llm", "think"):
                        app.resolver.update(phase="think")
                    elif ph == "speak":
                        app.resolver.update(phase="speak")
            else:
                log.debug("Неизвестный тип сообщения: %s", t)


    def on_tv_info(self, m: dict):
        """Погода для заставки и пейзажи с сервера (адрес сервера и токен — свои)."""
        app = self.app
        d = dict(m.get("data") or {})
        land = d.get("landscapes")
        srv = getattr(app.link, "server", None)
        if isinstance(land, dict) and srv:
            land = dict(land)
            land["url"] = f"http://{srv[0]}:{srv[1]}{land.get('path') or '/tv/landscapes'}"
            land["headers"] = {"X-Jarvis-Speaker": app.store.speaker_id(),
                               "Authorization": "Bearer " + app.store.get_token()}
            d["landscapes"] = land
        else:
            d.pop("landscapes", None)
        app.tv.on_info(d)


    def on_update(self, m: dict):
        """Передаёт кусок архива, установку или отмену обновления и шлёт ошибку серверу."""
        app = self.app
        t = m["t"]
        try:
            if t == "update_file":
                app.updater.on_file(m)
            elif t == "update_apply":
                app.updater.apply(m)
            else:
                app.updater.cancel()
        except (upd.UpdateError, ValueError, OSError) as e:
            log.error("Обновление: %s", e)
            app.link.send_json("event", name="update",
                                data={"state": "failed", "error": str(e), "at": int(time.time())})


    def on_wake_deploy(self, m: dict):
        """wake_file / wake_apply / wake_reset от сервера (поток связи)."""
        app = self.app
        t = m["t"]
        try:
            if t == "wake_file":
                app._deploy.on_file(m)
                return
            if t == "wake_reset":
                app._deploy.reset()
                log.info("Сервер вернул модели кодового слова из speaker.toml")
            else:
                app._deploy.apply(m)
        except (DeployError, ValueError, OSError) as e:
            log.error("Модели с сервера: %s", e)
            app.link.send_json("event", name="wake_models",
                                data={"ok": False, "deploy": m.get("deploy", ""), "error": str(e)})
            return
        # новый детектор грузится в фоне (ONNX ~0,5 с на Pi), потом подменяется
        threading.Thread(target=app._reload_detector, args=(m.get("deploy", ""), t),
                         daemon=True, name="wake-reload").start()


