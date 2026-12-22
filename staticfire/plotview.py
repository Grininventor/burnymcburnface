"""The graphs of the Analysis page: zoom, cursor readout, measuring, and the same
right-click options as the live graphs. (Reports are drawn by analysis.plot instead.)

Mouse: wheel = zoom, over an axis only that axis; drag = move, or draw the zoom box when
"Box zoom" is on; right-click = plot options, export, axis limits.
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtWidgets

from . import theme, units
from .dashboard import LegendLine

# line colours for a white background, and for a black one
RED, BLUE, PURPLE, ORANGE, GREY = ((("#c0392b"), ("#ff6b5a")), ("#2471a3", "#5dade2"),
                                   ("#7d3c98", "#c39bd3"), ("#d68910", "#f5b041"),
                                   ("#a0a0a0", "#777777"))
BURN_COLORS = [("#1f77b4", "#5dade2"), ("#ff7f0e", "#ffa04d"), ("#2ca02c", "#5fd35f"),
               ("#9467bd", "#bf9be0"), ("#8c564b", "#c49a8f"), ("#e377c2", "#f0a3da"),
               ("#17becf", "#5fdcea"), ("#bcbd22", "#dcdd5a")]


class LogAxis(pg.AxisItem):
    """For data plotted as log10: ticks at round values, also within one decade."""

    def tickValues(self, lo, hi, size):
        lo, hi = sorted((lo, hi))
        if not (math.isfinite(lo) and math.isfinite(hi)) or hi - lo > 300:
            return []
        if hi - lo > 1.2:
            v = [m * 10.0 ** e for e in range(math.floor(lo), math.ceil(hi) + 1)
                 for m in (1, 2, 5)]
        else:
            a, b = 10 ** lo, 10 ** hi
            raw = (b - a) / max(2, size / 70)
            e = 10.0 ** math.floor(math.log10(raw))
            step = next(m * e for m in (1, 2, 5, 10) if m * e >= raw)
            v = np.arange(math.ceil(a / step), math.floor(b / step) + 1) * step
        return [(1.0, [math.log10(x) for x in v if x > 0 and lo <= math.log10(x) <= hi])]

    def tickStrings(self, values, scale, spacing):
        return [f"{10 ** v:.4g}" for v in values]


class RightAxisBox(pg.ViewBox):
    """Holds the curves of the right axis. It lies over the main plot, so it only takes the
    mouse when that comes from its axis (axis=1); the rest is for the main plot."""

    def wheelEvent(self, ev, axis=None):
        super().wheelEvent(ev, axis) if axis is not None else ev.ignore()

    def mouseDragEvent(self, ev, axis=None):
        super().mouseDragEvent(ev, axis) if axis is not None else ev.ignore()

    def mouseClickEvent(self, ev):
        ev.ignore()


class Panel:
    """One plot of a PlotView, with a crosshair and perhaps a second axis on the right."""

    def __init__(self, view: "PlotView", col: int, log: bool = False):
        self.view, self.log = view, log
        axes = {k: LogAxis(k) for k in ("left", "bottom")} if log else None
        self.p = view.glw.addPlot(row=0, col=col, axisItems=axes)
        self.p.showGrid(x=True, y=True, alpha=0.3)
        self.p.addLegend(offset=(-10, 10), sampleType=LegendLine)
        for side in ("left", "bottom"):
            self.p.getAxis(side).enableAutoSIPrefix(False)
        if not log:
            self.p.setDownsampling(auto=True, mode="peak")
            self.p.setClipToView(True)
        self.right: pg.ViewBox | None = None
        self.readout = lambda x, y: ""         # text for the cursor position
        self.home = None                       # x range "Fit" goes to; None = all
        self.extent: dict[str, tuple] = {}     # smallest and largest value on each axis
        ink = pg.mkPen("#888", width=1, style=QtCore.Qt.PenStyle.DashLine)
        self.cross = [pg.InfiniteLine(angle=a, pen=ink) for a in (90, 0)]
        for ln in self.cross:
            ln.setZValue(50)
            ln.hide()
            self.p.addItem(ln, ignoreBounds=True)

    def labels(self, title: str, x: str, y: str) -> None:
        self.p.setTitle(title.replace("   ", " &nbsp; "))
        self.p.setLabel("bottom", x)
        self.p.setLabel("left", y)

    def add_right_axis(self, label: str, color) -> None:
        self.right = vb = RightAxisBox()
        self.p.showAxis("right")
        ax = self.p.getAxis("right")
        ax.enableAutoSIPrefix(False)
        ax.linkToView(vb)
        ax.setGrid(False)                      # one grid is enough
        self.p.scene().addItem(vb)
        vb.setXLink(self.p.vb)
        vb.setZValue(self.p.vb.zValue() + 1)
        self.p.setLabel("right", label)
        self.right_color = color
        self.p.vb.sigResized.connect(self._resize_right)
        self._resize_right()
        self._y = None
        self.p.vb.sigYRangeChanged.connect(self._follow_y)
        self.p.ctrl.logYCheck.toggled.connect(lambda on: ax.setLogMode(None, on))
        c = self.p.ctrl
        for b in (c.fftCheck, c.logXCheck, c.logYCheck, c.derivativeCheck, c.phasemapCheck,
                  c.subtractMeanCheck):
            b.toggled.connect(self._option_changed)

    def _option_changed(self, *_) -> None:
        """FFT and the like change the scale of both curves; then back to the plain data."""
        if self.transformed():
            self.right.enableAutoRange(axis="y")
        else:
            self.fit()

    def _resize_right(self, *_):
        self.right.setGeometry(self.p.vb.sceneBoundingRect())
        self.right.linkedViewChanged(self.p.vb, self.right.XAxis)

    def _follow_y(self, _, new) -> None:
        """Zooming or moving the plot does the same to the right axis."""
        old, self._y = self._y, tuple(new)
        if old is None or old[1] == old[0] or self.transformed():
            return
        lo, hi = self.right.viewRange()[1]
        k = (hi - lo) / (old[1] - old[0])
        self.right.setYRange(lo + (new[0] - old[0]) * k, hi + (new[1] - old[1]) * k, padding=0)

    def line(self, x, y, color, name=None, width=1, dash=False, right=False):
        pen = pg.mkPen(self.view.col(color), width=width,
                       style=QtCore.Qt.PenStyle.DashLine if dash else
                       QtCore.Qt.PenStyle.SolidLine)
        c = pg.PlotDataItem(x, y, pen=pen, name=name)
        self._grow(x, y, right)
        if not right:
            self.p.addItem(c)
            return c
        self.right.addItem(c)
        self.p.curves.append(c)                # so the right-click plot options reach it too
        self.p.updateDownsampling()
        if name:
            self.p.legend.addItem(c, name)
        return c

    def dots(self, x, y, color, name=None, size=4, symbol="o", edge=None):
        c = pg.PlotDataItem(x, y, pen=None, symbol=symbol, symbolSize=size, name=name,
                            symbolBrush=self.view.col(color),
                            symbolPen=pg.mkPen(edge) if edge else None)
        self._grow(x, y)
        self.p.addItem(c)
        return c

    def _grow(self, x, y, right: bool = False) -> None:
        for k, v in (("x", x), ("right" if right else "y", y)):
            v = np.asarray(v, float)
            v = v[np.isfinite(v)]
            if v.size:
                lo, hi = self.extent.get(k, (np.inf, -np.inf))
                self.extent[k] = (min(lo, float(v.min())), max(hi, float(v.max())))

    def _span(self, k: str) -> tuple:
        lo, hi = self.extent.get(k, (0.0, 1.0))
        pad = 0.04 * (hi - lo) or 0.5
        return lo - pad, hi + pad

    def fit(self) -> None:
        """Back to the view it opened with."""
        if self.transformed():
            self.p.enableAutoRange()
            return
        # from the data, not pyqtgraph's auto range: that one only settles after drawing
        y = self._span("y")
        self._y = None
        self.p.setRange(xRange=self.home or self._span("x"), yRange=y, padding=0)
        if self.right is not None:
            self.right.setYRange(*self._span("right"), padding=0)
            self._y = y                                # from here on it follows the left

    def transformed(self) -> bool:
        """A plot option (FFT, log, derivative ...) shows something else than the data."""
        c = self.p.ctrl
        return any(b.isChecked() for b in (c.fftCheck, c.logXCheck, c.logYCheck,
                                           c.derivativeCheck, c.phasemapCheck,
                                           c.subtractMeanCheck))


class PlotView(QtWidgets.QWidget):
    """Tool row (readout, box zoom, fit) above one or two plots."""

    def __init__(self, parent=None):
        super().__init__(parent)
        pg.setConfigOptions(antialias=True)
        self.black = False
        self.panels: list[Panel] = []
        self._draw = lambda: None
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 4, 0, 0)
        self.row = QtWidgets.QHBoxLayout()
        self.row.setSpacing(6)
        self.row.setContentsMargins(8, 0, 8, 0)
        self.text = QtWidgets.QLabel()
        self.text.setMinimumHeight(38)
        self.text.setMinimumWidth(50)
        self.text.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        self.row.addWidget(self.text, 1)
        self.b_box = QtWidgets.QPushButton("Box zoom")
        self.b_box.setCheckable(True)
        self.b_box.setToolTip("On: drag a box to zoom into it. Off: drag to move the graph.\n"
                              "The wheel always zooms; over an axis it zooms only that axis")
        self.b_box.toggled.connect(self._mouse_mode)
        self.b_fit = QtWidgets.QPushButton("Fit")
        self.b_fit.setToolTip("Back to the first view")
        self.b_fit.clicked.connect(self.fit)
        self.row.addWidget(self.b_box)
        self.row.addWidget(self.b_fit)
        lay.addLayout(self.row)
        self.glw = pg.GraphicsLayoutWidget()
        lay.addWidget(self.glw, 1)
        self.glw.scene().sigMouseMoved.connect(self._moved)
        self.hint()

    HINT = "Move the mouse over the graph to read values. Wheel = zoom, right-click = options."

    def hint(self) -> None:
        self.text.setText(self.HINT)

    def col(self, color) -> str:
        return color[1 if self.black else 0]

    def draw_with(self, fn) -> None:
        """fn() makes the panels. Kept, so a change of colours or units can redraw."""
        self._draw = fn
        self.redraw()

    def redraw(self, keep_view: bool = False) -> None:
        old = [(p.p.viewRange(), p.right.viewRange()[1] if p.right is not None else None)
               for p in self.panels] if keep_view else []
        for p in self.panels:
            if p.right is not None:
                self.glw.scene().removeItem(p.right)
        self.glw.clear()
        self.panels = []
        self.glw.setBackground(theme.GRAPH["bg"] if self.black else "w")
        self.hint()
        self._draw()
        ink, line = ("#dfe7f7", theme.GRAPH["axis"]) if self.black else ("#222222", "#666666")
        for p in self.panels:
            for side in ("left", "bottom", "right"):
                ax = p.p.getAxis(side)
                ax.setPen(line)
                ax.setTextPen(ink)
            if p.right is not None:
                p.p.getAxis("right").setTextPen(self.col(p.right_color))
            p.p.setTitle(p.p.titleLabel.text, color=ink)
            for _, text in p.p.legend.items:
                text.setText(text.text, color=ink)
            p.p.legend.setBrush("#0b1220c8" if self.black else "#ffffffc0")
        self._mouse_mode()
        self.fit()
        if len(old) == len(self.panels):
            for p, ((x, y), r) in zip(self.panels, old):
                p.p.setRange(xRange=x, yRange=y, padding=0)
                if p.right is not None and r is not None:
                    p.right.setYRange(*r, padding=0)

    def set_black(self, on: bool) -> None:
        if on != self.black:
            self.black = on
            self.redraw(keep_view=True)

    def fit(self) -> None:
        for p in self.panels:
            p.fit()

    def _mouse_mode(self, *_) -> None:
        vb = pg.ViewBox
        for p in self.panels:
            p.p.vb.setMouseMode(vb.RectMode if self.b_box.isChecked() else vb.PanMode)

    def _moved(self, pos) -> None:
        for p in self.panels:
            inside = p.p.vb.sceneBoundingRect().contains(pos)
            for ln in p.cross:
                ln.setVisible(inside)
            if inside:
                at = p.p.vb.mapSceneToView(pos)
                self.point_at(p, at.x(), at.y())

    def point_at(self, p: Panel, x: float, y: float) -> None:
        p.cross[0].setPos(x)
        p.cross[1].setPos(y)
        if p.transformed():
            c = p.p.ctrl
            x = 10 ** x if c.logXCheck.isChecked() else x
            y = 10 ** y if c.logYCheck.isChecked() else y
            self.text.setText(f"x = {x:.4g}    y = {y:.4g}")
        else:
            self.text.setText(p.readout(x, y))


class ThrustView(PlotView):
    """Thrust and pressure of one run, with a measuring range."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.res = None
        self.region = None
        self.b_measure = QtWidgets.QPushButton("Measure")
        self.b_measure.setCheckable(True)
        self.b_measure.setToolTip("Impulse, average and peak between two lines you can drag")
        self.b_measure.toggled.connect(self._measure)
        self.b_all = QtWidgets.QPushButton("Whole recording")
        self.b_all.clicked.connect(self.show_all)
        self.row.insertWidget(1, self.b_measure)
        self.row.addWidget(self.b_all)
        self.measured = QtWidgets.QLabel()
        self.measured.setStyleSheet("font-weight:bold;padding:2px 8px 4px 8px")
        self.measured.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored,
                                    QtWidgets.QSizePolicy.Policy.Preferred)   # may be cut off
        self.measured.hide()
        self.layout().insertWidget(1, self.measured)
        self._span = None

    def show_result(self, res: dict, keep_view: bool = False) -> None:
        self.res = res
        if not keep_view:
            self._span = None
        self._draw = self._thrust
        self.redraw(keep_view)

    def show_all(self) -> None:
        self.fit()
        t = self.t
        self.panels[0].p.setXRange(float(t[0]), float(t[-1]), padding=0.01)

    def _thrust(self) -> None:
        res = self.res
        self.t = t = res["_t"] - res["burn_start_t"]
        F, P, pu = res["_F"], res["_P"], res.get("pressure_unit", "")
        pn = Panel(self, 0)
        self.panels = [pn]
        title = res.get("motor") or res.get("file", "")
        pn.labels(f"{title}   {res['designation']}   It = "
                  f"{units.text(res['total_impulse_ns'], 'N·s', 1)}"
                  + (f"   Isp = {res['isp_s']:.1f} s" if res.get("isp_s") else ""),
                  "Time from burn start [s]", f"Thrust [{units.name('N')}]")
        if P is not None:
            pn.add_right_axis(f"Pressure [{units.name(pu)}]", BLUE)
        burn = pg.LinearRegionItem((0, res["burn_time_s"]), movable=False,
                                   brush=pg.mkBrush(*pg.mkColor(self.col(RED)).getRgb()[:3], 28),
                                   pen=pg.mkPen(None))
        burn.setZValue(-20)
        pn.p.addItem(burn, ignoreBounds=True)
        pn.line(t, units.value(F, "N"), RED, "Thrust")
        if P is not None:
            pn.line(t, units.value(P, pu), BLUE, "Pressure", right=True)
        avg = units.value(res["avg_thrust_n"], "N")
        pn.line([0, res["burn_time_s"]], [avg, avg], RED,
                f"Average {units.text(res['avg_thrust_n'], 'N', 1)}", dash=True)
        pad = max(0.5, 0.3 * res["burn_time_s"])
        pn.home = (max(float(t[0]), -pad), min(float(t[-1]), res["burn_time_s"] + pad))

        def readout(x, _y):
            i = int(np.clip(np.searchsorted(t, x), 0, len(t) - 1))
            if i and abs(t[i - 1] - x) < abs(t[i] - x):
                i -= 1                               # the nearest sample
            s = f"t = {t[i]:.3f} s     Thrust {units.text(F[i], 'N', 1)}"
            return s + (f"     Pressure {units.text(P[i], pu, 2)}" if P is not None else "")
        pn.readout = readout
        self.region = None
        self._measure(self.b_measure.isChecked())

    def _measure(self, on: bool) -> None:
        self.measured.setVisible(on)
        if not self.panels:
            return
        pn = self.panels[0]
        if not on:
            if self.region is not None:
                pn.p.removeItem(self.region)
                self.region = None
            return
        if self.region is None:
            span = self._span or (0.0, self.res["burn_time_s"])
            self.region = pg.LinearRegionItem(
                span, bounds=(float(self.t[0]), float(self.t[-1])),
                brush=pg.mkBrush(120, 120, 120, 45),
                pen=pg.mkPen(self.col(ORANGE), width=2))
            self.region.setZValue(20)
            pn.p.addItem(self.region, ignoreBounds=True)
            self.region.sigRegionChanged.connect(self._measured)
        self._measured()

    def measure(self, a: float, b: float) -> dict | None:
        """Between two times from burn start; in the units of the recording."""
        k = (self.t >= a) & (self.t <= b)
        if k.sum() < 2:
            return None
        t, F, P = self.t[k], self.res["_F"][k], self.res["_P"]
        out = {"dt": b - a, "impulse_ns": float(np.trapezoid(F, t)),
               "avg_n": float(np.trapezoid(F, t) / (t[-1] - t[0])), "peak_n": float(np.nanmax(F))}
        if P is not None:
            P = P[k]
            out["avg_p"] = float(np.trapezoid(P, t) / (t[-1] - t[0]))
            out["peak_p"] = float(np.nanmax(P))
        return out

    def _measured(self, *_) -> None:
        a, b = self._span = self.region.getRegion()
        m = self.measure(a, b)
        if m is None:
            self.measured.setText("Drag the two lines apart")
            return
        s = (f"{a:.3f} to {b:.3f} s  (Δt {m['dt']:.3f} s)     "
             f"Impulse {units.text(m['impulse_ns'], 'N·s', 2)}     "
             f"Thrust avg {units.text(m['avg_n'], 'N', 1)}, "
             f"peak {units.text(m['peak_n'], 'N', 1)}")
        if "avg_p" in m:
            pu = self.res.get("pressure_unit", "")
            s += (f"     Pressure avg {units.text(m['avg_p'], pu, 2)}, "
                  f"peak {units.text(m['peak_p'], pu, 2)}")
        self.measured.setText(s)


def _law_readout(x: float, y: float) -> str:
    return (f"P = {10 ** x:.4g} {units.name('MPa')} (abs)     "
            f"r = {10 ** y:.4g} {units.name('mm/s')}")


def _law_line(pn: Panel, fit_a: float, n: float, lo: float, hi: float, color, name, **kw):
    """r = a·Pⁿ is a straight line on log axes. lo, hi in MPa."""
    p = np.array([lo, hi])
    pn.line(np.log10(units.value(p, "MPa")), np.log10(units.value(fit_a * p ** n, "mm/s")),
            color, name, **kw)


class BurnRateView(PlotView):
    def show_burn(self, res: dict, keep_view: bool = False) -> None:
        self._draw = lambda: self._burn(res)
        self.redraw(keep_view)

    def _burn(self, res: dict) -> None:
        br = res.get("_br") or {}
        if "_r" not in br:
            self.text.setText("No pressure channel: the burn rate law needs chamber pressure. "
                              "Only the average burn rate (web / burn time) is available.")
            return
        law, tm = Panel(self, 0, log=True), Panel(self, 1)
        self.panels = [law, tm]
        pu, ru = units.name("MPa"), units.name("mm/s")
        law.labels("Burn rate (pressure-integral method)", f"Chamber pressure (abs) [{pu}]",
                   f"Burn rate [{ru}]")
        law.p.legend.setOffset((10, 10))
        law.readout = _law_readout
        sel, mpa, r = br["_sel"], br["_p_abs"] / 1e6, br["_r"] * 1000
        ok = np.isfinite(r) & (r > 0) & (mpa > 0)
        for k, color, name in ((ok & ~sel, GREY, "start / tail-off (not fitted)"),
                               (ok & sel, BLUE, "fitted")):
            law.dots(np.log10(units.value(mpa[k], "MPa")), np.log10(units.value(r[k], "mm/s")),
                     color, name, 4)
        if "n" in res:
            _law_line(law, res["a_mm_s_mpa"], res["n"], mpa[sel].min() * 0.9,
                      mpa[sel].max() * 1.1, RED, units.law_text(res["a_mm_s_mpa"], res["n"])
                      + f"  (R² {res['fit_r2']:.3f})", width=2)
        if res.get("p_avg_abs_mpa") and res.get("burn_rate_avg_mm_s"):
            law.dots([math.log10(units.value(res["p_avg_abs_mpa"], "MPa"))],
                     [math.log10(units.value(res["burn_rate_avg_mm_s"], "mm/s"))], ORANGE,
                     "average point (web / burn time)", 11, "d")
        t = br["_t"] - br["_t"][0]
        p = units.value(mpa, "MPa")
        tm.labels("Pressure and Kn through the burn", "Time from burn start [s]",
                  f"Chamber pressure (abs) [{pu}]")
        kn = None
        if "_kn" in res and "_x" in br:
            kn = np.interp(br["_x"], res["_kn_x"], res["_kn"])
            tm.add_right_axis("Kn", PURPLE)
        tm.line(t, p, BLUE, "Pc (abs)")
        if kn is not None:
            tm.line(t, kn, PURPLE, "Kn", dash=True, right=True)

        def readout(x, _y):
            i = int(np.argmin(np.abs(t - x)))
            return (f"t = {t[i]:.3f} s     Pc {units.text(mpa[i], 'MPa', 3)}"
                    + (f"     Kn {kn[i]:.0f}" if kn is not None else "")
                    + (f"     r {units.text(r[i], 'mm/s', 2)}" if np.isfinite(r[i]) else ""))
        tm.readout = readout


class CombinedView(PlotView):
    def show_combined(self, c: dict | None) -> None:
        self._draw = (lambda: self._combined(c)) if c else (lambda: None)
        self.redraw()

    def _combined(self, c: dict) -> None:
        pn = Panel(self, 0, log=True)
        self.panels = [pn]
        pn.labels(f"Burn rate law: {c['propellant'] or 'propellant'}  ({len(c['burns'])} burns)",
                  f"Chamber pressure (abs) [{units.name('MPa')}]",
                  f"Burn rate [{units.name('mm/s')}]")
        pn.p.legend.setOffset((10, 10))
        pn.readout = _law_readout
        allp = [row["p_avg_mpa"] for row in c["burns"]]
        for i, row in enumerate(c["burns"]):
            color = BURN_COLORS[i % len(BURN_COLORS)]
            if i < len(c["_curves"]):
                p, r = c["_curves"][i]
                k = (p > 0) & (r > 0)
                if k.any():
                    pn.dots(np.log10(units.value(p[k], "MPa")),
                            np.log10(units.value(r[k], "mm/s")), color, None, 3)
                    allp += [float(p[k].min()), float(p[k].max())]
            pn.dots([math.log10(units.value(row["p_avg_mpa"], "MPa"))],
                    [math.log10(units.value(row["r_avg_mm_s"], "mm/s"))], color,
                    row["name"] or Path(row["file"]).stem, 11, "d", "#888")
        ink = ("#000000", "#ffffff")
        for f, dash, name in ((c["avg_fit"], False, "average points"),
                              (c["curve_fit"], True, "full curves")):
            if f:
                _law_line(pn, f["a"], f["n"], min(allp) * 0.8, max(allp) * 1.25, ink,
                          f"{name}: {units.law_text(f['a'], f['n'])}  (R² {f['r2']:.3f})",
                          width=1, dash=dash)
        for v in (c["p_min"], c["p_max"]):
            if v:
                pn.p.addItem(pg.InfiniteLine(math.log10(units.value(v, "MPa")), pen="#888"),
                             ignoreBounds=True)
