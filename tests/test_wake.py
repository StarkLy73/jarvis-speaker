"""Кодовое слово: поиск моделей, логика срабатывания, связка с приложением.

Запуск:  python3 tests/test_wake.py   (или pytest)
Тесты с настоящими моделями пропускаются, если нет numpy/onnxruntime.
"""
import os
import sys
import tempfile
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEAKER = HERE.parent / "speaker"
sys.path.insert(0, str(SPEAKER))
os.environ.setdefault("JARVIS_STATE_DIR", str(HERE / "_state"))

from jarvis_speaker import config  # noqa: E402
from jarvis_speaker.wake import oww  # noqa: E402

try:
    import numpy as np  # noqa: F401
    import onnxruntime  # noqa: F401
    HAVE_ORT = True
except ImportError:
    HAVE_ORT = False

FRAME = bytes(1280)          # 40 мс тишины


def wake_cfg(**kw):
    c = dict(config.DEFAULTS["wake"])
    c.update(manual_trigger=False, log_scores_above=0, min_threshold=0, min_patience=1)
    c.update(kw)
    return c


class FakeEngine:
    """Подменяет нейросеть: отдаёт оценки из списка, по одной на шаг 80 мс."""

    def __init__(self, seq, names=("hey_jarvis",)):
        self.seq = list(seq)
        self.names = names
        self.resets = 0
        self.calls = 0

    def process(self, chunk):
        assert len(chunk) == 1280
        self.calls += 1
        v = self.seq.pop(0) if self.seq else 0.0
        if isinstance(v, dict):
            return v
        return {n: v for n in self.names}

    def reset(self):
        self.resets += 1


def make_det(seq, **kw):
    det = oww.OpenWakeWordDetector(wake_cfg(**kw), None)
    det.engine = FakeEngine(seq, tuple(det.words))
    return det


def feed_steps(det, n):
    """n шагов по 80 мс = 2n кадров по 40 мс. Возвращает номера шагов со срабатыванием."""
    fired = []
    for i in range(2 * n):
        if det.feed(FRAME):
            fired.append(i // 2 + 1)
    return fired


# ---------------- поиск моделей ----------------

def test_find_model_by_name_and_path():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        (d / "hey_jarvis_v0.1.onnx").write_bytes(b"x")
        (d / "privet_dzharvis.onnx").write_bytes(b"x")
        assert oww.find_model("hey_jarvis", [d]).name == "hey_jarvis_v0.1.onnx"
        assert oww.find_model("privet_dzharvis", [d]).name == "privet_dzharvis.onnx"
        assert oww.find_model("privet_dzharvis.onnx", [d]).name == "privet_dzharvis.onnx"
        assert oww.find_model(str(d / "privet_dzharvis.onnx"), []).parent == d
        for bad in ("alexa", str(d / "nope.onnx")):
            try:
                oww.find_model(bad, [d])
                raise AssertionError(bad)
            except FileNotFoundError:
                pass
        try:
            oww.find_model("x.tflite", [d])
            raise AssertionError("tflite")
        except ValueError:
            pass


def test_word_name():
    assert oww.word_name(Path("hey_jarvis_v0.1.onnx")) == "hey_jarvis"
    assert oww.word_name(Path("privet_dzharvis.onnx")) == "privet_dzharvis"
    assert oww.word_name(Path("my_vova.onnx")) == "my_vova"


def test_bundled_models_present():
    for f in (oww.MELSPEC, oww.EMBEDDING, "hey_jarvis_v0.1.onnx"):
        assert (oww.PKG_MODELS / f).is_file(), f


# ---------------- логика срабатывания (поддельная нейросеть) ----------------

def test_warmup_threshold_and_word():
    if not HAVE_ORT:
        return
    # первые 5 шагов после старта игнорируются, даже с высокой оценкой
    det = make_det([0.9] * 5 + [0.1, 0.49, 0.51, 0.0])
    assert feed_steps(det, 9) == [8]
    assert det.word == "hey_jarvis"


def test_patience():
    if not HAVE_ORT:
        return
    det = make_det([0] * 5 + [0.8, 0.1, 0.8, 0.8, 0.8], patience=2)
    assert feed_steps(det, 10) == [9]


def test_cooldown_and_reset_after_fire():
    if not HAVE_ORT:
        return
    det = make_det([0] * 5 + [0.9] + [0] * 5 + [0.9] * 3, cooldown_s=60)
    fired = feed_steps(det, 14)
    # после срабатывания движок сбрасывается и снова 5 шагов «прогрева»,
    # а дальше пауза cooldown_s не даёт сработать повторно
    assert fired == [6], fired
    assert det.engine.resets == 1


def test_reset_from_other_thread_is_deferred():
    if not HAVE_ORT:
        return
    det = make_det([0.0] * 20)
    feed_steps(det, 3)
    t = threading.Thread(target=det.reset)
    t.start()
    t.join()
    assert det.engine.resets == 0          # в чужом потоке движок не трогается
    det.feed(FRAME)
    assert det.engine.resets == 1          # сброс выполнился в потоке микрофона
    det.reset()
    det.feed(FRAME)
    assert det.engine.resets == 1          # чистое состояние повторно не сбрасывается


def test_odd_frame_sizes_are_accumulated():
    if not HAVE_ORT:
        return
    det = make_det([0.0] * 50)
    for _ in range(10):
        det.feed(bytes(1000))               # 31,25 мс
    assert det.engine.calls == 10 * 500 // 1280


def test_several_models_per_threshold():
    if not HAVE_ORT:
        return
    with tempfile.TemporaryDirectory() as d:
        src = oww.PKG_MODELS / "hey_jarvis_v0.1.onnx"
        (Path(d) / "privet_dzharvis.onnx").write_bytes(src.read_bytes())
        det = oww.OpenWakeWordDetector(
            wake_cfg(models=["hey_jarvis", "privet_dzharvis"], model_dir=d,
                     thresholds={"privet_dzharvis": 0.7}), None)
        assert det.words == ["hey_jarvis", "privet_dzharvis"]
        assert det.thresholds == {"hey_jarvis": 0.5, "privet_dzharvis": 0.7}
        det.engine = FakeEngine([0] * 5 + [{"hey_jarvis": 0.1, "privet_dzharvis": 0.6},
                                           {"hey_jarvis": 0.1, "privet_dzharvis": 0.75}])
        assert feed_steps(det, 7) == [7]
        assert det.word == "privet_dzharvis"


def test_manual_trigger_still_works():
    if not HAVE_ORT:
        return
    with tempfile.TemporaryDirectory() as d:
        det = oww.OpenWakeWordDetector(wake_cfg(manual_trigger=True), d)
        det.engine = FakeEngine([0.0] * 10)
        assert not det.feed(FRAME)
        Path(d, "wake").touch()
        import time
        time.sleep(0.25)
        assert det.pending()
        assert det.feed(FRAME) and det.word == "manual"


# ---------------- настоящие модели ----------------

def test_real_models_quiet_on_silence_and_noise():
    if not HAVE_ORT:
        return
    import numpy as np
    det = oww.OpenWakeWordDetector(wake_cfg(), None)
    rng = np.random.default_rng(1)
    audio = np.concatenate((np.zeros(16000 * 2), rng.normal(0, 800, 16000 * 4))).astype(np.int16)
    raw = audio.tobytes()
    fired = sum(det.feed(raw[i:i + 1280]) for i in range(0, len(raw) - 1279, 1280))
    assert fired == 0


def test_loader_falls_back_to_stub():
    from jarvis_speaker.wake import load_detector
    d = load_detector({"wake": wake_cfg(models=["no_such_model"])}, None)
    assert d.name == "stub"
    try:
        load_detector({"wake": wake_cfg(models=["no_such_model"])}, None, fallback=False)
        raise AssertionError("должна быть ошибка")
    except FileNotFoundError:
        pass


# ---------------- связка с приложением ----------------

class FakeDetector:
    name = "openwakeword"
    word = "hey_jarvis"
    words = ["hey_jarvis"]

    def __init__(self):
        self.fire_on = set()
        self.n = 0
        self.resets = 0
        self.before_return = None

    def feed(self, frame):
        self.n += 1
        if self.before_return:
            self.before_return()
        return self.n in self.fire_on

    def pending(self):
        return False

    def reset(self):
        self.resets += 1

    def close(self):
        pass


def _app():
    from jarvis_speaker import app as app_mod
    cfg, _ = config.load_config(None)
    cfg["wake"]["engine"] = "stub"
    cfg["sounds"]["enabled"] = False
    a = app_mod.App(cfg, simulate=True, no_leds=True)
    sent = []
    a.link.send_json = lambda t, **kw: sent.append((t, kw))
    a.link.send_binary = lambda b: sent.append(("bin", len(b)))
    a.wake = FakeDetector()
    a.resolver.update(booted=True, net_up=True, link="up")
    a.sounds.quiet_until = 0
    return a, sent


def test_app_starts_turn_with_word_name():
    a, sent = _app()
    a.wake.fire_on = {3}
    for _ in range(3):
        a._on_frame(FRAME)
    starts = [kw for t, kw in sent if t == "turn_start"]
    assert len(starts) == 1 and starts[0]["wake_word"] == "hey_jarvis", sent
    assert a.turn is not None
    a._on_frame(FRAME)                      # дальше кадры идут на сервер
    assert sent[-1] == ("bin", 1280)
    a._cancel_all_timers()


def test_app_drops_detection_if_state_changed_meanwhile():
    a, sent = _app()
    a.wake.fire_on = {1}
    # пока детектор считал, связь пропала
    a.wake.before_return = lambda: a._on_link_state("connecting")
    a._on_frame(FRAME)
    assert a.turn is None
    assert not [t for t, _ in sent if t == "turn_start"]
    a._cancel_all_timers()


def test_app_caps_name_the_models():
    a, _ = _app()
    assert a._wake_caps() == "openwakeword:hey_jarvis"


def _media(a, sid="m1"):
    """Сервер присылает радио/свою музыку: tts_start media без turn."""
    a._on_json({"t": "tts_start", "id": sid, "rate": 48000, "media": True})
    a.out.write(bytes(48000))


def test_wake_word_heard_over_music():
    a, sent = _app()
    _media(a)
    assert a.out.is_busy() and a._media_playing() and a.resolver.state == "ready"
    a.wake.fire_on = {2}
    a._on_frame(FRAME)
    a._on_frame(FRAME)
    starts = [kw for t, kw in sent if t == "turn_start"]
    assert len(starts) == 1, sent
    assert a._media_id == "m1" and a.out.is_busy()
    assert a.out._cur.env_to == 0.0
    assert a.out._cur.env == 0.0 or abs(a.out._cur.env_dur - 0.5) < 1e-6
    a._cancel_all_timers()


def test_no_listening_over_music_when_disabled_or_over_answer():
    a, sent = _app()
    a.cfg["wake"]["during_media"] = False
    _media(a)
    a.wake.fire_on = {1}
    a._on_frame(FRAME)
    assert not [t for t, _ in sent if t == "turn_start"]
    a._on_json({"t": "tts_end", "id": "m1"})
    a._cancel_all_timers()
    # ответ ассистента — с 0.13.8 кодовое слово обрывает его и начинает диалог
    b, sent = _app()
    b._on_json({"t": "tts_start", "id": "r1", "rate": 48000})
    b.out.write(bytes(48000))
    b.wake.fire_on = {1}
    b._on_frame(FRAME)
    starts = [kw for t, kw in sent if t == "turn_start"]
    assert len(starts) == 1 and starts[0]["wake_word"] == "hey_jarvis"
    assert not b.out.is_busy()
    b._cancel_all_timers()


def test_real_detector_keeps_clip_for_server():
    """Регресс 0.10.2: детектор сбрасывал звук до того, как колонка его отправит,
    и сервер не получал ни одного срабатывания для «Из работы»."""
    import base64
    import numpy as np
    seq = [0.0] * 40 + [0.95, 0.95, 0.95]
    det = make_det(seq, threshold=0.5)
    a, sent = _app()
    a.cfg["wake"]["gate"] = {"enabled": False}       # тишина вместо голоса: проверку голоса — мимо
    a.wake = det
    for _ in range(2 * len(seq)):
        a._on_frame(FRAME)
        if a.turn is not None:
            break
    assert a.turn is not None, "не сработало"
    clips = [kw for t, kw in sent if t == "event" and kw.get("name") == "wake_clip"]
    assert len(clips) == 1, [t for t, _ in sent]
    d = clips[0]["data"]
    pcm = np.frombuffer(base64.b64decode(d["pcm"]), "<i2")
    assert len(pcm) >= 16000 and d["turn"] == a.turn["id"] and d["word"] == "hey_jarvis"
    a._cancel_all_timers()


if __name__ == "__main__":
    if not HAVE_ORT:
        print("numpy/onnxruntime нет: тесты с моделями пропущены")
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f()
            print("ok", n)
