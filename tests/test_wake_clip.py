"""Колонка 0.8.1: звук срабатывания серверу и запасная интонация классификатора."""
import base64
import json
import os
import sys
import types

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "speaker"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "common"))

from jarvis_speaker.wake.style import StyleModel  # noqa: E402


def test_style_fallback(tmp_path):
    d = {"format": "jarvis-style-1", "classes": ["whisper", "normal", "shout"], "acoustic": [], "use_emb": False,
         "mu": [0.0], "sd": [1.0], "W": [[0.0, 0.0, 0.0]], "b": [0.0, 0.0, 1.0], "fallback": "normal", "min_conf": 0.6}
    p = tmp_path / "j.style.json"
    p.write_text(json.dumps(d))
    sm = StyleModel(str(p))
    sm.vector = lambda w, a: np.zeros(1)
    st, probs = sm.classify(None, None)
    assert st == "normal" and max(probs, key=probs.get) == "shout"
    d.pop("fallback")                                 # набор моделей до 0.12.0: как раньше
    p.write_text(json.dumps(d))
    sm = StyleModel(str(p))
    sm.vector = lambda w, a: np.zeros(1)
    assert sm.classify(None, None)[0] == "shout"


def test_send_wake_clip():
    from jarvis_speaker.core.dialog import Dialog
    sent = []
    app = types.SimpleNamespace(turn={"id": "t1"}, cfg={"wake": {}},
                                link=types.SimpleNamespace(send_json=lambda t, **kw: sent.append((t, kw))))
    det = types.SimpleNamespace(_tail=(np.arange(33120) % 300).astype(np.int16), word="jarvis", score=0.77,
                                style="shout", style_p={"shout": 0.8})
    Dialog.send_wake_clip(types.SimpleNamespace(app=app), det)
    t, kw = sent[0]
    d = kw["data"]
    assert t == "event" and kw["name"] == "wake_clip" and d["turn"] == "t1" and d["style"] == "shout"
    assert np.array_equal(np.frombuffer(base64.b64decode(d["pcm"]), "<i2"), det._tail)
    app.cfg = {"wake": {"send_clip": False}}
    Dialog.send_wake_clip(types.SimpleNamespace(app=app), det)
    assert len(sent) == 1
