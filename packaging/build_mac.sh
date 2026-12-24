#!/bin/bash
# Builds the two Mac apps into dist/, see build_app.py. Set DIST to build elsewhere, e.g. while
# the apps are open. Needs .venv with requirements-station.txt, requirements-stand-t7.txt and
# pyinstaller.
set -euo pipefail
cd "$(dirname "$0")/.."
.venv/bin/python packaging/build_app.py --dist "${DIST:-$PWD/dist}"
