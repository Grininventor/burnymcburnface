"""Ground station GUI.

    python -m staticfire.station --config config.toml
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from .analysis import (analyze_meta, mean_throat_mm, plot as plot_analysis, plot_burn_rate,
                       set_background, summary_rows, write_report)
from .config import MAX_POST_BURN_S, load_config
from .runfile import export_csv, load_run, update_meta
from .station_client import CommandError, StationClient
from .summary import write_summary
from .testinfo import TestInfoForm, spin
from . import prefs, speech
from .voice import CountdownCaller, Voice, VoiceDialog

STATE_COLORS = {
    "SAFE": "#1e8449", "ARMED": "#d68910", "COUNTDOWN": "#ba4a00",
    "FIRING": "#c0392b", "POSTFIRE": "#7d3c98", "NO LINK": "#566573",
    "WAITING": "#ba4a00",
}
PLOT_COLORS = ["#e74c3c", "#3498db", "#2ecc71", "#f39c12", "#9b59b6", "#1abc9c", "#e67e22",
               "#95a5a6"]


class Bridge(QtCore.QObject):
    """Moves client callbacks (radio thread) onto the Qt thread."""
    status = QtCore.pyqtSignal(dict)
    telem = QtCore.pyqtSignal(object, object)
    event = QtCore.pyqtSignal(dict)
    result = QtCore.pyqtSignal(str, object, object)     # tag, value, error
    progress = QtCore.pyqtSignal(int, int)


def big_button(text: str, color: str, height: int = 48) -> QtWidgets.QPushButton:
    b = QtWidgets.QPushButton(text)
    b.setMinimumHeight(height)
    style_button(b, color)
    return b


def style_button(b: QtWidgets.QPushButton, color: str, disabled_color: str = "#7f8c8d") -> None:
    """Restyle only when the colour changes (setStyleSheet is expensive)."""
    key = (color, disabled_color)
    if getattr(b, "_style_key", None) == key:
        return
    b._style_key = key
    b.setStyleSheet(
        f"QPushButton{{background:{color};color:white;font-weight:bold;font-size:15px;"
        f"border-radius:6px}} QPushButton:disabled{{background:{disabled_color};color:#eee}}")


def set_text(w, text: str) -> None:
    if w.text() != text:
        w.setText(text)


def set_style(w, css: str) -> None:
    if getattr(w, "_css", None) != css:
        w._css = css
        w.setStyleSheet(css)


# =================================================================== Test tab

class TestTab(QtWidgets.QWidget):
    def __init__(self, cfg: dict, client: StationClient, bridge: Bridge, main):
        super().__init__()
        self.cfg, self.cl, self.br, self.main = cfg, client, bridge, main
        self.chans = cfg["channels"]
        self.plot_idx = [i for i, c in enumerate(self.chans) if c.get("plot", True)]
        n = int(cfg["telemetry"]["rate_hz"] * cfg["station"]["plot_window_s"])
        self.buf_t = deque(maxlen=n)
        self.buf = [deque(maxlen=n) for _ in self.chans]
        self.state = "NO LINK"
        self.downloading = False
        self._last_seen_run = None
        self._pending: dict[str, int] = {}

        root = QtWidgets.QHBoxLayout(self)
        root.setContentsMargins(4, 4, 4, 4)
        self.split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        root.addWidget(self.split)
        # left column: status pinned at the top, record/firing buttons pinned at
        # the bottom (ABORT must never scroll out of view); in between, the
        # motor info, sensors and log scroll on short screens
        left_outer = QtWidgets.QWidget()
        lo = QtWidgets.QVBoxLayout(left_outer)
        lo.setContentsMargins(0, 0, 6, 0)
        top = QtWidgets.QVBoxLayout()
        lo.addLayout(top)
        left_w = QtWidgets.QWidget()
        left = QtWidgets.QVBoxLayout(left_w)
        left.setContentsMargins(0, 0, 0, 0)
        self.left_scroll = QtWidgets.QScrollArea()
        self.left_scroll.setWidgetResizable(True)
        self.left_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.left_scroll.setHorizontalScrollBarPolicy(
            QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.left_scroll.setWidget(left_w)
        lo.addWidget(self.left_scroll, 1)
        bottom = QtWidgets.QVBoxLayout()
        lo.addLayout(bottom)
        self.split.addWidget(left_outer)

        # ---- status header
        self.state_lbl = QtWidgets.QLabel("NO LINK")
        self.state_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.state_lbl.setMinimumHeight(64)
        self.state_lbl.setMinimumWidth(330)
        top.addWidget(self.state_lbl)
        grid = QtWidgets.QGridLayout()
        self.link_lbl = QtWidgets.QLabel()
        self.cont_lbl = QtWidgets.QLabel()
        self.rec_lbl = QtWidgets.QLabel()
        self.ign_lbl = QtWidgets.QLabel()
        for i, (k, w) in enumerate([("Radio", self.link_lbl), ("Igniter continuity", self.cont_lbl),
                                    ("Recording", self.rec_lbl), ("Fire output", self.ign_lbl)]):
            grid.addWidget(QtWidgets.QLabel(k + ":"), i, 0)
            grid.addWidget(w, i, 1)
        top.addLayout(grid)
        self.vals = QtWidgets.QLabel()
        self.vals.setStyleSheet("font-family:monospace;font-size:13px")
        top.addWidget(self.vals)

        # ---- test info: static fire or BATES characterisation burn
        self.info = TestInfoForm(require_choice=True)
        left.addWidget(self.info)

        # ---- sensor selection (channels with more than one sensor in [sensors])
        self.sensor_boxes: dict[str, QtWidgets.QComboBox] = {}
        multi = [c for c in self.chans if len(c.get("sensors", [])) > 1]
        if multi:
            sbx = QtWidgets.QGroupBox("Sensors fitted (sets the calibration)")
            sf = QtWidgets.QFormLayout(sbx)
            for c in multi:
                cb = QtWidgets.QComboBox()
                cb.addItems(c["sensors"])
                cb.setCurrentText(c["sensor"])
                cb.currentTextChanged.connect(
                    lambda name, ch=c["name"]: self.set_sensor(ch, name))
                sf.addRow(c["name"], cb)
                self.sensor_boxes[c["name"]] = cb
            left.addWidget(sbx)

        # ---- controls
        self.b_tare = QtWidgets.QPushButton("Tare sensors")
        bottom.addWidget(self.b_tare)
        self.b_rec = big_button("● START RECORDING", "#34495e", 52)
        bottom.addWidget(self.b_rec)

        sbox = QtWidgets.QGroupBox("Firing")
        self.sbox = sbox
        sl = QtWidgets.QVBoxLayout(sbox)
        self.chk_clear = QtWidgets.QCheckBox("Range is clear, everyone at a safe distance")
        sl.addWidget(self.chk_clear)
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
        cl_.addStretch(1)
        sl.addWidget(self.cd_row)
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
        # FIRE is only clickable while SHIFT is held: no keyboard focus, so it
        # can't be triggered with space/enter either
        self.b_fire.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        row.addWidget(self.b_arm)
        row.addWidget(self.b_fire)
        sl.addLayout(row)
        self.b_abort = big_button("ABORT / DISARM   [Esc]", "#17202a", 64)
        sl.addWidget(self.b_abort)
        self.ext_note = QtWidgets.QLabel(
            "External ignition mode: fire with your own firing system.\n"
            "STOP only stops this recording; it does NOT control the firing system.")
        self.ext_note.setStyleSheet("color:#ba4a00;font-weight:bold")
        self.ext_note.setWordWrap(True)
        self.ext_note.hide()
        sl.addWidget(self.ext_note)
        self.chk_voice = QtWidgets.QCheckBox("Voice announcements (countdown)")
        self.chk_voice.setChecked(bool(cfg["station"].get("voice", True)))
        vrow = QtWidgets.QHBoxLayout()
        vrow.addWidget(self.chk_voice, 1)
        self.b_voice = QtWidgets.QPushButton("Voice…")
        self.b_voice.setToolTip("Choose the voice, listen to it and adjust its timing")
        self.b_voice.clicked.connect(self.choose_voice)
        vrow.addWidget(self.b_voice)
        sl.addLayout(vrow)
        self.mode = None
        bottom.addWidget(sbox)

        self.log = QtWidgets.QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(500)
        self.log.setMinimumHeight(70)
        left.addWidget(self.log, 1)

        # ---- right: plots + runs
        right_w = QtWidgets.QWidget()
        right = QtWidgets.QVBoxLayout(right_w)
        right.setContentsMargins(6, 0, 0, 0)
        self.split.addWidget(right_w)
        self.split.setStretchFactor(0, 0)
        self.split.setStretchFactor(1, 1)
        self.split.setCollapsible(1, False)
        self.countdown_lbl = QtWidgets.QLabel("")
        self.countdown_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.countdown_lbl.setStyleSheet("font-size:44px;font-weight:bold;color:#c0392b")
        self.countdown_lbl.hide()
        right.addWidget(self.countdown_lbl)
        self.freeze_bar = QtWidgets.QWidget()
        self.freeze_bar.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground, True)
        fb = QtWidgets.QHBoxLayout(self.freeze_bar)
        fb.setContentsMargins(8, 4, 8, 4)
        self.freeze_bar.setStyleSheet("background:#fdebd0;border-radius:6px")
        self.freeze_lbl = QtWidgets.QLabel()
        self.freeze_lbl.setStyleSheet("font-weight:bold;color:#6e2c00")
        self.b_live = QtWidgets.QPushButton("▶ Back to live view")
        self.b_live.setStyleSheet("background:white;padding:4px 10px")
        fb.addWidget(self.freeze_lbl, 1)
        fb.addWidget(self.b_live)
        self.freeze_bar.hide()
        right.addWidget(self.freeze_bar)
        # 1 px antialiased lines: ~100x faster to draw than 2 px (measured)
        pg.setConfigOptions(antialias=True)
        self.glw = pg.GraphicsLayoutWidget()
        area = QtWidgets.QGridLayout()
        area.addWidget(self.glw, 0, 0)
        self.b_reset = QtWidgets.QPushButton("↺ Reset graphs")
        self.b_reset.setToolTip("Clear the live graphs and restart their time at 0.\n"
                                "Recordings are not affected")
        self.b_reset.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.b_reset.setStyleSheet("background:#2c3e50;color:white;border-radius:4px;"
                                   "padding:3px 10px;margin:3px")
        area.addWidget(self.b_reset, 0, 0, QtCore.Qt.AlignmentFlag.AlignRight
                       | QtCore.Qt.AlignmentFlag.AlignBottom)      # beside the time label
        right.addLayout(area, 1)
        self.curves = {}
        self.plots = []
        first = None
        groups: dict = {}                 # plot_group -> its shared plot
        for k, i in enumerate(self.plot_idx):
            c = self.chans[i]
            group = c.get("plot_group", "")
            if group in groups:
                p = groups[group]
                k = len(p.listDataItems())     # distinct colors within the shared plot
                self.curves[i] = p.plot(name=c["name"], skipFiniteCheck=True, pen=pg.mkPen(
                    PLOT_COLORS[k % len(PLOT_COLORS)], width=1))
                continue
            p = self.glw.addPlot(row=len(self.plots), col=0)
            if group:
                groups[group] = p
                k = 0
                p.addLegend(offset=(10, 5))
            p.showGrid(x=True, y=True, alpha=0.3)
            p.setLabel("left", f"{group or c['name']} [{c.get('unit', '')}]")
            p.getAxis("left").enableAutoSIPrefix(False)
            self.plots.append(p)
            if first is None:
                first = p
            else:
                p.setXLink(first)
            p.setClipToView(True)
            p.setDownsampling(auto=True, mode="peak")
            self.curves[i] = p.plot(pen=pg.mkPen(PLOT_COLORS[k % len(PLOT_COLORS)], width=1),
                                    name=c["name"], skipFiniteCheck=True)
        if first is not None:
            self.plots[-1].setLabel("bottom", "stand time [s]")

        rbox = QtWidgets.QGroupBox("Runs on the stand computer")
        rl = QtWidgets.QHBoxLayout(rbox)
        self.runs = QtWidgets.QComboBox()
        self.runs.setMinimumWidth(200)
        self.b_refresh = QtWidgets.QPushButton("Refresh")
        self.b_dl = QtWidgets.QPushButton("Download over radio")
        self.chk_auto = QtWidgets.QCheckBox("Auto download + analyse after test")
        self.chk_auto.setChecked(True)
        self.prog = QtWidgets.QProgressBar()
        self.prog.setMaximumWidth(160)
        for w in (self.runs, self.b_refresh, self.b_dl, self.prog, self.chk_auto):
            rl.addWidget(w)
        right.addWidget(rbox)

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
        QtGui.QShortcut(QtGui.QKeySequence("Escape"), self, activated=self.do_abort)

        self.br.status.connect(self.on_status)
        self.br.telem.connect(self.on_telem)
        self.br.event.connect(self.on_event)
        self.br.result.connect(self.on_result)
        self.br.progress.connect(lambda a, b: (self.prog.setMaximum(b), self.prog.setValue(a)))

        sb = self.left_scroll.verticalScrollBar().sizeHint().width()
        self.left_scroll.setMinimumWidth(left_w.minimumSizeHint().width() + sb + 4)
        self.left_scroll.setMinimumHeight(120)

        pick = speech.load_choice()          # made in the Voice window on this computer
        self.voice = Voice(pick.get("voice_name", cfg["station"].get("voice_name", "")),
                           int(max(self.cd_buttons)), self, pick.get("earlier_ms", 0))
        self.voice_dlg = None
        self.chk_voice.toggled.connect(lambda on: setattr(self.voice, "enabled", on))
        self.voice.enabled = self.chk_voice.isChecked()
        self.caller = CountdownCaller(int(max(self.cd_buttons)), self.voice.lead)
        self.last_link = None
        self.shift = False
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
        self.t_zero = 0.0                 # stand time shown as 0 on the graphs
        self.zero_next = False            # the next sample received becomes 0

        self.timer = QtCore.QTimer(self, interval=150, timeout=self.refresh)       # labels
        self.timer.start()
        self.plot_timer = QtCore.QTimer(self, interval=50, timeout=self.update_plots)
        self.plot_timer.start()
        self.voice_timer = QtCore.QTimer(self, interval=10, timeout=self.voice_tick)
        self.voice_timer.setTimerType(QtCore.Qt.TimerType.PreciseTimer)
        self.refresh()


    def meta(self) -> dict:
        return self.info.get_meta()

    def say(self, text: str) -> None:
        self.log.appendPlainText(time.strftime("%H:%M:%S ") + text)

    # ------------------------------------------------------------ actions
    def busy_sensor(self) -> bool:
        return self._pending.get("set_sensors", 0) > 0

    def run_cmd(self, tag: str, fn) -> None:
        """Run a blocking client call in a worker thread."""
        self._pending[tag] = self._pending.get(tag, 0) + 1

        def work():
            try:
                self.br.result.emit(tag, fn(), None)
            except Exception as e:
                self.br.result.emit(tag, None, e)
        threading.Thread(target=work, daemon=True).start()

    def set_sensor(self, ch: str, name: str) -> None:
        if self.cl.status.get("sensors", {}).get(ch) == name:
            return
        self.run_cmd("set_sensors", lambda: self.cl.command("set_sensors", sensors={ch: name}))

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
        meta = self.meta()
        if not meta["test_type"]:
            QtWidgets.QMessageBox.warning(
                self, "Test type", "Choose the test type first (static fire or "
                "characterisation burn) in the test info.")
            return
        probs = self.info.problems()
        if probs:
            if QtWidgets.QMessageBox.question(
                    self, "Test info", "The analysis will be incomplete:\n\n• "
                    + "\n• ".join(probs) + "\n\nYou can still fill this in afterwards in the "
                    "Analysis tab. Continue?") != QtWidgets.QMessageBox.StandardButton.Yes:
                return
        self.start_collecting()
        pb = self.post_burn.value()
        self.run_cmd("arm", lambda: self.cl.arm(meta, pb))

    # ------------------------------------------------------------ hold SHIFT to fire
    def shift_down(self) -> bool:
        mods = QtGui.QGuiApplication.queryKeyboardModifiers()
        return self.shift or bool(mods & QtCore.Qt.KeyboardModifier.ShiftModifier)

    def eventFilter(self, obj, ev):
        t = ev.type()
        if t in (QtCore.QEvent.Type.KeyPress, QtCore.QEvent.Type.KeyRelease) \
                and ev.key() == QtCore.Qt.Key.Key_Shift:
            down = t == QtCore.QEvent.Type.KeyPress
            if down != self.shift:
                self.shift = down
                self.update_fire_button()
        elif t == QtCore.QEvent.Type.ApplicationDeactivate and self.shift:
            self.shift = False             # released while another app had focus
            self.update_fire_button()
        return False

    def countdown_choice(self) -> float:
        return next((n for n, b in self.cd_buttons.items() if b.isChecked()),
                    self.cfg["safety"]["countdown_s"])

    def update_fire_button(self):
        st = self.cl.status
        ready = self.cl.link_ok and st.get("state") == "ARMED" and self.cl.arm_key is not None
        cd = self.countdown_choice()
        for b in self.cd_buttons.values():
            b.setEnabled(st.get("state") not in ("COUNTDOWN", "FIRING", "POSTFIRE"))
        if ready and self.shift:
            set_text(self.b_fire, f"FIRE  ({cd:g} s countdown)")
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
            self.say("FIRE ignored: hold SHIFT while clicking")
            return
        cd = self.countdown_choice()
        self.say(f"FIRE sent ({cd:g} s countdown)")
        self.run_cmd("fire", lambda: self.cl.fire(cd))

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
            self.say(f"{tag} FAILED: {err}")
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
                self.main.analysis.load(str(val))
                self.main.tabs.setCurrentWidget(self.main.analysis)
        else:
            self.say(f"{tag}: {val.get('msg', 'ok') if isinstance(val, dict) else 'ok'}")

    def on_status(self, st: dict):
        prev, self.state = self.state, st.get("state", "?")
        if self.voice_dlg is not None and self.state != "SAFE":
            self.voice_dlg.close()     # so that Esc is ABORT again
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
            self.plots[-1].setLabel("bottom", "stand time [s]")
        if self.zero_next:
            self.zero_next = False
            self.t_zero = float(t[0])
            self.plots[-1].setLabel("bottom", "time since reset [s]")
        self.buf_t.extend(t.tolist())
        for j in range(d.shape[1]):
            self.buf[j].extend(d[:, j].tolist())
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
        for i, curve in self.curves.items():
            if i < d.shape[1]:
                curve.setData(t - self.t_zero, d[:, i])
        for p in self.plots:
            p.enableAutoRange()
        self.frozen_at = time.monotonic()
        self.freeze_lbl.setText(f"Showing {name.removesuffix('.npz')}  "
                                f"({t[-1] - t[0]:.1f} s).  Live view paused.")
        self.freeze_bar.show()

    def go_live(self):
        if self.frozen_at is None:
            return
        self.frozen_at = None
        self.freeze_bar.hide()
        for p in self.plots:
            p.enableAutoRange()
        self.plot_dirty = True

    def clear_graphs(self):
        self.buf_t.clear()
        for b in self.buf:
            b.clear()
        for curve in self.curves.values():
            curve.setData([], [])

    def reset_graphs(self):
        """Only what is drawn: a recording in progress carries on untouched."""
        self.go_live()
        self.clear_graphs()
        self.zero_next = True
        for p in self.plots:
            p.enableAutoRange()           # also undoes a zoom made with the mouse

    def choose_voice(self):
        if self.state not in ("SAFE", "NO LINK", "?"):
            self.say("choose the voice when the stand is SAFE")
            return
        if self.voice_dlg is None:
            # not modal: ABORT must stay reachable
            self.voice_dlg = VoiceDialog(self.voice.name, self.voice.earlier_ms, self)
            self.voice_dlg.chosen.connect(self.set_voice)
            self.voice_dlg.finished.connect(lambda _: setattr(self, "voice_dlg", None))
        self.voice_dlg.show()
        self.voice_dlg.raise_()

    def set_voice(self, name: str, earlier_ms: int):
        self.voice.earlier_ms = earlier_ms
        self.voice.use(name, fresh=not name)     # the system default may have changed
        try:
            speech.save_choice(name, earlier_ms)
        except OSError as e:
            self.say(f"could not save the voice choice: {e}")
        self.say(f"voice: {name or 'system default'}")

    def voice_tick(self):
        if self.state != "COUNTDOWN" and "ignition" in self.caller.said or \
                self.state in ("SAFE", "NO LINK"):
            self.voice_timer.stop()
            return
        for word in self.caller.tick(time.monotonic()):
            self.voice.speak(word)

    def update_plots(self):
        if self.frozen_at is not None or not self.plot_dirty or not self.buf_t:
            return
        self.plot_dirty = False
        t = np.fromiter(self.buf_t, float) - self.t_zero
        for i, curve in self.curves.items():
            y = np.fromiter(self.buf[i], float)
            m = min(len(t), len(y))
            curve.setData(t[-m:], y[-m:])

    def on_event(self, ev: dict):
        e = ev.get("event")
        detail = {k: v for k, v in ev.items() if k not in ("event", "t")}
        self.say(f"[stand] {e} {json.dumps(detail) if detail else ''}")
        pre = float(self.cfg["recording"]["pre_ignition_s"])
        if e in ("ignition", "thrust_detected") and self.shown_from is None \
                and self.collecting and pre > 0 and ev.get("t") is not None:
            self.shown_from = ev["t"] - (pre if e == "ignition" else max(pre, 5.0))
        if e == "auto_tare" and ev.get("check"):
            self.say(f"CHECK {', '.join(ev['check'])}: the zero is over 10 % of the "
                     "sensor's range. Something loaded, or a wiring fault?")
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
        if e == "run_saved":
            self.freeze_on_run(ev.get("name", "run"))
            self.refresh_runs()
            if self.chk_auto.isChecked() and ev.get("name"):
                self.download(ev["name"], analyse=True)

    def apply_mode(self, mode: str) -> None:
        """Switch the firing panel between our own igniter and an external one."""
        self.mode = mode
        ext = mode == "external"
        self.sbox.setTitle("Test (external ignition system)" if ext else "Firing")
        self.chk_clear.setVisible(not ext)
        self.cd_row.setVisible(not ext)
        self.b_fire.setVisible(not ext)
        self.ext_note.setVisible(ext)
        # external mode: START TEST toggles into STOP RECORDING, so the separate
        # record and abort buttons go away (Esc still stops)
        self.b_rec.setVisible(not ext)
        self.b_abort.setVisible(not ext)
        self.b_arm.setText("ARM")
        self.say(f"stand is in {mode} ignition mode")

    def refresh(self):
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
        set_text(self.state_lbl, f"{state}{' (SIM)' if st.get('sim') else ''}{extra}")
        set_style(self.state_lbl, f"background:{col};color:white;font-size:28px;"
                                  "font-weight:bold;border-radius:8px")
        age = self.cl.link_age
        set_text(self.link_lbl,
                 f"<b style='color:{'#1e8449' if link else '#c0392b'}'>"
                 f"{'OK' if link else 'LOST'}</b> ({'-' if age == float('inf') else f'{age:.1f} s'}"
                 f", bad frames {self.cl.dec.bad_frames})")
        cont = st.get("cont")
        set_text(self.cont_lbl, "n/a" if cont is None or not link else
                 ("<b style='color:#1e8449'>OK</b>" if cont
                  else "<b style='color:#c0392b'>OPEN</b>"))
        rec = st.get("rec") if link else ""
        rec_s = st.get("rec_s", 0)
        if st.get("daq_err"):
            set_text(self.rec_lbl, f"<b style='color:#c0392b'>DAQ ERROR: {st['daq_err']}</b>")
        else:
            set_text(self.rec_lbl, f"<b style='color:#c0392b'>● {rec} ({rec_s} s)</b>"
                     if rec else "off")
        set_text(self.ign_lbl, "none (external system)" if mode == "external" else
                 "<b style='color:#c0392b'>ENERGISED</b>" if st.get("ign") else "off")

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
            style_button(self.b_rec, "#34495e")
        self.b_rec.setEnabled(safe or (link and bool(rec) and state == "POSTFIRE"))

        # ---- ARM, or START TEST / STOP RECORDING toggle (external mode)
        if mode == "external":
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
                self.b_arm.setEnabled(safe and not rec)
        else:
            set_text(self.b_arm, "ARM")
            style_button(self.b_arm, "#d68910")
            self.b_arm.setEnabled(safe and self.chk_clear.isChecked())
        self.update_fire_button()
        self.post_burn.setEnabled(state not in ("ARMED", "COUNTDOWN", "FIRING", "WAITING",
                                                "POSTFIRE"))      # it is sent when arming
        self.b_tare.setEnabled(safe)
        self.b_voice.setEnabled(state in ("SAFE", "NO LINK"))
        stand_sensors = st.get("sensors", {})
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
        if state in ("COUNTDOWN", "FIRING"):
            self.countdown_lbl.show()
            rem = self.caller.remaining(time.monotonic())
            if rem is None:
                rem = st.get("countdown", 0)
            set_text(self.countdown_lbl, f"T - {max(0.0, rem):.1f}" if state == "COUNTDOWN"
                     else "IGNITION")
        else:
            self.countdown_lbl.hide()
        # after every completed test, make the operator re-confirm the range
        last = st.get("last_run")
        if last and self._last_seen_run not in (None, last):
            self.chk_clear.setChecked(False)
        if last:
            self._last_seen_run = last

        vals = st.get("vals") or []
        set_text(self.vals, "\n".join(f"{c['name']:<12}{v:>10.2f} {c.get('unit', '')}"
                                      for c, v in zip(self.chans, vals)))


# =================================================================== Analysis tab

class AnalysisTab(QtWidgets.QWidget):
    def __init__(self, cfg: dict):
        super().__init__()
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
        from matplotlib.figure import Figure

        self.cfg = cfg
        self.run = None
        self.res = None
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 4)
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

        self.info = TestInfoForm("Test data (edit, then Analyse)", after_burn=True)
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
        b_an = big_button("Analyse", "#1f618d", 40)
        b_an.clicked.connect(self.analyse)
        left.addWidget(b_an)
        self.table = QtWidgets.QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["Result", "Value"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.verticalHeader().hide()
        self.table.setMinimumHeight(260)
        left.addWidget(self.table, 1)
        self.b_sum = big_button("Save summary…  (PDF, LaTeX or Markdown)", "#117a65", 40)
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
        self.fig = Figure(figsize=(9, 6), layout="constrained")
        self.canvas = FigureCanvasQTAgg(self.fig)
        self.fig_br = Figure(figsize=(9, 6), layout="constrained")
        self.canvas_br = FigureCanvasQTAgg(self.fig_br)
        self.plots.addTab(self.canvas, "Thrust and pressure")
        self.plots.addTab(self.canvas_br, "Burn rate")
        self.plots.setTabVisible(1, False)
        self.chk_black = QtWidgets.QCheckBox("Black background")
        self.chk_black.setToolTip("On screen only: saved reports stay white, for printing")
        self.chk_black.setChecked(prefs.load("graphs").get("black") is True)
        self.chk_black.toggled.connect(self.set_black)
        self.plots.setCornerWidget(self.chk_black)
        self.draw()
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
        rows = summary_rows(self.res)
        self.table.setRowCount(len(rows))
        for i, (k, v) in enumerate(rows):
            self.table.setItem(i, 0, QtWidgets.QTableWidgetItem(k))
            self.table.setItem(i, 1, QtWidgets.QTableWidgetItem(v))
        self.table.resizeColumnsToContents()
        self.plots.setTabVisible(1, self.res.get("test_type") == "bates")
        self.draw()

    def set_black(self, on: bool):
        self.draw()
        try:
            prefs.save("graphs", {"black": on})
        except OSError:
            pass                              # it still works until the program closes

    def draw(self):
        black = self.chk_black.isChecked()
        if self.res:
            plot_analysis(self.res, self.run, fig=self.fig)
            if self.res.get("test_type") == "bates":
                plot_burn_rate(self.res, self.fig_br)
        for fig, canvas in ((self.fig, self.canvas), (self.fig_br, self.canvas_br)):
            set_background(fig, black)
            canvas.draw()

    def save_meta(self):
        if not self.run:
            return
        meta = self.info.get_meta()
        if not meta.get("test_type"):
            return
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
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
        from matplotlib.figure import Figure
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
        self.b_save = big_button("Save summary…  (PDF, LaTeX or Markdown)", "#117a65", 40)
        left.addWidget(self.b_save)

        right = QtWidgets.QVBoxLayout()
        lay.addLayout(right, 1)
        self.fig = Figure(figsize=(8, 5), layout="constrained")
        self.canvas = FigureCanvasQTAgg(self.fig)
        right.addWidget(self.canvas, 3)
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
                           "pressure (open it in the Analysis tab, set the test type "
                           "and grain, then 'Save the test data into the run file')")
                continue
            self.results[p] = res
            m = res.get("meta", {})
            it = QtWidgets.QListWidgetItem(
                f"{res.get('motor') or Path(p).stem}   {m.get('propellant', '')}   "
                f"Ø{mean_throat_mm(m.get('throat_mm'), m.get('throat_after_mm')) or 0:.2f} mm   {res['p_avg_abs_mpa']:.2f} MPa")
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
        from .burnrate import burn_table, combine, plot as plot_combined, summary_rows as rows
        use = [self.results[self.list.item(i).data(QtCore.Qt.ItemDataRole.UserRole)]
               for i in range(self.list.count())
               if self.list.item(i).checkState() == QtCore.Qt.CheckState.Checked]
        self.comb = None
        self.b_save.setEnabled(False)
        self.fig.clear()
        if not use:
            self.summary.setText("Add two or more characterisation burns.")
            self.table.setRowCount(0)
            self.canvas.draw()
            return
        try:
            self.comb = combine(use, self.pmin.value() or None, self.pmax.value() or None)
        except Exception as e:
            self.summary.setText(f"<b>{e}</b>")
            self.canvas.draw()
            return
        c = self.comb
        html = "<table>" + "".join(f"<tr><td>{k}&nbsp;&nbsp;</td><td><b>{v}</b></td></tr>"
                                   for k, v in rows(c)) + "</table>"
        html += "".join(f"<p style='color:#a04000'>{w}</p>" for w in c["warnings"])
        self.summary.setText(html)
        head, body = burn_table(c)
        self.table.setColumnCount(len(head))
        self.table.setHorizontalHeaderLabels(head)
        self.table.setRowCount(len(body))
        for i, r in enumerate(body):
            for j, v in enumerate(r):
                self.table.setItem(i, j, QtWidgets.QTableWidgetItem(v))
        self.table.resizeColumnsToContents()
        plot_combined(c, self.fig)
        set_background(self.fig, prefs.load("graphs").get("black") is True)
        self.canvas.draw()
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


# =================================================================== main window

class MainWindow(QtWidgets.QMainWindow):
    def __init__(self, cfg: dict, client: StationClient):
        super().__init__()
        self.cl = client
        self.setWindowTitle("Static Fire Ground Station")
        self.bridge = Bridge()
        client.on_status.append(self.bridge.status.emit)
        client.on_telem.append(self.bridge.telem.emit)
        client.on_event.append(self.bridge.event.emit)
        self.tabs = QtWidgets.QTabWidget()
        self.analysis = AnalysisTab(cfg)
        self.test = TestTab(cfg, client, self.bridge, self)
        self.tabs.addTab(self.test, "Test / Live")
        self.tabs.addTab(self.analysis, "Analysis")
        self.setCentralWidget(self.tabs)
        scr = QtGui.QGuiApplication.primaryScreen()
        g = scr.availableGeometry() if scr is not None else QtCore.QRect(0, 0, 1400, 900)
        self.resize(min(1400, int(g.width() * 0.95)), min(900, int(g.height() * 0.92)))
        m = self.menuBar().addMenu("File")
        self.menuBar().addMenu("Voice").addAction("Choose voice and timing…",
                                                  self.test.choose_voice)
        cfg_path = cfg.get("_config_path", "")

        def open_path(p):
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(p)))
        if cfg_path:
            m.addAction("Open config file", lambda: open_path(cfg_path))
            m.addAction("Show config folder", lambda: open_path(Path(cfg_path).parent))
        m.addAction("Show data folder", lambda: open_path(cfg["station"]["data_dir"]))
        m.addSeparator()
        direct = cfg.get("_direct", False)
        if direct:
            m.addAction("Back to the radio link", lambda: self.switch_mode(False))
        else:
            m.addAction("Record from a T7 on this computer…", lambda: self.switch_mode(True))
        self.cfg_path = cfg.get("_user_config", cfg_path)
        note = "T7 on this computer, no radio.   " if direct else ""
        if cfg_path:
            self.statusBar().showMessage(f"{note}Config: {cfg_path}   (restart after editing)")

    def switch_mode(self, direct: bool) -> None:
        """Restart the program in direct mode (T7 on this computer) or radio mode."""
        if direct and QtWidgets.QMessageBox.question(
                self, "T7 on this computer",
                "Connect the T7 to this computer by USB or network cable first.\n\n"
                "This mode only records. Your separate ignition system fires the motor, "
                "and this program cannot stop it.\n\nThe station will restart.") != \
                QtWidgets.QMessageBox.StandardButton.Yes:
            return
        if self.close():
            restart(direct, self.cfg_path)

    def closeEvent(self, ev):
        st = self.cl.status.get("state")
        if self.cl.link_ok and st not in (None, "SAFE"):
            if QtWidgets.QMessageBox.question(
                    self, "Quit", f"Stand is {st}. Send ABORT and quit?") != \
                    QtWidgets.QMessageBox.StandardButton.Yes:
                ev.ignore()
                return
            try:
                self.cl.abort()
            except Exception:
                pass
        self.cl.stop()
        ev.accept()


def restart(direct: bool, config: str) -> None:
    args = [] if getattr(sys, "frozen", False) else ["-m", "staticfire.station"]
    args += (["--direct"] if direct else []) + (["--config", config] if config else [])
    QtCore.QProcess.startDetached(sys.executable, args, str(Path.cwd()))


def main(argv=None, default_config: str | None = None) -> None:
    ap = argparse.ArgumentParser(description="Static fire ground station")
    ap.add_argument("--config", default=default_config or "config.toml")
    ap.add_argument("--analyse", help="open a run file straight into the Analysis tab")
    ap.add_argument("--direct", action="store_true",
                    help="T7 connected to this computer: record only, no radio, no firing")
    ap.add_argument("--connection", choices=["ANY", "USB", "ETHERNET", "WIFI"],
                    help="with --direct: how the T7 is connected")
    ap.add_argument("--device", help="with --direct: T7 serial number or IP address")
    ap.add_argument("--sim", action="store_true", help="with --direct: simulate the T7")
    a, _ = ap.parse_known_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = QtWidgets.QApplication(sys.argv)
    if a.direct:
        from . import direct
        sys.exit(direct.run(app, a.config, a.sim, a.connection, a.device))
    try:
        cfg = load_config(a.config)
    except Exception as e:
        QtWidgets.QMessageBox.critical(None, "Config", f"{a.config}:\n{e}")
        sys.exit(1)
    try:
        client = StationClient(cfg)
    except Exception as e:                  # e.g. the radio isn't plugged in
        box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Critical, "Radio",
                                    f"Cannot open the radio link:\n{e}")
        box.addButton(QtWidgets.QMessageBox.StandardButton.Close)
        b = box.addButton("Record from a T7 on this computer",
                          QtWidgets.QMessageBox.ButtonRole.ActionRole)
        box.exec()
        if box.clickedButton() is b:
            restart(True, a.config)
        sys.exit(1)
    client.start()
    w = MainWindow(cfg, client)
    if a.analyse:
        w.analysis.load(a.analyse)
        w.tabs.setCurrentWidget(w.analysis)
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
