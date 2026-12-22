"""Warning buzzer at the stand, switched by one digital output of the DAQ.

    python -m staticfire.buzzer --config config.toml      # play all the sounds once

  ARMED              short beep every 2 s
  COUNTDOWN          one beep per second; a quick triple beep at 3, 2 and 1
  FIRING             continuous tone while the igniter is on; it starts at T-0

Every beep or burst starts on the whole second. The start of the continuous tone is the
sync point for video; the 0.6 s of silence before it makes it easy to find.

The stand's own state drives it, in its own thread: no radio is involved, and a
buzzer that fails can't delay or stop the firing logic. Silence does NOT mean safe.
"""
from __future__ import annotations

import argparse
import logging
import threading
import time

from .config import load_config
from .hardware import make_buzzer

log = logging.getLogger("buzzer")

SHORT_S = 0.15
BURST_FROM_S = 3.0                # bursts from here on
BURST_N, BURST_BEEP_S = 3, 0.08   # beeps per burst; each beep and gap


def wants_sound(state: str, remaining: float, now: float, sounds: str) -> bool:
    """Whether the buzzer is on right now. remaining = seconds to ignition."""
    if state == "ARMED":
        return sounds != "countdown" and now % 2.0 < SHORT_S
    if sounds == "armed":
        return False
    if state == "COUNTDOWN":
        t = -remaining % 1.0                    # time since the last whole second
        if remaining > BURST_FROM_S:
            return t < SHORT_S
        n = int(t / BURST_BEEP_S)
        return n < 2 * BURST_N and n % 2 == 0
    return state == "FIRING"


class BuzzerDriver:
    """get_state() -> (state, seconds to ignition). out: a digital output, see hardware."""

    PERIOD_S = 0.01

    def __init__(self, out, sounds: str, get_state, on_error=lambda msg: None):
        self.out, self.sounds = out, sounds
        self.get_state, self.on_error = get_state, on_error
        self.error = ""
        self._quit = threading.Event()
        self._th = threading.Thread(target=self._loop, daemon=True, name="buzzer")

    def start(self) -> None:
        self._th.start()

    def _set(self, on: bool) -> None:
        self.out.set(on)
        if self.out.error and not self.error:
            self.on_error(self.out.error)
        self.error = self.out.error

    def _loop(self) -> None:
        last, retry = False, 0.0
        while not self._quit.wait(self.PERIOD_S):
            now = time.monotonic()
            state, remaining = self.get_state()
            on = wants_sound(state, remaining, now, self.sounds)
            if on == last and not (self.error and now >= retry):
                continue
            if self.error and now < retry:          # don't hammer a broken output
                continue
            self._set(on)
            last, retry = on, now + 1.0

    def stop(self) -> None:
        self._quit.set()
        if self._th.is_alive():
            self._th.join(1.0)
        self.out.close()


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Play the buzzer sounds once. "
                                             "The fire line is not touched.")
    ap.add_argument("--config", default="config.toml")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    cfg = load_config(a.config)
    if not cfg["buzzer"]["line"]:
        raise SystemExit("no buzzer: set [buzzer] line in the config")
    try:
        out, close = make_buzzer(cfg)
    except Exception as e:
        raise SystemExit(f"cannot use the buzzer output: {e}")
    t0 = time.monotonic()

    def state():
        t = time.monotonic() - t0
        if t < 6:
            return "ARMED", 0.0
        return ("COUNTDOWN", 11 - t) if t < 11 else ("FIRING", 0.0) if t < 12 else ("SAFE", 0.0)

    drv = BuzzerDriver(out, "both", state, lambda m: print("ERROR:", m))
    print(f"Buzzer on {cfg['buzzer']['line']}")
    drv.start()
    try:
        for name, dur in (("armed", 6), ("5 s countdown", 5), ("ignition", 1.1)):
            print(" ", name)
            time.sleep(dur)
    except KeyboardInterrupt:
        pass
    finally:
        drv.stop()
        close()


if __name__ == "__main__":
    main()
