"""Кодовое слово поверх музыки: после эхоподавления кадр тихий, модели — нормализованная копия."""
import math
import sys
from array import array
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "speaker"))
sys.path.insert(0, str(HERE))

from jarvis_speaker.audio.levels import frame_db  # noqa: E402
from jarvis_speaker.wake.level import MAX_GAIN_DB, TARGET_DB, WakeNorm  # noqa: E402
from test_wake import _app  # noqa: E402


def tone(db, n=640):
    amp = 32768.0 * 10 ** (db / 20.0) * math.sqrt(2)
    a = array("h", (int(max(-32767, min(32767, amp * math.sin(i * 0.31)))) for i in range(n)))
    return a.tobytes()


def test_quiet_word_is_lifted_only_while_playback_is_on():
    norm = WakeNorm()
    quiet = tone(-40)
    plain = [frame_db(norm.apply(quiet, False)) for _ in range(8)]
    assert max(plain) == pytest.approx(-40, abs=1.5)
    norm = WakeNorm()
    lifted = [frame_db(norm.apply(quiet, True)) for _ in range(10)]
    assert lifted[-1] == pytest.approx(TARGET_DB, abs=3)
    assert lifted[-1] > plain[-1] + 12


def test_silence_and_gain_cap_stay_put():
    norm = WakeNorm()
    silent = tone(-80)
    out = [frame_db(norm.apply(silent, True)) for _ in range(8)]
    assert max(out) < -70
    norm = WakeNorm()
    hot = tone(-30)
    heard = [frame_db(norm.apply(hot, True)) for _ in range(10)]
    assert heard[-1] == pytest.approx(TARGET_DB, abs=2)
    assert norm.gain_db <= MAX_GAIN_DB + 0.1


def test_model_hears_wake_word_over_music_only_after_normalization():
    """Модель, которая не берёт слово тише −26 дБ, молчит на тихом остатке и берёт его,
    когда эхоподавление музыки включено и кадр для неё поднят."""
    frame = tone(-40)
    a, _ = _app()
    if not a.echo.ok:
        pytest.skip("нет numpy, эхоподавление не собралось")

    class LevelModel:
        name = "openwakeword"
        word = "hey_jarvis"
        words = ["hey_jarvis"]
        n = 0

        def feed(self, pcm):
            self.n += 1
            return frame_db(pcm) > -26

        def pending(self):
            return False

        def reset(self):
            pass

        def close(self):
            pass

    a.wake = LevelModel()
    seen = []
    sent = []
    real_feed = a.wake.feed

    def feed(pcm):
        seen.append(frame_db(pcm))
        return real_feed(pcm)

    a.wake.feed = feed
    a.link.send_json = lambda t, **kw: sent.append((t, kw))
    a.link.send_binary = lambda b: sent.append(("bin", b))
    for _ in range(12):
        a._on_frame(frame)
    assert a.turn is None and max(seen) < -35

    a.echo.ref.last_write = a.echo.mic_idx + 1000
    for _ in range(12):
        a._on_frame(frame)
    starts = [kw for t, kw in sent if t == "turn_start"]
    assert len(starts) == 1 and starts[0]["wake_word"] == "hey_jarvis"
    assert max(seen) > -26
    a._on_frame(frame)
    blobs = [b for t, b in sent if t == "bin"]
    assert blobs and frame_db(blobs[-1]) == pytest.approx(-40, abs=1.5)
