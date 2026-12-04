"""Самый громкий клип и один прогон без голоса: уровень подавления."""
import glob
import os
import subprocess

import numpy as np


def main() -> None:
    files = sorted(glob.glob("/tmp/clips/*.s16"))
    best_path = ""
    best_rms = -1.0
    for path in files:
        raw = np.fromfile(path, dtype="<i2")
        if raw.size == 0:
            continue
        rms = float(np.sqrt(np.mean(raw.astype(np.float64) ** 2)))
        peak = int(np.max(np.abs(raw)))
        print(f"{os.path.basename(path)} rms {rms:.0f} peak {peak}", flush=True)
        if rms > best_rms:
            best_rms = rms
            best_path = path
    if not best_path:
        raise SystemExit("no clips")
    print(f"LOUDEST {os.path.basename(best_path)} rms {best_rms:.0f}", flush=True)
    for index in range(1, 5):
        subprocess.check_call(
            ["amixer", "-q", "-c", "seeed4micvoicec", "cset", f"name=ADC{index} PGA gain", "24"]
        )
    out = "/tmp/loud-erle"
    subprocess.check_call(["rm", "-rf", out])
    os.makedirs(out)
    subprocess.check_call(
        [
            "/home/jarvis/mic-stage1/build/steer_pipeline",
            "hw:0,0",
            "plughw:Headphones",
            best_path,
            "10",
            out,
        ]
    )
    print("RUN_DONE", flush=True)


if __name__ == "__main__":
    main()
