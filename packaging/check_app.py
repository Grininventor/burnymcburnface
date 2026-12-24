"""Starts the built apps, without a window or sound, and sees whether they keep running."""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DIST = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parents[1] / "dist")
bad = 0
for name in ("Burny McBurnface", "Burny McBurnface Stand Simulator"):
    exe = DIST / f"{name}.app/Contents/MacOS/{name}" if sys.platform == "darwin" else \
        DIST / name / f"{name}.exe"
    home = tempfile.mkdtemp()                       # not the settings of this user
    with tempfile.TemporaryFile("w+") as log:
        p = subprocess.Popen([exe], stdout=log, stderr=log, env={
            **os.environ, "QT_QPA_PLATFORM": "offscreen", "HOME": home, "USERPROFILE": home})
        time.sleep(20)
        ok = p.poll() is None
        p.kill()
        p.wait()
        log.seek(0)
        text = log.read()
    made = (Path(home) / "Documents" / "StaticFire" / "config.toml").exists()
    if not ok or not made or "Traceback" in text:
        bad += 1
        print(text[-3000:])
    print(f"{name}: {'runs' if ok else 'STOPPED'}, config {'made' if made else 'MISSING'}")
sys.exit(bad)
