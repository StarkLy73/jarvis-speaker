"""Два постфильтра остаточного эха на моно 16 кГц.

Оба получают уже сведённый луч и опору, выровненную по времени.
Классический — оценка мощности остатка по опоре и коэффициент по бинам,
с полом, чтобы не выесть тихую речь.
Нейронный — DTLN-AEC (128), предобученный на AEC Challenge: маска по спектру
микрофона и опоры, затем вторая сеть во временной области.
"""
from __future__ import annotations

import numpy as np


def align_reference(beam: np.ndarray, ref: np.ndarray, max_lag: int = 800) -> tuple[np.ndarray, int, float]:
    """Сдвигает опору так, чтобы она совпала с лучом. lag > 0 — опора позже."""
    beam = np.asarray(beam, np.float32).reshape(-1)
    ref = np.asarray(ref, np.float32).reshape(-1)
    n = min(len(beam), len(ref))
    if n < 4000:
        return ref[:n].copy(), 0, 0.0
    a = beam[:n] - float(beam[:n].mean())
    b = ref[:n] - float(ref[:n].mean())
    step = 4
    best_lag = 0
    best = 0.0
    for lag in range(-max_lag, max_lag + 1, step):
        if lag >= 0:
            aa, bb = a[lag:], b[: n - lag]
        else:
            aa, bb = a[: n + lag], b[-lag:]
        denom = float(np.dot(aa, aa) * np.dot(bb, bb)) ** 0.5 + 1e-12
        corr = float(np.dot(aa, bb)) / denom
        if abs(corr) > abs(best):
            best = corr
            best_lag = lag
    for lag in range(best_lag - step, best_lag + step + 1):
        if lag >= 0:
            aa, bb = a[lag:], b[: n - lag]
        else:
            aa, bb = a[: n + lag], b[-lag:]
        if len(aa) < 2000:
            continue
        denom = float(np.dot(aa, aa) * np.dot(bb, bb)) ** 0.5 + 1e-12
        corr = float(np.dot(aa, bb)) / denom
        if abs(corr) > abs(best):
            best = corr
            best_lag = lag
    if best_lag >= 0:
        aligned = np.concatenate([np.zeros(best_lag, np.float32), ref[: n - best_lag]])
    else:
        aligned = np.concatenate([ref[-best_lag:n], np.zeros(-best_lag, np.float32)])
    return aligned[:n], best_lag, best


def classical_res(beam: np.ndarray, ref: np.ndarray, over: float = 1.0, floor: float = 0.126) -> np.ndarray:
    """Спектральный постфильтр остатка.

    Коэффициент связи учится только в бинах, где луч ещё когерентен с опорой.
    Вычитание идёт по мощности, коэффициент — корень из неё, чтобы слабая речь
    в том же бине не вычиталась дважды. Ниже 140 Гц и выше 4000 Гц коэффициент 0.
    floor — нижний амплитудный коэффициент внутри речевой полосы.
    """
    beam = np.asarray(beam, np.float32).reshape(-1)
    ref = np.asarray(ref, np.float32).reshape(-1)
    n = min(len(beam), len(ref))
    beam = beam[:n]
    ref = ref[:n]
    nfft = 512
    hop = 128
    window = np.hanning(nfft).astype(np.float32)
    bins = nfft // 2 + 1
    # Дребезг корпуса ниже 140 Гц отсекается. Выше 4000 Гц тоже: там шипение
    # музыки, а жёсткий срез на 2800 Гц заодно съедает «с» в Jarvis.
    freq = np.fft.rfftfreq(nfft, 1.0 / 16000.0)
    voice_band = ((freq >= 140.0) & (freq <= 4000.0)).astype(np.float32)
    beta = np.full(bins, 1e-3, np.float32)
    py = np.zeros(bins, np.float32)
    px = np.zeros(bins, np.float32)
    cross = np.zeros(bins, np.complex64)
    out = np.zeros(n + nfft, np.float32)
    weight = np.zeros(n + nfft, np.float32)
    buf_b = np.zeros(nfft, np.float32)
    buf_r = np.zeros(nfft, np.float32)
    frames = 1 + max(0, (n - hop) // hop)
    for i in range(frames):
        start = i * hop
        buf_b[:-hop] = buf_b[hop:]
        buf_r[:-hop] = buf_r[hop:]
        chunk_b = beam[start:start + hop]
        chunk_r = ref[start:start + hop]
        if len(chunk_b) < hop:
            pad = np.zeros(hop, np.float32)
            pad[:len(chunk_b)] = chunk_b
            chunk_b = pad
            pad = np.zeros(hop, np.float32)
            pad[:len(chunk_r)] = chunk_r
            chunk_r = pad
        buf_b[-hop:] = chunk_b
        buf_r[-hop:] = chunk_r
        spec_b = np.fft.rfft(buf_b * window)
        spec_r = np.fft.rfft(buf_r * window)
        if float(np.dot(buf_r, buf_r)) < 1e-6 * nfft:
            restored = np.fft.irfft(spec_b * voice_band, n=nfft).astype(np.float32)
            out[start:start + nfft] += restored * window
            weight[start:start + nfft] += window * window
            continue
        pb = (np.abs(spec_b) ** 2).astype(np.float32)
        pr = (np.abs(spec_r) ** 2).astype(np.float32)
        py[:] = 0.8 * py + 0.2 * pb
        px[:] = 0.8 * px + 0.2 * pr
        cross[:] = 0.8 * cross + 0.2 * (spec_b * np.conj(spec_r))
        coh = (np.abs(cross) ** 2) / (py * px + 1e-12)
        echo_like = (coh > 0.35) & (px > 1e-10)
        ratio = pb / (px + 1e-12)
        beta[echo_like] = 0.98 * beta[echo_like] + 0.02 * np.minimum(ratio[echo_like], 4.0)
        residual = beta * px
        power_gain = (py - over * residual) / (py + 1e-8)
        gain = np.sqrt(np.clip(power_gain, floor * floor, 1.0)).astype(np.float32)
        gain *= voice_band
        restored = np.fft.irfft(spec_b * gain, n=nfft).astype(np.float32)
        out[start:start + nfft] += restored * window
        weight[start:start + nfft] += window * window
    weight = np.maximum(weight[:n], 1e-3)
    return (out[:n] / weight).astype(np.float32)


def dtln_aec(beam: np.ndarray, ref: np.ndarray, model_dir: str) -> np.ndarray:
    """DTLN-AEC, блок 512, шаг 128, как в исходном скрипте авторов."""
    import onnxruntime as ort
    from pathlib import Path

    root = Path(model_dir)
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    opts.inter_op_num_threads = 1
    opts.log_severity_level = 3
    prov = ["CPUExecutionProvider"]
    m1 = ort.InferenceSession(str(root / "model_128_1.onnx"), sess_options=opts, providers=prov)
    m2 = ort.InferenceSession(str(root / "model_128_2.onnx"), sess_options=opts, providers=prov)
    beam = np.asarray(beam, np.float32).reshape(-1)
    ref = np.asarray(ref, np.float32).reshape(-1)
    n = min(len(beam), len(ref))
    audio = beam[:n]
    lpb = ref[:n]
    block_len = 512
    block_shift = 128
    padding = np.zeros(block_len - block_shift, np.float32)
    audio = np.concatenate((padding, audio, padding))
    lpb = np.concatenate((padding, lpb, padding))
    states_1 = np.zeros((1, 2, 128, 2), np.float32)
    states_2 = np.zeros((1, 2, 128, 2), np.float32)
    in_buffer = np.zeros(block_len, np.float32)
    in_buffer_lpb = np.zeros(block_len, np.float32)
    out_buffer = np.zeros(block_len, np.float32)
    out_file = np.zeros(len(audio), np.float32)
    num_blocks = (len(audio) - (block_len - block_shift)) // block_shift
    for idx in range(num_blocks):
        in_buffer[:-block_shift] = in_buffer[block_shift:]
        in_buffer[-block_shift:] = audio[idx * block_shift:(idx + 1) * block_shift]
        in_buffer_lpb[:-block_shift] = in_buffer_lpb[block_shift:]
        in_buffer_lpb[-block_shift:] = lpb[idx * block_shift:(idx + 1) * block_shift]
        in_block_fft = np.fft.rfft(in_buffer).astype(np.complex64)
        in_mag = np.abs(in_block_fft).astype(np.float32).reshape(1, 1, -1)
        lpb_mag = np.abs(np.fft.rfft(in_buffer_lpb)).astype(np.float32).reshape(1, 1, -1)
        mask, states_1 = m1.run(None, {"input_3": in_mag, "input_5": states_1, "input_4": lpb_mag})
        estimated = np.fft.irfft(in_block_fft * mask).astype(np.float32).reshape(1, 1, -1)
        in_lpb = in_buffer_lpb.reshape(1, 1, -1)
        out_block, states_2 = m2.run(None, {"input_6": estimated, "input_8": states_2, "input_7": in_lpb})
        out_buffer[:-block_shift] = out_buffer[block_shift:]
        out_buffer[-block_shift:] = 0
        out_buffer += np.squeeze(out_block)
        out_file[idx * block_shift:(idx + 1) * block_shift] = out_buffer[:block_shift]
    predicted = out_file[(block_len - block_shift):(block_len - block_shift) + n]
    return predicted.astype(np.float32)
