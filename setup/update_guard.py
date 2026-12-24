#!/usr/bin/env python3
"""Runs before each start of the stand program (see docs/staticfire-stand.service). After an
update from the station it counts the starts: a new program that doesn't get as far as talking
to the station is replaced by the one before it.

Updates never change this file, and it uses nothing of the program: it must work when that
doesn't. The other half is staticfire/update.py.
"""
import json
import os
import shutil
import sys
from pathlib import Path

MAX_STARTS = 3


def write(path: Path, state: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def guard(root: Path) -> str:
    """What was done, or ""."""
    cur, old, path = root / "staticfire", root / "staticfire.old", root / "update_state.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(state, dict)
    except (OSError, ValueError, AssertionError):
        state = {}
    why = ""
    if not cur.exists():
        why = "the update was interrupted"          # the power went off between two renames
    elif state.get("status") == "trying":
        state["starts"] = state.get("starts", 0) + 1
        if state.get("give_up"):
            why = state["give_up"]
        elif state["starts"] > MAX_STARTS:
            why = "the new program did not start"
        else:
            write(path, state)
    if not why:
        return ""
    if old.exists():
        bad = root / "staticfire.bad"
        shutil.rmtree(bad, ignore_errors=True)
        if cur.exists():
            cur.rename(bad)
        old.rename(cur)
        shutil.rmtree(bad, ignore_errors=True)
    write(path, {"status": "failed", "version": state.get("version", ""), "msg": why})
    return why


if __name__ == "__main__":
    done = guard(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[1])
    if done:
        print(f"back to the program before the update: {done}", flush=True)
