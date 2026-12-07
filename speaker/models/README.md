# Модели кодового слова (openWakeWord)

- `melspectrogram.onnx`, `embedding_model.onnx` — общие признаки звука (основа: Google speech_embedding, Apache-2.0).
- `hey_jarvis_v0.1.onnx` — готовая фраза «Hey Jarvis».

Источник: https://github.com/dscripka/openWakeWord, релиз v0.5.1. Код openWakeWord — Apache-2.0;
готовые модели фраз — CC BY-NC-SA 4.0 (только некоммерческое использование).

Свои модели не кладите сюда (папка перезаписывается при обновлении): положите `ИМЯ.onnx`
в `/etc/jarvis/wake/` и впишите `ИМЯ` в `[wake].models` конфига колонки.
