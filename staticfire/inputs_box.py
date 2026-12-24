"""Choosing what is connected to AIN0-AIN3, in Test setup and runs."""
from __future__ import annotations

from PyQt6 import QtCore, QtWidgets

from . import inputs, theme, units
from .dashboard import KINDS, set_style, set_text


class InputsBox(QtWidgets.QGroupBox):
    chosen = QtCore.pyqtSignal(list)

    def __init__(self, cfg: dict):
        super().__init__("What is connected to the T7")
        self.cfg = cfg
        self.used: list | None = None               # what the stand uses
        g = QtWidgets.QGridLayout(self)
        g.setColumnStretch(1, 1)
        self.boxes, self.names = [], []
        for row, ain in enumerate(inputs.AINS):
            cb = QtWidgets.QComboBox()
            self.fill(cb)
            cb.activated.connect(lambda _, k=row: self.edited(k))
            name = QtWidgets.QLabel()
            name.setMinimumWidth(90)
            g.addWidget(QtWidgets.QLabel(ain), row, 0)
            g.addWidget(cb, row, 1)
            g.addWidget(name, row, 2)
            self.boxes.append(cb)
            self.names.append(name)
        self.note = QtWidgets.QLabel()
        self.note.setWordWrap(True)
        g.addWidget(self.note, 4, 0, 1, 3)
        self.b_use = QtWidgets.QPushButton("Use these inputs")
        self.b_undo = QtWidgets.QPushButton("Undo")
        self.b_use.clicked.connect(lambda: self.chosen.emit(self.layout_shown()))
        self.b_undo.clicked.connect(self.undo)
        row = QtWidgets.QHBoxLayout()
        row.addWidget(self.b_use, 1)
        row.addWidget(self.b_undo)
        g.addLayout(row, 5, 0, 1, 3)
        self.show_layout(inputs.current(cfg))

    def label(self, name: str) -> str:
        if not name:
            return "Not used"
        s = self.cfg["sensors"].get(name)
        if s is None:
            return "Igniter check (continuity)" if name == \
                self.cfg["_base"]["continuity"] else name
        kind = inputs.kind_of(s)
        text = f"{KINDS[kind]}: {name}"
        if kind in ("thrust", "pressure"):
            full = abs(s.get("nominal", s)["scale"]) * 10       # 0-10 V sensors
            text += f"  (to {units.text(full, s['unit'], 0)})"
        return text

    def fill(self, cb: QtWidgets.QComboBox) -> None:
        cb.clear()
        cb.addItem(self.label(""), "")
        lib = self.cfg["sensors"]
        for kind in KINDS:
            some = [n for n in lib if inputs.kind_of(lib[n]) == kind]
            if some:
                cb.insertSeparator(cb.count())
            for n in some:
                cb.addItem(self.label(n), n)
        cb.insertSeparator(cb.count())
        for n in inputs.roles(self.cfg):
            cb.addItem(self.label(n), n)

    def layout_shown(self) -> list[str]:
        return [cb.currentData() or "" for cb in self.boxes]

    def show_layout(self, layout: list[str]) -> None:
        for cb, x in zip(self.boxes, layout):
            i = cb.findData(x)
            if i < 0:                                # only the stand's config has it
                cb.addItem(x, x)
                i = cb.count() - 1
            cb.setCurrentIndex(i)
        self.describe()

    def edited(self, k: int) -> None:
        x = self.boxes[k].currentData()
        if x in inputs.roles(self.cfg):              # there is only one of these: it moves
            for j, cb in enumerate(self.boxes):
                if j != k and cb.currentData() == x:
                    cb.setCurrentIndex(0)
        self.describe()

    def undo(self) -> None:
        self.show_layout(self.used or inputs.current(self.cfg))

    def changed(self) -> bool:
        return self.used is not None and self.layout_shown() != self.used

    def describe(self) -> None:
        """The channel each input becomes."""
        try:
            names = {c["physical"].upper(): c["name"]
                     for c in inputs.build(self.cfg, self.layout_shown())}
        except ValueError:
            names = {}
        for ain, w in zip(inputs.AINS, self.names):
            set_text(w, f"→ {names[ain]}" if ain in names else "")
            set_style(w, f"color:{theme.c('muted')}")

    def loses_igniter_check(self) -> bool:
        cont = self.cfg["_base"]["continuity"]
        return bool(cont) and cont in (self.used or []) and cont not in self.layout_shown()

    def refresh(self, layout: list | None, allowed: bool, why: str) -> None:
        """layout: what the stand says it uses. None: an old stand program, or no link."""
        if layout is not None and layout != self.used:
            keep = self.changed()                    # don't undo what is being chosen
            self.used = layout
            if not keep:
                self.show_layout(layout)
        elif layout is None:
            self.used = None
        ok = allowed and self.used is not None
        for cb in self.boxes:
            cb.setEnabled(ok)
        self.b_use.setEnabled(ok and self.changed())
        self.b_undo.setVisible(self.changed())
        set_style(self.b_use, "QPushButton{background:%s;color:white;font-weight:bold;"
                              "border:none}" % theme.c("accent")
                  if self.b_use.isEnabled() else "")
        set_text(self.note, why if not ok else
                 "Not in use yet: press the button." if self.changed() else
                 "The first load cell becomes thrust and the first pressure sensor becomes "
                 "pressure: the analysis uses those two.")
        set_style(self.note, f"color:{theme.c('warn' if ok and self.changed() else 'muted')}")

    def units_changed(self) -> None:
        for cb in self.boxes:
            for i in range(cb.count()):
                if cb.itemData(i) is not None:
                    cb.setItemText(i, self.label(cb.itemData(i)))
