#!/bin/sh
# Воспроизведение для проверки эха. Служба микрофонов должна уже работать:
# она читает опору из ref.fifo и сама приглушает выход на время команды.
set -e
DIR=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
FIFO="$DIR/ref.fifo"
OUT="${HEARING_PLAYBACK:-plughw:Headphones}"
FILE=$1
if [ -z "$FILE" ]; then
  echo "использование: $0 файл.mp3"
  ls -1 "$DIR"/*.mp3
  exit 1
fi
if [ ! -p "$FIFO" ]; then
  echo "нет $FIFO — сначала должна работать служба hearing-test"
  exit 1
fi
decode() {
  if command -v mpg123 >/dev/null 2>&1; then
    mpg123 -q -s -r 48000 --mono "$FILE"
  elif command -v ffmpeg >/dev/null 2>&1; then
    ffmpeg -v error -i "$FILE" -f s16le -ac 1 -ar 48000 -
  else
    echo "нужен mpg123 или ffmpeg" >&2
    exit 1
  fi
}
decode | tee "$FIFO" | aplay -q -D "$OUT" -f S16_LE -r 48000 -c 1
