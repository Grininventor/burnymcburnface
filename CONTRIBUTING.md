# Changing the code

You need Python 3.11 or newer and Git, but no hardware.

```bash
git clone https://github.com/Grininventor/static-fire-daq.git
cd static-fire-daq
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-station.txt -r requirements-stand-t7.txt pytest
cp config.t7.example.toml config.toml
python -m staticfire.station --open local --sim
```
On Windows: `py -m venv .venv`, `.venv\Scripts\activate`, and `copy` instead of `cp`.

To practise firing, set `type = "udp"` under `[radio]` in `config.toml` and run these in two terminals:
```bash
python -m staticfire.stand_gui --config config.toml --sim
python -m staticfire.station --config config.toml --open station
```

## Where to look
The first lines of each file in `staticfire/` say what it does. New sensors and pins only need
`config.toml`.

| To change | See |
|---|---|
| the firing rules, recording | `stand.py` |
| the DAQ | `hardware.py`: classes like `T7Daq` and `T7Igniter` |
| the calculations | `analysis.py`, `ballistics.py` |
| the app | `app.py`, `station.py`, `dashboard.py`, `theme.py` |

## Safety
- Every safety check belongs in `stand.py`: a fault at the station must never be able to fire.
- The fire line must be safe at start, at exit and after a crash.
- Try changes with the simulator, then with a lamp or meter. Never test new code with an igniter or motor.

## Tests and pull requests
`python -m pytest tests` takes several minutes, silently; one file at a time is faster. Add a test for
what you change, and say in the pull request whether you tried it on real hardware. Your change is
published under the same licence, [GPL version 3](LICENSE).

## Making a release
Raise `__version__` in `staticfire/__init__.py`, and `LEVEL` in `staticfire/update.py` if the Pi needs
more than new Python files. Commit, then `git tag v0.2.0 && git push origin v0.2.0`. GitHub builds the
downloads and makes a draft for you to publish. To build only the app: `packaging/build_mac.sh`, or
`python packaging/build_app.py` on Windows.
