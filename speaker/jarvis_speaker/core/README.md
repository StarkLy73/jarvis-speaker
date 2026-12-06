# core — ядро колонки

## Назначение

Оркестрация жизненного цикла колонки. `App` собирает подсистемы; тяжёлая логика — в фасадах (вариант 1).

## Состав

| Модуль | Роль |
|--------|------|
| `app.py` | Wiring, run/close, training/deploy, debug, делегаты к фасадам |
| `status.py` | `StatusResolver` / `compute` |
| `settings.py` | Настройки с сервера (`apply_config`, AEC/mic/volume_hw) |
| `requests_fs.py` | Файлы-команды CLI (`*.request` в state dir) |
| `dialog.py` | Turn, кадр микрофона, кодовое слово поверх ответа, follow_up. С 0.13.13 `level_db` и `floor_db` без PGA и цифры, рядом `mic_gain_db`. С 0.13.20 модели на время эхоподавления уходит копия кадра, поднятая к −20 дБ; предзапись и сервер без этой добавки. С 1.3.0 слушание только убавляет громкость музыки и речи, поток сервера не закрывает |
| `protocol.py` | Диспетчер JSON (`t=…`) с сервера. `tts_start.reply_db` на своём ходе двигает регулятор и не пишет ползунок |

## Публичный контракт

- `App(cfg, simulate=False, no_leds=False).run()` / `.request_stop()`
- `net_up() -> bool`
- Совместимость: `from jarvis_speaker.app import App` (шим)

Фасады доступны как `app.settings` / `app.requests` / `app.dialog` / `app.protocol`; старые методы `_apply_config`, `_on_json`, `_on_frame`, … остаются тонкими делегатами.

## Конфиг

Почти все секции TOML; диалог: `[dialog]`, `[timeouts]`.

## Как работать отдельно

Править логику диалога — `dialog.py`; новые типы сообщений сервера — `protocol.py`; CLI-файлы — `requests_fs.py`. После правок: `tests/test_dialog.py`, `test_listen.py` и прогон на Pi.

## Тесты

- `tests/test_status.py`, `test_dialog.py`, `test_listen.py`, `test_training.py`, `test_stop.py`
