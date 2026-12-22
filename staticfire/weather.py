"""Optional weather station and GPS on the stand computer.

* BME280 on the Raspberry Pi's I2C pins: air pressure, temperature, humidity
* wind = "dfrobot": DFRobot SEN0657 / SEN0658 on a USB-RS485 adapter (Modbus RTU):
  wind, temperature, humidity and pressure in one unit
* wind = "nmea": any anemometer that sends NMEA 0183 MWV sentences on a serial port, such as
  the home-made station in weather_station/ (its XDR sentences give the air values)
* GPS: any USB receiver that sends NMEA 0183: position, altitude and exact time

Each sensor has its own thread and reconnects by itself. The stand only ever picks up the
latest values, so a slow, broken or missing sensor can't delay or stop a firing.

Check the sensors, with the stand program stopped:

    python -m staticfire.weather --config config.toml
"""
from __future__ import annotations

import argparse
import csv
import io
import logging
import math
import re
import struct
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import units

log = logging.getLogger("weather")

FRESH_S = 10.0             # older readings are not used
POSITION_S = 600.0         # the stand doesn't move: a fix stays good for a while
WINDOW_S = 60.0            # average wind and gust
FILE_RE = re.compile(r"[A-Za-z0-9_-]+_fire\.csv")
POINTS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
          "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]


def compass(deg: float) -> str:
    return POINTS[round(deg / 22.5) % 16]


def enabled(cfg: dict) -> bool:
    w = cfg["weather"]
    return bool(w["bme280"] or w["wind"] or w["gps_port"] or w["position"])


# ------------------------------------------------------------------ BME280

class I2C:
    """Linux /dev/i2c-N, without extra packages."""

    def __init__(self, bus: int, addr: int):
        import fcntl
        self.f = open(f"/dev/i2c-{bus}", "r+b", buffering=0)
        try:
            fcntl.ioctl(self.f, 0x0703, addr)              # I2C_SLAVE
        except BaseException:
            self.f.close()
            raise

    def read(self, reg: int, n: int) -> bytes:
        self.f.write(bytes([reg]))
        d = self.f.read(n)
        if d is None or len(d) != n:
            raise OSError("short I2C read")
        return d

    def write(self, reg: int, value: int) -> None:
        self.f.write(bytes([reg, value]))

    def close(self) -> None:
        self.f.close()


class BME280:
    """Formulas from the Bosch datasheet (floating point version)."""

    def __init__(self, dev):
        self.dev = dev
        chip = dev.read(0xD0, 1)[0]
        if chip not in (0x60, 0x58):
            raise OSError(f"not a BME280 (chip id 0x{chip:02x})")
        self.has_humidity = chip == 0x60                   # 0x58: a BMP280
        c = dev.read(0x88, 26)
        self.T = struct.unpack("<Hhh", c[:6])
        self.P = struct.unpack("<Hhhhhhhhh", c[6:24])
        if self.has_humidity:
            e = dev.read(0xE1, 7)
            h2, h3 = struct.unpack("<hB", e[:3])
            h4 = struct.unpack("b", e[3:4])[0] * 16 + (e[4] & 0x0F)
            h5 = struct.unpack("b", e[5:6])[0] * 16 + (e[4] >> 4)
            self.H = (c[25], h2, h3, h4, h5, struct.unpack("b", e[6:7])[0])

    def convert(self, adc_t: int, adc_p: int, adc_h: int | None) -> dict:
        t1, t2, t3 = self.T
        a = (adc_t / 16384 - t1 / 1024) * t2
        b = (adc_t / 131072 - t1 / 8192) ** 2 * t3
        fine = a + b
        out = {"temp_c": fine / 5120}
        p1, p2, p3, p4, p5, p6, p7, p8, p9 = self.P
        v1 = fine / 2 - 64000
        v2 = v1 * v1 * p6 / 32768 + v1 * p5 * 2
        v2 = v2 / 4 + p4 * 65536
        v1 = (p3 * v1 * v1 / 524288 + p2 * v1) / 524288
        v1 = (1 + v1 / 32768) * p1
        if v1:
            p = (1048576 - adc_p - v2 / 4096) * 6250 / v1
            p += (p9 * p * p / 2147483648 + p * p8 / 32768 + p7) / 16
            out["pressure_hpa"] = p / 100
        if adc_h is not None:
            h1, h2, h3, h4, h5, h6 = self.H
            h = fine - 76800
            h = (adc_h - (h4 * 64 + h5 / 16384 * h)) * (
                h2 / 65536 * (1 + h6 / 67108864 * h * (1 + h3 / 67108864 * h)))
            out["humidity_pct"] = min(100.0, max(0.0, h * (1 - h1 * h / 524288)))
        return out

    def measure(self) -> dict:
        if self.has_humidity:
            self.dev.write(0xF2, 1)
        self.dev.write(0xF4, 1 << 5 | 3 << 2 | 1)          # T x1, P x4, one measurement
        time.sleep(0.05)
        d = self.dev.read(0xF7, 8)
        p, t = (int.from_bytes(d[i:i + 3], "big") >> 4 for i in (0, 3))
        if t == 0x80000 or p == 0x80000:
            raise OSError("no measurement from the BME280")
        return self.convert(t, p, int.from_bytes(d[6:8], "big") if self.has_humidity else None)


def open_bme280(bus: int) -> BME280:
    err: Exception | None = None
    for addr in (0x76, 0x77):
        dev = None
        try:
            dev = I2C(bus, addr)
            return BME280(dev)
        except (OSError, ImportError) as e:
            err = e
            if dev:
                dev.close()
    raise OSError(f"no BME280 on I2C bus {bus}: {err}")


# ------------------------------------------------------------------ Modbus (DFRobot)

def crc16_modbus(data: bytes) -> bytes:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = crc >> 1 ^ 0xA001 if crc & 1 else crc >> 1
    return struct.pack("<H", crc)


def modbus_read(port, addr: int, reg: int, n: int) -> tuple[int, ...]:
    q = struct.pack(">BBHH", addr, 3, reg, n)
    port.reset_input_buffer()
    port.write(q + crc16_modbus(q))
    head = port.read(3)
    if len(head) < 3:
        raise TimeoutError("no answer from the wind sensor")
    if head[0] != addr or head[1] != 3 or head[2] != 2 * n:
        raise OSError(f"unexpected answer {head.hex(' ')}")
    rest = port.read(2 * n + 2)
    if len(rest) != 2 * n + 2 or crc16_modbus(head + rest[:-2]) != rest[-2:]:
        raise OSError("damaged answer from the wind sensor")
    return struct.unpack(f">{n}H", rest[:-2])


def read_dfrobot(port) -> dict:
    """SEN0657 / SEN0658: registers 0x01F4 (wind speed) to 0x01FD (air pressure)."""
    r = modbus_read(port, 1, 0x01F4, 10)
    out = {"wind_ms": r[0] / 10, "wind_deg": float(r[3] % 360), "humidity_pct": r[4] / 10,
           "temp_c": (r[5] - 65536 if r[5] > 32767 else r[5]) / 10}
    # the manual doesn't say if this is in kPa or in tenths of it: only one can be real
    for hpa in (r[9], r[9] * 10):
        if 500 <= hpa <= 1100:
            out["pressure_hpa"] = float(hpa)
    return out


# ------------------------------------------------------------------ NMEA 0183

def nmea_fields(line: str) -> list[str] | None:
    """The fields of a sentence with a good checksum, starting with e.g. "GPGGA"."""
    m = re.search(r"\$([^*$]+)\*([0-9A-Fa-f]{2})", line)
    if not m:
        return None
    x = 0
    for c in m[1].encode("ascii", "replace"):
        x ^= c
    return m[1].split(",") if x == int(m[2], 16) else None


def _degrees(v: str, hemi: str) -> float:
    """ddmm.mmmm -> degrees."""
    f = float(v)
    d = int(f / 100)
    return round((d + (f - 100 * d) / 60) * (-1 if hemi in "SW" else 1), 7)


def parse_nmea(line: str) -> dict:
    """What a sentence tells: wind, position or time. {} if nothing, or not valid (yet)."""
    f = nmea_fields(line)
    try:
        if not f:
            return {}
        kind = f[0][-3:]
        if kind == "MWV" and f[5] == "A":
            speed = float(f[3]) * {"M": 1.0, "K": 1 / 3.6, "N": 1852 / 3600}[f[4]]
            return {"wind_ms": speed, **({"wind_deg": float(f[1]) % 360} if f[1] else {})}
        if kind == "XDR":
            out = {}
            for what, v, unit in zip(f[1::4], f[2::4], f[3::4]):
                key, k = {("C", "C"): ("temp_c", 1), ("H", "P"): ("humidity_pct", 1),
                          ("P", "B"): ("pressure_hpa", 1000),
                          ("P", "P"): ("pressure_hpa", 0.01)}.get((what, unit), ("", 0))
                if key and v:
                    out.setdefault(key, float(v) * k)
            return out
        if kind == "GGA" and int(f[6] or 0) > 0:
            out = {"lat": _degrees(f[2], f[3]), "lon": _degrees(f[4], f[5]),
                   "sats": int(f[7] or 0)}
            if f[9]:
                out["alt_m"] = float(f[9])
            return out
        if kind == "RMC" and f[2] == "A":
            t = datetime.strptime(f[9] + f[1][:6], "%d%m%y%H%M%S").replace(tzinfo=timezone.utc)
            return {"utc": t.timestamp() + float("0" + f[1][6:] if f[1][6:] else 0)}
    except (ValueError, IndexError, KeyError):
        pass
    return {}


# ------------------------------------------------------------------ station

class Weather:
    """Reads the sensors in the background; snapshot() returns the latest values."""

    def __init__(self, cfg: dict, simulate: bool = False):
        self.w = cfg["weather"]
        self.simulate = simulate
        self.lock = threading.Lock()
        self.vals: dict[str, dict[str, tuple[float, float]]] = {}   # source: name: (value, when)
        self.wind: deque = deque()                          # (when, m/s, degrees)
        self.errors: dict[str, str] = {}                    # sensors that don't work now
        self.running = False
        self.threads: list[threading.Thread] = []

    # ---- sensors
    def start(self) -> None:
        self.running = True
        w, jobs = self.w, []
        if self.simulate:
            jobs = [("simulator", self._simulated)]
        else:
            if w["bme280"]:
                jobs.append(("BME280", self._bme280))
            if w["wind"]:
                jobs.append(("wind", self._dfrobot if w["wind"] == "dfrobot" else
                             lambda: self._nmea("wind", w["wind_port"], w["wind_baud"])))
            if w["gps_port"]:
                jobs.append(("GPS", lambda: self._nmea("GPS", w["gps_port"], w["gps_baud"])))
        for name, job in jobs:
            self.errors[name] = "no data yet"
            t = threading.Thread(target=self._keep_running, args=(name, job), daemon=True,
                                 name=f"weather-{name}")
            self.threads.append(t)
            t.start()

    def stop(self) -> None:
        self.running = False
        for t in self.threads:
            t.join(2.5)

    def _keep_running(self, name: str, job) -> None:
        while self.running:
            try:
                job()
            except Exception as e:         # unplugged, wrong port, no permission ...
                self._problem(name, str(e) or type(e).__name__)
            end = time.monotonic() + 3
            while self.running and time.monotonic() < end:
                time.sleep(0.1)

    def _problem(self, name: str, text: str) -> None:
        with self.lock:
            new = self.errors.get(name) != text
            self.errors[name] = text
        if new:
            log.warning("%s: %s", name, text)

    def _bme280(self) -> None:
        s = open_bme280(int(self.w["i2c_bus"]))
        try:
            while self.running:
                self.put("BME280", s.measure())
                time.sleep(1)
        finally:
            s.dev.close()

    def _serial(self, port: str, baud: int, timeout: float):
        import serial
        return serial.Serial(port, int(baud), timeout=timeout)

    def _dfrobot(self) -> None:
        with self._serial(self.w["wind_port"], self.w["wind_baud"], 0.4) as port:
            misses = 0
            while self.running:
                try:
                    self.put("wind", read_dfrobot(port))
                    misses = 0
                except (TimeoutError, OSError) as e:
                    misses += 1
                    if misses >= 5:
                        raise OSError(str(e)) from e
                time.sleep(0.5)

    def _nmea(self, name: str, path: str, baud: int) -> None:
        with self._serial(path, baud, 0.5) as port:
            heard = good = time.monotonic()
            while self.running:
                line = port.readline().decode("ascii", "replace")
                now = time.monotonic()
                if nmea_fields(line):
                    heard = now
                d = parse_nmea(line)
                if d:
                    self.put(name, d)
                    good = now
                elif now - heard > FRESH_S:
                    self._problem(name, "no data: check the port, the baud rate and the wiring")
                elif now - good > FRESH_S:
                    self._problem(name, "no position yet" if name == "GPS" else "no valid wind")

    def _simulated(self) -> None:
        while self.running:
            t = time.monotonic()
            self.put("simulator", {
                "temp_c": 14.2 + 0.3 * math.sin(t / 60), "humidity_pct": 61 + math.sin(t / 45),
                "pressure_hpa": 1013.2, "wind_ms": max(0.0, 3 + 1.2 * math.sin(t / 5)
                                                       + 0.6 * math.sin(t / 1.7)),
                "wind_deg": (240 + 12 * math.sin(t / 8)) % 360})
            self.put("GPS", {"lat": 28.5721, "lon": -80.648, "alt_m": 3.0, "sats": 9,
                             "utc": time.time()})
            time.sleep(0.5)

    # ---- values
    def put(self, source: str, d: dict, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        d = {k: v for k, v in d.items() if math.isfinite(v)}
        if "wind_ms" in d:
            d["wind_ms"] *= float(self.w["wind_factor"])
        if "wind_deg" in d:
            d["wind_deg"] = (d["wind_deg"] + float(self.w["wind_offset_deg"])) % 360
        with self.lock:
            self.errors.pop(source, None)
            v = self.vals.setdefault(source, {})
            v.update({k: (x, now) for k, x in d.items()})
            if "wind_ms" in d:
                self.wind.append((now, d["wind_ms"], d.get("wind_deg")))
            while self.wind and now - self.wind[0][0] > WINDOW_S:
                self.wind.popleft()

    def gps_problem(self) -> str:
        with self.lock:
            return self.errors.get("GPS", "")[:60]

    def _get(self, key: str, order: tuple, now: float, age: float = FRESH_S):
        for s in order:
            x = self.vals.get(s, {}).get(key)
            if x and now - x[1] <= age:
                return x
        return None

    def snapshot(self, now: float | None = None) -> dict:
        """The weather now. Only copies what was already read: takes no time."""
        now = time.monotonic() if now is None else now
        out: dict = {}
        with self.lock:
            # the BME280 has the better pressure, but may sit in a warm box with the Pi
            for key, order, n in (
                    ("temp_c", ("wind", "BME280", "simulator"), 1),
                    ("humidity_pct", ("wind", "BME280", "simulator"), 0),
                    ("pressure_hpa", ("BME280", "wind", "simulator"), 1),
                    ("wind_ms", ("wind", "simulator"), 1),
                    ("wind_deg", ("wind", "simulator"), 0)):
                x = self._get(key, order, now)
                if x:
                    out[key] = round(x[0], n) if n else round(x[0])
                    if key == "wind_ms":
                        out["wind_age_s"] = round(now - x[1], 1)
            out_deg = out.get("wind_deg")
            if out_deg is not None:
                out["wind_deg"] = out_deg % 360             # 359.6 rounds to 360
            recent = [x for x in self.wind if now - x[0] <= WINDOW_S]
            if "wind_ms" in out and recent:
                speeds = [x[1] for x in recent]
                out["wind_avg_ms"] = round(sum(speeds) / len(speeds), 1)
                out["wind_gust_ms"] = round(max(speeds), 1)
                e = sum(s * math.sin(math.radians(a)) for _, s, a in recent if a is not None)
                n_ = sum(s * math.cos(math.radians(a)) for _, s, a in recent if a is not None)
                if math.hypot(e, n_) > 0.05 * sum(speeds) > 0:
                    out["wind_avg_deg"] = round(math.degrees(math.atan2(e, n_))) % 360
            for key in ("lat", "lon", "alt_m", "sats"):
                x = self._get(key, ("GPS",), now, POSITION_S)
                if x:
                    out[key] = x[0]
            if "lat" in out:
                out["position"] = "GPS"
            elif self.w["position"]:
                out.update(zip(("lat", "lon", "alt_m"), self.w["position"]))
                out["position"] = "config"
            u = self._get("utc", ("GPS",), now)
            utc = u[0] + now - u[1] if u else time.time()
            out["utc"] = round(utc, 1)
            out["clock"] = "GPS" if u else "computer"
            bad = sorted(self.errors)
            if "wind_ms" in out and "wind_deg" not in out:
                bad.append("wind direction")
        if bad:
            out["missing"] = ", ".join(bad)
        return out


def make_weather(cfg: dict, simulate: bool) -> Weather | None:
    on = cfg["weather"]["simulate"] if simulate else enabled(cfg)
    return Weather(cfg, simulate) if on else None


# ------------------------------------------------------------------ texts and files

def wind_factor() -> float:
    """From m/s to the unit wind is shown in."""
    return 2.2369363 if units.imperial() else 1.0


def wind_value(ms: float) -> tuple[str, str]:
    return f"{ms * wind_factor():.1f}", "mph" if units.imperial() else "m/s"


def pressure_value(hpa: float) -> tuple[str, str]:
    return (f"{hpa * 0.02952998:.2f}", "inHg") if units.imperial() else (f"{hpa:.1f}", "hPa")


def _wind(ms: float) -> str:
    return " ".join(wind_value(ms))


def _pressure(hpa: float) -> str:
    return " ".join(pressure_value(hpa))


def wind_text(w: dict) -> str:
    if "wind_ms" not in w:
        return ""
    s = _wind(w["wind_ms"])
    if "wind_deg" in w:
        s += f" from {compass(w['wind_deg'])} ({w['wind_deg']}°)"
    if "wind_gust_ms" in w:
        s += f", gust {_wind(w['wind_gust_ms'])}"
    return s


def air_text(w: dict) -> str:
    out = []
    if "temp_c" in w:
        out.append(units.text(w["temp_c"], "°C", 1))
    if "humidity_pct" in w:
        out.append(f"{w['humidity_pct']} % RH")
    if "pressure_hpa" in w:
        out.append(_pressure(w["pressure_hpa"]))
    return "   ".join(out)


def report_rows(w: dict) -> list[tuple[str, str | None]]:
    """For the test report. The location is left out: reports get shared."""
    return [("Air temperature", units.text(w["temp_c"], "°C", 1) if "temp_c" in w else None),
            ("Humidity", f"{w['humidity_pct']} %" if "humidity_pct" in w else None),
            ("Air pressure", _pressure(w["pressure_hpa"]) if "pressure_hpa" in w else None),
            ("Wind", wind_text(w) or None)]


def ambient_pa(w: dict | None) -> float | None:
    """The measured air pressure, if there is a believable one."""
    p = (w or {}).get("pressure_hpa")
    return p * 100.0 if isinstance(p, (int, float)) and 500 <= p <= 1100 else None


def fire_csv(d: dict) -> str:
    """One line per value: opens in Excel, and easy to read anywhere."""
    utc = datetime.fromtimestamp(d["utc"], timezone.utc)
    ms = f".{utc.microsecond // 100000}"
    local = utc + timedelta(minutes=d.get("tz_min", 0))
    rows = [("Fired at (UTC)", utc.strftime("%Y-%m-%d %H:%M:%S") + ms, ""),
            ("Fired at (local time)", local.strftime("%Y-%m-%d %H:%M:%S") + ms, ""),
            ("Clock used", d.get("clock"), ""),
            ("Trigger", d.get("trigger"), ""),
            ("Motor", d.get("motor"), ""),
            ("Recording", d.get("run"), ""),
            ("Simulated", "yes" if d.get("sim") else None, ""),
            ("Air temperature", d.get("temp_c"), "°C"),
            ("Humidity", d.get("humidity_pct"), "%"),
            ("Air pressure", d.get("pressure_hpa"), "hPa"),
            ("Wind speed", d.get("wind_ms"), "m/s"),
            ("Wind direction (from)", d.get("wind_deg"), "°"),
            ("Wind direction (compass)",
             compass(d["wind_deg"]) if d.get("wind_deg") is not None else None, ""),
            ("Wind reading taken before firing", d.get("wind_age_s"), "s"),
            ("Average wind, last minute", d.get("wind_avg_ms"), "m/s"),
            ("Average direction, last minute", d.get("wind_avg_deg"), "°"),
            ("Strongest wind, last minute", d.get("wind_gust_ms"), "m/s"),
            ("Latitude", d.get("lat"), "°"),
            ("Longitude", d.get("lon"), "°"),
            ("Altitude above sea level", d.get("alt_m"), "m"),
            ("Position from", d.get("position"), ""),
            ("GPS satellites", d.get("sats"), ""),
            ("Sensors without data", d.get("missing"), "")]
    f = io.StringIO()
    out = csv.writer(f, lineterminator="\n")
    out.writerow(("quantity", "value", "unit"))
    out.writerows(r for r in rows if r[1] not in (None, ""))
    return f.getvalue()


def save_fire_file(folder: str | Path, d: dict) -> Path:
    name = str(d.get("file", ""))
    if not FILE_RE.fullmatch(name):
        raise ValueError(f"bad file name {name!r}")
    p = Path(folder) / name
    tmp = p.with_suffix(".tmp")
    tmp.write_text(fire_csv(d), encoding="utf-8-sig")       # so that Excel shows ° correctly
    tmp.replace(p)
    return p


def main(argv=None) -> None:
    from .config import load_config
    ap = argparse.ArgumentParser(description="Show what the weather sensors and GPS read")
    ap.add_argument("--config", default="config.toml")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    cfg = load_config(a.config)
    if not enabled(cfg):
        raise SystemExit("No sensor is set in the [weather] section of the config file.")
    w = Weather(cfg)
    w.start()
    print("Ctrl+C to stop. Blow on the sensors or turn them to see the values change.\n")
    try:
        while True:
            time.sleep(1)
            s = w.snapshot()
            pos = f"{s['lat']:.6f}, {s['lon']:.6f} ({s['position']})" if "lat" in s else "no position"
            print(" | ".join(x for x in (wind_text(s) or "no wind", air_text(s) or "no air data", pos,
                                         f"clock: {s['clock']}") if x))
    except KeyboardInterrupt:
        pass
    finally:
        w.stop()


if __name__ == "__main__":
    main()
