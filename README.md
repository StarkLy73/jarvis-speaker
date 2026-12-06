# JARVIS Speaker

Клиент колонки JARVIS для Raspberry Pi (и совместимых Linux-плат).  
Сервер — отдельный пакет `jarvis-server`; в обоих лежит одинаковая папка `common/` (протокол).

Версия пакета: `1.3.0` (`speaker/jarvis_speaker/__init__.py`, `__version__`).

Три числа. Первое пока остаётся `1`.

- Последнее число — доработка уже существующего кода: поправка поведения, тон, индикация, ошибка в текущем пути. `1.0.1` → `1.0.2`.
- Среднее число — серьёзное обновление алгоритмов или новая функция. `1.0.2` → `1.1.0`, последнее число при этом начинается заново с нуля.
- История `0.13.x` на этом заканчивается. Что изменилось до `1.0.1` — в `speaker/README.md`.

`1.3.0`: эхо слуха держит веса в тишине и снова снимает музыку, когда звук возвращается; страница `:8770` не замирает после кодового слова. Слушание только убавляет громкость музыки и речи, поток сервера не обрывает. `1.2.0` переводит колонку в слушание поверх музыки и после тишины держит луч на человеке на 48 кГц. `1.1.0` принимает слово тремя соседними кадрами по 80 мс. `1.0.1` включает кольцо и тон в момент срабатывания, без `wake_ok`.

## Архитектура (Plan B: слои + домены)

Код клиента сгруппирован по функциональным блокам внутри `speaker/jarvis_speaker/`:

```
jarvis-speaker/                 # корень поставки (zip / scp на Pi)
├── README.md                   # этот файл
├── common/                     # jarvis_proto — общий с сервером
├── speaker/
│   ├── jarvis_speaker/
│   │   ├── core/               # оркестрация (App), status
│   │   ├── config/             # TOML, Store, boards/
│   │   ├── platform/           # board, ALSA devices
│   │   ├── audio/              # mic/spk, AGC, volume, sounds
│   │   ├── aec/                # эхоподавление
│   │   ├── wake/               # кодовое слово, feedback (громкостью с 0.13.8 не перебиваем)
│   │   ├── net/                # WebSocket Link + discovery; с 0.13.9 маршрут подсети через роутер
│   │   ├── ui/                 # LED-кольцо (+ bootanim loader)
│   │   ├── debug/              # monitor, clips, doctor
│   │   ├── features/tv/        # Kodi overlay / screensaver
│   │   ├── features/meteo/     # I2C метеостанция
│   │   ├── update/             # OTA с сервера
│   │   ├── bootanim.py         # ранняя анимация (systemd -I)
│   │   └── *.py                # тонкие шимы совместимости старых импортов
│   ├── install/                # install.sh, CLI, TV assets
│   ├── models/                 # ONNX wake-модели
│   └── README.md               # установка на Pi (подробно)
├── tests/
├── tones/                      # запасные WAV тонов (логика — в audio/sounds)
└── tools/
```

В каждом блоке есть свой `README.md` (назначение, API, конфиг, тесты).

Точка сборки — `core/app.py` (`App`) + фасады `settings` / `requests_fs` / `dialog` / `protocol`.  
Старые пути вроде `jarvis_speaker.audio_in` работают через шимы.

## Запуск (разработка)

```bash
cd speaker
python -m jarvis_speaker --server 127.0.0.1          # нужен Linux/ALSA на железе
python -m jarvis_speaker --simulate --server 127.0.0.1
python -m jarvis_speaker --doctor
python -m jarvis_speaker --wake-file запись.wav
```

На установленной Pi: `jarvis-speaker status | doctor | monitor | …` (см. `speaker/README.md`).

## Тесты

Из корня поставки (`jarvis-speaker/`):

```bash
cd speaker   # или PYTHONPATH=speaker:common
python ../tests/test_status.py
python ../tests/test_volume.py
python -m pytest ../tests -q
```

На Windows без ALSA/SPI/I2C часть тестов пропускается или требует моков; полный прогон — на Raspberry Pi OS / Linux.

## Установка на Pi

См. подробный `speaker/README.md` и `speaker/install/install.sh`.
