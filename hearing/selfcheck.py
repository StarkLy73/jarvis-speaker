"""Проверка слуха без платы: плоская волна, проверка сдвигов, кольцо, короткое эхо.

    python -m hearing.selfcheck
"""
from __future__ import annotations

import math

import numpy as np

from .aec import MicBank
from .confirm import confirm_pcm
from .doa import TalkerSeek, estimate
from .dsp import fractional_shift
from .geom import angle_diff, arrival_delays, beam_angles, positions
from .leds import GREEN, listen_pixels, track_pixels, wake_pixels
from .pipeline import Hearing
from .vad import SpeechFinder, decide
from .wake import LoudWake


def _check(cond, text):
    if not cond:
        raise SystemExit("не сошлось: " + text)
    print("ок:", text)


def _resonator(n: int, rate: int, f0: float, formant: float, bw: float) -> np.ndarray:
    """Одна форманта, возбуждённая импульсами основной частоты."""
    r = math.exp(-math.pi * float(bw) / float(rate))
    a1 = -2.0 * r * math.cos(2.0 * math.pi * float(formant) / float(rate))
    a2 = r * r
    step = max(1, int(round(float(rate) / float(f0))))
    y = np.empty(n, np.float64)
    y1 = 0.0
    y2 = 0.0
    for i in range(n):
        x = 1.0 if i % step == 0 else 0.0
        cur = x - a1 * y1 - a2 * y2
        y2 = y1
        y1 = cur
        y[i] = cur
    return y


def _glottal(n: int, rate: int, f0: float, formant: float, amp: float = 0.2) -> np.ndarray:
    """Три форманты. Silero принимает это как речь, ровный шум — нет."""
    y = _resonator(n, rate, f0, formant, 80.0)
    y = y + 0.55 * _resonator(n, rate, f0, formant * 1.7, 110.0)
    y = y + 0.25 * _resonator(n, rate, f0, min(formant * 2.4, rate * 0.45), 140.0)
    t = np.arange(n, dtype=np.float64) / float(rate)
    wobble = 3.0 + float(f0) / 70.0
    y = y * (0.65 + 0.35 * np.sin(2.0 * math.pi * wobble * t))
    peak = float(np.max(np.abs(y))) or 1.0
    return (y / peak * amp).astype(np.float32)


def _say(azimuth: float, n: int, rate: int = 48000, f0: float = 130.0,
         formant: float = 1200.0, amp: float = 0.2) -> np.ndarray:
    """Голос с направления. Задержки те же, что у плоской волны."""
    pos = positions(4)
    delays = arrival_delays(pos, azimuth, rate)
    src = _glottal(n, rate, f0, formant, amp)
    x = np.zeros((n, 4), np.float32)
    for c in range(4):
        x[:, c] = fractional_shift(src, float(delays[c]))
    return x


def _wave(azimuth: float, n: int, rate: int = 48000, amp: float = 0.25, seed: int = 0):
    """Полоса 1–2,8 кГц — та же, по которой ищется направление. Не чистый тон."""
    pos = positions(4)
    delays = arrival_delays(pos, azimuth, rate)
    rng = np.random.default_rng(seed)
    spec = np.fft.rfft(rng.normal(0, 1.0, n))
    freq = np.fft.rfftfreq(n, 1.0 / rate)
    spec[(freq < 1000.0) | (freq > 2800.0)] = 0
    src = np.fft.irfft(spec, n)
    peak = float(np.max(np.abs(src))) or 1.0
    src = src / peak * amp
    x = np.zeros((n, 4), np.float32)
    for c in range(4):
        x[:, c] = fractional_shift(src, float(delays[c]))
    return x


def check_direction():
    """Проверяет, что плоская волна даёт острый азимут около 20°, а шум — нет."""
    rate = 48000
    target = math.radians(20.0)
    x = _wave(target, 8192, rate)
    _delays, sharp, az = estimate(x, rate)
    _check(sharp, "голос даёт острый пик")
    _check(az is not None, "у голоса есть азимут")
    err = math.degrees(angle_diff(az, target))
    _check(err < 15.0, f"азимут {math.degrees(az):.1f}° при источнике 20° (ошибка {err:.1f}°)")
    noise = np.random.default_rng(1).normal(0, 0.05, (8192, 4))
    _d, sharp_n, _az = estimate(noise, rate)
    _check(not sharp_n, "шум не даёт острого пика")


def check_confirm():
    """Проверяет, что три сдвига проходят низкий порог и не проходят высокий."""
    pcm = np.zeros(16000, np.int16)
    pcm[2000:] = 8000

    def score(chunk):
        """Доля средней громкости куска от полной шкалы."""
        x = np.asarray(chunk, np.float32)
        if len(x) == 0:
            return 0.0
        return float(np.mean(np.abs(x)) / 32768.0)

    ok, scores = confirm_pcm(pcm, score, 0.05)
    _check(ok and len(scores) == 3, f"три сдвига приняты {scores}")
    ok_hi, _ = confirm_pcm(pcm, score, 0.9)
    _check(not ok_hi, "высокий порог отклоняет сдвиги")


def check_leds():
    """Проверяет белое слушание, зелёно-красный кадр слова и зелёный сектор слежения."""
    px = listen_pixels()
    _check(all(p == (255, 255, 255) for p in px), "режим слушания — белое кольцо")
    angles = np.deg2rad(np.arange(0, 360, 45))
    energy = np.array([0.1, 4.0, 0.2, 0.3, 0.4, 0.5, 0.2, 0.1])
    wake = wake_pixels(angles, energy)
    greens = [p for p in wake if p[1] > p[0] and p[1] > 40]
    reds = [p for p in wake if p[0] > p[1] and p[0] > 40]
    _check(bool(greens) and bool(reds), "кодовое слово красит сильный сектор зелёным, слабый красным")
    track = track_pixels(0.4)
    _check(any(p[1] > 0 and p[0] == 0 for p in track), "слежение оставляет зелёный сектор")
    _check(track_pixels(0.4) != [GREEN] * 12, "горит сектор, а не всё кольцо")


def _feed(seek, peak, n, rate, frames, ref=None, sector=True, gain=1.0, speech=False,
          require_speech=False):
    """Кормит ищущий луч ровной энергией. peak — градусы сектора или None."""
    last = None
    for _ in range(int(frames)):
        ang = seek.probe_angles()
        e = np.ones(len(ang), np.float64) * float(gain)
        if peak is not None:
            for i, az in enumerate(ang):
                d = abs(math.degrees(angle_diff(float(az), math.radians(peak))))
                if sector and d <= 55.0:
                    e[i] = 3.0
                if sector and d <= 12.0:
                    e[i] = 6.0
                elif not sector and d <= 8.0:
                    e[i] = 8.0
        last = seek.step(ang, e, n, rate, ref, speech=speech, require_speech=require_speech)
    return last


def check_beams():
    """Шаг 5° даёт 72 луча, и на 16 кГц соседние не повторяют одну задержку."""
    angles = beam_angles()
    _check(len(angles) == 72, f"72 направления, сейчас {len(angles)}")
    pos = positions(4)
    keys = set()
    for az in angles:
        delay = arrival_delays(pos, float(az), 16000)
        delay = delay - float(delay.max())
        keys.add(tuple(np.round(delay * 4.0).astype(int)))
    _check(len(keys) == 72, f"на 16 кГц все лучи различны, сейчас {len(keys)}")


def _deg(az) -> float | None:
    if az is None:
        return None
    return float(math.degrees(az) % 360.0)


def check_seek():
    """Без речи круг. Сектор дольше щелчка запоминается и в следующий раз берётся сразу.

    Громкость трека вместе с опорой речь не имитирует. Один горячий луч — стук.
    Разных азимутов помнится не больше десяти.
    """
    seek = TalkerSeek()
    rate = 16000
    n = 320
    got = _feed(seek, None, n, rate, int(0.3 * rate / n))
    _check(got is None and not seek.holding, "тишина остаётся кругом")
    _feed(seek, 90.0, n, rate, int(0.5 * rate / n), sector=False)
    _check(not seek.holding and not seek.memory, "долгий стук в одном луче не запоминается")
    got = _feed(seek, 40.0, n, rate, 2)
    _check(got is None and not seek.holding, "два кадра речи ещё не направляют луч")
    fast = TalkerSeek()
    _feed(fast, None, n, rate, 2)
    got = _feed(fast, 40.0, n, rate, 1, speech=True)
    err = 180.0 if got is None else abs(math.degrees(angle_diff(got, math.radians(40.0))))
    _check(fast.holding and err <= 50.0, f"речь направляет луч с первого кадра (сейчас {_deg(got)})")
    walk = TalkerSeek()
    _feed(walk, None, n, rate, 2)
    _feed(walk, 30.0, n, rate, 1, speech=True)
    start = _deg(walk.azimuth)
    _feed(walk, 30.0, n, rate, int(1.0 * rate / n), speech=True)
    end = _deg(walk.azimuth)
    start_err = 180.0 if start is None else abs(math.degrees(angle_diff(math.radians(start), math.radians(30.0))))
    end_err = 180.0 if walk.azimuth is None else abs(math.degrees(angle_diff(walk.azimuth, math.radians(30.0))))
    _check(end_err <= 10.0 and end_err <= start_err, f"долгая речь уточняет луч к 30° ({start} → {end})")
    held = walk.azimuth
    ang = walk.probe_angles()
    far = np.ones(len(ang), np.float64)
    for i, az in enumerate(ang):
        if abs(math.degrees(angle_diff(float(az), math.radians(200.0)))) <= 25.0:
            far[i] = 8.0
    walk.step(ang, far, n, rate, None, speech=True)
    jump = 180.0 if walk.azimuth is None else abs(math.degrees(angle_diff(walk.azimuth, held)))
    _check(jump <= 15.0, f"другая сторона во время речи луч не перебрасывает (сдвиг {jump:.0f}°)")
    flat = TalkerSeek()
    _feed(flat, None, n, rate, 4, speech=True)
    _check(not flat.holding, "речь без стороны оставляет круг")
    room = TalkerSeek()
    _feed(room, None, n, rate, 2)
    _feed(room, 40.0, n, rate, int(0.6 * rate / n), require_speech=True)
    _check(not room.holding, "без речи круг и в тишине, и при эхе")
    _feed(room, 40.0, n, rate, 3, speech=True, require_speech=True)
    _check(room.holding, "речь открывает направление без эха")
    got = _feed(seek, 40.0, n, rate, int(0.30 * rate / n))
    err = 180.0 if got is None else abs(math.degrees(angle_diff(got, math.radians(40.0))))
    _check(seek.holding and err <= 10.0, f"сектор 40° берётся последовательным шагом (сейчас {_deg(got)})")
    _check(len(seek.memory) == 1, f"направление записано, сейчас {len(seek.memory)}")
    saved = _deg(seek.memory[0])
    got = _feed(seek, None, n, rate, 1)
    _check(got is not None and seek.holding, "пауза в один кадр не отпускает луч")
    got = _feed(seek, None, n, rate, int(0.5 * rate / n))
    _check(got is None and not seek.holding and len(seek.memory) == 1, "после молчания снова круг, память на месте")
    got = _feed(seek, 40.0, n, rate, int(0.16 * rate / n))
    err = 180.0 if got is None else abs(math.degrees(angle_diff(got, math.radians(saved))))
    _check(seek.holding and err <= 10.0, f"повторная речь сразу смотрит в память (сейчас {_deg(got)}, память {saved})")
    _feed(seek, None, n, rate, int(0.5 * rate / n))
    _feed(seek, 200.0, n, rate, int(0.30 * rate / n))
    _check(len(seek.memory) == 2, f"второй источник добавлен, сейчас {[_deg(a) for a in seek.memory]}")
    fresh = TalkerSeek()
    for i in range(12):
        fresh.remember(math.radians((i * 32) % 360))
    kept = [int(round(_deg(a) or 0)) % 360 for a in fresh.memory]
    _check(len(fresh.memory) == 10 and 0 not in kept and 32 not in kept,
           f"память не длиннее десяти и забывает старые, сейчас {kept}")
    seek = TalkerSeek()
    for i in range(int(3.0 * rate / n)):
        level = 1.0 + 0.8 * math.sin(i / 8.0)
        _feed(seek, None, n, rate, 1, ref=10.0 * level, gain=level)
    _check(not seek.holding, "громкость трека не притягивает луч")
    got = _feed(seek, 80.0, n, rate, int(0.30 * rate / n), ref=10.0)
    err = 180.0 if got is None else abs(math.degrees(angle_diff(got, math.radians(80.0))))
    _check(seek.holding and err <= 10.0, f"голос поверх опоры берёт свой луч (сейчас {_deg(got)})")
    got = _feed(seek, None, n, rate, int(0.5 * rate / n), ref=10.0)
    _check(got is None and not seek.holding, "голос замолчал, при музыке снова круг")


def check_vad():
    """Silero слышит голос. Копия опоры — свой голос, чужой поверх опоры — человек."""
    user, own = decide(0.9, 0.0, 0.0, 0.0, False)
    _check(user and not own, "тихая комната: речь луча — человек")
    user, own = decide(0.2, 0.0, 0.0, 0.0, False)
    _check(not user and not own, "тихая комната: тихий кадр — не речь")
    user, own = decide(0.95, 0.9, 0.8, 0.8, True)
    _check(not user and own, "голос колонки и похожий луч — свой")
    user, own = decide(0.9, 0.9, 0.05, 0.1, True)
    _check(user and not own, "поверх своего голоса непохожий луч — человек")
    user, own = decide(0.9, 0.9, 0.10, 0.1, True, toward_speaker=True)
    _check(not user and own, "перед динамиком похожесть 0.10 всё ещё свой голос")
    user, own = decide(0.85, 0.9, 0.02, 0.1, True, toward_speaker=True)
    _check(user and not own, "перед динамиком чужой голос без похожести принимается")
    user, own = decide(0.8, 0.05, 0.7, 0.2, True)
    _check(not user and not own, "громкий остаток опоры без речи в ней — не человек")

    ear = SpeechFinder()
    _check(ear._ready, "модель Silero открылась")
    rate = 16000
    n = rate
    hop = 512
    mine = _glottal(n, rate, 130.0, 1100.0)
    other = _glottal(n, rate, 200.0, 1900.0)
    flags = [ear.feed(mine[i:i + hop], rate=rate) for i in range(0, n, hop)]
    _check(any(flags), f"голос без опоры — речь ({ear.p_mic:.2f})")
    ear.reset()
    flags = []
    saw_own = False
    for i in range(0, n, hop):
        flags.append(ear.feed(mine[i:i + hop], mine[i:i + hop], rate=rate))
        saw_own = saw_own or bool(ear.own)
    _check(not any(flags) and saw_own, f"копия опоры — свой голос (луч {ear.p_mic:.2f}, похожесть {ear.corr:.2f})")
    late = np.zeros(n, np.float32)
    lag = 320
    late[lag:] = mine[:-lag]
    ear.reset()
    flags = []
    saw_own = False
    for i in range(0, n, hop):
        flags.append(ear.feed(late[i:i + hop], mine[i:i + hop], rate=rate))
        saw_own = saw_own or bool(ear.own)
    _check(not any(flags) and saw_own, f"голос опоры с отставанием 20 мс всё ещё свой (похожесть {ear.corr:.2f})")
    ear.reset()
    seen = []
    corr = 1.0
    for i in range(0, n, hop):
        seen.append(ear.feed(other[i:i + hop], mine[i:i + hop], rate=rate))
        corr = min(corr, ear.corr)
    _check(any(seen), f"чужой голос поверх опоры — человек (лучшая похожесть {corr:.2f})")
    rng = np.random.default_rng(1)
    noise = rng.normal(0, 0.02, n).astype(np.float32)
    ear.reset()
    top = 0.0
    flags = []
    for i in range(0, n, hop):
        flags.append(ear.feed(noise[i:i + hop], rate=rate))
        top = max(top, ear.p_mic)
    _check(not any(flags), f"шум не речь (балл до {top:.2f})")
    ear.reset()
    flags = []
    saw_own = False
    for i in range(0, n, hop):
        flags.append(ear.feed(other[i:i + hop], mine[i:i + hop], rate=rate, raw=mine[i:i + hop]))
        saw_own = saw_own or bool(ear.own)
    _check(
        not any(flags) and saw_own,
        f"после постфильтра модель слышит чужой голос, но луч до фильтра — свой ({ear.corr:.2f})",
    )
    ear.reset()
    flags = []
    for i in range(0, n, hop):
        flags.append(ear.feed(other[i:i + hop], mine[i:i + hop], rate=rate, raw=other[i:i + hop]))
    _check(any(flags), f"чужой голос и до фильтра, и после — человек ({ear.corr:.2f})")


def check_post_once():
    """Пока играет колонка, постфильтр проходит кадр один раз: и речь, и слово."""
    ear = Hearing(loud=True, leds=False)
    calls = {"n": 0}
    orig = ear.post.feed

    def wrapped(beam, ref):
        calls["n"] += 1
        return orig(beam, ref)

    ear.post.feed = wrapped
    rng = np.random.default_rng(9)
    frame = rng.normal(0, 0.01, (960, 4)).astype(np.float32)
    ref = rng.normal(0, 0.05, 960).astype(np.float32)
    frames = 8
    for _ in range(frames):
        ear.push(frame, ref, playing=True)
    _check(calls["n"] == frames, f"постфильтр один раз на кадр, сейчас {calls['n']}")
    ear.close()


def check_same_audio():
    """VAD и детектор слова получают один кадр после нормализации."""
    from .dsp import pcm16

    ear = Hearing(loud=True, leds=False)
    seen = {}

    def vad(mono, ref=None, rate=16000, toward_speaker=False, raw=None):
        seen["vad"] = np.asarray(mono, np.float32).reshape(-1).copy()
        return False

    def det(pcm, floor=None):
        seen["det"] = np.asarray(pcm).reshape(-1).copy()
        return False

    ear.speech.feed = vad
    ear.detector.feed = det
    rng = np.random.default_rng(4)
    frame = rng.normal(0, 0.02, (960, 4)).astype(np.float32)
    ref = rng.normal(0, 0.05, 960).astype(np.float32)
    for _ in range(6):
        ear.push(frame)
    _check("vad" in seen and "det" in seen and len(seen["vad"]) > 0, "в тишине оба модели получают кадр")
    _check(np.array_equal(pcm16(seen["vad"]), seen["det"]), "в тишине это один и тот же сигнал")
    seen.clear()
    for _ in range(6):
        ear.push(frame, ref, playing=True)
    _check("vad" in seen and "det" in seen and len(seen["vad"]) > 0, "при звуке оба модели получают кадр")
    _check(np.array_equal(pcm16(seen["vad"]), seen["det"]), "при звуке это один и тот же сигнал")
    ear.close()


def check_pipeline():
    """Проверяет, что громкий луч проходит слово, едет к 35° и не прыгает на дальний голос."""
    det = LoudWake(rms=0.02, hold_s=0.25)
    ear = Hearing(detector=det, leds=False, pause_s=30)
    rate = 48000
    hop = 960
    quiet = np.random.default_rng(2).normal(0, 0.001, (rate // 2, 4)).astype(np.float32)
    tone = _wave(math.radians(20.0), rate, rate)
    audio = np.concatenate([quiet, tone], axis=0)
    confirmed = None
    for i in range(0, len(audio), hop):
        step = ear.push(audio[i:i + hop])
        if step.phrase is not None:
            confirmed = step
            break
    _check(confirmed is not None, "громкий луч проходит проверку сдвигов")
    err = math.degrees(angle_diff(confirmed.azimuth, math.radians(20.0)))
    _check(err < 25.0, f"после слова азимут около 20° (ошибка {err:.1f}°)")
    moved = _say(math.radians(35.0), rate, rate)
    last = confirmed.azimuth
    for i in range(0, len(moved), hop):
        step = ear.push(moved[i:i + hop])
        last = step.azimuth
    err_near = math.degrees(angle_diff(last, math.radians(35.0)))
    _check(err_near < 20.0, f"луч едет за человеком на 35° (сейчас {math.degrees(last):.1f}°)")
    far = _wave(math.radians(200.0), 8192 + hop, rate)
    held = last
    for i in range(0, len(far), hop):
        step = ear.push(far[i:i + hop])
        held = step.azimuth
    jump = math.degrees(angle_diff(held, last))
    _check(jump < 25.0, f"чужой голос с другой стороны луч не перехватывает (сдвиг {jump:.1f}°)")
    ear.close()


def check_aec():
    """Проверяет, что короткое эхо в хвосте становится тише."""
    rate = 16000
    n = rate
    rng = np.random.default_rng(3)
    ref = rng.normal(0, 0.1, n).astype(np.float32)
    delay = 100
    echo = np.zeros((n, 4), np.float32)
    echo[delay:, :] = 0.8 * ref[:-delay, None]
    bank = MicBank(4, rate, 80)
    hop = bank.n
    out = []
    for i in range(0, n - hop + 1, hop):
        out.append(bank.process(echo[i:i + hop], ref[i:i + hop], adapt=True))
    y = np.concatenate(out, axis=0)
    tail = slice(-rate // 5, None)
    before = float(np.mean(echo[tail] ** 2))
    after = float(np.mean(y[tail] ** 2)) + 1e-12
    _check(after < before * 0.25, f"эхо в хвосте ослабло ({10 * math.log10(before / after):.1f} дБ)")


def check_delay():
    """Проверяет поиск задержки 200 и 400 мс и что после сдвига эхо слабеет."""
    rate = 16000
    from .delay import RefAlign

    rng = np.random.default_rng(4)
    n = rate * 3
    ref = rng.normal(0, 0.1, n).astype(np.float32)
    lag = int(0.2 * rate)
    mic = np.zeros(n, np.float32)
    mic[lag:] = 0.7 * ref[:-lag]
    align = RefAlign(rate)
    hop = 320
    for i in range(0, n - hop + 1, hop):
        align.feed(ref[i:i + hop], mic[i:i + hop])
    err = abs(align.lag - lag)
    _check(err < rate * 0.02, f"задержка динамика {align.lag / rate * 1000:.0f} мс при 200 мс")
    bank = MicBank(1, rate, 80)
    played = mic
    delayed = np.concatenate([np.zeros(align.delay, np.float32), ref])[:n]
    out = []
    for i in range(0, n - hop + 1, hop):
        out.append(bank.process(played[i:i + hop, None], delayed[i:i + hop], adapt=True))
    y = np.concatenate(out, axis=0).reshape(-1)
    tail = slice(-rate // 5, None)
    before = float(np.mean(played[tail] ** 2)) + 1e-12
    after = float(np.mean(y[tail] ** 2)) + 1e-12
    _check(after < before * 0.35, f"после выравнивания эхо ослабло ({10 * math.log10(before / after):.1f} дБ)")
    far = int(0.4 * rate)
    mic2 = np.zeros(n, np.float32)
    mic2[far:] = 0.7 * ref[:-far]
    align2 = RefAlign(rate)
    for i in range(0, n - hop + 1, hop):
        align2.feed(ref[i:i + hop], mic2[i:i + hop])
    err2 = abs((align2.lag or 0) - far)
    _check(align2.ready and err2 < rate * 0.02, f"длинная задержка {((align2.lag or 0) / rate * 1000):.0f} мс при 400 мс")


def check_refine():
    """Проверяет порог, луч на 180° и что слабое слово во время музыки открывает фразу."""
    from .refine import MUSIC_DEG, _das, parse_scout, refine_second

    _check(abs(parse_scout("0.1") - 0.1) < 1e-9, "порог 0.1 читается")
    rejected = False
    try:
        parse_scout(0)
    except ValueError:
        rejected = True
    _check(rejected, "нулевой порог отвергнут")
    clip = _wave(math.radians(180.0), 48000, 48000, amp=0.2, seed=4)
    beams = _das(clip, MUSIC_DEG)
    energy = [float(np.dot(b, b)) for b in beams]
    deg = MUSIC_DEG[int(np.argmax(energy))]
    _check(deg == 180, f"луч уточнения смотрит на 180° (сейчас {deg}°)")
    ref = np.zeros(len(clip), np.float32)
    score, picked, pcm = refine_second(clip, ref, None, lambda _pcm: 0.4)
    _check(score == 0.4 and picked in MUSIC_DEG, "уточнение возвращает оценку луча")
    _check(pcm is not None and len(pcm) > 1000, "уточнение отдаёт секунду слова")

    class Stub:
        """Подмена детектора: первое слово слабое, повторная оценка куска равна 0,9."""

        def __init__(self):
            self.word = "jarvis"
            self.score = 0.0
            self.fired = False

        def feed(self, pcm, floor=None):
            """Один раз сообщает слабое слово с оценкой 0,2, дальше молчит."""
            if self.fired:
                return False
            self.fired = True
            self.score = 0.2
            return True

        def peak_score(self, pcm):
            """Возвращает оценку 0,9."""
            return 0.9

        def score_pcm(self, pcm):
            """Возвращает оценку 0,9."""
            return 0.9

        def threshold(self, name=None):
            """Возвращает порог 0,5."""
            return 0.5

        def model_window_samples(self):
            """Возвращает длину окна 16000 отсчётов."""
            return 16000

        def reset(self):
            """Ничего не меняет."""
            pass

    ear = Hearing(detector=Stub(), leds=False, scout=0.15)
    hop = 960
    n = 48000 + hop * 20
    rng = np.random.default_rng(5)
    audio = rng.normal(0, 0.01, (n, 4)).astype(np.float32)
    music = rng.normal(0, 0.05, n).astype(np.float32)
    phrase = None
    for i in range(0, n, hop):
        step = ear.push(audio[i:i + hop], music[i:i + hop])
        if step.phrase is not None:
            phrase = step
            break
    _check(phrase is not None and phrase.mode == "track", "слабое слово во время музыки открывает фразу")
    _check(phrase.scores and phrase.scores[0] > 0.2, "фраза принята, потому что оценка выросла")
    ear.close()


def check_paths():
    """Проверяет тихий тракт 48 кГц, тракт эха 16 кГц и что начатая проверка с него не срывается."""
    ear = Hearing(loud=True, leds=False)
    frame = np.zeros((960, 4), np.float32)
    ear.push(frame)
    _check(not ear._echo and ear.proc_rate == 48000, "тишина остаётся на 48 кГц без эха")
    ref = np.random.default_rng(0).normal(0, 0.05, 960).astype(np.float32)
    ear.push(frame, ref, playing=True)
    _check(ear._echo and ear.proc_rate == 16000, "звук колонки включает эхо и 16 кГц")
    ear.mode = "confirm"
    ear.push(frame)
    _check(ear._echo and ear.proc_rate == 16000, "начатая проверка не срывается на тихий тракт")
    ear.release()
    ear.push(frame)
    _check(not ear._echo and ear.proc_rate == 48000, "после фразы тишина снова на 48 кГц")
    ear.close()


def _tail_db(mic: np.ndarray, out: np.ndarray) -> float:
    tail = slice(-len(out) // 5, None)
    before = float(np.mean(np.asarray(mic)[tail] ** 2)) + 1e-12
    after = float(np.mean(np.asarray(out)[tail] ** 2)) + 1e-12
    return 10 * math.log10(before / after)


def check_aec_survives_gap():
    """Пауза опоры не обнуляет уже выученное вычитание."""
    rate = 16000
    rng = np.random.default_rng(7)
    n = rate * 3
    ref = rng.normal(0, 0.1, n).astype(np.float32)
    delay = 80
    mic = np.zeros((n, 1), np.float32)
    mic[delay:, 0] = 0.8 * ref[:-delay]
    bank = MicBank(1, rate, 80)
    hop = bank.n
    learned = []
    for i in range(0, rate * 2 - hop + 1, hop):
        learned.append(bank.process(mic[i:i + hop], ref[i:i + hop], adapt=True))
    y = np.concatenate(learned, axis=0)
    db = _tail_db(mic[:len(y)], y)
    _check(db > 8.0, f"до паузы эхо ослабло ({db:.1f} дБ)")
    kept = bank.filters[0].Wf.copy()
    bank.park()
    _check(bank.filters[0]._warm > 0, "после обрыва хвост опоры набирается заново")
    _check(np.allclose(bank.filters[0].Wf, kept), "обрыв опоры не стирает комнату")
    out = []
    start = rate * 2
    for i in range(start, n - hop + 1, hop):
        out.append(bank.process(mic[i:i + hop], ref[i:i + hop], adapt=True))
    y2 = np.concatenate(out, axis=0)
    db2 = _tail_db(mic[start:start + len(y2)], y2)
    _check(db2 > 6.0, f"после паузы эхо снова держится ({db2:.1f} дБ)")


def check_aec_recovers():
    """Плохое вычитание не замирает навсегда и возвращает комнату без перезапуска музыки."""
    rate = 16000
    rng = np.random.default_rng(8)
    delay = 64
    seconds = 6
    n = rate * seconds
    ref = rng.normal(0, 0.08, n).astype(np.float32)
    mic = np.zeros((n, 1), np.float32)
    mic[delay:, 0] = 0.75 * ref[:-delay]
    bank = MicBank(1, rate, 80)
    hop = bank.n
    pos = 0
    while pos + hop <= rate * 2:
        bank.process(mic[pos:pos + hop], ref[pos:pos + hop], adapt=True)
        pos += hop
    flt = bank.filters[0]
    _check(flt._kept is not None, "рабочая комната запомнилась")
    flt.W = np.conj(flt.W) * np.float32(0.35)
    flt.Wf = flt.W.copy()
    flt.Smic = 1.0
    flt.Sout = 1.0
    flt.double_talk = True
    flt._dt_hold = 12
    before = flt.updates
    end = pos + hop * 40
    while pos + hop <= end:
        bank.process(mic[pos:pos + hop], ref[pos:pos + hop], adapt=True)
        pos += hop
    _check(flt.updates > before, "слабое вычитание не замораживает шаг")
    _check(not flt.double_talk, "ложная речь поверх эха отпускает фильтр")

    bank2 = MicBank(1, rate, 80)
    pos = 0
    while pos + hop <= rate * 2:
        bank2.process(mic[pos:pos + hop], ref[pos:pos + hop], adapt=True)
        pos += hop
    flt2 = bank2.filters[0]
    _check(flt2._kept is not None, "вторая комната тоже запомнилась")
    good2 = flt2._kept.copy()
    flt2.W[:] = 0
    flt2.Wf[:] = 0
    flt2.scale = 0.0
    flt2.Sout = flt2.Smic
    flt2._lost = 0
    loud_run = 0
    while pos + hop <= n:
        piece = ref[pos:pos + hop]
        if loud_run >= 15:
            piece = piece * np.float32(0.04)
            loud_run += 1
            if loud_run >= 23:
                loud_run = 0
        else:
            loud_run += 1
        bank2.process(mic[pos:pos + hop], piece, adapt=False)
        pos += hop
    _check(np.allclose(flt2.Wf, good2), "после провалов громкости комната вернулась")


def _band_db(mic: np.ndarray, out: np.ndarray, rate: int, f0: float, f1: float) -> float:
    """Подавление в полосе на последней секунде, в децибелах."""
    n = rate
    w = np.hanning(n).astype(np.float32)
    spec_m = np.abs(np.fft.rfft(mic[-n:] * w)) ** 2
    spec_o = np.abs(np.fft.rfft(out[-n:] * w)) ** 2
    freqs = np.fft.rfftfreq(n, 1 / rate)
    sel = (freqs >= f0) & (freqs < f1)
    return 10 * math.log10((float(spec_m[sel].sum()) + 1e-12) / (float(spec_o[sel].sum()) + 1e-12))


def check_aec_guitar():
    """Громкий низ не оставляет гармоники гитары в остатке."""
    rate = 16000
    n = rate * 4
    rng = np.random.default_rng(11)
    bass = rng.normal(0, 1, n).astype(np.float32)
    a = math.exp(-2 * math.pi * 120.0 / rate)
    for i in range(1, n):
        bass[i] = a * bass[i - 1] + (1 - a) * bass[i]
    bass /= np.std(bass) + 1e-9
    t = np.arange(n) / rate
    harm = np.zeros(n, np.float32)
    for k, amp in enumerate((1.0, 0.8, 0.7, 0.55, 0.4, 0.3, 0.22, 0.15), start=1):
        harm += np.float32(amp) * np.sin(2 * math.pi * 196.0 * k * t)
    harm *= (0.5 + 0.5 * np.sin(2 * math.pi * 8 * t)) ** 2
    harm /= np.std(harm) + 1e-9
    ref = (bass + 0.35 * harm).astype(np.float32)
    ref *= np.float32(0.2 / (np.max(np.abs(ref)) + 1e-9))
    delay = 80
    mic = np.zeros((n, 1), np.float32)
    mic[delay:, 0] = 0.65 * ref[:-delay]
    bank = MicBank(1, rate, 160)
    hop = bank.n
    out = []
    for i in range(0, n - hop + 1, hop):
        out.append(bank.process(mic[i:i + hop], ref[i:i + hop], adapt=True))
    y = np.concatenate(out, axis=0)[:, 0]
    m = mic[:len(y), 0]
    low = _band_db(m, y, rate, 80, 300)
    gtr = _band_db(m, y, rate, 1500, 4500)
    hi = _band_db(m, y, rate, 4500, 7500)
    _check(low > 18.0, f"низ при гитаре ослаб ({low:.1f} дБ)")
    _check(gtr > 18.0, f"полоса гитары ослабла ({gtr:.1f} дБ)")
    _check(hi > 10.0, f"верхние гармоники ослабли ({hi:.1f} дБ)")


def check_post_follows_music():
    """Остаток, который только по громкости повторяет опору, становится тише. Всплеск громче музыки — нет."""
    from .refine import PostFilter

    rate = 16000
    rng = np.random.default_rng(3)
    n = rate * 4
    ref = rng.normal(0, 0.08, n).astype(np.float32)
    kernel = np.ones(160, np.float32) / 160.0
    env = np.sqrt(np.convolve(ref * ref, kernel, mode="same") + 1e-8)
    mic = (rng.normal(0, 1, n).astype(np.float32) * env * 2.5).astype(np.float32)
    post = PostFilter()
    hop = 320
    parts = [post.feed(mic[i:i + hop], ref[i:i + hop]) for i in range(0, n - hop, hop)]
    y = np.concatenate(parts)
    tail = slice(-rate, None)
    before = float(np.mean(mic[-len(y):][tail] ** 2)) + 1e-12
    after = float(np.mean(y[tail] ** 2)) + 1e-12
    db = 10 * math.log10(before / after)
    _check(db > 6.0, f"музыкальный остаток ослаб ({db:.1f} дБ)")
    burst = mic.copy()
    burst[-rate // 2:] += rng.normal(0, 0.6, rate // 2).astype(np.float32)
    post2 = PostFilter()
    parts = [post2.feed(burst[i:i + hop], ref[i:i + hop]) for i in range(0, n - hop, hop)]
    y2 = np.concatenate(parts)
    src = burst[-len(y2):][-rate // 2:]
    got = y2[-rate // 2:]
    keep = 10 * math.log10((float(np.mean(src ** 2)) + 1e-12) / (float(np.mean(got ** 2)) + 1e-12))
    _check(keep < 6.0, f"громкий всплеск не выеден ({keep:.1f} дБ)")


def check_stall_keeps_room():
    """Отставшие кадры выбрасываются, задержка и веса комнаты остаются."""
    import queue

    from .ref import SpeakerRef
    from .run import release_stall

    ear = Hearing(loud=True, leds=False)
    frame = np.zeros((960, 4), np.float32)
    ref = np.full(960, 0.05, np.float32)
    ear.push(frame, ref)
    _check(ear._echo, "музыка включает эхо")
    ear.bank.filters[0].W[:] = 0.2
    ear.align.lag = 320
    ear.align.delay = 300
    ear.align.ready = True
    ear._good_lag = 320
    ear._erle_hold = 11.0
    frames = queue.Queue()
    frames.put(b"a")
    frames.put(b"b")
    speaker = SpeakerRef("")
    stale = release_stall(frames, speaker, ear)
    _check(stale == 2, "оба отставших кадра выброшены")
    _check(frames.empty(), "очередь микрофона пустая")
    _check(ear.align.lag == 320, "задержка динамика на месте")
    _check(ear._good_lag == 320 and ear._erle_hold == 11.0, "память хорошей задержки на месте")
    _check(abs(float(ear.bank.filters[0].W[0, 0].real) - 0.2) < 1e-6, "веса комнаты на месте")
    _check(ear._adapt_skip > 0, "после разъезда шаг фильтра немного ждёт")
    ear.close()


def check_ref_keeps_bytes():
    """Длинная опора не режется, а выброшенный кадр микрофона снимает те же отсчёты."""
    from .ref import SpeakerRef

    n = 48000 * 3
    pcm = (np.ones(n, np.int16) * 1000).tobytes()
    ref = SpeakerRef("")
    ref.dead = False
    ref.buf = bytearray(pcm)
    ref._fill = lambda: None
    got = ref.take(960)
    _check(got is not None and len(got) == 960, "кадр опоры целый")
    left = len(ref.buf) // 2
    _check(left == n - 960, f"остаток опоры на месте ({left} отсчётов)")
    ref.skip(1000)
    _check(len(ref.buf) // 2 == n - 960 - 1000, "skip снимает ровно долг микрофона")
    nxt = ref.take(960)
    _check(nxt is not None and len(nxt) == 960, "после skip кадр снова целый")


def check_ref_fifo_keeps_tail():
    """Короткая запись в трубу не выбрасывает хвост куска."""
    import os
    import sys
    import tempfile
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "speaker"
    sys.path.insert(0, str(root))
    from jarvis_speaker.audio.from_hearing import RefFifo

    fd, path = tempfile.mkstemp()
    os.close(fd)
    try:
        out = RefFifo(path)
        out.fd = os.open(path, os.O_WRONLY | getattr(os, "O_BINARY", 0))
        real = os.write
        state = {"block": True}

        def short(wfd, data):
            if wfd != out.fd:
                return real(wfd, data)
            if state["block"]:
                state["block"] = False
                raise BlockingIOError()
            return real(wfd, data[:3] if len(data) > 3 else data)

        os.write = short
        try:
            out._unsent.extend(b"abcdefghij")
            out._flush()
            _check(bytes(out._unsent) == b"abcdefghij", "непринятый кусок остаётся в буфере")
            out._flush()
        finally:
            os.write = real
        os.close(out.fd)
        out.fd = None
        got = open(path, "rb").read()
        _check(got == b"abcdefghij", f"в трубу ушёл весь кусок ({got!r})")
        _check(len(out._unsent) == 0, "хвост опоры не остался недописанным")
    finally:
        os.remove(path)


def check_ref_fifo_pipe():
    """Настоящая неблокирующая труба отдаёт каждый отсчёт, даже если ядро принимает кусками."""
    import os
    import tempfile
    import threading
    import time
    from pathlib import Path

    if not hasattr(os, "mkfifo") or not hasattr(os, "O_NONBLOCK"):
        print("ок: труба fifo на этой системе не проверяется")
        return
    import sys
    root = Path(__file__).resolve().parents[1] / "speaker"
    sys.path.insert(0, str(root))
    from jarvis_speaker.audio.from_hearing import RefFifo

    folder = tempfile.mkdtemp()
    path = os.path.join(folder, "ref.fifo")
    os.mkfifo(path)
    pcm = np.arange(12000, dtype="<i2").tobytes()
    got = bytearray()
    ready = threading.Event()

    def read() -> None:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        ready.set()
        deadline = time.monotonic() + 4.0
        while len(got) < len(pcm) and time.monotonic() < deadline:
            try:
                chunk = os.read(fd, 128)
            except BlockingIOError:
                chunk = b""
            if chunk:
                got.extend(chunk)
            else:
                time.sleep(0.005)
        os.close(fd)

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    if not ready.wait(2.0):
        raise SystemExit("не сошлось: читатель трубы не открылся")
    out = RefFifo(path)
    out._open()
    try:
        import fcntl
        fcntl.fcntl(out.fd, 1031, 4096)
    except (ImportError, OSError):
        pass
    step = 700
    for i in range(0, len(pcm), step):
        out(None, 48000, 1, 2, pcm[i:i + step], 0.0)
    deadline = time.monotonic() + 3.0
    while out._unsent and time.monotonic() < deadline:
        out._flush()
        time.sleep(0.01)
    thread.join(4.0)
    try:
        _check(not out._unsent, f"после записи в трубе не осталось хвоста ({len(out._unsent)} байт)")
        _check(bytes(got) == pcm, f"труба отдала {len(got)} байт из {len(pcm)}")
    finally:
        out._close()
        os.remove(path)
        os.rmdir(folder)


def main():
    """Прогоняет все проверки и печатает, что самопроверка пройдена."""
    check_direction()
    check_confirm()
    check_leds()
    check_aec()
    check_aec_survives_gap()
    check_aec_recovers()
    check_aec_guitar()
    check_post_follows_music()
    check_stall_keeps_room()
    check_ref_keeps_bytes()
    check_ref_fifo_keeps_tail()
    check_ref_fifo_pipe()
    check_delay()
    check_paths()
    check_refine()
    check_beams()
    check_seek()
    check_vad()
    check_post_once()
    check_same_audio()
    check_pipeline()
    print("самопроверка пройдена")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
