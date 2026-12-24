"""Packs a release into release/. The names have no version in them, so that
https://github.com/OWNER/REPO/releases/latest/download/Burny-Pi.zip always works.

    python packaging/make_release.py           # Burny-Pi.zip and Burny-Weather-Station.zip
    python packaging/make_release.py --apps    # Burny-Mac.zip or Burny-Windows.zip, from dist/
"""
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "release"
PI = ["staticfire/*.py", "staticfire/icon.svg", "setup/*.sh", "setup/*.py", "docs/*.service",
      "requirements-stand-t7.txt", "config.t7.example.toml", "LICENSE"]


def pack(name: str, files: dict[str, Path]) -> None:
    with zipfile.ZipFile(OUT / name, "w", zipfile.ZIP_DEFLATED) as z:
        for to, src in sorted(files.items()):
            data = src.read_bytes()
            if src.suffix not in (".png",):
                data = data.replace(b"\r\n", b"\n")          # as Git may have on Windows
            z.writestr(to, data)
    print(name, len(files), "files")


def main() -> None:
    OUT.mkdir(exist_ok=True)
    if "--apps" in sys.argv:
        if sys.platform == "darwin":
            # ditto keeps the links and signatures inside the apps
            top = ROOT / "build" / "Burny McBurnface"
            subprocess.run(["rm", "-rf", top], check=True)
            top.mkdir(parents=True)
            for app in (ROOT / "dist").glob("Burny*.app"):
                subprocess.run(["ditto", app, top / app.name], check=True)
            subprocess.run(["ditto", "-c", "-k", "--keepParent", top, OUT / "Burny-Mac.zip"], check=True)
        else:
            with zipfile.ZipFile(OUT / "Burny-Windows.zip", "w", zipfile.ZIP_DEFLATED) as z:
                for p in sorted((ROOT / "dist").rglob("*")):
                    if p.is_file():
                        z.write(p, p.relative_to(ROOT / "dist"))
        return
    pi = {f"DAQ/{p.relative_to(ROOT).as_posix()}": p for pat in PI for p in ROOT.glob(pat)}
    pack("Burny-Pi.zip", {**pi, "DAQ/INSTALL.txt": ROOT / "packaging" / "install_pi.txt"})
    pack("Burny-Weather-Station.zip", {
        "Burny Weather Station/main.py": ROOT / "weather_station" / "main.py",
        "Burny Weather Station/LICENSE": ROOT / "LICENSE",
        "Burny Weather Station/INSTALL.txt": ROOT / "packaging" / "install_weather.txt"})


if __name__ == "__main__":
    main()
