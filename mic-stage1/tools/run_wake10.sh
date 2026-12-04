#!/bin/bash
for i in 1 2 3 4; do
  amixer -q -c seeed4micvoicec cset name="ADC${i} PGA gain" 31
done
mkdir -p /tmp/wake-user-m10
cd /home/jarvis/mic-stage1
./build/steer_pipeline hw:1,0 plughw:Headphones /tmp/music.s16 40 /tmp/wake-user-m10
status=$?
for i in 1 2 3 4; do
  amixer -q -c seeed4micvoicec cset name="ADC${i} PGA gain" 24
done
exit $status
