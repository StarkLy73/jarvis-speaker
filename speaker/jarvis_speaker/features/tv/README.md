# features/tv — телевизор / Kodi

## Назначение

Оверлей ассистента, заставка, RPC в Kodi, шрифты подписей. Ассеты установщика — `speaker/install/tv/` (не в этом пакете Python).

## Состав

| Модуль | Роль |
|--------|------|
| `tv.py` | `TV` — состояние HDMI/Kodi, captions, landscapes |
| `kodi_rpc.py` | JSON-RPC клиент |
| `tvfont.py` | патч Estuary Font.xml |

## Публичный контракт

- `TV`, `package_addons_dir()`, `display_status`, …
- `KodiRPC`, `KodiError`

Шимы: `jarvis_speaker.tv`, `.kodi_rpc`, `.tvfont`

## Конфиг

`[tv]` — enabled, duck, screensaver, font, addons, …

## Как работать отдельно

```bash
python tests/test_tv.py
python tests/test_stop.py   # stop через Kodi + AudioOut
```

Без Kodi тесты используют FakeKodi.

## Тесты

- `tests/test_tv.py`, частично `test_stop.py`
