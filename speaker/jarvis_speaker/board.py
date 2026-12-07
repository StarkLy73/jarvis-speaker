"""Совместимость: jarvis_speaker.board → platform.board."""
from jarvis_speaker.platform import board as _impl
import sys
sys.modules[__name__] = _impl
