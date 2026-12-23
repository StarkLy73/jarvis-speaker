"""Громкость колонки: одна на всё, что колонка играет.

* Значение 0..1 хранится в /var/lib/jarvis/volume.json, переживает перезагрузку
  и действует без сервера (тоны «нет сети», «ищу сервер» тоже).
* Менять можно: `jarvis-speaker volume 40` на Pi, `config_update {"volume": 0.4}`
  с сервера (панель, «громче/тише»), ползунком в мониторе. Действует последнее изменение.
* Колонка сама применяет громкость к ответам, радио, будильникам и своим тонам;
  сервер шлёт звук без масштабирования (caps.volume = "speaker" в hello).
* Об изменении колонка сообщает серверу: event {name: "volume", data: {volume, source}}.

Кривая перцептивная: линейная в дБ, ползунок 0..1 ложится на −12…0 дБ. В нуле звук
не выключается — минимум ≈ 25% амплитуды (−12 дБ); 100% — полная шкала (0 дБ).
50% на ползунке — −6 дБ, 10% — −10,8 дБ.

0.12.0: громкость в первую очередь аппаратная — регулятор звуковой карты (outmixer.py),
программный множитель берёт только остаток. Сервер шлёт звук на эталонном уровне
(«полная громкость» с поправками панели), колонка ставит системную громкость платы.
Потолок регулятора и режим хранятся в том же volume.json (hw_ceiling_db, hw_mode).

Поправка на реплику (turn_db): ответ и тоны одной реплики можно сделать тише или
громче громкости колонки, например по тому, какая модель кодового слова сработала
([wake.volume_db]). Громче 100% не бывает: множитель ограничен 1,0.
"""
import json
import logging
import math
import os
import threading

log = logging.getLogger("volume")

MIN_STEP = 0.001
MIN_DB = -12.0          # 0% громкости: −12 дБ ≈ 25% амплитуды (звук в нуле не выключается)


def clamp01(v) -> float:
    """Ограничить число диапазоном от 0 до 1."""
    return min(1.0, max(0.0, float(v)))


def db_to_mul(db: float) -> float:
    """Перевести децибелы в линейный множитель."""
    return 10 ** (db / 20)


def target_db(v: float) -> float:
    """Громкость 0..1 -> ослабление, дБ: −12 дБ в нуле, 0 дБ на максимуме.

    Обычная громкость ползунка никогда не выключает звук в нуле. Отдельно
    `hold_target`/`reply_db` ответа может ставить любые дБ, в том числе ниже −12.
    """
    return MIN_DB + (0.0 - MIN_DB) * clamp01(v)


def curve(v: float) -> float:
    """Множитель кривой громкости: перцептивная (линейная в дБ), 0 -> ≈0,251 (−12 дБ)."""
    return db_to_mul(target_db(v))


class Volume:
    """Громкость колонки 0..1: файл, подписчики, регулятор и программный множитель."""

    def __init__(self, path=None, default=0.5):
        self.path = path
        self._lock = threading.Lock()
        self._hw_lock = threading.Lock()
        self._listeners = []
        self.value = clamp01(default)
        self.source = "default"
        self.hw = None                       # outmixer.HwVolume или None — только программно
        self.saved = {}                      # прочие поля volume.json (hw_ceiling_db, hw_mode, sounds)
        self._held = False                   # регулятор сдвинут на время ответа, в файл не пишется
        self._sw = curve(self.value)         # программный множитель (остаток после железа)
        if path:
            try:
                d = json.loads(open(path).read())
                self.value = clamp01(d["volume"])
                self.source = "saved"
                self.saved = {k: v for k, v in d.items() if k != "volume"}
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                pass
        self._sw = curve(self.value)

    def attach_hw(self, hw):
        """Подключить аппаратный регулятор и сразу выставить на нём громкость."""
        self.hw = hw
        self._apply_hw()

    def _apply_hw(self):
        self._apply_db(target_db(self.value))

    def _apply_db(self, db: float, headroom: float = 6.0):
        """Поставить выход на db дБ от полной шкалы. Значение ползунка не меняет."""
        hw = self.hw
        if hw is None:
            self._sw = 0.0 if db == -math.inf else db_to_mul(db)
            return
        with self._hw_lock:
            sw_db = hw.apply(db, headroom)
        self._sw = 0.0 if sw_db == -math.inf else db_to_mul(sw_db)

    def hold_target(self, db: float) -> None:
        """На время фразы поставить регулятор на db дБ от полной шкалы.

        В volume.json не пишется: после release() возвращается базовая громкость.
        Сервер присылает это число в tts_start.reply_db.
        """
        db = float(db)
        if db != db:
            return
        db = max(-40.0, min(6.0, db))
        self._held = True
        # цель уже окончательная: запас +6 дБ здесь сдвигал бы ручку выше неё
        self._apply_db(db, headroom=0.0)
        log.info("Регулятор на время ответа: %.0f дБ, слышно %.0f дБ", db, self.total_db())
        self._report("hold")

    def release(self) -> None:
        """Вернуть регулятор к базовой громкости, если его сдвигали на время ответа."""
        if not self._held:
            return
        self._held = False
        self._apply_hw()
        log.info("Регулятор возвращён к %d%%", round(self.value * 100))
        self._report("release")

    def _report(self, source: str) -> None:
        """Сообщить серверу, сколько сейчас слышно. Ползунок не меняется."""
        fn = getattr(self, "on_report", None)
        if fn is None:
            return
        try:
            fn(source)
        except Exception:
            log.exception("не удалось сообщить громкость")

    def playback_report(self) -> dict:
        """Что ушло бы в event volume: ползунок, регулятор и сумма, которую слышно."""
        hw = self.hw.describe() if self.hw else {"kind": "sw"}
        pb = self.total_db()
        return {"volume": self.value, "hw": hw,
                "playback_db": None if pb == -math.inf else round(pb, 1),
                "held": self._held}

    def remember(self, **kw):
        """Сохранить дополнительные поля в volume.json (потолок регулятора, уровень тонов)."""
        with self._lock:
            self.saved.update(kw)
            self._save()

    def add_listener(self, fn):
        """fn(value, source): вызывается после каждого изменения."""
        self._listeners.append(fn)

    def set(self, v, source="local") -> float:
        """Записать громкость 0..1 и, если она изменилась, сохранить её и вызвать подписчиков."""
        v = round(clamp01(v), 3)
        with self._lock:
            changed = abs(v - self.value) >= MIN_STEP
            self.value, self.source = v, source
            if changed:
                self._save()
        if changed and not self._held:
            self._apply_hw()
        if changed:
            log.info("Громкость %d%% (%s)", round(v * 100), source)
            for fn in self._listeners:
                try:
                    fn(v, source)
                except Exception:
                    log.exception("ошибка у подписчика громкости")
        return v

    def total_db(self, extra_db: float = 0.0) -> float:
        """Сколько всего (железо + программа) звук ослаблен относительно полной шкалы
        выхода, дБ — для монитора и будущего эхоподавления (опорный сигнал)."""
        g = self.gain(extra_db)
        hw = self.hw.hw_db if self.hw is not None and self.hw.active and self.hw.hw_db is not None else 0.0
        return (20 * math.log10(g) if g > 0 else -math.inf) + hw

    def step(self, delta, source="local") -> float:
        """Сдвинуть текущую громкость на delta и вернуть новое значение."""
        return self.set(self.value + delta, source)

    def gain(self, extra_db: float = 0.0) -> float:
        """Множитель для PCM: программная часть громкости колонки (с аппаратным
        регулятором — только остаток) с поправкой реплики, не больше 1."""
        g = self._sw
        if extra_db:
            g *= db_to_mul(extra_db)
        return min(1.0, g)

    def _save(self):
        if not self.path:
            return
        tmp = f"{self.path}.tmp"
        try:
            with open(tmp, "w") as f:
                json.dump({"volume": self.value, **self.saved}, f)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("Громкость не сохранена: %s", e)


def parse_request(text: str, current: float) -> float | None:
    """Аргумент `jarvis-speaker volume`: 40 | 40% | 0.4 | +10 | -10 -> 0..1."""
    s = text.strip().rstrip("%").replace(",", ".")
    if not s:
        return None
    rel = s[0] in "+-"
    try:
        x = float(s)
    except ValueError:
        return None
    if rel:
        return clamp01(current + x / 100)
    if x > 1 or s.isdigit():          # «1» = 1%, «0.4» = 40%
        x /= 100
    return clamp01(x)
