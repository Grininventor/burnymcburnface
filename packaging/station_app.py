"""Entry point for the "Static Fire Station" Mac app."""
import os
from pathlib import Path

# PyInstaller points matplotlib at a new temporary folder on every launch, which
# rebuilds its font cache each time (~10 s). Keep it in a persistent cache.
_mpl = Path.home() / "Library" / "Caches" / "StaticFire" / "matplotlib"
_mpl.mkdir(parents=True, exist_ok=True)
os.environ["MPLCONFIGDIR"] = str(_mpl)

from staticfire.appsupport import app_config_path  # noqa: E402
from staticfire.station import main  # noqa: E402

if __name__ == "__main__":
    main(default_config=str(app_config_path()))
