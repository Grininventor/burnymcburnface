"""Setting up the Pi over USB without internet: the parts that run on the Mac."""
import importlib.util
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="shell scripts")
spec = importlib.util.spec_from_file_location("fetch_offline", ROOT / "setup" / "fetch_offline.py")
fetch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fetch)


def test_debian_versions():
    order = ["1.0~rc1", "1.0", "1.0-1", "1.0-1+b2", "1.0-2~bpo13+1", "1.0-2", "1.0+ds-1", "1.10-1", "1:0.1"]
    for a, b in zip(order, order[1:]):
        assert fetch.compare(a, b) < 0 < fetch.compare(b, a), (a, b)
    assert fetch.compare("2:1.0-1", "2:1.0-1") == 0
    assert fetch.parse("a (>= 1:2-3), b:any | c (<< 2)") == [
        [("a", ">=", "1:2-3")], [("b", "", ""), ("c", "<<", "2")]]


def test_only_missing_packages_are_fetched(monkeypatch):
    def p(name, ver, deps="", provides=""):
        return {"Package": name, "Version": ver, "Depends": deps, "Provides": provides}
    monkeypatch.setattr(fetch, "WANTED", ["game", "have"])
    got = fetch.resolve({"have": "1", "libc": "2.1", "old": "1.0"}, [
        p("game", "1"), p("game", "2", "libc (>= 2), abi-1, old (>= 1.5)"), p("libc", "3"),
        p("lib", "1", provides="abi-1"), p("old", "2.0"), p("have", "9")])
    assert {x["Package"]: x["Version"] for x in got} == {"game": "2", "lib": "1", "old": "2.0"}


def card(tmp_path, text):
    (tmp_path / "user-data").write_text(text)
    r = subprocess.run(["bash", ROOT / "setup" / "prepare_card.sh", tmp_path],
                       capture_output=True, text=True)
    return r, (tmp_path / "user-data").read_text()


def test_prepare_card(tmp_path):
    base = "#cloud-config\nhostname: burny\nuser:\n  name: me\nssh_pwauth: true\n"
    r, text = card(tmp_path, base)
    assert r.returncode == 0 and (tmp_path / "ssh").exists()
    assert text == base + "\nrpi:\n  enable_usb_gadget: true\n"
    r, again = card(tmp_path, text)
    assert again == text and "already on" in r.stdout
    _, text = card(tmp_path, base + "rpi:\n  interfaces:\n    i2c: true\n")
    assert text == base + "rpi:\n  enable_usb_gadget: true\n  interfaces:\n    i2c: true\n"
    _, text = card(tmp_path, base.replace("ssh_pwauth: true\n", ""))      # SSH not chosen
    assert text.endswith("enable_usb_gadget: true\n\nssh_pwauth: true\n")
    assert card(tmp_path, text)[1] == text
    keys = base.replace("ssh_pwauth: true", "ssh_pwauth: false")         # keys only: stays so
    assert "ssh_pwauth: true" not in card(tmp_path, keys)[1]
    r, text = card(tmp_path, "#cloud-config\n")                 # no user set in the Imager
    assert r.returncode == 1 and text == "#cloud-config\n"


def test_fix_usb(tmp_path):
    line = "console=tty1 root=PARTUUID=ab-02 rootwait ds=nocloud;i=x"
    (tmp_path / "cmdline.txt").write_text(line + "\n")
    (tmp_path / "config.txt").write_text("[all]\n")
    fix = ["bash", ROOT / "setup" / "fix_usb.sh", tmp_path]
    assert subprocess.run(fix).returncode == 1                          # never started yet
    (tmp_path / "config.txt").write_text("[all]\ndtoverlay=dwc2,dr_mode=peripheral\n")
    for _ in range(2):
        subprocess.run(fix, check=True)
        text = (tmp_path / "cmdline.txt").read_text()
        assert text.startswith(line + " systemd.run=/boot/firmware/usb_ncm.sh ")
        assert text.count("systemd.run=") == 1 and text.count("\n") == 1
    for f in ("fix_usb.sh", "pi_usb_ncm.sh"):
        subprocess.run(["bash", "-n", ROOT / "setup" / f], check=True)


def test_usb_config_links_station_and_stand(tmp_path, monkeypatch):
    from staticfire.config import load_config
    from staticfire.stand import StandNode
    from staticfire.station_client import StationClient
    from test_system import free_port
    shutil.copytree(ROOT / "setup", tmp_path / "setup", ignore=shutil.ignore_patterns("offline"))
    shutil.copy(ROOT / "config.t7.example.toml", tmp_path)
    subprocess.run(["bash", tmp_path / "setup" / "pi_usb.sh", "--config"], check=True)
    cfg = load_config(tmp_path / "config.usb.toml")
    assert cfg["radio"]["type"] == "udp" and cfg["radio"]["stand_host"] == "10.12.194.1"
    cfg["radio"].update(stand_host="127.0.0.1", port=free_port())
    cfg["screen"]["enabled"] = False
    node = StandNode(cfg, simulate=True)
    th = threading.Thread(target=node.run, daemon=True)
    th.start()
    client = StationClient(cfg)
    client.start()
    try:
        end = time.time() + 5
        while not client.link_ok and time.time() < end:
            time.sleep(0.05)
        assert client.link_ok and client.status["state"] == "SAFE"
    finally:
        client.stop()
        node.running = False
        th.join(5)
