# ui — обратная связь (LED)

## Назначение

Кольцо APA102: состояния ассистента, boot-анимация, handoff с `jarvis-bootanim`.

## Состав

| Модуль | Роль |
|--------|------|
| `leds.py` | `Ring`, `NullRing`, claim bootanim |
| `ledanim.py` | анимации, в том числе `dance` — в такт громкости выхода (0.13.4; копия также в Kodi addon) |
| `bootanim.py` | loader → канонический `../bootanim.py` |

**Важно:** исполняемый файл для systemd (`python3 -I …/bootanim.py`) остаётся в корне пакета `jarvis_speaker/bootanim.py` — без импортов пакета, только stdlib + spidev.

## Публичный контракт

- `Ring` / `NullRing`
- `bootanim.boot_frame` (и для тестов handoff)

## Конфиг

`[leds]` — count, brightness, idle, SPI/GPIO (из профиля платы).

Яркость APA102 — 0…31, это 5-битное поле кадра. 0 гасит кольцо целиком, 1 — младшая ступень, на которой светодиоды ещё горят. Сервер не присылает 0: в реестре ноль хранится как 1. Своё ненулевое значение карточки (у гостиной было 18) на кольцо уходит как есть.

## Как работать отдельно

```bash
python tests/test_bootanim.py
# на Pi: jarvis-speaker demo | bootanim
```

## Тесты

- `tests/test_bootanim.py`
