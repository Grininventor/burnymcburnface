"""Direct mode: the T7 connected to this computer (USB or network), no stand computer.

    python -m staticfire.station --direct           # same as the station's File menu
    python -m staticfire.station --direct --sim     # no hardware

The backup for when the stand computer doesn't work, and handy on the bench. It
runs the stand program and the station together, with no radio. It always uses
external-ignition mode, so no digital output is ever opened: it records, but a
separate system has to fire the motor, whatever the config file says.

START TEST records until STOP is pressed (30 min at most). A knock on the stand
that looks like an ignition therefore can't end the recording early.
"""
from __future__ import annotations

import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path

from .config import load_config, load_t7_config, validate
from .station_client import StationClient

log = logging.getLogger("direct")

MAX_WAIT_S = 1800


def direct_config_path(path: str | None) -> str | None:
    """The given config if it is for a T7. Otherwise a T7 config: in the packaged
    app ~/Documents/StaticFire/config.t7.toml (created once), else the example."""
    if path and Path(path).exists() and \
            load_config(path)["daq"]["backend"] == "labjack_t7":
        return str(path)
    if getattr(sys, "frozen", False):
        from .appsupport import APP_DIR, bundled_file
        p = APP_DIR / "config.t7.toml"
        if not p.exists():
            shutil.copy(bundled_file("config.t7.example.toml"), p)
        return str(p)
    return None


def direct_config(path: str | None = None, connection: str | None = None,
                  device: str | None = None) -> dict:
    cfg = load_t7_config(path)
    if connection:
        cfg["daq"]["connection"] = connection
    if device:
        cfg["daq"]["device"] = device
    cfg["igniter"]["mode"] = "external"
    cfg["igniter"]["continuity_channel"] = ""
    cfg["recording"]["until_stop"] = True
    cfg["safety"]["arm_timeout_s"] = MAX_WAIT_S
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:   # any free local port
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    cfg["radio"].update(type="udp", bind_host="127.0.0.1", stand_host="127.0.0.1",
                        port=port, max_bytes_per_s=None)
    cfg["_direct"] = True
    validate(cfg)
    return cfg


class LocalClient(StationClient):
    """The stand's files are on this computer: copy a run instead of 'downloading' it."""

    def download(self, name, progress=None, **_):
        src = Path(self.cfg["recording"]["data_dir"]) / Path(name).name
        dst = self.data_dir / src.name
        if src.resolve() != dst.resolve():
            shutil.copy2(src, dst)
        if progress:
            progress(1, 1)
        return dst


def keep_awake() -> None:
    """Stop the computer going to sleep while this program runs. (Closing a
    laptop's lid still puts it to sleep.)"""
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["/usr/bin/caffeinate", "-dims", "-w", str(os.getpid())])
        elif sys.platform == "win32":
            import ctypes
            # ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x1 | 0x2)
    except Exception as e:
        log.warning("could not turn off sleep: %s", e)


def run(app, path: str | None, sim: bool = False, connection: str | None = None,
        device: str | None = None) -> int:
    """Opens the station window on a T7 connected to this computer."""
    from PyQt6 import QtWidgets
    from .stand import StandNode
    from .station import MainWindow

    try:
        cfg = direct_config(direct_config_path(path), connection, device)
        if path:
            cfg["_user_config"] = str(path)      # for going back to radio mode
        node = StandNode(cfg, simulate=sim)
    except Exception as e:
        log.error("%s", e)
        QtWidgets.QMessageBox.critical(None, "T7 on this computer", str(e))
        return 1
    keep_awake()
    th = threading.Thread(target=node.run, daemon=True, name="stand")
    th.start()
    try:
        client = LocalClient(cfg)
        client.start()
        w = MainWindow(cfg, client)
        w.setWindowTitle("Static Fire: T7 on this computer, recording only"
                         + (" (SIMULATOR)" if sim else ""))
        w.show()
        return app.exec()
    finally:
        node.running = False       # saves a recording in progress, closes the T7
        th.join(30)
