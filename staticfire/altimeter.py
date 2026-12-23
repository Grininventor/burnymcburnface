"""Set up and read Altus Metrum altimeters, over their USB cable or by radio through a
TeleDongle: settings, pyro channels, calibration, igniter test, live values and the
flights in their memory.

Written from the behaviour of the altimeters' text commands; no AltOS code is used.
A setting that is changed only sits in the altimeter's working memory until "c w" writes
it. So a change is sent, read back and compared first, and only written when every value
came back as wanted. Firmware can't be flashed from here.
"""
from __future__ import annotations

import csv
import json
import math
import re
import struct
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .altus import RATES, RECEIVERS, STATES, USB_VENDOR

GRAVITY = 9.80665


class AltimeterError(Exception):
    """Said to the user as it is."""


class Cancelled(AltimeterError):
    pass


# ------------------------------------------------------------------ settings

@dataclass(frozen=True)
class Setting:
    key: str
    reply: str             # how the altimeter names it in "c s"
    command: str
    lo: int = 0
    hi: int = 65535


SETTINGS = [
    Setting("main_deploy", "Main deploy:", "m", 1, 32767),
    Setting("apogee_delay", "Apogee delay:", "d", 0, 255),
    Setting("apogee_lockout", "Apogee lockout:", "L"),
    Setting("ignite_mode", "Ignite mode:", "i", 0, 3),
    Setting("pad_orientation", "Pad orientation:", "o", 0, 1),
    Setting("pyro_time", "Pyro time:", "I", 1, 65535),            # 1/100 s
    Setting("radio_enable", "Radio enable:", "e", 0, 1),
    Setting("radio_10mw", "Radio 10mw limit:", "p", 0, 1),
    Setting("aprs_interval", "APRS interval:", "A"),
    Setting("aprs_ssid", "APRS SSID:", "S", 0, 15),
    Setting("aprs_format", "APRS format:", "C", 0, 1),
    Setting("aprs_offset", "APRS offset:", "O", 0, 255),
    Setting("flight_log_max", "Max flight log:", "l", 1, 65535),  # kB
    Setting("beep", "Beeper setting:", "b", 0, 255),
    Setting("report_feet", "Report in feet:", "u", 0, 1),
    Setting("gps_receiver", "GPS receiver:", "g", 0, 1),
    # these change the radio link itself, so they go last
    Setting("telemetry_rate", "Telemetry rate:", "T", 0, 2),
    Setting("radio_frequency", "Frequency:", "F", 100000, 999999),   # kHz
]
BY_KEY = {s.key: s for s in SETTINGS}
READ_ONLY = {"radio_calibration": "Radio cal:", "storage_size": "Storage size:",
             "storage_erase_unit": "Storage erase unit:", "log_fixed": "Log fixed:"}
VERSION = {"serial-number": "serial", "current-flight": "flight", "log-format": "log_format",
           "log-space": "log_space", "altitude-32": "altitude_32"}
IGNITE_MODES = ["Dual deploy", "Redundant apogee", "Redundant main", "Separation and apogee"]
MS5607 = ("reserved", "sens", "off", "tcs", "tco", "tref", "tempsens", "crc")


def beep_hz(value: int) -> int:
    return 4000 if value == 0 else round(375000 / value)


def beep_value(hz: float) -> int:
    return max(1, min(255, round(375000 / hz)))


# ------------------------------------------------------------------ pyro channels

@dataclass(frozen=True)
class Condition:
    token: str
    name: str
    unit: str = ""
    scale: float = 1.0
    lo: float = -32768
    hi: float = 32767
    value: bool = True


CONDITIONS = [
    Condition("a<", "Vertical acceleration below", "m/s²", 16, -2048, 2047),
    Condition("a>", "Vertical acceleration above", "m/s²", 16, -2048, 2047),
    Condition("s<", "Ascent speed below", "m/s", 16, -2048, 2047),
    Condition("s>", "Ascent speed above", "m/s", 16, -2048, 2047),
    Condition("h<", "Height above the pad below", "m"),
    Condition("h>", "Height above the pad above", "m"),
    Condition("o<", "Tilt from vertical below", "°", 1, 0, 180),
    Condition("o>", "Tilt from vertical above", "°", 1, 0, 180),
    Condition("t<", "Time since launch below", "s", 100, 0, 20000000),
    Condition("t>", "Time since launch above", "s", 100, 0, 20000000),
    Condition("A", "Ascending", value=False),
    Condition("D", "Descending", value=False),
    Condition("m", "After motor number", lo=0, hi=255),
    Condition("d", "Delay after the other conditions", "s", 100, 0, 20000000),
    Condition("f<", "Flight state before", "state", lo=0, hi=9),
    Condition("f>=", "Flight state from", "state", lo=0, hi=9),
]
BY_TOKEN = {c.token: c for c in CONDITIONS}


def parse_pyro(text: str) -> dict:
    """"h< 200 A" as {"h<": 200, "A": None}: the altimeter's own whole numbers."""
    words, out = text.split(), {}
    if words == ["<disabled>"]:
        return out
    while words:
        c = BY_TOKEN.get(words.pop(0))
        if c is None or (c.value and not words):
            raise ValueError(text)
        out[c.token] = int(words.pop(0)) if c.value else None
    return out


def pyro_text(p: dict) -> str:
    return " ".join(c.token + (f" {p[c.token]}" if c.value else "")
                    for c in CONDITIONS if c.token in p)


def check_pyro(p: dict, minor: int | None) -> None:
    for token, v in p.items():
        c = BY_TOKEN[token]
        if not c.value:
            continue
        lo, hi = c.lo * c.scale, c.hi * c.scale
        if token in ("t<", "t>", "d") and minor is not None and minor <= 24:
            hi = 32767                               # older firmware: 16 bits
        if not lo <= v <= hi:
            raise AltimeterError(f"{c.name}: must be from {lo / c.scale:g} to {hi / c.scale:g} "
                                 f"{c.unit}".rstrip())
    for a, b, what in (("a>", "a<", "acceleration"), ("s>", "s<", "speed"),
                       ("h>", "h<", "height"), ("o>", "o<", "tilt"), ("t>", "t<", "time"),
                       ("f>=", "f<", "flight state")):
        if a in p and b in p and p[a] >= p[b]:
            raise AltimeterError(f"The {what} limits contradict each other: this channel would "
                                 "never fire")
    if p and set(p) <= {"d"}:
        raise AltimeterError("A delay needs another condition")


# ------------------------------------------------------------------ what it answers

@dataclass
class Config:
    product: str = ""
    version: str = ""
    config_version: tuple = ()
    values: dict = field(default_factory=dict)         # numbers, by the names above
    callsign: str | None = None
    accel: tuple | None = None                         # counts at +1 g, -1 g
    imu: tuple | None = None
    tracker: tuple | None = None                       # motion m, interval s
    pyros: list | None = None
    ms5607: dict = field(default_factory=dict)
    flights: list = field(default_factory=list)        # (number, first block, end block)

    def get(self, key, default=None):
        return self.values.get(key, default)

    def name(self) -> str:
        return f"{self.product} · {self.get('serial', '?')}"

    def log_space_kb(self) -> int:
        if "log_space" in self.values:
            return self.values["log_space"] // 1024
        size = self.get("storage_size", 0)
        if not self.product.startswith(("TeleMega", "TeleMetrum-v2", "TeleMetrum-v3",
                                        "EasyMega")):
            size -= self.get("storage_erase_unit", 0)     # one block holds the settings
        return max(0, size) // 1024

    def log_size_free(self) -> bool:
        """Can the size of a flight log be changed now?"""
        return ("flight_log_max" in self.values and not self.flights
                and "log_fixed" not in self.values and self.log_space_kb() > 0
                and self.get("log_format") != 2)

    def parse(self, line: str) -> None:
        line = line.strip()
        word, _, rest = line.partition(" ")
        rest = rest.strip()
        first = (line.partition("\t")[0].split() or [""])[0]
        try:
            if word == "product":
                self.product = rest.strip('"')
            elif word == "software-version":
                self.version = rest.strip('"')
            elif first in VERSION:
                self.values[VERSION[first]] = int(line[len(first):].split()[0])
            elif word == "ms5607" and ":" in rest:
                k, _, v = rest.partition(":")
                if k in MS5607:
                    self.ms5607[k] = int(v)
            elif line.startswith("Config version:"):
                self.config_version = tuple(int(x) for x in line.split()[2].split("."))
            elif line.startswith("Callsign:"):
                self.callsign = line[9:].strip().strip('"')
            elif line.startswith("Accel cal"):
                w = line.split()
                self.accel = int(w[3]), int(w[5])
            elif line.startswith("IMU cal along"):
                w = line.split()
                self.imu = int(w[3]), int(w[5]), int(w[7])
            elif line.startswith("Tracker setting:"):
                a, b = line[16:].split()[:2]
                self.tracker = int(a), int(b)
            elif line.startswith("Pyro-count:"):
                self.pyros = []
            elif self.pyros is not None and (m := re.match(r"Pyro +(\d+): *(.*)", line)):
                if int(m[1]) == len(self.pyros):
                    self.pyros.append(parse_pyro(m[2]))
            elif word == "flight" and " start " in line and " end " in line:
                w = line.split()
                if int(w[1]):
                    self.flights.append((int(w[1]), int(w[3], 16), int(w[5], 16)))
            else:
                for name, reply in (*((s.key, s.reply) for s in SETTINGS), *READ_ONLY.items()):
                    if line.startswith(reply):
                        self.values[name] = int(line[len(reply):].split()[0])
                        break
        except (ValueError, IndexError):
            raise AltimeterError(f"The altimeter sent something this app can't read: {line}. "
                                 "Nothing was changed.") from None


# ------------------------------------------------------------------ voltages

def _adc(raw, hi, lo, full=4095):
    return 3.3 * raw / full * (hi + lo) / lo


def voltage(cfg: Config, raw: int, battery: bool) -> float | None:
    """Volts of a battery or igniter reading; None for a board this isn't known for."""
    p = cfg.product
    if p.startswith(("TeleMetrum-v1", "TeleMini-v1")):
        return raw / 32767 * (5 if battery else 15)
    if p.startswith(("TeleMetrum", "TeleMega", "EasyMega", "TeleMini-v3", "EasyTimer-v1")):
        if battery:
            return _adc(raw, 5.6, 10)
        return _adc(raw, 100, 12 if p.startswith("TeleMega-v7") else 27)
    if p.startswith("EasyMini-v2"):
        return _adc(raw, 100, 27)
    if p.startswith("TeleMini-v2"):
        return _adc(raw, 100, 27, 32767)
    if p.startswith("EasyMini"):                       # v1 and v3
        n = cfg.get("serial", 10000) if p.startswith("EasyMini-v1") else 10000
        supply = 3.0 if n < 1000 else 3.3
        return raw / 32767 * supply * 127 / 27 + (0.15 if n < 1665 else 0)
    return None


def pressure_temp(cal: dict, raw_p: int, raw_t: int) -> tuple[float, float]:
    """Pa and °C from the raw counts of the MS5607 (its data sheet)."""
    dt = raw_t - (cal["tref"] << 8)
    t = 2000 + (dt * cal["tempsens"] >> 23)
    off = (cal["off"] << 17) + (cal["tco"] * dt >> 6)
    sens = (cal["sens"] << 16) + (cal["tcs"] * dt >> 7)
    if t < 2000:
        t2, m = dt * dt >> 31, (t - 2000) ** 2
        off2, sens2 = 61 * m >> 4, 2 * m
        if t < -1500:
            off2, sens2 = off2 + 15 * (t + 1500) ** 2, sens2 + 8 * (t + 1500) ** 2
        t, off, sens = t - t2, off - off2, sens - sens2
    return float(((raw_p * sens >> 21) - off) >> 15), t / 100


def altitude(pa: float) -> float:
    """Metres in the standard atmosphere."""
    pa = max(pa, 1.0)
    if pa > 22632.06:
        return 44330.77 * (1 - (pa / 101325) ** 0.190263)
    if pa > 5474.89:
        return 11000 + 6341.62 * math.log(22632.06 / pa)
    return 20000 + 216650 * ((5474.89 / pa) ** (1 / 34.1632) - 1)


# ------------------------------------------------------------------ the connection

def find_devices() -> list[dict]:
    """What of Altus Metrum is plugged in: port, name, and whether it is a receiver."""
    from serial.tools import list_ports
    names = {0x0B: "TeleMetrum", 0x0D: "EasyTimer", 0x23: "TeleMega", 0x25: "TeleGPS",
             0x26: "EasyMini", 0x27: "TeleMini", 0x28: "EasyMega", 0x2C: "EasyMotor"}
    out = []
    for p in list_ports.comports():
        if p.vid == USB_VENDOR:
            radio = p.pid in RECEIVERS
            name = RECEIVERS.get(p.pid) or p.product or names.get(p.pid, "Altimeter")
            if p.serial_number:
                name += f" · {p.serial_number}"
            out.append({"port": p.device, "name": name, "remote": radio})
    return out


class Link:
    """Text commands and answers. With remote, through a TeleDongle that passes them on by
    radio to an altimeter in idle mode."""

    def __init__(self, ser, remote: dict | None = None, stop: threading.Event | None = None):
        self.ser, self.remote = ser, dict(remote) if remote else None    # khz, rate, callsign
        self.stop = stop or threading.Event()
        self.buf = b""
        self.wait_s = 5.0 if not remote else {0: 15.0, 1: 20.0, 2: 40.0}[remote["rate"]]
        self.quiet_s = 0.1 if not remote else {0: 0.5, 1: 1.0, 2: 2.0}[remote["rate"]]
        self.settle_s = 3.0                              # the longest silence while it calibrates
        self.send("~\nE 0\nm 0")
        self.flush(0.1)
        if self.remote:
            self._remote_on()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        try:
            if self.remote:
                self._remote_off()
        except Exception:                                # unplugged meanwhile
            pass
        self.ser.close()

    def _remote_on(self) -> None:
        r = self.remote
        self.send(f"c F {r['khz']}\nc T {r['rate']}\nc c {r['callsign']}\np\nE 0")
        self.flush()

    def _remote_off(self) -> None:
        self.flush()
        self.send("~")

    def retune(self, **kw) -> None:
        """The altimeter's radio settings were just changed: the receiver follows."""
        if self.remote and any(self.remote[k] != v for k, v in kw.items()):
            self._remote_off()
            self.remote.update(kw)
            self._remote_on()

    def send(self, text: str) -> None:
        self.ser.write((text + "\n").encode("ascii"))

    def flush(self, quiet: float | None = None) -> None:
        """Forget what was received until nothing more comes."""
        quiet, end = quiet or self.quiet_s, time.monotonic() + 10
        t = time.monotonic()
        while time.monotonic() - t < quiet and time.monotonic() < end:
            if self.ser.read(max(1, self.ser.in_waiting)):
                t = time.monotonic()
        self.buf = b""

    def line(self, wait: float | None = None, until: bytes | None = None) -> str:
        """The next line. With until, also a text that ends no line (a prompt)."""
        end = time.monotonic() + (wait or self.wait_s)
        while True:
            if until and until in self.buf:
                out, self.buf = self.buf, b""
                return out.decode("ascii", "replace")
            head, sep, rest = self.buf.partition(b"\n")
            if sep:
                self.buf = rest
                if head.strip():
                    return head.decode("ascii", "replace").strip().removeprefix("> ")
                continue
            if self.stop.is_set():
                raise Cancelled("Cancelled")
            if time.monotonic() > end:
                raise AltimeterError(
                    "No answer by radio. The altimeter must be on, in idle mode, and use the same "
                    "frequency, data rate and callsign." if self.remote else
                    "No answer. The altimeter must be in idle mode: switch it on lying flat.")
            self.buf += self.ser.read(max(1, self.ser.in_waiting))

    def ask(self, text: str, last: str) -> list[str]:
        """Send, and return the lines up to the one that starts with last."""
        self.send(text)
        out = []
        while True:
            x = self.line()
            out.append(x)
            if x.startswith(last):
                return out


def read(link: Link, flights: bool = True) -> Config:
    """Everything the altimeter says about itself."""
    c = Config()
    for x in link.ask("c s\nf\nv", "software-version"):
        if "altos-loader" in x:
            raise AltimeterError("The altimeter is in its boot loader. Switch it off and on again.")
        c.parse(x)
    if not c.product:
        raise AltimeterError("This device didn't say what it is")
    if flights and c.get("log_format", 0) not in (0, 127):
        for x in link.ask("l", "done"):
            c.parse(x)
    return c


# ------------------------------------------------------------------ changing it

def changes(old: Config, new: dict) -> dict:
    """The part of new that differs. new holds values by name, and callsign, tracker, pyros."""
    out = {}
    for k, v in new.items():
        now = getattr(old, k) if k in ("callsign", "tracker", "pyros") else old.values.get(k)
        if now is None:
            raise AltimeterError(f"This altimeter has no setting {k}")
        if v != now:
            out[k] = v
    return out


def check(old: Config, new: dict) -> None:
    for k, v in new.items():
        if k == "callsign":
            if not 1 <= len(v) <= 8 or not re.fullmatch(r"[!-~]+", v) or '"' in v:
                raise AltimeterError("Callsign: 1 to 8 letters, digits or signs, no spaces")
        elif k == "pyros":
            if len(v) != len(old.pyros):
                raise AltimeterError("Wrong number of pyro channels")
            for p in v:
                check_pyro(p, old.config_version[1] if len(old.config_version) > 1 else None)
        elif k == "tracker":
            if not (0 <= v[0] <= 65535 and 1 <= v[1] <= 255):
                raise AltimeterError("Tracker: the interval must be from 1 to 255 s")
        else:
            s = BY_KEY[k]
            if isinstance(v, bool) or not isinstance(v, int) or not s.lo <= v <= s.hi:
                raise AltimeterError(f"{s.reply} must be from {s.lo} to {s.hi}")
            if k == "flight_log_max" and (not old.log_size_free() or v > old.log_space_kb()):
                raise AltimeterError(f"Flight log size: at most {old.log_space_kb()} kB, and the "
                                     "memory must be empty")


def _command(k: str, v) -> str:
    if k == "callsign":
        return f"c c {v}"
    if k == "tracker":
        return f"c t {v[0]} {v[1]}"
    if k == "pyros":
        return "\n".join(f"c P {i} {pyro_text(p)}".rstrip() for i, p in enumerate(v))
    return f"c {BY_KEY[k].command} {v}"


def _send_changes(link: Link, new: dict) -> None:
    order = ["callsign", "telemetry_rate", "radio_frequency"]
    for k in sorted(new, key=lambda k: order.index(k) if k in order else -1):
        link.send(_command(k, new[k]))
        if link.remote and k in order:
            time.sleep(link.quiet_s)
            link.retune(**{{"callsign": "callsign", "telemetry_rate": "rate",
                            "radio_frequency": "khz"}[k]: new[k]})


def _same(c: Config, new: dict) -> list:
    return [k for k in changes(c, new)]


def save(link: Link, old: Config, new: dict) -> Config:
    """Send what changed, read it back, and write it only if all of it is right."""
    new = changes(old, new)
    if not new:
        return old
    check(old, new)
    now = read(link, flights=False)
    if now.get("serial") != old.get("serial") or now.product != old.product:
        raise AltimeterError("Another altimeter is connected now. Read it again first.")
    if (now.values, now.callsign, now.pyros, now.tracker) != (
            {k: v for k, v in old.values.items()}, old.callsign, old.pyros, old.tracker):
        raise AltimeterError("Its settings changed since they were read. Read it again first.")
    old_values = {k: getattr(old, k) if k in ("callsign", "tracker", "pyros") else old.get(k)
                  for k in new}
    try:
        _send_changes(link, new)
        bad = _same(read(link, flights=False), new)
    except AltimeterError as e:
        raise AltimeterError(f"{e} Nothing was written. Switch the altimeter off and on, then "
                             "read it again.") from None
    if bad:
        _send_changes(link, old_values)                  # only in its working memory
        raise AltimeterError("The altimeter did not accept: " + ", ".join(
            BY_KEY[k].reply.rstrip(":") if k in BY_KEY else k for k in bad)
            + ". Nothing was written.")
    write(link)
    after = read(link)
    if _same(after, new):
        raise AltimeterError("The settings read back after writing are not the ones sent. Check "
                             "them before you fly.")
    return after


def write(link: Link) -> None:
    link.send("c w")
    while True:
        x = link.line()
        if x.startswith("Saved"):
            return
        if x.startswith("Nothing to save"):
            raise AltimeterError("The altimeter had nothing to write")


def reboot(link: Link) -> None:
    link.send("r eboot")
    time.sleep(0.3 if not link.remote else 1.0)


def erase(link: Link, flight: int) -> None:
    link.send(f"d {flight}")
    while True:
        x = link.line(60)                                # a big log takes a while
        if x.startswith("Erased"):
            return
        if x.startswith(("Failed", "No such")) or "Syntax" in x:
            raise AltimeterError(f"Flight {abs(flight)} was not erased: {x}")


def calibrate(link: Link, cfg: Config, turn, accept) -> Config:
    """Accelerometer. turn("up") and turn("down") return True once the altimeter stands
    still that way. accept(before, after) decides whether the result is written."""
    if cfg.accel is None or "pad_orientation" not in cfg.values:
        raise AltimeterError("This altimeter has no accelerometer to calibrate")
    side = cfg.get("pad_orientation")
    prompt, waiting, kept = b"press a key...", False, False

    def until_prompt():
        while "press a key" not in (x := link.line(20, prompt)):
            if "Invalid" in x or "Syntax" in x:
                raise AltimeterError(f"Calibration failed: {x}")
    try:
        if side:
            link.send("c o 0")
        link.send("c a 0")
        waiting = True
        until_prompt()
        if not turn("up"):
            raise Cancelled("Cancelled. The calibration was not changed.")
        link.send("")
        until_prompt()
        if not turn("down"):
            raise Cancelled("Cancelled. The calibration was not changed.")
        link.send("\nv")
        waiting = False
        while not (x := link.line(20)).startswith("software-version"):
            if "Invalid" in x:
                raise AltimeterError("Calibration failed: it was not turned over between the two "
                                     f"steps ({x})")
        if side:
            link.send(f"c o {side}")
        new = read(link)
        if not accept(cfg.accel, new.accel):
            raise Cancelled("The calibration was not changed.")
        write(link)
        kept = True
        return read(link)
    finally:
        if not kept:                                     # nothing written: put it back
            link.stop = threading.Event()                # also when it was cancelled
            try:
                if waiting:
                    link.send("\n")                      # answer both prompts
                    time.sleep(0.2)
                    link.flush(link.settle_s)
                link.send(f"c o {side}")
                a = [x & 0xFFFF for x in cfg.accel] + list(cfg.imu or ())
                link.send("c a " + " ".join(map(str, a)))
                link.flush()
            except Exception:                            # unplugged: a restart undoes it
                pass


# ------------------------------------------------------------------ igniters

def igniters(link: Link, cfg: Config) -> dict[str, str]:
    """"drogue", "main", "0"…: "ready", "open", "active" or "unknown"."""
    n = len(cfg.pyros or ())
    if not n and "ignite_mode" not in cfg.values:
        return {}
    last, out = str(n - 1) if n else "main", {}
    link.send("t")
    while last not in out:
        w = link.line().split()
        if len(w) >= 4 and w[0] == "Igniter:" and w[2] == "Status:":
            out[w[1]] = w[3]
    return out


def fire(link: Link, name: str) -> None:
    """Ground test: fires an igniter now."""
    if name not in ("drogue", "main") and not (name.isdigit() and int(name) < 10):
        raise AltimeterError("No such igniter")
    link.send(f"i DoIt {name}")
    time.sleep(0.2)


# ------------------------------------------------------------------ live values

def idle_values(link: Link, cfg: Config) -> dict:
    """What it measures now, in idle mode."""
    out: dict = {}
    link.send("a")
    while not (x := link.line()).startswith("tick:"):
        pass
    w = x.split()
    raw = {k.rstrip(":"): int(v) for k, v in zip(w, w[1:])
           if k.endswith(":") and re.fullmatch(r"-?\d+", v)}
    for key, names, batt in (("battery", ("batt",), True), ("apogee_v", ("drogue", "apogee"), False),
                             ("main_v", ("main",), False), ("A_v", ("A",), False),
                             ("B_v", ("B",), False), ("C_v", ("C",), False),
                             ("D_v", ("D",), False)):
        n = next((n for n in names if n in raw), None)
        v = voltage(cfg, raw[n], batt) if n else None
        if v is not None:
            out[key] = v
    if set(MS5607) <= set(cfg.ms5607):
        got = {}
        for x in link.ask("B", "Altitude:"):
            k, _, v = x.partition(":")
            if k in ("Pressure", "Temperature"):
                got[k] = int(v.split()[0])
        if len(got) == 2:
            out["pa"], out["temp_c"] = pressure_temp(cfg.ms5607, got["Pressure"],
                                                     got["Temperature"])
            out["asl_m"] = altitude(out["pa"])
    if cfg.product.startswith(("TeleMetrum", "TeleMega", "TeleGPS")):
        for x in link.ask("g", "done"):
            w = x.split()
            if x.startswith("Flags:"):
                f = int(w[1], 16)
                out["sats"], out["fix"] = f & 15, bool(f & 16)
            elif x.startswith("Lat/Lon:"):
                out["lat"], out["lon"] = int(w[1]) / 1e7, int(w[2]) / 1e7
            elif x.startswith("Alt:"):
                out["alt_m"] = int(w[1])
    return out


# ------------------------------------------------------------------ flights in its memory

def _block(link: Link, n: int) -> bytes:
    for _ in range(3):
        link.send(f"e {n:x}")
        try:
            out = b""
            for off in range(0, 256, 8):
                w = [int(x, 16) for x in link.line().split()]
                if len(w) != 9 or w[0] != off:
                    raise ValueError
                out += bytes(w[1:])
            return out
        except ValueError:                               # a damaged line: ask again
            link.flush()
    raise AltimeterError(f"Block {n:x} could not be read. Nothing was erased; try again.")


def download(link: Link, start: int, end: int, progress=lambda done, total: None) -> bytes:
    """The written part of a flight's memory."""
    lo, hi, cache = start, end - 1, {}
    while lo <= hi:                                      # where the empty part starts
        mid = (lo + hi) // 2
        cache[mid] = _block(link, mid)
        lo, hi = (mid + 1, hi) if cache[mid].strip(b"\xff") else (lo, mid - 1)
    out = []
    for n in range(start, lo):
        progress(n - start, lo - start)
        out.append(cache.get(n) or _block(link, n))
    progress(1, 1)
    return b"".join(out)


MINI, METRUM = (6, 8, 12, 14), (7,)
MEGA = (5, 10, 15, 16, 19, 21, 22, 24, 25)


def eeprom_text(cfg: Config, data: bytes, flight: int) -> str:
    """The .eeprom file AltosUI also reads: the settings as JSON, then the bytes in hex."""
    v = cfg.values
    d = {"manufacturer": "altusmetrum.org", "product": cfg.product, "version": cfg.version,
         **{k: v[k] for k in ("serial", "log_format", "log_space", "altitude_32", "main_deploy",
                              "apogee_delay", "apogee_lockout", "radio_frequency",
                              "radio_calibration", "radio_enable", "telemetry_rate",
                              "pad_orientation", "flight_log_max", "ignite_mode", "aprs_interval",
                              "aprs_ssid", "aprs_format", "aprs_offset", "beep", "radio_10mw",
                              "storage_size", "storage_erase_unit") if k in v}, "flight": flight}
    if cfg.config_version:
        d["config_major"], d["config_minor"] = cfg.config_version[:2]
    if cfg.callsign is not None:
        d["callsign"] = cfg.callsign
    if cfg.accel:
        d["accel_cal_plus"], d["accel_cal_minus"] = cfg.accel
    if cfg.imu:
        d["accel_zero_along"], d["accel_zero_across"], d["accel_zero_through"] = cfg.imu
    if cfg.ms5607:
        d["ms5607"] = cfg.ms5607
    rows = "\n".join(" ".join(f"{b:02x}" for b in data[i:i + 32]) for i in range(0, len(data), 32))
    return json.dumps(d, indent=1) + "\n" + rows + "\n"


def open_eeprom(path: str | Path) -> tuple[Config, bytes]:
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    try:
        d, end = json.JSONDecoder().raw_decode(text)
        data = bytes.fromhex(text[end:])
        c = Config(product=str(d.get("product") or ""), version=str(d.get("version") or ""),
                   callsign=d.get("callsign"))
        c.values = {k: x for k, x in d.items() if isinstance(x, int) and x != 0x7FFFFFFF}
        if "accel_cal_plus" in c.values and "accel_cal_minus" in c.values:
            c.accel = c.values["accel_cal_plus"], c.values["accel_cal_minus"]
        c.ms5607 = {k: x for k, x in (d.get("ms5607") or {}).items() if k in MS5607}
    except (ValueError, AttributeError):
        raise AltimeterError(f"{Path(path).name} is not a flight file this app can read") from None
    return c, data


def decode(cfg: Config, data: bytes) -> tuple[list[dict], int]:
    """Rows of a flight, and how many damaged records were left out."""
    fmt = cfg.get("log_format")
    if fmt not in (*MINI, *METRUM, *MEGA):
        raise AltimeterError("The app can't show the flights of this altimeter. The .eeprom file "
                             "can be opened in AltosUI.")
    size, bad, recs = 32 if fmt in MEGA else 16, 0, []
    wide = last = None
    for i in range(0, len(data) - size + 1, size):
        r = data[i:i + size]
        if r.strip(b"\xff") == b"":
            continue
        if (0x5A + sum(r)) & 255:
            bad += 1
            continue
        tick = r[2] | r[3] << 8
        if wide is None:
            wide = tick
        else:                                            # nearest to the previous one
            wide += (tick - last + 0x8000 & 0xFFFF) - 0x8000
        last = tick
        recs.append((wide, chr(r[0]), r))
    head = next(((t, r) for t, k, r in recs if k == "F"), None)
    if head is None:
        raise AltimeterError("This flight has no start record")
    t0, f = head
    ground = struct.unpack_from("<i", f, 8)[0]
    ga = struct.unpack_from("<h", f, 6)[0]
    base = altitude(ground)
    cal = cfg.ms5607 if set(MS5607) <= set(cfg.ms5607) else None
    per_g = (cfg.accel[1] - cfg.accel[0]) / 2 if cfg.accel and fmt not in MINI else 0
    rows, now = [], {"state": None}

    def volts(raw_batt, raw_a, raw_m):
        for k, x, b in (("battery", raw_batt, True), ("apogee_v", raw_a, False),
                        ("main_v", raw_m, False)):
            v = voltage(cfg, x, b)
            if v is not None:
                now[k] = v
    for t, k, r in sorted(recs, key=lambda x: x[0]):
        if k == "S":
            now["state"] = struct.unpack_from("<H", r, 4)[0]
            continue
        if k == "T" and fmt in METRUM:
            volts(*struct.unpack_from("<hhh", r, 4))
            continue
        if k == "T" and fmt in MEGA:
            s = struct.unpack_from("<10h", r, 10)
            volts(struct.unpack_from("<h", r, 4)[0], s[4], s[5])
            continue
        if (k == "P" and fmt in METRUM) or (k == "G" and fmt in MEGA):
            lat, lon, alt = struct.unpack_from("<iiH", r, 4)
            if k == "G" and not r[17] & 16:
                continue
            if lat or lon:
                now.update(lat=lat / 1e7, lon=lon / 1e7, gps_alt_m=alt)
            continue
        if k != "A" or cal is None:
            continue
        if fmt in MINI:
            p, temp = int.from_bytes(r[4:7], "little"), int.from_bytes(r[7:10], "little")
            a, m, b = struct.unpack_from("<hhh", r, 10)
            volts(b, a, m)
        else:
            p, temp = struct.unpack_from("<II", r, 4)
            if per_g:
                x = struct.unpack_from("<h", r, 12 if fmt in METRUM else 30)[0]
                now["accel"] = (ga - x) / per_g * GRAVITY
        pa, now["temp_c"] = pressure_temp(cal, p, temp)
        rows.append({**now, "t": (t - t0) / 100, "pa": pa, "height": altitude(pa) - base})
    return rows, bad


LOG_COLUMNS = [("t", "time_s"), ("state", "state"), ("height", "height_m"), ("accel", "accel_m_s2"),
               ("pa", "pressure_pa"), ("temp_c", "temperature_c"), ("battery", "battery_v"),
               ("apogee_v", "apogee_v"), ("main_v", "main_v"), ("lat", "lat"), ("lon", "lon"),
               ("gps_alt_m", "gps_alt_m")]


def write_csv(path: Path, rows: list[dict]) -> None:
    def show(k, v):
        if v is None:
            return ""
        if k == "state":
            return STATES[v] if v < len(STATES) else v
        return round(v, 7 if k in ("lat", "lon") else 3) if isinstance(v, float) else v
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([n for _, n in LOG_COLUMNS])
        w.writerows([show(k, r.get(k)) for k, _ in LOG_COLUMNS] for r in rows)


def save_flight(folder: str | Path, cfg: Config, flight: int, data: bytes) -> dict:
    """Writes the .eeprom, and the .csv if the format is known. Never over another file."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    base = name = f"onboard_{cfg.get('serial', 0)}_flight{abs(flight)}"
    text, n = eeprom_text(cfg, data, abs(flight)), 1
    while (p := folder / f"{name}.eeprom").exists() and p.read_text(encoding="utf-8") != text:
        n += 1
        name = f"{base}_{n}"
    p.write_text(text, encoding="utf-8")
    out = {"path": p, "rows": [], "bad": 0, "note": ""}
    try:
        out["rows"], out["bad"] = decode(cfg, data)
        write_csv(p.with_suffix(".csv"), out["rows"])
    except AltimeterError as e:
        out["note"] = str(e)
    return out


# ------------------------------------------------------------------ searching for a rocket

def scan(ser, mhz: list[float], rates: list[int], heard, stop: threading.Event,
         progress=lambda text: None, dwell: float = 1.2) -> None:
    """Listen on each frequency and data rate; heard(mhz, baud, packet) for each packet."""
    from .altus import parse_line
    ser.write(b"~\nE 0\nm 0\n")
    try:
        for baud in rates:
            for f in mhz:
                if stop.is_set():
                    return
                progress(f"{f:.3f} MHz, {baud} baud")
                ser.write(f"m 0\nc F {round(f * 1000)}\nc T {RATES[baud]}\n".encode())
                time.sleep(0.05)
                ser.reset_input_buffer()             # of the frequency before
                ser.write(b"m 20\n")
                end, buf = time.monotonic() + dwell, b""
                while time.monotonic() < end and not stop.is_set():
                    buf += ser.read(max(1, ser.in_waiting))
                    *lines, buf = buf.split(b"\n")
                    for x in lines:
                        d = parse_line(x.decode("ascii", "replace"))
                        if d:
                            heard(f, baud, d)
    finally:
        ser.write(b"m 0\n")
