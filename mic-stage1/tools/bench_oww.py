"""How many openWakeWord streams fit on one Pi core."""
import importlib.util
import sys
import time

sys.path.insert(0, "/opt/py64/usr/lib/python3.13/site-packages")
import numpy as np

spec = importlib.util.spec_from_file_location("w", "/home/jarvis/jarvis-modular/hearing/wake.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
root = "/home/jarvis/jarvis-modular/hearing/models"
count = int(sys.argv[1])
engines = [
    mod.OwwEngine(
        {"jarvis": root + "/jarvis.onnx"},
        root + "/melspectrogram.onnx",
        root + "/embedding_model.onnx",
    )
    for _ in range(count)
]
pcm = np.zeros(1280, np.int16)
steps = int(4.0 * 16000 / 1280)
t0 = time.monotonic()
for _ in range(steps):
    for engine in engines:
        engine.process(pcm.copy())
dt = time.monotonic() - t0
print(f"engines {count} audio 4.00 compute {dt:.2f}")
