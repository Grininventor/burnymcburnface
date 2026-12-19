"""Helpers for the packaged desktop apps (macOS .app bundles).

The apps keep their config and data in ~/Documents/StaticFire, so they're
easy to find and edit. On first launch the example configs are copied there.
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

APP_DIR = Path.home() / "Documents" / "StaticFire"
EXAMPLES = ("config.example.toml", "config.t7.example.toml")


def bundled_file(name: str) -> Path:
    """A file shipped inside the app (or the repo, when run from source)."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    for cand in (base / "examples" / name, base / name):
        if cand.exists():
            return cand
    raise FileNotFoundError(name)


def app_config_path() -> Path:
    """~/Documents/StaticFire/config.toml, created from the example on first use."""
    APP_DIR.mkdir(parents=True, exist_ok=True)
    for name in EXAMPLES:
        dst = APP_DIR / name
        if not dst.exists():
            try:
                shutil.copy(bundled_file(name), dst)
            except FileNotFoundError:
                pass
    cfg = APP_DIR / "config.toml"
    if not cfg.exists():
        shutil.copy(APP_DIR / "config.example.toml", cfg)
    return cfg
