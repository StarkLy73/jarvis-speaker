"""Колонка 0.13.6: общий старт, подравнивание темпа, вспышка кольца."""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "speaker"))

from jarvis_speaker.audio.audio_out import AudioOut, stretch_pcm  # noqa: E402
from jarvis_speaker.ui.ledanim import RingAnim  # noqa: E402


def test_stretch_slows_down_when_ratio_above_one():
    pcm = (b"\x00\x10" * 400)
    same = stretch_pcm(pcm, 2, 1, 1.0)
    assert same == pcm
    slow = stretch_pcm(pcm, 2, 1, 1.5)
    assert len(slow) > len(pcm)
    fast = stretch_pcm(pcm, 2, 1, 0.5)
    assert 0 < len(fast) < len(pcm)


def test_hold_until_release_and_nudge():
    out = AudioOut("sim", simulate=True, prebuffer_ms=10, buffer_ms=0, fade_ms=0)
    out.start("song", 16000, channels=1, fmt="s16le", hold=True)
    out.write(b"\x01\x00" * 1600)          # 0,1 с
    time.sleep(0.2)
    assert out.song_s("song") == 0.0
    out.nudge("song", 0.08)
    assert abs(out._cur.ratio - 1.012) < 1e-6
    out.nudge("song", 0.0)
    assert out._cur.ratio == 1.0
    out.release("song")
    time.sleep(0.35)
    assert out.song_s("song") > 0.05
    out.stop()


def test_dance_flash_rises_from_rainbow():
    ring = RingAnim(12)
    ring.set_state("dance", fade=0)
    dim = ring.frame()
    assert max(dim[0]) > 40                      # радуга видна и без удара
    assert dim[0] != dim[6]                      # по кругу цвет разный
    ring.flash((255, 255, 255))
    ring._flash_at = time.time() - 0.04          # пик атаки
    hit = ring.frame()
    assert min(hit[0]) > 180
    ring._flash_at = time.time() - 5
    rest = ring.frame()
    assert rest[0] != (255, 255, 255)


def test_volume_bar_starts_at_two_greens_and_eases():
    ring = RingAnim(12)
    ring.show_volume(1.0, previous=0.0)
    now = ring._vol_t0
    start = ring.frame(now)
    lit = [c for c in start if c != (0, 0, 0)]
    assert len(lit) == 2
    assert lit[0][1] > lit[0][0]                # зелёный
    full = ring.frame(now + 1.0)
    assert all(c != (0, 0, 0) for c in full)
    assert full[-1][0] > full[-1][1]            # последний — красный


def test_weak_word_lights_six_white_leds():
    ring = RingAnim(12)
    ring.scout = 0.0
    ring.set_state("scout", fade=0)
    dim = ring.frame(ring._t0)
    lit = [i for i, c in enumerate(dim) if c != (0, 0, 0)]
    assert lit == [0, 2, 4, 6, 8, 10]
    assert dim[0] == (2, 2, 2)                  # оценка 0 → 1% белого
    ring.scout = 1.0
    bright = ring.frame(ring._t0)
    assert bright[0] == (38, 38, 38)            # оценка 1 → 15% белого
    assert bright[1] == (0, 0, 0)
