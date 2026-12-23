"""Altus Metrum altimeters: settings, pyro channels, calibration, igniters, flights. Against
the simulated altimeter, over USB and through a simulated TeleDongle."""
import json
import threading

import pytest

from staticfire import altimeter as M
from staticfire.altimeter_sim import FakeAltimeter, FakePort

RADIO = {"khz": 434550, "rate": 0, "callsign": "N0CALL"}


@pytest.fixture(params=["usb", "radio"])
def pair(request):
    alt = FakeAltimeter()
    port = FakePort(alt, dongle=request.param == "radio")
    with M.Link(port, RADIO if port.dongle else None) as link:
        link.quiet_s, link.settle_s = 0.03, 0.2
        yield alt, link
    assert port.closed and not port.packet


def test_reads_everything(pair):
    alt, link = pair
    c = M.read(link)
    assert c.name() == "TeleMega-v6.0 · 9999" and c.version == "1.9.22" and c.config_version == (1, 27)
    assert c.get("main_deploy") == 250 and c.callsign == "N0CALL" and c.accel == (-98, 2)
    assert c.imu == (12, -30, 7) and c.pyros[1] == {"h>": 300, "s<": 1600} and c.pyros[0] == {}
    assert [f[0] for f in c.flights] == [1, 2] and c.ms5607["sens"] == 46372
    assert c.log_space_kb() == 8192 and not c.log_size_free()
    assert all(s.key in c.values for s in M.SETTINGS if s.key != "gps_receiver")


def test_saves_only_what_changed_and_reads_it_back(pair):
    alt, link = pair
    c = M.read(link)
    alt.log.clear()
    pyros = [dict(p) for p in c.pyros]
    pyros[2] = {"t>": 250, "a<": -160, "f>=": 5, "A": None}
    new = {"main_deploy": 300, "apogee_delay": 0, "callsign": c.callsign, "pyros": pyros}
    after = M.save(link, c, new)
    sent = [x for x in alt.log if x.startswith("c ") and x not in ("c s", "c w")]
    assert "c m 300" in sent and not any(x.startswith(("c d", "c c", "c a")) for x in sent)
    assert alt.log.index("c m 300") < alt.log.index("c w") and alt.log.count("c w") == 1
    assert alt.saved["main_deploy"] == 300 and alt.saved["pyros"][2] == pyros[2]
    assert after.get("main_deploy") == 300 and after.pyros == pyros
    alt.log.clear()
    assert M.save(link, after, {"main_deploy": 300}) is after and not alt.log


def test_nothing_is_written_when_the_altimeter_refuses(pair):
    alt, link = pair
    c = M.read(link)
    alt.refuse = {"d"}
    before = alt.copy(alt.saved)
    with pytest.raises(M.AltimeterError, match="did not accept: Apogee delay"):
        M.save(link, c, {"main_deploy": 400, "apogee_delay": 2})
    M.read(link)
    assert alt.saved == before and alt.ram["main_deploy"] == 250 and "c w" not in alt.log


def test_another_altimeter_or_changed_settings_are_noticed(pair):
    alt, link = pair
    c = M.read(link)
    alt.ram["main_deploy"] = 111
    with pytest.raises(M.AltimeterError, match="changed since"):
        M.save(link, c, {"apogee_delay": 1})
    alt.ram["main_deploy"] = 250
    alt.product = "TeleMega-v5.0"
    with pytest.raises(M.AltimeterError, match="Another altimeter"):
        M.save(link, c, {"apogee_delay": 1})
    assert "c w" not in alt.log


@pytest.mark.parametrize("new, what", [
    ({"main_deploy": 0}, "Main deploy"), ({"apogee_delay": 256}, "Apogee delay"),
    ({"callsign": "TOOLONGCALL"}, "Callsign"), ({"callsign": "A B"}, "Callsign"),
    ({"callsign": "A\nc w"}, "Callsign"), ({"flight_log_max": 1024}, "empty"),
    ({"pyros": [{}, {}, {}]}, "number"), ({"pyros": [{"d": 100}, {}, {}, {}]}, "delay"),
    ({"pyros": [{"h>": 500, "h<": 300}, {}, {}, {}]}, "never fire"),
    ({"pyros": [{"o<": 200}, {}, {}, {}]}, "Tilt"), ({"tracker": (1, 1)}, "no setting"),
    ({"gps_receiver": 1}, "no setting")])
def test_bad_values_never_reach_the_altimeter(new, what):
    alt = FakeAltimeter()
    with M.Link(FakePort(alt)) as link:
        c = M.read(link)
        alt.log.clear()
        with pytest.raises(M.AltimeterError, match=what):
            M.save(link, c, new)
        assert not alt.log


def test_log_size_when_the_memory_is_empty():
    alt = FakeAltimeter(flights=False)
    with M.Link(FakePort(alt)) as link:
        c = M.read(link)
        assert M.save(link, c, {"flight_log_max": 1024}).get("flight_log_max") == 1024
        with pytest.raises(M.AltimeterError, match="at most 8192"):
            M.save(link, M.read(link), {"flight_log_max": 9000})


def test_receiver_follows_new_radio_settings():
    alt, r = FakeAltimeter(), dict(RADIO)
    port = FakePort(alt, dongle=True)
    with M.Link(port, r) as link:
        link.quiet_s = 0.03
        c = M.save(link, M.read(link), {"radio_frequency": 434650, "telemetry_rate": 1,
                                        "callsign": "ON4XYZ", "main_deploy": 180})
        assert alt.link() == (434650, 1, "ON4XYZ") == tuple(port.own.values())
        assert alt.saved["callsign"] == "ON4XYZ" and c.get("main_deploy") == 180


def test_no_answer_wrong_frequency_cancel_and_unplugged():
    alt = FakeAltimeter()
    with M.Link(FakePort(alt, dongle=True), {**RADIO, "khz": 435000}) as link:
        link.wait_s, link.quiet_s = 0.1, 0.02
        with pytest.raises(M.AltimeterError, match="same frequency"):
            M.read(link)
        link.stop.set()
        with pytest.raises(M.Cancelled):
            M.read(link)
    port = FakePort(alt)
    with M.Link(port) as link:
        port.dead = True
        with pytest.raises(OSError):
            M.read(link)


@pytest.mark.parametrize("side", [0, 1])
def test_calibration(pair, side):
    alt, link = pair
    if side:
        link.send("c o 1\nc w")
    c = M.read(link)
    before = alt.copy(alt.saved)

    def turn(to):
        alt.side = to
        return True
    with pytest.raises(M.Cancelled):                    # result refused
        M.calibrate(link, c, turn, lambda old, new: False)
    M.read(link)
    assert alt.saved == before == alt.ram
    with pytest.raises(M.Cancelled):                    # stopped half-way
        M.calibrate(link, c, lambda to: to == "up", lambda *a: True)
    M.read(link)
    assert alt.key is None and alt.saved == before == alt.ram
    alt.side = "up"
    with pytest.raises(M.AltimeterError, match="not turned over"):
        M.calibrate(link, c, lambda to: True, lambda *a: True)
    M.read(link)
    assert alt.saved == before == alt.ram
    seen = []
    new = M.calibrate(link, c, turn, lambda *a: seen.append(a) or True)
    assert new.accel == ((-3, 97) if side else (-97, 3)) == alt.saved["accel"]
    assert new.get("pad_orientation") == side and seen == [(c.accel, new.accel)]


def test_igniters(pair):
    alt, link = pair
    c = M.read(link)
    assert M.igniters(link, c) == {"drogue": "ready", "main": "ready", "0": "ready", "1": "ready",
                                   "2": "open", "3": "open"}
    for bad in ("", "5x", "drogue\ni DoIt main", "10"):
        with pytest.raises(M.AltimeterError):
            M.fire(link, bad)
    M.fire(link, "main")
    M.fire(link, "0")
    assert M.igniters(link, c)["main"] == "open" and alt.fired == ["main", "0"]


def test_live_values_and_restart(pair):
    alt, link = pair
    v = M.idle_values(link, M.read(link))
    assert v["battery"] == pytest.approx(4.07, abs=.01) and v["apogee_v"] == pytest.approx(4.0, abs=.01)
    assert v["pa"] == pytest.approx(100500, abs=15) and v["temp_c"] == pytest.approx(20, abs=.05)
    assert v["sats"] == 9 and v["fix"] and v["lat"] == 28.5721 and v["asl_m"] == pytest.approx(69, abs=3)
    link.send("c m 999")
    M.reboot(link)
    assert alt.reboots == 1 and M.read(link).get("main_deploy") == 250


def test_pressure_sensor_example_of_its_data_sheet():
    # MS5607-02BA03: C1..C6, D1, D2 give 20.00 °C and 1100.02 mbar
    cal = dict(sens=46372, off=43981, tcs=29059, tco=27842, tref=31553, tempsens=28165)
    assert M.pressure_temp(cal, 6465444, 8077636) == (110002, 20.0)
    for m, pa in ((0, 101325), (5000, 54019.9), (11000, 22632.1), (15000, 12044.6), (25000, 2511.0)):
        assert M.altitude(pa) == pytest.approx(m, abs=6)


def test_flights_are_downloaded_decoded_and_erased(pair, tmp_path):
    alt, link = pair
    c = M.read(link)
    n, a, b = c.flights[1]
    steps = []
    data = M.download(link, a, b, lambda x, y: steps.append((x, y)))
    assert data.rstrip(b"\xff") == alt.memory[2] and steps[-1] == (1, 1)
    f = M.save_flight(tmp_path, c, n, data)
    rows = f["rows"]
    assert f["bad"] == 0 and 800 < max(r["height"] for r in rows) < 1500 and rows[0]["t"] == 0
    assert all(0 <= y["t"] - x["t"] < 0.2 for x, y in zip(rows, rows[1:]))    # clock restarted inside
    assert rows[5]["accel"] > 50 and rows[-1]["state"] == 7 and abs(rows[-1]["height"]) < 5
    assert rows[5]["apogee_v"] > 3.5 > rows[-1]["apogee_v"] and rows[-1]["lat"] > 28.572
    assert len(open(f["path"].with_suffix(".csv")).readlines()) == len(rows) + 1
    c2, d2 = M.open_eeprom(f["path"])
    assert d2 == data and M.decode(c2, d2)[0] == rows and c2.name() == c.name()
    assert json.loads(f["path"].read_text().split("\n}\n")[0] + "}")["ms5607"]["tref"] == 31553
    assert M.save_flight(tmp_path, c, n, data)["path"] == f["path"]             # same data: same file
    assert M.save_flight(tmp_path, c, n, data[:-256])["path"] != f["path"]      # never over another
    broken = bytearray(data)
    broken[40 * 32 + 9] ^= 1
    assert M.decode(c, bytes(broken))[1] == 1
    M.erase(link, 1)
    assert [x[0] for x in M.read(link).flights] == [2]
    with pytest.raises(M.AltimeterError, match="No such"):
        M.erase(link, 1)


def test_scan_finds_the_rocket():
    from staticfire.altus import make_line

    class Port(FakePort):
        def _line(self, x):
            super()._line(x)
            on = self.own["khz"] == 434650 and self.own["rate"] == 1
            return make_line(77, 1, 4, b"") + "\n" if x == "m 20" and on else ""
    got, p = [], Port(FakeAltimeter(), dongle=True)
    M.scan(p, [434.55, 434.65, 434.75], [38400, 9600], lambda f, b, d: got.append((f, b, d["serial"])),
           threading.Event(), dwell=0.03)
    assert got == [(434.65, 9600, 77)]
