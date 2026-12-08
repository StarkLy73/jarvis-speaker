"""Автоопределение микрофона и динамика по выводу arecord -l / aplay -l."""
import logging
import re
import subprocess

log = logging.getLogger("devices")

_CARD = re.compile(r"card (\d+): (\S+) \[(.*?)\], device (\d+): (.*)")
_MIC_HINTS = ("ac10", "seeed", "voicecard", "4mic", "respeaker")


def _list(cmd: str) -> list[tuple[str, str]]:
    """[(plughw:N,M, описание строкой)]"""
    try:
        out = subprocess.run([cmd, "-l"], capture_output=True, text=True,
                             timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    res = []
    for line in out.splitlines():
        m = _CARD.search(line)
        if m:
            res.append((f"plughw:{m.group(1)},{m.group(4)}", line.strip()))
    return res


def find_mic() -> str | None:
    """Ищет карту записи в arecord -l: сначала по известным именам микрофонных плат."""
    devs = _list("arecord")
    for dev, desc in devs:
        if any(h in desc.lower() for h in _MIC_HINTS):
            return dev
    return devs[0][0] if devs else None


def find_speaker() -> str | None:
    """Ищет карту воспроизведения в aplay -l, пропуская HDMI и микрофонные платы."""
    devs = _list("aplay")
    # AC108 — плата микрофонов; HDMI обычно не нужен
    good = [d for d in devs
            if "hdmi" not in d[1].lower()
            and not any(h in d[1].lower() for h in _MIC_HINTS)]
    for dev, desc in good:
        if "usb" in desc.lower():
            return dev
    if good:
        return good[0][0]
    return devs[0][0] if devs else None


def resolve(cfg_audio: dict) -> tuple[str | None, str | None]:
    """Подставляет вместо auto найденные устройства микрофона и динамика."""
    mic, spk = cfg_audio["mic"], cfg_audio["speaker"]
    if mic == "auto":
        mic = find_mic()
    if spk == "auto":
        spk = find_speaker()
    log.info("Микрофон: %s, динамик: %s", mic, spk)
    return mic, spk


# ---------------------------------------------------------------- что умеет выход

_HW = re.compile(r"^(?:plug)?hw:(?:CARD=)?([^,]+)(?:,(?:DEV=)?(\d+))?$")
_JACK_HINTS = ("headphones", "bcm2835", "analog")
FALLBACK_OUT = {"formats": ["S16_LE"], "rate_min": 44100, "rate_max": 48000,
                "channels_max": 2, "probed": False}


def parse_hw_params(text: str) -> dict | None:
    """Вывод aplay --dump-hw-params -> {formats, rate_min, rate_max, channels_max}."""
    out = {}
    for line in text.splitlines():
        k, _, v = line.partition(":")
        k, v = k.strip().upper(), v.strip()
        if k == "FORMAT":
            out["formats"] = v.split()
        elif k in ("RATE", "CHANNELS"):
            nums = [int(float(x)) for x in re.findall(r"\d+(?:\.\d+)?", v)]
            if not nums:
                continue
            if k == "RATE":
                out["rate_min"], out["rate_max"] = min(nums), max(nums)
            else:
                out["channels_max"] = max(nums)
    if not {"formats", "rate_min", "channels_max"} <= set(out):
        return None
    return out


def output_caps(device: str | None, max_rate: int = 0, bits: int = 32, simulate=False) -> dict:
    """Что умеет выход колонки (частоты, форматы, каналы) — для музыки в качестве файла.
    Спрашиваем само устройство (hw:N,M, без пересчёта plughw). Не вышло — 44,1/48 кГц,
    16 бит, стерео: это умеет любой выход через plughw."""
    caps = dict(FALLBACK_OUT)
    if not simulate:
        m = _HW.match(str(device or ""))
        if m:
            hw = f"hw:{m.group(1)},{m.group(2) or 0}"
            try:
                r = subprocess.run(["aplay", "-D", hw, "--dump-hw-params", "-t", "raw", "-d", "1",
                                    "/dev/null"], capture_output=True, text=True, timeout=5)
                got = parse_hw_params(r.stderr + r.stdout)
            except (OSError, subprocess.SubprocessError):
                got = None
            if got:
                caps = dict(got, probed=True)
            try:
                desc = next((d for dev, d in _list("aplay")
                             if dev == f"plughw:{m.group(1)},{m.group(2) or 0}"), "")
            except Exception:  # noqa: BLE001
                desc = ""
            if any(h in desc.lower() for h in _JACK_HINTS) or "headphones" in m.group(1).lower():
                # джек Pi — ШИМ (~11 бит): выше 48 кГц и 16 бит ничего не прибавят
                caps["rate_max"] = min(caps["rate_max"], 48000)
                caps["formats"] = [f for f in caps["formats"] if f == "S16_LE"] or ["S16_LE"]
                caps["jack"] = True
    if max_rate:
        caps["rate_max"] = max(caps["rate_min"], min(caps["rate_max"], int(max_rate)))
    if int(bits) < 32:
        caps["formats"] = [f for f in caps["formats"] if f == "S16_LE"] or ["S16_LE"]
    # звук идёт через plughw: S32_LE он сам уложит в S24_3LE/S24_LE карты без потерь,
    # поэтому 32 бита шлём, если карта умеет хоть какие-то 24 или 32 бита
    hi = any(f.startswith(("S24", "S32")) for f in caps["formats"])
    caps["formats"] = ["S16_LE", "S32_LE"] if hi else ["S16_LE"]
    return caps
