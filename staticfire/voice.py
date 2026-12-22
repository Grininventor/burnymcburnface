"""Spoken announcements for the ground station: armed, 10..1, ignition, abort.

The phrases are rendered once to sound files (see speech.py) and played as sound
effects, which start at once. If that isn't possible, Qt's text-to-speech is used.

The countdown itself runs on the stand. The station only knows the remaining
time from status packets, which arrive late by the radio latency, so the
caller keeps the EARLIEST T-0 estimate it has seen and starts each word a little
before the local clock crosses its second, so that its loud part falls on it.
"""
from __future__ import annotations

import logging
import threading
import time

from PyQt6 import QtCore, QtWidgets

from . import speech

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
    "link_lost": "Warning. Radio link lost.",
    "waiting": "Recording. Waiting for ignition.",
    "detected": "Ignition detected.",
    "stopped": "Recording stopped.",
}
PHRASES.update({str(n): NUMBERS[n].capitalize() for n in range(1, len(NUMBERS))})


class CountdownCaller:
    """Pure timing logic (no Qt, unit-tested): which words to say when."""

    LATE_S = 0.3        # a number heard more than this late sounds wrong; skip it

    def __init__(self, max_n: int = 10, lead=lambda word: 0.0):
        """lead(word): how long before its second a word must be started."""
        self.max_n = min(max_n, len(NUMBERS) - 1)
        self.lead = lead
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
            elif rem <= n + self.lead(str(n)):
                self.said.add(n)
                out.append(str(n))
        if rem <= self.lead("ignition") and "ignition" not in self.said:
            self.said.add("ignition")
            out.append("ignition")
        return out


class Voice(QtCore.QObject):
    """earlier_ms: extra correction for a slow sound output (Bluetooth: 150-250 ms)."""
    ready = QtCore.pyqtSignal(bool)              # False: this voice can't be rendered
    _rendered = QtCore.pyqtSignal(int, dict, dict)
    OUTPUT_S = 0.06          # usual delay of the sound system itself

    def __init__(self, voice_name: str = "", max_n: int = 10, parent=None,
                 earlier_ms: int = 0, keys=None):
        super().__init__(parent)
        self.enabled = True
        self.effects: dict = {}
        self.leads: dict[str, float] = {}
        self.earlier_ms = earlier_ms
        self.tts = None
        self.name = ""
        self.keys = keys or [k for k in PHRASES if not k.isdigit() or int(k) <= max_n]
        self._job = 0
        self._rendered.connect(self._load_effects)
        self.use(voice_name)

    def use(self, voice_name: str, fresh: bool = False) -> None:
        """Switch voice. The old one stays in use until the new one is ready."""
        self.name = voice_name
        self._job += 1

        def work(job=self._job):
            files = speech.render(voice_name, {k: PHRASES[k] for k in self.keys}, fresh=fresh)
            leads = {k: speech.lead_s(f) for k, f in files.items()}
            try:
                self._rendered.emit(job, files, leads)
            except RuntimeError:             # the window was closed meanwhile
                pass
        threading.Thread(target=work, daemon=True).start()

    def _load_effects(self, job: int, files: dict, leads: dict) -> None:
        if job != self._job:                 # another voice was chosen meanwhile
            return
        effects = {}
        try:
            from PyQt6.QtMultimedia import QSoundEffect
            for key, path in files.items():
                eff = QSoundEffect(self)
                eff.setSource(QtCore.QUrl.fromLocalFile(path))
                eff.setVolume(1.0)
                effects[key] = eff
        except Exception as e:
            log.warning("no sound playback: %s", e)
        for eff in self.effects.values():
            eff.deleteLater()
        self.effects, self.leads = effects, leads
        if len(effects) < len(self.keys):
            self._init_tts()
        log.info("voice %s ready (%d phrases)", self.name or "(default)", len(effects))
        self.ready.emit(len(effects) == len(self.keys))

    # -- fallback: Qt text-to-speech
    def _init_tts(self) -> None:
        try:
            from PyQt6.QtTextToSpeech import QTextToSpeech
            self.tts = self.tts or QTextToSpeech(self)
            for v in self.tts.availableVoices():
                if v.name() == self.name:
                    self.tts.setVoice(v)
        except Exception:
            self.tts = None

    def lead(self, key: str) -> float:
        """How long before the wanted moment speak(key) must be called."""
        return max(0.0, self.leads.get(key, 0.0) + self.OUTPUT_S + self.earlier_ms / 1000)

    def speak(self, key: str) -> None:
        if not self.enabled:
            return
        eff = self.effects.get(key)
        if eff is not None:
            eff.play()
        elif self.tts is not None:
            self.tts.say(PHRASES.get(key, key))


class VoiceDialog(QtWidgets.QDialog):
    """Choose a voice, listen to it, and line it up with a flashing countdown."""
    chosen = QtCore.pyqtSignal(str, int)
    _listed = QtCore.pyqtSignal(list, str)
    SAMPLE = ("3", "2", "1", "ignition", "complete")

    def __init__(self, voice_name: str, earlier_ms: int, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Voice")
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose)
        self.voice: Voice | None = None
        lay = QtWidgets.QVBoxLayout(self)
        form = QtWidgets.QFormLayout()
        lay.addLayout(form)
        self.box = QtWidgets.QComboBox()
        self.box.addItem("System default", "")
        if voice_name:
            self.box.addItem(voice_name, voice_name)
            self.box.setCurrentIndex(1)
        form.addRow("Voice", self.box)
        self.earlier = QtWidgets.QSpinBox()
        self.earlier.setRange(-500, 500)
        self.earlier.setSingleStep(10)
        self.earlier.setSuffix(" ms")
        self.earlier.setValue(earlier_ms)
        self.earlier.setToolTip("Raise it if the words come after the flash. "
                                "Bluetooth speakers often need 150 to 250 ms")
        form.addRow("Speak earlier by", self.earlier)
        self.big = QtWidgets.QLabel(" ")
        self.big.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.big.setStyleSheet("font-size:44px;font-weight:bold;color:#c0392b")
        lay.addWidget(self.big)
        self.note = QtWidgets.QLabel("Finding the voices on this computer…")
        self.note.setWordWrap(True)
        lay.addWidget(self.note)
        self.b_listen = QtWidgets.QPushButton("▶ Listen")
        self.b_listen.clicked.connect(self.listen)
        lay.addWidget(self.b_listen)
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Save
                                        | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.setMinimumWidth(420)
        self.caller: CountdownCaller | None = None
        self.t0 = 0.0
        self.timer = QtCore.QTimer(self, interval=10, timeout=self._tick)
        self.timer.setTimerType(QtCore.Qt.TimerType.PreciseTimer)
        self._listed.connect(self._fill)
        threading.Thread(target=self._find, daemon=True).start()

    def _find(self) -> None:
        try:
            found, err = speech.list_voices(), ""
        except Exception as e:
            found, err = [], str(e)
        try:
            self._listed.emit(found, err)
        except RuntimeError:                 # closed meanwhile
            pass

    def _fill(self, found: list, err: str) -> None:
        want = self.picked()
        self.box.clear()
        self.box.addItem("System default", "")
        fun = False
        for v in found:
            if v.novelty and not fun:
                self.box.insertSeparator(self.box.count())
                fun = True
            self.box.addItem(v.label if v.lang in v.label else f"{v.label}   {v.lang}", v.id)
        i = self.box.findData(want)
        if i < 0:                            # the same voice, listed under its other name
            same = [v.id for v in found if speech.base_name(v.id) == speech.base_name(want)]
            i = self.box.findData(same[0]) if len(same) == 1 else -1
        if i < 0:
            self.box.addItem(f"{want}   (not found)", want)
            i = self.box.count() - 1
        self.box.setCurrentIndex(i)
        self.note.setText(
            "Each word should fall together with the flashing number." if found else
            "No voices to choose from" + (f": {err}" if err else
                                          ". On Linux, install espeak-ng."))

    def picked(self) -> str:
        return self.box.currentData() or ""

    def listen(self) -> None:
        self.b_listen.setEnabled(False)
        self.b_listen.setText("Preparing…")
        if self.voice is None:
            self.voice = Voice(self.picked(), parent=self, keys=self.SAMPLE)
            self.voice.ready.connect(self._play)
        else:
            name = self.picked()
            self.voice.use(name, fresh=not name)

    def _play(self, ok: bool) -> None:
        self.b_listen.setText("▶ Listen")
        if not ok:
            self.b_listen.setEnabled(True)
            self.note.setText("This voice can't be prepared in advance. The station falls back "
                              "to the system's speech, which may lag the countdown.")
            return
        self.voice.earlier_ms = self.earlier.value()
        self.caller = CountdownCaller(3, self.voice.lead)
        self.t0 = time.monotonic() + 3.6
        self.caller.update(3.6, time.monotonic())
        self.timer.start()

    def _tick(self) -> None:
        now = time.monotonic()
        for word in self.caller.tick(now):
            self.voice.speak(word)
        rem = self.t0 - now
        n = int(-(-rem // 1)) if rem > 0 else 0          # number whose second has started
        text = " " if rem > 3 else str(n) if rem > 0 else "IGNITION"
        if text != self.big.text():
            self.big.setText(text)
        if rem < -1.5:
            self.timer.stop()
            self.voice.speak("complete")
            self.big.setText(" ")
            self.b_listen.setEnabled(True)

    def accept(self) -> None:
        self.chosen.emit(self.picked(), self.earlier.value())
        super().accept()

    def done(self, r: int) -> None:
        self.timer.stop()
        super().done(r)
