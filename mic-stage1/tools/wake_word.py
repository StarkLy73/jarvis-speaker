"""Кодовое слово на одном ядре.

Читает несколько лучей, 16 кГц, s16, чередование по отсчётам.
Аргументы: ядро, fifo, азимуты лучей. Уверенность печатается как SCORE,
срабатывание — HIT.
"""
from __future__ import annotations

import importlib.util
import os
import sys
import time

sys.path.insert(0, "/opt/py64/usr/lib/python3.13/site-packages")
import numpy as np

STEP = 1280
SCOUT = 0.1
REFRACTORY_S = 2.0


def load_engine(wake_py: str, model_dir: str):
    spec = importlib.util.spec_from_file_location("jarvis_wake", wake_py)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.OwwEngine(
        {"jarvis": os.path.join(model_dir, "jarvis.onnx")},
        os.path.join(model_dir, "melspectrogram.onnx"),
        os.path.join(model_dir, "embedding_model.onnx"),
    )


def request_confirm(sample: int, score: float, azimuth: int) -> None:
    import fcntl

    fd = os.open("/tmp/wake-confirm.lock", os.O_CREAT | os.O_RDWR, 0o666)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if os.path.exists("/tmp/wake-confirm.busy") or os.path.exists("/tmp/wake-confirm.req"):
            return
        temporary = "/tmp/wake-confirm.req.tmp"
        with open(temporary, "w", encoding="ascii") as handle:
            handle.write(f"{sample} {score:.4f} {azimuth}\n")
        os.replace(temporary, "/tmp/wake-confirm.req")
        open("/tmp/wake-confirm.busy", "w", encoding="ascii").close()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def main() -> None:
    core = int(sys.argv[1])
    fifo = sys.argv[2]
    angles = [int(item) for item in sys.argv[3:]]
    os.sched_setaffinity(0, {core})
    wake_py = "/home/jarvis/jarvis-modular/hearing/wake.py"
    model_dir = "/home/jarvis/jarvis-modular/hearing/models"
    engines = [load_engine(wake_py, model_dir) for _ in angles]
    print("READY", flush=True)
    stream = open(fifo, "rb", buffering=0)
    buf = b""
    frame = STEP * len(angles) * 2
    heard = 0
    last_scout = 0.0
    window_max = 0.0
    window_angle = angles[0]
    window_t = time.monotonic()
    while True:
        chunk = stream.read(4096)
        if not chunk:
            break
        buf += chunk
        while len(buf) >= frame:
            pcm = np.frombuffer(buf[:frame], dtype="<i2").reshape(STEP, len(angles))
            buf = buf[frame:]
            heard += STEP
            best = 0
            best_score = -1.0
            for index, engine in enumerate(engines):
                score = float(engine.process(pcm[:, index].copy())["jarvis"])
                if score > best_score:
                    best_score = score
                    best = index
            now = time.monotonic()
            if best_score > window_max:
                window_max = best_score
                window_angle = angles[best]
            if now - window_t >= 0.5:
                print(f"SCORE {window_max:.3f} az={window_angle}", flush=True)
                window_max = 0.0
                window_t = now
            if best_score > SCOUT and now - last_scout >= REFRACTORY_S:
                last_scout = now
                print(f"SCOUT {best_score:.3f} az={angles[best]}", flush=True)
                request_confirm(heard, best_score, angles[best])


if __name__ == "__main__":
    main()
