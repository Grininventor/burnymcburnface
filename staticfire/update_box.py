"""The version of the stand's program, and the button that updates it (Test setup and runs)."""
from __future__ import annotations

import threading

from PyQt6 import QtCore, QtWidgets

from . import theme, update
from .dashboard import set_style, set_text
from .station_client import CommandError


class UpdateBox(QtWidgets.QGroupBox):
    told = QtCore.pyqtSignal(str, bool)             # for the event log; True = a problem
    _done = QtCore.pyqtSignal(object)
    _step = QtCore.pyqtSignal(int, str)

    def __init__(self, client):
        super().__init__("Program on the stand computer")
        self.cl = client
        self.about: dict | None = None
        self.asking = self.installing = False
        self.linked = False
        lay = QtWidgets.QVBoxLayout(self)
        self.text = QtWidgets.QLabel()
        self.text.setWordWrap(True)
        self.button = QtWidgets.QPushButton("Update the stand")
        self.button.clicked.connect(self.start)
        self.bar = QtWidgets.QProgressBar()
        for w in (self.text, self.button, self.bar):
            lay.addWidget(w)
        self.button.hide()
        self.bar.hide()
        self._done.connect(self.finished)
        self._step.connect(self.progress)
        self.show_text("No connection to the stand.")

    def show_text(self, text: str, problem: bool = False) -> None:
        set_text(self.text, text)
        set_style(self.text, f"color:{theme.c('warn' if problem else 'muted')}")

    def _work(self, fn) -> None:
        def work():
            try:
                out = fn()
            except Exception as e:
                out = e
            try:
                self._done.emit(out)
            except RuntimeError:                    # the page was closed meanwhile
                pass
        threading.Thread(target=work, daemon=True).start()

    def refresh(self, link: bool, allowed: bool) -> None:
        """Asks the stand each time the link comes up."""
        if link and not self.linked and not self.asking and not self.installing:
            self.asking = True
            self._work(lambda: self.cl.command("about"))
        self.linked = link
        if not link and not self.installing:
            self.about = None
            self.button.hide()
            self.show_text("No connection to the stand.")
        self.button.setEnabled(link and allowed and not self.installing)

    def finished(self, out) -> None:
        was_install, self.asking, self.installing = self.installing, False, False
        self.bar.hide()
        if isinstance(out, Exception):
            self.button.setVisible(was_install)
            if was_install:
                self.show_text(f"Not updated: {out}", True)
                self.told.emit(f"CHECK: update: {out}", True)
            elif isinstance(out, CommandError) and "no answer" in str(out):
                self.linked = False                 # ask again
            else:
                self.show_text("Too old to be updated from here. Install it once more on the stand "
                               "computer (see \"Updating the stand\" in the README); after that, "
                               "this button does it.", True)
                self.told.emit("the program on the stand computer is older than this app", True)
            return
        self.about = out
        try:
            can, text = update.offer(out, update.for_stand()[1])
        except (OSError, ValueError) as e:
            can, text = False, f"Version {out['version']}. This app has no program for it ({e})."
        self.button.setVisible(can)
        same = out["build"] and "same as this app" in text
        if out["failed"] and not same:
            text += f" The last update was undone: {out['failed']}."
        self.show_text(text, can or bool(out["failed"] and not same))
        if was_install:
            self.told.emit(f"the stand was updated to version {out['version']}", False)
        elif can:
            self.told.emit("the program on the stand computer differs from this app's: update it "
                           "under Test setup and runs", False)

    def start(self) -> None:
        if self.about is None or QtWidgets.QMessageBox.question(
                self, "Update the stand", "Send this app's program to the stand computer?\n\nThe "
                "stand restarts, which takes about half a minute; it can't be armed or record "
                "meanwhile. Recordings, settings and calibrations stay. If the new program "
                "doesn't work there, the stand goes back to the old one.") \
                != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        self.installing = True
        self.button.hide()
        self.bar.setValue(0)
        self.bar.show()

        def report(pct: int, text: str) -> None:
            try:
                self._step.emit(pct, text)
            except RuntimeError:
                pass
        self._work(lambda: update.send(self.cl, report))

    def progress(self, pct: int, text: str) -> None:
        self.bar.setValue(pct)
        self.show_text(text)
