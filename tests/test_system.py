import os
import random
import socket
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from staticfire import protocol as P
from staticfire.analysis import analyze, motor_class, write_report
from staticfire.config import load_config
from staticfire.runfile import export_csv, load_run
from staticfire.stand import StandNode
from staticfire.station_client import CommandError, StationClient
from staticfire.transport import UdpTransport

ROOT = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------ protocol

def test_cobs_roundtrip_fuzz():
    rng = random.Random(1)
    for n in list(range(0, 600)) + [254, 255, 256, 508, 509]:
        data = bytes(rng.choice([0, 0, 1, 255, rng.randrange(256)]) for _ in range(n))
        enc = P.cobs_encode(data)
        assert 0 not in enc
        assert P.cobs_decode(enc) == data


def test_decoder_resyncs_after_garbage():
    dec = P.FrameDecoder()
    f1 = P.encode_json(P.Msg.CMD, 7, {"cmd": "ping"})
    f2 = P.encode_frame(P.Msg.HEARTBEAT, 8)
    bad = bytearray(P.encode_json(P.Msg.CMD, 9, {"cmd": "fire"}))
    bad[3] ^= 0x40  # corrupt
    stream = b"\x13\x37garbage" + f1 + bytes(bad) + f2
    frames = []
    for i in range(0, len(stream), 3):
        frames += dec.feed(stream[i:i + 3])
    assert [f.seq for f in frames] == [7, 8]
    assert dec.bad_frames >= 1


def test_telem_pack():
    d = np.random.rand(5, 3).astype("f4")
    t, out = P.unpack_telem(P.pack_telem(12.5, 0.02, d))
    assert np.allclose(out, d) and np.allclose(t, 12.5 + 0.02 * np.arange(5))


def test_motor_class():
    assert motor_class(2.4) == "A"
    assert motor_class(150) == "G"
    assert motor_class(200) == "H"
    assert motor_class(321) == "I"


# ------------------------------------------------------------------ end to end

class LossyUdp(UdpTransport):
    """Drops / corrupts a fraction of datagrams, like a marginal radio link."""

    def __init__(self, *a, loss=0.0, corrupt=0.0, **kw):
        super().__init__(*a, **kw)
        self.loss, self.corrupt = loss, corrupt
        self.rng = random.Random(42)

    def _write(self, data):
        if self.rng.random() < self.loss:
            return
        if self.rng.random() < self.corrupt and len(data) > 4:
            b = bytearray(data)
            b[self.rng.randrange(len(b) - 1)] ^= 0x55
            data = bytes(b)
        super()._write(data)


def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def base_cfg(tmp_path):
    cfg = load_config(ROOT / "config.t7.example.toml")
    cfg["daq"]["rate_hz"] = 1000
    cfg["safety"]["countdown_s"] = 1
    cfg["recording"]["post_fire_s"] = 3.5
    cfg["recording"]["post_burn_s"] = 0.5       # small files: the test link is slow
    cfg["recording"]["data_dir"] = str(tmp_path / "stand")
    cfg["station"]["data_dir"] = str(tmp_path / "station")
    return cfg


def start_system(cfg):
    port = free_port()
    loss = float(os.environ.get("SF_TEST_LOSS", "0.05"))
    stand_tx = LossyUdp("127.0.0.1", port, True, loss=loss, corrupt=0.02)
    station_tx = LossyUdp("127.0.0.1", port, False, loss=loss, corrupt=0.02)
    node = StandNode(cfg, simulate=True, transport=stand_tx)
    th = threading.Thread(target=node.run, daemon=True)
    th.start()
    cl = StationClient(cfg, transport=station_tx)
    cl.start()
    deadline = time.time() + 5
    while not cl.status and time.time() < deadline:
        time.sleep(0.05)
    time.sleep(0.5)   # let the DAQ deliver data (continuity reads 0 V until then)
    return node, th, cl


@pytest.fixture
def system(tmp_path):
    cfg = base_cfg(tmp_path)
    node, th, cl = start_system(cfg)
    yield cfg, node, cl
    cl.stop()
    node.running = False
    th.join(2)


@pytest.fixture
def ext_system(tmp_path, request):
    """External ignition mode; the simulator plays the separate firing system,
    which fires countdown_s after the test is started."""
    cfg = base_cfg(tmp_path)
    cfg["igniter"]["mode"] = "external"
    cfg["safety"]["countdown_s"] = 1.5
    sense = getattr(request, "param", True)
    if sense:
        cfg["channels"].append({"name": "ign_sense", "unit": "V", "physical": "AIN4",
                                "terminal": "rse", "range_v": 10.0, "scale": 1.0,
                                "offset_v": 0.0, "plot": False})
        cfg["igniter"]["ignition_sense_channel"] = "ign_sense"
    from staticfire.config import validate
    validate(cfg)
    node, th, cl = start_system(cfg)
    yield cfg, node, cl
    cl.stop()
    node.running = False
    th.join(2)


def test_full_static_fire(system):
    cfg, node, cl = system
    events, telem = [], []
    cl.on_event.append(events.append)
    cl.on_telem.append(lambda t, d: telem.append(d))
    assert cl.status["state"] == "SAFE"

    # cannot fire without arming
    with pytest.raises(CommandError):
        cl.command("fire", key=123)

    time.sleep(1.0)
    cl.command("tare")
    cl.arm({"motor": "TEST-H", "prop_mass_g": 120.0, "throat_mm": 8.0})
    assert node.state == "ARMED"
    # wrong key refused
    with pytest.raises(CommandError):
        cl.command("fire", key=cl.arm_key + 1)
    time.sleep(1.0)           # pre-fire baseline
    cl.fire()
    t_end = time.time() + 15
    while not any(e["event"] == "run_saved" for e in events) and time.time() < t_end:
        time.sleep(0.1)
    names = [e["event"] for e in events]
    assert "ignition" in names and "igniter_off" in names and "run_saved" in names, names
    assert node.state == "SAFE" and node.igniter.state is False
    assert len(telem) > 20

    run_name = next(e["name"] for e in events if e["event"] == "run_saved")
    assert run_name in [r["name"] for r in cl.list_runs()]
    path = cl.download(run_name)
    run = load_run(path)
    assert run["meta"]["motor"] == "TEST-H"
    res = analyze(run, 0.120, 8.0)
    # simulator motor: ~140 N avg, ~1.9 s burn -> ~ 270 N s, "H"/"I" boundary
    assert 200 < res["total_impulse_ns"] < 330, res["total_impulse_ns"]
    assert res["motor_class"] in ("H", "I")
    assert 150 < res["isp_s"] < 300
    assert 0.2 < res["ignition_delay_s"] < 0.6
    assert res["c_star_m_s"] > 0 and 1.3 < res["cf_avg"] < 1.6
    out = write_report(run, res)
    for p in out.values():
        assert Path(p).exists()

    # live backup over radio exists and is analysable too
    live = Path(cfg["station"]["data_dir"]) / f"{run_name[:-4]}_live.csv"
    assert live.exists()
    lrun = load_run(live)
    lres = analyze(lrun, 0.120)
    assert abs(lres["total_impulse_ns"] - res["total_impulse_ns"]) / res["total_impulse_ns"] < 0.1

    csv = export_csv(run, Path(path).with_suffix(".csv"))
    assert load_run(csv)["t"].size == run["t"].size


def test_link_loss_disarms(system):
    cfg, node, cl = system
    cl.arm({"motor": "x"})
    assert node.state == "ARMED"
    cl.running = False            # station goes silent (radio dies)
    time.sleep(cfg["safety"]["link_timeout_s"] + 1.0)
    assert node.state == "SAFE"
    assert node.igniter.state is False


def test_abort_during_countdown(system):
    cfg, node, cl = system
    cfg["safety"]["countdown_s"] = 5
    cl.arm({"motor": "x"})
    cl.fire()
    time.sleep(0.5)
    assert node.state == "COUNTDOWN"
    cl.abort()
    assert node.state == "SAFE"
    time.sleep(5)
    assert node.igniter.fire_time is None   # never energised


# ------------------------------------------------------------------ external ignition mode

def _run_external_test(cfg, node, cl):
    events = []
    cl.on_event.append(events.append)
    assert cl.status["mode"] == "external"
    with pytest.raises(CommandError, match="external"):
        cl.command("fire", key=1)
    cl.arm({"motor": "EXT", "prop_mass_g": 120.0})
    assert node.state == "WAITING"
    t_end = time.time() + 15
    while not any(e["event"] == "run_saved" for e in events) and time.time() < t_end:
        time.sleep(0.1)
    assert node.state == "SAFE"
    name = next(e["name"] for e in events if e["event"] == "run_saved")
    run = load_run(cl.download(name))
    return run, analyze(run, 0.120)


@pytest.mark.parametrize("ext_system", [True], indirect=True)
def test_external_ignition_sense(ext_system):
    cfg, node, cl = ext_system
    run, res = _run_external_test(cfg, node, cl)
    ev = [e for e in run["events"] if e["event"] == "ignition"]
    assert ev and ev[0]["source"] == "sense"
    # the sense line is sample-accurate, so the ignition delay is the simulator's 0.35 s
    assert res["ignition_delay_s"] == pytest.approx(0.35, abs=0.01)
    assert 200 < res["total_impulse_ns"] < 330


@pytest.mark.parametrize("ext_system", [False], indirect=True)
def test_external_ignition_thrust_trigger(ext_system):
    cfg, node, cl = ext_system
    run, res = _run_external_test(cfg, node, cl)
    names = [e["event"] for e in run["events"]]
    assert "thrust_detected" in names and "ignition" not in names
    assert res["ignition_delay_s"] is None
    assert 200 < res["total_impulse_ns"] < 330


@pytest.mark.parametrize("ext_system", [True], indirect=True)
def test_external_keeps_recording_without_link(ext_system):
    cfg, node, cl = ext_system
    cfg["safety"]["countdown_s"] = 60          # the other system hasn't fired yet
    cl.arm({"motor": "x"})
    cl.running = False                         # station radio dies
    time.sleep(cfg["safety"]["link_timeout_s"] + 1.0)
    assert node.state == "WAITING" and node.rec.active


@pytest.mark.parametrize("ext_system", [True], indirect=True)
def test_external_stop_saves_run(ext_system):
    cfg, node, cl = ext_system
    cfg["safety"]["countdown_s"] = 60
    cl.arm({"motor": "x"})
    time.sleep(0.5)
    cl.abort()
    assert node.state == "SAFE" and not node.rec.active
    assert node.last_run.endswith(".npz")


# ------------------------------------------------------------------ sensor library

def test_switch_load_cell(system):
    """Swap to the 50 kN cell from the station: calibration follows, run file records it."""
    cfg, node, cl = system
    events = []
    cl.on_event.append(events.append)
    assert cl.status["sensors"] == {"thrust": "LC-5kN", "pressure": "P-250bar",
                                    "pressure2": "P-250bar"}
    with pytest.raises(CommandError, match="not an option"):
        cl.command("set_sensors", sensors={"thrust": "P-400bar"})
    cl.command("set_sensors", sensors={"thrust": "LC-50kN", "pressure": "P-400bar"})
    thrust = node.chans[node.names.index("thrust")]
    assert thrust["scale"] == 5000.0 and thrust["sensor"] == "LC-50kN"
    time.sleep(0.6)
    assert cl.status["sensors"]["thrust"] == "LC-50kN"
    cl.arm({"motor": "big"})
    with pytest.raises(CommandError, match="only when SAFE"):
        cl.command("set_sensors", sensors={"thrust": "LC-1kN"})
    time.sleep(1.0)
    cl.fire()
    t_end = time.time() + 15
    while not any(e["event"] == "run_saved" for e in events) and time.time() < t_end:
        time.sleep(0.1)
    name = next(e["name"] for e in events if e["event"] == "run_saved")
    run = load_run(cl.download(name))
    ch = {c["name"]: c for c in run["channels"]}
    assert ch["thrust"]["sensor"] == "LC-50kN" and ch["thrust"]["scale"] == 5000.0
    assert ch["pressure"]["sensor"] == "P-400bar"
    res = analyze(run, 0.120)
    assert res["thrust_sensor"] == "LC-50kN"
    assert 200 < res["total_impulse_ns"] < 330


def test_unknown_sensor_rejected(tmp_path):
    from staticfire.config import validate
    cfg = base_cfg(tmp_path)
    cfg["channels"][0]["sensors"].append("LC-99kN")
    with pytest.raises(ValueError, match="LC-99kN"):
        validate(cfg)


def _fire_and_wait(cl, timeout=45):
    events = []
    cl.on_event.append(events.append)
    time.sleep(1.0)
    cl.arm({"motor": "T", "prop_mass_g": 120.0})
    time.sleep(0.5)
    cl.fire()
    t_end = time.time() + timeout
    # both: a lost packet is sent again later, so they can arrive in either order
    while not {"safe", "run_saved"} <= {e["event"] for e in events} and time.time() < t_end:
        time.sleep(0.1)
    return events


def test_test_ends_at_burnout_not_timer(tmp_path):
    cfg = base_cfg(tmp_path)
    cfg["recording"]["post_fire_s"] = 30          # the limit; burnout should come first
    cfg["recording"]["post_burn_s"] = 5.0
    node, th, cl = start_system(cfg)
    try:
        events = _fire_and_wait(cl)
        ev = {e["event"]: e for e in events}
        assert "burnout" in ev and "run_saved" in ev, [e["event"] for e in events]
        safe = ev["safe"]
        assert safe["reason"] == "test complete"
        # sim burn ~2.2 s; + 1 s below threshold + 5 s tail, not 30 s
        assert 7.0 < safe["t"] - ev["ignition"]["t"] < 12.0
        assert ev["burnout"]["peak_n"] > 100
    finally:
        cl.stop(); node.running = False; th.join(2)


def test_misfire_falls_back_to_time_limit(tmp_path):
    cfg = base_cfg(tmp_path)
    cfg["recording"]["post_fire_s"] = 4.0
    node, th, cl = start_system(cfg)
    node.daq.burn = 0.0                             # motor never produces thrust
    node.daq.avg_thrust = 0.0
    try:
        events = _fire_and_wait(cl)
        names = [e["event"] for e in events]
        assert "burnout" not in names and "run_saved" in names, names
        safe = next(e for e in events if e["event"] == "safe")
        assert safe["reason"] == "test complete (time limit)"
    finally:
        cl.stop(); node.running = False; th.join(2)


def test_relight_after_burnout_keeps_recording(tmp_path):
    """A motor that chokes, goes quiet, then burns again: the second burn must
    be recorded and the test must end after the SECOND burnout."""
    cfg = base_cfg(tmp_path)
    cfg["recording"]["post_fire_s"] = 40
    cfg["recording"]["post_burn_s"] = 5.0
    node, th, cl = start_system(cfg)
    node.daq.relight = (6.0, 1.0)          # quiet ~3.5 s after the first burn, then relights
    try:
        events = _fire_and_wait(cl, timeout=50)
        names = [e["event"] for e in events]
        assert names.count("burnout") == 2 and "burn_resumed" in names, names
        assert names.index("burnout") < names.index("burn_resumed")
        ign = next(e["t"] for e in events if e["event"] == "ignition")
        safe = next(e for e in events if e["event"] == "safe")
        assert safe["reason"] == "test complete"
        # second burn ends ~7.4 s after the igniter fired, + 1 s + 5 s
        assert 11.0 < safe["t"] - ign < 17.0
        # and the relight is in the saved data
        run = next(e["name"] for e in events if e["event"] == "run_saved")
        from staticfire.runfile import load_run
        r = load_run(Path(cfg["recording"]["data_dir"]) / run)
        t, f = r["t"], r["eng"][:, 0]
        burning = t[f > 50]
        gaps = np.diff(burning)
        assert gaps.max() > 2.5          # two separate burns, with the quiet gap between
        assert burning[-1] > burning[np.argmax(gaps)] + 0.5
    finally:
        cl.stop(); node.running = False; th.join(2)


def test_slow_ignition_igniter_kick_is_not_a_burn(tmp_path):
    """Igniter kick (a short thrust spike), then nothing for 12 s while the
    motor slowly comes up to pressure. The kick must not count as a burn that
    ended (that would stop the recording ~11 s after it, before the motor)."""
    cfg = base_cfg(tmp_path)
    cfg["recording"]["post_fire_s"] = 40
    cfg["recording"]["post_burn_s"] = 5.0
    node, th, cl = start_system(cfg)
    node.daq.igniter_spike = (60.0, 0.15)
    node.daq.ign_delay = 12.0
    try:
        events = _fire_and_wait(cl, timeout=50)
        names = [e["event"] for e in events]
        assert names.count("burnout") == 1 and "burn_resumed" not in names, names
        ign = next(e["t"] for e in events if e["event"] == "ignition")
        burnout = next(e for e in events if e["event"] == "burnout")
        assert burnout["peak_n"] > 150                 # the motor's peak, not the kick's
        safe = next(e for e in events if e["event"] == "safe")
        assert safe["reason"] == "test complete"
        # motor burns ~12-14.2 s after the igniter, + 1 s + 5 s
        assert 18.0 < safe["t"] - ign < 24.0
    finally:
        cl.stop(); node.running = False; th.join(2)
