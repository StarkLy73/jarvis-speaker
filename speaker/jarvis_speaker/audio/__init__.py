"""Аудио I/O, микрофоны, громкость и системные тоны."""

__all__ = [
    "AudioIn", "AudioOut", "fade_out", "NoiseMeter", "apply_gain", "apply_ramp",
    "frame_db", "read_wav_16k_mono", "write_wav", "MicControl", "card_channels",
    "card_of", "AutoGain", "Volume", "parse_request", "HwVolume", "SoundPlayer",
]


def __getattr__(name: str):
    if name in ("AudioIn",):
        from .audio_in import AudioIn
        return AudioIn
    if name in ("AudioOut", "fade_out"):
        from .audio_out import AudioOut, fade_out
        return {"AudioOut": AudioOut, "fade_out": fade_out}[name]
    if name in ("NoiseMeter", "apply_gain", "apply_ramp", "frame_db",
                "read_wav_16k_mono", "write_wav"):
        from . import levels
        return getattr(levels, name)
    if name in ("MicControl", "card_channels", "card_of"):
        from . import mic
        return getattr(mic, name)
    if name == "AutoGain":
        from .agc import AutoGain
        return AutoGain
    if name in ("Volume", "parse_request"):
        from . import volume
        return getattr(volume, name)
    if name == "HwVolume":
        from .outmixer import HwVolume
        return HwVolume
    if name == "SoundPlayer":
        from .sounds import SoundPlayer
        return SoundPlayer
    raise AttributeError(name)
