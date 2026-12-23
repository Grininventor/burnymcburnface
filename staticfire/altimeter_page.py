"""The Altimeter page: an Altus Metrum flight computer on its USB cable, or by radio."""
from __future__ import annotations

import threading
import time
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtWidgets

from . import altimeter as alt, altus, prefs, theme, units
from .altimeter_sim import FakeAltimeter, FakePort
from .altus import STATES
from .dashboard import HeaderCell, TestCard, panel, set_style, set_text
from .flight_view import save_settings as save_telemetry
from .testinfo import UnitSpin

ARM_S = 10
IGNITERS = {"drogue": "Apogee", "main": "Main"}
BANDS = [434.55 + 0.1 * i for i in range(10)]            # what altimeters come set to


def igniter_name(k: str) -> str:
    return IGNITERS.get(k) or f"Channel {'ABCDEFGH'[int(k)]}"


def label(text="", name="", wrap=True) -> QtWidgets.QLabel:
    w = QtWidgets.QLabel(text)
    w.setObjectName(name)
    w.setWordWrap(wrap)
    return w


def button(text, slot, color=None) -> QtWidgets.QPushButton:
    b = QtWidgets.QPushButton(text)
    b.clicked.connect(lambda *_: slot())
    if color:
        b.setStyleSheet(f"QPushButton:enabled {{ background:{color}; color:white; "
                        "font-weight:bold; border:none; }")
    b.setFocusPolicy(QtCore.Qt.FocusPolicy.TabFocus)
    return b


def number_box(lo, hi, suffix="", special="") -> QtWidgets.QSpinBox:
    s = QtWidgets.QSpinBox(minimum=lo, maximum=hi, suffix=suffix)
    if special:
        s.setSpecialValueText(special)
    return s


class Wheel(QtCore.QObject):
    """Scrolling the page must not change a setting under the mouse."""

    def eventFilter(self, w, ev):
        if ev.type() == QtCore.QEvent.Type.Wheel and not w.hasFocus():
            ev.ignore()
            return True
        return False


# ------------------------------------------------------------------ one worker thread

class Worker(QtCore.QObject):
    """Runs one job at a time with the connection open, and tells the page."""
    done = QtCore.pyqtSignal(object, object)             # what to call, its argument
    failed = QtCore.pyqtSignal(str, bool)                # text, only cancelled
    said = QtCore.pyqtSignal(object, object)

    def __init__(self):
        super().__init__()
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None

    def busy(self) -> bool:
        """Until its result was handled in the window."""
        return self.thread is not None

    def start(self, job, then) -> None:
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, args=(job, then, self.stop), daemon=True,
                                       name="altimeter")
        self.thread.start()

    def _run(self, job, then, stop) -> None:
        try:
            out = job(stop)
        except alt.Cancelled as e:
            self.failed.emit(str(e), True)
        except alt.AltimeterError as e:
            self.failed.emit(str(e), False)
        except Exception as e:                           # unplugged, port in use…
            self.failed.emit(f"The connection failed: {e}", False)
        else:
            self.done.emit(then, out)

    def call(self, fn, arg=None) -> None:
        """From the job: run fn(arg) in the window."""
        self.said.emit(fn, arg)

    def ask(self, fn, arg, stop) -> bool:
        """From the job: fn(arg) shows a question and gives a yes or no."""
        answer, ready = [False], threading.Event()

        def show(x):
            answer[0] = bool(fn(x))
            ready.set()
        self.said.emit(show, arg)
        while not ready.wait(0.1):
            if stop.is_set():
                return False
        return answer[0]


# ------------------------------------------------------------------ settings

class SettingsForm(QtWidgets.QWidget):
    changed = QtCore.pyqtSignal()

    def __init__(self):
        super().__init__()
        self.cfg: alt.Config | None = None
        self.rows: dict = {}                             # key: (get, set, shown text, label)
        self.wheel = Wheel(self)
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(16)
        self.cols = [QtWidgets.QVBoxLayout(), QtWidgets.QVBoxLayout()]
        for c in self.cols:
            c.setSpacing(12)
            lay.addLayout(c, 1)

    def _row(self, form, key, text, w, get, put, signal, tip="") -> None:
        lab = QtWidgets.QLabel(text)
        w.setToolTip(tip)
        if not isinstance(w, QtWidgets.QCheckBox):
            w.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
            w.installEventFilter(self.wheel)
        form.addRow(lab, w)
        self.rows[key] = get, put, lab, text, w
        signal.connect(lambda *_: self._changed())

    def _choice(self, form, key, text, items, tip="") -> None:
        cb = QtWidgets.QComboBox()
        for v, t in items:
            cb.addItem(t, v)

        def put(v):
            if cb.findData(v) < 0:
                cb.addItem(str(v), v)
            cb.setCurrentIndex(cb.findData(v))
        self._row(form, key, text, cb, cb.currentData, put, cb.currentIndexChanged, tip)

    def _number(self, form, key, text, lo, hi, suffix="", special="", tip="") -> None:
        s = number_box(lo, hi, suffix, special)
        self._row(form, key, text, s, s.value, s.setValue, s.valueChanged, tip)

    def _switch(self, form, key, text, what, tip="") -> None:
        c = QtWidgets.QCheckBox(what)
        self._row(form, key, text, c, lambda: int(c.isChecked()), lambda v: c.setChecked(bool(v)),
                  c.toggled, tip)

    def _meters(self, form, key, text, lo, hi, tip="") -> None:
        s = UnitSpin("m", 0)
        s.setRange(lo, hi)
        s.setSingleStep(units.back(50 if units.imperial() else 10, "m"))
        self._row(form, key, text, s, lambda: round(s.value()), s.setValue, s.valueChanged, tip)

    def build(self, cfg: alt.Config) -> None:
        self.cfg, self.rows = cfg, {}
        for c in self.cols:
            while c.count():
                w = c.takeAt(0).widget()
                if w is not None:
                    w.hide()
                    w.deleteLater()
        has = cfg.values.__contains__

        def box(col, title, keys):
            if not any(keys):
                return None
            g = QtWidgets.QGroupBox(title)
            f = QtWidgets.QFormLayout(g)
            f.setContentsMargins(14, 14, 14, 14)
            f.setVerticalSpacing(10)
            f.setFieldGrowthPolicy(QtWidgets.QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
            self.cols[col].addWidget(g)
            return f

        def on(key, fn, *a, **k):
            if has(key):
                fn(f, key, *a, **k)
        f = box(0, "Recovery", [has("main_deploy"), has("ignite_mode")])
        if f is not None:
            on("main_deploy", self._meters, "Main deploy height", 1, 5000,
               tip="Above the pad. If apogee is lower, the main fires 2 s after apogee")
            on("apogee_delay", self._number, "Apogee delay", 0, 255, " s",
               tip="Seconds after apogee before the apogee charge fires")
            on("apogee_lockout", self._number, "Apogee lockout", 0, 65535, " s", "Off",
               tip="No apogee is accepted this long after launch. Altus Metrum says to leave it off")
            on("ignite_mode", self._choice, "Igniter mode", list(enumerate(alt.IGNITE_MODES)))
            on("pyro_time", self._number, "Pyro firing time", 1, 65535, " × 10 ms",
               tip="How long the extra pyro channels stay on")
        f = box(0, "Board", [has("pad_orientation"), has("beep"), has("flight_log_max")])
        if f is not None:
            up = "Antenna" if cfg.product.startswith("Tele") else "Beeper"
            on("pad_orientation", self._choice, "Mounted with", [(0, f"{up} up"), (1, f"{up} down")])
            if has("beep"):
                hz = QtWidgets.QSpinBox(minimum=1471, maximum=12000, singleStep=50, suffix=" Hz")
                start = cfg.get("beep")

                def get():                               # untouched: exactly what it was
                    same = hz.value() == max(1471, min(12000, alt.beep_hz(start)))
                    return start if same else alt.beep_value(hz.value())
                self._row(f, "beep", "Beeper pitch", hz, get,
                          lambda v: hz.setValue(alt.beep_hz(v)), hz.valueChanged)
            on("report_feet", self._choice, "Beeps the height in", [(0, "Metres"), (1, "Feet")])
            on("gps_receiver", self._choice, "GPS receiver", [(0, "u-blox"), (1, "Mosaic")])
            if has("flight_log_max"):
                top = max(1, min(65535, cfg.log_space_kb()), cfg.get("flight_log_max"))
                self._number(f, "flight_log_max", "Memory per flight", 1, top, " kB",
                             tip="Can only be changed when the memory is empty")
                self.rows["flight_log_max"][4].setEnabled(cfg.log_size_free())
            if cfg.tracker:
                a, b = number_box(0, 65535, " m"), number_box(1, 255, " s")
                w = QtWidgets.QWidget()
                h = QtWidgets.QHBoxLayout(w)
                h.setContentsMargins(0, 0, 0, 0)
                h.addWidget(a)
                h.addWidget(b)
                b.valueChanged.connect(lambda *_: self._changed())
                self._row(f, "tracker", "Log after moving / every", w,
                          lambda: (a.value(), b.value()),
                          lambda v: (a.setValue(v[0]), b.setValue(v[1])), a.valueChanged)
        f = box(1, "Radio", [has("radio_frequency"), cfg.callsign is not None])
        if f is not None:
            if has("radio_frequency"):
                s = QtWidgets.QDoubleSpinBox(minimum=100, maximum=999.999, decimals=3,
                                             singleStep=0.1, suffix=" MHz")
                self._row(f, "radio_frequency", "Frequency", s, lambda: round(s.value() * 1000),
                          lambda v: s.setValue(v / 1000), s.valueChanged)
            on("telemetry_rate", self._choice, "Data rate",
               [(v, f"{k} baud") for k, v in altus.RATES.items()])
            if cfg.callsign is not None:
                e = QtWidgets.QLineEdit(maxLength=8)
                self._row(f, "callsign", "Callsign", e, lambda: e.text().strip(), e.setText,
                          e.textChanged)
            on("radio_enable", self._switch, "Telemetry", "Transmit in flight")
            on("radio_10mw", self._switch, "Power", "Limit to 10 mW")
            if has("radio_calibration"):
                f.addRow("Calibration", label(f"{cfg.get('radio_calibration')}  (set at the factory)",
                                              "muted"))
        f = box(1, "APRS", [has("aprs_interval")])
        if f is not None:
            on("aprs_interval", self._number, "Send every", 0, 65535, " s", "Off")
            on("aprs_ssid", self._number, "SSID", 0, 15)
            on("aprs_format", self._choice, "Format", [(0, "Compressed"), (1, "Uncompressed")])
            on("aprs_offset", self._number, "Offset", 0, 59, " s",
               tip="Seconds after the full minute")
        for c in self.cols:
            c.addStretch(1)
        self.reset()

    def reset(self) -> None:
        for k, (_, put, *_rest) in self.rows.items():
            put(self._old(k))
        self._changed()

    def _old(self, k):
        return getattr(self.cfg, k) if k in ("callsign", "tracker") else self.cfg.get(k)

    def edits(self) -> dict:
        return {k: r[0]() for k, r in self.rows.items() if r[0]() != self._old(k)}

    def _changed(self) -> None:
        ed = self.edits()
        for k, r in self.rows.items():
            set_style(r[2], f"color:{theme.c('accent')};font-weight:bold" if k in ed else "")
        self.changed.emit()

    def describe(self, k: str, v) -> str:
        """A value as the page shows it."""
        w = self.rows[k][4]
        if k == "main_deploy":
            return units.text(v, "m", 0)
        if k == "radio_frequency":
            return f"{v / 1000:.3f} MHz"
        if k == "beep":
            return f"{alt.beep_hz(v)} Hz"
        if k == "tracker":
            return f"{v[0]} m / {v[1]} s"
        if isinstance(w, QtWidgets.QComboBox):
            return w.itemText(w.findData(v))
        if isinstance(w, QtWidgets.QCheckBox):
            return "On" if v else "Off"
        if isinstance(w, QtWidgets.QSpinBox):
            return w.specialValueText() if v == w.minimum() and w.specialValueText() \
                else f"{v}{w.suffix()}"
        return str(v)


# ------------------------------------------------------------------ pyro channels

class ConditionRow(QtWidgets.QWidget):
    def __init__(self, c: alt.Condition, changed, wheel):
        super().__init__()
        self.c = c
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.on = QtWidgets.QCheckBox(c.name)
        lay.addWidget(self.on, 1)
        self.w = None
        self.raw = self.seen = None                      # as read: kept if not touched
        if c.unit == "state":
            self.w = QtWidgets.QComboBox()
            for i in range(1, 9):
                self.w.addItem(STATES[i].capitalize(), i)
            self.w.currentIndexChanged.connect(changed)
        elif c.value:
            if c.unit in ("m", "m/s"):
                self.w = UnitSpin(c.unit, 0 if c.unit == "m" else 1)
            else:
                self.w = QtWidgets.QDoubleSpinBox(decimals=2 if c.scale == 100 else
                                                  1 if c.scale == 16 else 0)
                self.w.setSuffix(f" {c.unit}" if c.unit else "")
            self.w.setRange(c.lo, c.hi)
            self.w.valueChanged.connect(changed)
        if self.w is not None:
            self.w.setMinimumWidth(130)
            self.w.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
            self.w.installEventFilter(wheel)
            self.w.setEnabled(False)
            self.on.toggled.connect(self.w.setEnabled)
            lay.addWidget(self.w)
        self.on.toggled.connect(changed)

    def _shown(self):
        return self.w.currentData() if self.c.unit == "state" else self.w.value()

    def put(self, p: dict) -> None:
        self.on.setChecked(self.c.token in p)
        self.raw, raw = None, p.get(self.c.token)
        if self.w is not None and raw is not None:
            if self.c.unit == "state":
                if self.w.findData(raw) < 0:
                    self.w.addItem(f"State {raw}", raw)
                self.w.setCurrentIndex(self.w.findData(raw))
            else:
                self.w.setValue(raw / self.c.scale)
            self.raw, self.seen = raw, self._shown()

    def get(self):
        if self.w is None:
            return None
        if self.raw is not None and self._shown() == self.seen:
            return self.raw
        return self._shown() if self.c.unit == "state" else round(self._shown() * self.c.scale)


class PyroForm(QtWidgets.QWidget):
    changed = QtCore.pyqtSignal()

    def __init__(self):
        super().__init__()
        self.lay = QtWidgets.QVBoxLayout(self)
        self.lay.setContentsMargins(0, 0, 0, 0)
        self.lay.addWidget(label("A channel fires when all of its ticked conditions are true at the "
                                 "same time. Without conditions it never fires.", "muted"))
        self.grid = QtWidgets.QGridLayout()
        self.grid.setSpacing(12)
        self.lay.addLayout(self.grid)
        self.lay.addStretch(1)
        self.wheel, self.rows, self.heads, self.old = Wheel(self), [], [], []

    def build(self, pyros: list) -> None:
        while self.grid.count():
            w = self.grid.takeAt(0).widget()
            w.hide()
            w.deleteLater()
        self.rows, self.heads, self.old = [], [], pyros
        for i, p in enumerate(pyros):
            g = QtWidgets.QGroupBox(igniter_name(str(i)))
            v = QtWidgets.QVBoxLayout(g)
            v.setSpacing(6)
            head = label()
            v.addWidget(head)
            rows = []
            for c in alt.CONDITIONS:
                if c.token in "AD" and c.token not in p:
                    continue                             # outdated; shown only if in use
                r = ConditionRow(c, self._changed, self.wheel)
                v.addWidget(r)
                rows.append(r)
            self.rows.append(rows)
            self.heads.append(head)
            self.grid.addWidget(g, i // 2, i % 2)
        self.reset()

    def reset(self) -> None:
        for rows, p in zip(self.rows, self.old):
            for r in rows:
                r.put(p)
        self._changed()

    def value(self) -> list:
        return [{r.c.token: r.get() for r in rows if r.on.isChecked()} for rows in self.rows]

    def _changed(self, *_) -> None:
        if len(self.heads) != len(self.old):
            return
        for h, p, o in zip(self.heads, self.value(), self.old):
            set_text(h, ("Changed. " if p != o else "") + ("Fires when:" if p else "Not used"))
            set_style(h, f"font-weight:bold;color:{theme.c('accent' if p != o else 'muted')}")
        self.changed.emit()

    @staticmethod
    def describe(p: dict) -> str:
        out = []
        for c in alt.CONDITIONS:
            if c.token in p:
                v = p[c.token]
                out.append(c.name if not c.value else f"{c.name} " + (
                    STATES[v].capitalize() if c.unit == "state" and v < len(STATES) else
                    units.text(v / c.scale, c.unit, 1) if c.unit in ("m", "m/s") else
                    f"{v / c.scale:g} {c.unit}".strip()))
        return ", ".join(out) or "Not used"


# ------------------------------------------------------------------ the page

class AltimeterPage(QtWidgets.QWidget):
    def __init__(self, main):
        super().__init__()
        self.main = main
        self.cfg: alt.Config | None = None
        self.sim: FakeAltimeter | None = None
        self.source: dict | None = None                  # the device self.cfg came from
        self.next = None                                 # a job waiting for the live values to end
        self.live = False
        self.armed_until = 0.0
        self.resume = False                              # telemetry was listening
        self.saved_flights: set = set()
        self.worker = Worker()
        self.worker.done.connect(self._done)
        self.worker.failed.connect(self._failed)
        self.worker.said.connect(lambda fn, arg: fn(arg))

        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(24, 20, 24, 16)
        outer.setSpacing(12)
        top = QtWidgets.QHBoxLayout()
        top.addWidget(label("Altimeter", "title", False))
        top.addStretch(1)
        self.b_reboot = button("Restart altimeter", self.reboot)
        self.b_open = button("Open flight file…", self.open_file)
        top.addWidget(self.b_open)
        top.addWidget(self.b_reboot)
        outer.addLayout(top)

        bar = panel()
        bl = QtWidgets.QHBoxLayout(bar)
        bl.setContentsMargins(14, 10, 14, 10)
        bl.setSpacing(10)
        self.device = QtWidgets.QComboBox()
        self.device.setMinimumWidth(270)
        self.device.currentIndexChanged.connect(self._device_changed)
        bl.addWidget(self.device)
        self.radio = QtWidgets.QWidget()
        rl = QtWidgets.QHBoxLayout(self.radio)
        rl.setContentsMargins(0, 0, 0, 0)
        s = main.altus.settings
        self.mhz = QtWidgets.QDoubleSpinBox(minimum=400, maximum=470, decimals=3, singleStep=0.1,
                                            value=s["mhz"], suffix=" MHz")
        self.rate = QtWidgets.QComboBox()
        for r in altus.RATES:
            self.rate.addItem(f"{r} baud", r)
        self.rate.setCurrentIndex(self.rate.findData(s["rate"]))
        call = prefs.load("altimeter").get("callsign")
        self.call = QtWidgets.QLineEdit(call if isinstance(call, str) else "N0CALL", maxLength=8)
        self.call.setMaximumWidth(110)
        self.call.setToolTip("Exactly as in the altimeter, capitals too")
        for w in (self.mhz, self.rate, self.call):
            rl.addWidget(w)
        bl.addWidget(self.radio)
        self.b_read = button("Read", self.read, "#2a62b8")
        self.b_cancel = button("Cancel", self.cancel)
        bl.addWidget(self.b_read)
        bl.addWidget(self.b_cancel)
        self.status = label()
        bl.addWidget(self.status, 1)
        outer.addWidget(bar)
        self.progress = QtWidgets.QProgressBar(maximum=1000, textVisible=False)
        self.progress.setFixedHeight(4)
        outer.addWidget(self.progress)

        self.strip = panel()
        sl = QtWidgets.QHBoxLayout(self.strip)
        sl.setContentsMargins(0, 0, 0, 0)
        self.cells = {}
        for k, t in (("name", "Altimeter"), ("serial", "Serial number"), ("version", "Firmware"),
                     ("flights", "Flights in memory"), ("next", "Next flight")):
            self.cells[k] = c = HeaderCell(t)
            sl.addWidget(c, 1)
        outer.addWidget(self.strip)

        self.tabs = QtWidgets.QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.tabBar().setDrawBase(False)
        outer.addWidget(self.tabs, 1)
        self.tabs.addTab(self._settings_tab(), "Settings")
        self.pyro = PyroForm()
        self.pyro.changed.connect(self._edited)
        self.tabs.addTab(self._scroll(self.pyro), "Pyro channels")
        self.tabs.addTab(self._live_tab(), "Live values and igniters")
        self.tabs.addTab(self._flights_tab(), "Flights")
        self.tabs.addTab(self._find_tab(), "Find a rocket")
        self.tabs.currentChanged.connect(self._tab_changed)

        save = QtWidgets.QHBoxLayout()
        self.edit_note = label("", "", False)
        self.b_undo = button("Undo changes", self.undo)
        self.b_save = button("Review and save…", self.save, "#c8480f")
        save.addWidget(self.edit_note, 1)
        save.addWidget(self.b_undo)
        save.addWidget(self.b_save)
        self.savebar = QtWidgets.QWidget()
        self.savebar.setLayout(save)
        save.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.savebar)

        self.timer = QtCore.QTimer(self, interval=1500, timeout=self.find_devices)
        self.arm_timer = QtCore.QTimer(self, interval=200, timeout=self._arm_tick)
        self.find_devices()
        self.say("Connect the altimeter with its USB cable, switched on lying flat, then press Read.")
        self.show_config()

    # ---- building
    def _scroll(self, w) -> QtWidgets.QScrollArea:
        a = QtWidgets.QScrollArea(widgetResizable=True)
        a.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        inner = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(inner)
        v.setContentsMargins(0, 12, 8, 8)
        v.addWidget(w)
        a.setWidget(inner)
        return a

    def _settings_tab(self):
        w = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        self.form = SettingsForm()
        self.form.changed.connect(self._edited)
        v.addWidget(self.form)
        row = QtWidgets.QHBoxLayout()
        self.b_cal = button("Calibrate accelerometer…", self.calibrate)
        self.b_listen = button("Follow this rocket on the Launch page", self.listen)
        self.b_listen.setToolTip("Sets the app's receiver to this frequency and data rate")
        row.addWidget(self.b_cal)
        row.addWidget(self.b_listen)
        row.addStretch(1)
        v.addLayout(row)
        return self._scroll(w)

    def _live_tab(self):
        w = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(12)
        grid = QtWidgets.QGridLayout()
        grid.setSpacing(12)
        self.cards = {}
        for i, (k, t) in enumerate((("battery", "Battery"), ("temp_c", "Temperature"),
                                    ("pa", "Air pressure"), ("gps", "GPS"))):
            self.cards[k] = c = TestCard(t)
            grid.addWidget(c, 0, i)
        v.addLayout(grid)
        box = QtWidgets.QGroupBox("Igniters")
        b = QtWidgets.QVBoxLayout(box)
        b.setContentsMargins(14, 14, 14, 14)
        b.setSpacing(10)
        self.ign_grid = QtWidgets.QGridLayout()
        self.ign_grid.setHorizontalSpacing(24)
        b.addLayout(self.ign_grid)
        self.ign_rows: dict = {}
        self.ign_group = QtWidgets.QButtonGroup(self)
        self.ign_group.buttonClicked.connect(lambda _: self.disarm())
        b.addWidget(label("Ground test: this really fires the charge. Everyone clear of the rocket, "
                          "charges pointing away. Choose an igniter, press ARM, then FIRE within "
                          f"{ARM_S} seconds.", "muted"))
        row = QtWidgets.QHBoxLayout()
        self.b_arm = button("ARM", self.arm, "#b9770e")
        self.b_fire = button("FIRE", self.fire, "#c0392b")
        for x in (self.b_arm, self.b_fire):
            x.setMinimumSize(170, 44)
            x.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
            row.addWidget(x)
        self.arm_note = label("", "", False)
        row.addWidget(self.arm_note, 1)
        b.addLayout(row)
        v.addWidget(box)
        v.addStretch(1)
        return self._scroll(w)

    def _flights_tab(self):
        w = QtWidgets.QWidget()
        h = QtWidgets.QHBoxLayout(w)
        h.setContentsMargins(0, 12, 0, 0)
        h.setSpacing(16)
        left = QtWidgets.QVBoxLayout()
        h.addLayout(left, 2)
        self.table = QtWidgets.QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Flight", "Reserved", "On this computer"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.verticalHeader().hide()
        self.table.setSelectionBehavior(QtWidgets.QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QtWidgets.QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QtWidgets.QTableWidget.EditTrigger.NoEditTriggers)
        self.table.itemSelectionChanged.connect(self._buttons)
        left.addWidget(self.table, 1)
        row = QtWidgets.QHBoxLayout()
        self.b_down = button("Download", self.download, "#2a62b8")
        self.b_erase = button("Erase…", self.erase)
        row.addWidget(self.b_down)
        row.addWidget(self.b_erase)
        row.addStretch(1)
        left.addLayout(row)
        right = QtWidgets.QVBoxLayout()
        h.addLayout(right, 5)
        self.f_title = label("Download a flight, or open a flight file, to see it here.", "muted")
        right.addWidget(self.f_title)
        cards = QtWidgets.QHBoxLayout()
        self.f_cards = {}
        for k, t in (("height", "Highest"), ("speed", "Fastest"), ("accel", "Hardest"),
                     ("time", "Flight time")):
            self.f_cards[k] = c = TestCard(t)
            cards.addWidget(c)
        right.addLayout(cards)
        self.graph = pg.PlotWidget()
        self.graph.showGrid(x=True, y=True, alpha=0.25)
        self.graph.setLabel("bottom", "seconds since lift-off")
        for side in ("left", "bottom"):
            self.graph.getAxis(side).enableAutoSIPrefix(False)
        self.curve = self.graph.plot(pen=pg.mkPen("#ff7a3d", width=2))
        right.addWidget(self.graph, 1)
        self.rows: list = []
        return w

    def _find_tab(self):
        w = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(w)
        v.setContentsMargins(0, 12, 0, 0)
        v.addWidget(label("Listens with the TeleDongle on the usual channels, 434.550 to 435.450 MHz, "
                          "at every data rate. For an altimeter that is on and sending, when you "
                          "don't know its frequency. It takes about 45 seconds.", "muted"))
        row = QtWidgets.QHBoxLayout()
        self.b_scan = button("Search", self.scan, "#2a62b8")
        self.b_use = button("Use the selected one", self.use_found)
        row.addWidget(self.b_scan)
        row.addWidget(self.b_use)
        row.addStretch(1)
        v.addLayout(row)
        self.found = QtWidgets.QTableWidget(0, 5)
        self.found.setHorizontalHeaderLabels(["Frequency", "Data rate", "Serial number", "Callsign",
                                              "Signal"])
        self.found.horizontalHeader().setStretchLastSection(True)
        self.found.verticalHeader().hide()
        self.found.setSelectionBehavior(QtWidgets.QTableWidget.SelectionBehavior.SelectRows)
        self.found.setSelectionMode(QtWidgets.QTableWidget.SelectionMode.SingleSelection)
        self.found.setEditTriggers(QtWidgets.QTableWidget.EditTrigger.NoEditTriggers)
        self.found.itemSelectionChanged.connect(self._buttons)
        v.addWidget(self.found, 1)
        self.hits: dict = {}
        return w

    # ---- devices and jobs
    def showEvent(self, ev) -> None:
        self.find_devices()
        self.timer.start()
        self._tab_changed()
        super().showEvent(ev)

    def hideEvent(self, ev) -> None:
        self.timer.stop()
        self.disarm()
        self.stop_live()
        super().hideEvent(ev)

    def find_devices(self) -> None:
        if self.worker.busy():
            return
        try:
            found = alt.find_devices()
        except Exception:                                # no serial support
            found = []
        items = [(d["name"] + (", by radio" if d["remote"] else ", USB"), d) for d in found]
        items += [("Simulated altimeter", {"port": "sim", "remote": False}),
                  ("Simulated altimeter, by radio", {"port": "sim", "remote": True})]
        if [self.device.itemData(i) for i in range(self.device.count())] != [d for _, d in items]:
            old = self.device.currentData()
            self.device.blockSignals(True)
            self.device.clear()
            for t, d in items:
                self.device.addItem(t, d)
            k = next((i for i, (_, d) in enumerate(items) if d == old and d["port"] != "sim"), 0)
            self.device.setCurrentIndex(k)
            self.device.blockSignals(False)
            self._device_changed()

    def _device_changed(self, *_) -> None:
        d = self.device.currentData() or {}
        self.radio.setVisible(bool(d.get("remote")))
        self._buttons()

    def _port(self, d: dict):
        if d["port"] == "sim":
            self.sim = self.sim or FakeAltimeter()
            return FakePort(self.sim, dongle=d["remote"])
        return altus.open_port(d["port"])

    def run(self, text: str, job, then, raw: bool = False) -> None:
        """Do job(link, stop) in the background, then then(result). raw: only the port."""
        if self.worker.busy():
            if self.live:                                # live values make room
                self.next = lambda: self.run(text, job, then, raw)
                self.stop_live()
            return
        d = self.device.currentData()
        if d is None:
            return
        radio = d["remote"]
        if radio and d["port"] != "sim":
            with self.main.altus.lock:
                up = [r for r in self.main.altus.rockets.values()
                      if r.flying() and time.monotonic() - r.last < 60]
            if up and not self.main.altus.sim:
                self.say("A rocket is in the air: the receiver stays with it.", "bad")
                return
            self.resume = self.main.altus.running and not self.main.altus.sim
            if self.resume:
                self.main.altus.stop()
        how = {"khz": round(self.mhz.value() * 1000), "rate": altus.RATES[self.rate.currentData()],
               "callsign": self.call.text().strip() or "N0CALL"} if radio else None
        self.how = how

        def work(stop):
            port = self._port(d)
            if raw:
                try:
                    return job(port, stop)
                finally:
                    port.close()
            with alt.Link(port, how, stop) as link:
                out = job(link, stop)
                self.how = link.remote
                return out
        self.say(text)
        self.progress.setValue(0)
        self.worker.start(work, then)
        self._buttons()

    def _ended(self) -> None:
        self.worker.thread.join(3)
        self.worker.thread = None
        self.live = False
        if self.resume:
            self.resume = False
            self.main.altus.start()
        self.progress.setValue(0)

    def _done(self, then, out) -> None:
        self._ended()
        then(out)
        self._buttons()
        self._go_on()

    def _failed(self, text: str, cancelled: bool) -> None:
        was_live = self.live
        self._ended()
        self.disarm()
        if not (cancelled and was_live):
            self.say(text, "warn" if cancelled else "bad")
        self._buttons()
        self._go_on()

    def _go_on(self) -> None:
        if self.next:
            fn, self.next = self.next, None
            fn()

    def cancel(self) -> None:
        self.next = None
        self.worker.stop.set()

    def close_all(self) -> None:
        """The window closes."""
        self.cancel()
        self.timer.stop()
        if self.worker.thread is not None:
            self.worker.thread.join(3)

    def say(self, text: str, color: str = "muted") -> None:
        set_text(self.status, text)
        set_style(self.status, f"color:{theme.c(color)}" + (";font-weight:bold" if color != "muted"
                                                          else ""))

    def yes(self, title: str, text: str, ok: str) -> bool:
        b = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Question, title, text, parent=self)
        go = b.addButton(ok, QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        no = b.addButton("Cancel", QtWidgets.QMessageBox.ButtonRole.RejectRole)
        b.setDefaultButton(no)
        b.exec()
        return b.clickedButton() is go

    # ---- what is shown
    def show_config(self) -> None:
        c = self.cfg
        first = c is not None and not self.strip.isVisibleTo(self)
        self.strip.setVisible(c is not None)
        for i in range(3):
            self.tabs.setTabVisible(i, c is not None and (i != 1 or bool(c.pyros)))
        if first:
            self.tabs.setCurrentIndex(0)
        if c is not None:
            self.cells["name"].set(c.product)
            self.cells["serial"].set(str(c.get("serial", "–")))
            self.cells["version"].set(c.version or "–")
            self.cells["flights"].set(str(len(c.flights)))
            self.cells["next"].set(str(c.get("flight", "–")))
            self.form.build(c)
            self.pyro.build(c.pyros or [])
            self.b_cal.setVisible(c.accel is not None)
            self.b_listen.setVisible("radio_frequency" in c.values)
            self._show_igniters({k: "" for k in self._igniter_keys()})
        self._show_flights()
        self._edited()

    def _igniter_keys(self) -> list:
        c = self.cfg
        return (["drogue", "main"] if "ignite_mode" in c.values else []) + [
            str(i) for i in range(len(c.pyros or ()))]

    def _edits(self) -> dict:
        if self.cfg is None:
            return {}
        ed = self.form.edits()
        if self.cfg.pyros and self.pyro.value() != self.cfg.pyros:
            ed["pyros"] = self.pyro.value()
        return ed

    def _edited(self) -> None:
        n = len(self._edits())
        set_text(self.edit_note, f"{n} change{'s' * (n > 1)} not saved in the altimeter" if n else "")
        set_style(self.edit_note, f"color:{theme.c('accent')};font-weight:bold")
        self._buttons()

    def _buttons(self) -> None:
        if not hasattr(self, "savebar"):
            return                                       # still being built
        d = self.device.currentData() or {}
        free = not self.worker.busy() or self.live
        here = free and self.cfg is not None and d == self.source
        n = bool(self._edits())
        self.savebar.setVisible(n)
        for b, on in ((self.b_read, free), (self.device, free), (self.radio, free),
                      (self.b_reboot, here), (self.b_save, here and n), (self.b_undo, n and free),
                      (self.b_cal, here and not n), (self.form, here), (self.pyro, here),
                      (self.b_down, here and self._flight() is not None),
                      (self.b_erase, here and self._flight() is not None),
                      (self.b_scan, free and bool(d.get("remote"))),
                      (self.b_use, free and self.found.currentRow() >= 0),
                      (self.b_arm, here and not self._armed() and
                       self.ign_group.checkedButton() is not None),
                      (self.b_fire, here and self._armed())):
            b.setEnabled(bool(on))
        self.b_cancel.setVisible(self.worker.busy() and not self.live)
        self.b_reboot.setVisible(self.cfg is not None)

    def _tab_changed(self, *_) -> None:
        if self.tabs.currentIndex() == 2 and self.isVisible():
            self.start_live()
        else:
            self.disarm()
            self.stop_live()

    # ---- read, save, restart
    def read(self) -> None:
        if self._edits() and not self.yes("Read again", "Your changes that are not saved will be "
                                          "lost.", "Read again"):
            return
        d = self.device.currentData()
        self.run("Reading…", lambda link, stop: alt.read(link), lambda c: self._got(c, d, True))

    def _got(self, c: alt.Config, d: dict, say: bool = False) -> None:
        self.cfg, self.source = c, d
        if d["remote"]:
            self.mhz.setValue(self.how["khz"] / 1000)
            self.rate.setCurrentIndex(self.how["rate"])
            self.call.setText(self.how["callsign"])
            try:
                prefs.save("altimeter", {"callsign": self.how["callsign"]})
            except OSError:
                pass
        self.show_config()
        if say:
            self.say(f"Read from {c.name()}.", "ok")
        self._tab_changed()

    def undo(self) -> None:
        self.form.reset()
        self.pyro.reset()

    def review(self) -> str:
        """The changes, old and new, as a table."""
        rows = []
        for k, v in self._edits().items():
            if k == "pyros":
                rows += [(igniter_name(str(i)), PyroForm.describe(o), PyroForm.describe(p))
                         for i, (o, p) in enumerate(zip(self.cfg.pyros, v)) if o != p]
            else:
                rows.append((self.form.rows[k][3], self.form.describe(k, self.form._old(k)),
                             self.form.describe(k, v)))
        return "<table cellpadding=5>" + "".join(
            f"<tr><td>{esc(a)}</td><td>{esc(b)}</td><td>→</td><td><b>{esc(c)}</b></td></tr>"
            for a, b, c in rows) + "</table>"

    def save(self) -> None:
        new, old, d = self._edits(), self.cfg, self.device.currentData()
        try:
            alt.check(old, new)
        except alt.AltimeterError as e:
            self.say(str(e), "bad")
            return
        if not self.yes("Save in the altimeter", f"Write this to {esc(old.name())}?"
                        + self.review(), "Save"):
            return

        def then(c):
            self._got(c, d)
            self.say("Saved, and read back from the altimeter to check. Restart it to be sure.", "ok")
        self.run("Saving…", lambda link, stop: alt.save(link, old, new), then)

    def reboot(self) -> None:
        if not self.yes("Restart altimeter", "It starts in flight mode if it stands upright, and in "
                        "idle mode if it lies flat.", "Restart"):
            return

        def then(_):
            self.cfg = self.source = None
            self.show_config()
            self.say("Restarted. Press Read when it is ready.", "ok")
        self.run("Restarting…", lambda link, stop: alt.reboot(link), then)

    def listen(self) -> None:
        c = self.cfg
        baud = next(b for b, v in altus.RATES.items() if v == c.get("telemetry_rate", 0))
        save_telemetry(self.main.altus, c.get("radio_frequency") / 1000, baud)
        self.say(f"The Launch page now listens on {c.get('radio_frequency') / 1000:.3f} MHz, "
                 f"{baud} baud.", "ok")

    def calibrate(self) -> None:
        cfg, d = self.cfg, self.device.currentData()
        up = "antenna" if cfg.product.startswith("Tele") else "beeper"

        def job(link, stop):
            def turn(way):
                return self.worker.ask(lambda w: self.yes(
                    "Calibrate accelerometer", f"Stand the altimeter upright with the {up} pointing "
                    f"straight <b>{w}</b>. Hold it still, then press Measure.", "Measure"), way, stop)

            def accept(a, b):
                return self.worker.ask(lambda x: self.yes(
                    "Calibrate accelerometer", f"Before: {x[0][0]} at +1 g, {x[0][1]} at −1 g.<br>"
                    f"Now: <b>{x[1][0]}</b> at +1 g, <b>{x[1][1]}</b> at −1 g.<br>Save the new "
                    "calibration in the altimeter?", "Save"), (a, b), stop)
            return alt.calibrate(link, cfg, turn, accept)

        def then(c):
            self._got(c, d)
            self.say("New calibration saved.", "ok")
        self.run("Calibrating…", job, then)

    # ---- live values and igniters
    def start_live(self) -> None:
        if self.cfg is None or self.live or self.worker.busy() or \
                self.device.currentData() != self.source:
            return
        cfg = self.cfg

        def job(link, stop):
            while not stop.is_set():
                out = alt.idle_values(link, cfg), alt.igniters(link, cfg)
                self.worker.call(self._show_live, out)
                stop.wait(1.0)
            raise alt.Cancelled("")
        self.run("Showing live values.", job, lambda _: None)
        self.live = self.worker.busy()
        self._buttons()

    def stop_live(self) -> None:
        if self.live:
            self.worker.stop.set()

    def _show_live(self, out) -> None:
        v, ign = out
        c = self.cards
        b = v.get("battery")
        c["battery"].set_values("–" if b is None else f"{b:.2f}", "V", "" if b is None else
                                "LOW, charge it" if b < altus.BATTERY_LOW else "", b is not None)
        t = v.get("temp_c")
        c["temp_c"].set_values("–" if t is None else units.number(t, "°C", 1), units.name("°C"), "",
                               t is not None)
        p = v.get("pa")
        c["pa"].set_values("–" if p is None else f"{p / 100:.1f}", "hPa", "" if p is None else
                           f"about {units.text(v['asl_m'], 'm', 0)} above sea level", p is not None)
        fix = v.get("fix")
        c["gps"].set_values(str(v["sats"]) if "sats" in v else "–", "satellites" if "sats" in v
                            else "", f"{v['lat']:.5f}, {v['lon']:.5f}" if fix else
                            "no position" if "sats" in v else "", bool(fix))
        self._show_igniters(ign)

    def _show_igniters(self, ign: dict) -> None:
        if list(ign) != list(self.ign_rows):
            for r, s in self.ign_rows.values():
                self.ign_group.removeButton(r)
                for w in (r, s):
                    w.hide()
                    w.deleteLater()
            self.ign_rows = {}
            for i, k in enumerate(ign):
                r, s = QtWidgets.QRadioButton(igniter_name(k)), label("", "", False)
                r.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
                self.ign_group.addButton(r)
                self.ign_grid.addWidget(r, i // 2, i % 2 * 2)
                self.ign_grid.addWidget(s, i // 2, i % 2 * 2 + 1)
                self.ign_rows[k] = r, s
        for k, x in ign.items():
            s = self.ign_rows[k][1]
            set_text(s, {"ready": "● Ready", "open": "● Open: nothing connected", "active": "● Firing",
                         "": ""}.get(x, "● Unknown"))
            set_style(s, f"color:{theme.c({'ready': 'ok', 'active': 'bad'}.get(x, 'muted'))}")

    def _armed(self) -> bool:
        return time.monotonic() < self.armed_until

    def _chosen(self) -> str | None:
        return next((k for k, (r, _) in self.ign_rows.items() if r.isChecked()), None)

    def arm(self) -> None:
        if self.main.busy():                             # one thing that can fire at a time
            self.say("The stand is busy: finish or disarm it first.", "bad")
            return
        if self._chosen() is not None:
            self.armed_until = time.monotonic() + ARM_S
            self.arm_timer.start()
            self._arm_tick()

    def disarm(self) -> None:
        self.armed_until = 0.0
        self.arm_timer.stop()
        set_text(self.arm_note, "")
        self._buttons()

    def _arm_tick(self) -> None:
        if not self._armed() or self.main.busy():
            self.disarm()
            return
        set_text(self.arm_note, f"{igniter_name(self._chosen())} igniter armed for "
                                f"{self.armed_until - time.monotonic():.0f} s")
        set_style(self.arm_note, f"color:{theme.c('bad')};font-weight:bold")
        self._buttons()

    def fire(self) -> None:
        k, until = self._chosen(), self.armed_until
        if not self._armed() or k is None or self.main.busy():
            return
        self.disarm()
        cfg = self.cfg

        def job(link, stop):
            if time.monotonic() > until + 1 or stop.is_set():      # never later than it was meant
                raise alt.AltimeterError("Too late: nothing was fired. Arm it again.")
            alt.fire(link, k)
            time.sleep(1)
            return alt.igniters(link, cfg)

        def then(ign):
            self._show_igniters(ign)
            self.say(f"{igniter_name(k)}: fire command sent. It now reads "
                     f"{ign.get(k, 'unknown')}.", "ok")
            QtCore.QTimer.singleShot(2500, self._tab_changed)
        self.run(f"Firing {igniter_name(k)}…", job, then)

    # ---- flights
    def _folder(self) -> Path:
        return Path(self.main.cfg["station"]["data_dir"])

    def _flight(self):
        i = self.table.currentRow()
        return self.cfg.flights[i] if self.cfg and 0 <= i < len(self.cfg.flights) else None

    def _show_flights(self) -> None:
        fl = self.cfg.flights if self.cfg else []
        self.table.setRowCount(len(fl))
        for i, (n, a, b) in enumerate(fl):
            have = (self.cfg.get("serial"), n) in self.saved_flights or \
                (self._folder() / f"onboard_{self.cfg.get('serial', 0)}_flight{abs(n)}.eeprom").exists()
            for j, t in enumerate((f"{abs(n)}" + (" (damaged)" if n < 0 else ""),
                                   f"{(b - a) // 4} kB", "yes" if have else "no")):
                self.table.setItem(i, j, QtWidgets.QTableWidgetItem(t))
        if fl:
            self.table.selectRow(len(fl) - 1)

    def download(self) -> None:
        n, a, b = self._flight()
        cfg, folder = self.cfg, self._folder()

        def show(x):
            self.progress.setValue(round(1000 * x[0] / max(1, x[1])))

        def job(link, stop):
            data = alt.download(link, a, b, lambda i, m: self.worker.call(show, (i, m)))
            return alt.save_flight(folder, cfg, n, data)

        def then(f):
            self.saved_flights.add((cfg.get("serial"), n))
            row = self.table.currentRow()
            self._show_flights()
            self.table.selectRow(row)
            bad = f", {f['bad']} damaged records left out" if f["bad"] else ""
            self.say(f"Saved as {f['path'].name}{bad}. {f['note']}", "warn" if f["bad"] or f["note"]
                     else "ok")
            self.show_flight(f"{cfg.name()}, flight {abs(n)}", f["rows"])
        self.run(f"Downloading flight {abs(n)}…", job, then)

    def erase(self) -> None:
        n = self._flight()[0]
        have = self.table.item(self.table.currentRow(), 2).text() == "yes"
        d, cfg = self.device.currentData(), self.cfg
        if not self.yes("Erase flight", f"Erase flight {abs(n)} from the altimeter? This can't be "
                        "undone." + ("" if have else "<br><b>It is not on this computer: download "
                                     "it first if you want to keep it.</b>"), "Erase"):
            return

        def job(link, stop):
            now = alt.read(link)
            if now.get("serial") != cfg.get("serial") or now.product != cfg.product:
                raise alt.AltimeterError("Another altimeter is connected now. Nothing was erased.")
            alt.erase(link, n)
            return alt.read(link)

        def then(c):
            self._got(c, d)
            self.say(f"Flight {abs(n)} erased.", "ok")
        self.run("Erasing…", job, then)

    def open_file(self) -> None:
        p, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Open flight", str(self._folder()),
                                                     "Altus Metrum flights (*.eeprom *.telem)")
        if p:
            self.load(p)

    def load(self, path: str) -> None:
        try:
            if path.endswith(".telem"):
                rows = telem_rows(path)
            else:
                rows, bad = alt.decode(*alt.open_eeprom(path))
        except (alt.AltimeterError, OSError) as e:
            self.say(str(e), "bad")
            return
        self.show_flight(Path(path).name, rows)
        self.tabs.setCurrentIndex(3)

    def show_flight(self, title: str, rows: list) -> None:
        self.rows, self.f_name = rows, title
        set_text(self.f_title, title if rows else f"{title}: nothing to show")
        self.draw_flight()

    def draw_flight(self) -> None:
        self.graph.setBackground(theme.c("bg"))
        for side in ("left", "bottom"):
            self.graph.getAxis(side).setPen(theme.c("line"))
            self.graph.getAxis(side).setTextPen(theme.c("text"))
        self.graph.setLabel("left", f"Height [{units.name('m')}]")
        t = np.array([r["t"] for r in self.rows], float)
        h = np.array([r["height"] for r in self.rows], float)
        self.curve.setData(t, units.value(h, "m"))
        c = self.f_cards
        if not len(t):
            for x in c.values():
                x.set_values("–", "", "", False)
            return
        i = int(h.argmax())
        c["height"].set_values(units.number(h[i], "m", 0), units.name("m"), f"at {t[i]:.1f} s", True)
        v = speeds(self.rows, t, h)
        c["speed"].set_values(units.number(v.max(), "m/s", 0), units.name("m/s"),
                              "" if "speed" in self.rows[0] else "from the air pressure", True)
        a = [r["accel"] for r in self.rows if r.get("accel") is not None]
        c["accel"].set_values(f"{max(a) / alt.GRAVITY:.1f}" if a else "–", "g" if a else "", "",
                              bool(a))
        c["time"].set_values(f"{t[-1]:.0f}", "s", "", True)

    # ---- searching
    def scan(self) -> None:
        self.hits = {}
        self.found.setRowCount(0)
        total = len(BANDS) * len(altus.RATES)
        n = [0]

        def show(_):
            self.found.setRowCount(len(self.hits))
            for i, ((f, b, s), d) in enumerate(self.hits.items()):
                for j, t in enumerate((f"{f:.3f} MHz", f"{b} baud", str(s), d.get("callsign", ""),
                                       f"{d['rssi']:.0f} dBm")):
                    self.found.setItem(i, j, QtWidgets.QTableWidgetItem(t))

        def heard(f, b, d):
            old = self.hits.get((f, b, d["serial"]), {})
            self.hits[f, b, d["serial"]] = {**old, **{k: d[k] for k in ("rssi", "callsign")
                                                      if k in d}}
            self.worker.call(show)

        def step(text):
            n[0] += 1
            self.worker.call(lambda x: (self.say(f"Listening on {x[0]}…"),
                                        self.progress.setValue(x[1])), (text, n[0] * 1000 // total))

        def then(_):
            self.say(f"Found {len(self.hits)} signal{'s' * (len(self.hits) != 1)}. A strong one can "
                     "also show on the channel beside it: use the strongest." if self.hits else
                     "Nothing heard. Is the altimeter on, and its telemetry too?",
                     "ok" if self.hits else "warn")
        self.run("Searching…", lambda port, stop: alt.scan(
            port, BANDS, list(altus.RATES), heard, stop, step, dwell=1.4), then, raw=True)

    def use_found(self) -> None:
        f, b, _ = list(self.hits)[self.found.currentRow()]
        call = self.hits[list(self.hits)[self.found.currentRow()]].get("callsign")
        self.mhz.setValue(f)
        self.rate.setCurrentIndex(self.rate.findData(b))
        if call:
            self.call.setText(call)
        save_telemetry(self.main.altus, round(f, 3), b)
        self.say(f"The Launch page and this page now use {f:.3f} MHz, {b} baud.", "ok")

    def look_changed(self) -> None:
        """Other colours or units."""
        self.draw_flight()
        self.form._changed() if self.cfg else None


def esc(x) -> str:
    return str(x).replace("&", "&amp;").replace("<", "&lt;")


def speeds(rows: list, t: np.ndarray, h: np.ndarray) -> np.ndarray:
    """Up, m/s: as sent, or from the height, smoothed over a second."""
    if "speed" in rows[0]:
        return np.array([r["speed"] for r in rows], float)
    keep = np.concatenate(([True], np.diff(t) > 0))
    t, h = t[keep], h[keep]
    if len(t) < 3 or t[-1] - t[0] < 1:
        return np.zeros(1)
    g = np.arange(t[0], t[-1], 0.1)
    y = np.interp(g, t, h)
    return (y[10:] - y[:-10]) / 1.0 if len(y) > 10 else np.zeros(1)


def telem_rows(path: str) -> list:
    """The heights of the first rocket in a file of received lines."""
    r, rows = None, []
    with open(path, encoding="ascii", errors="replace") as f:
        for line in f:
            d = altus.parse_line(line.strip())
            if d is None or (r is not None and d["serial"] != r.serial):
                continue
            r = r or altus.Rocket(d["serial"])
            r.update(d, 0.0)
            if "state" in d:
                rows.append({"t": r.clock, "height": d["height"], "speed": d["speed"],
                             "accel": d["accel"]})
    if not rows:
        raise alt.AltimeterError(f"{Path(path).name} holds no flight")
    zero = r.boost or 0.0
    return [{**x, "t": x["t"] - zero} for x in rows]

