# aec — эхоподавление

## Назначение

Вычесть из микрофона то, что колонка сама играет (ответ, музыка, тоны), чтобы кодовое слово было слышно поверх звука. С 0.13.8 ответ обрывает это слово, а не сравнение громкости.

Когда микрофон берётся у слуха (`audio.source = hearing`), этот `EchoCanceller` в тракт не входит: эхо считает `hearing/aec.py`. С 1.3.0 тот фильтр не забывает веса в тишине и не делает блок громче микрофона.

## Состав

| Модуль | Роль |
|--------|------|
| `echo.py` | `EchoCanceller`, delay tracker, NLMS, калибровка |

## Публичный контракт

- `EchoCanceller(cfg_aec, state_dir, spk_dev, simulate)`
- профиль в `/var/lib/jarvis/aec/`; события `aec` на сервер

Импорт: `from jarvis_speaker.aec import EchoCanceller`  
Шим: `jarvis_speaker.echo`

## Конфиг

`[aec]` — `enabled`, `tail_ms`, `reference`, окна задержки, `res_floor_db`.

## Как работать отдельно

```bash
python tests/test_echo.py
# на Pi: jarvis-speaker aec | aec calibrate | aec reset
```

Нужен `numpy`. Калибровка — только на железе с динамиком.

## Тесты

- `tests/test_echo.py`
