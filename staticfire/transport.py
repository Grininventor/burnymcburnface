"""Byte transports for the radio link.

* SerialTransport  - any transparent serial radio (RFD900x / SiK telemetry
                     radios, XBee in transparent mode, LoRa UART modules...).
* UdpTransport     - Wi-Fi / Ethernet bridges (Ubiquiti, long-range Wi-Fi),
                     and local testing with the simulator.

Both expose: write(bytes), read(timeout) -> bytes, close().
A token-bucket rate limiter keeps us from overrunning slow radios.
"""
from __future__ import annotations

import socket
import threading
import time


class RateLimiter:
    def __init__(self, bytes_per_s: float | None):
        self.rate = bytes_per_s
        self.tokens = bytes_per_s or 0.0
        self.last = time.monotonic()
        self.lock = threading.Lock()

    def wait(self, n: int) -> None:
        if not self.rate:
            return
        with self.lock:
            while True:
                now = time.monotonic()
                self.tokens = min(self.rate, self.tokens + (now - self.last) * self.rate)
                self.last = now
                if self.tokens >= n or self.tokens >= self.rate:
                    self.tokens -= n
                    return
                time.sleep((n - self.tokens) / self.rate)


class Transport:
    def __init__(self, max_bytes_per_s: float | None = None):
        self._wlock = threading.Lock()
        self._limiter = RateLimiter(max_bytes_per_s)

    def write(self, data: bytes) -> None:
        self._limiter.wait(len(data))
        with self._wlock:
            self._write(data)

    def _write(self, data: bytes) -> None:  # pragma: no cover
        raise NotImplementedError

    def read(self, timeout: float = 0.05) -> bytes:  # pragma: no cover
        raise NotImplementedError

    def close(self) -> None:
        pass


class SerialTransport(Transport):
    def __init__(self, port: str, baud: int = 57600, max_bytes_per_s: float | None = None,
                 rtscts: bool = False):
        import serial  # pyserial
        super().__init__(max_bytes_per_s)
        # rtscts: hardware flow control, so the radio can pause us when its
        # buffer is full (XBee: needs D7=1 (CTS) on the module and a USB adapter
        # that wires CTS/RTS through)
        self.ser = serial.Serial(port, baud, timeout=0.05, write_timeout=2, rtscts=rtscts)

    def _write(self, data: bytes) -> None:
        self.ser.write(data)

    def read(self, timeout: float = 0.05) -> bytes:
        self.ser.timeout = timeout
        first = self.ser.read(1)
        if not first:
            return b""
        return first + self.ser.read(self.ser.in_waiting)

    def close(self) -> None:
        self.ser.close()


class UdpTransport(Transport):
    """listen=True on the stand (replies to whoever last talked to it),
    listen=False on the station (sends to host:port)."""

    def __init__(self, host: str, port: int, listen: bool,
                 max_bytes_per_s: float | None = None):
        super().__init__(max_bytes_per_s)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.peer: tuple[str, int] | None = None
        if listen:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock.bind((host, port))
        else:
            self.peer = (host, port)
            self.sock.bind(("0.0.0.0", 0))

    def _write(self, data: bytes) -> None:
        if self.peer is None:
            return
        # keep datagrams small, like a radio would
        for i in range(0, len(data), 1200):
            try:
                self.sock.sendto(data[i:i + 1200], self.peer)
            except OSError:
                pass

    def read(self, timeout: float = 0.05) -> bytes:
        self.sock.settimeout(timeout)
        try:
            data, addr = self.sock.recvfrom(65535)
        except (socket.timeout, OSError):
            return b""
        self.peer = addr
        return data

    def close(self) -> None:
        self.sock.close()


def make_transport(cfg: dict, role: str) -> Transport:
    """role: 'stand' or 'station'."""
    kind = cfg.get("type", "serial")
    rate = cfg.get("max_bytes_per_s")
    if kind == "serial":
        port = cfg["stand_port"] if role == "stand" else cfg["station_port"]
        return SerialTransport(port, int(cfg.get("baud", 57600)), rate,
                               bool(cfg.get("rtscts", False)))
    if kind == "udp":
        if role == "stand":
            return UdpTransport(cfg.get("bind_host", "0.0.0.0"), int(cfg["port"]), True, rate)
        return UdpTransport(cfg["stand_host"], int(cfg["port"]), False, rate)
    raise ValueError(f"unknown radio type {kind!r}")
