# features/meteo — метеостанция

## Назначение

Опрос I2C-датчиков (SHT40, SCD4x, BMP280), калибровка, очередь офлайн, отправка на сервер.

## Состав

| Модуль | Роль |
|--------|------|
| `meteo.py` | драйверы, `Station`, `Sender`, `Outbox`, stub |

## Публичный контракт

- `Station`, `Sender`, сенсоры, `apply_calib`, …

Шим: `jarvis_speaker.meteo`

## Конфиг

`[meteo]` — bus, interval, stub, calib, …

## Как работать отдельно

```bash
python tests/test_meteo.py
# на Pi: jarvis-speaker meteo
```

Реальный I2C только на Linux (`fcntl` + `/dev/i2c-*`). На Windows модуль импортируется; `I2CDevice` недоступен — юнит-тесты с FakeDev ок.

## Тесты

- `tests/test_meteo.py`
