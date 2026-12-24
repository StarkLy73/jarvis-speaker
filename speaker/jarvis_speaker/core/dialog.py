"""Диалоговая машина: кадры микрофона, turn, кодовое слово поверх ответа, follow_up.

С 0.13.8 ответ и сигнал обрывает только новое кодовое слово (_cut_for_wake).
Порога по громкости нет, фильтр «это голос» на этом срабатывании пропускается.
_consider_barge и barge_in оставлены, on_frame их не вызывает: на живой колонке
запас 3 дБ над своим эхом обрывал ответ через 4 с.
"""
from __future__ import annotations

import base64
import logging
import math
import time
from typing import TYPE_CHECKING

import jarvis_proto as proto

from jarvis_speaker.audio.levels import frame_db
from jarvis_speaker.audio.sounds import HEARD_DB
from jarvis_speaker.wake import gate as wake_gate
from jarvis_speaker.wake.confirm import POST_MS, CommandCapture, confirm_pcm
from jarvis_speaker.wake.level import WakeNorm
from jarvis_speaker.wake.oww import model_window_samples

DUCK_S = 0.1          # музыка уходит в тишину за 0,1 с, когда слово принято поверх неё
                      # (новый сервер приглушает сам ещё быстрее — по wake_heard)
RESTORE_S = 0.5       # и возвращается к прежней громкости за 0,5 с после разговора

if TYPE_CHECKING:
    from .app import App

log = logging.getLogger("app.dialog")


def capture_gain_db(app) -> float:
    """Сколько децибел сейчас добавляют усилители микрофона.

    PGA и цифра карты — до АЦП, цифра колонки и хвост авторегулятора — уже в кадре.
    Уровень слова и фон приходят на сервер без этой добавки: иначе крутилка
    усиления выглядит как более громкий голос. В рабочих диалогах это было
    37…52 дБ, и слово оставалось в −80…−50 дБ. С 0.13.15 смена PGA не гасится
    цифровой поправкой: в кадре то усиление, которое стоит на плате, и оно же
    входит в эту сумму.
    """
    total = 0.0
    ctl = getattr(app, "mic_ctl", None)
    mixer = getattr(ctl, "mixer", None) if ctl is not None else None
    for kind in ("pga", "adc"):
        st = (getattr(mixer, "stages", None) or {}).get(kind)
        if st is None or not hasattr(st, "describe"):
            continue
        db = st.describe().get("db")
        if isinstance(db, (int, float)):
            total += float(db)
    mic = getattr(app, "mic", None)
    gain = float(getattr(mic, "gain", 1.0) or 0.0)
    if gain > 0.0:
        total += 20.0 * math.log10(gain)
    total += float(getattr(mic, "comp_db", 0.0) or 0.0)
    return total


class Dialog:
    """Ведёт реплику: кадры микрофона, кодовое слово и конец диалога."""
    def __init__(self, app: "App"):
        self.app = app
        self.wake_norm = WakeNorm()
        self._pending = None
        self._heard_cue = False
        self._early_wake_word = None        # слово, уже сообщённое серверу (wake_heard) до turn_start

    def _announce_wake(self, word: str = "") -> None:
        """Сообщить серверу о кодовом слове заранее, до turn_start.

        1.6.0: сервер по wake_heard успевает приглушить музыку за 0,1 с, пока
        колонка ещё проверяет слово или записывает фразу. То же слово повторно
        не шлём; если висело другое — сначала закрываем его (wake_heard_end).
        """
        app = self.app
        if app.training or getattr(app, "link", None) is None:
            return
        word = word or ""
        if self._early_wake_word == word:
            return
        if self._early_wake_word is not None:
            self._end_early_wake()
        self._early_wake_word = word
        app.link.send_json("event", name="wake_heard", data={"word": word})
        # 1.6.0: музыку локально приглушаем сразу по детекции — буфер колонки ~1 с,
        # команда сервера дойдёт позже и только для остальных колонок
        if app.music_duck_server:
            self.server_music_duck(True)

    def _end_early_wake(self) -> None:
        """Раннее слово не привело к реплике: закрыть его и дать серверу вернуть музыку."""
        app = self.app
        if self._early_wake_word is None:
            return
        self._early_wake_word = None
        if not app.training and getattr(app, "link", None) is not None:
            app.link.send_json("event", name="wake_heard_end", data={})
        if app.music_duck_server:
            self.server_music_duck(False)

    def _clear_early_wake(self) -> None:
        """Снять раннее слово без сообщения: turn_start уже уведомил сервер."""
        self._early_wake_word = None

    def abort_turn(self, **facts):
        """Связь потеряна или диалог сорван: гасим всё, что связано с ним."""
        app = self.app
        app.volume.release()
        app._follow_stream = None
        app._own_stream = None
        app.out.duck_db = 0.0
        app._media_ducked = None
        app._cancel_all_timers()
        app.out.stop()
        app.turn = None
        app._reset_wake()
        self._drop_beam()
        self._ask_hearing_release()
        self._end_early_wake()
        app.resolver.update(phase=None, **facts)


    def end_turn(self):
        """Закрывает реплику и, если продолжения нет, возвращает приглушённую музыку."""
        app = self.app
        app.volume.release()
        app._turn_db_until = time.time() + 3
        app._own_stream = None
        app.out.duck_db = 0.0
        app._cancel_all_timers()
        app.turn = None
        app.resolver.update(phase=None)
        app._reset_wake()
        if not app._follow_stream:          # продолжение реплики — тот же разговор, луч остаётся
            self._drop_beam()
            self.restore_media()
            self._ask_hearing_release()
        app._mic_quiet_until = time.time() + 0.3


    def fail(self, code: str):
        """Обрывает реплику, останавливает звук и включает состояние ошибки."""
        app = self.app
        app.volume.release()
        log.warning("Ошибка диалога: %s", code)
        with app._lock:
            app._follow_stream = None
            app._own_stream = None
            app.out.duck_db = 0.0
            app._media_ducked = None
            app._turn_db_until = time.time() + 3
            app.out.stop()
            app._cancel_all_timers()
            app.turn = None
            app._reset_wake()
            self._drop_beam()
            self._ask_hearing_release()
            self._end_early_wake()
            app.resolver.update(phase=None, error_until=time.time() + 1.5)
            app._set_timer("err", 1.6, app.resolver.refresh)

    # ================= микрофон =================


    def media_playing(self) -> bool:
        """Играет радио или своя музыка с сервера (не ответ): кодовое слово слушаем поверх."""
        app = self.app
        return (app._media_id is not None and app.out.is_busy()
                and bool(app.cfg["wake"].get("during_media", True)))


    def can_listen(self) -> bool:
        """Возвращает, можно ли слушать слово: колонка в ready и паузы после звука прошли."""
        app = self.app
        now = time.time()
        return (app.resolver.state == "ready"
                and (not app.out.is_busy() or app._media_playing())
                and now >= app.sounds.quiet_until
                and now >= app._mic_quiet_until)


    def _own_playback(self) -> bool:
        """Колонка сама говорит или звонит. Музыка — нет: её кодовое слово и так слышит."""
        app = self.app
        if app._media_id is not None:
            return False
        return app.resolver.facts()["phase"] == "speak" and app.out.is_busy()

    def _drop_beam(self):
        self._pending = None
        arr = getattr(self.app.mic, "array", None)
        if arr is not None:
            arr.release()

    def _ask_hearing_release(self):
        ear = getattr(self.app, "_hearing_in", None)
        if ear is not None:
            ear.ask_release()

    def _beam_on(self) -> bool:
        return getattr(self.app.mic, "array", None) is not None

    def on_frame(self, frame: bytes):
        """Отдаёт кадр в открытую реплику или проверяет на нём кодовое слово."""
        app = self.app
        if self._pending is not None:
            self._pending.push(frame)
            if self._pending.ready():
                self._finish_confirm()
            return
        with app._lock:
            if app.turn is not None and app.turn["streaming"]:
                app.link.send_binary(frame)
                return
            # Ответ и сигнал обрывает только новое кодовое слово, без порога по громкости.
            # Обычная фраза, даже громкая, звук не останавливает.
            interrupt = self._own_playback()
            if app.turn is not None and not interrupt:
                return
            if not interrupt and not app._can_listen():
                if app.resolver.state == "ready":
                    return      # короткая пауза после ответа/тона: срабатывание не теряем
                if app.wake.pending() or app._remote_wake:
                    log.info("Кодовое слово проигнорировано: колонка сейчас в состоянии «%s» "
                             "(слушать можно только в «ready»)", app.resolver.state)
                    app.feed.event("ignored", state=app.resolver.state)
                app._reset_wake()
                app._remote_wake = False
                return
            remote, app._remote_wake = app._remote_wake, False   # «разбудить» из панели
            gen = app._wake_gen
            det = app.wake          # сервер может подменить детектор (новые модели)
        # Детектор считает вне общей блокировки: расчёт нейросети (несколько мс)
        # не задерживает сообщения сервера. Детектор вызывается только из этого потока.
        # Пока эхоподавление снимает музыку, слово в кадре слишком тихое для модели:
        # детектору — копия, поднятая к обычному уровню. На сервер уходит исходный кадр.
        echo = app.echo
        playing = bool(getattr(echo, "ok", False) and echo.enabled and echo.active())
        heard = det.feed(self.wake_norm.apply(frame, playing))
        if not (heard or remote):
            return
        # Во время ответа порога по громкости нет: модель уже узнала кодовое слово.
        if heard and not interrupt and getattr(det, "word", "") != "manual" and getattr(det, "fire_tail", None) is not None:
            # шорох, стук, шуршание — не голос: даже не будим сервер
            g = wake_gate.analyze(det.fire_tail, app.mic.meter.floor_db,
                                  (app.cfg["wake"].get("gate") or {}) | (app._listen.get("gate") or {}))
            if not g["ok"]:
                log.info("Кодовое слово «%s» (оценка %.2f) отброшено: %s (громко %.2f с, голос %.2f с)",
                         det.word, float(getattr(det, "score", 0) or 0), g["why"],
                         g.get("active_s", 0), g.get("voiced_s", 0))
                app.monitor.add_event("info", {"text": f"срабатывание отброшено: {g['why']}"})
                app.feed.event("gate", word=det.word, score=round(float(getattr(det, "score", 0) or 0), 3),
                                why=g["why"], active_s=g.get("active_s"), voiced_s=g.get("voiced_s"))
                return
        with app._lock:
            # пока считали, состояние могло измениться (связь, диалог, тон, модели)
            if heard and gen == app._wake_gen and self._own_playback():
                self._cut_for_wake(det)
                return
            if app.turn is None and gen == app._wake_gen and app._can_listen():
                if heard:
                    # 1.6.0: заранее сказать серверу о слове — он успевает приглушить музыку
                    self._announce_wake(getattr(det, "word", ""))
                if heard and self._beam_on() and getattr(det, "word", "") not in ("manual", "panel") and not (remote and not heard):
                    self._arm_confirm(det, gen)
                    return
                self._open_turn(det, remote, heard)
            else:
                log.info("Кодовое слово проигнорировано: состояние изменилось")
                app.feed.event("ignored", state="изменилось, пока считали")

    def music_duck_gain(self) -> float:
        """Множитель потока музыки, чтобы абсолютная громкость стала минимальной (≈25%, −12 дБ)."""
        app = self.app
        min_level = 10 ** (-12.0 / 20.0)
        try:
            db = float(app.volume.total_db())
            level = 10 ** (db / 20.0) if db > -1000 else 0.0
        except Exception:  # noqa: BLE001
            level = 0.0
        return min(1.0, min_level / max(level, min_level))

    def server_music_duck(self, on: bool, seconds=None, restore_seconds=None) -> None:
        """Локальное приглушение музыки по команде сервера (колонка 1.6.0+, music_duck=server).

        Вниз — за 0.1 с до минимальной абсолютной громкости (25% полной шкалы),
        вверх — за 0.5 с. Работает по уже присланному потоку, поэтому слышно сразу,
        без задержки на буфер ~1 с. Если музыка на паузе (идёт речь), состояние
        запоминается и применится к следующему потоку музыки.
        """
        app = self.app
        if not app.music_duck_server:
            return
        if on:
            if app.music_duck_on:
                return
            app.music_duck_on = True
            app._music_restore_pending = False
            sid = app._media_id
            if sid:
                secs = DUCK_S if seconds is None else max(0.0, float(seconds))
                gain = self.music_duck_gain()
                app.out.fade_gain(gain, secs, sid)
                log.info("Музыка тише (%.0f%% полной шкалы) за %.1f с", gain * 100, secs)
            return
        if not app.music_duck_on and not app._music_restore_pending:
            return
        app.music_duck_on = False
        secs = RESTORE_S if restore_seconds is None else max(0.0, float(restore_seconds))
        if restore_seconds is None and seconds is not None:
            secs = max(0.0, float(seconds))
        sid = app._media_id
        if sid and app.out.playing_id() == sid:
            app.out.fade_gain(1.0, secs, sid)
            app._music_restore_pending = False
            log.info("Музыка возвращается за %.1f с", secs)
        else:
            app._music_restore_pending = True

    def silence_media(self) -> None:
        """В слушании музыка и речь становятся тише. Поток музыки не трогаем.

        Что играть и когда остановить — решает сервер. Колонка только уводит
        громкость в тишину и после разговора возвращает её на место.
        При music_duck_server музыку приглушает сам сервер (PCM-гейн и пауза),
        колонка лишь затишает поток своей речи (cur != sid).
        """
        app = self.app
        sid = app._media_id
        cur = app.out.playing_id()
        if sid and not app.music_duck_server:
            log.info("Слушаю: музыка затихает за %.1f с", DUCK_S)
            app._media_ducked = sid
            app.out.fade_gain(0.0, DUCK_S, sid)
        if cur and cur != sid:
            log.info("Слушаю: речь затихает за %.1f с", DUCK_S)
            app.out.fade_gain(0.0, DUCK_S, cur)


    def restore_media(self) -> None:
        """Вернуть приглушённую музыку к той громкости, с которой она играла."""
        app = self.app
        if app.music_duck_server:
            app._media_ducked = None        # громкость ведёт сервер, колонка ничего не трогает
            return
        sid = app._media_ducked
        if not sid or app._media_id != sid or app.out.playing_id() != sid:
            return
        log.info("Музыка возвращается к прежней громкости за %.0f с", RESTORE_S)
        app.out.fade_gain(1.0, RESTORE_S, sid)
        app._media_ducked = None


    def _open_turn(self, det, remote, heard):
        app = self.app
        self._clear_early_wake()            # turn_start сейчас сам уведомит сервер о слове
        self.silence_media()
        if remote and not heard:
            app._start_turn("panel")
            app.feed.event("fire", word="panel", turn=app.turn["id"])
        else:
            app._start_turn(det.word, style=getattr(det, "style", None),
                             style_p=getattr(det, "style_p", None) or {})
            thr = det.threshold(det.word) if hasattr(det, "threshold") and det.word in getattr(det, "thresholds", {}) else None
            app.feed.event("fire", word=det.word, turn=app.turn["id"],
                            score=round(float(getattr(det, "score", 0) or 0), 3),
                            threshold=None if thr is None else round(thr, 3),
                            style=getattr(det, "style", None), verify=not app.turn.get("confirmed", True))
            app._send_wake_clip(det)

    def _arm_confirm(self, det, gen):
        """Порог — точка на шкале. Фраза после него пишется сразу, проверка слова идёт следом."""
        app = self.app
        post = int(POST_MS * int(app.cfg["audio"]["mic_rate"]) / 1000)
        cap = CommandCapture(post)
        cap.active = True
        cap.det = det
        cap.gen = gen
        self._pending = cap
        app.mic.array.hold_current()
        log.info("Кодовое слово «%s»: держу луч, записываю фразу, проверяю сдвиги", getattr(det, "word", ""))

    def _finish_confirm(self):
        cap = self._pending
        self._pending = None
        if cap is None:
            return
        app = self.app
        det = cap.det
        arr = getattr(app.mic, "array", None)
        if arr is None:
            cap.finish(False)
            self._end_early_wake()
            return
        look = det.model_window_samples() if hasattr(det, "model_window_samples") else model_window_samples(16)
        gain = float(getattr(app.mic, "gain", 1.0) or 1.0)
        try:
            pcm, level = arr.render_wake(look, cap.need, gain)
        except Exception:
            log.exception("луч по кодовому слову")
            arr.release()
            cap.finish(False)
            self._end_early_wake()
            return
        word = getattr(det, "word", "") or ""
        thr = 0.5
        if hasattr(det, "threshold") and word in getattr(det, "thresholds", {}):
            thr = float(det.threshold(word))

        def score(chunk, det=det):
            if hasattr(det, "score_pcm"):
                return det.score_pcm(chunk)
            return float(getattr(det, "score", 0.0) or 0.0)

        ok, scores = confirm_pcm(pcm, score, thr)
        cap.finish(ok)
        if not ok:
            log.info("Кодовое слово не подтвердилось на сдвигах 0/+40/+80 мс: %s",
                     ", ".join(f"{s:.2f}" for s in scores))
            arr.release()
            self._end_early_wake()
            return
        app.mic.wake_level_db = float(level)
        with app._lock:
            if app.turn is not None or cap.gen != app._wake_gen or not app._can_listen():
                arr.release()
                app.mic.wake_level_db = None
                log.info("Кодовое слово проигнорировано: состояние изменилось")
                self._end_early_wake()
                return
            self._open_turn(det, False, True)


    def send_wake_clip(self, det):
        """0.8.1: звук срабатывания (~2 с до него) — серверу для дообучения: по итогу
        разговора сервер решит, верное это было срабатывание или ложное."""
        app = self.app
        tail = getattr(det, "fire_tail", None)
        if tail is None:
            tail = getattr(det, "_tail", None)
        if app.turn is None or tail is None or len(tail) < 8000 or \
                not (app.cfg.get("wake", {}) or {}).get("send_clip", True):
            return
        try:
            pcm = base64.b64encode(tail.astype("<i2").tobytes()).decode("ascii")
            app.link.send_json("event", name="wake_clip", data={
                "turn": app.turn["id"], "rate": 16000, "pcm": pcm,
                "word": det.word, "score": round(float(getattr(det, "score", 0.0) or 0.0), 3),
                "style": getattr(det, "style", None), "style_p": getattr(det, "style_p", None) or {}})
        except Exception as e:  # noqa: BLE001
            log.debug("Звук срабатывания не отправлен: %s", e)


    def open_from_hearing(self, word: str, phrase: bytes, score: float = 0.0):
        """Слух уже проверил слово и собрал фразу. Колонка открывает диалог и рисует кольцо."""
        app = self.app
        size = app.mic.frame_bytes
        frames = []
        for i in range(0, len(phrase) - size + 1, size):
            frames.append(phrase[i:i + size])
        if frames:
            app.mic.wake_level_db = frame_db(frames[-1])
            for frame in frames:
                app.mic.remember(frame)
        with app._lock:
            interrupt = self._own_playback()
            if app.turn is not None and not interrupt:
                return
            if not interrupt and not app._can_listen() and not self._heard_cue:
                log.info("Фраза слуха проигнорирована: колонка в «%s»", app.resolver.state)
                return
            if interrupt:
                sid = app._own_stream or app.out.playing_id()
                log.info("Слух поверх ответа%s", f" «{word}»" if word else "")
                app.out.stop()
                if sid:
                    app.link.send_json("playback_done", id=sid, aborted=True)
                app._cancel_all_timers()
                app.turn = None
            if hasattr(app.wake, "score"):
                app.wake.score = float(score)
            self._clear_early_wake()        # turn_start сейчас сам уведомит сервер о слове
            self.silence_media()
            self.start_turn(word or getattr(app.wake, "name", "") or "jarvis", frames=frames)

    def start_turn(self, word="", follow_up=False, style=None, style_p=None, barge=False,
                   frames=None):
        """Открывает реплику и шлёт серверу turn_start вместе с уже записанным звуком."""
        app = self.app
        self.silence_media()                # слушание всегда тише музыки и речи ассистента
        app.tv.on_interrupt()               # прежний ответ на экране больше не печатается
        tid = proto.new_id()
        app.turn = {"id": tid, "streaming": True, "confirmed": True, "stopped": False,
                     "barge": barge, "ack": True}
        app._follow_stream = None
        app._own_stream = None
        if barge:
            follow_up = True                 # громкость и обращение — как у прерванного ответа
        wc = getattr(app.wake, "cfg_wake", None) or app.cfg["wake"]
        if not follow_up:                    # продолжение — с громкостью прежней реплики
            vdb = wc.get("volume_db", {}) or {}
            sdb = wc.get("style_volume_db", {}) or {}
            try:
                db = sdb[style] if style and style in sdb else vdb.get(word, 0.0)
                app._turn_db = max(-30.0, min(12.0, float(db)))
            except (TypeError, ValueError):
                app._turn_db = 0.0
            if app._turn_db:
                log.info("Громкость ответа на эту реплику: %+.0f дБ («%s»%s)", app._turn_db, word,
                         f", {style}" if style else "")
            if style and (wc.get("style_ack", {}) or {}).get(style) is False:
                app.turn["ack"] = False          # «ответить без звукового сигнала»
        a = app.cfg["audio"]
        if frames is not None:
            pre = frames
            self._show_listening(word, style, tid, hearing=True)
        elif barge:
            # громкий голос уже звучит: серверу — и его начало
            pre = app._preroll(int(app.barge.cfg["preroll_ms"]))
            log.info("Слушаю того, кто перебил, диалог %s", tid)
            app.resolver.update(phase="listen")
        elif follow_up:
            # только то, что записано уже после ответа (свой голос серверу не нужен)
            pre = app._preroll(int(app.cfg["dialog"]["follow_up_preroll_ms"]))
            log.info("Продолжение разговора: слушаю без кодового слова, диалог %s", tid)
            app.resolver.update(phase="listen")
        else:
            # слово целиком и то, что сказано сразу за ним: сервер слышит фразу с начала
            pre = app._preroll(int(app.cfg["wake"].get("preroll_ms", 2000)))
            self._show_listening(word, style, tid)
        msg = {"turn": tid, "rate": a["mic_rate"],
               "wake_word": "barge" if barge else ("follow_up" if follow_up else (word or app.wake.name)),
               "preroll_ms": len(pre) * a["chunk_ms"]}
        if style:
            msg["wake_style"] = style
            if style_p:
                msg["wake_style_p"] = style_p
        if not follow_up:
            # чтобы сервер выбрал колонку, которая слышала лучше (несколько колонок)
            # уровень самого слова (последние 0,6 с), а не всей записи до него.
            # Кадр уже после всех усилителей: вычитаем их, иначе слово «громче»,
            # когда выкручен PGA, хотя в комнате так же тихо.
            near = pre[-max(1, int(a["preroll_ms"]) // a["chunk_ms"]):]
            gain = capture_gain_db(app)
            wake_lv = getattr(app.mic, "wake_level_db", None)
            if wake_lv is not None:
                peak = float(wake_lv) - gain
                app.mic.wake_level_db = None
            else:
                peak = max((frame_db(f) for f in near), default=-100.0) - gain
            msg.update(wake_score=round(float(getattr(app.wake, "score", 0.0) or 0.0), 3),
                       level_db=round(peak, 1), mic_gain_db=round(gain, 1))
            floor = app.mic.meter.floor_db
            if floor is not None:
                msg["floor_db"] = round(floor - gain, 1)
        app.link.send_json("turn_start", **msg)
        for f in pre:
            app.link.send_binary(f)
        app._set_timer("maxlisten", app.cfg["timeouts"]["listen_max_s"],
                        lambda: app._on_timeout(tid, "listen_timeout"))
        # 1.6.1: общий сторож реплики — диалог не может длиться бесконечно,
        # даже если сервер замолчал или колонка не получила конца потока
        turn_s = float(app.cfg["timeouts"].get("turn_s", 30) or 0)
        if turn_s > 0:
            app._set_timer("turn", turn_s, lambda: app._on_timeout(tid, "turn_timeout"))


    def _cut_for_wake(self, det):
        """Кодовое слово во время ответа или сигнала: звук гаснет, начинается новый диалог."""
        app = self.app
        word = getattr(det, "word", "") or ""
        sid = app._own_stream or app.out.playing_id()
        log.info("Кодовое слово поверх ответа%s", f" «{word}»" if word else "")
        app.out.stop()
        if sid:
            app.link.send_json("playback_done", id=sid, aborted=True)
        app._cancel_all_timers()
        app.turn = None
        app.barge.reset()
        app._start_turn(word, style=getattr(det, "style", None),
                        style_p=getattr(det, "style_p", None) or {})
        thr = (det.threshold(det.word) if hasattr(det, "threshold")
               and det.word in getattr(det, "thresholds", {}) else None)
        app.feed.event("fire", word=det.word, turn=app.turn["id"],
                       score=round(float(getattr(det, "score", 0) or 0), 3),
                       threshold=None if thr is None else round(thr, 3),
                       style=getattr(det, "style", None),
                       verify=not app.turn.get("confirmed", True))
        app._send_wake_clip(det)

    def _consider_barge(self) -> bool:
        """Старый обрыв по громкости. С 0.13.8 on_frame сюда не заходит.

        У ответа диалога есть turn. У звонка таймера его нет: сервер просто шлёт
        звук, фаза «speak». Музыку и радио этот путь не трогал.
        """
        app = self.app
        if app._media_id is not None or not app._barge_on():
            return False
        if app.resolver.facts()["phase"] != "speak" or not app.out.is_busy():
            return False
        if not app.barge.feed(app.mic.meter.level_db,
                              app.out.recent_db(float(app.barge.cfg["out_window_s"])),
                              app.mic.meter.floor_db):
            return False
        app._barge_in()
        return True


    def barge_in(self):
        """Старый путь: громкий голос поверх ответа. С 0.13.8 не вызывается.

        Новый зов идёт через _cut_for_wake и стартует обычным кодовым словом,
        без wake_word=\"barge\" и без порога по уровню микрофона.
        """
        app = self.app
        sid = app._own_stream or app.out.playing_id()
        log.info("Перебили голосом: %s", app.barge.last)
        app.feed.event("barge", **app.barge.last)
        app.out.stop()
        if sid:
            app.link.send_json("playback_done", id=sid, aborted=True)
        app._cancel_all_timers()
        app.turn = None
        app.barge.reset()
        app._start_turn(barge=True)


    def follow_up(self, stream_id):
        """Ответ доигран, сервер просил слушать дальше: начинаем реплику сами."""
        app = self.app
        with app._lock:
            if app._follow_stream != stream_id:
                return
            app._follow_stream = None
            if app.turn is not None or not app._can_listen():
                log.info("Продолжение разговора пропущено: колонка в состоянии «%s»%s",
                         app.resolver.state, ", играет звук" if app.out.is_busy() else "")
                self._drop_beam()
                return
            app._reset_wake()
            app._start_turn(follow_up=True)


    def wake_to_listen(self, tid):
        """Переводит эту реплику из фазы wake в listen."""
        app = self.app
        with app._lock:
            if app.turn and app.turn["id"] == tid and \
                    app.resolver.facts()["phase"] == "wake":
                app.resolver.update(phase="listen")


    def on_timeout(self, tid, code):
        """Отменяет реплику по таймеру: без подтверждения слова тихо, иначе как ошибку."""
        app = self.app
        with app._lock:
            if app.turn and app.turn["id"] == tid:
                app.link.send_json("turn_cancel", turn=tid, reason=code)
                self._end_early_wake()
                if not app.turn.get("confirmed", True):
                    # слово так и не подтвердили: никто ничего не видел — тихо выходим
                    log.info("Кодовое слово не подтверждено сервером (%s): жду дальше", code)
                    app._end_turn()
                else:
                    app._fail(code)

    # ================= сообщения сервера =================


    def show_weak(self, score: float) -> None:
        """Слабое слово во время музыки. Кольцо показывает оценку, «слушаю» ещё нет.

        Музыка не приглушается и тон не играет: слово пока только проверяется.
        """
        app = self.app
        try:
            score = max(0.0, min(1.0, float(score)))
        except (TypeError, ValueError):
            score = 0.0
        with app._lock:
            if app.turn is not None or app.resolver.state != "ready":
                return
            app._scout_on = True
            app.ring.scout = score
            app._ring_state = "scout"
        app.ring.set_state("scout", fade=0.25)
        log.info("Слабое слово, оценка %.2f: шесть белых", score)

    def clear_scout(self) -> None:
        """Перепроверка не подтвердила слово: белые гаснут, кольцо возвращается."""
        app = self.app
        with app._lock:
            if not app._scout_on:
                return
            app._scout_on = False
            app._ring_state = None
        app._apply_ring()

    def cue_heard(self, word: str = "") -> None:
        """Детектор только что сработал. Кольцо и тон — сразу, фраза приедет следом."""
        app = self.app
        with app._lock:
            if self._heard_cue or app.turn is not None or not app._can_listen():
                return
            self._heard_cue = True
            self.silence_media()
            self._announce_wake(word)       # 1.6.0: сервер заранее приглушает музыку
        log.info("Детектор «%s»: слушаю", word or "слово")
        app.resolver.update(phase="listen")
        if app.cfg["sounds"].get("wake_ack", True):
            app.sounds.play("heard", extra_db=HEARD_DB)

    def drop_heard_cue(self) -> None:
        """Проверка сдвигов не прошла: тон уже был, кольцо возвращаем в покой."""
        app = self.app
        with app._lock:
            cued = self._heard_cue
            self._heard_cue = False
            self._end_early_wake()          # раннее слово не подтвердилось — сервер вернёт музыку
            if cued and app.turn is None and app.resolver.facts()["phase"] == "listen":
                app.resolver.update(phase=None)
                self.restore_media()

    def _show_listening(self, word, style, tid, hearing=False):
        """Кольцо «слушаю». Тон уже сыгран в момент детектора, второй раз не повторяем."""
        app = self.app
        where = " от слуха" if hearing else ""
        log.info("Кодовое слово%s%s%s, диалог %s: сервер слушает",
                 where, f" «{word}»" if word else "", f" ({style})" if style else "", tid)
        already = self._heard_cue
        self._heard_cue = False
        app.resolver.update(phase="listen")
        if already:
            return
        if app.turn.get("ack", True) and app.cfg["sounds"].get("wake_ack", True):
            app.sounds.play("heard", extra_db=HEARD_DB)


    def on_wake_ok(self, m):
        """Старый сервер ещё присылает wake_ok. Слово уже принято на колонке."""
        app = self.app
        tr = app.turn
        if not tr or m.get("turn") != tr["id"] or tr.get("confirmed"):
            return
        tr["confirmed"] = True
        app._cancel_timer("verify")
        app.penalty.confirmed()
        log.info("Кодовое слово подтверждено сервером%s", f" («{m['heard']}»)" if m.get("heard") else "")
        if tr.get("stopped"):
            app.resolver.update(phase="think")
            app._set_timer("think", app.cfg["timeouts"]["think_s"],
                            lambda: app._fail("think_timeout"))
        else:
            app.resolver.update(phase="listen")
        if m.get("quiet") and tr.get("ack", True) and app.cfg["sounds"].get("wake_ack", True):
            app.sounds.play("ack")          # позвали и ждут: короткий сигнал «слушаю»


    def on_turn_stop(self, m):
        """Прекращает приём микрофона и переходит к обдумыванию или к ожиданию проверки слова."""
        app = self.app
        if not app.turn or m.get("turn") != app.turn["id"]:
            return
        app.turn["streaming"] = False
        app._cancel_timer("wake")
        app._cancel_timer("maxlisten")
        if not app.turn.get("confirmed", True):
            # фраза закончилась, а слово ещё проверяется: снаружи по-прежнему тихо
            app.turn["stopped"] = True
            tid = app.turn["id"]
            app._set_timer("verify", app.cfg["timeouts"]["think_s"],
                            lambda: app._on_timeout(tid, "verify_timeout"))
            return
        if m.get("reason") == "timeout":
            log.info("Никто не заговорил")
            app._end_turn()
            return
        app.resolver.update(phase="think")
        app._set_timer("think", app.cfg["timeouts"]["think_s"],
                        lambda: app._fail("think_timeout"))


    def on_audio_finished(self, stream_id: str):
        """Сообщает серверу, что поток доигран, и закрывает речь или ставит продолжение."""
        app = self.app
        if str(stream_id).startswith("aec-cal"):
            return                           # свип подстройки эхоподавления: сервер о нём не знает
        app.link.send_json("playback_done", id=stream_id)
        own = bool(stream_id and stream_id == app._own_stream)
        if own:
            app._own_stream = None
        if stream_id and stream_id == app._media_id:
            app._media_id = None
        if stream_id and stream_id == app._media_ducked:
            app._media_ducked = None
        with app._lock:
            follow = stream_id and stream_id == app._follow_stream
            # 1.6.1: поток ответа этого диалога доигран — реплика закрыта, даже если
            # сервер после короткого подтверждения оставил фазу «думаю» (phase=think,
            # и ответа так и не было). Иначе колонка зависает в think без таймеров.
            if own or app.resolver.facts()["phase"] == "speak":
                app._end_turn()
            if follow:
                # пауза, чтобы отзвучал хвост ответа в комнате, и не раньше, чем
                # микрофону снова можно слушать (_mic_quiet_until, тон)
                now = time.time()
                delay = max(float(app.cfg["dialog"]["follow_up_delay_s"]),
                            app._mic_quiet_until - now + 0.05,
                            app.sounds.quiet_until - now + 0.05)
                app._set_timer("follow", delay, lambda: app._follow_up(stream_id))

    def preroll(self, ms: int) -> list:
        """Возвращает последние кадры микрофона за указанные миллисекунды."""
        app = self.app
        n = max(0, int(ms) // app.cfg["audio"]["chunk_ms"])
        pre = app.mic.preroll()
        return pre[-n:] if n > 0 else []


    def confirm_mode(self) -> bool:
        """Проверка слова только на колонке. Флаг сервера wake_confirm не ждём."""
        return False


    def barge_on(self) -> bool:
        """Возвращает, просит ли слушание старое перебивание и включён ли его детектор."""
        app = self.app
        return bool(app._listen.get("barge")) and app.barge.enabled


    def turn_extra_db(self) -> float:
        """Возвращает поправку громкости, пока реплика открыта или не истёк её срок."""
        app = self.app
        if app.turn is not None or time.time() < app._turn_db_until:
            return app._turn_db
        return 0.0


