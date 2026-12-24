# Changing Burny McBurnface

You're welcome to clone it, change it for your own stand and share your version. The licence is
[GPL version 3](LICENSE): if you give your version to others, give them its source code under the
same licence. You don't have to publish what you only use yourself.

## Start
You need Python 3.11 or newer and Git, on macOS, Windows or Linux. No hardware.

```bash
git clone https://github.com/Grininventor/static-fire-daq.git
cd static-fire-daq
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-station.txt -r requirements-stand-t7.txt pytest
cp config.t7.example.toml config.toml
python -m staticfire.station --open local --sim
```

On Windows use `py -m venv .venv`, `.venv\Scripts\activate` and `copy` instead of `cp`.

That is the app with a simulated T7, which only records. To try arming and firing too, set
`type = "udp"` under `[radio]` in `config.toml`, then start the stand and the station in two
terminals:

```bash
python -m staticfire.stand_gui --config config.toml --sim
python -m staticfire.station --config config.toml --open station
```

`config.toml` and the recordings are ignored by Git, so your own settings stay on your computer.

## Where things are
The table under [Files](README.md#files) says what each file does. For common changes:

| You want to | Look at |
|---|---|
| add a sensor | only `[sensors]` in your `config.toml` |
| use other pins or relays | only your `config.toml` |
| support another DAQ | `staticfire/hardware.py`: a class like `T7Daq`, and one for the fire line like `T7Igniter` |
| change what is calculated | `staticfire/analysis.py` |
| change the look | `staticfire/theme.py`, `dashboard.py`, `station.py` |
| change what the stand allows | `staticfire/stand.py`. Read the next part first |

## Safety
This program can light a rocket motor.

- The **stand** decides what is allowed, never the station: a bug or a lost link at the station
  must not be able to fire. Keep every check in `stand.py`.
- The fire line must be safe at start, at exit and after a crash.
- Try changes with the simulator, then on the real stand with a lamp or meter **instead of an
  igniter**. Never test new code with a motor.
- Read [Safety design](README.md#safety-design). The physical arm key stays, whatever the software does.

## Tests
```bash
python -m pytest tests
```

They need no hardware and make no sound, and take several minutes. While you work, run only the
file that fits, such as `python -m pytest tests/test_system.py`. Add a test for what you change,
above all in `stand.py`.

## Sharing a change
Fork the repository on GitHub, push your change to a branch and open a pull request. Say what it
changes, and whether you tried it on real hardware. By opening one you agree that your change is
published under the same licence.
