"""Calibrations measured with known loads.

They are kept in a small file next to the config (config.toml -> config.calibration.json) and
take the place of that sensor's scale and offset_v in [sensors]. The stand uses its own file
for everything it records; the station keeps a copy for a T7 connected to it directly.
"""
from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path

import numpy as np

log = logging.getLogger("calibration")

MAX_POINTS = 20
G0 = 9.80665                       # N per kg
# what a known load can be entered in: {unit of the sensor: {name: factor}}
ENTRY_UNITS = {"N": {"kg": G0, "N": 1.0, "lb": 0.45359237 * G0},
               "bar": {"bar": 1.0, "psi": 1 / 14.503774}}


def path_for(cfg: dict) -> Path | None:
    p = cfg.get("_config_path")
    return Path(p).with_suffix(".calibration.json") if p else None


def write_json(path: Path, obj) -> None:
    """All of it or nothing: the Pi may lose its power at any time."""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _number(x) -> bool:
    return type(x) in (int, float) and math.isfinite(x)


def _good(cal) -> bool:
    return isinstance(cal, dict) and _number(cal.get("scale")) and cal["scale"] != 0 \
        and _number(cal.get("offset_v"))


def _read(path: Path) -> dict:
    d = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(d, dict):
        raise ValueError("not a list of sensors")
    return d


def _apply(sen: dict, cal: dict) -> None:
    sen.setdefault("nominal", {"scale": float(sen["scale"]),
                               "offset_v": float(sen.get("offset_v", 0.0))})
    sen["scale"], sen["offset_v"] = float(cal["scale"]), float(cal["offset_v"])
    sen["calibrated"] = {"date": str(cal.get("date", "")), "points": cal.get("points", [])}


def load_into(cfg: dict) -> None:
    """Put the saved calibrations into cfg["sensors"]. A bad file must not stop the stand."""
    path = path_for(cfg)
    if path is None or not path.exists():
        return
    try:
        saved = _read(path)
    except (OSError, ValueError) as e:
        log.error("%s can't be read (%s): using the values of the config", path, e)
        return
    for name, cal in saved.items():
        sen = cfg["sensors"].get(name)
        if sen is None or "scale" not in sen:
            continue
        if not _good(cal) or cal.get("unit") != sen.get("unit"):
            log.error("%s: the calibration of %s is not usable, using the config's", path, name)
            continue
        _apply(sen, cal)
        log.info("%s: calibration of %s", name, cal.get("date"))


def store(cfg: dict, name: str, cal: dict | None, save: bool = True) -> None:
    """Use this calibration of a sensor from now on. None: back to the config's values."""
    sen = cfg["sensors"][name]
    if cal is not None and not _good(cal):
        raise ValueError("that is not a usable calibration")
    path = path_for(cfg)
    if save and path is not None:
        saved = {}
        if path.exists():
            try:
                saved = _read(path)
            except ValueError:                 # keep it: it may hold other sensors
                path.replace(path.with_name(path.name + ".bad"))
        saved.pop(name, None)
        if cal is not None:
            saved[name] = {"scale": cal["scale"], "offset_v": cal["offset_v"],
                           "unit": sen["unit"], "date": cal.get("date", ""),
                           "points": cal.get("points", [])}
        write_json(path, saved)
    if cal is not None:
        _apply(sen, cal)
    elif "nominal" in sen:
        sen.update(sen.pop("nominal"))
        sen.pop("calibrated", None)


def reading(volts: np.ndarray, range_v: float) -> dict:
    """The mean of the last seconds of one input, and whether it can be trusted."""
    parts = [float(np.mean(p)) for p in np.array_split(volts, 4)]
    return {"v": round(float(np.mean(volts)), 6), "noise": round(float(np.std(volts)), 6),
            "steady": max(parts) - min(parts) < 0.0004 * range_v,
            "limit": bool(np.max(np.abs(volts)) > 1.005 * range_v)}


def fit(points: list, range_v: float = 10.0) -> dict:
    """Straight line through [(load, volts), ...]: load = (volts - offset_v) * scale."""
    if len(points) < 2:
        raise ValueError("Take at least two readings: one without load, one with a known load.")
    f, v = np.array(points, float).T
    if np.ptp(f) == 0:
        raise ValueError("The readings all have the same load. Add one with another load.")
    if np.ptp(v) < 0.0005 * range_v:
        raise ValueError("The voltage hardly changes with the load. Is the load on the sensor, "
                         "and is this its input?")
    vm, fm = v.mean(), f.mean()
    scale = float(((v - vm) * (f - fm)).sum() / ((v - vm) ** 2).sum())
    if scale == 0 or not math.isfinite(scale):
        raise ValueError("These readings don't fit a line. Check the loads you entered.")
    offset = float(vm - fm / scale)
    return {"scale": scale, "offset_v": offset, "errors": ((v - offset) * scale - f).tolist()}
