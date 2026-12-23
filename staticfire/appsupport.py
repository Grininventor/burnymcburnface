"""Helpers for the packaged desktop apps (macOS .app bundles).

The apps keep their config and data in ~/Documents/StaticFire, so they're
easy to find and edit. On first launch the example config is copied there.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

APP_DIR = Path.home() / "Documents" / "StaticFire"
EXAMPLE = "config.t7.example.toml"


def bundled_file(name: str) -> Path:
    """A file shipped inside the app (or the repo, when run from source)."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    for cand in (base / "examples" / name, base / name):
        if cand.exists():
            return cand
    raise FileNotFoundError(name)


def app_config_path() -> Path:
    """~/Documents/StaticFire/config.toml, created from the example on first use. The new one
    uses the network on this Mac, so the station finds the simulated stand straight away."""
    APP_DIR.mkdir(parents=True, exist_ok=True)
    cfg = APP_DIR / "config.toml"
    if not cfg.exists():
        text = bundled_file(EXAMPLE).read_text(encoding="utf-8")
        for key, value in (("type", '"udp"'), ("max_bytes_per_s", "0"), ("chunk_size", "1200")):
            text = re.sub(rf"(?m)^({key} *)=.*", rf"\1= {value}", text)
        cfg.write_text(text, encoding="utf-8")
    return cfg
