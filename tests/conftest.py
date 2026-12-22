"""The tests run silently: nothing is spoken or played on the computer's speaker."""
import pytest


@pytest.fixture(autouse=True)
def silent(monkeypatch):
    try:
        from staticfire import voice
    except ImportError:                      # no PyQt6: the stand's tests still run
        return
    # without rendered files the voice would fall back to the system's text-to-speech
    monkeypatch.setattr(voice.Voice, "_init_tts", lambda self: None)
    # and nothing is asked from the internet
    from staticfire import sitemap
    monkeypatch.setattr(sitemap, "_maps", None)
    monkeypatch.setattr(sitemap.Maps, "_start", lambda self, url, done: done(None, "no internet"))
    # and no receiver that happens to be plugged in is opened
    from staticfire import altus
    monkeypatch.setattr(altus, "find_receiver", lambda: "")
    monkeypatch.setattr(voice.Voice, "speak", lambda self, key: None)
