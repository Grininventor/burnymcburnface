from staticfire.voice import PHRASES, CountdownCaller


def run(caller, t_from, t_to, dt=0.02):
    said, t = [], t_from
    while t <= t_to:
        for w in caller.tick(t):
            said.append((round(t, 2), w))
        t += dt
    return said


def test_counts_down_on_the_second():
    c = CountdownCaller(10)
    c.update(10.0, now=0.0)
    said = run(c, 0.0, 10.5)
    assert [w for _, w in said] == [str(n) for n in range(10, 0, -1)] + ["ignition"]
    times = dict((w, t) for t, w in said)
    assert abs(times["3"] - 7.0) < 0.03 and abs(times["ignition"] - 10.0) < 0.03


def test_uses_earliest_estimate_of_t0():
    c = CountdownCaller(10)
    c.update(9.8, now=0.30)      # late report (0.1 s of link latency)
    c.update(9.5, now=0.50)      # best report -> T0 = 10.0
    c.update(9.0, now=1.20)      # very late report must not push T0 back
    assert c.t0 == 10.0


def test_joining_late_skips_past_numbers():
    c = CountdownCaller(10)
    c.update(3.5, now=0.0)       # station only heard about the countdown at T-3.5
    said = [w for _, w in run(c, 0.0, 4.0)]
    assert said == ["3", "2", "1", "ignition"]


def test_every_spoken_key_has_a_phrase():
    for k in [str(n) for n in range(1, 31)] + ["armed", "ignition", "abort", "complete"]:
        assert k in PHRASES


def test_nothing_is_said_while_the_motor_may_be_burning():
    assert "burnout" not in PHRASES and "resumed" not in PHRASES
