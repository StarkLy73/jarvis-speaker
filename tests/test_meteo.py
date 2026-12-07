"""Метеостанция колонки: драйверы датчиков, калибровка, очередь, отправка."""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "speaker"))

from jarvis_speaker import meteo  # noqa: E402
from jarvis_speaker.meteo import (BMP280, SCD4x, SHT40, Outbox, Sender, Station,  # noqa: E402
                                  apply_calib, clean_calib, compensate_bmp280, crc8)


def sw(v: int) -> bytes:
    """Слово Sensirion с CRC."""
    b = bytes([(v >> 8) & 0xFF, v & 0xFF])
    return b + bytes([crc8(b)])


class FakeDev:
    """Устройство I2C: на записанную команду отвечает заготовленными байтами."""

    def __init__(self, addr, answers):
        self.addr, self.answers = addr, answers
        self.writes, self._next = [], b""

    def write(self, data):
        data = bytes(data)
        self.writes.append(data)
        key = data[:2] if len(data) >= 2 and data[0] not in (0xF4, 0xF5, 0xF2, 0xD0, 0x88, 0xF7) else data[:1]
        ans = self.answers.get(bytes(key))
        self._next = ans() if callable(ans) else (ans or b"")

    def read(self, n):
        b, self._next = self._next[:n], self._next[n:]
        if len(b) != n:
            raise OSError("нет ответа")
        return b

    def close(self):
        pass


def test_crc_sensirion():
    assert crc8(b"\xBE\xEF") == 0x92            # пример из документации Sensirion


def test_sht40_reads_and_checks_crc():
    t_raw = round((21.5 + 45) / 175 * 65535)
    rh_raw = round((40 + 6) / 125 * 65535)
    dev = FakeDev(0x44, {b"\x89": sw(0x1234) + sw(0x5678), b"\xFD": sw(t_raw) + sw(rh_raw), b"\x94": b""})
    s = SHT40(dev)
    s.start()
    assert s.extra["serial"] == "12345678"
    v = s.read()
    assert abs(v["t"] - 21.5) < 0.01 and abs(v["rh"] - 40) < 0.01
    dev.answers[b"\xFD"] = sw(t_raw)[:2] + b"\x00" + sw(rh_raw)    # испорченная CRC
    try:
        s.read()
        assert False, "битые данные приняты"
    except OSError:
        pass


def test_scd40_periodic_pressure_frc_asc(monkeypatch):
    monkeypatch.setattr(meteo.time, "sleep", lambda s: None)
    t_raw = round((23 + 45) / 175 * 65535)
    rh_raw = round(45 / 100 * 65535)
    dev = FakeDev(0x62, {
        b"\x36\x82": sw(1) + sw(2) + sw(3), b"\x23\x13": sw(1), b"\xE4\xB8": sw(0x0006),
        b"\xEC\x05": sw(812) + sw(t_raw) + sw(rh_raw), b"\x36\x2F": sw(0x8000 + 37)})
    s = SCD4x(dev)
    s.start()
    assert dev.writes[0] == b"\x3F\x86" and dev.writes[-1] == b"\x21\xB1"   # стоп, ..., старт
    assert s.extra == {"serial": "000100020003", "asc": True}
    v = s.read()
    assert "co2" not in v and abs(v["t"] - 23) < 0.01      # первые 15 с CO2 не берём
    s._started -= 20
    v = s.read()
    assert v["co2"] == 812 and abs(v["rh"] - 45) < 0.01
    s.set_pressure(99.3)
    assert dev.writes[-1] == b"\xE0\x00" + sw(993)
    assert s.forced_recalibration(420) == 37
    assert b"\x36\x2F" + sw(420) in dev.writes and dev.writes[-1] == b"\x21\xB1"
    dev.answers[b"\x36\x2F"] = sw(0xFFFF)
    try:
        s.forced_recalibration(420)
        assert False
    except OSError as e:
        assert "3 минуты" in str(e)
    s.set_asc(False)
    assert b"\x24\x16" + sw(0) in dev.writes and b"\x36\x15" in dev.writes


def test_bmp280_datasheet_example():
    # пример из документации Bosch BMP280 (раздел 8.1)
    cal = (27504, 26435, -1000, 36477, -10685, 3024, 2855, 140, -7, 15500, -14600, 6000)
    p = compensate_bmp280(cal, 519888, 415148)
    assert abs(p - 100653.27) < 0.5, p
    import struct
    raw = struct.pack("<HhhHhhhhhhhh", *cal)
    d = bytes([415148 >> 12, (415148 >> 4) & 0xFF, (415148 & 0xF) << 4,
               519888 >> 12, (519888 >> 4) & 0xFF, (519888 & 0xF) << 4])
    dev = FakeDev(0x76, {b"\xD0": b"\x58", b"\x88": raw, b"\xF7": d})
    s = BMP280(dev)
    s.start()
    assert s.name == "bmp280" and b"\xF4\x57" in dev.writes
    assert abs(s.read()["p"] - 100.65327) < 0.001          # кПа


def test_calibration_limits_and_apply():
    c = clean_calib({"t": -1.5, "rh": 99, "p": "0.2", "co2": None, "x": 5})
    assert c == {"t": -1.5, "rh": 30.0, "p": 0.2, "co2": 0.0}
    v = apply_calib({"t": 24.123, "rh": 85.0, "p": 99.8766, "co2": 640.4}, c)
    assert v == {"t": 22.62, "rh": 100.0, "p": 100.077, "co2": 640.0}


def test_outbox_survives_restart_and_compacts():
    d = Path(tempfile.mkdtemp())
    ob = Outbox(d, max_items=1000)
    for i in range(10):
        ob.add({"t": 20 + i}, 1000.0 + i, 5.0 + i, "boot1")
    assert len(ob) == 10 and ob.pending(3)[-1][0] == 3
    ob.ack(4)
    assert len(ob) == 6
    # пропадание питания: недописанная последняя строка
    with open(ob.path, "a") as f:
        f.write('[11,10')
    ob2 = Outbox(d, max_items=1000)
    assert len(ob2) == 6 and ob2.pending(1)[0][0] == 5 and ob2.epoch == ob.epoch
    row = ob2.add({"t": 1}, 2000, 1, "boot2")
    assert row[0] == 11                                    # счётчик продолжается
    ob2.ack(11)
    assert len(ob2) == 0 and ob2.path.read_text() == ""
    ob3 = Outbox(d, max_items=1000)
    assert ob3.add({}, 1, 1, "b")[0] == 12                 # номер не начинается заново


def test_outbox_overflow_drops_oldest():
    ob = Outbox(Path(tempfile.mkdtemp()), max_items=100)
    for i in range(150):
        ob.add({"t": i}, i, i, "b")
    assert len(ob) == 100 and ob.dropped == 50 and ob.pending(1)[0][0] == 51


def test_sender_waits_for_server_and_ack():
    ob = Outbox(Path(tempfile.mkdtemp()), max_items=10000)
    for i in range(1200):
        ob.add({"t": 20.0, "co2": 600.0}, 1e9 + i * 30, i * 30.0, "b")
    sent = []
    ok = [True]
    tx = Sender(ob, lambda t, **f: (sent.append((t, f)), ok[0])[1], "b")
    assert not tx.flush() and not sent                     # сервер ещё не сказал, что хранит
    tx.server_ready()
    assert len(sent) == 1 and sent[0][0] == "meteo"
    f = sent[0][1]
    assert f["cols"] == list(meteo.COLS) and len(f["rows"]) == Sender.BATCH and f["left"] == 700
    assert not tx.flush()                                  # ждём подтверждения
    tx.on_ack({"upto": f["rows"][-1][0], "epoch": "чужая"})
    assert len(sent) == 1                                  # чужое подтверждение — мимо
    tx.on_ack({"upto": f["rows"][-1][0], "epoch": ob.epoch})
    assert len(sent) == 2 and len(ob) == 700
    tx.link_down()
    assert not tx.flush()
    tx.server_ready()
    assert len(sent) == 3 and sent[2][1]["rows"][0][0] == 501   # неподтверждённое — заново


def test_station_simulated_end_to_end():
    d = tempfile.mkdtemp()
    rows, infos = [], []
    cfg = {"meteo": {"enabled": True, "interval_s": 10, "read_s": 1}}
    st = Station(cfg, d, simulate=True, on_row=rows.append, on_status=infos.append)
    st.interval_s, st.read_s = 0.4, 0.1                    # быстрее для теста
    st.apply({"calib": {"t": -2}})
    assert json.loads((Path(d) / "meteo.json").read_text())["calib"]["t"] == -2
    st.interval_s = 0.4
    st.start()
    t0 = time.time()
    while len(rows) < 2 and time.time() - t0 < 5:
        time.sleep(0.05)
    st.stop()
    st.join(2)
    assert len(rows) >= 2 and infos and infos[0]["sensors"]["sim"]["ok"]
    r = dict(zip(meteo.COLS, rows[0]))
    assert 15 < r["t"] < 25 and 0 <= r["rh"] <= 100 and 95 < r["p"] < 105 and r["co2"] >= 420
    assert r["boot"] == st.boot and len(st.outbox) == len(rows)
    # настройки переживают перезапуск
    st2 = Station(cfg, d, simulate=True)
    assert st2.calib["t"] == -2 and st2.interval_s == 10


def test_station_without_i2c_reports_error(monkeypatch):
    st = Station({"meteo": {"bus": 97}}, tempfile.mkdtemp())
    infos = []
    st._on_status = infos.append
    st._detect()
    assert not st.sensors and "i2c-97" in st.error and infos


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))


# ---------------------------------------------------------------- 0.11.2: заглушка

def test_stub_params():
    assert meteo.stub_params(True) == meteo.PARAMS
    assert meteo.stub_params("all") == meteo.PARAMS
    assert meteo.stub_params(False) == () and meteo.stub_params(None) == ()
    assert meteo.stub_params(["p", "CO2", "x"]) == ("p", "co2")


def test_stub_fluctuates_but_stays_near_base():
    s = meteo.SimSensor(base={"t": 24.0, "co2": 900})
    seq = []
    for _ in range(720):                                  # час опросов раз в 5 с
        s._at -= 5
        seq.append(s.read())
    for k in meteo.PARAMS:
        vals = [r[k] for r in seq]
        assert len(set(vals)) > 100                       # меняется
        lo, hi = meteo.STUB_MODEL[k][5]
        assert all(lo <= v <= hi for v in vals)
    ts = [r["t"] for r in seq]
    assert 21.0 < sum(ts) / len(ts) < 27.0 and max(ts) - min(ts) < 4
    steps = [abs(a["t"] - b["t"]) for a, b in zip(seq, seq[1:])]
    assert max(steps) < 0.3                               # без скачков
    co2 = [r["co2"] for r in seq]
    assert 500 < sum(co2) / len(co2) < 1300


def test_station_stub_without_i2c():
    d = tempfile.mkdtemp()
    rows, infos = [], []
    cfg = {"meteo": {"enabled": True, "bus": 97, "stub": True}}
    st = Station(cfg, d, on_row=rows.append, on_status=infos.append)
    st.interval_s, st.read_s = 0.3, 0.05
    st.start()
    t0 = time.time()
    while len(rows) < 2 and time.time() - t0 < 5:
        time.sleep(0.05)
    st.stop()
    st.join(2)
    info = st.describe()
    assert not info["error"] and info["stub"] == list(meteo.PARAMS)
    assert info["sensors"]["sim"]["simulated"] and info["params"] == list(meteo.PARAMS)
    r = dict(zip(meteo.COLS, rows[0]))
    assert all(r[k] is not None for k in meteo.PARAMS)


def test_station_partial_stub_without_i2c_keeps_stub_and_reports():
    st = Station({"meteo": {"bus": 97, "stub": ["co2"]}}, tempfile.mkdtemp())
    st._detect()
    assert [s.name for s in st.sensors] == ["sim"] and st.sensors[0].gives == ("co2",)
    assert "i2c-97" in st.error
