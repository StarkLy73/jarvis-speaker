# Архитектура JARVIS Speaker

Клиент колонки JARVIS для Raspberry Pi (и совместимых Linux-плат). Сервер —
отдельный пакет `jarvis-server`; общий протокол — `common/jarvis_proto.py`
(идентичен в обоих пакетах).

На плате работают ДВЕ службы:

- `jarvis-hearing` — `python -m hearing`: микрофонные лучи, детекция кодового
  слова, эхоподавление. Читает у слуха сокет и опору динамика.
- `jarvis-speaker` — `python -m jarvis_speaker`: воспроизведение, сеть (WebSocket
  к серверу), UI (LED-кольцо), конфигурация.

Слух работает локально и не зависит от сервера: после кодового слова колонка
записывает голос и стримит на сервер; ответ приходит обратно и воспроизводится.

## Структура кода

Код клиента сгруппирован по функциональным блокам внутри
`speaker/jarvis_speaker/`:

```
jarvis-speaker/                 # корень поставки, на Pi это /home/jarvis/column
├── common/                     # jarvis_proto — общий с сервером
├── hearing/                    # служба jarvis-hearing: лучи, слово, эхо
└── speaker/
    ├── jarvis_speaker/
    │   ├── core/               # оркестрация (App), status
    │   ├── config/             # TOML, Store, boards/
    │   ├── platform/           # board, ALSA devices
    │   ├── audio/              # mic/spk, AGC, volume, sounds
    │   ├── aec/                # эхо колонки, если микрофон не у слуха
    │   ├── wake/               # кодовое слово, feedback
    │   ├── net/                # WebSocket Link + discovery; маршрут подсети через роутер
    │   ├── ui/                 # LED-кольцо (+ bootanim loader)
    │   ├── debug/              # monitor, clips, doctor
    │   ├── features/tv/        # Kodi overlay / screensaver
    │   ├── features/meteo/     # I2C метеостанция
    │   ├── update/             # OTA с сервера
    │   ├── bootanim.py         # ранняя анимация (systemd -I)
    │   └── *.py                # тонкие шимы совместимости старых импортов
    ├── install/                # install.sh, CLI, TV assets
    ├── models/                 # ONNX wake-модели
    └── README.md               # установка на Pi
```

Точка сборки — `core/app.py` (`App`) + фасады `settings` / `requests_fs` /
`dialog` / `protocol`. Старые пути (`jarvis_speaker.audio_in` и т.п.) работают
через шимы совместимости.
