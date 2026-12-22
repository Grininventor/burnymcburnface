"""The test-information form (test type, motor or BATES grain data, nozzle),
shared by the Test tab (saved with the run) and the Analysis tab."""
from __future__ import annotations

from PyQt6 import QtCore, QtWidgets

from . import units
from .analysis import TEST_TYPES, mean_throat_mm


class UnitSpin(QtWidgets.QDoubleSpinBox):
    """value() is always in the metric unit; what you see and type is in the chosen units."""

    def __init__(self, unit: str, shown_decimals: int):
        super().__init__()
        self.unit, self.shown = unit, shown_decimals
        self.setDecimals(5)                      # of the metric value kept inside
        self.setSuffix(" " + units.name(unit))

    def _loc(self):
        loc = self.locale()
        loc.setNumberOptions(QtCore.QLocale.NumberOption.OmitGroupSeparator)
        return loc

    def textFromValue(self, v: float) -> str:
        return self._loc().toString(units.value(v, self.unit), "f",
                                    units.decimals(self.shown, self.unit))

    def valueFromText(self, text: str) -> float:
        x, ok = self._loc().toDouble(text.removesuffix(self.suffix()).strip())
        return units.back(x, self.unit) if ok else self.value()

    def units_changed(self) -> None:
        self.setSuffix(" " + units.name(self.unit))        # also redraws the number


def spin(lo, hi, step, suffix, val, decimals=None) -> QtWidgets.QDoubleSpinBox:
    dec = decimals if decimals is not None else (2 if step < 1 else 1)
    if suffix.strip() in ("mm", "g", "MPa"):
        s = UnitSpin(suffix.strip(), dec)
    else:
        s = QtWidgets.QDoubleSpinBox()
        s.setDecimals(dec)
        s.setSuffix(suffix)
    s.setRange(lo, hi)
    s.setSingleStep(step)
    s.setValue(val)
    s.setKeyboardTracking(False)
    return s


class TestInfoForm(QtWidgets.QGroupBox):
    changed = QtCore.pyqtSignal()

    def __init__(self, title="Test info (saved with the run)", require_choice=False,
                 parent=None, after_burn=False):
        """after_burn: also ask for what is only known after the test."""
        super().__init__(title, parent)
        self.after_burn = after_burn
        f = self.form = QtWidgets.QFormLayout(self)
        self.type = QtWidgets.QComboBox()
        if require_choice:                  # the operator must pick the test type
            self.type.addItem("— choose the test type —", "")
        for k, v in TEST_TYPES.items():
            self.type.addItem(v, k)
        self.name = QtWidgets.QLineEdit("Motor-01")
        self.propellant = QtWidgets.QLineEdit()
        self.propellant.setPlaceholderText("e.g. KNSB 65/35")
        # static fire
        self.prop = spin(0, 1e6, 1, " g", 0)
        # BATES
        self.od = spin(0, 1000, 0.1, " mm", 0)
        self.idd = spin(0, 1000, 0.1, " mm", 0)
        self.length = spin(0, 5000, 0.5, " mm", 0)
        self.n = QtWidgets.QSpinBox()
        self.n.setRange(1, 20)
        self.weighed = spin(0, 1e6, 0.1, " g", 0)
        self.liner_inc = QtWidgets.QCheckBox("incl. liner")
        self.liner_inc.setToolTip("The weighed mass includes the liner / inhibitor; "
                                  "enter the liner mass to subtract it")
        self.liner = spin(0, 1e5, 0.1, " g", 0)
        self.net_lbl = QtWidgets.QLabel()
        self.net_lbl.setStyleSheet("font-weight:bold")
        # nozzle
        self.throat = spin(0, 500, 0.01, " mm", 0)
        self.throat_after = spin(0, 500, 0.01, " mm", 0)
        self.throat_after.setSpecialValueText("not measured")      # shown for 0
        self.throat_after.setToolTip("Measure the nozzle again after the burn. If it eroded, "
                                     "the results assume it grew steadily during the burn")
        self.throat_lbl = QtWidgets.QLabel()
        self.throat_lbl.setStyleSheet("font-weight:bold")
        self.exit = spin(0, 1000, 0.01, " mm", 0)
        self.notes = QtWidgets.QLineEdit()

        self.mass_row = QtWidgets.QWidget()
        h = QtWidgets.QHBoxLayout(self.mass_row)
        h.setContentsMargins(0, 0, 0, 0)
        h.addWidget(self.weighed, 1)
        h.addWidget(self.liner_inc)

        rows = [("Test type", self.type), ("Name", self.name), ("Propellant", self.propellant),
                ("Propellant mass", self.prop),
                ("Grain OD", self.od), ("Core ID", self.idd), ("Grain length", self.length),
                ("Number of grains", self.n),
                ("Propellant mass", self.mass_row), ("Liner mass", self.liner),
                ("Net propellant", self.net_lbl),
                ("Throat diameter", self.throat),
                ("Throat after burn", self.throat_after), ("Throat average", self.throat_lbl),
                ("Exit diameter", self.exit),
                ("Notes", self.notes)]
        for k, w in rows:
            f.addRow(k, w)
        self._static_only = [self.prop]
        self._bates_only = [self.propellant, self.od, self.idd, self.length, self.n,
                            self.mass_row, self.liner, self.net_lbl]

        self.type.currentIndexChanged.connect(self._update)
        self.liner_inc.toggled.connect(self._update)
        for w in (self.prop, self.od, self.idd, self.length, self.weighed, self.liner,
                  self.throat, self.throat_after, self.exit):
            w.valueChanged.connect(self._update)
        self.n.valueChanged.connect(self._update)
        for w in (self.name, self.propellant, self.notes):
            w.textChanged.connect(lambda *_: self.changed.emit())
        # size for the widest layout (all rows), before rows get hidden
        self.setMinimumWidth(self.sizeHint().width())
        self._update()

    # ------------------------------------------------------------
    def test_type(self) -> str:
        return self.type.currentData()

    def prop_mass_g(self) -> float:
        if self.test_type() == "bates":
            return max(0.0, self.weighed.value() -
                       (self.liner.value() if self.liner_inc.isChecked() else 0.0))
        return self.prop.value()

    def problems(self) -> list[str]:
        """What is missing or wrong (shown before arming; not blocking)."""
        if not self.test_type():
            return ["choose the test type"]
        out = []
        if not self.prop_mass_g():
            out.append("propellant mass is 0: no Isp" +
                       (", density or c*" if self.test_type() == "bates" else ""))
        if not self.throat.value():
            out.append("throat diameter is 0: no c*, Cf" +
                       (" or Kn" if self.test_type() == "bates" else ""))
        if self.exit.value() and self.exit.value() <= self.throat.value():
            out.append("exit diameter should be larger than the throat")
        if self.test_type() == "bates":
            if not (self.od.value() > self.idd.value() > 0 and self.length.value() > 0):
                out.append("grain OD, core ID and length are needed for the burn rate")
            if self.liner_inc.isChecked() and self.liner.value() >= self.weighed.value() > 0:
                out.append("liner mass is not less than the weighed mass")
        return out

    def _update(self, *_):
        chosen = bool(self.test_type())
        bates = self.test_type() == "bates"
        for w in (self.name, self.throat, self.exit, self.notes):
            self.form.setRowVisible(w, chosen)
        set_style = "" if chosen else "QComboBox{background:#fdebd0;color:#6e2c00;font-weight:bold}"
        self.type.setStyleSheet(set_style)
        for w in self._static_only:
            self.form.setRowVisible(w, chosen and not bates)
        for w in self._bates_only:
            self.form.setRowVisible(w, bates)
        self.form.setRowVisible(self.liner, bates and self.liner_inc.isChecked())
        self.form.setRowVisible(self.net_lbl, bates and self.liner_inc.isChecked())
        self.form.labelForField(self.name).setText("Test name" if bates else "Motor name")
        self.form.labelForField(self.mass_row).setText(
            "Weighed mass" if self.liner_inc.isChecked() else "Propellant mass")
        before, after = self.throat.value(), self.throat_after.value()
        show = chosen and self.after_burn
        self.form.setRowVisible(self.throat_after, show)
        self.form.setRowVisible(self.throat_lbl, show and bool(before and after))
        if before and after:
            area = 100 * ((after / before) ** 2 - 1)
            self.throat_lbl.setText(units.text(mean_throat_mm(before, after), "mm", 3) + "\n"
                                    f"(area {area:+.1f} %"
                                    + (", check!)" if abs(area) > 50 else ")"))
        self.net_lbl.setText(units.text(self.prop_mass_g(), "g", 2))
        self.changed.emit()

    # ------------------------------------------------------------
    def get_meta(self) -> dict:
        m = {"test_type": self.test_type(), "motor": self.name.text().strip(),
             "prop_mass_g": round(self.prop_mass_g(), 3),
             "throat_mm": self.throat.value(), "exit_mm": self.exit.value(),
             "notes": self.notes.text()}
        if self.after_burn:
            m["throat_after_mm"] = self.throat_after.value()
        if self.test_type() == "bates":
            m.update(propellant=self.propellant.text().strip(),
                     grain_od_mm=self.od.value(), grain_id_mm=self.idd.value(),
                     grain_len_mm=self.length.value(), n_grains=self.n.value(),
                     weighed_g=self.weighed.value(),
                     liner_included=self.liner_inc.isChecked(),
                     liner_g=self.liner.value() if self.liner_inc.isChecked() else 0.0)
        return m

    def set_meta(self, m: dict) -> None:
        """Fill the form from a run's metadata (missing keys keep their value)."""
        self.blockSignals(True)
        i = self.type.findData(m.get("test_type", "static"))
        self.type.setCurrentIndex(max(0, i))
        if m.get("motor"):
            self.name.setText(m["motor"])
        for key, w in (("propellant", self.propellant), ("notes", self.notes)):
            if key in m:
                w.setText(str(m[key] or ""))
        for key, w in (("throat_mm", self.throat), ("exit_mm", self.exit),
                       ("grain_od_mm", self.od), ("grain_id_mm", self.idd),
                       ("grain_len_mm", self.length)):
            if m.get(key) is not None:
                w.setValue(float(m[key]))
        # a run without it was not measured: don't keep the value of the last run
        self.throat_after.setValue(float(m.get("throat_after_mm") or 0))
        if m.get("n_grains"):
            self.n.setValue(int(m["n_grains"]))
        if m.get("test_type") == "bates":
            self.liner_inc.setChecked(bool(m.get("liner_included")))
            self.liner.setValue(float(m.get("liner_g") or 0))
            w = m.get("weighed_g")
            self.weighed.setValue(float(w if w is not None else m.get("prop_mass_g") or 0))
        elif m.get("prop_mass_g") is not None:
            self.prop.setValue(float(m["prop_mass_g"]))
        self.blockSignals(False)
        self._update()
