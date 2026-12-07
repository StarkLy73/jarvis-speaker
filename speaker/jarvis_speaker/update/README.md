# update — обновление с сервера

## Назначение

Приём zip от сервера, проверка структуры/версии, preflight-импорт, запрос root-помощнику `apply-update`.

## Состав

| Модуль | Роль |
|--------|------|
| `__init__.py` | `Updater`, `check_archive`, `preflight`, … |

Скрипт root: `speaker/install/apply-update.sh` (не обновляется из сети как код Python).

## Публичный контракт

- `Updater`, `check_archive`, `preflight`, `available`
- OTA **требует** в архиве `speaker/jarvis_speaker/app.py` (шим сохранён)

## Конфиг

Пути через окружение: `JARVIS_UPDATE_HELPER`, state `/var/lib/jarvis/update/`.

## Как работать отдельно

```bash
python tests/test_update.py
```

Часть сценариев с `apply-update.sh` — только Linux + bash.

## Тесты

- `tests/test_update.py`
