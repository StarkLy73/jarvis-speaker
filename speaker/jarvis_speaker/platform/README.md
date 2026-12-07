# platform — плата и устройства

## Назначение

Профиль железа (SPI/GPIO для кольца) и поиск ALSA mic/speaker (`arecord`/`aplay`).

## Состав

| Модуль | Роль |
|--------|------|
| `board.py` | `select_profile`, power pin, SPI ids |
| `devices.py` | `resolve`, `find_mic`/`find_speaker`, `output_caps` |

## Публичный контракт

- `board.select_profile(cfg) -> (name, profile)`
- `devices.resolve(cfg_audio) -> (mic_dev, spk_dev)`
- `devices.output_caps(...)`

## Конфиг

`[board] profile = "auto"|"rpi4"|"generic"`  
`[audio] mic` / `speaker` — `"auto"` или имя ALSA.

## Как работать отдельно

Новый профиль: файл в `../config/boards/<name>.toml` и имя в `[board]`. Без Pi используйте `--simulate` (профиль `generic`).

## Тесты

- `tests/test_fade.py` (`parse_hw_params`, `output_caps`)
