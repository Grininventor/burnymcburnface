"""A small map of the site that also works without internet.

Map        OpenStreetMap data from OpenFreeMap, drawn here. Areas saved beforehand
           (Settings) are read from this computer. OpenFreeMap allows saving up to 3000
           tiles and 50 MB at a time, with at most 4 requests at once.
Satellite  aerial photos of public services, only while there is internet: their terms
           don't allow (or don't mention) saving them. Where there is none, the map shows.

While the stand is armed nothing is requested from the internet (Maps.paused).
"""
from __future__ import annotations

import gzip
import json
import logging
import math
import os
import re
import struct
import threading
import time
from collections import OrderedDict
from pathlib import Path

from PyQt6 import QtCore, QtGui, QtNetwork, QtWidgets

from . import prefs, theme, units

log = logging.getLogger("map")

TILEJSON = "https://tiles.openfreemap.org/planet"
MAP_CREDIT = "OpenFreeMap © OpenMapTiles © OpenStreetMap"
AGENT = b"pyqt-offline-map/1.0"
DATA_ZOOM = 14                               # the most detailed map tiles, enlarged beyond
ZOOMS = (6, 18)
SAVE_ZOOMS = range(8, DATA_ZOOM + 1)
MAX_TILES, MAX_BYTES = 3000, 50_000_000      # OpenFreeMap's limits for one download
PARALLEL = 4
RETRY_S = 30.0                               # after the internet didn't answer
_IGN = ("https://data.geopf.fr/wmts?SERVICE=WMTS&REQUEST=GetTile&VERSION=1.0.0"
        "&LAYER=ORTHOIMAGERY.ORTHOPHOTOS&STYLE=normal&TILEMATRIXSET=PM&FORMAT=image/jpeg"
        "&TILEMATRIX={z}&TILEROW={y}&TILECOL={x}")
_USGS = ("https://basemap.nationalmap.gov/arcgis/rest/services/USGSImageryOnly/MapServer/"
         "tile/{z}/{y}/{x}")


def _wms(base: str, layer: str) -> str:
    return (f"{base}SERVICE=WMS&VERSION=1.3.0&REQUEST=GetMap&LAYERS={layer}&STYLES=&CRS=EPSG:3857"
            "&BBOX={bbox}&WIDTH=256&HEIGHT=256&FORMAT=image/jpeg")


_FLANDERS = ("https://geo.api.vlaanderen.be/OMWRGBMRVL/wmts?SERVICE=WMTS&REQUEST=GetTile"
             "&VERSION=1.0.0&LAYER=omwrgbmrvl&STYLE=&FORMAT=image/png&TILEMATRIXSET=GoogleMapsVL"
             "&TILEMATRIX={z}&TILEROW={y}&TILECOL={x}")
_WALLONIA = ("https://geoservices.wallonie.be/arcgis/rest/services/IMAGERIE/ORTHO_LAST/MapServer/"
             "export?bbox={bbox}&bboxSR=3857&imageSR=3857&size=256,256&format=jpg&f=image")
# url, credit, most detailed zoom, areas (south, west, north, east)
PHOTOS = [
    ("https://wmts.geo.admin.ch/1.0.0/ch.swisstopo.swissimage/default/current/3857/"
     "{z}/{x}/{y}.jpeg", "© swisstopo", 18, [(45.8, 5.9, 47.85, 10.55)]),
    (_IGN, "© IGN", 18, [(41.3, -5.3, 51.15, 9.65)]),
    (_USGS, "USGS The National Map", 16, [(24.4, -125.0, 49.4, -66.9), (18.8, -160.6, 22.3, -154.7),
                                          (51.0, -170.0, 71.5, -130.0), (17.8, -67.4, 18.6, -65.1)]),
    ("https://service.pdok.nl/hwh/luchtfotorgb/wmts/v1_0/Actueel_orthoHR/EPSG:3857/{z}/{x}/{y}"
     ".jpeg", "PDOK / Beeldmateriaal.nl, CC BY 4.0", 18, [(50.7, 3.3, 53.6, 7.25)]),
    (_FLANDERS, "Bron: Luchtopnamen Digitaal Vlaanderen", 18, [(50.67, 2.53, 51.52, 5.93)]),
    (_WALLONIA, "Service public de Wallonie (SPW), CC BY 4.0", 18, [(49.45, 2.8, 50.85, 6.45)]),
    # Germany: every state has its own (none for Saxony-Anhalt: no licence is stated)
    (_wms("https://www.wms.nrw.de/geobasis/wms_nw_dop?", "nw_dop_rgb"),
     "Geobasis NRW", 18, [(50.3, 5.8, 52.6, 9.5)]),
    (_wms("https://geoservices.bayern.de/od/wms/dop/v1/dop20?", "by_dop20c"),
     "Bayerische Vermessungsverwaltung, CC BY 4.0", 18, [(47.2, 8.9, 50.6, 13.9)]),
    (_wms("https://opendata.lgln.niedersachsen.de/doorman/noauth/dop_wms?", "ni_dop20"),
     "LGLN, CC BY 4.0", 18, [(51.25, 6.3, 54.0, 11.65)]),
    (_wms("https://isk.geobasis-bb.de/mapproxy/dop20c/service/wms?", "bebb_dop20c"),
     "© GeoBasis-DE/LGB, Geoportal Berlin, dl-de/by-2-0", 18, [(51.3, 11.2, 53.6, 14.8)]),
    (_wms("https://owsproxy.lgl-bw.de/owsproxy/ows/WMS_LGL-BW_ATKIS_DOP_20_C?",
          "IMAGES_DOP_20_RGB"), "LGL-BW, dl-de/by-2-0", 18, [(47.5, 7.5, 49.85, 10.5)]),
    (_wms("https://www.gds-srv.hessen.de/cgi-bin/lika-services/ogc-free-images.ows?",
          "he_dop20_rgb"), "© HVBG", 18, [(49.35, 7.75, 51.7, 10.25)]),
    (_wms("https://geo4.service24.rlp.de/wms/rp_dop20.fcgi?", "rp_dop20"),
     "© GeoBasis-DE / LVermGeoRP, dl-de/by-2-0", 18, [(48.95, 6.05, 51.0, 8.55)]),
    (_wms("https://geodienste.sachsen.de/wms_geosn_dop-rgb/guest?", "sn_dop_020"),
     "© GeoSN", 18, [(50.15, 11.85, 51.7, 15.1)]),
    (_wms("https://www.geoproxy.geoportal-th.de/geoproxy/services/DOP?", "th_dop"),
     "© GDI-Th, CC BY 4.0", 18, [(50.2, 9.85, 51.7, 12.7)]),
    (_wms("https://dienste.gdi-sh.de/WMS_SH_DOP20col_OpenGBD?", "sh_dop20_rgb"),
     "© GeoBasis-DE/LVermGeo SH, CC BY 4.0", 18, [(53.35, 7.8, 55.1, 11.35)]),
    (_wms("https://www.geodaten-mv.de/dienste/adv_dop?", "mv_dop"),
     "© GeoBasis-DE/M-V, CC BY 4.0", 18, [(53.1, 10.55, 54.75, 14.45)]),
]


# ------------------------------------------------------------------ geometry
def world(lat: float, lon: float) -> tuple[float, float]:
    """Web Mercator, the whole world is 0..1; y grows to the south."""
    lat = math.radians(min(85.05, max(-85.05, lat)))
    return (lon + 180) / 360, (1 - math.asinh(math.tan(lat)) / math.pi) / 2


def lat_lon(u: float, v: float) -> tuple[float, float]:
    return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * v)))), u * 360 - 180


def area_tiles(lat: float, lon: float, km: float) -> list[tuple[int, int, int]]:
    """Every tile to save for a square of 2*km around a point, the overview first."""
    dlat = km / 110.57
    dlon = km / (111.32 * max(0.05, math.cos(math.radians(lat))))
    u0, v0 = world(lat + dlat, lon - dlon)
    u1, v1 = world(lat - dlat, lon + dlon)
    out = []
    for z in SAVE_ZOOMS:
        n = 2 ** z
        for y in range(max(0, int(v0 * n)), min(n - 1, int(v1 * n)) + 1):
            for x in range(math.floor(u0 * n), math.floor(u1 * n) + 1):
                out.append((z, x % n, y))
    return out


def parse_place(text: str) -> tuple[float, float] | None:
    """"47.123, 8.456" (as copied from most map sites), also with N/S/E/W or a space."""
    m = re.fullmatch(r"\s*([+-]?\d+(?:\.\d+)?)\s*°?\s*([NSns]?)\s*[,;\s]\s*"
                     r"([+-]?\d+(?:\.\d+)?)\s*°?\s*([EWOewo]?)\s*", text)
    if not m:
        return None
    lat = float(m[1]) * (-1 if m[2].upper() == "S" else 1)
    lon = float(m[3]) * (-1 if m[4].upper() in ("W", "O") and m[4] else 1)
    return (lat, lon) if abs(lat) <= 85 and abs(lon) <= 180 else None


# ------------------------------------------------------------------ vector tiles
def _fields(b: bytes):
    """The fields of a protobuf message: (number, value)."""
    i, n = 0, len(b)
    while i < n:
        key, i = _varint(b, i)
        kind = key & 7
        if kind == 0:
            val, i = _varint(b, i)
        elif kind == 2:
            size, i = _varint(b, i)
            if i + size > n:
                raise ValueError("map tile cut short")
            val, i = b[i:i + size], i + size
        elif kind in (1, 5):
            size = 8 if kind == 1 else 4
            val, i = struct.unpack_from("<d" if kind == 1 else "<f", b, i)[0], i + size
        else:
            raise ValueError("not a map tile")
        yield key >> 3, val


def _varint(b: bytes, i: int) -> tuple[int, int]:
    val = shift = 0
    while True:
        if i >= len(b):
            raise ValueError("map tile cut short")
        c = b[i]
        i += 1
        val |= (c & 127) << shift
        if c < 128:
            return val, i
        shift += 7


def _ints(b: bytes) -> list[int]:
    out, val, shift = [], 0, 0
    for c in b:
        val |= (c & 127) << shift
        if c < 128:
            out.append(val)
            val = shift = 0
        else:
            shift += 7
    return out


def _value(b: bytes):
    for num, v in _fields(b):
        if num == 1:
            return v.decode("utf-8", "replace")
        if num == 6:
            return (v >> 1) ^ -(v & 1)
        if num == 7:
            return bool(v)
        return v
    return None


def _path(geom: list[int], kind: int) -> tuple[QtGui.QPainterPath, tuple[int, int]]:
    p = QtGui.QPainterPath()
    x = y = i = 0
    first = None
    while i < len(geom):
        cmd, count = geom[i] & 7, geom[i] >> 3
        i += 1
        if cmd == 7:
            p.closeSubpath()
            continue
        for _ in range(count):
            a, b = geom[i], geom[i + 1]
            i += 2
            x += (a >> 1) ^ -(a & 1)
            y += (b >> 1) ^ -(b & 1)
            if first is None:
                first = (x, y)
            if kind != 1:
                (p.moveTo if cmd == 1 else p.lineTo)(x, y)
    return p, first or (0, 0)


# layer: what is drawn, in this order
AREAS = ("landcover", "landuse", "park", "water", "aeroway", "building")
LINES = ("waterway", "aeroway", "transportation", "boundary")
NAMES = ("place", "aerodrome_label", "mountain_peak", "water_name", "transportation_name")
RANK = {"city": 0, "town": 1, "village": 2, "aerodrome_label": 2, "suburb": 3, "hamlet": 4,
        "mountain_peak": 4, "water_name": 4, "transportation_name": 6}


def parse_tile(data: bytes, z: int, x: int, y: int) -> dict:
    """{"shapes": {(layer, class, "area"/"line"): path}, "names": [(rank, u, v, text)]},
    paths in a tile of 4096 units."""
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    shapes: dict = {}
    names = []
    for num, layer in _fields(data):
        if num != 3:
            continue
        name, extent, feats, keys, vals = "", 4096, [], [], []
        for k, v in _fields(layer):
            if k == 1:
                name = v.decode()
            elif k == 2:
                feats.append(v)
            elif k == 3:
                keys.append(v.decode())
            elif k == 4:
                vals.append(v)
            elif k == 5:
                extent = v
        if name not in AREAS + LINES + NAMES:
            continue
        for f in feats:
            tags, kind, geom = [], 0, []
            for k, v in _fields(f):
                if k == 2:
                    tags = _ints(v)
                elif k == 3:
                    kind = v
                elif k == 4:
                    geom = _ints(v)
            t = {keys[tags[i]]: _value(vals[tags[i + 1]]) for i in range(0, len(tags) - 1, 2)
                 if keys[tags[i]] in ("class", "name", "name:latin", "ref", "admin_level",
                                      "maritime", "brunnel")}
            cls = str(t.get("class", ""))
            path, first = _path(geom, kind)
            if name in NAMES:
                text = t.get("name:latin") or t.get("name") or t.get("ref")
                if not text:
                    continue
                if kind == 2:
                    pt = path.pointAtPercent(0.5)
                    first = (pt.x(), pt.y())
                fx, fy = first[0] / extent, first[1] / extent
                if 0 <= fx < 1 and 0 <= fy < 1:          # else its own tile has it
                    names.append((RANK.get(cls, RANK.get(name, 5)), (x + fx) / 2 ** z,
                                  (y + fy) / 2 ** z, str(text)))
                continue
            if name == "boundary" and (t.get("maritime") or (t.get("admin_level") or 9) > 4):
                continue
            if name == "transportation" and t.get("brunnel") == "tunnel":
                continue
            if extent != 4096:
                path = QtGui.QTransform.fromScale(4096 / extent, 4096 / extent).map(path)
            key = (name, cls, "area" if kind == 3 else "line")
            shapes.setdefault(key, QtGui.QPainterPath()).addPath(path)
    return {"shapes": shapes, "names": sorted(names)}


LOOK = {                                     # light, dark
    "land": ("#f2efe9", "#141d30"), "wood": ("#cfe3c0", "#16302b"),
    "grass": ("#e0ecd0", "#17292d"), "wetland": ("#d5e6dc", "#173039"),
    "farmland": ("#f0ebd8", "#1b2432"), "sand": ("#f3e9c6", "#2b2d35"),
    "ice": ("#ffffff", "#2b3a55"), "rock": ("#e3e0da", "#202a3d"),
    "town": ("#e6e2dc", "#1b2742"), "water": ("#a9cfe8", "#1d4a72"),
    "airfield": ("#dcdbe6", "#243254"), "runway": ("#b3b1c4", "#4b5d8c"),
    "building": ("#d3cbc0", "#2d3c5e"), "border": ("#9a86a8", "#8573a5"),
    "motorway": ("#e8925c", "#c4683a"), "main": ("#eebf62", "#96793f"),
    "street": ("#ffffff", "#4b5b7e"), "track": ("#b59b78", "#6d6a66"),
    "rail": ("#9d9d9d", "#5e6c8a"), "casing": ("#b8b1a6", "#0b1220"),
    "text": ("#26313b", "#ecf1fd"), "halo": ("#ffffff", "#0b1220"),
}
ROADS = {"motorway": ("motorway", 3.2), "trunk": ("motorway", 2.8), "primary": ("main", 2.6),
         "secondary": ("main", 2.1), "tertiary": ("street", 1.9), "minor": ("street", 1.4),
         "service": ("street", 0.8), "track": ("track", 0.6), "path": ("track", 0.45),
         "rail": ("rail", 0.7)}
LANDUSE = ("residential", "commercial", "industrial", "retail", "suburb", "neighbourhood")


def draw_tile(tile: dict, z: int, x: int, y: int, data_z: int, dark: bool,
              dpr: float) -> QtGui.QImage:
    """One 256 px square of the map, from the map tile of data_z it lies in."""
    px = round(256 * dpr)
    img = QtGui.QImage(px, px, QtGui.QImage.Format.Format_RGB32)

    def col(name: str) -> QtGui.QColor:
        return QtGui.QColor(LOOK[name][dark])
    img.fill(col("land"))
    p = QtGui.QPainter(img)
    p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
    k = 2 ** (z - data_z)
    s = px * k / 4096
    p.translate(-(x % k) * px, -(y % k) * px)
    p.scale(s, s)
    shapes = tile["shapes"]

    def pen(name: str, width: float, dash: bool = False) -> QtGui.QPen:
        q = QtGui.QPen(col(name), width * dpr / s, QtCore.Qt.PenStyle.SolidLine,
                       QtCore.Qt.PenCapStyle.RoundCap, QtCore.Qt.PenJoinStyle.RoundJoin)
        if dash:
            q.setDashPattern([4, 3])
            q.setCapStyle(QtCore.Qt.PenCapStyle.FlatCap)
        return q
    for layer in AREAS:
        for (name, cls, kind), path in shapes.items():
            if name != layer or kind != "area":
                continue
            c = {"landcover": cls if cls in LOOK else "grass", "park": "grass",
                 "water": "water", "building": "building",
                 "aeroway": "runway" if cls in ("runway", "taxiway") else "airfield",
                 "landuse": "town" if cls in LANDUSE else ""}[layer]
            if c:
                p.fillPath(path, col(c))
    grow = 1.35 ** max(0, z - 13)
    for (name, cls, kind), path in shapes.items():
        if kind == "line" and name == "waterway":
            p.strokePath(path, pen("water", (2.2 if cls == "river" else 1.0) * grow))
        elif kind == "line" and name == "aeroway":
            p.strokePath(path, pen("runway", (3.5 if cls == "runway" else 1.2) * grow))
    order = [c for c in reversed(ROADS) if ("transportation", c, "line") in shapes]
    for casing in (True, False):
        for cls in order:
            c, w = ROADS[cls]
            w *= grow
            path = shapes[("transportation", cls, "line")]
            if casing and c in ("motorway", "main", "street") and z >= 12:
                p.strokePath(path, pen("casing", w + 1.2))
            elif not casing:
                p.strokePath(path, pen(c, w, cls in ("path", "track")))
    for (name, _, _), path in shapes.items():
        if name == "boundary":
            p.strokePath(path, pen("border", 1.4, True))
    p.end()
    return img


class Kept(OrderedDict):
    """The last n used."""

    def __init__(self, n: int):
        super().__init__()
        self.n = n

    def use(self, key):
        if key in self:
            self.move_to_end(key)
            return self[key]
        return None

    def put(self, key, val) -> None:
        self[key] = val
        self.move_to_end(key)
        while len(self) > self.n:
            self.popitem(last=False)


# ------------------------------------------------------------------ data
class Maps(QtCore.QObject):
    """The map data of the program: saved on this computer, or from the internet."""
    changed = QtCore.pyqtSignal()            # something new to draw
    progress = QtCore.pyqtSignal()           # of saving an area
    _drawn = QtCore.pyqtSignal(object, object, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.dir = prefs.user_dir("settings") / "maps"
        self.net = QtNetwork.QNetworkAccessManager(self)
        self.pool = QtCore.QThreadPool(self)
        self.pool.setMaxThreadCount(1)       # never takes much from the live data
        self.lock = threading.Lock()
        self.paused = False
        self.url = ""                        # map tiles of the current version of the data
        self.offline_until = 0.0
        self.queue: list = []                # (key, url, done)
        self.active: set = set()
        self.raw, self.parsed = Kept(150), Kept(60)
        self.images, self.photos = Kept(300), Kept(300)
        self.drawing: set = set()
        self.bad: set = set()                # not a map tile, or no photo there
        self.job: dict | None = None
        self.message = ""
        d = prefs.load("map")
        self.satellite = d.get("satellite") is not False
        self.own_url, self.own_credit = str(d.get("own_url") or ""), str(d.get("own_credit") or "")
        self.areas = [a for a in d.get("areas") or [] if isinstance(a, dict)
                      and all(isinstance(a.get(k), (int, float)) for k in ("lat", "lon", "km"))]
        self._drawn.connect(self._store_drawn)

    def save_prefs(self) -> None:
        try:
            prefs.save("map", {"satellite": self.satellite, "own_url": self.own_url,
                               "own_credit": self.own_credit, "areas": self.areas})
        except OSError as e:
            log.warning("could not save the map settings: %s", e)

    def set_satellite(self, on: bool) -> None:
        self.satellite = on
        self.save_prefs()
        self.changed.emit()

    def set_own(self, url: str, credit: str) -> str:
        """The user's own source of photos. Returns what is wrong with it, or ""."""
        url = url.strip()
        if url and not (url.startswith("https://") and (
                "{bbox}" in url or all(k in url for k in ("{z}", "{x}", "{y}")))):
            return "The address must start with https:// and contain {z}, {x} and {y}, or {bbox}."
        self.own_url, self.own_credit = url, credit.strip()
        self.photos.clear()
        self.bad.clear()
        self.save_prefs()
        self.changed.emit()
        return ""

    # -------------------------------------------------------------- internet
    def online(self) -> bool:
        return time.monotonic() >= self.offline_until

    def _start(self, url: str, done) -> None:
        """done(data or None, problem); a problem of "" with no data: the server says no."""
        req = QtNetwork.QNetworkRequest(QtCore.QUrl(url))
        req.setRawHeader(b"User-Agent", AGENT)
        req.setTransferTimeout(12000)
        r = self.net.get(req)

        def finished():
            code = r.attribute(QtNetwork.QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            data = bytes(r.readAll())
            r.deleteLater()
            if r.error() == QtNetwork.QNetworkReply.NetworkError.NoError:
                done(data, "")
            else:
                done(None, "" if code and code < 500 and code != 429 else r.errorString())
        r.finished.connect(finished)

    def _ask(self, key, url: str, done) -> None:
        if key in self.active or any(q[0] == key for q in self.queue):
            return
        self.queue.append((key, url, done))
        del self.queue[:-40]                 # the oldest are no longer in view
        self._next()

    def _next(self) -> None:
        while len(self.active) < PARALLEL and not self.paused:
            if self.queue:
                key, url, done = self.queue.pop()
            elif self.job and self.job["todo"] and self.url:
                key = self.job["todo"].pop(0)
                url, done = self._map_url(*key), self._saved
                if key in self.active:       # wanted for the view at this moment
                    self.job["todo"].append(key)
                    return
            else:
                return
            self.active.add(key)

            def finished(data, problem, key=key, done=done):
                self.active.discard(key)
                if problem and self.job is None:
                    self.offline_until = time.monotonic() + RETRY_S
                    self.queue.clear()
                done(key, data, problem)
                self._next()
            self._start(url, finished)

    def set_paused(self, on: bool) -> None:
        if on != self.paused:
            self.paused = on
            if on:
                self.queue.clear()
            else:
                self._next()
                self.changed.emit()

    def _map_url(self, z: int, x: int, y: int) -> str:
        return self.url.replace("{z}", str(z)).replace("{x}", str(x)).replace("{y}", str(y))

    def _find_map(self, key, data, problem) -> None:
        try:
            url = json.loads(data)["tiles"][0]
            if not url.startswith("https://tiles.openfreemap.org/") or "{z}" not in url:
                raise ValueError(url)
            self.url = url
        except (TypeError, ValueError, KeyError, IndexError) as e:
            if not problem:
                log.warning("map: unexpected answer: %s", e)
                self.offline_until = time.monotonic() + RETRY_S
            if self.job:
                self._finish("No connection to the map server. Nothing was saved.")
        self.changed.emit()

    # -------------------------------------------------------------- map
    def file(self, z: int, x: int, y: int) -> Path:
        return self.dir / f"{z}-{x}-{y}.pbf"

    def image(self, z: int, x: int, y: int, dark: bool, dpr: float,
              internet: bool = True) -> QtGui.QImage | None:
        """A square of the map, or None: not there (yet)."""
        key = (z, x, y, dark, dpr)
        img = self.images.use(key)
        if img is not None or key in self.drawing:
            return img
        dz = min(z, DATA_ZOOM)
        tile = (dz, x >> (z - dz), y >> (z - dz))
        if tile in self.bad:
            return None
        data = self.raw.use(tile)
        if data is None:
            f = self.file(*tile)
            if f.exists():
                data = f
            elif internet and not self.paused and self.online():
                if self.url:
                    self._ask(tile, self._map_url(*tile), self._got_map)
                else:
                    self._ask("find", TILEJSON, self._find_map)
                return None
            else:
                return None
        self.drawing.add(key)

        def work():
            try:
                with self.lock:
                    t = self.parsed.use(tile)
                if t is None:
                    t = parse_tile(data if isinstance(data, bytes) else data.read_bytes(), *tile)
                    with self.lock:
                        self.parsed.put(tile, t)
                self._drawn.emit(key, tile, draw_tile(t, z, x, y, dz, dark, dpr))
            except Exception as e:           # a damaged file must not stop the program
                log.warning("map tile %s: %s", tile, e)
                self._drawn.emit(key, tile, None)
        self.pool.start(work)
        return None

    def _got_map(self, key, data, problem) -> None:
        if data is not None:
            self.raw.put(key, data)
        elif not problem:
            self.bad.add(key)
        self.changed.emit()

    def _store_drawn(self, key, tile, img) -> None:
        self.drawing.discard(key)
        if img is None:
            self.bad.add(tile)
        else:
            self.images.put(key, img)
        self.changed.emit()

    def names(self, tile) -> list:
        with self.lock:
            t = self.parsed.get(tile)
        return t["names"] if t else []

    # -------------------------------------------------------------- photos
    def sources(self, lat: float, lon: float) -> list:
        out = [(self.own_url, self.own_credit, ZOOMS[1])] if self.own_url else []
        near = []
        for url, credit, top, boxes in PHOTOS:
            for s, w, n, e in boxes:
                if s <= lat <= n and w <= lon <= e:
                    # the boxes overlap: first where this place is well inside
                    near.append((max(abs(2 * lat - s - n) / (n - s), abs(2 * lon - w - e) / (e - w)),
                                 url, credit, top))
        return out + [x[1:] for x in sorted(near)]

    def photo(self, z: int, x: int, y: int):
        """(image, part of it to show, credit); None: on its way; False: none here."""
        if z < 12:
            return False                     # far out they are a patchwork: the map is clearer
        n = 2 ** z
        for url, credit, top in self.sources(*lat_lon((x + .5) / n, (y + .5) / n)):
            up = max(0, z - top)
            t = (z - up, x >> up, y >> up)
            key = (url, *t)
            if key in self.bad:
                continue
            img = self.photos.use(key)
            if img is not None:
                size = img.width() / 2 ** up
                part = QtCore.QRectF((x % 2 ** up) * size, (y % 2 ** up) * size, size, size)
                return img, part, credit
            if self.paused or not self.online():
                return False
            self._ask(key, photo_url(url, *t), self._got_photo)
            return None
        return False

    def _got_photo(self, key, data, problem) -> None:
        if data is not None or not problem:
            img = QtGui.QImage.fromData(data or b"")
            if img.isNull() or _blank(img):         # outside the area it covers
                self.bad.add(key)
            else:
                self.photos.put(key, img)
        self.changed.emit()

    # -------------------------------------------------------------- saving an area
    def save_area(self, lat: float, lon: float, km: float) -> str:
        """Starts to save the map around a point. Returns what is wrong, or ""."""
        if self.job:
            return "An area is being saved already."
        tiles = area_tiles(lat, lon, km)
        if len(tiles) > MAX_TILES:
            return "That area is too large here. Choose a smaller one."
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            return f"Cannot save maps: {e}"
        self.job = {"todo": list(tiles), "n": len(tiles), "done": 0, "bytes": 0, "tries": {},
                    "area": {"lat": round(lat, 6), "lon": round(lon, 6), "km": km,
                             "when": time.strftime("%Y-%m-%d")}}
        self.message = ""
        # the current version: an old address answers with empty tiles, not an error
        self.url, self.offline_until = "", 0.0
        self._ask("find", TILEJSON, self._find_map)
        self.progress.emit()
        return ""

    def _saved(self, key, data, problem) -> None:
        j = self.job
        if j is None:                        # stopped meanwhile
            return
        if data is None:
            j["tries"][key] = n = j["tries"].get(key, 0) + 1
            if n >= 3:
                self._finish("The connection failed. Not all of the area was saved: press Save "
                             "again to repeat it.")
                return
            j["todo"].append(key)
            return
        try:
            f = self.file(*key)
            tmp = f.with_suffix(".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, f)
        except OSError as e:
            self._finish(f"Cannot save maps: {e}")
            return
        self.bad.discard(key)
        j["done"] += 1
        j["bytes"] += len(data)
        if j["done"] == j["n"]:
            if not j["bytes"]:
                self._finish("The map server sent an empty map. Try again later.")
                return
            same = ("lat", "lon", "km")
            self.areas = [a for a in self.areas if any(a[k] != j["area"][k] for k in same)]
            self.areas.append(j["area"])
            self.save_prefs()
            self._finish(f"Saved: {j['n']} map tiles, {j['bytes'] / 1e6:.1f} MB. This area now "
                         "works without internet.")
        elif j["bytes"] > MAX_BYTES:
            self._finish("This area has too much detail for one download. Choose a smaller one.")
        self.progress.emit()

    def _finish(self, message: str) -> None:
        self.job, self.message = None, message
        self.raw.clear()
        self.progress.emit()
        self.changed.emit()

    def stop_saving(self) -> None:
        if self.job:
            self._finish("Stopped. Not all of the area was saved.")

    def saved_files(self) -> list[Path]:
        try:
            return [f for f in self.dir.iterdir() if re.fullmatch(r"\d+-\d+-\d+\.(pbf|tmp)", f.name)]
        except OSError:
            return []

    def delete_saved(self) -> None:
        self.stop_saving()
        for f in self.saved_files():
            try:
                f.unlink()
            except OSError as e:
                log.warning("could not delete %s: %s", f, e)
        self.areas = []
        self.save_prefs()
        self._finish("The saved maps are deleted.")


def photo_url(url: str, z: int, x: int, y: int) -> str:
    half = 20037508.342789244
    size = 2 * half / 2 ** z
    box = (x * size - half, half - (y + 1) * size, (x + 1) * size - half, half - y * size)
    return (url.replace("{z}", str(z)).replace("{x}", str(x)).replace("{y}", str(y))
            .replace("{bbox}", ",".join(f"{v:.3f}" for v in box)))


def _blank(img: QtGui.QImage) -> bool:
    """One colour, or partly white: over the border of the area a service covers."""
    s = img.scaled(8, 8, transformMode=QtCore.Qt.TransformationMode.SmoothTransformation)
    px = [s.pixelColor(x, y) for x in range(8) for y in range(8)]
    return len({c.name() for c in px}) == 1 or \
        sum(min(c.red(), c.green(), c.blue()) >= 253 or c.alpha() < 9 for c in px) >= 6


_maps: Maps | None = None


def maps() -> Maps:
    global _maps
    if _maps is None:
        _maps = Maps(QtWidgets.QApplication.instance())
    return _maps


# ------------------------------------------------------------------ on the screen
class SiteMap(QtWidgets.QFrame):
    """Drag to move, wheel or + / - to zoom. A dot shows the stand."""
    moved = QtCore.pyqtSignal()

    def __init__(self, marker: bool = True):
        super().__init__()
        self.maps = maps()
        self.setMinimumSize(250, 180)
        self.marker = marker
        self.stand: tuple | None = None      # lat, lon
        self.pad: tuple | None = None        # with a rocket as the marker: where it came from
        self.trail: list = []
        self.nothing = "The map shows here once the stand has a position"
        self.zoom = 15
        self.followed = True                 # the stand stays in the middle
        a = self.maps.areas
        self.center = world(a[-1]["lat"], a[-1]["lon"]) if a else None
        self.drag = None
        self.wheel = 0
        self.credits: set = set()
        self.setCursor(QtCore.Qt.CursorShape.OpenHandCursor)

        def button(text, tip, fn):
            b = QtWidgets.QPushButton(text, self)
            b.setToolTip(tip)
            b.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)      # Space must only fire
            b.setCursor(QtCore.Qt.CursorShape.ArrowCursor)
            b.clicked.connect(fn)
            return b
        self.b_in = button("+", "Zoom in", lambda: self.set_zoom(self.zoom + 1))
        self.b_out = button("−", "Zoom out", lambda: self.set_zoom(self.zoom - 1))
        self.b_sat = button("", "Aerial photos need internet. Without it, the saved map shows",
                            lambda: self.maps.set_satellite(not self.maps.satellite))
        self.b_mid = button("Center", "Back to the stand", self.follow)
        self.maps.changed.connect(self.update)
        self.retry = QtCore.QTimer(self, interval=int(RETRY_S * 1000) + 500, timeout=self.update)
        self.retry.start()

    # ---------------------------------------------------------- where
    def show_position(self, w: dict) -> None:
        pos = (w["lat"], w["lon"]) if "lat" in w else None
        if pos is None or pos == self.stand:
            return                           # the last known place stays
        self.stand = pos
        if self.followed:
            self.center = world(*pos)
        self.update()

    def follow(self) -> None:
        self.followed = True
        if self.stand:
            self.center = world(*self.stand)
        self.update()

    def go_to(self, lat: float, lon: float) -> None:
        self.center = world(lat, lon)
        self.followed = False
        self.update()
        self.moved.emit()

    def set_zoom(self, z: int, at: QtCore.QPointF | None = None) -> None:
        z = min(ZOOMS[1], max(ZOOMS[0], z))
        if z != self.zoom and self.center and at is not None and not self.followed:
            # what is under the pointer stays there
            dx, dy = at.x() - self.width() / 2, at.y() - self.height() / 2
            k = 1 / (256 * 2 ** self.zoom) - 1 / (256 * 2 ** z)
            self.center = (self.center[0] + dx * k, self.center[1] + dy * k)
        self.zoom = z
        self.update()
        self.moved.emit()

    def wheelEvent(self, ev) -> None:
        self.wheel += ev.angleDelta().y()
        if abs(self.wheel) >= 120:
            self.set_zoom(self.zoom + (1 if self.wheel > 0 else -1), ev.position())
            self.wheel = 0
        ev.accept()

    def mousePressEvent(self, ev) -> None:
        if ev.button() == QtCore.Qt.MouseButton.LeftButton:
            self.drag = ev.position()

    def mouseMoveEvent(self, ev) -> None:
        if self.drag is None or self.center is None:
            return
        d, s = ev.position() - self.drag, 256 * 2 ** self.zoom
        self.drag = ev.position()
        self.center = ((self.center[0] - d.x() / s) % 1,
                       min(1.0, max(0.0, self.center[1] - d.y() / s)))
        self.followed = False
        self.update()
        self.moved.emit()

    def mouseReleaseEvent(self, ev) -> None:
        self.drag = None

    def resizeEvent(self, ev) -> None:
        self.b_in.setGeometry(self.width() - 38, 8, 30, 28)
        self.b_out.setGeometry(self.width() - 38, 40, 30, 28)
        self.b_sat.setGeometry(8, 8, 96, 28)
        self.b_mid.setGeometry(8, 40, 96, 28)

    # ---------------------------------------------------------- drawing
    def paintEvent(self, ev) -> None:
        m, dark = self.maps, theme.is_dark()
        t = "● Satellite" if m.satellite else "○ Satellite"
        if self.b_sat.text() != t:
            self.b_sat.setText(t)
        self.b_mid.setVisible(self.stand is not None and not self.followed)
        p = QtGui.QPainter(self)
        p.setRenderHints(QtGui.QPainter.RenderHint.Antialiasing |
                         QtGui.QPainter.RenderHint.SmoothPixmapTransform)
        box = QtCore.QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
        clip = QtGui.QPainterPath()
        clip.addRoundedRect(box, 8, 8)
        p.setClipPath(clip)
        p.fillRect(self.rect(), QtGui.QColor(LOOK["land"][dark]))
        if self.center is None:
            self._note(p, self.nothing)
        else:
            self._draw(p, dark)
        p.setClipping(False)
        p.setPen(QtGui.QPen(QtGui.QColor(theme.c("line")), 1))
        p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(box, 8, 8)
        p.end()

    def _draw(self, p, dark: bool) -> None:
        m, z, n = self.maps, self.zoom, 2 ** self.zoom
        left = round(self.center[0] * n * 256 - self.width() / 2)
        top = round(self.center[1] * n * 256 - self.height() / 2)
        self.credits = set()
        missing = shown = 0
        parents = set()
        dpr = self.devicePixelRatioF()
        for ty in range(top // 256, (top + self.height()) // 256 + 1):
            for tx in range(left // 256, (left + self.width()) // 256 + 1):
                if not 0 <= ty < n:
                    continue
                x = tx % n
                at = QtCore.QRectF(tx * 256 - left, ty * 256 - top, 256, 256)
                photo = m.photo(z, x, ty) if m.satellite else False
                if photo:
                    p.drawImage(at, photo[0], photo[1])
                    self.credits.add(photo[2])
                    shown += 1
                    continue
                img = m.image(z, x, ty, dark, dpr, internet=photo is False)
                if img is None:
                    missing += 1
                    continue
                p.drawImage(at, img)
                shown += 1
                self.credits.add(MAP_CREDIT)
                dz = min(z, DATA_ZOOM)
                parents.add((dz, x >> (z - dz), ty >> (z - dz)))
        self._names(p, parents, left, top, dark)
        def spot(pos):
            u, v = world(*pos)
            return QtCore.QPointF(u * n * 256 - left, v * n * 256 - top)
        if len(self.trail) > 1:
            line = QtGui.QPolygonF([spot(x) for x in self.trail])
            p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            for color, width in (("#0b1220", 5), ("#ffb454", 2.5)):
                p.setPen(QtGui.QPen(QtGui.QColor(color), width))
                p.drawPolyline(line)
        if self.pad:
            p.setPen(QtGui.QPen(QtGui.QColor("white"), 2))
            p.setBrush(QtGui.QColor("#2a62b8"))
            p.drawEllipse(spot(self.pad), 5.5, 5.5)
        if self.stand and self.marker:
            at = spot(self.stand)
            p.setPen(QtGui.QPen(QtGui.QColor("white"), 2.5))
            p.setBrush(QtGui.QColor("#e8590c"))
            p.drawEllipse(at, 7.5, 7.5)
        elif not self.marker:                # choosing a place: a cross in the middle
            p.setPen(QtGui.QPen(QtGui.QColor("#e8590c"), 2.5))
            x, y = self.width() / 2, self.height() / 2
            p.drawLine(QtCore.QPointF(x - 10, y), QtCore.QPointF(x + 10, y))
            p.drawLine(QtCore.QPointF(x, y - 10), QtCore.QPointF(x, y + 10))
        if missing and not shown and (not m.online() or m.paused):
            self._note(p, "No internet, and no saved map of this place. Maps are saved in "
                          "Settings.")
        self._scale(p)

    def _label(self, p, rect: QtCore.QRectF, text: str, flags) -> None:
        """Text that can be read on a photo too."""
        r = p.boundingRect(rect, flags, text)
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.setBrush(QtGui.QColor(0, 0, 0, 150))
        p.drawRoundedRect(r.adjusted(-4, -1, 4, 1), 3, 3)
        p.setPen(QtGui.QColor("white"))
        p.drawText(rect, flags, text)

    def _note(self, p, text: str) -> None:
        f = p.font()
        f.setPixelSize(13)
        p.setFont(f)
        p.setPen(QtGui.QColor(theme.c("muted")))
        p.drawText(QtCore.QRectF(self.rect()).adjusted(20, 72, -20, -24),
                   QtCore.Qt.AlignmentFlag.AlignCenter | QtCore.Qt.TextFlag.TextWordWrap, text)

    def _names(self, p, parents: set, left: int, top: int, dark: bool) -> None:
        size = 256 * 2 ** self.zoom
        used = [QtCore.QRectF(self.b_sat.geometry()), QtCore.QRectF(self.b_in.geometry()),
                QtCore.QRectF(self.b_out.geometry()),
                QtCore.QRectF(0, self.height() - 44, 110, 44)]       # the scale
        if self.stand and self.marker:
            u, v = world(*self.stand)
            used.append(QtCore.QRectF(u * size - left - 10, v * size - top - 10, 20, 20))
        seen = set()
        f = p.font()
        for rank, u, v, text in sorted(x for t in parents for x in self.maps.names(t)):
            if text in seen or (rank >= 6 and self.zoom < 15) or (rank >= 4 and self.zoom < 13):
                continue
            f.setPixelSize(14 if rank <= 1 else 12 if rank <= 4 else 10)
            f.setBold(rank <= 2)
            p.setFont(f)
            w = p.fontMetrics().horizontalAdvance(text) + 8
            h = p.fontMetrics().height()
            r = QtCore.QRectF(u * size - left - w / 2, v * size - top - h / 2, w, h)
            if not QtCore.QRectF(self.rect()).adjusted(2, 2, -2, -20).contains(r) or \
                    any(r.intersects(q) for q in used):
                continue
            used.append(r)
            seen.add(text)
            path = QtGui.QPainterPath()
            path.addText(r.left() + 4, r.top() + p.fontMetrics().ascent(), f, text)
            p.strokePath(path, QtGui.QPen(QtGui.QColor(LOOK["halo"][dark]), 3))
            p.fillPath(path, QtGui.QColor(LOOK["text"][dark]))

    def _scale(self, p) -> None:
        f = p.font()
        f.setBold(False)
        f.setPixelSize(9)
        p.setFont(f)
        Q = QtCore.Qt.AlignmentFlag
        if self.credits:
            self._label(p, QtCore.QRectF(6, self.height() - 17, self.width() - 13, 13),
                        "  ".join(sorted(c for c in self.credits if c)), Q.AlignRight | Q.AlignVCenter)
        # the longest round distance that fits
        lat = lat_lon(*self.center)[0]
        m_px = 40075017 * math.cos(math.radians(lat)) / (256 * 2 ** self.zoom)
        imp = units.imperial()
        unit = 0.3048 if imp else 1.0
        room = 90 * m_px / unit
        ten = 10 ** math.floor(math.log10(room))
        d = max(k * ten for k in (1, 2, 5) if k * ten <= room)
        text = (f"{d:g} ft" if imp else f"{d / 1000:g} km" if d >= 1000 else f"{d:g} m")
        w = d * unit / m_px
        x, y = 10, self.height() - 24
        for c, t in (("black", 4), ("white", 2)):
            p.setPen(QtGui.QPen(QtGui.QColor(c), t))
            p.drawLine(QtCore.QPointF(x, y), QtCore.QPointF(x + w, y))
        f.setPixelSize(10)
        p.setFont(f)
        self._label(p, QtCore.QRectF(x + 4, y - 17, 90, 13), text, Q.AlignLeft | Q.AlignVCenter)


class OfflineMaps(QtWidgets.QWidget):
    """In Settings: choose a place and save its map for later, without internet."""

    def __init__(self):
        super().__init__()
        self.maps = m = maps()
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        def row(*ws):
            r = QtWidgets.QHBoxLayout()
            r.setSpacing(8)
            for w in ws:
                r.addWidget(w)
            lay.addLayout(r)
            return r
        text = QtWidgets.QLabel("Save the map of a site here, while you have internet. Paste its "
                                "coordinates, or drag the map until the cross is on it.")
        text.setWordWrap(True)
        lay.addWidget(text)
        self.place = QtWidgets.QLineEdit()
        self.place.setPlaceholderText("Latitude, longitude   e.g. 46.94800, 7.44740")
        self.place.returnPressed.connect(self.show_place)
        self.b_go = QtWidgets.QPushButton("Show")
        self.b_go.clicked.connect(self.show_place)
        row(self.place, self.b_go)
        self.map = SiteMap(marker=False)
        self.map.setMinimumHeight(280)
        self.map.followed = False
        if self.map.center is None:
            self.map.center, self.map.zoom = world(47.0, 8.0), 6
        self.map.moved.connect(self.show_center)
        lay.addWidget(self.map)
        self.size = QtWidgets.QComboBox()
        for km in (5, 10, 15):
            self.size.addItem("", km)
        self.size.setCurrentIndex(1)
        self.b_save = QtWidgets.QPushButton("Save this area")
        self.b_save.clicked.connect(self.save)
        self.b_delete = QtWidgets.QPushButton("Delete saved maps")
        self.b_delete.clicked.connect(self.delete)
        row(self.size, self.b_save, self.b_delete).addStretch(1)
        self.bar = QtWidgets.QProgressBar()
        self.info = QtWidgets.QLabel()
        self.info.setWordWrap(True)
        lay.addWidget(self.bar)
        lay.addWidget(self.info)
        more = QtWidgets.QLabel(
            "Aerial photos show only with internet, and are included for the USA, France, Belgium, "
            "the Netherlands, Switzerland and most of Germany. For other places, enter the address of a photo service that allows "
            "it, with {z}, {x} and {y}:")
        more.setWordWrap(True)
        more.setObjectName("muted")
        lay.addWidget(more)
        self.own = QtWidgets.QLineEdit(m.own_url)
        self.own.setPlaceholderText("https://…/{z}/{x}/{y}.jpg   (optional)")
        self.credit = QtWidgets.QLineEdit(m.own_credit)
        self.credit.setPlaceholderText("Credit to show")
        self.b_own = QtWidgets.QPushButton("Use")
        self.b_own.clicked.connect(self.use_own)
        row(self.own, self.credit, self.b_own).setStretch(0, 3)
        m.progress.connect(self.refresh)
        self.show_center()
        self.refresh()

    def showEvent(self, ev) -> None:
        for i in range(self.size.count()):
            km = self.size.itemData(i)
            self.size.setItemText(i, f"{km * 0.6214:.0f} mi around it" if units.imperial()
                                  else f"{km} km around it")

    def show_center(self) -> None:
        lat, lon = lat_lon(*self.map.center)
        self.place.setText(f"{lat:.5f}, {lon:.5f}")
        self.b_save.setEnabled(self.map.zoom >= 10 and self.maps.job is None)
        self.b_save.setToolTip("" if self.map.zoom >= 10 else "Zoom in on the site first")

    def show_place(self) -> None:
        pos = parse_place(self.place.text())
        if pos is None:
            self.info.setText("Write the coordinates like this: 46.94800, 7.44740")
            return
        self.info.setText("")
        self.map.zoom = max(13, self.map.zoom)
        self.map.go_to(*pos)

    def save(self) -> None:
        if err := self.maps.save_area(*lat_lon(*self.map.center), self.size.currentData()):
            self.info.setText(err)

    def delete(self) -> None:
        if QtWidgets.QMessageBox.question(
                self, "Saved maps", f"Delete all {len(self.maps.areas)} saved maps? You need "
                "internet to save them again.") == QtWidgets.QMessageBox.StandardButton.Yes:
            self.maps.delete_saved()

    def use_own(self) -> None:
        err = self.maps.set_own(self.own.text(), self.credit.text())
        self.info.setText(err or ("Your photo service is used first."
                                  if self.maps.own_url else "The included services are used."))

    def refresh(self) -> None:
        m, j = self.maps, self.maps.job
        self.bar.setVisible(j is not None)
        if j:
            self.bar.setMaximum(j["n"])
            self.bar.setValue(j["done"])
            self.info.setText(f"Saving… {j['bytes'] / 1e6:.1f} MB" + (
                "  (waits while the stand is armed)" if m.paused else ""))
        else:
            a = m.areas
            have = "" if not a else f"{len(a)} saved area{'s' * (len(a) > 1)}: " + "   ·   ".join(
                f"{x['lat']:.3f}, {x['lon']:.3f} ({x['km']} km, {x.get('when', '')})" for x in a[-5:])
            self.info.setText("\n".join(x for x in (m.message, have) if x))
        self.b_delete.setEnabled(bool(m.areas) or bool(m.message and m.saved_files()))
        self.b_save.setEnabled(j is None and self.map.zoom >= 10)
