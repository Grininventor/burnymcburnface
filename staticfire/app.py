"""The station app: one window with a side menu.

    Home       choose what to do
    DAQ        record a test: over the radio with the stand ("station"), or from a T7
               connected to this computer ("local")
    Ignition   fire anything over the radio, no test data is recorded
    Launch     the same with the weather and location of the pad around it
    Altimeter  an Altus Metrum flight computer on USB or by radio (its own connection)
    Weather    wind, air and GPS at the stand, live
    Analysis, Settings

There is one connection at a time: the radio (shared by its pages) or the T7. The menu locks while the stand is armed, and Esc is ABORT on every page.
"""
from __future__ import annotations

import argparse
import copy
import logging
import sys
from pathlib import Path

from PyQt6 import QtCore, QtGui, QtWidgets

from . import inputs, prefs, speech, theme, units
from .config import DEFAULTS, load_config
from .station import AnalysisTab, Bridge, FiringPage
from .station_client import StationClient
from .testinfo import UnitSpin
from .altimeter_page import AltimeterPage
from .altus import Telemetry
from .flight_view import RocketSettings, load_settings as rocket_settings
from .voice import Voice, VoiceDialog
from .sitemap import OfflineMaps, maps
from .weather_page import WeatherPage

log = logging.getLogger("app")

PAGES = [("home", "Home"), ("launch", "Launch"), ("daq", "DAQ"), ("ignition", "Ignition"),
         ("altimeter", "Altimeter"), ("analysis", "Analysis"), ("weather", "Weather"), ("settings", "Settings")]
DAQ_PAGES = {"station": "Remote DAQ", "local": "Local DAQ"}      # chosen on the DAQ page
FIRING_PAGES = (*DAQ_PAGES, "ignition", "launch")
CARDS = [
    ("launch", "Launch", "Launch control: ignition, wind, weather and location of the pad, "
                         "then the rocket's telemetry in flight."),
    ("daq", "DAQ", "Record a static fire: thrust, pressure, temperatures. Over the radio, or "
                   "from a T7 on this computer."),
    ("ignition", "Ignition", "Fire motors, launches, fireworks and more over the radio. No "
                             "test data is recorded."),
    ("altimeter", "Altimeter", "Altus Metrum flight computers: settings, pyro channels, igniter "
                               "test and flight downloads."),
    ("analysis", "Analysis", "Open a recorded test: impulse, Isp, burn rate, reports."),
    ("weather", "Weather", "Wind, temperature, pressure and GPS position at the stand."),
    ("settings", "Settings", "Units, colours, voice and files."),
]
DAQ_CARDS = [
    ("station", "Remote DAQ", "The stand computer records and fires the motor. This computer "
                              "controls it over the radio."),
    ("local", "Local DAQ", "A T7 connected to this computer records. No radio and no firing: "
                           "use it with a separate ignition system."),
]
SETTINGS = {"units": "metric", "theme": "system", "live": "black", "start": "home",
            "log": "show"}
CHOICES = {
    "units": [("Metric  (N, bar, mm, g)", "metric"), ("Imperial  (lbf, psi, in, lb)", "imperial")],
    "theme": [("Same as the system", "system"), ("Light", "light"), ("Dark", "dark")],
    "live": [("Dark", "black"), ("White (easier to read in sunlight)", "white")],
    "start": [("Home", "home"), ("Launch", "launch"), ("Remote DAQ", "station"),
              ("Ignition", "ignition"), ("Analysis", "analysis"), ("Weather", "weather")],
    "log": [("Shown", "show"), ("Hidden (problems still appear)", "hide")],
}


def load_settings() -> dict:
    """What was chosen on this computer; anything unknown falls back to the default."""
    saved = prefs.load("app")
    out = {k: saved[k] if saved.get(k) in [v for _, v in CHOICES[k]] else d
           for k, d in SETTINGS.items()}
    if isinstance(saved.get("voice"), bool):
        out["voice"] = saved["voice"]
    return out


def label(text: str, name: str = "", wrap: bool = False) -> QtWidgets.QLabel:
    w = QtWidgets.QLabel(text)
    w.setObjectName(name)
    w.setWordWrap(wrap)
    return w


class Card(QtWidgets.QPushButton):
    def __init__(self, key: str, title: str, text: str):
        super().__init__()
        self.key = key
        self.setObjectName("card")
        self.setAccessibleName(title)
        self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.setMinimumSize(300, 136)
        self.setMaximumHeight(160)
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                           QtWidgets.QSizePolicy.Policy.Expanding)
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(22, 14, 22, 14)
        self.pic = QtWidgets.QLabel()
        for w in (self.pic, label(title, "cardtitle"), label(text, "muted", True)):
            w.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            lay.addWidget(w)
        lay.addStretch(1)
        self.recolor()

    def recolor(self):
        self.pic.setPixmap(theme.icon(self.key, theme.c("accent"), 30).pixmap(30, 30))


class ChoicePage(QtWidgets.QWidget):
    """A question and cards to answer it."""

    def __init__(self, main, title: str, cards: list, info: str = ""):
        super().__init__()
        self.outer = QtWidgets.QVBoxLayout(self)
        self.outer.setContentsMargins(40, 36, 40, 24)
        self.outer.addWidget(label(title, "title"))
        self.info = label(info, "muted", True)
        self.outer.addWidget(self.info)
        self.outer.addSpacing(16)
        grid = QtWidgets.QGridLayout()
        grid.setSpacing(16)
        self.cards = []
        for i, (key, name, text) in enumerate(cards):
            card = Card(key, name, text)
            card.clicked.connect(lambda _, k=key: main.go(k))
            grid.addWidget(card, i // 2, i % 2)
            self.cards.append(card)
        self.outer.addLayout(grid, 1)
        self.outer.addSpacing(12)


class HomePage(ChoicePage):
    def __init__(self, main):
        super().__init__(main, "What do you want to do?", CARDS)
        self.outer.addStretch(1)


class DaqPage(ChoicePage):
    def __init__(self, main):
        super().__init__(main, "Where is the DAQ?", DAQ_CARDS,
                         "To change it later, click DAQ again or Change DAQ in the menu.")
        self.b_sim = QtWidgets.QPushButton("Try Local DAQ without hardware (simulator)")
        self.b_sim.clicked.connect(lambda: main.go("local", sim=True))
        self.outer.addWidget(self.b_sim, 0, QtCore.Qt.AlignmentFlag.AlignLeft)
        self.outer.addStretch(1)


class SettingsPage(QtWidgets.QScrollArea):
    def __init__(self, main):
        super().__init__()
        self.setWidgetResizable(True)
        self.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        inner = QtWidgets.QWidget()
        self.setWidget(inner)
        lay = QtWidgets.QVBoxLayout(inner)
        lay.setContentsMargins(40, 36, 40, 24)
        inner.setMaximumWidth(820)
        lay.addWidget(label("Settings", "title"))
        lay.addWidget(label("Saved on this computer.", "muted"))

        self.boxes = {}

        def box(title):
            g = QtWidgets.QGroupBox(title)
            f = QtWidgets.QFormLayout(g)
            f.setContentsMargins(14, 14, 14, 14)
            f.setVerticalSpacing(10)
            lay.addWidget(g)
            return f

        def choice(form, key, text):
            cb = QtWidgets.QComboBox()
            for t, v in CHOICES[key]:
                cb.addItem(t, v)
            cb.setCurrentIndex(cb.findData(main.settings[key]))
            cb.currentIndexChanged.connect(lambda _: main.set_setting(key, cb.currentData()))
            form.addRow(text, cb)
            self.boxes[key] = cb
        f = box("Units")
        choice(f, "units", "Show values in")
        f.addRow(label("Changes the display and new reports. Recordings, CSV, JSON and .eng "
                       "files always keep the units of the config file.", "muted", True))
        f = box("Appearance")
        choice(f, "theme", "Colours")
        choice(f, "live", "Live graphs")
        choice(f, "log", "Event log")
        choice(f, "start", "When the app opens, show")
        f.addRow(label("All except Home and Analysis connect to the radio at once.", "muted", True))
        f = box("Voice")
        self.chk_voice = QtWidgets.QCheckBox("Spoken countdown and announcements")
        self.chk_voice.setChecked(main.voice.enabled)
        self.chk_voice.toggled.connect(main.set_voice_on)
        f.addRow(self.chk_voice)
        self.b_voice = QtWidgets.QPushButton("Choose voice and timing…")
        self.b_voice.clicked.connect(main.choose_voice)
        self.voice_lbl = QtWidgets.QLabel()
        f.addRow(self.voice_lbl, self.b_voice)
        f = box("Rocket telemetry (Altus Metrum)")
        f.addRow(RocketSettings(main.altus))
        f = box("Offline maps")
        self.maps = OfflineMaps()
        f.addRow(self.maps)
        f = box("Files")
        self.cfg_lbl = label(main.cfg_path, "", True)
        self.cfg_lbl.setTextInteractionFlags(
            QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        f.addRow("Config", self.cfg_lbl)
        row = QtWidgets.QHBoxLayout()
        row.setSpacing(8)
        for t, fn in (("Open config file", lambda: main.open_path(main.cfg_path)),
                      ("Show config folder", lambda: main.open_path(Path(main.cfg_path).parent)),
                      ("Show data folder", lambda: main.open_path(
                          main.cfg["station"]["data_dir"]))):
            b = QtWidgets.QPushButton(t)
            b.clicked.connect(fn)
            row.addWidget(b)
        row.addStretch(1)
        f.addRow(row)
        f.addRow(label("Sensors, wiring, radio and safety limits are in the config file. It is "
                       "read again each time the app connects.", "muted", True))
        lay.addStretch(1)


class MainWindow(QtWidgets.QMainWindow):
    def __init__(self, config: str, sim: bool = False, connection: str | None = None,
                 device: str | None = None):
        super().__init__()
        self.cfg_path = str(Path(config).resolve())
        self.sim, self.connection, self.device = sim, connection, device
        self.settings = load_settings()
        units.use(self.settings["units"])
        self.app = QtWidgets.QApplication.instance()
        theme.apply(self.app, self.settings["theme"])
        self.app.styleHints().colorSchemeChanged.connect(self.system_colours_changed)
        self.cfg_error = ""
        self.cfg = self.read_config()
        self.altus = Telemetry(self.cfg["station"]["data_dir"], rocket_settings())
        self.kind = ""                       # connection open now: "", "radio" or "daq" (T7 here)
        self.daq_choice = ""                 # "station" or "local", as long as it is connected
        self.client = self.node = self.node_thread = None
        self.fire: FiringPage | None = None
        self.voice_dlg = None
        self._locked = None

        st = self.cfg["station"]
        pick = speech.load_choice()          # made in the Voice window on this computer
        self.voice = Voice(pick.get("voice_name", st.get("voice_name", "")), 30, self,
                           pick.get("earlier_ms", 0))
        self.voice.enabled = self.settings.get("voice", bool(st.get("voice", True)))

        root = QtWidgets.QWidget()
        self.setCentralWidget(root)
        lay = QtWidgets.QHBoxLayout(root)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        nav = QtWidgets.QFrame()
        nav.setObjectName("nav")
        nav.setFixedWidth(172)
        nl = QtWidgets.QVBoxLayout(nav)
        nl.setContentsMargins(10, 18, 10, 14)
        nl.setSpacing(4)
        brand = QtWidgets.QHBoxLayout()
        brand.setSpacing(8)
        pic = QtWidgets.QLabel()
        pic.setPixmap(theme.app_icon().pixmap(44, 44))
        brand.addWidget(pic)
        brand.addWidget(label(f"Burny<br><span style='color:{theme.DARK['accent']}'>McBurnface"
                              "</span>", "brand"), 1)
        nl.addLayout(brand)
        nl.addSpacing(14)
        self.nav = {}
        for key, text in PAGES:
            if key == "settings":
                nl.addStretch(1)
            b = QtWidgets.QPushButton("  " + text)
            b.setIcon(theme.icon(key, "#dfe7f7"))
            b.setIconSize(QtCore.QSize(22, 22))
            b.setCheckable(True)
            b.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
            b.clicked.connect(lambda _, k=key: self.go(k))
            nl.addWidget(b)
            self.nav[key] = b
        nl.addSpacing(6)
        line = QtWidgets.QFrame()
        line.setObjectName("navline")
        line.setFixedHeight(1)
        nl.addWidget(line)
        nl.addSpacing(6)
        link = QtWidgets.QHBoxLayout()       # lined up with the icons and texts of the menu
        link.setContentsMargins(16, 0, 0, 0)
        link.setSpacing(20)
        self.link_dot = QtWidgets.QLabel()
        self.link_dot.setFixedSize(10, 10)
        link.addWidget(self.link_dot)
        self.link_lbl = label("", "")
        link.addWidget(self.link_lbl, 1)
        nl.addLayout(link)
        nl.addSpacing(2)
        self.b_change = QtWidgets.QPushButton("  Change DAQ")
        self.b_change.clicked.connect(lambda: self.go("daq"))
        self.b_disconnect = QtWidgets.QPushButton("  Disconnect")
        self.b_disconnect.clicked.connect(lambda: (self.disconnect_stand(), self.update_nav()))
        for b, pic in ((self.b_change, "swap"), (self.b_disconnect, "unlink")):
            b.setObjectName("navsmall")
            b.setIcon(theme.icon(pic, "#9aa8c1"))
            b.setIconSize(QtCore.QSize(22, 22))
            b.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
            nl.addWidget(b)
        lay.addWidget(nav)

        self.stack = QtWidgets.QStackedWidget()
        lay.addWidget(self.stack, 1)
        self.maps = maps()
        self.home, self.daq_page = HomePage(self), DaqPage(self)
        self.analysis = AnalysisTab(self.cfg)
        self.settings_page = SettingsPage(self)
        self.weather_page = WeatherPage()
        self.altimeter = AltimeterPage(self)
        for w in (self.home, self.daq_page, self.analysis, self.settings_page, self.weather_page,
                  self.altimeter):
            self.stack.addWidget(w)
        self.page = ""
        self.show_page("home")
        self.show_config_info()
        self.show_voice_name()

        QtGui.QShortcut(QtGui.QKeySequence("Escape"), self, activated=self.escape)
        self.timer = QtCore.QTimer(self, interval=250, timeout=self.update_nav)
        self.timer.start()
        self.update_nav()
        scr = QtGui.QGuiApplication.primaryScreen()
        g = scr.availableGeometry() if scr is not None else QtCore.QRect(0, 0, 1400, 900)
        self.resize(min(1480, int(g.width() * 0.95)), min(920, int(g.height() * 0.92)))

    # ------------------------------------------------------------ config
    def read_config(self) -> dict:
        try:
            self.cfg_error = ""
            return load_config(self.cfg_path)
        except Exception as e:
            self.cfg_error = str(e)
            log.error("config: %s", e)
            cfg = copy.deepcopy(DEFAULTS)    # enough for Analysis and Settings
            cfg["station"]["data_dir"] = str(Path(self.cfg_path).parent)
            return cfg

    def show_config_info(self) -> None:
        if self.cfg_error:
            self.home.info.setText(f"<b style='color:{theme.c('bad')}'>The config file has a "
                                   f"problem:</b> {self.cfg_error}<br>{self.cfg_path}")
            return
        r = self.cfg["radio"]
        radio = f"{r['stand_host']} (network)" if r["type"] == "udp" else r["station_port"]
        self.home.info.setText(f"Radio: {radio}   ·   Config: {self.cfg_path}")

    @staticmethod
    def open_path(p) -> None:
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(p)))

    # ------------------------------------------------------------ pages
    def stand_state(self) -> str:
        """The stand's last known state, or SAFE when there is no connection."""
        return (self.client.status.get("state") or "SAFE") if self.client else "SAFE"

    def busy(self) -> bool:
        return self.client is not None and self.client.link_ok and self.stand_state() != "SAFE"

    def go(self, key: str, sim: bool = False) -> bool:
        """Open a page from the menu, connecting first if it needs that."""
        ok = self._go(key, sim)
        self.update_nav()
        return ok

    def _go(self, key: str, sim: bool) -> bool:
        if key in self.locked_pages():
            return False
        if key == "daq":
            if self.busy() or (self.daq_choice and self.page not in DAQ_PAGES):
                key = self.here() if self.busy() else self.daq_choice
            else:
                self.show_page("daq")        # choose
                return True
        if key not in FIRING_PAGES and not (key == "weather" and not self.kind):
            self.show_page(key)              # Weather uses the connection that is open
            return True
        kind = "daq" if key == "local" else "radio"
        if self.kind != kind or (sim and not self.node.simulate):
            if not self.disconnect_stand():
                return False
            QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.CursorShape.WaitCursor)
            try:
                err = self.connect_daq(sim or self.sim) if kind == "daq" else \
                    self.connect_radio()
            finally:
                QtWidgets.QApplication.restoreOverrideCursor()
            if err:
                self.show_page("home")
                self.connect_failed(kind, err)
                return False
        if key != "weather":
            self.fire.set_purpose("record" if key in DAQ_PAGES else key)
        if key in DAQ_PAGES:
            self.daq_choice = key
        self.show_page(key)
        return True

    def show_page(self, key: str) -> None:
        self.page = key
        self.stack.setCurrentWidget({"home": self.home, "daq": self.daq_page,
                                     "analysis": self.analysis,
                                     "altimeter": self.altimeter,
                                     "settings": self.settings_page,
                                     "weather": self.weather_page}.get(key, self.fire))
        self.stack.setFocus()                # not on the first button or card
        self.setWindowTitle("Burny McBurnface: " + {**dict(PAGES), **DAQ_PAGES}[key] + (
            " (SIMULATOR)" if key == "local" and self.node and self.node.simulate else ""))

    def show_run(self, path: str) -> None:
        self.analysis.load(path)
        if "analysis" not in self.locked_pages():      # armed again meanwhile: stay there
            self.show_page("analysis")
        self.update_nav()

    def here(self) -> str:
        """The page that controls the open connection."""
        if self.kind == "daq":
            return "local"
        return "station" if self.fire.purpose == "record" else self.fire.purpose

    def locked_pages(self) -> set:
        """While a test runs, what must not be opened. While armed: everything but the
        page with the ABORT button."""
        if not self.busy():
            return set()
        keep = {self.here()}
        if self.here() in DAQ_PAGES:
            keep.add("daq")                  # its place in the menu
        if self.stand_state() not in ("ARMED", "COUNTDOWN", "FIRING"):
            keep.add("analysis")
        return {*dict(PAGES), *DAQ_PAGES} - keep

    def update_nav(self) -> None:
        self.maps.set_paused(self.busy())
        locked = self.locked_pages()
        for key, b in self.nav.items():
            b.setEnabled(key not in locked)
            b.setChecked(key == ("daq" if self.page in DAQ_PAGES else self.page))
        if locked and self.page not in FIRING_PAGES and (
                self.page in locked or self.page == "daq"):
            # armed (perhaps from elsewhere) while looking at something else
            self.show_page(self.here())
            self.update_nav()
            return
        self.b_change.setVisible(self.page in DAQ_PAGES)
        self.b_change.setEnabled(not locked)
        self.b_disconnect.setVisible(bool(self.kind))
        self.b_disconnect.setEnabled(not locked)
        what = "T7" if self.kind == "daq" else "Radio"
        if not self.kind:
            dot, text = "#5a6b8c", "Not connected"
        elif self.client.link_ok:
            state = self.stand_state()
            colour = "#9aa8c1" if state == "SAFE" else "#ffb454"
            dot, text = "#4cc97e", (f"<span style='color:#dfe7f7'>{what} OK</span><br>"
                                    f"<span style='color:{colour}'>{state}</span>")
        else:
            dot, text = "#ff7466", f"<b style='color:#ff7466'>{what}: no link</b>"
        if self.link_lbl.text() != text:
            self.link_lbl.setText(text)
            self.link_dot.setStyleSheet(f"background:{dot}; border-radius:5px;")

    def escape(self) -> None:
        # elsewhere only while something could fire: Esc must not end a mere recording
        if self.fire is not None and (self.page in FIRING_PAGES or self.stand_state() in
                                      ("ARMED", "COUNTDOWN", "FIRING")):
            self.fire.do_abort()

    # ------------------------------------------------------------ connection
    def connect_radio(self) -> str:
        """Returns an error, or ""."""
        cfg = self.read_config()
        if self.cfg_error:
            self.show_config_info()
            return self.cfg_error
        self.cfg = cfg
        self.altus.folder = cfg["station"]["data_dir"]
        self.show_config_info()
        try:
            client = StationClient(cfg)
        except Exception as e:                  # e.g. the radio isn't plugged in
            return str(e)
        self._connected("radio", cfg, client)
        return ""

    def connect_daq(self, sim: bool) -> str:
        from . import direct
        try:
            cfg, node, th, client = direct.start(self.cfg_path, sim, self.connection,
                                                 self.device)
        except Exception as e:
            log.error("%s", e)
            return str(e)
        self.node, self.node_thread = node, th
        self._connected("daq", cfg, client)
        return ""

    def _connected(self, kind: str, cfg: dict, client: StationClient) -> None:
        self.kind, self.client = kind, client
        self.analysis.cfg = cfg
        self._make_fire(cfg, client)
        self.weather_page.set_client(client)
        client.start()

    def _make_fire(self, cfg: dict, client: StationClient) -> None:
        bridge = Bridge()
        client.on_status[:] = [bridge.status.emit]
        client.on_telem[:] = [bridge.telem.emit]
        client.on_event[:] = [bridge.event.emit]
        client.on_fired[:] = [bridge.fired.emit]
        self.fire = FiringPage(cfg, client, bridge, self)
        self.fire.set_graph_colours(self.settings["live"] == "white")
        self.fire.show_log(self.settings["log"] == "show")
        self.stack.addWidget(self.fire)

    def new_inputs(self, page: FiringPage, layout: list) -> None:
        """The stand's inputs were changed: the firing page again, for the new channels."""
        old = self.fire
        if page is not old or old is None:
            return                               # disconnected or done meanwhile
        if inputs.current(old.cfg) != layout:    # with a T7 here, the stand program did it
            try:
                inputs.apply(old.cfg, layout)
            except ValueError as e:
                old.say(f"CHECK: the stand's inputs can't be shown: {e}", True)
                return
        self.client.chans = old.cfg["channels"]
        shown = self.stack.currentWidget() is old
        old.shut_down()
        self._make_fire(old.cfg, self.client)
        new = self.fire
        new.log.setPlainText(old.log.toPlainText())
        new.info.set_meta(old.info.get_meta())
        new.chk_auto.setChecked(old.chk_auto.isChecked())
        new.post_burn.setValue(old.post_burn.value())
        new.set_purpose(old.purpose)
        for n, b in old.cd_buttons.items():
            if b.isChecked():
                new.cd_buttons[n].setChecked(True)
        new.b_free.setChecked(old.b_free.isChecked())
        for i in range(old.runs.count()):
            new.runs.addItem(old.runs.itemText(i))
        if old.tabs.currentWidget() is old.setup_tab:
            new.show_setup()
        new.inputs_seen = layout
        if shown:
            self.stack.setCurrentWidget(new)
        self.stack.removeWidget(old)
        old.deleteLater()
        self.update_nav()

    def connect_failed(self, kind: str, err: str) -> None:
        if kind == "daq":
            QtWidgets.QMessageBox.critical(
                self, "T7 on this computer", f"Cannot use the T7:\n{err}\n\nConnect it to this "
                "computer by USB or network cable, then try again.")
        else:
            QtWidgets.QMessageBox.critical(
                self, "Radio", f"Cannot open the radio link:\n{err}\n\nWithout a radio you can "
                "still record with Local DAQ (a T7 connected to this computer).")

    def disconnect_stand(self) -> bool:
        """Close the connection. False: the user wants to stay."""
        if not self.kind:
            return True
        Yes = QtWidgets.QMessageBox.StandardButton.Yes
        if self.busy():
            if QtWidgets.QMessageBox.question(
                    self, "Disconnect", f"Stand is {self.stand_state()}. Send ABORT and "
                    "disconnect?") != Yes:
                return False
            try:
                self.client.abort()
            except Exception:
                pass
        elif self.kind == "daq" and self.client.status.get("rec"):
            if QtWidgets.QMessageBox.question(
                    self, "Disconnect", "Stop the recording, save it and disconnect?") != Yes:
                return False
        self.fire.shut_down()
        self.client.stop()
        if self.node is not None:
            self.node.running = False        # saves a recording in progress, closes the T7
            self.node_thread.join(30)
        self.weather_page.set_client(None)
        if self.page in FIRING_PAGES or self.page == "weather":
            self.show_page("home")
        self.stack.removeWidget(self.fire)
        self.fire.deleteLater()
        self.kind = self.daq_choice = ""
        self.client = self.node = self.node_thread = self.fire = None
        return True

    def closeEvent(self, ev) -> None:
        if not self.disconnect_stand():
            ev.ignore()
            return
        self.timer.stop()
        self.altimeter.close_all()
        self.altus.stop()
        ev.accept()

    # ------------------------------------------------------------ settings
    def save_settings(self) -> None:
        try:
            prefs.save("app", self.settings)
        except OSError as e:
            log.warning("could not save the settings: %s", e)

    def set_setting(self, key: str, val: str) -> None:
        self.settings[key] = val
        self.save_settings()
        if key == "units":
            units.use(val)
            for s in self.findChildren(UnitSpin):
                s.units_changed()
            if self.fire is not None:
                self.fire.units_changed()
            self.analysis.units_changed()
            self.altimeter.look_changed()
        elif key == "theme":
            self.recolor()
        elif key == "live" and self.fire is not None:
            self.fire.set_graph_colours(val == "white")
        elif key == "log" and self.fire is not None:
            self.fire.show_log(val == "show")

    def recolor(self) -> None:
        theme.apply(self.app, self.settings["theme"])
        for card in self.home.cards + self.daq_page.cards:
            card.recolor()
        self.altimeter.look_changed()
        self.show_config_info()

    def system_colours_changed(self, *_) -> None:
        if self.settings["theme"] == "system" and theme.is_dark() != (
                self.app.styleHints().colorScheme() == QtCore.Qt.ColorScheme.Dark):
            self.recolor()

    # ------------------------------------------------------------ voice
    def set_voice_on(self, on: bool) -> None:
        self.voice.enabled = self.settings["voice"] = on
        self.save_settings()

    def show_voice_name(self) -> None:
        self.settings_page.voice_lbl.setText(self.voice.name or "System default")

    def choose_voice(self) -> None:
        if self.busy():
            return
        if self.voice_dlg is None:
            # not modal: ABORT must stay reachable
            self.voice_dlg = VoiceDialog(self.voice.name, self.voice.earlier_ms, self)
            self.voice_dlg.chosen.connect(self.set_voice)
            self.voice_dlg.finished.connect(lambda _: setattr(self, "voice_dlg", None))
        self.voice_dlg.show()
        self.voice_dlg.raise_()

    def set_voice(self, name: str, earlier_ms: int) -> None:
        self.voice.earlier_ms = earlier_ms
        self.voice.use(name, fresh=not name)     # the system default may have changed
        self.show_voice_name()
        try:
            speech.save_choice(name, earlier_ms)
        except OSError as e:
            log.warning("could not save the voice choice: %s", e)

    def stand_busy(self) -> None:
        """The stand left SAFE: close what would take Esc away from ABORT."""
        if self.voice_dlg is not None:
            self.voice_dlg.close()


def main(argv=None, default_config: str | None = None) -> None:
    ap = argparse.ArgumentParser(description="Static fire ground station")
    ap.add_argument("--config", default=default_config or "config.toml")
    ap.add_argument("--open", choices=[*dict(PAGES), *DAQ_PAGES], help="page to open")
    ap.add_argument("--analyse", help="open a run file straight into the Analysis page")
    ap.add_argument("--direct", action="store_true", help="same as --open local: a T7 connected "
                    "to this computer, record only, no radio, no firing")
    ap.add_argument("--connection", choices=["ANY", "USB", "ETHERNET", "WIFI"],
                    help="Local DAQ: how the T7 is connected")
    ap.add_argument("--device", help="Local DAQ: T7 serial number or IP address")
    ap.add_argument("--sim", action="store_true", help="Local DAQ: simulate the T7")
    a, _ = ap.parse_known_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = QtWidgets.QApplication(sys.argv)
    app.setWindowIcon(theme.app_icon())
    w = MainWindow(a.config, a.sim, a.connection, a.device)
    w.showMaximized()
    if a.analyse:
        w.show_run(a.analyse)
    else:
        page = "local" if a.direct else a.open or w.settings["start"]
        # once the window is up: connecting can take a moment, or show a message
        QtCore.QTimer.singleShot(0, lambda: w.go(page))
    sys.exit(app.exec())


if __name__ == "__main__":        # the same as python -m staticfire.station
    from staticfire.app import main as run
    run()
