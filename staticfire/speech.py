"""Speech to sound files with what each system already has: `say` (macOS), the
System.Speech voices through PowerShell (Windows), espeak-ng (Linux). No Qt here.

Rendering in advance lets the countdown play each word at once, and lets us measure
where the loud part of each word is, so it can be lined up with the second.
"""
from __future__ import annotations

import base64
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import wave
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import prefs

log = logging.getLogger("voice")

NOVELTY = {"Albert", "Bad News", "Bahh", "Bells", "Boing", "Bubbles", "Cellos", "Fred",
           "Good News", "Jester", "Junior", "Kathy", "Organ", "Ralph", "Superstar",
           "Trinoids", "Whisper", "Wobble", "Zarvox"}


@dataclass(frozen=True)
class VoiceInfo:
    id: str              # goes in voice_name
    label: str
    lang: str            # "en-US"

    @property
    def novelty(self) -> bool:
        return base_name(self.id) in NOVELTY


def base_name(voice: str) -> str:
    """macOS lists the same voice as "Daniel" or "Daniel (English (UK))"."""
    return voice.partition(" (")[0]


# ------------------------------------------------------------ saved choice

def load_choice() -> dict:
    """{"voice_name", "earlier_ms"} chosen in the station on this computer, or {}."""
    d = prefs.load("voice")
    try:
        return {"voice_name": str(d["voice_name"]),
                "earlier_ms": max(-500, min(500, int(d["earlier_ms"])))}
    except (ValueError, KeyError, TypeError):
        return {}


def save_choice(voice_name: str, earlier_ms: int) -> None:
    prefs.save("voice", {"voice_name": voice_name, "earlier_ms": int(earlier_ms)})


# ------------------------------------------------------------ the three systems

def _run(cmd: list[str], timeout: float = 30) -> str:
    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
    r = subprocess.run(cmd, check=True, capture_output=True, timeout=timeout, **flags)
    return r.stdout.decode("utf-8", "replace")


def _powershell(script: str, timeout: float = 60) -> str:
    script = ("$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; "
              "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
              "Add-Type -AssemblyName System.Speech; "
              "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer; ") + script
    code = base64.b64encode(script.encode("utf-16-le")).decode()
    return _run(["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", code], timeout)


def _ps_quote(s: str) -> str:
    """PowerShell also takes the curly quotes as string delimiters."""
    return "'" + re.sub("(['\u2018\u2019\u201a\u201b])", r"\1\1", s) + "'"


def _espeak() -> str | None:
    return shutil.which("espeak-ng") or shutil.which("espeak")


def available() -> bool:
    if sys.platform == "darwin":
        return shutil.which("say") is not None
    if sys.platform == "win32":
        return shutil.which("powershell") is not None
    return _espeak() is not None


def list_voices() -> list[VoiceInfo]:
    """The English voices (the phrases are English), ordinary ones first."""
    out: dict[str, VoiceInfo] = {}
    if not available():
        return []
    if sys.platform == "darwin":
        for line in _run(["say", "-v", "?"]).splitlines():
            m = re.match(r"(.+?)\s+([a-z]{2,3}[_-]\w+)\s+#", line)
            if m:
                out.setdefault(m[1], VoiceInfo(m[1], m[1], m[2].replace("_", "-")))
    elif sys.platform == "win32":
        for line in _powershell("$s.GetInstalledVoices() | ? {$_.Enabled} | % "
                                "{$_.VoiceInfo.Name + '|' + $_.VoiceInfo.Culture.Name}"
                                ).splitlines():
            name, _, lang = line.strip().rpartition("|")
            if name:
                out.setdefault(name, VoiceInfo(name, name, lang))
    else:
        for line in _run([_espeak(), "--voices=en"]).splitlines()[1:]:
            f = line.split()
            if len(f) >= 4:
                out.setdefault(f[1], VoiceInfo(f[1], f[3].replace("_", " "), f[1]))
    return sorted((v for v in out.values() if v.lang.lower().startswith("en")),
                  key=lambda v: (v.novelty, v.label))


def render(voice: str, phrases: dict[str, str], cache: Path | None = None,
           fresh: bool = False) -> dict[str, str]:
    """{key: wav file}. Files are kept, so the next start is instant. fresh: render again
    (the system's default voice may have been changed)."""
    folder = re.sub(r"[^\w-]+", "_", voice) or "default"
    out = (cache or prefs.user_dir("cache") / "voice") / folder
    out.mkdir(parents=True, exist_ok=True)
    files = {k: out / f"{k}.wav" for k in phrases}

    def ok(p: Path) -> bool:
        return p.exists() and p.stat().st_size > 1000
    todo = {k: phrases[k] for k, p in files.items() if fresh or not ok(p)}
    tag = f"{os.getpid()}-{threading.get_ident()}.tmp.wav"     # two may run at once

    def tmp(k: str) -> Path:
        return out / f"{k}-{tag}"

    def one(k: str) -> None:
        try:
            if sys.platform == "darwin":
                _run(["say", *(["-v", voice] if voice else []), "-o", str(tmp(k)),
                      "--data-format=LEI16@22050", todo[k]])
            else:
                _run([_espeak(), "-v", voice or "en", "-w", str(tmp(k)), todo[k]])
        except Exception as e:
            log.warning("could not render %r: %s", todo[k], e)
    if todo and available():
        if sys.platform == "win32":          # one PowerShell for all: it starts slowly
            items = "; ".join(f"{_ps_quote(k)}={_ps_quote(t)}" for k, t in todo.items())
            try:
                _powershell(
                    (f"$s.SelectVoice({_ps_quote(voice)}); " if voice else "")
                    + "$f=New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(22050,"
                    "[System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,"
                    "[System.Speech.AudioFormat.AudioChannel]::Mono); "
                    f"$d={_ps_quote(str(out))}; $p=@{{{items}}}; "
                    "foreach($k in $p.Keys){$s.SetOutputToWaveFile("
                    f"[IO.Path]::Combine($d,$k+'-{tag}'),$f); $s.Speak($p[$k])}}; "
                    "$s.SetOutputToNull(); $s.Dispose()")
            except Exception as e:
                log.warning("could not render the voice %r: %s", voice, e)
        else:
            with ThreadPoolExecutor(8) as ex:
                list(ex.map(one, todo))
        for k in todo:
            if ok(tmp(k)):
                tmp(k).replace(files[k])
    return {k: str(p) for k, p in files.items() if ok(p)}


def lead_s(path: str) -> float:
    """Seconds from the start of a clip to where the word is loud: that is the moment
    you hear as its beat, not the soft "f" of "five"."""
    try:
        with wave.open(path) as w:
            if w.getsampwidth() != 2:
                return 0.0
            rate = w.getframerate()
            x = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(float)
            x = x[::w.getnchannels()]
    except (OSError, EOFError, wave.Error):
        return 0.0
    k = max(1, int(0.01 * rate))
    if x.size < k or not x.any():
        return 0.0
    loud = np.sqrt(np.convolve(x ** 2, np.ones(k) / k, "same"))
    return min(0.25, float(np.argmax(loud > 0.5 * loud.max())) / rate)
