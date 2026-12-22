"""Arming switch with servo, SHIFT relay, and the "Hold SHIFT" / "Hands free" countdown."""
import threading
import time

import pytest

from staticfire.config import load_config, validate
from staticfire.stand import StandNode
from staticfire.station_client import CommandError, StationClient
from test_backends import _NullTransport, fake_ljm, t7_cfg  # noqa: F401
from test_direct import ROOT, wait_for
from test_system import free_port


class Rig:
    """A simulated stand with the arming hardware, and someone's finger on SHIFT."""

    def __init__(self, tmp_path, **arming):
        cfg = self.cfg = load_config(ROOT / "config.t7.example.toml")
        cfg["recording"].update(data_dir=str(tmp_path), post_burn_s=0.3)
        cfg["arming"].update({"shift_line": "FIO3", "servo_line": "FIO2", "switch_line": "EIO0",
                              "servo_move_s": 0.2, **arming})
        cfg["safety"].update(link_timeout_s=1000, countdown_options=[1, 2, 5])
        cfg["igniter"]["pulse_s"] = 0.6
        cfg["screen"]["enabled"] = False
        validate(cfg)
        self.node = n = StandNode(cfg, simulate=True, transport=_NullTransport())
        n.last_hb = time.monotonic()
        self.ev = []
        send = n.send_event
        n.send_event = lambda e: (self.ev.append(e), send(e))
        self.arm_hw, self.id, self.key, self.finger = n.arming, 0, None, False
        self.th = threading.Thread(target=n.run, daemon=True)
        self.th.start()
        threading.Thread(target=self._beat, daemon=True).start()
        time.sleep(0.7)

    def _beat(self):
        while self.th.is_alive():
            if self.finger:
                self.node._on_hold(self.key)
            time.sleep(0.1)

    def cmd(self, cmd, **kw):
        self.id += 1
        return self.node.handle_cmd({"id": self.id, "cmd": cmd, **kw})

    def arm(self, record=False):
        r = self.cmd("arm", record=record, meta={})
        self.key = r.get("key")
        return r

    def hold(self, on):
        self.finger = on
        self.node._on_hold(self.key if on else 0)

    def fire(self, cd=1, mode="hold", **kw):
        return self.cmd("fire", key=self.key, countdown=cd, mode=mode, **kw)

    def ready(self):
        assert self.arm()["ok"]
        assert wait_for(lambda: self.arm_hw.on, 1.5)

    def reason(self):
        return next((e["reason"] for e in reversed(self.ev) if e["event"] == "safe"), "")

    def safe(self, s=2.0):
        """SAFE, with everything in the igniter circuit open."""
        return wait_for(lambda: self.node.state == "SAFE" and not self.node.igniter.state
                        and not self.relay and not self.arm_hw.dev.toggle, s)

    @property
    def relay(self):
        return self.arm_hw.relay.state

    @property
    def lit(self):
        return self.node.igniter.fire_time is not None


@pytest.fixture
def rig(tmp_path):
    made = []

    def f(**kw):
        made.append(Rig(tmp_path, **kw))
        return made[-1]
    yield f
    for r in made:
        r.node.running = False
        r.th.join(5)


def test_switch_and_shift_relay_follow(rig):
    r = rig()
    assert r.arm_hw.on is False and not r.relay
    r.finger = True                                          # SHIFT before arming: nothing
    time.sleep(0.2)
    assert not r.relay
    r.finger = False
    r.ready()
    assert not r.relay and r.node.status()["sw"] is True
    r.hold(True)
    assert wait_for(lambda: r.relay, 0.3) and not r.lit
    r.hold(False)
    assert wait_for(lambda: not r.relay, 0.3) and r.node.state == "ARMED"
    r.node._on_hold(r.key + 1)                               # not the key of this arming
    time.sleep(0.1)
    assert not r.relay
    r.cmd("abort")
    assert r.safe()


def test_fire_needs_shift_even_when_it_arrives_late(rig):
    r = rig()
    r.ready()
    for cd, mode in ((1, "hold"), (1, "free"), (0, "free"), (1, None)):
        a = r.fire(cd, mode)
        assert not a["ok"] and "SHIFT" in a["msg"] and r.node.state == "ARMED"
    assert not r.fire(1, "nonsense")["ok"] and not r.lit


@pytest.mark.parametrize("told", [True, False])
def test_letting_go_aborts_a_hold_countdown(rig, told):
    r = rig()
    r.ready()
    r.hold(True)
    assert r.fire(2)["mode"] == "hold"
    time.sleep(1.0)
    assert r.node.state == "COUNTDOWN" and r.relay
    t = time.monotonic()
    if told:
        r.hold(False)
    else:
        r.finger = False                                     # the radio went quiet
    assert wait_for(lambda: r.node.state == "SAFE", 1)
    took = time.monotonic() - t
    assert took < 0.15 if told else 0.3 < took < 0.75
    assert r.safe()
    assert r.reason() == ("SHIFT released" if told else "SHIFT signal lost")
    time.sleep(1.2)                                          # past the old T-0
    assert not r.lit


def test_holding_until_ignition_fires_and_letting_go_then_is_fine(rig):
    r = rig()
    r.ready()
    r.hold(True)
    assert r.fire(1)["ok"]
    assert wait_for(lambda: r.node.state == "FIRING", 2) and r.relay and r.lit
    t = time.monotonic()
    r.hold(False)
    assert wait_for(lambda: r.node.state != "FIRING", 2)
    assert time.monotonic() - t > 0.4                        # the full pulse
    assert r.safe()


def test_hands_free(rig):
    r = rig()
    r.ready()
    r.hold(True)
    assert r.fire(2, "free")["mode"] == "free"
    r.hold(False)
    time.sleep(1.2)
    assert r.node.state == "COUNTDOWN" and r.relay
    r.cmd("abort")                                           # the big button
    assert r.safe() and not r.lit
    r.ready()
    r.hold(True)
    r.fire(1, "free")
    r.hold(False)
    assert wait_for(lambda: r.lit, 2) and r.safe()


def test_instant(rig):
    r = rig()
    r.ready()
    r.hold(True)
    assert r.fire(0, "free")["ok"] and r.node.igniter.state and r.relay and r.lit


def test_recorded_test_opens_everything_after_the_pulse(rig):
    r = rig()
    assert r.arm(record=True)["ok"] and wait_for(lambda: r.arm_hw.on, 1.5)
    r.hold(True)
    r.fire(1)
    assert wait_for(lambda: r.node.state == "POSTFIRE", 3)
    assert wait_for(lambda: not r.relay and not r.arm_hw.dev.toggle, 1)
    assert r.node.rec.active                                 # still recording the burn


def test_switch_flipped_off_by_hand_disarms(rig):
    r = rig()
    r.ready()
    r.hold(True)
    r.fire(2)
    r.arm_hw.dev.toggle = False
    assert wait_for(lambda: "by hand" in r.reason(), 0.6)
    assert r.safe() and not r.lit


def test_servo_that_does_not_move_the_switch(rig):
    r = rig()
    r.arm_hw.dev.jammed = True
    assert r.arm()["ok"]
    r.hold(True)
    a = r.fire(1)
    assert not a["ok"] and "not on yet" in a["msg"]
    assert wait_for(lambda: "did not turn on" in r.reason(), 2) and r.node.state == "SAFE"


def test_switch_without_a_servo(rig):
    r = rig(servo_line="")
    a = r.arm()
    assert not a["ok"] and "switch" in a["msg"]
    r.arm_hw.dev.toggle = True
    assert wait_for(lambda: r.arm_hw.on, 1) and r.arm()["ok"]


def test_a_failing_line_disarms(rig):
    r = rig()
    r.ready()

    def broken(*a):
        raise OSError("unplugged")
    r.arm_hw.dev.read = broken
    assert wait_for(lambda: "unplugged" in r.reason(), 1) and r.node.state == "SAFE"
    time.sleep(0.1)
    assert "unplugged" in r.node.status()["daq_err"] and not r.arm()["ok"]


def test_on_the_t7(fake_ljm, tmp_path):                      # noqa: F811
    cfg = t7_cfg(tmp_path)
    cfg["arming"].update(shift_line="fio3", servo_line="FIO2", servo_move_s=0.1)
    cfg["screen"]["enabled"] = False
    validate(cfg)
    node = StandNode(cfg, transport=_NullTransport())
    lines = [e[1] for e in fake_ljm.log if e[1][:3] == "FIO"]
    assert lines[0] == "FIO0"                                # the igniter off before all else
    g = fake_ljm.regs
    assert g["DIO_EF_CLOCK0_ROLL_VALUE"] == 1_600_000 and g["DIO2_EF_CONFIG_A"] == 1100 * 80
    th = threading.Thread(target=node.run, daemon=True)
    th.start()
    assert wait_for(lambda: g["DIO2_EF_ENABLE"] == 0, 2)     # off, aside, then no signal
    assert g["DIO2_EF_CONFIG_A"] == 1500 * 80
    time.sleep(0.4)
    node.last_hb = time.monotonic()
    key = node.handle_cmd({"id": 1, "cmd": "arm", "record": False})["key"]
    assert g["DIO2_EF_CONFIG_A"] == 1900 * 80 and g["DIO2_EF_ENABLE"] == 1
    node._on_hold(key)
    assert wait_for(lambda: fake_ljm.dio_dir["FIO3"] == "out", 0.3)
    assert fake_ljm.dio_val["FIO3"] == 0 and fake_ljm.dio_dir["FIO0"] == "in"
    assert wait_for(lambda: fake_ljm.dio_dir["FIO3"] == "in", 1)          # no more signs of SHIFT
    n = len(fake_ljm.log)
    node.running = False                                     # closed while armed
    th.join(5)
    pos = [e[2] for e in fake_ljm.log[n:] if e[1] == "DIO2_EF_CONFIG_A"]
    assert pos[-2:] == [1100 * 80, 1500 * 80] and not fake_ljm.open


def test_config(tmp_path):
    def bad(match, base="config.t7.example.toml", **a):
        cfg = load_config(ROOT / base)
        cfg["arming"].update(a)
        with pytest.raises(ValueError, match=match):
            validate(cfg)
    bad("same line", shift_line="FIO0")
    bad("same line", shift_line="FIO3", switch_line="fio3")
    bad("servo", servo_line="FIO1")
    bad("different", servo_line="FIO2", servo_on_us=1500)
    bad("like", shift_line="AIN3")
    bad("T7", base="config.example.toml", shift_line="FIO3")
    cfg = load_config(ROOT / "config.t7.example.toml")       # another system fires
    cfg["arming"].update(servo_line="FIO2")
    cfg["igniter"]["mode"] = "external"
    validate(cfg)
    n = StandNode({**cfg, "recording": {**cfg["recording"], "data_dir": str(tmp_path)}},
                  simulate=True, transport=_NullTransport())
    assert n.arming is None
    n.shutdown()


def test_over_the_link(tmp_path):
    cfg = load_config(ROOT / "config.example.toml")          # no arming hardware at all
    cfg["radio"].update(type="udp", port=free_port(), stand_host="127.0.0.1")
    cfg["recording"]["data_dir"] = str(tmp_path / "a")
    cfg["station"]["data_dir"] = str(tmp_path / "b")
    cfg["screen"]["enabled"] = False
    node = StandNode(cfg, simulate=True)
    th = threading.Thread(target=node.run, daemon=True)
    th.start()
    cl = StationClient(cfg)
    cl.start()
    try:
        assert wait_for(lambda: cl.link_ok and node.continuity_ok(), 5)
        cl.arm({}, record=False)
        with pytest.raises(CommandError, match="SHIFT"):
            cl.fire(5, "hold")
        cl.set_hold(True)
        cl.fire(5, "hold")
        time.sleep(1.5)
        assert node.state == "COUNTDOWN"
        cl.set_hold(False)
        assert wait_for(lambda: node.state == "SAFE", 0.3)
        assert wait_for(lambda: cl.status.get("state") == "SAFE", 2)
        # a stand program from before "Hold SHIFT": it would not notice letting go
        cl.arm({}, record=False)
        do = node._do_cmd
        node._do_cmd = lambda c, m: {k: v for k, v in do(c, m).items() if k != "mode"}
        cl.set_hold(True)
        with pytest.raises(CommandError, match="too old"):
            cl.fire(5, "hold")
        assert wait_for(lambda: node.state == "SAFE", 1) and node.igniter.fire_time is None
    finally:
        cl.stop()
        node.running = False
        th.join(5)
