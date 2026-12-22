"""Weather sensors, GPS and the file written at the moment of firing."""
import csv
import io
import os
import struct
import sys
import threading
import time

import numpy as np
import pytest
from test_system import base_cfg, start_system

from staticfire import units, weather as W
from staticfire.analysis import analyze_meta, input_rows
from staticfire.config import load_config
from staticfire.runfile import load_run


def wcfg(**kw):
    from staticfire.config import DEFAULTS
    return {"weather": {**DEFAULTS["weather"], **kw}}


def nmea(body):
    x = 0
    for c in body.encode():
        x ^= c
    return f"${body}*{x:02X}\r\n"


def rows(text):
    return {r["quantity"]: r["value"] for r in csv.DictReader(io.StringIO(text))}


def wait_for(fn, s=5.0):
    end = time.time() + s
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.02)
    return False


# ------------------------------------------------------------------ BME280

class Chip:
    """The registers of a BME280, with the example of Bosch's datasheet."""

    def __init__(self, chip=0x60):
        self.r = bytearray(256)
        self.r[0xD0] = chip
        self.r[0x88:0xA0] = struct.pack("<HhhHhhhhhhhh", 27504, 26435, -1000, 36477, -10685,
                                        3024, 2855, 140, -7, 15500, -14600, 6000)
        self.r[0xA1] = 75
        self.r[0xE1:0xE8] = struct.pack("<hB", 362, 0) + bytes([0x14, 0x2A, 0x03, 30])
        self.r[0xF7:0xFF] = (415148 << 4).to_bytes(3, "big") + (519888 << 4).to_bytes(3, "big") \
            + (30000).to_bytes(2, "big")

    def read(self, reg, n):
        return bytes(self.r[reg:reg + n])

    def write(self, reg, v):
        self.r[reg] = v


def test_bme280_matches_the_datasheet_example():
    s = W.BME280(Chip())
    assert s.H == (75, 362, 0, 0x14 * 16 + 0xA, 0x03 * 16 + 0x2, 30)
    m = s.measure()
    assert m["temp_c"] == pytest.approx(25.08, abs=0.005)
    assert m["pressure_hpa"] == pytest.approx(1006.5327, abs=0.01)
    assert 30 < m["humidity_pct"] < 80
    assert "humidity_pct" not in W.BME280(Chip(0x58)).measure()          # a BMP280
    with pytest.raises(OSError):
        W.BME280(Chip(0x12))


# ------------------------------------------------------------------ NMEA

def test_nmea_sentences():
    assert W.parse_nmea(nmea("WIMWV,214.8,R,10.0,N,A")) == {
        "wind_ms": pytest.approx(5.144, abs=0.001), "wind_deg": 214.8}
    assert W.parse_nmea(nmea("WIMWV,360,R,36,K,A")) == {"wind_ms": pytest.approx(10),
                                                         "wind_deg": 0}
    g = W.parse_nmea(nmea("GNGGA,211911.30,4631.2000,N,00634.5000,W,1,09,0.9,372.4,M,48,M,,"))
    assert g == {"lat": 46.52, "lon": -6.575, "sats": 9, "alt_m": 372.4}
    r = W.parse_nmea(nmea("GPRMC,211911.30,A,4631.2,N,00634.5,E,0.0,,221226,,,A"))
    assert time.gmtime(r["utc"])[:6] == (2026, 12, 22, 21, 19, 11)
    assert r["utc"] % 1 == pytest.approx(0.3, abs=1e-3)
    for bad in ("", "$WIMWV,1,R,2,M,A*00", "noise", nmea("WIMWV,1,R,2,M,V"),
                nmea("WIMWV,,R,,M,A"), nmea("GPGGA,1,,,,,0,00,,,M,,M,,"),
                nmea("GPRMC,,V,,,,,,,,,,N"), nmea("GPGGA"), nmea("X")):
        assert W.parse_nmea(bad) == {}


# ------------------------------------------------------------------ values

def test_averages_gust_offset_and_old_values():
    w = W.Weather(wcfg(wind_offset_deg=10.0, position=[46.5, 6.5, 400]))
    for i, (s, d) in enumerate([(2, 340), (4, 0), (6, 340), (4, 0)]):
        w.put("wind", {"wind_ms": s, "wind_deg": d}, now=100 + i)
    w.put("BME280", {"temp_c": 30.0, "pressure_hpa": 950.0}, now=103)
    w.put("wind", {"temp_c": 20.0, "pressure_hpa": 960.0}, now=103)
    s = w.snapshot(now=103.4)
    assert (s["wind_ms"], s["wind_deg"], s["wind_avg_ms"], s["wind_gust_ms"]) == (4, 10, 4, 6)
    assert s["wind_avg_deg"] in (359, 0) and s["wind_age_s"] == 0.4        # not about 180
    assert s["temp_c"] == 20 and s["pressure_hpa"] == 950
    assert (s["lat"], s["lon"], s["alt_m"], s["position"]) == (46.5, 6.5, 400, "config")
    assert s["clock"] == "computer"
    late = w.snapshot(now=120)                  # sensors stopped answering: no old values
    assert not {"wind_ms", "wind_gust_ms", "temp_c", "pressure_hpa"} & set(late)
    w.put("GPS", {"lat": 1.0, "lon": 2.0, "utc": 1000.0}, now=120)
    s = w.snapshot(now=122)
    assert s["position"] == "GPS" and s["clock"] == "GPS" and s["utc"] == 1002
    assert "alt_m" not in s or s["alt_m"] != 400
    assert w.snapshot(now=140)["clock"] == "computer"


def test_file_and_texts():
    d = {"file": "run_1_fire.csv", "utc": 1798060751.34, "tz_min": 60, "clock": "GPS",
         "trigger": "ignition only", "temp_c": 0.0, "humidity_pct": 65, "wind_ms": 0.0,
         "wind_deg": 0, "motor": 'a, "b"', "lat": -1.5, "lon": 2.0}
    r = rows(W.fire_csv(d))
    assert r["Fired at (UTC)"] == "2026-12-23 21:19:11.3"
    assert r["Fired at (local time)"] == "2026-12-23 22:19:11.3"
    assert r["Air temperature"] == "0.0" and r["Wind speed"] == "0.0"     # 0 is a value
    assert r["Wind direction (compass)"] == "N" and r["Motor"] == 'a, "b"'
    assert "Air pressure" not in r
    with pytest.raises(ValueError):
        W.save_fire_file("/nowhere", {**d, "file": "../x_fire.csv"})
    assert W.compass(359) == "N" and W.compass(240) == "WSW"
    units.use("imperial")
    try:
        assert W.wind_text({"wind_ms": 10.0}) == "22.4 mph"
        assert W.air_text({"temp_c": 0.0, "pressure_hpa": 1013.2}) == "32.0 °F   29.92 inHg"
    finally:
        units.use("metric")


def test_config_checks(tmp_path):
    base = (W.Path(__file__).parents[1] / "config.t7.example.toml").read_text()
    head, tail = base.split("[weather]\n")
    tail = tail[tail.index("[recording]"):]

    def load(text):
        p = tmp_path / "c.toml"
        p.write_text(f"{head}[weather]\n{text}\n{tail}")
        return load_config(p)
    assert not W.enabled(load_config(W.Path(__file__).parents[1] / "config.t7.example.toml"))
    assert W.enabled(load("bme280 = true"))
    for bad in ('wind = "x"', 'wind = "nmea"', "position = [100, 0]", "position = [1]",
                'wind = "nmea"\nwind_port = "a"\ngps_port = "a"'):
        with pytest.raises(ValueError):
            load(bad)


# ------------------------------------------------------------------ real serial ports

@pytest.mark.skipif(sys.platform == "win32", reason="needs pseudo terminals")
def test_wind_sensor_and_gps_on_serial_ports():
    import tty
    (m1, s1), (m2, s2) = os.openpty(), os.openpty()
    for fd in (m1, s1, m2, s2):
        tty.setraw(fd)
    stop, asked = threading.Event(), []

    def dfrobot():
        while not stop.is_set():
            q = os.read(m1, 8)
            if not q:
                return
            asked.append(q)
            if len(asked) == 2:                        # one answer goes missing
                continue
            a = bytes([1, 3, 20]) + struct.pack(">10H", 125, 5, 2, 90, 658, 0xFF9B, 0, 0, 0, 98)
            os.write(m1, a + W.crc16_modbus(a))

    def gps():
        while not stop.is_set():
            os.write(m2, nmea("GPRMC,211911.0,A,4631.2,N,00634.5,E,0.0,,221226,,,A").encode()
                     + nmea("GPGGA,211911,4631.2,N,00634.5,E,1,7,1,372.4,M,48,M,,").encode())
            time.sleep(0.1)
    for f in (dfrobot, gps):
        threading.Thread(target=f, daemon=True).start()
    w = W.Weather(wcfg(wind="dfrobot", wind_port=os.ttyname(s1), gps_port=os.ttyname(s2)))
    w.start()
    try:
        assert wait_for(lambda: len(asked) >= 4 and "lat" in w.snapshot())
        assert asked[0][:6] == bytes.fromhex("010301F4000A")
        # the examples in DFRobot's manual
        assert W.crc16_modbus(bytes.fromhex("010301F40001")) == bytes.fromhex("C404")
        assert W.crc16_modbus(bytes.fromhex("010302007D")) == bytes.fromhex("7865")
        s = w.snapshot()
        assert s["wind_ms"] == 12.5 and s["wind_deg"] == 90 and s["humidity_pct"] == 66
        assert s["temp_c"] == -10.1 and s["pressure_hpa"] == 980 and s["lat"] == 46.52
        assert s["clock"] == "GPS" and "missing" not in s
    finally:
        stop.set()
        w.stop()


def test_a_missing_sensor_is_reported_and_harmless():
    w = W.Weather(wcfg(bme280=True, i2c_bus=99, wind="nmea", wind_port="/dev/nothing",
                       gps_port="/dev/nothing2"))
    w.start()
    time.sleep(0.3)
    t = time.perf_counter()
    s = w.snapshot()
    assert time.perf_counter() - t < 0.01
    assert s["missing"] == "BME280, GPS, wind" and s["clock"] == "computer"
    w.stop()


# ------------------------------------------------------------------ whole system

def fire(node, cl, record):
    cl.arm({"motor": "M1"} if record else {}, record=record)
    cl.set_hold(True)
    assert wait_for(node.held)
    cl.fire(mode="free")
    assert wait_for(lambda: node.fired is not None, 6)


def test_ignition_only_saves_the_weather_on_both_computers(tmp_path):
    cfg = base_cfg(tmp_path)
    node, th, cl = start_system(cfg)
    got = []
    cl.on_fired.append(lambda d, p: got.append(p))
    try:
        assert wait_for(lambda: cl.weather.get("wind_ms") is not None)
        # nothing of the event gets through: the station has to ask for it
        real = node.send_event
        node.send_event = lambda o: None if o["event"] == "fired" else real(o)
        t = time.time()
        fire(node, cl, False)
        assert abs(node.fired["utc"] - time.time()) < 1.5 and node.fired["utc"] > t
        assert wait_for(lambda: got, 15)
        name = node.fired["file"]
        here, there = tmp_path / "station" / name, tmp_path / "stand" / name
        assert here.read_bytes() == there.read_bytes()
        r = rows(here.read_text(encoding="utf-8-sig"))
        assert r["Trigger"] == "ignition only" and r["Simulated"] == "yes"
        assert float(r["Wind speed"]) >= 0 and r["Air pressure"] == "1013.2"
        assert wait_for(lambda: node.state == "SAFE")
        assert [p.name for p in (tmp_path / "stand").iterdir()] == [name]
        time.sleep(2)
        assert len(got) == 1
    finally:
        cl.stop()
        node.running = False
        th.join(4)


def test_a_recorded_test_keeps_the_weather_and_uses_its_air_pressure(tmp_path):
    cfg = base_cfg(tmp_path)
    node, th, cl = start_system(cfg)
    try:
        assert wait_for(lambda: node.weather.snapshot().get("pressure_hpa"))
        fire(node, cl, True)
        assert wait_for(lambda: node.last_run, 12)
        assert wait_for(lambda: list((tmp_path / "station").glob("*_fire.csv")), 8)
        assert node.fired["file"] == node.last_run.replace(".npz", "_fire.csv")
        run = load_run(tmp_path / "stand" / node.last_run)
        w = run["meta"]["weather"]
        assert w["trigger"] == "recorded test" and w["pressure_hpa"] == 1013.2
        # at 1500 m
        extra = {"prop_mass_g": 100, "throat_mm": 8, "exit_mm": 16}
        low = analyze_meta(run, extra)
        run["meta"]["weather"] = dict(w, pressure_hpa=845.0, lat=1.0)
        high = analyze_meta(run, extra)
        assert high["c_star_m_s"] < low["c_star_m_s"] and high["cf_avg"] > low["cf_avg"]
        assert high["air_pressure_measured"] and high["air_pressure_pa"] == 84500
        assert high["isp_s"] == low["isp_s"] and "lat" not in str(high["weather"])
        assert dict(input_rows(high))["Air pressure"] == "845.0 hPa"
        for none in ({}, {"pressure_hpa": 0}, {"pressure_hpa": 9999}):
            run["meta"]["weather"] = none
            r = analyze_meta(run, extra)
            assert r["air_pressure_pa"] == 101325 and not r["air_pressure_measured"]
    finally:
        cl.stop()
        node.running = False
        th.join(4)


# ------------------------------------------------------------------ home-made station

@pytest.fixture
def pico(monkeypatch):
    """Its program, with MicroPython's clock (it wraps around) played by the test."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "pico_main", W.Path(__file__).parents[1] / "weather_station" / "main.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    M = 1 << 30

    class Clock:
        @staticmethod
        def ticks_diff(a, b):
            return (a - b + M // 2) % M - M // 2
    m.time = Clock
    m.WRAP = M
    return m


def test_pico_cup_wheel(pico):
    c, now, out = pico.Cups(), pico.WRAP - 3_000_000, []       # it wraps during the test

    def run(seconds, speed):
        nonlocal now
        step = int(1e6 * pico.METRES_PER_PULSE / speed) if speed else None
        end, due, nxt = now + int(seconds * 1e6), now + 500_000, now + (step or 0)
        while now < end:
            now += 1000
            if step and now >= nxt:
                c.pulse(now % pico.WRAP)
                c.pulse((now + 900) % pico.WRAP)               # a bounce
                nxt += step
            if now >= due:
                out.append(c.speed())
                due += 500_000
        return out[-1]
    assert run(5, 0) == 0
    for v in (1.0, 5.0, 30.0):
        assert run(6, v) == pytest.approx(v, rel=0.03)
    assert run(4, 0) == 0
    now += pico.WRAP - 4_000_000               # still for as long as the clock takes to wrap
    out.clear()
    run(6, 3.0)
    assert max(out) < 3.2 and out[-1] == pytest.approx(3.0, rel=0.03)


class PicoBus:
    def __init__(self, raw=0, status=0x20):
        self.chip, self.raw, self.status = Chip(), raw, status

    def readfrom_mem(self, addr, reg, n):
        if addr == 0x36:
            return bytes([self.status, self.raw >> 8, self.raw & 255])
        if addr == 0x76:
            return self.chip.read(reg, n)
        raise OSError

    def writeto_mem(self, addr, reg, data):
        self.chip.write(reg, data[0])


def test_pico_vane_air_and_sentences(pico):
    bus = PicoBus()
    v = pico.Vane(bus)
    for bus.raw in (4096 - 100, 100):                          # around north: not 180
        v.sample()
    a = v.angle()
    assert min(a, 360 - a) < 0.01 and v.angle() is None
    bus.raw = 1024
    v.sample()
    assert W.parse_nmea(pico.wind_line(v.angle(), 3.21)) == {"wind_ms": 3.21, "wind_deg": 90}
    bus.status = 0                                             # the magnet is missing
    v.sample()
    assert W.parse_nmea(pico.wind_line(v.angle(), 3.0)) == {"wind_ms": 3.0}
    # the same air values as from the stand's own BME280 code
    want, got = W.BME280(bus.chip).measure(), W.parse_nmea(pico.air_line(*pico.find_air(bus).read()))
    assert set(got) == set(want)
    for k in want:
        assert got[k] == pytest.approx(want[k], abs=0.06)
    bus.chip = Chip(0x58)
    assert set(W.parse_nmea(pico.air_line(*pico.find_air(bus).read()))) == {"temp_c", "pressure_hpa"}


def test_speed_without_direction_and_calibration():
    w = W.Weather(wcfg(wind_factor=1.5))
    w.put("wind", {"wind_ms": 2.0}, now=10)
    s = w.snapshot(now=10)
    assert s["wind_ms"] == s["wind_gust_ms"] == s["wind_avg_ms"] == 3.0
    assert "wind_avg_deg" not in s and s["missing"] == "wind direction"
