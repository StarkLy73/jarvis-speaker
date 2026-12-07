"""Совместимость: jarvis_speaker.mic → audio.mic."""
from jarvis_speaker.audio import mic as _impl
import sys
sys.modules[__name__] = _impl
