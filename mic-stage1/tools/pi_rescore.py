"""Score the beams of the recording that is already on the speaker."""
import importlib.util
import sys

sys.path.insert(0, "/opt/py64/usr/lib/python3.13/site-packages")
import numpy as np

spec = importlib.util.spec_from_file_location("w", "/home/jarvis/jarvis-modular/hearing/wake.py")
wake = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wake)
root = "/home/jarvis/jarvis-modular/hearing/models"
engine = wake.OwwEngine(
    {"jarvis": root + "/jarvis.onnx"},
    root + "/melspectrogram.onnx",
    root + "/embedding_model.onnx",
)

import wave

with wave.open("/tmp/wake-live/residual.wav", "rb") as handle:
    raw = handle.readframes(handle.getnframes())
    channels = handle.getnchannels()
residual = np.frombuffer(raw, dtype="<i4").astype(np.float32).reshape(-1, channels) / 2147483648.0
half = 0.058298 / 2.0
pos = np.array([[half, half], [-half, half], [-half, -half], [half, -half]])
nfft, hop = 1024, 256
window = np.hanning(nfft).astype(np.float32)
frames = 1 + (len(residual) - nfft) // hop
spec_ch = np.empty((4, frames, nfft // 2 + 1), np.complex64)
index = np.arange(nfft)[None, :] + np.arange(frames)[:, None] * hop
for channel in range(4):
    spec_ch[channel] = np.fft.rfft(residual[:, channel][index] * window, axis=1)
learn = min(frames, int(4.0 * 48000 / hop))
observed = np.transpose(spec_ch[:, :learn, :], (1, 2, 0))
cov = np.einsum("fbc,fbd->bcd", observed, np.conj(observed)) / learn
eye = np.eye(4, dtype=np.complex64)
trace = np.trace(cov, axis1=1, axis2=2).real
cov = cov + (0.05 * trace / 4.0)[:, None, None] * eye
inverse = np.linalg.inv(cov)
freq = np.fft.rfftfreq(nfft, 1.0 / 48000.0)
taps = 96
cutoff = 0.90 / 3.0
n = np.arange(taps) - (taps - 1) / 2.0
fir = (2 * cutoff * np.sinc(2 * cutoff * n)).astype(np.float64)
fir *= np.hamming(taps)
fir /= fir.sum()


def decimate(x):
    y = np.convolve(np.asarray(x, np.float64), fir, mode="full")
    delay = (taps - 1) // 2
    return y[delay:delay + len(x)][::3].astype(np.float32)


def score_beam(beam):
    pcm16 = decimate(beam)
    peak = float(np.percentile(np.abs(pcm16), 99.5))
    gain = min(12.0, 0.35 / (peak + 1e-5))
    pcm = np.clip(pcm16 * gain * 32767.0, -32767, 32767).astype(np.int16)
    engine.reset()
    scores = []
    step = wake.STEP
    for i in range(0, len(pcm) - step + 1, step):
        scores.append(float(engine.process(pcm[i:i + step])["jarvis"]))
    return np.asarray(scores, np.float32)


words = (7.6, 11.0, 14.4)
combined = None
for azimuth in (180, 220, 260, 300, 320):
    radians = np.deg2rad(azimuth)
    delay = -(pos[:, 0] * np.cos(radians) + pos[:, 1] * np.sin(radians)) / 343.0 * 48000.0
    delay = delay.max() - delay
    phase = np.exp(-2j * np.pi * freq[:, None] * delay[None, :]).astype(np.complex64)
    solved = np.einsum("bij,bj->bi", inverse, phase)
    denom = np.einsum("bi,bi->b", np.conj(phase), solved) + 1e-12
    weights = (solved / denom[:, None]).astype(np.complex64)
    combined_spec = np.einsum("bc,tbc->tb", np.conj(weights), np.transpose(spec_ch, (1, 2, 0)))
    out = np.zeros(len(residual) + nfft, np.float32)
    weight = np.zeros_like(out)
    for frame in range(frames):
        start = frame * hop
        block = np.fft.irfft(combined_spec[frame]).astype(np.float32) * window
        out[start:start + nfft] += block
        weight[start:start + nfft] += window * window
    beam = out[:len(residual)] / np.maximum(weight[:len(residual)], 1e-3)
    scores = score_beam(beam)
    if combined is None:
        combined = scores
    else:
        m = min(len(combined), len(scores))
        combined = np.maximum(combined[:m], scores[:m])
    step = 1280
    parts = []
    for center in words:
        a = max(0, int((center - 0.9) * 16000 / step))
        b = min(len(scores), int((center + 1.1) * 16000 / step))
        parts.append(f"{float(scores[a:b].max()):.3f}")
    peak_i = int(np.argmax(scores))
    print(azimuth, "early", f"{float(scores[:int(5*16000/step)].max()):.3f}", "words", " ".join(parts),
          "peak", f"{float(scores[peak_i]):.3f}", "at", f"{peak_i * step / 16000:.2f}", flush=True)

m = len(combined)
step = 1280
parts = []
for center in words:
    a = max(0, int((center - 0.9) * 16000 / step))
    b = min(m, int((center + 1.1) * 16000 / step))
    parts.append(f"{float(combined[a:b].max()):.3f}")
print("max", " ".join(parts), flush=True)
