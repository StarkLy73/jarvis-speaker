"""Главный цикл колонки: связывает микрофон, кодовое слово, связь, динамик,
светодиоды и тоны через StatusResolver."""
import json
import logging
import os
import socket
import threading
import time

import jarvis_proto as proto

from jarvis_speaker import __version__, config
from jarvis_speaker.platform import board, devices
from jarvis_speaker.audio.audio_in import AudioIn
from jarvis_speaker.audio.from_hearing import HearingIn, HearingMic, RefFifo
from jarvis_speaker.audio.audio_out import AudioOut
from jarvis_speaker.debug.clips import ClipStore
from jarvis_speaker.audio.levels import read_wav_16k_mono
from jarvis_speaker.features.meteo import Sender as MeteoSender, Station
from jarvis_speaker.audio.agc import AutoGain
from jarvis_speaker.wake.barge import BargeDetector
from jarvis_speaker.wake.feedback import WakeFeed
from jarvis_speaker.audio.mic import MicControl, card_channels, card_of
from jarvis_speaker.debug.monitor import Monitor, local_ip
from jarvis_speaker.ui.leds import NullRing, Ring
from jarvis_speaker.net.link import Link
from jarvis_speaker.audio.sounds import SoundPlayer
from jarvis_speaker.core.status import StatusResolver
from jarvis_speaker.features.tv import TV
from jarvis_speaker.aec.echo import EchoCanceller
from jarvis_speaker.audio.outmixer import HwVolume
from jarvis_speaker.audio.volume import Volume
from jarvis_speaker.wake import load_detector
from jarvis_speaker.wake.penalty import RejectPenalty
from jarvis_speaker.wake.deploy import Receiver
from jarvis_speaker import update as upd

log = logging.getLogger("app")


def net_up() -> bool:
    """Есть ли маршрут в сеть (пакеты не отправляются)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))
        ip = s.getsockname()[0]
        return not ip.startswith("127.") and ip != "0.0.0.0"
    except OSError:
        return False
    finally:
        s.close()


class App:
    """Собирает устройства колонки и крутит её главный цикл."""
    def __init__(self, cfg: dict, simulate=False, no_leds=False):
        self.cfg = cfg
        self.simulate = simulate
        self._lock = threading.RLock()
        self._timers = {}
        self.turn = None                     # {"id": str, "streaming": bool}
        self._mic_quiet_until = 0.0
        self._follow_stream = None           # поток ответа, после которого слушаем без кодового слова
        self._media_id = None                # сейчас играет радио или своя музыка (tts_start media)
        self._media_ducked = None            # этот поток приглушён на время слушания
        self.music_duck_server = False       # 1.6.0: музыку приглушает сервер (welcome.config music_duck=server)
        self.music_duck_on = False           # сейчас музыка приглушена на диалоге (локальный env потока)
        self._music_restore_pending = False  # музыка вернулась во время паузы: плавно поднять при старте потока
        self._wake_gen = 0                   # меняется при каждом сбросе детектора
        # сервер (welcome/config_update «listen»): строгость слова и перебивание.
        # Проверку кодового слова колонка не ждёт: «слушаю» — сразу после своего детектора.
        self._listen = {}
        self._shown = None                   # что сейчас показано на кольце и экране
        self._ring_state = None              # кадр кольца (может быть dance при состоянии ready)
        self._scout_on = False               # слабое слово: кольцо белое, состояние колонки прежнее
        self.dance = False                   # светодиоды в такт музыке («сделай хорошо»)
        self._dance_avg = 0.0
        self._beats = []                     # (секунда песни, цвет) — вспышка, когда песня дойдёт
        self._own_stream = None              # поток ответа этого диалога (перебивание)
        self._stop = threading.Event()

        store = config.Store(config.state_dir())
        self.store = store
        self.name = cfg["speaker"]["name"]
        a = cfg["audio"]

        if simulate:
            mic_dev = spk_dev = "sim"
            profile_name, profile = "generic", {}
        else:
            mic_dev, spk_dev = devices.resolve(a)
            profile_name, profile = board.select_profile(cfg)

        # --- светодиоды ---
        lc = cfg["leds"]
        if lc["enabled"] and not no_leds:
            power = None
            spi = (0, 1)
            if not simulate:
                try:
                    power = board.make_power_pin(profile, cfg)
                except Exception as e:
                    log.warning("Пин питания колец недоступен: %s", e)
                spi = board.spi_ids(profile, cfg)
            self.ring = Ring(lc["count"], lc["brightness"], lc["idle"],
                             spi=spi, power=power, simulate=simulate)
        else:
            self.ring = NullRing()

        # --- звук: одна громкость колонки на всё ---
        sc = cfg["sounds"]
        # начальная, пока ничего не сохранено; [sounds] volume — старое имя (только тоны)
        initial = sc["volume"] if "volume" in sc else a.get("volume", 0.5)
        self.volume = Volume(store.dir / "volume.json", default=initial)
        log.info("Громкость %d%% (%s)", round(self.volume.value * 100),
                 "сохранённая" if self.volume.source == "saved" else "из конфига")
        # 0.12.0: системная громкость платы — регулятор карты вывода, программно только остаток
        sv = self.volume.saved
        self.volume.on_report = self._volume_report
        self.volume.attach_hw(HwVolume(
            spk_dev, mode=str(sv.get("hw_mode") or a.get("volume_control", "auto")),
            ceiling_db=float(sv.get("hw_ceiling_db", a.get("hw_max_db", 0.0))),
            simulate=simulate or spk_dev in (None, "sim")))
        hwd = self.volume.hw.describe()
        if hwd["kind"] == "hw":
            log.info("Громкость %d%%: регулятор «%s» %+.1f дБ, программно %+.1f дБ",
                     round(self.volume.value * 100), hwd["control"], hwd.get("hw_db") or 0,
                     hwd.get("sw_db") or 0)
        else:
            log.info("Громкость программная: %s", hwd["reason"])
        # уровень своих тонов («слушаю», ошибка) — «Системные звуки» в панели сервера
        try:
            self.sounds_level = min(1.0, max(0.0, float(sv.get("sounds", 1.0))))
        except (TypeError, ValueError):
            self.sounds_level = 1.0
        self._turn_db = 0.0                  # поправка громкости текущей реплики
        self._turn_db_until = 0.0            # ...и ещё немного после неё (тон ошибки)
        self.out = AudioOut(spk_dev, a["prebuffer_ms"], simulate,
                            on_finished=self._on_audio_finished,
                            gain_fn=self.volume.gain,
                            buffer_ms=int(a.get("out_buffer_ms", 200)),
                            fade_ms=int(a.get("stop_fade_ms", 500)))
        # что умеет выход: сервер пришлёт музыку в родной частоте и разрядности файла
        self.out_caps = devices.output_caps(spk_dev, int(a.get("media_max_rate", 0) or 0),
                                            int(a.get("media_bits", 32) or 32), simulate)
        log.info("Выход для музыки: %s, %s–%s Гц, до %s кан.%s", "/".join(self.out_caps["formats"]),
                 self.out_caps["rate_min"], self.out_caps["rate_max"], self.out_caps["channels_max"],
                 "" if self.out_caps.get("probed") else " (не опрошен — по умолчанию)")
        self.sounds = SoundPlayer(spk_dev, self._tone_gain, sc["enabled"],
                                  simulate, is_busy=self.out.is_busy)
        self._from_hearing = str(a.get("source") or "mic") == "hearing" and not simulate

        if self._from_hearing:
            from jarvis_speaker.wake.stub import StubDetector
            self.wake = StubDetector(store.dir, quiet=True)
            self.wake.cfg_wake = cfg["wake"]
            log.info("Кодовое слово считает слух")
        else:
            self.wake = load_detector(cfg, store.dir)
        self._deploy = Receiver(store.dir)
        self._remote_wake = False
        self.training = self._load_training()
        self.resolver = StatusResolver(on_state=self._on_display_state,
                                       play=self.sounds.play,
                                       wake_ack=sc["wake_ack"])
        # микрофоны: сохранённое с сервера (mic.json) поверх speaker.toml
        saved = MicControl(store.dir, a, None).saved
        chans = a.get("mic_channels", "auto")
        if simulate or self._from_hearing:
            chans = 1
        elif str(chans) == "auto":
            chans = card_channels(card_of(mic_dev))
        wc0 = cfg["wake"]
        self.penalty = RejectPenalty(wc0.get("penalty") or {})
        self.barge = BargeDetector(cfg.get("barge") or {}, a["chunk_ms"])
        keep_ms = max(int(a["preroll_ms"]), int(wc0.get("preroll_ms", 2000) or 0),
                      int(self.barge.cfg["preroll_ms"]))
        if self._from_hearing:
            self.mic = HearingMic(int(a["chunk_ms"]), int(a["mic_rate"]))
            self.mic.gain = 10 ** (float(saved.get("gain_db", a.get("gain_db", 0.0))) / 20)
            log.info("Микрофоны ведёт отдельный слух, кольцо — колонка")
        else:
            self.mic = AudioIn(mic_dev, a["mic_rate"], a["chunk_ms"],
                               keep_ms, self._on_frame, simulate,
                               gain_db=saved.get("gain_db", a.get("gain_db", 0.0)),
                               channels=int(chans), mix=saved.get("mix", a.get("mic_mix", "mean")),
                               array_cfg=a)
        self._hearing_in = HearingIn(self) if self._from_hearing else None
        self.ring.bearing_fn = self._beam_bearing
        self.ring.led_zero_deg = float(lc.get("zero_deg", 0) or 0)
        self.mic_ctl = MicControl(store.dir, a, mic_dev, self.mic, simulate)
        self.mic_ctl.external = self._from_hearing
        self.mic_ctl.on_change = lambda d: self.link.send_json("event", name="mic", data=d)
        # PGA по кривой сервера и снятие клиппинга — всегда, в том числе на речи и музыке.
        self.agc = AutoGain(self.mic_ctl)
        self.mic_ctl.agc = self.agc
        if not self._from_hearing:
            self.mic.agc_hook = self.agc.observe
        # 0.13.0: эхоподавление — микрофон не слышит то, что играет сама колонка
        self.echo = EchoCanceller(cfg.get("aec") or {}, store.dir, spk_dev, simulate)
        if self.echo.ok:
            self.echo.load_settings()
            self.echo.tap.gain_fn = self._hw_gain
            self.out.tap = self.echo.tap
            self.mic.echo = None if self._from_hearing else self.echo
            self.echo.on_status = lambda d: self.link.send_json("event", name="aec", data=d)
            log.info("Эхоподавление: %s, профиль «%s»", "включено" if self.echo.enabled else "выключено",
                     self.echo.profile)
        else:
            log.warning("Эхоподавление недоступно: %s", self.echo.reason)
        self._agc_sent = 0.0
        # фон не считается, пока колонка сама звучит
        self.mic.meter.paused = lambda: (self.out.is_busy()
                                         or time.time() < self.sounds.quiet_until)
        # обратная связь для панели сервера: что услышала модель и почему не сработало
        self.feed = WakeFeed(lambda n, d: self.link.send_json("event", name=n, data=d),
                             level_fn=lambda: self.mic.meter.level_db)
        self._setup_debug()
        caps = {"mic_rate": a["mic_rate"], "spk_rate": proto.TTS_RATE,
                "volume": "speaker",         # громкость применяет колонка: сервер шлёт звук без масштабирования
                "volume_hw": 1,              # 0.12.0: системная громкость платы (регулятор ALSA), потолок с сервера
                "sounds_volume": 1,          # 0.12.0: уровень своих тонов из панели («Системные звуки»)
                "volume_scale": "log25",     # 1.6.0: кривая громкости −12…0 дБ (ползунок в нуле не выключает звук)
                "music_duck": "server",      # 1.6.0: музыку приглушает сервер (wake_heard/wake_heard_end)
                "leds": lc["count"] if lc["enabled"] else 0,
                "wake": self._wake_caps(), "board": profile_name,
                "training": True,            # 0.7.0: режим обучения по команде сервера
                "wake_deploy": 1,            # 0.7.0: модели кодового слова с сервера
                "wake_style": True,          # 0.7.0: интонация в turn_start
                "mic_control": 1,            # 0.7.1: чувствительность и каналы микрофона с сервера
                "update": 1 if upd.available() else 0,   # 0.8.0: обновление с сервера
                "wake_clip": 1,              # 0.8.1: звук срабатывания для дообучения
                "meteo": 1,                  # 0.9.0: метеостанция (датчики I2C, очередь замеров)
                "tv": 1,                     # 0.10.0: телевизор (Kodi на этой Pi): команды, оверлей, заставка
                "media_listen": 1,           # 0.10.1: кодовое слово слышно поверх радио и своей музыки
                "media_abort": 1,            # 0.10.4: tts_end abort — оборвать (с затуханием)
                "media_out": self.out_caps,  # 0.10.5: музыка стерео, родная частота, 16/32 бита
                "media_sync": 1,             # 0.13.6: общий старт и подравнивание нескольких колонок
                "wake_confirm": 0,           # слово проверяет колонка; «слушаю» не ждёт wake_ok
                "wake_gate": 1,              # 0.11.0: срабатывание без голоса отбрасывается
                "barge": 1,                  # умеет старый обрыв по громкости; с 0.13.8 on_frame его не зовёт
                "wake_feed": 1,              # 0.11.1: обратная связь кодового слова для панели
                "aec": 1 if self.echo.ok else 0}   # 0.13.0: эхоподавление, подстройка свипами
        self.link = Link(cfg, store.speaker_id(), self.name, store, caps,
                         __version__, self._on_json, self.out.write,
                         self._on_link_state, self._apply_config)
        self.link.hello_extra = self._hello_extra
        self.updater = upd.Updater(store.dir, __version__,
                                   send=lambda d: self.link.send_json("event", name="update", data=d),
                                   is_idle=self._idle_for_update)
        self.volume.add_listener(self._on_volume)
        self._shown_volume = self.volume.value
        # метеостанция: замеры копятся на диске и уходят серверу с подтверждением
        self.meteo = Station(cfg, store.dir, simulate=simulate,
                             on_row=self._on_meteo_row,
                             on_status=self._send_meteo_info)
        self.meteo_tx = MeteoSender(self.meteo.outbox, self.link.send_json, self.meteo.boot)
        # телевизор: Kodi на этой же Pi. Нет монитора или Kodi — модуль только изредка
        # проверяет HDMI, остальная колонка работает как без него
        self.tv = TV(cfg, store.dir, send=lambda t, **f: self.link.send_json(t, **f), simulate=simulate)
        self.tv.attach_out(self.out)         # ответ печатается на экране вместе с речью

        # --- фасады Plan B / вариант 1 (тонкий App) ---
        from .settings import Settings
        from .requests_fs import RequestsFs
        from .dialog import Dialog
        from .protocol import Protocol
        self.settings = Settings(self)
        self.requests = RequestsFs(self)
        self.dialog = Dialog(self)
        self.mic.playing_fn = self.dialog._own_playback
        if self._from_hearing:
            ref = RefFifo()
            prev = self.out.tap
            def _tap(*args, _prev=prev, _ref=ref):
                if _prev is not None:
                    _prev(*args)
                _ref(*args)
            self.out.tap = _tap
            log.info("Опора слуха: %s", ref.path)
        self.protocol = Protocol(self)

    def _on_meteo_row(self, row):
        self.meteo_tx.flush()
        self.tv.on_meteo(self.meteo.last or {})

    # ================= отладка: монитор, записи, подстановка =================

    def _setup_debug(self):
        dc = self.cfg["debug"]
        self.monitor = Monitor(int(dc["monitor_port"]), {
            "state": lambda: self.resolver.state,
            "info": self._debug_info,
            "meter": lambda: self.mic.meter,
            "wake": self._debug_wake,
            "inject": self._debug_inject,
            "snapshot": lambda: self.clips.save("snap", 10),
            "volume": lambda v: self.volume.set(v, "monitor"),
            "clips": None,
        }, self.name)
        self.clips = ClipStore(self.store.dir / "clips", dc["clips"], dc["clips_keep"],
                               on_saved=lambda n: self.monitor.add_event("clip", {"name": n}))
        self.monitor.hooks["clips"] = self.clips
        self.mic.taps.append(lambda f, inj: self.clips.add_frame(f))
        self.mic.taps.append(self.monitor.on_frame)
        self._hook_detector(self.wake)

    def _hook_detector(self, det):
        """Подписчики детектора: записи, монитор, фон для порога."""
        if hasattr(det, "add_listener"):
            det.add_listener(self.feed.on_detector)
            det.add_listener(self.clips.on_event)
            det.add_listener(self.monitor.on_wake_event)
        if hasattr(det, "penalty_fn"):
            det.penalty_fn = self.penalty.value        # строже после ложных (wake/penalty.py)
        self._apply_strict(det)
        if hasattr(det, "noise_fn"):
            # фон комнаты без поправки АРУ: иначе прибавка усиления выглядела бы как шум
            det.noise_fn = lambda: (None if self.mic.meter.floor_db is None
                                    else self.mic.meter.floor_db - self.agc.offset_db())

    def _apply_strict(self, det=None):
        """Строгость кодового слова: [wake] speaker.toml, поверх — с сервера (listen)."""
        det = det or self.wake
        if not hasattr(det, "set_strict"):
            return
        wc = self.cfg["wake"]
        lc = self._listen
        det.set_strict(lc.get("min_threshold", wc.get("min_threshold", 0.0)),
                       lc.get("min_patience", wc.get("min_patience", 2)))

    def _feed_info(self) -> dict:
        """Состояние для панели: слушает ли колонка и с каким порогом."""
        w = self.wake
        d = {"state": self.resolver.state, "listening": bool(self.turn is None and self._can_listen()),
             "turn": self.turn is not None, "engine": self._wake_caps(),
             "penalty": round(self.penalty.value(), 3), "training": self.training,
             "gate": bool(((self.cfg["wake"].get("gate") or {}) | (self._listen.get("gate") or {}))
                          .get("enabled", True)),
             "floor_db": None if self.mic.meter.floor_db is None else round(self.mic.meter.floor_db, 1)}
        if hasattr(w, "threshold"):
            d.update(thresholds={n: round(w.threshold(n), 3) for n in w.words},
                     base={n: round(w.thresholds[n], 3) for n in w.words},
                     min_threshold=w.min_threshold, need=w.need_steps())
        if self.turn is None and not d["listening"]:
            now = time.time()
            d["why"] = ("колонка говорит или играет звук" if self.out.is_busy() and not self._media_playing()
                        else "пауза после звука" if now < max(self.sounds.quiet_until, self._mic_quiet_until)
                        else f"состояние «{self.resolver.state}»")
        return d

    def _preroll(self, ms: int) -> list:
        return self.dialog.preroll(ms)

    def _confirm_mode(self) -> bool:
        """Проверка слова только на колонке. Серверный wake_confirm не используется."""
        return self.dialog.confirm_mode()

    def _barge_on(self) -> bool:
        return self.dialog.barge_on()

    def _debug_info(self) -> dict:
        w = self.wake
        info = {"name": self.name, "engine": self._wake_caps(), "training": self.training,
                "mic": self.mic_ctl.describe()["mixer"],
                "deployed": (getattr(w, "cfg_wake", {}) or {}).get("deployed"),
                "volume": self.volume.value, "turn_db": self._turn_extra_db(),
                "volume_hw": self.volume.hw.describe() if self.volume.hw else None,
                "gain_db": self.cfg["audio"].get("gain_db", 0),
                "injecting": self.mic.injecting()}
        if hasattr(w, "threshold"):
            info.update(thresholds={n: w.threshold(n) for n in w.words},
                        adaptive=w.adaptive, delta=w.delta,
                        penalty=round(self.penalty.value(), 2),
                        patience=w.need_steps() if hasattr(w, "need_steps") else None)
        info["listen"] = self._listen
        return info

    def _debug_wake(self):
        log.info("Монитор: разбудить")
        self._remote_wake = True

    def _debug_inject(self, pcm: bytes) -> float:
        secs = self.mic.inject(pcm)
        log.info("Подставлена запись %.1f с вместо микрофона", secs)
        self.monitor.add_event("info", {"text": f"подставлена запись {secs:.1f} с"})
        return secs

    def _poll_requests(self):
        """Команды из консоли Pi приходят файлами в каталоге состояния
        (как `jarvis-speaker wake`): monitor.request, inject.wav, snapshot.request."""
        return self.requests.poll_requests()

    def _agc_step(self):
        """Раз в 0,5 с: шаг автоматической чувствительности; изменение — серверу (не чаще 1 раза в 2 с)."""
        return self.requests.agc_step()

    def _load_training(self) -> bool:
        try:
            return bool(json.loads((self.store.dir / "training.json").read_text()).get("on"))
        except (OSError, ValueError):
            return False

    def set_training(self, on: bool, source: str = "server"):
        """Режим обучения: монитор без срока (звук идёт на стенд сервера), кодовое
        слово не срабатывает, кольцо фиолетовое. Переживает перезапуск, выключается
        только командой (панель сервера или `jarvis-speaker training off`)."""
        on = bool(on)
        try:
            p = self.store.dir / "training.json"
            if on:
                p.write_text(json.dumps({"on": True, "since": int(time.time()), "source": source}))
            else:
                p.unlink(missing_ok=True)
        except OSError as e:
            log.warning("Не удалось сохранить режим обучения: %s", e)
        changed = on != self.training
        with self._lock:
            self.training = on
            if on and self.turn is not None:
                self._abort_turn()
            self._reset_wake()
            self.resolver.update(training=on)
        if on:
            url = self.monitor.start(0)          # 0 = без автоотключения
            try:
                (self.store.dir / "monitor.url").write_text(url + "\n")
                os.chmod(self.store.dir / "monitor.url", 0o640)
            except OSError:
                pass
        else:
            self.monitor.stop()
        if changed:
            log.info("Режим обучения %s (%s)", "включён" if on else "выключен", source)
        self._send_training()

    def _training_info(self) -> dict:
        d = {"on": self.training}
        if self.training and self.monitor.running:
            d.update(url=self.monitor.url(), port=self.monitor.port)
        return d

    def _send_training(self):
        self.link.send_json("event", name="training", data=self._training_info())

    def _idle_for_update(self) -> bool:
        """Можно перезапускаться: не разговор, не звук, не звонок (сервер не шлёт звук)."""
        return (self.turn is None and not self.out.is_busy()
                and self.resolver.state in ("ready", "training"))

    def _on_update(self, m: dict):
        return self.protocol.on_update(m)

    def _hello_extra(self) -> dict:
        w = getattr(self.wake, "cfg_wake", {}) or {}
        return {"volume": self.volume.value, "ip": local_ip(),
                "volume_hw": self.volume.hw.describe() if self.volume.hw else None,
                "training": self._training_info(),
                "wake_set": w.get("deployed") or None,
                "wake_words": list(getattr(self.wake, "words", []) or []),
                "mic": self.mic_ctl.describe(),
                "meteo": self.meteo.describe(),
                "tv": self.tv.describe(),
                "aec": self.echo.describe()}

    # ================= метеостанция =================

    def _send_meteo_info(self, d: dict = None):
        self.link.send_json("event", name="meteo", data=d or self.meteo.describe())

    # ================= модели кодового слова с сервера =================

    def _on_wake_deploy(self, m: dict):
        """wake_file / wake_apply / wake_reset от сервера (поток связи)."""
        return self.protocol.on_wake_deploy(m)

    def _reload_detector(self, deploy: str, kind: str):
        try:
            det = load_detector(self.cfg, self.store.dir, fallback=False)
        except Exception as e:
            log.error("Новые модели не загрузились: %s — возвращаю прежние", e)
            if kind == "wake_apply":
                self._deploy.rollback()
            self.link.send_json("event", name="wake_models",
                                data={"ok": False, "deploy": deploy, "error": f"не загрузились: {e}"})
            return
        self._hook_detector(det)
        old = self.wake
        with self._lock:
            self.wake = det
            self._wake_gen += 1
            self.link.caps["wake"] = self._wake_caps()
        try:
            old.close()
        except Exception:
            pass
        w = getattr(det, "cfg_wake", {}) or {}
        log.info("Кодовое слово: теперь %s", self._wake_caps())
        self.monitor.add_event("info", {"text": "модели кодового слова: " + self._wake_caps()})
        self.link.send_json("event", name="wake_models", data={
            "ok": True, "deploy": deploy, "words": list(getattr(det, "words", []) or []),
            "set": w.get("deployed"), "caps": self._wake_caps()})
        if not self.training:
            self.sounds.play("done")

    def _wake_caps(self) -> str:
        words = getattr(self.wake, "words", None)
        return f"{self.wake.name}:{'+'.join(words)}" if words else self.wake.name

    def _reset_wake(self):
        self._wake_gen += 1
        self.wake.reset()

    # ================= запуск / остановка =================

    def run(self):
        """Запускает устройства и опрашивает файлы-команды, пока не попросят остановиться."""
        log.info("Колонка «%s», версия %s", self.name, __version__)
        threading.Thread(target=self._net_loop, daemon=True).start()
        self.mic_ctl.start()
        if self._hearing_in is not None:
            self._hearing_in.start()
        self.mic.start()
        self.meteo.start()
        self.tv.start()
        self.link.start()
        self.resolver.update(booted=True)
        self.sounds.play("boot")
        if self.training:
            log.info("Режим обучения сохранён с прошлого запуска: включаю")
            self.set_training(True, "restore")
        try:
            while not self._stop.wait(0.5):
                try:
                    self._poll_requests()
                except Exception:
                    log.exception("ошибка обработки запросов")
        except KeyboardInterrupt:
            pass
        self.close()

    def request_stop(self):
        """Просит главный цикл завершиться."""
        self._stop.set()

    def close(self):
        """Останавливает монитор, метео, телевизор, связь, микрофон, звук, детектор и кольцо."""
        log.info("Остановка")
        self.monitor.stop()
        self.meteo.stop()
        self.tv.stop()
        self.link.stop()
        if self._hearing_in is not None:
            self._hearing_in.stop()
        self.mic.stop()
        self.out.stop()
        self.wake.close()
        self.ring.close()

    def _net_loop(self):
        while not self._stop.is_set():
            self.resolver.update(net_up=True if self.simulate else net_up())
            self._stop.wait(2)

    # ================= таймеры =================

    def _set_timer(self, key, delay, fn):
        self._cancel_timer(key)
        t = threading.Timer(delay, fn)
        t.daemon = True
        self._timers[key] = t
        t.start()

    def _cancel_timer(self, key):
        t = self._timers.pop(key, None)
        if t:
            t.cancel()

    def _cancel_all_timers(self):
        for k in list(self._timers):
            self._cancel_timer(k)

    # ================= состояние =================

    def _on_display_state(self, state: str):
        # «verify» — сервер ещё проверяет кодовое слово: снаружи ничего не меняется
        # (ни кольцо, ни экран, ни громкость Kodi), колонка будто бы ждёт
        shown = "ready" if state == "verify" else state
        if shown == self._shown:
            self._apply_ring(shown)
            return
        self._shown = shown
        self._apply_ring(shown)
        self.tv.on_state(shown)              # приглушить Kodi и показать ассистента на экране
        self.link.send_json("state", state=shown, since=int(time.time()))

    def _apply_ring(self, shown=None):
        """Кольцо. В режиме dance при простое готовая колонка танцует, разговор — как обычно."""
        shown = self._shown if shown is None else shown
        # Перепроверка слабого слова не меняет состояние. «Слушаю» и прочие
        # фазы кольцо забирают себе, готовность — нет, иначе картинка гаснет.
        if self._scout_on and shown == "ready":
            return
        if shown != "ready":
            self._scout_on = False
        ring = "dance" if self.dance and shown == "ready" else (shown or "ready")
        if ring == self._ring_state:
            return
        self._ring_state = ring
        self.ring.set_state(ring)

    def set_dance(self, on: bool):
        """Сервер: кольцо на полной яркости, вспышки по ударам, которые присылает сервер."""
        on = bool(on)
        ring = self.ring
        if on and not self.dance:
            self._br_before = getattr(ring, "brightness", None)
            if hasattr(ring, "set_brightness"):
                ring.set_brightness(31)
        elif self.dance and not on:
            prev = getattr(self, "_br_before", None)
            if prev is not None and hasattr(ring, "set_brightness"):
                ring.set_brightness(prev)
        self.dance = on
        if on:
            self.ring.level_fn = self._poll_beats
        else:
            self.ring.level_fn = None
            self.ring.level = 0.0
            self._dance_avg = 0.0
            self._beats = []
        self._ring_state = None
        self._apply_ring()
        log.info("Светодиоды: %s", "дискотека" if self.dance else "как обычно")

    def schedule_beat(self, at, color):
        """Вспышка в секунде песни at, когда эта колонка сама до неё доиграет."""
        try:
            at = float(at)
        except (TypeError, ValueError):
            return
        if isinstance(color, (list, tuple)) and len(color) >= 3:
            color = tuple(int(x) for x in color[:3])
        else:
            color = (255, 255, 255)
        self._beats = [(t, c) for t, c in self._beats if t > at - 1.5]
        self._beats.append((at, color))
        self._beats.sort()
        del self._beats[:-48]

    def _poll_beats(self) -> float:
        """Кадр кольца зовёт это ~50 раз в секунду: ударить, когда песня дошла."""
        sid = self._media_id
        if not sid or not self._beats:
            return 0.0
        song = self.out.song_s(sid)
        if song is None:
            return 0.0
        fired = None
        keep = []
        for at, color in self._beats:
            if at <= song + 0.012:
                if song - at < 0.12:
                    fired = color
            else:
                keep.append((at, color))
        self._beats = keep
        if fired is not None and hasattr(self.ring, "flash"):
            self.ring.flash(fired)
        return 0.0

    def _ensure_song_report(self):
        """Пока играет музыка — раз в 0.4 с говорить серверу, сколько уже прозвучало."""
        th = getattr(self, "_song_th", None)
        if th is not None and th.is_alive():
            return
        self._song_th = threading.Thread(target=self._song_report, daemon=True, name="song-pos")
        self._song_th.start()

    def _song_report(self):
        while not self._stop.is_set():
            sid = self._media_id
            if sid:
                song = self.out.song_s(sid)
                if song is not None:
                    self.link.send_json("playback_pos", id=sid, song_s=round(float(song), 3))
            self._stop.wait(0.4)

    # ================= громкость =================

    def _turn_extra_db(self) -> float:
        return self.dialog.turn_extra_db()

    def _tone_gain(self, extra_db: float = 0.0) -> float:
        return self.volume.gain(extra_db + self._turn_extra_db()) * self.sounds_level

    def _on_volume(self, value: float, source: str):
        """Любое изменение громкости: сообщаем серверу (панель покажет правду),
        монитору, а изменение на самой колонке подтверждаем коротким тоном."""
        prev = getattr(self, "_shown_volume", value)
        self._shown_volume = value
        if source not in ("saved", "default") and abs(float(prev) - float(value)) >= 0.001:
            if hasattr(self.ring, "show_volume"):
                self.ring.show_volume(value, previous=prev)
        self.link.send_json("event", name="volume",
                            data={"volume": value, "source": source,
                                  "hw": self.volume.hw.describe() if self.volume.hw else None})
        self.monitor.add_event("info", {"text": f"громкость {round(value * 100)}% ({source})"})
        if source in ("local", "monitor"):
            self.sounds.play("ack")

    def _apply_config(self, c: dict):
        """Настройки от сервера (welcome.config, config_update.set)."""
        return self.settings.apply_config(c)

    def _apply_listen(self, d: dict):
        """Сервер 0.17.0+: проверка кодового слова, строгость, перебивание."""
        return self.settings.apply_listen(d)

    def _hw_gain(self) -> float:
        """Аппаратная громкость (регулятор платы) множителем: опорный сигнал эхоподавления —
        это то, что реально звучит, а не только программная часть."""
        return self.settings.hw_gain()

    def _aec_busy(self) -> str:
        return self.settings.aec_busy()

    def _apply_aec(self, d: dict, source: str = "server"):
        """Сервер 0.24.0+ / jarvis-speaker aec: настройки, подстройка, сброс. -> состояние."""
        return self.settings.apply_aec(d, source)

    def _volume_report(self, source: str):
        """Пока ответ держит регулятор, панель видит слышимый уровень, не только ручку."""
        data = self.volume.playback_report()
        data["source"] = source
        self.link.send_json("event", name="volume", data=data)

    def _apply_volume_hw(self, d: dict):
        """Сервер 0.23.0+: потолок аппаратного регулятора и режим (auto | software | имя)."""
        return self.settings.apply_volume_hw(d)

    def _apply_mic(self, ch: dict):
        return self.settings.apply_mic(ch)

    def _on_link_state(self, s: str):
        with self._lock:
            if s != "up":
                self.meteo_tx.link_down()
                # связь и диалог сбрасываем одним обновлением: без мигания через ready
                self._abort_turn(link=s)
            else:
                self.resolver.update(link=s)
                if self.training:
                    self._send_training()
                # после обновления: связь есть — помощник не откатывает; итог — серверу
                self.updater.healthy()
                threading.Thread(target=self.updater.report_result, daemon=True).start()

    def _abort_turn(self, **facts):
        """Связь потеряна или диалог сорван: гасим всё, что связано с ним."""
        return self.dialog.abort_turn(**facts)

    def _end_turn(self):
        return self.dialog.end_turn()

    def _fail(self, code: str):
        return self.dialog.fail(code)

    def _media_playing(self) -> bool:
        """Играет радио или своя музыка с сервера (не ответ): кодовое слово слушаем поверх."""
        return self.dialog.media_playing()

    def _beam_bearing(self):
        """Азимут удержанного луча, радианы. Пока слово не выбрало направление — ничего."""
        arr = getattr(self.mic, "array", None)
        if arr is None or not getattr(arr, "locked", False):
            return None
        return getattr(arr, "azimuth", None)

    def _can_listen(self) -> bool:
        return self.dialog.can_listen()

    def _on_frame(self, frame: bytes):
        return self.dialog.on_frame(frame)

    def _send_wake_clip(self, det):
        """0.8.1: звук срабатывания (~2 с до него) — серверу для дообучения: по итогу
        разговора сервер решит, верное это было срабатывание или ложное."""
        return self.dialog.send_wake_clip(det)

    def _start_turn(self, word="", follow_up=False, style=None, style_p=None, barge=False):
        return self.dialog.start_turn(word, follow_up, style, style_p, barge)

    def _barge_in(self):
        """Старый обрыв по громкости. С 0.13.8 ответ гасит только кодовое слово."""
        return self.dialog.barge_in()

    def _follow_up(self, stream_id):
        """Ответ доигран, сервер просил слушать дальше: начинаем реплику сами."""
        return self.dialog.follow_up(stream_id)

    def _wake_to_listen(self, tid):
        return self.dialog.wake_to_listen(tid)

    def _on_timeout(self, tid, code):
        return self.dialog.on_timeout(tid, code)

    def _on_json(self, m: dict):
        return self.protocol.on_json(m)

    def _on_tv_info(self, m: dict):
        """Погода для заставки и пейзажи с сервера (адрес сервера и токен — свои)."""
        return self.protocol.on_tv_info(m)

    def _on_wake_ok(self, m):
        """Сервер подтвердил кодовое слово (Whisper): теперь можно показать «слушаю»."""
        return self.dialog.on_wake_ok(m)

    def _on_turn_stop(self, m):
        return self.dialog.on_turn_stop(m)

    def _on_audio_finished(self, stream_id: str):
        return self.dialog.on_audio_finished(stream_id)

