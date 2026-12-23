"""A small window around the stand node, so it can run as a desktop app.

    python -m staticfire.stand_gui --config config.toml --sim

The stand node itself is unchanged (on the Pi it still runs headless as
`python -m staticfire.stand`); this only adds the stand screen, drawn by the
same code as on the Pi (staticfire.screen), and a log.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import threading
import time

from PyQt6 import QtCore, QtGui, QtWidgets

from . import prefs, screen, theme
from .config import load_config
from .stand import StandNode


class ScreenView(QtWidgets.QWidget):
    """The 800x480 screen of the Pi, in this window."""

    def __init__(self, cfg: dict):
        super().__init__()
        os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
        import pygame                        # only draws into memory: opens no window
        pygame.font.init()
        self.pg, self.cfg = pygame, cfg
        self.scr = screen.Screen(pygame)
        self.view: dict = {}
        self.footer, self.low, self.next_slow = "", False, 0.0
        self.img = QtGui.QImage()
        self.setMinimumSize(screen.W // 2, screen.H // 2)

    def sizeHint(self):
        return QtCore.QSize(screen.W, screen.H)

    def show_status(self, st: dict | None) -> None:
        now = time.monotonic()
        if now >= self.next_slow:
            self.footer, self.low = screen.footer_text(self.cfg["recording"]["data_dir"])
            self.next_slow = now + 5
        self.view = screen.view(st, self.cfg["channels"])
        self.scr.draw(self.view, int(now * 5), screen.clock_text(st) + "    " + self.footer,
                      self.low)
        data = self.pg.image.tobytes(self.scr.img, "RGB")
        self.img = QtGui.QImage(data, screen.W, screen.H, 3 * screen.W,
                                QtGui.QImage.Format.Format_RGB888).copy()
        self.update()

    def paintEvent(self, _) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform)
        size = QtCore.QSize(screen.W, screen.H).scaled(
            self.size(), QtCore.Qt.AspectRatioMode.KeepAspectRatio)
        r = QtCore.QRect(QtCore.QPoint(0, 0), size)
        r.moveCenter(self.rect().center())
        p.drawImage(r, self.img)
        p.end()


class _Signal(QtCore.QObject):
    line = QtCore.pyqtSignal(str)


class _LogBridge(logging.Handler):
    """Sends log lines (from any thread) to the window via a Qt signal."""

    def __init__(self):
        super().__init__()
        self.sig = _Signal()
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s",
                                            "%H:%M:%S"))

    def emit(self, record):
        self.sig.line.emit(self.format(record))


class StandWindow(QtWidgets.QMainWindow):
    def __init__(self, cfg: dict, simulate: bool):
        super().__init__()
        self.cfg = cfg
        self.setWindowTitle("Burny McBurnface: Stand" + (" (SIMULATOR)" if simulate else ""))
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        try:
            self.screen = ScreenView(cfg)
            lay.addWidget(self.screen, 1)
        except ImportError:
            self.screen = None
            lay.addWidget(QtWidgets.QLabel("To see the stand screen here:  pip install pygame-ce"))
        self.log = QtWidgets.QPlainTextEdit(readOnly=True)
        self.log.setMaximumBlockCount(2000)
        self.log.setFixedHeight(130)
        self.options = QtWidgets.QHBoxLayout()
        self.chk_log = QtWidgets.QCheckBox("Show the event log")
        self.chk_log.setChecked(prefs.load("stand").get("log") is not False)
        self.log.setVisible(self.chk_log.isChecked())
        self.chk_log.toggled.connect(self.show_log)
        self.options.addWidget(self.chk_log)
        self.options.addStretch(1)
        lay.addLayout(self.options)
        lay.addWidget(self.log)
        note = QtWidgets.QLabel(
            f"Config: {cfg.get('_config_path', '')}\nData: {cfg['recording']['data_dir']}")
        note.setStyleSheet("color:gray")
        note.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(note)
        self.setCentralWidget(w)
        self.resize(824, 740)

        self.bridge = _LogBridge()
        self.bridge.sig.line.connect(self.log.appendPlainText)
        logging.getLogger().addHandler(self.bridge)
        logging.getLogger().setLevel(logging.INFO)

        try:
            self.node = StandNode(cfg, simulate=simulate)
        except Exception as e:
            QtWidgets.QMessageBox.critical(self, "Stand", f"Could not start the stand:\n{e}")
            raise
        if simulate:
            self._add_speaker()
        self.thread = threading.Thread(target=self.node.run, daemon=True)
        self.thread.start()
        self.timer = QtCore.QTimer(self, interval=100, timeout=self.refresh)
        self.timer.start()

    def show_log(self, on: bool) -> None:
        self.log.setVisible(on)
        try:
            prefs.save("stand", {**prefs.load("stand"), "log": on})
        except OSError as e:
            logging.getLogger("stand").warning("could not save the setting: %s", e)

    def _add_speaker(self) -> None:
        """Simulator: the stand's buzzer sounds on this computer's speaker."""
        try:
            from .speaker import SpeakerBuzzer
            spk = SpeakerBuzzer(self)
        except Exception as e:
            logging.getLogger("stand").warning("no buzzer sound: %s", e)
            return
        self.node.speaker = spk
        self.chk_buzzer = QtWidgets.QCheckBox("Buzzer sounds on this computer")
        self.chk_buzzer.setChecked(True)

        def toggle(on):
            spk.enabled = on
            spk.set(spk.state)
        self.chk_buzzer.toggled.connect(toggle)
        if self.node.external:
            self.chk_buzzer.setEnabled(False)
            self.chk_buzzer.setText("Buzzer: not used with a separate ignition system")
        self.options.insertWidget(0, self.chk_buzzer)

    def refresh(self):
        if self.screen:                      # no stand program: NO DATA, as on the Pi
            self.screen.show_status(self.node.screen_status() if self.thread.is_alive() else None)

    def closeEvent(self, ev):
        if self.node.state not in ("SAFE",):
            if QtWidgets.QMessageBox.question(
                    self, "Quit", f"Stand is {self.node.state}. Quit anyway "
                    "(igniter output is switched off)?") != \
                    QtWidgets.QMessageBox.StandardButton.Yes:
                ev.ignore()
                return
        self.node.running = False
        self.thread.join(2)
        logging.getLogger().removeHandler(self.bridge)
        ev.accept()


def main(argv=None, default_config: str | None = None, force_sim: bool = False) -> None:
    ap = argparse.ArgumentParser(description="Static fire stand node (window)")
    ap.add_argument("--config", default=default_config or "config.toml")
    ap.add_argument("--sim", action="store_true")
    a, _ = ap.parse_known_args(argv)
    app = QtWidgets.QApplication(sys.argv)
    app.setWindowIcon(theme.app_icon())
    try:
        cfg = load_config(a.config)
    except Exception as e:
        QtWidgets.QMessageBox.critical(None, "Config", f"{a.config}:\n{e}")
        sys.exit(1)
    w = StandWindow(cfg, simulate=a.sim or force_sim)
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
