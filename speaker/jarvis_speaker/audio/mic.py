"""Микрофоны: сведение каналов (AC108 — 4 микрофона) и чувствительность.

Три ступени, от лучшей к худшей:
  * pga_db  — аналоговый предусилитель AC108 («ADC1..4 PGA gain», 0..31 дБ): голос
              поднимается над собственным шумом платы. Ставится через amixer;
  * adc_db  — цифровая громкость каналов AC108 («CH1..4 digital volume»);
  * gain_db — цифровое усиление колонки (как раньше [audio] gain_db).
Цифровые ступени поднимают и голос, и шум; полезны, когда аналоговое уже на максимуме.

Сведение: mix = "mean" — среднее всех живых каналов (голос той же громкости, шум
самих микрофонов до ~6 дБ ниже для четырёх); "1".."4" — один микрофон. Канал, который
молчит (AC108 иногда «теряет» канал), из среднего выпадает сам.

Значения хранятся в <состояние>/mic.json (ставит сервер или `jarvis-speaker mic`)
и применяются при каждом запуске. Пусто — как в speaker.toml и как настроена плата.
"""
from __future__ import annotations

import array
import json
import logging
import math
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger("mic")

try:
    import numpy as _np
except ImportError:
    _np = None

SILENCE_DB = -100.0
DEAD_DB = 30.0               # канал тише самого громкого на 30 дБ — считается молчащим
PGA_RE = re.compile(r"pga", re.I)
ADC_RE = re.compile(r"(ch\s*\d+.*digital\s+vol)|(adc\s*\d+.*digital\s+vol)", re.I)
CAPTURE_RE = re.compile(r"(capture|mic).*volume", re.I)


# ===================================================================== ALSA-микшер
def parse_contents(text: str) -> list[dict]:
    """Вывод `amixer -c N contents` -> [{numid, name, min, max, values, db_min, db_step}]."""
    out, cur = [], None
    for line in text.splitlines():
        line = line.strip()
        m = re.match(r"numid=(\d+),iface=(\w+),name='(.*)'", line)
        if m:
            cur = {"numid": int(m.group(1)), "iface": m.group(2), "name": m.group(3),
                   "type": "", "min": 0, "max": 0, "values": [], "db_min": None, "db_step": None}
            out.append(cur)
            continue
        if cur is None:
            continue
        if line.startswith(";"):
            for k, v in re.findall(r"(\w+)=([^,\s]+)", line):
                if k == "type":
                    cur["type"] = v
                elif k in ("min", "max"):
                    try:
                        cur[k] = int(v)
                    except ValueError:
                        pass
        elif line.startswith(": values="):
            try:
                cur["values"] = [int(x) for x in line.split("=", 1)[1].split(",")]
            except ValueError:
                cur["values"] = []
        elif line.startswith("|") and "dBscale" in line:
            mm = re.search(r"dBscale-min=(-?[\d.]+)dB,step=(-?[\d.]+)dB", line)
            if mm:
                cur["db_min"], cur["db_step"] = float(mm.group(1)), float(mm.group(2))
        elif line.startswith("|") and "dBminmax" in line:
            mm = re.search(r"dBminmax-min=(-?[\d.]+)dB,max=(-?[\d.]+)dB", line)
            if mm and cur["max"] > cur["min"]:
                lo, hi = float(mm.group(1)), float(mm.group(2))
                cur["db_min"], cur["db_step"] = lo, (hi - lo) / (cur["max"] - cur["min"])
    return [c for c in out if c["type"] == "INTEGER" and c["max"] > c["min"]]


class Stage:
    """Группа одинаковых регуляторов (по одному на канал), управляется в дБ."""

    def __init__(self, kind: str, controls: list[dict]):
        self.kind = kind
        self.controls = controls
        c = controls[0]
        self.min, self.max = c["min"], c["max"]
        self.db_min, self.db_step = c["db_min"], c["db_step"]

    def to_db(self, v: int) -> float:
        """Целое регулятора в децибелы, а без шкалы дБ — в проценты хода."""
        if self.db_step:
            return round(self.db_min + (v - self.min) * self.db_step, 2)
        return round(100.0 * (v - self.min) / (self.max - self.min), 1)    # без шкалы: проценты

    def from_db(self, db: float) -> int:
        """Децибелы или проценты хода в целое регулятора внутри min..max."""
        if self.db_step:
            v = round((db - self.db_min) / self.db_step) + self.min
        else:
            v = round(self.min + db / 100.0 * (self.max - self.min))
        return int(min(self.max, max(self.min, v)))

    def describe(self) -> dict:
        """Имена регуляторов, текущее значение и края шкалы."""
        vals = [x for c in self.controls for x in c["values"][:1]]
        cur = self.to_db(round(sum(vals) / len(vals))) if vals else None
        return {"names": [c["name"] for c in self.controls], "db": cur,
                "min_db": self.to_db(self.min), "max_db": self.to_db(self.max),
                "step_db": self.db_step or None, "unit": "дБ" if self.db_step else "%"}


class AlsaMixer:
    """Регуляторы звуковой карты микрофона через amixer (alsa-utils уже стоят)."""

    def __init__(self, card: str | None, runner=None):
        self.card = card
        self.run = runner or self._run
        self.stages: dict[str, Stage] = {}
        self.error = ""
        self.refresh()

    @staticmethod
    def _run(args: list[str]) -> str:
        r = subprocess.run(["amixer"] + args, capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            raise OSError((r.stderr or r.stdout).strip() or f"amixer: код {r.returncode}")
        return r.stdout

    def refresh(self):
        """Заново прочитать amixer и собрать ступени PGA и цифровой громкости."""
        self.stages = {}
        if not self.card:
            self.error = "карта микрофона не найдена"
            return
        try:
            ctl = parse_contents(self.run(["-c", self.card, "contents"]))
            self.error = ""
        except (OSError, subprocess.SubprocessError) as e:
            self.error = str(e)
            return
        groups = {"pga": [], "adc": [], "capture": []}
        for c in ctl:
            n = c["name"]
            if PGA_RE.search(n):
                groups["pga"].append(c)
            elif ADC_RE.search(n):
                groups["adc"].append(c)
            elif CAPTURE_RE.search(n):
                groups["capture"].append(c)
        if not groups["pga"] and groups["capture"]:
            groups["pga"] = groups["capture"]        # USB-микрофон: единственная «Capture Volume»
        for k in ("pga", "adc"):
            if groups[k]:
                groups[k].sort(key=lambda c: c["name"])
                self.stages[k] = Stage(k, groups[k])

    def set_db(self, kind: str, db: float) -> float:
        """Выставить ступень kind в децибелах и вернуть значение, вставшее на шкале."""
        st = self.stages.get(kind)
        if st is None:
            raise KeyError(kind)
        v = st.from_db(float(db))
        for c in st.controls:
            n = max(1, len(c["values"]))
            self.run(["-c", self.card, "-q", "cset", f"numid={c['numid']}", "--", ",".join([str(v)] * n)])
            c["values"] = [v] * n
        return st.to_db(v)

    def describe(self) -> dict:
        """Описание найденных ступеней микшера."""
        return {k: s.describe() for k, s in self.stages.items()}


def card_of(device: str | None) -> str | None:
    """plughw:3,0 -> "3"; plughw:CARD=seeed4micvoicec,DEV=0 -> "seeed4micvoicec"."""
    if not device:
        return None
    m = re.search(r"CARD=([^,]+)", device)
    if m:
        return m.group(1)
    m = re.match(r"(?:plug)?hw:([^,]+)", device)
    return m.group(1) if m else None


def card_channels(card: str | None, runner=None) -> int:
    """Сколько каналов отдаёт карта при записи (по /proc/asound/cardN/stream или имени)."""
    if not card:
        return 1
    try:
        p = Path(f"/proc/asound/card{card}") if card.isdigit() else Path(f"/proc/asound/{card}")
        name = (p / "id").read_text().strip().lower() if (p / "id").exists() else card.lower()
    except OSError:
        name = card.lower()
    if any(h in name for h in ("4mic", "ac108", "seeed4", "voicecard")):
        return 4
    if "6mic" in name:
        return 6
    return 1


# ===================================================================== сведение каналов
def peak_of(frame: bytes) -> int:
    """max |отсчёта| кадра S16_LE."""
    if not frame:
        return 0
    if _np is not None:
        return int(_np.abs(_np.frombuffer(frame, dtype="<i2").astype(_np.int32)).max())
    a = array.array("h", frame)
    if sys.byteorder != "little":
        a.byteswap()
    return max(abs(v) for v in a)


def _db(ms: float) -> float:
    return 10 * math.log10(ms / (32768.0 * 32768.0)) if ms > 0 else SILENCE_DB


class ChannelMixer:
    """Кадр с N каналами (S16_LE, чередование) -> моно; уровни каналов для монитора."""

    def __init__(self, channels: int, mix: str = "mean"):
        self.channels = max(1, int(channels))
        self.mix = str(mix or "mean")
        self.levels = [SILENCE_DB] * self.channels      # дБ, сглажено ~1 с
        self.alive = [True] * self.channels
        self.last_peak = 0                         # max |отсчёта| по всем каналам (для АРУ)
        self._n = 0

    def set_mix(self, mix: str):
        """Поставить сведение mean или номер одного канала."""
        mix = str(mix)
        if mix != "mean" and not (mix.isdigit() and 1 <= int(mix) <= self.channels):
            raise ValueError(f"сведение: mean или 1..{self.channels}")
        self.mix = mix

    def __call__(self, raw: bytes) -> bytes:
        ch = self.channels
        if ch == 1:
            self.last_peak = peak_of(raw)
            return raw
        if _np is not None:
            xi = _np.frombuffer(raw, dtype="<i2").reshape(-1, ch)
            self.last_peak = int(_np.abs(xi.astype(_np.int32)).max()) if xi.size else 0
            x = xi.astype(_np.float32)
            ms = (x * x).mean(axis=0)
            self._track([float(v) for v in ms])
            if self.mix.isdigit():
                y = x[:, int(self.mix) - 1]
            else:
                use = [i for i in range(ch) if self.alive[i]] or list(range(ch))
                y = x[:, use].mean(axis=1)
            return _np.clip(_np.round(y), -32768, 32767).astype("<i2").tobytes()
        a = array.array("h", raw)
        if sys.byteorder != "little":
            a.byteswap()
        n = len(a) // ch
        self.last_peak = max((abs(v) for v in a), default=0)
        ms = [sum(a[i * ch + c] ** 2 for i in range(n)) / max(1, n) for c in range(ch)]
        self._track(ms)
        if self.mix.isdigit():
            k = int(self.mix) - 1
            out = array.array("h", (a[i * ch + k] for i in range(n)))
        else:
            use = [i for i in range(ch) if self.alive[i]] or list(range(ch))
            m = len(use)
            out = array.array("h", (int(sum(a[i * ch + c] for c in use) / m) for i in range(n)))
        if sys.byteorder != "little":
            out.byteswap()
        return out.tobytes()

    def _track(self, ms: list[float]):
        k = 0.05                                   # ~1 с при кадрах по 40 мс
        for i, v in enumerate(ms):
            d = _db(v)
            self.levels[i] = d if self._n == 0 else self.levels[i] * (1 - k) + d * k
        self._n += 1
        top = max(self.levels)
        if self._n > 25 and top > -75:              # есть хоть какой-то звук
            self.alive = [lv > top - DEAD_DB for lv in self.levels]

    def describe(self) -> dict:
        """Каналы, режим сведения, уровни и какие каналы ещё живые."""
        return {"channels": self.channels, "mix": self.mix,
                "levels": [round(x, 1) for x in self.levels],
                "alive": list(self.alive)}


# ===================================================================== настройки
FIELDS = ("pga_db", "adc_db", "gain_db", "mix", "agc")


class MicControl:
    """Сохранённые настройки микрофона и их применение (ALSA + колонка)."""

    def __init__(self, state_dir, cfg_audio: dict, device: str | None, mic=None,
                 simulate=False, runner=None):
        self.path = Path(state_dir) / "mic.json"
        self.cfg = cfg_audio
        self.mic = mic                               # AudioIn (gain, mixer)
        self.simulate = simulate
        self.card = None if simulate else card_of(device)
        self.mixer = AlsaMixer(self.card, runner) if (self.card or runner) else None
        if simulate and runner:
            self.mixer = AlsaMixer("sim", runner)
        self.lock = threading.Lock()
        self.saved = self._load()
        self.on_change = None                        # fn(describe()) — сообщить серверу
        self.agc = None                              # AutoGain (agc.py), ставит приложение
        self.external = False                        # усиление платы держит отдельный слух

    def _load(self) -> dict:
        try:
            d = json.loads(self.path.read_text())
            return {k: d[k] for k in FIELDS if k in d}
        except (OSError, ValueError):
            return {}

    def _save(self):
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.saved))
            tmp.replace(self.path)
        except OSError as e:
            log.warning("Не удалось сохранить настройки микрофона: %s", e)

    def _ensure_mixer(self) -> bool:
        """Регуляторы платы найдены? Если нет — поискать снова (драйвер мог подняться позже)."""
        if self.mixer is None:
            return False
        if not self.mixer.stages:
            self.mixer.refresh()
        return bool(self.mixer.stages)

    def _retry_later(self, tries=12, every=10.0):
        """После загрузки Pi драйвер AC108 иногда готов позже службы: пробуем ещё 2 минуты."""
        def run():
            for _ in range(tries):
                time.sleep(every)
                if self._ensure_mixer():
                    log.info("Регуляторы микрофона появились: %s", ", ".join(self.mixer.stages))
                    if any(k in self.saved for k in ("pga_db", "adc_db")):
                        self.apply({k: self.saved[k] for k in ("pga_db", "adc_db") if k in self.saved},
                                   save=False)
                    if self.on_change:
                        self.on_change(self.describe())
                    return
        threading.Thread(target=run, daemon=True, name="mic-retry").start()

    def start(self):
        """При запуске: вернуть сохранённое (плата после перезагрузки забывает регуляторы)."""
        if self.mixer is not None and not self._ensure_mixer() and not self.simulate:
            log.warning("Регуляторы микрофона не найдены (%s): попробую ещё раз", self.mixer.error or "нет")
            self._retry_later()
        if self.saved:
            try:
                self.apply(self.saved, save=False)
            except Exception as e:  # noqa: BLE001
                log.warning("Настройки микрофона не применились: %s", e)
        d = self.describe()
        log.info("Микрофоны: %s каналов (%s)%s%s, цифровое колонки %+.0f дБ",
                 d["mixer"]["channels"], "среднее" if d["mixer"]["mix"] == "mean" else "канал " + d["mixer"]["mix"],
                 f", PGA {d['alsa']['pga']['db']:g} дБ" if "pga" in d["alsa"] and d["alsa"]["pga"]["db"] is not None else "",
                 f", цифровое AC108 {d['alsa']['adc']['db']:g} дБ" if "adc" in d["alsa"] and d["alsa"]["adc"]["db"] is not None else "",
                 d["gain_db"])

    def apply(self, ch: dict, save: bool = True, source: str = "user") -> dict:
        """{pga_db, adc_db, gain_db, mix, agc} -> применить то, что пришло. -> describe().
        source="agc" — шаг автоматики: база не меняется, на диск не пишется."""
        errors = []
        if source == "agc":
            save = False
        if self.external:
            ch = {k: v for k, v in ch.items() if k not in ("pga_db", "adc_db")}
        if any(ch.get(k) is not None for k in ("pga_db", "adc_db")):
            self._ensure_mixer()
        with self.lock:
            for kind in ("pga", "adc"):
                key = f"{kind}_db"
                if key in ch and ch[key] is not None:
                    if self.mixer is None or kind not in self.mixer.stages:
                        errors.append(f"нет регулятора {'усиления' if kind == 'pga' else 'цифровой громкости'} "
                                      f"на плате ({self.mixer.error if self.mixer else 'карта не найдена'})")
                        continue
                    try:
                        got = self.mixer.set_db(kind, float(ch[key]))
                        if source != "agc":              # шаги автоматики — не база
                            self.saved[key] = got
                        log.info("Микрофон: %s = %g дБ", "PGA" if kind == "pga" else "цифровое AC108", got)
                    except (OSError, subprocess.SubprocessError, ValueError) as e:
                        errors.append(f"{key}: {e}")
            if "gain_db" in ch and ch["gain_db"] is not None:
                g = max(-20.0, min(30.0, float(ch["gain_db"])))
                if self.mic is not None:
                    self.mic.gain = 10 ** (g / 20)
                if source != "agc":
                    self.saved["gain_db"] = g
            if "mix" in ch and ch["mix"]:
                if self.mic is not None and self.mic.mixer is not None:
                    try:
                        self.mic.mixer.set_mix(str(ch["mix"]))
                        self.saved["mix"] = str(ch["mix"])
                    except ValueError as e:
                        errors.append(str(e))
            if isinstance(ch.get("auto"), dict) and self.agc is not None:
                self.agc.set_curve(ch["auto"])
            if "agc" in ch and ch["agc"] is not None:
                # Флаг остаётся в файле для старых клиентов. Подстройка PGA и снятие
                # клиппинга с 0.13.15 работают всегда и этим ключом не выключаются.
                self.saved["agc"] = bool(ch["agc"])
            if save:
                self._save()
        if source != "agc" and self.agc is not None and any(
                k in ch for k in ("pga_db", "adc_db", "gain_db")):
            self.agc.set_base()                      # заданное вручную или «Подобрать» — новая база
        d = self.describe()
        if errors:
            d["error"] = "; ".join(errors)
        return d

    def levels(self) -> dict:
        """Текущие ступени для АРУ: {pga, gain, pga_min, pga_max} (дБ; pga=None — нет на плате)."""
        st = self.mixer.stages.get("pga") if self.mixer is not None else None
        pga = st.describe() if st is not None else None
        gain = 20 * math.log10(self.mic.gain) if (self.mic is not None and self.mic.gain > 0) \
            else float(self.cfg.get("gain_db", 0) or 0)
        return {"pga": pga["db"] if pga else None, "gain": round(gain, 2),
                "pga_min": pga["min_db"] if pga else None, "pga_max": pga["max_db"] if pga else None}

    def describe(self) -> dict:
        """Собрать карту, регуляторы, сведение, усиление и состояние АРУ."""
        mixer = self.mic.mixer.describe() if (self.mic is not None and self.mic.mixer is not None) \
            else {"channels": 1, "mix": "mean", "levels": [], "alive": []}
        gain = 20 * math.log10(self.mic.gain) if (self.mic is not None and self.mic.gain > 0) \
            else float(self.cfg.get("gain_db", 0) or 0)
        agc = self.agc.describe() if self.agc is not None else None
        out = {"card": self.card or ("sim" if self.simulate else None),
               "alsa": self.mixer.describe() if self.mixer else {},
               "alsa_error": (self.mixer.error if self.mixer else "") or "",
               "mixer": mixer, "gain_db": round(gain, 1), "saved": dict(self.saved),
               "agc": agc, "at": int(time.time())}
        if agc is not None:
            out["floor_db"] = agc.get("floor_db")
            out["snr_db"] = agc.get("snr_db")
        return out
