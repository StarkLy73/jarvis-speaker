"""Колонка 0.12.0: системная громкость платы — регулятор ALSA карты вывода.
Запуск:  python3 tests/test_hwvolume.py"""
import json
import math
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "speaker"))

from jarvis_speaker.outmixer import HwVolume, pick_control, split_text  # noqa: E402
from jarvis_speaker.mic import parse_contents  # noqa: E402
from jarvis_speaker.volume import Volume  # noqa: E402

# джек Raspberry Pi (bcm2835 Headphones), как его показывает amixer -c 0 contents
JACK = """numid=2,iface=MIXER,name='PCM Playback Switch'
  ; type=BOOLEAN,access=rw------,values=1
  : values=off
numid=1,iface=MIXER,name='PCM Playback Volume'
  ; type=INTEGER,access=rw---R--,values=1,min=-10239,max=400,step=0
  : values=-2000
  | dBscale-min=-102.39dB,step=0.01dB,mute=1
"""

# ReSpeaker 2-Mic (WM8960): несколько регуляторов, нужен «Speaker»
WM8960 = """numid=1,iface=MIXER,name='Capture Volume'
  ; type=INTEGER,access=rw---R--,values=2,min=0,max=63,step=0
  : values=39,39
  | dBscale-min=-17.25dB,step=0.75dB,mute=0
numid=10,iface=MIXER,name='Playback Volume'
  ; type=INTEGER,access=rw---R--,values=2,min=0,max=255,step=0
  : values=255,255
  | dBscale-min=-127.50dB,step=0.50dB,mute=1
numid=11,iface=MIXER,name='Headphone Playback Volume'
  ; type=INTEGER,access=rw---R--,values=2,min=0,max=127,step=0
  : values=109,109
  | dBscale-min=-121.00dB,step=1.00dB,mute=1
numid=13,iface=MIXER,name='Speaker Playback Volume'
  ; type=INTEGER,access=rw---R--,values=2,min=0,max=127,step=0
  : values=121,121
  | dBscale-min=-121.00dB,step=1.00dB,mute=1
numid=15,iface=MIXER,name='Speaker DC Volume'
  ; type=INTEGER,access=rw---R--,values=1,min=0,max=5,step=0
  : values=4
  | dBscale-min=0.00dB,step=0.30dB,mute=0
numid=20,iface=MIXER,name='Left Boost Mixer LINPUT1 Switch'
  ; type=BOOLEAN,access=rw------,values=1
  : values=on
"""

# USB-карта: регулятор без шкалы дБ
USB_NODB = """numid=3,iface=MIXER,name='PCM Playback Volume'
  ; type=INTEGER,access=rw---R--,values=2,min=0,max=100,step=0
  : values=80,80
"""


class FakeAmixer:
    """amixer с одной картой: contents и cset numid=N меняют значения в тексте."""

    def __init__(self, text):
        self.text = text
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        if "contents" in args:
            return self.text
        if "cset" in args:
            numid = int(args[-2].split("=")[1])
            vals = args[-1]
            self.text = re.sub(r"(numid=%d,[^\n]*\n[^\n]*\n\s*: values=)[^\n]+" % numid,
                               lambda m: m.group(1) + vals, self.text)
            return ""
        raise OSError("неизвестная команда")

    def value(self, numid):
        m = re.search(r"numid=%d,[^\n]*\n[^\n]*\n\s*: values=([^\n]+)" % numid, self.text)
        return m.group(1)


def test_pick_control():
    assert pick_control(parse_contents(JACK))["name"] == "PCM Playback Volume"
    assert pick_control(parse_contents(WM8960))["name"] == "Speaker Playback Volume"
    assert pick_control(parse_contents(WM8960), "Headphone")["name"] == "Headphone Playback Volume"
    assert pick_control(parse_contents(WM8960), "Нет такого") is None


def test_jack_split_and_unmute():
    am = FakeAmixer(JACK)
    hw = HwVolume("plughw:0,0", runner=am)
    assert hw.active and hw.max_db == 4.0 and hw.ceiling_db == 0.0
    # 100% -> регулятор 0 дБ (не +4: потолок), программно 0
    sw = hw.apply(0.0)
    assert hw.hw_db == 0.0 and sw == 0.0
    assert am.value(1) == "0"
    assert am.value(2) == "on"                     # регулятор был выключен — включили
    # 50% (−12 дБ) -> регулятор −6, программно −6 (запас под «+6 дБ на крик»)
    sw = hw.apply(-12.0)
    assert abs(hw.hw_db + 6.0) < 1e-9 and abs(sw + 6.0) < 1e-9
    assert am.value(1) == "-600"
    # повтор того же — amixer не дёргаем
    n = len(am.calls)
    hw.apply(-12.0)
    assert len(am.calls) == n
    # тишина
    assert hw.apply(-math.inf) == -math.inf and am.value(1) == "-10239"


def test_reply_level_does_not_add_headroom():
    """Ответ просит готовые децибелы. Запас +6 дБ оставил бы ручку громче цели."""
    am = FakeAmixer(JACK)
    hw = HwVolume("plughw:0,0", runner=am)
    sw = hw.apply(-14.0, headroom=0.0)
    assert abs(hw.hw_db + 14.0) < 1e-6 and abs(sw) < 1e-6
    # прежний запас для ползунка не сломан
    sw = hw.apply(-40.0)
    assert abs(hw.hw_db + 34.0) < 1e-6 and abs(sw + 6.0) < 1e-6


def test_wm8960_steps_and_ceiling():
    am = FakeAmixer(WM8960)
    hw = HwVolume("plughw:CARD=seeed2micvoicec,DEV=0", runner=am)
    assert hw.card == "seeed2micvoicec"
    _, h, sw = hw.split(-20.3)                    # шаг 1 дБ: регулятор −14, остаток −6,3
    assert h == -14.0 and abs(sw + 6.3) < 1e-9
    hw.set_ceiling(-10)                           # усилитель слишком громкий
    _, h, sw = hw.split(0.0)
    assert h == -10.0 and sw == 10.0              # остаток положительный: множитель упрётся в 1,0
    hw.apply(-12.0)
    assert am.value(13) == "111,111"              # оба канала: −121 + 111 = −10 дБ (потолок)


def test_software_fallbacks():
    hw = HwVolume("plughw:1,0", runner=FakeAmixer(USB_NODB))
    assert not hw.active and "шкалы" in hw.reason
    assert hw.apply(-12.0) == -12.0
    hw = HwVolume("plughw:0,0", mode="software", runner=FakeAmixer(JACK))
    assert not hw.active and hw.describe()["kind"] == "sw"

    def broken(args):
        raise OSError("amixer: Invalid card number")
    hw = HwVolume("plughw:5,0", runner=broken)
    assert not hw.active and "amixer" in hw.reason


def test_volume_uses_hw_and_keeps_total():
    am = FakeAmixer(JACK)
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "volume.json"
        v = Volume(p, default=0.5)
        v.attach_hw(HwVolume("plughw:0,0", runner=am))
        # 50%: всего −12 дБ (кривая v²) = регулятор −6 + программно −6
        assert abs(v.gain() - 10 ** (-6 / 20)) < 1e-3
        assert abs(v.total_db() - 40 * math.log10(0.5)) < 1e-6
        assert abs(v.gain(+6) - 1.0) < 1e-3          # «громко»: +6 дБ ещё слышно
        v.set(1.0, "server")
        assert v.gain() == 1.0 and am.value(1) == "0"
        v.set(0.1, "server")                         # −40 дБ: всё на регуляторе (−34) + программно −6
        assert am.value(1) == "-3400" and abs(v.total_db() + 40) < 1e-6
        v.set(0.0, "server")
        assert v.gain() == 0.0
        v.remember(hw_ceiling_db=-3.0, sounds=0.5)
        saved = json.loads(p.read_text())
        assert saved == {"volume": 0.0, "hw_ceiling_db": -3.0, "sounds": 0.5}
        v2 = Volume(p, default=0.3)
        assert v2.saved == {"hw_ceiling_db": -3.0, "sounds": 0.5}


def test_failed_cset_falls_back_to_software():
    am = FakeAmixer(JACK)
    hw = HwVolume("plughw:0,0", runner=am)
    hw.apply(0.0)

    def fail(args):
        if "cset" in args:
            raise OSError("нет прав")
        return am(args)
    hw.run = fail
    sw = hw.apply(-20.0)                      # регулятор остался на 0 дБ -> программно все −20
    assert sw == -20.0 and hw.hw_db == 0.0


def test_split_text():
    hw = HwVolume("plughw:0,0", runner=FakeAmixer(JACK))
    assert split_text(hw, 0.5) == "при 50%: регулятор -6.0 дБ + программно -6.0 дБ"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
