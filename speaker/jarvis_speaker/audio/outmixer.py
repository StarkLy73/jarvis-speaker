"""Аппаратная (системная) громкость: регулятор воспроизведения звуковой карты колонки.

Громкость колонки (0..1, перцептивная кривая: −12 дБ в нуле, 0 дБ на 100%, линейно в дБ)
делится на две ступени:

* аппаратная — ALSA-регулятор карты, на которую играет колонка («Master», «Speaker»,
  «Headphone», «PCM», «Digital»…), ставится через amixer в дБ по шкале драйвера.
  У кодека с аналоговым регулятором (WM8960, многие USB-карты) вместе с громкостью
  уходит вниз и шипение усилителя, а ЦАП работает на полной разрядности;
* программная — множитель PCM в колонке (как раньше). Берёт то, что не досталось
  железу: запас HEADROOM_DB (чтобы поправка реплики «+6 дБ на крик» оставалась
  слышна) и всё ниже минимума регулятора.

Без регулятора (джек без микшера, I2S-усилитель MAX98357, регулятор без шкалы в дБ)
вся громкость программная — как в колонке 0.11.

Потолок регулятора — 0 дБ (ceiling_db): выше многие кодеки дают перегрузку. Его можно
опустить, если усилитель слишком громкий даже на 100% (панель сервера, карточка колонки).
"""
from __future__ import annotations

import logging
import math
import re
import subprocess
import threading

from .mic import Stage, card_of, parse_contents

log = logging.getLogger("outmixer")

HEADROOM_DB = 6.0
# имя регулятора -> приоритет (меньше — лучше): общий, затем выход на динамик
PREFER = ("master", "speaker", "headphone", "pcm", "digital", "dac", "line out", "lineout",
          "playback", "output")
EXCLUDE = re.compile(r"capture|mic|boost|bypass|beep|adc|input|loopback|sidetone|monitor|"
                     r"3d|bass|treble|\bdc\b|\bac\b|mixer|pga|aux|left|right|mono out", re.I)
PLAYBACK = re.compile(r"^(.*?)\s*playback volume$", re.I)


def _rank(prefix: str) -> int:
    p = prefix.strip().lower()
    if not p:
        return PREFER.index("playback")
    for i, k in enumerate(PREFER):
        if p == k:
            return i
    for i, k in enumerate(PREFER):
        if k in p:
            return i + len(PREFER)
    return 3 * len(PREFER)


def pick_control(controls: list[dict], want: str = "") -> dict | None:
    """Регулятор воспроизведения из `amixer contents`: заданный по имени или лучший."""
    cands = []
    for c in controls:
        if c.get("iface", "MIXER") != "MIXER":
            continue
        m = PLAYBACK.match(c["name"])
        if not m:
            continue
        prefix = m.group(1)
        if want:
            if prefix.lower() == want.lower() or c["name"].lower() == want.lower():
                return c
            continue
        if EXCLUDE.search(prefix):
            continue
        cands.append((_rank(prefix), c["name"], c))
    if not cands:
        return None
    cands.sort(key=lambda x: (x[0], x[1]))
    return cands[0][2]


class HwVolume:
    """Регулятор воспроизведения карты device. mode: "auto" | "software" | имя регулятора."""

    def __init__(self, device: str | None, mode: str = "auto", ceiling_db: float = 0.0,
                 runner=None, simulate=False):
        self.device = device
        self.card = card_of(device)
        self.mode = str(mode or "auto")
        self.ceiling_cfg = float(ceiling_db)
        self.simulate = simulate
        self.run = runner or self._run
        self.stage: Stage | None = None
        self.switch = None                  # numid «… Playback Switch»: включить, если выключен
        self.reason = ""
        self.hw_db = None                   # что стоит на регуляторе сейчас
        self.sw_db = 0.0
        self._value = None                  # значение регулятора (целое), чтобы не дёргать amixer
        self._lock = threading.Lock()
        self.refresh()

    @staticmethod
    def _run(args: list[str]) -> str:
        r = subprocess.run(["amixer"] + args, capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            raise OSError((r.stderr or r.stdout).strip() or f"amixer: код {r.returncode}")
        return r.stdout

    # ------------------------------------------------------------ поиск регулятора
    def refresh(self):
        """Найти регулятор воспроизведения и прочитать, что на нём стоит."""
        self.stage, self.switch, self._value = None, None, None
        if self.mode == "software":
            self.reason = "только программная (так задано)"
            return
        if self.simulate:
            self.reason = "режим имитации"
            return
        if not self.card:
            self.reason = "карта вывода не определена"
            return
        try:
            text = self.run(["-c", self.card, "contents"])
        except (OSError, subprocess.SubprocessError) as e:
            self.reason = f"amixer: {e}"[:160]
            return
        want = "" if self.mode == "auto" else self.mode
        c = pick_control(parse_contents(text), want)
        if c is None:
            self.reason = (f"на карте {self.card} нет регулятора «{want}»" if want else
                           f"у карты {self.card} нет регулятора громкости воспроизведения")
            return
        if not c.get("db_step"):
            self.reason = f"у регулятора «{c['name']}» нет шкалы в дБ"
            return
        self.stage = Stage("out", [c])
        self.reason = ""
        prefix = PLAYBACK.match(c["name"]).group(1)
        m = re.search(r"numid=(\d+),iface=MIXER,name='" + re.escape(prefix) +
                      r"\s*Playback Switch'\s*\n\s*;\s*type=BOOLEAN[^\n]*\n\s*: values=([^\n]+)",
                      text)
        if m:
            self.switch = (int(m.group(1)), m.group(2).strip())
        vals = c.get("values") or []
        if vals:
            self._value = vals[0]
            self.hw_db = self.stage.to_db(vals[0])
        log.info("Громкость — аппаратная: «%s» карты %s (%.1f…%.1f дБ, потолок %.1f дБ)",
                 c["name"], self.card, self.min_db, self.max_db, self.ceiling_db)

    @property
    def active(self) -> bool:
        """Регулятор воспроизведения найден."""
        return self.stage is not None

    @property
    def min_db(self) -> float:
        """Нижняя точка шкалы регулятора в дБ."""
        return self.stage.to_db(self.stage.min) if self.stage else 0.0

    @property
    def max_db(self) -> float:
        """Верхняя точка шкалы регулятора в дБ."""
        return self.stage.to_db(self.stage.max) if self.stage else 0.0

    @property
    def ceiling_db(self) -> float:
        """Потолок регулятора: заданные дБ, но не выше шкалы и не ниже минимума."""
        if not self.stage:
            return self.ceiling_cfg
        return max(self.min_db, min(self.max_db, self.ceiling_cfg))

    # ------------------------------------------------------------ деление громкости
    def split(self, target_db: float, headroom: float = HEADROOM_DB) -> tuple[int | None, float | None, float]:
        """Целевое ослабление (дБ, -inf = тишина) -> (значение регулятора, его дБ,
        остаток для программы в дБ). Без регулятора — (None, None, target_db).

        headroom — на сколько регулятор выше цели, чтобы короткий «громче» ещё
        поместился в программе. Для ответа сервер уже прислал готовые децибелы,
        запас сверху не нужен: иначе ручка встаёт на 6 дБ громче цели и у колонки
        с низким потолком сумма не добирается до неё."""
        st = self.stage
        if st is None:
            return None, None, target_db
        if target_db == -math.inf:
            v = st.min
            return v, st.to_db(v), -math.inf
        ceil = self.ceiling_db
        want = max(self.min_db, min(ceil, target_db + headroom))
        v = st.from_db(want)
        while v > st.min and st.to_db(v) > ceil + 1e-6:      # округление не выше потолка
            v -= 1
        hw = st.to_db(v)
        return v, hw, target_db - hw

    def apply(self, target_db: float, headroom: float = HEADROOM_DB) -> float:
        """Поставить регулятор под целевую громкость. -> остаток для программы, дБ."""
        with self._lock:
            v, hw, sw = self.split(target_db, headroom)
            if v is not None and v != self._value:
                st = self.stage
                c = st.controls[0]
                n = max(1, len(c.get("values") or []))
                try:
                    self.run(["-c", self.card, "-q", "cset", f"numid={c['numid']}", "--",
                              ",".join([str(v)] * n)])
                    if self.switch and "off" in self.switch[1]:
                        self.run(["-c", self.card, "-q", "cset", f"numid={self.switch[0]}", "--",
                                  ",".join(["on"] * len(self.switch[1].split(",")))])
                        self.switch = (self.switch[0], self.switch[1].replace("off", "on"))
                    self._value = v
                    c["values"] = [v] * n
                except (OSError, subprocess.SubprocessError) as e:
                    # регулятор не встал: вся громкость — программно, чтобы не было громче
                    log.warning("Регулятор громкости не встал (%s) — громкость программная", e)
                    cur = self.hw_db if self.hw_db is not None else 0.0
                    self.sw_db = target_db - cur
                    return self.sw_db
            self.hw_db, self.sw_db = hw, sw
            return sw

    def set_ceiling(self, db: float):
        """Запомнить потолок регулятора в пределах от −60 до 12 дБ."""
        self.ceiling_cfg = max(-60.0, min(12.0, float(db)))

    def describe(self) -> dict:
        """Карта, режим, потолок, причина отключения и текущие децибелы регулятора."""
        d = {"kind": "hw" if self.active else "sw", "card": self.card, "mode": self.mode,
             "ceiling_db": round(self.ceiling_db, 1), "reason": self.reason,
             "sw_db": None if self.sw_db == -math.inf else round(self.sw_db, 1)}
        if self.active:
            d.update(control=self.stage.controls[0]["name"], min_db=round(self.min_db, 1),
                     max_db=round(self.max_db, 1), step_db=self.stage.db_step,
                     hw_db=None if self.hw_db is None else round(self.hw_db, 1))
        return d


def split_text(hw: HwVolume, volume: float) -> str:
    """«при 50%: регулятор −6 дБ + программно −6 дБ» — для doctor и журнала."""
    from .volume import target_db
    _, h, sw = hw.split(target_db(volume))
    if h is None:
        return f"при {round(volume * 100)}%: программно {sw:+.1f} дБ"
    tail = "тишина" if sw == -math.inf else f"программно {sw:+.1f} дБ"
    return f"при {round(volume * 100)}%: регулятор {h:+.1f} дБ + {tail}"
