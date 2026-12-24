"""The live graphs of the station window: reset, and the recording that goes on."""
import os

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture
def tab(tmp_path, monkeypatch):
    from PyQt6 import QtWidgets
    from staticfire import app as gui, prefs, speech
    from staticfire.config import load_config
    from staticfire.station_client import StationClient
    monkeypatch.setattr(prefs, "user_dir", lambda kind: tmp_path / kind)
    monkeypatch.setattr(speech, "render", lambda *a, **k: {})
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    cfg = load_config("config.t7.example.toml")
    cfg["radio"].update(type="udp", port=5971, stand_host="127.0.0.1")
    cfg["station"].update(data_dir=str(tmp_path))
    client = StationClient(cfg)
    client.start = lambda: None
    w = gui.MainWindow("config.t7.example.toml")
    w._connected("radio", cfg, client)
    w.fire.tabs.setCurrentWidget(w.fire.graph_all)
    yield w.fire
    w.close()
    w.deleteLater()
    app.processEvents()


def feed(tab, t0, t1):
    t = np.arange(t0, t1, 0.02)
    tab.on_telem(t, np.tile(t[:, None], (1, len(tab.chans))))
    tab.update_plots()


def shown(tab):
    return next(iter(tab.graph_all.curves.values())).getOriginalDataset()


def test_reset_restarts_the_time_at_zero(tab):
    feed(tab, 5000, 5010)
    assert shown(tab)[0][0] == pytest.approx(5000)
    tab.b_reset.click()
    x = shown(tab)[0]
    assert x is None or len(x) == 0                     # emptied at once
    feed(tab, 5012, 5015)
    x, y = shown(tab)
    assert x[0] == 0 and x[-1] == pytest.approx(2.98)
    assert y[0] == pytest.approx(5012)                  # only the time is shifted


def test_reset_during_a_recording_keeps_all_of_it(tab):
    tab.start_collecting()
    feed(tab, 100, 104)
    tab.b_reset.click()
    feed(tab, 104, 108)
    assert len(shown(tab)[0]) == 200
    tab.freeze_on_run("run_x.npz")
    x, _ = shown(tab)
    assert len(x) == 400 and x[0] == pytest.approx(-4)  # started 4 s before the reset
    tab.b_reset.click()                                 # from the paused view: live again
    assert tab.frozen_at is None
    feed(tab, 110, 111)
    assert shown(tab)[0][0] == 0


def test_stand_restart_goes_back_to_stand_time(tab):
    feed(tab, 900, 902)
    tab.b_reset.click()
    feed(tab, 902, 904)
    feed(tab, 1, 3)
    assert shown(tab)[0][0] == pytest.approx(1) and len(shown(tab)[0]) == 100


def test_every_tab_shows_its_own_measurement(tab):
    names = [tab.tabs.tabText(i) for i in range(tab.tabs.count())]
    assert names == ["Dashboard", "Thrust", "Pressure", "All graphs", "Test setup and runs", "Calibration"]
    feed(tab, 10, 14)
    for i, chans in ((0, [0, 1, 3]), (1, [0]), (2, [1, 3]), (3, [0, 1, 3])):
        tab.tabs.setCurrentIndex(i)                     # draws at once, without new data
        g = tab.tab_graph[tab.tabs.currentWidget()]
        assert sorted(g.curves) == chans
        for c in g.curves.values():
            assert len(c.getOriginalDataset()[0]) == 200
    # a finished run is on all of them, in the units chosen later too
    from staticfire import units
    tab.start_collecting()
    feed(tab, 20, 22)
    tab.freeze_on_run("run_x.npz")
    try:
        units.use("imperial")
        tab.units_changed()
        for i in range(4):
            tab.tabs.setCurrentIndex(i)
            c = next(iter(tab.tab_graph[tab.tabs.currentWidget()].curves.values()))
            assert len(c.getOriginalDataset()[0]) == 100
        assert tab.frozen_at is not None
        y = tab.graph_all.curves[0].getOriginalDataset()[1]
        assert y[0] == pytest.approx(20 * 0.22481, rel=1e-3)
    finally:
        units.use("metric")


def test_peaks(tab):
    n = len(tab.chans)
    d = np.zeros((5, n))
    d[2, 0], d[3, 0], d[:, 1] = 812.0, np.nan, np.nan
    tab.on_telem(np.arange(5) / 50, d)
    card = tab.value_cards[0]
    card.show_values([3.0] * n, tab.peaks)
    assert card.val.text() == "3.00" and card.peak.text() == "peak 812.0 N"
    tab.value_cards[1].show_values([float("nan")] * n, tab.peaks)
    assert tab.value_cards[1].val.text() == "\u2013"         # no value: never a 0
    for reset in (tab.reset_graphs, tab.start_collecting):
        tab.on_telem(np.arange(5) / 50, d)
        reset()
        assert np.isnan(tab.peaks).all()


def test_figures_fit_in_a_narrow_card(tab):
    from staticfire.dashboard import TestCard
    c = TestCard("Impulse")
    for w in (140, 174, 175, 300):
        c.resize(w, 112)
        c.show()
        for val in ("-10234", "120.4", "24.36"):
            c.set_values(val, "N·s", "", True)
            c.layout().activate()
            c.grab()
            assert c.val.width() >= c.val.fontMetrics().horizontalAdvance(val), (w, val)
    c.close()


def test_sensor_problems_show_on_the_value_cards(tab):
    from staticfire.dashboard import sensor_problem
    c, calib = {"name": "thrust", "unit": "N", "range_v": 10}, {"scale": 500.0}
    for v, check, want in ((12.0, False, None), (None, False, None),
                           (float("nan"), False, "no signal"), (4990.0, False, "at limit"),
                           (-4990.0, False, "at limit"), (600.0, True, "check zero")):
        p = sensor_problem(c, v, calib, check)
        assert (p and p[0]) == want
    card = tab.value_cards[0]
    card.show_values([1.0, 1.0, 1.0], tab.peaks, lambda i: ("at limit", "bad"))
    assert card.peak.text() == "● thrust: at limit"
    card.show_values([1.0, 1.0, 1.0], tab.peaks)
    assert card.peak.text().startswith("peak")
    tab.on_event({"event": "auto_tare", "check": ["thrust"], "t": 1})
    assert tab.zero_check == {"thrust"}
    tab.on_result("tare", {"msg": "ok"}, None)
    assert not tab.zero_check


def test_lost_packets_are_counted(tab):
    cl = tab.cl
    for seq in (65533, 65534, 65535, 0, 1, 4, 3, 5):    # wraps; 2 lost, 3 only late
        cl._count_lost(seq)
    assert cl.lost_frames == 1
    cl._rx_seq = 40000
    cl._count_lost(1)                                   # the stand restarted
    cl._count_lost(2)
    assert cl.lost_frames == 1


def test_six_thermocouples(tmp_path, monkeypatch):
    from PyQt6 import QtWidgets
    from staticfire.config import load_config
    from staticfire.dashboard import KINDS, LiveGraph, ValueCard, kind_of
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from test_backends import cb37_config
    ch = load_config(cb37_config(tmp_path))["channels"]
    idx = {k: [i for i, c in enumerate(ch) if kind_of(c) == k] for k in KINDS}
    assert [len(idx[k]) for k in KINDS] == [1, 2, 6, 1]
    vals = [float(i) for i in range(len(ch))]
    peaks = np.array(vals) * 2
    card = ValueCard("Temperature", ch, idx["temperature"])
    card.show_values(vals, peaks)
    hot = idx["temperature"][-1]
    assert float(card.val.text()) == hot and card.peak.text().startswith(f"peak {2 * hot}")
    vals[hot] = float("nan")                            # one broken: the next hottest
    card.show_values(vals, peaks)
    assert float(card.val.text()) == hot - 1
    card.pick.setCurrentIndex(1)
    card.show_values(vals, peaks)
    assert float(card.val.text()) == idx["temperature"][0]
    g = LiveGraph(ch, [i for i, c in enumerate(ch) if c.get("plot", True)], overview=True)
    assert sorted(g.curves) == sorted(idx["thrust"] + idx["pressure"]) and len(g.plots) == 1
    for w in (card, g):
        w.deleteLater()
    app.processEvents()
