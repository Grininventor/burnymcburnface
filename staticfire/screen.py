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
import math
import os
import shutil
import socket
import sys
import time

from . import weather
from .protocol import NO_DAQ
from .config import load_config
from .update import own_build

W, H = 800, 480
STALE_S = 1.5            # no status for this long -> NO DATA
FPS = 10

WHITE, BG, CARD, LINE = (255, 255, 255), (11, 18, 32), (20, 32, 58), (74, 92, 128)
GREY, ORANGE, AMBER = (170, 184, 208), (255, 106, 45), (255, 180, 84)
OK, WARN, BAD, IDLE = (20, 110, 55), (176, 95, 0), (185, 30, 30), (43, 57, 86)
STATE_COLORS = {"SAFE": OK, "ARMED": WARN, "COUNTDOWN": BAD, "FIRING": BAD,
                "POSTFIRE": (110, 50, 140), "WAITING": WARN}


def view(st: dict | None, chans: list[dict]) -> dict:
    """What to show for a status message (None = nothing recent). No drawing here."""
    if st is None:
        return {"title": "NO DATA", "color": IDLE, "sub": "The stand program is not running",
                "tiles": [], "values": [], "wx": None, "gps": ""}
    state, ext = st["state"], st.get("mode") == "external"
    title, color = state, STATE_COLORS.get(state, IDLE)
    sub = {"FIRING": "Stay clear", "POSTFIRE": "Stay clear: recording after ignition"}.get(state, "")
    if state == "SAFE" and ext:
        sub = "Recording only: the firing system is separate"
    if state == "COUNTDOWN":
        # rounded up, like the station's big number: it changes on the beeps
        title, sub = f"T-{math.ceil(st.get('countdown', 0))}", "Stay clear"
    elif state == "ARMED":
        sub = f"Stay clear. Auto-disarm in {st.get('arm_left', 0)} s"
    elif state == "WAITING":
        sub = f"Stay clear: waiting for ignition, {st.get('wait_left', 0)} s left"
    if st.get("ign") and state != "FIRING":        # should never happen
        title, color, sub = "FIRE LINE ON", BAD, "Stay clear"
    if st.get("sim"):
        sub = ("SIMULATOR   " + sub).strip()

    cont = st.get("cont")
    quiet = st.get("link_s")
    lost = "NO LINK" if quiet is None else f"LOST {quiet:.0f} s" if quiet < 600 else "LOST"
    tiles = [("RADIO LINK", "OK", OK) if st.get("link") else ("RADIO LINK", lost, WARN),
             ("CONTINUITY", "not checked", IDLE) if cont is None else
             ("CONTINUITY", "OK", OK) if cont else ("CONTINUITY", "OPEN", WARN),
             ("SENSORS", "NO DAQ" if st.get("daq_err") == NO_DAQ else "ERROR", BAD)
             if st.get("daq_err") else ("SENSORS", "OK", OK),
             ("RECORDING", f"{st.get('rec_s', 0):.0f} s", BAD) if st.get("rec")
             else ("RECORDING", "off", IDLE)]
    if st.get("daq_err"):
        sub = str(st["daq_err"])
        if state == "SAFE":         # may be the fire line that failed: never show green
            title, color = "FAULT", BAD
            if sub == NO_DAQ:
                title, sub = NO_DAQ, "Plug in its USB cable"
    values, temps = [], []
    for c, x in zip(chans, st.get("vals", [])):
        if c.get("plot", True):
            is_temp = c.get("unit", "").lower() in ("degc", "°c")
            if not is_temp:
                values.append((c["name"], f"{x:.1f}", c.get("unit", "")))
            elif x > -250:                        # a T7 reads -9999 without a thermocouple
                temps.append((x, c["name"]))
    values = values[:3]
    if temps:
        x, name = max(temps)
        values.append((f"hottest: {name}", f"{x:.0f}", "°C"))
    return {"title": title, "color": color, "sub": sub, "tiles": tiles,
            "values": values, "wx": st.get("wx"), "gps": gps_text(st.get("wx"))}


def gps_text(wx: dict | None) -> str:
    """Where the stand is, for the last line of the weather box."""
    if wx is None:
        return ""
    if "lat" not in wx:
        return "No GPS position"
    name = "Position" if wx.get("pos") == "config" else "Last GPS" if wx.get("gps") else "GPS"
    return f"{name} {wx['lat']:.6f}, {wx['lon']:.6f}"


def clock_text(st: dict | None) -> str:
    """Local time where the station is (sent to the stand), and international time."""
    now = time.time()
    zone = 60 * st["tz"] if st and "tz" in st else time.localtime(now).tm_gmtoff
    return (time.strftime("%H:%M:%S", time.gmtime(now + zone)) + "    "
            + time.strftime("%H:%M UTC", time.gmtime(now)))


def disk_text(folder: str) -> tuple[str, bool]:
    p = os.path.abspath(folder)
    while not os.path.exists(p):
        p = os.path.dirname(p)
    free = shutil.disk_usage(p).free / 1e9
    return f"{free:.1f} GB free", free < 1.0


def footer_text(folder: str) -> tuple[str, bool]:
    disk, low = disk_text(folder)
    return f"{'DISK ALMOST FULL: ' if low else ''}{disk}", low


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

    def card(self, x, w):
        self.pg.draw.rect(self.img, CARD, (x, 296, w, 146), border_radius=8)

    def compass(self, cx, cy, r, w):
        """Like the station's: the arrow comes in from where the wind comes from."""
        pg, img = self.pg, self.img

        def at(deg, d, side=0.0):
            s, c = math.sin(math.radians(deg)), math.cos(math.radians(deg))
            return cx + d * s + side * c, cy - d * c + side * s
        pg.draw.circle(img, LINE, (cx, cy), r, 2)
        for deg, s in ((0, "N"), (90, "E"), (180, "S"), (270, "W")):
            self.text(s, 24, WHITE if s == "N" else GREY, center=at(deg, r + 11))
        if w.get("wind_ms") and w.get("wind_deg") is not None:
            d = w["wind_deg"]
            pg.draw.polygon(img, ORANGE, [at(d, r - 2, -11), at(d, r - 7), at(d, r - 2, 11),
                                          at(d, r - 27)])
        v, unit = weather.wind_value(w["wind_ms"]) if "wind_ms" in w else ("-", "")
        self.text(v, 42, WHITE, center=(cx, cy - 4))
        self.text(unit, 20, GREY, center=(cx, cy + 19))

    def weather(self, w, x, width, gps):
        self.card(x, width)
        self.compass(x + 78, 369, 50, w)
        left, room = x + 158, width - 166
        if "wind_ms" in w:
            lines = [("From " + weather.compass(w["wind_deg"]) + f" ({w['wind_deg']}°)"
                      if "wind_deg" in w else "Direction unknown", 40, WHITE)]
            if "wind_gust_ms" in w:
                lines.append(("Gust " + " ".join(weather.wind_value(w["wind_gust_ms"])), 36, WHITE))
        else:
            lines = [("No wind reading", 36, AMBER)]
        air = weather.air_text({k: v for k, v in w.items() if k != "pressure_hpa"})
        if air:
            lines.append((air, 32, WHITE))
        if "pressure_hpa" in w:
            lines.append((" ".join(weather.pressure_value(w["pressure_hpa"])), 32, GREY))
        if w.get("missing"):
            lines = lines[:3] + [("Fault: " + w["missing"], 26, AMBER)]
        lines.append((gps, 28, WHITE if w.get("lat") is not None and not w.get("gps") else AMBER))
        step = min(34, 112 // (len(lines) - 1))      # five lines when every sensor is there
        for i, (s, size, col) in enumerate(lines):
            self.text(s, min(size, step + 6) if i else size, col, left=(left, 315 + step * i),
                      max_w=room)

    def values(self, vals, x, width, cols):
        self.card(x, width)
        rows = math.ceil(len(vals) / cols)
        for i, (name, val, unit) in enumerate(vals):
            cx = x + int((i % cols + 0.5) * width / cols)
            y = 296 + (i // cols) * 72 if rows > 1 else 326
            self.text(f"{name} [{unit}]", 24, GREY, center=(cx, y + 17), max_w=width // cols - 10)
            self.text(val, 50 if rows > 1 else 72, WHITE, center=(cx, y + (47 if rows > 1 else 60)),
                      max_w=width // cols - 12)

    def draw(self, v: dict, beat: int, footer: str, low_disk: bool):
        pg, img = self.pg, self.img
        img.fill(BG)
        pg.draw.rect(img, v["color"], (0, 0, W, 196))
        self.text(v["title"], 220 if v["title"].startswith("T-") else 180, WHITE,
                  center=(W // 2, 84), max_w=W - 40)
        self.text(v["sub"], 40, WHITE, center=(W // 2, 172), max_w=W - 30)
        for i, (name, val, col) in enumerate(v["tiles"]):
            x = 8 + i * 198
            pg.draw.rect(img, col, (x, 204, 190, 84), border_radius=8)
            self.text(name, 26, WHITE, center=(x + 95, 223))
            self.text(val, 46, WHITE, center=(x + 95, 261), max_w=178)
        if v["wx"] is not None:
            self.weather(v["wx"], 8, 440 if v["values"] else W - 16, v["gps"])
            if v["values"]:
                self.values(v["values"], 456, 336, 1 if len(v["values"]) == 1 else 2)
        elif v["values"]:
            self.values(v["values"], 8, W - 16, len(v["values"]))
        self.text(footer, 28, AMBER if low_disk else GREY, left=(12, 461), max_w=660)
        for i in range(4):                      # moving dots: the screen is alive
            pg.draw.circle(img, WHITE if i == beat % 4 else IDLE, (700 + i * 26, 461), 9)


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
    own_build()                              # before an update changes the files
    if os.environ.get("SDL_VIDEODRIVER") == "kmsdrm":
        # Raspberry Pi without a desktop: SDL's own choice, "opengl", gives a black screen there
        os.environ.setdefault("SDL_RENDER_DRIVER", "opengles2")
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
            if st.get("build", own_build()) != own_build():
                pg.quit()                    # the stand was updated: start again as the new one
                return
        elif now - last > STALE_S:
            st = None
        if now >= next_slow:
            footer, low = footer_text(cfg["recording"]["data_dir"])
            next_slow = now + 5
        beat = int(now * 5)
        scr.draw(view(st, cfg["channels"]), beat,
                 clock_text(st) + "    " + footer, low)
        if win.get_size() == (W, H):
            win.blit(scr.img, (0, 0))
        else:
            win.blit(pg.transform.smoothscale(scr.img, win.get_size()), (0, 0))
        pg.display.flip()
        clock.tick(FPS)


if __name__ == "__main__":
    sys.exit(main())
