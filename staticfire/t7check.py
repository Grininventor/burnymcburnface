"""Check that this computer can read the LabJack T7 / T7-Pro.

    python -m staticfire.t7check                 # find it, show readings, test streaming
    python -m staticfire.t7check --watch         # keep showing live readings
    python -m staticfire.t7check --connection WIFI --device 192.168.1.50

It only reads analog inputs: no digital line (igniter) is ever touched.
"""
from __future__ import annotations

import argparse
import sys
import time

import numpy as np

from .config import load_t7_config
from .hardware import T7Daq, T7Device, volts_to_eng


def describe(dev: T7Device) -> list[str]:
    ljm, h = dev.ljm, dev.handle
    _, conn, serial, ip, _, _ = ljm.getHandleInfo(h)
    conn_name = {1: "USB", 3: "Ethernet", 4: "Wi-Fi"}.get(conn, f"connection type {conn}")
    pro = int(dev.read("HARDWARE_INSTALLED")) & 1      # bit 0 = high-resolution ADC
    out = [f"{'T7-Pro' if pro else 'T7'}, serial {serial}, connected by {conn_name}"
           + (f" at {ljm.numberToIP(ip)}" if conn in (3, 4) else ""),
           f"firmware {dev.read('FIRMWARE_VERSION'):.4f}, "
           f"device temperature {dev.read('TEMPERATURE_DEVICE_K') - 273.15:.1f} °C"]
    return out


def format_block(cfg: dict, volts: np.ndarray) -> list[str]:
    """One line per channel: mean voltage, noise and the calibrated value."""
    ok = volts[np.isfinite(volts).all(axis=1)]
    if not len(ok):
        return ["no valid samples"]
    mean, sd = ok.mean(axis=0), ok.std(axis=0)
    eng = volts_to_eng(mean[None, :], cfg["channels"])[0]
    lines = []
    for c, v, s, e in zip(cfg["channels"], mean, sd, eng):
        flag = "   at the range limit!" if abs(v) >= 0.99 * c["range_v"] else ""
        lines.append(f"  {c['name']:<12} {c['physical']:<6} {c['terminal']:<5} "
                     f"{v:+9.4f} V  noise {s * 1000:6.2f} mV   = {e:10.2f} "
                     f"{c.get('unit', '')}{flag}")
    return lines


def stream_test(cfg: dict, dev: T7Device, seconds: float) -> tuple[list[str], bool]:
    daq = T7Daq(cfg, dev)
    daq.start()
    blocks = []
    try:
        n = max(1, round(seconds * daq.rate / daq.block))
        for _ in range(n):
            blocks.append(daq.read_block()[1])
    finally:
        daq.stop()
    volts = np.vstack(blocks)
    lines = format_block(cfg, volts)
    lines.append(f"  streamed {len(volts)} samples per channel at {daq.rate:.0f} Hz, "
                 f"{daq.lost} lost")
    return lines, daq.lost == 0


def watch(cfg: dict, dev: T7Device) -> None:
    daq = T7Daq(cfg, dev)
    daq.start()
    print("Live readings, Ctrl+C to stop")
    acc, shown = [], time.monotonic()
    try:
        while True:
            acc.append(daq.read_block()[1])
            if time.monotonic() - shown >= 0.5:
                print("\n".join(format_block(cfg, np.vstack(acc))), flush=True)
                print()
                acc, shown = [], time.monotonic()
    except KeyboardInterrupt:
        pass
    finally:
        daq.stop()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Check the LabJack T7 connection (read-only)")
    ap.add_argument("--config", help="default: config.toml, or the T7 example")
    ap.add_argument("--connection", choices=["ANY", "USB", "ETHERNET", "WIFI"])
    ap.add_argument("--device", help="serial number or IP address")
    ap.add_argument("--seconds", type=float, default=2.0, help="length of the streaming test")
    ap.add_argument("--watch", action="store_true", help="keep showing live readings")
    a = ap.parse_args(argv)
    for s in (sys.stdout, sys.stderr):      # Windows consoles may not be UTF-8
        if hasattr(s, "reconfigure"):
            s.reconfigure(errors="replace")
    try:
        cfg = load_t7_config(a.config)
    except Exception as e:
        print(f"PROBLEM: config: {e}")
        return 1
    if a.connection:
        cfg["daq"]["connection"] = a.connection
    if a.device:
        cfg["daq"]["device"] = a.device
    print(f"Config: {cfg['_config_path']}")
    try:
        dev = T7Device(cfg)
    except Exception as e:
        print(f"PROBLEM: {e}")
        return 1
    try:
        print("\n".join(describe(dev)))
        if a.watch:
            watch(cfg, dev)
            return 0
        lines, ok = stream_test(cfg, dev, a.seconds)
        print("\n".join(lines))
        print("OK: this computer can read the T7." if ok
              else "PROBLEM: samples were lost. Try a lower daq.rate_hz.")
        return 0 if ok else 1
    except Exception as e:
        print(f"PROBLEM: {e}")
        return 1
    finally:
        dev.close()


if __name__ == "__main__":
    sys.exit(main())
