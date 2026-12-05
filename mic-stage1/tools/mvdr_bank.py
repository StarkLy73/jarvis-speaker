"""Three MVDR beams on the side opposite the speaker, max openWakeWord score.

The loudspeaker sits on one side of the square. A single delay-and-sum look
misses a repeat when the chorus spatial image shifts. Each beam is an MVDR
null toward the echo covariance learned on the first seconds of music, steered
to a different azimuth. The detector keeps the highest score.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def read_residual(path: Path) -> np.ndarray:
    import wave

    with wave.open(str(path), "rb") as handle:
        raw = handle.readframes(handle.getnframes())
        channels = handle.getnchannels()
        x = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
    return x.reshape(-1, channels)


def mvdr_beams(residual: np.ndarray, angles: tuple[float, ...], learn_s: float = 4.0) -> list[np.ndarray]:
    """Narrowband MVDR. Noise covariance is the echo residual at the start."""
    residual = np.asarray(residual, np.float32)
    n = len(residual)
    nfft, hop = 1024, 256
    window = np.hanning(nfft).astype(np.float32)
    frames = 1 + (n - nfft) // hop
    index = np.arange(nfft)[None, :] + np.arange(frames)[:, None] * hop
    spec = np.empty((4, frames, nfft // 2 + 1), np.complex64)
    for channel in range(4):
        spec[channel] = np.fft.rfft(residual[:, channel][index] * window, axis=1)
    learn = min(frames, max(8, int(learn_s * 48000 / hop)))
    observed = np.transpose(spec[:, :learn, :], (1, 2, 0))
    cov = np.einsum("fbc,fbd->bcd", observed, np.conj(observed)) / learn
    eye = np.eye(4, dtype=np.complex64)
    trace = np.trace(cov, axis1=1, axis2=2).real
    cov = cov + (0.05 * trace / 4.0)[:, None, None] * eye
    inverse = np.linalg.inv(cov)
    half = 0.058298 / 2.0
    pos = np.array([[half, half], [-half, half], [-half, -half], [half, -half]])
    freq = np.fft.rfftfreq(nfft, 1.0 / 48000.0)
    beams = []
    for azimuth in angles:
        radians = np.deg2rad(azimuth)
        delay = -(pos[:, 0] * np.cos(radians) + pos[:, 1] * np.sin(radians)) / 343.0 * 48000.0
        delay = delay.max() - delay
        phase = -2.0 * np.pi * freq[:, None] * delay[None, :]
        steer = np.exp(1j * phase).astype(np.complex64)
        solved = np.einsum("bij,bj->bi", inverse, steer)
        denom = np.einsum("bi,bi->b", np.conj(steer), solved) + 1e-12
        weights = (solved / denom[:, None]).astype(np.complex64)
        combined = np.einsum("bc,tbc->tb", np.conj(weights), np.transpose(spec, (1, 2, 0)))
        out = np.zeros(n + nfft, np.float32)
        weight = np.zeros(n + nfft, np.float32)
        for frame in range(frames):
            start = frame * hop
            block = np.fft.irfft(combined[frame]).astype(np.float32) * window
            out[start:start + nfft] += block
            weight[start:start + nfft] += window * window
        beams.append((out[:n] / np.maximum(weight[:n], 1e-3)).astype(np.float32))
    return beams


def score_series(pcm16: np.ndarray, engine, step: int) -> np.ndarray:
    engine.reset()
    scores = []
    for i in range(0, len(pcm16) - step + 1, step):
        scores.append(float(next(iter(engine.process(pcm16[i:i + step]).values()))))
    return np.asarray(scores, np.float32)


def detector_scores(residual: np.ndarray, reference: np.ndarray,
                     angles=(160.0, 200.0, 220.0, 240.0, 260.0)) -> np.ndarray:
    post = _load(ROOT / "mic-stage1" / "tools" / "postfilter.py", "post")
    wake = _load(ROOT / "hearing" / "wake.py", "wake")
    ev = _load(ROOT / "mic-stage1" / "tools" / "eval_wake.py", "ev")
    models = ROOT / "hearing" / "models"
    engine = wake.OwwEngine(
        {"jarvis": models / "jarvis.onnx"},
        models / "melspectrogram.onnx",
        models / "embedding_model.onnx",
    )
    step = wake.STEP
    ref16 = ev.decimate_48_to_16(reference)
    series = []
    for beam in mvdr_beams(residual, angles):
        mic16 = ev.decimate_48_to_16(beam)
        n = min(len(mic16), len(ref16))
        aligned, _, _ = post.align_reference(mic16[:n], ref16[:n])
        cleaned = post.classical_res(mic16[:n], aligned)
        peak = float(np.percentile(np.abs(cleaned), 99.5))
        gain = min(12.0, 0.35 / (peak + 1e-5))
        pcm = np.clip(cleaned * gain * 32767.0, -32767, 32767).astype(np.int16)
        series.append(score_series(pcm, engine, step))
    length = min(len(item) for item in series)
    return np.maximum.reduce([item[:length] for item in series])


def main() -> None:
    import sys

    folder = Path(sys.argv[1])
    residual = read_residual(folder / "residual.wav")
    reference = np.fromfile(folder / "aligned_ref.s16", dtype="<i2").astype(np.float32) / 32768.0
    n = min(len(residual), len(reference))
    scores = detector_scores(residual[:n], reference[:n])
    step = 1280
    early = float(scores[: int(5.0 * 16000 / step)].max())
    print(f"early {early:.3f} global {float(scores.max()):.3f}")
    for center in [float(item) for item in sys.argv[2:]]:
        a = max(0, int((center - 0.9) * 16000 / step))
        b = min(len(scores), int((center + 1.1) * 16000 / step))
        print(f"{center:.2f} {float(scores[a:b].max()):.3f}")


if __name__ == "__main__":
    main()
