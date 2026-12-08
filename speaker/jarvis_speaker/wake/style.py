"""Классификатор интонации кодового слова (только numpy). Модель — из стенда обучения
сервера (jarvis.style.json), исполнитель — копия jarvis_server/wakelab/jarvis_style.py.

Файл самодостаточен: его можно положить в speaker/wake/ рядом с oww.py.

    from jarvis_style import StyleModel
    sm = StyleModel("/etc/jarvis/wake/jarvis.style.json")
    style, probs = sm.classify(window, audio_tail)

window      — окно эмбеддингов [16, 96], которое только что дало срабатывание;
audio_tail  — последние ~2,1 с звука до этого момента (int16, 16 кГц моно),
              столько, сколько покрывает окно (с фоном перед словом).
Возвращает id интонации ("whisper", "shout", …) и вероятности по классам.
Если самая вероятная интонация набрала меньше min_conf, возвращается запасная
(fallback из файла модели, обычно "normal"): неуверенное «обычно» не должно
останавливать радио, как крик.
Расчёт ~3–8 мс на Pi 4 (один раз на срабатывание).

Признаки должны считаться ровно как в стенде (lab/audio.py) — тест стенда
сверяет этот файл с ним.
"""
from __future__ import annotations

import json

import numpy as np

SR = 16000
FRAME = 320


def _db(v):
    return 20.0 * np.log10(np.maximum(v, 1e-9))


def frame_levels(x, frame=FRAME):
    """Уровень каждого кадра в дБ; если целого кадра нет — −100."""
    n = len(x) // frame
    if n == 0:
        return np.array([-100.0])
    f = np.asarray(x[: n * frame], np.float64).reshape(n, frame) / 32768.0
    return _db(np.sqrt((f ** 2).mean(axis=1) + 1e-12))


def floor_db(levels):
    """20-й процентиль переданных уровней кадров."""
    return float(np.percentile(levels, 20))


def speech_bounds(x, floor=None):
    """Границы самого заметного речевого куска или None, если его не выделить."""
    lv = frame_levels(x)
    if len(lv) < 5:
        return None
    fl = floor_db(lv) if floor is None else floor
    peak = float(np.percentile(lv, 99))
    if peak - fl < 5.0:
        return None
    thr = fl + max(6.0, 0.3 * (peak - fl))
    on = np.concatenate([[False], lv > thr, [False]]).astype(np.int8)
    d = np.diff(on)
    runs = list(zip(np.where(d == 1)[0], np.where(d == -1)[0]))
    if not runs:
        return None
    gap = int(0.25 * SR / FRAME)
    segs = [list(runs[0])]
    for s, e in runs[1:]:
        if s - segs[-1][1] <= gap:
            segs[-1][1] = e
        else:
            segs.append([s, e])
    best = max(segs, key=lambda s: lv[s[0]:s[1]].sum() - thr * (s[1] - s[0]))
    a = max(0, best[0] * FRAME - int(0.06 * SR))
    b = min(len(x), best[1] * FRAME + int(0.06 * SR))
    return a, b


def _pitch(frame):
    f = frame - frame.mean()
    e = float((f ** 2).sum())
    if e < 1e-6:
        return 0.0, 0.0
    n = len(f)
    spec = np.fft.rfft(f, 2 * n)
    ac = np.fft.irfft(spec * np.conj(spec))[:n]
    lo, hi = SR // 500, SR // 70
    if hi >= n:
        return 0.0, 0.0
    cum = np.cumsum(f[::-1] ** 2)[::-1]
    norm = np.sqrt(e * np.maximum(cum[lo:hi], 1e-9))
    r = ac[lo:hi] / norm
    k = int(np.argmax(r))
    return SR / (lo + k), float(r[k])


def style_features(x, bounds=None, floor=None):
    """Акустические признаки речевого куска; без речи вернуть пустой словарь."""
    x = np.asarray(x, np.int16)
    fl = floor_db(frame_levels(x)) if floor is None else floor
    if bounds is None:
        bounds = speech_bounds(x, fl)
    if bounds is None:
        return {}
    a, b = bounds
    seg = x[a:b].astype(np.float64) / 32768.0
    if len(seg) < 1024:
        return {}
    lv = frame_levels(x[a:b])
    speech = float(np.percentile(lv, 90))
    nfft, hop = 512, 256
    nfr = max(1, (len(seg) - nfft) // hop + 1)
    win = np.hanning(nfft)
    frames = np.stack([seg[i * hop:i * hop + nfft] * win for i in range(nfr)
                       if i * hop + nfft <= len(seg)])
    pw = np.abs(np.fft.rfft(frames, axis=1)) ** 2
    fe = _db(np.sqrt(pw.sum(axis=1) + 1e-12))
    keep = fe >= np.percentile(fe, 40)
    P = pw[keep].mean(axis=0) + 1e-12
    freqs = np.fft.rfftfreq(nfft, 1 / SR)
    band = (freqs >= 100) & (freqs <= 7000)
    lf = np.log2(freqs[band] / 100.0)
    tilt = float(np.polyfit(lf, 10 * np.log10(P[band]), 1)[0])
    lo_e = P[(freqs >= 100) & (freqs < 1000)].sum()
    hi_e = P[(freqs >= 2000) & (freqs <= 7000)].sum()
    hf = float(10 * np.log10(hi_e / lo_e))
    cen = float((freqs[band] * P[band]).sum() / P[band].sum())
    f0s, voiced, n = [], 0, 0
    fr = 640
    for i in range(0, len(seg) - fr, fr // 2):
        frm = seg[i:i + fr]
        if _db(np.sqrt((frm ** 2).mean() + 1e-12)) < speech - 20:
            continue
        n += 1
        f0, s = _pitch(frm)
        if s > 0.5:
            voiced += 1
            f0s.append(12 * np.log2(f0 / 100.0))
    vfrac = voiced / max(1, n)
    if len(f0s) >= 2:
        f0m, f0h = float(np.median(f0s)), float(np.percentile(f0s, 90))
        f0r = float(np.percentile(f0s, 90) - np.percentile(f0s, 10))
    else:
        f0m = f0h = f0r = 0.0
    rms = np.sqrt((seg ** 2).mean() + 1e-12)
    return {
        "snr_db": round(speech - fl, 2),
        "tilt_db_oct": round(tilt, 3),
        "hf_db": round(hf, 2),
        "centroid_oct": round(float(np.log2(max(cen, 100.0) / 100.0)), 3),
        "voiced": round(vfrac, 3),
        "f0_med": round(f0m, 2),
        "f0_p90": round(f0h, 2),
        "f0_range": round(f0r, 2),
        "crest_db": round(float(_db(np.abs(seg).max() / rms)), 2),
        "dur_s": round((b - a) / SR, 3),
    }


class StyleModel:
    """Классификатор интонации: нормировка и логистическая регрессия из файла jarvis-style-1."""

    def __init__(self, path):
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        if d.get("format") != "jarvis-style-1":
            raise ValueError("не тот формат файла интонации")
        self.d = d
        self.classes = d["classes"]
        self.names = d.get("names", {})
        self.acoustic = d["acoustic"]
        self.use_emb = d["use_emb"]
        self.mu = np.array(d["mu"])
        self.sd = np.array(d["sd"])
        self.W = np.array(d["W"])
        self.b = np.array(d["b"])
        # стенд 0.12.0: при неуверенности — запасная интонация (обычно «обычно»)
        self.fallback = d.get("fallback") or ""
        self.min_conf = float(d.get("min_conf") or 0.0)

    def vector(self, window, audio_tail):
        """Собрать вектор из эмбеддингов и акустики; None, если речевых признаков нет."""
        sf = style_features(audio_tail)
        if not sf:
            return None
        w = np.asarray(window, np.float32).reshape(16, 96)
        parts = []
        if self.use_emb:
            parts += [w[8:].mean(0), w[8:].std(0)]
        parts.append(np.array([sf.get(k, 0.0) for k in self.acoustic], np.float32))
        return np.concatenate(parts)

    def classify(self, window, audio_tail):
        """Вернуть класс и вероятности; без вектора — None и пустой словарь, слабая вероятность заменяется запасным классом."""
        v = self.vector(window, audio_tail)
        if v is None:
            return None, {}
        z = (v - self.mu) / self.sd
        L = z @ self.W + self.b
        L -= L.max()
        p = np.exp(L)
        p /= p.sum()
        i = int(np.argmax(p))
        if self.fallback in self.classes and p[i] < self.min_conf:
            i = self.classes.index(self.fallback)
        return self.classes[i], {c: round(float(x), 3) for c, x in zip(self.classes, p)}
