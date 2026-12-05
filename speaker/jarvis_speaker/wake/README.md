# wake — кодовое слово и слух

## Назначение

Детекция wake-word (openWakeWord), фильтр «это голос», штраф после ложных, интонация, деплой моделей с сервера, обратная связь в панель.

С 0.13.8 ответ и сигнал обрывает только новое кодовое слово (`core/dialog.py`,
`_cut_for_wake`). Порога по громкости на этом срабатывании нет, фильтр «это
голос» пропускается. `barge.py` — прежнее сравнение микрофона с собственным
эхом; `on_frame` его больше не вызывает. Музыку кодовое слово слышит как раньше.

## Состав

| Модуль | Роль |
|--------|------|
| `__init__.py` | `load_detector` |
| `oww.py` / `stub.py` / `base.py` | движки |
| `gate.py`, `penalty.py`, `style.py` | строгость и стиль |
| `deploy.py` | модели с сервера |
| `tool.py` | `--wake-test` / `--wake-file` |
| `barge.py` | старое перебивание по громкости; с 0.13.8 не вызывается |
| `feedback.py` | события для панели |

## Публичный контракт

- `load_detector(cfg, state_dir)`
- `BargeDetector`, `WakeFeed`
- CLI через `__main__`

## Конфиг

`[wake]`, `[wake.adaptive]`, `[barge]`; модели в `speaker/models` и `/var/lib/jarvis/wake/`.

## Как работать отдельно

```bash
python -m jarvis_speaker --wake-file a.wav
python tests/test_wake.py
python tests/test_feedback.py
python tests/test_listen.py
```

## Тесты

`test_wake`, `test_wake_clip`, `test_feedback`, `test_listen`.
