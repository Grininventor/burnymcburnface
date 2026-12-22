"""Pieces of the live page: big values, sensor tiles, link monitor and scrolling graphs."""
from __future__ import annotations

import math
import time
from collections import deque

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from . import theme, units

PLOT_COLORS = ["#e74c3c", "#3498db", "#2ecc71", "#f39c12", "#9b59b6", "#1abc9c", "#e67e22",
               "#95a5a6"]
KINDS = {"thrust": "Thrust", "pressure": "Pressure", "temperature": "Temperature",
         "other": "Other"}
_UNITS = {"thrust": ("n", "kn", "lbf", "kgf"),
          "pressure": ("pa", "kpa", "mpa", "bar", "mbar", "psi"),
          "temperature": ("degc", "°c", "k", "degf", "°f")}


def kind_of(chan: dict) -> str:
    """What a channel measures, from its unit."""
    u = chan.get("unit", "").lower()
    return next((k for k, us in _UNITS.items() if u in us), "other")


def caption(text: str) -> QtWidgets.QLabel:
    """Small spaced capitals above a value."""
    w = QtWidgets.QLabel(text.upper())
    w.setObjectName("caption")
    f = w.font()
    f.setLetterSpacing(QtGui.QFont.SpacingType.AbsoluteSpacing, 1.2)
    w.setFont(f)
    return w


def set_text(w, text: str) -> None:
    if w.text() != text:
        w.setText(text)


def set_style(w, css: str) -> None:
    if getattr(w, "_css", None) != css:
        w._css = css
        w.setStyleSheet(css)


def panel(name: str = "panel") -> QtWidgets.QFrame:
    w = QtWidgets.QFrame()
    w.setObjectName(name)
    return w


def show_number(x: float, unit: str) -> str:
    """As many decimals as are useful at a glance."""
    v = float(units.value(x, unit))
    if not math.isfinite(v):
        return "–"
    s = f"{v:.{0 if abs(v) >= 1000 else 1 if abs(v) >= 100 else 2}f}"
    return s.removeprefix("-") if float(s) == 0 else s


class HeaderCell(QtWidgets.QWidget):
    """One status in the strip at the top."""

    def __init__(self, title: str):
        super().__init__()
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(14, 6, 14, 6)
        lay.setSpacing(3)
        lay.addWidget(caption(title))
        self.val = QtWidgets.QLabel("–")
        self.val.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored,
                               QtWidgets.QSizePolicy.Policy.Preferred)
        lay.addWidget(self.val)

    def set(self, text: str, color: str = "text", dot: bool = False) -> None:
        set_text(self.val, ("● " if dot else "") + text)
        self.val.setToolTip(text)
        set_style(self.val, f"color:{theme.c(color)};font-weight:bold")


class ValueCard(QtWidgets.QFrame):
    """The present value and the highest one, of one channel or one picked from several."""

    def __init__(self, title: str, chans: list[dict], idx: list[int], big: bool = True):
        super().__init__()
        self.setObjectName("panel")
        self.chans, self.idx = chans, idx
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(16, 10, 16, 10)
        lay.setSpacing(2)
        # its width doesn't follow the number, or the page would jump
        lay.setSizeConstraint(QtWidgets.QLayout.SizeConstraint.SetNoConstraint)
        self.setMinimumSize(162, 112 if big else 92)
        self.pick = None
        if len(idx) > 1:
            self.pick = QtWidgets.QComboBox()
            self.pick.addItem("Hottest" if title == "Temperature" else "Highest", -1)
            for i in idx:
                self.pick.addItem(chans[i]["name"], i)
            if kind_of(chans[idx[0]]) != "temperature":
                self.pick.setCurrentIndex(1)
        lay.addWidget(self.pick or caption(title))
        lay.addStretch(1)
        row = QtWidgets.QHBoxLayout()
        row.setSpacing(8)
        self.val, self.unit, self.peak = (QtWidgets.QLabel("–") for _ in range(3))
        self.val.setStyleSheet(f"font-size:{38 if big else 28}px;font-weight:500")
        self.unit.setStyleSheet(f"font-size:{17 if big else 14}px")
        low = QtCore.Qt.AlignmentFlag.AlignBaseline
        row.addWidget(self.val, 0, low)
        row.addWidget(self.unit, 1, low)
        lay.addLayout(row)
        self.peak.setObjectName("muted")
        lay.addWidget(self.peak)
        lay.addStretch(1)

    def show_values(self, vals: list, peaks: np.ndarray) -> None:
        idx = [i for i in self.idx if i < len(vals) and vals[i] is not None]
        i = self.pick.currentData() if self.pick is not None else self.idx[0]
        if i == -1:
            ok = [k for k in idx if math.isfinite(vals[k])]
            i = max(ok, key=lambda k: vals[k]) if ok else self.idx[0]
            pk = [peaks[k] for k in self.idx if math.isfinite(peaks[k])]
            peak = max(pk) if pk else math.nan
        else:
            peak = peaks[i]
        if i in idx and math.isfinite(vals[i]):
            peak = float(np.fmax(peak, vals[i]))       # the two arrive in different packets
        u = self.chans[i].get("unit", "")
        set_text(self.val, show_number(vals[i], u) if i in idx else "–")
        set_text(self.unit, units.name(u))
        set_text(self.peak, "peak " + (f"{show_number(peak, u)} {units.name(u)}"
                                       if math.isfinite(peak) else "–"))


def show_clock(t: float | None) -> str:
    """Test time: T- before ignition, T+ after."""
    if t is None:
        return "–"
    return f"T- {max(0.0, -t):.1f}" if t <= 0 else f"T+ {t:.1f}"


def show_impulse(x: float | None) -> str:
    return f"{show_number(x, 'N·s') if x is not None else '–'} {units.name('N·s')}"


class ClockCard(QtWidgets.QFrame):
    """Time to or since ignition, and the impulse so far."""

    def __init__(self):
        super().__init__()
        self.setObjectName("panel")
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(16, 10, 16, 10)
        lay.setSpacing(2)
        top = QtWidgets.QHBoxLayout()
        top.addWidget(caption("Test clock"), 1)
        self.b_window = QtWidgets.QToolButton()
        self.b_window.setText("⧉ Window")
        self.b_window.setAutoRaise(True)
        self.b_window.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.b_window.setToolTip("Only the figures, in a small window: to film the screen, or "
                                 "to put over a video")
        top.addWidget(self.b_window)
        lay.addLayout(top)
        lay.addStretch(1)
        self.val = QtWidgets.QLabel("–")
        self.imp = QtWidgets.QLabel()
        self.imp.setObjectName("muted")
        self.imp.setToolTip("Thrust added up at the stand from ignition to burnout.\n"
                            "The analysis gives the exact value")
        lay.addWidget(self.val)
        lay.addWidget(self.imp)
        lay.addStretch(1)

    def show_values(self, t: float | None, imp: float | None, running: bool) -> None:
        set_text(self.val, show_clock(t))
        set_style(self.val, "font-size:32px;font-weight:500;color:"
                  + theme.c("text" if running else "muted"))
        set_text(self.imp, "impulse " + show_impulse(imp))


class TelemetryWindow(QtWidgets.QWidget):
    """Only the figures, in a window of its own to film or to put over a video. It never
    takes the keyboard, so SHIFT, Space and Esc keep working in the main window."""

    def __init__(self, chans: list[dict], idx: list[int]):
        super().__init__(None, QtCore.Qt.WindowType.Window
                         | QtCore.Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground)
        self.setWindowTitle("Static Fire: Telemetry")
        self.chans = chans
        self.main_idx = [i for i in idx if kind_of(chans[i]) in ("thrust", "pressure")]
        self.temps = [i for i in idx if kind_of(chans[i]) == "temperature"]
        lay = QtWidgets.QVBoxLayout(self)
        self.lay = lay
        self.state = QtWidgets.QLabel()
        self.state.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.state)
        self.big: list = []
        self.small: list = []
        self.rows: dict = {}
        self._row("clock", "Time", self.big)
        for i in self.main_idx:
            self._row(i, chans[i]["name"].replace("_", " ").capitalize(), self.big)
        lay.addWidget(self._line())
        self._row("imp", "Impulse", self.small)
        for i in self.main_idx:
            self._row(("peak", i), f"Peak {chans[i]['name'].replace('_', ' ')}", self.small)
        if self.temps:
            self._row("temp", "Hottest" if len(self.temps) > 1 else "Temperature", self.small)
        lay.addWidget(self._line())
        for key, text in (("cont", "Igniter"), ("sw", "Arm switch"), ("ign", "Fire output"),
                          ("rec", "Recording"), ("link", "Link")):
            self._row(key, text, self.small)
        lay.addStretch(1)
        self.date = QtWidgets.QLabel()
        self.date.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.date)
        self.need = 105 + 17 * len(self.big) + 11.5 * len(self.small)     # height at size 1
        self.resize(340, round(self.need))
        self.setMinimumSize(220, 300)

    @staticmethod
    def _line() -> QtWidgets.QFrame:
        w = QtWidgets.QFrame()
        w.setObjectName("row")
        w.setFixedHeight(1)
        return w

    def _row(self, key, text: str, group: list) -> None:
        row = QtWidgets.QWidget()
        h = QtWidgets.QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        name, val = QtWidgets.QLabel(text), QtWidgets.QLabel("–")
        h.addWidget(name)
        h.addStretch(1)
        h.addWidget(val)
        group += [name, val]
        for w in (name, val):                  # the window sets the size, not the text
            w.setMinimumWidth(1)
        self.rows[key] = (row, val)
        self.lay.addWidget(row)

    def resizeEvent(self, ev) -> None:
        """The text grows with the window, to be readable in a video."""
        self.k = k = max(0.5, min(self.width() / 340, self.height() / self.need))
        m = round(14 * k)
        self.lay.setContentsMargins(m, m, m, m)
        self.lay.setSpacing(round(5 * k))
        for w in self.big:
            set_style(w, f"font-size:{round(23 * k)}px;font-weight:500")
        for w in self.small:
            set_style(w, f"font-size:{round(14 * k)}px")
        set_style(self.date, f"font-size:{round(12 * k)}px;color:{theme.c('muted')}")

    def _set(self, key, text: str, color: str = "") -> None:
        val = self.rows[key][1]
        set_text(val, text)
        size = "font-size:%dpx;" % round((23 if val in self.big else 14) * self.k) \
            + ("font-weight:500;" if val in self.big else "")
        set_style(val, size + (f"color:{theme.c(color)}" if color else ""))

    def show_values(self, st: dict, link: bool, state: str, colour: str, clock: float | None,
                    vals: list, peaks: np.ndarray, rate: float, age: float) -> None:
        if not hasattr(self, "k"):
            return
        set_text(self.state, state + (" (SIM)" if st.get("sim") else ""))
        set_style(self.state, f"background:{colour};color:white;font-weight:bold;"
                              f"font-size:{round(20 * self.k)}px;border-radius:6px;"
                              f"padding:{round(6 * self.k)}px")

        def number(i: int, x) -> str:
            u = self.chans[i].get("unit", "")
            return f"{show_number(x, u)} {units.name(u)}"
        self._set("clock", show_clock(clock) + (" s" if clock is not None else ""))
        for i in self.main_idx:
            self._set(i, number(i, vals[i]) if i < len(vals) and vals[i] is not None else "–")
            self._set(("peak", i), number(i, peaks[i]) if math.isfinite(peaks[i]) else "–")
        self._set("imp", show_impulse(st.get("imp")))
        if self.temps:
            t = [i for i in self.temps if i < len(vals) and vals[i] is not None
                 and math.isfinite(vals[i])]
            i = max(t, key=lambda k: vals[k]) if t else None
            self._set("temp", number(i, vals[i]) if i is not None else "–")
        fires = st.get("mode") != "external"
        self.rows["cont"][0].setVisible(fires and st.get("cont") is not None)
        self.rows["ign"][0].setVisible(fires)
        self.rows["sw"][0].setVisible("sw" in st)
        yes = link and bool(st.get("cont"))
        self._set("cont", ("OK" if yes else "OPEN") if link else "–",
                  ("ok" if yes else "bad") if link else "")
        for key, on in (("sw", st.get("sw")), ("ign", st.get("ign"))):
            self._set(key, ("ON" if on else "off") if link else "–", "bad" if link and on else "")
        rec = link and bool(st.get("rec"))
        self._set("rec", f"{st.get('rec_s', 0):.0f} s" if rec else "off" if link else "–",
                  "bad" if rec else "")
        self._set("link", f"{rate:.0f} Hz, {age:.1f} s ago" if link else "NO LINK",
                  "" if link else "bad")
        set_text(self.date, time.strftime("%Y-%m-%d   %H:%M:%S"))


class SensorTile(QtWidgets.QFrame):
    """Whether a channel delivers usable values. Only what the software can see: an input
    with nothing connected may still read a value in range."""

    def __init__(self, chan: dict):
        super().__init__()
        self.setObjectName("tile")
        self.chan = chan
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(10, 7, 10, 7)
        lay.setSpacing(2)
        name = QtWidgets.QLabel(chan["name"])
        name.setStyleSheet("font-weight:bold")
        self.state = QtWidgets.QLabel("–")
        for w in (name, self.state):
            w.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored,
                            QtWidgets.QSizePolicy.Policy.Preferred)
            lay.addWidget(w)
        self.setMinimumWidth(92)

    def update_state(self, v, calib: dict, error: bool, check: bool) -> None:
        u = self.chan.get("unit", "")
        if v is None:
            text, col, tip = "no data", "muted", "Nothing received from the stand"
        elif error:
            text, col, tip = "DAQ error", "bad", "The data acquisition hardware has a problem"
        elif not math.isfinite(v):
            text, col, tip = "no signal", "bad", "The samples are missing"
        elif abs(v) >= 0.98 * input_limit(self.chan, calib):
            text, col, tip = "at limit", "bad", ("The input is at the end of its range: "
                                                 "overload, or a wiring fault")
        elif check:
            text, col, tip = "check zero", "warn", "Its zero was far off at the last tare"
        else:
            text, col = f"{show_number(v, u)} {units.name(u)}", "ok"
            tip = "Values are arriving and are within the input's range"
        set_text(self.state, "● " + text)
        set_style(self.state, f"color:{theme.c(col)}")
        self.setToolTip(f"{self.chan['name']} {calib.get('label', '')}\n{tip}")


def input_limit(chan: dict, calib: dict) -> float:
    """The value at the end of the voltage range of the input (before tare)."""
    lim = abs(float(chan.get("range_v", 10.0)) * float(calib.get("scale", 1.0) or 1.0))
    return lim if lim > 0 else math.inf


class LinkMonitor(QtWidgets.QFrame):
    ROWS = [("rate", "Live data"), ("good", "Packets received"),
            ("loss", "Lost, last 10 s"), ("lost", "Lost in total"),
            ("bad", "Damaged"), ("age", "Last packet")]

    def __init__(self, title: str):
        super().__init__()
        self.setObjectName("panel")
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(16, 10, 16, 10)
        lay.setSpacing(0)
        lay.addWidget(caption(title))
        self.vals = {}
        for key, text in self.ROWS:
            row = panel("row")
            h = QtWidgets.QHBoxLayout(row)
            h.setContentsMargins(0, 7, 0, 7)
            k = QtWidgets.QLabel(text)
            k.setObjectName("muted")
            h.addWidget(k, 1)
            self.vals[key] = v = QtWidgets.QLabel("–")
            h.addWidget(v)
            lay.addWidget(row)
        lay.addStretch(1)
        self.hist: deque = deque()
        self.rate = 0.0

    def refresh(self, cl) -> None:
        now = time.monotonic()
        good, lost = cl.dec.good_frames, cl.lost_frames
        self.hist.append((now, cl.telem_samples, good, lost))
        while now - self.hist[0][0] > 10:
            self.hist.popleft()
        ref = next(h for h in reversed(self.hist) if now - h[0] >= 1.5 or h is self.hist[0])
        dt = now - ref[0]
        rate = (cl.telem_samples - ref[1]) / dt if dt > 0.5 else 0
        self.rate = rate
        g, n = good - self.hist[0][2], lost - self.hist[0][3]
        loss = 100 * n / (g + n) if g + n else 0.0
        age = cl.link_age
        for key, text in (("rate", f"{rate:.0f} Hz"), ("good", f"{good}"),
                          ("loss", f"{loss:.1f} %"), ("lost", f"{lost}"),
                          ("bad", f"{cl.dec.bad_frames}"),
                          ("age", f"{age:.1f} s ago" if age < 1e6 else "–")):
            set_text(self.vals[key], text)
        set_style(self.vals["loss"], "color:" + theme.c(
            "text" if loss < 5 else "warn" if loss < 20 else "bad"))


# =================================================================== graphs

def rows_for(chans: list[dict], idx: list[int]) -> list[tuple]:
    """(title, unit, channels) of each plot: one per channel, or per plot_group."""
    out: list = []
    groups: dict = {}
    for i in idx:
        c = chans[i]
        g = c.get("plot_group", "")
        if g in groups:
            groups[g][2].append(i)
            continue
        row = (g or c["name"], c.get("unit", ""), [i])
        out.append(row)
        if g:
            groups[g] = row
    return out


class LegendLine(pg.graphicsItems.LegendItem.ItemSample):
    """A 1 px line in the legend is too thin to tell its colour."""

    def paint(self, p, *args):
        pen = self.item.opts.get("pen")
        if self.item.opts.get("symbol") is not None or pen is None:
            return super().paint(p, *args)
        pen = pg.mkPen(pen)
        pen.setWidth(3)
        p.setPen(pen)
        p.drawLine(1, 11, 19, 11)


class LiveGraph(pg.GraphicsLayoutWidget):
    """Plots above each other sharing the time axis. overview: one small plot of thrust and
    pressure that can't be zoomed, so it always shows the present."""
    NEWEST_AT = 2 / 3                     # where on the graph the newest data is drawn

    def __init__(self, chans: list[dict], idx: list[int], overview: bool = False):
        # 1 px antialiased lines: ~100x faster to draw than 2 px (measured)
        pg.setConfigOptions(antialias=True)
        super().__init__()
        self.chans, self.overview = chans, overview
        self.curves: dict = {}
        self.plots: list = []
        self.names: list = []             # (axis, title, unit)
        self.x_set: list | None = None    # time range we gave the graphs; other = user zoomed
        self.right = None
        self.spans: list = []             # (view, unit, smallest height)
        if overview:
            self._build_overview(idx)
        else:
            self._build(rows_for(chans, idx), idx)
        self.set_time_label("stand time [s]")
        self.units_changed()

    def _pen(self, i: int, k: int):
        return pg.mkPen(PLOT_COLORS[k % len(PLOT_COLORS)], width=1)

    def _build(self, rows: list, idx: list[int]) -> None:
        plotted = [i for i, c in enumerate(self.chans) if c.get("plot", True)]
        for title, unit, members in rows:
            p = self.addPlot(row=len(self.plots), col=0)
            if len(members) > 1:
                p.addLegend(offset=(10, 5), sampleType=LegendLine)
            p.showGrid(x=True, y=True, alpha=0.3)
            p.getAxis("left").enableAutoSIPrefix(False)
            p.setClipToView(True)
            p.setDownsampling(auto=True, mode="peak")
            if self.plots:
                p.setXLink(self.plots[0])
            self.plots.append(p)
            self.names.append((p.getAxis("left"), title, unit))
            for k, i in enumerate(members):
                # the same colour on every page
                n = k if len(members) > 1 else plotted.index(i)
                self.curves[i] = p.plot(pen=self._pen(i, n), name=self.chans[i]["name"],
                                        skipFiniteCheck=True)

    def _build_overview(self, idx: list[int]) -> None:
        kinds = {k: [i for i in idx if kind_of(self.chans[i]) == k] for k in KINDS}
        shown = [(k, v) for k, v in kinds.items() if v and k in ("thrust", "pressure")] or \
            [(k, v) for k, v in kinds.items() if v][:1]
        if not shown:
            return
        p = self.addPlot()
        p.showGrid(x=True, y=True, alpha=0.25)
        p.setMouseEnabled(False, False)
        p.setMenuEnabled(False)
        p.hideButtons()
        p.addLegend(offset=(10, 5), sampleType=LegendLine)
        self.plots.append(p)
        for n, (kind, members) in enumerate(shown):
            unit = self.chans[members[0]].get("unit", "")
            members = [i for i in members if self.chans[i].get("unit", "") == unit]
            if n == 0:
                view, ax = p.vb, p.getAxis("left")
            else:
                view, ax = pg.ViewBox(enableMenu=False), p.getAxis("right")
                self.right = view
                p.showAxis("right")
                p.scene().addItem(view)
                ax.linkToView(view)
                ax.setGrid(False)
                view.setXLink(p.vb)
                view.setMouseEnabled(False, False)
                p.vb.sigResized.connect(
                    lambda *_: view.setGeometry(p.vb.sceneBoundingRect()))
            ax.enableAutoSIPrefix(False)
            self.names.append((ax, KINDS[kind], unit))
            # at rest, don't blow the noise up to the full height
            lim = max(input_limit(self.chans[i], self.chans[i]) for i in members)
            self.spans.append((view, unit, 0.002 * lim if math.isfinite(lim) else 0))
            for k, i in enumerate(members):
                c = pg.PlotDataItem(pen=self._pen(i, n + 2 * k), name=self.chans[i]["name"],
                                    skipFiniteCheck=True)
                view.addItem(c) if n else p.addItem(c)
                if n:
                    p.legend.addItem(c, self.chans[i]["name"])
                self.curves[i] = c

    def set_time_label(self, text: str) -> None:
        if self.plots:
            self.plots[-1].setLabel("bottom", text)

    def units_changed(self) -> None:
        for ax, title, unit in self.names:
            ax.setLabel(f"{title} [{units.name(unit)}]")
        for view, unit, h in self.spans:
            h = abs(units.value(h, unit) - units.value(0.0, unit))
            view.setLimits(minYRange=h or None)
        self.auto_range()

    def auto_range(self) -> None:
        for p in self.plots:
            p.enableAutoRange()           # also undoes a zoom made with the mouse
        if self.right is not None:
            self.right.enableAutoRange(axis="y")

    def set_white(self, white: bool) -> None:
        self.setBackground("w" if white else "k")
        for p in self.plots:
            for side in ("left", "bottom", "right"):
                ax = p.getAxis(side)
                ax.setPen("#555" if white else "#969696")
                ax.setTextPen("#222" if white else "#b4b4b4")
            if p.legend is not None:
                for _, lbl in p.legend.items:
                    lbl.setText(lbl.text, color="#222" if white else "#ccc")

    def clear_curves(self) -> None:
        for c in self.curves.values():
            c.setData([], [])

    def draw(self, t: np.ndarray, columns, follow: bool) -> None:
        """columns: values per channel. follow: live, scrolling; else all of it is shown."""
        for i, curve in self.curves.items():
            if i < len(columns):
                y = columns[i]
                m = min(len(t), len(y))
                curve.setData(t[len(t) - m:], units.value(y[len(y) - m:],
                                                          self.chans[i].get("unit", "")))
        if follow and len(t):
            self.scroll(float(t[0]), float(t[-1]))

    def scroll(self, first: float, last: float) -> None:
        """Keep the newest data at two thirds of the width, unless the user zoomed or moved
        the graph; "A" in its corner (or View All) makes it follow again."""
        if not self.plots:
            return
        vb = self.plots[0].vb
        auto = any(p.vb.autoRangeEnabled()[0] for p in self.plots)
        if not auto and self.x_set is not None:
            now, width = vb.viewRange()[0], self.x_set[1] - self.x_set[0]
            if max(abs(a - b) for a, b in zip(now, self.x_set)) > 1e-3 * width:
                return
        self.x_set = [first, first + max(last - first, 1.0) / self.NEWEST_AT]
        for p in self.plots:
            p.vb.disableAutoRange(axis="x")
        vb.setXRange(*self.x_set, padding=0)
