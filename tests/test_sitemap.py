"""The offline map, without any internet: the server is played by the test."""
import json
import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PyQt6.QtWidgets")

from staticfire import prefs, sitemap as sm, theme  # noqa: E402

URL = "https://tiles.openfreemap.org/planet/v1/{z}/{x}/{y}.pbf"


def vi(n):
    out = b""
    while True:
        out += bytes([n & 127 | (128 if n > 127 else 0)])
        n >>= 7
        if not n:
            return out


def fld(num, val):
    if isinstance(val, int):
        return vi(num << 3) + vi(val)
    return vi(num << 3 | 2) + vi(len(val)) + val


def zz(n):
    return vi(n * 2 if n >= 0 else -n * 2 - 1)


def tile():
    """A lake over the left half of the tile, and a town."""
    ring = vi(9) + zz(0) + zz(0) + vi(26) + zz(2048) + zz(0) + zz(0) + zz(4096) + zz(-2048) + \
        zz(0) + vi(15)
    water = fld(1, b"water") + fld(2, fld(2, vi(0) + vi(0)) + fld(3, 3) + fld(4, ring)) + \
        fld(3, b"class") + fld(4, fld(1, b"lake")) + fld(5, 4096)
    town = fld(1, b"place") + fld(2, fld(2, vi(0) + vi(0) + vi(1) + vi(1)) + fld(3, 1) + fld(
        4, vi(9) + zz(3000) + zz(1000))) + fld(3, b"class") + fld(3, b"name") + \
        fld(4, fld(1, b"town")) + fld(4, fld(1, "Hügelstadt".encode())) + fld(5, 4096)
    return fld(3, water) + fld(3, town)


@pytest.fixture
def m(tmp_path, monkeypatch):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    theme.apply(app, "light")
    monkeypatch.setattr(prefs, "user_dir", lambda kind: tmp_path / kind)
    asked = []

    def start(self, url, done):
        asked.append(url)
        self.server(url, done)
    monkeypatch.setattr(sm.Maps, "_start", start)
    m = sm.maps()
    m.asked = asked
    m.server = lambda url, done: done(json.dumps({"tiles": [URL]}).encode() if url == sm.TILEJSON
                                      else tile(), "")

    def spin(cond, s=5):
        end = time.time() + s
        while time.time() < end:
            app.processEvents()
            if cond():
                return True
            time.sleep(0.005)
        return False
    m.spin = spin
    yield m
    m.pool.waitForDone(3000)
    app.processEvents()


def test_places_and_tiles():
    assert sm.parse_place("47.5, 8.25") == (47.5, 8.25)
    assert sm.parse_place(" 28.5721° N, 80.648° W ") == (28.5721, -80.648)
    assert sm.parse_place("-33.9 18.4") == (-33.9, 18.4)
    for bad in ("", "Bern", "47.5", "91, 8", "47, 181"):
        assert sm.parse_place(bad) is None, bad
    u, v = sm.world(46.948, 7.4474)
    assert (int(u * 2**14), int(v * 2**14)) == (8530, 5766)
    assert sm.lat_lon(u, v) == pytest.approx((46.948, 7.4474))
    for lat in (0, 47, 60):
        t = sm.area_tiles(lat, 7.4, 15)
        assert len(set(t)) == len(t) < sm.MAX_TILES and t[0][0] == 8 and t[-1][0] == 14
    assert len(sm.area_tiles(80, 0, 100)) > sm.MAX_TILES
    assert {x for _, x, _ in sm.area_tiles(0, 179.99, 5)} >= {0, 2**14 - 1}     # date line


def test_tile_is_read_and_drawn(m):
    t = sm.parse_tile(tile(), 14, 100, 200)
    assert list(t["shapes"]) == [("water", "lake", "area")]
    rank, u, v, text = t["names"][0]
    assert text == "Hügelstadt" and u * 2**14 == pytest.approx(100 + 3000 / 4096)
    img = sm.draw_tile(t, 14, 100, 200, 14, False, 1.0)
    assert img.pixelColor(60, 128).name() == sm.LOOK["water"][0]
    assert img.pixelColor(200, 128).name() == sm.LOOK["land"][0]
    big = sm.draw_tile(t, 15, 200, 400, 14, False, 1.0)            # its upper left quarter
    assert big.pixelColor(250, 250).name() == sm.LOOK["water"][0]
    assert sm.parse_tile(b"", 14, 0, 0) == {"shapes": {}, "names": []}          # open sea
    with pytest.raises(ValueError):
        sm.parse_tile(tile()[:-9], 14, 0, 0)


def test_saved_area_works_without_internet(m):
    assert m.save_area(47.0, 8.0, 5) == "" and m.spin(lambda: m.job is None)
    n = len(sm.area_tiles(47.0, 8.0, 5))
    assert m.message.startswith(f"Saved: {n} map tiles") and len(m.saved_files()) == n
    assert m.asked[0] == sm.TILEJSON and len(m.asked) == n + 1
    assert prefs.load("map")["areas"][0]["km"] == 5
    # the program starts again, without internet
    sm._maps = None
    m2 = sm.maps()
    m2.server = lambda url, done: done(None, "no internet")
    w = sm.SiteMap()
    w.resize(300, 200)
    w.show()
    assert w.center == pytest.approx(sm.world(47.0, 8.0))          # no GPS yet: the saved place
    w.show_position({"lat": 47.0, "lon": 8.0})
    assert m.spin(lambda: w.credits == {sm.MAP_CREDIT})
    colours = {w.grab().toImage().pixelColor(x, y).name() for x in range(0, 300, 9)
               for y in range(80, 180, 9)}
    assert sm.LOOK["water"][0] in colours
    w.show_position({})                                            # GPS lost: the place stays
    assert w.stand == (47.0, 8.0)
    m2.file(14, 8556, 5742).write_bytes(tile()[:-9])               # a damaged file
    m2.parsed.clear()
    m2.images.clear()
    w.set_zoom(14)
    assert m.spin(lambda: not m2.drawing)
    m2.delete_saved()
    assert not m2.saved_files() and not m2.areas
    w.close()


def test_a_bad_download_is_not_called_saved(m):
    good = m.server
    # an outdated address: the server says OK but sends nothing
    m.server = lambda url, done: good(url, done) if url == sm.TILEJSON else done(b"", "")
    m.save_area(47.0, 8.0, 5)
    assert m.spin(lambda: m.job is None) and "empty map" in m.message and not m.areas
    m.server = lambda url, done: done(None, "no internet")
    m.save_area(47.0, 8.0, 5)
    assert m.spin(lambda: m.job is None) and "No connection" in m.message and not m.areas
    # it ends halfway
    count = []

    def dies(url, done):
        count.append(1)
        good(url, done) if len(count) < 20 else done(None, "gone")
    m.server = dies
    m.save_area(47.0, 8.0, 5)
    assert m.spin(lambda: m.job is None) and "Not all" in m.message and not m.areas
    m.server = good
    assert "too large" in m.save_area(80.0, 8.0, 100)
    m.url = "https://elsewhere.example/{z}"
    m.server = lambda url, done: done(json.dumps({"tiles": ["http://elsewhere/{z}"]}).encode(), "")
    m.save_area(47.0, 8.0, 5)
    assert m.spin(lambda: m.job is None) and not m.url and not m.areas


def test_at_most_four_requests_and_none_while_armed(m):
    good, waiting = m.server, []
    m.server = lambda url, done: good(url, done) if url == sm.TILEJSON else \
        waiting.append((url, done))
    m.save_area(47.0, 8.0, 5)
    assert m.spin(lambda: len(waiting) == 4) and len(m.active) == 4
    m.set_paused(True)
    for url, done in waiting[:4]:
        good(url, done)
    assert len(waiting) == 4 and m.job["done"] == 4                # nothing new is asked
    assert m.image(14, 1, 1, False, 1.0) is None and m.photo(15, 17060, 11530) is False
    assert not m.queue
    m.set_paused(False)
    assert len(waiting) == 8
    m.stop_saving()
    assert m.job is None and "Stopped" in m.message


def test_photos_fall_back_to_the_map(m):
    from PyQt6 import QtCore, QtGui

    def jpg(two):
        img = QtGui.QImage(256, 256, QtGui.QImage.Format.Format_RGB32)
        img.fill(QtGui.QColor("#808080"))
        if two:
            for y in range(128):
                for x in range(256):
                    img.setPixelColor(x, y, QtGui.QColor("#205020"))
        b = QtCore.QBuffer()
        b.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
        img.save(b, "PNG")
        return bytes(b.data())
    good, photo = m.server, [jpg(True), ""]
    m.server = lambda url, done: good(url, done) if "openfreemap" in url else done(*photo)
    bern = (16, 34122, 23062)
    assert m.photo(8, 133, 90) is False and not m.asked            # far out: the map
    assert m.photo(*bern) is None and "swisstopo" in m.asked[-1]
    assert m.photo(*bern)[2] == "© swisstopo"
    assert m.photo(16, 40000, 23000) is False                      # no source there: the map
    u, v = sm.world(28.5721, -80.648)
    usa = (18, int(u * 2**18), int(v * 2**18))
    assert m.photo(*usa) is None and "/tile/16/" in m.asked[-1]    # its most detailed, enlarged
    assert m.photo(*usa)[1].width() == 64
    photo[:] = [jpg(False), ""]                                    # plain grey: nothing there
    assert m.photo(16, 34123, 23062) is None and m.photo(16, 34123, 23062) is None
    assert m.photo(16, 34123, 23062) is False                      # both sources tried
    photo[:] = [None, "no internet"]
    assert m.photo(16, 34124, 23062) is None and m.photo(16, 34124, 23062) is False
    n = len(m.asked)
    assert m.photo(16, 34125, 23062) is False and len(m.asked) == n     # not at every redraw
    m.offline_until = 0
    assert m.set_own("http://x/{z}/{x}/{y}", "") and m.set_own("https://x/{z}", "")
    assert m.set_own("https://photos.example/{z}/{x}/{y}?key=a", "Me") == ""
    m.photo(16, 40000, 23000)
    assert m.asked[-1] == "https://photos.example/16/40000/23000?key=a"


def test_settings_panel(m):
    o = sm.OfflineMaps()
    o.show()
    assert not o.b_save.isEnabled()                                # the whole of Europe in view
    o.place.setText("nowhere")
    o.show_place()
    assert "like this" in o.info.text()
    o.place.setText("47.0, 8.0")
    o.show_place()
    assert o.b_save.isEnabled() and o.map.center == pytest.approx(sm.world(47.0, 8.0))
    o.size.setCurrentIndex(0)
    o.b_save.click()
    assert m.spin(lambda: m.job is None) and "1 saved area" in o.info.text()
    assert o.b_delete.isEnabled() and not o.bar.isVisible()
    o.close()


def test_every_photo_service_is_asked_for_the_right_place(m):
    """The towns are in one of the first services tried, and the box of a WMS is the tile's."""
    m.server = lambda url, done: None
    for lat, lon, want in ((52.09, 5.12, "pdok"), (51.05, 3.72, "vlaanderen"), (50.23, 5.34, "wallonie"),
                           (50.94, 6.96, "nrw"), (48.14, 11.57, "bayern"), (52.6, 9.0, "niedersachsen"),
                           (52.4, 13.06, "geobasis-bb"), (48.4, 9.0, "lgl-bw"), (50.6, 9.0, "hessen"),
                           (49.8, 7.3, "rlp"), (51.0, 13.7, "sachsen.de"), (50.9, 11.2, "geoportal-th"),
                           (54.3, 9.6, "gdi-sh"), (53.8, 12.5, "geodaten-mv"), (48.85, 2.35, "geopf"),
                           (46.95, 7.45, "admin.ch"), (35.0, -117.8, "nationalmap")):
        assert any(want in u for u, _, _ in m.sources(lat, lon)[:2]), want
    assert not m.sources(40.4, -3.7)
    url = sm.photo_url("https://a/?b={bbox}", 1, 1, 0)
    assert url == "https://a/?b=0.000,0.000,20037508.343,20037508.343"
    assert m.set_own("https://photos.example/wms?BBOX={bbox}", "") == ""
