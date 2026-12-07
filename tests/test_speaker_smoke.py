"""Дымовой тест колонки: --doctor не падает и возвращает код 0/1."""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SPEAKER = os.path.join(HERE, "..", "speaker")


def test_doctor_runs():
    env = dict(os.environ, JARVIS_STATE_DIR=os.path.join(HERE, "_state"))
    r = subprocess.run([sys.executable, "-m", "jarvis_speaker", "--doctor"], cwd=SPEAKER,
                       env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode in (0, 1), r.stderr
    assert "Итог:" in r.stdout and "Traceback" not in r.stderr, r.stdout + r.stderr


def test_common_is_found():
    r = subprocess.run([sys.executable, "-c",
                        "import jarvis_speaker, jarvis_proto; print(jarvis_proto.PROTO)"],
                       cwd=SPEAKER, capture_output=True, text=True, timeout=30)
    assert r.stdout.strip() == "1", r.stderr


def test_threads_do_not_shadow_thread_internals():
    """Python 3.13: у Thread есть внутренние _handle/_stop; подклассы не должны их затирать."""
    import threading
    sys.path.insert(0, SPEAKER)
    from jarvis_speaker.audio_in import AudioIn
    from jarvis_speaker.link import Link
    got = []
    mic = AudioIn("sim", 16000, 40, 600, got.append, simulate=True)
    mic.start()
    import time
    time.sleep(0.3)
    mic.stop()
    mic.join(2)
    assert len(got) >= 3 and not mic.is_alive(), got
    assert isinstance(Link.__mro__[1], type) and Link.__mro__[1] is threading.Thread


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f()
            print("ok", n)
