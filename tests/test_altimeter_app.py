"""The Altimeter page, clicked through with the simulated altimeter."""
import time

import pytest

pytest.importorskip("PyQt6")
from PyQt6 import QtWidgets  # noqa: E402

from staticfire import units  # noqa: E402
from test_app import env  # noqa: E402,F401


@pytest.fixture
def page(env, monkeypatch):  # noqa: F811
    w, node, spin, boxes, tmp = env
    w.cfg["station"]["data_dir"] = str(tmp / "data")
    w.go("altimeter")
    p, asked = w.altimeter, []
    p.answer, errors = True, []
    monkeypatch.setattr("sys.excepthook", lambda *e: errors.append(e))
    monkeypatch.setattr(p, "yes", lambda title, text, ok: asked.append((title, text)) or p.answer)

    def idle():
        assert spin(lambda: p.live or not p.worker.busy() and p.next is None, 15), p.status.text()
    yield w, p, spin, asked, idle
    p.close_all()
    assert not errors
    units.use("metric")


def choose(p, text):
    p.device.setCurrentIndex(p.device.findText(text))


@pytest.mark.parametrize("how", ["Simulated altimeter", "Simulated altimeter, by radio"])
def test_read_change_and_save(page, how):
    w, p, spin, asked, idle = page
    choose(p, how)
    assert p.radio.isVisible() == ("radio" in how) and not p.tabs.isTabVisible(0)
    p.b_read.click()
    idle()
    assert p.status.text() == "Read from TeleMega-v6.0 · 9999." and p.tabs.isTabVisible(1)
    assert p.tabs.currentIndex() == 0
    assert not p._edits() and not p.savebar.isVisible()              # nothing differs by itself
    r = p.form.rows
    r["main_deploy"][4].setValue(180)
    r["radio_frequency"][4].setValue(434.65)
    r["callsign"][4].setText("ON4XYZ")
    a = p.pyro.rows[0]
    row = next(x for x in a if x.c.token == "t>")
    row.on.setChecked(True)
    row.w.setValue(2.5)
    assert p.savebar.isVisible() and "4 changes" in p.edit_note.text()
    p.answer = False
    p.b_save.click()                                                 # looked at it, didn't save
    assert not p.worker.busy() and p.sim.saved["main_deploy"] == 250
    text = asked[-1][1]
    assert "250 m" in text and "180 m" in text and "434.650 MHz" in text and "above 2.5 s" in text
    p.answer = True
    p.b_save.click()
    idle()
    assert p.sim.saved["main_deploy"] == 180 and p.sim.saved["pyros"][0] == {"t>": 250}
    assert p.sim.link() == (434650, 0, "ON4XYZ") and "Saved" in p.status.text() and not p._edits()
    if "radio" in how:
        assert p.mhz.value() == 434.65 and p.call.text() == "ON4XYZ"
    p.b_listen.click()
    assert w.altus.settings["mhz"] == 434.65
    r = p.form.rows
    r["main_deploy"][4].setValue(200)
    p.b_undo.click()
    assert not p._edits()


def test_imperial_changes_nothing_by_itself(page):
    w, p, spin, asked, idle = page
    w.set_setting("units", "imperial")
    p.read()
    idle()
    assert not p._edits() and "ft" in p.form.rows["main_deploy"][4].text()
    w.set_setting("units", "metric")
    assert not p._edits()


def test_impossible_pyro_is_refused(page):
    w, p, spin, asked, idle = page
    p.read()
    idle()
    for x in p.pyro.rows[2]:
        if x.c.token in ("h<", "h>"):
            x.on.setChecked(True)
            x.w.setValue(100)
    p.save()
    assert "never fire" in p.status.text() and not asked


def test_live_values_and_igniter_test(page):
    w, p, spin, asked, idle = page
    p.read()
    idle()
    p.tabs.setCurrentIndex(2)
    assert spin(lambda: p.live and p.cards["battery"].val.text() == "4.07")
    assert p.ign_rows["main"][1].text() == "● Ready" and "Open" in p.ign_rows["3"][1].text()
    assert not p.b_arm.isEnabled() and not p.b_fire.isEnabled()
    p.fire()                                                         # not armed: nothing
    p.ign_rows["main"][0].click()
    assert p.b_arm.isEnabled() and not p.b_fire.isEnabled()
    p.b_arm.click()
    assert p.b_fire.isEnabled()
    p.ign_rows["drogue"][0].click()                                  # another one: disarmed
    assert not p.b_fire.isEnabled()
    p.b_arm.click()
    p.armed_until = time.monotonic() - 0.01                          # the 10 s are over
    p.b_fire.click()
    assert spin(lambda: not p.b_fire.isEnabled()) and p.sim.fired == []
    p.b_arm.click()
    p.b_fire.click()
    p.b_fire.click()                                                 # twice: once
    assert spin(lambda: p.sim.fired == ["drogue"]) and spin(lambda: "now reads open" in p.status.text())
    assert spin(lambda: p.live)                                      # the live values go on
    p.ign_rows["main"][0].click()
    p.b_arm.click()
    p.tabs.setCurrentIndex(0)                                        # left the tab: disarmed
    assert not p._armed() and spin(lambda: not p.worker.busy()) and p.sim.fired == ["drogue"]


def test_igniter_test_is_refused_while_the_stand_is_armed(page, monkeypatch):
    w, p, spin, asked, idle = page
    p.read()
    idle()
    p.tabs.setCurrentIndex(2)
    assert spin(lambda: p.live)
    p.ign_rows["main"][0].click()
    p.arm()
    monkeypatch.setattr(w, "busy", lambda: True)
    p.fire()
    p.disarm()
    p.arm()
    assert not p._armed() and "stand is busy" in p.status.text() and p.sim.fired == []


def test_flights(page):
    w, p, spin, asked, idle = page
    p.read()
    idle()
    p.tabs.setCurrentIndex(3)
    assert p.table.rowCount() == 2 and p.table.item(1, 2).text() == "no"
    p.b_down.click()
    idle()
    assert p.table.item(1, 2).text() == "yes" and "onboard_9999_flight2.eeprom" in p.status.text()
    top = float(p.f_cards["height"].val.text())
    assert 800 < top < 1500 and float(p.f_cards["accel"].val.text()) > 5
    w.set_setting("units", "imperial")
    assert float(p.f_cards["height"].val.text()) == pytest.approx(top * 3.2808, abs=2)
    p.load(str(p._folder() / "onboard_9999_flight2.eeprom"))
    assert p.f_title.text() == "onboard_9999_flight2.eeprom"
    p.table.selectRow(0)
    p.b_erase.click()
    assert "not on this computer" in asked[-1][1]
    idle()
    assert p.table.rowCount() == 1 and list(p.sim.memory) == [2]
    p.load(__file__)
    assert "not a flight file" in p.status.text()


def test_received_flight_is_shown(page, tmp_path):
    from staticfire import altus
    w, p, spin, asked, idle = page
    f = tmp_path / "x.telem"
    f.write_text("".join(line + "\n" for _, line in altus.simulated_flight(5, (50.0, 4.0), 2.0)))
    p.load(str(f))
    assert float(p.f_cards["height"].val.text()) == pytest.approx(634, abs=3)


def test_calibration_and_restart(page):
    w, p, spin, asked, idle = page
    p.read()
    idle()

    def yes(title, text, ok):
        asked.append(text)
        if "Hold it still" in text:
            p.sim.side = "down" if "<b>down</b>" in text else "up"
        return True
    p.yes = yes
    p.b_cal.click()
    idle()
    assert p.sim.saved["accel"] == (-97, 3) and len(asked) == 3 and "saved" in p.status.text()
    p.b_reboot.click()
    idle()
    assert p.cfg is None and p.sim.reboots == 1 and not p.tabs.isTabVisible(0)


def test_errors_are_said_and_the_receiver_listens_again(page, monkeypatch):
    from staticfire import altimeter, altus
    w, p, spin, asked, idle = page
    calls = []
    monkeypatch.setattr(altimeter, "find_devices", lambda: [
        {"port": "/dev/none", "name": "TeleDongle · 1", "remote": True}])

    def broken(port):
        calls.append(port)
        raise OSError("busy")
    monkeypatch.setattr(altus, "open_port", broken)
    p.find_devices()
    assert p.device.currentText() == "TeleDongle · 1, by radio"
    log = []
    monkeypatch.setattr(w.altus, "stop", lambda: log.append("stop"))
    monkeypatch.setattr(w.altus, "start", lambda *a: log.append("start"))
    monkeypatch.setattr(type(w.altus), "running", property(lambda s: True), raising=False)
    p.read()
    idle()
    assert "connection failed" in p.status.text() and calls and log[:2] == ["stop", "start"]
    assert isinstance(p.b_read, QtWidgets.QPushButton) and p.b_read.isEnabled()
