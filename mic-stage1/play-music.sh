#!/bin/sh
# Музыка на динамик колонки. Микрофонную карту не открывает.
# Старый test_music/play-music.sh требует ref.fifo службы hearing.
# Этот скрипт играет сам, пока идёт только захват этапа 1.
set -eu
FILE=${1:?укажите файл.mp3}
OUT=${JARVIS_PLAYBACK:-plughw:Headphones}
if ! command -v mpg123 >/dev/null 2>&1; then
    echo "нужен mpg123" >&2
    exit 1
fi
exec mpg123 -q -s -r 48000 --mono -- "$FILE" \
    | aplay -q -D "$OUT" -f S16_LE -r 48000 -c 1
