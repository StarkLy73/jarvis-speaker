"""Анимация загрузки: тот же кадр, что у Ring, и передача кольца по файлу claim."""
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SPEAKER = os.path.join(HERE, "..", "speaker")
BOOTANIM = os.path.join(SPEAKER, "jarvis_speaker", "bootanim.py")
sys.path.insert(0, SPEAKER)

from jarvis_speaker import bootanim, leds  # noqa: E402


class _Out:
    def __init__(self):
        self.frames = []

    def write(self, px):
        self.frames.append(px)


def test_frame_matches_ring_phase():
    ring = leds.Ring(count=12, simulate=True)
    try:
        now_m, now_w = time.monotonic(), time.time()
        ring_frame = ring._boot(now_w - ring._t0)
        boot_frame = bootanim.boot_frame(12, now_m)
        diff = max(abs(a - b) for pa, pb in zip(ring_frame, boot_frame)
                   for a, b in zip(pa, pb))
        assert diff <= 2, (ring_frame, boot_frame)
    finally:
        ring._running = False


def test_claim_handoff(tmp_path):
    run_dir = tmp_path / "bootanim"
    run_dir.mkdir()
    out = _Out()
    result = {}
    th = threading.Thread(target=lambda: result.setdefault(
        "why", bootanim.run(out, 12, str(run_dir), max_seconds=30)))
    th.start()
    time.sleep(0.2)
    t = time.monotonic()
    assert leds.take_over_from_bootanim(str(run_dir), timeout=1.0)
    assert time.monotonic() - t < 0.3
    th.join(2)
    assert result["why"] == "claim"
    assert not run_dir.exists()
    assert out.frames and any(any(p) for p in out.frames[-1]), "последний кадр не гасится"


def test_no_bootanim_is_instant(tmp_path):
    t = time.monotonic()
    assert not leds.take_over_from_bootanim(str(tmp_path / "nope"))
    assert time.monotonic() - t < 0.05


def test_timeout_fades_out(tmp_path):
    run_dir = tmp_path / "b"
    run_dir.mkdir()
    out = _Out()
    assert bootanim.run(out, 12, str(run_dir), max_seconds=0.3) == "timeout"
    assert out.frames[-1] == [(0, 0, 0)] * 12


def test_script_runs_standalone(tmp_path):
    """Запуск как у службы: python3 -I путь/bootanim.py, без пакета в sys.path."""
    run_dir = tmp_path / "run"
    env = dict(os.environ, JARVIS_BOOTANIM_DIR=str(run_dir), JARVIS_BOOTANIM_MAX="0.5",
               JARVIS_SPEAKER_CONFIG=str(tmp_path / "none.toml"))
    r = subprocess.run([sys.executable, "-I", BOOTANIM, "--simulate"], env=env,
                       capture_output=True, text=True, timeout=10)
    assert r.returncode == 0, r.stderr
    assert "timeout" in r.stdout and "Traceback" not in r.stderr


def test_disabled_in_config(tmp_path):
    cfg = tmp_path / "s.toml"
    cfg.write_text("[leds]\nenabled = false\n")
    assert bootanim.load_settings(str(cfg))["enabled"] is False
    cfg.write_text("[leds]\nbrightness = 40\ncount = 6\n")
    s = bootanim.load_settings(str(cfg))
    assert s["brightness"] == 31 and s["count"] == 6
