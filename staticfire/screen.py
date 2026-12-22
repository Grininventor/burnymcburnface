"""Status screen at the stand (made for an 800x480 HDMI display on the Pi).

    python -m staticfire.screen --config config.toml              # full screen
    python -m staticfire.screen --config config.toml --window     # in a window

A separate program from the stand on purpose: the stand sends its status to a
local UDP port and never waits for this, so a crashed or unplugged screen
can't disturb a test. It only displays; it sends nothing to the stand.

It is NOT a safety indicator. If the stand program stops, it says NO DATA
instead of keeping the last state, and the dots stop moving if it freezes.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sys
import time

from .config import load_config

W, H = 800, 480
STALE_S = 1.5            # no status for this long -> NO DATA
FPS = 5

WHITE, BLACK, GREY = (255, 255, 255), (0, 0, 0), (150, 160, 168)
OK, WARN, BAD, IDLE = (20, 110, 55), (176, 95, 0), (185, 30, 30), (55, 65, 72)
STATE_COLORS = {"SAFE": OK, "ARMED": WARN, "COUNTDOWN": BAD, "FIRING": BAD,
                "POSTFIRE": (110, 50, 140), "WAITING": WARN}


def view(st: dict | None, chans: list[dict]) -> dict:
    """What to show for a status message (None = nothing recent). No drawing here."""
    if st is None:
        return {"title": "NO DATA", "color": IDLE, "sub": "The stand program is not running",
                "tiles": [], "values": [], "temps": []}
    state, ext = st["state"], st.get("mode") == "external"
    title, color = state, STATE_COLORS.get(state, IDLE)
    sub = {"SAFE": "Remove the arm key before approaching",
           "FIRING": "Stay clear", "POSTFIRE": "Stay clear: recording after ignition"}.get(state, "")
    if state == "SAFE" and ext:
        sub = "Recording only: the firing system is separate"
    if state == "COUNTDOWN":
        title, sub = f"T-{st.get('countdown', 0):.0f}", "Stay clear"
    elif state == "ARMED":
        sub = f"Stay clear. Auto-disarm in {st.get('arm_left', 0)} s"
    elif state == "WAITING":
        sub = f"Stay clear: waiting for ignition, {st.get('wait_left', 0)} s left"
    if st.get("ign") and state != "FIRING":        # should never happen
        title, color, sub = "FIRE LINE ON", BAD, "Stay clear"
    if st.get("sim"):
        sub = "SIMULATOR   " + sub

    cont = st.get("cont")
    tiles = [("STATION", "LINK OK", OK) if st.get("link") else ("STATION", "NO LINK", WARN),
             ("SENSORS", "ERROR", BAD) if st.get("daq_err") else ("SENSORS", "OK", OK),
             ("IGNITER", "not checked", IDLE) if cont is None else
             ("IGNITER", "CONNECTED", OK) if cont else ("IGNITER", "OPEN", WARN),
             ("RECORDING", f"{st.get('rec_s', 0):.0f} s", BAD) if st.get("rec")
             else ("RECORDING", "off", IDLE)]
    if st.get("daq_err"):
        sub = str(st["daq_err"])
        if state == "SAFE":         # may be the fire line that failed: never show green
            title, color = "FAULT", BAD
    values, temps = [], []
    for c, x in zip(chans, st.get("vals", [])):
        if c.get("plot", True):
            is_temp = c.get("unit", "").lower() in ("degc", "°c")
            (temps if is_temp else values).append(
                (c["name"], f"{x:.0f}" if is_temp else f"{x:.1f}", c.get("unit", "")))
    return {"title": title, "color": color, "sub": sub, "tiles": tiles,
            "values": values[:4], "temps": temps[:8]}


def ip_address() -> str:
    """This computer's address on the network (no packet is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
    except OSError:
        return "no network"


def disk_text(folder: str) -> tuple[str, bool]:
    p = os.path.abspath(folder)
    while not os.path.exists(p):
        p = os.path.dirname(p)
    free = shutil.disk_usage(p).free / 1e9
    return f"{free:.1f} GB free", free < 1.0


class Screen:
    def __init__(self, pg):
        self.pg = pg
        self.fonts: dict = {}
        self.img = pg.Surface((W, H))

    def text(self, s, size, color, center=None, left=None, right=None, max_w=None):
        """Draws one line, shrunk until it fits max_w."""
        while True:
            f = self.fonts.get(size)
            if f is None:
                f = self.fonts[size] = self.pg.font.Font(None, size)
            if not max_w or f.size(s)[0] <= max_w or size <= 18:
                break
            size -= 4
        if max_w and f.size(s)[0] > max_w:      # still too long: cut it
            while s and f.size(s + "...")[0] > max_w:
                s = s[:-1]
            s += "..."
        im = f.render(s, True, color)
        r = im.get_rect()
        if center:
            r.center = center
        elif left:
            r.midleft = left
        else:
            r.midright = right
        self.img.blit(im, r)

    def row(self, vals, y_name, y_val, size):
        n = max(1, len(vals))
        for i, (name, val, unit) in enumerate(vals):
            cx = int((i + 0.5) * W / n)
            self.text(f"{name} [{unit}]", 26 if size < 90 else 32, GREY, center=(cx, y_name),
                      max_w=W // n - 8)
            self.text(val, size, WHITE, center=(cx, y_val), max_w=W // n - 16)

    def draw(self, v: dict, beat: int, footer: str, low_disk: bool):
        pg, img = self.pg, self.img
        img.fill(BLACK)
        pg.draw.rect(img, v["color"], (0, 0, W, 210))
        self.text(v["title"], 190, WHITE, center=(W // 2, 88), max_w=W - 40)
        self.text(v["sub"], 40, WHITE, center=(W // 2, 180), max_w=W - 30)
        for i, (name, val, col) in enumerate(v["tiles"]):
            x = 8 + i * 198
            pg.draw.rect(img, col, (x, 220, 190, 92), border_radius=8)
            self.text(name, 28, WHITE, center=(x + 95, 242))
            self.text(val, 44, WHITE, center=(x + 95, 284), max_w=178)
        if v["values"] and v["temps"]:
            self.row(v["values"], 328, 362, 58)
            self.row(v["temps"], 394, 424, 46)
        else:
            self.row(v["values"] or v["temps"], 336, 390, 96)
        self.text(footer, 28, BAD if low_disk else GREY, left=(12, 460), max_w=640)
        for i in range(4):                      # moving dots: the screen is alive
            pg.draw.circle(img, WHITE if i == beat % 4 else IDLE, (700 + i * 26, 460), 9)


def receive(sock) -> dict | None:
    """The newest waiting status message, or None."""
    out = None
    while True:
        try:
            out = json.loads(sock.recv(65535))
        except (BlockingIOError, ConnectionResetError):
            return out
        except ValueError:
            pass


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Stand status screen (display only)")
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--window", action="store_true", help="window instead of full screen")
    a = ap.parse_args(argv)
    cfg = load_config(a.config)
    import pygame as pg

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", int(cfg["screen"]["port"])))
    sock.setblocking(False)
    pg.display.init()
    pg.font.init()
    win = pg.display.set_mode((W, H), 0 if a.window else pg.FULLSCREEN)
    pg.display.set_caption("Static fire stand")
    pg.mouse.set_visible(a.window)
    scr, clock = Screen(pg), pg.time.Clock()
    st, last, beat, footer, low, next_slow = None, 0.0, 0, "", False, 0.0
    while True:
        for ev in pg.event.get():
            if ev.type == pg.QUIT or (ev.type == pg.KEYDOWN and ev.key == pg.K_ESCAPE):
                pg.quit()
                return
        now = time.monotonic()
        new = receive(sock)
        if new is not None:
            st, last = new, now
        elif now - last > STALE_S:
            st = None
        if now >= next_slow:
            disk, low = disk_text(cfg["recording"]["data_dir"])
            footer, next_slow = f"{ip_address()}    {disk}", now + 5
        beat += 1
        scr.draw(view(st, cfg["channels"]), beat,
                 time.strftime("%H:%M:%S    ") + footer, low)
        if win.get_size() == (W, H):
            win.blit(scr.img, (0, 0))
        else:
            win.blit(pg.transform.smoothscale(scr.img, win.get_size()), (0, 0))
        pg.display.flip()
        clock.tick(FPS)


if __name__ == "__main__":
    sys.exit(main())
