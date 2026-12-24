"""The Calibration tab: known loads in, the sensor's scale and offset out."""
from __future__ import annotations

import threading
import time

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtWidgets

from . import calibration, theme, units
from .dashboard import caption, set_style, set_text
from .station_client import StationClient

CHECK_PCT = 5.0            # further than this from the config's value: ask first
LOW_PCT = 10.0             # highest load below this part of the range: say so


class CalibrationTab(QtWidgets.QScrollArea):
    answer = QtCore.pyqtSignal(str, object, object)

    def __init__(self, cfg: dict, client: StationClient):
        super().__init__()
        self.cfg, self.cl = cfg, client
        self.channels = {c["name"]: c for c in cfg["channels"] if c.get("sensor")}
        self.points: list[tuple[float, float, str]] = []      # load, volts, as it was entered
        self.result: dict | None = None
        self.now: dict = {}                                   # last answer of the stand
        self.busy: set[str] = set()
        self.setWidgetResizable(True)
        self.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        w = QtWidgets.QWidget()
        self.setWidget(w)
        cols = QtWidgets.QHBoxLayout(w)
        cols.setContentsMargins(0, 8, 0, 0)
        cols.setSpacing(16)
        left, right = QtWidgets.QVBoxLayout(), QtWidgets.QVBoxLayout()
        cols.addLayout(left, 1)
        cols.addLayout(right, 1)

        box = QtWidgets.QGroupBox("1. Sensor")
        g = QtWidgets.QGridLayout(box)
        self.channel = QtWidgets.QComboBox()
        self.channel.addItems(self.channels)
        self.volts = QtWidgets.QLabel("–")
        f = self.volts.font()
        f.setPointSize(26)
        f.setBold(True)
        self.volts.setFont(f)
        self.live = QtWidgets.QLabel()
        self.used = QtWidgets.QLabel()
        self.used.setWordWrap(True)
        self.b_ours = QtWidgets.QPushButton()
        self.b_ours.hide()
        self.b_reset = QtWidgets.QPushButton("Back to the config's values")
        g.addWidget(self.channel, 0, 0, 1, 2)
        g.addWidget(self.volts, 1, 0)
        g.addWidget(self.live, 1, 1)
        g.addWidget(self.used, 2, 0, 1, 2)
        g.addWidget(self.b_ours, 3, 0, 1, 2)
        g.addWidget(self.b_reset, 4, 0, 1, 2)
        g.setColumnStretch(1, 1)
        left.addWidget(box)

        box = QtWidgets.QGroupBox("2. Readings")
        g = QtWidgets.QGridLayout(box)
        self.help = QtWidgets.QLabel()
        self.help.setWordWrap(True)
        self.load = QtWidgets.QDoubleSpinBox()
        self.load.setRange(-1e6, 1e6)
        self.load.setDecimals(3)
        self.unit = QtWidgets.QComboBox()
        self.b_add = QtWidgets.QPushButton("Take reading")
        self.message = QtWidgets.QLabel()
        self.message.setWordWrap(True)
        self.message.hide()
        self.table = QtWidgets.QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Load", "Voltage", "Error"])
        self.table.horizontalHeader().setSectionResizeMode(
            QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(
            0, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setMinimumHeight(190)
        self.b_del = QtWidgets.QPushButton("Remove selected")
        self.b_clear = QtWidgets.QPushButton("Clear all")
        g.addWidget(self.help, 0, 0, 1, 3)
        g.addWidget(self.load, 1, 0)
        g.addWidget(self.unit, 1, 1)
        g.addWidget(self.b_add, 1, 2)
        g.addWidget(self.message, 2, 0, 1, 3)
        g.addWidget(self.table, 3, 0, 1, 3)
        g.addWidget(self.b_del, 4, 0, 1, 2)
        g.addWidget(self.b_clear, 4, 2)
        g.setColumnStretch(0, 1)
        g.setColumnStretch(2, 1)
        left.addWidget(box)
        left.addStretch(1)

        box = QtWidgets.QGroupBox("3. Result")
        v = QtWidgets.QVBoxLayout(box)
        self.graph = pg.PlotWidget()
        self.graph.setMinimumHeight(260)
        self.graph.setMouseEnabled(False, False)
        self.graph.setMenuEnabled(False)
        self.graph.hideButtons()
        self.graph.showGrid(x=True, y=True, alpha=0.25)
        for side in ("left", "bottom"):
            self.graph.getAxis(side).enableAutoSIPrefix(False)
        self.graph.setLabel("bottom", "Voltage [V]")
        self.line = self.graph.plot(pen=pg.mkPen("#5dade2", width=2))
        self.dots = self.graph.plot(pen=None, symbol="o", symbolSize=9, symbolBrush="#f2561b",
                                    symbolPen=None)
        self.text = QtWidgets.QLabel()
        self.text.setWordWrap(True)
        self.note = QtWidgets.QLabel()
        self.note.setWordWrap(True)
        self.b_save = QtWidgets.QPushButton("Save and use this calibration")
        self.b_save.setMinimumHeight(44)
        v.addWidget(self.graph)
        v.addWidget(caption("Calibration from these readings"))
        v.addWidget(self.text)
        v.addWidget(self.note)
        v.addWidget(self.b_save)
        right.addWidget(box)
        right.addStretch(1)

        self.channel.currentTextChanged.connect(self.channel_changed)
        self.b_add.clicked.connect(self.take)
        self.b_del.clicked.connect(self.remove)
        self.b_clear.clicked.connect(self.clear)
        self.b_save.clicked.connect(self.save)
        self.b_reset.clicked.connect(self.reset)
        self.b_ours.clicked.connect(self.use_ours)
        self.answer.connect(self.on_answer)
        self.timer = QtCore.QTimer(self, interval=1000, timeout=self.poll)
        if self.channels:
            self.channel_changed()

    # ------------------------------------------------------------ the stand
    def showEvent(self, e):
        self.style_graph()
        self.timer.start()
        self.poll()
        super().showEvent(e)

    def hideEvent(self, e):
        self.timer.stop()
        super().hideEvent(e)

    def ready(self) -> bool:
        st = self.cl.status
        return self.cl.link_ok and st.get("state") == "SAFE" and not st.get("daq_err")

    def ask(self, tag: str, *args, **kw) -> None:
        """A command in a thread; its answer comes to on_answer()."""
        if tag in self.busy:
            return
        self.busy.add(tag)
        extra = {"channel": self.channel.currentText(), **kw.pop("extra", {})}

        def work():
            try:
                ack, err = self.cl.command(*args, **kw), None
            except Exception as e:
                ack, err = None, e
            try:
                self.answer.emit(tag, (ack, extra), err)
            except RuntimeError:                  # the page was closed meanwhile
                pass
        threading.Thread(target=work, daemon=True).start()

    def poll(self) -> None:
        if self.ready():
            self.ask("live", "cal_read", channel=self.channel.currentText())
        else:
            self.now = {}
            st = self.cl.status
            self.refresh(st.get("daq_err") if self.cl.link_ok and st.get("daq_err") else
                         "Only while the stand is SAFE" if self.cl.link_ok else
                         "No connection to the stand")

    def on_answer(self, tag: str, got, err) -> None:
        self.busy.discard(tag)
        ack, extra = got
        if tag in ("live", "take") and extra["channel"] != self.channel.currentText():
            return                                # another one was chosen meanwhile
        if err is not None:
            if tag == "live":
                self.now = {}
                self.refresh(str(err).removeprefix("cal_read: "))
            else:
                self.say(str(err).split(": ", 1)[-1], "bad")
                self.refresh()
            return
        if tag in ("live", "take"):
            if self.now and self.now["sensor"] != ack["sensor"] or \
                    self.points and self.points_of != ack["sensor"]:
                self.clear()                      # the readings were of another sensor
                self.say("Another sensor was chosen: the readings were cleared.", "warn")
                self.now = ack
                self.sensor_changed()
                if tag == "take":
                    return
            self.now = ack
            if tag == "take":
                self.add(extra["load"], ack, extra["text"])
        elif tag == "save":
            name, cal = extra["sensor"], extra["cal"]
            where = "on the stand"
            try:                                  # for a T7 connected to this computer
                calibration.store(self.cfg, name, cal, save=ack["saved"])
            except OSError as e:
                where += f" (but not on this computer: {e})"
            self.points = []
            self.show_points()
            self.say((f"Saved {where}. " if ack["saved"] else "In use, but the simulator "
                      "doesn't save it. ") + "Take the load off, then press Tare sensors.", "ok")
            self.poll()
        self.refresh()

    # ------------------------------------------------------------ readings
    def sensor(self) -> dict:
        name = self.now.get("sensor") or self.cl.status.get("sensors", {}).get(
            self.channel.currentText()) or self.channels[self.channel.currentText()]["sensor"]
        return {**self.cfg["sensors"][name], "name": name}

    def channel_changed(self, *_) -> None:
        self.now = {}
        self.clear()
        self.say("")
        self.sensor_changed()
        if self.isVisible():
            self.poll()

    def sensor_changed(self) -> None:
        u = self.sensor()["unit"]
        self.unit.clear()
        self.unit.addItems(calibration.ENTRY_UNITS.get(u, {u: 1.0}))
        if units.imperial():
            self.unit.setCurrentText({"N": "lb", "bar": "psi"}.get(u, u))
        self.graph.setLabel("left", f"Load [{units.name(u)}]")
        self.help.setText(
            "Take the first reading with nothing on it (0). Then put on a known weight, centred, "
            "let it settle and take the next. Use the heaviest weights you can." if u == "N" else
            "Take the first reading without pressure (0). Then apply known pressures above air "
            "pressure, read from a reference gauge, and take a reading at each." if u == "bar" else
            "Take a reading at two or more known values, as far apart as you can.")
        self.show_points()

    def take(self) -> None:
        name = self.unit.currentText()
        x = self.load.value()
        u = self.sensor()["unit"]
        self.say("")
        self.ask("take", "cal_read", channel=self.channel.currentText(), extra={
            "load": x * calibration.ENTRY_UNITS.get(u, {}).get(name, 1.0), "text": f"{x:g} {name}"})
        self.refresh()

    def add(self, load: float, r: dict, text: str) -> None:
        if r["limit"]:
            self.say("The input is at the end of its range: overloaded, or a wiring fault. "
                     "Not taken.", "bad")
        elif not r["steady"]:
            self.say("The voltage is still changing. Wait until it is steady, then take the "
                     "reading again.", "warn")
        elif len(self.points) >= calibration.MAX_POINTS:
            self.say(f"{calibration.MAX_POINTS} readings is the most it can use.", "warn")
        else:
            self.points_of = r["sensor"]
            self.points.append((load, r["v"], text))
            self.show_points()

    def remove(self) -> None:
        for row in sorted({i.row() for i in self.table.selectedIndexes()}, reverse=True):
            del self.points[row]
        self.show_points()

    def clear(self) -> None:
        self.points = []
        self.points_of = ""
        self.show_points()

    def show_points(self) -> None:
        sen = self.sensor()
        u, rng = sen["unit"], self.channels[self.channel.currentText()]["range_v"]
        self.result, why = None, ""
        try:
            self.result = calibration.fit([p[:2] for p in self.points], rng)
        except ValueError as e:
            why = str(e)
        errors = self.result["errors"] if self.result and len(self.points) > 2 else None
        self.table.setRowCount(len(self.points))
        for i, (load, v, text) in enumerate(self.points):
            same = text.split()[-1] == units.name(u)
            for k, s in enumerate((text if same else f"{text}  =  {units.text(load, u, 1)}",
                                   f"{v:.4f} V", self.diff(errors[i], u) if errors else "–")):
                self.table.setItem(i, k, QtWidgets.QTableWidgetItem(s))
        f = np.array([units.value(p[0], u) for p in self.points], float)
        v = np.array([p[1] for p in self.points], float)
        self.dots.setData(v, f)
        note, colour = "", "warn"
        if self.result:
            r = self.result
            ends = np.array([v.min(), v.max()])
            self.line.setData(ends, units.value((ends - r["offset_v"]) * r["scale"], u))
            nominal = sen.get("nominal", sen)["scale"]
            self.off = 100 * (r["scale"] / nominal - 1)
            full = abs(nominal) * rng
            text = (f"<b>{units.number(r['scale'], u, 3)} {units.name(u)} per volt</b>, "
                    f"{self.off:+.2f} % from the config's {units.number(nominal, u, 3)}<br>"
                    f"Voltage without load: {r['offset_v']:.4f} V")
            if errors:
                worst = max(map(abs, errors))
                text += (f"<br>Largest distance from the line: {units.text(worst, u, 2)} "
                         f"({100 * worst / full:.2f} % of full range)")
            top = 100 * max(abs(p[0]) for p in self.points) / full
            if abs(self.off) > CHECK_PCT:
                note, colour = (f"That is {abs(self.off):.0f} % away from what the config says. "
                                "Check the loads, their unit, the wiring, and that the right "
                                "sensor is selected."), "bad"
            elif top < LOW_PCT:
                note = (f"Your highest load is only {top:.1f} % of the sensor's range, so small "
                        "errors grow at high loads. For a new sensor, the maker's test report is "
                        "probably more accurate: use this as a check.")
            elif not errors:
                note = "A third reading would show whether they are on one line."
        else:
            self.line.setData([], [])
            text = why
        self.text.setText(text)
        self.note.setText(note)
        self.note.setVisible(bool(note))
        set_style(self.note, f"color:{theme.c(colour)}")
        self.refresh()

    @staticmethod
    def diff(x: float, u: str) -> str:
        if u.lower() in ("degc", "°c"):              # a difference: without the 32 °F
            return f"{x * (1.8 if units.imperial() else 1):+.2f} {units.name(u)}"
        return f"{float(units.value(x, u)):+.{units.decimals(2, u)}f} {units.name(u)}"

    # ------------------------------------------------------------ save
    def confirm(self, title: str, text: str) -> bool:
        B = QtWidgets.QMessageBox
        return B.question(self, title, text) == B.StandardButton.Yes

    def send(self, name: str, cal: dict | None) -> None:
        self.say("")
        self.ask("save", "cal_set", sensor=name, cal=cal, extra={"sensor": name, "cal": cal})
        self.refresh()

    def save(self) -> None:
        r, sen = self.result, self.sensor()
        if r is None or self.points_of != sen["name"]:
            return
        if abs(self.off) > CHECK_PCT and not self.confirm(
                "Calibration", f"This is {abs(self.off):.0f} % away from the value in the "
                f"config. Thrust or pressure will be wrong if a reading is wrong.\n\n"
                f"Use it for {sen['name']} anyway?"):
            return
        self.send(sen["name"], {
            "scale": r["scale"], "offset_v": r["offset_v"], "unit": sen["unit"],
            "date": time.strftime("%Y-%m-%d %H:%M"),
            "points": [[round(f, 4), round(v, 6)] for f, v, _ in self.points]})

    def reset(self) -> None:
        name = self.sensor()["name"]
        if self.confirm("Calibration", f"Remove the calibration of {name} and use the values "
                                       "of the config file again?"):
            self.send(name, None)

    def ours(self) -> dict | None:
        """This computer's calibration, if it is newer than the one the stand uses."""
        sen = self.sensor()
        cal = sen.get("calibrated")
        if not cal or not self.now or cal["date"] <= self.now["date"] or \
                (sen["scale"], sen["offset_v"]) == (self.now["scale"], self.now["offset_v"]):
            return None
        return {"scale": sen["scale"], "offset_v": sen["offset_v"], "unit": sen["unit"], **cal}

    def use_ours(self) -> None:
        cal = self.ours()
        if cal:
            self.send(self.sensor()["name"], cal)

    # ------------------------------------------------------------ show
    def say(self, text: str, colour: str = "text") -> None:
        self.message.setText(text)
        self.message.setVisible(bool(text))
        set_style(self.message, f"color:{theme.c(colour)};font-weight:bold")

    def refresh(self, why: str = "") -> None:
        n, sen = self.now, self.sensor()
        u = sen["unit"]
        set_text(self.volts, f"{n['v']:.4f} V" if n else "–")
        if not n:
            state, colour = why or "", "muted"
        elif n["limit"]:
            state, colour = "at the end of the input's range:\noverloaded or a wiring fault", "bad"
        elif n["steady"]:
            state, colour = "steady", "ok"
        else:
            state, colour = "changing", "warn"
        set_text(self.live, state)
        set_style(self.live, f"color:{theme.c(colour)}")
        used = f"Sensor: <b>{sen['name']}</b> (change it under Test setup and runs)"
        if n:
            used += (f"<br>In use: {units.number(n['scale'], u, 3)} {units.name(u)} per volt, "
                     + (f"calibrated {n['date']}" if n["date"] else "from the config"))
        both = [c for c, s in self.cl.status.get("sensors", {}).items() if s == sen["name"]]
        if len(both) > 1:
            used += (f"<br>{' and '.join(both)} both use {sen['name']}: a calibration changes "
                     "both. For two real sensors, give each its own name in the config.")
        set_text(self.used, used)
        ours = self.ours()
        self.b_ours.setVisible(ours is not None)
        if ours:
            set_text(self.b_ours, f"Use this computer's newer calibration ({ours['date']})")
        ok = bool(n) and not self.busy & {"take", "save"}
        free = ok and not self.cl.status.get("rec")
        set_text(self.b_add, "Reading ..." if "take" in self.busy else "Take reading")
        self.b_add.setEnabled(ok)
        self.b_save.setEnabled(free and self.result is not None)
        set_style(self.b_save, "QPushButton{background:%s;color:white;font-weight:bold;"
                               "border:none}" % theme.c("accent")
                  if self.b_save.isEnabled() else "")
        self.b_ours.setEnabled(free)
        self.b_reset.setVisible(bool(n.get("date")))
        self.b_reset.setEnabled(free)
        self.b_del.setEnabled(bool(self.points))
        self.b_clear.setEnabled(bool(self.points))

    def style_graph(self) -> None:
        self.graph.setBackground(theme.c("field"))
        for side in ("left", "bottom"):
            ax = self.graph.getAxis(side)
            ax.setPen(theme.c("muted"))
            ax.setTextPen(theme.c("text"))

    def units_changed(self) -> None:
        self.sensor_changed()
