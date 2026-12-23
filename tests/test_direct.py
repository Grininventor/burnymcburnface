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


def test_config_choice(tmp_path):
    p = tmp_path / "config.toml"
    assert direct.direct_config_path(str(p)) is None         # falls back to the example
    p.write_text((ROOT / "config.t7.example.toml").read_text(encoding="utf-8"), encoding="utf-8")
    assert direct.direct_config_path(str(p)) == str(p)
    cfg = direct.direct_config(str(p), "ETHERNET", "192.168.1.50")
    assert cfg["daq"]["device"] == "192.168.1.50" and cfg["igniter"]["mode"] == "external"


def test_first_config_of_the_mac_apps(tmp_path, monkeypatch):
    """The station and the simulated stand find each other; an edited file is kept."""
    from staticfire import appsupport
    from staticfire.config import load_config
    monkeypatch.setattr(appsupport, "APP_DIR", tmp_path / "StaticFire")
    p = appsupport.app_config_path()
    r = load_config(p)["radio"]
    assert (r["type"], r["stand_host"]) == ("udp", "127.0.0.1")
    assert not r["max_bytes_per_s"] and r["chunk_size"] == 1200     # no radio to protect
    p.write_text(p.read_text(encoding="utf-8") + "\n# mine\n", encoding="utf-8")
    assert appsupport.app_config_path().read_text(encoding="utf-8").endswith("# mine\n")


# ------------------------------------------------------ automatic tare and trimming

class _Null:
    def write(self, data): pass
    def read(self, timeout=0.05):
        time.sleep(timeout)
        return b""
    def close(self): pass


def start_node(tmp_path, mode="internal", **rec):
    from staticfire.config import load_config, validate
    cfg = load_config(ROOT / "config.t7.example.toml")
    cfg["recording"].update(data_dir=str(tmp_path), post_burn_s=0.5, **rec)
    cfg["igniter"]["mode"] = mode
    cfg["screen"]["enabled"] = False
    cfg["weather"]["simulate"] = False
    cfg["safety"]["link_timeout_s"] = 1000
    validate(cfg)
    node = StandNode(cfg, simulate=True, transport=_Null())
    node.last_hb = time.monotonic()
    ev = []
    send = node.send_event
    node.send_event = lambda e: (ev.append(e), send(e))
    th = threading.Thread(target=node.run, daemon=True)
    th.start()
    time.sleep(1.0)
    return cfg, node, th, ev


def names(ev):
    return [e["event"] for e in ev]


def test_auto_tare_and_file_starts_before_ignition(tmp_path):
    cfg, node, th, ev = start_node(tmp_path)
    cfg["safety"]["countdown_s"] = 3
    try:
        key = node.handle_cmd({"id": 1, "cmd": "arm", "meta": {"motor": "x"}})["key"]
        assert names(ev)[:2] == ["auto_tare", "armed"]
        tare = node.tare.copy()
        assert node.tare[0] == pytest.approx(2.0, abs=0.5)          # simulated 2 N preload
        time.sleep(2)                                               # waiting while armed
        node.handle_cmd({"id": 2, "cmd": "fire", "key": key})
        assert wait_for(lambda: "ignition" in names(ev), 6)
        assert names(ev).count("auto_tare") == 1 and (node.tare == tare).all()    # once
        assert wait_for(lambda: "run_saved" in names(ev), 12)
    finally:
        node.running = False
        th.join(5)
    run = load_run(str(tmp_path / node.last_run))
    t_ign = next(e["t"] for e in run["events"] if e["event"] == "ignition")
    assert t_ign == pytest.approx(2.0, abs=0.01) and run["t"][0] == 0
    assert run["meta"]["trimmed_s"] == pytest.approx(3.0, abs=0.4)
    assert next(e["t"] for e in run["events"] if e["event"] == "armed") < 0
    res = analyze(run)
    assert 200 < res["total_impulse_ns"] < 330
    assert res["ignition_delay_s"] == pytest.approx(0.35, abs=0.1)


def test_aborted_and_manual_recordings_are_kept_whole(tmp_path):
    cfg, node, th, ev = start_node(tmp_path)
    cfg["safety"]["countdown_s"] = 60
    try:
        key = node.handle_cmd({"id": 1, "cmd": "arm", "meta": {}})["key"]
        node.handle_cmd({"id": 2, "cmd": "fire", "key": key})
        time.sleep(2)
        node.handle_cmd({"id": 3, "cmd": "abort"})
        assert wait_for(lambda: "run_saved" in names(ev), 5)
        run = load_run(str(tmp_path / node.last_run))
        assert run["t"][-1] > 2.5 and "trimmed_s" not in run["meta"]
        # record button, with a sensor that reads half its range (fault or load)
        node.daq._thrust = lambda tb: 2600.0 + 0 * tb
        time.sleep(2.2)
        ev.clear()
        node.handle_cmd({"id": 4, "cmd": "rec_start"})
        assert ev[0]["event"] == "auto_tare" and "thrust" in ev[0]["check"]
        time.sleep(0.5)
        name = node.handle_cmd({"id": 5, "cmd": "rec_stop"})["run"]
        assert load_run(str(tmp_path / name))["eng"][:, 0].mean() > 2500       # raw data intact
    finally:
        node.running = False
        th.join(5)


def test_auto_tare_can_be_turned_off(tmp_path):
    _, node, th, ev = start_node(tmp_path, auto_tare=False, pre_ignition_s=0)
    try:
        node.handle_cmd({"id": 1, "cmd": "rec_start"})
        assert "auto_tare" not in names(ev) and not node.tare.any()
        assert node._keep_from() is None
    finally:
        node.running = False
        th.join(5)


def test_countdown_choice(tmp_path):
    cfg, node, th, ev = start_node(tmp_path)
    assert cfg["safety"]["countdown_s"] == 5 and cfg["safety"]["countdown_options"] == [5, 10]

    def fire(cid, **kw):
        key = node.handle_cmd({"id": cid, "cmd": "arm", "meta": {}})["key"]
        return node.handle_cmd({"id": cid + 1, "cmd": "fire", "key": key, **kw})
    try:
        for cid, kw, want in ((1, {}, 5), (11, {"countdown": 5}, 5), (21, {"countdown": 10}, 10)):
            assert fire(cid, **kw)["ok"]
            assert node.countdown_end - time.monotonic() == pytest.approx(want, abs=0.3)
            node.handle_cmd({"id": cid + 2, "cmd": "abort"})
        for i, bad in enumerate((0, -1, 7, "5", None, True, [5])):
            cid = 100 + 10 * i
            r = fire(cid, countdown=bad)
            assert not r["ok"] and "not allowed" in r["msg"] and node.state == "ARMED", bad
            node.handle_cmd({"id": cid + 2, "cmd": "abort"})
        assert node.igniter.state is False and "ignition" not in names(ev)
    finally:
        node.running = False
        th.join(5)


@pytest.mark.parametrize("ask, want", [(None, 0.5), (3, 3.0), (0, 0.0)])
def test_time_after_burnout_is_set_per_test(tmp_path, ask, want):
    """Also when it goes past post_fire_s, which is only there for misfires."""
    cfg, node, th, ev = start_node(tmp_path, post_fire_s=4.5)
    cfg["safety"]["countdown_s"] = 1
    try:
        extra = {} if ask is None else {"post_burn_s": ask}
        for i, bad in enumerate((-1, 301, "5", True, None, float("nan"), float("inf"))):
            r = node.handle_cmd({"id": 50 + i, "cmd": "arm", "meta": {}, "post_burn_s": bad})
            assert not r["ok"] and node.state == "SAFE" and not node.rec.active, bad
        key = node.handle_cmd({"id": 1, "cmd": "arm", "meta": {}, **extra})["key"]
        node.handle_cmd({"id": 2, "cmd": "fire", "key": key})
        assert wait_for(lambda: "run_saved" in names(ev), 14)
        t = {e["event"]: e["t"] for e in ev if "t" in e}
        assert t["safe"] - t["burnout"] == pytest.approx(want, abs=0.25)
        assert next(e for e in ev if e["event"] == "safe")["reason"] == "test complete"
    finally:
        node.running = False
        th.join(5)


@pytest.mark.parametrize("mode", ["internal", "external"])
def test_stop_after_ignition(tmp_path, mode):
    cfg, node, th, ev = start_node(tmp_path, mode=mode)
    cfg["safety"]["countdown_s"] = 1

    assert "imp" not in node.status()

    def stop(cid):
        return node.handle_cmd({"id": cid, "cmd": "rec_stop"})
    try:
        ack = node.handle_cmd({"id": 1, "cmd": "arm", "meta": {}, "post_burn_s": 60})
        if mode == "internal":
            assert not stop(2)["ok"] and node.state == "ARMED"          # ABORT is for that
            node.handle_cmd({"id": 3, "cmd": "fire", "key": ack["key"]})
            assert not stop(4)["ok"] and node.state == "COUNTDOWN"
            assert wait_for(lambda: node.state == "FIRING", 3)
            assert not stop(5)["ok"] and node.state == "FIRING"
        assert wait_for(lambda: "burnout" in names(ev), 12)
        r = stop(6)
        assert r["ok"] and node.state == "SAFE" and not node.rec.active
        assert node.igniter.state is False
        assert "run_saved" in names(ev) and r["run"] == node.last_run
        safe = next(e for e in ev if e["event"] == "safe")
        assert safe["reason"] == "test complete (stopped)"
        res = analyze(load_run(str(tmp_path / node.last_run)))
        assert 200 < res["total_impulse_ns"] < 330
        # the live figure, added up at the stand
        assert node.status()["imp"] == pytest.approx(res["total_impulse_ns"], rel=0.04)
        time.sleep(0.5)
        assert names(ev).count("run_saved") == 1
    finally:
        node.running = False
        th.join(5)


# ------------------------------------------------------------------ ignition only

def test_ignition_only_records_nothing(tmp_path):
    cfg, node, th, ev = start_node(tmp_path)
    cfg["safety"]["countdown_s"] = 1
    n = iter(range(1, 100))

    def cmd(c, **kw):
        return node.handle_cmd({"id": next(n), "cmd": c, **kw})
    try:
        # same guards as a recorded test: key, continuity
        ack = cmd("arm", record=False)
        assert ack["ok"] and node.state == "ARMED" and not node.rec.active
        assert not cmd("fire", key=ack["key"] ^ 1)["ok"] and node.state == "ARMED"
        assert not cmd("rec_start")["ok"] and not node.rec.active
        assert cmd("abort")["ok"] and node.state == "SAFE"
        real, node.continuity_ok = node.continuity_ok, lambda: False
        assert not cmd("arm", record=False)["ok"] and node.state == "SAFE"
        node.continuity_ok = real
        # the igniter is on for pulse_s, then straight back to SAFE
        ev.clear()
        key = cmd("arm", record=False)["key"]
        assert cmd("fire", key=key)["ok"]
        assert wait_for(lambda: node.state == "FIRING", 3) and node.igniter.state
        t = time.monotonic()
        assert wait_for(lambda: node.state == "SAFE", 3) and not node.igniter.state
        assert time.monotonic() - t == pytest.approx(cfg["igniter"]["pulse_s"], abs=0.2)
        assert names(ev) == ["armed", "countdown", "ignition", "igniter_off", "safe"]
        assert ev[-1]["reason"] == "ignition done"
        # ABORT while the igniter is on cuts it
        assert cmd("arm", record=False)["msg"] == "NO IGNITER CONTINUITY"      # burnt igniter
        node.continuity_ok = lambda: True                                       # a new one
        key = cmd("arm", record=False)["key"]
        cmd("fire", key=key)
        assert wait_for(lambda: node.state == "FIRING", 3)
        assert cmd("abort")["ok"] and node.state == "SAFE" and not node.igniter.state
        assert not list(Path(tmp_path).iterdir())                    # no file at all
        # not together with a manual recording, and a normal test records again
        assert cmd("rec_start")["ok"] and not cmd("arm", record=False)["ok"]
        cmd("rec_stop")
        assert cmd("arm", meta={})["ok"] and node.rec.active and not node.ign_only
    finally:
        node.running = False
        th.join(5)


def test_ignition_only_disarms_on_link_loss_and_not_with_external_mode(tmp_path):
    cfg, node, th, ev = start_node(tmp_path)
    try:
        node.handle_cmd({"id": 1, "cmd": "arm", "record": False})
        cfg["safety"]["link_timeout_s"] = 0.2
        assert wait_for(lambda: node.state == "SAFE", 2)
        assert ev[-1]["reason"] == "link lost" and not list(Path(tmp_path).iterdir())
    finally:
        node.running = False
        th.join(5)
    cfg, node, th, ev = start_node(tmp_path, mode="external")
    try:
        r = node.handle_cmd({"id": 1, "cmd": "arm", "record": False})
        assert not r["ok"] and "cannot fire" in r["msg"] and node.state == "SAFE"
    finally:
        node.running = False
        th.join(5)


def test_instant_firing_is_for_ignition_only(tmp_path):
    cfg, node, th, ev = start_node(tmp_path)
    try:
        key = node.handle_cmd({"id": 1, "cmd": "arm", "meta": {}})["key"]     # recorded test
        r = node.handle_cmd({"id": 2, "cmd": "fire", "key": key, "countdown": 0})
        assert not r["ok"] and node.state == "ARMED" and not node.igniter.state
        node.handle_cmd({"id": 3, "cmd": "abort"})
        assert wait_for(lambda: "run_saved" in names(ev), 5)      # it records 1 s more
        ev.clear()
        key = node.handle_cmd({"id": 4, "cmd": "arm", "record": False})["key"]
        for i, bad in enumerate((False, None, "0", -1, 0.5)):
            assert not node.handle_cmd({"id": 10 + i, "cmd": "fire", "key": key,
                                        "countdown": bad})["ok"] and node.state == "ARMED"
        assert not node.handle_cmd({"id": 20, "cmd": "fire", "key": 1, "countdown": 0})["ok"]
        r = node.handle_cmd({"id": 21, "cmd": "fire", "key": key, "countdown": 0})
        assert r["ok"] and node.igniter.state and node.state == "FIRING"      # already on
        assert node.handle_cmd({"id": 21, "cmd": "fire", "key": key, "countdown": 0}) is r
        assert wait_for(lambda: node.state == "SAFE", 3) and not node.igniter.state
        assert names(ev) == ["armed", "ignition", "igniter_off", "safe"]
        # a check that fails at the last moment still stops it
        node.continuity_ok = lambda: True
        key = node.handle_cmd({"id": 30, "cmd": "arm", "record": False})["key"]
        cfg["safety"]["link_timeout_s"] = -1
        r = node.handle_cmd({"id": 31, "cmd": "fire", "key": key, "countdown": 0})
        assert not r["ok"] and node.state == "SAFE" and not node.igniter.state
    finally:
        node.running = False
        th.join(5)
