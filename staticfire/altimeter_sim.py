"""An altimeter that exists only here, to try the Altimeter page and to test it. It answers
the same commands as a TeleMega on its bench, and keeps the same difference between its
working memory and what is written. FakePort stands in for the serial port, with an
optional TeleDongle in between."""
from __future__ import annotations

import math
import struct
import threading
import time

from .altimeter import SETTINGS, beep_value, pyro_text, parse_pyro

MS = {"reserved": 0, "sens": 46372, "off": 43981, "tcs": 29059, "tco": 27842, "tref": 31553,
      "tempsens": 28165, "crc": 1}


def raw_pressure(pa: float) -> tuple[int, int]:
    """Counts of the simulated sensor at 20 °C."""
    d2 = MS["tref"] << 8
    return round((pa * 32768 + (MS["off"] << 17)) * 2 ** 21 / (MS["sens"] << 16)), d2


def record(kind: str, tick: int, body: bytes) -> bytes:
    r = bytearray(kind.encode() + b"\0" + struct.pack("<H", tick & 0xFFFF) + body.ljust(28, b"\0"))
    r[1] = -(0x5A + sum(r)) & 255
    return bytes(r)


def flight_memory(number: int, apogee: float, accel=(-98, 2)) -> bytes:
    """A flight as a TeleMega 6 stores it."""
    out, tick = [], 64000                                # the clock starts again in flight
    out.append(record("F", tick, struct.pack("<Hhi", number, accel[0], 100000)))
    burn, a_up = 2.0, apogee / 11.0
    h = v = t = 0.0
    state, i = 3, 0
    lat, lon = 28.5721, -80.648
    while t < 400:
        a = a_up if t < burn else (-9.81 - 0.0008 * v * abs(v) if state < 6 else
                                   ((-25 if state == 6 else -7) - v) * 1.5)
        v, h = v + a * 0.1, h + v * 0.1
        if t >= burn and state == 3:
            state = 5
            out.append(record("S", tick, struct.pack("<HH", 5, 0)))
        elif t == 0:
            out.append(record("S", tick, struct.pack("<HH", 3, 0)))
        elif state == 5 and v <= 0:
            state = 6
            out.append(record("S", tick, struct.pack("<HH", 6, 0)))
        elif state == 6 and h < 200:
            state = 7
            out.append(record("S", tick, struct.pack("<HH", 7, 0)))
        elif state == 7 and h <= 0:
            out.append(record("S", tick, struct.pack("<HH", 8, 0)))
            break
        p = 101325 * (1 - (h + 110.9) / 44330.77) ** (1 / 0.190263)
        d1, d2 = raw_pressure(p)
        counts = round(accel[0] + (accel[1] - accel[0]) / 2 * -a / 9.80665)
        out.append(record("A", tick, struct.pack("<II18xh", d1, d2, counts)))
        if i % 10 == 0:
            s = 1056 if state < 6 else 20, 1056 if state < 7 else 20
            out.append(record("T", tick, struct.pack("<hhh10hH", 3240, 3240, 6, 0, 0, 0, 0, *s,
                                                     0, 0, 0, 0, 0)))
            out.append(record("G", tick, struct.pack(
                "<iiHBBBBBBB", round((lat + t * 2e-5) * 1e7), round((lon + t * 4e-5) * 1e7),
                max(0, round(h)), 12, 0, 0, 0x39, 26, 12, 20)))
        tick, t, i = tick + 10, t + 0.1, i + 1
    return b"".join(out)


class FakeAltimeter:
    BLOCKS = 2048                                        # of 256 bytes per flight

    def __init__(self, product: str = "TeleMega-v6.0", flights: bool = True):
        self.product = product
        self.saved = {"main_deploy": 250, "apogee_delay": 0, "apogee_lockout": 0, "ignite_mode": 0,
                      "pad_orientation": 0, "pyro_time": 5, "radio_enable": 1, "radio_10mw": 0,
                      "aprs_interval": 0, "aprs_ssid": 11, "aprs_format": 0, "aprs_offset": 0,
                      "flight_log_max": 512, "beep": beep_value(4000), "report_feet": 0,
                      "telemetry_rate": 0, "radio_frequency": 434550, "callsign": "N0CALL",
                      "accel": (-98, 2), "imu": (12, -30, 7),
                      "pyros": [{}, {"h>": 300, "s<": 1600}, {}, {}]}
        self.ram = self.copy(self.saved)
        self.dirty = False
        self.memory = {n: flight_memory(n, h) for n, h in ((1, 420.0), (2, 910.0))} \
            if flights else {}
        self.fired: list[str] = []
        self.reboots = 0
        self.side = "up"                                 # how it is held, for the calibration
        self.key = None                                  # waits for a key press
        self.log: list[str] = []
        self.refuse: set[str] = set()                    # commands it ignores, for the tests

    @staticmethod
    def copy(d):
        return {**d, "pyros": [dict(p) for p in d["pyros"]]}

    def link(self) -> tuple:
        r = self.ram
        return r["radio_frequency"], r["telemetry_rate"], r["callsign"]

    def restart(self) -> None:
        self.ram, self.dirty, self.key = self.copy(self.saved), False, None
        self.reboots += 1

    # ---- commands: a line in, text out
    def handle(self, line: str) -> str:
        if self.key:
            fn, self.key = self.key, None
            return fn()
        self.log.append(line)
        w = line.split()
        if not w:
            return ""
        if line.startswith("c "):
            return self.config(line[2:].strip())
        fn = {"v": self.version, "f": lambda _: "Storage size: 8388608\nStorage erase unit: 65536\n",
              "l": self.list, "d": self.delete, "e": self.dump, "t": self.test, "i": self.ignite,
              "a": self.adc, "B": self.baro, "g": self.gps, "E": lambda _: "",
              "m": lambda _: "Syntax error\n", "~": lambda _: "Syntax error\n",
              "r": self.boot}.get(w[0], lambda _: "Syntax error\n")
        return fn(w[1:])

    def config(self, x: str) -> str:
        c, _, arg = x.partition(" ")
        r = self.ram
        if c == "s":
            return self.show()
        if c == "w":
            if not self.dirty:
                return "Nothing to save\n"
            self.saved, self.dirty = self.copy(r), False
            return "Saved\n"
        if c in self.refuse:
            return "Syntax error\n"
        try:
            if c == "c":
                r["callsign"] = arg[:8]
                if len(arg) > 8:
                    return "Syntax error\n"
            elif c == "P":
                n, _, rest = arg.partition(" ")
                r["pyros"][int(n)] = parse_pyro(rest) if rest.strip() else {}
            elif c == "a":
                v = [int(k) for k in arg.split()]
                if v == [0]:
                    return self.calibrate()
                v = [k - 65536 if k > 32767 else k for k in v]
                if v[0] >= v[1]:
                    return f"Invalid accel: up ({v[0]}) down ({v[1]})\n"
                r["accel"] = tuple(v[:2])
                if len(v) == 5:
                    r["imu"] = tuple(v[2:])
            else:
                s = next(s for s in SETTINGS if s.command == c)
                v = int(arg)
                if s.key == "flight_log_max" and self.memory:
                    return "Storage must be empty before changing log size\n"
                if s.key == "pad_orientation" and v != r["pad_orientation"]:
                    r["accel"] = -r["accel"][1], -r["accel"][0]
                r[s.key] = v
        except (ValueError, StopIteration, IndexError):
            return "Syntax error\n"
        self.dirty = True
        return ""

    def show(self) -> str:
        r = self.ram
        out = ["Config version: 1.27"]
        for s in SETTINGS:
            if s.key in r:
                out.append(f"{s.reply} {r[s.key]}")
        out += [f'Callsign: "{r["callsign"]}"', "Radio cal: 5695485",
                f"Accel cal +1g: {r['accel'][0]} -1g: {r['accel'][1]}",
                "IMU cal along {} across {} through {}".format(*r["imu"]), "Pyro-count: 4"]
        out += [f"Pyro {i:2d}: " + (pyro_text(p).replace(" ", "  ") + " " if p else "<disabled>")
                for i, p in enumerate(r["pyros"])]
        return "\n".join(out + [f"ms5607 {k}: {v}" for k, v in MS.items()]) + "\n"

    def version(self, _) -> str:
        return (f"manufacturer     altusmetrum.org\nproduct          {self.product}\n"
                f"serial-number    9999\ncurrent-flight   {max(self.memory, default=0) + 1}\n"
                "log-format       22\nlog-space\t 8388608\naltitude-32      1\n"
                "software-version 1.9.22\n")

    # ---- memory
    def list(self, _) -> str:
        out = [f"flight {n} start {k * self.BLOCKS:x} end {(k + 1) * self.BLOCKS:x}"
               for k, n in enumerate(sorted(self.memory))]
        return "\n".join(out + ["done"]) + "\n"

    def dump(self, w) -> str:
        n = int(w[0], 16)
        flights = sorted(self.memory)
        k = n // self.BLOCKS
        data = self.memory[flights[k]] if k < len(flights) else b""
        b = data[(n % self.BLOCKS) * 256:][:256].ljust(256, b"\xff")
        return "".join(f"{o:x} " + " ".join(f"{x:02x}" for x in b[o:o + 8]) + "\n"
                       for o in range(0, 256, 8))

    def delete(self, w) -> str:
        if self.memory.pop(int(w[0]), None) is None:
            return f"No such flight: {w[0]}\n"
        return "Erased\n"

    # ---- igniters and sensors
    def test(self, _) -> str:
        names = ["drogue", "main", "0", "1", "2", "3"]
        return "".join(f"Igniter: {n:>6} Status: "
                       f"{'open' if n in self.fired or n in ('2', '3') else 'ready'}\n" for n in names)

    def ignite(self, w) -> str:
        if len(w) != 2 or w[0] != "DoIt" or w[1] not in ("drogue", "main", "0", "1", "2", "3"):
            return "Syntax error\n"
        self.fired.append(w[1])
        return f"ao_pyro_manual {w[1]}\n" if w[1].isdigit() else ""

    def adc(self, _) -> str:
        def s(n):
            return 20 if n in self.fired or n in ("2", "3") else 1056
        return (f"tick: 1234 A: {s('0')} B: {s('1')} C: {s('2')} D: {s('3')} drogue: {s('drogue')} "
                f"main: {s('main')} batt: 3240 pbatt: 3240 temp: 900\n")

    def baro(self, _) -> str:
        p, t = raw_pressure(100500 + 8 * math.sin(time.time()))
        return f"Pressure:    {p} 100500\nTemperature: {t} 2000\nAltitude: 69\n"

    def gps(self, _) -> str:
        return ("Date: 26/12/23\nTime: 12:00:00\nLat/Lon: 285721000 -806480000\nAlt: 3\n"
                "Pdop/Hdop/Vdop: 14 9 11\nGround Speed/Climb Rate/Course: 0 0 0\nFlags: 0x79\n"
                "Sats: 2 12 40 25 38\ndone\n")

    def boot(self, w) -> str:
        if w != ["eboot"]:
            return "Syntax error\n"
        self.restart()
        return ""

    def calibrate(self) -> str:
        got = []

        def step():
            got.append(-97 if self.side == "up" else 3)
            if len(got) == 1:
                self.key = step
                return "\nCalibrating...\nOrient antenna down and press a key..."
            up, down = got
            if up >= down:
                return f"\nCalibrating...\nInvalid accel: up ({up}) down ({down})\n"
            self.ram["accel"], self.ram["imu"], self.dirty = (up, down), (13, -29, 6), True
            return "\nCalibrating...\n"
        self.key = step
        return "Orient antenna up and press a key..."


class FakePort:
    """The serial port of the altimeter, or of a TeleDongle that reaches it by radio."""

    def __init__(self, alt: FakeAltimeter, dongle: bool = False):
        self.alt, self.dongle = alt, dongle
        self.own = {"khz": 434550, "rate": 0, "call": "N0CALL"}
        self.packet = self.closed = self.dead = False
        self.inp, self.out = b"", b""
        self.lock = threading.Lock()

    def write(self, data: bytes) -> int:
        if self.dead:
            raise OSError("device disconnected")
        with self.lock:
            self.inp += data
            while b"\n" in self.inp:
                line, _, self.inp = self.inp.partition(b"\n")
                self.out += self._line(line.decode("ascii")).encode("ascii")
        return len(data)

    def _line(self, x: str) -> str:
        if not self.dongle:
            return self.alt.handle(x)
        if x == "~":
            self.packet = False
            return ""
        if self.packet:
            mine = self.own["khz"], self.own["rate"], self.own["call"]
            return self.alt.handle(x) if mine == self.alt.link() else ""
        if x == "p":
            self.packet = True
        elif x.startswith("c "):
            k, _, v = x[2:].partition(" ")
            if k in ("F", "T"):
                self.own["khz" if k == "F" else "rate"] = int(v)
            elif k == "c":
                self.own["call"] = v
        return ""

    @property
    def in_waiting(self) -> int:
        return len(self.out)

    def read(self, n: int = 1) -> bytes:
        if self.dead:
            raise OSError("device disconnected")
        if not self.out:
            time.sleep(0.002)
        with self.lock:
            r, self.out = self.out[:n], self.out[n:]
        return r

    def reset_input_buffer(self) -> None:
        self.out = b""

    def close(self) -> None:
        self.closed = True

