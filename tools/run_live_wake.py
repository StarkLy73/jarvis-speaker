"""0 dB playback, speech aim, and openWakeWord on the speaker."""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pi_serial import Pi

WAV = Path(__file__).resolve().parents[1] / "Дополение" / "Запись кодового слова.wav"


def main() -> None:
    pi = Pi()
    play = None
    try:
        pi.login()
        print(pi.run("amixer -c 1 sset PCM 0dB"), flush=True)
        print(pi.run("pkill -f steer_pipeline || true; pkill -f wake_word.py || true; pkill -f confirm_wake.py || true; sleep 0.4; rm -f /tmp/wake-a.fifo /tmp/wake-b.fifo /tmp/wake-hits.txt /tmp/wake-pipe.log /tmp/wake-confirm.req /tmp/wake-confirm.busy /tmp/wake-snap.meta /tmp/wake-snap.f32; mkfifo /tmp/wake-a.fifo; mkfifo /tmp/wake-b.fifo; mkdir -p /tmp/wake-live; echo PREP_OK"), flush=True)
        print(pi.run("setsid /opt/py64/usr/bin/python3.13 /home/jarvis/mic-stage1/tools/wake_word.py 1 /tmp/wake-a.fifo 180 200 220 240 >>/tmp/wake-hits.txt 2>&1 </dev/null & setsid /opt/py64/usr/bin/python3.13 /home/jarvis/mic-stage1/tools/wake_word.py 3 /tmp/wake-b.fifo 260 280 300 320 >>/tmp/wake-hits.txt 2>&1 </dev/null & setsid /opt/py64/usr/bin/python3.13 /home/jarvis/mic-stage1/tools/confirm_wake.py >>/tmp/wake-hits.txt 2>&1 </dev/null & echo PY_STARTED"), flush=True)
        ready = ""
        for _ in range(50):
            ready = pi.run("cat /tmp/wake-hits.txt || true")
            if ready.count("READY") >= 3 or "Traceback" in ready:
                break
            time.sleep(1)
        print("DETECTOR", ready, flush=True)
        if ready.count("READY") < 3:
            return
        print(pi.run("setsid /home/jarvis/mic-stage1/build/steer_pipeline hw:0,0 plughw:Headphones /tmp/clips/03.s16 20 /tmp/wake-live >/tmp/wake-pipe.log 2>&1 </dev/null & echo PIPE_STARTED"), flush=True)
        play = subprocess.Popen([sys.executable, str(Path(__file__).with_name("play_wake.py")), str(WAV), "12", "6"])
        time.sleep(23)
        print("--- HITS ---", flush=True)
        print(pi.run("cat /tmp/wake-hits.txt", timeout=15), flush=True)
        print("--- PIPE ---", flush=True)
        print(pi.run("cat /tmp/wake-pipe.log", timeout=15), flush=True)
        print("--- VOL ---", flush=True)
        print(pi.run("amixer -c 1 sget PCM"), flush=True)
    finally:
        if play is not None:
            play.wait(timeout=30)
        pi.close()


if __name__ == "__main__":
    main()
