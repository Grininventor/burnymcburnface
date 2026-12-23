#!/usr/bin/env python3
"""Downloads, on a computer with internet, all that a Raspberry Pi 5 without internet needs
to become the stand computer. Everything goes to setup/offline, which pi_setup.sh then uses.

    python3 setup/fetch_offline.py

For Raspberry Pi OS Lite (64-bit), "Trixie". The list of what that system already has comes
from Raspberry Pi, so only the missing packages are fetched. Every package is checked against
the checksum in its package index.
"""
import gzip
import hashlib
import json
import lzma
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

OUT = Path(__file__).resolve().parent / "offline"
WANTED = ["python3-numpy", "python3-serial", "python3-venv", "python3-pygame", "unzip", "curl",
          "libusb-1.0-0", "libegl1", "libgles2", "libgl1-mesa-dri"]
IMAGES = "https://downloads.raspberrypi.com/raspios_lite_arm64/images/"
DEBIAN, RPI = "https://deb.debian.org/debian", "https://archive.raspberrypi.com/debian"
SECURITY = "https://deb.debian.org/debian-security"
INDEXES = [(DEBIAN, "trixie"), (DEBIAN, "trixie-updates"), (SECURITY, "trixie-security"),
           (RPI, "trixie")]
LJM = "https://files.labjack.com/installers/LJM/Linux/AArch64/release/LabJack-LJM_2025-05-07.zip"


def get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "offline-fetch"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def _order(c: str) -> int:
    return -1 if c == "~" else 0 if not c or c.isdigit() else ord(c) if c.isalpha() else ord(c) + 256


def _cmp_part(a: str, b: str) -> int:
    while a or b:
        x, y = re.match(r"\D*", a).group(), re.match(r"\D*", b).group()
        for i in range(max(len(x), len(y))):
            d = _order(x[i:i + 1]) - _order(y[i:i + 1])
            if d:
                return d
        a, b = a[len(x):], b[len(y):]
        x, y = re.match(r"\d*", a).group(), re.match(r"\d*", b).group()
        if int(x or 0) != int(y or 0):
            return int(x or 0) - int(y or 0)
        a, b = a[len(x):], b[len(y):]
    return 0


def compare(a: str, b: str) -> int:
    """Debian's order of versions: <0, 0 or >0."""
    def split(v):
        epoch, _, rest = v.rpartition(":")
        up, _, rev = rest.rpartition("-") if "-" in rest else (rest, "", "")
        return int(epoch or 0), up, rev
    (e1, u1, r1), (e2, u2, r2) = split(a), split(b)
    return e1 - e2 or _cmp_part(u1, u2) or _cmp_part(r1, r2)


def fits(have: str, op: str, want: str) -> bool:
    c = compare(have, want)
    return {"": True, "=": c == 0, ">=": c >= 0, "<=": c <= 0, ">>": c > 0, "<<": c < 0}[op]


def parse(field: str) -> list:
    """"a (>= 1) | b, c" -> [[(a, >=, 1), (b, "", "")], [(c, "", "")]]"""
    out = []
    for group in filter(str.strip, field.split(",")):
        alts = []
        for x in group.split("|"):
            m = re.match(r"\s*([a-z0-9][a-z0-9+.-]*)(?::\w+)?\s*(?:\(\s*([<>=]+)\s*([^\s)]+)\s*\))?", x)
            alts.append((m[1], m[2] or "", m[3] or ""))
        out.append(alts)
    return out


def index(base: str, suite: str) -> list:
    for ext, opener in (("xz", lzma.decompress), ("gz", gzip.decompress)):
        try:
            text = opener(get(f"{base}/dists/{suite}/main/binary-arm64/Packages.{ext}")).decode()
            break
        except urllib.error.HTTPError:
            continue
    else:
        sys.exit(f"No package index at {base} {suite}")
    out = []
    for block in text.split("\n\n"):
        d = dict(re.findall(r"^([A-Za-z0-9-]+): (.*)$", block, re.M))
        if "Package" in d:
            out.append({**d, "base": base})
    return out


def resolve(installed: dict, packages: list) -> list:
    """The packages to add, with their dependencies, to what the system has."""
    newest, provides = {}, {}
    for p in packages:
        old = newest.get(p["Package"])
        if old is None or compare(p["Version"], old["Version"]) > 0:
            newest[p["Package"]] = p
    for p in newest.values():
        for alts in parse(p.get("Provides", "")):
            provides.setdefault(alts[0][0], []).append((p, alts[0][2]))
    chosen: dict = {}

    def have(name, op, ver) -> bool:
        v = chosen[name]["Version"] if name in chosen else installed.get(name)
        if v is not None and fits(v, op, ver):
            return True
        return any((p["Package"] in chosen or p["Package"] in installed) and
                   (not op or (pv and fits(pv, op, ver))) for p, pv in provides.get(name, []))

    def add(p):
        chosen[p["Package"]] = p
        for alts in parse(p.get("Pre-Depends", "")) + parse(p.get("Depends", "")):
            if any(have(*a) for a in alts):
                continue
            for name, op, ver in alts:
                q = newest.get(name)
                if q and fits(q["Version"], op, ver):
                    add(q)
                    break
                q = next((x for x, pv in provides.get(name, [])
                          if not op or (pv and fits(pv, op, ver))), None)
                if q:
                    add(q)
                    break
            else:
                sys.exit(f"{p['Package']} needs {alts}, which was not found")
    for name in WANTED:
        if name not in installed:
            add(newest[name])
    return list(chosen.values())


def main() -> None:
    folder = re.findall(r'href="(raspios_lite_arm64-[\d-]+/)"', get(IMAGES).decode())[-1]
    name = re.findall(r'href="([^"]+\.info)"', get(IMAGES + folder).decode())[-1]
    if "trixie" not in name:
        sys.exit(f"The current system is {name}: this script is only for Trixie")
    info = get(IMAGES + folder + name).decode()
    installed = {n.split(":")[0]: v for n, v in re.findall(r"^ii  (\S+)\s+(\S+)", info, re.M)}
    todo = resolve(installed, [p for base, suite in INDEXES for p in index(base, suite)])
    size = sum(int(p["Size"]) for p in todo)
    print(f"{name}: {len(installed)} packages; {len(todo)} to add, {size / 1e6:.0f} MB")
    for p in todo:
        if p["Package"] in installed:
            print(f"  newer than the system's: {p['Package']} {installed[p['Package']]} -> {p['Version']}")
    if "--list" in sys.argv:
        print("\n".join(f"  {p['Package']} {p['Version']} {int(p['Size']) / 1e6:.1f}" for p in todo))
        return
    if OUT.exists():
        shutil.rmtree(OUT)
    (OUT / "debs").mkdir(parents=True)
    for p in todo:
        data = get(f"{p['base']}/{p['Filename']}")
        if hashlib.sha256(data).hexdigest() != p["SHA256"]:
            sys.exit(f"{p['Package']}: wrong checksum")
        (OUT / "debs" / Path(p["Filename"]).name).write_bytes(data)
    (OUT / "ljm.zip").write_bytes(get(LJM))
    subprocess.run([sys.executable, "-m", "pip", "download", "-q", "--no-deps", "--only-binary=:all:",
                    "-d", str(OUT / "wheels"), "labjack-ljm>=1.21"], check=True)
    (OUT / "made_for.json").write_text(json.dumps(
        {"system": name, "packages": {p["Package"]: p["Version"] for p in todo}}, indent=1))
    total = sum(f.stat().st_size for f in OUT.rglob("*") if f.is_file())
    print(f"Saved in {OUT}: {total / 1e6:.0f} MB")


if __name__ == "__main__":
    main()
