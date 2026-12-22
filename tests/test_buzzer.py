"""The stand's warning buzzer: sound patterns, wiring checks, and that it can't
disturb the firing logic. Uses the fake T7 of test_backends."""
import threading
import time

import numpy as np
import pytest

from staticfire import buzzer
from staticfire.buzzer import wants_sound
from staticfire.config import load_config, validate
from staticfire.stand import StandNode
from test_backends import ROOT, _NullTransport, fake_ljm, t7_cfg  # noqa: F401


def beeps(state, rem0, dur, sounds="both"):
    """Lengths of the beeps heard over dur seconds."""
    t = np.arange(0, dur, 0.01)
    on = np.array([wants_sound(state, rem0 - x, 100 + x + 1e-6, sounds) for x in t])
    edges = np.flatnonzero(np.diff(np.r_[0, on, 0]))
    return [(b - a) / 100 for a, b in zip(edges[::2], edges[1::2])]


def test_patterns():
    assert beeps("ARMED", 0, 10) == pytest.approx([0.15] * 5, abs=0.02)
    b = beeps("COUNTDOWN", 5, 5)
    assert b == pytest.approx([0.15] * 2 + [0.08] * 9, abs=0.021)    # 5 4 | 3 bursts
    assert len(beeps("COUNTDOWN", 10, 10)) == 7 + 9
    t = np.arange(0, 5, 0.01)            # sounds after a silence start on whole seconds
    on = np.array([wants_sound("COUNTDOWN", 5 - x - 1e-6, 0, "both") for x in t])
    starts = [x for i, x in enumerate(t) if on[i] and not on[max(0, i - 30):i].any()]
    assert starts == pytest.approx([0, 1, 2, 3, 4])
    # silent just before the ignition tone, so its start stands out
    assert not any(wants_sound("COUNTDOWN", r, 0, "both") for r in (0.5, 0.3, 0.1, 0.01))
    assert beeps("FIRING", 0, 1) == [1.0]
    for s in ("SAFE", "POSTFIRE", "WAITING"):
        assert beeps(s, 0, 5) == []
    assert beeps("ARMED", 0, 5, "countdown") == [] and beeps("COUNTDOWN", 5, 5, "countdown")
    assert beeps("COUNTDOWN", 5, 5, "armed") == [] and beeps("ARMED", 0, 5, "armed")


def test_config_checks():
    def check(example, **bz):
        cfg = load_config(ROOT / example)
        assert cfg["buzzer"]["line"] == ""            # off unless asked for
        cfg["buzzer"].update(bz)
        validate(cfg)
    check("config.t7.example.toml", line="FIO1")
    check("config.example.toml", line="Dev1/port0/line1")
    for line in ("FIO0", " fio0 "):
        with pytest.raises(ValueError, match="same output"):
            check("config.t7.example.toml", line=line)
    for line in ("Dev1/port0/line0", "/dev1/PORT0/line0"):
        with pytest.raises(ValueError, match="same output"):
            check("config.example.toml", line=line)
    for line in ("Dev1/port0", "Dev1/port0/line0:3", "Dev1/port0/line1,Dev1/port0/line0"):
        with pytest.raises(ValueError, match="one line"):     # would include the fire line
            check("config.example.toml", line=line)
    with pytest.raises(ValueError, match="sounds"):
        check("config.t7.example.toml", line="FIO1", sounds="loud")


def run_firing(cfg, fake, before=lambda node: None):
    cfg["safety"]["countdown_s"] = 1.0
    cfg["screen"]["enabled"] = False
    cfg["recording"].update(post_fire_s=1.5)
    cfg["igniter"]["pulse_s"] = 0.5
    node = StandNode(cfg, transport=_NullTransport())
    ev = []
    send = node.send_event
    node.send_event = lambda e: (ev.append(e["event"]), send(e))
    th = threading.Thread(target=node.run, daemon=True)
    th.start()
    time.sleep(0.6)
    before(node)
    node.last_hb = time.monotonic() + 1000
    ack = node.handle_cmd({"id": 1, "cmd": "arm", "meta": {}})
    assert ack["ok"], ack
    time.sleep(2.2)
    t0 = time.monotonic()
    assert node.handle_cmd({"id": 2, "cmd": "fire", "key": ack["key"]})["ok"]
    while node.state != "FIRING" and time.monotonic() - t0 < 5:
        time.sleep(0.002)
    delay = time.monotonic() - t0
    while node.state != "SAFE" and time.monotonic() - t0 < 8:
        time.sleep(0.02)
    time.sleep(0.1)
    end = node.state, node.igniter.state
    node.running = False
    th.join(3)
    return ack, ev, delay, end


def test_beeps_through_a_firing_on_its_own_line(fake_ljm, tmp_path):   # noqa: F811
    cfg = t7_cfg(tmp_path)
    cfg["buzzer"]["line"] = "FIO1"
    ack, ev, delay, end = run_firing(cfg, fake_ljm)
    assert ack["msg"] == "ARMED" and "buzzer_error" not in ev
    w = [e[2] for e in fake_ljm.log if e[1] == "FIO1"]
    assert w.count(1) >= 1 + 3 + 1               # armed, burst, ignition tone
    assert w[0] == 0 and w[-1] == 0              # quiet at start and at the end
    assert end == ("SAFE", False) and delay == pytest.approx(1.0, abs=0.15)
    assert not fake_ljm.open


def test_a_broken_buzzer_does_not_stop_the_test(fake_ljm, tmp_path):   # noqa: F811
    cfg = t7_cfg(tmp_path)
    cfg["buzzer"]["line"] = "FIO1"
    real = fake_ljm.eWriteName

    def write(h, name, value):
        if name == "FIO1":
            raise RuntimeError("broken")
        real(h, name, value)

    def break_it(node):
        fake_ljm.eWriteName = write
        node.buzzer._set(False)
    ack, ev, delay, end = run_firing(cfg, fake_ljm, break_it)
    assert "BUZZER NOT WORKING" in ack["msg"] and ev.count("buzzer_error") == 1
    assert "ignition" in ev and "igniter_off" in ev
    assert end == ("SAFE", False) and delay == pytest.approx(1.0, abs=0.15)


def test_external_mode_never_touches_the_line(fake_ljm, tmp_path):   # noqa: F811
    cfg = t7_cfg(tmp_path)
    cfg["buzzer"]["line"] = "FIO1"
    cfg["igniter"]["mode"] = "external"
    validate(cfg)
    node = StandNode(cfg, transport=_NullTransport())
    th = threading.Thread(target=node.run, daemon=True)
    th.start()
    time.sleep(0.5)
    node.handle_cmd({"id": 1, "cmd": "arm", "meta": {}})
    time.sleep(0.5)
    node.running = False
    th.join(3)
    assert not [e for e in fake_ljm.log if e[1][:3] == "FIO"]


def test_buzzer_check_program(fake_ljm, tmp_path, monkeypatch, capsys):   # noqa: F811
    p = tmp_path / "config.toml"
    p.write_text((ROOT / "config.t7.example.toml").read_text(encoding="utf-8").replace(
        'line               = "" ', 'line               = "FIO1"'), encoding="utf-8")
    buzzer.main(["--config", str(p)])
    assert "ignition" in capsys.readouterr().out
    w = [e[2] for e in fake_ljm.log if e[1] == "FIO1"]
    assert abs(w.count(1) - (3 + 2 + 9 + 1)) <= 1      # armed, countdown, ignition
    assert w[-1] == 0 and not fake_ljm.open
    assert not [e for e in fake_ljm.log if e[1] == "FIO0"]      # never the fire line


def test_speaker_tone():
    pytest.importorskip("PyQt6.QtMultimedia")
    from staticfire.speaker import _Tone
    t = _Tone(44100)
    assert not t.samples(441).any()                          # silent when off
    t.on = True
    x = t.samples(4410).astype(float)
    assert 10000 < np.abs(x).max() < 32767                   # loud, not clipped
    assert np.abs(np.diff(x[:20])).max() < 1500              # no click at the start
    f = np.fft.rfftfreq(x.size, 1 / 44100)[np.abs(np.fft.rfft(x)).argmax()]
    assert f == pytest.approx(2800, abs=20)
    t.on = False
    t.samples(441)
    assert not t.samples(441).any()


def test_simulated_stand_uses_the_speaker_only_in_simulation(fake_ljm, tmp_path):  # noqa: F811
    class Out:
        error, state = "", False

        def __init__(self):
            self.calls = []

        def set(self, on):
            self.calls.append(on)

        def close(self):
            self.set(False)
    for sim, mode, heard in ((True, "internal", True), (True, "external", False),
                             (False, "internal", False)):
        cfg = t7_cfg(tmp_path)
        cfg["igniter"]["mode"] = mode
        validate(cfg)
        node = StandNode(cfg, simulate=sim, transport=_NullTransport())
        node.speaker = out = Out()
        th = threading.Thread(target=node.run, daemon=True)
        th.start()
        time.sleep(0.5)
        node.last_hb = time.monotonic() + 1000
        node.handle_cmd({"id": 1, "cmd": "arm", "meta": {}})
        time.sleep(2.2)
        node.running = False
        th.join(3)
        assert any(out.calls) == heard, (sim, mode)
