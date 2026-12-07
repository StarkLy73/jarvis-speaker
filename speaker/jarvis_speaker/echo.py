"""Совместимость: jarvis_speaker.echo → aec.echo."""
from jarvis_speaker.aec import echo as _impl
import sys
sys.modules[__name__] = _impl
