"""Тот же jarvis_proto, что в common/. Импорт идёт от файла, чтобы слот связи его находил."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


def _find() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        path = parent / "common" / "jarvis_proto.py"
        if path.is_file():
            return path
    from runtime.layout import tree

    path = tree() / "common" / "jarvis_proto.py"
    if path.is_file():
        return path
    raise ImportError("нет common/jarvis_proto.py")


_path = _find()
_spec = importlib.util.spec_from_file_location("jarvis_proto", _path)
if _spec is None or _spec.loader is None:
    raise ImportError(f"не читается {_path}")
_module = importlib.util.module_from_spec(_spec)
sys.modules["jarvis_proto"] = _module
_spec.loader.exec_module(_module)

PROTO = _module.PROTO
DEFAULT_PORT = _module.DEFAULT_PORT
DISCOVERY_PORT = _module.DISCOVERY_PORT
DISCOVERY_QUERY = _module.DISCOVERY_QUERY
MIC_RATE = _module.MIC_RATE
CHUNK_MS = _module.CHUNK_MS
TTS_RATE = _module.TTS_RATE
STATES = _module.STATES
dumps = _module.dumps
loads = _module.loads
new_id = _module.new_id
