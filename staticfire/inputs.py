"""What is connected to AIN0-AIN3, chosen in the station instead of in the config.

A layout is one entry per input: the name of a sensor from [sensors], the name of a channel of
the config that isn't a sensor (the igniter's continuity), or "" for not used. The [[channels]]
of the config are the first layout. The stand keeps the chosen one next to its config
(config.toml -> config.inputs.json) and says in its status what it uses; the station follows.
"""
from __future__ import annotations

import copy
import json
import logging
from pathlib import Path

from .calibration import write_json

log = logging.getLogger("inputs")

AINS = ("AIN0", "AIN1", "AIN2", "AIN3")
UNITS = {"thrust": ("n", "kn", "lbf", "kgf"),
         "pressure": ("pa", "kpa", "mpa", "bar", "mbar", "psi"),
         "temperature": ("degc", "°c", "k", "degf", "°f")}


def kind_of(chan: dict) -> str:
    """What a channel or sensor measures, from its unit."""
    u = chan.get("unit", "").lower()
    return next((k for k, us in UNITS.items() if u in us), "other")


def remember(cfg: dict) -> None:
    """Keep what the config file says, before a layout changes it."""
    cfg["_base"] = copy.deepcopy({"channels": cfg["channels"],
                                  "continuity": cfg["igniter"]["continuity_channel"],
                                  "require": cfg["safety"]["require_continuity"]})


def _ain(chan: dict) -> str:
    return str(chan.get("physical", "")).upper()


def _on_t7(cfg: dict) -> dict:
    return {_ain(c): c for c in cfg["_base"]["channels"] if _ain(c) in AINS}


def supported(cfg: dict) -> bool:
    """Not with differential wiring, where one sensor takes two of these inputs."""
    if "_base" not in cfg:
        return False
    mine = [c for c in cfg["_base"]["channels"] if _ain(c) in AINS]
    return bool(cfg["sensors"]) and len({_ain(c) for c in mine}) == len(mine) \
        and all(c.get("terminal", "diff") == "rse" for c in mine)


def roles(cfg: dict) -> list[str]:
    """Channels that are not a sensor, such as the continuity."""
    return [c["name"] for c in _on_t7(cfg).values() if not c.get("sensor")]


def current(cfg: dict) -> list[str]:
    now = {_ain(c): c.get("sensor") or c["name"] for c in cfg["channels"]}
    return [now.get(a, "") for a in AINS]


def structure(chans: list[dict]) -> list[tuple]:
    return [(c["name"], _ain(c)) for c in chans]


def build(cfg: dict, layout: list[str]) -> list[dict]:
    """The channels for a layout."""
    lib, base, special = cfg["sensors"], _on_t7(cfg), roles(cfg)
    if not isinstance(layout, list) or len(layout) != len(AINS):
        raise ValueError(f"need a choice for each of {', '.join(AINS)}")
    for x in layout:
        if x and x not in lib and x not in special:
            raise ValueError(f"there is no sensor {x!r} in the config")
    for x in special:
        if layout.count(x) > 1:
            raise ValueError(f"{x} can only be on one input")

    def sensor(chan: dict, name: str) -> dict:
        same = [n for n, s in lib.items() if kind_of(s) == kind_of(lib[name])]
        return {**copy.deepcopy(chan), "sensor": name, "sensors": same}
    want = dict(zip(AINS, layout))

    def fits(c: dict) -> bool:
        x = want[_ain(c)]
        return bool(x) and (x == c["name"] if not c.get("sensor") else
                            x in lib and kind_of(lib[x]) == kind_of(lib[c["sensor"]]))
    if len(base) == sum(map(bool, layout)) and all(map(fits, base.values())):
        # only other sensors of the same kind: the config's own names and order stay
        return [sensor(c, want[_ain(c)]) if _ain(c) in AINS and c.get("sensor")
                else copy.deepcopy(c) for c in cfg["_base"]["channels"]]

    others = [copy.deepcopy(c) for c in cfg["_base"]["channels"] if _ain(c) not in AINS]
    taken = {c["name"] for c in others} | set(special)
    first = {"thrust": cfg["analysis"]["thrust_channel"],
             "pressure": cfg["analysis"]["pressure_channel"]}
    out = []
    for ain, x in want.items():
        if not x:
            continue
        if x in special:
            out.append({**copy.deepcopy(next(c for c in base.values() if c["name"] == x)),
                        "physical": ain})
            continue
        kind = kind_of(lib[x])
        name, n = first.get(kind, kind), 1
        while name in taken:
            n += 1
            name = f"{first.get(kind, kind)}{n}"
        taken.add(name)
        out.append(sensor({"name": name, "physical": ain, "terminal": "rse", "range_v": 10.0,
                           "plot_group": kind, "tare": kind in ("thrust", "pressure")}, x))
    return out + others


def apply(cfg: dict, layout: list[str]) -> None:
    """Use a layout. ValueError, and nothing changed, if it can't work."""
    from .config import validate
    if not supported(cfg):
        raise ValueError("this config's inputs are wired differentially: edit its [[channels]]")
    new = copy.deepcopy(cfg)
    new["channels"] = build(cfg, layout)
    base, names = cfg["_base"], {c["name"] for c in new["channels"]}
    cont = base["continuity"] if base["continuity"] in names and not cfg.get("_direct") else ""
    new["igniter"]["continuity_channel"] = cont
    new["safety"]["require_continuity"] = bool(cont) and base["require"]
    validate(new)
    for k in ("channels", "igniter", "safety"):
        cfg[k] = new[k]


def path_for(cfg: dict) -> Path | None:
    p = cfg.get("_config_path")
    return Path(p).with_suffix(".inputs.json") if p else None


def store(cfg: dict, layout: list[str]) -> None:
    path = path_for(cfg)
    if path is not None:
        write_json(path, dict(zip(AINS, layout)))


def load_into(cfg: dict) -> None:
    """Use the layout chosen last. A bad file must not stop the stand."""
    path = path_for(cfg)
    if path is None or not path.exists():
        return
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        apply(cfg, [d[a] for a in AINS])
    except (OSError, ValueError, KeyError, TypeError) as e:
        log.error("%s can't be used (%s): using the channels of the config", path, e)
