"""Calibrating a sensor with known loads: the line, the file, the stand and the page."""
import json
import time

import numpy as np
import pytest

from staticfire import calibration as C, units
from staticfire.config import ROOT, load_config
from staticfire.runfile import load_run
from staticfire.stand import StandNode
from test_app import env                                        # noqa: F401
from test_backends import _NullTransport


def config(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text((ROOT / "config.t7.example.toml").read_text(encoding="utf-8"), encoding="utf-8")
    return p


CAL = {"scale": 201.5, "offset_v": 0.05, "unit": "N", "date": "2026-12-24 10:00",
       "points": [[0, 0.05], [98.07, 0.5367]]}


def test_fit():
    v = np.array([0.05, 0.54, 1.03, 1.52])
    r = C.fit(list(zip((v - 0.05) * 201.5, v)))
    assert r["scale"] == pytest.approx(201.5) and r["offset_v"] == pytest.approx(0.05)
    assert max(map(abs, r["errors"])) < 1e-9
    r = C.fit([(0, 0.0), (100, 0.5), (200, 1.02)])
    assert r["scale"] == pytest.approx(np.polyfit([0, 0.5, 1.02], [0, 100, 200], 1)[0])
    assert C.fit([(0, 1.0), (10, 0.0)])["scale"] == pytest.approx(-10)      # wired the other way
    for pts, why in (([], "at least two"), ([(0, 0.0)], "at least two"),
                     ([(5, 0.0), (5, 1.0)], "same load"), ([(0, 0.05), (98, 0.0501)], "hardly")):
        with pytest.raises(ValueError, match=why):
            C.fit(pts)


def test_reading():
    rng = np.random.default_rng(1)
    r = C.reading(0.5 + rng.normal(0, 0.012, 2000), 10.0)
    assert r["steady"] and not r["limit"] and r["v"] == pytest.approx(0.5, abs=0.002)
    assert not C.reading(np.r_[np.zeros(1000), np.full(1000, 0.5)], 10.0)["steady"]
    assert C.reading(np.full(2000, 10.115), 10.0)["limit"]
    assert not C.reading(np.full(2000, 10.0), 10.0)["limit"]                # 0-10 V sensor, full


def test_file(tmp_path):
    p = config(tmp_path)
    cfg = load_config(p)
    C.store(cfg, "LC-2kN", CAL)
    C.store(cfg, "LC-5kN", {**CAL, "scale": 499.0})
    f = tmp_path / "config.calibration.json"
    assert f.exists() and not list(tmp_path.glob("*.tmp"))
    again = load_config(p)
    sen = again["sensors"]["LC-2kN"]
    assert (sen["scale"], sen["offset_v"]) == (201.5, 0.05)
    assert sen["nominal"] == {"scale": 200.0, "offset_v": 0.0}
    assert sen["calibrated"]["date"] == CAL["date"]
    assert next(c for c in again["channels"] if c["name"] == "thrust")["scale"] == 499.0
    C.store(again, "LC-2kN", None)                             # back to the config's values
    assert again["sensors"]["LC-2kN"] == load_config(p)["sensors"]["LC-2kN"]
    assert again["sensors"]["LC-2kN"]["scale"] == 200.0
    assert load_config(p)["sensors"]["LC-5kN"]["scale"] == 499.0
    for bad in ("{broken", "[]", json.dumps({"LC-2kN": {"scale": 0, "offset_v": 0, "unit": "N"}}),
                json.dumps({"LC-2kN": {"scale": 9.0, "offset_v": 0, "unit": "bar"}}),
                json.dumps({"LC-2kN": {"scale": "x"}, "gone": CAL})):
        f.write_text(bad)
        assert load_config(p)["sensors"]["LC-2kN"]["scale"] == 200.0
    with pytest.raises(ValueError):
        C.store(cfg, "LC-2kN", {**CAL, "scale": float("nan")})
    f.write_text("{broken")
    C.store(cfg, "LC-2kN", CAL)                                # the bad one is kept beside it
    assert (tmp_path / "config.calibration.json.bad").read_text() == "{broken"
    assert load_config(p)["sensors"]["LC-2kN"]["scale"] == 201.5


def test_stand(tmp_path):
    p = config(tmp_path)
    cfg = load_config(p)
    node = StandNode(cfg, simulate=True, transport=_NullTransport())
    n = [0]

    def cmd(name, **kw):
        n[0] += 1
        return node.handle_cmd({"id": n[0], "cmd": name, **kw})
    assert cmd("cal_read", channel="thrust")["msg"] == "not enough data yet"
    node._hist = np.full((int(node.daq.rate * 2), len(node.chans)), 0.5)
    r = cmd("cal_read", channel="thrust")
    assert r["ok"] and r["v"] == 0.5 and r["sensor"] == "LC-5kN" and r["scale"] == 500 and not r["date"]
    assert "no sensor" in cmd("cal_read", channel="continuity")["msg"]
    node.tare[:] = 3.0
    r = cmd("cal_set", sensor="LC-5kN", cal=CAL)
    assert r["ok"] and not r["saved"] and not list(tmp_path.glob("*.json"))    # simulator
    c = node.chans[node.names.index("thrust")]
    assert c["scale"] == 201.5 and c["offset_v"] == 0.05 and node.tare[node.names.index("thrust")] == 0
    assert c["sensor_info"]["calibrated"]["points"] == CAL["points"]
    node.simulate = False
    r = cmd("cal_set", sensor="P-250bar", cal={**CAL, "scale": 25.1, "unit": "bar"})
    assert r["saved"] and [x["scale"] for x in node.chans if x["unit"] == "bar"] == [25.1, 25.1]
    assert load_config(p)["sensors"]["P-250bar"]["scale"] == 25.1
    cmd("set_sensors", sensors={"thrust": "LC-2kN"})
    assert c["scale"] == 200
    cmd("set_sensors", sensors={"thrust": "LC-5kN"})
    assert c["scale"] == 201.5                                # it stays with its sensor
    assert not cmd("cal_set", sensor="LC-5kN", cal={**CAL, "unit": "bar"})["ok"]
    assert not cmd("cal_set", sensor="LC-5kN", cal={**CAL, "scale": 0})["ok"]
    assert not cmd("cal_set", sensor="nope", cal=CAL)["ok"]
    assert c["scale"] == 201.5
    node.state = "ARMED"
    assert not cmd("cal_set", sensor="LC-5kN", cal=CAL)["ok"]
    assert not cmd("cal_read", channel="thrust")["ok"]
    node.state = "SAFE"
    node.rec.start({})
    assert not cmd("cal_set", sensor="LC-5kN", cal=CAL)["ok"]
    node.rec.stop()
    assert cmd("cal_set", sensor="LC-5kN", cal=None)["ok"] and c["scale"] == 500
    node.daq_error = "DAQ not connected"
    assert cmd("cal_read", channel="thrust")["msg"] == "DAQ not connected"


def test_page(env, monkeypatch):                                # noqa: F811
    w, node, spin, boxes, tmp = env
    w.go("station")
    assert spin(lambda: w.fire is not None and w.fire.state == "SAFE")
    fire = w.fire
    t = fire.calib
    volts = {"thrust": 0.05, "pressure": 0.01}
    real = node.daq.read_block

    def read_block():
        t0, v = real()
        for k, x in volts.items():
            v[:, node.names.index(k)] = x
        return t0, v
    monkeypatch.setattr(node.daq, "read_block", read_block)
    fire.tabs.setCurrentWidget(t)
    assert spin(lambda: t.now.get("v") == 0.05 and t.now["steady"], 8)
    assert "LC-5kN" in t.used.text() and "from the config" in t.used.text()
    assert not t.b_save.isEnabled() and not t.b_reset.isVisible()

    def take(load, v, unit="kg"):
        volts["thrust"] = v
        assert spin(lambda: abs(t.now.get("v", 99) - v) < 1e-6 and t.now["steady"], 8)
        n = len(t.points)
        t.unit.setCurrentText(unit)
        t.load.setValue(load)
        t.b_add.click()
        assert spin(lambda: len(t.points) == n + 1)
    take(0, 0.05)
    assert "at least two" in t.text.text() and not t.b_save.isEnabled()
    take(50, 0.05 + 50 * C.G0 / 505)
    assert t.result["scale"] == pytest.approx(505, rel=1e-4)
    assert "+1.00 %" in t.text.text() and "only 9.8 %" in t.note.text()
    take(980.665, 0.05 + 980.665 / 505, "N")
    assert "Largest distance" in t.text.text() and t.note.text() == ""
    assert t.table.item(1, 0).text() == "50 kg  =  490.3 N"
    units.use("imperial")
    w.fire.units_changed()
    assert "lbf per volt" in t.text.text() and t.unit.currentText() == "lb"
    units.use("metric")
    w.fire.units_changed()

    # not while the voltage moves, nor at the end of the range
    volts["thrust"] = 10.115
    spin(lambda: False, 0.7)                                    # part of the 2 s it looks at
    t.b_add.click()
    assert spin(lambda: "changing" in t.message.text() or "end of its range" in t.message.text())
    assert spin(lambda: t.now.get("limit") and t.now["steady"], 8)
    t.b_add.click()
    assert spin(lambda: "end of its range" in t.message.text())
    assert len(t.points) == 3
    volts["thrust"] = 0.05

    node.simulate = False                                       # so that it is saved
    t.b_save.click()
    assert spin(lambda: "Saved" in t.message.text())
    assert not boxes                                            # 1 % off is not worth a question
    c = node.chans[node.names.index("thrust")]
    assert c["scale"] == pytest.approx(505, rel=1e-4)
    f = tmp / "config.calibration.json"
    assert json.loads(f.read_text())["LC-5kN"]["points"][1][0] == pytest.approx(490.3325)
    assert w.fire.cfg["sensors"]["LC-5kN"]["scale"] == c["scale"]
    assert spin(lambda: "calibrated 20" in t.used.text() and t.b_reset.isVisible())
    assert t.points == [] and not t.b_ours.isVisible()

    # the calibration goes into the recording
    fire.cl.command("rec_start", meta={})
    time.sleep(0.4)
    run = load_run(fire.cl.download(fire.cl.command("rec_stop")["run"]))
    ch = next(x for x in run["channels"] if x["name"] == "thrust")
    assert ch["scale"] == c["scale"] and ch["sensor_info"]["nominal"]["scale"] == 500

    # a value far from the config's: it asks
    t.now = {}
    assert spin(lambda: t.now.get("v") == 0.05 and t.now["steady"], 8)
    take(0, 0.05)
    take(100, 0.55, "N")
    assert "60 % away" in t.note.text()
    t.b_save.click()
    assert boxes and "Use it for LC-5kN anyway?" in boxes[-1][2]
    assert spin(lambda: c["scale"] == pytest.approx(200))

    # an older one on the stand than on this computer
    node.cfg["sensors"]["LC-5kN"]["calibrated"]["date"] = "2020-01-01 00:00"
    c["scale"] = 490.0
    assert spin(lambda: t.b_ours.isVisible() and t.b_ours.isEnabled())
    t.b_ours.click()
    assert spin(lambda: c["scale"] == pytest.approx(200) and not t.b_ours.isVisible())

    t.b_reset.click()
    assert spin(lambda: c["scale"] == 500 and "from the config" in t.used.text())
    assert "LC-5kN" not in json.loads(f.read_text())

    # another sensor: the readings of the old one don't stay
    take(0, 0.05)
    fire.cl.command("set_sensors", sensors={"thrust": "LC-2kN"})
    assert spin(lambda: t.points == [] and "LC-2kN" in t.used.text())
    t.channel.setCurrentText("pressure")
    assert spin(lambda: t.now.get("v") == 0.01, 8)
    assert t.unit.currentText() == "bar" and "both use P-250bar" in t.used.text()

    node.daq_error = "DAQ not connected"
    assert spin(lambda: t.live.text() == "DAQ not connected" and not t.b_add.isEnabled())
