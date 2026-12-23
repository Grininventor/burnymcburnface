"""Altus Metrum telemetry: packets, a whole simulated flight, the receiver, the Flight tab."""
import csv
import time

import pytest

from staticfire import altus as A

# from https://altusmetrum.org/AltOS/doc/telemetry.html
EXAMPLE = "TELEM 224f01080b05765e00701f1a1bbeb8d7b60b070605140c000600000000000000003fa988"


def wait(cond, s=5):
    end = time.monotonic() + s
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_the_example_of_the_official_document():
    d = A.parse_line(EXAMPLE)
    assert d["serial"] == 335 and d["type"] == 5 and d["tick"] == 2824
    assert d["sats"] == 6 and d["alt_m"] == 94 and d["rssi"] == -42.5
    assert (d["lat"], d["lon"]) == pytest.approx((45.4696816, -122.737645))


def test_damaged_lines_are_refused():
    for i in range(6, len(EXAMPLE)):
        bad = EXAMPLE[:i] + ("0" if EXAMPLE[i] != "0" else "1") + EXAMPLE[i + 1:]
        assert A.parse_line(bad) is None, i
    for x in ("", "TELEM", "TELEM zz", EXAMPLE[:-2], EXAMPLE[6:], "VERSION 1.9", "TELEM " + "00" * 36):
        assert A.parse_line(x) is None
    b = bytearray.fromhex(EXAMPLE[6:])
    b[-2] &= 0x7F                                       # "received with errors", right checksum
    b[-1] = (0x5A + sum(b[1:-1])) & 255
    assert A.parse_line("TELEM " + b.hex()) is None


def test_every_kind_of_altimeter():
    import struct
    tm1 = struct.pack("<Bhhhhhhhhh", 3, 0, 0, 0, 26214, 8738, 0, 160, -32, 120)
    d = A.parse_line(A.make_line(1, 0, 0x01, tm1))
    assert (d["state"], d["accel"], d["speed"], d["height"]) == (3, 10, -2, 120)
    assert d["battery"] == 4.0 and d["apogee_v"] == 4.0 and d["main_v"] == 0
    mega = struct.pack("<Bhh6bihhhhhh", 5, 3200, 0, 0, 0, 0, 0, 66, 0, 0, 0, 0, 0, -160, 1600, 3000)
    d = A.parse_line(A.make_line(1, 0, 0x09, mega))
    assert (d["state"], d["accel"], d["speed"], d["height"]) == (5, -10, 100, 3000)
    assert d["battery"] == pytest.approx(4.02, abs=.01) and d["apogee_v"] == pytest.approx(4.0, abs=.01)
    mini = struct.pack("<Bhhhihhhh", 6, 3200, 1056, 0, 0, 2000, 0, -320, 500)
    d = A.parse_line(A.make_line(1, 0, 0x11, mini))
    assert (d["state"], d["speed"], d["height"], d["temp_c"]) == (6, -20, 500, 20)
    assert (d["battery"], d["apogee_v"], d["main_v"]) == (4.02, 4.0, 0)
    assert set(A.parse_line(A.make_line(1, 0, 0x06, b""))) == {"serial", "tick", "type", "rssi"}


def test_a_whole_flight_is_followed_and_saved(tmp_path):
    t = A.Telemetry(tmp_path)
    states = []
    for s, line in A.simulated_flight():
        assert t.feed(line, now=s)
        r = t.rockets[9999]
        if r.state is not None and r.state not in states:
            states.append(r.state)
    assert states == [A.PAD, A.BOOST, A.COAST, A.DROGUE, A.MAIN, A.LANDED]
    assert r.name() == "SIM · 9999" and 500 < r.max_height < 1000 and 100 < r.max_speed < 200
    d, b = A.distance_bearing(r.pad, r.position())
    assert 250 < d < 350 and 55 < b < 75
    path = t.logs[9999].path
    # the same rocket goes back on the pad: a new flight in new files
    t.feed(next(A.simulated_flight())[1])
    assert r.state == A.PAD and r.max_height is None and r.boost is None
    t.stop()
    rows = list(csv.DictReader(open(path, encoding="utf-8")))
    assert rows[0]["state"] == "PAD" and rows[-1]["state"] == "LANDED" and float(rows[-1]["lat"]) > 28.57
    assert max(float(x["height_m"]) for x in rows) == r.max_height or r.max_height is None
    raw = path.with_suffix(".telem").read_text().splitlines()
    assert len(raw) == sum(1 for _ in A.simulated_flight()) and all(map(A.parse_line, raw))
    assert len(list(tmp_path.glob("*.csv"))) == 2


def test_clock_goes_on_when_the_ticks_start_again():
    r = A.Rocket(1)
    for tick in (65500, 65530, 24, 124):
        r.update({"tick": tick, "serial": 1, "type": 9}, 0)
    assert r.clock == pytest.approx(1.6)


class FakePort:
    def __init__(self):
        self.sent, self.data, self.dead = b"", b"", False
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def write(self, b): self.sent += b
    @property
    def in_waiting(self): return len(self.data)
    def read(self, n):
        if self.dead:
            raise OSError("unplugged")
        out, self.data = self.data[:7], self.data[7:]
        time.sleep(0.001)
        return out


def test_receiver_is_set_up_found_again_and_never_told_anything_else(tmp_path, monkeypatch):
    ports = []
    monkeypatch.setattr(A, "find_receiver", lambda: "fake")
    monkeypatch.setattr(A, "open_port", lambda p: ports.append(FakePort()) or ports[-1])
    t = A.Telemetry(tmp_path)
    t.start()
    try:
        assert wait(lambda: t.connected and ports[0].sent)
        assert ports[0].sent == b"~\nE 0\nm 0\nc F 434550\nc T 0\nm 20\n"
        ports[0].data = ("noise\n" + EXAMPLE + "\r\n").encode()
        assert wait(lambda: 335 in t.rockets)
        t.set(mhz=434.65, rate=9600)
        assert wait(lambda: ports[0].sent.endswith(b"m 0\nc F 434650\nc T 1\nm 20\n"))
        ports[0].dead = True
        assert wait(lambda: len(ports) == 2 and t.connected)
    finally:
        t.stop()
    assert ports[1].sent.endswith(b"m 0\n")


def test_the_simulated_rocket_waits_for_the_ignition(tmp_path):
    t = A.Telemetry(tmp_path)
    t.start(sim=True, pace=100)
    try:
        assert wait(lambda: 9999 in t.rockets and t.rockets[9999].clock > 60)
        r = t.rockets[9999]
        assert r.state == A.PAD and r.boost is None and "arm and fire" in t.status
        t.ignition()
        assert wait(lambda: r.state == A.LANDED) and r.max_height == 634
        assert t.status == "SIMULATED FLIGHT"
        t.stop()
        t.start(sim=True, pace=100)                     # the next one waits again
        assert wait(lambda: 9999 in t.rockets and t.rockets[9999].clock > 20)
        assert t.rockets[9999].state == A.PAD
    finally:
        t.stop()
