from jarvis_speaker.ui import ledanim as _m
globals().update({k: v for k, v in vars(_m).items() if not k.startswith('_')})
