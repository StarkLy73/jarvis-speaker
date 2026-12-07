"""Луч не смотрит в динамик, постфильтр оставляет внешнюю речь.

Ориентиры, пока с сервера идёт музыка:
- луч динамика в оценке тише внешнего хотя бы на 12 дБ;
- выбранный азимут в пределах одного широкого луча от речи (здесь 90°);
- на одной только музыке постфильтр снимает ещё хотя бы 6 дБ в полосе голоса;
- слово на записи поверх музыки набирает оценку не ниже 0.45,
  а та же музыка без слова — не выше 0.25.
"""
import math
import os
import sys
import types
import wave

import numpy as np

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
if "fcntl" not in sys.modules:
    _fcntl = types.ModuleType("fcntl")
    _fcntl.fcntl = lambda *a, **k: None
    sys.modules["fcntl"] = _fcntl

from hearing.delay import RefAlign  # noqa: E402
from hearing.doa import external_energy  # noqa: E402
from hearing.dsp import fractional_shift  # noqa: E402
from hearing.geom import angle_diff, arrival_delays, positions  # noqa: E402
from hearing.pipeline import Hearing  # noqa: E402
from hearing.refine import PostFilter, classical_res  # noqa: E402
from hearing.trace import erle_db  # noqa: E402

RATE = 48000
LOW = 16000
WORD = os.path.join(
    os.path.expanduser("~"),
    "Downloads",
    "jarvis-speaker-1.0.0",
    "Дополение",
    "Запись кодового слова.wav",
)
MODELS = os.path.join(
    os.path.expanduser("~"),
    "Downloads",
    "jarvis-speaker-1.0.0",
    "hearing",
    "models",
)


def _db(a, b):
    return 10.0 * math.log10((a + 1e-15) / (b + 1e-15))


def _music(n, rate, gain, seed):
    rng = np.random.default_rng(seed)
    x = rng.standard_normal(n)
    x = np.convolve(x, np.ones(8) / 8, mode="same")
    t = np.arange(n) / rate
    env = 0.65 + 0.35 * np.abs(np.sin(2 * np.pi * 1.7 * t))
    tone = 0.35 * np.sin(2 * np.pi * 220 * t) + 0.2 * np.sin(2 * np.pi * 330 * t)
    y = (x + tone) * env
    y *= gain / (np.sqrt(np.mean(y * y)) + 1e-8)
    return y.astype(np.float32)


def _band(n, rate, gain, seed, lo=300.0, hi=2800.0):
    rng = np.random.default_rng(seed)
    spec = np.fft.rfft(rng.standard_normal(n))
    freq = np.fft.rfftfreq(n, 1.0 / rate)
    spec[(freq < lo) | (freq > hi)] = 0
    y = np.fft.irfft(spec, n)
    y *= gain / (np.sqrt(np.mean(y * y)) + 1e-12)
    return y.astype(np.float32)


def _plane(azimuth, src, rate):
    delays = arrival_delays(positions(4), azimuth, rate)
    x = np.zeros((len(src), 4), np.float32)
    for c in range(4):
        x[:, c] = fractional_shift(src, float(delays[c]))
    return x


def _up(pcm, rate_in, rate_out):
    n = int(round(len(pcm) * rate_out / rate_in))
    src = np.linspace(0.0, 1.0, len(pcm), endpoint=False)
    dst = np.linspace(0.0, 1.0, n, endpoint=False)
    return np.interp(dst, src, pcm).astype(np.float32)


def _voice_power(x, rate):
    x = np.asarray(x, np.float64).reshape(-1)
    if len(x) < 32:
        return 0.0
    spec = np.fft.rfft(x * np.hanning(len(x)))
    freq = np.fft.rfftfreq(len(x), 1.0 / rate)
    m = (freq >= 200.0) & (freq <= 3500.0)
    return float(np.mean(np.abs(spec[m]) ** 2))


def test_voice_does_not_move_a_locked_delay():
    n = int(3.0 * LOW)
    ref = _music(n, LOW, 0.05, 21)
    lag = int(0.1 * LOW)
    mic = np.zeros(n, np.float32)
    mic[lag:] = ref[:-lag]
    align = RefAlign(LOW)
    hop = 320
    for i in range(0, int(1.6 * LOW), hop):
        align.feed(ref[i:i + hop], mic[i:i + hop])
    locked = align.lag
    assert locked is not None and abs(locked - lag) < int(0.02 * LOW)
    voice = _band(hop, LOW, 0.2, 22)
    for i in range(int(1.6 * LOW), n - hop, hop):
        align.feed(ref[i:i + hop], voice, freeze=True)
    assert align.lag == locked


def test_beam_leaves_the_speaker_for_speech_at_90():
    n = int(1.0 * LOW)
    echo = _music(n, LOW, 0.08, 1)
    speech = _band(n, LOW, 0.025, 2)
    raw = _plane(0.0, echo, LOW) + _plane(math.radians(90.0), speech, LOW)
    # Линейное эхо уже частично снято: в остатке динамик тише речи на луче.
    clean = _plane(0.0, echo * np.float32(0.35), LOW) + _plane(math.radians(90.0), speech, LOW)
    scores, echo_i = external_energy(clean, raw, echo, np.deg2rad(np.arange(0, 360, 45)), LOW)
    assert echo_i == 0
    best = int(np.argmax(scores))
    az = best * 45
    assert abs(((az - 90 + 180) % 360) - 180) <= 45, (az, np.round(scores, 5))
    assert _db(scores[best], scores[0]) >= 12.0, (az, _db(scores[best], scores[0]))


def test_back_lobe_loses_to_speech_at_90():
    n = int(1.0 * LOW)
    echo = _music(n, LOW, 0.08, 7)
    speech = _band(n, LOW, 0.025, 8)
    # Задняя стенка — та же музыка, но позже, а не вторая плоская волна в противофазе.
    back = np.zeros_like(echo)
    back[80:] = echo[:-80]
    raw = (
        _plane(0.0, echo, LOW)
        + _plane(math.pi, back * np.float32(0.7), LOW)
        + _plane(math.radians(90.0), speech, LOW)
    )
    clean = (
        _plane(0.0, echo * np.float32(0.35), LOW)
        + _plane(math.pi, back * np.float32(0.25), LOW)
        + _plane(math.radians(90.0), speech, LOW)
    )
    scores, echo_i = external_energy(clean, raw, echo, np.deg2rad(np.arange(0, 360, 45)), LOW)
    assert echo_i == 0
    best = int(np.argmax(scores)) * 45
    assert abs(((best - 90 + 180) % 360) - 180) <= 45, (best, np.round(scores, 5))


def test_music_alone_does_not_pick_the_speaker():
    n = int(1.0 * LOW)
    echo = _music(n, LOW, 0.08, 3)
    raw = _plane(0.0, echo, LOW)
    clean = _plane(0.0, echo * np.float32(0.4), LOW)
    # Боковой остаток комнаты, чтобы у «не динамика» вообще была энергия.
    clean += 0.02 * _plane(math.radians(90.0), _band(n, LOW, 0.08, 4), LOW)
    scores, echo_i = external_energy(clean, raw, echo, np.deg2rad(np.arange(0, 360, 45)), LOW)
    assert echo_i == 0
    assert int(np.argmax(scores)) != 0
    assert scores[0] < 0.25 * float(scores.max())


def test_post_filter_matches_the_batch_and_keeps_speech():
    n = 16000
    music = _music(n, LOW, 0.05, 5)
    speech = np.concatenate([
        np.zeros(n // 2, np.float32),
        _band(n // 2, LOW, 0.02, 6),
    ])
    mix = speech + music
    batch = classical_res(mix, music)
    stream = PostFilter()
    parts = [stream.feed(mix[i:i + 320], music[i:i + 320]) for i in range(0, n, 320)]
    got = np.concatenate(parts)
    m = min(len(got), len(batch))
    a = batch[2000:m - 2000]
    b = got[2000:m - 2000]
    corr = float(np.dot(a, b) / (math.sqrt(float(np.dot(a, a)) * float(np.dot(b, b))) + 1e-12))
    assert corr > 0.98, corr

    quiet = PostFilter().feed(music, music)
    assert _db(_voice_power(music[:len(quiet)], LOW), _voice_power(quiet, LOW)) >= 6.0

    cleaned = PostFilter().feed(mix, music)
    # Окно 512 и шаг 128 дают постоянную задержку 384 отсчёта.
    lag = 384
    voice_in = speech[n // 2 + 1000: n - lag - 200]
    voice_out = cleaned[n // 2 + 1000 + lag: n - 200]
    keep = float(np.dot(voice_out, voice_in)) / (
        math.sqrt(float(np.dot(voice_out, voice_out)) * float(np.dot(voice_in, voice_in))) + 1e-12
    )
    assert keep > 0.55, keep
    drop = _db(_voice_power(voice_in, LOW), _voice_power(voice_out, LOW))
    assert drop < 8.0, drop


class _Quiet:
    word = ""
    score = 0.0
    live = 0.0

    def reset(self):
        pass

    def feed(self, *args, **kwargs):
        return False

    def threshold(self, *args, **kwargs):
        return 0.5

    def model_window_samples(self):
        return 16000


def test_pipeline_aims_at_90_while_music_plays():
    ear = Hearing(detector=_Quiet(), leds=False)
    try:
        hop = 960
        seconds = 3.0
        n = int(seconds * RATE)
        ref = _music(n, RATE, 0.05, 7)
        lag = int(0.04 * RATE)
        echoed = np.zeros(n, np.float32)
        echoed[lag:] = ref[:-lag]
        speech = np.zeros(n, np.float32)
        voice = _band(int(1.2 * RATE), RATE, 0.02, 8)
        speech[-len(voice):] = voice
        mic = _plane(0.0, echoed * np.float32(0.8), RATE)
        mic += _plane(math.radians(90.0), speech, RATE)
        az = None
        for i in range(0, n - hop, hop):
            step = ear.push(mic[i:i + hop], ref[i:i + hop], playing=True)
            az = step.azimuth
        assert az is not None
        err = math.degrees(angle_diff(az, math.radians(90.0)))
        assert err <= 45.0, math.degrees(az)
    finally:
        ear.close()


def _load_word():
    with wave.open(WORD) as w:
        pcm = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768.0
        return pcm, w.getframerate()


def test_column_release_drops_the_beam():
    ear = Hearing(detector=_Quiet(), leds=False)
    try:
        ear.mode = "track"
        ear.azimuth = 1.0
        ear.ask_release()
        step = ear.push(np.zeros((960, 4), np.float32))
        assert step.mode == "listen"
        assert ear.mode == "listen"
        assert ear.azimuth is None
    finally:
        ear.close()


def test_good_echo_does_not_follow_a_lying_delay():
    """Ложный пик на музыке не уводит задержку, пока вычитание ещё держится."""
    import hearing.delay as delay_mod

    ear = Hearing(detector=_Quiet(), leds=False)
    real = delay_mod._gcc

    def lie(mic, ref, lmin, lmax, rate):
        found, conf = real(mic, ref, lmin, lmax, rate)
        if ear._erle_hold > 4.0 and found is not None:
            return int(found) + int(0.05 * rate), max(float(conf), 30.0)
        return found, conf

    delay_mod._gcc = lie
    try:
        hop = 960
        seconds = 4.0
        n = int(seconds * RATE)
        ref = _music(n, RATE, 0.05, 11)
        lag = int(0.04 * RATE)
        echoed = np.zeros(n, np.float32)
        echoed[lag:] = ref[:-lag]
        mic = _plane(0.0, echoed * np.float32(0.8), RATE)
        locked = None
        for i in range(0, n - hop, hop):
            ear.push(mic[i:i + hop], ref[i:i + hop], playing=True)
            if locked is None and ear._erle_hold > 4.0 and ear.align.lag is not None:
                locked = int(ear.align.lag)
        db = erle_db(ear.bank)
        assert locked is not None, ear._erle_hold
        assert db is not None and db > 6.0, db
        assert abs(int(ear.align.lag) - locked) <= int(0.008 * LOW), (ear.align.lag, locked, db)
    finally:
        delay_mod._gcc = real
        ear.close()


def test_codeword_survives_music_and_music_alone_does_not():
    if not (os.path.isfile(WORD) and os.path.isdir(MODELS)):
        return
    from hearing.wake import WakeWord

    det = WakeWord(MODELS, ["jarvis"], threshold=0.5, patience=1)
    if not det.ready:
        return
    word, rate = _load_word()
    clean = (word * 32767.0).astype(np.int16)
    alone = float(det.peak_score(clean))
    assert alone >= 0.5, alone

    # Речь на микрофоне примерно на 6 дБ тише эха: так и бывает, когда говорят
    # в метре, а динамик стоит рядом с решёткой.
    word48 = _up(word, rate, RATE)
    word48 *= np.float32(0.02 / (math.sqrt(float(np.dot(word48, word48) / len(word48))) + 1e-8))
    n = int(1.5 * RATE) + len(word48) + int(0.4 * RATE)
    ref = _music(n, RATE, 0.05, 9)
    lag = int(0.04 * RATE)
    echoed = np.zeros(n, np.float32)
    echoed[lag:] = ref[:-lag]
    speech = np.zeros(n, np.float32)
    at = int(1.5 * RATE)
    speech[at:at + len(word48)] = word48
    mic = _plane(0.0, echoed * np.float32(0.9), RATE) + _plane(math.radians(90.0), speech, RATE)
    ear = Hearing(detector=WakeWord(MODELS, ["jarvis"], 0.5, 1), leds=False)
    try:
        hop = 960
        fired = False
        for i in range(0, n - hop, hop):
            step = ear.push(mic[i:i + hop], ref[i:i + hop], playing=True)
            if step.phrase is not None or step.mode in ("confirm", "track", "refine"):
                fired = True
                break
        assert fired, "слово поверх музыки не открыло фразу"
    finally:
        ear.close()

    ear = Hearing(detector=WakeWord(MODELS, ["jarvis"], 0.5, 1), leds=False)
    try:
        hop = 960
        false = False
        for i in range(0, n - hop, hop):
            step = ear.push(_plane(0.0, echoed, RATE)[i:i + hop], ref[i:i + hop], playing=True)
            if step.mode != "listen":
                false = True
                break
        assert not false, "одна музыка открыла фразу"
    finally:
        ear.close()
