"""Одинаковые записи луча прогоняются через оба постфильтра и openWakeWord.

Сравнение честное: один и тот же луч, одна и та же опора, одно усиление
перед детектором. Усиление берётся по тихой записи, чтобы «Jarvis» попал
в рабочий уровень модели, и тем же числом умножается музыка.
"""
from __future__ import annotations

import importlib.util
import sys
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wake = _load("jarvis_wake", ROOT / "hearing" / "wake.py")
post = _load("jarvis_post", Path(__file__).resolve().parent / "postfilter.py")
OwwEngine = wake.OwwEngine
STEP = wake.STEP
align_reference = post.align_reference
classical_res = post.classical_res
dtln_aec = post.dtln_aec

MODEL_DIR = ROOT / "hearing" / "models"
DTLN_DIR = Path(__file__).resolve().parent / "dtln"
def phrase_bursts(phrase: np.ndarray, rate: int = 16000) -> list[tuple[float, float]]:
    """Участки фразы, где в файле воспроизведения есть голос."""
    hop = int(0.05 * rate)
    env = np.array([
        float(np.sqrt(np.mean(phrase[i:i + hop] ** 2)))
        for i in range(0, len(phrase) - hop, hop)
    ])
    thr = float(env.max()) * 0.25
    bursts = []
    active = False
    start = 0
    for i, loud in enumerate(env > thr):
        if loud and not active:
            start = i
            active = True
        if active and not loud:
            bursts.append((start * 0.05, i * 0.05))
            active = False
    if active:
        bursts.append((start * 0.05, len(env) * 0.05))
    return bursts


def read_beam(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        raw = w.readframes(w.getnframes())
        ch = w.getnchannels()
        sw = w.getsampwidth()
    if sw == 4:
        x = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
    elif sw == 2:
        x = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    else:
        raise SystemExit(f"неизвестный формат {path}")
    if ch > 1:
        x = x.reshape(-1, ch)[:, 0]
    return np.array(x, dtype=np.float32, copy=True)


def read_ref(path: Path) -> np.ndarray:
    raw = path.read_bytes()
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0


def decimate_48_to_16(x: np.ndarray) -> np.ndarray:
    taps = 96
    cutoff = 0.90 / 3.0
    n = np.arange(taps) - (taps - 1) / 2.0
    h = (2 * cutoff * np.sinc(2 * cutoff * n)).astype(np.float64)
    h *= np.hamming(taps)
    h /= h.sum()
    y = np.convolve(np.asarray(x, np.float64), h, mode="full")
    delay = (taps - 1) // 2
    y = y[delay:delay + len(x)]
    return y[::3].astype(np.float32)


def resample_phrase(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        raw = w.readframes(w.getnframes())
        rate = w.getframerate()
        x = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if rate == 16000:
        return x
    dur = len(x) / rate
    t_old = np.arange(len(x)) / rate
    t_new = np.arange(int(dur * 16000)) / 16000.0
    return np.interp(t_new, t_old, x).astype(np.float32)


def playback_offset(beam: np.ndarray, phrase: np.ndarray, bursts: list[tuple[float, float]]) -> int:
    """На сколько отсчётов 16 кГц начало файла позже начала луча.

    Берётся первое совпадение первого слова, а не самое громкое повторение.
    """
    start, end = bursts[0]
    kernel = phrase[int(start * 16000):int(end * 16000)]
    kernel = kernel - float(kernel.mean())
    search = beam - float(beam.mean())
    corr = np.correlate(search, kernel, mode="valid")
    mag = np.abs(corr)
    thresh = float(mag.max()) * 0.55
    peaks = [
        i for i in range(1, len(mag) - 1)
        if mag[i] >= thresh and mag[i] >= mag[i - 1] and mag[i] >= mag[i + 1]
    ]
    lag = peaks[0] if peaks else int(np.argmax(mag))
    return lag - int(start * 16000)


def scores_of(pcm: np.ndarray, engine: OwwEngine) -> np.ndarray:
    engine.reset()
    pcm = np.asarray(pcm, np.int16).reshape(-1)
    out = []
    for i in range(0, len(pcm) - STEP + 1, STEP):
        sc = engine.process(pcm[i:i + STEP])
        out.append(float(next(iter(sc.values()))))
    return np.asarray(out, np.float32)


def to_pcm(x: np.ndarray, gain: float) -> np.ndarray:
    y = np.clip(np.asarray(x, np.float32) * gain * 32767.0, -32767, 32767)
    return y.astype(np.int16)


def window_peaks(scores: np.ndarray, offset: int, bursts: list[tuple[float, float]], margin: float = 0.35) -> list[float]:
    peaks = []
    for start, end in bursts:
        a = int((offset / 16000.0 + start - margin) * 16000 / STEP)
        b = int((offset / 16000.0 + end + margin) * 16000 / STEP)
        a = max(0, a)
        b = min(len(scores), max(a + 1, b))
        peaks.append(float(scores[a:b].max()) if b > a else 0.0)
    return peaks


def main():
    if len(sys.argv) != 4:
        print("usage: eval_wake.py <quiet_dir> <music_dir> <jarvis.wav>")
        return 2
    quiet = Path(sys.argv[1])
    music = Path(sys.argv[2])
    phrase = resample_phrase(Path(sys.argv[3]))
    bursts = phrase_bursts(phrase)
    print("bursts", [(round(a, 2), round(b, 2)) for a, b in bursts])
    engine = OwwEngine(
        {"jarvis": MODEL_DIR / "jarvis.onnx"},
        MODEL_DIR / "melspectrogram.onnx",
        MODEL_DIR / "embedding_model.onnx",
    )

    def prepare(folder: Path):
        beam = decimate_48_to_16(read_beam(folder / "beam.wav"))
        ref = decimate_48_to_16(read_ref(folder / "aligned_ref.s16"))
        n = min(len(beam), len(ref))
        ref, lag, corr = align_reference(beam[:n], ref[:n])
        print(f"{folder.name}: samples {n} ref_lag {lag} corr {corr:.3f} beam_rms {np.sqrt(np.mean(beam[:n]**2)):.5f}")
        return beam[:n], ref

    q_beam, q_ref = prepare(quiet)
    m_beam, m_ref = prepare(music)
    offset = playback_offset(q_beam, phrase, bursts)
    print(f"phrase offset {offset / 16000:.2f} s")
    speech = []
    for start, end in bursts:
        a = offset + int((start - 0.1) * 16000)
        b = offset + int((end + 0.2) * 16000)
        a = max(0, min(a, len(q_beam) - 1))
        b = max(a + 1, min(b, len(q_beam)))
        speech.append(q_beam[a:b])
    joined = np.concatenate(speech) if speech else q_beam
    gain = 0.05 / (float(np.sqrt(np.mean(joined ** 2))) + 1e-8)
    print(f"wake gain {gain:.1f}")

    variants = ("raw", "classical", "dtln")
    for label, beam, ref in (("quiet", q_beam, q_ref), ("music", m_beam, m_ref)):
        processed = {
            "raw": beam,
            "classical": classical_res(beam, ref),
            "dtln": dtln_aec(beam, ref, str(DTLN_DIR)),
        }
        print(f"\n{label}")
        print(f"{'call':>6} " + " ".join(f"{name:>10}" for name in variants))
        columns = {}
        for name in variants:
            y = processed[name]
            rms_in = float(np.sqrt(np.mean(beam ** 2)) + 1e-12)
            rms_out = float(np.sqrt(np.mean(y ** 2)) + 1e-12)
            print(f"  {name} level {20*np.log10(rms_out/rms_in):+.1f} dB")
            columns[name] = window_peaks(scores_of(to_pcm(y, gain), engine), offset, bursts)
        hits = {name: 0 for name in variants}
        n_calls = len(bursts)
        for i in range(n_calls):
            row = [columns[name][i] for name in variants]
            print(f"{i+1:6d} " + " ".join(f"{v:10.3f}" for v in row))
            for name, value in zip(variants, row):
                if value >= 0.5:
                    hits[name] += 1
        print("hits>=0.5 " + " ".join(f"{name} {hits[name]}/{n_calls}" for name in variants))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
