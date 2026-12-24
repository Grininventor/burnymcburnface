"""Hardware layer. Each backend provides a DAQ (continuous analog input) and
an igniter (one digital output) with the same interface:

    daq.rate, daq.start(), daq.read_block() -> (t0, volts[n, ch]), daq.stop()
    igniter.set(on), igniter.state, igniter.error, igniter.close()

Backends: "labjack_t7" (LabJack T7 via LJM, also runs on a Raspberry Pi), simulator (--sim).
To add another DAQ: write its classes here, choose them by daq.backend in make_hardware
and make_buzzer, and check its settings in config.validate.
"""
from __future__ import annotations

import contextlib
import io
import logging
import sys
import threading
import time

import numpy as np

log = logging.getLogger("hardware")

BACKENDS = ("labjack_t7",)


class IgniterBase:
    """Common igniter behaviour. A failure to switch OFF is logged and kept
    in .error (the stand reports it); a failure to switch ON leaves state
    False so the stand never believes the igniter fired when it didn't."""

    what = "igniter output"

    def __init__(self, cfg: dict):
        ig = cfg["igniter"]
        self.active_low = bool(ig["active_low"])
        self.state = False
        self.error = ""

    def _write(self, on: bool) -> None:  # pragma: no cover
        raise NotImplementedError

    def set(self, on: bool) -> None:
        try:
            self._write(bool(on))
            self.state = bool(on)
            self.error = ""
        except Exception as e:
            self.error = f"{self.what}: {e}"
            log.error(self.error)
            self.state = False        # never report ON unless the write succeeded


# =================================================================== LabJack T7

T7_RANGES = (10.0, 1.0, 0.1, 0.01)
T7_SINGLE_ENDED = 199          # AINn_NEGATIVE_CH value for single-ended (GND)
LJM_DUMMY = -9999.0            # value LJM inserts for samples lost in a backlog


def t7_ain_number(physical: str) -> int:
    p = physical.upper()
    if not p.startswith("AIN") or not p[3:].isdigit():
        raise ValueError(f"T7 channel must look like AIN0..AIN13, got {physical!r}")
    return int(p[3:])


# LJM errors that mean the T7 is not there (any more)
LJM_GONE = (1224, 1226, 1227, 1231, 1236, 1239, 1240, 1261, 1262, 1263, 1264, 1314)

LJM_CLAIMED = 1230                # another program has it open

LJM_PAGE = "https://support.labjack.com/docs/ljm-software-installer-downloads-t4-t7-t8-digit"


def load_ljm():
    """The LJM module, or a RuntimeError that says what to install."""
    try:
        with contextlib.redirect_stdout(io.StringIO()):    # it prints its load errors
            from labjack import ljm
    except ImportError as e:
        raise RuntimeError("the LabJack Python package is missing. Run: "
                           f'"{sys.executable}" -m pip install labjack-ljm') from e
    # without the driver the import succeeds, but the library handle is None
    mod = ljm.ljm if hasattr(ljm, "ljm") else ljm
    if getattr(mod, "_staticLib", True) is None and hasattr(mod, "_loadLibrary"):
        with contextlib.redirect_stdout(io.StringIO()):
            mod._staticLib = mod._loadLibrary()        # installed since this program started?
    if getattr(mod, "_staticLib", True) is None:
        raise RuntimeError("LabJack's LJM driver is not installed on this computer. "
                           f"Get the installer for your system from {LJM_PAGE}")
    return ljm


class DaqMissing(RuntimeError):
    """The DAQ is not connected, or can't be opened."""


def daq_gone(e: Exception) -> bool:
    return isinstance(e, DaqMissing) or getattr(e, "errorCode", None) in LJM_GONE


class T7Device:
    """One shared LJM connection for the T7 (streaming + fire line)."""

    def __init__(self, cfg: dict):
        self.ljm = ljm = load_ljm()
        d = cfg["daq"]
        conn, ident = str(d.get("connection", "ANY")), str(d.get("device", "ANY"))
        try:
            self.handle = ljm.openS("T7", conn, ident)
        except Exception as e:
            if getattr(e, "errorCode", None) == LJM_CLAIMED:
                raise DaqMissing("another program is using the T7. Close it (Kipling, or "
                                 f"another window of this app) and try again.\n\n({e})") from e
            raise DaqMissing(
                f"cannot open the T7 (connection {conn}, device {ident}): {e}. Check the "
                "cable (some USB cables only charge) and that no other program, such as "
                "Kipling, is using it") from e
        info = ljm.getHandleInfo(self.handle)
        log.info("opened LabJack T7 serial %s", info[2])
        self.lock = threading.Lock()

    def write(self, name: str, value: float) -> None:
        with self.lock:
            self.ljm.eWriteName(self.handle, name, value)

    def read(self, name: str) -> float:
        with self.lock:
            return self.ljm.eReadName(self.handle, name)

    def close(self) -> None:
        try:
            self.ljm.close(self.handle)
        except Exception:
            pass


class T7Daq:
    """Hardware-timed streaming of all channels from a LabJack T7."""

    def __init__(self, cfg: dict, dev: T7Device):
        self.dev = dev
        ljm = dev.ljm
        self.chans = cfg["channels"]
        self.req_rate = float(cfg["daq"]["rate_hz"])
        self.rate = self.req_rate
        self.block = max(1, int(self.req_rate * cfg["daq"]["block_s"]))
        self.n_read = 0
        self.lost = 0
        h = dev.handle

        # a stream left running by a crashed program would block a new start
        try:
            ljm.eStreamStop(h)
        except Exception:
            pass

        names, values = [], []
        for c in self.chans:
            n = t7_ain_number(c["physical"])
            names += [f"AIN{n}_RANGE", f"AIN{n}_NEGATIVE_CH"]
            if c["terminal"].lower() == "diff":
                if n % 2 or n > 12:
                    raise ValueError(f"{c['name']}: T7 differential needs an even AIN "
                                     f"(AIN0, AIN2, ...), got {c['physical']}")
                neg = n + 1
            else:
                neg = T7_SINGLE_ENDED
            values += [float(c["range_v"]), neg]
        d = cfg["daq"]
        names += ["STREAM_TRIGGER_INDEX", "STREAM_CLOCK_SOURCE",
                  "STREAM_SETTLING_US", "STREAM_RESOLUTION_INDEX"]
        values += [0, 0, float(d.get("settling_us", 0)), int(d.get("resolution_index", 0))]
        with dev.lock:
            ljm.eWriteNames(h, len(names), names, values)
        scan = [f"AIN{t7_ain_number(c['physical'])}" for c in self.chans]
        self.scan_addrs = ljm.namesToAddresses(len(scan), scan)[0]

    def start(self) -> None:
        ljm = self.dev.ljm
        with self.dev.lock:
            self.rate = float(ljm.eStreamStart(self.dev.handle, self.block,
                                               len(self.scan_addrs), self.scan_addrs,
                                               self.req_rate))
        if abs(self.rate - self.req_rate) > 0.01 * self.req_rate:
            log.warning("T7 stream rate %.1f Hz (asked %.1f)", self.rate, self.req_rate)
        self.n_read = 0

    def read_block(self) -> tuple[float, np.ndarray]:
        # eStreamRead blocks until scansPerRead scans are in; no lock needed
        # (LJM allows command-response such as the fire line during stream)
        data, dev_backlog, ljm_backlog = self.dev.ljm.eStreamRead(self.dev.handle)
        a = np.asarray(data, dtype=float).reshape(-1, len(self.chans))
        bad = a == LJM_DUMMY
        if bad.any():
            self.lost += int(bad.any(axis=1).sum())
            log.warning("T7 stream skipped %d scans (backlog dev=%s ljm=%s)",
                        int(bad.any(axis=1).sum()), dev_backlog, ljm_backlog)
            a[bad] = np.nan
        t0 = self.n_read / self.rate
        self.n_read += a.shape[0]
        return t0, a

    def stop(self) -> None:
        try:
            with self.dev.lock:
                self.dev.ljm.eStreamStop(self.dev.handle)
        except Exception:
            pass


class T7Igniter(IgniterBase):
    """Fire line on a T7 digital I/O (FIO0-7, EIO0-7, CIO0-3).

    T7 digital outputs are 3.3 V. With an active-low relay module powered
    from 5 V, driving the line HIGH (3.3 V) may not fully turn the module's
    opto-coupler off. So for active-low the default is open-drain: OFF =
    line set as input (high impedance), ON = line driven LOW."""

    def __init__(self, cfg: dict, dev: T7Device):
        super().__init__(cfg)
        self.dev = dev
        ig = cfg["igniter"]
        self.line = ig["fire_line"].strip().upper()
        if not self.line[:3] in ("FIO", "EIO", "CIO", "MIO"):
            raise ValueError(f"T7 {self.what} must be like FIO0, got {ig['fire_line']!r}")
        self.open_drain = ig.get("open_drain", self.active_low)
        self.set(False)
        if self.error:
            raise RuntimeError(self.error)

    def _write(self, on: bool) -> None:
        if self.active_low:
            if on:
                self.dev.write(self.line, 0)
            elif self.open_drain:
                self.dev.read(self.line)          # reading makes the line an input
            else:
                self.dev.write(self.line, 1)
        else:
            self.dev.write(self.line, 1 if on else 0)

    def close(self) -> None:
        try:
            self.set(False)
        finally:
            self.dev.close()


# =================================================================== Buzzer

def _buzzer_cfg(cfg: dict) -> dict:
    """The buzzer is switched like the fire line, but on its own output."""
    b = cfg["buzzer"]
    return {"igniter": {"fire_line": b["line"], "active_low": b["active_low"]}}


class T7Buzzer(T7Igniter):
    what = "buzzer output"

    def __init__(self, cfg: dict, dev: T7Device):
        super().__init__(_buzzer_cfg(cfg), dev)

    def close(self) -> None:
        self.set(False)           # the T7 stays open: the igniter or DAQ closes it


class SimBuzzer(IgniterBase):
    what = "buzzer output"

    def __init__(self, cfg: dict):
        super().__init__(_buzzer_cfg(cfg))

    def _write(self, on: bool) -> None:
        pass

    def close(self) -> None:
        self.set(False)


def make_buzzer(cfg: dict, simulate: bool = False, dev: T7Device | None = None):
    """Returns (output, close). dev: the T7 connection to share, if already open."""
    if simulate:
        return SimBuzzer(cfg), lambda: None
    own = T7Device(cfg) if dev is None else None
    try:
        return T7Buzzer(cfg, dev or own), own.close if own else lambda: None
    except Exception:
        if own:
            own.close()
        raise


# =================================================================== Simulator

class NullIgniter:
    """External ignition mode, or no DAQ: this program has no fire output at all."""

    def __init__(self, on_close=None):
        self.state = False
        self.error = ""
        self._on_close = on_close

    def set(self, on: bool) -> None:
        if on:
            raise RuntimeError("there is no fire output")

    def close(self) -> None:
        if self._on_close:
            self._on_close()


class NoDaq:
    """Stands in while the DAQ is not connected: there is nothing to read."""

    def __init__(self, cfg: dict):
        self.rate = float(cfg["daq"]["rate_hz"])

    def start(self) -> None:
        raise DaqMissing("no DAQ")

    def stop(self) -> None:
        pass


def daq_present(cfg: dict) -> bool:
    """Can the DAQ be opened now? It is closed again. Can take a few seconds."""
    try:
        T7Device(cfg).close()
        return True
    except DaqMissing:
        return False


class SimIgniter:
    def __init__(self, cfg: dict | None = None):
        self.state = False
        self.error = ""
        self.fire_time: float | None = None   # monotonic time first energised
        self.pulse = float(cfg["igniter"]["pulse_s"]) if cfg else 1.0
        self.chain = lambda: True             # other switches in the igniter circuit
        self.lock = threading.Lock()

    def set(self, on: bool) -> None:
        with self.lock:
            if on and not self.state and self.fire_time is None and self.chain():
                self.fire_time = time.monotonic()
            self.state = on

    def sim_external_fire(self, pulse: float) -> None:
        """Simulate a separate firing system energising the igniter."""
        with self.lock:
            if self.fire_time is None:
                self.fire_time = time.monotonic()
                self.pulse = pulse

    def close(self) -> None:
        self.set(False)


class SimDaq:
    """Fake DAQ: noise + a realistic thrust/pressure curve once the
    (simulated) igniter is energised. Honours the channel calibration so
    the whole pipeline (volts -> engineering units) is exercised."""

    def __init__(self, cfg: dict, igniter: SimIgniter):
        self.rate = float(cfg["daq"]["rate_hz"])
        self.block = max(1, int(self.rate * cfg["daq"]["block_s"]))
        self.chans = cfg["channels"]
        self.ig = igniter
        a = cfg["analysis"]
        self.thrust_name = a["thrust_channel"]
        self.pressure_name = a["pressure_channel"]
        self.cont_name = cfg["igniter"]["continuity_channel"]
        self.sense_name = cfg["igniter"].get("ignition_sense_channel", "")
        self.rng = np.random.default_rng()
        self.n_read = 0
        self.t_start = 0.0
        # motor model: ~ "H" class, 1.8 s burn
        self.ign_delay = 0.35
        self.burn = 1.8
        self.avg_thrust = 140.0     # N
        self.relight: tuple | None = None   # (start s after ignition, duration s), tests
        self.igniter_spike: tuple | None = None   # (N, s) thrust from the igniter itself
        self.cf_at = 1.45 * np.pi * (0.008 / 2) ** 2   # Cf * At  (m^2)

    def start(self) -> None:
        self.n_read = 0
        self.t_start = time.monotonic()

    def _thrust(self, tb: np.ndarray) -> np.ndarray:
        """thrust vs time since ignition (s)."""
        f = np.zeros_like(tb)
        b = self.burn
        rise = (tb >= 0) & (tb < 0.08)
        f[rise] = 1.35 * self.avg_thrust * tb[rise] / 0.08
        main = (tb >= 0.08) & (tb < b)
        x = (tb[main] - 0.08) / (b - 0.08)
        f[main] = self.avg_thrust * (1.35 - 0.55 * x + 0.35 * np.sin(np.pi * x) * x)
        tail = (tb >= b) & (tb < b + 0.35)
        x = (tb[tail] - b) / 0.35
        f[tail] = 0.8 * self.avg_thrust * (1 - x) ** 2
        if self.relight:
            a, d = self.relight
            r = (tb >= a) & (tb < a + d)
            f[r] = 0.6 * self.avg_thrust * np.sin(np.pi * (tb[r] - a) / d)
        return f

    def read_block(self) -> tuple[float, np.ndarray]:
        t0 = self.n_read / self.rate
        # pace like real hardware
        target = self.t_start + (self.n_read + self.block) / self.rate
        delay = target - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        t = t0 + np.arange(self.block) / self.rate
        self.n_read += self.block

        with self.ig.lock:
            fire_t = self.ig.fire_time
            pulse = self.ig.pulse
        if fire_t is not None:
            tf = t - (fire_t - self.t_start)          # time since igniter energised
            tb = tf - self.ign_delay
        else:
            tf = tb = np.full_like(t, -1.0)
        thrust = self._thrust(tb)
        if self.igniter_spike and fire_t is not None:
            amp, dur = self.igniter_spike
            s = (tf >= 0) & (tf < dur)
            thrust[s] += amp * np.sin(np.pi * tf[s] / dur)

        out = np.empty((self.block, len(self.chans)))
        for j, c in enumerate(self.chans):
            if c["name"] == self.thrust_name:
                eng = thrust + self.rng.normal(0, 0.6, t.size) + 2.0   # 2 N preload
            elif c["name"] == self.pressure_name or c.get("unit") == "bar":
                eng = thrust / self.cf_at / 1e5 + self.rng.normal(0, 0.15, t.size)  # bar
            elif c["name"] == self.sense_name:      # igniter voltage via a divider
                out[:, j] = np.where((tf >= 0) & (tf < pulse), 3.9, 0.0) \
                    + self.rng.normal(0, 0.01, t.size)
                continue
            elif c["name"] == self.cont_name:
                intact = (tb < 0.1)
                eng = np.where(intact, 2.2, 0.02) + self.rng.normal(0, 0.01, t.size)
                out[:, j] = eng   # already volts
                continue
            else:
                eng = 20 + 5 * (tb > 0) * np.clip(tb, 0, 30) / 30 + self.rng.normal(0, 0.1, t.size)
            out[:, j] = eng / c["scale"] + c["offset_v"]
        r = np.array([c["range_v"] for c in self.chans])
        return t0, np.clip(out, -r, r)

    def stop(self) -> None:
        pass


def make_hardware(cfg: dict, simulate: bool):
    """Returns (daq, igniter). The igniter is created first so the fire line
    is driven to its SAFE level before anything else happens."""
    if simulate:
        ig = SimIgniter(cfg)
        return SimDaq(cfg, ig), ig
    backend = cfg["daq"]["backend"]
    if cfg["igniter"]["mode"] == "external":     # record only: never touch a DIO line
        if backend == "labjack_t7":
            dev = T7Device(cfg)
            try:
                return T7Daq(cfg, dev), NullIgniter(on_close=dev.close)
            except Exception:
                dev.close()
                raise
    if backend == "labjack_t7":
        dev = T7Device(cfg)
        try:
            ig = T7Igniter(cfg, dev)
        except Exception:
            dev.close()
            raise
        try:
            return T7Daq(cfg, dev), ig
        except Exception:
            ig.close()
            raise
    raise ValueError(f"unknown daq backend {backend!r}; use one of {BACKENDS}")


def remake_daq(cfg: dict, old, igniter):
    """The same DAQ with other channels. Its connection and the fire line stay as they are."""
    if isinstance(old, SimDaq):
        return SimDaq(cfg, igniter)
    return T7Daq(cfg, old.dev) if isinstance(old, T7Daq) else NoDaq(cfg)


def volts_to_eng(volts: np.ndarray, chans: list[dict]) -> np.ndarray:
    scale = np.array([c["scale"] for c in chans])
    off = np.array([c["offset_v"] for c in chans])
    return (volts - off) * scale
