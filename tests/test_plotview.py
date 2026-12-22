"""The interactive analysis graphs, and where the live graphs put new data."""
import os

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6 import QtCore, QtWidgets  # noqa: E402

from staticfire import units  # noqa: E402
from staticfire.analysis import analyze_meta  # noqa: E402
from staticfire.plotview import BurnRateView, CombinedView, LogAxis, ThrustView  # noqa: E402
from test_ballistics import _burns, synthetic_bates_run  # noqa: E402
from test_graphs import feed, tab  # noqa: E402,F401


@pytest.fixture
def show():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    made = []

    def f(w):
        made.append(w)
        w.resize(900, 600)
        w.show()
        for _ in range(5):
            app.processEvents()
        return w
    yield f
    units.use("metric")
    for w in made:
        w.close()
        w.deleteLater()
    app.processEvents()


@pytest.fixture(scope="module")
def res():
    run, _, _ = synthetic_bates_run()
    return analyze_meta(run)


def test_cursor_reads_the_recorded_values(show, res):
    v = show(ThrustView())
    v.show_result(res)
    p = v.panels[0]
    i = int(np.argmin(abs(v.t - 1.0)))
    v._moved(p.p.vb.mapViewToScene(QtCore.QPointF(1.0, 100)))          # a real mouse position
    assert p.cross[0].isVisible() and f"Thrust {res['_F'][i]:.1f} N" in v.text.text()
    assert f"Pressure {res['_P'][i]:.2f} bar" in v.text.text()
    units.use("imperial")
    v.show_result(res)
    v.point_at(v.panels[0], 1.0, 5)
    assert "lbf" in v.text.text() and "psi" in v.text.text()


def test_scales_are_right_when_opened_before_the_window_shows(show, res):
    v = ThrustView()
    v.show_result(res)
    show(v)
    for (lo, hi), d in ((v.panels[0].p.viewRange()[1], res["_F"]),
                        (v.panels[0].right.viewRange()[1], res["_P"])):
        assert lo < d.min() and d.max() < hi < 1.2 * d.max()


def test_zoom_keeps_both_curves_together_and_fit_undoes_it(show, res):
    v = show(ThrustView())
    v.show_result(res)
    p = v.panels[0]
    (x0, y0), r0 = p.p.viewRange(), p.right.viewRange()[1]
    assert x0[0] < 0 and res["burn_time_s"] < x0[1]
    P = res["_P"]
    assert r0[0] <= P.min() and r0[1] >= P.max() * 0.99
    mid = sum(y0) / 2
    p.p.setYRange(mid - (y0[1] - y0[0]) / 4, mid + (y0[1] - y0[0]) / 4, padding=0)       # 2 x
    r = p.right.viewRange()[1]
    assert r[1] - r[0] == pytest.approx((r0[1] - r0[0]) / 2, rel=0.01)
    p.p.setXRange(0.5, 1.0, padding=0)
    assert p.right.viewRange()[0] == pytest.approx([0.5, 1.0], abs=0.02)
    v.show_result(res, keep_view=True)                                 # analysed again
    assert v.panels[0].p.viewRange()[0] == pytest.approx([0.5, 1.0], abs=0.02)
    v.set_black(True)
    assert v.panels[0].p.viewRange()[0] == pytest.approx([0.5, 1.0], abs=0.02)
    v.fit()
    p = v.panels[0]
    assert p.p.viewRange()[0] == pytest.approx(x0) and p.right.viewRange()[1] == \
        pytest.approx(r0, rel=0.02, abs=0.05)
    v.show_all()
    assert p.p.viewRange()[0][0] <= v.t[0] and p.p.viewRange()[0][1] >= v.t[-1]


def mouse(view, kind, p, x, y, button, held):
    """A mouse event at a point of the plot, given in its axes."""
    from PyQt6 import QtGui
    vp = view.glw.viewport()
    pt = QtCore.QPointF(view.glw.mapFromScene(p.p.vb.mapViewToScene(QtCore.QPointF(x, y))))
    B, T = QtCore.Qt.MouseButton, QtCore.QEvent.Type
    QtWidgets.QApplication.sendEvent(vp, QtGui.QMouseEvent(
        getattr(T, kind), pt, vp.mapToGlobal(pt), getattr(B, button), getattr(B, held),
        QtCore.Qt.KeyboardModifier.NoModifier))


@pytest.mark.parametrize("box", [True, False])
def test_dragging_with_the_mouse(show, res, box):
    v = show(ThrustView())
    v.show_result(res)
    v.b_box.setChecked(box)
    p = v.panels[0]
    (x0, y0), r0 = p.p.viewRange(), p.right.viewRange()[1]
    from_, to = (0.5, 100.0), (1.5, 200.0)
    # fixed points on the screen: the view moves during the drag
    pts = [p.p.vb.mapViewToScene(QtCore.QPointF(from_[0] + (to[0] - from_[0]) * k / 8,
                                                from_[1] + (to[1] - from_[1]) * k / 8))
           for k in range(9)]

    def at(k):
        q = p.p.vb.mapSceneToView(pts[k])
        return q.x(), q.y()
    mouse(v, "MouseButtonPress", p, *at(0), "LeftButton", "LeftButton")
    for k in range(1, 9):
        QtCore.QThread.msleep(15)
        mouse(v, "MouseMove", p, *at(k), "NoButton", "LeftButton")
    mouse(v, "MouseButtonRelease", p, *at(8), "LeftButton", "NoButton")
    (x, y), r = p.p.viewRange(), p.right.viewRange()[1]
    if box:
        assert x == pytest.approx([0.5, 1.5], abs=0.06) and y == pytest.approx([100, 200], abs=6)    # a small margin
    else:
        assert x == pytest.approx([a - 1 for a in x0], abs=0.05)
        assert y == pytest.approx([a - 100 for a in y0], abs=3)
    # the pressure curve moved and grew exactly with the thrust curve
    k = (r0[1] - r0[0]) / (y0[1] - y0[0])
    assert r == pytest.approx([r0[0] + (a - y0[0]) * k for a in y], abs=0.05)


def test_right_click_opens_the_plot_options(show, res, monkeypatch):
    v = show(ThrustView())
    v.show_result(res)
    p, opened = v.panels[0], []
    monkeypatch.setattr(p.p.vb, "raiseContextMenu", lambda ev: opened.append(1))
    mouse(v, "MouseButtonPress", p, 1.0, 100, "RightButton", "RightButton")
    mouse(v, "MouseButtonRelease", p, 1.0, 100, "RightButton", "NoButton")
    assert opened


def test_measure(show, res):
    v = show(ThrustView())
    v.show_result(res)
    v.b_measure.setChecked(True)
    assert v.measured.isVisible() and "Impulse" in v.measured.text()
    v.region.setRegion((0, res["burn_time_s"]))
    m = v.measure(*v.region.getRegion())
    assert m["impulse_ns"] == pytest.approx(res["total_impulse_ns"], rel=0.01)
    assert m["peak_n"] == pytest.approx(res["peak_thrust_n"], rel=0.01)
    v.region.setRegion((0.5, 1.0))
    v.show_result(res, keep_view=True)
    assert v.region.getRegion() == pytest.approx((0.5, 1.0))
    v.region.setRegion((0.5, 0.5))
    assert "apart" in v.measured.text()
    v.b_measure.setChecked(False)
    assert v.region is None and not v.measured.isVisible()


def test_plot_options_reach_both_curves(show, res):
    v = show(ThrustView())
    v.show_result(res)
    p = v.panels[0]
    p.p.ctrl.fftCheck.setChecked(True)
    assert len(p.p.curves) == 3 and all(c.opts["fftMode"] for c in p.p.curves)
    v.point_at(p, 10, 1)
    assert v.text.text().startswith("x = 10")            # not a time any more
    p.p.ctrl.fftCheck.setChecked(False)
    lo, hi = p.right.viewRange()[1]
    assert lo < res["_P"].min() and res["_P"].max() < hi < 1.2 * res["_P"].max()
    v.b_box.setChecked(True)
    assert p.p.vb.state["mouseMode"] == p.p.vb.RectMode


def test_without_pressure(show):
    run, _, _ = synthetic_bates_run()
    run["channels"] = run["channels"][:1]
    run["eng"] = run["eng"][:, :1]
    r = analyze_meta(run, pressure_channel="(none)")
    v = show(ThrustView())
    v.show_result(r)
    v.b_measure.setChecked(True)
    v.point_at(v.panels[0], 1, 1)
    assert "Pressure" not in v.text.text() + v.measured.text()
    b = show(BurnRateView())
    b.show_burn(r)
    assert not b.panels and "needs chamber pressure" in b.text.text()


def test_burn_rate_and_combined(show, res):
    v = show(BurnRateView())
    v.show_burn(res)
    law, tm = v.panels
    v.point_at(law, np.log10(2.0), np.log10(6.0))
    assert "P = 2 MPa" in v.text.text() and "r = 6 mm/s" in v.text.text()
    v.point_at(tm, 1.0, 1)
    assert "Kn" in v.text.text() and "Pc" in v.text.text()
    from staticfire.burnrate import combine
    c = show(CombinedView())
    c.show_combined(combine(_burns(), 0.5, 5))
    assert len(c.panels) == 1
    c.show_combined(None)
    assert not c.panels


def test_log_axis_has_round_ticks_within_a_decade(show, res):
    app_view = show(BurnRateView())
    app_view.show_burn(res)
    ax = app_view.panels[0].p.getAxis("bottom")
    assert isinstance(ax, LogAxis)
    for lo, hi in ((1.5, 2.2), (0.9, 12), (0.01, 900), (217, 290)):
        t = ax.tickValues(np.log10(lo), np.log10(hi), 500)[0][1]
        assert 3 <= len(t) <= 20 and all(np.log10(lo) <= x <= np.log10(hi) for x in t)
        assert len(set(ax.tickStrings(t, 1, 1))) == len(t)


# ------------------------------------------------------------------ live graphs

def test_new_data_is_at_two_thirds(tab):                               # noqa: F811
    for end in (3, 20, 100):
        feed(tab, 0 if end == 3 else end - 10, end)
        lo, hi = tab.graph_all.plots[0].viewRange()[0]
        assert (tab.buf_t[-1] - lo) / (hi - lo) == pytest.approx(2 / 3, abs=0.01)
    # zoomed or moved by hand, on either plot: left alone
    for p in (tab.graph_all.plots[0], tab.graph_all.plots[-1]):
        p.setXRange(92, 95, padding=0)
        now = tab.graph_all.plots[0].viewRange()[0]
        feed(tab, tab.buf_t[-1] + .02, tab.buf_t[-1] + 2)
        assert tab.graph_all.plots[0].viewRange()[0] == now
        p.vb.enableAutoRange()                                         # the "A" button
        feed(tab, tab.buf_t[-1] + .02, tab.buf_t[-1] + 2)
        lo, hi = tab.graph_all.plots[0].viewRange()[0]
        assert (tab.buf_t[-1] - lo) / (hi - lo) == pytest.approx(2 / 3, abs=0.01)
    tab.b_reset.click()
    feed(tab, 200, 203)
    lo, hi = tab.graph_all.plots[0].viewRange()[0]
    assert lo == pytest.approx(0, abs=0.01) and (2.98 - lo) / (hi - lo) == \
        pytest.approx(2 / 3, abs=0.01)


def test_finished_run_fills_the_graph(tab):                            # noqa: F811
    tab.start_collecting()
    feed(tab, 10, 14)
    tab.freeze_on_run("run_x.npz")
    for p in tab.graph_all.plots:
        p.vb.updateAutoRange()
    lo, hi = tab.graph_all.plots[0].viewRange()[0]
    assert lo == pytest.approx(10, abs=0.5) and hi == pytest.approx(14, abs=0.5)
