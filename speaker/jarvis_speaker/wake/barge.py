"""Старое перебивание по громкости (колонка 0.11.0). С 0.13.8 не вызывается.

on_frame во время ответа кормит детектор кодового слова и не смотрит уровень
микрофона. На живой колонке запас 3 дБ над собственным эхом обрывал ответ
через 4 с: микрофон принимал речь колонки за человека. Класс оставлен, пока
сервер ещё присылает barge_cfg; listen.barge с сервера 0.28.26 всегда 0.

История порога (0.11.0), «кто громче, того и слышно»:

Пока колонка говорит ответ, микрофон слышит и её саму (эхо), и комнату. Настоящего
эхоподавления на Pi нет, поэтому решаем по громкости:

  ожидаемое эхо = уровень того, что колонка только что отдала в динамик (максимум
                  за последние ~0,5 с — звук доходит до динамика с задержкой буфера)
                  + «связь» динамик→микрофон (echo_db), которую колонка узнаёт сама
                  в первые warmup_s ответа и уточняет по ходу;
  порог         = выше ожидаемого эха на margin_db, не ниже min_db и не ниже фона
                  комнаты + over_floor_db;
  перебили      = голос выше порога hold_ms (с короткими провалами) — это человек
                  говорит громко и в сторону колонки.

Так это работало до 0.13.8: обычный разговор в комнате был тише порога, стук
короче hold_ms не считался, громкое «Стоп!» слало серверу wake_word="barge".
"""
import collections
import logging

log = logging.getLogger("barge")

DEFAULTS = {"enabled": True, "margin_db": 9.0, "min_db": -26.0, "over_floor_db": 18.0,
            "hold_ms": 320, "warmup_s": 0.6, "echo_db": 0.0, "out_window_s": 0.5,
            "preroll_ms": 600}


class BargeDetector:
    """Перебивание по громкости: микрофон выше ожидаемого эха и фона комнаты."""

    def __init__(self, cfg: dict = None, frame_ms: int = 40):
        self.cfg = dict(DEFAULTS, **(cfg or {}))
        self.frame_ms = frame_ms
        self.reset()

    def configure(self, d: dict):
        """Перезаписать известные поля настроек значениями из словаря."""
        for k, v in (d or {}).items():
            if k in DEFAULTS and v is not None:
                self.cfg[k] = type(DEFAULTS[k])(v)

    @property
    def enabled(self) -> bool:
        """Включено ли перебивание в текущих настройках."""
        return bool(self.cfg.get("enabled", True))

    def reset(self):
        """Обнулить оценку эха, отсчёт времени и историю кадров."""
        self.t0 = None
        self._n = 0
        self.g = None                     # связь динамик→микрофон, дБ
        self._learn = []
        n = max(1, int(self.cfg["hold_ms"]) // self.frame_ms)
        self._need = n
        self._hist = collections.deque(maxlen=n + 3)    # допускаем 3 провала
        self.last = {}

    def feed(self, mic_db: float, out_db, floor_db, now: float = None) -> bool:
        """Кадр микрофона во время ответа. -> True: человек перебивает.
        now — время кадра; без него время считается по кадрам (frame_ms каждый)."""
        c = self.cfg
        if now is None:
            self._n += 1
            now = self._n * self.frame_ms / 1000
        if out_db is None:
            return False                  # уровень вывода неизвестен (нет numpy)
        if self.t0 is None:
            self.t0 = now
        playing = out_db > -60.0
        if now - self.t0 < float(c["warmup_s"]):
            if playing:
                self._learn.append(mic_db - out_db)
            return False
        if self.g is None:
            # самый громкий отклик начала ответа: осторожная оценка эха
            self.g = max(self._learn) if self._learn else float(c["echo_db"])
        expected = out_db + self.g if playing else -96.0
        thr = max(expected + float(c["margin_db"]), float(c["min_db"]))
        if floor_db is not None:
            thr = max(thr, floor_db + float(c["over_floor_db"]))
        cand = mic_db > thr
        if not cand and playing:
            d = mic_db - out_db
            # эхо сильнее, чем думали, — быстро вверх; слабее — медленно вниз
            self.g += (0.2 if d > self.g else 0.03) * (d - self.g)
        self._hist.append(cand)
        self.last = {"mic_db": round(mic_db, 1), "out_db": round(out_db, 1),
                     "echo_db": round(self.g, 1), "thr": round(thr, 1)}
        if sum(self._hist) >= self._need:
            self._hist.clear()
            return True
        return False
