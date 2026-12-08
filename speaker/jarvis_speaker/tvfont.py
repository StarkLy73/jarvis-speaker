"""Это старый путь импорта; настоящий модуль — jarvis_speaker.features.tv.tvfont."""
from jarvis_speaker.features.tv import tvfont as _m
globals().update({k: v for k, v in vars(_m).items() if not k.startswith('_')})
