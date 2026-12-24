"""Ground-station side of the link, independent of any GUI (testable headless).

Provides: heartbeats, reliable commands (retry + dedup on the stand), live
telemetry callbacks, a decimated live backup written to disk as it arrives,
and loss-tolerant file download with CRC check.
"""
from __future__ import annotations

import itertools
import json
import logging
import random
import threading
import time
import zlib
from collections import deque
from pathlib import Path
from typing import Callable

import numpy as np

from . import protocol as P
from .transport import make_transport
from .weather import FILE_RE, save_fire_file

log = logging.getLogger("station")


class CommandError(Exception):
    pass


class StationClient:
    HEARTBEAT_S = 0.25
    HOLD_S = 0.1              # while SHIFT is held

    def __init__(self, cfg: dict, transport=None):
        self.cfg = cfg
        self.chans = cfg["channels"]
        self.tx = transport or make_transport(cfg["radio"], "station")
        self.dec = P.FrameDecoder()
        self.seq = 0
        self._ids = itertools.count(random.randint(1, 1 << 20))
        self._acks: dict[int, dict] = {}
        self._ack_cv = threading.Condition()
        self.last_rx = 0.0
        self.status: dict = {}
        self.weather: dict = {}             # latest from the stand; {} = it has no sensors
        self.on_fired: list[Callable[[dict, Path], None]] = []
        self.weather_rx = 0.0
        self.weather_hist: deque = deque(maxlen=3600)      # (when, m/s, degrees), about 1 h
        self.last_fired: dict | None = None
        self._fired_done: set[tuple] = set()
        self._fired_seen: tuple = (None, 0.0)
        self._fired_lock = threading.Lock()
        self.arm_key: int | None = None
        self.hold = False
        self._hold_lock = threading.Lock()     # no "held" may follow "let go"
        self.running = False
        self.rx_bytes = 0
        self.telem_frames = 0
        self.telem_samples = 0
        self.lost_frames = 0
        self._rx_seq: int | None = None

        self.on_status: list[Callable[[dict], None]] = []
        self.on_telem: list[Callable[[np.ndarray, np.ndarray], None]] = []
        self.on_event: list[Callable[[dict], None]] = []

        self.data_dir = Path(cfg["station"]["data_dir"])
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._backup_f = None
        self._seen_eids: list = []          # events are sent 3 times; drop the copies
        self._backup_name = ""

        self._xfer_id = 0
        self._xfer_chunks: dict[int, bytes] = {}
        self._xfer_cv = threading.Condition()

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self.running = True
        threading.Thread(target=self._rx_loop, daemon=True, name="rx").start()
        threading.Thread(target=self._hb_loop, daemon=True, name="hb").start()

    def stop(self) -> None:
        self.running = False
        time.sleep(0.1)
        self._close_backup()
        self.tx.close()

    @property
    def link_ok(self) -> bool:
        return time.monotonic() - self.last_rx < self.cfg["safety"]["link_timeout_s"]

    @property
    def link_age(self) -> float:
        return time.monotonic() - self.last_rx if self.last_rx else float("inf")

    # ------------------------------------------------------------ tx
    def _send(self, mtype: int, obj: dict | None = None) -> None:
        self.seq = (self.seq + 1) & 0xFFFF
        frame = P.encode_json(mtype, self.seq, obj) if obj is not None \
            else P.encode_frame(mtype, self.seq)
        try:
            self.tx.write(frame)
        except Exception as e:
            log.error("radio write failed: %s", e)

    def send_raw(self, mtype: int, body: bytes) -> None:
        self.seq = (self.seq + 1) & 0xFFFF
        self.tx.write(P.encode_frame(mtype, self.seq, body))

    def _hb_loop(self) -> None:
        while self.running:
            self._beat()
            t = time.monotonic()
            while self.running and time.monotonic() - t < (
                    self.HOLD_S if self.hold else self.HEARTBEAT_S):
                time.sleep(0.02)

    def _beat(self) -> None:
        with self._hold_lock:
            key = self.arm_key
            self._send(P.Msg.HEARTBEAT, {"hold": key} if self.hold and key else None)

    def set_hold(self, on: bool) -> None:
        """SHIFT is held, or was let go: the stand needs to know at once."""
        with self._hold_lock:
            was, self.hold = self.hold, on
            if was and not on:
                for _ in range(3):           # a packet may get lost
                    self._send(P.Msg.HEARTBEAT, {"hold": 0})
        if on:
            self._beat()

    def command(self, cmd: str, timeout: float = 4.0, retry_s: float = 0.6, **kw) -> dict:
        """Send a command and wait for its ACK, retrying over a lossy link.
        Raises CommandError if the stand refuses or never answers."""
        cid = next(self._ids)
        msg = {"id": cid, "cmd": cmd, **kw}
        deadline = time.monotonic() + timeout
        with self._ack_cv:
            while True:
                self._send(P.Msg.CMD, msg)
                end = min(deadline, time.monotonic() + retry_s)
                while cid not in self._acks and time.monotonic() < end:
                    self._ack_cv.wait(end - time.monotonic())
                if cid in self._acks:
                    ack = self._acks.pop(cid)
                    break
                if time.monotonic() >= deadline:
                    raise CommandError(f"{cmd}: no answer from stand (link?)")
        if not ack.get("ok"):
            raise CommandError(f"{cmd}: {ack.get('msg')}")
        return ack

    # convenience wrappers
    def arm(self, meta: dict, post_burn_s: float | None = None, record: bool = True) -> dict:
        """record=False: ignition only, the stand saves nothing."""
        extra = {} if post_burn_s is None else {"post_burn_s": post_burn_s}
        if not record:
            extra["record"] = False
        ack = self.command("arm", meta=meta, **extra)
        self.arm_key = ack["key"]
        return ack

    def fire(self, countdown_s: float | None = None, mode: str | None = None) -> dict:
        """mode "hold": the countdown aborts when set_hold(False) is called, "free": it
        doesn't. Both need set_hold(True) first."""
        if self.arm_key is None:
            raise CommandError("not armed from this station")
        extra = {} if countdown_s is None else {"countdown": countdown_s}
        if mode:
            extra["mode"] = mode
        ack = self.command("fire", key=self.arm_key, **extra)
        if mode == "hold" and ack.get("mode") != "hold":
            self.abort()
            raise CommandError("aborted: the program on the stand computer is too old for "
                               "\"Hold SHIFT\". Update it, or use \"Hands free\"")
        return ack

    def abort(self) -> dict:
        """Abort is sent several times without waiting, then confirmed."""
        self.arm_key = None
        for _ in range(3):
            self._send(P.Msg.CMD, {"id": next(self._ids), "cmd": "abort"})
        return self.command("abort", timeout=3.0, retry_s=0.3)

    # ------------------------------------------------------------ rx
    def _rx_loop(self) -> None:
        while self.running:
            try:
                data = self.tx.read(0.05)
            except Exception as e:
                log.error("radio read failed: %s", e)
                time.sleep(0.5)
                continue
            if not data:
                continue
            self.rx_bytes += len(data)
            for fr in self.dec.feed(data):
                self.last_rx = time.monotonic()
                self._count_lost(fr.seq)
                try:
                    self._handle(fr)
                except Exception:
                    log.exception("bad frame type %s", fr.type)

    def _count_lost(self, seq: int) -> None:
        """The stand numbers its packets; a jump means some didn't arrive."""
        last = self._rx_seq
        ahead = 1 if last is None else (seq - last) & 0xFFFF
        if ahead > 0xFFF0:                   # overtaken on the way: it was counted as lost
            self.lost_frames = max(0, self.lost_frames - 1)
            return
        if 1 < ahead < 5000:                 # more: the stand was restarted
            self.lost_frames += ahead - 1
        self._rx_seq = seq

    def _handle(self, fr: P.Frame) -> None:
        if fr.type == P.Msg.ACK:
            ack = fr.json()
            with self._ack_cv:
                self._acks[ack.get("id")] = ack
                self._ack_cv.notify_all()
        elif fr.type == P.Msg.STATUS:
            self.status = fr.json()
            if "wx" in self.status:
                self.weather = self.status["wx"]
                self.weather_rx = time.monotonic()
                self.weather_hist.append((self.weather_rx,
                                          self.weather.get("wind_ms", float("nan")),
                                          self.weather.get("wind_deg", float("nan"))))
                self._fetch_fired(tuple(self.weather.get("fired", ())))
            if self.status.get("state") == "SAFE":
                self.arm_key = None
            self._update_backup(self.status.get("rec", ""))
            for cb in self.on_status:
                cb(self.status)
        elif fr.type == P.Msg.TELEM:
            t, d = P.unpack_telem(fr.body)
            if d.shape[1] != len(self.chans):      # its inputs were changed: the status says how
                return
            self.telem_frames += 1
            self.telem_samples += len(t)
            self._write_backup(t, d)
            for cb in self.on_telem:
                cb(t, d)
        elif fr.type == P.Msg.EVENT:
            ev = fr.json()
            eid = ev.pop("eid", None)
            if eid is not None:
                if eid in self._seen_eids:
                    return
                self._seen_eids.append(eid)
                del self._seen_eids[:-500]
            if self._backup_f:
                self._backup_f.write(f"#event={json.dumps(ev)}\n")
            if ev.get("event") == "fired":
                self._save_fired(ev)
                return
            for cb in self.on_event:
                cb(ev)
        elif fr.type == P.Msg.FILE_CHUNK:
            xid, idx, total, data = P.unpack_chunk(fr.body)
            with self._xfer_cv:
                if xid == self._xfer_id:
                    self._xfer_chunks[idx] = data
                    self._xfer_cv.notify_all()

    # ------------------------------------------------------------ weather at the firing
    def _save_fired(self, d: dict) -> None:
        key = (d.get("file"), d.get("utc"))
        with self._fired_lock:                # its event and our question may both bring it
            if key in self._fired_done:
                return
            path = save_fire_file(self.data_dir, d)
            self._fired_done.add(key)
            self.last_fired = d
        for cb in self.on_fired:
            cb(d, path)

    def _fetch_fired(self, key: tuple) -> None:
        """The stand says what it saved last. Ask for it if its event never arrived."""
        now = time.monotonic()
        if not key or key in self._fired_done:
            return
        if key != self._fired_seen[0]:
            self._fired_seen = (key, now + 2.5)            # give the event time to arrive
            if key[0] not in {k[0] for k in self._fired_done} and FILE_RE.fullmatch(key[0]) \
                    and (self.data_dir / key[0]).exists():
                self._fired_done.add(key)                  # from before a restart
            return
        if now < self._fired_seen[1]:
            return
        self._fired_seen = (key, now + 5)

        def ask():
            try:
                d = self.command("fired").get("fired")
                if d:
                    self._save_fired(d)
            except Exception as e:
                log.warning("weather of the last firing: %s", e)
        threading.Thread(target=ask, daemon=True).start()

    # ------------------------------------------------------------ live backup
    def _update_backup(self, rec_name: str) -> None:
        if rec_name and rec_name != self._backup_name:
            self._close_backup()
            p = self.data_dir / f"{rec_name}_live.csv"
            self._backup_f = open(p, "a", buffering=1, encoding="utf-8")
            if p.stat().st_size == 0:
                self._backup_f.write(f"#meta={json.dumps({'source': 'radio live backup'})}\n")
                cols = ["t [s]"] + [f"{c['name']} [{c.get('unit', '')}]" for c in self.chans]
                self._backup_f.write(",".join(cols) + "\n")
            self._backup_name = rec_name
            log.info("live backup -> %s", p)
        elif not rec_name and self._backup_f:
            self._close_backup()

    def _write_backup(self, t: np.ndarray, d: np.ndarray) -> None:
        f = self._backup_f
        if f is None:
            return
        lines = [f"{ti:.4f}," + ",".join(f"{v:.5g}" for v in row) for ti, row in zip(t, d)]
        f.write("\n".join(lines) + "\n")

    def _close_backup(self) -> None:
        if self._backup_f:
            self._backup_f.close()
        self._backup_f = None
        self._backup_name = ""

    # ------------------------------------------------------------ download
    def list_runs(self) -> list[dict]:
        return self.command("list_runs")["runs"]

    def download(self, name: str, progress: Callable[[int, int], None] | None = None,
                 window: int = 32, max_rounds: int = 2000) -> Path:
        info = self.command("file_info", name=name)
        total, size, cs = info["chunks"], info["size"], info["chunk_size"]
        rate = self.cfg["radio"].get("max_bytes_per_s") or 1e9
        with self._xfer_cv:
            self._xfer_id = random.randint(1, 0xFFFF)
            self._xfer_chunks = {}
            xid = self._xfer_id
        rounds = 0
        while True:
            with self._xfer_cv:
                missing = [i for i in range(total) if i not in self._xfer_chunks]
            if progress:
                progress(total - len(missing), total)
            if not missing:
                break
            rounds += 1
            if rounds > max_rounds:
                raise CommandError("download failed: too many retries")
            batch = missing[:window]
            self.command("get_chunks", name=name, xfer=xid, idx=batch)
            wait = 1.0 + len(batch) * (cs + 20) / rate * 1.5
            end = time.monotonic() + wait
            with self._xfer_cv:
                while time.monotonic() < end and any(i not in self._xfer_chunks for i in batch):
                    self._xfer_cv.wait(min(0.1, end - time.monotonic()))
        data = b"".join(self._xfer_chunks[i] for i in range(total))
        if len(data) != size or zlib.crc32(data) != info["crc32"]:
            raise CommandError("download corrupted (CRC mismatch)")
        out = self.data_dir / info["name"]
        out.write_bytes(data)
        return out
