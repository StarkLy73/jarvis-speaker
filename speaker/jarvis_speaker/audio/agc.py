"""Общий PGA на ADC1..4 по пику любого канала.

Ориентир около −6 dBFS: пик ближе к полной шкале снижает одну и ту же PGA на всех
каналах, не больше 3 дБ за кадр, пока пик не отойдёт. Если громкого сигнала нет
5 секунд, PGA возвращается к рабочей точке по +1 дБ. Цифровую громкость AC108,
программный gain и ползунок ответа эта автоматика не двигает.

Кривая с сервера по-прежнему запоминается (протокол не менялся) и на шаг PGA
не влияет. Фон для панели считается как раньше.
"""
from __future__ import annotations

import collections
import logging
import math
import threading
import time

log = logging.getLogger("agc")

PEAK_DB = -6.0
CLIP_DB = PEAK_DB
CLIP_STEP_DB = 3.0
CLIP_GAP_S = 0.0
RAISE_HOLD_S = 5.0
RAISE_STEP_DB = 1.0
RAISE_EVERY_S = 5.0
DROP_STEP_DB = 3.0
DROP_EVERY_S = 0.5
FLOOR_S = 60.0
FAST_S = 0.5
SIGNAL_S = 3.0
CAL_SETTLE_S = 0.45
CAL_BLEND = 0.4
CAL_MIN = 0.5
CAL_MAX = 2.5

try:
    import numpy as _np
except ImportError:
    _np = None


def peak_db(v: float) -> float:
    """Пик отсчёта в дБ полной шкалы; ноль даёт −100."""
    return 20 * math.log10(v / 32768.0) if v > 0 else -100.0


def _pct(values, p: float):
    if not values:
        return None
    s = sorted(values)
    return s[int(p * (len(s) - 1))]


class AutoGain:
    """observe() — каждый кадр микрофона; step() — раз в ~0,5 с, шаг кривой."""

    def __init__(self, ctl, enabled=True, clock=time.monotonic):
        self.ctl = ctl
        self.enabled = True                 # подстройка и клиппинг работают всегда
        self.clock = clock
        self.lock = threading.Lock()
        self._floor = collections.deque()   # (время, дБ кадра, PGA+цифра карты)
        self._k = 1.0                        # во сколько раз отсчёт сильнее подписи регулятора
        self._track_hw = None
        self._track_med = None
        self._cal_wait = None
        self._curve = None
        self._ref = None                     # база для порога кодового слова, не предел PGA
        self._work = None                    # рабочая точка PGA, к ней возвращаемся после пика
        self._last_cut = -1e9
        self._last_loud = 0.0
        self._last_raise = -1e9
        self._last_clip = -1e9
        self._last_down = -1e9
        self._last_up = -1e9
        self._raise_after = 0.0
        self._clip_note = None
        self.last_action = ""
        self.last_reason = ""
        self.last_at = 0.0
        self.changes = 0

    def set_curve(self, auto: dict):
        """Якоря с сервера: фон до усиления → децибелы PGA."""
        if not isinstance(auto, dict):
            return
        try:
            curve = {k: float(auto[k]) for k in
                     ("floor_quiet", "floor_loud", "pga_quiet", "pga_loud")}
        except (KeyError, TypeError, ValueError):
            log.warning("Кривая PGA непонятна: %r", auto)
            return
        self._curve = curve
        log.info("Кривая PGA: фон %.0f…%.0f дБ → %.0f…%.0f дБ",
                 curve["floor_quiet"], curve["floor_loud"], curve["pga_quiet"], curve["pga_loud"])

    def set_base(self):
        """Ручной PGA или «Подобрать» — новая рабочая точка и база порога слова."""
        cur = self.ctl.levels()
        self._ref = {"pga": cur.get("pga"), "gain": cur.get("gain") or 0.0} if cur else None
        if cur and cur.get("pga") is not None:
            self._work = float(cur["pga"])

    def offset_db(self) -> float:
        """Насколько PGA и цифра колонки ушли от базы. Порог слова вычитает это из фона."""
        if self._ref is None:
            return 0.0
        cur = self.ctl.levels() or {}
        o = (cur.get("gain") or 0.0) - (self._ref.get("gain") or 0.0)
        if cur.get("pga") is not None and self._ref.get("pga") is not None:
            o += cur["pga"] - self._ref["pga"]
        return round(o, 2)

    def observe(self, raw_peak: int, mono: bytes, post_gain_peak: int = 0):
        """Пик любого канала. Близко к полной шкале — общая PGA вниз."""
        self._remember(mono)
        if self._work is None:
            cur0 = self.ctl.levels() or {}
            if cur0.get("pga") is not None:
                self._work = float(cur0["pga"])
        peak = max(int(raw_peak or 0), int(post_gain_peak or 0))
        pdb = peak_db(peak)
        if pdb >= PEAK_DB:
            self._last_clip = self._last_loud = self.clock()
            self._cut_peak(pdb)

    def _remember(self, mono: bytes):
        if _np is not None:
            x = _np.frombuffer(mono, dtype="<i2").astype(_np.float32)
            ms = float((x * x).mean()) if len(x) else 0.0
        else:
            import array
            a = array.array("h", mono)
            ms = sum(v * v for v in a) / max(1, len(a))
        lv = 10 * math.log10(ms / 32768.0 ** 2) if ms > 0 else -100.0
        hw = self._hw_db()
        now = self.clock()
        with self.lock:
            self._latch()
            self._floor.append((now, lv, hw))
            while self._floor and now - self._floor[0][0] > FLOOR_S:
                self._floor.popleft()

    def _hw_db(self) -> float:
        """Сколько децибел PGA и цифры карты уже сидит в отсчёте АЦП."""
        mixer = getattr(self.ctl, "mixer", None)
        total = 0.0
        stages = getattr(mixer, "stages", None) or {}
        for kind in ("pga", "adc"):
            st = stages.get(kind)
            if st is None or not hasattr(st, "describe"):
                continue
            db = st.describe().get("db")
            if isinstance(db, (int, float)):
                total += float(db)
        return total

    def _latch(self):
        cur = self.ctl.levels() or {}
        if self._ref is None:
            self._ref = {"pga": cur.get("pga"), "gain": cur.get("gain") or 0.0}
        elif self._ref.get("pga") is None and cur.get("pga") is not None:
            self._ref["pga"] = cur["pga"]

    def _cut_peak(self, pdb: float):
        now = self.clock()
        if CLIP_GAP_S and now - self._last_cut < CLIP_GAP_S:
            return
        cur = self.ctl.levels()
        if not cur or cur.get("pga") is None:
            return
        excess = float(pdb) - PEAK_DB
        drop = min(CLIP_STEP_DB, max(1.0, round(excess)))
        new = cur["pga"] - drop
        if cur.get("pga_min") is not None:
            new = max(cur["pga_min"], new)
        new = round(new)
        if new >= cur["pga"] - 0.5:
            return
        self._last_cut = now
        self._raise_after = now + RAISE_HOLD_S
        self.ctl.apply({"pga_db": new}, save=False, source="agc")
        with self.lock:
            self.changes += 1
            self.last_action = f"PGA {new:g} дБ"
            self.last_reason = "пик"
            self.last_at = time.time()
            self._clip_note = {"set": {"pga_db": new}, "reason": "пик"}
        log.info("АРУ: %s (%s)", self.last_action, self.last_reason)

    def _learn(self):
        """Если шаг PGA сдвинул отсчёт не на подпись регулятора — поправить _k.

        Вызывать, держа self.lock. Берёт только ровный кусок после шага:
        речь и перегрузка коэффициент не двигают.
        """
        now = self.clock()
        if len(self._floor) < 8:
            return
        hw_now = self._floor[-1][2]
        recent = [lv for t, lv, hw in self._floor
                  if now - t <= 0.6 and abs(hw - hw_now) < 0.25]
        if len(recent) < 8:
            return
        recent.sort()
        med = recent[len(recent) // 2]
        spread = recent[int(0.9 * (len(recent) - 1))] - recent[int(0.1 * (len(recent) - 1))]
        wait = self._cal_wait
        if wait is not None and now < wait[0]:
            return
        if wait is not None:
            hw0, med0 = wait[1], wait[2]
            self._cal_wait = None
            d = hw_now - hw0
            if (med0 is not None and abs(d) >= 0.8 and spread < 6.0 and med < -12.0):
                measured = (med - med0) / d
                if 0.4 <= measured <= 2.5:
                    nxt = min(CAL_MAX, max(CAL_MIN, self._k + CAL_BLEND * (measured - self._k)))
                    if abs(nxt - self._k) >= 0.03:
                        log.info("АРУ: отсчёт микрофона двигается в %.2f раза от подписи PGA", nxt)
                    self._k = nxt
            self._track_hw = hw_now
            self._track_med = med
            return
        if self._track_hw is not None and abs(hw_now - self._track_hw) >= 0.8:
            self._cal_wait = (now + CAL_SETTLE_S, self._track_hw, self._track_med)
            return
        self._track_hw = hw_now
        self._track_med = med

    def stats(self) -> dict:
        """Фон, быстрый уровень, сигнал и их разница по окну с вычетом усиления карты."""
        now = self.clock()
        with self.lock:
            pts = list(self._floor)
            k = self._k
        opened = [(t, lv - k * hw) for t, lv, hw in pts]
        floor_pts = [v for t, v in opened if now - t <= FLOOR_S]
        sig = [(t, v) for t, v in opened if now - t <= SIGNAL_S]
        fast = [(t, v) for t, v in opened if now - t <= FAST_S]
        span = (now - pts[0][0]) if pts else 0.0
        sig_span = (now - sig[0][0]) if sig else 0.0
        fast_span = (now - fast[0][0]) if fast else 0.0
        sig_pts = [v for _, v in sig]
        fast_pts = [v for _, v in fast]
        floor = _pct(floor_pts, 0.2) if span >= 2.0 and floor_pts else None
        signal = _pct(sig_pts, 0.95) if sig_span >= SIGNAL_S - 0.05 and sig_pts else None
        fast_db = _pct(fast_pts, 0.5) if fast_span >= FAST_S - 0.05 and fast_pts else None
        snr = None if floor is None or signal is None else signal - floor
        return {"floor_db": None if floor is None else round(floor, 1),
                "fast_db": None if fast_db is None else round(fast_db, 1),
                "signal_db": None if signal is None else round(signal, 1),
                "snr_db": None if snr is None else round(snr, 1),
                "window_s": round(min(FLOOR_S, span), 1),
                "floor_ready": span >= FLOOR_S - 0.05}

    def target_db(self, floor_db, cur) -> float | None:
        """Целевая PGA по кривой фона в пределах шкалы; без кривой или PGA — None."""
        curve = self._curve
        if curve is None or floor_db is None or cur.get("pga") is None:
            return None
        lo, hi = curve["floor_quiet"], curve["floor_loud"]
        q, g = curve["pga_quiet"], curve["pga_loud"]
        if hi < lo:
            lo, hi, q, g = hi, lo, g, q
        span = hi - lo
        if span < 0.5:
            target = g
        else:
            t = (float(floor_db) - lo) / span
            t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
            target = q + t * (g - q)
        if cur.get("pga_min") is not None:
            target = max(cur["pga_min"], target)
        if cur.get("pga_max") is not None:
            target = min(cur["pga_max"], target)
        return target

    def _move(self, new: float, reason: str) -> dict:
        cur = self.ctl.levels() or {}
        if cur.get("pga_min") is not None:
            new = max(round(cur["pga_min"]), new)
        if cur.get("pga_max") is not None:
            new = min(round(cur["pga_max"]), new)
        new = round(new)
        if cur.get("pga") is None or new == round(cur["pga"]):
            return None
        self.ctl.apply({"pga_db": new}, save=False, source="agc")
        self.changes += 1
        self.last_action = f"PGA {new:g} дБ"
        self.last_reason = reason
        self.last_at = time.time()
        log.info("АРУ: %s (%s)", self.last_action, self.last_reason)
        return {"set": {"pga_db": new}, "reason": reason}

    def step(self) -> dict | None:
        """После тишины — +1 дБ раз в 5 с, не выше рабочей точки. Цифру не трогает."""
        with self.lock:
            self._latch()
            note, self._clip_note = self._clip_note, None
            self._learn()
            if self._work is None:
                cur0 = self.ctl.levels() or {}
                if cur0.get("pga") is not None:
                    self._work = float(cur0["pga"])
        cur = self.ctl.levels()
        if not cur or cur.get("pga") is None or self._work is None:
            return note
        now = self.clock()
        if (cur["pga"] <= self._work - 0.5 and now - self._last_loud >= RAISE_EVERY_S
                and now - self._last_raise >= RAISE_EVERY_S):
            self._last_raise = now
            self._last_up = now
            moved = self._move(min(self._work, cur["pga"] + RAISE_STEP_DB), "возврат к рабочей точке")
            return moved or note
        return note

    def describe(self) -> dict:
        """Собрать режим пика, кривую, цель, сдвиг от базы и статистику окна."""
        st = self.stats()
        cur = self.ctl.levels() or {}
        target = self.target_db(st["floor_db"], cur) if st["floor_db"] is not None else None
        return {"enabled": True, "mode": "peak", "gain_k": round(self._k, 2),
                "curve": None if self._curve is None else dict(self._curve),
                "target_db": None if target is None else round(target, 1),
                "offset_db": self.offset_db(), "last_action": self.last_action,
                "last_reason": self.last_reason, "last_at": int(self.last_at),
                "changes": self.changes, "clipping": self.clock() - self._last_clip < 0.3,
                **st}
