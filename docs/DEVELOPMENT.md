# Правила разработки JARVIS Speaker

## Запуск (разработка)

```bash
cd speaker
python -m jarvis_speaker --server 127.0.0.1      # нужно Linux/ALSA на железе
python -m jarvis_speaker --simulate --server 127.0.0.1
python -m jarvis_speaker --doctor
python -m jarvis_speaker --wake-file запись.wav
```

На установленной Pi: `jarvis-speaker status | doctor | monitor | …`.

## Проверка

- `jarvis-speaker doctor`
- `python -m hearing.selfcheck`
- страница слуха `http://<колонка>:8770/`

## Версии

Три числа (`speaker/jarvis_speaker/__init__.py`, `__version__`):
- последнее — доработка существующего кода (багфикс, поведение);
- среднее — серьёзное обновление алгоритмов или новая функция;
- первое остаётся `1`.

## Git и безопасность

- Перед правками `git status`; работа в отдельной ветке.
- Не затирать незакоммиченные изменения пользователя.
- Минимальные изменения, стиль существующего кода, совместимость с сервером.

## Совместимость протокола

Изменение `common/jarvis_proto.py` — синхронно в `jarvis-server` и здесь.
Старые колонки должны продолжать работать или явно требовать обновления.
