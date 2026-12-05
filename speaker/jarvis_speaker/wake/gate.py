"""Похоже ли срабатывание на речь (колонка 0.11.0).

openWakeWord иногда срабатывает на шорох, стук, шуршание пакета, щелчок. Такие
звуки короткие и «шумовые»: в них нет голосовых связок — периодичности с частотой
основного тона 80–400 Гц. В слове «Джарвис» её хватает: гласные «а» и «и».

Проверка по звуку срабатывания (~2 с, детектор держит его в fire_tail):
  * громкие кадры — выше фона на active_db;
  * голосовые кадры — громкие, и в них автокорреляция на задержке основного тона
    не ниже voiced_r (белый шум ~0,1, гласная 0,7–0,95);
  * срабатывание принимается, если громкого не меньше min_active_s, а голосового —
    не меньше min_voiced_s.

Чужая речь и телевизор проверку проходят (это голос) — их отсеивает сервер (Whisper).
Без numpy проверка не делается: срабатывание принимается.
"""
import logging

log = logging.getLogger("wake.gate")

SR = 16000
FRAME = 320                 # 20 мс
WIN = 640                   # окно автокорреляции 40 мс
LAG_MIN, LAG_MAX = SR // 400, SR // 80      # 40..200 отсчётов: тон 80..400 Гц

DEFAULTS = {"enabled": True, "window_s": 1.5, "active_db": 6.0, "min_db": -62.0,
            "voiced_r": 0.5, "min_active_s": 0.25, "min_voiced_s": 0.15}

try:
    import numpy as np
except ImportError:          # 32-битная ОС без numpy: проверки нет
    np = None


def analyze(pcm, floor_db=None, cfg: dict = None) -> dict:
    """pcm — int16 (numpy или bytes). -> {"ok", "active_s", "voiced_s", "floor_db", "why"}."""
    c = dict(DEFAULTS, **(cfg or {}))
    if np is None or not c.get("enabled", True):
        return {"ok": True, "why": "проверка выключена" if np is not None else "нет numpy"}
    x = np.frombuffer(pcm, dtype="<i2") if isinstance(pcm, (bytes, bytearray)) else np.asarray(pcm)
    x = x.astype(np.float32)[-int(SR * float(c["window_s"])):] / 32768.0
    n = len(x) // FRAME
    if n < 5:
        return {"ok": True, "why": "мало звука"}
    x = x - float(np.mean(x))
    fr = x[:n * FRAME].reshape(n, FRAME)
    lev = 10 * np.log10(np.mean(fr * fr, axis=1) + 1e-12)
    own = float(np.percentile(lev, 20))          # фон по самому звуку
    floor = own if floor_db is None else min(own, float(floor_db))
    thr = max(floor + float(c["active_db"]), float(c["min_db"]))
    active = lev > thr
    voiced = np.zeros(n, dtype=bool)
    lags = np.arange(LAG_MIN, LAG_MAX + 1)
    norm = (WIN - lags) / WIN                    # поправка смещённой оценки
    for i in np.nonzero(active)[0]:
        s = i * FRAME
        w = x[s:s + WIN]
        if len(w) < WIN:
            w = x[max(0, len(x) - WIN):]
        w = w * np.hanning(len(w))
        spec = np.fft.rfft(w, 2 * WIN)
        ac = np.fft.irfft(spec * np.conj(spec))[:WIN]
        if ac[0] <= 0:
            continue
        r = ac[lags] / (ac[0] * norm)
        voiced[i] = float(np.max(r)) >= float(c["voiced_r"])
    fs = FRAME / SR
    a_s, v_s = float(active.sum()) * fs, float(voiced.sum()) * fs
    ok = a_s >= float(c["min_active_s"]) and v_s >= float(c["min_voiced_s"])
    why = "" if ok else ("слишком короткий звук" if a_s < float(c["min_active_s"])
                         else "нет голоса (шорох, стук, шум)")
    return {"ok": ok, "active_s": round(a_s, 2), "voiced_s": round(v_s, 2),
            "floor_db": round(floor, 1), "why": why}
