"""Stand node: runs on the computer next to the test stand, wired to the
LabJack T7 and the fire relay. Talks to the ground station over the radio.

    python -m staticfire.stand --config config.toml            # real hardware
    python -m staticfire.stand --config config.toml --sim      # simulator

Safety logic (all enforced HERE, on the stand, not on the station):

  SAFE --arm--> ARMED --fire(key)--> COUNTDOWN --T0--> FIRING --pulse--> POSTFIRE --> SAFE
                  |                      |                |
                  +-- disarm / abort / link loss / arm timeout / continuity lost --> SAFE
                                                          +-- abort: igniter off at once

* The igniter output is only ever ON in FIRING, for at most igniter.pulse_s.
* The countdown runs on the stand, so radio latency cannot shift T-0, and a
  radio dropout during ARMED or COUNTDOWN disarms automatically.
* While SHIFT is held at the station, it says so ten times a second. In a "hold" countdown,
  letting go or losing that signal for hold_timeout_s aborts. A "free" countdown runs on
  until ABORT.
* Optional arming hardware (arming.py): a servo-driven switch that must really be on, and
  a second relay that is only closed while SHIFT is held or a countdown runs.
* FIRE must carry the random key handed out by the ARM acknowledgement, so a
  stray/duplicated packet cannot fire.

Ignition only (arm with record = false): the same sequence and the same checks, but
no test data is recorded (only the weather at the firing, if there are sensors) and it is back to SAFE as soon as the igniter is off. Only here, FIRE
may ask for a countdown of 0: the igniter is then on at once.

External ignition mode (igniter.mode = "external"): a separate firing system
fires the motor and this program never drives an output. It only records:

  SAFE --arm--> WAITING --ignition detected--> POSTFIRE --> SAFE (run saved)
                   +-- stop / timeout (run saved anyway) --> SAFE

Ignition is detected on the full-rate data, from an "ignition sense" channel
(igniter voltage or a trigger output of the firing box) and/or a thrust rise.
A radio dropout does NOT stop the recording in this mode, since the other
system may still fire.
"""
from __future__ import annotations

import argparse
import json
import logging
import queue
import secrets
import socket
import threading
import time
import zlib
from pathlib import Path

import numpy as np

from . import calibration, inputs, protocol as P, t7clock
from .config import MAX_POST_BURN_S, apply_sensor, load_config
from .arming import make_arming
from .buzzer import BuzzerDriver
from .hardware import (DaqMissing, NoDaq, NullIgniter, daq_gone, daq_present, make_buzzer,
                       make_hardware, remake_daq, volts_to_eng)
from .runfile import Recorder
from .transport import make_transport
from .update import Updater, own_build
from .weather import make_weather, save_fire_file

log = logging.getLogger("stand")

SAFE, ARMED, COUNTDOWN, FIRING, POSTFIRE = "SAFE", "ARMED", "COUNTDOWN", "FIRING", "POSTFIRE"
WAITING = "WAITING"          # external mode: recording, waiting for the other system to fire


class StandNode:
    def __init__(self, cfg: dict, simulate: bool = False, transport=None, no_daq: bool = False):
        """no_daq: run without the DAQ, which is not connected. Nothing can be armed or recorded."""
        self.cfg = cfg
        self.new_inputs = False           # chosen, to be used once the answer is sent
        self.no_daq = no_daq
        self.daq, self.igniter = ((NoDaq(cfg), NullIgniter()) if no_daq
                                  else make_hardware(cfg, simulate))
        self.reconnect = False            # set by run_stand: end when the DAQ comes or goes
        self.daq_changed = False
        self._probe: threading.Thread | None = None
        self._next_probe = 0.0
        self.simulate = simulate
        self.arming = None if no_daq else make_arming(cfg, simulate, self.igniter)
        self.weather = make_weather(cfg, simulate)
        self.fired: dict | None = None            # weather at the last firing
        self._next_wx = self._next_utc = 0.0
        self._screen_wx: tuple[float, dict | None] = (0.0, None)   # read again at, weather
        self.switch_due: float | None = None      # the switch must be on by then
        self.fire_mode = "free"                   # "hold": letting go of SHIFT aborts
        self.last_hold = 0.0                      # last sign that SHIFT is held
        self.tx = transport or make_transport(cfg["radio"], "stand")
        self.updater = Updater(cfg, self.tx)
        self.restart = False              # end, to be started again as the new program
        self.dec = P.FrameDecoder()
        self.rec = Recorder(cfg["recording"]["data_dir"], cfg["channels"])
        recovered = self.rec.recover_orphans()
        if recovered:
            log.warning("recovered interrupted recordings: %s", recovered)

        self.lock = threading.RLock()
        self.state = SAFE
        self.arm_key: int | None = None
        self.arm_time = 0.0
        self.countdown_end = 0.0
        self.fire_start = 0.0
        self.postfire_end = 0.0
        self.post_burn_s = float(cfg["recording"]["post_burn_s"])   # of the current test
        self.ign_only = False            # this arming records nothing
        self.last_hb = 0.0
        self.seq = 0
        # events are sent 3 times (radio packets get lost); the station drops
        # repeats by id. The boot prefix keeps ids unique across stand restarts.
        self._ev_boot = secrets.token_hex(3)
        self._ev_n = 0
        self._ev_lock = threading.Lock()
        self._ev_resend: list = []          # [due, msg]
        self.handled_cmds: dict[int, dict] = {}   # cmd id -> ack (dedup retries)
        self.daq_time = 0.0               # sample-clock time of last block end
        self.daq_time_mono = time.monotonic()
        self.last_run = ""
        self.daq_error = P.NO_DAQ if no_daq else ""
        self.running = False
        self._daq_on = True
        self._daq_thread: threading.Thread | None = None
        self.buzzer: BuzzerDriver | None = None
        self.buzzer_error = ""
        self.speaker = None              # simulator: sounds on this computer instead

        rate = cfg["daq"]["rate_hz"]
        self.decim = max(1, int(round(rate / cfg["telemetry"]["rate_hz"])))
        self.tel_batch = int(cfg["telemetry"]["batch"])
        self.external = cfg["igniter"]["mode"] == "external"
        self.set_channels()
        self.wait_start = 0.0
        self.burn: dict | None = None       # burnout watch after ignition
        self.impulse: float | None = None   # N·s since ignition, for the live display
        self._imp_base = 0.0                # thrust just before ignition

        self.file_q: queue.Queue = queue.Queue()
        self._screen_addr = ("127.0.0.1", int(cfg["screen"]["port"]))
        self._screen_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._screen_sock.setblocking(False)

    def set_channels(self) -> None:
        """Everything that depends on which channels there are."""
        self.cont_idx = None              # first: another thread may be asking for the status
        self.chans = self.rec.chans = self.cfg["channels"]
        self.names = [c["name"] for c in self.chans]
        n = len(self.chans)
        self.tare, self.latest_eng, self.latest_volts = np.zeros(n), np.zeros(n), np.zeros(n)
        self._hist = np.zeros((0, n))     # last ~2 s for tare
        self._tel_acc: list[np.ndarray] = []
        self._tel_t0: float | None = None

        def index(name: str) -> int | None:
            return self.names.index(name) if name in self.names else None
        ig = self.cfg["igniter"]
        self.sense_idx = index(ig["ignition_sense_channel"])
        self.thrust_idx = index(self.cfg["analysis"]["thrust_channel"])
        self.cont_idx = index(ig["continuity_channel"])

    def _set_inputs(self, layout: list) -> dict:
        if self.state != SAFE or self.rec.active:
            return {"ok": False, "msg": "change inputs only when SAFE and not recording"}
        if self.daq_error and not self.no_daq:
            return {"ok": False, "msg": self._hw_msg(self.daq_error)}
        if layout != inputs.current(self.cfg):
            inputs.apply(self.cfg, layout)        # a bad layout ends here, nothing is changed
            self.new_inputs = True
        if not self.simulate:                     # not the simulator: the choice is for the T7
            inputs.store(self.cfg, layout)
        return {"ok": True, "msg": "inputs set", "saved": not self.simulate}

    def use_new_inputs(self) -> None:
        """Restart the measuring with the channels now in cfg. The fire line is not touched."""
        self.new_inputs = False
        th, self._daq_thread = self._daq_thread, None
        self._daq_on = False
        if th:
            th.join(5)
        with self.lock:
            self.set_channels()
            if not self.no_daq:
                try:
                    if th and th.is_alive():
                        raise RuntimeError("the DAQ does not answer")
                    self.daq = remake_daq(self.cfg, self.daq, self.igniter)
                except Exception as e:
                    log.exception("inputs")
                    self.daq_error = P.NO_DAQ if daq_gone(e) else str(e)
        if not self.daq_error:
            self._start_daq()
        self.emit("inputs", **{a: x or "not used" for a, x in
                               zip(inputs.AINS, inputs.current(self.cfg))})

    def _start_daq(self) -> None:
        self._daq_on = True
        self._daq_thread = threading.Thread(target=self.daq_loop, daemon=True, name="daq")
        self._daq_thread.start()

    # ------------------------------------------------------------ radio out
    def send(self, mtype: int, body: bytes = b"") -> None:
        self.seq = (self.seq + 1) & 0xFFFF
        try:
            self.tx.write(P.encode_frame(mtype, self.seq, body))
        except Exception as e:  # never let a radio hiccup kill the stand loop
            log.error("radio write failed: %s", e)

    def send_json(self, mtype: int, obj: dict) -> None:
        self.seq = (self.seq + 1) & 0xFFFF
        try:
            self.tx.write(P.encode_json(mtype, self.seq, obj))
        except Exception as e:
            log.error("radio write failed: %s", e)

    EVENT_RESEND_S = (0.3, 1.0)

    def send_event(self, obj: dict) -> None:
        with self._ev_lock:
            self._ev_n += 1
            obj["eid"] = f"{self._ev_boot}-{self._ev_n}"
            now = time.monotonic()
            self._ev_resend.extend([now + d, obj] for d in self.EVENT_RESEND_S)
        self.send_json(P.Msg.EVENT, obj)

    def _resend_events(self) -> None:
        now = time.monotonic()
        with self._ev_lock:
            due = [m for d, m in self._ev_resend if d <= now]
            self._ev_resend = [x for x in self._ev_resend if x[0] > now]
        for m in due:
            self.send_json(P.Msg.EVENT, m)

    def emit(self, event: str, t: float | None = None, **kw) -> None:
        log.info("EVENT %s %s", event, kw)
        if t is None:
            t = self.now_daq()
        self.rec.event(t, event, **kw)
        self.send_event({"event": event, "t": round(t, 4), **kw})

    def now_daq(self) -> float:
        return self.daq_time + (time.monotonic() - self.daq_time_mono)

    # ------------------------------------------------------------ continuity
    def continuity_ok(self) -> bool | None:
        if self.cont_idx is None:
            return None
        v = self.latest_volts[self.cont_idx]
        ig = self.cfg["igniter"]
        return bool(ig["continuity_min_v"] <= v <= ig["continuity_max_v"])

    # ------------------------------------------------------------ state machine
    def _go_safe(self, reason: str) -> None:
        self.igniter.set(False)
        prev = self.state
        self.state = SAFE
        self.arm_key = None
        self._drive_arming()
        self.emit("safe", reason=reason, prev=prev)

    def held(self) -> bool:
        return time.monotonic() - self.last_hold < self.cfg["safety"]["hold_timeout_s"]

    def _on_hold(self, key) -> None:
        with self.lock:
            if not key:
                self.last_hold = 0.0
            elif key == self.arm_key:
                self.last_hold = time.monotonic()

    def _drive_arming(self) -> None:
        """Switch and SHIFT relay follow the state."""
        a = self.arming
        if a is None:
            return
        a.set_relay(self.state == FIRING or (self.state == ARMED and self.held()) or
                    (self.state == COUNTDOWN and (self.fire_mode == "free" or self.held())))
        a.flip(self.state in (ARMED, COUNTDOWN, FIRING))

    def _arming_fault(self, now: float) -> str:
        """Why it must be disarmed, or ""."""
        a = self.arming
        if self.state == COUNTDOWN and self.fire_mode == "hold" and not self.held():
            return "SHIFT released" if not self.last_hold else "SHIFT signal lost"
        if a is None:
            return ""
        if a.problem:
            return f"hardware error: {a.problem}"
        if a.switch_line:
            if a.on:
                self.switch_due = None
            elif self.switch_due is None:
                return "arming switch turned off by hand"
            elif now > self.switch_due:
                return "the arming switch did not turn on"
        return ""

    def tick(self) -> None:
        now = time.monotonic()
        s = self.cfg["safety"]
        with self.lock:
            link_ok = (now - self.last_hb) < s["link_timeout_s"]
            if self.arming:
                self.arming.poll()
            if self.state in (ARMED, COUNTDOWN):
                if not link_ok:
                    self._go_safe("link lost")
                    self._stop_recording_later(0)
                elif now - self.arm_time > s["arm_timeout_s"]:
                    self._go_safe("arm timeout")
                    self._stop_recording_later(0)
                elif self.daq_error or self.igniter.error:
                    self._go_safe("hardware error")
                elif (s["require_continuity"] and self.continuity_ok() is False):
                    self._go_safe("continuity lost")
                    self._stop_recording_later(0)
                elif fault := self._arming_fault(now):
                    self._go_safe(fault)
                    self._stop_recording_later(1.0)
            if self.state == WAITING:
                if now - self.wait_start > s["arm_timeout_s"]:
                    self._end_wait("no ignition detected (timeout)")
                elif self.daq_error:
                    self._end_wait("hardware error")
            if self.state == COUNTDOWN and now >= self.countdown_end:
                self.state = FIRING
                self.fire_start = now
                self._drive_arming()             # the SHIFT relay closes first
                self.igniter.set(True)
                if not self.ign_only:
                    self._start_burn_watch(now)
                self.emit("ignition", pulse_s=self.cfg["igniter"]["pulse_s"])
                self._save_weather("ignition only" if self.ign_only else "recorded test")
            if self.state == FIRING and now - self.fire_start >= self.cfg["igniter"]["pulse_s"]:
                self.igniter.set(False)
                self.emit("igniter_off")
                if self.ign_only:
                    self._go_safe("ignition done")
                else:
                    self.state = POSTFIRE
                    self.postfire_end = self.fire_start + self.cfg["recording"]["post_fire_s"]
            burnt = self.burn is not None and self.burn["end"] is not None \
                and now >= self.burn["end"]
            if self.state == POSTFIRE and (now >= self.postfire_end or burnt) \
                    and self.external and self.cfg["recording"]["until_stop"]:
                self.state = WAITING            # keep recording: only STOP ends it
                self.burn = None
                self.emit("still_recording")
            if self.state == POSTFIRE and (now >= self.postfire_end or burnt):
                self.state = SAFE
                self.arm_key = None
                self.burn = None
                self.emit("safe", reason="test complete" if burnt else
                          "test complete (time limit)", prev=POSTFIRE)
                self._finish_recording()
            # hard guard: igniter can never be on outside FIRING
            if self.state != FIRING and self.igniter.state:
                self.igniter.set(False)
            self._drive_arming()
            if self.rec.active and self.state == SAFE and self.rec.n / self.daq.rate > \
                    self.cfg["recording"]["max_record_s"]:
                self._finish_recording()
            if self.reconnect:
                self._watch_daq(now)

    def _watch_daq(self, now: float) -> None:
        """Unplugged: end once safe, with the recording saved, and start without the DAQ.
        Plugged in: end, to start again with it. See run_stand."""
        if self.state != SAFE or self.daq_error != P.NO_DAQ:
            return
        if not self.no_daq:
            if self.rec.active:
                self._finish_recording()
            self.daq_changed = True
            self.running = False
        elif now >= self._next_probe and not (self._probe and self._probe.is_alive()):
            self._next_probe = now + 2.0

            def probe():
                if daq_present(self.cfg):
                    self.daq_changed = True
                    self.running = False
            self._probe = threading.Thread(target=probe, daemon=True, name="probe")
            self._probe.start()

    def _hw_msg(self, err: str) -> str:
        return err if err == P.NO_DAQ else f"hardware error: {err}"

    def _end_wait(self, reason: str) -> None:
        """External mode: leave WAITING without an ignition; keep the data."""
        self.state = SAFE
        self.emit("safe", reason=reason, prev=WAITING)
        self._finish_recording()

    def _detect_ignition(self, t0: float, dt: float, volts: np.ndarray) -> None:
        """External mode: find the first sample showing ignition (called with
        the lock held, before this block is added to the history)."""
        ig = self.cfg["igniter"]
        hit, source = None, ""
        if self.sense_idx is not None:
            idx = np.flatnonzero(volts[:, self.sense_idx] > ig["ignition_sense_v"])
            # while recording until STOP, a voltage that stays on is only one ignition
            still_on = self.cfg["recording"]["until_stop"] and self._hist.shape[0] and \
                self._hist[-1, self.sense_idx] > ig["ignition_sense_v"]
            if idx.size and not still_on:
                hit, source = int(idx[0]), "sense"
        if hit is None and self.thrust_idx is not None and ig["detect_thrust_n"] > 0 \
                and self._hist.shape[0] > 10:
            c = self.chans[self.thrust_idx]
            f = (volts[:, self.thrust_idx] - c["offset_v"]) * c["scale"]
            hist = (self._hist[:, self.thrust_idx] - c["offset_v"]) * c["scale"]
            base = np.nanmedian(hist)
            # never trigger on noise: a big load cell on a 12-bit DAQ steps ~25 N/count
            thr = max(ig["detect_thrust_n"], 8 * float(np.nanstd(hist)))
            idx = np.flatnonzero(f - base > thr)
            if idx.size:
                hit, source = int(idx[0]), "thrust"
        if hit is None:
            return
        t = t0 + hit * dt
        self.state = POSTFIRE
        self.postfire_end = time.monotonic() + self.cfg["recording"]["post_fire_s"]
        self._start_burn_watch(time.monotonic())
        # "ignition" = current applied to the igniter (sense line): gives the
        # ignition delay. A thrust trigger only tells us when thrust started.
        self.emit("ignition" if source == "sense" else "thrust_detected", t=t,
                  source=source)
        self._save_weather("external ignition system" if source == "sense" else
                           "thrust detected")

    # ------------------------------------------------------------ weather
    def _save_weather(self, trigger: str) -> None:
        """The weather at this moment: into the recording, a file here and the station's
        copy. After the igniter is on, and it must never disturb a test."""
        if self.weather is None:
            return
        try:
            d = self.weather.snapshot()
            run = self.rec.name if self.rec.active else ""
            stem = run or time.strftime("run_%Y%m%d_%H%M%S")
            d.update(file=f"{stem}_fire.csv", trigger=trigger, sim=self.simulate,
                     tz_min=t7clock.zone_min())
            if run:
                d["run"] = run
                self.rec.meta["weather"] = dict(d)
                if self.rec.meta.get("motor"):
                    d["motor"] = str(self.rec.meta["motor"])[:80]
            self.fired = d
            threading.Thread(target=self._write_weather, args=(d,), daemon=True).start()
        except Exception:
            log.exception("could not save the weather")

    def _with_weather(self, meta: dict) -> dict:
        """The weather when a recording starts, replaced by that of the firing."""
        if self.weather:
            meta["weather"] = self.weather.snapshot()
        return meta

    def _write_weather(self, d: dict) -> None:
        """In its own thread: neither the radio nor the disk may delay the igniter's end."""
        self.send_event({"event": "fired", **d})
        try:
            log.info("saved %s", save_fire_file(self.rec.dir, d))
        except Exception as e:
            log.error("could not save the weather file: %s", e)

    def _wx(self) -> dict:
        s = self.weather.snapshot()
        wx = {k: s[k] for k in ("temp_c", "humidity_pct", "pressure_hpa", "wind_ms",
                                "wind_deg", "wind_gust_ms", "wind_avg_ms", "wind_avg_deg",
                                "lat", "lon", "alt_m", "sats", "missing") if k in s}
        wx["pos"] = s.get("position", "")
        if problem := self.weather.gps_problem():
            wx["gps"] = problem
        return wx

    def _status_wx(self) -> dict:
        """The status, once a second with the weather: it changes slowly, and the radio
        has better things to do."""
        st = self.status()
        now = time.monotonic()
        if now >= self._next_utc:
            self._next_utc = now + 5.0
            # the station compares them with its own clock
            st.update(utc=round(time.time()), tz=t7clock.zone_min())
        if self.weather and now >= self._next_wx:
            self._next_wx = now + 1.0
            st["wx"] = self._wx()
            if self.fired:
                st["wx"]["fired"] = [self.fired["file"], self.fired["utc"]]
        return st

    # ------------------------------------------------------------ burnout
    def _start_burn_watch(self, now: float) -> None:
        """After ignition, end the test once thrust is back to zero, instead of
        always recording the full post_fire_s (which stays as the limit)."""
        r = self.cfg["recording"]
        self.impulse = None
        if self.thrust_idx is not None and self._hist.shape[0] >= 10 and not self.ign_only:
            self._imp_base = float(np.nanmedian(self._thrust(self._hist)))
            if np.isfinite(self._imp_base):
                self.impulse = 0.0
        if not r.get("end_on_burnout", True) or self.thrust_idx is None \
                or self._hist.shape[0] < 10:
            self.burn = None
            return
        c = self.chans[self.thrust_idx]
        hist = (self._hist[:, self.thrust_idx] - c["offset_v"]) * c["scale"]
        self.burn = {"base": float(np.nanmedian(hist)), "noise": float(np.nanstd(hist)),
                     "peak": 0.0, "above_s": 0.0, "lit": False, "below": None,
                     "end": None, "t0": now}

    def _thrust(self, volts: np.ndarray) -> np.ndarray:
        c = self.chans[self.thrust_idx]
        return (volts[:, self.thrust_idx] - c["offset_v"]) * c["scale"]

    def _add_impulse(self, volts: np.ndarray) -> None:
        """Every sample from ignition to burnout. Only for the display: the analysis works
        from the file, with its own baseline."""
        if self.impulse is None or (self.burn and self.burn["end"] is not None):
            return
        f = self._thrust(volts) - self._imp_base
        if np.isfinite(f).any():                        # lost samples: the block's average
            self.impulse += float(np.nanmean(f)) * len(f) / self.daq.rate

    def _watch_burn(self, volts: np.ndarray) -> None:
        """Called with the lock held for every DAQ block while FIRING/POSTFIRE."""
        b, r = self.burn, self.cfg["recording"]
        if b is None:
            return
        c = self.chans[self.thrust_idx]
        fs = (volts[:, self.thrust_idx] - c["offset_v"]) * c["scale"] - b["base"]
        f = float(np.nanmedian(fs))
        now = time.monotonic()
        on = max(self.cfg["igniter"]["detect_thrust_n"], 8 * b["noise"])
        # a burn only counts after min_burn_s of thrust in total: the igniter's
        # own kick (a spike, then nothing while the motor slowly comes up to
        # pressure) must not be taken for a burn that already ended
        b["above_s"] += float(np.count_nonzero(fs > on)) / self.daq.rate
        if not b["lit"]:
            if b["above_s"] < r.get("min_burn_s", 0.5):
                return                      # waiting for the motor (or a misfire)
            b["lit"] = True
            b["peak"] = 0.0                 # peak of the motor, not of the igniter kick
        b["peak"] = max(b["peak"], f)
        if f > on:
            if b["end"] is not None:                 # it relit (chuffing): keep going
                b["end"] = None
                self.emit("burn_resumed")
            b["below"] = None
            return
        off = max(on, b["peak"] * r.get("burnout_pct", 5.0) / 100)
        if f < off and b["end"] is None:
            if b["below"] is None:
                b["below"] = now
            elif now - b["below"] >= r.get("burnout_hold_s", 1.0):
                b["end"] = now + self.post_burn_s
                # the limit is for misfires: it must not cut this short. Still bounded,
                # so a signal that keeps "relighting" can't record forever
                self.postfire_end = max(self.postfire_end, min(
                    b["end"], b["t0"] + r["post_fire_s"] + self.post_burn_s))
                self.emit("burnout", peak_n=round(b["peak"], 1),
                          after_s=round(b["below"] - b["t0"], 2))
        elif f >= off:
            b["below"] = None

    def _sim_external_fire(self) -> None:
        """Simulator only: play the part of the separate firing system."""
        if self.state == WAITING:
            self.igniter.sim_external_fire(self.cfg["igniter"]["pulse_s"])

    def _stop_recording_later(self, delay: float) -> None:
        if self.rec.active and self.rec.meta.get("auto"):
            threading.Timer(delay, self._finish_recording).start()

    # without an ignition sense line only the thrust rise is known, and the igniter
    # may have fired a while before that
    PRE_THRUST_S = 5.0

    def _keep_from(self) -> float | None:
        """Where the saved file of a test starts: shortly before the (first) ignition.
        None = keep everything: manual recordings, aborted tests and misfires."""
        pre = float(self.cfg["recording"]["pre_ignition_s"])
        if pre <= 0 or not self.rec.meta.get("auto"):
            return None
        for e in list(self.rec.events):
            if e["event"] == "ignition":
                return e["t"] - pre
            if e["event"] == "thrust_detected":
                return e["t"] - max(pre, self.PRE_THRUST_S)
        return None

    def _tare_now(self) -> bool:
        """Zero the live values on the last ~2 s. The recorded volts don't change."""
        if self._hist.shape[0] < 10:
            return False
        raw = volts_to_eng(self._hist, self.chans)
        for j, c in enumerate(self.chans):
            if c["tare"]:
                v = float(np.nanmean(raw[:, j]))
                if np.isfinite(v):
                    self.tare[j] = v
        return True

    def _auto_tare(self) -> None:
        if not self.cfg["recording"]["auto_tare"] or not self._tare_now():
            return
        if self.rec.active:
            self.rec.meta["tare_live"] = self.tare.tolist()
        zero, high = {}, []
        for j, c in enumerate(self.chans):
            if c["tare"]:
                zero[c["name"]] = round(float(self.tare[j]), 2)
                # a big zero may be a fault that the tare would hide
                if abs(self.tare[j]) > 0.1 * abs(c["range_v"] * c["scale"]):
                    high.append(c["name"])
        self.emit("auto_tare", zero=zero, **({"check": high} if high else {}))

    def _finish_recording(self) -> None:
        name = self.rec.stop(self._keep_from())
        if name:
            self.last_run = name
            self.send_event({"event": "run_saved", "name": name})
            log.info("saved %s", name)

    # ------------------------------------------------------------ commands
    def handle_cmd(self, msg: dict) -> dict:
        cid = msg.get("id")
        if cid in self.handled_cmds:       # retry of a command we already did
            return self.handled_cmds[cid]
        cmd = msg.get("cmd")
        try:
            ack = self._do_cmd(cmd, msg)
        except Exception as e:
            log.exception("command %s failed", cmd)
            ack = {"ok": False, "msg": f"error: {e}"}
        ack["id"] = cid
        ack["cmd"] = cmd
        self.handled_cmds[cid] = ack
        if len(self.handled_cmds) > 200:
            for k in list(self.handled_cmds)[:100]:
                del self.handled_cmds[k]
        return ack

    def _set_clock(self, utc: float) -> dict:
        """This computer's clock, and that of a T7-Pro, from the station's (or the GPS)."""
        source = "station"
        if self.weather:
            s = self.weather.snapshot()
            if s.get("clock") == "GPS":
                utc, source = s["utc"], "GPS"
        if not t7clock.OLDEST < utc < t7clock.NEWEST:
            return {"ok": False, "msg": "that time can't be right"}
        off = utc - time.time()
        if abs(off) > 2:
            try:
                t7clock.set_computer(utc)
            except (OSError, AttributeError) as e:      # e.g. a laptop: it keeps its own time
                return {"ok": False, "msg": f"the stand may not change its clock ({e})"}
            log.info("clock moved by %+.0f s, to the %s's", off, source)
        dev = getattr(self.daq, "dev", None)
        if dev is not None:
            def work():
                try:
                    t7clock.set_clock(dev)
                except Exception as e:                  # a plain T7 has no clock
                    log.info("T7 clock: %s", e)
            threading.Thread(target=work, daemon=True).start()
        return {"ok": True, "msg": f"stand set to the {source}'s time"}

    def _cal_read(self, channel: str) -> dict:
        """Volts of one input over the last 2 s, and the calibration in use."""
        if self.daq_error:
            return {"ok": False, "msg": self._hw_msg(self.daq_error)}
        if self.state != SAFE:
            return {"ok": False, "msg": "calibrate only when SAFE"}
        j = self.names.index(channel)
        c = self.chans[j]
        if not c.get("sensor"):
            return {"ok": False, "msg": f"{channel} has no sensor from the list"}
        if len(self._hist) < 2 * self.daq.rate:
            return {"ok": False, "msg": "not enough data yet"}
        sen = self.cfg["sensors"][c["sensor"]]
        return {"ok": True, "msg": "", **calibration.reading(self._hist[:, j], c["range_v"]),
                "sensor": c["sensor"], "scale": c["scale"], "offset_v": c["offset_v"],
                "date": sen.get("calibrated", {}).get("date", "")}

    def _cal_set(self, m: dict) -> dict:
        name = m["sensor"]
        if self.state != SAFE or self.rec.active:
            return {"ok": False, "msg": "calibrate only when SAFE and not recording"}
        if name not in self.cfg["sensors"]:
            return {"ok": False, "msg": f"the stand doesn't know a sensor {name!r}"}
        cal = m.get("cal")
        if cal is not None and cal.get("unit") != self.cfg["sensors"][name]["unit"]:
            return {"ok": False, "msg": "the stand has this sensor in another unit"}
        # the simulator must not change the calibration of the real sensors
        calibration.store(self.cfg, name, cal, save=not self.simulate)
        for j, c in enumerate(self.chans):
            if c.get("sensor") == name:
                apply_sensor(c, name, self.cfg["sensors"])
                self.tare[j] = 0.0              # it was in the old calibration
        sen = self.cfg["sensors"][name]
        self.emit("calibrated", sensor=name, scale=round(sen["scale"], 4),
                  offset_v=round(sen["offset_v"], 5))
        return {"ok": True, "msg": "saved", "saved": not self.simulate}

    def _do_cmd(self, cmd: str, m: dict) -> dict:
        s = self.cfg["safety"]
        with self.lock:
            if cmd == "ping":
                return {"ok": True, "msg": "pong"}

            if cmd == "about":
                return self.updater.about()

            if cmd in ("update_begin", "update_apply") and (self.state != SAFE or self.rec.active):
                return {"ok": False, "msg": "update only when SAFE and not recording"}
            if cmd == "update_begin":
                return self.updater.begin(m)
            if cmd == "update_missing":
                return self.updater.missing(m)
            if cmd == "update_apply":
                return self.updater.apply(m)
            if cmd in ("arm", "rec_start") and self.state == SAFE and self.updater.busy:
                return {"ok": False, "msg": "the stand program is being updated"}

            if cmd in ("abort", "disarm") and self.external:
                if self.state == WAITING:
                    self._end_wait(f"stopped by station ({cmd})")
                    return {"ok": True, "msg": "recording stopped and saved"}
                if self.state == POSTFIRE:
                    return {"ok": True, "msg": "ignition seen; recording the tail"}
                return {"ok": True, "msg": "SAFE"}

            if cmd in ("abort", "disarm"):
                if self.state == FIRING and self.ign_only:
                    self.igniter.set(False)
                    self.emit("abort", during=FIRING)
                    self._go_safe(cmd)
                    return {"ok": True, "msg": "igniter cut"}
                if self.state == FIRING:
                    self.igniter.set(False)
                    self.state = POSTFIRE
                    self.postfire_end = time.monotonic() + self.cfg["recording"]["post_fire_s"]
                    self._drive_arming()
                    self.emit("abort", during=FIRING)
                    return {"ok": True, "msg": "igniter cut, still recording"}
                if self.state == POSTFIRE:
                    return {"ok": True, "msg": "already fired; recording tail"}
                was = self.state
                self.igniter.set(False)
                if was != SAFE:
                    self._go_safe(cmd)
                    self._stop_recording_later(1.0)
                return {"ok": True, "msg": f"SAFE (was {was})"}

            if cmd == "arm" and self.state == SAFE:
                pb = m.get("post_burn_s", self.cfg["recording"]["post_burn_s"])
                if type(pb) not in (int, float) or not 0 <= pb <= MAX_POST_BURN_S:
                    return {"ok": False, "msg": f"recording after burnout must be 0 to "
                                                f"{MAX_POST_BURN_S} s, got {pb!r}"}
                self.post_burn_s = float(pb)

            if cmd == "arm" and m.get("record", True) is False:
                if self.external:
                    return {"ok": False, "msg": "this stand is set up for an external firing "
                                                "system (igniter.mode): it cannot fire"}
                if self.state == SAFE and self.rec.active:
                    return {"ok": False, "msg": "a recording is running: stop it first"}

            if cmd == "arm" and self.external:
                if self.state != SAFE:
                    return {"ok": False, "msg": f"cannot start from {self.state}"}
                if self.daq_error:
                    return {"ok": False, "msg": self._hw_msg(self.daq_error)}
                self._auto_tare()
                if not self.rec.active:
                    self.rec.start(self._with_weather(dict(
                        m.get("meta", {}), auto=True, simulated=self.simulate,
                        ignition="external", tare_live=self.tare.tolist())))
                self.state = WAITING
                self.wait_start = time.monotonic()
                self.emit("waiting", run=self.rec.name)
                if self.simulate:
                    threading.Timer(float(s["countdown_s"]), self._sim_external_fire).start()
                return {"ok": True, "msg": "recording, waiting for ignition",
                        "key": None, "run": self.rec.name}

            if cmd == "fire" and self.external:
                return {"ok": False, "msg": "external ignition mode: fire with your firing system"}

            if cmd == "arm":
                if self.state != SAFE:
                    return {"ok": False, "msg": f"cannot arm from {self.state}"}
                if self.daq_error or self.igniter.error:
                    return {"ok": False,
                            "msg": self._hw_msg(self.daq_error or self.igniter.error)}
                if s["require_continuity"] and not self.continuity_ok():
                    return {"ok": False, "msg": "NO IGNITER CONTINUITY"}
                a = self.arming
                if a and a.problem:
                    return {"ok": False, "msg": f"hardware error: {a.problem}"}
                if a and a.switch_line and not a.servo and not a.on:
                    return {"ok": False, "msg": "the arming switch at the stand is off"}
                self.ign_only = m.get("record", True) is False
                if not self.ign_only:
                    self._auto_tare()
                if not self.ign_only and not self.rec.active:
                    meta = dict(m.get("meta", {}), auto=True, simulated=self.simulate,
                                tare_live=self.tare.tolist())
                    self.rec.start(self._with_weather(meta))
                self.arm_key = secrets.randbits(31)
                self.arm_time = time.monotonic()
                self.impulse = None
                self.last_hold = 0.0
                if a:
                    self.switch_due = self.arm_time + float(a.a["servo_move_s"]) + 1.0
                self.state = ARMED
                self._drive_arming()
                run = "" if self.ign_only else self.rec.name
                self.emit("armed", run=run)
                return {"ok": True, "msg": "ARMED" + (", not recording" if self.ign_only else "")
                        + self._buzzer_note(), "key": self.arm_key, "run": run}

            if cmd == "fire":
                if self.state != ARMED:
                    return {"ok": False, "msg": f"not armed ({self.state})"}
                if m.get("key") != self.arm_key:
                    return {"ok": False, "msg": "bad arm key"}
                cd = m.get("countdown", s["countdown_s"])
                instant = type(cd) in (int, float) and cd == 0
                if instant and not self.ign_only:
                    return {"ok": False, "msg": "instant firing is not allowed for a recorded "
                                                "test, it needs a countdown"}
                if not instant and cd != s["countdown_s"] and cd not in s["countdown_options"]:
                    return {"ok": False, "msg": f"countdown {cd!r} s is not allowed by the "
                                                f"stand's config ({s['countdown_options']})"}
                cd = float(cd)
                mode = m.get("mode")               # not sent by older stations
                if mode not in (None, "hold", "free"):
                    return {"ok": False, "msg": f"unknown fire mode {mode!r}"}
                if (mode or (self.arming and self.arming.relay)) and not self.held():
                    # also stops a FIRE that the radio delivers late
                    return {"ok": False, "msg": "SHIFT was not held, or its signal did not "
                                                "arrive: try again"}
                if self.arming and self.arming.switch_line and not self.arming.on:
                    return {"ok": False, "msg": "the arming switch is not on yet"}
                if s["require_continuity"] and not self.continuity_ok():
                    self._go_safe("continuity lost")
                    return {"ok": False, "msg": "NO IGNITER CONTINUITY - disarmed"}
                self.state = COUNTDOWN
                self.fire_mode = "hold" if mode == "hold" and not instant else "free"
                self.countdown_end = time.monotonic() + cd
                if instant:
                    self.tick()              # with its checks; doesn't wait for the radio
                    if self.state != FIRING:
                        return {"ok": False, "msg": f"not fired ({self.state})"}
                    return {"ok": True, "msg": "igniter on"}
                self._drive_arming()
                self.emit("countdown", seconds=cd, mode=self.fire_mode)
                return {"ok": True, "msg": f"countdown {cd:.0f} s", "mode": self.fire_mode}

            if cmd == "fired":                     # its event got lost on the way
                return {"ok": True, "msg": "", "fired": self.fired}

            if cmd == "tare":
                if self.state != SAFE:
                    return {"ok": False, "msg": "tare only when SAFE"}
                if not self._tare_now():
                    return {"ok": False, "msg": "not enough data yet"}
                return {"ok": True, "msg": "tared",
                        "tare": dict(zip(self.names, self.tare.round(4).tolist()))}

            if cmd == "rec_start":
                if self.daq_error:
                    return {"ok": False, "msg": self._hw_msg(self.daq_error)}
                if self.rec.active:
                    return {"ok": False, "msg": "already recording"}
                if self.ign_only and self.state != SAFE:
                    return {"ok": False, "msg": "armed for ignition only: disarm first"}
                if self.state == SAFE:
                    self._auto_tare()
                name = self.rec.start(self._with_weather(dict(
                    m.get("meta", {}), auto=False, simulated=self.simulate)))
                return {"ok": True, "msg": f"recording {name}", "run": name}

            if cmd == "rec_stop":
                if self.state == POSTFIRE:         # the igniter is already off
                    self.state = SAFE
                    self.arm_key = None
                    self.burn = None
                    self.emit("safe", reason="test complete (stopped)", prev=POSTFIRE)
                    self._finish_recording()
                    return {"ok": True, "msg": f"stopped, saved {self.last_run}",
                            "run": self.last_run}
                if self.state == WAITING:
                    self._end_wait("stopped by station")
                    return {"ok": True, "msg": "recording stopped and saved"}
                if self.state != SAFE:
                    return {"ok": False, "msg": f"cannot stop the recording while {self.state}"
                                                ": use ABORT"}
                name = self.rec.stop()
                if not name:
                    return {"ok": True, "msg": "was not recording"}
                self.last_run = name
                return {"ok": True, "msg": f"saved {name}", "run": name}

            if cmd == "set_clock":
                if self.state != SAFE or self.rec.active:
                    return {"ok": False, "msg": "set the clock only when SAFE and not recording"}
                if "tz" in m:
                    t7clock.set_zone(int(m["tz"]))
                return self._set_clock(float(m["utc"]))

            if cmd == "set_sensors":
                if self.state != SAFE or self.rec.active:
                    return {"ok": False, "msg": "change sensors only when SAFE and not recording"}
                changed = []
                for ch, sensor in (m.get("sensors") or {}).items():
                    j = self.names.index(ch)
                    c = self.chans[j]
                    if sensor not in c.get("sensors", []):
                        return {"ok": False, "msg": f"{sensor!r} is not an option for {ch}"}
                    if c.get("sensor") != sensor:
                        apply_sensor(c, sensor, self.cfg["sensors"])
                        self.tare[j] = 0.0          # old tare was in the old sensor's units
                        changed.append(f"{ch}={sensor}")
                if changed:
                    self.emit("sensors", changed=changed)
                return {"ok": True, "msg": ("set " + ", ".join(changed) + "; re-tare")
                        if changed else "unchanged"}

            if cmd == "set_inputs":
                try:
                    return self._set_inputs(m["inputs"])
                except ValueError as e:
                    return {"ok": False, "msg": str(e)}

            if cmd == "cal_read":
                return self._cal_read(m["channel"])

            if cmd == "cal_set":
                return self._cal_set(m)

            if cmd == "list_runs":
                return {"ok": True, "runs": self.rec.list_runs()[-30:]}

            if cmd == "file_info":
                p = self._run_path(m["name"])
                data = p.read_bytes()
                cs = int(self.cfg["radio"]["chunk_size"])
                return {"ok": True, "name": p.name, "size": len(data),
                        "chunks": (len(data) + cs - 1) // cs, "chunk_size": cs,
                        "crc32": zlib.crc32(data)}

            if cmd == "get_chunks":
                if self.state != SAFE:
                    return {"ok": False, "msg": "no file transfer during a test"}
                p = self._run_path(m["name"])
                self.file_q.put((p, int(m["xfer"]), list(m["idx"])))
                return {"ok": True, "msg": "sending", "n": len(m["idx"])}

            return {"ok": False, "msg": f"unknown command {cmd!r}"}

    def _run_path(self, name: str) -> Path:
        name = Path(name).name        # no path tricks
        p = Path(self.cfg["recording"]["data_dir"]) / name
        if not (p.exists() and p.suffix == ".npz"):
            raise FileNotFoundError(name)
        return p

    # ------------------------------------------------------------ threads
    def daq_loop(self) -> None:
        daq = self.daq
        dt = 1.0 / daq.rate
        try:
            daq.start()
            while self.running and self._daq_on:
                t0, volts = daq.read_block()
                n = volts.shape[0]
                with self.lock:
                    self.daq_time = t0 + n * dt
                    self.daq_time_mono = time.monotonic()
                    self.latest_volts = volts[-1]
                    if self.state == WAITING:
                        self._detect_ignition(t0, dt, volts)
                        if self.state == POSTFIRE:
                            self._add_impulse(volts)
                    elif self.state in (FIRING, POSTFIRE):
                        self._watch_burn(volts)
                        self._add_impulse(volts)
                    self._hist = np.vstack([self._hist, volts])[-int(self.daq.rate * 2):]
                self.rec.write(t0, dt, volts)
                self._telemetry(t0, dt, volts)
        except Exception as e:
            if not self.no_daq:
                log.exception("DAQ failure")
            self.daq_error = P.NO_DAQ if daq_gone(e) else str(e)
            with self.lock:
                self.igniter.set(False)
        finally:
            try:
                daq.stop()
            except Exception:
                pass

    def _telemetry(self, t0: float, dt: float, volts: np.ndarray) -> None:
        eng = volts_to_eng(volts, self.chans) - self.tare
        self.latest_eng = eng[-1]
        d = self.decim
        # drop the remainder to keep decimation aligned (block is a multiple normally)
        m = (eng.shape[0] // d) * d
        if m == 0:
            return
        avg = eng[:m].reshape(-1, d, eng.shape[1]).mean(axis=1)
        if self._tel_t0 is None:
            self._tel_t0 = t0 + dt * (d - 1) / 2
        self._tel_acc.append(avg)
        total = sum(a.shape[0] for a in self._tel_acc)
        if total >= self.tel_batch:
            block = np.vstack(self._tel_acc)
            self.send(P.Msg.TELEM, P.pack_telem(self._tel_t0, dt * d, block))
            self._tel_acc = []
            self._tel_t0 = None

    def file_loop(self) -> None:
        cs = int(self.cfg["radio"]["chunk_size"])
        cache: tuple[Path, bytes] | None = None
        while self.running:
            try:
                p, xfer, idx = self.file_q.get(timeout=0.2)
            except queue.Empty:
                continue
            if cache is None or cache[0] != p:
                cache = (p, p.read_bytes())
            data = cache[1]
            total = (len(data) + cs - 1) // cs
            for i in idx:
                if self.state != SAFE:
                    break
                if 0 <= i < total:
                    self.send(P.Msg.FILE_CHUNK, P.pack_chunk(xfer, i, total,
                                                             data[i * cs:(i + 1) * cs]))

    def status(self) -> dict:
        now = time.monotonic()
        st = {
            "state": self.state,
            "cont": self.continuity_ok(),
            "rec": self.rec.name if self.rec.active else "",
            "rec_s": round(self.rec.n / self.daq.rate, 1) if self.rec.active else 0,
            "t": round(self.now_daq(), 3),
            "last_run": self.last_run,
            "daq_err": self.daq_error or self.igniter.error,
            "sim": self.simulate,
            "rx_bad": self.dec.bad_frames,
            "ign": bool(self.igniter.state),
            "mode": "external" if self.external else "internal",
            "sensors": {c["name"]: c["sensor"] for c in self.chans if c.get("sensor")},
            "vals": [round(float(v), 3) for v in self.latest_eng],
        }
        if inputs.supported(self.cfg):
            st["inputs"] = inputs.current(self.cfg)
        if self.daq_error:                    # never show the last values as if they were live
            st["vals"], st["cont"] = [], None
        if self.impulse is not None:
            st["imp"] = round(self.impulse, 1)
        if self.arming:
            if self.arming.switch_line:
                st["sw"] = self.arming.on
            if self.arming.relay:
                st["shift"] = self.arming.relay.state
            if self.arming.problem:
                st["daq_err"] = st["daq_err"] or self.arming.problem
        if self.state == COUNTDOWN:
            st["fmode"] = self.fire_mode
            st["countdown"] = round(max(0.0, self.countdown_end - now), 3)
        if self.state == WAITING:
            st["wait_left"] = round(self.cfg["safety"]["arm_timeout_s"] - (now - self.wait_start))
        if self.state == ARMED:
            st["arm_left"] = round(self.cfg["safety"]["arm_timeout_s"] - (now - self.arm_time))
        return st

    SCREEN_S = 0.1

    # ------------------------------------------------------------ buzzer
    def _start_buzzer(self) -> None:
        # external mode: no outputs at all, and this program can't know when the other
        # system is armed
        speaker = self.speaker if self.simulate else None
        if self.external or self.no_daq or not (speaker or self.cfg["buzzer"]["line"]):
            return
        try:
            out = speaker or make_buzzer(self.cfg, self.simulate, getattr(self.igniter, "dev", None))[0]
        except Exception as e:
            self.buzzer_error = str(e)
            log.error("no buzzer: %s", e)
            return
        self.buzzer = BuzzerDriver(
            out, self.cfg["buzzer"]["sounds"],
            lambda: (self.state, self.countdown_end - time.monotonic()),
            lambda msg: self.emit("buzzer_error", error=msg))
        self.buzzer.start()

    def _buzzer_note(self) -> str:
        err = self.buzzer.error if self.buzzer else self.buzzer_error
        return f"  (BUZZER NOT WORKING: {err})" if err else ""

    def screen_status(self) -> dict:
        """What staticfire.screen draws: the status, with the radio link and the weather."""
        st = self.status()
        now = time.monotonic()
        quiet = now - self.last_hb if self.last_hb > 0 else None     # None: never heard
        st["link"] = quiet is not None and quiet < self.cfg["safety"]["link_timeout_s"]
        st["tz"] = t7clock.zone_min()
        st["link_s"] = None if quiet is None else round(quiet, 1)
        if self.weather:
            if now >= self._screen_wx[0]:
                self._screen_wx = (now + 1.0, self._wx())
            st["wx"] = self._screen_wx[1]
        if self.updater.on:
            st["build"] = own_build()
        return st

    def _send_screen(self) -> None:
        """Status for the optional screen program (staticfire.screen) on this
        computer. Fire and forget: it can never block or stop the stand."""
        try:
            st = self.screen_status()
            self._screen_sock.sendto(json.dumps(st).encode(), self._screen_addr)
        except Exception as e:
            log.debug("screen: %s", e)

    def run(self) -> None:
        self.running = True
        self._start_daq()
        threading.Thread(target=self.file_loop, daemon=True, name="file").start()
        status_dt = 1.0 / self.cfg["telemetry"]["status_hz"]
        next_status = 0.0
        next_screen = 0.0 if self.cfg["screen"]["enabled"] else float("inf")
        self._start_buzzer()
        if self.weather:
            self.weather.start()
        log.info("stand node running (%s), channels: %s",
                 "SIMULATOR" if self.simulate else P.NO_DAQ if self.no_daq
                 else self.cfg["daq"]["backend"], self.names)
        try:
            while self.running:
                data = self.tx.read(0.02)
                for fr in self.dec.feed(data) if data else []:
                    self.last_hb = time.monotonic()
                    if fr.type == P.Msg.HEARTBEAT and fr.body:
                        d = fr.json()
                        if "hold" in d:
                            self._on_hold(d["hold"])
                    if fr.type == P.Msg.UPDATE:
                        self.updater.chunk(fr.body)
                    if fr.type == P.Msg.CMD:
                        ack = self.handle_cmd(fr.json())
                        self.send_json(P.Msg.ACK, ack)
                        if self.new_inputs:
                            self.use_new_inputs()
                            next_status = 0.0
                        if ack.get("cmd") in ("arm", "fire", "abort", "disarm"):
                            self.send_json(P.Msg.STATUS, self.status())
                self.tick()
                self._resend_events()
                idle = self.state == SAFE and not self.rec.active
                if self.updater.watch(self.last_hb, idle) or (
                        self.updater.step == "ready" and idle and self.updater.install()):
                    self.restart = True
                    self.running = False
                if time.monotonic() >= next_status:
                    self.send_json(P.Msg.STATUS, self._status_wx())
                    fast = self.state in (ARMED, COUNTDOWN, FIRING)
                    next_status = time.monotonic() + (min(status_dt, 0.2) if fast else status_dt)
                if time.monotonic() >= next_screen:
                    self._send_screen()
                    next_screen = time.monotonic() + self.SCREEN_S
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        self.running = False
        try:
            self.igniter.set(False)
            if self.buzzer:
                self.buzzer.stop()
            if self.arming:
                self.arming.close()          # flips the switch off
            self.igniter.close()
        finally:
            if self.rec.active:
                self._finish_recording()
            self.tx.close()
            self._screen_sock.close()
            if self.weather:
                self.weather.stop()


def run_stand(cfg: dict, simulate: bool = False, transport=None, started=lambda node: None) -> None:
    """Run the stand. Without the DAQ it runs too, says so, and starts again with the DAQ as
    soon as that is plugged in: every line is then set to safe first, as at any start. The
    sensors chosen are kept (they are in cfg); the tare is not."""
    old, no_daq = None, False
    while True:
        try:
            node = StandNode(cfg, simulate, transport and transport(), no_daq)
        except DaqMissing as e:
            log.warning("%s: %s", P.NO_DAQ, e)
            no_daq = True
            continue
        if old:
            node.last_run, node.fired = old.last_run, old.fired
        node.reconnect = not simulate
        started(node)
        node.run()
        if node.restart:
            raise SystemExit(3)               # the service starts the other program
        if not node.daq_changed:
            return
        old, no_daq = node, not node.no_daq
        log.info("the DAQ was %s", "unplugged" if no_daq else "connected")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Static fire stand node")
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--sim", action="store_true", help="simulate the DAQ and igniter")
    ap.add_argument("--check", action="store_true",
                    help="only see whether the program and the config load")
    a = ap.parse_args(argv)
    if a.check:
        from . import screen, station_client  # noqa: F401    all that runs on a stand
        load_config(a.config)
        return
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config(a.config)
    try:
        run_stand(cfg, a.sim)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
