"""Настройка комнаты: тестовый звук снимает тракт, музыка его только по громкости двигает."""
import os
import sys
import types

import numpy as np

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
if "fcntl" not in sys.modules:
    _fcntl = types.ModuleType("fcntl")
    _fcntl.fcntl = lambda *a, **k: None
    sys.modules["fcntl"] = _fcntl

from hearing.aec import MicBank  # noqa: E402
from hearing.delay import RefAlign  # noqa: E402
from hearing.dsp import OUT_RATE, LinearPhaseDecimator, decimate_block  # noqa: E402
from hearing.refine import PostFilter  # noqa: E402
from hearing.room import (  # noqa: E402
    PRE_S,
    RATE,
    align_ref,
    make_probe,
    probe_pcm,
    Room,
    _corr,
)


def _ir(n, peak, seed):
    rng = np.random.default_rng(seed)
    h = np.zeros(n, np.float32)
    h[peak] = 1.0
    h[min(n - 1, peak + 48)] = 0.55
    h[min(n - 1, peak + 130)] = 0.28
    h[min(n - 1, peak + 260)] = 0.12
    tail = rng.standard_normal(n).astype(np.float32) * np.exp(-np.arange(n) / (n / 4)).astype(np.float32)
    h += np.float32(0.04) * tail
    h /= np.float32(np.sqrt(np.sum(h * h)) + 1e-8)
    return h


def _echo(ref, irs, lag):
    mic = np.zeros((len(ref), len(irs)), np.float32)
    for ch, h in enumerate(irs):
        y = np.convolve(ref, h).astype(np.float32)
        mic[lag:lag + len(y), ch] = y[: max(0, len(mic) - lag)]
    return mic[:len(ref)]


def _feed(room, ref, mics):
    hop = 320
    for i in range(0, len(ref), hop):
        room.hear(mics[i:i + hop], ref[i:i + hop])


def _erle(mic, out):
    n = min(len(mic), len(out))
    a = mic[800:n - 800]
    b = out[800:n - 800]
    num = float(np.mean(a ** 2)) + 1e-15
    den = float(np.mean(b ** 2)) + 1e-15
    return 10.0 * np.log10(num / den)


def test_preamble_is_the_probe_and_not_music():
    probe = make_probe(RATE)
    pcm, rate = probe_pcm(RATE)
    got = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32767.0
    assert rate == RATE
    assert _corr(got[: int(PRE_S * RATE)], probe[: int(PRE_S * RATE)]) > 0.99
    dec = LinearPhaseDecimator()
    parts = [dec.feed(probe[i:i + 960]) for i in range(0, len(probe) - 960, 960)]
    streamed = np.concatenate(parts)
    block = decimate_block(probe[: len(parts) * 960])
    assert _corr(streamed, block[: len(streamed)]) > 0.99
    rng = np.random.default_rng(3)
    music = rng.standard_normal(len(streamed)).astype(np.float32)
    music = np.convolve(music, np.ones(8) / 8, mode="same").astype(np.float32)
    pre = decimate_block(probe[: int(PRE_S * RATE)])
    assert _corr(music[: len(pre)], pre) < 0.35


def test_probe_locks_the_room_and_music_only_changes_gain(tmp_path=None):
    import tempfile
    folder = tempfile.mkdtemp() if tmp_path is None else tmp_path
    path = os.path.join(folder, "hearing-room.npz")
    probe = make_probe()
    ref = decimate_block(probe)
    lag = 480
    length = 320 * 8
    irs = [_ir(900, 30 + 15 * c, 10 + c) for c in range(4)]
    mics = _echo(ref, irs, lag)
    room = Room(path)
    _feed(room, ref, mics)
    assert room.due, room.start
    bank = MicBank(4, OUT_RATE)
    post = PostFilter()
    assert room.solve(bank, post, lag)
    assert bank.locked
    assert post.track.frozen
    saved = [flt.Wf.copy() for flt in bank.filters]
    updates = [flt.updates for flt in bank.filters]

    rng = np.random.default_rng(4)
    music = rng.standard_normal(int(2.0 * OUT_RATE)).astype(np.float32)
    music = np.convolve(music, np.ones(6) / 6, mode="same").astype(np.float32)
    music *= np.float32(0.2 / (np.sqrt(np.mean(music * music)) + 1e-8))
    heard = _echo(music, irs, lag)
    aligned, _ = align_ref(music, room.lag_used, OUT_RATE)
    out = bank.process(heard, aligned, adapt=True)
    assert _erle(heard, out) > 12.0, _erle(heard, out)
    for flt, W, n in zip(bank.filters, saved, updates):
        assert np.array_equal(flt.Wf, W)
        assert flt.updates == n

    beta = post.track.beta.copy()
    burst = rng.standard_normal(len(music)).astype(np.float32) * 0.05
    post.feed(burst, music)
    assert np.array_equal(post.track.beta, beta)

    half = heard * np.float32(0.5)
    bank.process(half, aligned, adapt=True)
    gain = bank.filters[0].room_gain
    assert 0.35 < gain < 0.7, gain
    assert np.array_equal(bank.filters[0].Wf, saved[0])

    bank2 = MicBank(4, OUT_RATE)
    post2 = PostFilter()
    align = RefAlign(OUT_RATE)
    again = Room(path)
    assert again.attach(bank2, post2, align)
    assert bank2.locked and align.ready and align.lag == room.lag_used
    assert np.allclose(bank2.filters[0].Wf, saved[0])
    assert post2.track.frozen


if __name__ == "__main__":
    test_preamble_is_the_probe_and_not_music()
    test_probe_locks_the_room_and_music_only_changes_gain()
    print("ok")
