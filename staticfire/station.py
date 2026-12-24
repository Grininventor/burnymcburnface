"""Ground station GUI: the firing / live page and the analysis page. The window around
them is in app.py.

    python -m staticfire.station --config config.toml
"""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np
from PyQt6 import QtCore, QtGui, QtWidgets

from .analysis import analyze_meta, mean_throat_mm, summary_rows, write_report
from .config import MAX_POST_BURN_S
from .calibration_page import CalibrationTab
from .dashboard import (KINDS, HeaderCell, LinkMonitor, LiveGraph, TestCard, ValueCard, WeatherPanel,
                        caption,
                        kind_of, panel, sensor_problem, set_style, set_text, show_clock,
                        show_number)
from .inputs_box import InputsBox
from .protocol import NO_DAQ
from .update_box import UpdateBox
from .plotview import BurnRateView, CombinedView, ThrustView
from .runfile import export_csv, load_run, update_meta
from .station_client import CommandError, StationClient
from .summary import write_summary
from .testinfo import TestInfoForm, spin
from . import altus, inputs, prefs, theme, units
from .flight_view import FlightView
from .voice import CountdownCaller
from .t7clock import zone_min
from .weather import air_text, wind_text
from .sitemap import SiteMap
from .weather_page import WeatherView, WindStrip, current

STATE_COLORS = {
    "SAFE": "#1e8449", "ARMED": "#d68910", "COUNTDOWN": "#ba4a00",
    "FIRING": "#c0392b", "POSTFIRE": "#7d3c98", "NO LINK": "#566573",
    "WAITING": "#ba4a00",
}


class Bridge(QtCore.QObject):
    """Moves client callbacks (radio thread) onto the Qt thread."""
    status = QtCore.pyqtSignal(dict)
    telem = QtCore.pyqtSignal(object, object)
    event = QtCore.pyqtSignal(dict)
    result = QtCore.pyqtSignal(str, object, object)     # tag, value, error
    progress = QtCore.pyqtSignal(int, int)
    fired = QtCore.pyqtSignal(dict, object)             # weather at the firing, its file


def big_button(text: str, color: str, height: int = 48) -> QtWidgets.QPushButton:
    b = QtWidgets.QPushButton(text)
    b.setMinimumHeight(height)
    style_button(b, color)
    return b


def style_button(b: QtWidgets.QPushButton, color: str, disabled_color: str = "",
                 border: str = "none") -> None:
    """Restyle only when the colour changes (setStyleSheet is expensive)."""
    text = "#eee" if disabled_color else theme.c("muted")
    disabled_color = disabled_color or theme.c("hover")
    key = (color, disabled_color, text, border)
    if getattr(b, "_style_key", None) == key:
        return
    b._style_key = key
    b.setStyleSheet(
        f"QPushButton{{background:{color};color:white;font-weight:bold;font-size:15px;"
        f"border:{border};border-radius:6px}} "
        f"QPushButton:disabled{{background:{disabled_color};color:{text}}}")


# =================================================================== firing and live data

class FiringPage(QtWidgets.QWidget):
    """Status, firing panel and live graphs. set_purpose() turns it into
    the Ignition or the Launch page: same firing panel, no test data is recorded."""

    def __init__(self, cfg: dict, client: StationClient, bridge: Bridge, main):
        super().__init__()
        self.purpose = "record"            # or "ignition", "launch"
        self.record = True
        self.fired_at: float | None = None
        self.t0: float | None = None           # ignition, on this computer's clock
        self.t_end: float | None = None        # the test clock stopped here
        self.cfg, self.cl, self.br, self.main = cfg, client, bridge, main
        self.chans = cfg["channels"]
        self.plot_idx = [i for i, c in enumerate(self.chans) if c.get("plot", True)]
        n = int(cfg["telemetry"]["rate_hz"] * cfg["station"]["plot_window_s"])
        self.buf_t = deque(maxlen=n)
        self.buf = [deque(maxlen=n) for _ in self.chans]
        self.state = "NO LINK"
        self.downloading = False
        self._pending: dict[str, int] = {}

        self.peaks = np.full(len(self.chans), np.nan)     # since the graphs or a test started
        self.zero_check: set = set()      # channels whose zero was far off at the last tare
        # left: state, controls and log, the same on every tab, so ABORT is always there.
        # right: status strip, then the tabs
        root = QtWidgets.QHBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(12)
        left_w = QtWidgets.QWidget()
        left_w.setFixedWidth(340)
        bottom = QtWidgets.QVBoxLayout(left_w)
        bottom.setContentsMargins(0, 0, 0, 0)
        root.addWidget(left_w)

        # ---- status
        self.state_lbl = QtWidgets.QLabel("NO LINK")
        self.state_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.state_lbl.setFixedHeight(84)
        bottom.addWidget(self.state_lbl)
        self.strip = panel()
        sh = QtWidgets.QHBoxLayout(self.strip)
        sh.setContentsMargins(2, 0, 2, 0)
        sh.setSpacing(0)
        self.link_name = "T7" if main.kind == "daq" else "Radio"
        self.cells = {}
        for key, text in (("test", "Test"), ("link", self.link_name), ("cont", "Igniter"),
                          ("sw", "Arm switch"), ("ign", "Fire output"), ("rec", "Recording"), ("run", "Last run")):
            self.cells[key] = cell = HeaderCell(text)
            sh.addWidget(cell, 1)

        # ---- test info: static fire or BATES characterisation burn
        setup = QtWidgets.QWidget()
        sc = QtWidgets.QHBoxLayout(setup)
        sc.setContentsMargins(0, 8, 0, 0)
        sc.setSpacing(16)
        left, side = QtWidgets.QVBoxLayout(), QtWidgets.QVBoxLayout()
        sc.addLayout(left, 1)
        sc.addLayout(side, 1)
        self.info = TestInfoForm(require_choice=True)
        left.addWidget(self.info)
        left.addStretch(1)

        # ---- sensor selection (channels with more than one sensor in [sensors])
        self.sensor_boxes: dict[str, QtWidgets.QComboBox] = {}
        self.sensor_box = None
        self.inputs_box = None
        self.inputs_seen: list | None = None           # the stand's, already followed
        if inputs.supported(cfg):
            self.inputs_box = InputsBox(cfg)
            self.inputs_box.chosen.connect(self.set_inputs)
            side.addWidget(self.inputs_box)
        multi = [c for c in self.chans if len(c.get("sensors", [])) > 1 and not
                 (self.inputs_box and c["physical"].upper() in inputs.AINS)]
        if multi:
            sbx = self.sensor_box = QtWidgets.QGroupBox("Sensors fitted (sets the calibration)")
            sf = QtWidgets.QFormLayout(sbx)
            for c in multi:
                cb = QtWidgets.QComboBox()
                cb.addItems(c["sensors"])
                cb.setCurrentText(c["sensor"])
                cb.currentTextChanged.connect(
                    lambda name, ch=c["name"]: self.set_sensor(ch, name))
                sf.addRow(c["name"], cb)
                self.sensor_boxes[c["name"]] = cb
            side.addWidget(sbx)

        # ---- controls
        self.b_tare = QtWidgets.QPushButton("Tare sensors")
        bottom.addWidget(self.b_tare)
        self.b_rec = big_button("● START RECORDING", "#2a4170", 52)
        bottom.addWidget(self.b_rec)

        sbox = QtWidgets.QGroupBox("Firing")
        self.sbox = sbox
        sl = QtWidgets.QVBoxLayout(sbox)
        self.cd_row = QtWidgets.QWidget()
        cl_ = QtWidgets.QHBoxLayout(self.cd_row)
        cl_.setContentsMargins(0, 0, 0, 0)
        cl_.addWidget(QtWidgets.QLabel("Countdown:"))
        self.cd_buttons = {}
        for n in cfg["safety"]["countdown_options"]:
            b = QtWidgets.QRadioButton(f"{n:g} s")
            b.setChecked(n == cfg["safety"]["countdown_s"])
            b.toggled.connect(lambda _: self.update_fire_button())
            cl_.addWidget(b)
            self.cd_buttons[n] = b
        self.b_instant = QtWidgets.QRadioButton("Instant")     # ignition only
        self.b_instant.setToolTip("No countdown: FIRE switches the igniter on at once")
        self.b_instant.toggled.connect(lambda _: self.update_fire_button())
        self.b_instant.hide()
        cl_.addWidget(self.b_instant)
        self.cd_buttons[0] = self.b_instant
        cl_.addStretch(1)
        sl.addWidget(self.cd_row)
        self.hold_row = QtWidgets.QWidget()
        hl = QtWidgets.QHBoxLayout(self.hold_row)
        hl.setContentsMargins(0, 0, 0, 0)
        self.b_hold = QtWidgets.QRadioButton("Hold SHIFT")
        self.b_hold.setToolTip("Keep SHIFT held until ignition. Letting go aborts, and so does "
                               "a radio dropout of about half a second")
        self.b_free = QtWidgets.QRadioButton("Hands free (Esc aborts)")
        self.b_free.setToolTip("SHIFT is only needed to start the countdown. Esc aborts, also "
                               "from a big button that acts as the Esc key")
        self.b_hold.setChecked(True)
        self.b_hold.toggled.connect(lambda _: self.update_fire_button())
        hl.addWidget(self.b_hold)
        hl.addWidget(self.b_free)
        hl.addStretch(1)
        sl.addWidget(self.hold_row)
        self.pb_row = QtWidgets.QWidget()
        pl = QtWidgets.QHBoxLayout(self.pb_row)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.addWidget(QtWidgets.QLabel("Record after burnout:"))
        self.post_burn = QtWidgets.QSpinBox()
        self.post_burn.setRange(0, MAX_POST_BURN_S)
        self.post_burn.setSuffix(" s")
        self.post_burn.setValue(round(cfg["recording"]["post_burn_s"]))
        self.post_burn.setToolTip("Longer catches late relights, and the casing temperature "
                                  "peak if you use thermocouples (try 60 s or more)")
        pl.addWidget(self.post_burn)
        pl.addStretch(1)
        self.pb_row.setVisible(not cfg["recording"]["until_stop"])    # there, STOP ends it
        sl.addWidget(self.pb_row)
        row = QtWidgets.QHBoxLayout()
        self.b_arm = big_button("ARM", "#d68910")
        self.b_fire = big_button("FIRE", "#c0392b")
        # FIRE only works while SHIFT is held, by mouse or with SHIFT + Space (see
        # eventFilter). No keyboard focus: a plain space or enter can't trigger it
        self.b_fire.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        row.addWidget(self.b_arm)
        row.addWidget(self.b_fire)
        sl.addLayout(row)
        self.b_abort = big_button("ABORT / DISARM   [Esc]", "#0b1220", 64)
        style_button(self.b_abort, "#0b1220", border="2px solid #9ba9c2")
        sl.addWidget(self.b_abort)
        self.ext_note = QtWidgets.QLabel()
        self.ext_note.setWordWrap(True)
        self.ext_note.hide()
        sl.addWidget(self.ext_note)
        self.mode = None
        bottom.addWidget(sbox)

        self.log = QtWidgets.QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(500)
        self.log.setFixedHeight(96)
        self.clock_said, self.clock_tries = False, 0
        self.log_title = caption("Event log")
        bottom.addWidget(self.log_title)
        bottom.addWidget(self.log)
        self.problem = QtWidgets.QLabel()    # with the log hidden: what went wrong, for a while
        self.problem.setWordWrap(True)
        self.problem.hide()
        self.problem_timer = QtCore.QTimer(self, singleShot=True, interval=20000,
                                           timeout=self.problem.hide)
        bottom.addWidget(self.problem)
        self.monitor = LinkMonitor("T7 link" if self.link_name == "T7" else "Radio link")
        bottom.addSpacing(4)
        bottom.addWidget(self.monitor)
        self.weather = WeatherPanel()
        bottom.addSpacing(4)
        bottom.addWidget(self.weather)
        bottom.addStretch(1)

        # ---- right: status strip, then the tabs, or the big panel for ignition only
        right = QtWidgets.QVBoxLayout()
        root.addLayout(right, 1)
        right.addWidget(self.strip)
        self.freeze_bar = QtWidgets.QWidget()
        self.freeze_bar.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground, True)
        fb = QtWidgets.QHBoxLayout(self.freeze_bar)
        fb.setContentsMargins(8, 4, 8, 4)
        self.freeze_bar.setObjectName("freeze")
        self.freeze_lbl = QtWidgets.QLabel()
        self.b_live = QtWidgets.QPushButton("▶ Back to live view")
        fb.addWidget(self.freeze_lbl, 1)
        fb.addWidget(self.b_live)
        self.freeze_bar.hide()
        right.addWidget(self.freeze_bar)
        self.right = QtWidgets.QStackedWidget()
        right.addWidget(self.right, 1)
        self.tabs = QtWidgets.QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.tabBar().setDrawBase(False)
        self.tabs.tabBar().setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.right.addWidget(self.tabs)
        self.right.addWidget(self._ignition_panel())
        self.right.addWidget(self._launch_panel())
        self.b_reset = QtWidgets.QPushButton("↺ Reset graphs")
        self.b_reset.setToolTip("Clear the live graphs and peaks and restart their time at 0.\n"
                                "Recordings are not affected")
        self.b_reset.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.tabs.setCornerWidget(self.b_reset)

        self.graphs: list[LiveGraph] = []
        self.tab_graph: dict = {}         # tab page -> its graph
        self.value_cards: list[ValueCard] = []
        self.tabs.addTab(self._dashboard(), "Dashboard")
        for kind, title in KINDS.items():
            idx = [i for i in self.plot_idx if kind_of(self.chans[i]) == kind]
            if idx:
                self.tabs.addTab(self._measurement(idx), title)
        self.graph_all = LiveGraph(self.chans, self.plot_idx)
        self._add_graph(self.graph_all, self.graph_all)
        self.tabs.addTab(self.graph_all, "All graphs")
        self.setup_tab = scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        scroll.setWidget(setup)
        self.tabs.addTab(scroll, "Test setup and runs")
        self.calib = CalibrationTab(cfg, client)
        if self.calib.channels:
            self.tabs.addTab(self.calib, "Calibration")
        self.tabs.currentChanged.connect(self.tab_changed)

        rbox = QtWidgets.QGroupBox("Runs on the stand computer")
        rl = QtWidgets.QGridLayout(rbox)
        self.runs = QtWidgets.QComboBox()
        self.b_refresh = QtWidgets.QPushButton("Refresh")
        self.b_dl = QtWidgets.QPushButton("Download and save here")
        self.chk_auto = QtWidgets.QCheckBox("Download and analyse after each test")
        self.chk_auto.setChecked(True)
        self.prog = QtWidgets.QProgressBar()
        rl.addWidget(self.runs, 0, 0)
        rl.addWidget(self.b_refresh, 0, 1)
        rl.addWidget(self.b_dl, 1, 0)
        rl.addWidget(self.prog, 1, 1)
        rl.addWidget(self.chk_auto, 2, 0, 1, 2)
        rl.setColumnStretch(0, 1)
        side.addWidget(rbox)
        self.update_box = None
        if main.kind != "daq":                 # a T7 here: the stand program is this app's own
            self.update_box = UpdateBox(client)
            self.update_box.told.connect(self.say)
            side.addWidget(self.update_box)
        side.addStretch(1)

        # ---- wiring
        self.b_tare.clicked.connect(lambda: (self.go_live(), self.run_cmd(
            "tare", lambda: self.cl.command("tare"))))
        self.b_rec.clicked.connect(self.toggle_rec)
        self.b_live.clicked.connect(self.go_live)
        self.b_reset.clicked.connect(self.reset_graphs)
        self.b_arm.clicked.connect(self.arm_clicked)
        self.b_fire.clicked.connect(self.do_fire)
        self.b_abort.clicked.connect(self.do_abort)
        self.b_refresh.clicked.connect(self.refresh_runs)
        self.b_dl.clicked.connect(lambda: self.download(self.runs.currentText()))

        self.br.status.connect(self.on_status)
        self.br.telem.connect(self.on_telem)
        self.br.event.connect(self.on_event)
        self.br.fired.connect(self.on_fired)
        self.br.result.connect(self.on_result)
        self.br.progress.connect(self.on_progress)

        self.voice = main.voice
        self.caller = CountdownCaller(int(max(self.cd_buttons)), self.voice.lead)
        self.last_link = None
        self._shift = False
        QtWidgets.QApplication.instance().installEventFilter(self)
        self.last_state = None
        self.plot_dirty = False
        # telemetry of the current recording, shown whole when the test ends
        self.collecting = False
        self.rec_t: list = []
        self.rec_d: list = []
        self.shown_from: float | None = None
        self.burnt = False
        self.frozen_at: float | None = None
        self.run_shown: tuple | None = None    # (t, values) of the finished run on screen
        self.t_zero = 0.0                 # stand time shown as 0 on the graphs
        self.zero_next = False            # the next sample received becomes 0

        self.timer = QtCore.QTimer(self, interval=150, timeout=self.refresh)       # labels
        self.timer.start()
        self.plot_timer = QtCore.QTimer(self, interval=50, timeout=self.update_plots)
        self.plot_timer.start()
        self.clock_timer = QtCore.QTimer(self, interval=100, timeout=self.update_clock)
        self.clock_timer.start()
        self.voice_timer = QtCore.QTimer(self, interval=10, timeout=self.voice_tick)
        self.voice_timer.setTimerType(QtCore.Qt.TimerType.PreciseTimer)
        self.refresh()

    def _add_graph(self, page, graph: LiveGraph) -> None:
        self.graphs.append(graph)
        self.tab_graph[page] = graph

    def _dashboard(self) -> QtWidgets.QWidget:
        page = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(page)
        lay.setContentsMargins(0, 10, 0, 0)
        lay.setSpacing(12)
        cards = QtWidgets.QHBoxLayout()
        cards.setSpacing(8)
        for kind in ("thrust", "pressure", "temperature"):
            idx = [i for i in self.plot_idx if kind_of(self.chans[i]) == kind]
            if idx:
                card = ValueCard(KINDS[kind], self.chans, idx)
                self.value_cards.append(card)
                cards.addWidget(card, 1)
        self.impulse_card, self.clock_card = TestCard("Impulse"), TestCard("Test clock")
        self.impulse_card.setToolTip("Thrust added up at the stand from ignition to burnout.\n"
                                     "The analysis gives the exact value")
        cards.addWidget(self.impulse_card, 1)
        cards.addWidget(self.clock_card, 1)
        lay.addLayout(cards)
        g = LiveGraph(self.chans, self.plot_idx, overview=True)
        g.setMinimumHeight(140)
        self._add_graph(page, g)
        lay.addWidget(g, 1)
        return page

    def _measurement(self, idx: list[int]) -> QtWidgets.QWidget:
        """The tab of one kind of measurement: every channel's value above their graphs."""
        page = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(page)
        lay.setContentsMargins(0, 10, 0, 0)
        lay.setSpacing(12)
        cards = QtWidgets.QGridLayout()
        cards.setSpacing(12)
        for k, i in enumerate(idx):
            card = ValueCard(self.chans[i]["name"], self.chans, [i], big=len(idx) < 3)
            self.value_cards.append(card)
            cards.addWidget(card, k // 3, k % 3)
        lay.addLayout(cards)
        g = LiveGraph(self.chans, idx)
        self._add_graph(page, g)
        lay.addWidget(g, 1)
        return page

    def tab_changed(self, *_) -> None:
        """Only the graph on screen is drawn, so a tab catches up when it is opened."""
        self.plot_dirty = True
        self.update_plots()

    def show_setup(self) -> None:
        self.tabs.setCurrentWidget(self.setup_tab)

    def _ignition_panel(self) -> QtWidgets.QWidget:
        """Shown instead of the graphs for ignition only: readable from a distance."""
        w = QtWidgets.QFrame()
        w.setObjectName("card")
        lay = QtWidgets.QVBoxLayout(w)
        center = QtCore.Qt.AlignmentFlag.AlignCenter
        self.big = QtWidgets.QLabel()
        self.big_sub = QtWidgets.QLabel()
        self.big_note = QtWidgets.QLabel("Ignition only: no test data is recorded.")
        self.big_note.setObjectName("muted")
        lay.addStretch(3)
        for x in (self.big, self.big_sub):
            x.setAlignment(center)
            x.setWordWrap(True)
            lay.addWidget(x)
        lay.addStretch(3)
        self.wind = WindStrip()
        lay.addWidget(self.wind)
        self.big_note.setAlignment(center)
        lay.addWidget(self.big_note)
        return w

    def _launch_panel(self) -> QtWidgets.QWidget:
        """Launch control: the clock above the weather and location of the pad."""
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        lay.setContentsMargins(0, 10, 0, 0)
        lay.setSpacing(12)
        top = QtWidgets.QFrame()
        top.setObjectName("card")
        tl = QtWidgets.QVBoxLayout(top)
        tl.setContentsMargins(16, 8, 16, 12)
        self.clock, self.clock_sub = QtWidgets.QLabel(), QtWidgets.QLabel()
        tl.addStretch(1)
        for x in (self.clock, self.clock_sub):
            x.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
            x.setWordWrap(True)
            tl.addWidget(x)
        tl.addStretch(1)
        top.setMinimumHeight(190)
        row = QtWidgets.QHBoxLayout()
        row.setSpacing(12)
        row.addWidget(top, 3)
        self.map = SiteMap()
        row.addWidget(self.map, 2)
        lay.addLayout(row, 1)
        self.pad = WeatherView(graphs=False)
        lay.addWidget(self.pad)
        self.rocket_line = QtWidgets.QLabel()
        self.rocket_line.setWordWrap(True)
        lay.insertWidget(0, self.rocket_line)
        self.altus = getattr(self.main, "altus", None) or altus.Telemetry(
            self.cfg["station"]["data_dir"])
        self.flight = FlightView(self.altus)
        self.followed_flight = None            # the flight whose lift-off opened the tab
        self.launch_tabs = QtWidgets.QTabWidget()
        self.launch_tabs.setDocumentMode(True)
        self.launch_tabs.tabBar().setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.launch_tabs.addTab(w, "Pad")
        self.launch_tabs.addTab(self.flight, "Flight")
        return self.launch_tabs

    def update_rocket(self) -> None:
        """The rocket's telemetry. Shown only: it never changes what can be armed or fired."""
        text, col = self.flight.line()
        self.rocket_line.setVisible(bool(text))
        set_text(self.rocket_line, text)
        set_style(self.rocket_line, f"color:{theme.c(col)};font-weight:bold")
        with self.altus.lock:
            r = self.flight.rocket()
            lift = (r.serial, r.boost) if r is not None and r.flying() else None
        if lift is not None and lift != self.followed_flight:
            self.followed_flight = lift
            self.launch_tabs.setCurrentWidget(self.flight)
        if self.flight.isVisible():
            self.flight.refresh()

    def set_purpose(self, purpose: str) -> None:
        """"record", or without recording: "ignition" or "launch"."""
        if purpose == self.purpose:
            return
        self.purpose = purpose
        if purpose == "launch" and not self.altus.running:
            self.altus.start()                 # listens until the app is closed
        self.record = on = purpose == "record"
        self.b_instant.setVisible(not on)
        self.cd_buttons[self.cfg["safety"]["countdown_s"]].setChecked(True)   # never instant
        self.right.setCurrentIndex(("record", "ignition", "launch").index(purpose))
        self.b_tare.setVisible(on)
        self.freeze_bar.setVisible(on and self.frozen_at is not None)
        self.apply_mode(self.mode or "internal", say=False)
        self.refresh()

    def shut_down(self) -> None:
        """Before the page is thrown away."""
        for t in (self.timer, self.plot_timer, self.voice_timer, self.clock_timer):
            t.stop()
        QtWidgets.QApplication.instance().removeEventFilter(self)

    # ------------------------------------------------------------ test clock
    def set_t0(self) -> None:
        """Ignition, just now. After a countdown here its own zero is more exact than the
        arrival of the message."""
        now = time.monotonic()
        rem = self.caller.remaining(now) if self.mode != "external" else None
        self.t0 = now + rem if rem is not None and abs(rem) < 2 else now
        self.t_end = None

    def test_time(self) -> float | None:
        """Seconds since ignition, or minus those left. Holds after the test."""
        now = time.monotonic()
        if self.state == "COUNTDOWN" and self.t0 is None:
            rem = self.caller.remaining(now)
            return None if rem is None else -max(0.0, rem)
        if self.t0 is not None:
            return max(0.0, (self.t_end or now) - self.t0)
        return None if self.mode == "external" else -self.countdown_choice()

    def update_clock(self) -> None:
        if not self.clock_card.isVisible():
            return
        t, imp = self.test_time(), self.cl.status.get("imp")
        self.clock_card.set_values(show_clock(t), "s" if t is not None else "",
                                   "since ignition" if self.t0 is not None else "to ignition",
                                   self.state == "COUNTDOWN" or self.t0 is not None)
        self.impulse_card.set_values(show_number(imp, "N·s") if imp is not None else "–",
                                     units.name("N·s"), "since ignition", imp is not None)

    def set_graph_colours(self, white: bool) -> None:
        for g in self.graphs:
            g.set_white(white)

    def units_changed(self) -> None:
        if self.calib.channels:
            self.calib.units_changed()
        if self.inputs_box:
            self.inputs_box.units_changed()
        for g in self.graphs:
            g.units_changed()
        self.plot_dirty = True
        self.update_plots()
        self.refresh()

    def on_progress(self, a: int, b: int) -> None:
        self.prog.setMaximum(b)
        self.prog.setValue(a)

    def meta(self) -> dict:
        return self.info.get_meta()

    def say(self, text: str, problem: bool = False) -> None:
        self.log.appendPlainText(time.strftime("%H:%M:%S ") + text)
        if problem and self.log.isHidden():
            self.problem.setText(text)
            set_style(self.problem, f"color:{theme.c('warn')}")
            self.problem.show()
            self.problem_timer.start()

    def show_log(self, on: bool) -> None:
        self.log.setVisible(on)
        self.log_title.setVisible(on)
        if on:
            self.problem.hide()

    # ------------------------------------------------------------ actions
    def busy_sensor(self) -> bool:
        return self._pending.get("set_sensors", 0) > 0

    def run_cmd(self, tag: str, fn) -> None:
        """Run a blocking client call in a worker thread."""
        self._pending[tag] = self._pending.get(tag, 0) + 1

        def work():
            try:
                out = (tag, fn(), None)
            except Exception as e:
                out = (tag, None, e)
            self.br.result.emit(*out)
        threading.Thread(target=work, daemon=True).start()

    def set_sensor(self, ch: str, name: str) -> None:
        if self.cl.status.get("sensors", {}).get(ch) == name:
            return
        self.run_cmd("set_sensors", lambda: self.cl.command("set_sensors", sensors={ch: name}))

    def set_inputs(self, layout: list) -> None:
        if self.inputs_box.loses_igniter_check() and self.mode != "external" and \
                QtWidgets.QMessageBox.question(
                    self, "Inputs", "Without the igniter check, the stand can be armed and fired "
                    "with an igniter that is not connected or already burnt.\n\nUse these inputs "
                    "anyway?") != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        self.run_cmd("set_inputs", lambda: {**self.cl.command("set_inputs", inputs=layout),
                                            "layout": layout})

    def follow_inputs(self, layout: list | None) -> None:
        """The stand has other channels than this page: make the page again."""
        if layout is None or layout == self.inputs_seen or self.inputs_box is None:
            return
        self.inputs_seen = layout
        try:
            want = inputs.structure(inputs.build(self.cfg, layout))
        except ValueError as e:
            self.say(f"CHECK: the stand's inputs don't fit this computer's config: {e}. "
                     "Values may be shown wrongly", True)
            return
        if want != inputs.structure(self.chans):
            QtCore.QTimer.singleShot(0, lambda: self.main.new_inputs(self, layout))

    def stop_recording(self):
        """Stop a manual recording, or a test after ignition."""
        if self.state == "POSTFIRE" and not self.burnt and QtWidgets.QMessageBox.question(
                self, "Stop recording", "Burnout has not been detected: the motor may still "
                "be burning, or about to light.\n\nStop recording anyway? This does not make "
                "the motor safe.") != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        self.run_cmd("rec_stop", lambda: self.cl.command("rec_stop"))

    def toggle_rec(self):
        # act on what the button said when it was clicked, not on a status
        # update that may have arrived a moment later
        if "STOP" in self.b_rec.text():
            self.stop_recording()
        else:
            meta = self.meta()
            self.start_collecting()
            self.run_cmd("rec_start", lambda: self.cl.command("rec_start", meta=meta))

    def arm_clicked(self):
        # in external mode the START TEST button is also the STOP button;
        # act on what it showed when clicked
        if self.mode == "external" and "STOP" in self.b_arm.text():
            if self.state == "POSTFIRE":
                self.stop_recording()
            else:
                self.do_abort()
        else:
            self.do_arm()

    def do_arm(self):
        if not self.record:
            self.run_cmd("arm", lambda: self.cl.arm({}, record=False))
            return
        meta = self.meta()                   # may be empty: it can be added in Analysis
        self.start_collecting()
        pb = self.post_burn.value()
        self.run_cmd("arm", lambda: self.cl.arm(meta, pb))

    # ------------------------------------------------------------ hold SHIFT to fire
    @property
    def shift(self) -> bool:
        return self._shift

    @shift.setter
    def shift(self, down: bool) -> None:
        if down != self._shift:
            self._shift = down
            self.cl.set_hold(down)         # the stand's SHIFT relay and "Hold SHIFT" countdown
            self.update_fire_button()

    def esc_aborts(self) -> bool:
        return self.state in ("ARMED", "COUNTDOWN", "FIRING") and self.mode != "external"

    def shift_down(self) -> bool:
        mods = QtGui.QGuiApplication.queryKeyboardModifiers()
        return self.shift or bool(mods & QtCore.Qt.KeyboardModifier.ShiftModifier)

    def eventFilter(self, obj, ev):
        t = ev.type()
        if t in (QtCore.QEvent.Type.KeyPress, QtCore.QEvent.Type.KeyRelease) \
                and ev.key() == QtCore.Qt.Key.Key_Shift:
            self.shift = t == QtCore.QEvent.Type.KeyPress
        elif t == QtCore.QEvent.Type.KeyPress and ev.key() == QtCore.Qt.Key.Key_Escape \
                and self.esc_aborts():
            # before anything else gets it: with SHIFT held, or with a dialog or list open,
            # the window's Esc shortcut would not work
            if not ev.isAutoRepeat():
                self.do_abort()
            return True
        elif t in (QtCore.QEvent.Type.KeyPress, QtCore.QEvent.Type.KeyRelease) \
                and ev.key() == QtCore.Qt.Key.Key_Space \
                and ev.modifiers() & QtCore.Qt.KeyboardModifier.ShiftModifier \
                and self.space_fires():
            if t == QtCore.QEvent.Type.KeyPress and not ev.isAutoRepeat():
                self.shift = True
                self.b_fire.click()        # does nothing unless FIRE is enabled
            return True                    # not also a press on the button with the focus
        elif t == QtCore.QEvent.Type.ApplicationDeactivate:
            self.shift = False             # letting go would not be seen in another app
        return False

    def space_fires(self) -> bool:
        """SHIFT + Space is FIRE while armed, on this page, and not while typing text."""
        app = QtWidgets.QApplication
        return (self.isVisible() and self.state == "ARMED" and self.cl.arm_key is not None
                and app.activeModalWidget() is None and app.activePopupWidget() is None
                and app.activeWindow() is self.window()
                and not isinstance(app.focusWidget(), (
                    QtWidgets.QLineEdit, QtWidgets.QAbstractSpinBox)))

    def countdown_choice(self) -> float:
        return next((n for n, b in self.cd_buttons.items() if b.isChecked()),
                    self.cfg["safety"]["countdown_s"])

    def update_fire_button(self):
        st = self.cl.status
        ready = self.cl.link_ok and st.get("state") == "ARMED" and self.cl.arm_key is not None
        cd = self.countdown_choice()
        for b in self.cd_buttons.values():
            b.setEnabled(st.get("state") not in ("COUNTDOWN", "FIRING", "POSTFIRE"))
        for b in (self.b_hold, self.b_free):
            b.setEnabled(bool(cd) and st.get("state") not in ("COUNTDOWN", "FIRING", "POSTFIRE"))
        if ready and self.shift:
            set_text(self.b_fire, f"FIRE  ({cd:g} s countdown)" if cd else "FIRE NOW")
            style_button(self.b_fire, "#e74c3c")
        elif ready:
            set_text(self.b_fire, "hold SHIFT to fire")
            style_button(self.b_fire, "#c0392b", disabled_color="#a9574f")
        else:
            set_text(self.b_fire, "FIRE")
            style_button(self.b_fire, "#c0392b")
        self.b_fire.setEnabled(ready and self.shift)

    def do_fire(self):
        if not self.shift_down():          # belt and braces: SHIFT must be held now
            self.say("FIRE ignored: hold SHIFT while clicking", True)
            return
        if self._pending.get("fire"):      # a second press before the stand has answered
            return
        cd = self.countdown_choice()
        if not cd:
            self.caller.reset()            # no countdown event will do it
        mode = "hold" if cd and self.b_hold.isChecked() else "free"
        self.say(f"FIRE sent ({cd:g} s countdown, "
                 f"{'hold SHIFT' if mode == 'hold' else 'hands free'})"
                 if cd else "FIRE sent (instant)")
        # the stand only fires while SHIFT is held. Through the property, so that letting go
        # is always noticed; then once more, right before FIRE
        self.shift = True
        self.cl.set_hold(True)
        self.run_cmd("fire", lambda: self.cl.fire(cd, mode))

    def do_abort(self):
        self.say("STOP sent" if self.mode == "external" else "ABORT sent")
        self.run_cmd("abort", self.cl.abort)

    def refresh_runs(self):
        self.run_cmd("list_runs", self.cl.list_runs)

    def download(self, name: str, analyse: bool = False):
        if not name:
            return
        self.say(f"downloading {name} ...")
        self.downloading = True
        self.run_cmd("download" + ("+analyse" if analyse else ""),
                     lambda: self.cl.download(name, progress=self.br.progress.emit))

    # ------------------------------------------------------------ callbacks
    def on_result(self, tag, val, err):
        self._pending[tag] = max(0, self._pending.get(tag, 0) - 1)
        if tag.startswith("download"):
            self.downloading = False
        if err is not None:
            self.say(f"{tag} FAILED: {err}", tag != "set_clock")
            if tag in ("arm", "fire"):
                QtWidgets.QMessageBox.critical(self, tag.upper(), str(err))
            return
        if tag == "list_runs":
            self.runs.clear()
            for r in reversed(val):
                self.runs.addItem(r["name"])
            self.say(f"{len(val)} runs on stand")
        elif tag.startswith("download"):
            self.say(f"saved {val}")
            if tag.endswith("+analyse"):
                self.main.show_run(str(val))
        else:
            if tag == "set_inputs" and val.get("saved"):
                try:
                    inputs.store(self.cfg, val["layout"])      # for a T7 on this computer
                except OSError as e:
                    self.say(f"could not save the inputs here: {e}", True)
            if tag == "tare":
                self.zero_check = set()
                self.reset_peaks()
            self.say(f"{tag}: {val.get('msg', 'ok') if isinstance(val, dict) else 'ok'}")

    def check_clock(self, st: dict) -> None:
        """The stand names the recordings after its own clock, and a Raspberry Pi forgets the
        time without power: give it ours, with the time zone. If it can't be set, say so once."""
        off = st["utc"] - time.time()
        zone = st.get("tz", zone_min()) != zone_min()
        if abs(off) <= 2 and not zone or self._pending.get("set_clock"):
            return
        if self.clock_tries < 3:
            if st.get("state") == "SAFE" and not st.get("rec"):
                self.clock_tries += 1
                self.run_cmd("set_clock", lambda: self.cl.command("set_clock", utc=time.time(),
                                                                  tz=zone_min()))
        elif abs(off) > 60 and not self.clock_said:
            self.clock_said = True
            for unit, n in (("days", 86400), ("hours", 3600), ("minutes", 60)):
                if abs(off) >= 2 * n or n == 60:
                    break
            self.say(f"CHECK the stand's clock: it is about {abs(off) / n:.0f} {unit} "
                     f"{'ahead' if off > 0 else 'behind'}. Recordings get that date", True)

    def on_status(self, st: dict):
        self.follow_inputs(st.get("inputs"))
        if "utc" in st:
            self.check_clock(st)
        prev, self.state = self.state, st.get("state", "?")
        if self.state != "SAFE":
            self.main.stand_busy()
        if self.state == "ARMED" or (self.state == "WAITING" and prev != "POSTFIRE"
                                     and prev != "WAITING"):
            self.t0 = self.t_end = None
        elif self.state not in ("FIRING", "POSTFIRE", "COUNTDOWN") and self.t0 is not None \
                and self.t_end is None and prev != "WAITING":
            self.t_end = time.monotonic()
        if self.state == "FIRING" and prev != "FIRING":
            self.fired_at = time.monotonic()     # even if its event is lost
            self.altus.ignition()
            if self.t0 is None:
                self.set_t0()
        elif self.state == "ARMED":
            self.fired_at = None
            if prev != "ARMED" and isinstance(QtWidgets.QApplication.focusWidget(), (
                    QtWidgets.QLineEdit, QtWidgets.QAbstractSpinBox)):
                self.setFocus()              # so that SHIFT + Space fires, not types
        if self.state == "COUNTDOWN" and prev != "COUNTDOWN" and self.caller.said:
            self.caller.reset()        # new countdown, even if its start event was lost
        if self.state == "COUNTDOWN" and "countdown" in st:
            self.caller.update(float(st["countdown"]), time.monotonic())
            if not self.voice_timer.isActive():
                self.voice_timer.start()

    def on_telem(self, t, d):
        if self.buf_t and t[0] < self.buf_t[-1] - 5:      # the stand was restarted
            self.clear_graphs()
            self.t_zero = 0.0
            for g in self.graphs:
                g.set_time_label("stand time [s]")
        if self.zero_next:
            self.zero_next = False
            self.t_zero = float(t[0])
            for g in self.graphs:
                g.set_time_label("time since reset [s]")
        self.buf_t.extend(t.tolist())
        for j in range(d.shape[1]):
            self.buf[j].extend(d[:, j].tolist())
        n = min(d.shape[1], len(self.peaks))
        if len(d):
            self.peaks[:n] = np.fmax(self.peaks[:n], np.fmax.reduce(d[:, :n], axis=0))
        if self.collecting or (self.cl.status.get("rec") and self.frozen_at is None):
            self.collecting = True
            self.rec_t.append(np.asarray(t, float))
            self.rec_d.append(np.asarray(d, float))
        self.plot_dirty = True

    # ------------------------------------------------------------ plot freeze
    def start_collecting(self):
        self.go_live()
        self.collecting = True
        self.rec_t, self.rec_d = [], []
        self.shown_from = None
        self.reset_peaks()

    def reset_peaks(self) -> None:
        self.peaks[:] = np.nan

    def freeze_on_run(self, name: str):
        """Recording ended: stop scrolling and show the whole recording."""
        self.collecting = False
        if not self.rec_t:
            return
        t = np.concatenate(self.rec_t)
        d = np.concatenate(self.rec_d)
        self.rec_t, self.rec_d = [], []
        if self.shown_from is not None and np.any(t >= self.shown_from):
            t, d = t[t >= self.shown_from], d[t >= self.shown_from]    # as in the saved file
        self.shown_from = None
        self.run_shown = (t - self.t_zero, d.T)
        for g in self.graphs:
            g.draw(*self.run_shown, follow=False)
            g.auto_range()
        self.frozen_at = time.monotonic()
        self.freeze_lbl.setText(f"Showing {name.removesuffix('.npz')}  "
                                f"({t[-1] - t[0]:.1f} s).  Live view paused.")
        self.freeze_bar.setVisible(self.record)

    def go_live(self):
        if self.frozen_at is None:
            return
        self.frozen_at = self.run_shown = None
        self.freeze_bar.hide()
        for g in self.graphs:
            g.auto_range()
        self.plot_dirty = True

    def clear_graphs(self):
        self.buf_t.clear()
        for b in self.buf:
            b.clear()
        for g in self.graphs:
            g.clear_curves()
        self.reset_peaks()

    def reset_graphs(self):
        """Only what is drawn: a recording in progress carries on untouched."""
        self.go_live()
        self.clear_graphs()
        self.zero_next = True
        for g in self.graphs:
            g.auto_range()

    def voice_tick(self):
        if self.state != "COUNTDOWN" and "ignition" in self.caller.said or \
                self.state in ("SAFE", "NO LINK"):
            self.voice_timer.stop()
            return
        for word in self.caller.tick(time.monotonic()):
            self.voice.speak(word)

    def update_plots(self):
        graph = self.tab_graph.get(self.tabs.currentWidget())
        if graph is None or not self.plot_dirty:
            return
        if self.run_shown is not None:
            self.plot_dirty = False
            graph.draw(*self.run_shown, follow=False)      # e.g. in other units now
        elif self.buf_t and self.record:
            self.plot_dirty = False
            graph.draw(np.fromiter(self.buf_t, float) - self.t_zero,
                       [np.fromiter(b, float) for b in self.buf], follow=True)

    def on_fired(self, d: dict, path):
        self.say("weather at firing: " + (", ".join(x for x in (wind_text(d), air_text(d)) if x)
                                          or "no data") + f"\nsaved {path.name}")

    def on_event(self, ev: dict):
        e = ev.get("event")
        detail = {k: v for k, v in ev.items() if k not in ("event", "t")}
        self.say(f"[stand] {e} {json.dumps(detail) if detail else ''}")
        pre = float(self.cfg["recording"]["pre_ignition_s"])
        if e in ("ignition", "thrust_detected") and self.shown_from is None \
                and self.collecting and pre > 0 and ev.get("t") is not None:
            self.shown_from = ev["t"] - (pre if e == "ignition" else max(pre, 5.0))
        if e == "auto_tare":
            self.zero_check = set(ev.get("check") or [])
            self.reset_peaks()             # they were measured from the old zero
        if e == "auto_tare" and ev.get("check"):
            self.say(f"CHECK {', '.join(ev['check'])}: the zero is over 10 % of the "
                     "sensor's range. Something loaded, or a wiring fault?", True)
        # (no voice for these: it would cover the sound of the motor)
        if e == "burnout":
            self.burnt = True
        elif e in ("armed", "waiting", "burn_resumed", "ignition", "thrust_detected"):
            self.burnt = False
        v = self.voice
        if e == "armed":
            v.speak("armed")
        elif e == "countdown":
            self.caller.reset()
            self.caller.update(float(ev.get("seconds", 0)), time.monotonic())
            self.voice_timer.start()
        elif e == "ignition" and self.mode != "external":
            if "ignition" not in self.caller.said:     # local clock didn't get there first
                self.caller.said.add("ignition")
                v.speak("ignition")
        elif e in ("ignition", "thrust_detected"):
            v.speak("detected")
        elif e == "waiting":
            v.speak("waiting")
        elif e == "abort":
            v.speak("abort")
        elif e == "safe":
            prev, reason = ev.get("prev"), ev.get("reason", "")
            if reason.startswith("test complete"):
                v.speak("complete")
            elif prev == "COUNTDOWN":
                self.caller.said.add("ignition")       # never say ignition after an abort
                v.speak("abort")
            elif prev == "ARMED":
                v.speak("disarmed")
            elif prev == "WAITING":
                v.speak("stopped")
        if e in ("ignition", "thrust_detected") and (self.t0 is None or self.t_end):
            self.set_t0()
        if e == "ignition":
            self.fired_at = time.monotonic()
            self.altus.ignition()
        if e == "run_saved":
            self.freeze_on_run(ev.get("name", "run"))
            self.refresh_runs()
            if self.chk_auto.isChecked() and ev.get("name"):
                self.download(ev["name"], analyse=True)

    def apply_mode(self, mode: str, say: bool = True) -> None:
        """Switch the firing panel between our own igniter and an external one."""
        self.mode = mode
        ext = mode == "external" and self.record
        self.sbox.setTitle("Test (external ignition system)" if ext else "Firing")
        self.pb_row.setVisible(self.record and not self.cfg["recording"]["until_stop"])
        self.ext_note.setText(
            "External ignition mode: fire with your own firing system.\n"
            "STOP only stops this recording; it does NOT control the firing system."
            if self.record else
            "This stand is set up for an external firing system, so it cannot fire. To use "
            "it for ignition, set igniter.mode = \"internal\" in its config file.")
        self.cd_row.setVisible(not ext)
        self.hold_row.setVisible(not ext)
        self.b_fire.setVisible(not ext)
        self.ext_note.setVisible(mode == "external")
        # external mode: START TEST toggles into STOP RECORDING, so the separate
        # record and abort buttons go away (Esc still stops)
        self.b_rec.setVisible(self.record and not ext)
        self.b_abort.setVisible(not ext)
        self.b_arm.setText("ARM")
        if say:
            self.say(f"stand is in {mode} ignition mode")

    def refresh(self):
        if self.shift and QtGui.QGuiApplication.platformName() != "offscreen" and not (
                QtGui.QGuiApplication.queryKeyboardModifiers()
                & QtCore.Qt.KeyboardModifier.ShiftModifier):
            self.shift = False             # let go, but the system never told us
        st = self.cl.status
        link = self.cl.link_ok
        state = st.get("state", "?") if link else "NO LINK"
        col = STATE_COLORS.get(state, "#566573")
        mode = st.get("mode", "internal")
        if mode != self.mode:
            self.apply_mode(mode)
        if self.last_link and not link and self.last_state not in (None, "SAFE"):
            self.voice.speak("link_lost")
        self.last_link, self.last_state = link, (state if link else self.last_state)

        extra = ""
        if state == "ARMED" and "arm_left" in st:
            extra = f"<br><span style='font-size:12px'>auto-disarm in {st['arm_left']} s</span>"
        if state == "WAITING" and "wait_left" in st:
            extra = (f"<br><span style='font-size:12px'>for ignition; recording stops in "
                     f"{st['wait_left']} s</span>")
        if state == "COUNTDOWN":
            extra = ("<br><span style='font-size:13px'>"
                     + ("keep SHIFT held: letting go aborts" if st.get("fmode") == "hold"
                        else "hands free: Esc aborts") + "</span>")
        # Esc from a button beside the laptop only arrives in the app that is in front
        if state in ("ARMED", "COUNTDOWN", "FIRING") and mode != "external" and \
                QtGui.QGuiApplication.applicationState() != \
                QtCore.Qt.ApplicationState.ApplicationActive:
            extra = ("<br><span style='font-size:13px'>CLICK THIS WINDOW: "
                     "Esc does not reach it now</span>")
        big = state
        no_daq = link and st.get("daq_err") == NO_DAQ
        if no_daq and state == "SAFE":
            big, col = NO_DAQ, STATE_COLORS["FIRING"]
            extra = "<br><span style='font-size:13px'>plug in its USB cable at the stand</span>"
        if state == "COUNTDOWN":
            rem = self.caller.remaining(time.monotonic())
            big = f"T - {max(0.0, st.get('countdown', 0) if rem is None else rem):.1f}"
        set_text(self.state_lbl, f"{big}{' (SIM)' if st.get('sim') else ''}{extra}")
        set_style(self.state_lbl, f"background:{col};color:white;font-size:28px;"
                                  "font-weight:bold;border-radius:8px")
        rec = st.get("rec") if link else ""
        rec_s = st.get("rec_s", 0)
        self.update_strip(st, link, mode, rec, rec_s)

        # something new started (here or elsewhere): back to live. Status can lag
        # the run_saved event a little, hence the 2 s grace.
        if self.frozen_at is not None and time.monotonic() - self.frozen_at > 2.0 \
                and link and (state != "SAFE" or rec):
            self.start_collecting()
        safe = link and state == "SAFE"
        # ---- record toggle (normal mode)
        if rec and state in ("SAFE", "POSTFIRE"):
            set_text(self.b_rec, f"■ STOP RECORDING    {rec_s:.0f} s")
            style_button(self.b_rec, "#e74c3c")
        elif rec:
            set_text(self.b_rec, f"● RECORDING (test)    {rec_s:.0f} s")
            style_button(self.b_rec, "#e74c3c", disabled_color="#c0392b")
        else:
            set_text(self.b_rec, "● START RECORDING")
            style_button(self.b_rec, "#2a4170")
        self.b_rec.setEnabled((safe and not no_daq) or (link and bool(rec) and state == "POSTFIRE"))

        # ---- ARM, or START TEST / STOP RECORDING toggle (external mode)
        if mode == "external" and self.record:
            if state == "WAITING":
                set_text(self.b_arm, f"■ STOP RECORDING    {rec_s:.0f} s   [Esc]")
                style_button(self.b_arm, "#e74c3c")
                self.b_arm.setEnabled(link)
            elif state == "POSTFIRE":
                set_text(self.b_arm, f"■ STOP RECORDING    {rec_s:.0f} s   (ignition seen)")
                style_button(self.b_arm, "#e74c3c")
                self.b_arm.setEnabled(link)
            else:
                set_text(self.b_arm, "▶ START TEST\n(record + wait for ignition)")
                style_button(self.b_arm, "#d68910")
                self.b_arm.setEnabled(safe and not rec and not no_daq)
        else:
            set_text(self.b_arm, "ARM")
            style_button(self.b_arm, "#d68910")
            self.b_arm.setEnabled(safe and mode != "external" and not no_daq)
        self.update_fire_button()
        self.post_burn.setEnabled(state not in ("ARMED", "COUNTDOWN", "FIRING", "WAITING",
                                                "POSTFIRE"))      # it is sent when arming
        self.b_tare.setEnabled(safe and not no_daq)
        set_style(self.ext_note, f"color:{theme.c('warn')};font-weight:bold")
        stand_sensors = st.get("sensors", {})
        if self.inputs_box:
            now = st.get("inputs") if link else None
            busy = self._pending.get("set_inputs") or self.downloading
            self.inputs_box.refresh(now, bool(safe and not rec and not busy), (
                "No connection to the stand." if not link else
                "The program on the stand computer is too old for this: update it."
                if now is None else "Only while the stand is SAFE and not recording."))
        if self.update_box:
            self.update_box.refresh(link, bool(safe and not rec and not self.downloading))
        for ch, cb in self.sensor_boxes.items():
            cb.setEnabled(safe and not rec)
            want = stand_sensors.get(ch)
            if want and cb.currentText() != want and not cb.view().isVisible() \
                    and not self.busy_sensor():
                cb.blockSignals(True)
                cb.setCurrentText(want)       # show what the stand actually uses
                cb.blockSignals(False)
        self.b_dl.setEnabled(safe and not self.downloading)
        self.b_refresh.setEnabled(safe)
        vals = (st.get("vals") or []) if link else []

        def problem(k: int):
            c = self.chans[k]
            calib = self.cfg.get("sensors", {}).get(stand_sensors.get(c["name"], ""), {})
            return sensor_problem(c, vals[k] if k < len(vals) else None, {**c, **calib},
                                  c["name"] in self.zero_check)
        for card in self.value_cards:
            if card.isVisible():
                card.show_values(vals, self.peaks, problem)
        self.monitor.refresh(self.cl)
        if self.record:
            self.weather.refresh(self.cl)
        else:                              # it is in large type beside it
            self.weather.hide()
            if self.purpose == "launch":
                self.pad.refresh(self.cl)
                self.map.show_position(current(self.cl))
                self.update_rocket()
            else:
                self.wind.refresh(self.cl)
        if not self.record:
            self.update_ignition_panel(state, st, col)

    def update_strip(self, st: dict, link: bool, mode: str, rec: str, rec_s: float) -> None:
        cell = self.cells
        for key, on in (("test", self.record), ("run", self.record),
                        ("cont", mode != "external"), ("ign", mode != "external")):
            cell[key].setVisible(on)
        kind = self.info.test_type()
        if not kind:
            cell["test"].set("–", "muted")
        else:
            cell["test"].set(self.info.name.text().strip() or
                             ("Characterisation" if kind == "bates" else "Static fire"))
        cell["link"].set("OK" if link else "NO LINK", "ok" if link else "bad", True)
        cont = st.get("cont")
        if link and cont is None and "inputs" in st and not st.get("daq_err") and \
                self.inputs_box and self.cfg["_base"]["continuity"] not in st["inputs"]:
            cell["cont"].set("no check", "warn")
        elif cont is None or not link:
            cell["cont"].set("–", "muted")
        else:
            cell["cont"].set("OK" if cont else "OPEN", "ok" if cont else "bad", True)
        cell["sw"].setVisible("sw" in st)
        if "sw" in st:
            on = st["sw"] if link else None
            cell["sw"].set({None: "–", True: "ON", False: "off"}[on],
                           "bad" if on else "text", bool(on))
        if not link:
            cell["ign"].set("–", "muted")
        else:
            cell["ign"].set("ON" if st.get("ign") else "off",
                            "bad" if st.get("ign") else "text", bool(st.get("ign")))
        if link and st.get("daq_err"):
            cell["rec"].set("NO DAQ" if st["daq_err"] == NO_DAQ else f"DAQ ERROR: {st['daq_err']}",
                            "bad", True)
        elif rec:
            cell["rec"].set(f"{rec_s:.0f} s", "bad", True)
        else:
            cell["rec"].set("off")
        cell["run"].set((st.get("last_run") or "none").removeprefix("run_").removesuffix(".npz"))

    def update_ignition_panel(self, state: str, st: dict, col: str) -> None:
        size, big, sub = 72, state, ""
        ago = None if self.fired_at is None else int(time.monotonic() - self.fired_at)
        if state == "SAFE" and self.mode == "external":
            big, sub = "CANNOT FIRE", "This stand is set up for an external firing system."
        elif state == "SAFE" and ago is not None:     # the motor may be burning, or hang
            big = "FIRED"
            sub = (f"The igniter was on {ago // 60}:{ago % 60:02d} ago.\n"
                   "Wait before you approach.")
        elif state == "SAFE" and st.get("daq_err") == NO_DAQ:
            big, sub = "NO DAQ", "The DAQ is not connected: plug in its USB cable at the stand."
        elif state == "SAFE":
            sub = "Check that the range is clear, then press ARM."
        elif state == "ARMED":
            cd = self.countdown_choice()
            sub = (f"SHIFT + Space, or SHIFT + click on FIRE: "
                   f"{f'{cd:g} s countdown' if cd else 'fires AT ONCE'}"
                   f"{', keep SHIFT held' if cd and self.b_hold.isChecked() else ''}.\n"
                   f"Auto-disarm in {st.get('arm_left', 0)} s")
        elif state == "COUNTDOWN":
            rem = self.caller.remaining(time.monotonic())
            rem = st.get("countdown", 0) if rem is None else rem
            size, big, sub = 220, str(int(-(-max(0.0, rem) // 1))), (
                "Keep SHIFT held. Letting go, or Esc = ABORT" if st.get("fmode") == "hold"
                else "Esc = ABORT")
        elif state == "FIRING":
            size, big, sub = 110, "IGNITION", "Esc = cut the igniter"
        elif state == "NO LINK":
            sub = "Waiting for the stand. If it was armed, it disarms by itself."
        if self.purpose == "launch" and state == "SAFE" and big == "FIRED":
            big = f"T+ {ago // 60}:{ago % 60:02d}"
            sub = "The igniter is off. If it did not lift off, wait before you approach."
        set_text(self.big_note, "Ignition only: no test data is recorded." + (
            " The weather is saved when it fires." if self.cl.weather else ""))
        if state == "SAFE":
            col = theme.c("bad" if big in ("CANNOT FIRE", "NO DAQ") else "ok" if ago is None else "warn")
        elif state == "NO LINK":
            col = theme.c("muted")
        elif theme.is_dark():                # the state colours are backgrounds: too dark as text
            col = {"COUNTDOWN": "#ff7a3d", "FIRING": theme.c("bad")}.get(state, col)
        launch = self.purpose == "launch"
        a, b = (self.clock, self.clock_sub) if launch else (self.big, self.big_sub)
        set_text(a, big)
        set_text(b, sub)
        if launch:                           # a long word this large would widen the window
            size = 120 if big.isdigit() else 64
        set_style(a, f"font-size:{size}px;font-weight:bold;"
                     f"color:{col}")
        set_style(b, f"font-size:{16 if launch else 20}px")


# =================================================================== Analysis tab

class AnalysisTab(QtWidgets.QWidget):
    def __init__(self, cfg: dict):
        super().__init__()

        self.cfg = cfg
        self.run = None
        self.res = None
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        lay.addWidget(split)
        left_w = QtWidgets.QWidget()
        left = QtWidgets.QVBoxLayout(left_w)
        left.setContentsMargins(0, 0, 6, 0)
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(left_w)
        split.addWidget(scroll)

        b_open = QtWidgets.QPushButton("Open run (.npz / .csv)…")
        b_open.clicked.connect(self.open)
        left.addWidget(b_open)
        self.file_lbl = QtWidgets.QLabel("no file")
        self.file_lbl.setWordWrap(True)
        left.addWidget(self.file_lbl)

        self.info = TestInfoForm("Test data (edit, then Analyse)", require_choice=True,
                                 after_burn=True)
        left.addWidget(self.info)

        obox = QtWidgets.QGroupBox("Analysis options")
        form = QtWidgets.QFormLayout(obox)
        self.thr = spin(0.5, 50, 0.5, " %", cfg["analysis"]["burn_threshold_pct"])
        self.smooth = spin(0, 500, 1, " ms", cfg["analysis"]["smooth_ms"])
        self.thrust_ch = QtWidgets.QComboBox()
        self.press_ch = QtWidgets.QComboBox()
        for k, w in [("Burn threshold", self.thr), ("Smoothing", self.smooth),
                     ("Thrust channel", self.thrust_ch), ("Pressure channel", self.press_ch)]:
            form.addRow(k, w)
        left.addWidget(obox)
        b_an = big_button("Analyse", "#d9480f", 40)
        b_an.clicked.connect(self.analyse)
        left.addWidget(b_an)
        self.table = QtWidgets.QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["Result", "Value"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.verticalHeader().hide()
        self.table.setMinimumHeight(260)
        left.addWidget(self.table, 1)
        self.b_sum = big_button("Save summary…  (PDF, LaTeX or Markdown)", "#2a4170", 40)
        self.b_sum.clicked.connect(self.save_summary)
        left.addWidget(self.b_sum)
        row = QtWidgets.QHBoxLayout()
        b_rep = QtWidgets.QPushButton("Save data files (JSON, .eng, PNG)")
        b_rep.clicked.connect(self.save_report)
        b_csv = QtWidgets.QPushButton("Export CSV")
        b_csv.clicked.connect(self.save_csv)
        row.addWidget(b_rep)
        row.addWidget(b_csv)
        left.addLayout(row)
        self.b_meta = QtWidgets.QPushButton("Save the test data above into the run file")
        self.b_meta.setToolTip("Store corrected motor / grain / nozzle data in the .npz, so "
                               "it is used next time (and by Combine burns)")
        self.b_meta.clicked.connect(self.save_meta)
        left.addWidget(self.b_meta)
        b_comb = QtWidgets.QPushButton("Combine characterisation burns…  (burn rate law)")
        b_comb.clicked.connect(self.combine)
        left.addWidget(b_comb)
        scroll.setMinimumWidth(left_w.minimumSizeHint().width()
                               + scroll.verticalScrollBar().sizeHint().width() + 4)

        self.plots = QtWidgets.QTabWidget()
        self.view = ThrustView()
        self.view_br = BurnRateView()
        self.shown = ""                       # the run the graphs show
        self.plots.addTab(self.view, "Thrust and pressure")
        self.plots.addTab(self.view_br, "Burn rate")
        self.plots.setTabVisible(1, False)
        self.chk_black = QtWidgets.QCheckBox("Dark background")
        self.chk_black.setToolTip("On screen only: saved reports stay white, for printing")
        self.chk_black.setChecked(prefs.load("graphs").get("black") is True)
        self.chk_black.toggled.connect(self.set_black)
        self.plots.setCornerWidget(self.chk_black)
        for v in (self.view, self.view_br):
            v.black = self.chk_black.isChecked()
            v.redraw()
        split.addWidget(self.plots)
        split.setStretchFactor(1, 1)
        split.setCollapsible(1, False)

    def open(self):
        p, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Open run", self.cfg["station"]["data_dir"], "Runs (*.npz *.csv)")
        if p:
            self.load(p)

    def load(self, path: str):
        try:
            self.run = load_run(path)
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Open", str(e))
            return
        meta = self.run.get("meta", {})
        self.file_lbl.setText(f"<b>{Path(path).name}</b>")
        self.info.set_meta(dict({"test_type": "static"}, **meta))
        names = [c["name"] for c in self.run["channels"]]
        for combo, want in ((self.thrust_ch, self.cfg["analysis"]["thrust_channel"]),
                            (self.press_ch, self.cfg["analysis"]["pressure_channel"])):
            combo.clear()
            combo.addItems(names + ([] if combo is self.thrust_ch else ["(none)"]))
            if want in names:
                combo.setCurrentText(want)
            elif combo is self.press_ch:
                combo.setCurrentText("(none)")
        self.analyse()

    def analyse(self):
        if not self.run:
            return
        a = self.cfg["analysis"]
        try:
            self.res = analyze_meta(
                self.run, self.info.get_meta(),
                thrust_channel=self.thrust_ch.currentText(),
                pressure_channel=self.press_ch.currentText(),
                threshold_pct=self.thr.value(), smooth_ms=self.smooth.value(),
                gamma=float(a.get("gamma", 1.2)),
                pressure_gauge=bool(a.get("pressure_gauge", True)))
        except Exception as e:
            QtWidgets.QMessageBox.warning(self, "Analysis", str(e))
            return
        self.show_results()

    def units_changed(self):
        self.shown = ""                       # the old zoom is in the old units
        if self.res:
            self.show_results()

    def show_results(self):
        rows = summary_rows(self.res)
        self.table.setRowCount(len(rows))
        for i, (k, v) in enumerate(rows):
            self.table.setItem(i, 0, QtWidgets.QTableWidgetItem(k))
            self.table.setItem(i, 1, QtWidgets.QTableWidgetItem(v))
        self.table.resizeColumnsToContents()
        self.plots.setTabVisible(1, self.res.get("test_type") == "bates")
        self.draw()

    def set_black(self, on: bool):
        self.view.set_black(on)
        self.view_br.set_black(on)
        try:
            prefs.save("graphs", {"black": on})
        except OSError:
            pass                              # it still works until the program closes

    def draw(self):
        """Analysing the same run again keeps the zoom."""
        same, self.shown = self.shown == self.run["path"], self.run["path"]
        self.view.show_result(self.res, same)
        if self.res.get("test_type") == "bates":
            self.view_br.show_burn(self.res, same)

    def save_meta(self):
        if not self.run:
            return
        meta = self.info.get_meta()
        try:
            self.run["meta"] = update_meta(self.run["path"], meta)
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Save test data", str(e))
            return
        QtWidgets.QMessageBox.information(self, "Save test data",
                                          f"Saved into {Path(self.run['path']).name}")

    def combine(self):
        first = None
        if self.res and self.res.get("test_type") == "bates":
            first = self.run["path"]
        self._combine = CombineDialog(self.cfg, self, first)   # non-modal: keep a reference
        self._combine.show()

    def save_summary(self):
        if not self.res:
            return
        stem = Path(self.run["path"]).stem
        start = str(Path(self.run["path"]).with_name(f"{stem}_summary.pdf"))
        p, flt = QtWidgets.QFileDialog.getSaveFileName(
            self, "Save summary", start,
            "PDF (*.pdf);;LaTeX (*.tex);;Markdown (*.md)")
        if not p:
            return
        path = Path(p)
        want = {"PDF": ".pdf", "LaTeX": ".tex", "Markdown": ".md"}.get(flt.split(" ")[0], ".pdf")
        if path.suffix.lower() not in (".pdf", ".tex", ".md"):
            path = path.with_suffix(want)
        try:
            files = write_summary(self.run, self.res, path)
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Save summary", str(e))
            return
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(files[0].parent)))
        QtWidgets.QMessageBox.information(self, "Summary", "Saved:\n" +
                                          "\n".join(str(f) for f in files))

    def save_report(self):
        if self.res:
            paths = write_report(self.run, self.res)
            QtWidgets.QMessageBox.information(self, "Report", "Saved:\n" + "\n".join(paths.values()))

    def save_csv(self):
        if self.run:
            p = Path(self.run["path"]).with_suffix(".csv")
            if p == Path(self.run["path"]):
                p = p.with_name(p.stem + "_export.csv")
            export_csv(self.run, p)
            QtWidgets.QMessageBox.information(self, "CSV", f"Saved {p}")


class CombineDialog(QtWidgets.QDialog):
    """Combine several BATES characterisation burns into one burn rate law."""

    def __init__(self, cfg: dict, parent=None, first: str | None = None):
        super().__init__(parent)
        self.setWindowTitle("Combine characterisation burns")
        self.resize(1250, 760)
        self.cfg = cfg
        self.results: dict[str, dict] = {}       # path -> analysis
        self.comb = None
        lay = QtWidgets.QHBoxLayout(self)
        left = QtWidgets.QVBoxLayout()
        lay.addLayout(left, 0)
        left.addWidget(QtWidgets.QLabel(
            "Characterisation burns of one propellant at different Kn\n"
            "(throat diameters). Untick a burn to leave it out."))
        self.list = QtWidgets.QListWidget()
        self.list.setMinimumWidth(380)
        left.addWidget(self.list, 1)
        row = QtWidgets.QHBoxLayout()
        b_add = QtWidgets.QPushButton("Add runs…")
        b_rm = QtWidgets.QPushButton("Remove")
        row.addWidget(b_add)
        row.addWidget(b_rm)
        left.addLayout(row)
        form = QtWidgets.QFormLayout()
        self.pmin = spin(0, 100, 0.1, " MPa", 0)
        self.pmax = spin(0, 100, 0.1, " MPa", 0)
        self.pmin.setSpecialValueText("no limit")
        self.pmax.setSpecialValueText("no limit")
        form.addRow("Fit from (abs)", self.pmin)
        form.addRow("Fit up to (abs)", self.pmax)
        left.addLayout(form)
        self.summary = QtWidgets.QLabel()
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(QtCore.Qt.TextFormat.RichText)
        left.addWidget(self.summary)
        self.b_save = big_button("Save summary…  (PDF, LaTeX or Markdown)", "#2a4170", 40)
        left.addWidget(self.b_save)

        right = QtWidgets.QVBoxLayout()
        lay.addLayout(right, 1)
        self.view = CombinedView()
        self.view.black = prefs.load("graphs").get("black") is True
        right.addWidget(self.view, 3)
        self.table = QtWidgets.QTableWidget(0, 0)
        self.table.verticalHeader().hide()
        right.addWidget(self.table, 1)

        b_add.clicked.connect(self.add_dialog)
        b_rm.clicked.connect(self.remove)
        self.list.itemChanged.connect(lambda *_: self.refit())
        self.pmin.valueChanged.connect(self.refit)
        self.pmax.valueChanged.connect(self.refit)
        self.b_save.clicked.connect(self.save)
        if first:
            self.add([first])
        self.refit()

    def add_dialog(self):
        ps, _ = QtWidgets.QFileDialog.getOpenFileNames(
            self, "Add characterisation runs", self.cfg["station"]["data_dir"],
            "Runs (*.npz *.csv)")
        if ps:
            self.add(ps)

    def add(self, paths):
        a = self.cfg["analysis"]
        bad = []
        for p in paths:
            if p in self.results:
                continue
            try:
                res = analyze_meta(load_run(p), thrust_channel=a["thrust_channel"],
                                   pressure_channel=a["pressure_channel"],
                                   threshold_pct=a["burn_threshold_pct"],
                                   smooth_ms=a["smooth_ms"], gamma=float(a.get("gamma", 1.2)),
                                   pressure_gauge=bool(a.get("pressure_gauge", True)))
            except Exception as e:
                bad.append(f"{Path(p).name}: {e}")
                continue
            if res.get("test_type") != "bates" or not res.get("p_avg_abs_mpa"):
                bad.append(f"{Path(p).name}: not a characterisation burn with chamber "
                           "pressure (open it on the Analysis page, set the test type "
                           "and grain, then 'Save the test data into the run file')")
                continue
            self.results[p] = res
            m = res.get("meta", {})
            it = QtWidgets.QListWidgetItem(
                f"{res.get('motor') or Path(p).stem}   {m.get('propellant', '')}   "
                f"Ø{units.text(mean_throat_mm(m.get('throat_mm'), m.get('throat_after_mm')) or 0, 'mm', 2)}"
                f"   {units.text(res['p_avg_abs_mpa'], 'MPa', 2)}")
            it.setData(QtCore.Qt.ItemDataRole.UserRole, p)
            it.setFlags(it.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(QtCore.Qt.CheckState.Checked)
            self.list.blockSignals(True)
            self.list.addItem(it)
            self.list.blockSignals(False)
        if bad:
            QtWidgets.QMessageBox.warning(self, "Not added", "\n\n".join(bad))
        self.refit()

    def remove(self):
        for it in self.list.selectedItems():
            self.results.pop(it.data(QtCore.Qt.ItemDataRole.UserRole), None)
            self.list.takeItem(self.list.row(it))
        self.refit()

    def refit(self):
        from .burnrate import burn_table, combine, summary_rows as rows
        use = [self.results[self.list.item(i).data(QtCore.Qt.ItemDataRole.UserRole)]
               for i in range(self.list.count())
               if self.list.item(i).checkState() == QtCore.Qt.CheckState.Checked]
        self.comb = None
        self.b_save.setEnabled(False)
        self.view.show_combined(None)
        if not use:
            self.summary.setText("Add two or more characterisation burns.")
            self.table.setRowCount(0)
            return
        try:
            self.comb = combine(use, self.pmin.value() or None, self.pmax.value() or None)
        except Exception as e:
            self.summary.setText(f"<b>{e}</b>")
            return
        c = self.comb
        html = "<table>" + "".join(f"<tr><td>{k}&nbsp;&nbsp;</td><td><b>{v}</b></td></tr>"
                                   for k, v in rows(c)) + "</table>"
        html += "".join(f"<p style='color:{theme.c("warn")}'>{w}</p>" for w in c["warnings"])
        self.summary.setText(html)
        head, body = burn_table(c)
        self.table.setColumnCount(len(head))
        self.table.setHorizontalHeaderLabels(head)
        self.table.setRowCount(len(body))
        for i, r in enumerate(body):
            for j, v in enumerate(r):
                self.table.setItem(i, j, QtWidgets.QTableWidgetItem(v))
        self.table.resizeColumnsToContents()
        self.view.show_combined(c)
        self.b_save.setEnabled(True)

    def save(self):
        from .burnrate import write_combined
        if not self.comb:
            return
        name = (self.comb["propellant"] or "propellant").split(",")[0].strip().replace(" ", "_")
        start = str(Path(self.cfg["station"]["data_dir"]) / f"burnrate_{name}.pdf")
        p, flt = QtWidgets.QFileDialog.getSaveFileName(
            self, "Save burn rate summary", start, "PDF (*.pdf);;LaTeX (*.tex);;Markdown (*.md)")
        if not p:
            return
        path = Path(p)
        if path.suffix.lower() not in (".pdf", ".tex", ".md"):
            path = path.with_suffix({"PDF": ".pdf", "LaTeX": ".tex",
                                     "Markdown": ".md"}.get(flt.split(" ")[0], ".pdf"))
        try:
            files = write_combined(self.comb, path)
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Save", str(e))
            return
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(files[0].parent)))


def main(argv=None, default_config: str | None = None) -> None:
    from .app import main as app_main
    app_main(argv, default_config)


if __name__ == "__main__":
    main()
