"""Это старый путь импорта; настоящий модуль — jarvis_speaker.ui.ledanim."""
from jarvis_speaker.ui import ledanim as _m
globals().update({k: v for k, v in vars(_m).items() if not k.startswith('_')})
