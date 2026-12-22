"""Pieces of the live page: big values, link quality and scrolling graphs."""
from __future__ import annotations

import math
import time
from collections import deque

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from . import theme, units, weather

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
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(2)
        # its width doesn't follow the number, or the page would jump
        lay.setSizeConstraint(QtWidgets.QLayout.SizeConstraint.SetNoConstraint)
        self.setMinimumSize(140, 112 if big else 92)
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
        row.setSpacing(6)
        self.val, self.unit, self.peak = (QtWidgets.QLabel("–") for _ in range(3))
        self.big, self.color = big, ""
        self._size()
        self.unit.setStyleSheet(f"font-size:{16 if big else 14}px")
        low = QtCore.Qt.AlignmentFlag.AlignBaseline
        row.addWidget(self.val, 0, low)
        row.addWidget(self.unit, 1, low)
        lay.addLayout(row)
        self.peak.setObjectName("muted")
        lay.addWidget(self.peak)
        lay.addStretch(1)

    def _size(self) -> None:
        """The largest figures that fit, or the last digit would be cut off."""
        room = self.width() - 34 - self.unit.sizeHint().width()
        f = QtGui.QFont(self.val.font())
        f.setWeight(QtGui.QFont.Weight.Medium)
        for px in (34, 28, 24, 20) if self.big else (28, 24, 20):
            f.setPixelSize(px)
            if QtGui.QFontMetrics(f).horizontalAdvance("0" * max(5, len(self.val.text()))) \
                    <= room:
                break
        set_style(self.val, f"font-size:{px}px;font-weight:500"
                  + (f";color:{theme.c(self.color)}" if self.color else ""))

    def resizeEvent(self, ev) -> None:
        self._size()

    def show_values(self, vals: list, peaks: np.ndarray, problem=lambda i: None) -> None:
        """problem(channel): (text, colour) when its value can't be trusted; shown instead
        of the peak, also for a channel that isn't the one picked."""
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
        self._size()
        bad = [(k, *p) for k in self.idx if (p := problem(k))]
        set_text(self.peak, f"● {self.chans[bad[0][0]]['name']}: {bad[0][1]}" if bad else
                 "peak " + (f"{show_number(peak, u)} {units.name(u)}"
                            if math.isfinite(peak) else "–"))
        set_style(self.peak, f"color:{theme.c(bad[0][2])};font-weight:bold" if bad else "")


class TestCard(ValueCard):
    """A figure of the test as a whole, in the same look: the clock, or the impulse."""
    __test__ = False                           # not for pytest

    def __init__(self, title: str):
        super().__init__(title, [], [])

    def set_values(self, val: str, unit: str, sub: str, live: bool) -> None:
        set_text(self.val, val)
        set_text(self.unit, unit)
        set_text(self.peak, sub)
        self.color = "text" if live else "muted"
        self._size()


def show_clock(t: float | None) -> str:
    """Test time: T- before ignition, T+ after."""
    if t is None:
        return "–"
    return f"T- {max(0.0, -t):.1f}" if t <= 0 else f"T+ {t:.1f}"


def sensor_problem(chan: dict, v, calib: dict, check: bool) -> tuple[str, str] | None:
    """Only what the software can see: an input with nothing connected may still read a
    value in range."""
    if v is None:
        return None                            # no link: shown elsewhere
    if not math.isfinite(v):
        return "no signal", "bad"
    if abs(v) >= 0.98 * input_limit(chan, calib):
        return "at limit", "bad"               # overload, or a wiring fault
    if check:
        return "check zero", "warn"            # far off at the last tare
    return None


def input_limit(chan: dict, calib: dict) -> float:
    """The value at the end of the voltage range of the input (before tare)."""
    lim = abs(float(chan.get("range_v", 10.0)) * float(calib.get("scale", 1.0) or 1.0))
    return lim if lim > 0 else math.inf


class LinkMonitor(QtWidgets.QFrame):
    """The quality of the link in one line; the counters are in its tooltip."""

    def __init__(self, title: str):
        super().__init__()
        self.setObjectName("panel")
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(12, 6, 12, 7)
        lay.setSpacing(1)
        lay.addWidget(caption(title))
        row = QtWidgets.QHBoxLayout()
        lay.addLayout(row)
        self.vals = {}
        for key in ("rate", "loss", "age"):
            self.vals[key] = v = QtWidgets.QLabel("–")
            row.addWidget(v, 1)
        self.hist: deque = deque()

    def refresh(self, cl) -> None:
        now = time.monotonic()
        good, lost = cl.dec.good_frames, cl.lost_frames
        self.hist.append((now, cl.telem_samples, good, lost))
        while now - self.hist[0][0] > 10:
            self.hist.popleft()
        ref = next(h for h in reversed(self.hist) if now - h[0] >= 1.5 or h is self.hist[0])
        dt = now - ref[0]
        rate = (cl.telem_samples - ref[1]) / dt if dt > 0.5 else 0
        g, n = good - self.hist[0][2], lost - self.hist[0][3]
        loss = 100 * n / (g + n) if g + n else 0.0
        age = cl.link_age
        set_text(self.vals["rate"], f"{rate:.0f} Hz")
        set_text(self.vals["loss"], f"{loss:.1f} % lost")
        set_text(self.vals["age"], f"{age:.1f} s ago" if age < 1e6 else "–")
        self.setToolTip(f"Live data rate, packets lost in the last 10 s, last packet.\n"
                        f"In total: {good} received, {lost} lost, {cl.dec.bad_frames} damaged")
        set_style(self.vals["loss"], "color:" + theme.c(
            "text" if loss < 5 else "warn" if loss < 20 else "bad"))


class WeatherPanel(QtWidgets.QFrame):
    """Weather at the stand. Hidden if the stand has no sensors for it."""

    def __init__(self):
        super().__init__()
        self.setObjectName("panel")
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(12, 6, 12, 7)
        lay.setSpacing(1)
        lay.addWidget(caption("Weather at the stand"))
        self.wind, self.air, self.note = (QtWidgets.QLabel() for _ in range(3))
        for x in (self.wind, self.air, self.note):
            lay.addWidget(x)
        self.hide()

    def refresh(self, cl) -> None:
        w = cl.weather
        self.setVisible(bool(w))
        if not w:
            return
        if time.monotonic() - cl.weather_rx > 5:           # don't show old wind as if it were now
            w = {}
        wind, air = weather.wind_text(w), weather.air_text(w)
        set_text(self.wind, wind or "–")
        set_text(self.air, air)
        self.air.setVisible(bool(air))
        miss = w.get("missing", "")
        set_text(self.note, f"No data from: {miss}")
        self.note.setVisible(bool(miss))
        set_style(self.note, f"color:{theme.c('warn')}")
        self.setToolTip({"GPS": "Position: from GPS", "config": "Position: from the config file"}
                        .get(w.get("pos", ""), "No position"))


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
        self.setBackground("w" if white else theme.GRAPH["bg"])
        for p in self.plots:
            for side in ("left", "bottom", "right"):
                ax = p.getAxis(side)
                ax.setPen("#555" if white else theme.GRAPH["axis"])
                ax.setTextPen("#222" if white else theme.GRAPH["text"])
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
