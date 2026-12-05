"""Upload the live wake-word sources to the Pi."""
from __future__ import annotations

import base64
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pi_serial import Pi

ROOT = Path(__file__).resolve().parents[1]
FILES = [
    (ROOT / "mic-stage1" / "include" / "subband_aec.hpp", "/home/jarvis/mic-stage1/include/subband_aec.hpp"),
    (ROOT / "mic-stage1" / "include" / "speech_sector.hpp", "/home/jarvis/mic-stage1/include/speech_sector.hpp"),
    (ROOT / "mic-stage1" / "include" / "room_beams.hpp", "/home/jarvis/mic-stage1/include/room_beams.hpp"),
    (ROOT / "mic-stage1" / "include" / "wake_front.hpp", "/home/jarvis/mic-stage1/include/wake_front.hpp"),
    (ROOT / "mic-stage1" / "src" / "steer_pipeline.cpp", "/home/jarvis/mic-stage1/src/steer_pipeline.cpp"),
    (ROOT / "mic-stage1" / "tools" / "wake_word.py", "/home/jarvis/mic-stage1/tools/wake_word.py"),
    (ROOT / "mic-stage1" / "tools" / "led_azimuth.py", "/home/jarvis/mic-stage1/tools/led_azimuth.py"),
    (ROOT / "mic-stage1" / "tools" / "confirm_wake.py", "/home/jarvis/mic-stage1/tools/confirm_wake.py"),
]


def push(pi: Pi, src: Path, dst: str) -> None:
    payload = base64.b64encode(src.read_bytes()).decode("ascii")
    remote = dst + ".b64"
    pi.run(f"rm -f {remote}", timeout=8)
    step = 700
    for i in range(0, len(payload), step):
        pi.run("printf '%s' '" + payload[i:i + step] + f"' >> {remote}", timeout=8)
    print(pi.run(f"base64 -d {remote} > {dst} && rm -f {remote} && wc -c {dst}", timeout=15), flush=True)


def main() -> None:
    pi = Pi()
    try:
        pi.login()
        for src, dst in FILES:
            print("upload", src.name, src.stat().st_size, flush=True)
            push(pi, src, dst)
    finally:
        pi.close()


if __name__ == "__main__":
    main()
