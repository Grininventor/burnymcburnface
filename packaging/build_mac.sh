#!/bin/bash
# Builds the two Mac apps into dist/:
#   "Static Fire Station.app"         ground station GUI
#   "Static Fire Stand Simulator.app"  simulated stand, for testing without hardware
# Usage:  packaging/build_mac.sh      (needs .venv with requirements-station.txt, requirements-stand-t7.txt + pyinstaller)
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$PWD"
PY="$ROOT/.venv/bin/python"
DIST="${DIST:-$ROOT/dist}"      # set it to build elsewhere, e.g. while the apps are open

build() {   # name  bundle-id  entry-script  [extra args]
  local name="$1" bid="$2" entry="$3"; shift 3
  "$PY" -m PyInstaller --noconfirm --clean --windowed --log-level WARN \
    --name "$name" --osx-bundle-identifier "$bid" \
    --add-data "$ROOT/config.example.toml:examples" \
    --add-data "$ROOT/config.t7.example.toml:examples" \
    --exclude-module tkinter --exclude-module PyQt5 --exclude-module PySide6 \
    --distpath "$DIST" --workpath "$ROOT/build/pyinstaller" \
    --specpath "$ROOT/build/pyinstaller" \
    "$@" "$ROOT/$entry"
}

build "Static Fire Station" "org.staticfire.station" packaging/station_app.py --hidden-import labjack.ljm
build "Static Fire Stand Simulator" "org.staticfire.standsim" packaging/stand_sim_app.py \
  --exclude-module matplotlib --exclude-module pyqtgraph

rm -rf "$DIST/Static Fire Station" "$DIST/Static Fire Stand Simulator"  # onedir leftovers
echo
echo "Built:"
du -sh "$DIST/"*.app
