# debug — отладка

## Назначение

Браузерный монитор, сохранение клипов вокруг wake, `doctor`/`demo`.

## Состав

| Модуль | Роль |
|--------|------|
| `monitor.py` + `monitor.html` | HTTP UI на время отладки |
| `clips.py` | `ClipStore` |
| `doctor.py` | проверки установки, демо LED/тонов |

## Публичный контракт

- `Monitor`, `local_ip`
- `ClipStore`
- `run_doctor`, `run_demo`

## Конфиг

`[debug] monitor_port`, `monitor_minutes`, `clips`, `clips_keep`.

## Как работать отдельно

```bash
python tests/test_debug.py
# на Pi: jarvis-speaker monitor | doctor | demo | clips | snapshot
```

`doctor` рассчитан на Linux (grp, SPI, ALSA).

## Тесты

- `tests/test_debug.py`
