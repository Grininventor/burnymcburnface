"""Exercise the real-hardware backends against fake driver modules.

These check that we configure the devices the way their APIs expect and
that the fire line behaves safely. They can't prove the real hardware
works: do a dry run (no igniter) on the bench for that."""
import sys
import threading
import time
import types
from pathlib import Path

import numpy as np
import pytest

from staticfire.config import load_config
from staticfire.hardware import DaqMissing, make_hardware, volts_to_eng

ROOT = Path(__file__).resolve().parents[1]


# =================================================================== fake LJM

class FakeLJM:
    DUMMY = -9999.0

    def __init__(self, n_lost_every=0):
        self.regs: dict[str, float] = {}
        self.dio_dir: dict[str, str] = {}      # line -> "in" / "out"
        self.dio_val: dict[str, int] = {}
        self.log: list[tuple] = []
        self.streaming = False
        self.n_lost_every = n_lost_every
        self.reads = 0
        self.open = True

    # --- API subset used by hardware.py
    def openS(self, dtype, conn, ident):
        assert dtype == "T7"
        return 7

    def getHandleInfo(self, h):
        return (7, 1, 470012345, 0, 0, 64)

    def numberToIP(self, n):
        return "0.0.0.0"

    def eWriteName(self, h, name, value):
        self.log.append(("w", name, value))
        if name[:3] in ("FIO", "EIO", "CIO", "MIO"):
            self.dio_dir[name] = "out"
            self.dio_val[name] = int(value)
        else:
            self.regs[name] = value

    def eReadName(self, h, name):
        self.log.append(("r", name))
        if name[:3] in ("FIO", "EIO", "CIO", "MIO"):
            self.dio_dir[name] = "in"          # T7: reading a DIO makes it an input
            return 1.0
        return self.regs.get(name, 0.0)

    def eWriteNames(self, h, n, names, values):
        assert n == len(names) == len(values)
        for k, v in zip(names, values):
            self.regs[k] = v

    def namesToAddresses(self, n, names):
        return [int(x[3:]) * 2 for x in names], [3] * n

    def eStreamStart(self, h, scans_per_read, n, addrs, rate):
        if self.streaming:
            raise RuntimeError("STREAM_IS_ACTIVE")
        self.streaming = True
        self.spr, self.nch, self.rate = scans_per_read, n, rate
        self.t_start = time.monotonic()
        self.reads, self.addrs = 0, list(addrs)
        return rate

    def eStreamRead(self, h):
        if not self.streaming:
            raise RuntimeError("STREAM_NOT_RUNNING")
        self.reads += 1
        target = self.t_start + self.reads * self.spr / self.rate
        d = target - time.monotonic()
        if d > 0:
            time.sleep(d)
        a = np.zeros((self.spr, self.nch))
        a[:, 0] = 0.0002          # thrust bridge, 0.2 mV
        a[:, 1] = 0.5             # pressure at 0 bar
        if self.nch > 2:
            a[:, 2] = 2.4         # continuity OK
        if self.n_lost_every and self.reads % self.n_lost_every == 0:
            a[:3, :] = self.DUMMY
        return a.ravel().tolist(), 0, 0

    def eStreamStop(self, h):
        if not self.streaming:
            raise RuntimeError("STREAM_NOT_RUNNING")
        self.streaming = False

    def close(self, h):
        self.open = False


@pytest.fixture
def fake_ljm(monkeypatch):
    fake = FakeLJM()
    pkg = types.ModuleType("labjack")
    pkg.ljm = fake
    monkeypatch.setitem(sys.modules, "labjack", pkg)
    monkeypatch.setitem(sys.modules, "labjack.ljm", fake)
    return fake


def t7_cfg(tmp_path):
    cfg = load_config(ROOT / "config.t7.example.toml")
    cfg["recording"]["data_dir"] = str(tmp_path / "stand")
    cfg["station"]["data_dir"] = str(tmp_path / "station")
    return cfg


def cb37_config(tmp_path):
    """The example, with the thermocouples of the CB37 board that are commented out in it."""
    text = (ROOT / "config.t7.example.toml").read_text(encoding="utf-8")
    a, b = text.index('# [[channels]]\n# name       = "tc1"'), text.index("[igniter]")
    lines = [x[2:] if x.startswith("# ") and not x.startswith("# --") else x
             for x in text[a:b].splitlines()]
    p = tmp_path / "cb37.toml"
    p.write_text(text[:a] + "\n".join(lines) + "\n" + text[b:], encoding="utf-8")
    return p


def test_t7_alone_is_enough():
    """No channel or line of the example needs a terminal board."""
    cfg = load_config(ROOT / "config.t7.example.toml")
    used = [c["physical"] for c in cfg["channels"]]
    assert sorted(used) == ["AIN0", "AIN1", "AIN2", "AIN3"]
    assert {c["terminal"] for c in cfg["channels"]} == {"rse"}


def test_t7_configures_channels(fake_ljm, tmp_path):
    cfg = t7_cfg(tmp_path)
    for name, ain, term in (("thrust", "AIN0", "diff"), ("pressure", "AIN2", "diff"),
                            ("pressure2", "AIN12", "diff"), ("continuity", "AIN4", "rse")):    # with a CB37
        next(c for c in cfg["channels"] if c["name"] == name).update(physical=ain, terminal=term)
    daq, ig = make_hardware(cfg, simulate=False)
    r = fake_ljm.regs
    assert r["AIN0_RANGE"] == 10.0 and r["AIN0_NEGATIVE_CH"] == 1     # differential
    assert r["AIN2_RANGE"] == 10.0 and r["AIN2_NEGATIVE_CH"] == 3
    assert r["AIN4_NEGATIVE_CH"] == 199                               # single-ended
    assert r["STREAM_TRIGGER_INDEX"] == 0 and r["STREAM_CLOCK_SOURCE"] == 0
    # fire line set SAFE (input / floating) before anything else
    first_dio = next(e for e in fake_ljm.log if e[1] == "FIO0")
    assert first_dio == ("r", "FIO0")
    assert fake_ljm.dio_dir["FIO0"] == "in"
    daq.start()
    t0, v = daq.read_block()
    assert v.shape == (daq.block, len(cfg["channels"])) and t0 == 0
    assert np.allclose(v[:, 1], 0.5)
    t1, _ = daq.read_block()
    assert t1 == pytest.approx(daq.block / daq.rate)
    daq.stop()
    ig.close()
    assert not fake_ljm.open


def test_t7_example_channels(tmp_path):
    chans = load_config(cb37_config(tmp_path))["channels"]
    used = []
    for c in chans:
        n = int(c["physical"][3:])
        used += [n, n + 1] if c["terminal"] == "diff" else [n]
    assert len(used) == len(set(used)) and max(used) <= 13        # no input used twice
    tcs = [c for c in chans if c["name"].startswith("tc")]
    assert len(tcs) == 6 and sum(c["unit"] == "bar" for c in chans) == 2
    volts = np.array([[1.25, 2.25, 4.75, 1.25, 1.25, 1.25]])      # 0, 200, 700 degC
    assert np.allclose(volts_to_eng(volts, tcs), [[0, 200, 700, 0, 0, 0]])


def test_t7_open_drain_fire_line(fake_ljm, tmp_path):
    cfg = t7_cfg(tmp_path)
    _, ig = make_hardware(cfg, simulate=False)
    ig.set(True)
    assert fake_ljm.dio_dir["FIO0"] == "out" and fake_ljm.dio_val["FIO0"] == 0   # LOW = fire
    assert ig.state is True
    ig.set(False)
    assert fake_ljm.dio_dir["FIO0"] == "in"                                      # floating
    assert ig.state is False


def test_t7_push_pull_and_active_high(fake_ljm, tmp_path):
    cfg = t7_cfg(tmp_path)
    cfg["igniter"]["open_drain"] = False
    _, ig = make_hardware(cfg, simulate=False)
    assert fake_ljm.dio_val["FIO0"] == 1                      # active-low OFF = HIGH
    ig.set(True)
    assert fake_ljm.dio_val["FIO0"] == 0
    cfg["igniter"]["active_low"] = False
    _, ig2 = make_hardware(cfg, simulate=False)
    assert fake_ljm.dio_val["FIO0"] == 0                      # active-high OFF = LOW
    ig2.set(True)
    assert fake_ljm.dio_val["FIO0"] == 1


def test_t7_restarts_stale_stream_and_marks_lost_samples(fake_ljm, tmp_path):
    fake_ljm.streaming = True            # left running by a crashed program
    fake_ljm.n_lost_every = 2
    cfg = t7_cfg(tmp_path)
    daq, ig = make_hardware(cfg, simulate=False)
    daq.start()
    daq.read_block()
    _, v = daq.read_block()
    assert np.isnan(v[:3]).all() and np.isfinite(v[3:]).all()
    assert daq.lost == 3
    daq.stop()


def test_t7_igniter_write_failure_is_reported(fake_ljm, tmp_path):
    cfg = t7_cfg(tmp_path)
    _, ig = make_hardware(cfg, simulate=False)

    def boom(*a):
        raise RuntimeError("LJME_RECONNECT_FAILED")
    fake_ljm.eWriteName = boom
    ig.set(True)
    assert ig.state is False and "RECONNECT" in ig.error


def test_t7_config_validation(tmp_path):
    cfg = t7_cfg(tmp_path)
    from staticfire.config import validate
    cfg["channels"][0]["range_v"] = 5.0
    with pytest.raises(ValueError, match="T7 range"):
        validate(cfg)
    cfg = t7_cfg(tmp_path)
    cfg["igniter"]["fire_line"] = "Dev1/port0/line0"
    with pytest.raises(ValueError, match="FIO0"):
        validate(cfg)
    cfg = t7_cfg(tmp_path)
    cfg["daq"]["backend"] = "ni6008"            # an old config
    with pytest.raises(ValueError, match="daq.backend"):
        validate(cfg)


def test_t7_full_fire_through_stand(fake_ljm, tmp_path):
    """Stand node on the (fake) T7: arm, fire, check the fire line timeline."""
    from staticfire.stand import StandNode
    cfg = t7_cfg(tmp_path)
    cfg["safety"]["countdown_s"] = 0.5
    cfg["recording"]["post_fire_s"] = 1.0
    node = StandNode(cfg, simulate=False, transport=_NullTransport())
    th = threading.Thread(target=node.run, daemon=True)
    th.start()
    time.sleep(0.5)
    node.last_hb = time.monotonic()
    ack = node.handle_cmd({"id": 1, "cmd": "arm", "meta": {"motor": "t7"}})
    assert ack["ok"], ack
    ack = node.handle_cmd({"id": 2, "cmd": "fire", "key": ack["key"]})
    assert ack["ok"], ack
    for _ in range(40):
        node.last_hb = time.monotonic()
        time.sleep(0.1)
    node.running = False
    th.join(2)
    fio = [e for e in fake_ljm.log if e[1] == "FIO0"]
    fires = [e for e in fio if e[0] == "w" and e[2] == 0]
    assert len(fires) >= 1                          # pulled LOW once to fire
    assert fio[-1][0] == "r"                        # and left floating (safe) at the end
    runs = list((tmp_path / "stand").glob("run_*.npz"))
    assert runs, "run file saved"


class LJMError(Exception):
    def __init__(self, code):
        super().__init__(f"LJM library error code {code}")
        self.errorCode = code


def test_unplugged_and_plugged_in_again(fake_ljm, tmp_path):
    """The stand starts without the T7, says so, and uses it as soon as it is there."""
    from staticfire.stand import run_stand
    cfg = t7_cfg(tmp_path)
    plugged = False
    real_open, real_read = fake_ljm.openS, fake_ljm.eStreamRead

    def gone():
        if not plugged:
            fake_ljm.streaming = False
            raise LJMError(1263)

    def open_(*a):
        if not plugged:
            raise LJMError(1227)
        return real_open(*a)
    fake_ljm.openS = open_
    fake_ljm.eStreamRead = lambda h: (gone(), real_read(h))[1]
    nodes = []
    th = threading.Thread(target=run_stand, daemon=True,
                          args=(cfg, False, _NullTransport, nodes.append))
    th.start()

    def wait(cond, s=8):
        end = time.monotonic() + s
        while time.monotonic() < end:
            if nodes:
                nodes[-1].last_hb = time.monotonic()
                if cond(nodes[-1]):
                    return True
            time.sleep(0.02)
        return False

    def live(n):
        return n.running and not n.daq_error and len(n._hist) > 500 and n.status()["vals"]
    try:
        assert wait(lambda n: n.running and n.status()["daq_err"] == "DAQ not connected")
        n = nodes[-1]
        assert n.status()["vals"] == [] and n.status()["state"] == "SAFE"
        for cmd in ("arm", "rec_start"):
            ack = n.handle_cmd({"id": hash(cmd), "cmd": cmd, "meta": {}})
            assert not ack["ok"] and ack["msg"] == "DAQ not connected"
        assert n.handle_cmd({"id": 5, "cmd": "set_sensors", "sensors": {"thrust": "LC-1kN"}})["ok"]
        time.sleep(0.3)
        assert nodes[-1] is n                                       # it does not restart for nothing
        plugged = True
        assert wait(live)
        n = nodes[-1]
        assert n.status()["sensors"]["thrust"] == "LC-1kN"          # still the one chosen
        assert not n.igniter.state and fake_ljm.dio_dir["FIO0"] == "in"
        assert n.handle_cmd({"id": 6, "cmd": "arm", "meta": {}})["ok"]
        time.sleep(0.3)
        plugged = False                                             # pulled out while armed
        assert wait(lambda m: m is not n and m.running and m.daq_error == "DAQ not connected")
        assert nodes[-1].state == "SAFE" and nodes[-1].last_run     # what was recorded is saved
        assert (tmp_path / "stand" / nodes[-1].last_run).exists()
        plugged = True
        assert wait(live) and nodes[-1].state == "SAFE"
    finally:
        nodes[-1].running = False
        th.join(5)
    assert not th.is_alive()


def test_t7check_reads_without_touching_dio(fake_ljm, capsys):
    from staticfire import t7check
    fake_ljm.regs.update(HARDWARE_INSTALLED=15, FIRMWARE_VERSION=1.03,
                         TEMPERATURE_DEVICE_K=300.0)
    cfg_path = str(ROOT / "config.t7.example.toml")
    assert t7check.main(["--config", cfg_path, "--seconds", "0.2"]) == 0
    out = capsys.readouterr().out
    assert "T7-Pro, serial 470012345, connected by USB" in out
    assert "pressure" in out and "+0.5000 V" in out and "OK:" in out
    assert not [e for e in fake_ljm.log if e[1][:3] in ("FIO", "EIO", "CIO", "MIO")]
    assert not fake_ljm.open and not fake_ljm.streaming
    fake_ljm.n_lost_every = 2
    assert t7check.main(["--config", cfg_path, "--seconds", "0.2"]) == 1


def test_t7_missing_driver_and_missing_device(fake_ljm, tmp_path):
    from staticfire.hardware import T7Device

    def not_found(*a):
        raise RuntimeError("LJME_DEVICE_NOT_FOUND")
    fake_ljm.openS = not_found
    with pytest.raises(RuntimeError, match="cannot open the T7.*NOT_FOUND"):
        T7Device(t7_cfg(tmp_path))

    def claimed(*a):
        e = Exception("CLAIMED_BY_ANOTHER_PROCESS")
        e.errorCode = 1230
        raise e
    fake_ljm.openS = claimed
    with pytest.raises(DaqMissing, match="another program is using the T7"):
        T7Device(t7_cfg(tmp_path))
    fake_ljm._staticLib = None           # what labjack-ljm does without the driver
    with pytest.raises(RuntimeError, match="driver is not installed"):
        T7Device(t7_cfg(tmp_path))
    fake_ljm._loadLibrary = lambda: None
    with pytest.raises(RuntimeError, match="driver is not installed"):
        T7Device(t7_cfg(tmp_path))
    fake_ljm._loadLibrary = object       # installed while the program is running
    with pytest.raises(DaqMissing, match="another program"):
        T7Device(t7_cfg(tmp_path))


def test_direct_mode_records_t7_and_cannot_fire(fake_ljm, tmp_path):
    """Stand + station client on one computer, over the local loopback."""
    from staticfire.direct import direct_config
    from staticfire.stand import StandNode
    from staticfire.station_client import StationClient
    cfg = direct_config(str(ROOT / "config.t7.example.toml"))      # an internal-mode config
    cfg["recording"]["data_dir"] = str(tmp_path / "stand")
    cfg["station"]["data_dir"] = str(tmp_path / "station")
    node = StandNode(cfg)
    th = threading.Thread(target=node.run, daemon=True)
    th.start()
    client = StationClient(cfg)
    got = []
    client.on_telem.append(lambda t, d: got.append(d))
    client.start()
    time.sleep(1.5)
    assert client.link_ok and got
    client.command("arm", meta={"motor": "bench"})
    time.sleep(1.0)
    node.running = False
    th.join(5)
    client.stop()
    assert list((tmp_path / "stand").glob("run_*.npz"))
    assert not [e for e in fake_ljm.log if e[1][:3] in ("FIO", "EIO", "CIO", "MIO")]


class _NullTransport:
    def write(self, data): pass
    def read(self, timeout=0.05):
        time.sleep(timeout)
        return b""
    def close(self): pass


def test_t7_external_mode_never_touches_dio(fake_ljm, tmp_path):
    cfg = t7_cfg(tmp_path)
    cfg["igniter"]["mode"] = "external"
    cfg["igniter"]["fire_line"] = "not used"
    from staticfire.config import validate
    validate(cfg)
    daq, ig = make_hardware(cfg, simulate=False)
    assert not [e for e in fake_ljm.log if e[1][:3] in ("FIO", "EIO", "CIO", "MIO")]
    with pytest.raises(RuntimeError):
        ig.set(True)
    ig.set(False)
    ig.close()
    assert not fake_ljm.open
