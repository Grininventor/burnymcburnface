"""The app window with a simulated stand: menu, ignition only, locking, settings."""
import os
import threading
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6 import QtCore, QtWidgets  # noqa: E402

from staticfire import app as gui, prefs, speech, units  # noqa: E402
from staticfire.config import load_config  # noqa: E402
from staticfire.stand import StandNode  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def env(tmp_path, monkeypatch):
    from test_system import free_port
    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    monkeypatch.setattr(prefs, "user_dir", lambda kind: tmp_path / kind)
    t7 = tmp_path / "config.t7.toml"         # recordings go next to it, not into the project
    t7.write_text((ROOT / "config.t7.example.toml").read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr("staticfire.direct.direct_config_path", lambda path: str(t7))
    monkeypatch.setattr(speech, "render", lambda *a, **k: {})
    boxes = []

    def answer(kind, reply):
        def f(parent, title, text, *a):
            boxes.append((kind, title, text))
            return reply
        return f
    B = QtWidgets.QMessageBox
    for k in ("critical", "warning", "information"):
        monkeypatch.setattr(B, k, answer(k, B.StandardButton.Ok))
    monkeypatch.setattr(B, "question", answer("question", B.StandardButton.Yes))
    monkeypatch.setattr("staticfire.direct.keep_awake", lambda: None)
    text = (ROOT / "config.t7.example.toml").read_text(encoding="utf-8")
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(text, encoding="utf-8")
    cfg = load_config(cfg_file)
    port = free_port()
    real = gui.load_config

    def with_port(path):
        c = real(path)
        c["radio"].update(type="udp", port=port, stand_host="127.0.0.1", max_bytes_per_s=0)
        return c
    monkeypatch.setattr(gui, "load_config", with_port)
    cfg["radio"].update(type="udp", port=port, max_bytes_per_s=0)
    cfg["screen"]["enabled"] = False
    node = StandNode(cfg, simulate=True)
    th = threading.Thread(target=node.run, daemon=True)
    th.start()

    def spin(cond, s=6):
        end = time.time() + s
        while time.time() < end:
            qapp.processEvents()
            if cond():
                return True
            time.sleep(0.01)
        return False
    w = gui.MainWindow(str(cfg_file))
    w.show()
    yield w, node, spin, boxes, tmp_path
    w.close()
    node.running = False
    th.join(5)
    units.use("metric")
    w.deleteLater()
    qapp.processEvents()


def test_ignition_page_fires_and_records_nothing(env):
    w, node, spin, boxes, tmp = env
    assert w.page == "home" and w.client is None                    # nothing opened yet
    w.nav["ignition"].click()
    f = w.fire
    assert w.page == "ignition" and spin(lambda: f.cl.link_ok and f.big.text() == "SAFE")
    assert f.b_arm.isVisible() and not f.info.isVisible() and not f.b_rec.isVisible()
    assert not f.tabs.isVisible()
    assert spin(f.b_arm.isEnabled)
    f.b_arm.click()
    assert spin(lambda: f.big.text() == "ARMED" and f.cl.arm_key is not None)
    # armed: every other page is locked
    w.update_nav()
    assert [k for k, b in w.nav.items() if b.isEnabled()] == ["ignition"]
    assert not w.go("settings") and not w.go("station") and w.page == "ignition"
    f.do_fire()                                                     # without SHIFT: nothing
    assert not spin(lambda: node.state != "ARMED", 0.5)
    f.shift = True
    f.update_fire_button()
    f.b_fire.click()
    assert spin(lambda: f.big.text() == "5") and spin(lambda: f.big.text() == "2", 5)
    assert spin(lambda: f.big.text() == "IGNITION", 4)
    assert spin(lambda: f.big.text() == "FIRED" and "0:0" in f.big_sub.text(), 4)
    # no recording, only the weather when it fired
    files = [p.name for p in Path(node.cfg["recording"]["data_dir"]).glob("*")]
    assert len(files) == 1 and files[0].endswith("_fire.csv") and not boxes
    assert spin(lambda: "weather at firing: " in f.log.toPlainText(), 4)
    assert f.wind.isVisible() and f.wind.dir.text().startswith("From ") and not f.weather.isVisible()
    assert "hPa" in f.wind.air.text() and not f.wind.note.isVisible()
    # the weather page uses the same connection and leaves the ignition page as it was
    assert spin(w.nav["weather"].isEnabled, 2)
    w.nav["weather"].click()
    p = w.weather_page
    assert w.page == "weather" and p.isVisible() and w.fire is f and not f.record
    assert spin(lambda: p.view.cards["wind"].unit.text() == "m/s" and len(p.view.c_speed.xData) > 3, 6)
    assert p.view.last.isVisible() and files[0] in p.view.last.text()
    w.set_setting("units", "imperial")
    p.refresh()
    assert p.view.cards["wind"].unit.text() == "mph" and p.view.cards["press"].unit.text() == "inHg"
    w.set_setting("units", "metric")
    f.cl.weather_rx -= 60                                          # old values are not shown
    f.wind.refresh(f.cl)
    assert f.wind.dir.text() == "No wind data" and not f.wind.note.isHidden()
    # the station page is the same connection
    assert spin(w.nav["daq"].isEnabled, 2)                       # unlocked again
    w.nav["daq"].click()                                             # nothing chosen yet
    assert w.page == "daq" and not w.b_change.isVisible()
    w.daq_page.cards[0].click()
    assert w.page == "station" and w.nav["daq"].isChecked() and w.b_change.isVisible()
    assert spin(lambda: f.weather.isVisible() and "m/s from" in f.weather.wind.text(), 3)
    assert w.fire is f and f.tabs.isVisible() and f.value_cards[0].isVisible() and f.b_rec.isVisible()
    # a finished run stays on the graphs, but its bar is not for the ignition page
    f.rec_t, f.rec_d = [[0.0, 0.1]], [[[0.0] * len(f.chans)] * 2]
    f.freeze_on_run("run_x.npz")
    assert f.freeze_bar.isVisible()
    w.go("ignition")
    assert not f.freeze_bar.isVisible()
    w.go("station")
    assert f.freeze_bar.isVisible()


def test_escape_aborts_and_closing_while_armed_aborts(env):
    w, node, spin, boxes, _ = env
    w.go("ignition")
    f = w.fire
    assert spin(lambda: f.cl.link_ok)
    f.do_arm()
    assert spin(lambda: node.state == "ARMED" and w.stand_state() == "ARMED")
    w.escape()
    assert spin(lambda: node.state == "SAFE")
    assert spin(lambda: w.stand_state() == "SAFE")
    f.do_arm()
    assert spin(lambda: w.stand_state() == "ARMED")
    w.close()
    assert boxes[-1][1] == "Disconnect" and node.state == "SAFE" and w.client is None


def test_daq_page_records_locally_and_switching_back(env):
    w, node, spin, boxes, tmp = env
    assert w.go("station") and spin(lambda: w.fire.cl.link_ok)
    assert w.go("local", sim=True)
    assert w.kind == "daq" and spin(lambda: w.fire.mode == "external")
    f = w.fire
    assert not f.b_fire.isVisible() and not f.b_abort.isVisible()
    local = w.node
    f.cl.command("rec_start", meta={"motor": "x"})
    assert spin(lambda: f.cl.status.get("rec"))
    w.go("analysis")
    w.escape()                                                      # doesn't end a recording
    assert not spin(lambda: not local.rec.active, 0.6)
    assert w.go("ignition")                                         # back to the radio
    assert "save" in boxes[-1][2] and not local.rec.active and local.last_run
    assert w.kind == "radio" and spin(lambda: w.fire.cl.link_ok)


def test_radio_error_goes_home(env, monkeypatch):
    w, node, spin, boxes, _ = env

    def broken(cfg):
        raise OSError("no such port")
    monkeypatch.setattr(gui, "StationClient", broken)
    assert not w.go("ignition") and w.page == "home" and "no such port" in boxes[-1][2]
    assert w.client is None and w.go("settings")


def test_bad_config_still_opens(env):
    w, node, spin, boxes, tmp = env
    (tmp / "config.toml").write_text("[daq\n")
    w2 = gui.MainWindow(str(tmp / "config.toml"))
    assert "problem" in w2.home.info.text() and w2.go("analysis") and not w2.go("station")
    w2.close()


def test_settings_are_applied_and_remembered(env):
    w, node, spin, boxes, tmp = env
    w.go("station")
    f = w.fire
    shown = lambda: " ".join(c.unit.text() for c in f.value_cards if c.isVisible())  # noqa: E731
    assert spin(lambda: "bar" in shown() and len(f.buf_t) > 50)
    f.tabs.setCurrentWidget(f.graph_all)
    s = w.settings_page.boxes
    s["units"].setCurrentIndex(1)
    f.tabs.setCurrentIndex(0)
    f.refresh()
    assert shown() == "lbf psi"
    f.tabs.setCurrentWidget(f.graph_all)
    f.update_plots()
    assert "lbf" in f.graph_all.plots[0].getAxis("left").labelText
    i = f.plot_idx[0]
    x, y = f.graph_all.curves[i].getOriginalDataset()
    assert y[-1] == pytest.approx(f.buf[i][-1] * 0.22481, rel=1e-3)
    assert f.info.throat.suffix() == " in" and w.analysis.info.throat.suffix() == " in"
    s["theme"].setCurrentIndex(2)
    assert gui.theme.is_dark()
    s["live"].setCurrentIndex(1)
    w.settings_page.chk_voice.setChecked(False)
    assert not w.voice.enabled
    w2 = gui.MainWindow(w.cfg_path)
    assert w2.settings == {"log": "show", "units": "imperial", "theme": "dark", "live": "white",
                           "start": "home", "voice": False} and not w2.voice.enabled
    w2.close()
    (tmp / "settings" / "app.json").write_text('{"units": "cubits", "voice": 3}')
    assert gui.load_settings() == gui.SETTINGS
    s["theme"].setCurrentIndex(1)
    assert not gui.theme.is_dark()


def space(w, shift=True, press=True):
    """The key as the window gets it from the system."""
    from PyQt6 import QtTest
    K, M = QtCore.Qt.Key, QtCore.Qt.KeyboardModifier
    f = QtTest.QTest.keyPress if press else QtTest.QTest.keyRelease
    f(w.windowHandle(), K.Key_Space, M.ShiftModifier if shift else M.NoModifier)


def test_shift_space_and_instant(env):
    w, node, spin, boxes, _ = env
    fired = []
    do, node._do_cmd = node._do_cmd, lambda c, m: (fired.append(m) if c == "fire" else None,
                                                  do(c, m))[1]
    w.go("station")
    w.activateWindow()
    f = w.fire
    assert spin(lambda: f.cl.link_ok and QtWidgets.QApplication.activeWindow() is w)
    assert not f.b_instant.isVisible() and f.countdown_choice() == 5
    w.go("ignition")
    assert f.b_instant.isVisible() and f.countdown_choice() == 5
    f.b_instant.setChecked(True)
    w.go("station")
    assert f.countdown_choice() == 5                                # never on a recorded test
    w.go("ignition")
    assert f.countdown_choice() == 5
    f.b_instant.setChecked(True)
    space(w)                                                        # not armed: nothing
    space(w, press=False)
    f.shift = False
    f.do_arm()
    assert spin(lambda: f.state == "ARMED" and f.cl.arm_key is not None)
    f.b_abort.setFocus()                                            # must not press ABORT
    space(w, shift=False)
    space(w, shift=False, press=False)
    assert spin(lambda: node.state == "SAFE", 2) and not fired      # plain space is ABORT here
    # ABORT is sent several times: arming before the last one is through is undone by it
    assert spin(lambda: not f._pending["abort"] and f.state == "SAFE")
    f.do_arm()
    assert spin(lambda: f.state == "ARMED" and f.cl.arm_key is not None)
    f.b_abort.setFocus()
    spin(lambda: "AT ONCE" in f.big_sub.text())
    t = time.monotonic()
    space(w)
    space(w)                                                        # pressed twice
    space(w, press=False)
    assert spin(lambda: node.state == "FIRING") and time.monotonic() - t < 0.5
    assert spin(lambda: f.big.text() == "FIRED", 4) and not boxes
    assert len(fired) == 1 and fired[0]["countdown"] == 0


def test_shift_space_on_the_station_page_but_not_while_typing(env):
    w, node, spin, boxes, _ = env
    w.go("station")
    w.activateWindow()
    f = w.fire
    assert spin(lambda: f.cl.link_ok and QtWidgets.QApplication.activeWindow() is w)
    f.show_setup()
    f.info.type.setCurrentIndex(1)
    f.info.name.setFocus()
    f.do_arm()
    assert spin(lambda: f.state == "ARMED" and f.cl.arm_key is not None)
    assert not f.info.name.hasFocus()                               # freed for SHIFT + Space
    f.info.name.setFocus()                                          # typing a name again
    f.info.name.clear()
    space(w)
    space(w, press=False)
    assert not spin(lambda: node.state != "ARMED", 0.6) and f.info.name.text() == " "
    f.info.name.clearFocus()
    space(w)                              # still held: QTest lets go of SHIFT with the space bar
    assert spin(lambda: node.state == "COUNTDOWN", 2)
    w.escape()
    assert spin(lambda: node.state == "SAFE", 2)


def key(w, k, press=True, shift=False):
    from PyQt6 import QtTest
    M = QtCore.Qt.KeyboardModifier
    f = QtTest.QTest.keyPress if press else QtTest.QTest.keyRelease
    f(w.windowHandle(), k, M.ShiftModifier if shift else M.NoModifier)


def test_hold_shift_or_hands_free(env):
    w, node, spin, boxes, _ = env
    K = QtCore.Qt.Key
    w.go("ignition")
    w.activateWindow()
    f = w.fire
    assert spin(lambda: f.cl.link_ok and QtWidgets.QApplication.activeWindow() is w)
    assert f.b_hold.isChecked() and f.b_hold.isVisible() and not f.cells["sw"].isVisible()

    def start():
        assert spin(lambda: not f._pending.get("abort") and f.state == "SAFE")
        f.do_arm()
        assert spin(lambda: f.state == "ARMED" and f.cl.arm_key is not None)
        key(w, K.Key_Shift, shift=True)
        space(w)                          # (QTest would let go of SHIFT with the space bar)
        assert spin(lambda: node.state == "COUNTDOWN" and f.state == "COUNTDOWN", 2)
    start()
    spin(lambda: False, 0.8)
    assert node.state == "COUNTDOWN" and "SHIFT held" in f.big_sub.text()
    key(w, K.Key_Shift, press=False)                                # let go
    assert spin(lambda: node.state == "SAFE", 0.4)
    f.b_free.setChecked(True)
    start()
    key(w, K.Key_Shift, press=False)
    assert not spin(lambda: node.state != "COUNTDOWN", 1.0)
    # the big Esc button: also with a dialog in front, and with SHIFT held
    d = QtWidgets.QDialog(w)
    d.show()
    d.activateWindow()
    spin(lambda: QtWidgets.QApplication.activeWindow() is d)
    key(d, K.Key_Escape)
    assert spin(lambda: node.state == "SAFE", 1)
    d.close()
    w.activateWindow()
    spin(lambda: QtWidgets.QApplication.activeWindow() is w)
    start()
    key(w, K.Key_Escape, shift=True)
    assert spin(lambda: node.state == "SAFE", 1)
    key(w, K.Key_Shift, press=False)
    assert node.igniter.fire_time is None and not boxes


def test_clock_impulse_and_test_data_added_later(env):
    w, node, spin, boxes, _ = env
    w.go("station")
    f = w.fire
    assert spin(lambda: f.cl.link_ok and f.state == "SAFE")
    assert f.test_time() == -5 and spin(lambda: f.clock_card.val.text() == "T- 5.0")
    clock, imp_card = f.clock_card.val.text, f.impulse_card
    assert imp_card.val.text() == "–" and imp_card.unit.text() == "N·s"
    f.post_burn.setValue(1)
    f.do_arm()                                                       # no test data at all
    assert spin(lambda: f.state == "ARMED" and f.cl.arm_key is not None)
    f.cl.set_hold(True)
    f.cl.fire(5, "free")
    assert spin(lambda: f.state == "COUNTDOWN" and -4.5 < f.test_time() < -3, 3)
    assert spin(lambda: node.state == "FIRING", 6)
    t_fire = time.monotonic()
    assert spin(lambda: f.t0 is not None, 1) and abs(f.t0 - t_fire) < 0.15
    assert spin(lambda: clock().startswith("T+"), 1.5)
    assert spin(lambda: f.state == "SAFE" and f.cl.status.get("imp", 0) > 200, 12)
    a = w.analysis                                                   # downloaded and shown
    assert spin(lambda: w.page == "analysis" and a.res is not None, 12)
    assert a.res["total_impulse_ns"] > 200 and a.info.test_type() == "" and not boxes
    a.info.type.setCurrentIndex(a.info.type.findData("static"))
    a.info.prop.setValue(150)
    a.info.throat.setValue(8)
    a.analyse()
    a.save_meta()
    assert boxes.pop()[1] == "Save test data"
    a.load(a.run["path"])                                            # it was kept
    assert a.res["test_type"] == "static" and a.info.prop.value() == 150
    end = f.test_time()
    w.go("station")
    spin(lambda: False, 0.4)
    assert f.test_time() == end and clock() == f"T+ {end:.1f}"        # it stands still
    imp = f.cl.status["imp"]
    units.use("imperial")
    assert spin(lambda: imp_card.unit.text() == "lbf·s", 1)
    assert float(imp_card.val.text()) == pytest.approx(imp * 0.2248, abs=0.1)
    node.igniter.fire_time = None                                    # a new igniter
    spin(lambda: False, 0.5)
    f.cl.arm({}, 0.5)                                                # the next test
    assert spin(lambda: f.state == "ARMED" and f.t0 is None and "imp" not in f.cl.status)
    assert spin(lambda: clock() == "T- 5.0", 1)
    f.cl.abort()
    assert spin(lambda: f.state == "SAFE") and f.t0 is None


def test_weather_page_connects_by_itself_and_locks_while_armed(env):
    w, node, spin, boxes, tmp = env
    w.nav["weather"].click()
    p = w.weather_page
    assert w.page == "weather" and w.kind == "radio" and spin(p.view.body.isVisible)
    assert spin(lambda: node.continuity_ok())
    assert w.client.arm({})["ok"]
    assert spin(lambda: w.page == "station") and not w.go("weather")      # ABORT is there
    w.client.abort()
    assert spin(lambda: not w.locked_pages()) and w.go("weather")
    assert w.disconnect_stand() and w.page == "home"
    w.show_page("weather")
    assert not p.view.body.isVisible() and p.view.note.text() == "Not connected to the stand."


def test_launch_page_and_choosing_the_daq(env):
    w, node, spin, boxes, tmp = env
    next(c for c in w.home.cards if c.key == "launch").click()
    f = w.fire
    assert w.page == "launch" and f.purpose == "launch" and not f.record
    assert spin(lambda: f.clock.text() == "SAFE" and f.pad.gps.pos.text().startswith("28.57"))
    assert f.pad.compass.isVisible() and f.b_arm.isVisible() and not f.tabs.isVisible()
    assert "9 satellites" in f.pad.gps.info.text()
    assert f.map.isVisible() and f.map.stand == (28.5721, -80.648) and not w.maps.paused
    f.pad.gps.b_copy.click()
    assert QtWidgets.QApplication.clipboard().text() == "28.572100, -80.648000"
    assert spin(lambda: f.b_arm.isEnabled() and node.continuity_ok())
    f.b_arm.click()
    assert spin(lambda: f.clock.text() == "ARMED" and f.cl.arm_key is not None)
    assert spin(lambda: w.maps.paused, 2)                                        # no downloads now
    assert not node.rec.active and [k for k, b in w.nav.items() if b.isEnabled()] == ["launch"]
    assert not w.go("ignition") and not w.go("daq") and w.page == "launch"
    f.shift = True
    f.update_fire_button()
    f.b_fire.click()
    assert spin(lambda: f.clock.text() == "3", 6)
    assert spin(lambda: f.clock.text().startswith("T+ 0:0"), 8)
    assert spin(lambda: f.pad.last.isVisible(), 4) and spin(w.nav["daq"].isEnabled)
    # the DAQ page asks once, and again when DAQ is clicked there or with Change DAQ
    w.nav["daq"].click()
    assert w.page == "daq"
    w.daq_page.cards[0].click()
    assert w.page == "station" and w.fire is f and f.record
    w.go("weather")
    w.nav["daq"].click()
    assert w.page == "station"
    w.b_change.click()
    assert w.page == "daq"
    # armed from somewhere else while choosing: back to the page with ABORT
    node.continuity_ok = lambda: True
    assert w.client.arm({})["ok"]
    assert spin(lambda: w.page == "station")
    w.nav["daq"].click()
    assert w.page == "station"
    w.client.abort()


def test_gps_panel_says_what_is_wrong(env):
    from staticfire.weather_page import GpsPanel
    g = GpsPanel()
    at = {"lat": 1.0, "lon": -2.0, "alt_m": 100.0}
    for w, pos, info in (({}, "–", "No recent data"), ({"temp_c": 1}, "–", "No GPS on"),
                         ({"gps": "no position yet"}, "–", "GPS: no position yet"),
                         ({**at, "pos": "config"}, "1.000000, -2.000000", "fixed position"),
                         ({**at, "pos": "GPS", "gps": "no data"}, "1.000000, -2.000000", "last known"),
                         ({**at, "pos": "GPS", "sats": 7}, "1.000000, -2.000000", "7 satellites")):
        g.show_position(w)
        assert g.pos.text() == pos and info in g.info.text(), w


def test_rocket_telemetry_on_the_launch_page(env, monkeypatch):
    from staticfire import altus
    w, node, spin, boxes, tmp = env
    w.altus.folder = tmp / "flights"
    assert not w.altus.running and w.go("launch") and w.altus.running
    f = w.fire
    w.altus.folder = tmp / "flights"
    assert spin(lambda: f.clock.text() == "SAFE") and not f.rocket_line.isVisible()
    f.launch_tabs.setCurrentWidget(f.flight)
    assert spin(lambda: "TeleDongle" in f.flight.note.text()) and not f.flight.body.isVisible()
    f.launch_tabs.setCurrentIndex(0)
    w.altus.start(sim=True, pace=20)
    assert spin(f.rocket_line.isVisible)
    # the simulated rocket waits on the pad, also when armed and in the countdown
    f.do_arm()
    assert spin(lambda: f.state == "ARMED" and f.cl.arm_key is not None, 4)
    f.cl.set_hold(True)
    spin(lambda: False, 1)                      # 20 s of the simulated flight
    f.cl.fire(5, "free")
    assert spin(lambda: f.state == "COUNTDOWN", 3)
    spin(lambda: False, 1)
    assert w.altus.rockets[9999].state == altus.PAD and w.altus.rockets[9999].boost is None
    # lift-off opens the Flight tab, once; ARM and ABORT stay beside it
    assert spin(lambda: w.altus.ignited.is_set(), 7)
    assert spin(lambda: f.launch_tabs.currentWidget() is f.flight, 4)
    assert f.b_abort.isVisible() and f.b_arm.isVisible()
    f.launch_tabs.setCurrentIndex(0)
    spin(lambda: False, 0.5)
    assert f.launch_tabs.currentIndex() == 0
    f.launch_tabs.setCurrentWidget(f.flight)
    assert spin(lambda: f.flight.state.text() == "LANDED", 6)
    assert "highest 634 m" in f.flight.cards["height"].peak.text()
    assert f.flight.cards["accel"].peak.text() == "highest 8.7 g"
    assert f.flight.cards["away"].peak.text().startswith("towards ENE")
    assert f.flight.cells["main"].val.text() == "open (fired)"
    f.flight.b_copy.click()
    assert QtWidgets.QApplication.clipboard().text().startswith("28.573")
    w.set_setting("units", "imperial")
    assert spin(lambda: "ft" in f.flight.cards["height"].peak.text())
    # an altimeter lying down is not ready: said on the Pad tab too
    with w.altus.lock:
        r = w.altus.rockets[9999]
        r.new_flight()
        r.state, r.now, r.last = altus.IDLE, {"rssi": -60, "battery": 3.5}, time.monotonic()
    text, col = f.flight.line()
    assert "not ready to fly" in text and "battery low" in text and col == "bad"
    w.altus.stop()
    assert list((tmp / "flights").glob("simflight_*.csv"))


def test_event_log_can_be_hidden_but_problems_still_show(env):
    w, node, spin, boxes, _ = env
    box = w.settings_page.boxes["log"]
    box.setCurrentIndex(box.findData("hide"))
    w.go("ignition")
    f = w.fire
    assert spin(lambda: f.cl.link_ok)
    assert not f.log.isVisible() and not f.log_title.isVisible()
    f.say("all fine")
    assert not f.problem.isVisible()
    f.do_fire()                                          # without SHIFT
    assert f.problem.isVisible() and "hold SHIFT" in f.problem.text()
    assert gui.load_settings()["log"] == "hide"          # remembered
    box.setCurrentIndex(box.findData("show"))
    assert f.log.isVisible() and "all fine" in f.log.toPlainText() and not f.problem.isVisible()


def test_daq_not_connected(env):
    w, node, spin, boxes, _ = env
    w.go("station")
    f = w.fire
    assert spin(lambda: f.cl.link_ok and f.state == "SAFE" and f.b_arm.isEnabled())
    node.daq_error = "DAQ not connected"
    assert spin(lambda: "DAQ not connected" in f.state_lbl.text() and not f.b_arm.isEnabled())
    assert not f.b_rec.isEnabled() and "DAQ not connected" in f.cells["rec"].val.text()
    assert f.value_cards[0].val.text() == "–"            # no old value that looks live
    w.go("ignition")
    assert spin(lambda: w.fire.big.text() == "NO DAQ" and not w.fire.b_arm.isEnabled())
    node.daq_error = ""
    assert spin(lambda: w.fire.big.text() == "SAFE" and w.fire.b_arm.isEnabled()) and not boxes
