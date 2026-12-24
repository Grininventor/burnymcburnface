"""Radio link protocol shared by the stand node and the ground station.

Wire format (works over any byte stream: serial radio, UDP, TCP):

    COBS( type:u8 | seq:u16 | body... | crc16:u16 ) 0x00

* COBS framing means 0x00 only ever appears as a frame delimiter, so the
  receiver can resynchronise after any corruption or dropped bytes.
* CRC16-CCITT rejects corrupted frames (radios do lose/flip bytes).
* Control messages (commands, acks, status) carry a small JSON body.
* Telemetry and file chunks carry compact binary bodies.
"""
from __future__ import annotations

import json
import struct
from dataclasses import dataclass
from enum import IntEnum

import numpy as np

NO_DAQ = "DAQ not connected"       # daq_err in the status while the DAQ is unplugged


class Msg(IntEnum):
    HEARTBEAT = 1    # station -> stand   json {} or {"hold": arm key, or 0} (SHIFT)
    STATUS = 2       # stand -> station   json {...}
    CMD = 3          # station -> stand   json {"id":..,"cmd":..,...}
    ACK = 4          # stand -> station   json {"id":..,"ok":..,"msg":..,...}
    TELEM = 5        # stand -> station   binary samples (decimated)
    FILE_CHUNK = 6   # stand -> station   binary file piece
    EVENT = 7        # stand -> station   json {"event":..,...} (log line)
    UPDATE = 8       # station -> stand   binary piece of a new program, as FILE_CHUNK


# ---------------------------------------------------------------- CRC / COBS

def crc16_ccitt(data: bytes, crc: int = 0xFFFF) -> int:
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


def cobs_encode(data: bytes) -> bytes:
    out = bytearray()
    idx = 0
    n = len(data)
    while True:
        block_end = idx
        while block_end < n and block_end - idx < 254 and data[block_end] != 0:
            block_end += 1
        code = block_end - idx + 1
        out.append(code)
        out += data[idx:block_end]
        idx = block_end
        if idx >= n:
            break
        if code == 0xFF:          # full block, no zero consumed
            continue
        idx += 1                  # skip the zero byte
        if idx == n:              # data ended with a zero
            out.append(1)
            break
    return bytes(out)


def cobs_decode(data: bytes) -> bytes:
    out = bytearray()
    idx = 0
    n = len(data)
    while idx < n:
        code = data[idx]
        if code == 0:
            raise ValueError("zero byte inside COBS frame")
        idx += 1
        end = idx + code - 1
        if end > n:
            raise ValueError("truncated COBS frame")
        out += data[idx:end]
        idx = end
        if code != 0xFF and idx < n:
            out.append(0)
    return bytes(out)


# ---------------------------------------------------------------- frames

@dataclass
class Frame:
    type: int
    seq: int
    body: bytes

    def json(self) -> dict:
        return json.loads(self.body.decode()) if self.body else {}


def encode_frame(mtype: int, seq: int, body: bytes = b"") -> bytes:
    raw = struct.pack("<BH", int(mtype), seq & 0xFFFF) + body
    raw += struct.pack("<H", crc16_ccitt(raw))
    # leading delimiter flushes any line noise received before this frame
    return b"\x00" + cobs_encode(raw) + b"\x00"


def encode_json(mtype: int, seq: int, obj: dict) -> bytes:
    return encode_frame(mtype, seq, json.dumps(obj, separators=(",", ":")).encode())


class FrameDecoder:
    """Feed arbitrary byte chunks, get complete valid frames back."""

    MAX_FRAME = 4096

    def __init__(self) -> None:
        self._buf = bytearray()
        self.bad_frames = 0
        self.good_frames = 0

    def feed(self, data: bytes) -> list[Frame]:
        frames: list[Frame] = []
        self._buf += data
        while True:
            try:
                end = self._buf.index(0)
            except ValueError:
                if len(self._buf) > self.MAX_FRAME:   # garbage, drop it
                    self._buf.clear()
                    self.bad_frames += 1
                break
            chunk = bytes(self._buf[:end])
            del self._buf[: end + 1]
            if not chunk:
                continue
            try:
                raw = cobs_decode(chunk)
            except ValueError:
                self.bad_frames += 1
                continue
            if len(raw) < 5:
                self.bad_frames += 1
                continue
            (crc,) = struct.unpack("<H", raw[-2:])
            if crc != crc16_ccitt(raw[:-2]):
                self.bad_frames += 1
                continue
            mtype, seq = struct.unpack("<BH", raw[:3])
            frames.append(Frame(mtype, seq, raw[3:-2]))
            self.good_frames += 1
        return frames


# ---------------------------------------------------------------- telemetry body
# t0:f64  dt:f32  n_samples:u16  n_ch:u8  data: float32[n_samples][n_ch]

_TEL_HDR = struct.Struct("<dfHB")


def pack_telem(t0: float, dt: float, samples: np.ndarray) -> bytes:
    samples = np.ascontiguousarray(samples, dtype="<f4")
    n, ch = samples.shape
    return _TEL_HDR.pack(t0, dt, n, ch) + samples.tobytes()


def unpack_telem(body: bytes) -> tuple[np.ndarray, np.ndarray]:
    t0, dt, n, ch = _TEL_HDR.unpack_from(body)
    data = np.frombuffer(body, dtype="<f4", offset=_TEL_HDR.size, count=n * ch)
    t = t0 + dt * np.arange(n)
    return t, data.reshape(n, ch)


# ---------------------------------------------------------------- file chunk body
# xfer_id:u16  index:u32  total_chunks:u32  data

_CHUNK_HDR = struct.Struct("<HII")


def pack_chunk(xfer_id: int, index: int, total: int, data: bytes) -> bytes:
    return _CHUNK_HDR.pack(xfer_id, index, total) + data


def unpack_chunk(body: bytes) -> tuple[int, int, int, bytes]:
    xfer_id, index, total = _CHUNK_HDR.unpack_from(body)
    return xfer_id, index, total, body[_CHUNK_HDR.size:]
