"""Voices of the three systems. Only the current system's is really run; the others are
checked up to the command they would run."""
import base64
import re
import sys
import wave

import numpy as np
import pytest

from staticfire import speech
from staticfire.voice import PHRASES, CountdownCaller


def clip(path, soft_s, loud_s=0.3, rate=22050):
    """A soft start, then loud: like "five"."""
    n = int(rate * soft_s)
    x = np.sin(np.arange(n + int(rate * loud_s)) * 0.3)
    x[:n] *= 0.05
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes((x * 20000).astype("<i2").tobytes())


def test_lead_is_the_time_to_the_loud_part(tmp_path):
    clip(tmp_path / "a.wav", 0.12)
    assert speech.lead_s(str(tmp_path / "a.wav")) == pytest.approx(0.12, abs=0.01)
    clip(tmp_path / "b.wav", 0.9)
    assert speech.lead_s(str(tmp_path / "b.wav")) == 0.25         # never absurdly early
    (tmp_path / "c.wav").write_bytes(b"not a sound")
    assert speech.lead_s(str(tmp_path / "c.wav")) == 0.0


def test_words_start_early_by_their_lead():
    lead = {"5": .11, "4": .1, "3": .14, "2": .08, "1": .02, "ignition": .07}
    c = CountdownCaller(10, lead.get)
    c.update(5.0, now=0.0)
    said, t = {}, 0.0
    while t < 5.2:
        for w in c.tick(t):
            assert w not in said
            said[w] = t
        t += 0.01
    assert list(said) == ["5", "4", "3", "2", "1", "ignition"]
    assert said["5"] == 0                                         # can't be earlier
    for w, second in (("4", 1), ("3", 2), ("2", 3), ("1", 4), ("ignition", 5)):
        assert said[w] + lead[w] == pytest.approx(second, abs=0.015), w


def fake_system(monkeypatch, platform, output=""):
    cmds = []

    def run(cmd, timeout=30):
        cmds.append(cmd)
        if "-w" in cmd:
            clip(cmd[cmd.index("-w") + 1], 0.05)
        return output
    monkeypatch.setattr(speech.sys, "platform", platform)
    monkeypatch.setattr(speech, "_run", run)
    monkeypatch.setattr(speech.shutil, "which", lambda n: n)
    return cmds


def script(cmd):
    return base64.b64decode(cmd[-1]).decode("utf-16-le")


def test_windows(monkeypatch, tmp_path):
    cmds = fake_system(monkeypatch, "win32", "Microsoft Zira Desktop|en-US\r\n"
                       "Microsoft Hazel Desktop|en-GB\r\nMicrosoft Hortense Desktop|fr-FR\r\n")
    assert [v.id for v in speech.list_voices()] == ["Microsoft Hazel Desktop",
                                                    "Microsoft Zira Desktop"]
    assert "GetInstalledVoices" in script(cmds[0])
    assert speech.render("O'Hara\u2019s", PHRASES, tmp_path) == {}         # fake: no files made
    s = script(cmds[1])
    assert "$s.SelectVoice('O''Hara\u2019\u2019s')" in s                    # quotes can't escape
    assert "'5'='Five'" in s and "'link_lost'='Warning. Radio link lost.'" in s
    assert s.count("{") == s.count("}") and s.count("(") == s.count(")")
    assert len(cmds[1][-1]) < 30000                                       # command line limit
    # the files the script writes are the ones render() then looks for
    tag = re.search(r"\$k\+'(-[^']+)'", s)[1]

    def run(cmd, timeout=30):
        t = re.search(r"\$k\+'(-[^']+)'", script(cmd))[1]
        for k in ("1", "2"):
            clip(tmp_path / "Zira" / f"{k}{t}", 0.05)
    monkeypatch.setattr(speech, "_run", run)
    assert tag.endswith(".tmp.wav")
    out = speech.render("Zira", {"1": "One", "2": "Two"}, tmp_path)
    assert set(out) == {"1", "2"}
    assert sorted(p.name for p in (tmp_path / "Zira").iterdir()) == ["1.wav", "2.wav"]


def test_linux(monkeypatch, tmp_path):
    cmds = fake_system(monkeypatch, "linux", """Pty Language       Age/Gender VoiceName          File
 2  en-gb           --/M      English_(Great_Britain) gmw/en
 2  en-us           --/M      English_(America)  gmw/en-US
""")
    v = speech.list_voices()
    assert [(x.id, x.label) for x in v] == [("en-us", "English (America)"),
                                            ("en-gb", "English (Great Britain)")]
    out = speech.render("en-gb", {"1": "One", "2": "Two"}, tmp_path)
    assert set(out) == {"1", "2"} and cmds[-1][:3] == ["espeak-ng", "-v", "en-gb"]
    n = len(cmds)
    speech.render("en-gb", {"1": "One", "2": "Two"}, tmp_path)
    assert len(cmds) == n                                                 # kept
    speech.render("en-gb", {"1": "One", "2": "Two"}, tmp_path, fresh=True)
    assert len(cmds) == n + 2


def test_nothing_installed(monkeypatch, tmp_path):
    monkeypatch.setattr(speech.sys, "platform", "linux")
    monkeypatch.setattr(speech.shutil, "which", lambda n: None)
    assert speech.list_voices() == [] and speech.render("", {"1": "One"}, tmp_path) == {}


def test_choice_is_saved(monkeypatch, tmp_path):
    monkeypatch.setattr(speech.prefs, "user_dir", lambda kind: tmp_path / kind)
    assert speech.load_choice() == {}
    speech.save_choice("Daniel", 120)
    assert speech.load_choice() == {"voice_name": "Daniel", "earlier_ms": 120}
    for bad in ("", "[]", '{"voice_name": "x"}', '{"voice_name": "x", "earlier_ms": "y"}'):
        (tmp_path / "settings" / "voice.json").write_text(bad)
        assert speech.load_choice() == {}


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS voices")
def test_real_mac_voices(tmp_path):
    v = speech.list_voices()
    ids = [x.id for x in v]
    base = [speech.base_name(i) for i in ids]
    assert "Daniel" in base and len(ids) == len(set(ids))
    assert base.index("Daniel") < base.index("Zarvox")                    # joke voices last
    name = next((i for i in ids if "(" in i), "Daniel")                   # a name with brackets
    out = speech.render(name, {"3": "Three", "ignition": "Ignition!"}, tmp_path)
    assert set(out) == {"3", "ignition"}
    assert 0 < speech.lead_s(out["3"]) < 0.25
