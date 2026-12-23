"""The clock of the T7-Pro, and the station's warning about a wrong clock at the stand."""
import time

import pytest

from staticfire import t7clock
from test_backends import fake_ljm  # noqa: F401


@pytest.fixture
def computer(monkeypatch):
    got = []
    monkeypatch.setattr(t7clock, "set_computer", got.append)
    return got


def test_use_sets_the_computer_only_from_a_good_clock(fake_ljm, computer, capsys):  # noqa: F811
    right = time.time() + 86400 * 30                     # the Pi woke up a month behind
    fake_ljm.regs.update(HARDWARE_INSTALLED=15, RTC_TIME_S=right)
    assert t7clock.main(["--use"]) == 0 and computer == [right]
    fake_ljm.regs["RTC_TIME_S"] = time.time()            # already right: left alone
    assert t7clock.main(["--use"]) == 0 and len(computer) == 1
    for regs in ({"RTC_TIME_S": 5000.0}, {"RTC_TIME_S": right, "HARDWARE_INSTALLED": 0}):
        fake_ljm.regs.update(regs)                       # empty battery; a plain T7
        assert t7clock.main(["--use"]) == 1 and len(computer) == 1
    assert not fake_ljm.dio_dir and not fake_ljm.open    # no digital line touched, closed
    assert "no clock" in capsys.readouterr().out


def test_set_writes_the_time_and_plain_compare_writes_nothing(fake_ljm, computer):  # noqa: F811
    fake_ljm.regs.update(HARDWARE_INSTALLED=15, RTC_TIME_S=time.time())
    assert t7clock.main([]) == 0 and not [x for x in fake_ljm.log if x[0] == "w"]
    assert t7clock.main(["--set"]) == 0 and not computer
    (_, name, t), = [x for x in fake_ljm.log if x[0] == "w"]
    assert name == "RTC_SET_TIME_S" and abs(t - time.time()) < 1.5


class Page:
    """The parts of the station page that check_clock uses."""

    def __init__(self):
        self.clock_said, self.clock_tries, self._pending, self.said, self.cmds = False, 0, {}, [], []

    def say(self, text, problem=False):
        self.said.append((text, problem))

    def run_cmd(self, tag, fn):
        self.cmds.append(tag)


def test_station_sets_the_clock_and_warns_if_it_cannot():
    from staticfire.station import FiringPage
    p = Page()

    def status(off, **kw):
        FiringPage.check_clock(p, {"utc": time.time() + off, "state": "SAFE", "rec": "", **kw})
    status(-1)
    status(-9000, state="ARMED")
    status(-9000, rec="run_x")
    assert not p.cmds                                    # right, or not a good moment
    status(0, tz=t7clock.zone_min() + 60)
    assert p.cmds == ["set_clock"]                       # the time is right, the zone isn't
    for _ in range(5):
        status(-3 * 86400)
    assert p.cmds == ["set_clock"] * 3                   # then it gives up and says so, once
    (text, problem), = p.said
    assert "3 days behind" in text and problem


@pytest.fixture
def zone(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="Windows")
def test_stand_takes_the_stations_time(tmp_path, zone, computer, monkeypatch):
    from test_direct import start_node
    cfg, node, th, ev = start_node(tmp_path)
    ids = iter(range(100))

    def cmd(name, **kw):
        return node.handle_cmd({"id": next(ids), "cmd": name, **kw})
    try:
        node.weather = None
        t = time.time() + 86400
        assert cmd("set_clock", utc=t)["ok"] and computer == [t]
        assert cmd("set_clock", utc=time.time())["ok"] and len(computer) == 1    # already right
        assert not cmd("set_clock", utc=5.0)["ok"]
        for tz in (-570, 330, 60):                       # local time follows, UTC doesn't
            assert cmd("set_clock", utc=time.time(), tz=tz)["ok"] and t7clock.zone_min() == tz
            now = time.time()
            assert time.strftime("%H:%M", time.localtime(now)) == time.strftime(
                "%H:%M", time.gmtime(now + 60 * tz)) and node.screen_status()["tz"] == tz
        assert not cmd("set_clock", utc=time.time(), tz=5000)["ok"]

        class Gps:
            def snapshot(self):
                return {"clock": "GPS", "utc": t + 7}

            def gps_problem(self):
                return ""
        node.weather = Gps()
        assert "GPS" in cmd("set_clock", utc=t)["msg"] and computer[-1] == t + 7
        node.weather = None

        def refuse(t):
            raise PermissionError("not allowed")
        monkeypatch.setattr(t7clock, "set_computer", refuse)
        assert not cmd("set_clock", utc=t)["ok"]
        assert cmd("arm", meta={})["ok"]
        assert "SAFE" in cmd("set_clock", utc=t)["msg"] and len(computer) == 2    # not while armed
    finally:
        node.running = False
        th.join(5)
