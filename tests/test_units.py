import os

import numpy as np
import pytest

from staticfire import units
from staticfire.analysis import analyze_meta, input_rows, plot, plot_burn_rate, summary_rows
from test_ballistics import _burns, synthetic_bates_run


@pytest.fixture(autouse=True)
def metric_again():
    units.use("metric")
    yield
    units.use("metric")


def test_known_conversions():
    units.use("imperial")
    for x, u, want, name in ((100, "N", 22.481, "lbf"), (10, "bar", 145.038, "psi"),
                             (1, "MPa", 145.038, "psi"), (25.4, "mm", 1, "in"),
                             (453.59237, "g", 1, "lb"), (100, "degC", 212, "°F"),
                             (1000, "m/s", 3280.84, "ft/s"), (1.8, "g/cm³", 0.065029, "lb/in³"),
                             (5, "V", 5, "V"), (16.387064, "cm³", 1, "in³")):
        assert units.value(x, u) == pytest.approx(want, rel=1e-4), u
        assert units.name(u) == name
        assert units.back(units.value(x, u), u) == pytest.approx(x)


def test_burn_rate_law_is_the_same_law():
    a, n = 5.02, 0.339
    metric = a * 4.0 ** n                                        # mm/s at 4 MPa
    units.use("imperial")
    assert units.law_a(a, n) * units.value(4.0, "MPa") ** n == pytest.approx(metric / 25.4)


def test_results_and_plots_in_imperial():
    from matplotlib.figure import Figure
    run, _, _ = synthetic_bates_run()
    res = analyze_meta(run)
    m = dict(summary_rows(res)) | dict(input_rows(res))
    before = {k: v for k, v in res.items() if isinstance(v, float)}
    units.use("imperial")
    i = dict(summary_rows(res)) | dict(input_rows(res))
    assert i.keys() == m.keys()
    assert i["Peak thrust"].endswith(" lbf") and i["Peak pressure"].endswith(" psi")
    assert i["Designation"] == m["Designation"] and i["Specific impulse"] == m["Specific impulse"]

    def num(s):
        return float(s.split()[0])
    assert num(i["Peak thrust"]) * 4.44822 == pytest.approx(num(m["Peak thrust"]), rel=1e-3)
    assert num(i["Throat diameter"]) * 25.4 == pytest.approx(num(m["Throat diameter"]), rel=1e-3)
    left = [v for v in i.values() if any(f" {u}" in f"{v} " for u in
                                         ("N ", "N·s", "bar", "MPa", "mm", "g ", "kg/s", "m/s",
                                          "cm³"))]
    assert not left
    f = Figure()
    plot(res, run, fig=f)
    assert "lbf" in f.axes[0].get_ylabel() and "psi" in f.axes[1].get_ylabel()
    assert max(f.axes[0].lines[0].get_ydata()) == pytest.approx(res["peak_thrust_n"] * .2248, rel=.02)
    plot_burn_rate(res, f)
    line, pts = f.axes[0].lines[0], f.axes[0].collections[1].get_offsets()
    k = np.argmin(abs(line.get_xdata() - np.median(pts[:, 0])))
    assert line.get_ydata()[k] == pytest.approx(np.median(pts[:, 1]), rel=0.05)   # fit on points
    assert before == {k: v for k, v in res.items() if isinstance(v, float)}       # untouched


def test_combined_burns_in_imperial(tmp_path):
    from staticfire.burnrate import burn_table, combine, summary_rows as rows, write_combined
    c = combine(_burns())
    units.use("imperial")
    head, body = burn_table(c)
    assert "P avg [psi]" in head and "Throat [in]" in head and len(body) == 3
    assert not any("MPa" in v or "mm" in v for _, v in rows(c))
    assert write_combined(c, tmp_path / "x.pdf")[0].exists()


def test_inputs_keep_metric_values():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6 import QtCore, QtWidgets
    from staticfire.testinfo import TestInfoForm, UnitSpin
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    for loc in (QtCore.QLocale("en_US"), QtCore.QLocale("fr_FR")):
        QtCore.QLocale.setDefault(loc)
        f = TestInfoForm(after_burn=True)
        meta = {"test_type": "bates", "motor": "x", "throat_mm": 35.0, "grain_od_mm": 934.56,
                "grain_id_mm": 20.0, "grain_len_mm": 80.0, "weighed_g": 475.01, "exit_mm": 70.0}
        f.set_meta(meta)
        assert f.throat.text() == loc.toString(35.0, "f", 2) + " mm"
        units.use("imperial")
        for s in f.findChildren(UnitSpin):
            s.units_changed()
        assert f.throat.text() == loc.toString(1.378, "f", 4) + " in"
        got = f.get_meta()
        assert all(got[k] == pytest.approx(v) for k, v in meta.items() if isinstance(v, float))
        f.throat.lineEdit().setText(loc.toString(1.5, "f", 4) + " in")          # typed
        f.throat.interpretText()
        assert f.throat.value() == pytest.approx(38.1)
        f.od.lineEdit().setText(loc.toString(3.0, "f", 1))                      # no unit typed
        f.od.interpretText()
        assert f.od.value() == pytest.approx(76.2)
        units.use("metric")
        for s in f.findChildren(UnitSpin):
            s.units_changed()
        assert f.throat.text() == loc.toString(38.1, "f", 2) + " mm"
    QtCore.QLocale.setDefault(QtCore.QLocale.system())
    assert app is not None
