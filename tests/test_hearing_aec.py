"""Эхо слуха: громкости, длинная задержка, тишина без забывания весов, двойной разговор."""
import array
import importlib.util
import math
import os
import sys

import numpy as np

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


aec = _load("hearing_aec", os.path.join(ROOT, "hearing", "aec.py"))
delay = _load("hearing_delay", os.path.join(ROOT, "hearing", "delay.py"))


def _load_refifo():
    import types
    root = types.ModuleType("jarvis_speaker")
    audio = types.ModuleType("jarvis_speaker.audio")
    levels = types.ModuleType("jarvis_speaker.audio.levels")
    levels.NoiseMeter = object
    root.audio = audio
    sys.modules["jarvis_speaker"] = root
    sys.modules["jarvis_speaker.audio"] = audio
    sys.modules["jarvis_speaker.audio.levels"] = levels
    return _load(
        "jarvis_speaker.audio.from_hearing",
        os.path.join(ROOT, "speaker", "jarvis_speaker", "audio", "from_hearing.py"),
    )


refifo = _load_refifo()

RATE = 16000


def _ir(n=480):
    rng = np.random.default_rng(1)
    h = rng.standard_normal(n).astype(np.float32) * np.exp(-np.arange(n) / (n / 5)).astype(np.float32)
    h[16] += 3.0
    h[70] += 1.2
    h[180] += 0.4
    h /= np.sqrt(np.sum(h * h))
    return h


def _music(n, gain, seed=0):
    rng = np.random.default_rng(seed)
    x = rng.standard_normal(n)
    x = np.convolve(x, np.ones(6) / 6, mode="same")
    env = 0.55 + 0.45 * np.abs(np.sin(2 * np.pi * 2 * np.arange(n) / RATE))
    return (0.2 * gain * x * env).astype(np.float32)


def _echo(ref, lag):
    h = _ir()
    y = np.convolve(ref, h).astype(np.float32)
    mic = np.zeros(len(ref), np.float32)
    if lag >= 0:
        mic[lag:] = y[: len(ref) - lag]
    else:
        src = y[-lag:]
        n = min(len(mic), len(src))
        mic[:n] = src[:n]
    return mic


def _run_bank(mic, ref, bank=None, on_jump=None, aligner=None):
    bank = bank or aec.MicBank(1, RATE)
    hop = bank.n
    out = []
    for i in range(0, len(mic) - hop + 1, hop):
        block = mic[i:i + hop]
        src = ref[i:i + hop]
        if aligner is None:
            y = bank.process(block[:, None], src, adapt=True)
        else:
            aligned, jumped = aligner.feed(src, block)
            block_d = aligner.delay_mics(block)
            if jumped and on_jump:
                on_jump(bank)
            if aligner.ready:
                y = bank.process(np.asarray(block_d, np.float32).reshape(-1, 1), aligned, adapt=True)
            else:
                y = block[:, None]
        out.append(np.asarray(y, np.float32).reshape(-1))
    return np.concatenate(out), bank


def _erle(mic, out, t0, t1):
    a, b = int(t0 * RATE), int(t1 * RATE)
    b = min(b, len(out), len(mic))
    return 10 * math.log10((np.mean(mic[a:b] ** 2) + 1e-15) / (np.mean(out[a:b] ** 2) + 1e-15))


def _first_good(mic, out, need=10.0, win=0.2):
    hop = int(0.05 * RATE)
    width = int(win * RATE)
    for i in range(0, len(out) - width, hop):
        er = _erle(mic, out, i / RATE, (i + width) / RATE)
        if er >= need:
            return i / RATE
    return None


def test_levels_and_speed():
    for db in (-36, -24, -12, -6, 0, 6):
        gain = 10 ** (db / 20)
        n = int(3.0 * RATE)
        ref = _music(n, gain, seed=2)
        mic = _echo(ref, 40)
        mic += np.float32(1e-5) * np.random.default_rng(3).standard_normal(n).astype(np.float32)
        out, bank = _run_bank(mic, ref)
        er = _erle(mic, out, 1.5, 2.8)
        assert er > 15, (db, er)
        when = _first_good(mic, out, 10.0)
        assert when is not None and when < 0.45, (db, when, er)
        assert bank.filters[0].adapted


def test_long_delay_is_found_and_cancelled():
    for lag_s in (0.18, 1.00, 1.50, -0.015):
        n = int(8.0 * RATE)
        ref = _music(n, 1.0, seed=4)
        mic = _echo(ref, int(lag_s * RATE))
        mic += np.float32(1e-5) * np.random.default_rng(5).standard_normal(n).astype(np.float32)
        aligner = delay.RefAlign(RATE)
        out, bank = _run_bank(mic, ref, aligner=aligner, on_jump=lambda b: b.forget_reference())
        assert aligner.ready, lag_s
        err_ms = abs(aligner.lag - int(lag_s * RATE)) / RATE * 1000
        assert err_ms < 25, (lag_s, aligner.lag, err_ms)
        er = _erle(mic, out, 5.5, 7.5)
        assert er > 12, (lag_s, er, err_ms)


def test_silence_keeps_weights_and_resumes():
    n = int(2.5 * RATE)
    ref = _music(n, 1.0, seed=6)
    mic = _echo(ref, 30)
    out, bank = _run_bank(mic, ref)
    assert _erle(mic, out, 1.6, 2.4) > 15
    saved = bank.filters[0].Wf.copy()
    updates = bank.filters[0].updates
    z = np.zeros(RATE, np.float32)
    _run_bank(z, z, bank=bank)
    assert np.array_equal(bank.filters[0].Wf, saved)
    assert bank.filters[0].updates == updates
    bank.park()
    assert np.array_equal(bank.filters[0].Wf, saved)
    ref2 = _music(int(1.5 * RATE), 1.0, seed=7)
    mic2 = _echo(ref2, 30)
    out2, bank = _run_bank(mic2, ref2, bank=bank)
    er = _erle(mic2, out2, 0.25, 1.3)
    assert er > 12, er


def test_double_talk_freezes_and_keeps_speech():
    n = int(4.0 * RATE)
    ref = _music(n, 1.0, seed=8)
    mic = _echo(ref, 24)
    rng = np.random.default_rng(9)
    near = np.zeros(n, np.float32)
    speech = rng.standard_normal(RATE).astype(np.float32)
    speech *= np.float32(0.12 / (np.sqrt(np.mean(speech ** 2)) + 1e-8))
    a, b = int(2.0 * RATE), int(3.0 * RATE)
    near[a:b] = speech
    heard = mic + near
    bank = aec.MicBank(1, RATE)
    hop = bank.n
    out = []
    frozen = None
    updates_at_speech = None
    updates_after = None
    for i in range(0, n - hop + 1, hop):
        if i == a:
            frozen = bank.filters[0].Wf.copy()
            updates_at_speech = bank.filters[0].updates
        y = bank.process(heard[i:i + hop, None], ref[i:i + hop], adapt=True)
        out.append(y.reshape(-1))
        if i + hop == b:
            updates_after = bank.filters[0].updates
            frozen_after = bank.filters[0].Wf.copy()
    out = np.concatenate(out)
    moved = np.max(np.abs(frozen_after - frozen))
    scale = np.max(np.abs(frozen)) + 1e-8
    assert moved / scale < 0.35, moved / scale
    assert updates_after - updates_at_speech < 16
    piece = out[a:b]
    keep = float(np.dot(piece, speech[:len(piece)])) / float(np.dot(speech, speech))
    assert keep > 0.7, keep
    assert _erle(mic, out, 3.3, 3.9) > 12


def test_quiet_dip_does_not_add_energy():
    """Громкая музыка, затем провал на 20 дБ и сжатие тракта. Остаток не громче микрофона."""
    loud_n = int(2.2 * RATE)
    dip_n = int(1.6 * RATE)
    ref = np.concatenate([
        _music(loud_n, 1.0, seed=11),
        _music(dip_n, 10 ** (-20 / 20), seed=12),
        _music(loud_n, 1.0, seed=13),
    ])
    mic = _echo(ref, 36)
    # На тихом месте динамик сжимает путь: линейная оценка была бы слишком большой.
    dip = slice(loud_n, loud_n + dip_n)
    mic[dip] *= np.float32(0.35)
    out, bank = _run_bank(mic, ref)
    er_dip = _erle(mic, out, 2.5, 3.6)
    er_back = _erle(mic, out, 4.6, 5.6)
    assert er_dip >= -0.4, er_dip
    assert er_back > 10, er_back
    plotted = 10 * math.log10((bank.filters[0].Smic + 1e-15) / (bank.filters[0].Sout + 1e-15))
    assert plotted >= -0.4, plotted


def test_collapse_puts_the_room_back():
    n = int(2.2 * RATE)
    ref = _music(n, 1.0, seed=15)
    mic = _echo(ref, 36)
    out, bank = _run_bank(mic, ref)
    assert _erle(mic, out, 1.4, 2.0) > 12
    flt = bank.filters[0]
    assert flt._kept is not None
    kept = flt._kept.copy()
    flt.W[:] = 0
    flt.Wf[:] = 0
    flt.scale = 0.0
    ref2 = _music(int(2.4 * RATE), 1.0, seed=16)
    mic2 = _echo(ref2, 36)
    out2, bank = _run_bank(mic2, ref2, bank=bank)
    # После возврата веса ещё чуть доучиваются, но это та же комната, не нуль.
    err = float(np.max(np.abs(flt.Wf - kept)))
    size = float(np.max(np.abs(kept))) + 1e-8
    assert err / size < 0.35, err / size
    assert _erle(mic2, out2, 1.6, 2.2) > 10


def test_locked_delay_ignores_a_few_milliseconds():
    aligner = delay.RefAlign(RATE)
    locked = int(0.10 * RATE)
    aligner._apply(locked)
    near = locked + int(0.003 * RATE)
    assert aligner._take_lag(near, 20.0) is False
    assert aligner.lag == locked
    far = locked + int(0.040 * RATE)
    assert aligner._take_lag(far, 20.0) is False
    assert aligner.lag == locked
    assert aligner._take_lag(far, 20.0) is True
    assert aligner.lag == far


def test_reference_resampler_keeps_time():
    fifo = refifo.RefFifo()
    whole = array.array("h", (int(20000 * math.sin(2 * math.pi * 440 * i / 44100)) for i in range(44100)))
    direct = fifo._to_48(whole.tobytes(), 44100, 1, 2)
    fifo2 = refifo.RefFifo()
    parts = []
    raw = whole.tobytes()
    for i in range(0, len(raw), 960 * 2):
        parts.append(fifo2._to_48(raw[i:i + 960 * 2], 44100, 1, 2))
    got = b"".join(parts)
    assert abs(len(direct) // 2 - 48000) <= 2
    assert abs(len(got) // 2 - len(direct) // 2) <= 2
    # 48 кГц: ни один отсчёт не пропадает
    fifo3 = refifo.RefFifo()
    pcm = array.array("h", range(-1000, 1000)).tobytes()
    out = b""
    step = 200
    raw = pcm
    for i in range(0, len(raw), step * 2):
        out += fifo3._to_48(raw[i:i + step * 2], 48000, 1, 2)
    assert out == pcm


if __name__ == "__main__":
    test_levels_and_speed()
    test_long_delay_is_found_and_cancelled()
    test_silence_keeps_weights_and_resumes()
    test_double_talk_freezes_and_keeps_speech()
    test_quiet_dip_does_not_add_energy()
    test_collapse_puts_the_room_back()
    test_locked_delay_ignores_a_few_milliseconds()
    test_reference_resampler_keeps_time()
    print("ok")
