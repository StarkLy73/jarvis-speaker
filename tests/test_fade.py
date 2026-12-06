"""Затухание по «стопу» (колонка 0.10.5) через настоящий путь вывода: поддельный aplay
читает канал в темпе звуковой карты с буфером -B и пишет, что «прозвучало»."""
import os
import stat
import sys
import tempfile
import textwrap
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "speaker"))

from jarvis_speaker.audio_out import AudioOut, fade_out  # noqa: E402
from jarvis_speaker.devices import output_caps, parse_hw_params  # noqa: E402

FAKE = textwrap.dedent('''\
    #!{py}
    import sys, time, os
    a = sys.argv[1:]
    rate = int(a[a.index("-r") + 1]); ch = int(a[a.index("-c") + 1])
    width = 4 if a[a.index("-f") + 1] == "S32_LE" else 2
    buf = int(a[a.index("-B") + 1]) / 1e6 if "-B" in a else 0.5
    bps = rate * ch * width
    out = open(os.environ["FAKE_APLAY_OUT"], "ab")
    period = int(bps * buf / 4) // (ch * width) * (ch * width)
    t0 = None; played = 0
    while True:
        b = sys.stdin.buffer.read(period)
        if not b:
            break
        if t0 is None:
            t0 = time.monotonic()
        # карта берёт данные, когда в её буфере освобождается место
        lag = played / bps - buf - (time.monotonic() - t0)
        if lag > 0:
            time.sleep(lag)
        out.write(b); out.flush(); played += len(b)
    if t0 is not None:
        rest = played / bps - (time.monotonic() - t0)
        if rest > 0:
            time.sleep(rest)            # буфер доигрывает
''')


def _fake_aplay(tmp):
    d = os.path.join(tmp, "bin")
    os.makedirs(d)
    p = os.path.join(d, "aplay")
    with open(p, "w") as f:
        f.write(FAKE.format(py=sys.executable))
    os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
    os.environ["PATH"] = d + os.pathsep + os.environ["PATH"]
    out = os.path.join(tmp, "played.raw")
    os.environ["FAKE_APLAY_OUT"] = out
    return out


def test_duck_ramps_down_in_half_a_second_and_back_in_one():
    ao = AudioOut("sim", simulate=True)
    ao.start("m", 48000)
    s = ao._cur
    ao.fade_gain(0.0, 0.5, "m")
    down = np.frombuffer(ao._scale(np.full(24000, 16000, np.int16).tobytes(), 0.0, 2, s), np.int16)
    assert down[0] > 15000 and abs(int(down[-1])) < 80
    assert np.all(np.diff(down.astype(np.int32)) <= 1)
    ao.fade_gain(1.0, 1.0, "m")
    up = np.frombuffer(ao._scale(np.full(48000, 16000, np.int16).tobytes(), 0.0, 2, s), np.int16)
    assert abs(int(up[0])) < 80 and up[-1] > 15000
    assert np.all(np.diff(up.astype(np.int32)) >= -1)


def test_fade_out_shape():
    x = np.full((4800, 2), 10000, np.int16).tobytes()
    y = np.frombuffer(fade_out(x, 2, 2), np.int16).reshape(-1, 2)
    assert y[0, 0] == 10000 and y[-1, 0] == 0 and (np.diff(y[:, 0]) <= 0).all()
    assert (y[:, 0] == y[:, 1]).all()
    z = np.frombuffer(fade_out(np.full(960, 2 ** 30, np.int32).tobytes(), 4, 1), np.int32)
    assert z[0] == 2 ** 30 and z[-1] == 0


def test_abort_fades_half_second_through_aplay():
    tmp = tempfile.mkdtemp()
    out = _fake_aplay(tmp)
    path = os.environ["PATH"]
    try:
        ao = AudioOut("hw:0,0", prebuffer_ms=100, buffer_ms=200, fade_ms=500)
        rate, ch = 44100, 2
        ao.start("m1", rate, channels=ch, fmt="s16le")
        tone = (8000 * np.sin(2 * np.pi * 440 * np.arange(rate * 4) / rate)).astype(np.int16)
        pcm = np.repeat(tone[:, None], ch, axis=1).tobytes()
        for i in range(0, len(pcm), 17640):           # как сервер: с запасом в несколько секунд
            ao.write(pcm[i:i + 17640])
        time.sleep(1.5)
        t = time.monotonic()
        assert ao.abort("m1") and not ao.is_busy()
        s = ao._all[-1]
        assert s.done.wait(3)
        dt = time.monotonic() - t
        a = np.frombuffer(open(out, "rb").read(), np.int16).reshape(-1, ch)[:, 0].astype(float)
    finally:
        os.environ["PATH"] = path
    after = len(a) / rate - 1.5                       # сколько прозвучало после «стопа»
    # буфер карты (0,2 с + период) без затухания, затем 0,5 с затухания до тишины
    assert 0.45 < after < 0.85, after
    assert 0.5 < dt < 1.1, dt
    env = np.abs(a[-int(0.6 * rate):]).reshape(-1, 441).max(axis=1)   # огибающая по 10 мс
    assert env[-1] < 200 and env[:5].max() > 7000
    assert (np.diff(env[np.argmax(env < 7900):]) <= 300).all()          # только вниз, без скачков


def test_next_stream_waits_for_fade_then_plays():
    tmp = tempfile.mkdtemp()
    out = _fake_aplay(tmp)
    path = os.environ["PATH"]
    try:
        ao = AudioOut("hw:0,0", prebuffer_ms=50, buffer_ms=200, fade_ms=500)
        ao.start("a", 48000)
        ao.write(np.full(48000 * 3, 5000, np.int16).tobytes())
        time.sleep(0.6)
        ao.abort("a")
        ao.start("b", 48000)                           # следующий трек сразу после «стопа»
        ao.write(np.full(48000 // 2, -5000, np.int16).tobytes())
        ao.end()
        assert ao._all[-1].done.wait(4)
        a = np.frombuffer(open(out, "rb").read(), np.int16)
    finally:
        os.environ["PATH"] = path
    neg = np.where(a < 0)[0]
    assert len(neg) == 48000 // 2                      # новый поток целиком
    assert (a[neg[0]:] < 0).all()                      # и только после затухания старого
    assert abs(int(a[neg[0] - 1])) < 100


def test_duck_keeps_playing_the_buffer_and_only_lowers_volume():
    """Музыка не обрывается и не теряет запас: играет дальше, но тише."""
    ao = AudioOut("sim", simulate=True, prebuffer_ms=20)
    ao.start("m", 16000)
    ao.write(np.full(16000 * 3, 16000, np.int16).tobytes())
    time.sleep(0.2)
    ao.fade_gain(0.0, 0.5, "m")
    wr = ao._cur.wr
    time.sleep(1.0)
    grown = ao._cur.wr - wr
    env = ao._cur.env
    live = ao._cur.live()
    ao.stop()
    assert live
    assert grown > 16000 * 2 * 0.7, grown
    assert env < 0.05, env


def test_output_caps_jack_and_limits():
    assert output_caps("plughw:0,0", simulate=True)["probed"] is False
    p = parse_hw_params("FORMAT: S16_LE S24_3LE\nCHANNELS: 2\nRATE: [44100 96000]\n")
    assert p == {"formats": ["S16_LE", "S24_3LE"], "channels_max": 2, "rate_min": 44100, "rate_max": 96000}
