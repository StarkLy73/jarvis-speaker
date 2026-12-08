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

На колонке с Kodi оверлей и заставка ставятся из `speaker/install/tv/`. Без телевизора `TV` просто не подключается.
