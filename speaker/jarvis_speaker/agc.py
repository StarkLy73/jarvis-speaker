"""Совместимость: jarvis_speaker.agc → audio.agc."""
from jarvis_speaker.audio import agc as _impl
import sys
sys.modules[__name__] = _impl
