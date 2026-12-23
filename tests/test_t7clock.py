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


def test_station_says_once_that_the_clock_is_wrong():
    from staticfire.station import FiringPage

    class Page:
        clock_said = False
        said: list = []

        def say(self, text, problem=False):
            self.said.append((text, problem))
    p = Page()
    FiringPage.check_clock(p, time.time() - 20)
    assert not p.said
    for _ in range(2):
        FiringPage.check_clock(p, time.time() - 3 * 86400)
    (text, problem), = p.said
    assert "3 days behind" in text and problem
