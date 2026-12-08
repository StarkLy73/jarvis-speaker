"""Метеостанция колонки (0.9.0): температура, влажность, давление, CO2.

Датчики на шине I2C (на Raspberry Pi — /dev/i2c-1, пины 3 и 5, или разъём Grove I2C
на плате ReSpeaker; питание 3,3 В):

* SHT40 (0x44) — температура и влажность воздуха: основной источник для них;
* SCD40 / SCD41 (0x62) — CO2. Сам меряет и температуру с влажностью: они берутся,
  только если SHT40 нет. Давление SCD40 НЕ меряет — ему его можно только сообщить
  для поправки CO2;
* BMP280 / BME280 (0x76 или 0x77) — давление. Если он есть, давление каждый замер
  передаётся и в SCD40 (поправка CO2 на высоту и погоду).

Как идут данные:
  каждые read_s (5 с) — опрос датчиков, каждые interval_s (30 с) — среднее за это
  время с поправками калибровки -> очередь на диске (meteo/queue.jsonl) -> серверу
  пакетами (сообщение meteo), сервер подтверждает (meteo_ack) — подтверждённое
  удаляется. Нет связи — копится (до queue_days суток), потом уходит всё сразу.

Время замера: колонка без часов реального времени, после пропадания питания без
интернета её часы могут врать. Поэтому каждый замер несёт и время по часам, и
монотонное время с загрузки (mono) с номером загрузки (boot): сервер пересчитывает
время замеров текущей загрузки по своим часам.

Калибровка — смещения (прибавляются к показаниям): задаются в панели сервера,
хранятся на колонке в meteo.json и действуют без сервера.
"""
import collections
import ctypes
import json
import logging
import math
import os
import queue
import random
import struct
import threading
import time
import uuid
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows / без ioctl — железо I2C недоступно, юнит-тесты с FakeDev ок
    fcntl = None

log = logging.getLogger("meteo")

PARAMS = ("t", "rh", "p", "co2")
COLS = ("seq", "ts", "mono", "boot", "t", "rh", "p", "co2")
# допустимые смещения: ±
CALIB_LIMITS = {"t": 20.0, "rh": 30.0, "p": 10.0, "co2": 2000.0}
DIGITS = {"t": 2, "rh": 1, "p": 3, "co2": 0}
INTERVAL_MIN, INTERVAL_MAX = 10, 600
I2C_SLAVE = 0x0703


def boot_id() -> str:
    """Читает первые 8 символов boot_id ядра или возвращает noboot00."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()[:8]
    except OSError:
        return "noboot00"


# ====================================================================== I2C

def crc8(data: bytes) -> int:
    """CRC-8 Sensirion: полином 0x31, начальное 0xFF."""
    crc = 0xFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x31) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def words(raw: bytes) -> list:
    """Слова Sensirion: [hi, lo, crc]*n -> [int]*n, с проверкой CRC."""
    out = []
    for i in range(0, len(raw) - 2, 3):
        chunk = raw[i:i + 2]
        if crc8(chunk) != raw[i + 2]:
            raise OSError("CRC не сошлась")
        out.append((chunk[0] << 8) | chunk[1])
    return out


class I2CDevice:
    """Одно устройство на шине: простые write/read через /dev/i2c-N."""

    def __init__(self, bus: int, addr: int):
        if fcntl is None:
            raise OSError("I2C недоступен на этой платформе (нет fcntl)")
        self.bus, self.addr = bus, addr
        self.fd = os.open(f"/dev/i2c-{bus}", os.O_RDWR)
        try:
            fcntl.ioctl(self.fd, I2C_SLAVE, addr)
        except OSError:
            os.close(self.fd)
            raise

    def write(self, data: bytes):
        """Записывает байты в открытое устройство на шине I2C."""
        os.write(self.fd, bytes(data))

    def read(self, n: int) -> bytes:
        """Читает ровно n байт с устройства I2C."""
        b = os.read(self.fd, n)
        if len(b) != n:
            raise OSError(f"прочитано {len(b)} из {n} байт")
        return b

    def close(self):
        """Закрывает дескриптор устройства I2C."""
        try:
            os.close(self.fd)
        except OSError:
            pass


# ====================================================================== датчики

class Sensor:
    """Общая оболочка датчика: устройство, ошибки и описание для панели."""
    name = "?"
    gives = ()                       # какие величины даёт

    def __init__(self, dev):
        self.dev = dev
        self.fails = 0
        self.extra = {}              # для панели: серийный номер, ASC и т. п.

    @property
    def addr(self) -> str:
        """Возвращает адрес устройства строкой 0xNN или sim."""
        return f"0x{self.dev.addr:02x}" if self.dev is not None else "sim"

    def read(self) -> dict:
        """В этом классе опрос не реализован и поднимает NotImplementedError."""
        raise NotImplementedError

    def close(self):
        """Закрывает устройство на шине, если оно открыто."""
        if self.dev is not None:
            self.dev.close()

    def describe(self) -> dict:
        """Возвращает адрес, список величин, признак ошибок и поле extra."""
        return {"addr": self.addr, "gives": list(self.gives), "ok": self.fails < 3, **self.extra}


class SHT40(Sensor):
    """Датчик SHT40: отдаёт температуру и влажность."""
    name, gives = "sht40", ("t", "rh")

    def start(self):
        """Делает мягкий сброс SHT40 и читает серийный номер."""
        self.dev.write(b"\x94")              # мягкий сброс
        time.sleep(0.002)
        self.dev.write(b"\x89")              # серийный номер
        time.sleep(0.002)
        w = words(self.dev.read(6))
        self.extra = {"serial": f"{(w[0] << 16) | w[1]:08x}"}

    def read(self) -> dict:
        """Запускает замер высокой точности и возвращает температуру и влажность."""
        self.dev.write(b"\xFD")              # высокая точность, ~8,3 мс
        time.sleep(0.012)
        t_raw, rh_raw = words(self.dev.read(6))
        t = -45 + 175 * t_raw / 65535
        rh = -6 + 125 * rh_raw / 65535
        return {"t": t, "rh": min(100.0, max(0.0, rh))}


class SCD4x(Sensor):
    """SCD40/SCD41: периодический режим, новое значение раз в 5 с."""
    name, gives = "scd40", ("co2", "t", "rh")

    def _cmd(self, cmd: int, arg: int | None = None, wait=0.001):
        data = bytes([cmd >> 8, cmd & 0xFF])
        if arg is not None:
            a = bytes([(arg >> 8) & 0xFF, arg & 0xFF])
            data += a + bytes([crc8(a)])
        self.dev.write(data)
        time.sleep(wait)

    def _get(self, cmd: int, n_words: int, wait=0.001) -> list:
        self._cmd(cmd, wait=wait)
        return words(self.dev.read(3 * n_words))

    def stop_periodic(self):
        """Останавливает периодические замеры SCD4x."""
        self._cmd(0x3F86, wait=0.5)

    def start_periodic(self):
        """Запускает периодические замеры SCD4x."""
        self._cmd(0x21B1)
        self._started = time.monotonic()

    def start(self, asc=None):
        """Читает серийный номер, ставит автокалибровку и включает периодический замер."""
        self._last = None
        self._last_at = 0.0
        self._started = time.monotonic()
        self.stop_periodic()                 # мог остаться в периодическом режиме
        w = self._get(0x3682, 3)
        self.extra = {"serial": "".join(f"{x:04x}" for x in w)}
        if asc is not None:
            self._cmd(0x2416, 1 if asc else 0)
        try:
            self.extra["asc"] = bool(self._get(0x2313, 1)[0])
        except OSError:
            pass
        self.start_periodic()

    def read(self) -> dict:
        """Возвращает свежий замер CO2, температуры и влажности или пустой словарь."""
        ready = self._get(0xE4B8, 1)[0] & 0x07FF
        if ready:
            co2, t_raw, rh_raw = self._get(0xEC05, 3)
            self._last = {"co2": float(co2), "t": -45 + 175 * t_raw / 65535,
                          "rh": 100 * rh_raw / 65535}
            self._last_at = time.monotonic()
        if self._last is None or time.monotonic() - self._last_at > 30:
            return {}
        if time.monotonic() - self._started < 15:
            return {k: v for k, v in self._last.items() if k != "co2"}   # первые замеры CO2 неточные
        return dict(self._last)

    def set_pressure(self, kpa: float):
        """Поправка CO2 на давление: можно в периодическом режиме."""
        hpa = int(round(kpa * 10))
        if 700 <= hpa <= 1200:
            self._cmd(0xE000, hpa)

    def set_asc(self, on: bool):
        """Записывает флаг автокалибровки в датчик и в его EEPROM."""
        self.stop_periodic()
        try:
            self._cmd(0x2416, 1 if on else 0)
            self._cmd(0x3615, wait=0.8)          # в EEPROM: переживает выключение
            self.extra["asc"] = bool(self._get(0x2313, 1)[0])
        finally:
            self.start_periodic()

    def forced_recalibration(self, ppm: int) -> int:
        """Принудительная калибровка: датчик уже несколько минут в воздухе с известным
        CO2 (улица/проветренная комната ≈ 420 ppm). -> поправка, ppm."""
        self.stop_periodic()
        try:
            self._cmd(0x362F, int(ppm), wait=0.4)
            w = words(self.dev.read(3))[0]
        finally:
            self.start_periodic()
            self._last = None
        if w == 0xFFFF:
            raise OSError("датчик отказал: перед калибровкой он должен проработать хотя бы 3 минуты")
        return w - 0x8000


class BMP280(Sensor):
    """BMP280 / BME280: давление (и температура — только для расчёта давления)."""
    name, gives = "bmp280", ("p",)

    def _rd(self, reg: int, n: int) -> bytes:
        self.dev.write(bytes([reg]))
        return self.dev.read(n)

    def start(self):
        """Проверяет чип, читает калибровку и включает непрерывное измерение."""
        chip = self._rd(0xD0, 1)[0]
        if chip not in (0x56, 0x57, 0x58, 0x60):
            raise OSError(f"неизвестный чип 0x{chip:02x}")
        self.name = "bme280" if chip == 0x60 else "bmp280"
        self.extra = {"chip": self.name.upper()}
        self.cal = struct.unpack("<HhhHhhhhhhhh", self._rd(0x88, 24))
        if chip == 0x60:
            self.dev.write(b"\xF2\x01")          # влажность x1 (до ctrl_meas)
        self.dev.write(b"\xF5\xB0")              # пауза 1000 мс, фильтр 16
        self.dev.write(b"\xF4\x57")              # температура x2, давление x16, непрерывно
        time.sleep(0.05)

    def read(self) -> dict:
        """Читает АЦП и возвращает давление в килопаскалях."""
        d = self._rd(0xF7, 6)
        adc_p = (d[0] << 12) | (d[1] << 4) | (d[2] >> 4)
        adc_t = (d[3] << 12) | (d[4] << 4) | (d[5] >> 4)
        if adc_p == 0x80000:
            return {}                            # ещё не измерил
        return {"p": compensate_bmp280(self.cal, adc_t, adc_p) / 1000.0}


def compensate_bmp280(cal, adc_t: int, adc_p: int) -> float:
    """Формулы Bosch (вариант с плавающей точкой) -> давление, Па."""
    t1, t2, t3, p1, p2, p3, p4, p5, p6, p7, p8, p9 = cal
    v1 = (adc_t / 16384.0 - t1 / 1024.0) * t2
    v2 = (adc_t / 131072.0 - t1 / 8192.0) ** 2 * t3
    t_fine = v1 + v2
    v1 = t_fine / 2.0 - 64000.0
    v2 = v1 * v1 * p6 / 32768.0
    v2 = v2 + v1 * p5 * 2.0
    v2 = v2 / 4.0 + p4 * 65536.0
    v1 = (p3 * v1 * v1 / 524288.0 + p2 * v1) / 524288.0
    v1 = (1.0 + v1 / 32768.0) * p1
    if v1 == 0:
        raise OSError("деление на ноль (калибровка BMP280 пустая)")
    p = 1048576.0 - adc_p
    p = (p - v2 / 4096.0) * 6250.0 / v1
    v1 = p9 * p * p / 2147483648.0
    v2 = p * p8 / 32768.0
    return p + (v1 + v2 + p7) / 16.0


# Заглушка (0.11.2): величина -> (среднее, разброс, время возврата к среднему с,
# шум одного опроса, суточный размах, пределы). Разброс — типичное отклонение
# медленного блуждания от среднего; суточный размах — ±, максимум около 16 ч.
STUB_MODEL = {
    "t":   (22.5,   0.4,  1800, 0.03,  0.8, (5.0, 40.0)),
    "rh":  (45.0,   2.0,  1200, 0.2,  -3.0, (10.0, 90.0)),
    "p":   (100.6,  0.15, 10800, 0.003, 0.0, (95.0, 105.0)),
    "co2": (650.0, 80.0,   900, 5.0,   0.0, (420.0, 2000.0)),
}


def stub_params(v) -> tuple:
    """[meteo] stub: true -> все величины, список ("co2", "p") -> только они, иначе ()."""
    if v is True or (isinstance(v, str) and v.strip().lower() in ("true", "all", "yes", "on")):
        return PARAMS
    if isinstance(v, (list, tuple)):
        return tuple(k for k in PARAMS if k in {str(x).strip().lower() for x in v})
    return ()


class SimSensor(Sensor):
    """Имитация датчиков (заглушка [meteo] stub или колонка с --simulate):
    показания медленно блуждают вокруг среднего, плюс лёгкий суточный ход и шум."""
    name, gives = "sim", PARAMS

    def __init__(self, gives=PARAMS, base=None):
        super().__init__(None)
        self.gives = tuple(k for k in PARAMS if k in gives)
        self.extra = {"simulated": True, "stub": True}
        self.model = {}
        base = base if isinstance(base, dict) else {}
        for k in self.gives:
            mu, spread, tau, noise, day, lim = STUB_MODEL[k]
            try:
                mu = float(base.get(k, mu))
            except (TypeError, ValueError):
                pass
            self.model[k] = (mu, spread, tau, noise, day, lim)
        # начинаем не ровно со среднего
        self._dev = {k: random.gauss(0, m[1]) for k, m in self.model.items()}
        self._at = time.monotonic()

    def read(self) -> dict:
        """Считает следующий имитированный замер и ограничивает его пределами модели."""
        now = time.monotonic()
        dt = min(600.0, max(0.1, now - self._at))
        self._at = now
        lt = time.localtime()
        hours = lt.tm_hour + lt.tm_min / 60
        day = math.cos((hours - 16) / 24 * 2 * math.pi)     # +1 в 16 ч, −1 в 4 ч
        out = {}
        for k, (mu, spread, tau, noise, amp, (lo, hi)) in self.model.items():
            # процесс Орнштейна — Уленбека: шаг к среднему + случайный толчок
            a = math.exp(-dt / tau)
            self._dev[k] = self._dev[k] * a + spread * math.sqrt(1 - a * a) * random.gauss(0, 1)
            v = mu + amp * day + self._dev[k] + random.gauss(0, noise)
            out[k] = min(hi, max(lo, v))
        return out


# ====================================================================== очередь

class Outbox:
    """Замеры, ещё не подтверждённые сервером. Файлы в каталоге meteo/:
    queue.jsonl — по строке на замер (дописывается), acked — номер последнего
    подтверждённого, epoch — метка счётчика (новая при потере файлов)."""

    def __init__(self, directory: Path, max_items: int):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.max_items = max(100, int(max_items))
        self._lock = threading.Lock()
        self.items = collections.deque()
        self.dropped = 0                 # выброшено из-за переполнения (самые старые)
        self._dead = 0                   # строк в файле, которые уже не нужны
        ep = self.dir / "epoch"
        try:
            self.epoch = ep.read_text().strip() or None
        except OSError:
            self.epoch = None
        if not self.epoch:
            self.epoch = uuid.uuid4().hex[:12]
            ep.write_text(self.epoch)
        try:
            self.acked = int((self.dir / "acked").read_text().strip() or 0)
        except (OSError, ValueError):
            self.acked = 0
        self.seq = self.acked
        self._load()

    @property
    def path(self) -> Path:
        """Возвращает путь к файлу очереди queue.jsonl."""
        return self.dir / "queue.jsonl"

    def _load(self):
        try:
            lines = self.path.read_text("utf-8").splitlines()
        except OSError:
            return
        bad = 0
        for ln in lines:
            try:
                row = json.loads(ln)
                seq = int(row[0])
            except (ValueError, TypeError, IndexError):
                bad += 1                 # недописанная строка при пропадании питания
                continue
            self.seq = max(self.seq, seq)
            if seq > self.acked:
                self.items.append(row)
            else:
                self._dead += 1
        self._dead += bad
        while len(self.items) > self.max_items:
            self.items.popleft()
            self.dropped += 1
        if self.items:
            log.info("Метеостанция: в очереди %d замеров с прошлого запуска", len(self.items))
        if self._dead:
            self._compact()

    def add(self, values: dict, ts: float, mono: float, boot: str) -> list:
        """Нумерует замер, кладёт его в память и дописывает строку в файл очереди."""
        with self._lock:
            self.seq += 1
            row = [self.seq, round(ts, 1), round(mono, 1), boot] + [values.get(k) for k in PARAMS]
            self.items.append(row)
            try:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(row, separators=(",", ":")) + "\n")
            except OSError as e:
                log.warning("Очередь метеостанции не записана: %s", e)
            if len(self.items) > self.max_items:
                self.items.popleft()
                self.dropped += 1
                self._dead += 1
                if self._dead >= 1000:
                    self._compact()
            return row

    def pending(self, limit: int) -> list:
        """Возвращает не больше limit самых старых неподтверждённых замеров."""
        with self._lock:
            return [r for _, r in zip(range(limit), self.items)]

    def ack(self, upto: int) -> int:
        """Сервер сохранил всё до upto включительно. -> сколько снято."""
        n = 0
        with self._lock:
            while self.items and self.items[0][0] <= upto:
                self.items.popleft()
                n += 1
            if upto > self.acked:
                self.acked = upto
                try:
                    tmp = self.dir / "acked.tmp"
                    tmp.write_text(str(upto))
                    os.replace(tmp, self.dir / "acked")
                except OSError as e:
                    log.warning("Метеостанция: не сохранён номер подтверждённого: %s", e)
            self._dead += n
            if not self.items or self._dead >= 5000:
                self._compact()
        return n

    def _compact(self):
        """Переписать файл без подтверждённых строк (пустая очередь — пустой файл)."""
        try:
            if not self.items:
                with open(self.path, "w"):
                    pass
            else:
                tmp = self.path.with_suffix(".tmp")
                with open(tmp, "w", encoding="utf-8") as f:
                    for r in self.items:
                        f.write(json.dumps(r, separators=(",", ":")) + "\n")
                os.replace(tmp, self.path)
            self._dead = 0
        except OSError as e:
            log.warning("Метеостанция: очередь не сжата: %s", e)

    def __len__(self):
        return len(self.items)


# ====================================================================== настройки

def clean_calib(c) -> dict:
    """Приводит смещения температуры, влажности, давления и CO2 к допустимым пределам."""
    out = {}
    for k in PARAMS:
        try:
            v = float((c or {}).get(k, 0) or 0)
        except (TypeError, ValueError, AttributeError):
            v = 0.0
        lim = CALIB_LIMITS[k]
        out[k] = round(min(lim, max(-lim, v)), 3)
    return out


def apply_calib(values: dict, calib: dict) -> dict:
    """Прибавляет смещения калибровки к показаниям и округляет их."""
    out = {}
    for k, v in values.items():
        if v is None:
            continue
        v = v + calib.get(k, 0.0)
        if k == "rh":
            v = min(100.0, max(0.0, v))
        elif k == "co2":
            v = max(0.0, v)
        out[k] = round(v, DIGITS[k]) if DIGITS[k] else float(round(v))
    return out


# ====================================================================== станция

class Station(threading.Thread):
    """Поток опроса датчиков. Все обращения к шине — только из него
    (команды из панели ставятся в очередь)."""

    def __init__(self, cfg: dict, state_dir, simulate=False, on_row=None, on_status=None):
        super().__init__(daemon=True, name="meteo")
        mc = cfg.get("meteo", {}) or {}
        self.mc = mc
        self.enabled = bool(mc.get("enabled", True))
        self.simulate = simulate
        # заглушка: какие величины имитировать вместо датчиков (--simulate — все)
        self.stub = PARAMS if simulate else stub_params(mc.get("stub", False))
        self.stub_base = mc.get("stub_base", {}) or {}
        self.bus = int(mc.get("bus", 1))
        self.dir = Path(state_dir)
        self.settings_path = self.dir / "meteo.json"
        saved = self._load_saved()
        self.calib = clean_calib(saved.get("calib", mc.get("calib", {})))
        self.interval_s = self._clean_interval(saved.get("interval_s", mc.get("interval_s", 30)))
        self.read_s = max(1.0, float(mc.get("read_s", 5)))
        self.asc_wanted = saved.get("asc")              # None = как в датчике
        days = float(mc.get("queue_days", 30))
        self.outbox = Outbox(self.dir / "meteo", max_items=int(days * 86400 / self.interval_s))
        self.boot = boot_id()
        self.sensors = []
        self.error = ""
        self.last = None                                 # последний замер (dict)
        self.frc_last = None
        self._on_row = on_row or (lambda row: None)
        self._on_status = on_status or (lambda d: None)
        self._jobs = queue.Queue()
        self._halt = threading.Event()
        self._acc = {}
        self._detect_at = 0.0

    # ---------- настройки ----------

    @staticmethod
    def _clean_interval(v) -> int:
        try:
            v = int(float(v))
        except (TypeError, ValueError):
            v = 30
        return min(INTERVAL_MAX, max(INTERVAL_MIN, v))

    def _load_saved(self) -> dict:
        try:
            d = json.loads(self.settings_path.read_text())
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self):
        d = {"calib": self.calib, "interval_s": self.interval_s}
        if self.asc_wanted is not None:
            d["asc"] = bool(self.asc_wanted)
        try:
            tmp = self.settings_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(d, ensure_ascii=False))
            os.replace(tmp, self.settings_path)
        except OSError as e:
            log.warning("Настройки метеостанции не сохранены: %s", e)

    def apply(self, ch: dict) -> dict:
        """Из config_update {"meteo": {...}}: calib (частично), interval_s, asc."""
        if not isinstance(ch, dict):
            return self.describe()
        if isinstance(ch.get("calib"), dict):
            merged = dict(self.calib)
            merged.update(ch["calib"])
            self.calib = clean_calib(merged)
            log.info("Калибровка метеостанции: %s", self.calib)
        if "interval_s" in ch:
            self.interval_s = self._clean_interval(ch["interval_s"])
        self._save()
        if "asc" in ch and ch["asc"] is not None:
            self.asc_wanted = bool(ch["asc"])
            self._save()
            self._jobs.put(("asc", self.asc_wanted))
        return self.describe()

    def request_frc(self, ppm: int):
        """Ставит в очередь потока принудительную калибровку CO2 на заданные ppm."""
        self._jobs.put(("frc", int(ppm)))

    # ---------- описание ----------

    def describe(self) -> dict:
        """Собирает словарь датчиков, калибровки, очереди и последней ошибки."""
        return {"enabled": self.enabled, "bus": self.bus, "stub": list(self.stub),
                "sensors": {s.name: s.describe() for s in self.sensors},
                "calib": dict(self.calib), "interval_s": self.interval_s,
                "queued": len(self.outbox), "dropped": self.outbox.dropped,
                "error": self.error, "frc": self.frc_last, "clock_synced": clock_synced(),
                "params": sorted({k for s in self.sensors for k in s.gives}, key=PARAMS.index)}

    # ---------- поток ----------

    def stop(self):
        """Просит поток опроса датчиков остановиться."""
        self._halt.set()

    def run(self):
        """Ищет датчики, опрашивает их и кладёт усреднённые замеры в очередь."""
        if not self.enabled:
            log.info("Метеостанция выключена ([meteo] enabled = false)")
            return
        next_read = time.monotonic()
        next_emit = time.monotonic() + self.interval_s
        while not self._halt.is_set():
            if not self.sensors and time.monotonic() >= self._detect_at:
                self._detect()
            try:
                job = self._jobs.get(timeout=max(0.05, min(next_read, next_emit) - time.monotonic()))
            except queue.Empty:
                job = None
            if job:
                self._run_job(*job)
                continue
            now = time.monotonic()
            if now >= next_read:
                next_read = now + self.read_s
                self._read_all()
            if now >= next_emit:
                next_emit = now + self.interval_s
                self._emit()
        for s in self.sensors:
            s.close()

    def _detect(self):
        self._detect_at = time.monotonic() + 60
        found = []
        if set(self.stub) == set(PARAMS):
            found = [SimSensor(PARAMS, self.stub_base)]
            if not self.simulate:
                log.warning("Метеостанция: ЗАГЛУШКА — показания не настоящие ([meteo] stub)")
        else:
            if not os.path.exists(f"/dev/i2c-{self.bus}"):
                err = (f"нет /dev/i2c-{self.bus}: включите I2C (sudo raspi-config nonint do_i2c 0) "
                       "и перезагрузите колонку")
                if self.stub:
                    self.sensors = [SimSensor(self.stub, self.stub_base)]
                    self._acc = {}
                self._set_error(err)
                self._on_status(self.describe())
                return
            mc = self.mc
            for cls, addrs in ((SHT40, mc.get("sht40_addr", [0x44, 0x45])),
                               (SCD4x, mc.get("scd40_addr", [0x62])),
                               (BMP280, mc.get("bmp280_addr", [0x76, 0x77]))):
                for a in (addrs if isinstance(addrs, list) else [addrs]):
                    a = int(a, 0) if isinstance(a, str) else int(a)
                    s = self._try(cls, a)
                    if s:
                        found.append(s)
                        break
            if self.stub:
                found.append(SimSensor(self.stub, self.stub_base))
                log.warning("Метеостанция: ЗАГЛУШКА для %s — эти показания не настоящие",
                            ", ".join(self.stub))
        self.sensors = found
        missing = [k for k in PARAMS if k not in {g for s in found for g in s.gives}]
        if found and self.stub and missing:
            log.info("Метеостанция: датчики %s", ", ".join(f"{s.name} ({s.addr})" for s in found))
            self._set_error("нет датчиков для: " + ", ".join(missing) +
                            " (проверьте провода; i2cdetect -y 1; или добавьте их в [meteo] stub)")
        elif found:
            log.info("Метеостанция: датчики %s", ", ".join(f"{s.name} ({s.addr})" for s in found))
            self._set_error("")
        else:
            self._set_error(f"датчики не найдены на шине I2C {self.bus} (SHT40 0x44, SCD40 0x62, "
                            "BMP280 0x76/0x77): проверьте провода; i2cdetect -y 1")
        self._acc = {}
        self._on_status(self.describe())

    def _try(self, cls, addr):
        dev = None
        try:
            dev = I2CDevice(self.bus, addr)
            s = cls(dev)
            if cls is SCD4x:
                s.start(asc=self.asc_wanted)
            else:
                s.start()
            return s
        except OSError as e:
            if dev is not None:
                dev.close()
            log.debug("I2C 0x%02x (%s): %s", addr, cls.name, e)
            return None

    def _set_error(self, text: str):
        if text != self.error:
            self.error = text
            if text:
                log.warning("Метеостанция: %s", text)
            self._on_status(self.describe())

    def _read_all(self):
        """Опрос: SHT40 главнее SCD40 для температуры и влажности."""
        got = {}
        broken = False
        for s in self.sensors:
            try:
                vals = s.read()
                s.fails = 0
            except OSError as e:
                s.fails += 1
                if s.fails == 3:
                    log.warning("Метеостанция: %s не отвечает: %s", s.name, e)
                    broken = True
                continue
            for k, v in vals.items():
                if v is None or (isinstance(v, float) and math.isnan(v)):
                    continue
                if k not in got or s.name in ("sht40", "bmp280", "bme280", "sim"):
                    got[k] = v
        for k, v in got.items():
            acc = self._acc.setdefault(k, [0.0, 0])
            acc[0] += v
            acc[1] += 1
        if broken:
            self._on_status(self.describe())
        if self.sensors and all(s.fails >= 20 for s in self.sensors):
            # всё пропало (отошёл провод): искать заново
            for s in self.sensors:
                s.close()
            self.sensors = []
            self._detect_at = time.monotonic() + 5

    def _emit(self):
        raw = {k: a[0] / a[1] for k, a in self._acc.items() if a[1]}
        self._acc = {}
        if not raw:
            return
        vals = apply_calib(raw, self.calib)
        scd = next((s for s in self.sensors if isinstance(s, SCD4x)), None)
        if scd is not None and "p" in raw and self.mc.get("pressure_to_scd40", True):
            try:
                scd.set_pressure(raw["p"])
            except OSError as e:
                log.debug("SCD40: давление не передано: %s", e)
        ts, mono = time.time(), time.monotonic()
        row = self.outbox.add(vals, ts, mono, self.boot)
        self.last = dict(vals, ts=round(ts))
        self._on_row(row)

    def _run_job(self, kind, arg):
        scd = next((s for s in self.sensors if isinstance(s, SCD4x)), None)
        if kind == "asc":
            if scd is None:
                return
            try:
                scd.set_asc(arg)
                log.info("SCD40: автокалибровка %s", "включена" if arg else "выключена")
            except OSError as e:
                log.warning("SCD40: автокалибровка не изменена: %s", e)
            self._on_status(self.describe())
        elif kind == "frc":
            if scd is None:
                res = {"ok": False, "error": "датчика CO2 нет"}
            else:
                try:
                    corr = scd.forced_recalibration(arg)
                    res = {"ok": True, "ppm": arg, "correction": corr}
                    log.info("SCD40: калибровка по %d ppm, поправка %+d ppm", arg, corr)
                except OSError as e:
                    res = {"ok": False, "ppm": arg, "error": str(e)}
                    log.warning("SCD40: калибровка не удалась: %s", e)
            self.frc_last = dict(res, at=int(time.time()))
            self._acc.pop("co2", None)
            self._on_status(self.describe())


# ====================================================================== отправка

class Sender:
    """Отправка очереди серверу: пакет -> ждём meteo_ack -> следующий пакет."""

    BATCH = 500
    ACK_TIMEOUT = 20.0

    def __init__(self, outbox: Outbox, send, boot: str):
        self.outbox, self._send, self.boot = outbox, send, boot
        self.server_ok = False           # сервер хранит метеоданные (welcome.config.meteo_store)
        self._inflight = None            # (upto, отправлено в)
        self._lock = threading.Lock()

    def link_down(self):
        """Забывает готовность сервера и сбрасывает пакет, который ждал подтверждения."""
        with self._lock:
            self.server_ok = False
            self._inflight = None

    def server_ready(self):
        """Отмечает, что сервер принимает замеры, и сразу пытается отправить очередь."""
        with self._lock:
            self.server_ok = True
            self._inflight = None
        self.flush()

    def flush(self):
        """Шлёт пачку неподтверждённых замеров, если сервер готов и нет свежего пакета без ответа."""
        with self._lock:
            if not self.server_ok:
                return False
            if self._inflight and time.monotonic() - self._inflight[1] < self.ACK_TIMEOUT:
                return False
            rows = self.outbox.pending(self.BATCH)
            if not rows:
                self._inflight = None
                return False
            ok = self._send("meteo", epoch=self.outbox.epoch, boot=self.boot,
                            now=round(time.time(), 1), mono=round(time.monotonic(), 1),
                            cols=list(COLS), rows=rows, left=len(self.outbox) - len(rows))
            self._inflight = (rows[-1][0], time.monotonic()) if ok else None
            return ok

    def on_ack(self, m: dict):
        """Снимает с очереди замеры до номера upto и шлёт следующую пачку."""
        try:
            upto = int(m.get("upto"))
        except (TypeError, ValueError):
            return
        if m.get("epoch") not in (None, self.outbox.epoch):
            return
        self.outbox.ack(upto)
        with self._lock:
            self._inflight = None
        self.flush()


# ====================================================================== точность часов

def clock_synced():
    """Синхронизированы ли часы (adjtimex: TIME_ERROR = 5 — нет). None — не знаем."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        buf = ctypes.create_string_buffer(512)           # struct timex, modes = 0
        st = libc.adjtimex(buf)
        if st < 0:
            return None
        return st != 5
    except (OSError, AttributeError, TypeError, ValueError):
        return None  # Windows / без libc.adjtimex
