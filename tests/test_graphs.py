"""The live graphs of the station window: reset, and the recording that goes on."""
import os

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture
def tab(tmp_path, monkeypatch):
    from PyQt6 import QtWidgets
    from staticfire import prefs, speech, station
    from staticfire.config import load_config
    from staticfire.station_client import StationClient
    monkeypatch.setattr(prefs, "user_dir", lambda kind: tmp_path / kind)
    monkeypatch.setattr(speech, "render", lambda *a, **k: {})
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    cfg = load_config("config.example.toml")
    cfg["radio"].update(type="udp", port=5971, stand_host="127.0.0.1")
    cfg["station"].update(data_dir=str(tmp_path), voice=False)
    w = station.MainWindow(cfg, StationClient(cfg))       # client not started
    yield w.test
    for t in (w.test.timer, w.test.plot_timer, w.test.voice_timer):
        t.stop()
    w.deleteLater()
    app.processEvents()


def feed(tab, t0, t1):
    t = np.arange(t0, t1, 0.02)
    tab.on_telem(t, np.tile(t[:, None], (1, len(tab.chans))))
    tab.update_plots()


def shown(tab):
    return next(iter(tab.curves.values())).getOriginalDataset()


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
