"""Configuration loading (TOML) with defaults and sanity checks."""
from __future__ import annotations

import copy
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

MAX_POST_BURN_S = 300

DEFAULTS: dict = {
    "daq": {
        "backend": "ni6008",      # "ni6008" or "labjack_t7"
        "device": "",             # NI: "Dev1"; T7: serial number, IP or "ANY"
        "connection": "ANY",      # T7 only: "USB", "ETHERNET", "WIFI" or "ANY"
        "rate_hz": 1000,          # per channel
        "block_s": 0.05,          # read chunk size
        "resolution_index": 0,    # T7 only: 0 = default for stream
        "settling_us": 0,         # T7 only: 0 = automatic
    },
    "channels": [],
    "sensors": {},                # named calibrations, selectable per test
    "igniter": {
        "mode": "internal",       # "internal": this program fires the igniter
                                  # "external": a separate firing system does; we only record
        "ignition_sense_channel": "",   # external mode: AI channel that sees the firing voltage
        "ignition_sense_v": 2.0,  # ... ignition when that channel exceeds this (volts)
        "detect_thrust_n": 10.0,  # external mode: also trigger on a thrust rise (0 = off)
        "fire_line": "Dev1/port0/line0",
        "active_low": True,       # see README: 6008 DIO lines power up pulled HIGH
        "pulse_s": 1.0,
        "continuity_channel": "",  # name of an AI channel, "" = no continuity check
        "continuity_min_v": 0.5,
        "continuity_max_v": 4.5,
    },
    "safety": {
        "arm_timeout_s": 180,
        "link_timeout_s": 3.0,
        "countdown_s": 5,              # default, preselected in the station
        "countdown_options": [5, 10],  # what the station can choose from
        "require_continuity": True,
        "hold_timeout_s": 0.5,         # SHIFT counts as let go this long after its last signal
    },
    "arming": {                   # T7 only, optional, see arming.py. "" = not fitted
        "shift_line": "",         # relay that follows the SHIFT key, in series with fire_line
        "servo_line": "",         # servo that flips the arming switch: FIO0, 2, 3, 4 or 5
        "servo_on_us": 1900,      # servo positions, as pulse length
        "servo_off_us": 1100,
        "servo_rest_us": 1500,    # out of the way of the switch
        "servo_move_s": 0.6,      # time for each movement
        "switch_line": "",        # second pole of the switch, closed to GND = on
    },
    "buzzer": {                   # warning buzzer at the stand, internal mode only
        "line": "",               # digital output, "" = no buzzer
        "active_low": False,
        "sounds": "both",         # "armed", "countdown" or "both"
    },
    "weather": {                  # optional, on the stand computer, see weather.py
        "bme280": False,          # air pressure, temperature, humidity on the Pi's I2C pins
        "i2c_bus": 1,
        "wind": "",               # "dfrobot" (SEN0657 / SEN0658) or "nmea"; "" = none
        "wind_port": "",
        "wind_baud": 4800,
        "wind_factor": 1.0,       # multiplies the wind speed, from a calibration
        "wind_offset_deg": 0.0,   # added to the direction, if its mark can't point north
        "gps_port": "",
        "gps_baud": 9600,
        "position": [],           # used without GPS: [latitude, longitude, altitude in m]
        "simulate": True,         # the simulator makes up some weather
    },
    "recording": {
        "data_dir": "runs_stand",
        "post_fire_s": 30,        # limit: stop this long after ignition at the latest
        "end_on_burnout": True,   # stop earlier, once thrust is back to zero
        "min_burn_s": 0.5,        # thrust must last this long to count as the burn
        "burnout_pct": 5.0,       # "zero" = below this % of peak thrust ...
        "burnout_hold_s": 1.0,    # ... for this long
        "post_burn_s": 5.0,       # then record this much more; the station can change it
        "max_record_s": 600,
        "auto_tare": True,        # tare just before recording starts
        "pre_ignition_s": 2.0,    # saved file starts this long before ignition (0 = at arming)
        "until_stop": False,      # external mode: record until STOP (direct mode sets this)
    },
    "telemetry": {
        "rate_hz": 50,
        "batch": 5,
        "status_hz": 2,
    },
    "radio": {
        "type": "udp",
        "port": 5760,
        "stand_host": "127.0.0.1",
        "bind_host": "0.0.0.0",
        "stand_port": "/dev/ttyUSB0",
        "station_port": "COM3",
        "baud": 57600,
        "rtscts": False,
        "max_bytes_per_s": None,
        "chunk_size": 180,
    },
    "screen": {
        "enabled": True,          # send status to staticfire.screen on this computer
        "port": 5761,
    },
    "station": {
        "data_dir": "runs_station",
        "plot_window_s": 30,
        "voice": True,            # spoken countdown and announcements
        "voice_name": "",         # macOS voice for `say -v` (e.g. "Samantha"), "" = default
    },
    "analysis": {
        "thrust_channel": "thrust",
        "pressure_channel": "pressure",
        "burn_threshold_pct": 5.0,
        "smooth_ms": 0,
        "gamma": 1.2,              # exhaust gamma for the ideal Cf / nozzle efficiency
        "pressure_gauge": True,    # zero on the air pressure, add 1 atm for absolute
    },
}

USB6008_MAX_AGGREGATE = 10_000
T7_MAX_AGGREGATE = 100_000
NI6008_DIFF_RANGES = (1.0, 1.25, 2.0, 2.5, 4.0, 5.0, 10.0, 20.0)
T7_RANGES = (10.0, 1.0, 0.1, 0.01)


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: str | Path | None) -> dict:
    user = {}
    if path:
        with open(path, "rb") as f:
            user = tomllib.load(f)
    cfg = _merge(DEFAULTS, user)
    # relative data folders live next to the config file (matters for the
    # Mac apps, whose working directory is "/")
    if path:
        base = Path(path).resolve().parent
        for sect in ("recording", "station"):
            d = Path(cfg[sect]["data_dir"]).expanduser()
            cfg[sect]["data_dir"] = str(d if d.is_absolute() else base / d)
    cfg["_config_path"] = str(Path(path).resolve()) if path else ""
    if cfg["radio"].get("max_bytes_per_s") in (0, "", None):
        cfg["radio"]["max_bytes_per_s"] = None
    validate(cfg)
    return cfg


def apply_sensor(chan: dict, name: str, lib: dict) -> None:
    """Give a channel the calibration of one sensor from the [sensors] library."""
    sen = lib[name]
    for k in ("scale", "unit"):
        if k not in sen:
            raise ValueError(f"sensor {name!r} needs '{k}'")
    chan["sensor"] = name
    chan["unit"] = sen["unit"]
    chan["scale"] = float(sen["scale"])
    chan["offset_v"] = float(sen.get("offset_v", 0.0))
    chan["sensor_info"] = dict(sen)


def _check_weather(w: dict) -> None:
    if w["wind"] not in ("", "dfrobot", "nmea"):
        raise ValueError('weather.wind must be "dfrobot", "nmea" or ""')
    if w["wind"] and not w["wind_port"]:
        raise ValueError("weather.wind needs wind_port, the serial port of the wind sensor")
    if w["wind"] and w["wind_port"] == w["gps_port"]:
        raise ValueError("weather.wind_port and gps_port are the same port")
    if not 0.1 <= w["wind_factor"] <= 10:
        raise ValueError("weather.wind_factor must be 0.1 to 10")
    p = w["position"]
    if p and not (isinstance(p, list) and len(p) in (2, 3)
                  and all(type(x) in (int, float) for x in p)
                  and abs(p[0]) <= 90 and abs(p[1]) <= 180):
        raise ValueError("weather.position must be [latitude, longitude, altitude in m]")


def validate(cfg: dict) -> None:
    chans = cfg["channels"]
    if not chans:
        raise ValueError("config needs at least one [[channels]] entry")
    names = [c["name"] for c in chans]
    if len(set(names)) != len(names):
        raise ValueError("channel names must be unique")
    lib = cfg["sensors"]
    for c in chans:
        if c.get("sensor"):
            c.setdefault("sensors", [c["sensor"]])
            if c["sensor"] not in c["sensors"]:
                c["sensors"].append(c["sensor"])
            for n in c["sensors"]:
                if n not in lib:
                    raise ValueError(f"{c['name']}: sensor {n!r} is not in [sensors]")
            apply_sensor(c, c["sensor"], lib)
        c.setdefault("unit", "V")
        c.setdefault("terminal", "diff")
        c.setdefault("range_v", 10.0)
        c.setdefault("scale", 1.0)       # engineering units per volt
        c.setdefault("offset_v", 0.0)    # volts reading at zero load
        c.setdefault("tare", False)      # zero against pre-fire baseline
        c.setdefault("plot", True)
    pb = cfg["recording"]["post_burn_s"]
    if type(pb) not in (int, float) or not 0 <= pb <= MAX_POST_BURN_S:
        raise ValueError(f"recording.post_burn_s must be 0 to {MAX_POST_BURN_S} seconds")
    s = cfg["safety"]
    opts = s["countdown_options"]
    if not isinstance(opts, list) or not all(
            type(n) in (int, float) and 1 <= n <= 60 for n in opts + [s["countdown_s"]]):
        raise ValueError("countdown_s and countdown_options must be 1 to 60 seconds")
    s["countdown_options"] = sorted({*opts, s["countdown_s"]})
    d = cfg["daq"]
    backend = d["backend"]
    agg = d["rate_hz"] * len(chans)
    if backend == "ni6008":
        d["device"] = d["device"] or "Dev1"
        if agg > USB6008_MAX_AGGREGATE:
            raise ValueError(
                f"{len(chans)} channels x {d['rate_hz']} Hz = {agg} S/s exceeds "
                f"the USB-6008 limit of {USB6008_MAX_AGGREGATE} S/s")
        for c in chans:
            if not c["physical"].lower().startswith("ai"):
                raise ValueError(f"{c['name']}: 6008 channels are ai0..ai7")
            r = float(c["range_v"])
            ok = NI6008_DIFF_RANGES if c["terminal"].lower() == "diff" else (10.0,)
            if r not in ok:
                raise ValueError(f"{c['name']}: 6008 {c['terminal']} range must be one of "
                                 f"{ok} V, got {r}")
    elif backend == "labjack_t7":
        d["device"] = d["device"] or "ANY"
        if agg > T7_MAX_AGGREGATE:
            raise ValueError(f"{agg} S/s exceeds the T7 stream limit of {T7_MAX_AGGREGATE}")
        for c in chans:
            if not c["physical"].upper().startswith("AIN"):
                raise ValueError(f"{c['name']}: T7 channels are AIN0..AIN13")
            if float(c["range_v"]) not in T7_RANGES:
                raise ValueError(f"{c['name']}: T7 range must be one of {T7_RANGES} V")
            if float(c["range_v"]) <= 0.01 and agg > 5000:
                # high-gain ranges settle slowly; LabJack's stream tables give the limits
                import logging
                logging.getLogger("config").warning(
                    "%s uses the +-%s V range at %d S/s total: check the T7 stream-mode "
                    "noise/rate table; high gain may need a lower rate",
                    c["name"], c["range_v"], agg)
        if cfg["igniter"]["mode"] == "internal" and \
                not cfg["igniter"]["fire_line"].upper()[:3] in ("FIO", "EIO", "CIO", "MIO"):
            raise ValueError("for the T7, igniter.fire_line must be like \"FIO0\"")
    else:
        raise ValueError(f"daq.backend must be 'ni6008' or 'labjack_t7', got {backend!r}")
    ig = cfg["igniter"]
    if ig["mode"] not in ("internal", "external"):
        raise ValueError("igniter.mode must be 'internal' or 'external'")
    sc = ig["ignition_sense_channel"]
    if sc and sc not in names:
        raise ValueError(f"ignition_sense_channel {sc!r} is not a defined channel")
    if ig["mode"] == "external":
        cfg["safety"]["require_continuity"] = False
        if not sc and not (ig["detect_thrust_n"] > 0
                           and cfg["analysis"]["thrust_channel"] in names):
            raise ValueError("external ignition mode needs an ignition_sense_channel "
                             "and/or detect_thrust_n > 0 with a thrust channel")
    bz = cfg["buzzer"]
    bz["line"] = bz["line"].strip()
    if bz["sounds"] not in ("armed", "countdown", "both"):
        raise ValueError('buzzer.sounds must be "armed", "countdown" or "both"')
    if bz["line"]:
        if backend == "labjack_t7" and bz["line"].upper()[:3] not in ("FIO", "EIO", "CIO", "MIO"):
            raise ValueError('for the T7, buzzer.line must be like "FIO1"')
        if backend == "ni6008" and not re.fullmatch(r"/?\w+/port\d+/line\d+", bz["line"], re.I):
            raise ValueError('for the 6008, buzzer.line must be one line, like "Dev1/port0/line1"')
        if bz["line"].strip("/").upper() == ig["fire_line"].strip().strip("/").upper():
            raise ValueError("buzzer.line and igniter.fire_line are the same output: "
                             "the buzzer would fire the igniter")
    _check_arming(cfg)
    _check_weather(cfg["weather"])
    if not 0.2 <= cfg["safety"]["hold_timeout_s"] <= 2:
        raise ValueError("safety.hold_timeout_s must be 0.2 to 2 s")
    cc = cfg["igniter"]["continuity_channel"]
    if cc and cc not in names:
        raise ValueError(f"continuity_channel {cc!r} is not a defined channel")
    if cfg["safety"]["require_continuity"] and not cc:
        cfg["safety"]["require_continuity"] = False
    if cfg["igniter"]["pulse_s"] > 5:
        raise ValueError("igniter pulse_s > 5 s is not allowed")


def _check_arming(cfg: dict) -> None:
    a = cfg["arming"]
    keys = ("shift_line", "servo_line", "switch_line")
    for k in keys:
        a[k] = a[k].strip().upper()
    if not any(a[k] for k in keys) or cfg["igniter"]["mode"] != "internal":
        return
    if cfg["daq"]["backend"] != "labjack_t7":
        raise ValueError("[arming] needs a LabJack T7")
    used = {cfg["igniter"]["fire_line"].strip().upper(): "igniter.fire_line"}
    if cfg["buzzer"]["line"]:
        used[cfg["buzzer"]["line"].upper()] = "buzzer.line"
    for k in keys:
        if not a[k]:
            continue
        if not re.fullmatch(r"(FIO|EIO)[0-7]|CIO[0-3]", a[k]):
            raise ValueError(f'arming.{k} must be like "FIO3", got {a[k]!r}')
        if a[k] in used:
            raise ValueError(f"arming.{k} and {used[a[k]]} are the same line")
        used[a[k]] = f"arming.{k}"
    if a["servo_line"]:
        if a["servo_line"] not in ("FIO0", "FIO2", "FIO3", "FIO4", "FIO5"):
            raise ValueError("arming.servo_line must be FIO0, FIO2, FIO3, FIO4 or FIO5: the "
                             "T7 has no servo signal on the others")
        us = [a[k] for k in ("servo_on_us", "servo_off_us", "servo_rest_us")]
        if len(set(us)) != 3 or not all(500 <= x <= 2500 for x in us):
            raise ValueError("arming.servo_..._us must be three different values, 500 to 2500")
        if not 0.1 <= a["servo_move_s"] <= 3:
            raise ValueError("arming.servo_move_s must be 0.1 to 3 s")


def load_t7_config(path: str | None = None) -> dict:
    """The given config, else ./config.toml if it is for a T7, else the T7 example."""
    if path is None and Path("config.toml").exists():
        cfg = load_config("config.toml")
        if cfg["daq"]["backend"] == "labjack_t7":
            return cfg
    cfg = load_config(path or ROOT / "config.t7.example.toml")
    if cfg["daq"]["backend"] != "labjack_t7":
        raise ValueError(f"{path} is not for a T7 (daq.backend = {cfg['daq']['backend']!r})")
    return cfg
