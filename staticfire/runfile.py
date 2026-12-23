"""Run files: crash-safe recording on the stand, compact .npz for transfer
and analysis, CSV export."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import numpy as np

from .hardware import volts_to_eng


def save_run(path: Path, t: np.ndarray, volts: np.ndarray, chans: list[dict],
             meta: dict, events: list[dict]) -> Path:
    path = Path(path)
    tmp = path.with_suffix(".tmp.npz")
    np.savez_compressed(
        tmp, t=t.astype("f8"), volts=volts.astype("f4"),
        channels=json.dumps(chans), meta=json.dumps(meta), events=json.dumps(events))
    tmp.replace(path)
    return path


def update_meta(path: str | Path, meta: dict) -> dict:
    """Store corrected test data (motor / grain / nozzle) in a .npz run,
    keeping the data untouched. Returns the new metadata."""
    path = Path(path)
    if path.suffix != ".npz":
        raise ValueError("test data can only be saved into .npz runs")
    with np.load(path, allow_pickle=False) as z:
        t, volts = z["t"], z["volts"]
        chans, events = json.loads(str(z["channels"])), json.loads(str(z["events"]))
        old = json.loads(str(z["meta"]))
    new = dict(old, **meta)
    save_run(path, t, volts, chans, new, events)      # atomic (temp file + rename)
    return new


def load_run(path: str | Path) -> dict:
    path = Path(path)
    if path.suffix == ".csv":
        return _load_csv(path)
    with np.load(path, allow_pickle=False) as z:
        chans = json.loads(str(z["channels"]))
        run = {
            "t": z["t"].astype(float),
            "volts": z["volts"].astype(float),
            "channels": chans,
            "meta": json.loads(str(z["meta"])),
            "events": json.loads(str(z["events"])),
        }
    run["eng"] = volts_to_eng(run["volts"], chans) if run["volts"].size else run["volts"]
    run["path"] = str(path)
    return run


def _load_csv(path: Path) -> dict:
    """Load a CSV exported by export_csv (or the station's live backup)."""
    meta, events = {}, []
    header_lines = []
    cols: list[str] = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.startswith("#"):
                h = line[1:].strip()
                if h.startswith("event="):        # live-backup events, anywhere
                    events.append(json.loads(h[6:]))
                elif not cols:
                    header_lines.append(h)
            elif not cols:
                cols = line.strip().split(",")
    for h in header_lines:
        if h.startswith("meta="):
            meta = json.loads(h[5:])
        elif h.startswith("events="):
            events = json.loads(h[7:]) + events
    data = np.loadtxt(path, delimiter=",", comments="#",
                      skiprows=len(header_lines) + 1, ndmin=2)
    names, units = [], []
    for c in cols[1:]:
        if "[" in c:
            n, u = c.split("[", 1)
            names.append(n.strip()); units.append(u.rstrip("]").strip())
        else:
            names.append(c.strip()); units.append("")
    chans = [{"name": n, "unit": u, "scale": 1.0, "offset_v": 0.0, "tare": False}
             for n, u in zip(names, units)]
    return {"t": data[:, 0], "volts": data[:, 1:], "eng": data[:, 1:], "channels": chans,
            "meta": meta, "events": events, "path": str(path)}


def export_csv(run: dict, path: str | Path) -> Path:
    path = Path(path)
    cols = ["t [s]"] + [f"{c['name']} [{c.get('unit', '')}]" for c in run["channels"]]
    header = (f"meta={json.dumps(run['meta'])}\nevents={json.dumps(run['events'])}\n"
              + ",".join(cols))
    np.savetxt(path, np.column_stack([run["t"], run["eng"]]), delimiter=",",
               header=header, comments="#", fmt="%.6g", encoding="utf-8")
    # np.savetxt prefixes every header line with '#', including the column line;
    # rewrite so the column line is plain.
    text = path.read_text(encoding="utf-8").splitlines(keepends=True)
    for i, line in enumerate(text):
        if line.startswith("#t [s]") or line.startswith("# t [s]"):
            text[i] = line.lstrip("# ")
            break
    path.write_text("".join(text), encoding="utf-8")
    return path


class Recorder:
    """Appends raw samples to a .bin file as they arrive (survives a crash or
    a motor CATO taking out the stand laptop's power), then packs to .npz."""

    def __init__(self, data_dir: str | Path, chans: list[dict]):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.chans = chans
        self.lock = threading.Lock()
        self.active = False
        self.name = ""
        self._f = None
        self.meta: dict = {}
        self.events: list[dict] = []
        self.t_first: float | None = None
        self.n = 0

    def start(self, meta: dict) -> str:
        with self.lock:
            if self.active:
                return self.name
            self.name = time.strftime("run_%Y%m%d_%H%M%S")
            self.meta = dict(meta, start_wall=time.strftime("%Y-%m-%d %H:%M:%S"),
                             start_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                             utc_offset_min=round(time.localtime().tm_gmtoff / 60))
            self.events = []
            self.t_first = None
            self.n = 0
            (self.dir / f"{self.name}.json").write_text(
                json.dumps({"channels": self.chans, "meta": self.meta}))
            self._f = open(self.dir / f"{self.name}.bin", "ab")
            self.active = True
            return self.name

    def event(self, t: float, kind: str, **kw) -> None:
        with self.lock:
            if self.active:
                self.events.append({"t": t, "event": kind, **kw})

    def write(self, t0: float, dt: float, volts: np.ndarray) -> None:
        with self.lock:
            if not self.active:
                return
            t = t0 + dt * np.arange(volts.shape[0])
            rows = np.column_stack([t, volts]).astype("<f8")
            self._f.write(rows.tobytes())
            self._f.flush()
            if self.t_first is None:
                self.t_first = float(t[0])
            self.n += volts.shape[0]

    def stop(self, keep_from: float | None = None) -> str | None:
        """Ends the recording. keep_from (stand time): leave out what came before."""
        with self.lock:
            if not self.active:
                return None
            self.active = False
            self._f.close()
            name = self.name
            events = list(self.events)
            meta = dict(self.meta, stop_wall=time.strftime("%Y-%m-%d %H:%M:%S"),
                        stop_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        return pack_bin(self.dir, name, events, meta, keep_from)

    def recover_orphans(self) -> list[str]:
        """Pack any .bin left behind by a crash."""
        out = []
        for b in self.dir.glob("run_*.bin"):
            if self.active and b.stem == self.name:
                continue
            out.append(pack_bin(self.dir, b.stem, [{"t": 0, "event": "recovered"}], None))
        return out

    def list_runs(self) -> list[dict]:
        return [{"name": p.name, "size": p.stat().st_size}
                for p in sorted(self.dir.glob("run_*.npz")) if ".tmp" not in p.name]


def pack_bin(d: Path, name: str, events: list[dict], meta: dict | None,
             keep_from: float | None = None) -> str:
    side = json.loads((d / f"{name}.json").read_text())
    chans = side["channels"]
    if meta is None:
        meta = side["meta"]
    raw = np.fromfile(d / f"{name}.bin", dtype="<f8")
    ncol = len(chans) + 1
    raw = raw[: (raw.size // ncol) * ncol].reshape(-1, ncol)
    if keep_from is not None and raw.size:
        i = int(np.searchsorted(raw[:, 0], keep_from))
        if 0 < i < len(raw):          # earlier events (armed, ...) get negative times
            meta = dict(meta, trimmed_s=round(float(raw[i, 0] - raw[0, 0]), 3))
            raw = raw[i:]
    t0 = raw[0, 0] if raw.size else 0.0
    t = raw[:, 0] - t0
    for e in events:
        e["t"] = e["t"] - t0 if e["event"] != "recovered" else 0.0
    save_run(d / f"{name}.npz", t, raw[:, 1:], chans, meta, events)
    (d / f"{name}.bin").unlink()
    (d / f"{name}.json").unlink()
    return f"{name}.npz"
