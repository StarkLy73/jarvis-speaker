# Оборудование JARVIS Speaker

- Одноплатные компьютеры Raspberry Pi (и совместимые Linux-платы); корень
  поставки на Pi — `/home/jarvis/column`.
- Микрофонные массивы; платы с ALSA-устройствами (упоминается ReSpeaker 2-Mic).
- Светодиодное кольцо APA102 (`ui/`).
- Метеостанция по I2C (`features/meteo/`).
- ONNX-модели кодового слова (`speaker/models/`).
- Порт слуха — `8770` (страница мониторинга).

Точные модели плат и распиновку см. в `speaker/README.md` и
`speaker/install/install.sh`.
