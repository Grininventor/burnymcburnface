#!/bin/bash
# Builds the two Mac apps into dist/:
#   "Burny McBurnface.app"         ground station GUI
#   "Burny McBurnface Stand Simulator.app"  simulated stand, for testing without hardware
# Usage:  packaging/build_mac.sh      (needs .venv with requirements-station.txt, requirements-stand-t7.txt + pyinstaller)
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$PWD"
PY="$ROOT/.venv/bin/python"
DIST="${DIST:-$ROOT/dist}"      # set it to build elsewhere, e.g. while the apps are open

# the icon, from the drawing
ICONS="$ROOT/build/icon.iconset"; mkdir -p "$ICONS"
QT_QPA_PLATFORM=offscreen "$PY" - "$ROOT/staticfire/icon.svg" "$ICONS" <<'PYEOF'
import sys
from PyQt6 import QtGui, QtSvg
app = QtGui.QGuiApplication([])
svg = QtSvg.QSvgRenderer(sys.argv[1])
for n in (16, 32, 128, 256, 512):
    for k, tag in ((1, ""), (2, "@2x")):
        im = QtGui.QImage(n * k, n * k, QtGui.QImage.Format.Format_ARGB32)
        im.fill(0)
        p = QtGui.QPainter(im)
        svg.render(p)
        p.end()
        assert im.save(f"{sys.argv[2]}/icon_{n}x{n}{tag}.png")
PYEOF
iconutil -c icns "$ICONS" -o "$ROOT/build/icon.icns"

build() {   # name  bundle-id  entry-script  [extra args]
  local name="$1" bid="$2" entry="$3"; shift 3
  "$PY" -m PyInstaller --noconfirm --clean --windowed --log-level WARN \
    --name "$name" --osx-bundle-identifier "$bid" \
    --icon "$ROOT/build/icon.icns" --add-data "$ROOT/staticfire/icon.svg:staticfire" \
    --add-data "$ROOT/config.example.toml:examples" \
    --add-data "$ROOT/config.t7.example.toml:examples" \
    --exclude-module tkinter --exclude-module PyQt5 --exclude-module PySide6 \
    --distpath "$DIST" --workpath "$ROOT/build/pyinstaller" \
    --specpath "$ROOT/build/pyinstaller" \
    "$@" "$ROOT/$entry"
}

build "Burny McBurnface" "org.staticfire.station" packaging/station_app.py --hidden-import labjack.ljm
build "Burny McBurnface Stand Simulator" "org.staticfire.standsim" packaging/stand_sim_app.py \
  --exclude-module matplotlib --exclude-module pyqtgraph

rm -rf "$DIST/Burny McBurnface" "$DIST/Burny McBurnface Stand Simulator"  # onedir leftovers
echo
echo "Built:"
du -sh "$DIST/"*.app
