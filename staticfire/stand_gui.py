"""A small window around the stand node, so it can run as a desktop app.

    python -m staticfire.stand_gui --config config.toml --sim

The stand node itself is unchanged (on the Pi it still runs headless as
`python -m staticfire.stand`); this only adds a status display and log.
"""
from __future__ import annotations

import argparse
import logging
import sys
import threading
import time

from PyQt6 import QtCore, QtWidgets

from . import theme
from .config import load_config
from .stand import StandNode

COLORS = {"SAFE": "#1e8449", "ARMED": "#d68910", "COUNTDOWN": "#ba4a00",
          "FIRING": "#c0392b", "POSTFIRE": "#7d3c98", "WAITING": "#ba4a00"}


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
        self.setWindowTitle("Hold My Igniter: Stand" + (" (SIMULATOR)" if simulate else ""))
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        self.state = QtWidgets.QLabel("starting…")
        self.state.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.state.setMinimumHeight(60)
        lay.addWidget(self.state)
        self.info = QtWidgets.QLabel()
        self.info.setStyleSheet("font-family:Menlo,monospace")
        lay.addWidget(self.info)
        self.log = QtWidgets.QPlainTextEdit(readOnly=True)
        self.log.setMaximumBlockCount(2000)
        lay.addWidget(self.log, 1)
        note = QtWidgets.QLabel(
            f"Config: {cfg.get('_config_path', '')}\nData: {cfg['recording']['data_dir']}")
        note.setStyleSheet("color:gray")
        note.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(note)
        self.setCentralWidget(w)
        self.resize(720, 520)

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
            self._add_speaker(lay)
        self.thread = threading.Thread(target=self.node.run, daemon=True)
        self.thread.start()
        self.timer = QtCore.QTimer(self, interval=200, timeout=self.refresh)
        self.timer.start()

    def _add_speaker(self, lay) -> None:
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
        lay.insertWidget(2, self.chk_buzzer)

    def refresh(self):
        n = self.node
        st = n.status()
        col = COLORS.get(st["state"], "#566573")
        text = st["state"]
        if "countdown" in st:
            text += f"   T-{st['countdown']:.1f}"
        self.state.setText(text)
        self.state.setStyleSheet(f"background:{col};color:white;font-size:26px;"
                                 "font-weight:bold;border-radius:8px")
        vals = "   ".join(f"{c['name']}={v:.2f} {c.get('unit', '')}"
                          for c, v in zip(n.chans, st["vals"]))
        alive = n.last_hb and time.monotonic() - n.last_hb < \
            self.cfg["safety"]["link_timeout_s"]
        link = "station connected" if alive else "no station"
        self.info.setText(f"{vals}\n{link}   recording: {st['rec'] or 'off'}"
                          f"   errors: {st['daq_err'] or 'none'}")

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
