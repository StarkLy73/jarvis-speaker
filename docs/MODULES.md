# Карта модулей JARVIS Speaker

## `speaker/jarvis_speaker/` (блоки)

| Блок | Назначение |
|---|---|
| `core/` | оркестрация (`App`), статус |
| `config/` | TOML-конфигурация, Store, `boards/` (платы) |
| `platform/` | плата, ALSA-устройства |
| `audio/` | mic/spk, AGC, громкость, звуки |
| `aec/` | эхоподавление колонки (если микрофон не у слуха) |
| `wake/` | кодовое слово, feedback |
| `net/` | WebSocket Link + discovery; маршрут подсети через роутер |
| `ui/` | LED-кольцо + загрузчик bootanim |
| `debug/` | monitor, clips, doctor |
| `features/tv/` | Kodi overlay / screensaver |
| `features/meteo/` | I2C метеостанция |
| `update/` | OTA с сервера |

Файлы верхнего уровня: `bootanim.py`, тонкие шимы совместимости `*.py`
(старые пути импортов).

## Прочие каталоги

- `common/` — `jarvis_proto.py` (общий протокол с сервером).
- `hearing/` — служба `jarvis-hearing` (лучи, кодовое слово, эхо).
- `speaker/install/` — `install.sh`, CLI, TV-ассеты.
- `speaker/models/` — ONNX-модели кодового слова.
- `capture/` — рабочие записи (в git не входят).

У каждого блока свой `README.md` с назначением, составом и публичными функциями.
