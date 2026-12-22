"""One-computer mode: the T7 plugged into this computer, with the station window.

    python -m staticfire.bench            # real T7
    python -m staticfire.bench --sim      # no hardware

Runs the stand and the station together, with no radio. It always uses the
external-ignition mode, so no digital output is ever opened: this can record
but it cannot fire anything, whatever the config file says.
"""
from __future__ import annotations

import argparse
import logging
import socket
import sys
import threading

from .config import load_t7_config, validate


def bench_config(path: str | None = None) -> dict:
    cfg = load_t7_config(path)
    cfg["igniter"]["mode"] = "external"
    cfg["igniter"]["continuity_channel"] = ""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:   # any free local port
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    cfg["radio"].update(type="udp", bind_host="127.0.0.1", stand_host="127.0.0.1",
                        port=port, max_bytes_per_s=None)
    validate(cfg)
    return cfg


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="T7 and station on one computer (no firing)")
    ap.add_argument("--config", help="default: config.toml, or the T7 example")
    ap.add_argument("--sim", action="store_true", help="simulate the T7")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    from PyQt6 import QtWidgets
    from .stand import StandNode
    from .station import MainWindow
    from .station_client import StationClient

    app = QtWidgets.QApplication(sys.argv[:1])
    try:
        cfg = bench_config(a.config)
        node = StandNode(cfg, simulate=a.sim)
    except Exception as e:
        logging.error("%s", e)
        QtWidgets.QMessageBox.critical(None, "LabJack T7", str(e))
        sys.exit(1)
    th = threading.Thread(target=node.run, daemon=True, name="stand")
    th.start()
    try:
        client = StationClient(cfg)
        client.start()
        w = MainWindow(cfg, client)
        w.setWindowTitle("Static Fire: this computer only, recording without firing"
                         + (" (SIMULATOR)" if a.sim else ""))
        w.show()
        code = app.exec()
    finally:
        node.running = False       # saves a recording in progress, closes the T7
        th.join(10)
    sys.exit(code)


if __name__ == "__main__":
    main()
