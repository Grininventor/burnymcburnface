"""Stand status screen: what it shows, and the link from the stand to it."""
import os
import socket
import threading
import time
from pathlib import Path

import pytest

from staticfire import screen
from staticfire.config import load_config
from staticfire.stand import StandNode

ROOT = Path(__file__).resolve().parents[1]
CHANS = [{"name": "thrust", "unit": "N"}, {"name": "pressure", "unit": "bar"},
         {"name": "continuity", "unit": "V", "plot": False}]


def status(**kw):
    st = {"state": "SAFE", "cont": True, "rec": "", "rec_s": 0, "daq_err": "", "sim": False,
          "ign": False, "mode": "internal", "vals": [1.0, 2.0, 2.4], "link": True, "link_s": 0.2}
    return {**st, **kw}


def test_view_never_shows_an_old_or_wrong_state():
    v = screen.view(None, CHANS)
    assert v["title"] == "NO DATA" and v["color"] != screen.OK
    assert screen.view(status(ign=True), CHANS)["title"] == "FIRE LINE ON"
    assert screen.view(status(state="COUNTDOWN", countdown=7.2), CHANS)["title"] == "T-8"
    v = screen.view(status(daq_err="T7 unplugged", link=False, cont=False), CHANS)
    assert "T7 unplugged" in v["sub"]
    assert v["title"] == "FAULT" and v["color"] == screen.BAD
    assert [t[1] for t in v["tiles"]] == ["LOST 0 s", "OPEN", "ERROR", "off"]
    assert [x[0] for x in v["values"]] == ["thrust", "pressure"]


def test_daq_not_connected():
    v = screen.view(status(daq_err=screen.NO_DAQ, vals=[], cont=None), CHANS)
    assert v["title"] == "DAQ not connected" and v["color"] == screen.BAD and "USB" in v["sub"]
    assert v["tiles"][2][1] == "NO DAQ" and v["values"] == []
    v = screen.view(status(daq_err=screen.NO_DAQ, state="FIRING"), CHANS)
    assert v["title"] == "FIRING"                       # the state matters more


def test_radio_and_hottest_thermocouple():
    def radio(**kw):
        return screen.view(status(**kw), CHANS)["tiles"][0][1:]
    assert radio() == ("OK", screen.OK)
    assert radio(link=False, link_s=12.4) == ("LOST 12 s", screen.WARN)
    assert radio(link=False, link_s=None) == ("NO LINK", screen.WARN)
    tc = [{"name": f"tc{i}", "unit": "degC"} for i in range(1, 4)]
    v = screen.view(status(vals=[1, 2, 2.4, 21, 340.4, -9999]), CHANS + tc)
    assert v["values"][-1] == ("hottest: tc2", "340", "°C")
    v = screen.view(status(vals=[1, 2, 2.4, -9999, -9999, float("nan")]), CHANS + tc)
    assert [x[0] for x in v["values"]] == ["thrust", "pressure"]


def test_gps_position_with_the_weather():
    def gps(wx):
        return screen.view(status(wx=wx), CHANS)["gps"]
    at = {"lat": 28.5721, "lon": -80.648}
    assert gps({**at, "pos": "GPS"}) == "GPS 28.572100, -80.648000"
    assert gps({**at, "pos": "GPS", "gps": "no fix"}).startswith("Last GPS 28.57")
    assert gps({**at, "pos": "config"}).startswith("Position 28.57")
    assert gps({}) == "No GPS position" and gps(None) == ""
    assert screen.view(None, CHANS)["gps"] == ""


class _Null:
    def write(self, data): pass
    def read(self, timeout=0.05):
        time.sleep(timeout)
        return b""
    def close(self): pass


def test_stand_feeds_screen_and_survives_without_it(tmp_path):
    cfg = load_config(ROOT / "config.t7.example.toml")
    cfg["recording"]["data_dir"] = str(tmp_path)
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.bind(("127.0.0.1", 0))
    rx.setblocking(False)
    cfg["screen"]["port"] = rx.getsockname()[1]
    node = StandNode(cfg, simulate=True, transport=_Null())
    th = threading.Thread(target=node.run, daemon=True)
    th.start()
    try:
        time.sleep(1)
        st = screen.receive(rx)
        assert st["state"] == "SAFE" and st["link"] is False and st["link_s"] is None
        assert st["wx"]["wind_ms"] >= 0 and "temp_c" in st["wx"]
        node.last_hb = time.monotonic()
        time.sleep(0.5)
        assert screen.receive(rx)["link"] is True
        node.daq_error = "T7 unplugged"
        node._send_screen()
        time.sleep(0.05)
        st = screen.receive(rx)
        assert st["vals"] == [] and st["cont"] is None      # no old values
        node.daq_error = ""
        rx.close()                          # screen program gone
        time.sleep(0.7)
        assert th.is_alive() and not node.daq_error
    finally:
        node.running = False
        th.join(5)


def test_draws_every_state(tmp_path):
    pg = pytest.importorskip("pygame")
    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
    pg.font.init()
    scr = screen.Screen(pg)
    for st in (None, status(), status(state="ARMED", arm_left=170),
               status(state="COUNTDOWN", countdown=9.8), status(state="FIRING", ign=True),
               status(state="POSTFIRE", rec="run", rec_s=12, vals=[48123.4, 387.2, 2]),
               status(wx={"wind_ms": 3.4, "wind_deg": 248, "wind_gust_ms": 5.1, "temp_c": 13.9,
                          "humidity_pct": 60, "pressure_hpa": 1013.2}),
               status(wx={}), status(wx={"wind_ms": 0.0, "missing": "BME280, wind direction"}),
               status(daq_err="x" * 300), status(daq_err=screen.NO_DAQ, vals=[], cont=None)):
        scr.draw(screen.view(st, CHANS), 1, "12:00:00    20.0 GB free", False)
        assert scr.img.get_at((5, 5))[:3] == screen.view(st, CHANS)["color"]


def test_simulator_window_shows_the_same_screen(tmp_path, monkeypatch):
    pytest.importorskip("pygame")
    from PyQt6 import QtWidgets

    from staticfire import prefs, stand_gui
    monkeypatch.setattr(prefs, "user_dir", lambda kind: tmp_path / kind)
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    monkeypatch.setattr(stand_gui.StandWindow, "_add_speaker", lambda *a: None)     # silent
    monkeypatch.setattr(stand_gui, "StandNode", lambda cfg, simulate: StandNode(
        cfg, simulate=simulate, transport=_Null()))
    cfg = load_config(ROOT / "config.t7.example.toml")
    cfg["recording"]["data_dir"] = str(tmp_path)
    cfg["screen"]["enabled"] = False
    w = stand_gui.StandWindow(cfg, simulate=True)
    w.show()
    try:
        end = time.monotonic() + 1.5
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(0.02)
        assert w.screen.view["title"] == "SAFE" and w.screen.view["wx"]["wind_ms"] >= 0
        assert w.screen.img.pixelColor(5, 5).getRgb()[:3] == screen.OK
        assert w.screen.view["gps"].startswith("GPS 28.57")
        assert not w.log.isHidden()
        w.chk_log.setChecked(False)
        assert w.log.isHidden() and prefs.load("stand") == {"log": False}
        w.node.running = False
        w.thread.join(5)
        w.refresh()
        assert w.screen.view["title"] == "NO DATA"
    finally:
        w.close()
