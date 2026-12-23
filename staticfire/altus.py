"""Telemetry of Altus Metrum rockets (TeleMetrum, TeleMega, TeleMini), received with their
TeleDongle on a USB port of the station.

Written from the published packet format, https://altusmetrum.org/AltOS/doc/telemetry.html;
no AltOS code is used. It only listens: the commands sent go to the receiver (frequency,
data rate, listen), never to the rocket, and nothing here can arm or fire anything.
"""
from __future__ import annotations

import csv
import logging
import math
import random
import struct
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("altus")

STATES = ["STARTUP", "IDLE", "PAD", "BOOST", "FAST", "COAST", "DROGUE", "MAIN", "LANDED",
          "INVALID", "STATELESS"]
STARTUP, IDLE, PAD, BOOST, FAST, COAST, DROGUE, MAIN, LANDED = range(9)
RATES = {38400: 0, 9600: 1, 2400: 2}
USB_VENDOR = 0xFFFE
RECEIVERS = {0x000C: "TeleDongle", 0x000E: "TeleBT", 0x0024: "MegaDongle"}   # not altimeters
BATTERY_LOW, IGNITER_OK = 3.8, 3.5          # V, the limits AltosUI uses
STALE_S = 5.0
DEFAULTS = {"mhz": 434.550, "rate": 38400, "port": ""}


# ------------------------------------------------------------------ packets

def _adc(raw: int, hi: float, lo: float) -> float:
    return round(3.3 * raw / 4095 * (hi + lo) / lo, 2)


def _text(b: bytes) -> str:
    return b.split(b"\0")[0].decode("ascii", "replace").strip()


def decode(p: bytes) -> dict:
    """The 32 bytes of a packet. Of a type that isn't used here: only the header."""
    serial, tick, kind = struct.unpack_from("<HHB", p)
    d: dict = {"serial": serial, "tick": tick, "type": kind}

    def at(fmt, off):
        return struct.unpack_from("<" + fmt, p, off)

    def motion(off):
        a, v, h = at("hhh", off)
        d.update(accel=a / 16, speed=v / 16, height=h)
    if kind in (0x01, 0x02, 0x03):                       # TeleMetrum 1, TeleMini 1, TeleNano
        d["state"] = p[5]
        batt, a, m = at("hhh", 12)
        d["battery"] = round(batt / 32767 * 5, 2)
        if kind != 0x03:
            d.update(apogee_v=round(a / 32767 * 15, 2), main_v=round(m / 32767 * 15, 2))
        motion(18)
    elif kind == 0x0A:                                   # TeleMetrum 2 and later
        d["state"] = p[5]
        d["temp_c"] = at("h", 12)[0] / 100
        motion(14)
        batt, a, m = at("hhh", 20)
        d.update(battery=_adc(batt, 5.6, 10), apogee_v=_adc(a, 100, 27), main_v=_adc(m, 100, 27))
    elif kind in (0x09, 0x15):                           # TeleMega
        d["state"] = p[5]
        lo = 27 if kind == 0x09 else 12
        sense = at("6b", 10)
        d.update(battery=_adc(at("h", 6)[0], 5.6, 10),
                 apogee_v=_adc(sense[4] << 4, 100, lo), main_v=_adc(sense[5] << 4, 100, lo))
        motion(26)
    elif kind == 0x11:                                   # TeleMini 3
        d["state"] = p[5]
        d["temp_c"] = at("h", 16)[0] / 100
        batt, a, m = at("hhh", 6)
        d.update(battery=_adc(batt, 5.6, 10), apogee_v=_adc(a, 100, 27), main_v=_adc(m, 100, 27))
        motion(18)
    elif kind == 0x04:
        d.update(flight=at("H", 6)[0], main_deploy=at("H", 12)[0], callsign=_text(p[16:24]),
                 version=_text(p[24:32]))
    elif kind == 0x05:
        d["sats"], d["fix"] = p[5] & 15, bool(p[5] & 16)
        if d["fix"]:
            alt, lat, lon = at("hii", 6)[0], *at("ii", 8)
            d.update(alt_m=alt, lat=lat / 1e7, lon=lon / 1e7)
            if not (abs(d["lat"]) <= 90 and abs(d["lon"]) <= 180):
                d["fix"] = False
    return d


def parse_line(line: str) -> dict | None:
    """A line of the receiver: "TELEM", then in hex: length, packet, signal, status,
    checksum. None if it is something else or damaged."""
    part = line.split()
    if len(part) != 2 or part[0] != "TELEM":
        return None
    try:
        b = bytes.fromhex(part[1])
    except ValueError:
        return None
    if len(b) != 36 or b[0] != 34 or (0x5A + sum(b[1:-1])) & 255 != b[-1]:
        return None
    if not b[-2] & 0x80:                     # received with errors
        return None
    d = decode(b[1:33])
    d["rssi"] = struct.unpack("b", b[-3:-2])[0] / 2 - 74
    return d


def make_line(serial: int, tick: int, kind: int, body: bytes, rssi: float = -60) -> str:
    """The reverse, for the simulated flight and the tests."""
    p = struct.pack("<HHB", serial, tick & 0xFFFF, kind) + body.ljust(27, b"\0")
    b = bytes([34]) + p + struct.pack("b", max(-128, min(127, round((rssi + 74) * 2)))) + b"\x80"
    return "TELEM " + (b + bytes([(0x5A + sum(b[1:])) & 255])).hex()


def distance_bearing(a: tuple, b: tuple) -> tuple[float, float]:
    """Metres and degrees from a to b, both (lat, lon)."""
    la, lb = math.radians(a[0]), math.radians(b[0])
    dl = math.radians(b[1] - a[1])
    h = math.sin((lb - la) / 2) ** 2 + math.cos(la) * math.cos(lb) * math.sin(dl / 2) ** 2
    y = math.sin(dl) * math.cos(lb)
    x = math.cos(la) * math.sin(lb) - math.sin(la) * math.cos(lb) * math.cos(dl)
    return 2 * 6371000 * math.asin(min(1.0, math.sqrt(h))), math.degrees(math.atan2(y, x)) % 360


# ------------------------------------------------------------------ one rocket

class Rocket:
    """What is known about one altimeter, from all its packets."""

    def __init__(self, serial: int):
        self.serial = serial
        self.callsign = self.version = ""
        self.flight: int | None = None
        self.last = 0.0
        self.new_flight()

    def new_flight(self) -> None:
        self.now: dict = {}                  # the newest value of each kind
        self.state: int | None = None
        self.max_height = self.max_speed = self.max_accel = None
        self.pad: tuple | None = None        # lat, lon before lift-off
        self.boost: float | None = None      # its clock at lift-off, s
        self.clock = 0.0
        self.tick: int | None = None
        self.hist: deque = deque(maxlen=20000)       # clock, height, speed
        self.trail: deque = deque(maxlen=3000)

    def name(self) -> str:
        return f"{self.callsign or 'Rocket'} · {self.serial}"

    def flying(self) -> bool:
        return self.state is not None and BOOST <= self.state <= MAIN

    def flight_time(self) -> float | None:
        return None if self.boost is None else self.clock - self.boost

    def position(self) -> tuple | None:
        return (self.now["lat"], self.now["lon"]) if "lat" in self.now else None

    def update(self, d: dict, now: float) -> bool:
        """True if this packet starts another flight."""
        state = d.get("state")
        again = (d.get("flight") is not None and self.flight not in (None, d["flight"])) or (
            state is not None and self.state is not None and state <= PAD < self.state <= LANDED)
        if again:
            self.new_flight()
        self.last = now
        if self.tick is not None:
            step = (d["tick"] - self.tick) & 0xFFFF         # 16 bits: starts again every 11 min
            self.clock += step / 100 if step < 0x8000 else 0
        self.tick = d["tick"]
        if "flight" in d:
            self.flight, self.callsign, self.version = d["flight"], d["callsign"], d["version"]
        self.now.update({k: v for k, v in d.items() if k not in ("serial", "type", "tick")})
        if d.get("fix"):
            pos = self.position()
            if self.boost is None:
                self.pad = pos
            if not self.trail or self.trail[-1] != pos:
                self.trail.append(pos)
        if state is not None:
            if self.boost is None and BOOST <= state <= MAIN:
                self.boost = self.clock
            self.state = state
            if self.boost is not None:
                self.max_height = max(d["height"], self.max_height or 0)
                self.max_speed = max(d["speed"], self.max_speed or 0)
                self.max_accel = max(d["accel"], self.max_accel or 0)
            self.hist.append((self.clock, d["height"], d["speed"]))
        return again


# ------------------------------------------------------------------ recording

class FlightLog:
    """Two files per flight: every line as received (.telem, the format AltosUI writes),
    and the values (.csv)."""
    COLUMNS = ["utc", "flight_time_s", "state", "height_m", "speed_m_s", "accel_m_s2",
               "battery_v", "apogee_v", "main_v", "lat", "lon", "gps_alt_m", "satellites",
               "rssi_dbm"]
    KEYS = ["height", "speed", "accel", "battery", "apogee_v", "main_v", "lat", "lon", "alt_m",
            "sats", "rssi"]

    def __init__(self, folder: str | Path, serial: int, sim: bool):
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        base = f"{'simflight' if sim else 'flight'}_{time.strftime('%Y%m%d_%H%M%S')}_{serial}"
        n, name = 1, base
        while (folder / f"{name}.telem").exists():
            n += 1
            name = f"{base}_{n}"
        self.path = folder / f"{name}.csv"
        self.raw = open(folder / f"{name}.telem", "w", encoding="ascii", buffering=1)
        self.file = open(self.path, "w", newline="", encoding="utf-8", buffering=1)
        self.csv = csv.writer(self.file)
        self.csv.writerow(self.COLUMNS)

    def write(self, line: str, d: dict, r: Rocket) -> None:
        self.raw.write(line + "\n")
        if "state" not in d and not d.get("fix"):
            return
        t = r.flight_time()
        self.csv.writerow([
            datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "" if t is None else round(t, 2),
            STATES[r.state] if r.state is not None and r.state < len(STATES) else "",
            *(r.now.get(k, "") for k in self.KEYS)])

    def close(self) -> None:
        self.raw.close()
        self.file.close()


# ------------------------------------------------------------------ receiver

def find_receiver() -> str:
    """The port of the first TeleDongle, or ""."""
    from serial.tools import list_ports
    for p in list_ports.comports():
        if p.vid == USB_VENDOR and p.pid in RECEIVERS:
            return p.device
    return ""


def open_port(port: str):
    import serial
    return serial.Serial(port, 9600, timeout=0.2, write_timeout=1)


class Telemetry:
    """Listens in its own thread; finds the receiver again when it is unplugged."""

    def __init__(self, folder: str | Path, settings: dict | None = None):
        self.folder = folder
        self.settings = {**DEFAULTS, **(settings or {})}
        self.lock = threading.Lock()
        self.rockets: dict[int, Rocket] = {}
        self.logs: dict[int, FlightLog] = {}
        self.status = "No TeleDongle connected"
        self.connected = self.sim = False
        self.log_error = ""
        self.changed = threading.Event()
        self.ignited = threading.Event()     # lift-off of the simulated flight
        self.running = False
        self.thread: threading.Thread | None = None

    # ---- control
    def start(self, sim: bool = False, pace: float = 1.0) -> None:
        if self.running and self.sim == sim:
            return
        self.stop()
        self.sim, self.running = sim, True
        self.ignited.clear()
        with self.lock:
            self.rockets = {}
        self.thread = threading.Thread(target=self._simulate if sim else self._listen,
                                       args=(pace,) if sim else (), daemon=True, name="altus")
        self.thread.start()

    def stop(self) -> None:
        self.running = False
        if self.thread is not None:
            self.thread.join(3)
            self.thread = None
        with self.lock:
            for x in self.logs.values():
                x.close()
            self.logs = {}
        self.connected = False

    def ignition(self) -> None:
        """The stand fired. Only the simulated flight uses it."""
        self.ignited.set()

    def set(self, **kw) -> None:
        self.settings.update(kw)
        self.changed.set()

    # ---- data
    def feed(self, line: str, now: float | None = None) -> bool:
        line = line.strip()
        d = parse_line(line)
        if d is None:
            return False
        now = time.monotonic() if now is None else now
        with self.lock:
            r = self.rockets.setdefault(d["serial"], Rocket(d["serial"]))
            again = r.update(d, now)
            try:
                if again and r.serial in self.logs:
                    self.logs.pop(r.serial).close()
                if r.serial not in self.logs:
                    self.logs[r.serial] = FlightLog(self.folder, r.serial, self.sim)
                self.logs[r.serial].write(line, d, r)
                self.log_error = ""
            except OSError as e:                         # the display must go on
                self.log_error = str(e)
        return True

    # ---- the receiver
    def commands(self) -> bytes:
        s = self.settings
        return (f"~\nE 0\nm 0\nc F {round(s['mhz'] * 1000)}\nc T {RATES[s['rate']]}\n"
                "m 20\n").encode()

    def _listen(self) -> None:
        while self.running:
            try:
                port = self.settings["port"] or find_receiver()
                if not port:
                    self.status = "No TeleDongle connected"
                    time.sleep(0.5)
                    continue
                with open_port(port) as ser:
                    self._read(ser, port)
            except Exception as e:                       # unplugged, or used by AltosUI
                self.status = f"Receiver: {e}"
                log.info("receiver: %s", e)
                self.connected = False
                for _ in range(10):
                    if self.running:
                        time.sleep(0.1)
            self.connected = False

    def _read(self, ser, port: str) -> None:
        self.changed.clear()
        ser.write(self.commands())
        self.connected = True
        buf = b""
        while self.running:
            self.status = f"Listening on {self.settings['mhz']:.3f} MHz"
            if self.changed.is_set():
                self.changed.clear()
                if self.settings["port"] not in ("", port):
                    return
                ser.write(self.commands())
            buf += ser.read(max(1, ser.in_waiting))
            *lines, buf = buf.split(b"\n")
            buf = buf[-500:]
            for x in lines:
                self.feed(x.decode("ascii", "replace"))
        ser.write(b"m 0\n")

    # ---- without hardware
    def _simulate(self, pace: float) -> None:
        self.connected = True
        t0 = time.monotonic()
        for t, line in simulated_flight(ignited=self.ignited.is_set):
            self.status = "SIMULATED FLIGHT" + (
                "" if self.ignited.is_set() else ": arm and fire, it lifts off at ignition")
            while self.running and (wait := t0 + t / pace - time.monotonic()) > 0:
                time.sleep(min(wait, 0.1))
            if not self.running:
                return
            self.feed(line)


def simulated_flight(serial: int = 9999, pad: tuple = (28.5721, -80.648), pad_s: float = 8.0,
                     ignited=None):
    """(seconds, line) of a flight to about 630 m. Lift-off is after pad_s, or with
    ignited() once that is true."""
    lift = math.inf
    ignited = ignited or (lambda: t > pad_s - dt / 2)
    rnd = random.Random(1)
    dt, t, h, v, state = 0.1, 0.0, 0.0, 0.0, PAD
    east = north = 0.0
    landed = None
    i = 0
    while landed is None or t < landed + 20:
        if lift == math.inf and ignited():
            lift = t
        burn = lift <= t < lift + 1.8 - dt / 2      # whole steps, whatever the rounding
        if t < lift or state == LANDED:
            a = v = 0.0
        elif state in (DROGUE, MAIN):
            target = -22.0 if state == DROGUE else -6.5
            a = (target - v) * 1.5
        else:
            a = (95.0 if burn else 0.0) - 9.81 - 0.0012 * v * abs(v)
        v += a * dt
        h += v * dt
        if state == PAD and burn:
            state = BOOST
        elif state == BOOST and not burn:
            state = COAST
        elif state == COAST and v <= 0:
            state = DROGUE
        elif state == DROGUE and h < 200:
            state = MAIN
        elif state == MAIN and h <= 0:
            h, state, landed = 0.0, LANDED, t
        if state not in (PAD, LANDED):
            east, north = east + 4.5 * dt, north + 2.2 * dt
        tick = round(t * 100)
        rssi = -52 - 6 * math.log10(1 + math.hypot(h, east, north) / 20) * 3 + rnd.uniform(-2, 2)

        def volt(x, hi, lo):
            return round(x / 3.3 * 4095 * lo / (hi + lo))
        fired_a, fired_m = state >= DROGUE, state >= MAIN
        body = struct.pack("<Bhihhhhhhh", state, 0, 1013250, 2150, round(a * 16), round(v * 16),
                           round(h), volt(4.08, 5.6, 10), volt(0.1 if fired_a else 4.05, 100, 27),
                           volt(0.1 if fired_m else 4.05, 100, 27))
        yield t, make_line(serial, tick, 0x0A, body, rssi)
        if i % 10 == 0:
            lat = pad[0] + north / 111320
            lon = pad[1] + east / (111320 * math.cos(math.radians(pad[0])))
            yield t, make_line(serial, tick, 0x05, struct.pack(
                "<Bhii", 0x30 | 9, round(h) + 3, round(lat * 1e7), round(lon * 1e7)), rssi)
        if i % 50 == 0:
            yield t, make_line(serial, tick, 0x04, struct.pack(
                "<BHBBHHH8s8s", 0x0B, 7, 1, 0, 0, 200, 0, b"SIM", b"1.9"), rssi)
        t, i = t + dt, i + 1
