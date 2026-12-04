#!/bin/sh
set -eu
mpg123 -q -m -r 48000 -w /tmp/music.wav "/home/jarvis/hearing-fw/test_music/04  Lewis Capaldi - Someone You Loved.mp3"
python3 - << 'PY'
import wave
w = wave.open("/tmp/music.wav")
print("wav", w.getnchannels(), w.getframerate(), w.getsampwidth(), w.getnframes())
raw = w.readframes(w.getnframes())
open("/tmp/music.s16", "wb").write(raw)
print("s16_samples", len(raw) // 2)
PY
mkdir -p /tmp/aec-music
cd /home/jarvis/mic-stage1
./build/aec_pipeline hw:1,0 plughw:Headphones /tmp/music.s16 18 /tmp/aec-music
echo RECORD_DONE
ls -lh /tmp/aec-music
