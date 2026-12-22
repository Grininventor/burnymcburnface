"""Optional arming hardware on the T7, in series with the igniter relay:

    battery (+) - KEY - toggle switch - SHIFT relay - igniter relay - igniter - battery (-)

* A servo flips the toggle when the stand is armed, and back when it is made safe. It
  pushes, then moves aside, so the switch can always be flipped by hand.
* The toggle's second pole tells its real position (closed to GND = on), so a cut wire
  reads as off. Flipping it off by hand disarms the stand.
* The SHIFT relay follows the SHIFT key at the station (see stand.py).

Try it, with the key out and no igniter connected:

    python -m staticfire.arming --config config.toml
"""
from __future__ import annotations

import argparse
import logging
import sys
import time

from .hardware import T7Device, T7Igniter

log = logging.getLogger("arming")

CLOCK_HZ, PWM_HZ = 80_000_000, 50          # T7 core clock, usual servo signal


class ShiftRelay(T7Igniter):
    """The same kind of relay module as the igniter's, on its own output."""
    what = "SHIFT relay"

    def __init__(self, cfg: dict, dev):
        super().__init__({"igniter": {**cfg["igniter"],
                                      "fire_line": cfg["arming"]["shift_line"]}}, dev)


class Servo:
    """Hobby servo on a T7 PWM output (FIO0, 2, 3, 4 or 5)."""

    def __init__(self, line: str, dev):
        self.dev, self.line = dev, line
        self.ef = "DIO" + line[3:] + "_EF_"
        for name, v in ((self.ef + "ENABLE", 0), ("DIO_EF_CLOCK0_ENABLE", 0),
                        ("DIO_EF_CLOCK0_DIVISOR", 1),
                        ("DIO_EF_CLOCK0_ROLL_VALUE", CLOCK_HZ // PWM_HZ),
                        ("DIO_EF_CLOCK0_ENABLE", 1), (line, 0)):
            dev.write(name, v)
        self.running = False

    def move(self, us: float) -> None:
        self.dev.write(self.ef + "CONFIG_A", round(us * CLOCK_HZ / 1e6))
        if not self.running:
            self.dev.write(self.ef + "INDEX", 0)          # 0 = PWM out
            self.dev.write(self.ef + "ENABLE", 1)
            self.running = True

    def release(self) -> None:
        """No more pulses: most servos then stop pushing."""
        self.dev.write(self.ef + "ENABLE", 0)
        self.dev.write(self.line, 0)
        self.running = False


class Arming:
    """Never blocks: poll() is called all the time and does the next step."""
    POLL_S = 0.05
    STEADY = 3                 # equal readings in a row before a change counts (contacts bounce)

    def __init__(self, cfg: dict, dev):
        a = self.a = cfg["arming"]
        self.dev = dev
        self.error = ""
        self.relay = ShiftRelay(cfg, dev) if a["shift_line"] else None
        self.switch_line = a["switch_line"]
        self.on: bool | None = None                       # position of the toggle, if known
        self._same, self._raw, self._next_poll = 0, None, 0.0
        self.servo = Servo(a["servo_line"], dev) if a["servo_line"] else None
        self._steps: list = []                            # [(when, action)] of the servo
        self.wanted = False
        if self.servo:
            self._push(False)                             # a crash may have left it on

    # ---- servo
    def _push(self, on: bool) -> None:
        self.wanted = on
        if self.servo is None:
            return
        now, s = time.monotonic(), float(self.a["servo_move_s"])
        us = self.a["servo_on_us" if on else "servo_off_us"]
        self._steps = [(now, lambda: self.servo.move(us)),
                       (now + s, lambda: self.servo.move(self.a["servo_rest_us"])),
                       (now + 2 * s, self.servo.release)]
        self.poll()

    def flip(self, on: bool) -> None:
        if on != self.wanted:
            self._push(on)

    # ---- SHIFT relay
    def set_relay(self, on: bool) -> None:
        if self.relay is not None and (self.relay.state != on or self.relay.error):
            self.relay.set(on)

    @property
    def problem(self) -> str:
        return self.error or (self.relay.error if self.relay is not None else "")

    def poll(self) -> None:
        now, ok = time.monotonic(), False
        try:
            while self._steps and now >= self._steps[0][0]:
                self._steps[0][1]()
                self._steps.pop(0)
                ok = True
            if self.switch_line and now >= self._next_poll:
                self._next_poll = now + self.POLL_S
                raw = self.dev.read(self.switch_line) < 0.5
                self._same = self._same + 1 if raw == self._raw else 1
                self._raw = raw
                if self._same >= self.STEADY:
                    self.on = raw
                ok = True
            if ok:                             # it works (again)
                self.error = ""
        except Exception as e:
            if not self.error:
                log.error("arming switch: %s", e)
            self.error = f"arming switch: {e}"

    def close(self) -> None:
        self.set_relay(False)
        if self.servo is not None:
            self.flip(False)
            end = time.monotonic() + 2 * float(self.a["servo_move_s"]) + 0.5
            while self._steps and not self.error and time.monotonic() < end:
                self.poll()
                time.sleep(0.02)


class SimDevice:
    """Plays the T7 for the simulator: the servo moves a toggle switch."""

    def __init__(self, cfg: dict):
        a = self.a = cfg["arming"]
        self.toggle = False
        self.jammed = False
        self.ef = "DIO" + a["servo_line"][3:] + "_EF_CONFIG_A"

    def write(self, name: str, value: float) -> None:
        if name == self.ef and self.a["servo_line"] and not self.jammed:
            us = value * 1e6 / CLOCK_HZ
            if abs(us - self.a["servo_on_us"]) < 1:
                self.toggle = True
            elif abs(us - self.a["servo_off_us"]) < 1:
                self.toggle = False

    def read(self, name: str) -> float:
        return 0.0 if name == self.a["switch_line"] and self.toggle else 1.0


def make_arming(cfg: dict, simulate: bool, igniter) -> Arming | None:
    a = cfg["arming"]
    if cfg["igniter"]["mode"] != "internal" or \
            not (a["shift_line"] or a["servo_line"] or a["switch_line"]):
        return None
    if not simulate:
        return Arming(cfg, igniter.dev)
    dev = SimDevice(cfg)
    arm = Arming(cfg, dev)
    # the simulated motor only lights when the whole chain is closed
    igniter.chain = lambda: ((dev.toggle or not (a["servo_line"] or a["switch_line"]))
                             and (arm.relay is None or arm.relay.state))
    return arm


def main(argv=None) -> int:
    from .config import load_config
    ap = argparse.ArgumentParser(description="Try the arming servo, switch and SHIFT relay")
    ap.add_argument("--config", default="config.toml")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    a = cfg["arming"]
    if not (a["shift_line"] or a["servo_line"] or a["switch_line"]):
        print("Nothing is set in the [arming] section of the config.")
        return 1
    if input("Is the arm key OUT and no igniter connected? Type yes: ").strip().lower() != "yes":
        return 1
    dev = T7Device(cfg)
    try:
        # the igniter relay is only driven to its OFF level
        fire = T7Igniter(cfg, dev)
        arm = Arming(cfg, dev)
        print("on / off = flip the switch    1500 = move the servo to 1500 us (500 to 2500)\n"
              "relay = close the SHIFT relay for 1 s    Enter = show the switch    q = quit")
        while True:
            c = input("> ").strip().lower()
            if c == "q":
                break
            if c in ("on", "off"):
                arm._push(c == "on")
            elif c == "relay":
                arm.set_relay(True)
                time.sleep(1)
                arm.set_relay(False)
            elif c.isdigit() and 500 <= int(c) <= 2500 and arm.servo:
                arm._steps = []
                arm.servo.move(int(c))
            elif c:
                print("?")
            end = time.monotonic() + 2 * float(a["servo_move_s"]) + 0.3
            while time.monotonic() < end:
                arm.poll()
                time.sleep(0.02)
            print("switch:", {None: "not wired", True: "ON", False: "off"}[arm.on],
                  arm.problem)
        arm.close()
        fire.set(False)
        return 0
    finally:
        dev.close()


if __name__ == "__main__":
    sys.exit(main())
