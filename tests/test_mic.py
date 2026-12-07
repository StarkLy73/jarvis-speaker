"""Колонка 0.7.1: каналы AC108 и чувствительность микрофонов.

Запуск:  python3 -m pytest tests/test_mic.py
"""
import array
import json
import math
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "speaker"))

from jarvis_speaker import mic as M  # noqa: E402

# так выглядит `amixer -c N contents` для seeed-voicecard (AC108); лишние регуляторы
# (переключатели, перечисления) должны пропускаться
AC108 = """numid=1,iface=MIXER,name='ADC1 PGA gain'
  ; type=INTEGER,access=rw---R--,values=1,min=0,max=31,step=0
  : values=0
  | dBscale-min=0.00dB,step=1.00dB,mute=0
numid=2,iface=MIXER,name='ADC2 PGA gain'
  ; type=INTEGER,access=rw---R--,values=1,min=0,max=31,step=0
  : values=0
  | dBscale-min=0.00dB,step=1.00dB,mute=0
numid=3,iface=MIXER,name='ADC3 PGA gain'
  ; type=INTEGER,access=rw---R--,values=1,min=0,max=31,step=0
  : values=0
  | dBscale-min=0.00dB,step=1.00dB,mute=0
numid=4,iface=MIXER,name='ADC4 PGA gain'
  ; type=INTEGER,access=rw---R--,values=1,min=0,max=31,step=0
  : values=0
  | dBscale-min=0.00dB,step=1.00dB,mute=0
numid=5,iface=MIXER,name='CH1 digital volume'
  ; type=INTEGER,access=rw---R--,values=1,min=0,max=255,step=0
  : values=159
  | dBscale-min=-119.25dB,step=0.75dB,mute=0
numid=6,iface=MIXER,name='CH2 digital volume'
  ; type=INTEGER,access=rw---R--,values=1,min=0,max=255,step=0
  : values=159
  | dBscale-min=-119.25dB,step=0.75dB,mute=0
numid=7,iface=MIXER,name='CH3 digital volume'
  ; type=INTEGER,access=rw---R--,values=1,min=0,max=255,step=0
  : values=159
  | dBscale-min=-119.25dB,step=0.75dB,mute=0
numid=8,iface=MIXER,name='CH4 digital volume'
  ; type=INTEGER,access=rw---R--,values=1,min=0,max=255,step=0
  : values=159
  | dBscale-min=-119.25dB,step=0.75dB,mute=0
numid=9,iface=MIXER,name='ADC1 mute'
  ; type=BOOLEAN,access=rw------,values=1
  : values=off
numid=10,iface=MIXER,name='DMIC enable'
  ; type=ENUMERATED,access=rw------,values=1,items=2
  : values=0
"""


class FakeAmixer:
    def __init__(self, text=AC108):
        self.ctl = {c["numid"]: c for c in M.parse_contents(text)}
        self.text = text
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        if "contents" in args:
            out = []
            for c in self.ctl.values():
                out.append(f"numid={c['numid']},iface=MIXER,name='{c['name']}'")
                out.append(f"  ; type=INTEGER,access=rw---R--,values=1,min={c['min']},max={c['max']},step=0")
                out.append(f"  : values={','.join(map(str, c['values']))}")
                out.append(f"  | dBscale-min={c['db_min']:.2f}dB,step={c['db_step']:.2f}dB,mute=0")
            return "\n".join(out)
        if "cset" in args:
            nid = int(args[args.index("cset") + 1].split("=")[1])
            self.ctl[nid]["values"] = [int(v) for v in args[-1].split(",")]
            return ""
        raise OSError("неизвестная команда")


def pcm(chs, n=640):
    """chs: список функций i -> отсчёт; кадр с чередованием каналов."""
    a = array.array("h", (max(-32768, min(32767, int(f(i)))) for i in range(n) for f in chs))
    return a.tobytes()


def rms_db(b):
    a = array.array("h", b)
    ms = sum(x * x for x in a) / len(a)
    return 10 * math.log10(ms / 32768 ** 2) if ms else -100


def test_parse_and_stages():
    ctl = M.parse_contents(AC108)
    assert [c["name"] for c in ctl][:2] == ["ADC1 PGA gain", "ADC2 PGA gain"] and len(ctl) == 8
    mx = M.AlsaMixer("1", FakeAmixer())
    d = mx.describe()
    assert d["pga"]["db"] == 0 and d["pga"]["max_db"] == 31 and len(d["pga"]["names"]) == 4
    assert d["adc"]["db"] == 0 and d["adc"]["min_db"] == -119.25
    assert mx.stages["adc"].from_db(12) == 175 and mx.stages["adc"].to_db(175) == 12


def test_set_db_all_channels_and_clamp():
    fa = FakeAmixer()
    mx = M.AlsaMixer("seeed4micvoicec", fa)
    assert mx.set_db("pga", 24) == 24
    assert all(fa.ctl[i]["values"] == [24] for i in (1, 2, 3, 4))
    assert mx.set_db("pga", 99) == 31                     # не больше максимума платы
    assert mx.set_db("adc", 6.4) == 6.75                  # шаг 0,75 дБ: ближайшее
    assert fa.calls[-1][:3] == ["-c", "seeed4micvoicec", "-q"]


def test_usb_mic_capture_volume_is_pga():
    text = """numid=3,iface=MIXER,name='Mic Capture Volume'
  ; type=INTEGER,access=rw---R--,values=1,min=0,max=16,step=0
  : values=8
  | dBminmax-min=0.00dB,max=23.81dB
"""
    mx = M.AlsaMixer("2", lambda a: text)
    d = mx.describe()
    assert "pga" in d and d["pga"]["max_db"] == 23.81 and "adc" not in d


def test_card_of():
    assert M.card_of("plughw:3,0") == "3"
    assert M.card_of("plughw:CARD=seeed4micvoicec,DEV=0") == "seeed4micvoicec"
    assert M.card_of("hw:1") == "1" and M.card_of(None) is None and M.card_of("sim") is None


def _mix_both(chs, mix="mean", frames=40):
    """Сводим одинаково с numpy и без (колонка без numpy)."""
    out = []
    for use_np in (True, False):
        saved = M._np
        if not use_np:
            M._np = None
        try:
            m = M.ChannelMixer(len(chs), mix)
            for _ in range(frames):
                y = m(pcm(chs))
            out.append((y, m))
        finally:
            M._np = saved
    return out


def test_mean_keeps_voice_and_lowers_independent_noise():
    import random
    rnd = [random.Random(k) for k in range(4)]
    voice = lambda i: 3000 * math.sin(i / 5)                          # noqa: E731
    chs = [lambda i, r=r: voice(i) + r.gauss(0, 1500) for r in rnd]
    (y, m), (y2, _) = _mix_both(chs)
    one = pcm([chs[0]])
    v_only = pcm([voice])
    # голос той же громкости, шум ниже: остаток после вычитания голоса
    res = array.array("h", (a - b for a, b in zip(array.array("h", y), array.array("h", v_only))))
    res1 = array.array("h", (a - b for a, b in zip(array.array("h", one), array.array("h", v_only))))
    gain = rms_db(res1.tobytes()) - rms_db(res.tobytes())
    assert 4.5 < gain < 7.5, gain                                      # ~6 дБ для 4 микрофонов
    assert abs(rms_db(y) - rms_db(y2)) < 0.2                          # без numpy — то же
    assert m.describe()["channels"] == 4 and all(m.alive)


def test_dead_channel_dropped_and_single_channel():
    voice = lambda i: 4000 * math.sin(i / 7)                          # noqa: E731
    chs = [voice, voice, lambda i: 0, voice]
    (y, m), (y2, m2) = _mix_both(chs)
    assert m.alive == [True, True, False, True] and m2.alive == m.alive
    assert abs(rms_db(y) - rms_db(pcm([voice]))) < 0.3                # молчащий не тянет вниз
    (y, m), _ = _mix_both([voice, lambda i: 100 * math.sin(i)], mix="2", frames=3)
    assert rms_db(y) < -45
    try:
        M.ChannelMixer(4).set_mix("7")
        assert False
    except ValueError:
        pass


def test_mic_control_apply_persist_restore():
    from jarvis_speaker.audio_in import AudioIn
    with tempfile.TemporaryDirectory() as d:
        fa = FakeAmixer()
        a = AudioIn(None, 16000, 40, 600, lambda f: None, simulate=True, channels=4)
        ctl = M.MicControl(d, {"gain_db": 0}, "plughw:1,0", a, runner=fa)
        info = ctl.apply({"pga_db": 20, "adc_db": 3, "gain_db": 6, "mix": "2"})
        assert info["alsa"]["pga"]["db"] == 20 and info["alsa"]["adc"]["db"] == 3
        assert abs(a.gain - 10 ** (6 / 20)) < 1e-6 and a.mixer.mix == "2" and "error" not in info
        assert json.loads((Path(d) / "mic.json").read_text()) == {"pga_db": 20.0, "adc_db": 3.0,
                                                                   "gain_db": 6.0, "mix": "2"}
        # перезагрузка Pi: плата забыла регуляторы, колонка ставит их снова
        fa2 = FakeAmixer()
        a2 = AudioIn(None, 16000, 40, 600, lambda f: None, simulate=True, channels=4)
        ctl2 = M.MicControl(d, {}, "plughw:1,0", a2, runner=fa2)
        ctl2.start()
        assert fa2.ctl[1]["values"] == [20] and fa2.ctl[5]["values"] == [163]
        # нет платы: понятная ошибка, цифровое всё равно применяется
        ctl3 = M.MicControl(d, {}, None, a2)
        r = ctl3.apply({"pga_db": 10, "gain_db": 3})
        assert "нет регулятора" in r["error"] and r["gain_db"] == 3.0


def test_audio_in_falls_back_to_one_channel(tmp_path, monkeypatch):
    """Плата не отдаёт 4 канала: arecord с -c 4 пустой, с -c 1 пишет моно 16 кГц."""
    import io
    import subprocess

    class Proc:
        def __init__(self, args, **kwargs):
            ch = "4"
            for i, a in enumerate(args):
                if a == "-c" and i + 1 < len(args):
                    ch = args[i + 1]
            self.stdout = io.BytesIO(b"" if ch != "1" else b"\x00" * 64000)
            self.stderr = io.BytesIO(b"")

        def kill(self):
            pass

        def wait(self):
            return 0

    monkeypatch.setattr(subprocess, "Popen", Proc)
    from jarvis_speaker.audio_in import AudioIn
    got = []
    a = AudioIn("plughw:9,0", 16000, 40, 600, got.append, channels=4)
    a.start()
    t0 = time.time()
    while len(got) < 20 and time.time() - t0 < 5:
        time.sleep(0.05)
    a.stop()
    assert a.mixer.channels == 1 and len(got) >= 20 and len(got[0]) == 1280


def test_mixer_appears_later_after_boot():
    """Драйвер платы поднялся позже службы: регуляторы находятся при следующем обращении."""
    with tempfile.TemporaryDirectory() as d:
        ready = {"v": False}
        fa = FakeAmixer()

        def run(args):
            if not ready["v"]:
                raise OSError("Invalid card number")
            return fa(args)
        from jarvis_speaker.audio_in import AudioIn
        a = AudioIn(None, 16000, 40, 600, lambda f: None, simulate=True, channels=4)
        ctl = M.MicControl(d, {}, "plughw:1,0", a, runner=run)
        assert ctl.mixer.stages == {} and "Invalid card" in ctl.describe()["alsa_error"]
        ready["v"] = True
        r = ctl.apply({"pga_db": 18})
        assert r["alsa"]["pga"]["db"] == 18 and "error" not in r
