"""Looks of the station app: light and dark colours, style sheet, icons."""
from __future__ import annotations

from pathlib import Path

from PyQt6 import QtCore, QtGui, QtSvg, QtWidgets

from . import prefs

LIGHT = {"bg": "#f3f5f8", "card": "#ffffff", "line": "#dbe1e8", "text": "#1c2733",
         "muted": "#66727f", "hover": "#e9eef4", "field": "#ffffff", "accent": "#e8590c",
         "ok": "#1e8449", "bad": "#c0392b", "warn": "#a84300",
         # the side menu is dark in both
         "nav": "#16243d", "nav_line": "#16243d", "nav_hover": "#1c2d4d", "nav_on": "#22355a"}
DARK = {"bg": "#0b1220", "card": "#14203a", "line": "#2b3956", "text": "#ecf1fd",
        "muted": "#9ba9c2", "hover": "#1d2c4c", "field": "#0f192e", "accent": "#f2561b",
        "ok": "#5fd39a", "bad": "#ff7466", "warn": "#ffb454",
        "nav": "#16243d", "nav_line": "#313f58", "nav_hover": "#1c2d4d", "nav_on": "#22355a"}
GRAPH = {"bg": DARK["bg"], "axis": "#5c6b88", "text": "#b4c0d6"}       # the dark graphs, in both
_now = LIGHT


def c(name: str) -> str:
    """A colour of the theme in use."""
    return _now[name]


def is_dark() -> bool:
    return _now is DARK


def apply(app: QtWidgets.QApplication, choice: str) -> None:
    """choice: "system", "light" or "dark"."""
    global _now
    S = QtCore.Qt.ColorScheme
    hints = app.styleHints()
    hints.setColorScheme({"light": S.Light, "dark": S.Dark}.get(choice, S.Unknown))
    dark = choice == "dark" or (choice != "light" and hints.colorScheme() == S.Dark)
    _now = DARK if dark else LIGHT
    if app.style().name().lower() != "fusion":
        app.setStyle("Fusion")                    # looks the same on every system
    t, R = _now, QtGui.QPalette.ColorRole
    p = QtGui.QPalette()
    for role, col in ((R.Window, "bg"), (R.WindowText, "text"), (R.Base, "field"),
                      (R.AlternateBase, "hover"), (R.Text, "text"), (R.Button, "card"),
                      (R.ButtonText, "text"), (R.ToolTipBase, "card"), (R.ToolTipText, "text"),
                      (R.Highlight, "accent"), (R.PlaceholderText, "muted"), (R.Link, "accent"),
                      (R.Mid, "line")):
        p.setColor(role, QtGui.QColor(t[col]))
    p.setColor(R.HighlightedText, QtGui.QColor("white"))
    for role in (R.Text, R.WindowText, R.ButtonText):
        p.setColor(QtGui.QPalette.ColorGroup.Disabled, role, QtGui.QColor(t["muted"]))
    app.setPalette(p)
    app.setStyleSheet(QSS % {**t, "tick": _tick()})


def _tick() -> str:
    """The check mark: a style sheet can only take it from a file."""
    f = prefs.user_dir("cache") / "tick.png"
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        if not f.exists():
            icon("tick", "#ffffff", 32).pixmap(32, 32).save(str(f))
        return f'image:url("{f.as_posix()}");'
    except OSError:
        return ""                        # then a checked box is only filled


QSS = """
QGroupBox { background:%(card)s; border:1px solid %(line)s; border-radius:8px;
            margin-top:20px; padding:6px; }
QGroupBox::title { subcontrol-origin:margin; left:4px; top:2px; color:%(muted)s; }
QPushButton { background:%(card)s; color:%(text)s; border:1px solid %(line)s;
              border-radius:6px; padding:5px 12px; }
QPushButton:hover { background:%(hover)s; }
QPushButton:pressed { background:%(line)s; }
QPushButton:checked { background:%(accent)s; border-color:%(accent)s; color:white; }
QPushButton:disabled { color:%(muted)s; background:%(bg)s; }
QPlainTextEdit, QTableWidget, QListWidget { background:%(field)s; border:1px solid %(line)s;
              border-radius:6px; gridline-color:%(line)s; }
QHeaderView::section { background:%(hover)s; color:%(muted)s; border:none; padding:5px 8px; }
QTabWidget::pane { border:1px solid %(line)s; border-radius:6px; }
QTabBar::tab { background:transparent; color:%(muted)s; padding:7px 14px;
               border-bottom:2px solid transparent; }
QTabBar::tab:selected { color:%(text)s; border-bottom:2px solid %(accent)s; }
QCheckBox::indicator, QRadioButton::indicator { width:16px; height:16px;
              border:1px solid %(muted)s; background:%(field)s; }
QCheckBox::indicator { border-radius:4px; }
QRadioButton::indicator { border-radius:9px; }
QCheckBox::indicator:checked { background:%(accent)s; border-color:%(accent)s; %(tick)s }
QRadioButton::indicator:checked { border:5px solid %(accent)s; width:8px; height:8px;
              background:white; }
QCheckBox::indicator:disabled, QRadioButton::indicator:disabled { border-color:%(line)s; }
QSplitter::handle { background:transparent; }
#nav { background:%(nav)s; border:none; border-right:1px solid %(nav_line)s; }
#nav QLabel { color:#9aa8c1; }
#nav QLabel#brand { color:white; font-size:16px; font-weight:bold; }
#nav QPushButton { background:transparent; color:#dfe7f7; border:none; border-radius:6px;
                   text-align:left; padding:9px 10px; font-size:14px; }
#nav QPushButton:hover { background:%(nav_hover)s; }
#nav QPushButton:checked { background:%(nav_on)s; color:white; font-weight:bold;
                   border-left:3px solid %(accent)s; }
#nav QPushButton#navsmall { color:#9aa8c1; font-size:13px; padding:6px 10px; }
#nav QPushButton#navsmall:hover { color:white; }
#nav QPushButton:disabled, #nav QPushButton#navsmall:disabled { color:#5a6b8c; }
#navline { background:#313f58; border:none; }
#card { background:%(card)s; border:1px solid %(line)s; border-radius:12px; text-align:left; }
#card:hover, #card:focus { border:2px solid %(accent)s; background:%(card)s; }
#card QLabel { background:transparent; }
QLabel#title { font-size:26px; font-weight:bold; }
QLabel#cardtitle { font-size:18px; font-weight:bold; }
#panel { background:%(card)s; border:1px solid %(line)s; border-radius:6px; }
#panel QLabel { background:transparent; }
#freeze { background:%(card)s; border:1px solid %(warn)s; border-radius:6px; }
#freeze QLabel { color:%(warn)s; font-weight:bold; background:transparent; }
#row { border:none; border-bottom:1px solid %(line)s; }
QLabel#caption { color:%(muted)s; font-size:11px; font-weight:bold; }
QLabel#muted { color:%(muted)s; }
"""

_P = {   # 24 x 24, drawn with lines
    "tick": "M5 12.5 L10 17.5 L19 7",
    "home": "M4 11 L12 4 L20 11 M6 10 V20 H18 V10 M10 20 V14 H14 V20",
    "station": "M12 12 V21 M8 21 H16 M8.5 8.5 A5 5 0 0 0 8.5 15.5 M15.5 8.5 A5 5 0 0 1 15.5 15.5 "
               "M5.6 5.6 A9 9 0 0 0 5.6 18.4 M18.4 5.6 A9 9 0 0 1 18.4 18.4 M11 12 H13",
    "ignition": "M12 3 C13 7 18 9 18 14.5 A6 6 0 0 1 6 14.5 C6 12 7.5 10.5 8.5 9 "
                "C9 11 10 11.5 10.5 11.5 C11.5 9 10.5 6 12 3 Z",
    "weather": "M3 9 H14 A2.5 2.5 0 1 0 11.5 6.5 M3 13 H18.5 A2.5 2.5 0 1 1 16 15.5 M3 17 H10",
    "launch": "M12 3 C15.5 6 16.5 10 16 16 H8 C7.5 10 8.5 6 12 3 Z M8 12 L5 15.5 V19 L8.2 17 "
              "M16 12 L19 15.5 V19 L15.8 17 M12 18.5 V21.5 M12 9 V10.5",
    "local": "M5 5 H19 V15 H5 Z M2.5 19 H21.5 M8 10.5 H10 L11.5 8 L13 12.5 L14 10.5 H16",
    "daq": "M3 6 H21 V18 H3 Z M6 13 H8.5 L10.5 9 L13 15.5 L15 12 H18",
    "analysis": "M4 4 V20 H20 M7 16 C9 6 11 6 13 9 S17 14 19 15",
    "altimeter": "M7 3 H17 V21 H7 Z M10 7 H14 V11 H10 Z M10 14.5 H14 M10 17.5 H14 M4 7 H7 M4 12 H7 "
                 "M4 17 H7 M17 7 H20 M17 12 H20 M17 17 H20",
    "settings": "M4 7 H13 M17 7 H20 M15 5 V9 M4 12 H7 M11 12 H20 M9 10 V14 "
                "M4 17 H14 M18 17 H20 M16 15 V19",
    "swap": "M4 8.5 H19 M15.5 5 L19 8.5 L15.5 12 M20 15.5 H5 M8.5 12 L5 15.5 L8.5 19",
    "unlink": "M12 4 V11 M7.8 6.5 A7.5 7.5 0 1 0 16.2 6.5",
}


def app_icon() -> QtGui.QIcon:
    return QtGui.QIcon(str(Path(__file__).with_name("icon.svg")))


def icon(name: str, color: str, size: int = 22) -> QtGui.QIcon:
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><path d="{_P[name]}" '
           f'fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" '
           'stroke-linejoin="round"/></svg>')
    pm = QtGui.QPixmap(size * 2, size * 2)
    pm.fill(QtCore.Qt.GlobalColor.transparent)
    p = QtGui.QPainter(pm)
    QtSvg.QSvgRenderer(svg.encode()).render(p)
    p.end()
    pm.setDevicePixelRatio(2)
    return QtGui.QIcon(pm)
