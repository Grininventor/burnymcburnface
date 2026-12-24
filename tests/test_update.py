"""Updating the stand program from the station, with a real stand process and the guard."""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from staticfire import protocol as P, update as U
from staticfire.config import load_config
from staticfire.station_client import CommandError, StationClient
from test_app import env                                        # noqa: F401
from test_system import free_port

ROOT = Path(__file__).resolve().parents[1]
unix = pytest.mark.skipif(sys.platform == "win32", reason="the stand service is for the Pi")


def variant(tmp_path, name, **files) -> tuple[bytes, dict]:
    """This program with some files changed, as a package."""
    d = tmp_path / name
    shutil.copytree(ROOT / "staticfire", d, ignore=shutil.ignore_patterns("__pycache__"))
    for f, change in files.items():
        p = d / f"{f}.py"
        p.write_text(change(p.read_text(encoding="utf-8")), encoding="utf-8")
    data = U.make_package(d)
    return data, U.open_package(data)[0]


class Service:
    """What systemd does with docs/staticfire-stand.service."""

    def __init__(self, tmp_path):
        self.root = tmp_path / "DAQ"
        self.root.mkdir()
        shutil.copytree(ROOT / "staticfire", self.root / "staticfire",
                        ignore=shutil.ignore_patterns("__pycache__"))
        port = free_port()
        text = (ROOT / "config.t7.example.toml").read_text(encoding="utf-8")
        text = text.replace('type            = "serial"', 'type            = "udp"')
        text = text.replace("port            = 5760", f"port            = {port}")
        text = text.replace("max_bytes_per_s = 6000 ", "max_bytes_per_s = 0 ")
        text = text.replace("enabled = true     # status for", "enabled = false    # status for")
        (self.root / "config.toml").write_text(text, encoding="utf-8")
        self.running, self.starts, self.proc, self.log = True, 0, None, open(tmp_path / "log", "w")
        self.th = threading.Thread(target=self.loop, daemon=True)
        self.th.start()

    def loop(self):
        while self.running:
            subprocess.run([sys.executable, ROOT / "setup" / "update_guard.py", self.root],
                           stdout=self.log)
            self.starts += 1
            self.proc = subprocess.Popen(
                [sys.executable, "-m", "staticfire.stand", "--sim", "--config", "config.toml"],
                cwd=self.root, env={**os.environ, U.ENV: "1"}, stdout=self.log, stderr=self.log)
            self.proc.wait()
            time.sleep(0.3)

    def state(self) -> dict:
        return json.loads((self.root / "update_state.json").read_text())

    def stop(self):
        self.running = False
        self.proc.kill()
        self.th.join(5)
        self.log.close()


@pytest.fixture
def service(tmp_path):
    s = Service(tmp_path)
    cfg = load_config(s.root / "config.toml")
    cfg["station"]["data_dir"] = str(tmp_path / "station")
    c = StationClient(cfg)
    c.start()
    end = time.time() + 15
    while not c.link_ok and time.time() < end:
        time.sleep(0.05)
    assert c.link_ok, (tmp_path / "log").read_text()
    yield s, c
    c.stop()
    s.stop()


@unix
def test_update_and_back(service, tmp_path):
    s, c = service
    a = c.command("about")
    assert a["build"] == U.own_build() and not a["refusal"]
    assert U.offer(a, U.for_stand()[1]) == (False, f"Version {a['version']}, the same as this app.")
    keep = s.root / "runs_stand" / "mine.txt"
    keep.parent.mkdir(exist_ok=True)
    keep.write_text("x")

    good = variant(tmp_path, "good", weather=lambda t: t + "\n# newer\n")
    assert U.offer(a, good[1])[0]
    seen = []
    a = U.send(c, lambda *x: seen.append(x), good)
    assert a["build"] == good[1]["build"] and s.state()["status"] == "ok" and s.starts == 2
    assert seen[0][0] == 0 and seen[-1][0] >= 65
    assert "# newer" in (s.root / "staticfire" / "weather.py").read_text() and keep.exists()

    # doesn't load: never installed, and the stand didn't stop for it
    bad = variant(tmp_path, "bad", weather=lambda t: t + "\nimport not_there\n")
    with pytest.raises(CommandError, match="not_there"):
        U.send(c, package=bad)
    assert s.starts == 2 and c.command("about")["build"] == good[1]["build"]

    # loads, but crashes at the real start: the guard goes back
    crash = variant(tmp_path, "crash", stand=lambda t: t.replace(
        "    try:\n        run_stand(cfg, a.sim)", "    try:\n        raise SystemExit(9)\n        run_stand(cfg, a.sim)"))
    assert crash[1]["build"] != good[1]["build"]
    with pytest.raises(CommandError, match="did not start"):
        U.send(c, package=crash)
    a = c.command("about")
    assert a["build"] == good[1]["build"] and s.state()["status"] == "failed"
    assert c.command("arm", meta={})["ok"]                       # and works as before
    with pytest.raises(CommandError, match="only when SAFE"):
        c.command("update_begin", size=10, level=1, sha256="")
    c.abort()


@unix
def test_new_program_that_does_not_hear_the_station(service, tmp_path):
    s, c = service
    old = c.command("about")["build"]
    deaf = variant(tmp_path, "deaf",
                   transport=lambda t: t.replace("int(cfg[\"port\"]), True", "int(cfg[\"port\"]) + 1, True"),
                   update=lambda t: t.replace("GIVE_UP_S = 5, 180", "GIVE_UP_S = 5, 4"))
    assert deaf[1]["build"] != old
    with pytest.raises(CommandError, match="could not reach the station"):
        U.send(c, package=deaf)
    assert c.command("about")["build"] == old


def test_guard(tmp_path):
    def run():
        subprocess.run([sys.executable, ROOT / "setup" / "update_guard.py", tmp_path], check=True)
        p = tmp_path / "update_state.json"
        try:
            return json.loads(p.read_text())
        except (OSError, ValueError):
            return None
    cur, old, st = tmp_path / "staticfire", tmp_path / "staticfire.old", tmp_path / "update_state.json"
    cur.mkdir()
    (cur / "a").write_text("new")
    assert run() is None                                         # nothing was updated
    st.write_text("{broken")
    run()
    assert (cur / "a").read_text() == "new"
    old.mkdir()
    (old / "a").write_text("old")
    st.write_text('{"status": "ok"}')
    assert run() == {"status": "ok"} and old.exists()
    st.write_text('{"status": "trying", "version": "9"}')
    for n in (1, 2, 3):
        assert run()["starts"] == n and (cur / "a").read_text() == "new"
    assert run()["status"] == "failed" and (cur / "a").read_text() == "old" and not old.exists()
    cur.rename(old)                                              # the power went off half way
    st.write_text('{"status": "trying"}')
    assert "interrupted" in run()["msg"] and (cur / "a").read_text() == "old"
    st.write_text('{"status": "trying", "starts": 9}')           # nothing to go back to
    assert run()["status"] == "failed" and (cur / "a").read_text() == "old"


class Link:
    peer = ("10.12.194.2", 5000)


def updater(tmp_path, monkeypatch, **radio):
    monkeypatch.setenv(U.ENV, "1")
    cfg = load_config(ROOT / "config.t7.example.toml")
    cfg["radio"].update(type="udp", **radio)
    return U.Updater(cfg, Link(), tmp_path)


def test_who_may_update(tmp_path, monkeypatch):
    u = updater(tmp_path, monkeypatch)
    assert u.refusal() == ""
    Link.peer = ("192.168.1.7", 5000)
    assert "USB" in u.refusal()
    u.cfg["update"]["from"] = "network"
    assert u.refusal() == ""
    u.cfg["update"]["from"] = "off"
    assert "switched off" in u.refusal()
    u.cfg["update"]["from"], Link.peer = "usb", None
    assert u.refusal()
    Link.peer = ("10.12.194.2", 5000)
    u.cfg["radio"]["type"] = "serial"
    assert "cable" in u.refusal()
    assert not u.begin({"size": 5, "level": 1, "sha256": ""})["ok"]
    monkeypatch.delenv(U.ENV)
    assert "by hand" in U.Updater(u.cfg, Link(), tmp_path).refusal()


def test_only_whole_and_expected_files(tmp_path, monkeypatch):
    import io
    import zipfile
    data = U.make_package()
    man, files = U.open_package(data)
    assert man["build"] == U.own_build() and "stand.py" in files and "icon.svg" in files

    def packed(names, build="x"):
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as z:
            z.writestr("manifest.json", json.dumps({"build": build}))
            for n in names:
                z.writestr(n, "x")
        return b.getvalue()
    for bad in (b"no", packed(["../evil.py"]), packed(["staticfire/../../x.py"]), packed(["staticfire/a.sh"]),
                packed(["staticfire/stand.py"])):
        with pytest.raises(ValueError):
            U.open_package(bad)

    u = updater(tmp_path, monkeypatch)
    ask = {"size": len(data), "level": U.LEVEL, "sha256": "0" * 64}
    assert "pi_setup" in u.begin({**ask, "level": U.LEVEL + 1})["msg"]
    assert "size" in u.begin({**ask, "size": U.MAX_SIZE + 1})["msg"]
    r = u.begin(ask)
    n = u.new["total"]
    assert u.busy and not u.apply({"key": "guess"})["ok"] and not u.missing({})["ok"]
    assert u.missing(r)["idx"] == list(range(32))
    u.chunk(P.pack_chunk(r["xfer"] ^ 1, 0, n, b"x"))             # another transfer
    u.chunk(P.pack_chunk(r["xfer"], n + 4, n, b"x"))
    assert not u.chunks
    for i in range(n):
        u.chunk(P.pack_chunk(r["xfer"], i, n, data[i * U.CHUNK:(i + 1) * U.CHUNK]))
    assert u.missing(r)["idx"] == [] and "complete" in u.apply(r)["msg"] and not u.busy
    r = u.begin(ask)
    u.heard -= U.Updater.QUIET_S + 1
    assert not u.busy                                            # it can be armed again


def test_which_is_newer():
    a = {"version": "0.9.0", "build": "a", "level": 1, "refusal": ""}
    m = {"version": "0.10.0", "build": "b", "level": 1}
    assert U.offer(a, m)[0]
    assert not U.offer({**a, "version": "0.11"}, m)[0]
    assert not U.offer(a, {**m, "level": 2})[0]
    assert "too slow" in U.offer({**a, "refusal": "the radio is too slow"}, m)[1]


def test_nothing_fires_meanwhile(env):                          # noqa: F811
    w, node, spin, boxes, tmp = env
    w.go("station")
    assert spin(lambda: w.fire.update_box.about is not None)
    box = w.fire.update_box
    assert "same as this app" in box.text.text() and box.button.isHidden()
    node.updater.step = "checking"
    for cmd in ("arm", "rec_start"):
        with pytest.raises(CommandError, match="being updated"):
            w.fire.cl.command(cmd, meta={})
    node.updater.step = ""
    assert node.state == "SAFE"


def test_button(env, monkeypatch):                              # noqa: F811
    w, node, spin, boxes, tmp = env
    about = {**node.updater.about(), "build": "old", "version": "0.0.9", "refusal": ""}
    monkeypatch.setattr(node.updater, "about", lambda: about)
    w.go("station")
    w.fire.show_setup()
    box = w.fire.update_box
    assert spin(lambda: box.button.isVisible() and box.button.isEnabled())
    assert "Version 0.0.9" in box.text.text() and "update it under" in w.fire.log.toPlainText()
    result = [CommandError("the stand keeps its old program: x")]

    def send(client, report):
        report(40, "Sending…")
        if isinstance(result[0], Exception):
            raise result[0]
        return result[0]
    monkeypatch.setattr(U, "send", send)
    box.button.click()
    assert boxes[-1][0] == "question" and spin(lambda: "Not updated" in box.text.text())
    assert box.button.isVisible()
    result[0] = {**about, "build": U.own_build(), "version": "0.2.0"}
    assert spin(lambda: box.button.isEnabled())
    box.button.click()
    assert spin(lambda: "same as this app" in box.text.text()) and box.button.isHidden()


def test_old_stand(env, monkeypatch):                           # noqa: F811
    w, node, spin, boxes, tmp = env
    real = node._do_cmd
    monkeypatch.setattr(node, "_do_cmd", lambda cmd, m: {"ok": False, "msg": "unknown command 'about'"}
                        if cmd == "about" else real(cmd, m))
    w.go("station")
    assert spin(lambda: "Too old" in w.fire.update_box.text.text()) and not boxes
