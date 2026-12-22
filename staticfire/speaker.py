"""The stand's buzzer on this computer's speaker, for trying the sounds without a
stand. It takes the place of the digital output (.set, .error, .close), so the real
BuzzerDriver decides when it sounds. Needs a running Qt event loop."""
from __future__ import annotations

import numpy as np
from PyQt6 import QtCore, QtMultimedia

TONE_HZ = 2800
BUFFER_S = 0.03       # sound waiting in the buffer = delay


class _Tone(QtCore.QIODevice):
    """Endless mono 16-bit sound: the tone while .on, else silence."""

    def __init__(self, rate: int, parent=None):
        super().__init__(parent)
        self.rate, self.on = rate, False
        self.n, self.gain = 0, 0.0

    def samples(self, count: int) -> np.ndarray:
        k = np.arange(self.n, self.n + count)
        self.n += count
        # 3 ms ramps, so it doesn't click
        step = 1000 / 3 / self.rate * np.arange(1, count + 1)
        g = np.minimum(1, self.gain + step) if self.on else np.maximum(0, self.gain - step)
        if count:
            self.gain = float(g[-1])
        w = 2 * np.pi * TONE_HZ / self.rate * k
        return (12000 * g * (np.sin(w) + np.sin(3 * w) / 3)).astype("<i2")

    def readData(self, maxlen: int) -> bytes:
        return self.samples(min(maxlen // 2, int(self.rate * BUFFER_S))).tobytes()

    def writeData(self, data) -> int:
        return -1

    def bytesAvailable(self) -> int:
        return self.rate * 2 + super().bytesAvailable()

    def isSequential(self) -> bool:
        return True


class SpeakerBuzzer(QtCore.QObject):
    def __init__(self, parent=None):
        super().__init__(parent)
        dev = QtMultimedia.QMediaDevices.defaultAudioOutput()
        if dev.isNull():
            raise RuntimeError("this computer has no sound output")
        f = QtMultimedia.QAudioFormat()
        f.setSampleRate(dev.preferredFormat().sampleRate())
        f.setChannelCount(1)
        f.setSampleFormat(QtMultimedia.QAudioFormat.SampleFormat.Int16)
        if not dev.isFormatSupported(f):
            raise RuntimeError(f"{dev.description()} can't play the buzzer sound")
        self.error, self.state = "", False
        self.enabled = True
        self.tone = _Tone(f.sampleRate(), self)
        self.tone.open(QtCore.QIODevice.OpenModeFlag.ReadOnly)
        self.sink = QtMultimedia.QAudioSink(dev, f, self)
        self.sink.setBufferSize(int(f.sampleRate() * BUFFER_S) * 2)
        self.sink.start(self.tone)

    def set(self, on: bool) -> None:          # called from the buzzer thread
        self.state = bool(on)
        self.tone.on = self.state and self.enabled

    def close(self) -> None:
        self.set(False)
