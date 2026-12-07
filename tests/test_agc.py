"""PGA: общий шаг по пику любого канала около −6 dBFS и возврат +1 дБ / 5 с."""
import math
import sys
import tempfile
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "speaker"))
sys.path.insert(0, str(HERE))

np = pytest.importorskip("numpy")
from jarvis_speaker import agc as A  # noqa: E402
from jarvis_speaker import mic as M  # noqa: E402
from test_mic import FakeAmixer  # noqa: E402

CURVE = {"floor_quiet": -95, "floor_loud": -70, "pga_quiet": 31, "pga_loud": 18}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make(pga=12, gain=0.0, curve=True):
    from jarvis_speaker.audio_in import AudioIn
    d = tempfile.mkdtemp()
    fa = FakeAmixer()
    a = AudioIn(None, 16000, 40, 600, lambda f: None, simulate=True, channels=4)
    ctl = M.MicControl(d, {}, "plughw:1,0", a, runner=fa)
    ctl.apply({"pga_db": pga, "gain_db": gain})
    clk = Clock()
    g = A.AutoGain(ctl, clock=clk)
    ctl.agc = g
    if curve:
        g.set_curve(CURVE)
    return g, ctl, fa, clk, a


def frame(level_db, peak_db=None, n=640, seed=0):
    rng = np.random.default_rng(seed)
    x = rng.normal(0, 1, n)
    x = x / np.sqrt((x ** 2).mean()) * 10 ** (level_db / 20) * 32768
    if peak_db is not None:
        x[n // 2] = 10 ** (peak_db / 20) * 32767
    x = np.clip(x, -32768, 32767).astype("<i2")
    return int(np.abs(x.astype(np.int32)).max()), x.tobytes()


def pga(ctl):
    return ctl.levels()["pga"]


def soak(g, ctl, clk, seconds, pre_db, peak_db=None):
    n = int(round(seconds / 0.04))
    for i in range(n):
        clk.t += 0.04
        hw = pga(ctl) or 0
        raw, mono = frame(pre_db + hw, peak_db, seed=i + int(clk.t * 10))
        post = raw if peak_db is not None and peak_db >= -0.3 else 0
        g.observe(raw, mono, post)


def walk(g, ctl, clk, seconds, pre_db):
    """Секунда звука и один шаг кривой. seconds — сколько таких шагов."""
    out = []
    for _ in range(int(seconds)):
        soak(g, ctl, clk, 1.05, pre_db)
        r = g.step()
        if r:
            out.append(r)
    return out


def test_quiet_returns_toward_work_one_db_every_five_seconds_and_leaves_digital():
    """Пик снижает общую PGA. В тишине она возвращается к рабочей точке, цифру не двигая."""
    g, ctl, fa, clk, a = make(pga=24, gain=4)
    calls = []
    a.compensate = lambda *args, **kw: calls.append(args)
    soak(g, ctl, clk, 0.2, -40, peak_db=-1.0)
    assert pga(ctl) < 24
    dropped = pga(ctl)
    assert all(fa.ctl[i]["values"] == [dropped] for i in (1, 2, 3, 4))
    adc = [fa.ctl[i]["values"][0] for i in (5, 6, 7, 8)]
    soak(g, ctl, clk, 5.1, -80)
    g.step()
    assert pga(ctl) == dropped + 1
    assert all(fa.ctl[i]["values"] == [dropped + 1] for i in (1, 2, 3, 4))
    assert [fa.ctl[i]["values"][0] for i in (5, 6, 7, 8)] == adc
    assert ctl.levels()["gain"] == pytest.approx(4, abs=0.1)
    assert ctl.saved["pga_db"] == 24 and ctl.saved["gain_db"] == 4
    assert calls == []


def test_ordinary_level_does_not_move_pga_and_return_stops_at_work():
    g, ctl, _, clk, _ = make(pga=24)
    soak(g, ctl, clk, 30.2, -100)
    walk(g, ctl, clk, 6, -100)
    assert pga(ctl) == 24
    soak(g, ctl, clk, 0.16, -100, peak_db=-2.0)
    low = pga(ctl)
    assert low < 24
    for _ in range(40):
        soak(g, ctl, clk, 5.1, -80)
        g.step()
    assert pga(ctl) == 24


def test_peak_lowers_pga_while_the_speaker_plays_and_does_not_touch_gain():
    g, ctl, _, clk, _ = make(pga=24, gain=6)
    g.paused = lambda: True
    g.busy = lambda: True
    g.training = lambda: True
    soak(g, ctl, clk, 0.2, -30, peak_db=0.0)
    assert pga(ctl) < 24
    assert ctl.levels()["gain"] == pytest.approx(6, abs=0.1)


def test_clip_cuts_immediately_until_it_stops_and_blocks_the_rise():
    g, ctl, _, clk, _ = make(pga=24)
    g.busy = lambda: True
    soak(g, ctl, clk, 60.2, -95)
    assert pga(ctl) == 24
    soak(g, ctl, clk, 0.2, -40, peak_db=0.0)
    assert pga(ctl) == 9
    held = pga(ctl)
    soak(g, ctl, clk, 4.0, -95)
    g.step()
    assert pga(ctl) == held
    soak(g, ctl, clk, 60.0, -95)
    g.step()
    assert pga(ctl) == held + 1


def test_no_curve_keeps_pga_but_clip_still_cuts():
    g, ctl, _, clk, _ = make(pga=20, curve=False)
    soak(g, ctl, clk, 30.2, -95)
    walk(g, ctl, clk, 4, -95)
    assert pga(ctl) == 20
    soak(g, ctl, clk, 0.12, -40, peak_db=0.0)
    assert pga(ctl) < 20


def test_saved_flag_off_does_not_stop_the_peak_cut():
    g, ctl, _, clk, _ = make(pga=24)
    ctl.apply({"agc": False, "auto": CURVE})
    assert ctl.saved["agc"] is False and g._curve["pga_quiet"] == 31
    soak(g, ctl, clk, 0.16, -40, peak_db=-1.0)
    assert pga(ctl) < 24
    assert ctl.levels()["gain"] == pytest.approx(0, abs=0.1)


def test_floor_stays_put_when_the_pcm_moves_more_than_the_label():
    """Подпись регулятора — 1 дБ, отсчёт АЦП — 2 дБ. Фон после нескольких шагов на месте."""
    g, ctl, _, clk, _ = make(pga=24, curve=False)

    def feed(seconds, pre):
        n = int(round(seconds / 0.04))
        for i in range(n):
            clk.t += 0.04
            hw = pga(ctl) or 0
            _, mono = frame(pre + 2 * hw, seed=i + int(clk.t * 10))
            g.observe(0, mono, 0)

    feed(1.0, -80)
    g.step()
    for _ in range(8):
        ctl.apply({"pga_db": pga(ctl) - 1})
        feed(0.6, -80)
        g.step()
        feed(0.6, -80)
        g.step()
    assert g._k == pytest.approx(2.0, abs=0.15)
    feed(30.2, -80)
    assert g.stats()["floor_db"] == pytest.approx(-80, abs=3)
    held = g.stats()["floor_db"]
    ctl.apply({"pga_db": pga(ctl) - 4})
    feed(2.0, -80)
    assert g.stats()["floor_db"] == pytest.approx(held, abs=2)


def test_floor_stays_put_when_pga_changes_mid_window():
    g, ctl, _, clk, _ = make(pga=10, curve=False)
    soak(g, ctl, clk, 16, -90)
    ctl.apply({"pga_db": 22})
    soak(g, ctl, clk, 16, -90)
    assert g.stats()["floor_db"] == pytest.approx(-90, abs=2)


def test_snr_is_recent_level_minus_floor():
    g, ctl, _, clk, _ = make(pga=12, curve=False)
    soak(g, ctl, clk, 30.2, -90)
    soak(g, ctl, clk, 3.0, -70)
    st = g.stats()
    assert st["floor_db"] == pytest.approx(-90, abs=3)
    assert st["snr_db"] == pytest.approx(20, abs=4)
    d = ctl.describe()
    assert d["floor_db"] == st["floor_db"] and d["snr_db"] == st["snr_db"]


def test_no_pga_board_does_not_move_digital_on_clip():
    from jarvis_speaker.audio_in import AudioIn
    a = AudioIn(None, 16000, 40, 600, lambda f: None, simulate=True, channels=1)
    ctl = M.MicControl(tempfile.mkdtemp(), {}, None, a)
    ctl.apply({"gain_db": 10})
    clk = Clock()
    g = A.AutoGain(ctl, clock=clk)
    ctl.agc = g
    g.set_curve(CURVE)
    soak(g, ctl, clk, 0.3, -20, peak_db=0.0)
    assert ctl.levels()["gain"] == pytest.approx(10, abs=0.1)
    assert ctl.levels()["pga"] is None


def test_target_is_linear_between_anchors():
    g, ctl, _, _, _ = make(pga=0)
    cur = ctl.levels()
    assert g.target_db(-95, cur) == 31
    assert g.target_db(-70, cur) == 18
    assert g.target_db(-82.5, cur) == pytest.approx(24.5)


def test_audio_in_feeds_agc_raw_peak_before_digital_gain():
    from jarvis_speaker.audio_in import AudioIn
    seen = []
    a = AudioIn(None, 16000, 40, 600, lambda f: None, simulate=True, gain_db=12)
    a.agc_hook = lambda raw, mono, post: seen.append((raw, post))
    _, fr = frame(-50, peak_db=-20)
    a._deliver(fr)
    raw, post = seen[0]
    assert abs(20 * math.log10(raw / 32768) + 20) < 0.2 and post > raw * 3.5


def _level(b):
    x = np.frombuffer(b, dtype="<i2").astype(np.float64)
    return 10 * np.log10((x ** 2).mean() / 32768 ** 2)


def test_step_is_compensated_and_fades_smoothly():
    """Поправка AudioIn сама по себе ещё умеет гасить скачок. PGA её больше не вызывает."""
    from jarvis_speaker.audio_in import AudioIn
    out = []
    a = AudioIn(None, 16000, 40, 600, out.append, simulate=True)
    t = np.arange(640) / 16000

    def tone(gain_db):
        return (0.05 * 10 ** (gain_db / 20) * 32767 * np.sin(2 * np.pi * 300 * t)).astype("<i2").tobytes()
    for _ in range(10):
        a._deliver(tone(0))
    a.compensate(-6.0)
    for _ in range(150):
        a._deliver(tone(6))
    lv = [_level(f) for f in out]
    jumps = np.abs(np.diff(lv))
    assert jumps.max() < 0.15, jumps.max()
    assert abs(lv[11] - lv[9]) < 0.2
    assert abs(lv[-1] - lv[9] - 6.0) < 0.2
    assert a.comp_db == 0.0


def test_ramp_for_analog_step_and_soft_limit():
    from jarvis_speaker.audio_in import AudioIn
    a = AudioIn(None, 16000, 40, 600, lambda f: None, simulate=True)
    a.compensate(+3.0, ramp_s=0.08)
    c = [a._comp_next() for _ in range(3)]
    assert c[0] == (0.0, 1.5) and c[1] == (1.5, 3.0) and c[2][1] < 3.0
    from jarvis_speaker.levels import apply_ramp
    x = (0.95 * 32767 * np.sin(np.arange(640) / 3)).astype("<i2").tobytes()
    y = np.frombuffer(apply_ramp(x, 1.41, 1.41), dtype="<i2")
    assert np.abs(y.astype(np.int32)).max() < 32767 and (np.abs(y) > 30000).sum() > 0
