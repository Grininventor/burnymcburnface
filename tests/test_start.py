"""Every way to start the station from the README really opens it."""
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("module", ["staticfire.station", "staticfire.app"])
def test_starts_and_stays_open(module, tmp_path):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", HOME=str(tmp_path), XDG_CONFIG_HOME=str(tmp_path),
               PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    p = subprocess.Popen([sys.executable, "-m", module, "--open", "analysis"], cwd=tmp_path, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        out = p.communicate(timeout=6)[0]
    except subprocess.TimeoutExpired:
        return
    finally:
        p.kill()
        p.wait()
    pytest.fail(f"closed by itself, exit code {p.returncode}: {out[-1500:]}")
