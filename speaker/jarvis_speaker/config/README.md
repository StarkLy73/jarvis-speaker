# config — конфигурация и состояние

## Назначение

Загрузка `speaker.toml`, значения по умолчанию, каталог состояния (`/var/lib/jarvis`), identity/token/«последний сервер». Профили плат — в `boards/*.toml`.

## Состав

| Путь | Роль |
|------|------|
| `__init__.py` | `DEFAULTS`, `load_config`, `state_dir`, `Store` |
| `boards/` | `generic.toml`, `rpi4.toml` (SPI/GPIO для LED) |

## Публичный контракт

- `load_config(path=None) -> (dict, used_path|None)`
- `state_dir() -> Path`
- `Store` — speaker_id, token, last server

Импорт: `from jarvis_speaker import config` / `import jarvis_speaker.config`

## Конфиг

Сам описывает схему: секции `[speaker]`, `[server]`, `[audio]`, `[wake]`, `[aec]`, `[tv]`, `[meteo]`, `[leds]`, `[debug]`, …

## Как работать отдельно

Меняйте `DEFAULTS` и пример `speaker/speaker.example.toml` синхронно. Профили плат читает `platform.board` из `config/boards`.

## Тесты

Косвенно почти все тесты; прямых мало — правки проверяйте через `load_config` в `test_wake` / smoke.
