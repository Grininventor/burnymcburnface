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
          "ign": False, "mode": "internal", "vals": [1.0, 2.0, 2.4], "link": True}
    return {**st, **kw}


def test_view_never_shows_an_old_or_wrong_state():
    v = screen.view(None, CHANS)
    assert v["title"] == "NO DATA" and v["color"] != screen.OK
    assert screen.view(status(ign=True), CHANS)["title"] == "FIRE LINE ON"
    assert screen.view(status(state="COUNTDOWN", countdown=7.2), CHANS)["title"] == "T-7"
    v = screen.view(status(daq_err="T7 unplugged", link=False, cont=False), CHANS)
    assert "T7 unplugged" in v["sub"]
    assert v["title"] == "FAULT" and v["color"] == screen.BAD
    assert [t[1] for t in v["tiles"]] == ["NO LINK", "ERROR", "OPEN", "off"]
    assert [x[0] for x in v["values"]] == ["thrust", "pressure"]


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
        assert st["state"] == "SAFE" and st["link"] is False
        node.last_hb = time.monotonic()
        time.sleep(0.5)
        assert screen.receive(rx)["link"] is True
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
               status(daq_err="x" * 300)):
        scr.draw(screen.view(st, CHANS), 1, "12:00:00    192.168.1.20    20.0 GB free", False)
        assert scr.img.get_at((5, 5))[:3] == screen.view(st, CHANS)["color"]
