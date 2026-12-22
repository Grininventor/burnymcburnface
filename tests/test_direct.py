"""Direct mode: T7 on the station computer, separate ignition system."""
import threading
import time
from pathlib import Path

import pytest

from staticfire import direct
from staticfire.analysis import analyze
from staticfire.runfile import load_run
from staticfire.stand import StandNode

ROOT = Path(__file__).resolve().parents[1]


def wait_for(cond, s):
    end = time.time() + s
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def test_records_until_stop_despite_a_false_trigger(tmp_path):
    """A knock looks like an ignition, then the motor really fires: one file has both."""
    cfg = direct.direct_config(str(ROOT / "config.t7.example.toml"))
    cfg["recording"].update(data_dir=str(tmp_path / "stand"), post_fire_s=4.0, post_burn_s=1.0)
    cfg["station"]["data_dir"] = str(tmp_path / "station")
    cfg["safety"]["countdown_s"] = 60       # the simulated firing is triggered below
    cfg["screen"]["enabled"] = False
    node = StandNode(cfg, simulate=True)
    node.daq.igniter_spike, node.daq.ign_delay = (60, 0.15), 6.0
    th = threading.Thread(target=node.run, daemon=True)
    th.start()
    cl = direct.LocalClient(cfg)
    ev = []
    cl.on_event.append(lambda e: ev.append(e["event"]))
    cl.start()
    try:
        assert wait_for(lambda: cl.status, 5)
        time.sleep(0.5)
        with pytest.raises(Exception):
            cl.command("fire", key=1)                       # there is no firing here
        cl.command("arm", meta={"motor": "x"})
        node.igniter.sim_external_fire(1.0)
        assert wait_for(lambda: ev.count("still_recording") == 2, 20), ev
        assert ev.count("thrust_detected") == 2 and "burnout" in ev
        assert node.state == "WAITING" and node.rec.active
        cl.abort()                                          # the STOP button
        assert wait_for(lambda: "run_saved" in ev, 5)
        res = analyze(load_run(str(cl.download(node.last_run))))
        assert 200 < res["total_impulse_ns"] < 330
        assert res["action_time_s"] < 3                     # the knock isn't counted
        assert res["burn_start_t"] > 5
    finally:
        cl.stop()
        node.running = False
        th.join(5)


def test_config_choice(tmp_path, monkeypatch):
    t7, ni = str(ROOT / "config.t7.example.toml"), str(ROOT / "config.example.toml")
    assert direct.direct_config_path(t7) == t7
    assert direct.direct_config_path(ni) is None            # falls back to the T7 example
    from staticfire import appsupport
    monkeypatch.setattr(appsupport, "APP_DIR", tmp_path)
    monkeypatch.setattr(direct.sys, "frozen", True, raising=False)
    p = Path(direct.direct_config_path(ni))
    assert p == tmp_path / "config.t7.toml"
    p.write_text(p.read_text(encoding="utf-8") + "\n# mine\n", encoding="utf-8")
    direct.direct_config_path(ni)
    assert p.read_text(encoding="utf-8").endswith("# mine\n")      # never overwritten
    cfg = direct.direct_config(str(p), "ETHERNET", "192.168.1.50")
    assert cfg["daq"]["device"] == "192.168.1.50" and cfg["igniter"]["mode"] == "external"
