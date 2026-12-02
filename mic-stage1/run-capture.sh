#!/bin/sh
# Захват четырёх каналов. Если передан mp3, музыка идёт на динамик параллельно.
# usage: ./run-capture.sh <scenario> <seconds> [file.mp3]
set -eu
DIR=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
SCENARIO=${1:?сценарий}
SECONDS_N=${2:?секунды}
MUSIC=${3:-}
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
OUT="$DIR/recordings/${STAMP}_${SCENARIO}"
mkdir -p "$OUT"

amixer -c seeed4micvoicec scontents > "$OUT/mixer.txt"

PLAY_PID=""
stop_play() {
    if [ -n "$PLAY_PID" ]; then
        kill -- "-$PLAY_PID" 2>/dev/null || kill "$PLAY_PID" 2>/dev/null || true
        wait "$PLAY_PID" 2>/dev/null || true
        PLAY_PID=""
    fi
}
trap stop_play EXIT INT TERM

if [ -n "$MUSIC" ]; then
    # setsid: группа процессов = оболочка скрипта, её можно остановить целиком.
    setsid "$DIR/play-music.sh" "$MUSIC" >"$OUT/playback.log" 2>&1 &
    PLAY_PID=$!
    sleep 1
fi

(
    sleep 2
    echo "=== arecord -l ==="
    arecord -l
    echo "=== aplay -l ==="
    aplay -l
    echo "=== card0 playback status ==="
    cat /proc/asound/card0/pcm0p/sub0/status 2>/dev/null || echo missing
    echo "=== card1 capture status ==="
    cat /proc/asound/card1/pcm0c/sub0/status 2>/dev/null || echo missing
) > "$OUT/alsa_during.txt" &

"$DIR/build/stage1_capture" hw:1,0 "$OUT/capture.wav" "$OUT/metrics.csv" >"$OUT/run.log" 2>&1 &
CAP=$!
sleep "$SECONDS_N"
kill -TERM "$CAP" 2>/dev/null || true
wait "$CAP" || true

stop_play
trap - EXIT INT TERM

python3 "$DIR/tools/append_journal.py" \
    --scenario "$SCENARIO" \
    --stamp "$STAMP" \
    --record "$OUT" \
    --music "$MUSIC" \
    --journal "$DIR/journal/aec_journal.csv" \
    --markdown "$DIR/journal/aec_eval.md"
echo "RECORD $OUT"
