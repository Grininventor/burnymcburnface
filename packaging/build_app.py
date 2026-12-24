"""Builds the desktop apps for the computer it runs on (macOS or Windows) into dist/:
"Burny McBurnface" and "Burny McBurnface Stand Simulator".

    python packaging/build_app.py [--dist FOLDER]

Needs requirements-station.txt, requirements-stand-t7.txt and pyinstaller. stand.zip in
them is the program the station can send to the stand computer (staticfire/update.py).
"""
import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "build"
NAME = "Burny McBurnface"
MAC = sys.platform == "darwin"
sys.path.insert(0, str(ROOT))


def icon() -> Path:
    """The icon of this system, from the drawing."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6 import QtGui, QtSvg
    app = QtGui.QGuiApplication([])
    svg = QtSvg.QSvgRenderer(str(ROOT / "staticfire" / "icon.svg"))

    def draw(px: int, to: Path) -> None:
        im = QtGui.QImage(px, px, QtGui.QImage.Format.Format_ARGB32)
        im.fill(0)
        p = QtGui.QPainter(im)
        svg.render(p)
        p.end()
        if not im.save(str(to)):
            raise SystemExit(f"could not write {to}")
    if MAC:
        folder = BUILD / "icon.iconset"
        folder.mkdir(parents=True, exist_ok=True)
        for n in (16, 32, 128, 256, 512):
            draw(n, folder / f"icon_{n}x{n}.png")
            draw(2 * n, folder / f"icon_{n}x{n}@2x.png")
        out = BUILD / "icon.icns"
        subprocess.run(["iconutil", "-c", "icns", folder, "-o", out], check=True)
    else:
        from PIL import Image
        draw(256, BUILD / "icon.png")
        out = BUILD / "icon.ico"
        Image.open(BUILD / "icon.png").save(out, sizes=[(n, n) for n in (16, 32, 48, 64, 128, 256)])
    del app
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dist", type=Path, default=ROOT / "dist")
    dist = ap.parse_args().dist
    from staticfire.update import make_package
    BUILD.mkdir(exist_ok=True)
    (BUILD / "stand.zip").write_bytes(make_package())
    ico = icon()

    def build(name: str, bundle_id: str, entry: str, *extra: str) -> None:
        subprocess.run([
            sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed",
            "--log-level", "WARN", "--name", name, "--icon", str(ico),
            *(["--osx-bundle-identifier", bundle_id] if MAC else []),
            "--add-data", f"{ROOT / 'staticfire' / 'icon.svg'}:staticfire",
            "--add-data", f"{ROOT / 'config.t7.example.toml'}:examples",
            "--add-data", f"{BUILD / 'stand.zip'}:examples",
            "--add-data", f"{ROOT / 'LICENSE'}:.",
            "--exclude-module", "tkinter", "--exclude-module", "PyQt5",
            "--exclude-module", "PySide6", "--distpath", str(dist),
            "--workpath", str(BUILD / "pyinstaller"), "--specpath", str(BUILD / "pyinstaller"),
            *extra, str(ROOT / "packaging" / entry)], check=True)
        if MAC:
            shutil.rmtree(dist / name, ignore_errors=True)       # only the .app is needed
    build(NAME, "org.staticfire.station", "station_app.py", "--hidden-import", "labjack.ljm")
    build(f"{NAME} Stand Simulator", "org.staticfire.standsim", "stand_sim_app.py",
          "--exclude-module", "matplotlib", "--exclude-module", "pyqtgraph")
    print(f"Built in {dist}")


if __name__ == "__main__":
    main()
