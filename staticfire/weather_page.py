"""The weather at the stand: a wind compass, and the Weather page."""
from __future__ import annotations

import math
import time

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from . import theme, units, weather
from .dashboard import TestCard, caption, set_style, set_text
from .sitemap import SiteMap

STALE_S = 5.0                # older values are not shown as if they were now


def current(cl) -> dict:
    """The latest weather, {} if there is none or the link is lost."""
    if cl is None or not cl.weather or time.monotonic() - cl.weather_rx > STALE_S:
        return {}
    return cl.weather


class WindCompass(QtWidgets.QWidget):
    """North is up. The arrow blows the way the wind does: in from where it comes from."""

    def __init__(self, size: int):
        super().__init__()
        self.setMinimumSize(size, size)
        self.w: dict = {}

    def sizeHint(self):
        return self.minimumSize()

    def show_wind(self, w: dict) -> None:
        w = {k: w.get(k) for k in ("wind_ms", "wind_deg")}
        if w != self.w:
            self.w = w
            self.update()

    def paintEvent(self, _) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        r = min(self.width(), self.height()) / 2 - 2
        p.translate(self.width() / 2, self.height() / 2)
        text, muted = QtGui.QColor(theme.c("text")), QtGui.QColor(theme.c("muted"))
        center = QtCore.Qt.AlignmentFlag.AlignCenter

        def write(x, y, s, px, color, bold=False):
            f = QtGui.QFont(self.font())
            f.setPixelSize(max(8, round(px)))
            f.setBold(bold)
            p.setFont(f)
            p.setPen(color)
            p.drawText(QtCore.QRectF(x - r, y - r, 2 * r, 2 * r), center, s)
        ring = 0.80 * r
        p.setPen(QtGui.QPen(QtGui.QColor(theme.c("line")), 2))
        p.drawEllipse(QtCore.QPointF(0, 0), ring, ring)
        for a in range(0, 360, 30):
            s, c = math.sin(math.radians(a)), -math.cos(math.radians(a))
            p.setPen(QtGui.QPen(muted, 2 if a % 90 == 0 else 1))
            p.drawLine(QtCore.QPointF(s * ring, c * ring),
                       QtCore.QPointF(s * ring * 0.94, c * ring * 0.94))
        for a, s in ((0, "N"), (90, "E"), (180, "S"), (270, "W")):
            write(0.91 * r * math.sin(math.radians(a)), -0.91 * r * math.cos(math.radians(a)),
                  s, 0.15 * r, text if s == "N" else muted, s == "N")
        ms, deg = self.w.get("wind_ms"), self.w.get("wind_deg")
        if deg is not None and ms:
            p.save()
            p.rotate(deg)
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(QtGui.QColor(theme.c("accent")))
            p.drawPolygon(QtGui.QPolygonF([QtCore.QPointF(x * r, y * r) for x, y in (
                (-0.13, -0.77), (0, -0.70), (0.13, -0.77), (0, -0.42))]))
            p.restore()
        v, unit = weather.wind_value(ms) if ms is not None else ("–", "")
        write(0, -0.04 * r, v, 0.40 * r, text, True)
        write(0, 0.24 * r, unit, 0.13 * r, muted)
        p.end()


class WindStrip(QtWidgets.QFrame):
    """Wind and air in large type, for the Ignition page."""

    def __init__(self):
        super().__init__()
        self.setObjectName("panel")
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(18, 10, 18, 10)
        lay.setSpacing(24)
        self.compass = WindCompass(168)
        lay.addStretch(1)
        lay.addWidget(self.compass)
        col = QtWidgets.QVBoxLayout()
        col.setSpacing(4)
        lay.addLayout(col)
        lay.addStretch(1)
        col.addStretch(1)
        col.addWidget(caption("Wind at the stand"))
        self.dir, self.gust, self.air, self.note = (QtWidgets.QLabel() for _ in range(4))
        self.dir.setMinimumWidth(330)              # the strip doesn't move with the text
        set_style(self.dir, "font-size:24px;font-weight:bold")
        set_style(self.gust, "font-size:16px")
        self.air.setObjectName("muted")
        for x in (self.dir, self.gust, self.air, self.note):
            col.addWidget(x)
        col.addStretch(1)
        self.hide()

    def refresh(self, cl) -> None:
        self.setVisible(bool(cl.weather))
        if not cl.weather:
            return
        w = current(cl)
        self.compass.show_wind(w)
        set_text(self.dir, direction_text(w))
        set_text(self.gust, gust_text(w))
        set_text(self.air, weather.air_text(w))
        show_missing(self.note, cl, w)


def direction_text(w: dict) -> str:
    if w.get("wind_ms") is None:
        return "No wind data"
    if w["wind_ms"] == 0:
        return "Calm"
    if "wind_deg" not in w:
        return "Direction unknown"
    return f"From {weather.compass(w['wind_deg'])}  ({w['wind_deg']}°)"


def gust_text(w: dict) -> str:
    if "wind_gust_ms" not in w:
        return ""
    s = f"Last minute: gust {' '.join(weather.wind_value(w['wind_gust_ms']))}"
    if "wind_avg_ms" in w:
        s += f", average {' '.join(weather.wind_value(w['wind_avg_ms']))}"
    return s


def show_missing(lbl: QtWidgets.QLabel, cl, w: dict) -> None:
    text = "No recent data from the stand" if not w else \
        f"No data from: {w['missing']}" if w.get("missing") else ""
    set_text(lbl, text)
    lbl.setVisible(bool(text))
    set_style(lbl, f"color:{theme.c('warn')};font-weight:bold")


class GpsPanel(QtWidgets.QFrame):
    """Where the stand is."""

    def __init__(self):
        super().__init__()
        self.setObjectName("panel")
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(14, 8, 14, 9)
        col = QtWidgets.QVBoxLayout()
        col.setSpacing(2)
        lay.addLayout(col, 1)
        col.addWidget(caption("GPS position"))
        self.pos, self.info = QtWidgets.QLabel(), QtWidgets.QLabel()
        self.pos.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        set_style(self.pos, "font-size:20px;font-weight:500")
        self.info.setWordWrap(True)
        col.addWidget(self.pos)
        col.addWidget(self.info)
        self.b_copy = QtWidgets.QPushButton("Copy")
        self.b_copy.setToolTip("Copy the coordinates, to paste in a map or a message")
        self.b_copy.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.b_copy.clicked.connect(
            lambda: QtWidgets.QApplication.clipboard().setText(self.pos.text()))
        lay.addWidget(self.b_copy, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)

    def show_position(self, w: dict) -> None:
        have, problem, color = "lat" in w, w.get("gps", ""), "muted"
        info = []
        if "alt_m" in w:
            info.append(f"{units.text(w['alt_m'], 'm', 0)} above sea level")
        if w.get("pos") == "config":
            info.append("fixed position from the config file")
        elif have and not problem:
            color = "ok"
            info = ["● Position found"] + info + (
                [f"{w['sats']} satellites"] if "sats" in w else [])
        if problem:
            color = "warn"
            info.append(f"GPS: {problem}" + (", this is the last known position"
                                             if w.get("pos") == "GPS" else ""))
        elif not have:
            info.append("No GPS on the stand computer" if w else "No recent data from the stand")
        set_text(self.pos, f"{w['lat']:.6f}, {w['lon']:.6f}" if have else "–")
        set_text(self.info, "   ·   ".join(info))
        set_style(self.info, f"color:{theme.c(color)}")
        self.b_copy.setVisible(have)


class WeatherView(QtWidgets.QWidget):
    """Compass, values and GPS; with graphs: the last hour of wind too."""

    def __init__(self, graphs: bool = True):
        super().__init__()
        self.look = None
        self.graphs = graphs
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(12)
        self.note = QtWidgets.QLabel()
        self.note.setWordWrap(True)
        outer.addWidget(self.note)

        self.body = QtWidgets.QWidget()
        outer.addWidget(self.body, 1)
        self.empty = QtWidgets.QWidget()       # keeps the note at the top
        outer.addWidget(self.empty, 1)
        lay = QtWidgets.QVBoxLayout(self.body)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)
        top = QtWidgets.QHBoxLayout()
        top.setSpacing(12)
        lay.addLayout(top, 0 if graphs else 1)
        box = QtWidgets.QFrame()
        box.setObjectName("panel")
        bl = QtWidgets.QVBoxLayout(box)
        bl.setContentsMargins(16, 12, 16, 12)
        self.compass = WindCompass(230 if graphs else 170)
        self.dir = QtWidgets.QLabel()
        self.dir.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        set_style(self.dir, "font-size:18px;font-weight:bold")
        bl.addWidget(self.compass, 1)
        bl.addWidget(self.dir)
        box.setMinimumWidth(280 if graphs else 200)
        top.addWidget(box, 2)
        grid = QtWidgets.QGridLayout()
        grid.setSpacing(12)
        top.addLayout(grid, 5)
        self.cards = {}
        for i, (key, text) in enumerate((("wind", "Wind"), ("gust", "Gust"), ("avg", "Average wind"),
                                         ("temp", "Temperature"), ("hum", "Humidity"),
                                         ("press", "Air pressure"))):
            self.cards[key] = c = TestCard(text)
            grid.addWidget(c, i // 3, i % 3)

        self.gps = GpsPanel()
        lay.addWidget(self.gps)
        self.last = QtWidgets.QLabel()
        self.last.setObjectName("muted")
        self.last.setWordWrap(True)
        if graphs:
            self._build_graphs(lay)
        lay.addWidget(self.last)

    def _build_graphs(self, lay) -> None:
        pg.setConfigOptions(antialias=True)
        self.graph = pg.GraphicsLayoutWidget()
        self.speed = self.graph.addPlot(row=0, col=0)
        self.dirs = self.graph.addPlot(row=1, col=0)
        self.graph.ci.layout.setRowStretchFactor(0, 3)
        self.graph.ci.layout.setRowStretchFactor(1, 2)
        for pl in (self.speed, self.dirs):
            pl.showGrid(x=True, y=True, alpha=0.25)
            pl.setMenuEnabled(False)
            pl.getAxis("left").setWidth(62)
            for side in ("left", "bottom"):
                pl.getAxis(side).enableAutoSIPrefix(False)
        self.dirs.setXLink(self.speed)
        self.speed.setLimits(yMin=0, minYRange=3)
        self.dirs.setYRange(0, 360, padding=0.16)
        self.dirs.setMouseEnabled(x=True, y=False)
        self.dirs.getAxis("left").setTicks([[(0, "N"), (90, "E"), (180, "S"), (270, "W"),
                                             (360, "N")]])
        self.dirs.setLabel("left", "From")
        self.dirs.setLabel("bottom", "minutes ago")
        self.c_speed = self.speed.plot(pen=pg.mkPen("#3498db", width=1), connect="finite")
        self.c_dirs = self.dirs.plot(pen=None, symbol="o", symbolSize=3, symbolPen=None,
                                     symbolBrush="#e67e22")
        self.graph.setMinimumHeight(200)
        row = QtWidgets.QHBoxLayout()
        row.setSpacing(12)
        row.addWidget(self.graph, 3)
        self.map = SiteMap()
        row.addWidget(self.map, 2)
        lay.addLayout(row, 1)

    def _colours(self) -> None:
        look = (theme.c("bg"), units.imperial())
        if look == self.look:
            return
        self.look = look
        self.graph.setBackground(theme.c("bg"))
        for pl in (self.speed, self.dirs):
            for side in ("left", "bottom"):
                pl.getAxis(side).setPen(theme.c("line"))
                pl.getAxis(side).setTextPen(theme.c("text"))
        self.speed.setLabel("left", f"Wind [{weather.wind_value(0)[1]}]")

    def refresh(self, cl) -> None:
        have = cl is not None and bool(cl.weather)
        self.body.setVisible(have)
        self.empty.setVisible(not have)
        if not have:
            self.note.show()
            set_style(self.note, "")
            set_text(self.note, "Not connected to the stand." if cl is None else
                     "No link with the stand." if not cl.link_ok else
                     "The stand has no weather sensors or GPS. Connect them to the stand computer and "
                     "set them in the [weather] section of its config file.")
            return
        w = current(cl)
        show_missing(self.note, cl, w)
        self.compass.show_wind(w)
        set_text(self.dir, direction_text(w))
        for key, name, sub in (("wind", "wind_ms", "now"), ("gust", "wind_gust_ms", "last minute"),
                               ("avg", "wind_avg_ms", "1 min")):
            v, u = weather.wind_value(w[name]) if name in w else ("–", "")
            if key == "avg" and "wind_avg_deg" in w:
                sub += f", from {weather.compass(w['wind_avg_deg'])}"
            self.cards[key].set_values(v, u, sub, name in w)
        t = w.get("temp_c")
        self.cards["temp"].set_values(units.number(t, "°C", 1) if t is not None else "–",
                                      units.name("°C") if t is not None else "", "", t is not None)
        h = w.get("humidity_pct")
        self.cards["hum"].set_values("–" if h is None else str(h), "" if h is None else "%", "",
                                     h is not None)
        q = w.get("pressure_hpa")
        v, u = weather.pressure_value(q) if q is not None else ("–", "")
        self.cards["press"].set_values(v, u, "", q is not None)

        self.gps.show_position(w)
        if self.graphs:
            self._colours()
            self._draw(cl)
            self.map.show_position(w)
        d = cl.last_fired
        self.last.setVisible(d is not None)
        if d:
            set_text(self.last, f"Last firing, {time.strftime('%H:%M:%S', time.localtime(d['utc']))}: "
                     + (",  ".join(x for x in (weather.wind_text(d), weather.air_text(d)) if x)
                        or "no data") + f"   ·   {d['file']}")

    def _draw(self, cl) -> None:
        hist = np.array(list(cl.weather_hist), float).reshape(-1, 3)
        x = (hist[:, 0] - time.monotonic()) / 60
        self.c_speed.setData(x, hist[:, 1] * float(weather.wind_factor()))
        ok = np.isfinite(hist[:, 2])
        self.c_dirs.setData(x[ok], hist[ok, 2])
        if self.speed.vb.autoRangeEnabled()[0]:          # until the user zooms
            self.speed.setXRange(min(-2.0, float(x[0]) if len(x) else -2.0), 0, padding=0.01)
            self.speed.vb.enableAutoRange(axis="x")


class WeatherPage(QtWidgets.QWidget):
    def __init__(self):
        super().__init__()
        self.cl = None
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 16)
        lay.setSpacing(12)
        title = QtWidgets.QLabel("Weather at the stand")
        title.setObjectName("title")
        lay.addWidget(title)
        self.view = WeatherView()
        lay.addWidget(self.view, 1)
        self.timer = QtCore.QTimer(self, interval=500, timeout=self.refresh)

    def showEvent(self, ev) -> None:
        self.refresh()
        self.timer.start()

    def hideEvent(self, ev) -> None:
        self.timer.stop()

    def set_client(self, cl) -> None:
        self.cl = cl
        self.refresh()

    def refresh(self) -> None:
        self.view.refresh(self.cl)
