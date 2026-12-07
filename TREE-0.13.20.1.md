# JARVIS Speaker — дерево описания 0.13.20.1

Версия описания: **0.13.20.1**.
Строка пакета в коде: `__version__ = "1.3.0"` (`speaker/jarvis_speaker/__init__.py`).

Версии с `1.0.1`. Последнее число — доработка существующего кода. Среднее число — новый алгоритм или функция, последнее тогда обнуляется. Первое число пока `1`. Линия `0.13.x` закрыта. `1.3.0` держит эхо на выученных весах и в слушании только убавляет громкость, не трогая поток музыки. `1.2.0` глушит музыку на время слушания и после этого держит луч на человеке. `1.1.0` принимает слово тремя кадрами по 80 мс подряд. Это дерево по-прежнему описывает состав `0.13.20` и не перечисляет функции `1.0.1`, `1.1.0`, `1.2.0` и `1.3.0`.
Этот файл фиксирует устройство исходников в папке `jarvis-speaker-0.13.20`: от изделия целиком к доменам, файлам, классам и функциям.

Клиент колонки для Raspberry Pi и других Linux-плат. Сервер — отдельный пакет `jarvis-server`. Общий протокол лежит в `common/jarvis_proto.py` и совпадает с копией на сервере.

## 1. Изделие

Колонка слушает комнату, узнаёт кодовое слово, отдаёт речь серверу и играет ответ, радио, музыку, таймеры и свои тоны. Рядом с этим она рисует кольцо APA102, может вести Kodi по HDMI и снимать климат с I2C.

Одна служба `jarvis-speaker` держит всё вместе. До неё, в первые секунды загрузки, отдельная служба `jarvis-bootanim` рисует бегущую точку и отдаёт кольцо по файлу `/run/jarvis-bootanim/claim`. Установка, OTA и маршрут подсети через роутер — скрипты в `speaker/install/`, их запускает root, код архива от root не исполняется.

Состояния, которые видят кольцо, телевизор и сервер (`common/jarvis_proto.py`, `STATES`):

- `boot` — старт
- `no_network` — нет маршрута
- `searching_server` — ищет сервер
- `pending_approval` — ждёт одобрения в панели
- `ready` — можно будить
- `wake` — слово услышано, короткий отклик
- `listen` — речь уходит на сервер
- `think` — сервер думает
- `speak` — играет ответ или сигнал
- `error` — ошибка диалога, гаснет сама
- `muted` — микрофон выключен
- `training` — стенд обучения, слово не будит

Танец кольца под музыку (`led mode=dance`) на это состояние не влияет: серверу по-прежнему уходит `ready` / `listen` / `speak`.

## 2. Поток звука

Захват AC108: 48 кГц, 4 канала, S16 после сведения драйвера. Наружу, на сервер и в детектор, уходит моно 16 кГц, кадр 40 мс.

1. `audio/audio_in.py` — `arecord`, кольцо предзаписи, подстановка WAV, поправка `compensate`.
2. `audio/array.py` — общий ФВЧ, калибровка каналов, лучи delay-and-sum, удержание направления до конца разговора, сектор на кольце.
3. `audio/decimate.py` — один линейно-фазовый перевод 48 кГц → 16 кГц на все каналы сразу. Отдельный ресемплер на канал сдвинул бы микрофоны друг относительно друга.
4. `aec/echo.py` — эхо ответа, музыки и тонов вычитается из микрофона. Опора — то, что ушло в `aplay`, с учётом регулятора платы. Задержка ищется GCC-PHAT (−100…+900 мс). Фильтр — частотный NLMS, хвост 100–400 мс, остаток глушится не глубже −18 дБ.
5. `audio/agc.py` — общая PGA на ADC1..4. Пик около −6 dBFS снижает PGA, в тишине она возвращается к рабочей точке по 1 дБ раз в 5 с. Цифру колонки кривая не переписывает.
6. `wake/level.py` — пока эхоподавление снимает музыку, детектор получает копию кадра, поднятую к −20 дБ и не сильнее чем на 18 дБ. Предзапись и кадр на сервер остаются без этой добавки. Тишина не усиливается.
7. `wake/oww.py` — openWakeWord на numpy + onnxruntime. Несколько моделей сразу, терпение, пауза после срабатывания, интонация.
8. `wake/gate.py` — шорох и стук отбрасываются до сервера. Во время ответа и сигнала этот фильтр пропускается: слово уже узнала модель.
9. `wake/confirm.py` — три прогона слова со сдвигами 0 / +40 / +80 мс. Фраза после порога пишется сразу и от проверки не зависит.
10. `core/dialog.py` — диалог: `turn_start`, поток PCM, follow-up, обрыв ответа только новым кодовым словом.
11. `audio/audio_out.py` — PCM сервера в `aplay`: громкость, затухание «стопа» 0,5 с, общий старт `media_go`, подравнивание темпа `media_nudge`.
12. `audio/volume.py` + `audio/outmixer.py` — одна громкость на всё. Кривая v². Регулятор ALSA берёт ослабление, программе остаётся запас 6 дБ у ползунка. На время ответа `reply_db` ставит выход ровно в присланные децибелы и в `volume.json` не пишется.

Направление луча держится до конца разговора. Пока колонка слушает, кольцо показывает сектор из двух или трёх светодиодов (`ui/leds.py`, `listen_sector`).

## 3. Связь

`net/link.py` — одно WebSocket-соединение. Порядок поиска сервера: адрес из конфига, последний удачный, UDP `JARVIS?` на порт 8766. Перед попыткой `net/lanroute.py` ставит маршрут подсети через текущий шлюз (скрипт `install/lan-via-router.sh`, `sudo -n`). Широковещательный поиск этот маршрут не чинит: пустой `server.host` в такой сети сервер сам не находит.

JSON-кадры — поле `t`. Бинарные кадры — сырой PCM. Приветствие `hello` несёт имя, комнату, версию, громкость, IP, микрофоны, метео, телевизор, эхоподавление, набор кодового слова и возможности `caps`.

Сообщения сервера разбирает `core/protocol.py`:

| `t` | Куда уходит |
|---|---|
| `welcome` / `pending` / `reject` | `Link`: токен, конфиг, состояние связи |
| `tts_start` | воспроизведение; свой ответ ещё ставит `reply_db` на регулятор |
| `tts_end` | доиграть или затухнуть (`abort`); `follow_up` — слушать дальше |
| `wake_ok` | показать «слушаю» после проверки Whisper |
| `turn_end` | конец без ответа; `reason=no_wake` поднимает порог |
| `turn_stop` | оборвать реплику |
| `error` | погасить звук, состояние `error` |
| `play_sound` | локальный тон |
| `transcript` / `caption` | текст на экран телевизора |
| `tv` / `tv_info` | команды Kodi, погода, пейзажи |
| `meteo_ack` | снять подтверждённые замеры из очереди |
| `config_update` | громкость, микрофон, эхо, строгость слова, метео |
| `command` | `wake`, `training`, `wake_watch`, `meteo_frc` |
| `wake_file` / `wake_apply` / `wake_reset` | модели со стенда |
| `update_file` / `update_apply` / `update_cancel` | OTA |
| `led` | танец кольца и вспышка на секунде песни |
| `media_go` / `media_nudge` | общий старт и темп |
| `phase` | принято и пока не используется |

Команды с самой Pi приходят файлами в `/var/lib/jarvis` (`core/requests_fs.py`): монитор, микрофон, эхо, громкость, обучение, inject, снимок.

## 4. Домены

Код сгруппирован внутри `speaker/jarvis_speaker/`. Старые пути (`jarvis_speaker.audio_in`, `jarvis_speaker.leds`, …) — тонкие шимы на эти домены.

- `core` — `App`, диалог, протокол, файлы-команды, настройки с сервера, машина состояний
- `config` — TOML, идентификатор, токен, последний сервер, профили плат `boards/`
- `platform` — SPI/GPIO кольца и поиск ALSA-карт
- `audio` — захват, решётка, децимация, АРУ, микшер, вывод, громкость, тоны, уровни
- `aec` — эхоподавление
- `wake` — детектор, заглушка, фильтр голоса, штраф, нормализация, подтверждение, интонация, обратная связь, установка моделей
- `net` — WebSocket и маршрут через роутер
- `ui` — анимации кольца, APA102, ранняя загрузка
- `debug` — монитор, записи, doctor, demo
- `features/tv` — Kodi
- `features/meteo` — I2C-климат
- `update` — приём архива и проверка перед установкой

Ниже каждый файл, затем класс, затем функция. Подпись — аргументы. Текст под ней — назначение из docstring, первого комментария тела или единственного оператора.


## 5. Файлы и функции

## Протокол и вход

### `common/jarvis_proto.py`

Строк: 42.

Протокол JARVIS, версия 1 (описан в документе «Этап 0»). Один WebSocket на колонку: JSON-кадры (поле "t" = тип) и бинарные кадры с «сырым» PCM. Здесь только константы и мелкие помощники; общие для колонки и сервера.

Константы и таблицы:
- `PROTO` = `1`
- `DEFAULT_PORT` = `8765`
- `DISCOVERY_PORT` = `8766`
- `DISCOVERY_QUERY` = `b'JARVIS?'`
- `MIC_RATE` = `16000`
- `CHUNK_MS` = `40`
- `TTS_RATE` = `48000`
- `STATES` = `('boot', 'no_network', 'searching_server', 'pending_approval', 'ready', 'wake', 'listen', 'think', 'speak', 'error', 'muted', 'training')`

- `def dumps(t, **fields)` — строка 27
  Делает: `return json.dumps({'t': t, **fields}, ensure_ascii=False, separators=(',', ':'))`.
- `def loads(raw)` — строка 32
  Вызовы: `loads`, `ValueError`.
- `def new_id()` — строка 39
  Короткий случайный идентификатор диалога/потока.

### `speaker/jarvis_speaker/__init__.py`

Строк: 14.

Клиент колонки JARVIS (Raspberry Pi и другие Linux-платы).

### `speaker/jarvis_speaker/__main__.py`

Строк: 59.

Запуск: python -m jarvis_speaker [--config файл] [--server адрес] [--simulate] python -m jarvis_speaker --wake-test | --wake-file a.wav b.wav

- `def main()` — строка 11
  Конфиг: %s Вызовы: `ArgumentParser`, `add_argument`, `parse_args`, `basicConfig`, `load_config`, `partition`.

## Домен `speaker/jarvis_speaker/core`

Сборка колонки. `App` создаёт все подсистемы и крутит главный цикл. Диалог, разбор сообщений, команды с диска и настройки вынесены в соседние классы; методы `App` с тем же именем передают вызов туда.

Обзор домена также в `speaker/jarvis_speaker/core/README.md`.

### `speaker/jarvis_speaker/core/__init__.py`

Строк: 14.

Ядро колонки: оркестрация и машина состояний.

- `def __getattr__(name)` — строка 6
  Вызовы: `AttributeError`.

### `speaker/jarvis_speaker/core/app.py`

Строк: 779.

Главный цикл колонки: связывает микрофон, кодовое слово, связь, динамик, светодиоды и тоны через StatusResolver.

- `def net_up()` — строка 40
  Есть ли маршрут в сеть (пакеты не отправляются).

#### класс `App` — строка 53

- `def __init__(self, cfg, simulate=False, no_leds=False)` — строка 54
  Пин питания колец недоступен: %s Вызовы: `RLock`, `Event`, `Store`, `state_dir`, `resolve`, `select_profile`.
- `def _on_meteo_row(self, row)` — строка 250
  Вызовы: `flush`, `on_meteo`.
- `def _setup_debug(self)` — строка 256
  Вызовы: `Monitor`, `save`, `ClipStore`, `add_event`, `append`, `add_frame`, `_hook_detector`.
- `def _hook_detector(self, det)` — строка 275
  Подписчики детектора: записи, монитор, фон для порога.
- `def _apply_strict(self, det=None)` — строка 289
  Строгость кодового слова: [wake] speaker.toml, поверх — с сервера (listen).
- `def _feed_info(self)` — строка 299
  Состояние для панели: слушает ли колонка и с каким порогом.
- `def _preroll(self, ms)` — строка 319
  Делает: `return self.dialog.preroll(ms)`.
- `def _confirm_mode(self)` — строка 322
  Сервер сам скажет, когда показывать «слушаю» (wake_ok).
- `def _barge_on(self)` — строка 326
  Делает: `return self.dialog.barge_on()`.
- `def _debug_info(self)` — строка 329
  Вызовы: `_wake_caps`, `describe`, `get`, `_turn_extra_db`, `injecting`, `update`, `threshold`, `value`.
- `def _debug_wake(self)` — строка 346
  Монитор: разбудить
- `def _debug_inject(self, pcm)` — строка 350
  Подставлена запись %.1f с вместо микрофона Вызовы: `inject`, `add_event`.
- `def _poll_requests(self)` — строка 356
  Команды из консоли Pi приходят файлами в каталоге состояния (как `jarvis-speaker wake`): monitor.request, inject.wav, snapshot.request.
- `def _agc_step(self)` — строка 361
  Раз в 0,5 с: шаг автоматической чувствительности; изменение — серверу (не чаще 1 раза в 2 с).
- `def _load_training(self)` — строка 365
  Вызовы: `get`, `loads`, `read_text`.
- `def set_training(self, on, source='server')` — строка 371
  Режим обучения: монитор без срока (звук идёт на стенд сервера), кодовое слово не срабатывает, кольцо фиолетовое. Переживает перезапуск, выключается только командой (панель сервера или `jarvis-speaker training off`).
- `def _training_info(self)` — строка 404
  Вызовы: `update`, `url`.
- `def _send_training(self)` — строка 410
  Вызовы: `send_json`, `_training_info`.
- `def _idle_for_update(self)` — строка 413
  Можно перезапускаться: не разговор, не звук, не звонок (сервер не шлёт звук).
- `def _on_update(self, m)` — строка 418
  Делает: `return self.protocol.on_update(m)`.
- `def _hello_extra(self)` — строка 421
  Вызовы: `local_ip`, `describe`, `_training_info`, `get`.
- `def _send_meteo_info(self, d=None)` — строка 435
  Вызовы: `send_json`, `describe`.
- `def _on_wake_deploy(self, m)` — строка 440
  wake_file / wake_apply / wake_reset от сервера (поток связи).
- `def _reload_detector(self, deploy, kind)` — строка 444
  Новые модели не загрузились: %s — возвращаю прежние Вызовы: `load_detector`, `rollback`, `send_json`, `_hook_detector`, `_wake_caps`, `close`.
- `def _wake_caps(self)` — строка 473
  Вызовы: `join`.
- `def _reset_wake(self)` — строка 477
  Вызовы: `reset`.
- `def run(self)` — строка 483
  Колонка «%s», версия %s Вызовы: `start`, `Thread`, `update`, `play`, `set_training`, `wait`.
- `def request_stop(self)` — строка 506
  Короткий шаг без отдельной подписи в исходнике.
- `def close(self)` — строка 509
  Остановка Вызовы: `stop`, `close`.
- `def _net_loop(self)` — строка 520
  Вызовы: `is_set`, `update`, `net_up`, `wait`.
- `def _set_timer(self, key, delay, fn)` — строка 527
  Вызовы: `_cancel_timer`, `Timer`, `start`.
- `def _cancel_timer(self, key)` — строка 534
  Вызовы: `pop`, `cancel`.
- `def _cancel_all_timers(self)` — строка 539
  Вызовы: `_cancel_timer`.
- `def _on_display_state(self, state)` — строка 545
  «verify» — сервер ещё проверяет кодовое слово: снаружи ничего не меняется
- `def _apply_ring(self, shown=None)` — строка 557
  Кольцо. В режиме dance при простое готовая колонка танцует, разговор — как обычно.
- `def set_dance(self, on)` — строка 566
  Сервер: кольцо на полной яркости, вспышки по ударам, которые присылает сервер.
- `def schedule_beat(self, at, color)` — строка 590
  Вспышка в секунде песни at, когда эта колонка сама до неё доиграет.
- `def _poll_beats(self)` — строка 605
  Кадр кольца зовёт это ~50 раз в секунду: ударить, когда песня дошла.
- `def _ensure_song_report(self)` — строка 626
  Пока играет музыка — раз в 0.4 с говорить серверу, сколько уже прозвучало.
- `def _song_report(self)` — строка 634
  Вызовы: `is_set`, `song_s`, `send_json`, `wait`.
- `def _turn_extra_db(self)` — строка 645
  Делает: `return self.dialog.turn_extra_db()`.
- `def _tone_gain(self, extra_db=0.0)` — строка 648
  Делает: `return self.volume.gain(extra_db + self._turn_extra_db()) * self.sounds_level`.
- `def _on_volume(self, value, source)` — строка 651
  Любое изменение громкости: сообщаем серверу (панель покажет правду), монитору, а изменение на самой колонке подтверждаем коротким тоном.
- `def _apply_config(self, c)` — строка 666
  Настройки от сервера (welcome.config, config_update.set).
- `def _apply_listen(self, d)` — строка 670
  Сервер 0.17.0+: проверка кодового слова, строгость, перебивание.
- `def _hw_gain(self)` — строка 674
  Аппаратная громкость (регулятор платы) множителем: опорный сигнал эхоподавления — это то, что реально звучит, а не только программная часть.
- `def _aec_busy(self)` — строка 679
  Делает: `return self.settings.aec_busy()`.
- `def _apply_aec(self, d, source='server')` — строка 682
  Сервер 0.24.0+ / jarvis-speaker aec: настройки, подстройка, сброс. -> состояние.
- `def _volume_report(self, source)` — строка 686
  Пока ответ держит регулятор, панель видит слышимый уровень, не только ручку.
- `def _apply_volume_hw(self, d)` — строка 692
  Сервер 0.23.0+: потолок аппаратного регулятора и режим (auto | software | имя).
- `def _apply_mic(self, ch)` — строка 696
  Делает: `return self.settings.apply_mic(ch)`.
- `def _on_link_state(self, s)` — строка 699
  Вызовы: `link_down`, `_abort_turn`, `update`, `_send_training`, `healthy`, `start`, `Thread`.
- `def _abort_turn(self, **facts)` — строка 713
  Связь потеряна или диалог сорван: гасим всё, что связано с ним.
- `def _end_turn(self)` — строка 717
  Делает: `return self.dialog.end_turn()`.
- `def _fail(self, code)` — строка 720
  Делает: `return self.dialog.fail(code)`.
- `def _media_playing(self)` — строка 723
  Играет радио или своя музыка с сервера (не ответ): кодовое слово слушаем поверх.
- `def _beam_bearing(self)` — строка 727
  Азимут удержанного луча, радианы. Пока слово не выбрало направление — ничего.
- `def _can_listen(self)` — строка 734
  Делает: `return self.dialog.can_listen()`.
- `def _on_frame(self, frame)` — строка 737
  Делает: `return self.dialog.on_frame(frame)`.
- `def _send_wake_clip(self, det)` — строка 740
  0.8.1: звук срабатывания (~2 с до него) — серверу для дообучения: по итогу разговора сервер решит, верное это было срабатывание или ложное.
- `def _start_turn(self, word='', follow_up=False, style=None, style_p=None, barge=False)` — строка 745
  Делает: `return self.dialog.start_turn(word, follow_up, style, style_p, barge)`.
- `def _barge_in(self)` — строка 748
  Старый обрыв по громкости. С 0.13.8 ответ гасит только кодовое слово.
- `def _follow_up(self, stream_id)` — строка 752
  Ответ доигран, сервер просил слушать дальше: начинаем реплику сами.
- `def _wake_to_listen(self, tid)` — строка 756
  Делает: `return self.dialog.wake_to_listen(tid)`.
- `def _on_timeout(self, tid, code)` — строка 759
  Делает: `return self.dialog.on_timeout(tid, code)`.
- `def _on_json(self, m)` — строка 762
  Делает: `return self.protocol.on_json(m)`.
- `def _on_tv_info(self, m)` — строка 765
  Погода для заставки и пейзажи с сервера (адрес сервера и токен — свои).
- `def _on_wake_ok(self, m)` — строка 769
  Сервер подтвердил кодовое слово (Whisper): теперь можно показать «слушаю».
- `def _on_turn_stop(self, m)` — строка 773
  Делает: `return self.dialog.on_turn_stop(m)`.
- `def _on_audio_finished(self, stream_id)` — строка 776
  Делает: `return self.dialog.on_audio_finished(stream_id)`.


### `speaker/jarvis_speaker/core/dialog.py`

Строк: 590.

Диалоговая машина: кадры микрофона, turn, кодовое слово поверх ответа, follow_up. С 0.13.8 ответ и сигнал обрывает только новое кодовое слово (_cut_for_wake). Порога по громкости нет, фильтр «это голос» на этом срабатывании пропускается. _consider_barge и barge_in оставлены, on_frame их не вызывает: на живой колонке запас 3 дБ над своим эхом обрывал ответ через 4 с.

- `def capture_gain_db(app)` — строка 30
  Сколько децибел сейчас добавляют усилители микрофона. PGA и цифра карты — до АЦП, цифра колонки и хвост авторегулятора — уже в кадре. Уровень слова и фон приходят на сервер без этой добавки: иначе крутилка усиления выглядит как более громкий голос. В рабочих диалогах это было 37…52 дБ, и слово оставалось в −80…−50 дБ. С 0.13.15 смена PGA не гасится цифровой поправкой: в кадре то усиление, которое стоит на плате, и о…

#### класс `Dialog` — строка 58

- `def __init__(self, app)` — строка 59
  Вызовы: `WakeNorm`.
- `def abort_turn(self, **facts)` — строка 64
  Связь потеряна или диалог сорван: гасим всё, что связано с ним.
- `def end_turn(self)` — строка 79
  Вызовы: `release`, `time`, `_cancel_all_timers`, `update`, `_reset_wake`, `_drop_beam`.
- `def fail(self, code)` — строка 94
  Ошибка диалога: %s Вызовы: `release`, `time`, `stop`, `_cancel_all_timers`, `_reset_wake`, `_drop_beam`.
- `def media_playing(self)` — строка 114
  Играет радио или своя музыка с сервера (не ответ): кодовое слово слушаем поверх.
- `def can_listen(self)` — строка 121
  Вызовы: `time`, `is_busy`, `_media_playing`.
- `def _own_playback(self)` — строка 130
  Колонка сама говорит или звонит. Музыка — нет: её кодовое слово и так слышит.
- `def _drop_beam(self)` — строка 137
  Вызовы: `release`.
- `def _beam_on(self)` — строка 143
  Делает: `return getattr(self.app.mic, 'array', None) is not None`.
- `def on_frame(self, frame)` — строка 146
  Кодовое слово проигнорировано: колонка сейчас в состоянии «%s» (слушать можно только в «ready») Вызовы: `push`, `ready`, `_finish_confirm`, `send_binary`, `_own_playback`, `_can_listen`.
- `def _open_turn(self, det, remote, heard)` — строка 211
  Кодовое слово поверх музыки: останавливаю звук Вызовы: `_media_playing`, `_confirm_mode`, `get`, `stop`, `_start_turn`, `event`.
- `def _arm_confirm(self, det, gen)` — строка 236
  Порог — точка на шкале. Фраза после него пишется сразу, проверка слова идёт следом.
- `def _finish_confirm(self)` — строка 248
  луч по кодовому слову Вызовы: `finish`, `model_window_samples`, `render_wake`, `release`, `threshold`, `confirm_pcm`.
- `def send_wake_clip(self, det)` — строка 295
  0.8.1: звук срабатывания (~2 с до него) — серверу для дообучения: по итогу разговора сервер решит, верное это было срабатывание или ложное.
- `def start_turn(self, word='', follow_up=False, style=None, style_p=None, barge=False)` — строка 315
  Громкость ответа на эту реплику: %+.0f дБ («%s»%s) Вызовы: `on_interrupt`, `new_id`, `_confirm_mode`, `get`, `skip_next_ack`, `_preroll`.
- `def _cut_for_wake(self, det)` — строка 400
  Кодовое слово во время ответа или сигнала: звук гаснет, начинается новый диалог.
- `def _consider_barge(self)` — строка 423
  Старый обрыв по громкости. С 0.13.8 on_frame сюда не заходит. У ответа диалога есть turn. У звонка таймера его нет: сервер просто шлёт звук, фаза «speak». Музыку и радио этот путь не трогал.
- `def barge_in(self)` — строка 442
  Старый путь: громкий голос поверх ответа. С 0.13.8 не вызывается. Новый зов идёт через _cut_for_wake и стартует обычным кодовым словом, без wake_word="barge" и без порога по уровню микрофона.
- `def follow_up(self, stream_id)` — строка 461
  Ответ доигран, сервер просил слушать дальше: начинаем реплику сами.
- `def wake_to_listen(self, tid)` — строка 477
  Вызовы: `facts`, `update`.
- `def on_timeout(self, tid, code)` — строка 485
  Кодовое слово не подтверждено сервером (%s): жду дальше Вызовы: `send_json`, `get`, `_end_turn`, `_fail`.
- `def on_wake_ok(self, m)` — строка 500
  Сервер подтвердил кодовое слово (Whisper): теперь можно показать «слушаю».
- `def on_turn_stop(self, m)` — строка 520
  Никто не заговорил Вызовы: `get`, `_cancel_timer`, `_set_timer`, `_on_timeout`, `_end_turn`, `update`.
- `def on_audio_finished(self, stream_id)` — строка 543
  Вызовы: `startswith`, `send_json`, `facts`, `_end_turn`, `time`, `_set_timer`, `_follow_up`.
- `def preroll(self, ms)` — строка 565
  Вызовы: `preroll`.
- `def confirm_mode(self)` — строка 572
  Сервер сам скажет, когда показывать «слушаю» (wake_ok).
- `def barge_on(self)` — строка 578
  Вызовы: `get`.
- `def turn_extra_db(self)` — строка 583
  Вызовы: `time`.


### `speaker/jarvis_speaker/core/protocol.py`

Строк: 207.

Разбор JSON-сообщений сервера (поле t) и маршрутизация в подсистемы.


#### класс `Protocol` — строка 19

- `def __init__(self, app)` — строка 20
  Делает: `self.app = app`.
- `def on_json(self, m)` — строка 23
  Звук остановлен по команде сервера (затухание %d мс) Вызовы: `_on_turn_stop`, `_cancel_timer`, `get`, `reset`, `start`, `hold_target`.
- `def on_tv_info(self, m)` — строка 151
  Погода для заставки и пейзажи с сервера (адрес сервера и токен — свои).
- `def on_update(self, m)` — строка 168
  Обновление: %s Вызовы: `on_file`, `apply`, `cancel`, `send_json`, `time`.
- `def on_wake_deploy(self, m)` — строка 184
  wake_file / wake_apply / wake_reset от сервера (поток связи).


### `speaker/jarvis_speaker/core/requests_fs.py`

Строк: 153.

Команды с Pi через файлы в каталоге состояния (/var/lib/jarvis/*.request).


#### класс `RequestsFs` — строка 20

- `def __init__(self, app)` — строка 21
  Делает: `self.app = app`.
- `def poll_requests(self)` — строка 24
  Команды из консоли Pi приходят файлами в каталоге состояния (как `jarvis-speaker wake`): monitor.request, inject.wav, snapshot.request.
- `def agc_step(self)` — строка 136
  Раз в 0,5 с шаг кривой PGA. Фон и сигнал/шум уходят на панель раз в 2 с.


### `speaker/jarvis_speaker/core/settings.py`

Строк: 156.

Настройки с сервера: volume/mic/aec/listen и связанные apply_*.


#### класс `Settings` — строка 15

- `def __init__(self, app)` — строка 16
  Делает: `self.app = app`.
- `def apply_config(self, c)` — строка 19
  Настройки от сервера (welcome.config, config_update.set).
- `def apply_listen(self, d)` — строка 56
  Сервер 0.17.0+: проверка слова и строгость. barge с 0.28.26 всегда 0.
- `def hw_gain(self)` — строка 76
  Аппаратная громкость (регулятор платы) множителем: опорный сигнал эхоподавления — это то, что реально звучит, а не только программная часть.
- `def aec_busy(self)` — строка 86
  Вызовы: `is_busy`.
- `def apply_aec(self, d, source='server')` — строка 97
  Сервер 0.24.0+ / jarvis-speaker aec: настройки, подстройка, сброс. -> состояние.
- `def apply_volume_hw(self, d)` — строка 125
  Сервер 0.23.0+: потолок аппаратного регулятора и режим (auto | software | имя).
- `def apply_mic(self, ch)` — строка 150
  Вызовы: `apply`, `send_json`.


### `speaker/jarvis_speaker/core/status.py`

Строк: 119.

StatusResolver: показываемое состояние колонки = функция фактов. Порядок включения устройств не важен: любая последовательность событий сходится к одному и тому же состоянию (раздел 6 документа).

Константы и таблицы:
- `PHASES` = `('verify', 'wake', 'listen', 'think', 'speak')`
- `_WAITING` = `{'boot', 'no_network', 'searching_server', 'pending_approval'}`

- `def compute(f, now)` — строка 18
  Приоритет сверху вниз, побеждает первое совпадение.

#### класс `StatusResolver` — строка 39

Хранит факты, вычисляет состояние, вызывает on_state и play.

- `def __init__(self, on_state=None, play=None, wake_ack=True)` — строка 42
  Вызовы: `RLock`.
- `def facts(self)` — строка 54
  Короткий шаг без отдельной подписи в исходнике.
- `def refresh(self)` — строка 58
  Вызовы: `update`.
- `def update(self, **facts)` — строка 61
  Состояние: %s -> %s Вызовы: `update`, `compute`, `time`, `_transition`, `_on_state`, `_play`.
- `def _transition(self, old, new)` — строка 84
  Какие тоны играть при входе в состояние (раздел 6).
- `def skip_next_ack(self)` — строка 115
  Следующее «wake» без тона (интонация «шёпот»: ответить тихо, без сигнала).


## Домен `speaker/jarvis_speaker/config`

Чтение `speaker.toml`, слияние с DEFAULTS, хранение speaker_id и токена.

Обзор домена также в `speaker/jarvis_speaker/config/README.md`.

### `speaker/jarvis_speaker/config/__init__.py`

Строк: 185.

Конфиг колонки (TOML), идентификатор, токен и «последний сервер».

Константы и таблицы:
- `DEFAULTS` = `{'speaker': {'name': '', 'room': ''}, 'server': {'host': '', 'port': 8765}, 'audio': {'mic': 'auto', 'speaker': 'auto', 'mic_rate': 16000, 'chunk_ms': 40, 'pre…`
- `SEARCH_PATHS` = `('/etc/jarvis/speaker.toml', 'speaker.toml')`

- `def _merge(base, over)` — строка 81
  Вызовы: `items`, `get`, `_merge`.
- `def load_config(path=None)` — строка 90
  Возвращает (конфиг, путь_к_файлу_или_None).
- `def state_dir()` — строка 113
  Каталог для identity, токена и звуков (первый доступный на запись).

#### класс `Store` — строка 128

Хранилище в state_dir: speaker_id, токен, последний найденный сервер.

- `def __init__(self, directory)` — строка 131
  Делает: `self.dir = directory`.
- `def speaker_id(self)` — строка 135
  Создан speaker_id %s Вызовы: `loads`, `read_text`, `uuid4`, `write_text`, `dumps`.
- `def get_token(self)` — строка 147
  Вызовы: `strip`, `read_text`.
- `def set_token(self, token)` — строка 153
  Вызовы: `fdopen`, `write`.
- `def clear_token(self)` — строка 159
  Вызовы: `unlink`.
- `def get_last(self)` — строка 166
  Вызовы: `loads`, `read_text`.
- `def set_last(self, host, port)` — строка 173
  Вызовы: `write_text`, `dumps`.
- `def clear_last(self)` — строка 180
  Вызовы: `unlink`.


## Домен `speaker/jarvis_speaker/platform`

Что зависит от платы: профиль SPI/GPIO и имена звуковых карт.

Обзор домена также в `speaker/jarvis_speaker/platform/README.md`.

### `speaker/jarvis_speaker/platform/__init__.py`

Строк: 5.

Плата и ALSA-устройства.

### `speaker/jarvis_speaker/platform/board.py`

Строк: 105.

Профили плат: SPI и GPIO для светодиодов. От платы зависят только эти вещи. Звук идёт через ALSA и от платы не зависит.

Константы и таблицы:
- `BOARDS_DIR` = `Path(__file__).resolve().parent.parent / 'config' / 'boards'`

- `def detect_model()` — строка 13
  Вызовы: `strip`, `read_text`, `Path`.
- `def select_profile(cfg)` — строка 20
  Профиль платы: %s (%s) Вызовы: `detect_model`, `load`.

#### класс `_GpiozeroPin` — строка 30

- `def __init__(self, pin)` — строка 31
  Вызовы: `LED`.
- `def on(self)` — строка 38
  Вызовы: `on`.
- `def off(self)` — строка 41
  Вызовы: `off`.
- `def close(self)` — строка 44
  Вызовы: `close`.


#### класс `_GpiodPin` — строка 48

libgpiod: версии 2.x и 1.x Python-привязки (не проверялось на железе).

- `def __init__(self, chip, line)` — строка 51
  Вызовы: `request_lines`, `LineSettings`, `Chip`, `get_line`, `request`.
- `def on(self)` — строка 69
  Вызовы: `set_value`.
- `def off(self)` — строка 75
  Вызовы: `set_value`.
- `def close(self)` — строка 81
  Вызовы: `release`, `close`.

- `def make_power_pin(profile, cfg)` — строка 89
  Объект с on/off/close для питания колец или None.
- `def spi_ids(profile, cfg)` — строка 101
  Вызовы: `get`.

### `speaker/jarvis_speaker/platform/devices.py`

Строк: 124.

Автоопределение микрофона и динамика по выводу arecord -l / aplay -l.

Константы и таблицы:
- `_CARD` = `re.compile('card (\\d+): (\\S+) \\[(.*?)\\], device (\\d+): (.*)')`
- `_MIC_HINTS` = `('ac10', 'seeed', 'voicecard', '4mic', 'respeaker')`
- `_HW` = `re.compile('^(?:plug)?hw:(?:CARD=)?([^,]+)(?:,(?:DEV=)?(\\d+))?$')`
- `_JACK_HINTS` = `('headphones', 'bcm2835', 'analog')`
- `FALLBACK_OUT` = `{'formats': ['S16_LE'], 'rate_min': 44100, 'rate_max': 48000, 'channels_max': 2, 'probed': False}`

- `def _list(cmd)` — строка 12
  [(plughw:N,M, описание строкой)]
- `def find_mic()` — строка 27
  Вызовы: `_list`, `lower`.
- `def find_speaker()` — строка 35
  Вызовы: `_list`, `lower`.
- `def resolve(cfg_audio)` — строка 49
  Микрофон: %s, динамик: %s Вызовы: `find_mic`, `find_speaker`.
- `def parse_hw_params(text)` — строка 67
  Вывод aplay --dump-hw-params -> {formats, rate_min, rate_max, channels_max}.
- `def output_caps(device, max_rate=0, bits=32, simulate=False)` — строка 88
  Что умеет выход колонки (частоты, форматы, каналы) — для музыки в качестве файла. Спрашиваем само устройство (hw:N,M, без пересчёта plughw). Не вышло — 44,1/48 кГц, 16 бит, стерео: это умеет любой выход через plughw.

## Домен `speaker/jarvis_speaker/audio`

Весь звук колонки, кроме эхоподавления и модели кодового слова.

Обзор домена также в `speaker/jarvis_speaker/audio/README.md`.

### `speaker/jarvis_speaker/audio/__init__.py`

Строк: 37.

Аудио I/O, микрофоны, громкость и системные тоны.

- `def __getattr__(name)` — строка 10
  Вызовы: `AttributeError`.

### `speaker/jarvis_speaker/audio/agc.py`

Строк: 328.

Общий PGA на ADC1..4 по пику любого канала. Ориентир около −6 dBFS: пик ближе к полной шкале снижает одну и ту же PGA на всех каналах, не больше 3 дБ за кадр, пока пик не отойдёт. Если громкого сигнала нет 5 секунд, PGA возвращается к рабочей точке по +1 дБ. Цифровую громкость AC108, программный gain и ползунок ответа эта автоматика не двигает. Кривая с сервера по-прежнему запоминается (протокол не менялся) и на шаг PGA не влияет. Фон для панели считается как раньше.

Константы и таблицы:
- `PEAK_DB` = `-6.0`
- `CLIP_DB` = `PEAK_DB`
- `CLIP_STEP_DB` = `3.0`
- `CLIP_GAP_S` = `0.0`
- `RAISE_HOLD_S` = `5.0`
- `RAISE_STEP_DB` = `1.0`
- `RAISE_EVERY_S` = `5.0`
- `DROP_STEP_DB` = `3.0`
- `DROP_EVERY_S` = `0.5`
- `FLOOR_S` = `60.0`
- `FAST_S` = `0.5`
- `SIGNAL_S` = `3.0`
- `CAL_SETTLE_S` = `0.45`
- `CAL_BLEND` = `0.4`
- `CAL_MIN` = `0.5`
- `CAL_MAX` = `2.5`

- `def peak_db(v)` — строка 44
  Делает: `return 20 * math.log10(v / 32768.0) if v > 0 else -100.0`.
- `def _pct(values, p)` — строка 48
  Короткий шаг без отдельной подписи в исходнике.

#### класс `AutoGain` — строка 55

observe() — каждый кадр микрофона; step() — раз в ~0,5 с, шаг кривой.

- `def __init__(self, ctl, enabled=True, clock=time.monotonic)` — строка 58
  Вызовы: `Lock`, `deque`.
- `def set_curve(self, auto)` — строка 84
  Якоря с сервера: фон до усиления → децибелы PGA.
- `def set_base(self)` — строка 98
  Ручной PGA или «Подобрать» — новая рабочая точка и база порога слова.
- `def offset_db(self)` — строка 105
  Насколько PGA и цифра колонки ушли от базы. Порог слова вычитает это из фона.
- `def observe(self, raw_peak, mono, post_gain_peak=0)` — строка 115
  Пик любого канала. Близко к полной шкале — общая PGA вниз.
- `def _remember(self, mono)` — строка 128
  Вызовы: `astype`, `frombuffer`, `mean`, `array`, `log10`, `_hw_db`, `clock`, `_latch`.
- `def _hw_db(self)` — строка 145
  Сколько децибел PGA и цифры карты уже сидит в отсчёте АЦП.
- `def _latch(self)` — строка 159
  Вызовы: `levels`, `get`.
- `def _cut_peak(self, pdb)` — строка 166
  АРУ: %s (%s) Вызовы: `clock`, `levels`, `get`, `apply`, `time`.
- `def _learn(self)` — строка 192
  Если шаг PGA сдвинул отсчёт не на подпись регулятора — поправить _k. Вызывать, держа self.lock. Берёт только ровный кусок после шага: речь и перегрузка коэффициент не двигают.
- `def stats(self)` — строка 232
  Вызовы: `clock`, `_pct`.
- `def target_db(self, floor_db, cur)` — строка 257
  Вызовы: `get`.
- `def _move(self, new, reason)` — строка 278
  АРУ: %s (%s) Вызовы: `levels`, `get`, `apply`, `time`.
- `def step(self)` — строка 295
  После тишины — +1 дБ раз в 5 с, не выше рабочей точки. Цифру не трогает.
- `def describe(self)` — строка 317
  Вызовы: `stats`, `levels`, `target_db`, `offset_db`, `clock`.


### `speaker/jarvis_speaker/audio/array.py`

Строк: 418.

Четыре синхронных канала: широкие лучи до слова, задержки по слову, один моно 16 кГц. Кадры каналов уже с одного такта — отдельно по часам их не равняем. До оценки направления на каналах только общее: ФВЧ, разовые калибровочные коэффициенты и линейное эхо с одной опорой. Нормализация — один скаляр уже на моно после 48→16 кГц.

Константы и таблицы:
- `SPEED` = `343.0`
- `_SIDE_M` = `0.058298`
- `_HALF` = `_SIDE_M / 2.0`
- `SQUARE_XY` = `((_HALF, _HALF), (-_HALF, _HALF), (-_HALF, -_HALF), (_HALF, -_HALF))`

- `def positions_from(cfg, channels)` — строка 36
  Метры, порядок ADC1.. Канал. Явный mic_xy из конфига важнее встроенного квадрата.
- `def layout_of(pos)` — строка 49
  Вызовы: `mean`, `svd`.
- `def beam_angles(pos)` — строка 59
  Квадрат — шаг 45°. Линия — веер вдоль самой решётки.
- `def arrival_delays(pos, azimuth, rate)` — строка 69
  Задержка прихода плоской волны, отсчёты. Больше — микрофон слышит позже.
- `def azimuth_of(pos, delays, rate)` — строка 76
  Азимут луча по тем же задержкам, что идут в delay-and-sum. 0 — ось +x геометрии микрофонов, против часовой к +y. None, если задержки почти нулевые и направления нет.
- `def dbfs(x)` — строка 98
  Вызовы: `reshape`, `asarray`, `dot`, `log10`.
- `def gcc_phat_delay(a, b, rate, max_lag)` — строка 106
  Задержка a относительно b в отсчётах (дробная). a[n] ≈ b[n − lag]. PHAT по полосе речи, не одна фаза на всю полосу: пик взаимной корреляции и парабола по трём точкам.
- `def estimate_delays(x, rate, max_lag=None)` — строка 134
  Дробные задержки каналов относительно первого, на частоте этого буфера.
- `def delay_and_sum(x, delays)` — строка 145
  Сдвинуть каналы к первому и сложить. delays — насколько канал позже первого.
- `def band_energy(y, rate)` — строка 155
  Вызовы: `reshape`, `asarray`, `hanning`, `rfft`, `rfftfreq`.

#### класс `MonoNorm` — строка 166

Один скаляр на моно 16 кГц. Задержек не двигает.

- `def __init__(self, target_db=-20.0, max_db=18.0, quiet_db=-55.0)` — строка 169
  Короткий шаг без отдельной подписи в исходнике.
- `def _want(self, db)` — строка 176
  Короткий шаг без отдельной подписи в исходнике.
- `def once(self, x)` — строка 181
  Один коэффициент на весь фрагмент, состояние потока не трогает.
- `def apply_float(self, x)` — строка 187
  Вызовы: `reshape`, `asarray`, `_want`, `dbfs`, `float32`.
- `def apply(self, frame)` — строка 195
  Вызовы: `astype`, `frombuffer`, `apply_float`, `tobytes`, `clip`.


#### класс `CommonHPF` — строка 201

Один ФВЧ на все каналы: убирает постоянную, задержки одинаковые.

- `def __init__(self, rate, channels, fc=80.0)` — строка 204
  Вызовы: `exp`, `zeros`.
- `def __call__(self, x)` — строка 209
  Вызовы: `empty_like`, `float32`, `copy`.


#### класс `ChanRing` — строка 221

Один буфер на все каналы. Столбцы кадра пишутся как пришли, без подравнивания.

- `def __init__(self, channels, cap)` — строка 224
  Вызовы: `zeros`.
- `def write(self, x)` — строка 229
  Вызовы: `asarray`, `concatenate`.
- `def latest(self, n)` — строка 240
  Вызовы: `zeros`, `copy`.

- `def _pcm(x)` — строка 247
  Делает: `return np.clip(np.round(np.asarray(x, np.float32) * 32768.0), -32768, 32767).astype('<i2').tobytes()`.

#### класс `ArrayFront` — строка 251

Кадр S16 48 кГц, 4 канала → моно 16 кГц для детектора и сервера.

- `def __init__(self, channels, cfg=None, chunk_ms=40)` — строка 254
  Вызовы: `positions_from`, `beam_angles`, `arrival_delays`, `get`, `asarray`, `pad`, `CommonHPF`, `LinearPhaseDecimator`.
- `def _ensure_bank(self, echo, rate)` — строка 289
  Вызовы: `get`, `LinearMicBank`.
- `def hold_current(self)` — строка 300
  Луч, который сейчас слышит детектор, — до конца разговора.
- `def hold(self, delays)` — строка 304
  Направление слова: %.0f° Вызовы: `reshape`, `asarray`, `degrees`.
- `def azimuth(self)` — строка 312
  Радианы, та же ось, что у лучей. None, пока задержки ничего не говорят.
- `def release(self)` — строка 316
  Короткий шаг без отдельной подписи в исходнике.
- `def _prepare(self, raw)` — строка 320
  Вызовы: `reshape`, `astype`, `frombuffer`, `hpf`.
- `def _cancel(self, x, echo, t)` — строка 327
  4 канала на 48 кГц не успевают (%.0f мс) — общий дециматор до эхоподавления Вызовы: `ChanRing`, `feed`, `_ensure_bank`, `perf_counter`, `reference_at`, `process`.
- `def _beam_mono(self, x)` — строка 350
  Вызовы: `delay_and_sum`, `_geom_now`, `append`, `band_energy`, `asarray`, `argmax`.
- `def _geom_now(self, rate)` — строка 367
  Короткий шаг без отдельной подписи в исходнике.
- `def _track(self, playing)` — строка 371
  Вызовы: `monotonic`, `latest`, `band_energy`, `mean`, `estimate_delays`.
- `def process(self, raw, echo=None, playing=False, t=None)` — строка 386
  Вызовы: `_prepare`, `_cancel`, `write`, `_track`, `_beam_mono`, `feed`, `dbfs`, `_pcm`.
- `def render_wake(self, lookback_16, post_16, gain=1.0)` — строка 400
  Фрагмент слова на частоте обработки → моно 16 кГц и уровень до нормализации.


### `speaker/jarvis_speaker/audio/audio_in.py`

Строк: 226.

Микрофон: постоянный arecord, кадры по chunk_ms, кольцевой буфер pre-roll. Для отладки: цифровое усиление (gain_db), подстановка записи вместо микрофона (inject: запись проходит весь путь, как будто её сказали в комнате), измерение уровня и фона (meter) и «отводы» (taps) для монитора и сохранения записей.


#### класс `AudioIn(threading.Thread)` — строка 19

- `def __init__(self, device, rate, chunk_ms, preroll_ms, on_frame, simulate=False, gain_db=0.0, channels=1, mix='mean', array_cfg=None)` — строка 20
  Вызовы: `__init__`, `ChannelMixer`, `Lock`, `NoiseMeter`, `deque`, `Event`.
- `def preroll(self)` — строка 57
  Снимок последних кадров (включая только что пришедший).
- `def inject(self, pcm)` — строка 61
  Подставить запись (16 кГц, 16 бит, моно) вместо микрофона. Возвращает длительность.
- `def compensate(self, delta_db, ramp_s=0.0)` — строка 72
  Добавить поправку delta_db (обычно −шаг усиления АРУ). ramp_s > 0 — ввести её плавно за это время (аналоговое усиление платы меняется с задержкой).
- `def _comp_next(self)` — строка 84
  Поправка на начало и конец текущего кадра (дБ).
- `def injecting(self)` — строка 98
  Делает: `return bool(self._inject)`.
- `def _front(self)` — строка 101
  Вызовы: `ArrayFront`.
- `def _deliver(self, frame, t=None, *, raw_peak=None, aec_done=False)` — строка 107
  АРУ Вызовы: `popleft`, `_comp_next`, `apply_ramp`, `apply_gain`, `peak_of`, `agc_hook`.
- `def run(self)` — строка 157
  Микрофон не найден; повтор через 5 с Вызовы: `monotonic`, `is_set`, `_deliver`, `sleep`, `wait`, `Popen`.
- `def stop(self)` — строка 219
  Вызовы: `kill`.


### `speaker/jarvis_speaker/audio/audio_out.py`

Строк: 463.

Воспроизведение ответа, радио и музыки: PCM-кадры -> aplay. * Громкость колонки применяется здесь к каждому куску (сервер шлёт звук без масштабирования): изменение громкости слышно сразу, даже посреди радио. * Формат потока объявляет сервер в tts_start: частота, каналы, s16le или s32le (музыка в качестве файла — колонка 0.10.5+; речь — 48 кГц моно s16le). * Буфер вывода небольшой (out_buffer_ms, канал к aplay — 4 КБ): по команде «стоп» (abort) звук плавно затихает за stop_fade_ms, а не доигрывает секунды запаса. * Поток, который закончился сам (tts_end) или затухает, не обрывается следующим: новый поток ждёт, пока прошлый доиграет (смена частоты между треками без потерь).

Константы и таблицы:
- `FADE` = `object()`
- `FORMATS` = `{'s16le': ('S16_LE', 2), 's32le': ('S32_LE', 4)}`
- `F_SETPIPE_SZ` = `1031`

- `def fade_out(data, width, channels)` — строка 34
  Плавное затухание до тишины по всей длине куска (косинус: без щелчка в конце).
- `def stretch_pcm(data, width, channels, ratio)` — строка 58
  ratio — сколько отсчётов выйдет на один входной. Больше 1: песня звучит медленнее.

#### класс `_Stream` — строка 78

- `def __init__(self, sid, rate, channels, fmt, extra_db, prev)` — строка 79
  Вызовы: `Queue`, `Event`.
- `def live(self)` — строка 104
  Делает: `return not (self.done.is_set() or self.killed)`.
- `def kill(self)` — строка 107
  Вызовы: `put`, `kill`.


#### класс `AudioOut` — строка 118

- `def __init__(self, device, prebuffer_ms=150, simulate=False, on_finished=None, gain_fn=None, buffer_ms=200, fade_ms=500)` — строка 119
  Вызовы: `Lock`, `deque`.
- `def is_busy(self)` — строка 142
  Играет поток, который не обрывают (затухающий хвост — уже не «занято»).
- `def playing_id(self)` — строка 147
  Id звука, который сейчас играет. Пусто, если динамик молчит.
- `def _find(self, stream_id)` — строка 152
  Вызовы: `live`.
- `def received(self, stream_id)` — строка 158
  Сколько байт потока пришло от сервера (None — этот поток не играет).
- `def position(self, stream_id)` — строка 163
  Сколько байт потока уже прозвучало (оценка). None — поток не играет. Звук идёт в aplay без обратной связи, поэтому считаем так: с первой записи позиция идёт в реальном времени, но не дальше записанного.
- `def song_s(self, stream_id)` — строка 179
  Секунды песни, которые уже должны были прозвучать (без растяжения темпа).
- `def release(self, stream_id='')` — строка 191
  media_go: колонки, которые ждали общую отмашку, начинают играть.
- `def nudge(self, stream_id, error_s)` — строка 199
  error_s > 0 — эта колонка впереди остальных, чуть замедлить. < 0 — ускорить.
- `def bytes_per_second(self)` — строка 213
  Короткий шаг без отдельной подписи в исходнике.
- `def _note_level(self, part, width)` — строка 217
  Вызовы: `astype`, `frombuffer`, `mean`, `log10`, `append`, `monotonic`.
- `def recent_db(self, window_s=0.5)` — строка 229
  Самый громкий звук, отданный в динамик за window_s (дБ полной шкалы). None — неизвестно (нет numpy). Звук звучит позже записи на буфер aplay, поэтому окно берётся с запасом.
- `def start(self, stream_id, rate, extra_db=0.0, channels=1, fmt='s16le', hold=False)` — строка 245
  extra_db: поправка громкости этого потока (реплики) к громкости колонки. hold: не открывать aplay, пока не придёт release (общий старт нескольких колонок).
- `def _scale(self, chunk, extra_db, width=2)` — строка 264
  Вызовы: `gain_fn`, `apply_gain`.
- `def write(self, data)` — строка 271
  Вызовы: `live`, `put`.
- `def end(self)` — строка 277
  Вызовы: `live`, `put`.
- `def abort(self, stream_id)` — строка 283
  «Стоп» с сервера: поток stream_id плавно затихает за fade_ms (запас не доигрывается). -> True, если этот поток и играл.
- `def stop(self)` — строка 296
  Прервать всё сразу (кодовое слово, обрыв связи, ошибка).
- `def _open(self, s)` — строка 306
  Вызовы: `Popen`, `fcntl`, `fileno`, `kill`.
- `def _note_song(self, s, src_n)` — строка 324
  src_n — байты песни до растяжения темпа.
- `def _out(self, s, proc, data, fading_ok=False)` — строка 334
  Отдать кусок в aplay частями по ~20 мс, чтобы «стоп» был слышен сразу. -> сколько байт отдано (меньше длины — прервали).
- `def _run(self, s)` — строка 365
  [PLAY] %.1f с звука Вызовы: `wait`, `get`, `append`, `_scale`, `monotonic`, `is_set`.
- `def _fade(self, s, proc, pending)` — строка 444
  Затухание: следующие fade_ms из того, что пришло, — с плавным спадом.


### `speaker/jarvis_speaker/audio/decimate.py`

Строк: 109.

Один линейно-фазовый перевод 48000 → 16000 на все каналы сразу. Отдельный ресемплер на канал не используется: у них разъехалась бы задержка. Один и тот же FIR и одна фаза прореживания — взаимный сдвиг каналов не меняется.

Константы и таблицы:
- `CAPTURE_RATE` = `48000`
- `OUT_RATE` = `16000`
- `FACTOR` = `CAPTURE_RATE // OUT_RATE`

- `def lowpass(taps, cutoff)` — строка 17
  Линейно-фазовый ФНЧ, cutoff — доля частоты Найквиста (0..1).

#### класс `LinearPhaseDecimator` — строка 27

Поток (n,) или (n, каналы) → каждый FACTOR-й отсчёт после одного ФНЧ. История и фаза общие: каналы не получают разных групповых задержек.

- `def __init__(self, factor=FACTOR, taps=96, cutoff=0.9 / FACTOR)` — строка 33
  Вызовы: `lowpass`.
- `def feed(self, x)` — строка 39
  Вызовы: `asarray`, `zeros`, `concatenate`, `empty`, `convolve`, `copy`, `arange`.

- `def decimate_block(x, factor=FACTOR)` — строка 61
  Целый фрагмент тем же FIR, без отдельного состояния на канал.

#### класс `LinearPhaseUpsampler` — строка 67

Одна опора 16 кГц → частота микрофонов. Один фильтр, без сдвига на канал.

- `def __init__(self, factor=FACTOR)` — строка 70
  Вызовы: `LinearPhaseDecimator`.
- `def feed(self, x)` — строка 74
  Вызовы: `reshape`, `asarray`, `zeros`, `convolve`, `astype`.

- `def fractional_shift(x, delay)` — строка 85
  Чистая задержка в отсчётах (дробная — коротким sinc). delay > 0 — сигнал позже.

### `speaker/jarvis_speaker/audio/levels.py`

Строк: 167.

Уровень звука и фон (шумовой пол) микрофона, усиление, чтение WAV. Только стандартная библиотека: работает и без numpy.

Константы и таблицы:
- `FULL` = `32768.0`
- `SILENCE_DB` = `-96.0`

- `def frame_db(frame)` — строка 16
  Среднеквадратичный уровень кадра в дБ относительно полной шкалы (dBFS).
- `def apply_gain(frame, gain, width=2)` — строка 33
  Цифровое усиление/ослабление PCM S16_LE (width 2) или S32_LE (width 4) с ограничением (без переполнения).
- `def apply_ramp(frame, g0, g1, knee=0.89)` — строка 56
  Усиление, плавно меняющееся от g0 к g1 внутри кадра, с мягким ограничением выше knee полной шкалы (поправка АРУ не должна сама обрезать громкий звук).

#### класс `NoiseMeter` — строка 88

Текущий уровень и фон за последние window_s секунд. Фон = 20-й процентиль уровней кадров: речь и короткие звуки его почти не поднимают, а постоянный шум (вентилятор, телевизор, улица) поднимает. Пока колонка сама играет звук, кадры в фон не идут (paused), иначе собственный голос колонки считался бы шумом.

- `def __init__(self, window_s=10.0, frame_s=0.04, percentile=0.2)` — строка 97
  Вызовы: `deque`.
- `def add(self, frame)` — строка 106
  Вызовы: `frame_db`, `paused`, `append`.
- `def take_peak(self)` — строка 119
  Короткий шаг без отдельной подписи в исходнике.

- `def read_wav_16k_mono(path_or_file)` — строка 124
  WAV 8/16 бит, моно или стерео, любая частота -> PCM 16 кГц 16 бит моно.
- `def write_wav(path, pcm, rate=16000)` — строка 157
  Вызовы: `setnchannels`, `setsampwidth`, `setframerate`, `writeframes`.
- `def stamp()` — строка 165
  Делает: `return time.strftime('%Y%m%d-%H%M%S')`.

### `speaker/jarvis_speaker/audio/mic.py`

Строк: 438.

Микрофоны: сведение каналов (AC108 — 4 микрофона) и чувствительность. Три ступени, от лучшей к худшей: * pga_db — аналоговый предусилитель AC108 («ADC1..4 PGA gain», 0..31 дБ): голос поднимается над собственным шумом платы. Ставится через amixer; * adc_db — цифровая громкость каналов AC108 («CH1..4 digital volume»); * gain_db — цифровое усиление колонки (как раньше [audio] gain_db). Цифровые ступени поднимают и голос, и шум; полезны, когда аналоговое уже на максимуме. Сведение: mix = "mean" — среднее всех живых каналов (голос той же громкости, шум самих микрофонов до ~6 дБ ниже для четырёх); "1".."4" — один микрофон. Канал, который молчит (AC108 иногда «теряет» канал), из среднего выпадает…

Константы и таблицы:
- `SILENCE_DB` = `-100.0`
- `DEAD_DB` = `30.0`
- `PGA_RE` = `re.compile('pga', re.I)`
- `ADC_RE` = `re.compile('(ch\\s*\\d+.*digital\\s+vol)|(adc\\s*\\d+.*digital\\s+vol)', re.I)`
- `CAPTURE_RE` = `re.compile('(capture|mic).*volume', re.I)`
- `FIELDS` = `('pga_db', 'adc_db', 'gain_db', 'mix', 'agc')`

- `def parse_contents(text)` — строка 45
  Вывод `amixer -c N contents` -> [{numid, name, min, max, values, db_min, db_step}].

#### класс `Stage` — строка 84

Группа одинаковых регуляторов (по одному на канал), управляется в дБ.

- `def __init__(self, kind, controls)` — строка 87
  Короткий шаг без отдельной подписи в исходнике.
- `def to_db(self, v)` — строка 94
  Короткий шаг без отдельной подписи в исходнике.
- `def from_db(self, db)` — строка 99
  Короткий шаг без отдельной подписи в исходнике.
- `def describe(self)` — строка 106
  Вызовы: `to_db`.


#### класс `AlsaMixer` — строка 114

Регуляторы звуковой карты микрофона через amixer (alsa-utils уже стоят).

- `def __init__(self, card, runner=None)` — строка 117
  Вызовы: `refresh`.
- `def _run(args)` — строка 125
  Вызовы: `run`, `OSError`, `strip`.
- `def refresh(self)` — строка 131
  Вызовы: `parse_contents`, `run`, `search`, `append`, `sort`, `Stage`.
- `def set_db(self, kind, db)` — строка 158
  Вызовы: `get`, `KeyError`, `from_db`, `run`, `join`, `to_db`.
- `def describe(self)` — строка 169
  Делает: `return {k: s.describe() for k, s in self.stages.items()}`.

- `def card_of(device)` — строка 173
  plughw:3,0 -> "3"; plughw:CARD=seeed4micvoicec,DEV=0 -> "seeed4micvoicec".
- `def card_channels(card, runner=None)` — строка 184
  Сколько каналов отдаёт карта при записи (по /proc/asound/cardN/stream или имени).
- `def peak_of(frame)` — строка 201
  max |отсчёта| кадра S16_LE.
- `def _db(ms)` — строка 213
  Делает: `return 10 * math.log10(ms / (32768.0 * 32768.0)) if ms > 0 else SILENCE_DB`.

#### класс `ChannelMixer` — строка 217

Кадр с N каналами (S16_LE, чередование) -> моно; уровни каналов для монитора.

- `def __init__(self, channels, mix='mean')` — строка 220
  Короткий шаг без отдельной подписи в исходнике.
- `def set_mix(self, mix)` — строка 228
  Вызовы: `isdigit`, `ValueError`.
- `def __call__(self, raw)` — строка 234
  Вызовы: `peak_of`, `reshape`, `frombuffer`, `astype`, `mean`, `_track`, `isdigit`, `tobytes`.
- `def _track(self, ms)` — строка 269
  Вызовы: `_db`.
- `def describe(self)` — строка 279
  Делает: `return {'channels': self.channels, 'mix': self.mix, 'levels': [round(x, 1) for x in self.levels], 'alive': list(self.alive)}`.


#### класс `MicControl` — строка 289

Сохранённые настройки микрофона и их применение (ALSA + колонка).

- `def __init__(self, state_dir, cfg_audio, device, mic=None, simulate=False, runner=None)` — строка 292
  Вызовы: `Path`, `card_of`, `AlsaMixer`, `Lock`, `_load`.
- `def _load(self)` — строка 307
  Вызовы: `loads`, `read_text`.
- `def _save(self)` — строка 314
  Не удалось сохранить настройки микрофона: %s Вызовы: `with_suffix`, `write_text`, `dumps`, `replace`.
- `def _ensure_mixer(self)` — строка 322
  Регуляторы платы найдены? Если нет — поискать снова (драйвер мог подняться позже).
- `def _retry_later(self, tries=12, every=10.0)` — строка 330
  После загрузки Pi драйвер AC108 иногда готов позже службы: пробуем ещё 2 минуты.
- `def start(self)` — строка 345
  При запуске: вернуть сохранённое (плата после перезагрузки забывает регуляторы).
- `def apply(self, ch, save=True, source='user')` — строка 362
  {pga_db, adc_db, gain_db, mix, agc} -> применить то, что пришло. -> describe(). source="agc" — шаг автоматики: база не меняется, на диск не пишется.
- `def levels(self)` — строка 414
  Текущие ступени для АРУ: {pga, gain, pga_min, pga_max} (дБ; pga=None — нет на плате).
- `def describe(self)` — строка 423
  Вызовы: `describe`, `log10`, `get`, `time`.


### `speaker/jarvis_speaker/audio/outmixer.py`

Строк: 233.

Аппаратная (системная) громкость: регулятор воспроизведения звуковой карты колонки. Громкость колонки (0..1, кривая v²: 50% = −12 дБ, 10% = −40 дБ) делится на две ступени: * аппаратная — ALSA-регулятор карты, на которую играет колонка («Master», «Speaker», «Headphone», «PCM», «Digital»…), ставится через amixer в дБ по шкале драйвера. У кодека с аналоговым регулятором (WM8960, многие USB-карты) вместе с громкостью уходит вниз и шипение усилителя, а ЦАП работает на полной разрядности; * программная — множитель PCM в колонке (как раньше). Берёт то, что не досталось железу: запас HEADROOM_DB (чтобы поправка реплики «+6 дБ на крик» оставалась слышна) и всё ниже минимума регулятора. Без регулятор…

Константы и таблицы:
- `HEADROOM_DB` = `6.0`
- `PREFER` = `('master', 'speaker', 'headphone', 'pcm', 'digital', 'dac', 'line out', 'lineout', 'playback', 'output')`
- `EXCLUDE` = `re.compile('capture|mic|boost|bypass|beep|adc|input|loopback|sidetone|monitor|3d|bass|treble|\\bdc\\b|\\bac\\b|mixer|pga|aux|left|right|mono out', re.I)`
- `PLAYBACK` = `re.compile('^(.*?)\\s*playback volume$', re.I)`

- `def _rank(prefix)` — строка 40
  Вызовы: `lower`, `strip`, `index`.
- `def pick_control(controls, want='')` — строка 53
  Регулятор воспроизведения из `amixer contents`: заданный по имени или лучший.

#### класс `HwVolume` — строка 76

Регулятор воспроизведения карты device. mode: "auto" | "software" | имя регулятора.

- `def __init__(self, device, mode='auto', ceiling_db=0.0, runner=None, simulate=False)` — строка 79
  Вызовы: `card_of`, `Lock`, `refresh`.
- `def _run(args)` — строка 97
  Вызовы: `run`, `OSError`, `strip`.
- `def refresh(self)` — строка 104
  Громкость — аппаратная: «%s» карты %s (%.1f…%.1f дБ, потолок %.1f дБ) Вызовы: `run`, `pick_control`, `parse_contents`, `get`, `Stage`, `group`.
- `def active(self)` — строка 145
  Делает: `return self.stage is not None`.
- `def min_db(self)` — строка 149
  Делает: `return self.stage.to_db(self.stage.min) if self.stage else 0.0`.
- `def max_db(self)` — строка 153
  Делает: `return self.stage.to_db(self.stage.max) if self.stage else 0.0`.
- `def ceiling_db(self)` — строка 157
  Короткий шаг без отдельной подписи в исходнике.
- `def split(self, target_db, headroom=HEADROOM_DB)` — строка 163
  Целевое ослабление (дБ, -inf = тишина) -> (значение регулятора, его дБ, остаток для программы в дБ). Без регулятора — (None, None, target_db). headroom — на сколько регулятор выше цели, чтобы короткий «громче» ещё поместился в программе. Для ответа сервер уже прислал готовые децибелы, запас сверху не нужен: иначе ручка встаёт на 6 дБ громче цели и у колонки с низким потолком сумма не добирается до неё.
- `def apply(self, target_db, headroom=HEADROOM_DB)` — строка 185
  Поставить регулятор под целевую громкость. -> остаток для программы, дБ.
- `def set_ceiling(self, db)` — строка 211
  Делает: `self.ceiling_cfg = max(-60.0, min(12.0, float(db)))`.
- `def describe(self)` — строка 214
  Вызовы: `update`.

- `def split_text(hw, volume)` — строка 225
  «при 50%: регулятор −6 дБ + программно −6 дБ» — для doctor и журнала.

### `speaker/jarvis_speaker/audio/sounds.py`

Строк: 119.

Локальные тоны состояний: генерируются сами (wave + math) и играются aplay. Работают без сервера: «нет сети», «ищу сервер» слышны всегда.

Константы и таблицы:
- `RATE` = `24000`
- `TONES` = `{'boot': [(523, 90), (659, 90), (784, 150)], 'connected': [(659, 90), (880, 150)], 'link_lost': [(660, 100), (440, 170)], 'net_lost': [(330, 120), (247, 210)],…`
- `TONE_LEVEL` = `0.2`

- `def duration(name)` — строка 37
  Делает: `return sum((ms for _, ms in TONES[name])) / 1000.0`.
- `def synth(name, volume, rate=RATE)` — строка 41
  PCM S16_LE моно. Плавное нарастание и спад убирают щелчки.
- `def write_wav(path, pcm, rate=RATE)` — строка 59
  Вызовы: `setnchannels`, `setsampwidth`, `setframerate`, `writeframes`.

#### класс `SoundPlayer` — строка 72

Тоны играются через aplay из памяти; громкость колонки накладывается при каждом проигрывании, так что тоны всегда звучат на текущей громкости, в том числе до подключения к серверу.

- `def __init__(self, device, gain_fn=None, enabled=True, simulate=False, is_busy=None)` — строка 77
  Вызовы: `Queue`, `start`, `Thread`.
- `def play(self, name, extra_db=0.0, force=False)` — строка 89
  extra_db: поправка реплики. force: играть, даже если идёт речь.
- `def pcm(self, name, extra_db=0.0)` — строка 100
  Вызовы: `synth`, `apply_gain`, `gain_fn`.
- `def _run(self)` — строка 105
  [SOUND] %s (×%.2f) Вызовы: `get`, `gain_fn`, `sleep`, `duration`, `run`, `pcm`.


### `speaker/jarvis_speaker/audio/volume.py`

Строк: 207.

Громкость колонки: одна на всё, что колонка играет. * Значение 0..1 хранится в /var/lib/jarvis/volume.json, переживает перезагрузку и действует без сервера (тоны «нет сети», «ищу сервер» тоже). * Менять можно: `jarvis-speaker volume 40` на Pi, `config_update {"volume": 0.4}` с сервера (панель, «громче/тише»), ползунком в мониторе. Действует последнее изменение. * Колонка сама применяет громкость к ответам, радио, будильникам и своим тонам; сервер шлёт звук без масштабирования (caps.volume = "speaker" в hello). * Об изменении колонка сообщает серверу: event {name: "volume", data: {volume, source}}. Кривая: множитель = volume² (как раньше на сервере): 50% на ползунке — заметно тише, но не шёп…

Константы и таблицы:
- `MIN_STEP` = `0.001`

- `def clamp01(v)` — строка 34
  Делает: `return min(1.0, max(0.0, float(v)))`.
- `def curve(v)` — строка 38
  Делает: `return v * v`.
- `def db_to_mul(db)` — строка 42
  Делает: `return 10 ** (db / 20)`.
- `def target_db(v)` — строка 46
  Громкость 0..1 -> ослабление, дБ (кривая v²; 0 -> -inf).

#### класс `Volume` — строка 51

- `def __init__(self, path=None, default=0.5)` — строка 52
  Вызовы: `Lock`, `clamp01`, `curve`, `loads`, `read`, `items`.
- `def attach_hw(self, hw)` — строка 73
  Подключить аппаратный регулятор и сразу выставить на нём громкость.
- `def _apply_hw(self)` — строка 78
  Вызовы: `_apply_db`, `target_db`.
- `def _apply_db(self, db, headroom=6.0)` — строка 81
  Поставить выход на db дБ от полной шкалы. Значение ползунка не меняет.
- `def hold_target(self, db)` — строка 91
  На время фразы поставить регулятор на db дБ от полной шкалы. В volume.json не пишется: после release() возвращается базовая громкость. Сервер присылает это число в tts_start.reply_db.
- `def release(self)` — строка 107
  Вернуть регулятор к базовой громкости, если его сдвигали на время ответа.
- `def _report(self, source)` — строка 116
  Сообщить серверу, сколько сейчас слышно. Ползунок не меняется.
- `def playback_report(self)` — строка 126
  Что ушло бы в event volume: ползунок, регулятор и сумма, которую слышно.
- `def remember(self, **kw)` — строка 134
  Сохранить дополнительные поля в volume.json (потолок регулятора, уровень тонов).
- `def add_listener(self, fn)` — строка 140
  fn(value, source): вызывается после каждого изменения.
- `def set(self, v, source='local')` — строка 144
  Громкость %d%% (%s) Вызовы: `clamp01`, `_save`, `_apply_hw`, `fn`.
- `def total_db(self, extra_db=0.0)` — строка 162
  Сколько всего (железо + программа) звук ослаблен относительно полной шкалы выхода, дБ — для монитора и будущего эхоподавления (опорный сигнал).
- `def step(self, delta, source='local')` — строка 169
  Делает: `return self.set(self.value + delta, source)`.
- `def gain(self, extra_db=0.0)` — строка 172
  Множитель для PCM: программная часть громкости колонки (с аппаратным регулятором — только остаток) с поправкой реплики, не больше 1.
- `def _save(self)` — строка 180
  Громкость не сохранена: %s Вызовы: `dump`, `replace`.

- `def parse_request(text, current)` — строка 192
  Аргумент `jarvis-speaker volume`: 40 | 40% | 0.4 | +10 | -10 -> 0..1.

## Домен `speaker/jarvis_speaker/aec`

Адаптивное эхоподавление и подстройка свипами.

Обзор домена также в `speaker/jarvis_speaker/aec/README.md`.

### `speaker/jarvis_speaker/aec/__init__.py`

Строк: 5.

Эхоподавление (AEC).

### `speaker/jarvis_speaker/aec/echo.py`

Строк: 1241.

Эхоподавление (колонка 0.13.0): колонка не слышит саму себя — ответ, музыку, звук ТВ. Устроено как адаптивная система, которой не нужно знать конструкцию колонки: 1. Опорный сигнал. Всё, что колонка отдаёт в динамик (AudioOut), после программной громкости и с поправкой на аппаратную (регулятор платы) переводится в 16 кГц моно и кладётся на общую ось времени с микрофоном — по номерам отсчётов микрофона (RefTimeline). Вместо этого можно читать ALSA-петлю (snd-aloop) — тогда в опорный попадает и звук Kodi, который идёт в HDMI мимо колонки ([aec] reference). 2. Задержка «отдали → услышали» (DelayTracker). Каждые полсекунды, пока что-то играет, GCC-PHAT между микрофоном и опорным в окне −0,1…+0,…

Константы и таблицы:
- `RATE` = `16000`
- `N` = `320`
- `RING` = `1 << 18`
- `PRE` = `128`
- `EARLY` = `400`
- `FUTURE` = `RATE`
- `DEFAULTS` = `{'enabled': True, 'tail_ms': 250, 'min_delay_ms': -100, 'max_delay_ms': 900, 'res': 1.0, 'res_floor_db': -18.0, 'reference': 'output', 'cal_level_db': -16.0}`
- `_KERN` = `{}`
- `FK` = `32`

- `def _hann(n)` — строка 71
  Делает: `return (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(n) / n)).astype(np.float32)`.

#### класс `Downsampler` — строка 76

Поток PCM любой частоты (s16/s32, моно/стерео) -> float32 16 кГц моно, без разрывов между кусками: ФНЧ 7 кГц на исходной частоте + линейная интерполяция.

- `def __init__(self, rate)` — строка 82
  Вызовы: `arange`, `sinc`, `hamming`, `astype`, `zeros`.
- `def to_mono(data, width, channels)` — строка 97
  Вызовы: `frombuffer`, `astype`, `mean`, `reshape`.
- `def feed(self, x)` — строка 106
  Вызовы: `zeros`, `concatenate`, `astype`, `convolve`, `append`, `asarray`, `floor`, `minimum`.


#### класс `MicClock` — строка 136

Номер отсчёта микрофона <-> time.monotonic(): по самым ранним приходам кадров (кадр не может прийти раньше, чем записан), с медленным подтягиванием вверх.

- `def __init__(self)` — строка 140
  Короткий шаг без отдельной подписи в исходнике.
- `def frame(self, t_arrival, n)` — строка 144
  Короткий шаг без отдельной подписи в исходнике.
- `def index_at(self, t)` — строка 152
  Делает: `return None if self.base is None else (t - self.base) * RATE`.
- `def reset(self)` — строка 155
  Делает: `self.base, self.count = (None, 0)`.


#### класс `Ring` — строка 159

Кольцевой буфер float32 по абсолютному номеру отсчёта.

- `def __init__(self, size=RING)` — строка 162
  Вызовы: `zeros`.
- `def get(self, start, n)` — строка 166
  Вызовы: `copy`, `concatenate`.
- `def put(self, start, x, add=False)` — строка 173
  Короткий шаг без отдельной подписи в исходнике.
- `def zero(self, start, n)` — строка 186
  Вызовы: `put`, `zeros`.


#### класс `RefTimeline` — строка 191

Опорный сигнал на оси номеров отсчётов микрофона. Потоки вывода складываются.

- `def __init__(self, clock)` — строка 194
  Вызовы: `Ring`, `Lock`.
- `def advance(self, mic_end)` — строка 201
  Микрофон дошёл до mic_end: освободить место под будущее.
- `def write(self, idx, x, mic_now)` — строка 210
  Вызовы: `put`.
- `def get(self, start, n)` — строка 223
  Вызовы: `get`.


#### класс `OutTap` — строка 228

Отвод с вывода колонки: кусок PCM, ушедший в aplay, -> на ось времени. Отсчёт n потока звучит в t0 + n/частота: t0 — первая запись (aplay набирает буфер почти сразу: сервер шлёт быстрее реального времени). Если кусок записали позже, чем он «должен был» прозвучать, — была недогрузка, t0 сдвигается. Остальное (буфер, путь по воздуху, саундбар) находит DelayTracker.

- `def __init__(self, timeline, gain_fn=None)` — строка 236
  Вызовы: `Lock`.
- `def __call__(self, key, rate, channels, width, data, t_write)` — строка 242
  Вызовы: `get`, `clear`, `Downsampler`, `to_mono`, `feed`, `index_at`, `gain_fn`, `float32`.
- `def end(self, key)` — строка 275
  Вызовы: `pop`.


#### класс `LoopbackRef(threading.Thread)` — строка 280

Опорный из ALSA-петли (snd-aloop): всё, что играет система, в т. ч. Kodi в HDMI.

- `def __init__(self, device, timeline)` — строка 283
  Вызовы: `__init__`, `Event`.
- `def run(self)` — строка 290
  Эхоподавление: петля %s: %s, повтор через 5 с Вызовы: `is_set`, `Popen`, `read`, `monotonic`, `index_at`, `astype`.
- `def stop(self)` — строка 320
  Вызовы: `kill`.

- `def gcc_phat(mic, ref, lmin, lmax)` — строка 330
  mic — W отсчётов, кончающихся в m_end; ref — отсчёты [m_end − W − lmax, m_end − lmin). -> (задержка L: mic[t] ≈ ref[t − L], дробная; уверенность). Полоса 200 Гц–6 кГц.

#### класс `DelayTracker` — строка 366

Где в опорном находится то, что сейчас слышит микрофон: модель задержки L(m) = lag + slope·(m − m_ref) (в отсчётах) — прямая по замерам GCC-PHAT (раз в 0,5 с, с точностью до доли отсчёта): дрожание замеров сглаживается, дрейф часов (джек, HDMI, саундбар) отслеживается плавно — опорный читается с дробным сдвигом, и фильтру не приходится переучиваться. Скачок (новый поток, недогрузка, другой выход) — сразу новая задер…

- `def __init__(self, lmin, lmax)` — строка 380
  Короткий шаг без отдельной подписи в исходнике.
- `def at(self, m)` — строка 392
  Делает: `return None if self.lag is None else self.lag + self.slope * (m - self.m_ref)`.
- `def set(self, lag, m, slope=None)` — строка 395
  Короткий шаг без отдельной подписи в исходнике.
- `def due(self, mic_end)` — строка 400
  Делает: `return mic_end >= self._next`.
- `def snapshot(self, mic_end, mic_ring, ref)` — строка 403
  Отрезки для замера (быстро, под замком). None — нечего мерить.
- `def measure(self, snap)` — строка 412
  Тяжёлая часть (БПФ ~2 с звука) — вне замка, в своём потоке.
- `def update(self, mic_end, mic_ring, ref, now)` — строка 418
  Замер и применение сразу (подстройка, тесты).
- `def apply(self, mic_end, est, conf, now)` — строка 425
  -> True, если задержка скачком сменилась (опорный надо перечитать).
- `def drift_ppm(self)` — строка 460
  Делает: `return None if self.lag is None or len(self.history) < 20 else self.slope * 1000000.0`.

- `def frac_kernel(f)` — строка 470
  sinc с окном Кайзера: значение в позиции i + f (0 ≤ f < 1), шаг 1/128.
- `def read_frac(tl, pos, n)` — строка 482
  Опорный с дробной позиции pos (n отсчётов).

#### класс `EchoFilter` — строка 495

Частотный NLMS с разбиением (MDF): блок N, БПФ 2N, K частей. Два фильтра.

- `def __init__(self, parts, block=None, rate=None)` — строка 501
  Вызовы: `zeros`.
- `def resize(self, parts)` — строка 521
  Вызовы: `fit`.
- `def set_history(self, blocks)` — строка 533
  Опорный последних K+1 блоков подряд (после смены задержки): (K+1)·N отсчётов.
- `def load_ir(self, h)` — строка 541
  Импульсная характеристика (после задержки) -> оба фильтра; схождения не надо.
- `def reset(self)` — строка 552
  Короткий шаг без отдельной подписи в исходнике.
- `def ir(self)` — строка 560
  Делает: `return np.fft.irfft(self.Wf, axis=1)[:, :self.n].reshape(-1)`.
- `def process(self, d, x)` — строка 563
  Блок микрофона d и опорного x (по N) -> (выход e, оценка эха y, активен ли опорный).


#### класс `LinearMicBank` — строка 640

Отдельный линейный фильтр на микрофон и одна опора. Выход каждого канала совпадает по времени с его входом: остаток спектрально не давится, каналы не получают разных буферных сдвигов.

- `def __init__(self, channels, rate, tail_ms)` — строка 647
  Вызовы: `ceil`, `EchoFilter`, `zeros`.
- `def process(self, mics, ref)` — строка 656
  Вызовы: `asarray`, `reshape`, `pad`, `concatenate`, `empty`, `process`, `append`, `copy`.


#### класс `ResidualSuppressor` — строка 684

Остаток эха после фильтра: спектральное ослабление, STFT 2N с перекрытием 50%.

- `def __init__(self, strength=1.0, floor_db=-18.0)` — строка 687
  Вызовы: `astype`, `sqrt`, `_hann`, `zeros`, `ones`.
- `def set(self, strength, floor_db)` — строка 696
  Короткий шаг без отдельной подписи в исходнике.
- `def process(self, e, y, leak, active)` — строка 700
  Вызовы: `rfft`, `concatenate`, `maximum`, `astype`, `clip`, `where`, `irfft`, `copy`.

- `def sweep(rate, seconds, f0=100.0, f1=7500.0, amp=0.15)` — строка 721
  Экспоненциальный свип с плавными краями.
- `def estimate_ir(d, r, length)` — строка 733
  d ≈ r * h: регуляризованная деконволюция (r уже сдвинут на задержку − PRE).
- `def tail_ms(h, db=-30.0)` — строка 743
  Время, за которое энергия хвоста (интеграл Шрёдера) падает на db от полной.
- `def linear_ceiling(d, r, h)` — строка 753
  Насколько линейная модель объясняет микрофон (дБ): предел подавления фильтром.
- `def _db(x)` — строка 760
  Делает: `return float(10 * np.log10(np.mean(np.asarray(x, np.float64) ** 2) + 1e-12))`.
- `def _slug(s)` — строка 765
  Делает: `return re.sub('[^a-zA-Z0-9_.-]+', '_', str(s or 'default'))[:60] or 'default'`.

#### класс `EchoCanceller` — строка 769

Встраивается между микрофоном (после сведения каналов и усиления) и всеми, кто его слушает: кодовое слово, сервер, монитор, перебивание.

- `def __init__(self, cfg, state_dir, out_device, simulate=False)` — строка 773
  Вызовы: `Path`, `RLock`, `monotonic`, `MicClock`, `RefTimeline`, `Ring`, `DelayTracker`, `EchoFilter`.
- `def _parts(ms)` — строка 821
  Делает: `return max(3, min(25, int(math.ceil(float(ms) / (N * 1000 / RATE)))))`.
- `def profile(self)` — строка 825
  Вызовы: `_slug`.
- `def _reference(self, src)` — строка 829
  Вызовы: `stop`, `LoopbackRef`, `start`.
- `def configure(self, d)` — строка 837
  С сервера: enabled, tail_ms, res, res_floor_db, reference.
- `def _settings_path(self)` — строка 853
  Делает: `return self.dir / 'settings.json' if self.dir else None`.
- `def load_settings(self)` — строка 856
  Настройки с сервера (aec/settings.json) поверх speaker.toml.
- `def _save_settings(self)` — строка 868
  Эхоподавление: настройки не сохранены: %s Вызовы: `_settings_path`, `mkdir`, `write_text`, `dumps`.
- `def _profile_path(self)` — строка 879
  Делает: `return self.dir / f'{self.profile}.npz' if self.dir else None`.
- `def _load_profile(self)` — строка 882
  Эхоподавление: профиль «%s» (задержка %s мс, хвост %d мс) Вызовы: `_profile_path`, `exists`, `load`, `loads`, `resize`, `astype`.
- `def save_profile(self)` — строка 904
  Эхоподавление: профиль не сохранён: %s Вызовы: `_profile_path`, `mkdir`, `at`, `time`, `with_suffix`, `savez`.
- `def reset(self)` — строка 919
  Забыть фильтр и задержку (конструкцию поменяли).
- `def mic_restarted(self)` — строка 937
  Вызовы: `reset`.
- `def skip(self, frame, t_arrival=None)` — строка 942
  Подставленная запись вместо микрофона (монитор, inject): ось времени идёт, фильтр не учится и не вычитает эхо из записи.
- `def reference_at(self, n, rate, t_arrival=None)` — строка 957
  Опора на частоте микрофонов: один перевод, один общий лаг, без сдвига на канал.
- `def process(self, frame, t_arrival=None)` — строка 985
  Кадр микрофона S16_LE 16 кГц моно -> кадр той же длины без эха (задержка 20 мс).
- `def _worker(self)` — строка 1017
  Эхоподавление: замер задержки Вызовы: `get`, `measure`, `_measured`.
- `def _measured(self, res)` — строка 1029
  Эхоподавление: задержка %.1f мс (уверенность %.0f) Вызовы: `apply`, `monotonic`, `_history_for`, `at`.
- `def _history_for(self, mic_end)` — строка 1035
  Вызовы: `at`, `set_history`, `read_frac`.
- `def _block(self, d, bstart)` — строка 1042
  Вызовы: `at`, `process`, `zeros`, `read_frac`, `dot`, `log10`, `append`, `monotonic`.
- `def active(self)` — строка 1070
  Делает: `return self.ok and self.ref.last_write > self.mic_idx - 2 * RATE`.
- `def describe(self)` — строка 1073
  Вызовы: `at`, `get`, `active`, `log10`, `drift_ppm`.
- `def tick(self)` — строка 1098
  Раз в 0,5 с из главного цикла: состояние серверу, пока что-то играет (раз в 2 с).
- `def calibrate(self, out, mixer=None, wait=None)` — строка 1110
  Сыграть свипы через вывод колонки (out: AudioOut), измерить путь и настроить фильтр. Блокирует ~7 с. mixer — ChannelMixer (уровни 4 микрофонов).
- `def _calibrate(self, out, mixer, sleep)` — строка 1125
  Эхоподавление: подстройка — задержка %.1f мс, хвост %d мс, связь %+.1f дБ, предел %.1f дБ Вызовы: `concatenate`, `zeros`, `sweep`, `tobytes`, `astype`, `clip`.

- `def advise(r)` — строка 1210
  Подсказки по результату подстройки — для экспериментов с конструкцией.

## Домен `speaker/jarvis_speaker/wake`

Кодовое слово и всё, что решает, будить ли сервер.

Обзор домена также в `speaker/jarvis_speaker/wake/README.md`.

### `speaker/jarvis_speaker/wake/__init__.py`

Строк: 56.

Константы и таблицы:
- `ENGINES` = `('openwakeword', 'stub')`

- `def load_detector(cfg, state_dir=None, fallback=True)` — строка 10
  Создать детектор по [wake].engine. Новые движки добавляются здесь. Если настоящий детектор не загрузился (нет numpy/onnxruntime, нет файла модели), колонка не падает, а работает с заглушкой: `jarvis-speaker wake` и команда «разбудить» из панели по-прежнему действуют. Причина пишется в журнал и видна в `jarvis-speaker doctor`.
- `def _load(wc, state_dir, fallback)` — строка 39
  openWakeWord не запустился: %s. Работаю с заглушкой (jarvis-speaker wake); подробности: jarvis-speaker doctor Вызовы: `get`, `StubDetector`, `OpenWakeWordDetector`, `ValueError`, `join`.

### `speaker/jarvis_speaker/wake/barge.py`

Строк: 95.

Старое перебивание по громкости (колонка 0.11.0). С 0.13.8 не вызывается. on_frame во время ответа кормит детектор кодового слова и не смотрит уровень микрофона. На живой колонке запас 3 дБ над собственным эхом обрывал ответ через 4 с: микрофон принимал речь колонки за человека. Класс оставлен, пока сервер ещё присылает barge_cfg; listen.barge с сервера 0.28.26 всегда 0. История порога (0.11.0), «кто громче, того и слышно»: Пока колонка говорит ответ, микрофон слышит и её саму (эхо), и комнату. Настоящего эхоподавления на Pi нет, поэтому решаем по громкости: ожидаемое эхо = уровень того, что колонка только что отдала в динамик (максимум за последние ~0,5 с — звук доходит до динамика с задер…

Константы и таблицы:
- `DEFAULTS` = `{'enabled': True, 'margin_db': 9.0, 'min_db': -26.0, 'over_floor_db': 18.0, 'hold_ms': 320, 'warmup_s': 0.6, 'echo_db': 0.0, 'out_window_s': 0.5, 'preroll_ms':…`


#### класс `BargeDetector` — строка 35

- `def __init__(self, cfg=None, frame_ms=40)` — строка 36
  Вызовы: `reset`.
- `def configure(self, d)` — строка 41
  Вызовы: `items`.
- `def enabled(self)` — строка 47
  Делает: `return bool(self.cfg.get('enabled', True))`.
- `def reset(self)` — строка 50
  Вызовы: `deque`.
- `def feed(self, mic_db, out_db, floor_db, now=None)` — строка 60
  Кадр микрофона во время ответа. -> True: человек перебивает. now — время кадра; без него время считается по кадрам (frame_ms каждый).


### `speaker/jarvis_speaker/wake/base.py`

Строк: 30.

Интерфейс детектора кодового слова. Это единственное место, куда встаёт настоящий детектор. Микрофон открыт постоянно; audio_in подаёт кадры (16 кГц, 16 бит, моно, 40 мс) в feed().


#### класс `WakeWordDetector` — строка 8

- `def feed(self, frame)` — строка 13
  Получить кадр звука. True = услышано кодовое слово.
- `def pending(self)` — строка 17
  Есть ли необработанное срабатывание (для лога «проигнорировано»).
- `def reset(self)` — строка 21
  Сбросить внутреннее состояние (после диалога или тона).
- `def close(self)` — строка 24
  Освободить ресурсы.
- `def add_listener(self, fn)` — строка 27
  fn(kind, data): "scores" на каждый шаг, "fire" и "near" на события. Детекторы без оценок (заглушка) подписчиков не зовут.


### `speaker/jarvis_speaker/wake/confirm.py`

Строк: 62.

Три прогона кодового слова: как есть и со сдвигами +40 мс и +80 мс. Сдвиги — время, не старые 40 и 80 отсчётов 16 кГц. Пока идёт проверка, запись фразы после порога уже копится и от проверки не зависит.

Константы и таблицы:
- `OUT_RATE` = `16000`
- `SHIFTS_MS` = `(0, 40, 80)`
- `POST_MS` = `200`

- `def shift_samples(ms, rate=OUT_RATE)` — строка 13
  Делает: `return int(round(float(ms) * int(rate) / 1000.0))`.
- `def confirm_pcm(pcm, score_fn, threshold, shifts_ms=SHIFTS_MS, rate=OUT_RATE)` — строка 17
  score_fn(кусок int16) → оценка. Слово принято, только если все сдвиги не ниже порога. Возвращает (принято, список оценок). Запись фразы эта функция не трогает.

#### класс `CommandCapture` — строка 33

Фраза после порога. Подтверждение её не останавливает и не выкидывает само.

- `def __init__(self, post_samples)` — строка 36
  Короткий шаг без отдельной подписи в исходнике.
- `def start(self, frame)` — строка 42
  Короткий шаг без отдельной подписи в исходнике.
- `def push(self, frame)` — строка 47
  Вызовы: `append`.
- `def ready(self)` — строка 53
  Делает: `return self.active and self.after >= self.need`.
- `def finish(self, ok)` — строка 56
  Короткий шаг без отдельной подписи в исходнике.


### `speaker/jarvis_speaker/wake/deploy.py`

Строк: 156.

Модели кодового слова, установленные с сервера (стенд обучения в панели). Сервер присылает файлы по уже открытому соединению: wake_file {"name", "part", "parts", "sha256", "data": base64} — по кускам до 512 КБ wake_apply {"deploy", "config": {...}} — применить набор wake_reset {} — вернуть конфиг колонки Файлы складываются в <состояние>/wake/incoming/, при wake_apply проверяются и одним переименованием становятся <состояние>/wake/active/ с active.json. Пока active.json есть, он перекрывает [wake] из speaker.toml: models, threshold, thresholds, volume_db, а также интонации (styles, style_models, style_volume_db, style_ack). Остальное (patience, cooldown, adaptive…) — из конфига колонки.

Константы и таблицы:
- `NAME_RE` = `re.compile('^[A-Za-z0-9_.\\-]{1,80}\\.(onnx|json)$')`
- `MAX_FILE` = `16 * 1024 * 1024`
- `OVERRIDE` = `('models', 'threshold', 'thresholds', 'volume_db')`


#### класс `DeployError(Exception)` — строка 34


- `def wake_dir(state_dir)` — строка 38
  Делает: `return Path(state_dir) / 'wake'`.
- `def active_dir(state_dir)` — строка 42
  Делает: `return wake_dir(state_dir) / 'active'`.
- `def read_active(state_dir)` — строка 46
  Вызовы: `active_dir`, `loads`, `read_text`.
- `def effective_wake_cfg(cfg_wake, state_dir)` — строка 57
  [wake] колонки с поправками от сервера (если набор установлен).

#### класс `Receiver` — строка 78

Приём файлов и применение набора. Вызывается из потока связи.

- `def __init__(self, state_dir)` — строка 81
  Вызовы: `Path`, `wake_dir`.
- `def on_file(self, m)` — строка 86
  Получен файл модели %s (%d КБ) Вызовы: `get`, `match`, `DeployError`, `setdefault`, `b64decode`, `values`.
- `def apply(self, m)` — строка 113
  Проверить полученные файлы и сделать их активным набором. -> active.json.
- `def rollback(self)` — строка 143
  Новый набор не загрузился: вернуть прежний (если был).
- `def reset(self)` — строка 151
  Удалить набор сервера: колонка снова слушает модели из speaker.toml.


### `speaker/jarvis_speaker/wake/feedback.py`

Строк: 75.

Обратная связь кодового слова для панели сервера (колонка 0.11.1). Всегда (редкие события, event wake_feed): fire — сработало: оценка, порог, шагов подряд; номер диалога; near — всплеск выше log_scores_above, но ниже порога; short — выше порога, но меньше шагов подряд, чем нужно (min_patience); gate — сработало, но в звуке нет голоса (wake/gate.py): шорох, стук; ignored — сработало, но колонка не могла слушать (говорит, ошибка, режим обучения). Пока панель смотрит (command wake_watch, ~60 с), раз в 0,5 с — оценки модели по шагам 80 мс, порог и уровень микрофона (event wake_scores) с текущим состоянием.


#### класс `WakeFeed` — строка 20

- `def __init__(self, send, level_fn=None)` — строка 21
  Вызовы: `Lock`, `deque`.
- `def watch(self, seconds)` — строка 29
  Делает: `self.until = time.time() + max(0.0, min(600.0, float(seconds)))`.
- `def watching(self)` — строка 33
  Делает: `return time.time() < self.until`.
- `def on_detector(self, kind, data)` — строка 36
  Вызовы: `get`, `_level`, `append`, `event`, `items`.
- `def event(self, kind, **data)` — строка 52
  обратная связь не отправлена Вызовы: `time`, `append`, `_send`.
- `def flush(self, info_fn)` — строка 64
  оценки не отправлены Вызовы: `_send`, `time`, `info_fn`.


### `speaker/jarvis_speaker/wake/gate.py`

Строк: 74.

Похоже ли срабатывание на речь (колонка 0.11.0). openWakeWord иногда срабатывает на шорох, стук, шуршание пакета, щелчок. Такие звуки короткие и «шумовые»: в них нет голосовых связок — периодичности с частотой основного тона 80–400 Гц. В слове «Джарвис» её хватает: гласные «а» и «и». Проверка по звуку срабатывания (~2 с, детектор держит его в fire_tail): * громкие кадры — выше фона на active_db; * голосовые кадры — громкие, и в них автокорреляция на задержке основного тона не ниже voiced_r (белый шум ~0,1, гласная 0,7–0,95); * срабатывание принимается, если громкого не меньше min_active_s, а голосового — не меньше min_voiced_s. Чужая речь и телевизор проверку проходят (это голос) — их отсеи…

Константы и таблицы:
- `SR` = `16000`
- `FRAME` = `320`
- `WIN` = `640`
- `DEFAULTS` = `{'enabled': True, 'window_s': 1.5, 'active_db': 6.0, 'min_db': -62.0, 'voiced_r': 0.5, 'min_active_s': 0.25, 'min_voiced_s': 0.15}`

- `def analyze(pcm, floor_db=None, cfg=None)` — строка 35
  pcm — int16 (numpy или bytes). -> {"ok", "active_s", "voiced_s", "floor_db", "why"}.

### `speaker/jarvis_speaker/wake/level.py`

Строк: 35.

Уровень кадра для модели кодового слова. Эхоподавление убирает музыку и вместе с ней сажает голос: остаток бывает на 15–18 дБ тише, чем слово без музыки, и openWakeWord его теряет. Серверу и предзаписи уходит кадр как есть. Копия для детектора, только пока играет опора (музыка, ответ), поднимается к −20 дБ, не больше чем на 18 дБ и не из тишины.

Константы и таблицы:
- `TARGET_DB` = `-20.0`
- `MAX_GAIN_DB` = `18.0`
- `QUIET_DB` = `-60.0`


#### класс `WakeNorm` — строка 15

- `def __init__(self)` — строка 16
  Короткий шаг без отдельной подписи в исходнике.
- `def apply(self, frame, playing)` — строка 20
  Вызовы: `frame_db`, `apply_gain`.


### `speaker/jarvis_speaker/wake/oww.py`

Строк: 496.

Кодовое слово на моделях openWakeWord (https://github.com/dscripka/openWakeWord). Свой лёгкий исполнитель вместо pip-пакета openwakeword: тот тянет tflite-runtime (нет колёс под Python 3.13 на ARM), scipy и scikit-learn. Здесь только numpy и onnxruntime, а конвейер повторяет оригинальный потоковый режим один в один: звук 16 кГц ─► melspectrogram.onnx ─► окна 76×32 с шагом 8 ─► embedding_model.onnx ─► последние N эмбеддингов (обычно 16 = 1,28 с) ─► модель фразы ─► оценка 0..1 Шаг расчёта 80 мс (1280 отсчётов): кадры по 40 мс копятся по два. Модели фраз — любые ONNX-модели openWakeWord: готовые (hey_jarvis) и обученные самостоятельно (блокнот automatic_model_training из репозитория openWakeWo…

Константы и таблицы:
- `SR` = `16000`
- `STEP` = `1280`
- `MEL_CONTEXT` = `160 * 3`
- `MEL_MAX` = `10 * 97`
- `FEAT_MAX` = `120`
- `WARMUP_STEPS` = `5`
- `STYLE_TAIL` = `33120`
- `MEL_HOP` = `160`
- `MEL_WIN` = `76`
- `EMB_STRIDE` = `8`
- `PKG_MODELS` = `Path(__file__).resolve().parent.parent.parent / 'models'`
- `MELSPEC` = `'melspectrogram.onnx'`
- `EMBEDDING` = `'embedding_model.onnx'`

- `def model_window_samples(n_embeddings)` — строка 37
  Сколько отсчётов 16 кГц реально видит текущая модель, без файла 2,07 с. Окно эмбеддинга — 76 мел-кадров, новый эмбеддинг каждые 8 кадров. Срабатывание стоит в конце этого окна, а не в центре фиксированного клипа.
- `def model_dirs(cfg_wake, state_dir=None)` — строка 55
  Где искать модели: явный model_dir, /etc/jarvis/wake, <состояние>/wake, пакет.
- `def find_model(ref, dirs)` — строка 67
  'hey_jarvis' -> .../hey_jarvis_v0.1.onnx; путь к файлу возвращается как есть.
- `def find_feature_model(name, dirs)` — строка 88
  Вызовы: `is_file`, `FileNotFoundError`, `join`.
- `def word_name(path)` — строка 95
  hey_jarvis_v0.1.onnx -> hey_jarvis

#### класс `OwwEngine` — строка 108

Потоковый расчёт оценок для нескольких моделей фраз на общих признаках.

- `def __init__(self, models, melspec, embedding, threads=1)` — строка 111
  Вызовы: `SessionOptions`, `InferenceSession`, `get_inputs`, `items`, `get_outputs`, `ValueError`, `default_rng`, `astype`.
- `def _melspec(self, pcm)` — строка 145
  Вызовы: `astype`, `squeeze`, `run`.
- `def _embed(self, windows)` — строка 151
  Вызовы: `asarray`, `reshape`, `run`.
- `def _embed_clip(self, pcm)` — строка 156
  Вызовы: `_melspec`, `_embed`.
- `def reset(self)` — строка 161
  Вызовы: `zeros`, `ones`, `copy`.
- `def last_window(self, n=16)` — строка 167
  Последние n эмбеддингов — то, что видела модель фразы на этом шаге.
- `def process(self, chunk)` — строка 171
  Ровно 1280 отсчётов int16 -> {модель: оценка}.
- `def score_clip(self, pcm)` — строка 184
  Оценка конца фрагмента. Потоковое состояние после этого возвращается.


#### класс `OpenWakeWordDetector(WakeWordDetector)` — строка 205

Кадры по 40 мс -> срабатывание по порогу, с «терпением» и паузой после срабатывания. reset() можно вызывать из любого потока: сброс выполнится в потоке микрофона перед следующим кадром, поэтому движок не трогают два потока сразу. Ручные триггеры заглушки (`jarvis-speaker wake`, SIGUSR1) продолжают работать.

- `def __init__(self, cfg_wake, state_dir=None)` — строка 213
  Классификатор интонации для «%s» не загрузился: %s Вызовы: `model_dirs`, `get`, `find_model`, `word_name`, `OwwEngine`, `find_feature_model`.
- `def add_listener(self, fn)` — строка 299
  Вызовы: `append`.
- `def _emit(self, kind, data)` — строка 302
  ошибка у подписчика детектора Вызовы: `fn`.
- `def _update_delta(self)` — строка 309
  Фон %.0f дБ: порог %s Вызовы: `noise_fn`, `describe`.
- `def set_strict(self, min_threshold=None, min_patience=None)` — строка 321
  Строгость с сервера: порог не ниже, шагов подряд не меньше.
- `def penalty(self)` — строка 328
  Вызовы: `penalty_fn`.
- `def threshold(self, name)` — строка 334
  Вызовы: `penalty`.
- `def need_steps(self)` — строка 338
  Делает: `return max(self.patience, self.min_patience)`.
- `def model_window_samples(self)` — строка 341
  Вызовы: `values`, `model_window_samples`.
- `def score_pcm(self, pcm)` — строка 349
  Вызовы: `score_clip`, `get`.
- `def pending(self)` — строка 357
  Делает: `return bool(self._manual and self._manual.pending())`.
- `def reset(self)` — строка 360
  Вызовы: `reset`.
- `def close(self)` — строка 365
  Вызовы: `_log_timing`.
- `def feed(self, frame)` — строка 368
  Вызовы: `_do_reset`, `feed`, `concatenate`, `frombuffer`, `_step`, `copy`.
- `def _do_reset(self)` — строка 390
  Вызовы: `zeros`, `reset`, `_flush_peak`.
- `def _step(self, chunk)` — строка 402
  Кодовое слово «%s» не дотянуло: %d шаг(а) над порогом %.2f из %d Вызовы: `perf_counter`, `process`, `concatenate`, `_log_timing`, `_update_delta`, `threshold`.
- `def _classify_style(self, word)` — строка 452
  Интонация срабатывания: по имени модели или классификатором по окну и звуку.
- `def _track_peak(self, name, score)` — строка 468
  Пишем в журнал пик каждого всплеска выше log_scores_above, но ниже порога: по этим строкам видно, насколько фраза не дотянула, и подбирается порог.
- `def _flush_peak(self)` — строка 479
  Почти кодовое слово «%s»: оценка %.2f (порог %.2f) Вызовы: `threshold`, `_emit`.
- `def _log_timing(self, force=False)` — строка 488
  openWakeWord: %.1f мс на шаг 80 мс (%d шагов)
- `def describe(self)` — строка 494
  Делает: `return ', '.join((f'{n}={self.threshold(n):.2f}' for n in self.words))`.


### `speaker/jarvis_speaker/wake/penalty.py`

Строк: 53.

Порог выше после ложных срабатываний (колонка 0.11.0). Сервер перепроверяет кодовое слово Whisper и, если слова не было, заканчивает диалог (turn_end reason=no_wake). Несколько таких подряд — значит, рядом разговаривают или работает телевизор: колонка на время становится строже. Каждый отказ прибавляет step к порогу (не больше max), прибавка тает за decay_s. Подтверждённое кодовое слово снимает половину прибавки.

Константы и таблицы:
- `DEFAULTS` = `{'enabled': True, 'step': 0.07, 'max': 0.21, 'decay_s': 240.0}`


#### класс `RejectPenalty` — строка 15

- `def __init__(self, cfg=None, clock=time.monotonic)` — строка 16
  Вызовы: `clock`, `Lock`.
- `def configure(self, **kw)` — строка 23
  Вызовы: `update`, `items`.
- `def _decayed(self, now)` — строка 27
  Короткий шаг без отдельной подписи в исходнике.
- `def value(self)` — строка 32
  Вызовы: `get`, `_clock`, `_decayed`.
- `def reject(self)` — строка 41
  Вызовы: `_clock`, `_decayed`.
- `def confirmed(self)` — строка 48
  Вызовы: `_clock`, `_decayed`.


### `speaker/jarvis_speaker/wake/stub.py`

Строк: 75.

Заглушка кодового слова. Срабатывает от: * Enter в консоли; * файла-триггера <каталог состояния>/wake (команда `jarvis-speaker wake`); * сигнала SIGUSR1 процессу (kill -USR1 <pid>).


#### класс `StubDetector(WakeWordDetector)` — строка 18

- `def __init__(self, state_dir=None, quiet=False)` — строка 21
  Заглушка кодового слова: нажмите Enter Вызовы: `Event`, `join`, `signal`, `trigger`, `isatty`, `start`.
- `def _stdin_loop(self)` — строка 38
  Вызовы: `trigger`.
- `def trigger(self)` — строка 45
  Короткий шаг без отдельной подписи в исходнике.
- `def _remove_file(self)` — строка 48
  Вызовы: `unlink`.
- `def _poll_file(self)` — строка 55
  Вызовы: `monotonic`, `_remove_file`.
- `def pending(self)` — строка 62
  Вызовы: `_poll_file`, `is_set`.
- `def feed(self, frame)` — строка 66
  Вызовы: `_poll_file`, `is_set`, `clear`.
- `def reset(self)` — строка 73
  Вызовы: `clear`.


### `speaker/jarvis_speaker/wake/style.py`

Строк: 198.

Классификатор интонации кодового слова (только numpy). Модель — из стенда обучения сервера (jarvis.style.json), исполнитель — копия jarvis_server/wakelab/jarvis_style.py. Файл самодостаточен: его можно положить в speaker/wake/ рядом с oww.py. from jarvis_style import StyleModel sm = StyleModel("/etc/jarvis/wake/jarvis.style.json") style, probs = sm.classify(window, audio_tail) window — окно эмбеддингов [16, 96], которое только что дало срабатывание; audio_tail — последние ~2,1 с звука до этого момента (int16, 16 кГц моно), столько, сколько покрывает окно (с фоном перед словом). Возвращает id интонации ("whisper", "shout", …) и вероятности по классам. Если самая вероятная интонация набрала м…

Константы и таблицы:
- `SR` = `16000`
- `FRAME` = `320`

- `def _db(v)` — строка 32
  Делает: `return 20.0 * np.log10(np.maximum(v, 1e-09))`.
- `def frame_levels(x, frame=FRAME)` — строка 36
  Вызовы: `array`, `reshape`, `asarray`, `_db`, `sqrt`, `mean`.
- `def floor_db(levels)` — строка 44
  Делает: `return float(np.percentile(levels, 20))`.
- `def speech_bounds(x, floor=None)` — строка 48
  Вызовы: `frame_levels`, `floor_db`, `percentile`, `astype`, `concatenate`, `diff`, `where`, `append`.
- `def _pitch(frame)` — строка 75
  Вызовы: `mean`, `rfft`, `irfft`, `conj`, `cumsum`, `sqrt`, `maximum`, `argmax`.
- `def style_features(x, bounds=None, floor=None)` — строка 93
  Вызовы: `asarray`, `floor_db`, `frame_levels`, `speech_bounds`, `astype`, `percentile`, `hanning`, `stack`.

#### класс `StyleModel` — строка 155

- `def __init__(self, path)` — строка 156
  Вызовы: `load`, `get`, `ValueError`, `array`.
- `def vector(self, window, audio_tail)` — строка 174
  Вызовы: `style_features`, `reshape`, `asarray`, `mean`, `std`, `append`, `array`, `get`.
- `def classify(self, window, audio_tail)` — строка 185
  Вызовы: `vector`, `exp`, `argmax`, `index`.


### `speaker/jarvis_speaker/wake/tool.py`

Строк: 152.

Проверка кодового слова без сервера. python -m jarvis_speaker --wake-test живые оценки с микрофона (службу остановить) python -m jarvis_speaker --wake-file a.wav ... прогнать записи и показать пики оценок Нужно, чтобы подобрать порог и проверить свою модель до включения в колонку.

Константы и таблицы:
- `BAR` = `40`

- `def _detector(cfg)` — строка 20
  Вызовы: `load_detector`, `state_dir`.
- `def _bar(score, thr)` — строка 26
  Вызовы: `join`.
- `def run_live(cfg)` — строка 33
  Вызовы: `_detector`, `resolve`, `describe`, `Popen`, `get`, `NoiseMeter`, `isatty`, `read`.
- `def load_wav(path, np)` — строка 94
  Вызовы: `getframerate`, `getnchannels`, `getsampwidth`, `readframes`, `getnframes`, `ValueError`, `astype`, `frombuffer`.
- `def run_files(cfg, paths)` — строка 109
  Вызовы: `_detector`, `zeros`, `describe`, `concatenate`, `load_wav`, `reset`, `process`, `items`.
- `def main(cfg, files=None)` — строка 146
  Вызовы: `run_files`, `isatty`, `run_live`.

## Домен `speaker/jarvis_speaker/net`

Поиск сервера и удержание WebSocket.

Обзор домена также в `speaker/jarvis_speaker/net/README.md`.

### `speaker/jarvis_speaker/net/__init__.py`

Строк: 5.

Связь с сервером JARVIS (WebSocket + discovery).

### `speaker/jarvis_speaker/net/lanroute.py`

Строк: 36.

Маршрут локальной сети через роутер. Прямой ARP до других устройств дома иногда не проходит: точка доступа принимает станцию, пускает её в интернет и молча не отдаёт кадры соседям по подсети. Подробности и граница этого обхода — в install/lan-via-router.sh.

Константы и таблицы:
- `SCRIPT` = `os.environ.get('JARVIS_LAN_ROUTE', '/usr/local/lib/jarvis-speaker/lan-via-router')`

- `def ensure_lan_via_router()` — строка 16
  Поставить маршрут, если скрипт установлен. Пустая строка — нечего сообщать. Без root вызывается через sudo -n. Нет скрипта или нет права — связь пробуем как раньше, ошибку наружу не бросаем.

### `speaker/jarvis_speaker/net/link.py`

Строк: 235.

Связь с сервером: поиск, одно WebSocket-соединение, переподключение. Состояния link: down, connecting, pending, up.


#### класс `Reject(Exception)` — строка 17


- `def discover_broadcast(timeout=1.5)` — строка 21
  Запасной способ найти сервер: UDP-broadcast «JARVIS?».

#### класс `Link(threading.Thread)` — строка 38

- `def __init__(self, cfg, speaker_id, name, store, caps, version, on_json, on_binary, on_state, apply_config)` — строка 39
  Вызовы: `__init__`, `Lock`, `Event`.
- `def send_json(self, t, **fields)` — строка 55
  Вызовы: `_send`, `dumps`.
- `def send_binary(self, data)` — строка 60
  Вызовы: `_send`.
- `def stop(self)` — строка 65
  Вызовы: `close`.
- `def _send(self, payload)` — строка 76
  Вызовы: `send`.
- `def _set(self, state)` — строка 87
  Связь: %s Вызовы: `_on_state`.
- `def _candidates(self)` — строка 93
  Порядок поиска: конфиг, последний удачный, broadcast.
- `def run(self)` — строка 107
  Локальная сеть через роутер: %s Вызовы: `is_set`, `ensure_lan_via_router`, `_set`, `_candidates`, `_session`, `clear_last`.
- `def _session(self, host, port)` — строка 144
  Одно соединение. True, если дошли до welcome/pending.
- `def _heartbeat(self, ws)` — строка 220
  Пинг каждые 10 с, ответ ждём 5 с; нет ответа = связь потеряна.


## Домен `speaker/jarvis_speaker/ui`

Кольцо: кадры без железа и запись в SPI.

Обзор домена также в `speaker/jarvis_speaker/ui/README.md`.

### `speaker/jarvis_speaker/ui/__init__.py`

Строк: 17.

Обратная связь: светодиоды и анимация загрузки.

- `def __getattr__(name)` — строка 6
  Вызовы: `AttributeError`.

### `speaker/jarvis_speaker/ui/bootanim.py`

Строк: 17.

Анимация загрузки (тот же код, что jarvis_speaker/bootanim.py для systemd -I). Канонический исполняемый файл для службы — ../bootanim.py (без импортов пакета). Этот модуль подгружает его по пути, чтобы UI-домен и тесты импортировали из ui/.

Константы и таблицы:
- `_ROOT` = `Path(__file__).resolve().parent.parent / 'bootanim.py'`

### `speaker/jarvis_speaker/ui/ledanim.py`

Строк: 348.

Анимации кольца светодиодов без железа: кадр — список n цветов (r, g, b). Одна и та же анимация у настоящего кольца APA102 (leds.Ring) и у «виртуальных светодиодов» ассистента на экране телевизора (дополнение Kodi service.jarvis, копия этого файла в resources/lib/ledanim.py — тест сверяет, что они одинаковые). Зависит только от math и time: работает и в Python внутри Kodi.

Константы и таблицы:
- `WHITE` = `(255, 255, 255)`
- `CYAN` = `(0, 190, 255)`
- `AMBER` = `(255, 110, 0)`
- `GREEN` = `(0, 255, 110)`
- `RED` = `(255, 0, 0)`
- `BLUE` = `(0, 90, 255)`
- `VIOLET` = `(150, 60, 255)`
- `DEFAULT_FADE` = `{'boot': 0.45, 'no_network': 0.45, 'searching_server': 0.55, 'pending_approval': 0.55, 'ready': 0.55, 'off': 0.55, 'wake': 0.4, 'listen': 0.6, 'think': 0.55, '…`

- `def scale(color, k)` — строка 29
  Короткий шаг без отдельной подписи в исходнике.
- `def mix(c1, c2, k)` — строка 34
  Короткий шаг без отдельной подписи в исходнике.
- `def hsv(h, s, v)` — строка 39
  Цвет 0..1 -> (r, g, b) 0..255. h — доля круга, 0 красный, 1/3 зелёный.
- `def smoothstep(x)` — строка 51
  Короткий шаг без отдельной подписи в исходнике.
- `def smootherstep(x)` — строка 56
  Мягче smoothstep: дольше стоит у краёв, без рывка в середине.

#### класс `RingAnim` — строка 62

Состояние кольца с плавными переходами. frame() — текущий кадр.

- `def __init__(self, count=12, idle='off')` — строка 65
  Вызовы: `RLock`, `time`, `monotonic`.
- `def set_state(self, state, fade=None)` — строка 91
  Вызовы: `get`, `time`, `_on_state`.
- `def _on_state(self, state)` — строка 114
  Короткий шаг без отдельной подписи в исходнике.
- `def _dist(self, a, b)` — строка 119
  Короткий шаг без отдельной подписи в исходнике.
- `def _blank(self)` — строка 123
  Делает: `return [(0, 0, 0)] * self.n`.
- `def _off(self, t)` — строка 126
  Делает: `return self._blank()`.
- `def _boot(self, t)` — строка 129
  Тусклая белая точка бежит по кругу.
- `def _no_network(self, t)` — строка 135
  Красный: два нижних светодиода мигают раз в секунду.
- `def _searching_server(self, t)` — строка 142
  Синее медленное «дыхание» всего кольца.
- `def _pending_approval(self, t)` — строка 148
  Фиолетовый: три светодиода бегают по кругу.
- `def _ready(self, t)` — строка 157
  Выключено; в режиме heartbeat верхний светодиод слабо мигает.
- `def _wake(self, t)` — строка 165
  Волна от верхнего светодиода к нижнему, белая -> голубая.
- `def _listen(self, t)` — строка 176
  Дыхание + медленный блик по кругу + реакция на громкость.
- `def _think(self, t)` — строка 187
  Янтарная комета с хвостом.
- `def _speak(self, t)` — строка 197
  Зелёная бегущая пульсация.
- `def _error(self, t)` — строка 206
  Красная тройная вспышка 1,5 с.
- `def _muted(self, t)` — строка 211
  Тусклый постоянный красный.
- `def flash(self, color, decay=0.38)` — строка 215
  Удар: яркость резко вверх и медленнее назад, в цвет радуги.
- `def show_volume(self, value, previous=None)` — строка 225
  Шкала громкости. Уровень догоняет цель плавно, а не прыгает по светодиодам; появление и уход смешиваются с текущей картинкой.
- `def _rainbow(self, t, i)` — строка 253
  Вызовы: `hsv`.
- `def _dance(self, t)` — строка 257
  Радуга по кругу и вспышка на удар: быстро вспыхнула, медленнее погасла в фон.
- `def _volume_bar(self, level)` — строка 276
  Круговая шкала: два зелёных — минимум, дальше к красному до полного круга. Передний край размазан на пару светодиодов, поэтому шаг громкости не вспыхивает одним диодом.
- `def _training(self, t)` — строка 298
  Режим обучения: фиолетовое дыхание и одна яркая точка по кругу («идёт запись на стенд»).
- `def _frame_of(self, state, t)` — строка 311
  Делает: `return getattr(self, '_' + str(state), self._off)(t)`.
- `def frame(self, now=None)` — строка 314
  Кадр на момент now (time.time()), с учётом перехода из прошлого состояния.


### `speaker/jarvis_speaker/ui/leds.py`

Строк: 189.

Кольцо APA102: плавные переходы и анимации для 11 состояний колонки. Основа: ваш jarvis_leds.py. Что изменилось: * параметры (число светодиодов, яркость, SPI, пин питания) передаются снаружи; * добавлены состояния boot, no_network, searching_server, pending_approval, ready, error, muted (имя состояния = имя метода "_<состояние>"); * автопереход wake -> listen убран: состоянием управляет StatusResolver; * без железа (нет spidev или simulate=True) кольцо работает «вхолостую».

Константы и таблицы:
- `BOOTANIM_DIR` = `os.environ.get('JARVIS_BOOTANIM_DIR', '/run/jarvis-bootanim')`

- `def take_over_from_bootanim(run_dir=BOOTANIM_DIR, timeout=1.0)` — строка 24
  Попросить службу jarvis-bootanim отдать кольцо и дождаться этого. bootanim.py держит каталог run_dir, пока рисует анимацию загрузки. Мы создаём в нём файл claim; bootanim перестаёт писать в SPI и удаляет файл. Если анимации нет (обычный перезапуск службы) — сразу выходим.
- `def listen_sector(n, azimuth, zero_deg=0.0, color=CYAN)` — строка 52
  Сектор «откуда услышали»: 3 светодиода у центра направления, 2 — если угол между ними. Индекс 0 — верх кольца, как у heartbeat. Дальше по часовой, если смотреть на плату сверху. Азимут 0 — вправо (+x геометрии микрофонов), +y — вверх. zero_deg поворачивает всю шкалу, если сектор на плате смотрит не туда.

#### класс `NullRing` — строка 81

Заглушка, когда светодиоды отключены в конфиге.

- `def set_state(self, state, fade=None)` — строка 89
  Короткий шаг без отдельной подписи в исходнике.
- `def set_brightness(self, value)` — строка 92
  Короткий шаг без отдельной подписи в исходнике.
- `def flash(self, color=None, decay=0.17)` — строка 95
  Короткий шаг без отдельной подписи в исходнике.
- `def show_volume(self, value, previous=None)` — строка 98
  Короткий шаг без отдельной подписи в исходнике.
- `def close(self)` — строка 101
  Короткий шаг без отдельной подписи в исходнике.


#### класс `Ring(RingAnim)` — строка 105

- `def __init__(self, count=12, brightness=12, idle='off', spi=(0, 1), power=None, simulate=False)` — строка 106
  Светодиоды недоступны (%s), работаю без них Вызовы: `__init__`, `take_over_from_bootanim`, `on`, `sleep`, `SpiDev`, `Thread`.
- `def set_brightness(self, value)` — строка 136
  Делает: `self.brightness = max(0, min(31, int(value)))`.
- `def _on_state(self, state)` — строка 139
  [LED] %s
- `def _write(self, pixels)` — строка 143
  Ошибка SPI: %s Вызовы: `xfer2`.
- `def _run(self)` — строка 155
  Вызовы: `fn`, `bf`, `_write`, `frame`, `sleep`.
- `def _listen(self, t)` — строка 172
  Отладка направления: вместо дыхания — сектор, откуда пришло слово.
- `def close(self)` — строка 178
  Вызовы: `set_state`, `sleep`, `join`, `_write`, `_blank`, `close`, `off`.


### `speaker/jarvis_speaker/bootanim.py`

Строк: 235.

Анимация загрузки на кольце APA102 с первых секунд после включения питания. Запускается отдельной службой jarvis-bootanim в самом начале загрузки системы, задолго до сети и до основной службы колонки. Поэтому здесь нарочно только стандартная библиотека и spidev: никаких импортов пакета jarvis_speaker, numpy и прочего, чтобы старт занимал доли секунды. Передача кольца основной программе (без мигания): * при старте создаётся каталог /run/jarvis-bootanim (в /run, он чистый после каждой загрузки); * основная программа (leds.Ring) перед первым кадром создаёт в нём файл claim и ждёт, пока он исчезнет; * этот скрипт видит claim, перестаёт писать в SPI, удаляет claim и выходит, не гася светодиоды:…

Константы и таблицы:
- `CONFIG` = `os.environ.get('JARVIS_SPEAKER_CONFIG', '/etc/jarvis/speaker.toml')`
- `RUN_DIR` = `os.environ.get('JARVIS_BOOTANIM_DIR', '/run/jarvis-bootanim')`
- `MAX_SECONDS` = `float(os.environ.get('JARVIS_BOOTANIM_MAX', '180'))`
- `SPI_WAIT` = `20.0`
- `FADE_IN` = `0.6`
- `FADE_OUT` = `0.8`
- `FRAME` = `0.02`
- `WHITE` = `(255, 255, 255)`
- `DEFAULTS` = `{'enabled': True, 'count': 12, 'brightness': 12, 'spi_bus': 0, 'spi_device': 1, 'power_gpio': 5}`
- `_STOP` = `{'why': None}`

- `def log(msg)` — строка 49
  Короткий шаг без отдельной подписи в исходнике.
- `def load_settings(path=CONFIG)` — строка 53
  Вызовы: `get`, `load`, `log`.
- `def boot_frame(n, now, k=1.0)` — строка 71
  Тот же кадр, что leds.Ring._boot: тусклая белая точка бежит по кругу. now — time.monotonic(): так фаза совпадает с Ring и при передаче кольца точка не прыгает.
- `def power_on(pin)` — строка 87
  Включить питание колец. pinctrl пишет в регистры напрямую, и состояние пина сохраняется после выхода скрипта (в отличие от gpiozero/lgpio).

#### класс `Spi` — строка 103

- `def __init__(self, bus, dev, brightness)` — строка 104
  Вызовы: `monotonic`, `exists`, `RuntimeError`, `sleep`, `SpiDev`.
- `def write(self, pixels)` — строка 119
  Вызовы: `xfer2`.
- `def close(self)` — строка 126
  Вызовы: `close`.


#### класс `Console` — строка 130

--simulate: вместо SPI печатаем кольцо символами.

- `def __init__(self)` — строка 132
  Делает: `self._last = 0.0`.
- `def write(self, pixels)` — строка 135
  Вызовы: `monotonic`, `join`.
- `def close(self)` — строка 143
  Короткий шаг без отдельной подписи в исходнике.

- `def _on_signal(signum, frame)` — строка 150
  Делает: `_STOP['why'] = 'signal'`.
- `def run(out, n, run_dir=RUN_DIR, max_seconds=MAX_SECONDS)` — строка 154
  Главный цикл. Возвращает причину выхода: claim | signal | timeout.
- `def main(argv)` — строка 191
  SIGTERM от systemd = «выйти, не гася кольцо»

## Домен `speaker/jarvis_speaker/debug`

Страница монитора, WAV срабатываний, проверка установки.

Обзор домена также в `speaker/jarvis_speaker/debug/README.md`.

### `speaker/jarvis_speaker/debug/__init__.py`

Строк: 13.

Отладка: монитор, записи срабатываний, doctor.

- `def __getattr__(name)` — строка 8
  Вызовы: `AttributeError`.

### `speaker/jarvis_speaker/debug/clips.py`

Строк: 93.

Записи для отладки: последние секунды микрофона и фрагменты вокруг срабатываний. /var/lib/jarvis/clips/20261020-150301_fire_hey_jarvis_0.93.wav сработало /var/lib/jarvis/clips/20261020-150455_near_hey_jarvis_0.41.wav почти сработало /var/lib/jarvis/clips/20261020-150600_snap.wav «сохранить последние 10 с» По ним видно, на что колонка просыпается ночью и что слышит, когда не просыпается. Такие записи пригодятся и при обучении своей фразы (примеры и антипримеры).

Константы и таблицы:
- `MODES` = `('off', 'detections', 'all')`


#### класс `ClipStore` — строка 22

- `def __init__(self, directory, mode='detections', keep=100, ring_s=12.0, event_s=3.0, frame_s=0.04, on_saved=None)` — строка 23
  Вызовы: `Path`, `deque`, `Lock`.
- `def add_frame(self, frame)` — строка 34
  Вызовы: `append`.
- `def last(self, seconds)` — строка 37
  Вызовы: `join`.
- `def on_event(self, kind, data)` — строка 43
  Вызовы: `save`.
- `def save(self, label, seconds)` — строка 49
  Запись сохранена: %s Вызовы: `last`, `stamp`, `mkdir`, `exists`, `write_wav`, `_trim`.
- `def _trim(self)` — строка 72
  Вызовы: `glob`, `unlink`.
- `def list(self)` — строка 80
  Вызовы: `glob`, `stat`.
- `def path(self, name)` — строка 87
  Только файлы из папки записей (без ../).


### `speaker/jarvis_speaker/debug/doctor.py`

Строк: 347.

Самодиагностика колонки: python -m jarvis_speaker --doctor и проверочный прогон светодиодов и тонов: python -m jarvis_speaker --demo

Константы и таблицы:
- `_DEMO` = `[('boot', 'boot', 2.5), ('no_network', 'net_lost', 3.0), ('searching_server', 'link_lost', 3.0), ('pending_approval', 'pairing', 3.0), ('ready', 'connected', 1…`

- `def _desktop_on()` — строка 23
  Рабочий стол Linux (lightdm и т. п.) включён или запущен: он держит HDMI, Kodi на GBM не стартует.
- `def _groups()` — строка 34
  Вызовы: `getgroups`, `getgid`, `add`, `getgrgid`.
- `def run_doctor(cfg, used_path)` — строка 46
  Вызовы: `line`, `split`, `findall`, `state_dir`, `exists`, `resolve`, `_groups`, `getuid`.
- `def run_demo(cfg, simulate=False)` — строка 307
  Показывает все состояния светодиодов и тоны. Службу колонки надо остановить.

### `speaker/jarvis_speaker/debug/monitor.py`

Строк: 309.

Монитор колонки: страница в браузере компьютера для отладки. Включается только по команде (`jarvis-speaker monitor`) и сам выключается через заданное время. Адрес содержит случайный ключ, без него сервер отвечает 403. Колонка в обычной работе по-прежнему не слушает ни одного порта. / страница: звук, уровень и фон, график оценок, записи, кнопки /pcm живой звук микрофона, сырой PCM 16 кГц (для страницы) /audio.wav живой звук бесконечным WAV (VLC, ffplay, браузер) /events поток состояния (Server-Sent Events) /clips список записей; /clip/ИМЯ скачать запись POST /inject подставить WAV вместо микрофона POST /snapshot сохранить последние 10 с POST /wake разбудить колонку POST /volume {"volume": 0.…

Константы и таблицы:
- `PAGE` = `Path(__file__).with_name('monitor.html')`
- `MAX_UPLOAD` = `20 * 1024 * 1024`
- `MAX_CLIENTS` = `6`

- `def local_ip()` — строка 40
  Вызовы: `socket`, `connect`, `getsockname`, `close`.

#### класс `Monitor` — строка 51

hooks: state() -> str, info() -> dict, wake(), inject(pcm) -> секунды, snapshot() -> имя файла, clips: ClipStore.

- `def __init__(self, port, hooks, name='')` — строка 55
  Вызовы: `token_urlsafe`, `Lock`, `deque`.
- `def running(self)` — строка 70
  Делает: `return self._server is not None`.
- `def url(self)` — строка 73
  Делает: `return f'http://{local_ip()}:{self.port}/?k={self.key}'`.
- `def start(self, minutes)` — строка 76
  Монитор включён%s: %s Вызовы: `time`, `ThreadingHTTPServer`, `start`, `Thread`, `url`.
- `def stop(self)` — строка 90
  Монитор выключен Вызовы: `Thread`, `start`, `join`, `server_close`, `put`, `clear`.
- `def tick(self)` — строка 105
  Вызывается раз в полсекунды: автоотключение по времени.
- `def left_s(self)` — строка 111
  Делает: `return max(0, int(self._until - time.time())) if self._until else -1`.
- `def on_frame(self, frame, injected)` — строка 115
  Вызовы: `put_nowait`.
- `def on_wake_event(self, kind, data)` — строка 125
  Вызовы: `append`, `time`.
- `def add_event(self, kind, data)` — строка 135
  Вызовы: `on_wake_event`.
- `def _since(self, seq)` — строка 138
  Короткий шаг без отдельной подписи в исходнике.
- `def _pcm_open(self)` — строка 144
  Вызовы: `Queue`, `append`.
- `def _pcm_close(self, q)` — строка 152
  Вызовы: `remove`.

- `def wav_header(rate=16000)` — строка 158
  Заголовок WAV «бесконечной» длины для потока.

#### класс `_Handler(BaseHTTPRequestHandler)` — строка 166

- `def log_message(self, fmt, *args)` — строка 171
  %s %s Вызовы: `address_string`.
- `def _authorized(self)` — строка 175
  Вызовы: `parse_qs`, `urlparse`, `compare_digest`, `get`, `_send`.
- `def _send(self, code, body, ctype='application/json', extra=None)` — строка 182
  Вызовы: `send_response`, `send_header`, `items`, `end_headers`, `write`.
- `def _json(self, obj, code=200)` — строка 192
  Вызовы: `_send`, `encode`, `dumps`.
- `def _stream_headers(self, ctype)` — строка 195
  Вызовы: `send_response`, `send_header`, `end_headers`.
- `def do_GET(self)` — строка 203
  Вызовы: `_authorized`, `urlparse`, `_send`, `read_bytes`, `_audio`, `_events`, `_json`, `startswith`.
- `def _audio(self, wav)` — строка 226
  Вызовы: `_pcm_open`, `_send`, `_stream_headers`, `write`, `wav_header`, `get`, `flush`, `_pcm_close`.
- `def _events(self)` — строка 251
  Вызовы: `_stream_headers`, `_since`, `take_peak`, `left_s`, `write`, `encode`, `dumps`, `flush`.
- `def do_POST(self)` — строка 275
  Вызовы: `_authorized`, `urlparse`, `_json`, `get`, `loads`, `read`, `read_wav_16k_mono`, `BytesIO`.


## Домен `speaker/jarvis_speaker/features`

То, без чего колонка говорит и без монитора: телевизор и метеостанция.

Обзор домена также в `speaker/jarvis_speaker/features/README.md`.

### `speaker/jarvis_speaker/features/__init__.py`

Строк: 2.

Опциональные фичи колонки (TV, метеостанция).

### `speaker/jarvis_speaker/features/meteo/__init__.py`

Строк: 11.

Метеостанция (I2C-датчики).

### `speaker/jarvis_speaker/features/meteo/meteo.py`

Строк: 844.

Метеостанция колонки (0.9.0): температура, влажность, давление, CO2. Датчики на шине I2C (на Raspberry Pi — /dev/i2c-1, пины 3 и 5, или разъём Grove I2C на плате ReSpeaker; питание 3,3 В): * SHT40 (0x44) — температура и влажность воздуха: основной источник для них; * SCD40 / SCD41 (0x62) — CO2. Сам меряет и температуру с влажностью: они берутся, только если SHT40 нет. Давление SCD40 НЕ меряет — ему его можно только сообщить для поправки CO2; * BMP280 / BME280 (0x76 или 0x77) — давление. Если он есть, давление каждый замер передаётся и в SCD40 (поправка CO2 на высоту и погоду). Как идут данные: каждые read_s (5 с) — опрос датчиков, каждые interval_s (30 с) — среднее за это время с поправками…

Константы и таблицы:
- `PARAMS` = `('t', 'rh', 'p', 'co2')`
- `COLS` = `('seq', 'ts', 'mono', 'boot', 't', 'rh', 'p', 'co2')`
- `CALIB_LIMITS` = `{'t': 20.0, 'rh': 30.0, 'p': 10.0, 'co2': 2000.0}`
- `DIGITS` = `{'t': 2, 'rh': 1, 'p': 3, 'co2': 0}`
- `I2C_SLAVE` = `1795`
- `STUB_MODEL` = `{'t': (22.5, 0.4, 1800, 0.03, 0.8, (5.0, 40.0)), 'rh': (45.0, 2.0, 1200, 0.2, -3.0, (10.0, 90.0)), 'p': (100.6, 0.15, 10800, 0.003, 0.0, (95.0, 105.0)), 'co2':…`

- `def boot_id()` — строка 57
  Вызовы: `strip`, `read_text`, `Path`.
- `def crc8(data)` — строка 66
  CRC-8 Sensirion: полином 0x31, начальное 0xFF.
- `def words(raw)` — строка 76
  Слова Sensirion: [hi, lo, crc]*n -> [int]*n, с проверкой CRC.

#### класс `I2CDevice` — строка 87

Одно устройство на шине: простые write/read через /dev/i2c-N.

- `def __init__(self, bus, addr)` — строка 90
  Вызовы: `OSError`, `ioctl`, `close`.
- `def write(self, data)` — строка 101
  Вызовы: `write`.
- `def read(self, n)` — строка 104
  Вызовы: `read`, `OSError`.
- `def close(self)` — строка 110
  Вызовы: `close`.


#### класс `Sensor` — строка 119

- `def __init__(self, dev)` — строка 123
  Короткий шаг без отдельной подписи в исходнике.
- `def addr(self)` — строка 129
  Делает: `return f'0x{self.dev.addr:02x}' if self.dev is not None else 'sim'`.
- `def read(self)` — строка 132
  Короткий шаг без отдельной подписи в исходнике.
- `def close(self)` — строка 135
  Вызовы: `close`.
- `def describe(self)` — строка 139
  Делает: `return {'addr': self.addr, 'gives': list(self.gives), 'ok': self.fails < 3, **self.extra}`.


#### класс `SHT40(Sensor)` — строка 143

- `def start(self)` — строка 146
  Вызовы: `write`, `sleep`, `words`, `read`.
- `def read(self)` — строка 154
  Вызовы: `write`, `sleep`, `words`, `read`.


#### класс `SCD4x(Sensor)` — строка 163

SCD40/SCD41: периодический режим, новое значение раз в 5 с.

- `def _cmd(self, cmd, arg=None, wait=0.001)` — строка 167
  Вызовы: `crc8`, `write`, `sleep`.
- `def _get(self, cmd, n_words, wait=0.001)` — строка 175
  Вызовы: `_cmd`, `words`, `read`.
- `def stop_periodic(self)` — строка 179
  Вызовы: `_cmd`.
- `def start_periodic(self)` — строка 182
  Вызовы: `_cmd`, `monotonic`.
- `def start(self, asc=None)` — строка 186
  Вызовы: `monotonic`, `stop_periodic`, `_get`, `join`, `_cmd`, `start_periodic`.
- `def read(self)` — строка 201
  Вызовы: `_get`, `monotonic`, `items`.
- `def set_pressure(self, kpa)` — строка 214
  Поправка CO2 на давление: можно в периодическом режиме.
- `def set_asc(self, on)` — строка 220
  Вызовы: `stop_periodic`, `_cmd`, `_get`, `start_periodic`.
- `def forced_recalibration(self, ppm)` — строка 229
  Принудительная калибровка: датчик уже несколько минут в воздухе с известным CO2 (улица/проветренная комната ≈ 420 ppm). -> поправка, ppm.


#### класс `BMP280(Sensor)` — строка 244

BMP280 / BME280: давление (и температура — только для расчёта давления).

- `def _rd(self, reg, n)` — строка 248
  Вызовы: `write`, `read`.
- `def start(self)` — строка 252
  Вызовы: `_rd`, `OSError`, `upper`, `unpack`, `write`, `sleep`.
- `def read(self)` — строка 265
  Вызовы: `_rd`, `compensate_bmp280`.

- `def compensate_bmp280(cal, adc_t, adc_p)` — строка 274
  Формулы Bosch (вариант с плавающей точкой) -> давление, Па.
- `def stub_params(v)` — строка 306
  [meteo] stub: true -> все величины, список ("co2", "p") -> только они, иначе ().

#### класс `SimSensor(Sensor)` — строка 315

Имитация датчиков (заглушка [meteo] stub или колонка с --simulate): показания медленно блуждают вокруг среднего, плюс лёгкий суточный ход и шум.

- `def __init__(self, gives=PARAMS, base=None)` — строка 320
  Вызовы: `__init__`, `get`, `gauss`, `items`, `monotonic`.
- `def read(self)` — строка 337
  Вызовы: `monotonic`, `localtime`, `cos`, `items`, `exp`, `sqrt`, `gauss`.


#### класс `Outbox` — строка 356

Замеры, ещё не подтверждённые сервером. Файлы в каталоге meteo/: queue.jsonl — по строке на замер (дописывается), acked — номер последнего подтверждённого, epoch — метка счётчика (новая при потере файлов).

- `def __init__(self, directory, max_items)` — строка 361
  Вызовы: `Path`, `mkdir`, `Lock`, `deque`, `strip`, `read_text`, `uuid4`, `write_text`.
- `def path(self)` — строка 385
  Делает: `return self.dir / 'queue.jsonl'`.
- `def _load(self)` — строка 388
  Метеостанция: в очереди %d замеров с прошлого запуска Вызовы: `splitlines`, `read_text`, `loads`, `append`, `popleft`, `_compact`.
- `def add(self, values, ts, mono, boot)` — строка 415
  Очередь метеостанции не записана: %s Вызовы: `get`, `append`, `write`, `dumps`, `popleft`, `_compact`.
- `def pending(self, limit)` — строка 433
  Короткий шаг без отдельной подписи в исходнике.
- `def ack(self, upto)` — строка 437
  Сервер сохранил всё до upto включительно. -> сколько снято.
- `def _compact(self)` — строка 457
  Переписать файл без подтверждённых строк (пустая очередь — пустой файл).
- `def __len__(self)` — строка 473
  Делает: `return len(self.items)`.

- `def clean_calib(c)` — строка 479
  Вызовы: `get`.
- `def apply_calib(values, calib)` — строка 491
  Вызовы: `items`, `get`.

#### класс `Station(threading.Thread)` — строка 507

Поток опроса датчиков. Все обращения к шине — только из него (команды из панели ставятся в очередь).

- `def __init__(self, cfg, state_dir, simulate=False, on_row=None, on_status=None)` — строка 511
  Вызовы: `__init__`, `get`, `stub_params`, `Path`, `_load_saved`, `clean_calib`, `_clean_interval`, `Outbox`.
- `def _clean_interval(v)` — строка 545
  Короткий шаг без отдельной подписи в исходнике.
- `def _load_saved(self)` — строка 552
  Вызовы: `loads`, `read_text`.
- `def _save(self)` — строка 559
  Настройки метеостанции не сохранены: %s Вызовы: `with_suffix`, `write_text`, `dumps`, `replace`.
- `def apply(self, ch)` — строка 570
  Из config_update {"meteo": {...}}: calib (частично), interval_s, asc.
- `def request_frc(self, ppm)` — строка 588
  Вызовы: `put`.
- `def describe(self)` — строка 593
  Делает: `return {'enabled': self.enabled, 'bus': self.bus, 'stub': list(self.stub), 'sensors': {s.name: s.describe() for s in self.sensors}, 'calib': dict(self.calib), 'interval_s': self.interval_s, 'queued': len(self.outbox), 'dropped': self.outbox.dropped, 'error': self.error, 'frc': self.frc_last, 'clock_synced': clock_synced(), 'params': sorted({k for s in self.sensors for k in s.gives}, key=PARAMS.index)}`.
- `def stop(self)` — строка 603
  Короткий шаг без отдельной подписи в исходнике.
- `def run(self)` — строка 606
  Метеостанция выключена ([meteo] enabled = false) Вызовы: `monotonic`, `is_set`, `_detect`, `get`, `_run_job`, `_read_all`.
- `def _detect(self)` — строка 632
  Метеостанция: ЗАГЛУШКА — показания не настоящие ([meteo] stub) Вызовы: `monotonic`, `SimSensor`, `exists`, `_set_error`, `_on_status`, `describe`.
- `def _try(self, cls, addr)` — строка 678
  I2C 0x%02x (%s): %s Вызовы: `I2CDevice`, `cls`, `start`, `close`.
- `def _set_error(self, text)` — строка 694
  Метеостанция: %s Вызовы: `_on_status`, `describe`.
- `def _read_all(self)` — строка 701
  Опрос: SHT40 главнее SCD40 для температуры и влажности.
- `def _emit(self)` — строка 733
  SCD40: давление не передано: %s Вызовы: `items`, `apply_calib`, `next`, `get`, `set_pressure`, `time`.
- `def _run_job(self, kind, arg)` — строка 750
  SCD40: автокалибровка %s Вызовы: `next`, `set_asc`, `_on_status`, `describe`, `forced_recalibration`, `time`.


#### класс `Sender` — строка 779

Отправка очереди серверу: пакет -> ждём meteo_ack -> следующий пакет.

- `def __init__(self, outbox, send, boot)` — строка 785
  Вызовы: `Lock`.
- `def link_down(self)` — строка 791
  Короткий шаг без отдельной подписи в исходнике.
- `def server_ready(self)` — строка 796
  Вызовы: `flush`.
- `def flush(self)` — строка 802
  Вызовы: `monotonic`, `pending`, `_send`, `time`.
- `def on_ack(self, m)` — строка 818
  Вызовы: `get`, `ack`, `flush`.

- `def clock_synced()` — строка 833
  Синхронизированы ли часы (adjtimex: TIME_ERROR = 5 — нет). None — не знаем.

### `speaker/jarvis_speaker/features/tv/__init__.py`

Строк: 10.

Телевизор / Kodi на этой же Pi.

### `speaker/jarvis_speaker/features/tv/kodi_rpc.py`

Строк: 176.

Клиент JSON-RPC Kodi по TCP (порт 9090, только с этой же машины). Kodi шлёт ответы и уведомления (Player.OnPlay, Application.OnVolumeChanged…) сплошным потоком JSON-объектов без разделителей; читаем их в отдельном потоке. Никаких внешних зависимостей: колонка работает и без Kodi.


#### класс `KodiError(Exception)` — строка 17



#### класс `KodiRPC` — строка 21

- `def __init__(self, host='127.0.0.1', port=9090, on_notify=None, on_close=None)` — строка 22
  Вызовы: `count`, `Lock`.
- `def connected(self)` — строка 33
  Делает: `return self._sock is not None`.
- `def connect(self, timeout=1.5)` — строка 36
  Вызовы: `create_connection`, `settimeout`, `start`, `Thread`.
- `def close(self)` — строка 48
  Вызовы: `shutdown`, `_drop`.
- `def call(self, method, params=None, timeout=5.0)` — строка 59
  Вызов с ответом. KodiError — нет связи, ошибка Kodi или таймаут.
- `def notify(self, method, params=None)` — строка 88
  Без ожидания ответа (JSONRPC.NotifyAll и т. п.). id всё равно нужен: запрос без id Kodi молча не выполняет. Ответ придёт и будет пропущен (его никто не ждёт).
- `def _send(self, s, msg)` — строка 103
  Вызовы: `encode`, `dumps`, `sendall`, `_drop`, `KodiError`.
- `def _reader(self, s)` — строка 114
  Вызовы: `getincrementaldecoder`, `JSONDecoder`, `recv`, `decode`, `lstrip`, `raw_decode`, `_dispatch`, `_drop`.
- `def _dispatch(self, obj)` — строка 142
  обработка уведомления Kodi %s Вызовы: `get`, `on_notify`.
- `def _drop(self, s)` — строка 159
  on_close Вызовы: `close`, `values`, `on_close`.


### `speaker/jarvis_speaker/features/tv/tv.py`

Строк: 988.

Телевизор: Kodi на этой же Raspberry Pi (колонка 0.10.0+). Что делает модуль: * следит, подключён ли монитор (HDMI) и запущен ли Kodi; без них ничего не делает; * при первом подключении к Kodi ставит и включает дополнения JARVIS (ассистент поверх изображения, заставка-пейзажи) и один раз выставляет настройки; * приглушает звук Kodi, пока идёт разговор, и возвращает его после; * показывает на экране, что колонка слушает, думает, что распознала и что ответила; * выполняет команды сервера (поиск, воспроизведение, громкость, CEC) через JSON-RPC; * пишет погоду и климат дома для заставки, привозит пейзажи с сервера. Всё общение с Kodi — в одном своём потоке: колонка не ждёт Kodi ни в разговоре,…

Константы и таблицы:
- `FAST_OPS` = `('rpc', 'stop')`
- `ADDONS` = `('service.jarvis', 'screensaver.jarvis')`
- `ACTIVE` = `('wake', 'listen', 'think', 'speak')`
- `SHOWN` = `ACTIVE + ('error',)`
- `SETTINGS_V` = `1`
- `PLAYER_PROPS` = `['speed', 'time', 'totaltime', 'type', 'percentage']`
- `ITEM_PROPS` = `['title', 'showtitle', 'season', 'episode', 'artist', 'album', 'file', 'year']`
- `NAME_RX` = `re.compile('^[A-Za-z0-9_.-]{1,80}\\.(jpg|jpeg|png|webp)$')`
- `MAX_LANDSCAPES` = `200`
- `MAX_IMAGE` = `12 * 2 ** 20`
- `_OPENER` = `urllib.request.build_opener(urllib.request.ProxyHandler({}))`

- `def display_status(drm_dir='/sys/class/drm')` — строка 47
  True — монитор/ТВ подключён к HDMI, False — нет, None — не понять (нет DRM).
- `def addon_version(addon_dir)` — строка 61
  Вызовы: `read_text`, `search`, `group`.
- `def package_addons_dir()` — строка 70
  Дополнения Kodi лежат в пакете колонки: speaker/install/tv/kodi/addons.
- `def fmt_home(row)` — строка 75
  Замер метеостанции -> «Дома 23,4° · 45% · CO₂ 640».
- `def tail_text(text, n=240)` — строка 96
  Последние n знаков по границе слова: длинный ответ на экране «прокручивается».

#### класс `Typist` — строка 106

Ответ на экране печатается вместе с речью колонки, а не когда его написала LLM. Сервер шлёт подпись (caption) перед звуком каждой фразы. Начало фразы в потоке — сколько байт этого потока пришло к этому моменту; конец — начало следующей фразы или конец потока. Позицию звучания даёт AudioOut.position(): доля прозвучавшего из фразы = доля напечатанных букв.

- `def __init__(self, out=None, cps=14.0, lag_s=0.12)` — строка 116
  Вызовы: `Lock`, `reset`.
- `def reset(self)` — строка 123
  Короткий шаг без отдельной подписи в исходнике.
- `def caption(self, text, first=False)` — строка 133
  Вызовы: `join`, `split`, `reset`, `received`, `append`.
- `def stream_start(self, stream_id)` — строка 148
  Вызовы: `join`.
- `def stream_end(self, stream_id)` — строка 160
  Вызовы: `received`.
- `def finish(self)` — строка 166
  Колонка доиграла ответ: допечатать всё, что звучало. -> текст или None.
- `def stop(self)` — строка 179
  Ответ прервали (кодовое слово, ошибка): печатать дальше нечего.
- `def tick(self)` — строка 185
  Вызовы: `join`, `position`, `bytes_per_second`, `received`.


#### класс `TV` — строка 223

- `def __init__(self, cfg, state_dir, send=None, simulate=False)` — строка 224
  Вызовы: `get`, `lower`, `Path`, `expanduser`, `package_addons_dir`, `KodiRPC`, `Queue`, `Event`.
- `def start(self)` — строка 275
  Каталог ТВ %s недоступен: %s Вызовы: `mkdir`, `Thread`, `start`.
- `def stop(self)` — строка 285
  Вызовы: `put`, `_restore`, `close`.
- `def running(self)` — строка 297
  Делает: `return self.rpc.connected`.
- `def describe(self)` — строка 300
  Короткий шаг без отдельной подписи в исходнике.
- `def on_state(self, state)` — строка 309
  Вызовы: `put`.
- `def on_heard(self, text)` — строка 313
  Вызовы: `put`.
- `def on_reply(self, text, first=False)` — строка 317
  Подпись фразы ответа: печатается на экране, когда колонка её произносит.
- `def attach_out(self, out)` — строка 323
  Делает: `self.typist.out = out`.
- `def on_stream(self, stream_id, own)` — строка 326
  tts_start: own — поток ответа этому разговору (с подписями).
- `def on_stream_end(self, stream_id)` — строка 332
  Вызовы: `stream_end`.
- `def on_interrupt(self)` — строка 336
  Вызовы: `stop`.
- `def on_meteo(self, row)` — строка 340
  Вызовы: `fmt_home`, `put`, `time`.
- `def on_info(self, data)` — строка 345
  tv_info от сервера: погода для заставки, ревизия пейзажей.
- `def handle(self, m)` — строка 350
  Команда сервера {t: "tv", id, op, ...} -> ответ tv_reply.
- `def _ctl_run(self)` — строка 364
  ТВ: команда %s Вызовы: `is_set`, `get`, `_op`.
- `def sync_landscapes(self, base_url, headers, rev=None)` — строка 374
  Вызовы: `put`.
- `def _run(self)` — строка 380
  ТВ: слежу за монитором и Kodi (порт %s) Вызовы: `sync_addons`, `sync_font`, `is_set`, `monotonic`, `get`, `_do`.
- `def _check(self)` — строка 420
  ТВ: монитор %s Вызовы: `display_status`, `get`, `_changed`, `monotonic`, `connect`, `_on_connect`.
- `def _installed(self)` — строка 438
  Делает: `return bool(shutil.which('kodi') or os.path.exists('/usr/bin/kodi')) or self.simulate`.
- `def _do(self, item)` — строка 441
  Вызовы: `_on_state`, `_notify`, `_write_info`, `_on_server_info`, `_op`, `_sync_landscapes`, `_refresh_player`, `_on_volume_event`.
- `def _on_connect(self)` — строка 465
  ТВ: Kodi %s на связи, громкость %s%% Вызовы: `call`, `get`, `close`, `_provision`, `_refresh_player`, `_notify`.
- `def _on_close(self)` — строка 493
  из потока чтения: только отметка, дальше разберётся поток ТВ
- `def _load_prov(self)` — строка 506
  Вызовы: `loads`, `read_text`.
- `def _save_prov(self)` — строка 512
  ТВ: %s Вызовы: `mkdir`, `write_text`, `dumps`.
- `def sync_font(self)` — строка 519
  Свой шрифт подписей ассистента (tvfont.py). -> True, если оформление Kodi изменилось.
- `def sync_addons(self)` — строка 528
  Копирует дополнения из пакета колонки в ~/.kodi/addons, если версия другая. -> список обновлённых. Kodi и колонка работают от одного пользователя.
- `def _addon(self, aid)` — строка 555
  Вызовы: `get`, `call`.
- `def _provision(self)` — строка 562
  ТВ: оформление Kodi перезагружено (шрифт подписей) Вызовы: `sync_addons`, `sync_font`, `_notify`, `sleep`, `get`, `_addon`.
- `def _set(self, key, value)` — строка 595
  смена языка или аудиовыхода перезапускает часть Kodi: ответ бывает небыстрым
- `def _apply_settings(self)` — строка 604
  Один раз (дальше — как настроил человек): заставка-пейзажи и аудиовыход.
- `def _audio_device(self)` — строка 614
  Kodi должен играть в HDMI, а не в динамик колонки: две программы на одной звуковой карте ALSA мешают друг другу.
- `def _russian(self)` — строка 643
  ТВ: язык Kodi — русский Вызовы: `_addon`, `get`, `time`, `_save_prov`, `_notify`, `call`.
- `def _install_wanted(self)` — строка 661
  YouTube и Jellyfin: из репозиториев Kodi (нужен интернет на Pi). Не чаще раза в сутки.
- `def _on_notify(self, method, params)` — строка 678
  ТВ: дополнение %s %s Вызовы: `get`, `put`, `_changed`, `send`, `pop`.
- `def _set_volume(self, v, timeout=2.0)` — строка 708
  SetVolume с отметкой: уведомление Kodi о нём придёт позже, его не путаем с пультом.
- `def _on_volume_event(self, d)` — строка 714
  Вызовы: `get`, `monotonic`, `_changed`.
- `def _refresh_player(self)` — строка 728
  Вызовы: `call`, `_changed`, `get`, `join`, `_secs`.
- `def overlay_shown(self)` — строка 757
  Делает: `return self._overlay_on`.
- `def _on_state(self, st)` — строка 760
  Вызовы: `_duck_now`, `monotonic`, `get`, `finish`, `_notify`, `tail_text`.
- `def _duck_now(self)` — строка 787
  ТВ: приглушение не вышло: %s Вызовы: `get`, `_set_volume`, `_changed`.
- `def _restore(self)` — строка 805
  ТВ: звук Kodi снова %d%% Вызовы: `_set_volume`, `_changed`.
- `def _notify(self, message, data)` — строка 818
  Вызовы: `notify`.
- `def _op(self, m)` — строка 824
  Вызовы: `get`, `_provision`, `_run_op`, `send`.
- `def _need(self)` — строка 837
  Вызовы: `KodiError`.
- `def _run_op(self, op, m)` — строка 843
  Вызовы: `describe`, `_need`, `_stop_players`, `get`, `match`, `ValueError`, `call`, `put`.
- `def _stop_players(self)` — строка 870
  Остановить всё, что играет в Kodi, одним заходом. -> играло ли что-то.
- `def _volume(self, m)` — строка 880
  Громкость Kodi с учётом приглушения: меняется громкость «после разговора».
- `def _write_info(self, upd)` — строка 902
  ТВ: info.json: %s Вызовы: `update`, `mkdir`, `write_text`, `dumps`, `replace`.
- `def _on_server_info(self, d)` — строка 912
  Вызовы: `get`, `_write_info`, `time`, `_sync_landscapes`.
- `def _sync_landscapes(self, base, headers, rev=None)` — строка 921
  Пейзажи с сервера: index.json и картинки, лишние удаляются.
- `def _changed(self, force=False)` — строка 961
  Вызовы: `describe`, `get`, `items`, `dumps`, `send`.

- `def _secs(t)` — строка 972
  Вызовы: `get`.
- `def _get(url, headers, limit)` — строка 981
  Вызовы: `Request`, `read`, `OSError`.

### `speaker/jarvis_speaker/features/tv/tvfont.py`

Строк: 194.

Свой шрифт для подписей ассистента на экране телевизора. Kodi не даёт дополнению свои шрифты: шрифты задаёт только оформление (skin) в Font.xml. Поэтому колонка делает лёгкую копию стандартного оформления Estuary в ~/.kodi/addons: всё — ссылки на системные файлы, кроме Font.xml (в него добавлены шрифты jarvis_*) и самого файла шрифта. Kodi берёт оформление из домашней папки вместо системного, выглядит всё как раньше, только подписи ассистента — выбранным шрифтом. * Файл шрифта: [tv] font (путь), по умолчанию первый *.ttf/*.otf в speaker/install/tv/fonts или /etc/jarvis/fonts. font = "off" — без своего шрифта (копия оформления удаляется). * Своя копия Estuary без нашей метки .jarvis-font не…

Константы и таблицы:
- `SKIN` = `'skin.estuary'`
- `SYSTEM_ADDONS` = `('/usr/share/kodi/addons', '/usr/lib/kodi/addons', '/usr/local/share/kodi/addons')`
- `MARKER` = `'.jarvis-font'`
- `FONT_FILE` = `'jarvis-text.ttf'`
- `CHARS_FILE` = `'jarvis-text.chars'`
- `FONTS` = `{'jarvis_heard': 40, 'jarvis_reply': 46}`
- `LAYOUT_V` = `1`

- `def package_fonts_dir()` — строка 35
  Делает: `return Path(__file__).resolve().parents[3] / 'install' / 'tv' / 'fonts'`.
- `def find_font(setting, dirs=None)` — строка 39
  [tv] font -> путь к файлу шрифта или None.
- `def font_chars(data)` — строка 57
  Коды символов, которые есть в шрифте (таблица cmap, форматы 4 и 12).
- `def system_skin()` — строка 110
  Вызовы: `Path`, `is_file`.
- `def _version(skin_dir)` — строка 118
  Вызовы: `search`, `read_text`, `group`.
- `def patch_font_xml(text)` — строка 127
  Шрифты jarvis_* — в каждый набор шрифтов (fontset) оформления.
- `def sync_skin(kodi_home, font, sys_skin=None)` — строка 134
  Собрать/обновить/убрать копию Estuary со шрифтом. -> True, если что-то изменилось.

## Домен `speaker/jarvis_speaker/update`

Приём zip по уже открытому соединению, проверка и очередь помощнику root.

Обзор домена также в `speaker/jarvis_speaker/update/README.md`.

### `speaker/jarvis_speaker/update/__init__.py`

Строк: 262.

Обновление колонки с сервера. Сервер присылает архив jarvis-speaker-*.zip по уже открытому соединению: update_file {"part", "parts", "sha256", "size", "data": base64} — куски до 512 КБ update_apply {"version", "sha256", "size"} — проверить и поставить update_cancel {} Колонка отвечает событиями update {state, version, progress, error}: receiving → checking → waiting_idle → installing → (перезапуск) → done | failed | rolled_back Колонка (служба от своего пользователя) только принимает и проверяет архив: контрольная сумма, безопасные пути, структура пакета, версия, компиляция и пробный импорт нового кода. Ставит его помощник от root (install/apply-update.sh, systemd jarvis-speaker-update.path…

Константы и таблицы:
- `HELPER` = `Path(os.environ.get('JARVIS_UPDATE_HELPER', '/usr/local/lib/jarvis-speaker/apply-update'))`
- `MAX_ZIP` = `64 * 1024 * 1024`
- `MAX_UNPACKED` = `256 * 1024 * 1024`
- `PREFIX` = `'jarvis-speaker/'`
- `VERSION_RE` = `re.compile('__version__\\s*=\\s*["\\\']([0-9][0-9A-Za-z.\\-+]*)["\\\']')`
- `NEED` = `('common/jarvis_proto.py', 'speaker/jarvis_speaker/__init__.py', 'speaker/jarvis_speaker/app.py', 'speaker/requirements.txt', 'speaker/install/apply-update.sh')`


#### класс `UpdateError(Exception)` — строка 45


- `def version_tuple(v)` — строка 49
  Вызовы: `split`, `append`, `isdigit`.
- `def available()` — строка 56
  Установлен ли помощник обновления (install.sh 0.8.0+).
- `def check_archive(zip_path, stage, expect_version='')` — строка 61
  Проверить и распаковать архив в stage/jarvis-speaker. -> {"version", "files"}.
- `def preflight(stage, python=sys.executable, timeout=120)` — строка 101
  Новый код компилируется и импортируется тем же Python (без запуска колонки).

#### класс `Updater` — строка 122

Состояние обновления колонки. send(state, **data) — событие серверу.

- `def __init__(self, state_dir, version, send, is_idle, python=sys.executable)` — строка 125
  Вызовы: `Path`, `Lock`.
- `def _emit(self, state, **kw)` — строка 137
  событие update Вызовы: `time`, `send`.
- `def report_result(self)` — строка 144
  После перезапуска: что сказал помощник (result.json) — серверу; и «здоров».
- `def healthy(self)` — строка 161
  Новая версия подключилась к серверу: помощник перестаёт ждать и не откатывает.
- `def on_file(self, m)` — строка 170
  Вызовы: `get`, `UpdateError`, `mkdir`, `b64decode`, `write`, `tell`, `_abort`, `_emit`.
- `def _abort(self)` — строка 193
  Вызовы: `close`, `unlink`.
- `def cancel(self)` — строка 199
  Вызовы: `_abort`, `_emit`.
- `def apply(self, m)` — строка 205
  Проверить архив и поставить в очередь установки (в фоне).
- `def _run(self, m, p)` — строка 214
  Обновление %s → %s: передано помощнику установки Вызовы: `available`, `UpdateError`, `_emit`, `get`, `sha256`, `iter`.


## Шимы совместимости

Старые импорты `jarvis_speaker.<модуль>` ведут в домен. Новой логики в этих файлах нет.

- `speaker/jarvis_speaker/agc.py` — Совместимость: jarvis_speaker.agc → audio.agc. `from jarvis_speaker.audio import agc as _impl import sys sys.modules[__name__] = _impl`
- `speaker/jarvis_speaker/app.py` — реэкспорт `from jarvis_speaker.core.app import App, net_up`
- `speaker/jarvis_speaker/audio_in.py` — реэкспорт `from jarvis_speaker.audio.audio_in import * # noqa: F401,F403 from jarvis_speaker.audio.audio_in import AudioIn`
- `speaker/jarvis_speaker/audio_out.py` — реэкспорт `from jarvis_speaker.audio.audio_out import * # noqa: F401,F403 from jarvis_speaker.audio.audio_out import AudioOut, fade_out`
- `speaker/jarvis_speaker/barge.py` — реэкспорт `from jarvis_speaker.wake.barge import * # noqa: F401,F403 from jarvis_speaker.wake.barge import BargeDetector`
- `speaker/jarvis_speaker/board.py` — Совместимость: jarvis_speaker.board → platform.board. `from jarvis_speaker.platform import board as _impl import sys sys.modules[__name__] = _impl`
- `speaker/jarvis_speaker/clips.py` — реэкспорт `from jarvis_speaker.debug.clips import * # noqa: F401,F403 from jarvis_speaker.debug.clips import ClipStore`
- `speaker/jarvis_speaker/devices.py` — реэкспорт `from jarvis_speaker.platform.devices import * # noqa: F401,F403`
- `speaker/jarvis_speaker/doctor.py` — реэкспорт `from jarvis_speaker.debug.doctor import run_demo, run_doctor`
- `speaker/jarvis_speaker/echo.py` — Совместимость: jarvis_speaker.echo → aec.echo. `from jarvis_speaker.aec import echo as _impl import sys sys.modules[__name__] = _impl`
- `speaker/jarvis_speaker/feedback.py` — реэкспорт `from jarvis_speaker.wake.feedback import * # noqa: F401,F403 from jarvis_speaker.wake.feedback import WakeFeed`
- `speaker/jarvis_speaker/kodi_rpc.py` — реэкспорт `from jarvis_speaker.features.tv.kodi_rpc import * # noqa: F401,F403 from jarvis_speaker.features.tv.kodi_rpc import KodiError, KodiRPC`
- `speaker/jarvis_speaker/ledanim.py` — реэкспорт `from jarvis_speaker.ui import ledanim as _m`
- `speaker/jarvis_speaker/leds.py` — реэкспорт `from jarvis_speaker.ui.leds import * # noqa: F401,F403 from jarvis_speaker.ui.leds import NullRing, Ring`
- `speaker/jarvis_speaker/levels.py` — реэкспорт `from jarvis_speaker.audio.levels import * # noqa: F401,F403`
- `speaker/jarvis_speaker/link.py` — реэкспорт `from jarvis_speaker.net.link import * # noqa: F401,F403 from jarvis_speaker.net.link import Link, Reject, discover_broadcast`
- `speaker/jarvis_speaker/meteo.py` — реэкспорт `from jarvis_speaker.features.meteo.meteo import * # noqa: F401,F403`
- `speaker/jarvis_speaker/mic.py` — Совместимость: jarvis_speaker.mic → audio.mic. `from jarvis_speaker.audio import mic as _impl import sys sys.modules[__name__] = _impl`
- `speaker/jarvis_speaker/monitor.py` — реэкспорт `from jarvis_speaker.debug.monitor import * # noqa: F401,F403 from jarvis_speaker.debug.monitor import Monitor, local_ip`
- `speaker/jarvis_speaker/outmixer.py` — реэкспорт `from jarvis_speaker.audio.outmixer import * # noqa: F401,F403 from jarvis_speaker.audio.outmixer import HwVolume, pick_control, split_text`
- `speaker/jarvis_speaker/sounds.py` — реэкспорт `from jarvis_speaker.audio.sounds import * # noqa: F401,F403 from jarvis_speaker.audio.sounds import SoundPlayer`
- `speaker/jarvis_speaker/status.py` — реэкспорт `from jarvis_speaker.core.status import StatusResolver, compute`
- `speaker/jarvis_speaker/tv.py` — реэкспорт `from jarvis_speaker.features.tv.tv import * # noqa: F401,F403 from jarvis_speaker.features.tv.tv import TV, addon_version, display_status, fmt_home, package_addons_dir, Typist, ta…`
- `speaker/jarvis_speaker/tvfont.py` — реэкспорт `from jarvis_speaker.features.tv import tvfont as _m`
- `speaker/jarvis_speaker/volume.py` — реэкспорт `from jarvis_speaker.audio.volume import * # noqa: F401,F403 from jarvis_speaker.audio.volume import Volume, parse_request`

## Модели, тоны, конфиг-пример, картинки

### `speaker/models/`

ONNX для openWakeWord. Исполнитель — `wake/oww.py`, пакет openwakeword не нужен.

- `melspectrogram.onnx` — спектр для эмбеддинга
- `embedding_model.onnx` — окно эмбеддингов фразы
- `hey_jarvis_v0.1.onnx` — модель «Hey Jarvis» из комплекта
- `README.md` — куда класть свою модель

### `tones/`

Запасные WAV. В работе тоны синтезирует `audio/sounds.py` (`TONES`: boot, connected, net_lost, link_lost, ack, done, error, muted, pairing).

- `tones/ack.wav`
- `tones/boot.wav`
- `tones/connected.wav`
- `tones/done.wav`
- `tones/error.wav`
- `tones/link_lost.wav`
- `tones/muted.wav`
- `tones/net_lost.wav`
- `tones/pairing.wav`

### `speaker/speaker.example.toml`

Шаблон конфига. Установщик кладёт его в `/etc/jarvis/speaker.toml`. Секции: `speaker`, `server`, `audio`, `leds`, `board`, `sounds`, `wake`, `wake.adaptive`, `aec`, `debug`, `dialog`, `meteo`, `tv`, `timeouts`. Значения по умолчанию в коде — `config.DEFAULTS`. На SD-карту тот же файл можно положить как `jarvis-speaker.toml`: установщик возьмёт его вместо вопросов.

### `speaker/jarvis_speaker/config/boards/`

- `rpi4.toml` — SPI и питание кольца Raspberry Pi 4
- `generic.toml` — профиль без привязки к плате

Выбор: `platform/board.py`, `board.profile = auto` смотрит модель устройства.

### `speaker/requirements.txt` и `speaker/requirements-wake.txt`

Зависимости колонки и отдельно кодового слова (numpy, onnxruntime). Без onnxruntime колонка стартует с `wake/stub.py`.

### Картинки телевизора `speaker/install/tv/`

- `kodi/splash.png`, `kodi/splash.jpg` — заставка Kodi, совпадает с plymouth
- `plymouth/jarvis/` — тема ранней загрузки: `jarvis.plymouth`, `jarvis.script`, `logo.png`, `halo.png`
- `fonts/KankinRegular.otf` — шрифт подписей, если в конфиге не задан другой
- `kodi/addons/service.jarvis/` — ассистент поверх фильма: `service.py`, `play.py`, `resources/lib/ledanim.py` (копия анимации кольца), скин `jarvis-overlay.xml`, значки media
- `kodi/addons/screensaver.jarvis/` — заставка: `screensaver.py`, `jarvis-screensaver.xml`, цифры часов, 8 пейзажей `jarvis_01.jpg`…`jarvis_08.jpg`, `clock.json`, `landscapes/index.json`

`debug/monitor.html` — страница монитора, её отдаёт `debug/monitor.py`.

## Установка и службы

Установка на Pi, CLI `jarvis-speaker`, OTA-помощник, телевизор, маршрут через роутер.

### `speaker/install/apply-update.sh`

Помощник обновления колонки JARVIS (запускается от root службой jarvis-speaker-update, когда колонка кладёт /var/lib/jarvis/update/request.json). Колонка уже проверила архив и распаковала его в update/stage/jarvis-speaker. Здесь: 1. копия текущей версии в /opt/jarvis-speaker/.prev; 2. новые файлы программы (как в install.sh), зависимости — только готовые колёса; 3. перезапуск службы и ожидание «здоровья»: новая версия пишет update/health, когда подключилась к серверу; 4. нет «здоровья» за HEALT…

Функции:

- `json()` — Прочитать строковое поле request.json без Python из архива.
- `result()` — Записать итог установки или отката.
- `copy_program()` — Скопировать файлы пакета на место установленной колонки.
- `restart_service()` — Перезапустить службу колонки.
- `rollback()` — Вернуть копию .prev, если новая версия не вышла на связь.
- `install_lan_route()` — Поставить lan-via-router и диспетчер NetworkManager.

### `speaker/install/install.sh`

Установщик колонки JARVIS для Raspberry Pi OS / Debian (Python 3.11+). sudo bash install/install.sh # вопросы по ходу sudo bash install/install.sh --name kitchen --server 192.168.1.10 --yes Можно запускать повторно: код обновится, конфиг и токен сохранятся.

Функции:

- `say()` — Жирная строка хода установки.
- `ok()` — Зелёная строка успеха.
- `warn()` — Жёлтое предупреждение.
- `die()` — Красная ошибка и выход.
- `usage()` — Справка флагов install.sh.
- `sysd()` — systemctl, в тестовом режиме ничего не вызывает.
- `apt_install()` — apt без вопросов и с закрытым stdin.
- `enable_spi()` — Включить SPI для кольца APA102.
- `enable_i2c()` — Включить I2C для метеостанции.
- `install_ac108()` — Собрать драйвер платы 4 микрофонов, если карта не видна.
- `toml_escape()` — Экранировать строку для speaker.toml.
- `ask()` — Спросить значение, если флаг его ещё не задал.
- `write_config()` — Записать /etc/jarvis/speaker.toml, не затирая уже существующий без нужды.

### `speaker/install/lan-via-router.sh`

Локальная сеть через роутер, а не прямым ARP. 22.11.2026, гостиная после переноса в другую розетку: Wi-Fi и интернет есть, шлюз пингуется, а до сервера и до второй колонки ядро отвечает «No route to host». ARP на их адреса остаётся пустым. Пакет с уже подставленным MAC сервера тоже уходит в пустоту. Тот же пакет на MAC роутера роутер пересылает, и TCP до сервера открывается. Точка доступа в этой точке не отдаёт станции прямые кадры другим устройствам локальной сети. Шлюз при этом жив. Маршрут п…

### `speaker/install/tv/tv-install.sh`

Телевизор для install.sh (подключается через source, сам не запускается). Ставит Kodi и всё, чтобы Raspberry Pi с колонкой была ещё и ТВ-приставкой: * Kodi (служба jarvis-tv) запускается, только когда к HDMI подключён монитор или ТВ, — это решает сторож jarvis-tv-watch. Без монитора колонка как была; * дополнения JARVIS для Kodi: ассистент поверх изображения, заставка-пейзажи; * логотип JARVIS с начала загрузки (plymouth) и та же картинка как заставка Kodi, без радуги, строк ядра и приглашения…

Функции:

- `tv_installed()` — Есть ли unit телевизора.
- `tv_firmware_dir()` — Каталог загрузочного раздела.
- `tv_home()` — Домашний каталог пользователя Kodi.
- `tv_boot_quiet()` — Убрать радугу прошивки и строки ядра с HDMI.
- `tv_boot_restore()` — Вернуть прежний cmdline.
- `tv_console_boot()` — Загрузка в консоль, экран у Kodi.
- `tv_console_restore()` — Вернуть прежний target загрузки.
- `tv_plymouth()` — Тема логотипа на ранней загрузке.
- `tv_units()` — Службы jarvis-tv и jarvis-tv-watch.
- `install_tv()` — Поставить Kodi, дополнения, логотип и службы.
- `remove_tv()` — Убрать телевизор и вернуть прежний режим загрузки.

### `speaker/install/tv/tv-watch.sh`

Сторож телевизора JARVIS (служба jarvis-tv-watch, от root). Монитор или ТВ подключён к HDMI — Kodi (служба jarvis-tv) работает. Отключили — Kodi останавливается, но не сразу: многие телевизоры в режиме ожидания на миг «пропадают» с HDMI. Без монитора Kodi не запускается вовсе, колонка работает как обычно. /var/lib/jarvis/tv/off — телевизор выключен вручную (jarvis-speaker tv off) рабочий стол Linux — Pi загружается в рабочий стол (graphical.target) или он запущен: экран у него, Kodi не запускае…

Функции:

- `connected()` — Подключён ли HDMI.
- `desktop()` — Занят ли экран рабочим столом Linux.
- `active()` — Запущена ли служба Kodi.

### `speaker/install/jarvis-speaker`

Управление колонкой JARVIS: jarvis-speaker <команда>

Команды `speaker/install/jarvis-speaker` (оболочка после установки):

- `status` — systemctl status
- `logs` — журнал службы
- `wake` — файл `/var/lib/jarvis/wake`, заглушка и ручной триггер
- `wake-test` — живые оценки, служба на время остановлена
- `wake-file` — прогон WAV через детектор
- `volume [N|+N|-N]` — ползунок через `volume.request`
- `mic` — PGA, цифра AC108, цифра колонки, сведение
- `aec [calibrate|reset|on|off]` — состояние, свип, сброс профиля
- `meteo` — датчики, последний замер, очередь
- `update-log` — журнал помощника OTA
- `training [on|off]` — стенд без срока
- `monitor [мин|off]` — страница с ключом в URL
- `inject a.wav` — запись вместо микрофона
- `snapshot` — последние 10 с в clips
- `clips` — список записей
- `restart` / `stop` / `start`
- `config` — править `/etc/jarvis/speaker.toml`
- `doctor` / `demo` / `bootanim`
- `tv` — статус, on/off, restart, logs, kodi-log, desktop on/off
- `version` — печать `__version__`


## Дополнения Kodi

Исполняются внутри Kodi, не внутри службы колонки. Колонка копирует их в `~/.kodi/addons`, когда версия в `addon.xml` новее установленной.

### `speaker/install/tv/kodi/addons/screensaver.jarvis/screensaver.py`

Строк: 169.

Заставка JARVIS: пейзажи с медленным приближением, часы, дата, погода и климат дома; во время музыки — обложка и название. Картинки: /var/lib/jarvis/tv/landscapes (их привозит колонка с сервера: свои фото и «фото дня») и встроенные resources/landscapes. Подписи — index.json в тех же папках. Погоду и климат колонка пишет в /var/lib/jarvis/tv/info.json.

Константы и таблицы:
- `ADDON` = `xbmcaddon.Addon()`
- `PATH` = `ADDON.getAddonInfo('path')`
- `MEDIA` = `os.path.join(PATH, 'resources', 'skins', 'Default', 'media')`
- `BUILTIN` = `os.path.join(PATH, 'resources', 'landscapes')`
- `TV_DIR` = `os.environ.get('JARVIS_TV_DIR', '/var/lib/jarvis/tv')`
- `IMG_EXT` = `('.jpg', '.jpeg', '.png', '.webp')`
- `SLIDE_S` = `100`
- `FADE_S` = `2.5`
- `LAYERS` = `{'a': (101, 111, 121), 'b': (102, 112, 122)}`
- `DAYS` = `('понедельник', 'вторник', 'среда', 'четверг', 'пятница', 'суббота', 'воскресенье')`
- `MONTHS` = `('января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря')`

- `def ru_date(t=None)` — строка 35
  Вызовы: `localtime`.
- `def captions(folder)` — строка 40
  Вызовы: `join`, `load`, `get`.
- `def collect(folders)` — строка 53
  [(путь, подпись)]: сначала свои и с сервера; встроенные — если своих мало.
- `def read_info()` — строка 71
  Вызовы: `join`, `load`.
- `def info_line(d, now=None)` — строка 80
  «+5° · облачно · Дома 23,4° · CO₂ 640». Старые данные (больше 3 ч) не показываем.

#### класс `Saver(xbmcgui.WindowXMLDialog)` — строка 93

- `def onInit(self)` — строка 102
  Вызовы: `Event`, `Exit`, `setProperty`, `start`, `Thread`.
- `def stop(self)` — строка 109
  Вызовы: `is_set`, `close`.
- `def onAction(self, action)` — строка 114
  Вызовы: `stop`.
- `def _clock(self)` — строка 117
  Вызовы: `strftime`, `setImage`, `getControl`, `join`, `setProperty`, `ru_date`.
- `def _music(self)` — строка 125
  Вызовы: `Player`, `isPlaying`, `isPlayingAudio`, `setProperty`.
- `def loop(self)` — строка 130
  Вызовы: `is_set`, `time`, `_clock`, `_music`, `setProperty`, `info_line`, `read_info`, `collect`.


### `speaker/install/tv/kodi/addons/service.jarvis/play.py`

Строк: 39.

Трек с сервера JARVIS в плейлисте Kodi: plugin://service.jarvis/?u=…&t=…&a=… Kodi не читает теги у файлов по HTTP, поэтому сервер кладёт в плейлист такие ссылки: при воспроизведении Kodi спрашивает этот скрипт, а он отдаёт адрес файла вместе с названием, исполнителем, альбомом и обложкой — их видно на экране и на заставке.

- `def main()` — строка 14
  Вызовы: `parse_qsl`, `lstrip`, `get`, `startswith`, `setResolvedUrl`, `ListItem`, `getMusicInfoTag`, `setTitle`.

### `speaker/install/tv/kodi/addons/service.jarvis/resources/lib/ledanim.py`

Строк: 348.

Анимации кольца светодиодов без железа: кадр — список n цветов (r, g, b). Одна и та же анимация у настоящего кольца APA102 (leds.Ring) и у «виртуальных светодиодов» ассистента на экране телевизора (дополнение Kodi service.jarvis, копия этого файла в resources/lib/ledanim.py — тест сверяет, что они одинаковые). Зависит только от math и time: работает и в Python внутри Kodi.

Константы и таблицы:
- `WHITE` = `(255, 255, 255)`
- `CYAN` = `(0, 190, 255)`
- `AMBER` = `(255, 110, 0)`
- `GREEN` = `(0, 255, 110)`
- `RED` = `(255, 0, 0)`
- `BLUE` = `(0, 90, 255)`
- `VIOLET` = `(150, 60, 255)`
- `DEFAULT_FADE` = `{'boot': 0.45, 'no_network': 0.45, 'searching_server': 0.55, 'pending_approval': 0.55, 'ready': 0.55, 'off': 0.55, 'wake': 0.4, 'listen': 0.6, 'think': 0.55, '…`

- `def scale(color, k)` — строка 29
  Короткий шаг без отдельной подписи в исходнике.
- `def mix(c1, c2, k)` — строка 34
  Короткий шаг без отдельной подписи в исходнике.
- `def hsv(h, s, v)` — строка 39
  Цвет 0..1 -> (r, g, b) 0..255. h — доля круга, 0 красный, 1/3 зелёный.
- `def smoothstep(x)` — строка 51
  Короткий шаг без отдельной подписи в исходнике.
- `def smootherstep(x)` — строка 56
  Мягче smoothstep: дольше стоит у краёв, без рывка в середине.

#### класс `RingAnim` — строка 62

Состояние кольца с плавными переходами. frame() — текущий кадр.

- `def __init__(self, count=12, idle='off')` — строка 65
  Вызовы: `RLock`, `time`, `monotonic`.
- `def set_state(self, state, fade=None)` — строка 91
  Вызовы: `get`, `time`, `_on_state`.
- `def _on_state(self, state)` — строка 114
  Короткий шаг без отдельной подписи в исходнике.
- `def _dist(self, a, b)` — строка 119
  Короткий шаг без отдельной подписи в исходнике.
- `def _blank(self)` — строка 123
  Делает: `return [(0, 0, 0)] * self.n`.
- `def _off(self, t)` — строка 126
  Делает: `return self._blank()`.
- `def _boot(self, t)` — строка 129
  Тусклая белая точка бежит по кругу.
- `def _no_network(self, t)` — строка 135
  Красный: два нижних светодиода мигают раз в секунду.
- `def _searching_server(self, t)` — строка 142
  Синее медленное «дыхание» всего кольца.
- `def _pending_approval(self, t)` — строка 148
  Фиолетовый: три светодиода бегают по кругу.
- `def _ready(self, t)` — строка 157
  Выключено; в режиме heartbeat верхний светодиод слабо мигает.
- `def _wake(self, t)` — строка 165
  Волна от верхнего светодиода к нижнему, белая -> голубая.
- `def _listen(self, t)` — строка 176
  Дыхание + медленный блик по кругу + реакция на громкость.
- `def _think(self, t)` — строка 187
  Янтарная комета с хвостом.
- `def _speak(self, t)` — строка 197
  Зелёная бегущая пульсация.
- `def _error(self, t)` — строка 206
  Красная тройная вспышка 1,5 с.
- `def _muted(self, t)` — строка 211
  Тусклый постоянный красный.
- `def flash(self, color, decay=0.38)` — строка 215
  Удар: яркость резко вверх и медленнее назад, в цвет радуги.
- `def show_volume(self, value, previous=None)` — строка 225
  Шкала громкости. Уровень догоняет цель плавно, а не прыгает по светодиодам; появление и уход смешиваются с текущей картинкой.
- `def _rainbow(self, t, i)` — строка 253
  Вызовы: `hsv`.
- `def _dance(self, t)` — строка 257
  Радуга по кругу и вспышка на удар: быстро вспыхнула, медленнее погасла в фон.
- `def _volume_bar(self, level)` — строка 276
  Круговая шкала: два зелёных — минимум, дальше к красному до полного круга. Передний край размазан на пару светодиодов, поэтому шаг громкости не вспыхивает одним диодом.
- `def _training(self, t)` — строка 298
  Режим обучения: фиолетовое дыхание и одна яркая точка по кругу («идёт запись на стенд»).
- `def _frame_of(self, state, t)` — строка 311
  Делает: `return getattr(self, '_' + str(state), self._off)(t)`.
- `def frame(self, now=None)` — строка 314
  Кадр на момент now (time.time()), с учётом перехода из прошлого состояния.


### `speaker/install/tv/kodi/addons/service.jarvis/service.py`

Строк: 375.

JARVIS в Kodi: ассистент поверх изображения и команды колонки. Колонка (программа jarvis-speaker на этой же Raspberry Pi) шлёт по JSON-RPC JSONRPC.NotifyAll с sender "jarvis": overlay {state, heard?, reply?, type?} — состояние ассистента и подписи; type — ответ, напечатанный к этому моменту (колонка шлёт его в такт речи) list {title, items} — пронумерованный список («включи третий») toast {text} — короткая надпись сверху builtin {cmd} — встроенная команда Kodi (ActivateScreensaver, CEC…) install {addon} — поставить дополнение из репозитория без вопросов ping {} — ответить hello (версия, жив ли сервис) Ответы — тем же NotifyAll с sender "service.jarvis".

Константы и таблицы:
- `ADDON` = `xbmcaddon.Addon()`
- `PATH` = `ADDON.getAddonInfo('path')`
- `VERSION` = `ADDON.getAddonInfo('version')`
- `YESNO` = `10100`
- `LINGER_REPLY` = `5.0`
- `LINGER_EMPTY` = `1.2`
- `LIST_SECONDS` = `45.0`
- `TOAST_SECONDS` = `4.0`
- `ACTIVE` = `('wake', 'listen', 'think', 'speak', 'error')`
- `LEDS` = `12`
- `SIMILAR` = `{'«': '"', '»': '"', '“': '"', '”': '"', '„': '"', '‟': '"', '‘': "'", '’': "'", '‚': "'", '–': '-', '—': '-', '−': '-', '‐': '-', '…': '...', '№': 'N', '·': '…`

- `def log(msg, level=xbmc.LOGINFO)` — строка 42
  Вызовы: `log`.
- `def reply(message, data=None)` — строка 46
  Вызовы: `executeJSONRPC`, `dumps`, `log`.
- `def argb(c)` — строка 55
  Цвет светодиода (r, g, b) -> AARRGGBB для colordiffuse: яркость — в прозрачность.
- `def _plural(n, forms)` — строка 70
  Короткий шаг без отдельной подписи в исходнике.
- `def fit_font(text, chars)` — строка 78
  Текст -> только знаки, которые есть в шрифте (chars — множество символов).
- `def load_chars()` — строка 98
  Знаки шрифта подписей текущего оформления или None (шрифт оформления по умолчанию).
- `def clip(text, n)` — строка 112
  Вызовы: `join`, `split`, `rstrip`.

#### класс `Model` — строка 117

Что показывать и когда спрятать. Без Kodi: проверяется тестами.

- `def __init__(self, clock=time.monotonic)` — строка 120
  Короткий шаг без отдельной подписи в исходнике.
- `def overlay(self, d)` — строка 134
  Вызовы: `get`, `clock`, `clip`, `join`, `split`.
- `def show_list(self, d)` — строка 165
  Вызовы: `clip`, `get`, `clock`.
- `def show_toast(self, d)` — строка 170
  Вызовы: `clip`, `get`, `clock`.
- `def tick(self)` — строка 174
  Вызовы: `clock`.
- `def ring_state(self)` — строка 185
  Состояние виртуальных светодиодов — как у настоящих на колонке.
- `def visible(self)` — строка 189
  Делает: `return self.state != 'hidden' or bool(self.items) or bool(self.toast)`.
- `def props(self)` — строка 192
  Вызовы: `fit_font`.


#### класс `Overlay(xbmcgui.WindowXMLDialog)` — строка 207

- `def __init__(self, *args, **kw)` — строка 208
  Вызовы: `__init__`.
- `def onAction(self, action)` — строка 212
  окно Python в Kodi модальное: первое нажатие пульта прячет ассистента,


#### класс `Service(xbmc.Monitor)` — строка 219

- `def __init__(self)` — строка 220
  Вызовы: `__init__`, `Model`, `RLock`, `RingAnim`, `set_state`.
- `def _window(self)` — строка 233
  Вызовы: `load_chars`, `Overlay`.
- `def _on_key(self)` — строка 240
  Вызовы: `overlay`, `tick`, `_apply`.
- `def _apply(self)` — строка 247
  Вызовы: `visible`, `_window`, `props`, `ring_state`, `set_state`, `frame`, `argb`, `items`.
- `def onNotification(self, sender, method, data)` — строка 274
  Вызовы: `split`, `loads`, `handle`, `log`.
- `def handle(self, msg, d)` — строка 289
  Вызовы: `overlay`, `_apply`, `show_list`, `show_toast`, `get`, `log`, `start`, `Timer`.
- `def install(self, addon)` — строка 317
  Дополнение из репозитория: InstallAddon спрашивает «установить?» — отвечаем «да».
- `def dismiss_disabled_prompt(self)` — строка 338
  Первый запуск Kodi спрашивает про каждое новое дополнение «Включить?». Без пульта вопрос висит вечно, а «да» у чужих ещё и открывает их настройки. Своим отвечаем «да», остальным «нет»: нужные (inputstream.adaptive для YouTube) колонка включает сама, без вопросов.
- `def run(self)` — строка 357
  Вызовы: `log`, `reply`, `monotonic`, `waitForAbort`, `tick`, `_apply`, `dismiss_disabled_prompt`, `close`.


## Инструменты

Стенды рядом с пакетом: направление AC108 и генерация картинок телевизора.

### `tools/ac108_dir.py`

Строк: 208.

Направление на AC108 и сектор из 2–3 светодиодов. Без колонки и без numpy. Плата отдаёт S32_LE, 4 канала, 8–48 кГц. Младшие 12 бит всегда нули (данные в старших 20). В расчёт берутся старшие 16 бит, как S16.

Константы и таблицы:
- `RATE` = `48000`
- `SPEED` = `343.0`
- `HALF` = `0.058298 / 2.0`
- `POS` = `((HALF, HALF), (-HALF, HALF), (-HALF, -HALF), (HALF, -HALF))`
- `CYAN` = `(0, 190, 255)`

- `def record(path, seconds)` — строка 27
  Вызовы: `check_call`.
- `def load_s16(path)` — строка 34
  Вызовы: `getnchannels`, `getsampwidth`, `SystemExit`, `readframes`, `getnframes`, `unpack`.
- `def levels(ch)` — строка 46
  Вызовы: `sqrt`, `log10`, `append`.
- `def delay(a, b, max_lag=12)` — строка 56
  Задержка a относительно b. a[n] ≈ b[n − lag].
- `def azimuth(delays)` — строка 84
  Вызовы: `append`, `hypot`, `atan2`.
- `def sector(azimuth_rad, n=12)` — строка 114
  Вызовы: `floor`, `scale`.
- `def scale(color, k)` — строка 134
  Короткий шаг без отдельной подписи в исходнике.
- `def show(pixels, brightness=16)` — строка 139
  Вызовы: `exists`, `write`, `close`.
- `def spin(turns=3, step_s=0.11)` — строка 156
  Один огонёк по кругу, по часовой, чтобы было видно, что кольцо живо.
- `def main()` — строка 170
  Вызовы: `spin`, `record`, `load_s16`, `levels`, `append`, `index`, `delay`, `join`.

### `tools/make_tv_assets.py`

Строк: 401.

Графика ТВ-режима: логотип загрузки, заставка Kodi, оверлей ассистента, цифры часов и встроенные пейзажи. Запуск из корня пакета: python3 tools/make_tv_assets.py Нужны numpy и Pillow (с libraqm — для моноширинных цифр). Готовые файлы уже лежат в пакете; скрипт нужен только чтобы поменять картинки.

Константы и таблицы:
- `ROOT` = `Path(__file__).resolve().parent.parent / 'speaker' / 'install' / 'tv'`
- `KODI` = `ROOT / 'kodi'`
- `SVC` = `KODI / 'addons' / 'service.jarvis'`
- `SAV` = `KODI / 'addons' / 'screensaver.jarvis'`
- `PLY` = `ROOT / 'plymouth' / 'jarvis'`
- `FONT_DIRS` = `['/usr/share/fonts/opentype/inter', '/usr/share/fonts/truetype/inter']`
- `CYAN` = `(63, 208, 255)`
- `NAVY` = `(13, 27, 42)`
- `PALETTES` = `[{'name': 'Рассвет в горах', 'sky': ['#2b2f5c', '#c86b85', '#f6b58c'], 'sun': ('#ffe2b8', 0.62, 0.7, 0.05), 'far': '#a8789b', 'near': '#1d1b33', 'haze': '#f2b3…`

- `def font(name, size)` — строка 30
  Вызовы: `Path`, `exists`, `truetype`, `exit`.
- `def out(path, img, **kw)` — строка 38
  Вызовы: `mkdir`, `save`, `relative_to`, `stat`.
- `def glow(img, radius, gain=1.0)` — строка 45
  Свечение: размытая копия под оригиналом (RGBA).
- `def mark(size, ring=CYAN, bars=(255, 255, 255))` — строка 57
  Знак: голубое кольцо (как кольцо светодиодов колонки) и три полоски голоса — тот же рисунок, что значок панели сервера.
- `def wordmark(height, color=(235, 244, 250))` — строка 78
  Вызовы: `font`, `getbbox`, `new`, `Draw`, `text`, `crop`.
- `def logo(height)` — строка 95
  Знак над надписью; height — высота всего логотипа.
- `def boot_assets()` — строка 108
  Вызовы: `logo`, `out`, `new`, `Draw`, `ellipse`, `filter`, `GaussianBlur`, `alpha_composite`.
- `def overlay_assets()` — строка 126
  Вызовы: `new`, `hypot`, `clip`, `zeros`, `astype`, `out`, `fromarray`, `Draw`.
- `def clock_assets()` — строка 194
  Вызовы: `font`, `getbbox`, `getmetrics`, `new`, `Draw`, `textlength`, `text`, `out`.
- `def ridge(w, rough, seed, base, amp)` — строка 239
  Линия хребта: смещение средней точки (1D-фрактал).
- `def lerp(a, b, t)` — строка 259
  Делает: `return tuple((a[i] + (b[i] - a[i]) * t for i in range(3)))`.
- `def hexc(h)` — строка 263
  Вызовы: `lstrip`.
- `def landscape(p, W=1920, H=1080, seed=0)` — строка 288
  Вызовы: `Random`, `linspace`, `hexc`, `zeros`, `where`, `clip`, `get`, `randrange`.
- `def landscapes()` — строка 376
  Вызовы: `mkdir`, `landscape`, `out`, `write_text`, `dumps`, `items`.

### `tools/ac108_follow.c`

Непрерывное направление с AC108 и сектор на кольце APA102.

- `now_s()` — Монотонные секунды для цикла.
- `pga_apply()` — Поставить общую PGA через amixer.
- `block_peak()` — Пик блока из четырёх каналов. Данные AC108 — в старших 20 битах.
- `on_stop()` — Остановить цикл по сигналу.
- `wrap()` — Индекс светодиода по кругу.
- `leds_write()` — Кадр в SPI APA102.
- `leds_off()` — Погасить кольцо.
- `spin_once()` — Один огонёк по кругу, проверка, что кольцо живо.
- `sector()` — Два или три светодиода в сторону азимута.
- `fft()` — БПФ для GCC-PHAT.
- `fft_real()` — Спектр одного канала.
- `phat_add()` — Накопить PHAT пары каналов.
- `delay_from_acc()` — Дробная задержка по накопленному пику.
- `acc_clear()` — Сбросить накопитель корреляции.
- `fft_ok()` — Проверить, что длина блока — степень двойки и план готов.
- `azimuth()` — Азимут по задержкам квадрата микрофонов. Та же геометрия, что в audio/array.py.
- `rms_of()` — RMS канала.
- `main()` — Пишет AC108, считает направление, рисует сектор и двигает PGA по пику.

## Тесты

Проверки без железа: подменяются arecord, aplay, I2C, Kodi и нейросеть.

### `tests/test_agc.py`

Строк: 275.

PGA: общий шаг по пику любого канала около −6 dBFS и возврат +1 дБ / 5 с.

Константы и таблицы:
- `HERE` = `Path(__file__).resolve().parent`
- `CURVE` = `{'floor_quiet': -95, 'floor_loud': -70, 'pga_quiet': 31, 'pga_loud': 18}`


#### класс `Clock` — строка 21

- `def __init__(self)` — строка 22
  Делает: `self.t = 1000.0`.
- `def __call__(self)` — строка 25
  Делает: `return self.t`.

- `def make(pga=12, gain=0.0, curve=True)` — строка 29
  Вызовы: `mkdtemp`, `FakeAmixer`, `AudioIn`, `MicControl`, `apply`, `Clock`, `AutoGain`, `set_curve`.
- `def frame(level_db, peak_db=None, n=640, seed=0)` — строка 44
  Вызовы: `default_rng`, `normal`, `sqrt`, `mean`, `astype`, `clip`, `tobytes`.
- `def pga(ctl)` — строка 54
  Делает: `return ctl.levels()['pga']`.
- `def soak(g, ctl, clk, seconds, pre_db, peak_db=None)` — строка 58
  Вызовы: `pga`, `frame`, `observe`.
- `def walk(g, ctl, clk, seconds, pre_db)` — строка 68
  Секунда звука и один шаг кривой. seconds — сколько таких шагов.
- `def test_quiet_returns_toward_work_one_db_every_five_seconds_and_leaves_digital()` — строка 79
  Пик снижает общую PGA. В тишине она возвращается к рабочей точке, цифру не двигая.
- `def test_ordinary_level_does_not_move_pga_and_return_stops_at_work()` — строка 99
  Вызовы: `make`, `soak`, `walk`, `pga`, `step`.
- `def test_peak_lowers_pga_while_the_speaker_plays_and_does_not_touch_gain()` — строка 113
  Вызовы: `make`, `soak`, `pga`, `levels`, `approx`.
- `def test_clip_cuts_immediately_until_it_stops_and_blocks_the_rise()` — строка 123
  Вызовы: `make`, `soak`, `pga`, `step`.
- `def test_no_curve_keeps_pga_but_clip_still_cuts()` — строка 139
  Вызовы: `make`, `soak`, `walk`, `pga`.
- `def test_saved_flag_off_does_not_stop_the_peak_cut()` — строка 148
  Вызовы: `make`, `apply`, `soak`, `pga`, `levels`, `approx`.
- `def test_floor_stays_put_when_the_pcm_moves_more_than_the_label()` — строка 157
  Подпись регулятора — 1 дБ, отсчёт АЦП — 2 дБ. Фон после нескольких шагов на месте.
- `def test_floor_stays_put_when_pga_changes_mid_window()` — строка 186
  Вызовы: `make`, `soak`, `apply`, `stats`, `approx`.
- `def test_snr_is_recent_level_minus_floor()` — строка 194
  Вызовы: `make`, `soak`, `stats`, `approx`, `describe`.
- `def test_no_pga_board_does_not_move_digital_on_clip()` — строка 205
  Вызовы: `AudioIn`, `MicControl`, `mkdtemp`, `apply`, `Clock`, `AutoGain`, `set_curve`, `soak`.
- `def test_target_is_linear_between_anchors()` — строка 219
  Вызовы: `make`, `levels`, `target_db`, `approx`.
- `def test_audio_in_feeds_agc_raw_peak_before_digital_gain()` — строка 227
  Вызовы: `AudioIn`, `append`, `frame`, `_deliver`, `log10`.
- `def _level(b)` — строка 238
  Вызовы: `astype`, `frombuffer`, `log10`, `mean`.
- `def test_step_is_compensated_and_fades_smoothly()` — строка 243
  Поправка AudioIn сама по себе ещё умеет гасить скачок. PGA её больше не вызывает.
- `def test_ramp_for_analog_step_and_soft_limit()` — строка 265
  Вызовы: `AudioIn`, `compensate`, `_comp_next`, `tobytes`, `astype`, `sin`, `arange`, `frombuffer`.

### `tests/test_array.py`

Строк: 195.

Четыре канала AC108: задержка, луч, общий PGA, дециматор, нормализация, подтверждение.

Константы и таблицы:
- `HERE` = `Path(__file__).resolve().parent`

- `def test_fractional_delay_at_48k_is_recovered()` — строка 24
  Вызовы: `default_rng`, `normal`, `array`, `stack`, `fractional_shift`, `estimate_delays`, `approx`, `gcc_phat_delay`.
- `def test_raw_sum_nulls_where_the_beam_does_not()` — строка 38
  Вызовы: `positions_from`, `arrival_delays`, `arange`, `astype`, `stack`, `sin`, `band_energy`, `mean`.
- `def test_same_decimator_keeps_mutual_delay()` — строка 51
  Вызовы: `default_rng`, `normal`, `fractional_shift`, `stack`, `LinearPhaseDecimator`, `feed`, `concatenate`, `gcc_phat_delay`.
- `def test_normalization_is_after_16k_and_does_not_shift()` — строка 67
  Вызовы: `ArrayFront`, `default_rng`, `tobytes`, `astype`, `normal`, `process`, `frombuffer`, `fractional_shift`.
- `def test_confirmation_shifts_are_milliseconds_and_do_not_block_the_phrase()` — строка 89
  Вызовы: `shift_samples`, `model_window_samples`, `CommandCapture`, `start`, `zeros`, `confirm_pcm`, `finish`, `push`.
- `def test_turn_level_is_before_norm_and_rate_stays_16000()` — строка 116
  Вызовы: `_app`, `tobytes`, `astype`, `full`, `append`, `_start_turn`, `approx`, `_cancel_all_timers`.
- `def test_phrase_keeps_arriving_until_confirmation_finishes()` — строка 135
  Вызовы: `_app`, `Arr`, `_on_frame`, `approx`, `_cancel_all_timers`.
- `def test_azimuth_recovers_the_look_direction()` — строка 170
  Вызовы: `positions_from`, `radians`, `arrival_delays`, `azimuth_of`, `degrees`.
- `def test_listen_sector_points_up_right_and_between()` — строка 181
  Вызовы: `listen_sector`, `lit`, `radians`.

### `tests/test_bootanim.py`

Строк: 87.

Анимация загрузки: тот же кадр, что у Ring, и передача кольца по файлу claim.

Константы и таблицы:
- `HERE` = `os.path.dirname(os.path.abspath(__file__))`
- `SPEAKER` = `os.path.join(HERE, '..', 'speaker')`
- `BOOTANIM` = `os.path.join(SPEAKER, 'jarvis_speaker', 'bootanim.py')`


#### класс `_Out` — строка 16

- `def __init__(self)` — строка 17
  Делает: `self.frames = []`.
- `def write(self, px)` — строка 20
  Вызовы: `append`.

- `def test_frame_matches_ring_phase()` — строка 24
  Вызовы: `Ring`, `monotonic`, `time`, `_boot`, `boot_frame`.
- `def test_claim_handoff(tmp_path)` — строка 37
  Вызовы: `mkdir`, `_Out`, `Thread`, `setdefault`, `run`, `start`, `sleep`, `monotonic`.
- `def test_no_bootanim_is_instant(tmp_path)` — строка 55
  Вызовы: `monotonic`, `take_over_from_bootanim`.
- `def test_timeout_fades_out(tmp_path)` — строка 61
  Вызовы: `mkdir`, `_Out`, `run`.
- `def test_script_runs_standalone(tmp_path)` — строка 69
  Запуск как у службы: python3 -I путь/bootanim.py, без пакета в sys.path.
- `def test_disabled_in_config(tmp_path)` — строка 80
  Вызовы: `write_text`, `load_settings`.

### `tests/test_debug.py`

Строк: 197.

Отладка: уровни и фон, усиление, подстановка записи, поправка порога на шум, записи (clips) и монитор. Запуск: python3 tests/test_debug.py

Константы и таблицы:
- `HERE` = `Path(__file__).resolve().parent`

- `def tone(amp, n=640, freq=440)` — строка 34
  Делает: `return array.array('h', [int(amp * math.sin(2 * math.pi * freq * i / 16000)) for i in range(n)]).tobytes()`.
- `def test_frame_db()` — строка 38
  Вызовы: `frame_db`, `tone`.
- `def test_gain_and_clipping()` — строка 45
  Вызовы: `tone`, `apply_gain`, `frame_db`, `array`.
- `def test_noise_floor_ignores_speech_bursts_and_own_voice()` — строка 53
  Вызовы: `NoiseMeter`, `tone`, `add`, `frame_db`.
- `def test_read_wav_resamples_and_mixes()` — строка 70
  Вызовы: `BytesIO`, `setnchannels`, `setsampwidth`, `setframerate`, `writeframes`, `tobytes`, `array`, `seek`.
- `def test_injection_replaces_mic_then_returns()` — строка 82
  Вызовы: `AudioIn`, `append`, `inject`, `tone`, `_deliver`, `count`, `injecting`, `frame_db`.
- `def test_adaptive_threshold()` — строка 97
  Вызовы: `OpenWakeWordDetector`, `_update_delta`, `threshold`.
- `def test_clip_store_modes_trim_and_paths()` — строка 116
  Вызовы: `TemporaryDirectory`, `ClipStore`, `Path`, `add_frame`, `tone`, `on_event`, `getnframes`, `path`.
- `def test_monitor_requires_key_and_serves_clips()` — строка 136
  Вызовы: `TemporaryDirectory`, `ClipStore`, `Path`, `add_frame`, `tone`, `save`, `Monitor`, `start`.

### `tests/test_dialog.py`

Строк: 163.

Колонка 0.6.0: продолжение разговора и данные для выбора колонки.

Константы и таблицы:
- `HERE` = `os.path.dirname(os.path.abspath(__file__))`


#### класс `FakeLink` — строка 15

- `def __init__(self)` — строка 16
  Делает: `self.json, self.binary = ([], 0)`.
- `def send_json(self, t, **f)` — строка 19
  Вызовы: `append`.
- `def send_binary(self, b)` — строка 22
  Короткий шаг без отдельной подписи в исходнике.
- `def stop(self)` — строка 25
  Короткий шаг без отдельной подписи в исходнике.

- `def make(**dialog)` — строка 29
  Вызовы: `load_config`, `update`, `App`, `FakeLink`.
- `def starts(app)` — строка 41
  Делает: `return [m for m in app.link.json if m['t'] == 'turn_start']`.
- `def answer(app, follow_up)` — строка 45
  Реплика по кодовому слову → ответ сервера → колонка доиграла.
- `def test_turn_start_carries_wake_quality()` — строка 61
  Вызовы: `make`, `append`, `_start_turn`, `starts`.
- `def test_follow_up_starts_turn_without_wake_word()` — строка 73
  Вызовы: `make`, `answer`, `sleep`, `starts`, `_on_json`.
- `def test_no_follow_up_without_flag_or_when_disabled()` — строка 90
  Вызовы: `make`, `answer`, `sleep`, `starts`.
- `def test_follow_up_cancelled_by_link_loss()` — строка 101
  Вызовы: `make`, `answer`, `_on_link_state`, `sleep`, `starts`.
- `def test_wake_word_stops_alarm_loud_noise_does_not()` — строка 109
  Звонок таймера обрывает кодовое слово. Громкий шум — нет.
- `def test_wake_level_subtracts_mic_gain()` — строка 126
  Кадр уже после усилителей. В журнал уходит уровень без них, как утром: −80…−50.
- `def test_other_speaker_answers()` — строка 150
  Вызовы: `make`, `_start_turn`, `_on_json`.

### `tests/test_echo.py`

Строк: 369.

Колонка 0.13.0: адаптивное эхоподавление на модели комнаты (без железа). Модель: колонка пишет звук в aplay кусками по 20 мс (первые 200 мс — сразу, дальше в темпе вывода), динамик начинает звучать через play_ms, звук доходит до микрофона через импульсную характеристику комнаты (прямой путь + затухающий хвост), к нему добавляется речь человека и шум. Кадры микрофона по 40 мс приходят с дрожанием до 5 мс. Запуск: python3 tests/test_echo.py

Константы и таблицы:
- `HERE` = `Path(__file__).resolve().parent`

- `def music(sec, seed=0, rate=R48)` — строка 25
  Широкополосный «музыкальный» сигнал: окрашенный шум с огибающей долей 2 Гц.
- `def speech(sec, seed=1, rate=R16, amp=0.08)` — строка 35
  Вызовы: `default_rng`, `clip`, `sin`, `arange`, `convolve`, `standard_normal`, `astype`.
- `def room_ir(ms=150, seed=3, coupling_db=-6.0, direct=16)` — строка 43
  Вызовы: `default_rng`, `standard_normal`, `exp`, `arange`, `sqrt`, `astype`.
- `def down(x48)` — строка 53
  Вызовы: `astype`, `resample_poly`.

#### класс `Sim` — строка 58

Колонка + комната. streams: [(t_start, сигнал 48 кГц, play_ms)].

- `def __init__(self, seconds, streams, h, near=None, noise_db=-70, drift_ppm=0.0, cfg=None, state_dir=None, nl=None)` — строка 61
  Вызовы: `EchoCanceller`, `zeros`, `astype`, `clip`, `append`, `tobytes`, `down`, `resample`.
- `def run(self, until=None, on_frame=None)` — строка 91
  Вызовы: `default_rng`, `uniform`, `tap`, `tobytes`, `astype`, `clip`, `process`, `frombuffer`.
- `def erle(self, t0, t1)` — строка 111
  Подавление эха, дБ, на отрезке без речи (выход задержан на 20 мс).

- `def lag_ms(ec)` — строка 119
  Делает: `return None if ec.tracker.lag is None else ec.tracker.lag / R16 * 1000`.
- `def test_downsampler_continuous_and_delay()` — строка 123
  Вызовы: `music`, `feed`, `Downsampler`, `concatenate`, `allclose`, `arange`, `astype`, `sin`.
- `def test_gcc_phat_finds_delay()` — строка 146
  Вызовы: `default_rng`, `astype`, `standard_normal`, `zeros_like`, `gcc_phat`.
- `def test_jack_music_converges_and_passes_silence()` — строка 159
  Вызовы: `room_ir`, `run`, `Sim`, `music`, `erle`, `describe`.
- `def test_double_talk_keeps_near_speech()` — строка 173
  Человек говорит поверх музыки: речь не должна пропасть, фильтр — разойтись.
- `def test_hdmi_long_delay_drift_and_new_stream_jump()` — строка 191
  ТВ/саундбар: 300 мс задержки и хвост 250 мс, дрейф 40 ppm; новый поток — другая задержка буфера: найти за ~1 с, фильтр не переучивать.
- `def test_calibration_measures_path_and_inits_filter()` — строка 207
  Вызовы: `room_ir`, `TemporaryDirectory`, `Sim`, `FakeOut`, `run`, `calibrate`, `exists`, `Path`.
- `def test_calibration_detects_distortion()` — строка 268
  Вызовы: `room_ir`, `tanh`, `Sim`, `describe`, `join`, `advise`, `default_rng`, `astype`.
- `def test_disabled_and_reset()` — строка 286
  Вызовы: `room_ir`, `run`, `Sim`, `music`, `erle`, `configure`, `reset`.
- `def test_delay_measured_in_background_thread()` — строка 296
  На колонке замер задержки идёт в своём потоке и применяется под замком.
- `def test_cpu_budget()` — строка 312
  Кадр 40 мс должен обрабатываться много быстрее реального времени (на Pi 4 ~в 6 раз медленнее, чем здесь).
- `def test_app_wiring_settings_and_calibration_report()` — строка 331
  Колонка целиком (имитация): отвод вывода наполняет опорный, настройки с сервера сохраняются, подстройка без эха в микрофоне честно говорит, что не слышит.

### `tests/test_fade.py`

Строк: 126.

Затухание по «стопу» (колонка 0.10.5) через настоящий путь вывода: поддельный aplay читает канал в темпе звуковой карты с буфером -B и пишет, что «прозвучало».

Константы и таблицы:
- `HERE` = `os.path.dirname(os.path.abspath(__file__))`
- `FAKE` = `textwrap.dedent(' #!{py}\n import sys, time, os\n a = sys.argv[1:]\n rate = int(a[a.index("-r") + 1]); ch = int(a[a.index("-c") + 1])\n width = 4 if a[a.index(…`

- `def _fake_aplay(tmp)` — строка 47
  Вызовы: `join`, `makedirs`, `write`, `chmod`, `stat`.
- `def test_fade_out_shape()` — строка 60
  Вызовы: `tobytes`, `full`, `reshape`, `frombuffer`, `fade_out`, `diff`.
- `def test_abort_fades_half_second_through_aplay()` — строка 69
  Вызовы: `mkdtemp`, `_fake_aplay`, `AudioOut`, `start`, `astype`, `sin`, `arange`, `tobytes`.
- `def test_next_stream_waits_for_fade_then_plays()` — строка 99
  Вызовы: `mkdtemp`, `_fake_aplay`, `AudioOut`, `start`, `write`, `tobytes`, `full`, `sleep`.
- `def test_output_caps_jack_and_limits()` — строка 122
  Вызовы: `output_caps`, `parse_hw_params`.

### `tests/test_feedback.py`

Строк: 63.

Колонка 0.11.1: обратная связь кодового слова для панели сервера.

Константы и таблицы:
- `HERE` = `Path(__file__).resolve().parent`

- `def feeds(sent, name='wake_feed')` — строка 15
  Делает: `return [kw['data'] for t, kw in sent if t == 'event' and kw.get('name') == name]`.
- `def test_short_streak_and_near_reported()` — строка 19
  Вызовы: `make_det`, `add_listener`, `append`, `feed_steps`, `next`.
- `def test_app_reports_fire_gate_and_scores_when_watched()` — строка 30
  Вызовы: `_app`, `_fire`, `ClipDetector`, `_clip`, `rustle`, `feeds`, `_on_json`, `make_det`.
- `def test_info_says_why_not_listening()` — строка 56
  Вызовы: `_app`, `_on_json`, `write`, `_feed_info`, `stop`.

### `tests/test_hwvolume.py`

Строк: 196.

Колонка 0.12.0: системная громкость платы — регулятор ALSA карты вывода. Запуск: python3 tests/test_hwvolume.py

Константы и таблицы:
- `HERE` = `Path(__file__).resolve().parent`
- `JACK` = `"numid=2,iface=MIXER,name='PCM Playback Switch'\n ; type=BOOLEAN,access=rw------,values=1\n : values=off\nnumid=1,iface=MIXER,name='PCM Playback Volume'\n ; ty…`
- `WM8960` = `"numid=1,iface=MIXER,name='Capture Volume'\n ; type=INTEGER,access=rw---R--,values=2,min=0,max=63,step=0\n : values=39,39\n | dBscale-min=-17.25dB,step=0.75dB,…`
- `USB_NODB` = `"numid=3,iface=MIXER,name='PCM Playback Volume'\n ; type=INTEGER,access=rw---R--,values=2,min=0,max=100,step=0\n : values=80,80\n"`


#### класс `FakeAmixer` — строка 60

amixer с одной картой: contents и cset numid=N меняют значения в тексте.

- `def __init__(self, text)` — строка 63
  Короткий шаг без отдельной подписи в исходнике.
- `def __call__(self, args)` — строка 67
  Вызовы: `append`, `split`, `sub`, `group`, `OSError`.
- `def value(self, numid)` — строка 79
  Вызовы: `search`, `group`.

- `def test_pick_control()` — строка 84
  Вызовы: `pick_control`, `parse_contents`.
- `def test_jack_split_and_unmute()` — строка 91
  Вызовы: `FakeAmixer`, `HwVolume`, `apply`, `value`.
- `def test_reply_level_does_not_add_headroom()` — строка 112
  Ответ просит готовые децибелы. Запас +6 дБ оставил бы ручку громче цели.
- `def test_wm8960_steps_and_ceiling()` — строка 123
  Вызовы: `FakeAmixer`, `HwVolume`, `split`, `set_ceiling`, `apply`, `value`.
- `def test_software_fallbacks()` — строка 136
  Вызовы: `HwVolume`, `FakeAmixer`, `apply`, `describe`.
- `def test_volume_uses_hw_and_keeps_total()` — строка 149
  Вызовы: `FakeAmixer`, `TemporaryDirectory`, `Path`, `Volume`, `attach_hw`, `HwVolume`, `gain`, `total_db`.
- `def test_failed_cset_falls_back_to_software()` — строка 172
  Вызовы: `FakeAmixer`, `HwVolume`, `apply`.
- `def test_split_text()` — строка 186
  Вызовы: `HwVolume`, `FakeAmixer`, `split_text`.

### `tests/test_lanroute.py`

Строк: 75.

Маршрут подсети через роутер: без зашитого адреса сервера и без зашитой сети.

Константы и таблицы:
- `SCRIPT` = `Path(__file__).resolve().parents[1] / 'speaker' / 'install' / 'lan-via-router.sh'`
- `DIRECT` = `'default via 192.168.1.1 dev wlan0 proto dhcp src 192.168.1.110 metric 600\n192.168.1.0/24 dev wlan0 proto kernel scope link src 192.168.1.110 metric 600\n10.0…`
- `ALREADY` = `DIRECT + '192.168.1.0/24 via 192.168.1.1 dev wlan0 metric 50 onlink\n'`
- `NO_DEFAULT` = `'192.168.1.0/24 dev wlan0 proto kernel scope link src 192.168.1.110 metric 600\n'`

- `def shell()` — строка 12
  Вызовы: `which`, `Path`, `exists`, `skip`.
- `def run(tmp_path, routes)` — строка 32
  Вызовы: `write_text`, `as_posix`, `chmod`, `run`, `shell`, `exists`, `read_text`.
- `def test_route_follows_current_gateway_not_a_fixed_address(tmp_path)` — строка 56
  Вызовы: `run`.
- `def test_already_routed_via_gateway_is_left_alone(tmp_path)` — строка 64
  Вызовы: `run`, `strip`.
- `def test_no_default_gateway_does_nothing(tmp_path)` — строка 71
  Вызовы: `run`, `strip`.

### `tests/test_listen.py`

Строк: 269.

Колонка 0.11.0: проверка «это голос», «слушаю» только после подтверждения сервером, строже после ложных, музыка тише на время проверки, перебивание громким голосом.

Константы и таблицы:
- `HERE` = `Path(__file__).resolve().parent`
- `SR` = `16000`
- `RNG` = `np.random.default_rng(7)`

- `def _clip(sig, total=2.0)` — строка 24
  Вызовы: `astype`, `standard_normal`, `clip`.
- `def voice(sec=0.6, f0=140.0, amp=6000)` — строка 31
  Вызовы: `arange`, `cumsum`, `sin`, `hanning`.
- `def rustle(sec=0.6, amp=6000)` — строка 37
  Делает: `return RNG.standard_normal(int(SR * sec)) * amp * np.hanning(int(SR * sec))`.
- `def knock()` — строка 41
  Вызовы: `zeros`, `standard_normal`, `exp`, `arange`.
- `def test_gate_voice_passes_noise_and_knock_do_not()` — строка 49
  Вызовы: `analyze`, `_clip`, `voice`, `rustle`, `knock`.

#### класс `ClipDetector(FakeDetector)` — строка 60

- `def __init__(self, tail)` — строка 63
  Вызовы: `__init__`.

- `def _app(listen=None)` — строка 68
  Вызовы: `load_config`, `App`, `append`, `FakeDetector`, `update`, `_apply_config`.
- `def _fire(a, det=None)` — строка 88
  Вызовы: `FakeDetector`, `_on_frame`.
- `def starts(sent)` — строка 94
  Делает: `return [kw for t, kw in sent if t == 'turn_start']`.
- `def test_app_drops_fire_without_voice()` — строка 98
  Вызовы: `_app`, `_fire`, `ClipDetector`, `_clip`, `rustle`, `starts`, `voice`, `_cancel_all_timers`.
- `def test_legacy_server_shows_wake_at_once()` — строка 109
  Вызовы: `_app`, `_fire`, `starts`, `_cancel_all_timers`.
- `def test_nothing_visible_until_wake_ok()` — строка 116
  Вызовы: `_app`, `_fire`, `starts`, `_on_frame`, `_on_json`, `_cancel_all_timers`.
- `def test_phrase_ends_before_confirmation()` — строка 130
  Вызовы: `_app`, `_fire`, `_on_json`, `_cancel_all_timers`.
- `def test_rejected_wake_is_invisible_and_raises_threshold()` — строка 141
  Вызовы: `_app`, `_fire`, `value`, `_on_json`.
- `def test_music_only_ducks_while_checking()` — строка 151
  Вызовы: `_app`, `_media`, `_fire`, `is_busy`, `_on_json`, `_cancel_all_timers`.
- `def test_server_strictness_reaches_detector()` — строка 162
  Вызовы: `_app`, `make_det`, `_hook_detector`, `threshold`, `need_steps`, `_apply_config`, `reject`.
- `def test_penalty_decays_and_caps()` — строка 175
  Вызовы: `RejectPenalty`, `reject`, `value`.
- `def test_barge_detector_loud_vs_room_talk()` — строка 189
  Вызовы: `BargeDetector`, `feed`, `append`, `index`.
- `def test_barge_needs_more_when_assistant_is_loud()` — строка 211
  Вызовы: `BargeDetector`, `feed`.
- `def _speaking(listen)` — строка 223
  Вызовы: `_app`, `_fire`, `get`, `_on_json`, `write`.
- `def _talk(a, db, n, out_db=-20.0)` — строка 235
  Вызовы: `_on_frame`.
- `def test_wake_word_interrupts_answer_loud_talk_does_not()` — строка 242
  Вызовы: `_speaking`, `is_busy`, `_talk`, `starts`, `_fire`, `_cancel_all_timers`.
- `def test_no_barge_with_old_server()` — строка 255
  Вызовы: `_speaking`, `_talk`, `starts`, `is_busy`, `_cancel_all_timers`, `stop`.

### `tests/test_meteo.py`

Строк: 261.

Метеостанция колонки: драйверы датчиков, калибровка, очередь, отправка.

Константы и таблицы:
- `HERE` = `os.path.dirname(os.path.abspath(__file__))`

- `def sw(v)` — строка 17
  Слово Sensirion с CRC.

#### класс `FakeDev` — строка 23

Устройство I2C: на записанную команду отвечает заготовленными байтами.

- `def __init__(self, addr, answers)` — строка 26
  Короткий шаг без отдельной подписи в исходнике.
- `def write(self, data)` — строка 30
  Вызовы: `append`, `get`, `callable`, `ans`.
- `def read(self, n)` — строка 37
  Вызовы: `OSError`.
- `def close(self)` — строка 43
  Короткий шаг без отдельной подписи в исходнике.

- `def test_crc_sensirion()` — строка 47
  Вызовы: `crc8`.
- `def test_sht40_reads_and_checks_crc()` — строка 51
  Вызовы: `FakeDev`, `sw`, `SHT40`, `start`, `read`.
- `def test_scd40_periodic_pressure_frc_asc(monkeypatch)` — строка 68
  Вызовы: `FakeDev`, `sw`, `SCD4x`, `start`, `read`, `set_pressure`, `forced_recalibration`, `set_asc`.
- `def test_bmp280_datasheet_example()` — строка 98
  пример из документации Bosch BMP280 (раздел 8.1)
- `def test_calibration_limits_and_apply()` — строка 114
  Вызовы: `clean_calib`, `apply_calib`.
- `def test_outbox_survives_restart_and_compacts()` — строка 121
  Вызовы: `Path`, `mkdtemp`, `Outbox`, `add`, `pending`, `ack`, `write`, `read_text`.
- `def test_outbox_overflow_drops_oldest()` — строка 142
  Вызовы: `Outbox`, `Path`, `mkdtemp`, `add`, `pending`.
- `def test_sender_waits_for_server_and_ack()` — строка 149
  Вызовы: `Outbox`, `Path`, `mkdtemp`, `add`, `Sender`, `append`, `flush`, `server_ready`.
- `def test_station_simulated_end_to_end()` — строка 172
  Вызовы: `mkdtemp`, `Station`, `apply`, `loads`, `read_text`, `Path`, `start`, `time`.
- `def test_station_without_i2c_reports_error(monkeypatch)` — строка 196
  Вызовы: `Station`, `mkdtemp`, `_detect`.
- `def test_stub_params()` — строка 211
  Вызовы: `stub_params`.
- `def test_stub_fluctuates_but_stays_near_base()` — строка 218
  Вызовы: `SimSensor`, `append`, `read`.
- `def test_station_stub_without_i2c()` — строка 237
  Вызовы: `mkdtemp`, `Station`, `start`, `time`, `sleep`, `stop`, `join`, `describe`.
- `def test_station_partial_stub_without_i2c_keeps_stub_and_reports()` — строка 256
  Вызовы: `Station`, `mkdtemp`, `_detect`.

### `tests/test_mic.py`

Строк: 256.

Колонка 0.7.1: каналы AC108 и чувствительность микрофонов. Запуск: python3 -m pytest tests/test_mic.py

Константы и таблицы:
- `HERE` = `Path(__file__).resolve().parent`
- `AC108` = `"numid=1,iface=MIXER,name='ADC1 PGA gain'\n ; type=INTEGER,access=rw---R--,values=1,min=0,max=31,step=0\n : values=0\n | dBscale-min=0.00dB,step=1.00dB,mute=0\…`


#### класс `FakeAmixer` — строка 63

- `def __init__(self, text=AC108)` — строка 64
  Вызовы: `parse_contents`.
- `def __call__(self, args)` — строка 69
  Вызовы: `append`, `values`, `join`, `split`, `index`, `OSError`.

- `def pcm(chs, n=640)` — строка 86
  chs: список функций i -> отсчёт; кадр с чередованием каналов.
- `def rms_db(b)` — строка 92
  Вызовы: `array`, `log10`.
- `def test_parse_and_stages()` — строка 98
  Вызовы: `parse_contents`, `AlsaMixer`, `FakeAmixer`, `describe`, `from_db`, `to_db`.
- `def test_set_db_all_channels_and_clamp()` — строка 108
  Вызовы: `FakeAmixer`, `AlsaMixer`, `set_db`.
- `def test_usb_mic_capture_volume_is_pga()` — строка 118
  Вызовы: `AlsaMixer`, `describe`.
- `def test_card_of()` — строка 129
  Вызовы: `card_of`.
- `def _mix_both(chs, mix='mean', frames=40)` — строка 135
  Сводим одинаково с numpy и без (колонка без numpy).
- `def test_mean_keeps_voice_and_lowers_independent_noise()` — строка 152
  Вызовы: `Random`, `sin`, `voice`, `gauss`, `_mix_both`, `pcm`, `array`, `rms_db`.
- `def test_dead_channel_dropped_and_single_channel()` — строка 169
  Вызовы: `sin`, `_mix_both`, `rms_db`, `pcm`, `set_mix`, `ChannelMixer`.
- `def test_mic_control_apply_persist_restore()` — строка 184
  Вызовы: `TemporaryDirectory`, `FakeAmixer`, `AudioIn`, `MicControl`, `apply`, `loads`, `read_text`, `Path`.
- `def test_audio_in_falls_back_to_one_channel(tmp_path, monkeypatch)` — строка 207
  Плата не отдаёт 4 канала: arecord с -c 4 пустой, с -c 1 пишет моно 16 кГц.
- `def test_mixer_appears_later_after_boot()` — строка 239
  Драйвер платы поднялся позже службы: регуляторы находятся при следующем обращении.

### `tests/test_party_sync.py`

Строк: 65.

Колонка 0.13.6: общий старт, подравнивание темпа, вспышка кольца.

Константы и таблицы:
- `HERE` = `os.path.dirname(os.path.abspath(__file__))`

- `def test_stretch_slows_down_when_ratio_above_one()` — строка 13
  Вызовы: `stretch_pcm`.
- `def test_hold_until_release_and_nudge()` — строка 23
  Вызовы: `AudioOut`, `start`, `write`, `sleep`, `song_s`, `nudge`, `release`, `stop`.
- `def test_dance_flash_rises_from_rainbow()` — строка 39
  Вызовы: `RingAnim`, `set_state`, `frame`, `flash`, `time`.
- `def test_volume_bar_starts_at_two_greens_and_eases()` — строка 54
  Вызовы: `RingAnim`, `show_volume`, `frame`.

### `tests/test_speaker_smoke.py`

Строк: 47.

Дымовой тест колонки: --doctor не падает и возвращает код 0/1.

Константы и таблицы:
- `HERE` = `os.path.dirname(os.path.abspath(__file__))`
- `SPEAKER` = `os.path.join(HERE, '..', 'speaker')`

- `def test_doctor_runs()` — строка 10
  Вызовы: `join`, `run`.
- `def test_common_is_found()` — строка 18
  Вызовы: `run`, `strip`.
- `def test_threads_do_not_shadow_thread_internals()` — строка 25
  Python 3.13: у Thread есть внутренние _handle/_stop; подклассы не должны их затирать.

### `tests/test_status.py`

Строк: 95.

Проверка StatusResolver: приоритеты и тоны. Запуск: python tests/test_status.py

- `def make()` — строка 10
  Вызовы: `StatusResolver`.
- `def test_boot_then_no_network()` — строка 16
  Вызовы: `make`, `update`.
- `def test_any_order_converges()` — строка 23
  Сеть, связь и загрузка в любом порядке дают одно состояние.
- `def test_priorities()` — строка 34
  Вызовы: `make`, `update`, `time`.
- `def test_sounds()` — строка 50
  Вызовы: `make`, `update`.
- `def test_error_expires()` — строка 73
  Вызовы: `make`, `update`, `time`, `sleep`, `refresh`.
- `def test_link_drop_mid_dialog_does_not_flash_ready()` — строка 82
  Вызовы: `make`, `update`, `clear`.

### `tests/test_stop.py`

Строк: 92.

Мгновенная остановка (колонка 0.10.4): tts_end abort обрывает радио/музыку сразу, «стоп» телевизора идёт мимо очереди экрана.

Константы и таблицы:
- `HERE` = `os.path.dirname(os.path.abspath(__file__))`

- `def test_audio_out_abort_only_its_stream()` — строка 19
  Вызовы: `AudioOut`, `start`, `write`, `sleep`, `is_busy`, `abort`, `monotonic`.
- `def test_app_tts_end_abort()` — строка 36
  Вызовы: `setdefault`, `mkdtemp`, `load_config`, `App`, `FakeLink`, `update`, `_on_json`, `write`.
- `def test_tv_stop_bypasses_busy_screen_thread()` — строка 59
  Вызовы: `FakeKodi`, `make_tv`, `start`, `wait`, `Event`, `put`, `monotonic`, `handle`.

### `tests/test_training.py`

Строк: 243.

Колонка 0.7.0: режим обучения, модели кодового слова с сервера, интонация. Запуск: python3 -m pytest tests/test_training.py

Константы и таблицы:
- `HERE` = `Path(__file__).resolve().parent`
- `SPEAKER` = `HERE.parent / 'speaker'`
- `PKG_MODELS` = `SPEAKER / 'models'`

- `def make_app(tmp, wake=None, port=None)` — строка 35
  Вызовы: `load_config`, `update`, `_free_port`, `App`, `append`.
- `def _free_port()` — строка 53
  Вызовы: `socket`, `bind`, `getsockname`, `close`.
- `def _events(sent, name)` — строка 62
  Делает: `return [kw['data'] for t, kw in sent if t == 'event' and kw.get('name') == name]`.
- `def _wait(cond, t=5.0)` — строка 66
  Вызовы: `time`, `cond`, `sleep`.
- `def test_status_training_priority()` — строка 76
  Вызовы: `compute`.
- `def test_training_on_off_persists_and_blocks_wake()` — строка 84
  Вызовы: `TemporaryDirectory`, `make_app`, `_on_json`, `_wait`, `_events`, `left_s`, `replace`, `split`.
- `def test_training_request_file_and_monitor_self_heal()` — строка 121
  Вызовы: `TemporaryDirectory`, `make_app`, `write_text`, `Path`, `_poll_requests`, `startswith`, `read_text`, `stop`.
- `def _send_file(a, name, blob, chunk=300000, sha=None)` — строка 138
  Вызовы: `_on_json`, `hexdigest`, `sha256`, `decode`, `b64encode`.
- `def test_deploy_separate_models_hot_swap_and_reset()` — строка 147
  Вызовы: `read_bytes`, `TemporaryDirectory`, `make_app`, `_send_file`, `_on_json`, `_wait`, `_events`, `_hello_extra`.
- `def test_deploy_bad_checksum_missing_file_and_rollback()` — строка 186
  Вызовы: `read_bytes`, `TemporaryDirectory`, `make_app`, `_send_file`, `_events`, `_on_json`, `_wait`, `exists`.
- `def test_style_classifier_on_speaker()` — строка 208
  Набор «одна модель + классификатор»: интонация считается на колонке.

### `tests/test_tv.py`

Строк: 871.

Телевизор: клиент JSON-RPC Kodi, монитор, дополнения, приглушение, оверлей, команды сервера, пейзажи; дополнения Kodi (логика без Kodi).

Константы и таблицы:
- `HERE` = `os.path.dirname(os.path.abspath(__file__))`
- `ADDONS` = `Path(HERE).parent / 'speaker' / 'install' / 'tv' / 'kodi' / 'addons'`


#### класс `FakeKodi` — строка 27

TCP JSON-RPC как у Kodi: объекты подряд без разделителей, ответы кусками.

- `def __init__(self)` — строка 30
  Вызовы: `socket`, `setsockopt`, `bind`, `listen`, `getsockname`, `Lock`, `start`, `Thread`.
- `def close(self)` — строка 48
  Вызовы: `shutdown`, `close`.
- `def _accept(self)` — строка 57
  Вызовы: `accept`, `append`, `start`, `Thread`.
- `def push(self, c, obj)` — строка 66
  Вызовы: `encode`, `dumps`, `sendall`, `sleep`.
- `def notify_all(self, method, params)` — строка 80
  Вызовы: `push`.
- `def _serve(self, c)` — строка 84
  Вызовы: `JSONDecoder`, `recv`, `decode`, `strip`, `lstrip`, `raw_decode`, `_handle`.
- `def _handle(self, c, m)` — строка 104
  Вызовы: `get`, `append`, `start`, `Timer`, `notify_all`, `push`.

- `def wait(cond, t=5.0)` — строка 169
  Вызовы: `time`, `cond`, `sleep`.
- `def make_tv(kodi=None, display=True, **over)` — строка 178
  Вызовы: `deepcopy`, `mkdtemp`, `Path`, `mkdir`, `write_text`, `update`, `TV`, `append`.
- `def test_display_status()` — строка 193
  Вызовы: `Path`, `mkdtemp`, `display_status`, `mkdir`, `write_text`.
- `def test_rpc_stream_parsing_and_errors()` — строка 205
  Вызовы: `FakeKodi`, `KodiRPC`, `append`, `connect`, `call`, `AssertionError`, `wait`, `close`.
- `def test_no_monitor_no_kodi_does_nothing()` — строка 233
  Нет монитора и Kodi: модуль не падает, команды сервера получают понятный отказ.
- `def test_disabled_in_config()` — строка 251
  Вызовы: `make_tv`, `start`, `handle`, `deepcopy`, `TV`, `mkdtemp`.
- `def test_provision_addons_settings_once()` — строка 262
  Вызовы: `FakeKodi`, `make_tv`, `start`, `wait`, `addon_version`, `get`, `close`, `sleep`.
- `def test_sync_addons_updates_only_changed()` — строка 289
  Вызовы: `make_tv`, `mkdir`, `write_text`, `sync_addons`, `exists`, `is_dir`, `package_addons_dir`.
- `def test_duck_and_restore_with_volume_change()` — строка 305
  Вызовы: `FakeKodi`, `make_tv`, `start`, `wait`, `handle`, `on_state`, `on_heard`, `get`.
- `def test_ops_notify_power_and_bad_input()` — строка 359
  Вызовы: `FakeKodi`, `make_tv`, `start`, `wait`, `handle`, `stop`, `close`.
- `def test_info_file_for_screensaver()` — строка 381
  Вызовы: `make_tv`, `_write_info`, `fmt_home`, `_on_server_info`, `loads`, `read_text`.
- `def test_landscapes_sync_with_token()` — строка 391
  Вызовы: `ThreadingHTTPServer`, `start`, `Thread`, `make_tv`, `mkdir`, `write_bytes`, `_sync_landscapes`, `iterdir`.

#### класс `FakeLink` — строка 446

- `def __init__(self)` — строка 447
  Короткий шаг без отдельной подписи в исходнике.
- `def send_json(self, t, **f)` — строка 451
  Вызовы: `append`.
- `def send_binary(self, b)` — строка 455
  Делает: `return True`.
- `def stop(self)` — строка 458
  Короткий шаг без отдельной подписи в исходнике.

- `def test_app_with_tv()` — строка 462
  Колонка с ТВ: состояние — на экран, команды сервера — в Kodi, ответы — серверу.
- `def _fake_xbmc()` — строка 523
  Вызовы: `ModuleType`, `update`.
- `def _load(path, name)` — строка 556
  Вызовы: `_fake_xbmc`, `spec_from_file_location`, `module_from_spec`, `exec_module`.
- `def test_overlay_model_timings()` — строка 564
  Вызовы: `_load`, `Model`, `visible`, `overlay`, `props`, `tick`, `show_list`, `show_toast`.
- `def test_screensaver_helpers()` — строка 607
  Вызовы: `_load`, `mktime`, `ru_date`, `Path`, `mkdtemp`, `write_bytes`, `write_text`, `dumps`.
- `def test_screensaver_smooth_zoom()` — строка 629
  1.0.1: пейзаж — три слоя со сдвигом на 1/3 пикселя (Kodi ставит углы картинки в целые пиксели — один слой зумился ступеньками), id слоёв в XML = LAYERS, зум длится весь показ.
- `def test_addon_files_complete()` — строка 662
  Дополнения: XML разбирается, все картинки из XML на месте, версии совпадают с тем, что колонка считает своей версией (sync_addons сравнивает именно их).
- `def test_virtual_leds_are_the_real_ones()` — строка 695
  Виртуальные светодиоды на экране — тот же код, что у кольца колонки.
- `def test_overlay_model_typing()` — строка 707
  Вызовы: `_load`, `Model`, `overlay`, `props`, `ring_state`.

#### класс `_FakeOut` — строка 726

Позиция звука задаётся тестом.

- `def __init__(self)` — строка 729
  Делает: `self.id, self.rx, self.pos = (None, 0, 0)`.
- `def received(self, sid)` — строка 732
  Делает: `return self.rx if sid == self.id else None`.
- `def position(self, sid)` — строка 735
  Делает: `return self.pos if sid == self.id else None`.
- `def bytes_per_second(self)` — строка 738
  Делает: `return 1000`.

- `def test_typist_follows_playback_not_text_arrival()` — строка 742
  Вызовы: `_FakeOut`, `Typist`, `caption`, `tick`, `stream_start`, `stream_end`, `stop`, `finish`.
- `def _fake_estuary(root)` — строка 777
  Вызовы: `mkdir`, `write_text`, `write_bytes`.
- `def test_font_skin_build_update_remove(tmp_path)` — строка 791
  Вызовы: `_fake_estuary`, `resolve`, `Path`, `find_font`, `sync_skin`, `read_text`, `count`, `is_symlink`.
- `def test_fit_font_replaces_missing_glyphs()` — строка 822
  Вызовы: `_load`, `fit_font`, `Model`, `overlay`, `props`.
- `def _run_watch(tmp_path, default_target, dm_active, kodi_active=False)` — строка 835
  Сторож телевизора одним проходом с поддельным systemctl: что он сделал.
- `def test_watch_does_not_fight_linux_desktop(tmp_path)` — строка 861
  Pi загружается в рабочий стол: экран у него, Kodi не запускаем, в журнале — что делать

### `tests/test_update.py`

Строк: 261.

Колонка 0.8.0: обновление с сервера (update.py и install/apply-update.sh).

Константы и таблицы:
- `HERE` = `Path(__file__).resolve().parent`
- `PKG` = `HERE.parent`
- `HELPER_SH` = `PKG / 'speaker' / 'install' / 'apply-update.sh'`

- `def make_zip(version='9.9.9', mutate=None, extra=None)` — строка 28
  Настоящий архив колонки из этого пакета, с другой версией.
- `def test_check_archive_good_and_bad(tmp_path)` — строка 49
  Вызовы: `write_bytes`, `make_zip`, `check_archive`, `exists`, `raises`, `BytesIO`, `ZipFile`, `writestr`.
- `def test_preflight_catches_broken_code(tmp_path)` — строка 74
  Вызовы: `write_bytes`, `make_zip`, `check_archive`, `preflight`, `rglob`, `raises`.
- `def send_zip(upd, data, chunk=200000, sha=None)` — строка 92
  Вызовы: `on_file`, `hexdigest`, `sha256`, `decode`, `b64encode`.
- `def wait_state(events, states, t=60)` — строка 100
  Вызовы: `time`, `sleep`, `AssertionError`.
- `def helper(tmp_path, monkeypatch)` — строка 110
  Вызовы: `write_text`, `chmod`.
- `def test_updater_receives_checks_waits_idle_and_requests(tmp_path, helper)` — строка 118
  Вызовы: `Updater`, `make_zip`, `send_zip`, `apply`, `hexdigest`, `sha256`, `wait_state`, `exists`.
- `def test_updater_rejects_bad_transfer_same_version_and_no_helper(tmp_path, helper, monkeypatch)` — строка 135
  Вызовы: `Updater`, `make_zip`, `send_zip`, `apply`, `wait_state`, `raises`, `on_file`, `hexdigest`.
- `def test_report_result_after_restart(tmp_path)` — строка 158
  Вызовы: `Updater`, `mkdir`, `write_text`, `dumps`, `report_result`, `healthy`, `strip`, `read_text`.
- `def fake_install(tmp_path, version='0.8.0')` — строка 171
  Установленная колонка в tmp: /opt/jarvis-speaker, /var/lib/jarvis, команда.
- `def run_helper(tmp_path, app, state, ctl, healthy_version=None, timeout=3, pip_ok=True)` — строка 189
  Вызовы: `write_text`, `chmod`, `run`, `loads`, `read_text`.
- `def stage_update(state, version, mutate=None)` — строка 207
  Вызовы: `write_bytes`, `make_zip`, `check_archive`, `write_text`, `dumps`.
- `def ver(app)` — строка 214
  Делает: `return U.VERSION_RE.search((app / 'speaker/jarvis_speaker/__init__.py').read_text()).group(1)`.
- `def test_helper_installs_and_keeps_backup(tmp_path)` — строка 218
  Вызовы: `fake_install`, `stage_update`, `run_helper`, `ver`, `read_text`, `startswith`, `exists`.
- `def test_helper_rolls_back_when_new_version_is_not_healthy(tmp_path)` — строка 231
  Вызовы: `fake_install`, `stage_update`, `run_helper`, `ver`, `read_text`, `count`.
- `def test_helper_new_requirements_and_pip_failure(tmp_path)` — строка 241
  Вызовы: `fake_install`, `stage_update`, `run_helper`, `ver`, `read_text`, `exists`.
- `def test_helper_ignores_missing_or_forged_request(tmp_path)` — строка 253
  Вызовы: `fake_install`, `run`, `stage_update`, `write_text`, `dumps`, `run_helper`, `ver`.

### `tests/test_volume.py`

Строк: 231.

Одна громкость колонки: хранение, кривая, команды, применение к ответу и тонам, сообщение серверу, поправка громкости реплики. Запуск: python3 tests/test_volume.py

Константы и таблицы:
- `HERE` = `Path(__file__).resolve().parent`

- `def pcm(value, n)` — строка 20
  Делает: `return array.array('h', [value] * n).tobytes()`.
- `def test_volume_saved_clamped_and_curve()` — строка 24
  Вызовы: `TemporaryDirectory`, `Path`, `Volume`, `exists`, `add_listener`, `append`, `loads`, `read_text`.
- `def test_parse_request()` — строка 46
  Вызовы: `items`, `parse_request`.
- `def test_audio_out_applies_volume_and_keeps_odd_bytes()` — строка 56
  Вызовы: `Volume`, `AudioOut`, `start`, `pcm`, `write`, `end`, `sleep`, `array`.
- `def test_tones_follow_volume_and_turn_offset()` — строка 82
  Вызовы: `Volume`, `SoundPlayer`, `gain`, `frame_db`, `pcm`.
- `def _app(tmp, wake_cfg=None)` — строка 97
  Вызовы: `load_config`, `update`, `App`, `append`, `_tone_gain`, `real_start`.
- `def test_app_volume_sources_and_server_sync()` — строка 119
  Вызовы: `TemporaryDirectory`, `_app`, `hello_extra`, `_on_json`, `loads`, `read_text`, `Path`, `write_text`.
- `def test_reply_db_holds_the_jack_then_returns()` — строка 144
  На время ответа регулятор встаёт на reply_db. Ползунок в файле остаётся.
- `def test_app_turn_volume_by_wake_word()` — строка 163
  Вызовы: `TemporaryDirectory`, `_app`, `clear`, `_start_turn`, `_on_json`, `stop`, `_end_turn`, `_fail`.
- `def test_old_sounds_volume_still_used_as_start_value()` — строка 194
  Вызовы: `TemporaryDirectory`, `load_config`, `App`, `_cancel_all_timers`.
- `def test_app_sounds_volume_and_hw_settings_from_server()` — строка 214
  0.12.0: уровень своих тонов («Системные звуки» панели) и потолок регулятора — с сервера, хранятся в volume.json и переживают перезапуск.

### `tests/test_wake.py`

Строк: 361.

Кодовое слово: поиск моделей, логика срабатывания, связка с приложением. Запуск: python3 tests/test_wake.py (или pytest) Тесты с настоящими моделями пропускаются, если нет numpy/onnxruntime.

Константы и таблицы:
- `HERE` = `Path(__file__).resolve().parent`
- `SPEAKER` = `HERE.parent / 'speaker'`
- `FRAME` = `bytes(1280)`

- `def wake_cfg(**kw)` — строка 30
  Вызовы: `update`.

#### класс `FakeEngine` — строка 37

Подменяет нейросеть: отдаёт оценки из списка, по одной на шаг 80 мс.

- `def __init__(self, seq, names=('hey_jarvis',))` — строка 40
  Короткий шаг без отдельной подписи в исходнике.
- `def process(self, chunk)` — строка 46
  Вызовы: `pop`.
- `def reset(self)` — строка 54
  Короткий шаг без отдельной подписи в исходнике.

- `def make_det(seq, **kw)` — строка 58
  Вызовы: `OpenWakeWordDetector`, `wake_cfg`, `FakeEngine`.
- `def feed_steps(det, n)` — строка 64
  n шагов по 80 мс = 2n кадров по 40 мс. Возвращает номера шагов со срабатыванием.
- `def test_find_model_by_name_and_path()` — строка 75
  Вызовы: `TemporaryDirectory`, `Path`, `write_bytes`, `find_model`, `AssertionError`.
- `def test_word_name()` — строка 97
  Вызовы: `word_name`, `Path`.
- `def test_bundled_models_present()` — строка 103
  Вызовы: `is_file`.
- `def test_warmup_threshold_and_word()` — строка 110
  Вызовы: `make_det`, `feed_steps`.
- `def test_patience()` — строка 119
  Вызовы: `make_det`, `feed_steps`.
- `def test_cooldown_and_reset_after_fire()` — строка 126
  Вызовы: `make_det`, `feed_steps`.
- `def test_reset_from_other_thread_is_deferred()` — строка 137
  Вызовы: `make_det`, `feed_steps`, `Thread`, `start`, `join`, `feed`, `reset`.
- `def test_odd_frame_sizes_are_accumulated()` — строка 153
  Вызовы: `make_det`, `feed`.
- `def test_several_models_per_threshold()` — строка 162
  Вызовы: `TemporaryDirectory`, `write_bytes`, `Path`, `read_bytes`, `OpenWakeWordDetector`, `wake_cfg`, `FakeEngine`, `feed_steps`.
- `def test_manual_trigger_still_works()` — строка 179
  Вызовы: `TemporaryDirectory`, `OpenWakeWordDetector`, `wake_cfg`, `FakeEngine`, `feed`, `touch`, `Path`, `sleep`.
- `def test_real_models_quiet_on_silence_and_noise()` — строка 195
  Вызовы: `OpenWakeWordDetector`, `wake_cfg`, `default_rng`, `astype`, `concatenate`, `zeros`, `normal`, `tobytes`.
- `def test_loader_falls_back_to_stub()` — строка 207
  Вызовы: `load_detector`, `wake_cfg`, `AssertionError`.

#### класс `FakeDetector` — строка 220

- `def __init__(self)` — строка 225
  Короткий шаг без отдельной подписи в исходнике.
- `def feed(self, frame)` — строка 231
  Вызовы: `before_return`.
- `def pending(self)` — строка 237
  Делает: `return False`.
- `def reset(self)` — строка 240
  Короткий шаг без отдельной подписи в исходнике.
- `def close(self)` — строка 243
  Короткий шаг без отдельной подписи в исходнике.

- `def _app()` — строка 247
  Вызовы: `load_config`, `App`, `append`, `FakeDetector`, `update`.
- `def test_app_starts_turn_with_word_name()` — строка 262
  Вызовы: `_app`, `_on_frame`, `_cancel_all_timers`.
- `def test_app_drops_detection_if_state_changed_meanwhile()` — строка 275
  Вызовы: `_app`, `_on_link_state`, `_on_frame`, `_cancel_all_timers`.
- `def test_app_caps_name_the_models()` — строка 286
  Вызовы: `_app`, `_wake_caps`.
- `def _media(a, sid='m1')` — строка 291
  Сервер присылает радио/свою музыку: tts_start media без turn.
- `def test_wake_word_heard_over_music()` — строка 297
  Вызовы: `_app`, `_media`, `is_busy`, `_media_playing`, `_on_frame`, `_cancel_all_timers`.
- `def test_no_listening_over_music_when_disabled_or_over_answer()` — строка 310
  Вызовы: `_app`, `_media`, `_on_frame`, `_on_json`, `_cancel_all_timers`, `write`, `is_busy`.
- `def test_real_detector_keeps_clip_for_server()` — строка 331
  Регресс 0.10.2: детектор сбрасывал звук до того, как колонка его отправит, и сервер не получал ни одного срабатывания для «Из работы».

### `tests/test_wake_clip.py`

Строк: 47.

Колонка 0.8.1: звук срабатывания серверу и запасная интонация классификатора.

- `def test_style_fallback(tmp_path)` — строка 16
  Вызовы: `write_text`, `dumps`, `StyleModel`, `zeros`, `classify`, `pop`.
- `def test_send_wake_clip()` — строка 32
  Вызовы: `SimpleNamespace`, `append`, `astype`, `arange`, `send_wake_clip`, `array_equal`, `frombuffer`, `b64decode`.

### `tests/test_wake_norm.py`

Строк: 99.

Кодовое слово поверх музыки: после эхоподавления кадр тихий, модели — нормализованная копия.

Константы и таблицы:
- `HERE` = `Path(__file__).resolve().parent`

- `def tone(db, n=640)` — строка 18
  Вызовы: `sqrt`, `array`, `sin`, `tobytes`.
- `def test_quiet_word_is_lifted_only_while_playback_is_on()` — строка 24
  Вызовы: `WakeNorm`, `tone`, `frame_db`, `apply`, `approx`.
- `def test_silence_and_gain_cap_stay_put()` — строка 35
  Вызовы: `WakeNorm`, `tone`, `frame_db`, `apply`, `approx`.
- `def test_model_hears_wake_word_over_music_only_after_normalization()` — строка 47
  Модель, которая не берёт слово тише −26 дБ, молчит на тихом остатке и берёт его, когда эхоподавление музыки включено и кадр для неё поднят.

## Что в это описание не входит как код

- `__pycache__`, `.pytest_cache` — порождение интерпретатора и pytest
- `jarvis-speaker-0.13.21.zip` — архив поставки рядом с исходниками, в дерево функций не раскрывался
- бинарные ONNX, WAV, JPG, PNG, OTF — назначение указано в разделах моделей, тонов и картинок, байты не описываются

Конец описания 0.13.20.1.
