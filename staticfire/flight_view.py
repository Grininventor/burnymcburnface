"""The rocket in the air: the "Flight" tab of the Launch page, and its settings."""
from __future__ import annotations

import math
import time

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtWidgets

from . import altus, prefs, theme, units, weather
from .altus import BOOST, DROGUE, IDLE, LANDED, MAIN, PAD
from .dashboard import HeaderCell, TestCard, caption, set_style, set_text
from .sitemap import SiteMap

SAYS = {altus.STARTUP: "Starting up", IDLE: "Not ready to fly. Stand it upright, then switch it "
        "off and on again", PAD: "Ready, waiting for lift-off", BOOST: "Motor burning",
        altus.FAST: "Motor burnt out, fast", altus.COAST: "Coasting to apogee",
        DROGUE: "Apogee passed, coming down", MAIN: "Below the main parachute's height",
        LANDED: "Landed"}
COLORS = {IDLE: "bad", PAD: "ok", LANDED: "ok"}


def load_settings() -> dict:
    s, d = prefs.load("altus"), dict(altus.DEFAULTS)
    try:
        if 100 <= float(s.get("mhz", 0)) <= 1000:
            d["mhz"] = float(s["mhz"])
    except (TypeError, ValueError):
        pass
    if s.get("rate") in altus.RATES:
        d["rate"] = s["rate"]
    if isinstance(s.get("port"), str):
        d["port"] = s["port"]
    return d


def problems(r: altus.Rocket, now: float) -> list[str]:
    """What to look at before launch."""
    n, out = r.now, []
    if now - r.last > altus.STALE_S:
        out.append("no signal")
    if r.state == IDLE:
        out.append("not ready to fly (IDLE)")
    if "battery" in n and n["battery"] < altus.BATTERY_LOW:
        out.append("battery low")
    for key, name in (("apogee_v", "apogee"), ("main_v", "main")):
        if key in n and n[key] < altus.IGNITER_OK and r.state in (IDLE, PAD):
            out.append(f"{name} igniter open")
    if not n.get("fix"):
        out.append("no GPS position")
    return out


class FlightView(QtWidgets.QWidget):
    def __init__(self, tele: altus.Telemetry):
        super().__init__()
        self.tele = tele
        self.serial: int | None = None       # the rocket shown
        self.look = None
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(0, 10, 0, 0)
        outer.setSpacing(12)
        row = QtWidgets.QHBoxLayout()
        self.pick = QtWidgets.QComboBox()
        self.pick.setMinimumWidth(180)
        self.pick.activated.connect(lambda _: self.choose(self.pick.currentData()))
        self.note = QtWidgets.QLabel()
        self.note.setWordWrap(True)
        self.b_sim = QtWidgets.QPushButton()
        self.b_sim.clicked.connect(self.toggle_sim)
        row.addWidget(self.pick)
        row.addWidget(self.note, 1)
        row.addWidget(self.b_sim)
        for b in (self.pick, self.b_sim):
            b.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)        # Space must only fire
        outer.addLayout(row)
        self.empty = QtWidgets.QWidget()
        outer.addWidget(self.empty, 1)
        self.body = QtWidgets.QWidget()
        outer.addWidget(self.body, 1)
        lay = QtWidgets.QVBoxLayout(self.body)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)

        strip = QtWidgets.QFrame()
        strip.setObjectName("panel")
        sl = QtWidgets.QHBoxLayout(strip)
        sl.setContentsMargins(0, 0, 0, 0)
        self.cells = {}
        for key, text in (("signal", "Signal"), ("battery", "Battery"), ("apogee", "Apogee igniter"),
                          ("main", "Main igniter"), ("gps", "GPS")):
            self.cells[key] = c = HeaderCell(text)
            sl.addWidget(c, 1)
        lay.addWidget(strip)

        top = QtWidgets.QHBoxLayout()
        top.setSpacing(12)
        lay.addLayout(top, 3)
        left = QtWidgets.QVBoxLayout()
        left.setSpacing(12)
        top.addLayout(left, 3)
        card = QtWidgets.QFrame()
        card.setObjectName("card")
        cl = QtWidgets.QVBoxLayout(card)
        self.state, self.sub = QtWidgets.QLabel(), QtWidgets.QLabel()
        for x in (self.state, self.sub):
            x.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
            x.setWordWrap(True)
            cl.addWidget(x)
        card.setMinimumHeight(110)
        left.addWidget(card, 1)
        grid = QtWidgets.QGridLayout()
        grid.setSpacing(12)
        left.addLayout(grid, 1)
        self.cards = {}
        for i, (key, text) in enumerate((("height", "Height"), ("speed", "Vertical speed"),
                                         ("accel", "Acceleration"), ("away", "From the pad"))):
            self.cards[key] = c = TestCard(text)
            grid.addWidget(c, i // 2, i % 2)
        self.map = SiteMap()
        self.map.b_mid.setToolTip("Back to the rocket")
        self.map.nothing = "The map shows here once the rocket has a GPS position"
        top.addWidget(self.map, 3)

        pg.setConfigOptions(antialias=True)
        self.graph = pg.PlotWidget()
        self.graph.setMinimumHeight(130)
        self.graph.setMenuEnabled(False)
        self.graph.showGrid(x=True, y=True, alpha=0.25)
        for side in ("left", "bottom"):
            self.graph.getAxis(side).enableAutoSIPrefix(False)
        self.graph.getPlotItem().getViewBox().setLimits(minYRange=10)
        self.curve = self.graph.plot(pen=pg.mkPen("#ff7a3d", width=2))
        lay.addWidget(self.graph, 2)

        box = QtWidgets.QFrame()
        box.setObjectName("panel")
        bl = QtWidgets.QHBoxLayout(box)
        bl.setContentsMargins(14, 8, 14, 9)
        col = QtWidgets.QVBoxLayout()
        col.setSpacing(2)
        bl.addLayout(col, 1)
        col.addWidget(caption("Last position of the rocket"))
        self.pos, self.file = QtWidgets.QLabel(), QtWidgets.QLabel()
        self.pos.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        set_style(self.pos, "font-size:20px;font-weight:500")
        self.file.setObjectName("muted")
        self.file.setWordWrap(True)
        col.addWidget(self.pos)
        col.addWidget(self.file)
        self.b_copy = QtWidgets.QPushButton("Copy")
        self.b_copy.setToolTip("Copy the coordinates, to find the rocket with your phone")
        self.b_copy.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.b_copy.clicked.connect(lambda: QtWidgets.QApplication.clipboard().setText(
            self.pos.text()))
        bl.addWidget(self.b_copy, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(box)

    # ---- which rocket
    def toggle_sim(self) -> None:
        self.tele.start(sim=not self.tele.sim)
        self.serial = None
        self.refresh()

    def choose(self, serial: int) -> None:
        self.serial = serial
        self.map.trail = []
        self.map.stand = None
        self.map.followed = True
        self.refresh()

    def rocket(self) -> altus.Rocket | None:
        """Call with the lock held."""
        rs = self.tele.rockets
        if self.serial not in rs:
            self.serial = next(iter(rs), None)
        return rs.get(self.serial)

    def line(self) -> tuple[str, str]:
        """The rocket in one line and its colour, for the Pad tab; "" if none is heard."""
        with self.tele.lock:
            r = self.rocket()
            if r is None:
                return "", "muted"
            bad = problems(r, time.monotonic())
            name = altus.STATES[r.state] if r.state is not None and r.state < 11 else "–"
            text = f"{'SIMULATED ' if self.tele.sim else ''}Rocket {r.name()}: {name}"
            if bad:
                return f"● {text}, " + ", ".join(bad), "bad" if r.state == IDLE else "warn"
            return f"● {text}, battery, igniters and GPS OK" if "apogee_v" in r.now \
                else f"● {text}, GPS OK", "ok"

    # ---- drawing
    def _colours(self) -> None:
        look = (theme.c("bg"), units.imperial())
        if look == self.look:
            return
        self.look = look
        self.graph.setBackground(theme.c("bg"))
        for side in ("left", "bottom"):
            self.graph.getAxis(side).setPen(theme.c("line"))
            self.graph.getAxis(side).setTextPen(theme.c("text"))
        self.graph.setLabel("left", f"Height [{units.name('m')}]")

    def refresh(self) -> None:
        t = self.tele
        set_text(self.b_sim, "Stop the simulation" if t.sim else "Try a simulated flight")
        with t.lock:
            r = self.rocket()
            names = [(x.name(), s) for s, x in t.rockets.items()]
            have = r is not None
            if have:
                self._show(r)
            path = t.logs[r.serial].path.name if have and r.serial in t.logs else ""
        self.b_sim.setVisible(t.sim or not have)
        if [(self.pick.itemText(i), self.pick.itemData(i)) for i in range(self.pick.count())] \
                != names:
            self.pick.clear()
            for n, s in names:
                self.pick.addItem(n, s)
        self.pick.setCurrentIndex(self.pick.findData(self.serial))
        self.pick.setVisible(have)
        self.body.setVisible(have)
        self.empty.setVisible(not have)
        if have or t.connected:
            text = t.status + ("" if have else ". No rocket heard yet: check the frequency and data "
                                               "rate in Settings, and that its altimeter is on.")
        else:
            text = t.status + (". Plug an Altus Metrum TeleDongle into this computer to follow a "
                               "TeleMetrum, TeleMega or TeleMini. If AltosUI is open, close it "
                               "first.")
        set_text(self.note, text)
        set_style(self.note, f"color:{theme.c('warn')};font-weight:bold" if t.sim else
                  f"color:{theme.c('muted')}")
        set_text(self.file, f"Not saved: {t.log_error}" if t.log_error else f"Saved in {path}")
        set_style(self.file, f"color:{theme.c('bad')}" if t.log_error else "")

    def _show(self, r: altus.Rocket) -> None:
        n, cell = r.now, self.cells
        age = time.monotonic() - r.last
        if age > altus.STALE_S:
            cell["signal"].set(f"LOST {age:.0f} s" if age < 600 else "LOST", "warn", True)
        else:
            cell["signal"].set(f"{n['rssi']:.0f} dBm", "ok", True)
        if "battery" in n:
            low = n["battery"] < altus.BATTERY_LOW
            cell["battery"].set(f"{n['battery']:.2f} V", "warn" if low else "ok", True)
        else:
            cell["battery"].set("–", "muted")
        for key, src, fired in (("apogee", "apogee_v", DROGUE), ("main", "main_v", MAIN)):
            if src not in n:
                cell[key].set("–", "muted")
            elif n[src] >= altus.IGNITER_OK:
                cell[key].set("OK", "ok", True)
            elif r.state is not None and fired <= r.state <= LANDED:
                cell[key].set("open (fired)", "text")
            else:
                cell[key].set("OPEN", "bad", True)
        if n.get("fix"):
            cell["gps"].set(f"{n['sats']} satellites", "ok", True)
        else:
            cell["gps"].set("no position", "warn", True)

        s = r.state
        t = r.flight_time()
        set_text(self.state, altus.STATES[s] if s is not None and s < len(altus.STATES) else "–")
        set_style(self.state, "font-size:46px;font-weight:bold;"
                              f"color:{theme.c(COLORS.get(s, 'accent'))}")
        set_text(self.sub, SAYS.get(s, "") + ("" if t is None or not r.flying() else
                                              f"   ·   T+ {t:.0f} s"))
        set_style(self.sub, "font-size:16px")

        def put(key, src, unit, dec, sub):
            on = src in n
            self.cards[key].set_values(units.number(n[src], unit, dec) if on else "–",
                                       units.name(unit) if on else "", sub, on)
        put("height", "height", "m", 0, "" if r.max_height is None else
            f"highest {units.text(r.max_height, 'm', 0)}")
        put("speed", "speed", "m/s", 1, "" if r.max_speed is None else
            f"fastest {units.text(r.max_speed, 'm/s', 1)}")
        on = "accel" in n
        self.cards["accel"].set_values(f"{n['accel'] / 9.80665:.1f}" if on else "–",
                                       "g" if on else "", "" if r.max_accel is None else
                                      f"highest {r.max_accel / 9.80665:.1f} g", on)
        pos = r.position()
        if pos and r.pad:
            d, b = altus.distance_bearing(r.pad, pos)
            self.cards["away"].set_values(units.number(d, "m", 0), units.name("m"),
                                          f"towards {weather.compass(b)} ({b:.0f}°)" if d > 5
                                          else "", True)
        else:
            self.cards["away"].set_values("–", "", "", False)

        self.map.trail, self.map.pad = list(r.trail), r.pad if r.boost is not None else None
        self.map.show_position({"lat": pos[0], "lon": pos[1]} if pos else {})
        self.map.update()
        set_text(self.pos, f"{pos[0]:.6f}, {pos[1]:.6f}" if pos else "–")
        self.b_copy.setVisible(pos is not None)

        self._colours()
        h = np.array(r.hist, float).reshape(-1, 3)
        zero = r.clock if r.boost is None else r.boost
        if r.boost is None:                  # only the last minute on the pad
            h = h[h[:, 0] > r.clock - 60]
        else:
            h = h[h[:, 0] > r.boost - 5]
        self.graph.setLabel("bottom", "seconds" if r.boost is None else
                            "seconds since lift-off")
        self.curve.setData(h[:, 0] - zero, units.value(h[:, 1], "m"))


class RocketSettings(QtWidgets.QWidget):
    """Frequency, data rate and receiver."""

    def __init__(self, tele: altus.Telemetry):
        super().__init__()
        self.tele = tele
        f = QtWidgets.QFormLayout(self)
        f.setContentsMargins(0, 0, 0, 0)
        f.setVerticalSpacing(10)
        s = tele.settings
        self.mhz = QtWidgets.QDoubleSpinBox(minimum=400, maximum=470, decimals=3, singleStep=0.1,
                                            value=s["mhz"], suffix=" MHz", keyboardTracking=False)
        self.rate = QtWidgets.QComboBox()
        for r in altus.RATES:
            self.rate.addItem(f"{r} baud" + ("  (usual)" if r == 38400 else ""), r)
        self.rate.setCurrentIndex(self.rate.findData(s["rate"]))
        self.port = QtWidgets.QLineEdit(s["port"], placeholderText="Automatic (first TeleDongle "
                                                                   "found)")
        f.addRow("Frequency", self.mhz)
        f.addRow("Data rate", self.rate)
        f.addRow("Receiver port", self.port)
        info = QtWidgets.QLabel("Use the same frequency and data rate as the altimeter. To "
                                "change the altimeter itself, use the Altimeter page.")
        info.setObjectName("muted")
        info.setWordWrap(True)
        f.addRow(info)
        self.mhz.valueChanged.connect(self.save)
        self.rate.currentIndexChanged.connect(self.save)
        self.port.editingFinished.connect(self.save)

    def save(self, *_) -> None:
        new = {"mhz": round(self.mhz.value(), 3), "rate": self.rate.currentData(),
               "port": self.port.text().strip()}
        if new == self.tele.settings or not math.isfinite(new["mhz"]):
            return
        store(self.tele, new)

    def showEvent(self, ev) -> None:
        """The Altimeter page can change them too."""
        s = dict(self.tele.settings)
        for w in (self.mhz, self.rate, self.port):
            w.blockSignals(True)
        self.mhz.setValue(s["mhz"])
        self.rate.setCurrentIndex(self.rate.findData(s["rate"]))
        self.port.setText(s["port"])
        for w in (self.mhz, self.rate, self.port):
            w.blockSignals(False)
        super().showEvent(ev)


def store(tele: altus.Telemetry, new: dict) -> None:
    tele.set(**new)
    try:
        prefs.save("altus", new)
    except OSError:
        pass


def save_settings(tele: altus.Telemetry, mhz: float, rate: int) -> None:
    store(tele, {**tele.settings, "mhz": round(mhz, 3), "rate": rate})
