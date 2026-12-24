"""Updating the program on the stand computer from the station, over the cable.

The station sends its own copy of this package. The stand accepts it only while SAFE and not
recording, tries it in a separate process with its own config, puts it in place of the old
one, and restarts. setup/update_guard.py goes back to the old one if the new one doesn't get as
far as hearing the station. Recordings, config, calibrations and inputs are not touched.

Only for a stand that runs as a service (docs/staticfire-stand.service sets ENV), as that
starts the program again. Raise LEVEL when a version needs more than new Python files, such as
another system package: those need setup/pi_setup.sh.
"""
from __future__ import annotations

import functools
import hashlib
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Callable

from . import __version__, protocol as P
from .calibration import write_json

log = logging.getLogger("update")

LEVEL = 1
ENV = "STATICFIRE_UPDATES"
PACKAGE = Path(__file__).resolve().parent
FILE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\.(py|svg)")
CHUNK = 1000                       # with its frame it still fits in one network packet
MAX_SIZE = 5_000_000
USB_NET = ipaddress.ip_network("10.12.194.0/28")       # the Pi's USB cable, see setup/pi_usb.sh
STARTED = time.monotonic()
CONFIRM_S, GIVE_UP_S = 5, 180      # the new program must hear the station within GIVE_UP_S


# ------------------------------------------------------------------ the package
def _files(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes().replace(b"\r\n", b"\n")          # as Git may have on Windows
            for p in sorted(folder.iterdir()) if FILE.fullmatch(p.name)}


def _build(files: dict[str, bytes]) -> str:
    h = hashlib.sha256()
    for name in sorted(files):
        h.update(f"{name} {len(files[name])}\n".encode() + files[name])
    return h.hexdigest()[:12]


@functools.cache
def own_build() -> str:
    """Tells programs with the same version number apart. Call it before the files change."""
    return for_stand()[1]["build"] if getattr(sys, "frozen", False) else _build(_files(PACKAGE))


def make_package(folder: Path = PACKAGE) -> bytes:
    files = _files(folder)
    man = {"version": __version__, "level": LEVEL, "build": _build(files)}
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(man))
        for name, data in files.items():
            z.writestr(f"staticfire/{name}", data)
    return out.getvalue()


def open_package(data: bytes) -> tuple[dict, dict[str, bytes]]:
    """Its manifest and files. ValueError if it isn't exactly what make_package makes."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if sum(i.file_size for i in z.infolist()) > 10 * MAX_SIZE:
                raise ValueError("too big")
            man = json.loads(z.read("manifest.json"))
            files = {}
            for n in z.namelist():
                if n == "manifest.json":
                    continue
                folder, _, name = n.partition("/")
                if folder != "staticfire" or not FILE.fullmatch(name):
                    raise ValueError(f"unexpected file {n!r}")
                files[name] = z.read(n)
    except (zipfile.BadZipFile, KeyError, json.JSONDecodeError) as e:
        raise ValueError(f"not an update ({e})") from e
    if man.get("build") != _build(files) or "stand.py" not in files:
        raise ValueError("incomplete")
    return man, files


@functools.cache
def for_stand() -> tuple[bytes, dict]:
    """The package this station can send, and its manifest."""
    if getattr(sys, "frozen", False):              # the apps have no .py files: they bring this
        from .appsupport import bundled_file
        data = bundled_file("stand.zip").read_bytes()
    else:
        data = make_package()
    return data, open_package(data)[0]


def number(version: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", version)[:3])


# ------------------------------------------------------------------ on the stand
class Updater:
    QUIET_S = 20                   # the station went away in the middle of sending

    def __init__(self, cfg: dict, tx, root: Path = PACKAGE.parent):
        self.cfg, self.tx, self.root = cfg, tx, root
        self.on = os.environ.get(ENV) == "1"
        self.path = root / "update_state.json"
        self.step, self.msg = "", ""               # "", "receiving", "checking", "ready"
        self.new: dict = {}
        self.chunks: dict[int, bytes] = {}
        self.heard = 0.0
        own_build()
        self.state = self._read() if self.on else {}
        if self.state.get("status") == "trying" and self.state.get("build") != own_build():
            self._write({"status": "failed", "version": self.state.get("version", ""),
                         "msg": "the update was interrupted"})

    def _read(self) -> dict:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self, state: dict) -> None:
        self.state = state
        write_json(self.path, state)

    @property
    def busy(self) -> bool:
        if self.step == "receiving" and time.monotonic() - self.heard > self.QUIET_S:
            self._stop("the station stopped sending")
        return bool(self.step)

    def _stop(self, msg: str) -> None:
        log.warning("update: %s", msg)
        self.step, self.msg, self.new, self.chunks = "", msg, {}, {}

    def refusal(self) -> str:
        """Why the program can't be updated over this link, or ""."""
        if not self.on:
            return "it was started by hand: update it on that computer"
        if self.cfg["radio"].get("type") != "udp":
            return "the radio is too slow for this: connect the stand by cable"
        if self.cfg["update"]["from"] == "off":
            return "switched off in the stand's config"
        try:
            ip = ipaddress.ip_address((self.tx.peer or ("",))[0])
        except (AttributeError, ValueError):
            return "no connection by cable"
        if self.cfg["update"]["from"] == "usb" and not (ip in USB_NET or ip.is_loopback):
            return ("connect it by its USB cable, or allow the network in its config "
                    '([update] from = "network")')
        return ""

    def about(self) -> dict:
        failed = self.state.get("status") == "failed"
        return {"ok": True, "msg": "", "version": __version__, "build": own_build(),
                "level": LEVEL, "refusal": self.refusal(),
                "step": self.step if self.busy else "", "problem": self.msg,
                "trying": self.state.get("status") == "trying",
                "failed": self.state.get("msg", "") if failed else ""}

    def begin(self, m: dict) -> dict:
        why = self.refusal()
        if not why and self.step in ("checking", "ready"):
            why = "an update is being installed"
        if not why and self.state.get("status") == "trying":
            why = "the last update is still being tried"
        if not why and int(m["level"]) > LEVEL:
            why = "this version needs more than new files: run setup/pi_setup.sh once"
        size = int(m["size"])
        if not why and not 0 < size <= MAX_SIZE:
            why = "wrong size"
        if why:
            return {"ok": False, "msg": why}
        self.new = {"size": size, "sha256": m["sha256"], "key": secrets.token_hex(8),
                    "xfer": secrets.randbelow(0xFFFF) + 1, "total": -(-size // CHUNK)}
        self.chunks, self.step, self.msg = {}, "receiving", ""
        self.heard = time.monotonic()
        return {"ok": True, "msg": "", "key": self.new["key"], "xfer": self.new["xfer"],
                "chunk": CHUNK}

    def chunk(self, body: bytes) -> None:
        xfer, i, total, data = P.unpack_chunk(body)
        if self.step == "receiving" and xfer == self.new["xfer"] and total == self.new["total"] \
                and i < total and len(data) <= CHUNK:
            self.chunks[i] = data
            self.heard = time.monotonic()

    def _mine(self, m: dict) -> bool:
        return self.step == "receiving" and secrets.compare_digest(str(m.get("key")), self.new["key"])

    def missing(self, m: dict) -> dict:
        if not self._mine(m):
            return {"ok": False, "msg": self.msg or "no update is being sent"}
        self.heard = time.monotonic()
        return {"ok": True, "msg": "", "idx": [i for i in range(self.new["total"])
                                               if i not in self.chunks][:32]}

    def apply(self, m: dict) -> dict:
        if not self._mine(m):
            return {"ok": False, "msg": self.msg or "no update is being sent"}
        data = b"".join(self.chunks.get(i, b"") for i in range(self.new["total"]))
        if len(data) != self.new["size"] or \
                hashlib.sha256(data).hexdigest() != self.new["sha256"]:
            self._stop("the update did not arrive complete")
            return {"ok": False, "msg": self.msg}
        self.step, self.chunks = "checking", {}
        threading.Thread(target=self._check, args=(data,), daemon=True, name="update").start()
        return {"ok": True, "msg": "checking"}

    def _check(self, data: bytes) -> None:
        """Unpack it beside the old one and see whether it starts, with this stand's config."""
        try:
            man, files = open_package(data)
            tmp = self.root / "update_tmp"
            shutil.rmtree(tmp, ignore_errors=True)
            (tmp / "staticfire").mkdir(parents=True)
            for name, text in files.items():
                (tmp / "staticfire" / name).write_bytes(text)
            r = subprocess.run([sys.executable, "-m", "staticfire.stand", "--check", "--config",
                                self.cfg["_config_path"]], cwd=tmp, timeout=90,
                               stdin=subprocess.DEVNULL, capture_output=True, text=True)
            if r.returncode:
                lines = (r.stderr or r.stdout).strip().splitlines()
                raise ValueError(f"it does not run here: {lines[-1] if lines else r.returncode}")
            self.new = man
            self.step = "ready"
        except Exception as e:
            self._stop(f"the new program was not installed: {e}")

    def install(self) -> bool:
        """Swap the programs. True: end now, to be started again as the new one."""
        cur, old = self.root / "staticfire", self.root / "staticfire.old"
        try:
            shutil.rmtree(old, ignore_errors=True)
            os.sync()                              # all of it on the card before it counts
            self._write({"status": "trying", "starts": 0, "version": self.new["version"],
                         "build": self.new["build"]})
            cur.rename(old)
            try:
                (self.root / "update_tmp" / "staticfire").rename(cur)
            except OSError:
                old.rename(cur)
                raise
            os.sync()
        except OSError as e:
            self._write({"status": "failed", "version": self.new.get("version", ""), "msg": str(e)})
            self._stop(f"the new program was not installed: {e}")
            return False
        log.info("updated from %s to %s", __version__, self.new["version"])
        return True

    def watch(self, heard: float, may_stop: bool) -> bool:
        """The new program, just started: it works once it hears the station. True: go back."""
        if self.state.get("status") != "trying":
            return False
        now = time.monotonic()
        if heard and now - STARTED > CONFIRM_S:
            self._write({"status": "ok", "version": __version__})
            log.info("the update works")
        elif may_stop and now - STARTED > GIVE_UP_S:
            self._write({**self.state, "give_up": "the new program could not reach the station"})
            return True
        return False


# ------------------------------------------------------------------ at the station
def offer(about: dict, man: dict) -> tuple[bool, str]:
    """Whether to offer this station's program to the stand, and what to say."""
    v = about["version"]
    if about["build"] == man["build"]:
        return False, f"Version {v}, the same as this app."
    if number(v) > number(man["version"]):
        return False, f"Version {v}, newer than this app ({man['version']}): update the app."
    text = f"Version {v}. This app has " + (man["version"] if v != man["version"] else
                                            "another build of it") + "."
    if about["level"] < man["level"]:
        return False, text + " This one needs more than new files: run setup/pi_setup.sh once."
    if about["refusal"]:
        return False, f"{text} It can't be updated from here: {about['refusal']}."
    return True, text


def send(client, progress: Callable[[int, str], None] = lambda pct, text: None,
         package: tuple[bytes, dict] | None = None, timeout: float = 240) -> dict:
    """Install the package on the stand, and wait until it runs there. Raises CommandError."""
    from .station_client import CommandError
    data, man = package or for_stand()
    r = client.command("update_begin", size=len(data), level=man["level"],
                       sha256=hashlib.sha256(data).hexdigest())
    n, total = r["chunk"], -(-len(data) // r["chunk"])
    for _ in range(2000):
        idx = client.command("update_missing", key=r["key"])["idx"]
        if not idx:
            break
        progress(int(60 * idx[0] / total), "Sending…")
        for i in idx:
            client.send_raw(P.Msg.UPDATE, P.pack_chunk(r["xfer"], i, total, data[i * n:(i + 1) * n]))
        time.sleep(0.05)
    client.command("update_apply", key=r["key"])
    progress(65, "The stand is trying it…")
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        time.sleep(1)
        try:
            a = client.command("about", timeout=2)
        except CommandError:
            progress(80, "The stand is restarting…")
            continue
        if a["build"] == man["build"]:
            if not a["trying"]:
                return a
            progress(90, "The new program runs, last check…")
        elif not a["step"] and (a["problem"] or a["failed"]):
            raise CommandError("the stand keeps its old program: " + (a["problem"] or a["failed"]))
    raise CommandError("the stand did not come back with the new program. Look at its screen; it "
                       "goes back to the old program by itself if the new one doesn't work")
