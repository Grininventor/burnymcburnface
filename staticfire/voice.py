"""Spoken announcements for the ground station: armed, 10..1, ignition, abort.

On macOS the phrases are pre-rendered once with the built-in `say` command
and played as sound effects, which start instantly (important for a
countdown). Elsewhere Qt's text-to-speech is used, if the system has a voice.

The countdown itself runs on the stand. The station only knows the remaining
time from status packets, which arrive late by the radio latency, so the
caller keeps the EARLIEST T-0 estimate it has seen and speaks each number as
the local clock crosses it.
"""
from __future__ import annotations

import logging
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PyQt6 import QtCore

log = logging.getLogger("voice")

NUMBERS = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
           "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
           "seventeen", "eighteen", "nineteen", "twenty", "twenty one", "twenty two",
           "twenty three", "twenty four", "twenty five", "twenty six", "twenty seven",
           "twenty eight", "twenty nine", "thirty"]

PHRASES = {
    "armed": "Armed.",
    "disarmed": "Disarmed.",
    "countdown": "Countdown started.",
    "ignition": "Ignition!",
    "abort": "Abort. Abort.",
    "complete": "Test complete.",
    "burnout": "Burnout.",
    "resumed": "Burn resumed.",
    "link_lost": "Warning. Radio link lost.",
    "waiting": "Recording. Waiting for ignition.",
    "detected": "Ignition detected.",
    "stopped": "Recording stopped.",
}
PHRASES.update({str(n): NUMBERS[n].capitalize() for n in range(1, len(NUMBERS))})


class CountdownCaller:
    """Pure timing logic (no Qt, unit-tested): which words to say when."""

    LATE_S = 0.3        # a number heard more than this late sounds wrong; skip it

    def __init__(self, max_n: int = 10):
        self.max_n = min(max_n, len(NUMBERS) - 1)
        self.reset()

    def reset(self) -> None:
        self.t0: float | None = None
        self.said: set = set()

    def update(self, remaining: float, now: float) -> None:
        est = now + remaining
        # each report is late by the link latency, so the earliest estimate is best
        self.t0 = est if self.t0 is None else min(self.t0, est)

    def remaining(self, now: float) -> float | None:
        return None if self.t0 is None else self.t0 - now

    def tick(self, now: float) -> list[str]:
        if self.t0 is None:
            return []
        rem = self.t0 - now
        out = []
        for n in range(self.max_n, 0, -1):
            if n in self.said:
                continue
            if rem <= n - self.LATE_S:     # too late to say it on time: skip it
                self.said.add(n)
            elif rem <= n:
                self.said.add(n)
                out.append(str(n))
        if rem <= 0 and "ignition" not in self.said:
            self.said.add("ignition")
            out.append("ignition")
        return out


class Voice(QtCore.QObject):
    _rendered = QtCore.pyqtSignal(dict)

    def __init__(self, voice_name: str = "", max_n: int = 10, parent=None):
        super().__init__(parent)
        self.enabled = True
        self.effects: dict = {}
        self.tts = None
        self._rendered.connect(self._load_effects)
        keys = [k for k in PHRASES if not k.isdigit() or int(k) <= max_n]
        if sys.platform == "darwin" and shutil.which("say"):
            threading.Thread(target=self._render, args=(voice_name, keys), daemon=True).start()
        self._init_tts()

    # -- macOS: pre-render with `say` (about 1 s per phrase, so in parallel,
    #    and cached on disk so later launches are instant)
    def _render(self, voice_name: str, keys: list[str]) -> None:
        out = Path.home() / "Library" / "Caches" / "StaticFire" / "voice" / (voice_name or "default")
        out.mkdir(parents=True, exist_ok=True)

        def one(key: str) -> tuple[str, str | None]:
            f = out / f"{key}.wav"
            if f.exists() and f.stat().st_size > 1000:
                return key, str(f)
            tmp = f.with_suffix(".tmp.wav")
            cmd = ["say", "-o", str(tmp), "--data-format=LEI16@22050", PHRASES[key]]
            if voice_name:
                cmd[1:1] = ["-v", voice_name]
            try:
                subprocess.run(cmd, check=True, capture_output=True, timeout=30)
                tmp.replace(f)
                return key, str(f)
            except Exception as e:
                log.warning("could not render %r: %s", PHRASES[key], e)
                return key, None

        with ThreadPoolExecutor(8) as ex:
            files = {k: f for k, f in ex.map(one, keys) if f}
        self._rendered.emit(files)

    def _load_effects(self, files: dict) -> None:
        try:
            from PyQt6.QtMultimedia import QSoundEffect
        except Exception as e:
            log.warning("no sound playback: %s", e)
            return
        for key, path in files.items():
            eff = QSoundEffect(self)
            eff.setSource(QtCore.QUrl.fromLocalFile(path))
            eff.setVolume(1.0)
            self.effects[key] = eff
        log.info("voice ready (%d phrases)", len(self.effects))

    # -- elsewhere: Qt text-to-speech
    def _init_tts(self) -> None:
        try:
            from PyQt6.QtTextToSpeech import QTextToSpeech
            self.tts = QTextToSpeech(self)
        except Exception:
            self.tts = None

    def speak(self, key: str) -> None:
        if not self.enabled:
            return
        eff = self.effects.get(key)
        if eff is not None:
            eff.play()
        elif self.tts is not None:
            self.tts.say(PHRASES.get(key, key))
