"""Choosing in the station what is connected to AIN0-AIN3."""
import json
import threading
import time

import pytest
from PyQt6 import QtWidgets

from staticfire import inputs as I
from staticfire.config import load_config, validate
from staticfire.runfile import load_run
from staticfire.stand import StandNode
from test_app import env                                        # noqa: F401
from test_backends import _NullTransport, fake_ljm              # noqa: F401
from test_calibration import config

BASE = ["LC-5kN", "P-250bar", "P-250bar", "continuity"]


def names(chans):
    return [(c["name"], c["physical"], c.get("sensor", "")) for c in chans]


def test_layouts(tmp_path):
    cfg = load_config(config(tmp_path))
    assert I.supported(cfg) and I.current(cfg) == BASE and I.roles(cfg) == ["continuity"]
    before = names(cfg["channels"])
    I.apply(cfg, BASE)
    assert names(cfg["channels"]) == before                     # the config's own order and names
    I.apply(cfg, ["LC-2kN", "P-400bar", "P-250bar", "continuity"])
    assert [n[:2] for n in names(cfg["channels"])] == [n[:2] for n in before]
    assert cfg["channels"][0]["scale"] == 200 and cfg["channels"][1]["scale"] == 40

    # everything somewhere else
    I.apply(cfg, ["P-250bar", "continuity", "LC-1kN", "LC-20kN"])
    assert names(cfg["channels"]) == [("pressure", "AIN0", "P-250bar"), ("continuity", "AIN1", ""),
                                      ("thrust", "AIN2", "LC-1kN"), ("thrust2", "AIN3", "LC-20kN")]
    assert [c["scale"] for c in cfg["channels"]] == [25, 1, 100, 2000]
    assert cfg["channels"][2]["tare"] and "P-250bar" not in cfg["channels"][2]["sensors"]
    assert cfg["safety"]["require_continuity"] and cfg["igniter"]["continuity_channel"] == "continuity"
    # no igniter check, and back
    I.apply(cfg, ["LC-1kN", "P-250bar", "", "TC-K"])
    assert [n[0] for n in names(cfg["channels"])] == ["thrust", "pressure", "temperature"]
    assert not cfg["safety"]["require_continuity"] and not cfg["igniter"]["continuity_channel"]
    assert not cfg["channels"][2]["tare"]
    I.apply(cfg, BASE)
    assert names(cfg["channels"]) == before and cfg["safety"]["require_continuity"]

    for bad, why in ((["", "", "", ""], "at least one"), (["continuity"] * 2 + ["", ""], "only be on one"),
                     (["LC-3kN", "", "", ""], "no sensor 'LC-3kN'"), (["LC-1kN"], "each of"),
                     ("LC-1", "each of")):
        with pytest.raises(ValueError, match=why):
            I.apply(cfg, bad)
        assert names(cfg["channels"]) == before


def test_file_and_other_configs(tmp_path):
    p = config(tmp_path)
    cfg = load_config(p)
    I.store(cfg, ["", "LC-2kN", "P-250bar", ""])
    assert I.current(load_config(p)) == ["", "LC-2kN", "P-250bar", ""]
    f = tmp_path / "config.inputs.json"
    for bad in ("{x", "[]", "{}", json.dumps(dict.fromkeys(I.AINS, "gone")), json.dumps(dict.fromkeys(I.AINS, ""))):
        f.write_text(bad)
        assert I.current(load_config(p)) == BASE
    f.unlink()
    text = p.read_text(encoding="utf-8")
    p.write_text(text.replace('terminal = "rse"', 'terminal = "diff"', 1), encoding="utf-8")
    try:
        cfg = load_config(p)
        assert not I.supported(cfg)
        with pytest.raises(ValueError, match="differential"):
            I.apply(cfg, BASE)
    except ValueError as e:
        assert "diff" in str(e)
    # channels on a CB37 board stay as the config has them
    p.write_text(text + '\n[[channels]]\nname = "temperature"\nphysical = "AIN4"\n'
                 'terminal = "rse"\nsensor = "TC-K"\n', encoding="utf-8")
    cfg = load_config(p)
    I.apply(cfg, ["TC-K", "LC-1kN", "", ""])
    assert names(cfg["channels"]) == [("temperature2", "AIN0", "TC-K"), ("thrust", "AIN1", "LC-1kN"),
                                      ("temperature", "AIN4", "TC-K")]


def test_on_the_t7(fake_ljm, tmp_path):                         # noqa: F811
    """The stream restarts with the new inputs; the connection and the fire line stay."""
    cfg = load_config(config(tmp_path))
    cfg["recording"]["data_dir"] = str(tmp_path / "stand")
    cfg["screen"]["enabled"] = False
    node = StandNode(cfg, transport=_NullTransport())
    igniter, dev = node.igniter, node.daq.dev
    node.running = True
    node._start_daq()

    def live():
        end = time.monotonic() + 5
        while time.monotonic() < end and (len(node._hist) < 100 or node.daq_error):
            time.sleep(0.02)
        return len(node._hist) >= 100 and not node.daq_error
    n = [0]

    def cmd(name, **kw):
        n[0] += 1
        ack = node.handle_cmd({"id": n[0], "cmd": name, **kw})
        if node.new_inputs:
            node.use_new_inputs()
        return ack
    try:
        assert live() and node._hist.shape[1] == 4
        assert node.status()["inputs"] == BASE
        new = ["P-250bar", "", "LC-2kN", ""]
        r = cmd("set_inputs", inputs=new)
        assert r["ok"] and r["saved"]
        assert live() and node._hist.shape[1] == 2
        assert fake_ljm.addrs == [0, 4]                         # AIN0 and AIN2
        assert node.names == ["pressure", "thrust"] and node.thrust_idx == 1 and node.cont_idx is None
        assert node.igniter is igniter and node.daq.dev is dev and not igniter.state
        assert fake_ljm.dio_dir["FIO0"] == "in"
        st = node.status()
        assert st["inputs"] == new and st["cont"] is None and len(st["vals"]) == 2
        assert I.current(load_config(cfg["_config_path"])) == new
        assert "no sensor" in cmd("set_inputs", inputs=["x", "", "", ""])["msg"]
        assert not cmd("set_inputs", inputs=["", "", "", ""])["ok"] and node.names == ["pressure", "thrust"]
        name = cmd("rec_start", meta={})["run"]
        assert "not recording" in cmd("set_inputs", inputs=BASE)["msg"]
        time.sleep(0.3)
        cmd("rec_stop")
        run = load_run(tmp_path / "stand" / node.last_run)
        assert name and names(run["channels"]) == [("pressure", "AIN0", "P-250bar"), ("thrust", "AIN2", "LC-2kN")]
        assert run["volts"].shape[1] == 2
        node.state = "ARMED"
        assert not cmd("set_inputs", inputs=BASE)["ok"]
        node.state = "SAFE"
        assert cmd("set_inputs", inputs=BASE)["ok"] and live()
        assert node.cont_idx is not None and cfg["safety"]["require_continuity"]
        node.daq_error = "broken"
        assert "broken" in cmd("set_inputs", inputs=new)["msg"]
    finally:
        node.running = False
        node._daq_thread.join(3)
        node.shutdown()


def test_direct_without_load_cell(tmp_path):
    from staticfire.direct import direct_config
    cfg = direct_config(str(config(tmp_path)))
    I.apply(cfg, ["P-250bar", "", "", "continuity"])
    assert not cfg["igniter"]["continuity_channel"]             # Local DAQ never checks an igniter
    validate(cfg)
    I.store(cfg, ["P-250bar", "", "", ""])
    assert [c["name"] for c in direct_config(cfg["_config_path"])["channels"]] == ["pressure"]


def choose(box, layout):
    for k, x in enumerate(layout):
        box.boxes[k].setCurrentIndex(box.boxes[k].findData(x))
        box.edited(k)


def test_station(env, monkeypatch):                             # noqa: F811
    w, node, spin, boxes, tmp = env
    w.go("station")
    assert spin(lambda: w.fire.state == "SAFE" and w.fire.inputs_box.used == BASE)
    page = w.fire
    page.show_setup()
    page.info.name.setText("Kestrel")
    box = page.inputs_box
    assert spin(lambda: box.boxes[0].isEnabled()) and not box.b_use.isEnabled()
    assert not page.sensor_boxes

    # only another load cell: the page stays
    choose(box, ["LC-2kN", *BASE[1:]])
    assert spin(lambda: box.b_use.isEnabled())
    assert spin(lambda: False, 0.8) is False and box.layout_shown()[0] == "LC-2kN"   # not undone
    box.b_use.click()
    assert spin(lambda: box.used == ["LC-2kN", *BASE[1:]] and not box.b_use.isEnabled())
    assert w.fire is page and node.chans[0]["scale"] == 200 and not boxes

    # swapped, and one pressure sensor less: no menu on its card any more
    assert page.value_cards[1].pick is not None
    assert page.value_cards[1].pick.currentText() == "pressure (AIN1)"
    choose(box, ["P-250bar", "LC-2kN", "", "continuity"])
    assert [x.text() for x in box.names] == ["→ pressure", "→ thrust", "", "→ continuity"]
    assert spin(lambda: box.b_use.isEnabled())
    box.b_use.click()
    assert spin(lambda: w.fire is not page)
    new = w.fire
    assert [c["name"] for c in new.chans] == ["pressure", "thrust", "continuity"]
    assert new.info.name.text() == "Kestrel" and w.stack.currentWidget() is new
    assert new.tabs.currentWidget() is new.setup_tab and w.page == "station"
    assert new.value_cards[1].pick is None and "inputs" in new.log.toPlainText()
    assert spin(lambda: len(new.buf_t) > 20 and len(new.cl.status.get("vals", [])) == 3)
    assert not boxes and not (tmp / "config.inputs.json").exists()     # simulator: not saved

    # AIN3 for a sensor too: it asks, because the igniter is not checked any more
    layout = ["P-250bar", "LC-2kN", "", "P-400bar"]
    answer = [QtWidgets.QMessageBox.StandardButton.No]
    asked = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", lambda *a: asked.append(a[2]) or answer[0])
    choose(new.inputs_box, layout)
    assert spin(lambda: new.inputs_box.b_use.isEnabled())
    new.inputs_box.b_use.click()
    assert asked and "igniter check" in asked[0] and spin(lambda: False, 0.5) is False and w.fire is new
    answer[0] = QtWidgets.QMessageBox.StandardButton.Yes
    new.inputs_box.b_use.click()
    assert spin(lambda: w.fire is not new)
    assert spin(lambda: w.fire.cells["cont"].val.text() == "● no check" or
                w.fire.cells["cont"].val.text() == "no check")
    assert node.cont_idx is None

    # a whole test with it: the right channels are analysed
    page = w.fire
    page.info.set_meta({"test_type": "static", "motor": "Kestrel"})
    page.cl.arm(page.meta())
    assert spin(lambda: page.state == "ARMED" and not page.inputs_box.boxes[0].isEnabled())
    page.cl.set_hold(True)
    page.cl.fire(5, "free")
    page.cl.set_hold(False)
    assert spin(lambda: node.last_run and page.state == "SAFE", 25)
    run = load_run(tmp / "runs_stand" / node.last_run) if (tmp / "runs_stand" / node.last_run).exists() \
        else load_run(page.cl.download(node.last_run))
    assert names(run["channels"]) == [("pressure", "AIN0", "P-250bar"), ("thrust", "AIN1", "LC-2kN"),
                                      ("pressure2", "AIN3", "P-400bar")]
    assert run["eng"][:, 1].max() > 100

    # another station changed them, or this one was just started: it follows
    old = w.fire
    assert spin(lambda: not old.downloading, 10)
    node.handle_cmd({"id": 777, "cmd": "set_inputs", "inputs": BASE})
    node.use_new_inputs()
    assert spin(lambda: w.fire is not None and w.fire is not old and
                [c["name"] for c in w.fire.chans] == [c["name"] for c in node.chans])


def test_local(env):                                            # noqa: F811
    w, _, spin, boxes, tmp = env
    w.go("local", sim=True)
    assert spin(lambda: w.fire.state == "SAFE" and w.fire.inputs_box.used == BASE)
    page = w.fire
    page.show_setup()
    choose(page.inputs_box, ["", "LC-2kN", "", "P-250bar"])
    assert spin(lambda: page.inputs_box.b_use.isEnabled())
    page.inputs_box.b_use.click()
    assert spin(lambda: w.fire is not page) and not boxes       # no igniter here: nothing to ask
    assert spin(lambda: len(w.fire.buf_t) > 20)
    assert [c["name"] for c in w.fire.chans] == ["thrust", "pressure"] == w.node.names
    assert w.fire.cl.status["daq_err"] == ""


def test_old_stand_program(env):                                # noqa: F811
    w, node, spin, boxes, tmp = env
    real = node.status
    node.status = lambda: {k: v for k, v in real().items() if k != "inputs"}
    w.go("station")
    w.fire.show_setup()
    assert spin(lambda: "too old" in w.fire.inputs_box.note.text())
    assert not w.fire.inputs_box.b_use.isEnabled()
