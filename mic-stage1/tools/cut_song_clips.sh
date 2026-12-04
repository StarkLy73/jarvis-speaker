#!/bin/bash
# 12 секунд с 40–60 с от начала. Две песни дополнительно с более позднего куска:
# в каталоге только восемь треков.
set -e
mkdir -p /tmp/clips
python3 - << 'PY'
import glob
import os
import subprocess

songs = sorted(glob.glob("/tmp/songs/*.mp3"))
offsets = [40, 43, 46, 49, 52, 55, 58, 60]
plan = list(zip(songs, offsets))
plan.append((songs[0], 80))
plan.append((songs[1], 95))
with open("/tmp/clips/plan.txt", "w", encoding="utf-8") as handle:
    for index, (path, sec) in enumerate(plan, 1):
        frames = int(sec * 44100 / 1152)
        out = f"/tmp/clips/{index:02d}.s16"
        print(f"CUT {index:02d} +{sec}s {os.path.basename(path)}", flush=True)
        src = subprocess.Popen(
            ["mpg123", "-q", "-s", "-r", "48000", "--mono", "-k", str(frames), path],
            stdout=subprocess.PIPE,
        )
        data = src.stdout.read(48000 * 2 * 12)
        src.kill()
        src.wait()
        with open(out, "wb") as raw:
            raw.write(data)
        print(f"SIZE {len(data)}", flush=True)
        handle.write(f"{index:02d}.s16\t{sec}\t{os.path.basename(path)}\n")
print("CLIPS_READY", flush=True)
PY
