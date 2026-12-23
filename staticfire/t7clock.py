"""The battery-backed clock of the T7-Pro, for a stand computer that has none.

    python -m staticfire.t7clock            # compare it with this computer's clock
    python -m staticfire.t7clock --set      # set the T7's clock from this computer
    sudo python -m staticfire.t7clock --use # set this computer's clock from the T7

A Raspberry Pi without internet forgets the time without power. The stand's systemd service
therefore runs --use before each start. If that fails, the stand starts anyway.
"""
from __future__ import annotations

import argparse
import os
import sys
import time

from .config import load_t7_config
from .hardware import T7Device

RTC = 4                          # bit 2 of HARDWARE_INSTALLED
OLDEST = 1767225600              # 1 January 2026: a time before this can't be right
NEWEST = 4102444800              # 1 January 2100


def read_clock(dev) -> float:
    """Unix time of the T7. Raises ValueError if it has no clock, or was never set."""
    if not int(dev.read("HARDWARE_INSTALLED")) & RTC:
        raise ValueError("this T7 has no clock (only the T7-Pro has one)")
    t = dev.read("RTC_TIME_S")
    if not OLDEST < t < NEWEST:
        raise ValueError("the T7's clock is not set, or its battery is empty")
    return t


def set_clock(dev) -> None:
    """The T7 counts whole seconds: write at the start of one."""
    if not int(dev.read("HARDWARE_INSTALLED")) & RTC:
        raise ValueError("this T7 has no clock (only the T7-Pro has one)")
    if not OLDEST < time.time() < NEWEST:
        raise ValueError("this computer's own clock is wrong")
    time.sleep(1 - time.time() % 1)
    dev.write("RTC_SET_TIME_S", round(time.time()))


def set_computer(t: float) -> None:
    time.clock_settime(time.CLOCK_REALTIME, t)


def zone_min() -> int:
    """Local time minus UTC, in minutes."""
    return round(time.localtime().tm_gmtoff / 60)


def set_zone(minutes: int) -> None:
    """Local time of this program only: needs no rights, and lasts until it ends."""
    if not -14 * 60 <= minutes <= 14 * 60:
        raise ValueError("that time zone can't be right")
    if minutes != zone_min() and hasattr(time, "tzset"):         # not on Windows
        h, m = divmod(abs(minutes), 60)
        name = f"{'-' if minutes < 0 else '+'}{h:02d}{m:02d}"
        os.environ["TZ"] = f"<{name}>{'+' if minutes < 0 else '-'}{h:02d}:{m:02d}"   # POSIX: reversed
        time.tzset()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="The clock of the T7-Pro")
    ap.add_argument("--config", help="default: config.toml, or the T7 example")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--set", action="store_true", help="set the T7's clock from this computer")
    g.add_argument("--use", action="store_true", help="set this computer's clock from the T7")
    a = ap.parse_args(argv)
    try:
        dev = T7Device(load_t7_config(a.config))
    except Exception as e:
        print(f"T7 clock: {e}")
        return 1
    try:
        if a.set:
            set_clock(dev)
            time.sleep(0.2)
        t = read_clock(dev)
        off = t - time.time()
        if a.use and abs(off) > 2:
            set_computer(t)
            print(f"T7 clock: this computer was {-off:+.0f} s off, now set from the T7")
        else:
            print(f"T7 clock: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t))}, "
                  f"{off:+.0f} s from this computer's")
        return 0
    except Exception as e:
        print(f"T7 clock: {e}")
        return 1
    finally:
        dev.close()


if __name__ == "__main__":
    sys.exit(main())
