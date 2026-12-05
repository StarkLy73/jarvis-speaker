"""Одна секунда вокруг срабатывания: 0,8 с до и 0,2 с после.

Веса лучей уже выучены на музыке. Здесь они применяются только к этой
секунде, затем постфильтр и openWakeWord. Кольцо зажигается, если
уверенность выросла.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import time

sys.path.insert(0, "/opt/py64/usr/lib/python3.13/site-packages")
import numpy as np

ANGLES = (180, 200, 220, 240, 260, 280, 300, 320)
ROOM = (0, 45, 90, 135, 180, 225, 270, 315)
SNAP = "/tmp/wake-snap.f32"
META = "/tmp/wake-snap.meta"
BUSY = "/tmp/wake-confirm.busy"
WEIGHTS = "/tmp/wake-mvdr.bin"
LED_PY = "/home/jarvis/mic-stage1/tools/led_azimuth.py"
POST = "/home/jarvis/mic-stage1/tools/postfilter.py"


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def decimate(x):
    taps = 96
    cutoff = 0.90 / 3.0
    n = np.arange(taps) - (taps - 1) / 2.0
    fir = (2 * cutoff * np.sinc(2 * cutoff * n)).astype(np.float64)
    fir *= np.hamming(taps)
    fir /= fir.sum()
    y = np.convolve(np.asarray(x, np.float64), fir, mode="full")
    delay = (taps - 1) // 2
    return y[delay:delay + len(x)][::3].astype(np.float32)


def apply_weights(residual, weights):
    nfft, hop = 512, 256
    window = 0.5 - 0.5 * np.cos(2.0 * np.pi * np.arange(nfft) / (nfft - 1))
    window = window.astype(np.float32)
    beams = weights.shape[0]
    hist = np.zeros((4, nfft), np.float32)
    acc = np.zeros((beams, nfft), np.float32)
    wsum = np.zeros(nfft, np.float32)
    out = np.zeros((beams, len(residual)), np.float32)
    pos = 0
    while pos + hop <= len(residual):
        hist[:, : nfft - hop] = hist[:, hop:]
        hist[:, nfft - hop:] = residual[pos:pos + hop].T
        spec = np.fft.fft(hist * window, axis=1).astype(np.complex64)
        folded = np.einsum("bkc,ck->bk", np.conj(weights), spec[:, : weights.shape[1]])
        full = np.zeros((beams, nfft), np.complex64)
        full[:, : weights.shape[1]] = folded
        full[:, weights.shape[1] - 1] = full[:, weights.shape[1] - 1].real
        for k in range(1, weights.shape[1] - 1):
            full[:, nfft - k] = np.conj(full[:, k])
        block = np.fft.ifft(full, axis=1).real.astype(np.float32) * window
        acc += block
        wsum += window * window
        out[:, pos:pos + hop] = acc[:, :hop] / np.maximum(wsum[:hop], 1.0e-3)
        acc[:, : nfft - hop] = acc[:, hop:]
        acc[:, nfft - hop:] = 0.0
        wsum[: nfft - hop] = wsum[hop:]
        wsum[nfft - hop:] = 0.0
        pos += hop
    return out


def das_beams(residual, angles):
    half = 0.058298 / 2.0
    pos = np.array([[half, half], [-half, half], [-half, -half], [half, -half]])
    n = len(residual)
    grid = np.arange(n)
    out = []
    for azimuth in angles:
        radians = np.deg2rad(azimuth)
        delay = -(pos[:, 0] * np.cos(radians) + pos[:, 1] * np.sin(radians)) / 343.0 * 48000.0
        delay = delay.max() - delay
        acc = np.zeros(n, np.float32)
        for channel in range(4):
            acc += np.interp(grid - delay[channel], grid, residual[:, channel], left=0.0, right=0.0)
        out.append(acc * np.float32(0.25))
    return out


def beam_score(engine, pcm, step):
    engine.reset()
    best = 0.0
    for i in range(0, len(pcm) - step + 1, step):
        score = float(engine.process(pcm[i:i + step])["jarvis"])
        if score > best:
            best = score
    return best


def analyse(engine, post, step, mode):
    raw = np.fromfile(SNAP, dtype="<f4")
    os.remove(SNAP)
    if raw.size != 48000 * 5:
        return 0.0, 0
    frame = raw.reshape(48000, 5)
    angles = ROOM if mode == "room" else ANGLES
    if mode == "room":
        beams = das_beams(frame[:, :4], angles)
    else:
        blob = open(WEIGHTS, "rb").read()
        dims = np.frombuffer(blob[:12], dtype="<i4")
        coeff = np.frombuffer(blob[12:], dtype="<f4").copy().view(np.complex64)
        coeff = coeff.reshape(int(dims[0]), int(dims[1]), int(dims[2]))
        beams = apply_weights(frame[:, :4], coeff)
    ref16 = decimate(frame[:, 4])
    best = 0.0
    azimuth = angles[0]
    for index, beam in enumerate(beams):
        mic16 = decimate(beam)
        n = min(len(mic16), len(ref16))
        aligned, _, _ = post.align_reference(mic16[:n], ref16[:n])
        cleaned = post.classical_res(mic16[:n], aligned)
        peak = float(np.percentile(np.abs(cleaned), 99.5))
        gain = min(12.0, 0.35 / (peak + 1.0e-5))
        pcm = np.clip(cleaned * gain * 32767.0, -32767, 32767).astype(np.int16)
        score = beam_score(engine, pcm, step)
        if score > best:
            best = score
            azimuth = angles[index]
    return best, azimuth


def flash(azimuth: int) -> None:
    import fcntl

    fd = os.open("/tmp/wake-led.lock", os.O_CREAT | os.O_RDWR, 0o666)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        subprocess.run(["/usr/bin/python3", LED_PY, str(azimuth)], timeout=2, check=False)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    time.sleep(1.0)
    fd = os.open("/tmp/wake-led.lock", os.O_CREAT | os.O_RDWR, 0o666)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        subprocess.run(["/usr/bin/python3", LED_PY, "off"], timeout=2, check=False)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def clear_busy() -> None:
    try:
        os.remove(BUSY)
    except OSError:
        pass


def main() -> None:
    os.sched_setaffinity(0, {1})
    wake = load("/home/jarvis/jarvis-modular/hearing/wake.py", "wake")
    post = load(POST, "post")
    root = "/home/jarvis/jarvis-modular/hearing/models"
    engine = wake.OwwEngine(
        {"jarvis": root + "/jarvis.onnx"},
        root + "/melspectrogram.onnx",
        root + "/embedding_model.onnx",
    )
    print("READY", flush=True)
    while True:
        if not os.path.isfile(META):
            time.sleep(0.05)
            continue
        text = open(META, encoding="ascii").read().strip()
        os.remove(META)
        try:
            parts = text.split()
            mode = parts[3] if len(parts) > 3 else "music"
            if text.startswith("MISS") or not os.path.isfile(SNAP) or (mode != "room" and not os.path.isfile(WEIGHTS)):
                print(text or "MISS", flush=True)
                try:
                    os.remove(SNAP)
                except OSError:
                    pass
                continue
            scout = float(parts[1])
            score, azimuth = analyse(engine, post, wake.STEP, mode)
            print(f"CONFIRM {score:.3f} az={azimuth} scout={scout:.3f}", flush=True)
            if score > scout:
                flash(azimuth)
        except Exception as exc:
            print(f"CONFIRM error {exc}", flush=True)
        finally:
            clear_busy()


if __name__ == "__main__":
    main()
