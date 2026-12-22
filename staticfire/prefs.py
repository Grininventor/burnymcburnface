"""Small per-computer choices made in the station (voice, graph colours). The config
file stays the user's own: the program never writes to it."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def user_dir(kind: str) -> Path:
    """Per-user folder of this program: kind = "cache" or "settings"."""
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / ("Caches" if kind == "cache" else "Application Support") \
            / "StaticFire"
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local")) / "StaticFire"
    env, default = (("XDG_CACHE_HOME", ".cache") if kind == "cache" else
                    ("XDG_CONFIG_HOME", ".config"))
    return Path(os.environ.get(env) or home / default) / "staticfire"


def load(name: str) -> dict:
    try:
        d = json.loads((user_dir("settings") / f"{name}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def save(name: str, d: dict) -> None:
    p = user_dir("settings") / f"{name}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d), encoding="utf-8")
