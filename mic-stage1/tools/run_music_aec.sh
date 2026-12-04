#!/bin/sh
set -eu
amixer -c seeed4micvoicec sget 'ADC1 PGA gain'
amixer -c seeed4micvoicec sget 'CH1 digital volume'
i=1
while [ "$i" -le 4 ]; do
  amixer -q -c seeed4micvoicec cset name="ADC${i} PGA gain" 24
  i=$((i + 1))
done
amixer -c seeed4micvoicec sget 'ADC1 PGA gain'
if [ ! -f /tmp/music.wav ]; then
  mpg123 -q -m -r 48000 -w /tmp/music.wav "/home/jarvis/hearing-fw/test_music/04  Lewis Capaldi - Someone You Loved.mp3"
fi
python3 - << 'PY'
import wave
w = wave.open("/tmp/music.wav")
open("/tmp/music.s16", "wb").write(w.readframes(w.getnframes()))
print("s16_ready", w.getnframes())
PY
mkdir -p /tmp/aec-music3
cd /home/jarvis/mic-stage1
./build/aec_pipeline hw:1,0 plughw:Headphones /tmp/music.s16 18 /tmp/aec-music3
python3 - << 'PY'
import csv, math
rows = list(csv.DictReader(open("/tmp/aec-music3/sync.csv")))
print("acoustic", ",".join(r["acoustic"] for r in rows))
for ch in range(4):
    vals = [float(r["erle%d" % ch]) for r in rows if float(r["t_s"]) >= 3]
    lin = sum(10 ** (-v / 10) for v in vals) / len(vals)
    print("ch%d power_erle=%.1f min=%.1f" % (ch, -10 * math.log10(lin), min(vals)))
    print("  " + ",".join("%.1f" % v for v in vals))
PY
