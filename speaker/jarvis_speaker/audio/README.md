# audio — звуковой тракт

## Назначение

Захват микрофона, воспроизведение TTS/медиа, громкость (software + ALSA hw), AGC, сведение каналов AC108, системные тоны.

## Состав

| Модуль | Роль |
|--------|------|
| `audio_in.py` | `AudioIn` — кадры с mic, preroll, inject |
| `audio_out.py` | `AudioOut` — очередь PCM, fade/stop |
| `levels.py` | дБ, gain, NoiseMeter, WAV helpers |
| `mic.py` | PGA/ADC/gain, ChannelMixer |
| `agc.py` | автоусиление |
| `volume.py` | единая громкость колонки |
| `outmixer.py` | `HwVolume` (amixer) |
| `sounds.py` | `SoundPlayer` — синтез тонов состояний |

## Публичный контракт

См. реэкспорты в `__init__.py` (`AudioIn`, `AudioOut`, `Volume`, `SoundPlayer`, …).  
Шимы: `jarvis_speaker.audio_in`, `.volume`, …

## Уровень микрофона и регулятор ответа (0.13.13, PGA с 0.13.15)

Кадр в предзаписи уже после всех усилителей. В `turn_start` колонка вычитает их сумму (`core/dialog.py`, `capture_gain_db`): текущие децибелы PGA и цифры AC108 из `MicControl`, `20·log10(AudioIn.gain)` и `AudioIn.comp_db`. Фон шумомера (окно 10 с, без своего звука) сдвигается на столько же. Отношение сигнала к шуму от этого не меняется, а панель не принимает выкрученный PGA за громкий голос.

`Volume.hold_target(db)` на время фразы ставит выход на `db` децибел от полной шкалы (железо через `outmixer.HwVolume`, остаток — программный множитель, потолок множителя 1). Ползунок и `volume.json` не меняются. `release` возвращает кривую `v²`. Протокол зовёт это из `tts_start.reply_db`, когда ход принадлежит этой колонке.

`agc.py` с 0.13.15 — кривая фона с сервера, не пороги 0.7.2. Фон для кривой — свои 30 с и включает речь и свой звук. Шаг PGA не гасится `AudioIn.compensate`: в тракте остаётся усиление платы. `comp_db` в вычитаемом уровне остаётся и на этой кривой равен нулю. С 0.13.16 вычитается не подпись регулятора, а то, на сколько децибел кадр реально сел после шага. С 0.13.17 вниз — медиана за 0,5 с, до 3 дБ за полсекунды; вверх — 20-й процентиль за 60 с, 1 дБ раз в 4 с, минута после снижения.

## Конфиг

`[audio]`, `[sounds]`; состояние: `volume.json`, `mic.json` в state dir.

## Как работать отдельно

```bash
python tests/test_volume.py
python tests/test_mic.py
python tests/test_agc.py
python tests/test_fade.py
python tests/test_hwvolume.py
```

На Windows без `arecord`/`aplay` многие тесты используют simulate/fake.

## Тесты

`test_volume`, `test_mic`, `test_agc`, `test_fade`, `test_hwvolume`, частично `test_debug`.
