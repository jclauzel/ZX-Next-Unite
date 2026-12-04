"""The catalogue routes of the NextSync HTTP bridge (/u/hello, /u/list,
/u/sheet) and the service behind them (zxnu_browse.BrowseService), for ZX Next
Remote's Unite! browser.

The bridge runs in this process on ports of its own (18200 and up) over a fake
adapter; the catalogues are fake sources with controllable delays and
failures, and so is the fetcher of their pictures. No network, no Next, no
application object.

Run with: python test_browse_routes.py
"""
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import zlib

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from PySide6.QtCore import QBuffer, QByteArray, QIODevice         # noqa: E402
from PySide6.QtGui import QImage                                   # noqa: E402

import zxnu_api                                                    # noqa: E402
import zxnu_browse                                                 # noqa: E402
import zxnu_config                                                 # noqa: E402
from zxnu_browse import BrowseError, BrowseService, fold_text      # noqa: E402
from zxnu_http_bridge import BRIDGE_TOKEN_HEADER, NextSyncHttpBridge   # noqa: E402
from zxnu_nextpic import RESERVED, decode_sheet                    # noqa: E402

P_MAIN, P_NOSVC, P_TOKEN, P_SLOW, P_LIMIT, P_VERBOSE = range(18200, 18206)
VERSION = zxnu_config.ZX_NEXT_UNITE_VERSION
LEVEL = [round(v * 255 / 7) for v in range(8)]

ok = True


def check(name, cond, detail=""):
    global ok
    print(("PASS " if cond else "FAIL ") + name + ("  " + str(detail) if detail else ""))
    if not cond:
        ok = False


def http(port, path, headers=None, timeout=30):
    """(status, body, response headers) for one GET against 127.0.0.1:port."""
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def wait_until(fn, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.02)
    return False


class FakeAdapter:
    """No Next is seated. `hold` makes every NextSync command wait on it."""

    def __init__(self, hold=None):
        self.hold = hold
        self.ran = []

    def state(self):
        return {"listening": True, "connected": False, "current": "", "drives": []}

    def run(self, op, a1="", a2="", body=None, timeout=None):
        self.ran.append(op)
        if self.hold is not None:
            self.hold.wait(30)
        return {"ok": False, "http": 503, "error": "no Next is connected"}


class FakeSource:
    """A catalogue as a callable (mode, q): its entries after `delay` seconds
    and once `gate` (an Event) is set, or the exception `fail`."""

    def __init__(self, entries, delay=0.0, fail=None, gate=None):
        self.entries, self.delay, self.fail, self.gate = entries, delay, fail, gate
        self.calls = []

    def __call__(self, mode, q):
        self.calls.append((mode, q))
        if self.gate is not None:
            self.gate.wait(30)
        if self.delay:
            time.sleep(self.delay)
        if self.fail is not None:
            raise self.fail
        return [dict(e) for e in self.entries]


class ObjectSource:
    """The other shape a source may have: latest(), random(), search(q)."""

    def __init__(self, entries):
        self.entries, self.calls = entries, []

    def latest(self):
        self.calls.append(("latest", ""))
        return [dict(e) for e in self.entries]

    def random(self):
        self.calls.append(("random", ""))
        return [dict(e) for e in reversed(self.entries)]

    def search(self, q):
        self.calls.append(("search", q))
        return [dict(e) for e in self.entries if q.lower() in e["title"].lower()]


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def colour_of(entry_id):
    """The one colour of an entry's fake picture: three 3-bit levels, never one
    of the two the Next's palette may not hold (green is 1 at the least)."""
    crc = zlib.crc32(str(entry_id).encode())
    return (crc % 8, 1 + (crc >> 3) % 7, (crc >> 6) % 8)


def picture_file(entry_id):
    """A PNG of 8 x 6 in that colour."""
    r, g, b = (LEVEL[v] for v in colour_of(entry_id))
    img = QImage(8, 6, QImage.Format_RGB32)
    img.fill(0xFF000000 | (r << 16) | (g << 8) | b)
    held = QByteArray()
    buf = QBuffer(held)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    return bytes(held.data())


class FakePictures:
    """The pictures, as a callable (entry) like zxnu_browse.fetch_picture: a
    PNG of the entry's own colour. An id in `none` has no picture (None), one
    in `fail` raises, one in `junk` is not a picture; an id in `slow` waits
    for `gate` first (every id does when `slow` is None); `delay` is slept by
    all. `calls` lists the ids asked for, `most` is the most asked at once."""

    def __init__(self, none=(), fail=(), junk=(), slow=(), gate=None, delay=0.0):
        self.none, self.fail, self.junk, self.slow = none, fail, junk, slow
        self.gate, self.delay = gate, delay
        self.calls, self.entries = [], []
        self.active = self.most = 0
        self.lock = threading.Lock()

    def __call__(self, entry):
        with self.lock:
            self.calls.append(entry["id"])
            self.entries.append(entry)
            self.active += 1
            self.most = max(self.most, self.active)
        try:
            if self.gate is not None and (self.slow is None or entry["id"] in self.slow):
                self.gate.wait(30)
            if self.delay:
                time.sleep(self.delay)
            if entry["id"] in self.fail:
                raise OSError("HTTP Error 404: Not Found")
            if entry["id"] in self.none:
                return None
            if entry["id"] in self.junk:
                return b"<html>not a picture</html>"
            return picture_file(entry["id"])
        finally:
            with self.lock:
                self.active -= 1


# No service of this file reaches the network for a picture: one made without
# a fetcher of its own gets this one. The real fetch_picture is kept for the
# phase that checks its requests (with zxnu_api faked).
REAL_FETCH_PICTURE = zxnu_browse.fetch_picture
DEFAULT_PICTURES = FakePictures()
zxnu_browse.fetch_picture = DEFAULT_PICTURES


# ---- the known catalogue: 13 GetIt + 8 ZXDB + 6 zxArt = 27 entries ----------
E_ACUTE, E_DIAERESIS = chr(0xE9), chr(0xEB)
ACCENTS = (f"  Caf{E_ACUTE}  {chr(0x201C)}No{E_DIAERESIS}l{chr(0x201D)} {chr(0x2013)} "
           f"{chr(0xA9)} 2026\t{chr(0x2026)} {chr(0x416)}x ")
ACCENTS_FOLDED = b'Cafe "Noel" - \x7f 2026 ... ?x'
SIXTY = "0123456789" * 6


def getit_entries():
    out = [{"id": "022dd3", "title": "Santa & The Magic Wagon",
            "author": "Hi8Bytes - Julien Clauzel", "category": "Game", "size": "364KB",
            "picture_url": "https://zxnext.uk/nx/022dd3/i/", "has_picture": True},
           {"id": "aa0001", "title": ACCENTS, "author": f"Jos{E_ACUTE}", "category": "Demo",
            "size": "12KB", "picture_url": "u", "has_picture": True},
           {"id": "aa0002", "title": SIXTY, "author": "A" * 30, "category": "SysTool-long",
            "size": "123456789KB", "picture_url": "u", "has_picture": True}]
    out += [{"id": f"g{i:05}", "title": f"GetIt game {i}", "author": "Someone",
             "category": "Game", "size": f"{i}KB", "picture_url": "u", "has_picture": True}
            for i in range(3, 13)]
    return out


def zxdb_entries():
    out = [{"id": "0046485", "title": "Atlantis", "author": "Daleman",
            "category": "Arcade Game", "year": "2026", "has_picture": None}]
    out += [{"id": f"00{i:05}", "title": f"ZXDB game {i}", "author": "Publisher",
             "category": "Adventure", "year": 1984 + i, "has_picture": None}
            for i in range(1, 8)]
    return out


def zxart_entries():
    return [{"id": "606941", "title": "Go 9x9 for ZX Spectrum Next", "year": 2026,
             "rating": 39, "picture_url": "u", "has_picture": True},
            {"id": "z1", "title": "No picture one", "year": 1991, "rating": 50,
             "has_picture": False},
            {"id": "z2", "title": "Santa demo", "year": "1999", "rating": None,
             "category": "demo (#1)", "picture_url": "u", "has_picture": True},
            {"id": "z3", "title": "No picture two", "has_picture": False},
            {"id": "z4", "title": "Pic four", "year": "", "rating": 0, "picture_url": "u",
             "has_picture": True},
            {"id": "z5", "title": "Pic five", "year": "abcd", "picture_url": "u",
             "has_picture": True}]


def make_service(**kw):
    src = {"getit": FakeSource(getit_entries()), "zxdb": FakeSource(zxdb_entries()),
           "zxart": FakeSource(zxart_entries())}
    kw.setdefault("pictures", FakePictures())
    return BrowseService(sources=src, first_token=kw.pop("first_token", 0x1234), **kw), src


def start(port, service, **kw):
    bridge = NextSyncHttpBridge(kw.pop("adapter", None) or FakeAdapter(), port=port,
                                browse_service=service, **kw)
    okd, err = bridge.start()
    check(f"bridge on {port} started", okd, err)
    return bridge


def field(text, length):
    return text + bytes(length - len(text))


def record(flags, source, rating, title, author=b"", category=b"", size=b"", year=0):
    """A 96-byte record assembled by hand, for comparison."""
    return (bytes((flags, source, rating, 0)) + field(title, 48) + field(author, 24)
            + field(category, 10) + field(size, 8) + year.to_bytes(2, "little"))


def records_of(body):
    return [body[16 + 96 * k:16 + 96 * (k + 1)] for k in range((len(body) - 16) // 96)]


# =====================================================================
def phase_folding():
    print("=== text folding ===")
    check("accents, quotes, dash, (c), white space, the unknown",
          fold_text(ACCENTS).encode("latin-1") == ACCENTS_FOLDED, repr(fold_text(ACCENTS)))
    check("the copyright sign is character 127", fold_text(chr(0xA9)) == "\x7f")
    check("a real character 127 is not passed off as one", fold_text("a\x7fb") == "a?b")
    check("control characters", fold_text("a\x01b\x00c") == "a?b?c")
    check("newlines and tabs are one space", fold_text("a\r\n\t b") == "a b")
    check("a non-breaking space is a space", fold_text(f"a{chr(0xA0)}b") == "a b")
    check("ligatures and fractions decompose",
          fold_text(f"{chr(0xFB01)}n {chr(0xBD)}") == "fin 1/2", repr(fold_text(f"{chr(0xFB01)}n {chr(0xBD)}")))
    check("every dash and quote",
          fold_text("".join(chr(c) for c in (0x2010, 0x2014, 0x2212, 0x2018, 0x2019, 0xAB, 0xBB)))
          == "---''\"\"")
    check("Cyrillic is question marks", fold_text(chr(0x416) + chr(0x43A)) == "??")
    check("the tilde stays, ASCII is untouched", fold_text("~ A-z {0} |") == "~ A-z {0} |")
    check("None and numbers", fold_text(None) == "" and fold_text(42) == "42")
    check("cut with no ellipsis", fold_text("abcdefgh", 5) == "abcde")
    check("no space left at the cut", fold_text("abcd efgh", 5) == "abcd")
    check("the cut counts folded characters", fold_text(f"{E_ACUTE}" * 10, 4) == "eeee")
    f = zxnu_browse._field(SIXTY, 48)
    check("a field holds capacity - 1 characters and ends with a NUL",
          len(f) == 48 and f == SIXTY[:47].encode() + b"\x00", f)
    check("an empty field is all NULs", zxnu_browse._field("", 8) == bytes(8))
    fw = zxnu_browse._field_words
    check("a label too long is cut after its last whole word",
          fw("Arcade Game", 10) == b"Arcade\x00\x00\x00\x00" and fw("Arcade Game: Maze", 10) == b"Arcade\x00\x00\x00\x00")
    check("a label that fits is whole, to the last character of the field",
          fw("Adventure", 10) == b"Adventure\x00" and fw("demo (#1)", 10) == b"demo (#1)\x00")
    check("the cut leaves no punctuation at its end",
          fw("Sport: Action", 10) == b"Sport\x00\x00\x00\x00\x00")
    check("a first word too long by itself is cut like any field",
          fw("SysTool-long", 10) == b"SysTool-l\x00" and fw("", 10) == bytes(10))


def phase_hello_and_no_service():
    print("=== /u/hello, and a bridge with no service ===")
    service, _src = make_service()
    bridge = start(P_MAIN, service)
    try:
        st, body, hd = http(P_MAIN, "/u/hello")
        check("hello, text", st == 200 and body == f"OK unite-browser 1 {VERSION}\n".encode(),
              (st, body))
        check("hello is text/plain", hd.get("Content-Type", "").startswith("text/plain"), hd)
        st, body, hd = http(P_MAIN, "/u/hello?json=1")
        check("hello, JSON", st == 200 and json.loads(body) ==
              {"ok": True, "service": "unite-browser", "protocol": 1, "version": VERSION}, body)
        st, body, _ = http(P_MAIN, "/u/hello", {"Accept": "application/json"})
        check("hello, JSON by the Accept header", st == 200 and json.loads(body)["protocol"] == 1)
        st, body, _ = http(P_MAIN, "/help")
        check("the help text names the routes",
              b"/u/hello" in body and b"/u/list" in body and b"/u/sheet" in body)
        st, body, _ = http(P_MAIN, "/u/nothing")
        check("an unknown /u/ path is a plain 404", st == 404, st)
    finally:
        bridge.stop()

    bridge = start(P_NOSVC, None)
    try:
        for path in ("/u/hello", "/u/list?mode=latest", "/u/list", "/u/sheet?t=1", "/u/sheet"):
            st, body, _ = http(P_NOSVC, path)
            check(f"no service: {path} -> 501",
                  st == 501 and body == b"ERR this bridge has no catalogue service\n", (st, body))
        st, body, _ = http(P_NOSVC, "/u/list?mode=latest&json=1")
        check("no service: the JSON shape", st == 501 and json.loads(body) ==
              {"ok": False, "error": "this bridge has no catalogue service", "status": 501}, body)
        st, body, _ = http(P_NOSVC, "/status?json=1")
        check("no service: the other routes are as before", st == 200 and b'"ok": true' in body)
    finally:
        bridge.stop()


def phase_list():
    print("=== /u/list: the compact body, the JSON twin, paging, the 400s ===")
    service, src = make_service()
    bridge = start(P_MAIN, service)
    saved = (zxnu_config.ZX_NEXT_UNITE_ZXDB_ENABLE_DOWNLOAD_BUTTONS,
             zxnu_config.ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS)
    try:
        zxnu_config.ZX_NEXT_UNITE_ZXDB_ENABLE_DOWNLOAD_BUTTONS = False
        zxnu_config.ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS = False
        st, body, hd = http(P_MAIN, "/u/list?mode=latest")
        check("page 1: 200, 16 + 12 * 96 = 1168 bytes", st == 200 and len(body) == 1168,
              (st, len(body)))
        check("page 1: application/octet-stream with a Content-Length",
              hd.get("Content-Type") == "application/octet-stream"
              and hd.get("Content-Length") == "1168", hd)
        # UL, version 1, complete, 12 records, page 1 of 3, no failure, 27 entries,
        # t = 0x1234, nothing pending, records of 96, two zero bytes.
        want = bytes((0x55, 0x4C, 1, 0, 12, 1, 3, 0, 27, 0, 0x34, 0x12, 0, 96, 0, 0))
        check("page 1: the header, byte for byte", body[:16] == want, body[:16].hex())
        recs = records_of(body)
        want = (b"\x03\x00\xff\x00" + b"Santa & The Magic Wagon" + bytes(25)
                + b"Hi8Bytes - Julien Clauz" + bytes(1) + b"Game" + bytes(6)
                + b"364KB" + bytes(3) + bytes(2))
        check("record 0, byte for byte (GetIt: picture + download, no rating, no year)",
              len(want) == 96 and recs[0] == want, recs[0])
        check("record 1: the title with accents, folded",
              recs[1] == record(0x03, 0, 255, ACCENTS_FOLDED, b"Jose", b"Demo", b"12KB"), recs[1])
        check("record 2: 60 characters cut to 47, every field cut to its capacity - 1",
              recs[2] == record(0x03, 0, 255, SIXTY[:47].encode(), b"A" * 23, b"SysTool-l",
                                b"1234567"), recs[2])
        check("every text field ends with a NUL",
              all(r[51] == 0 and r[75] == 0 and r[85] == 0 and r[93] == 0 for r in recs))

        st, body2, _ = http(P_MAIN, "/u/list?mode=latest&page=2")
        recs = records_of(body2)
        check("page 2: 12 records, page 2 of 3, the same t",
              st == 200 and body2[:16] == bytes((0x55, 0x4C, 1, 0, 12, 2, 3, 0, 27, 0, 0x34, 0x12,
                                                 0, 96, 0, 0)), body2[:16].hex())
        check("page 2: record 0 is the 13th GetIt entry",
              recs[0] == record(0x03, 0, 255, b"GetIt game 12", b"Someone", b"Game", b"12KB"))
        check("ZXDB: picture not known yet (bit 3), no download, a year, category cut at a word",
              recs[1] == record(0x08, 1, 255, b"Atlantis", b"Daleman", b"Arcade", b"", 2026),
              recs[1])
        check("ZXDB: a year given as a number", recs[2][94:96] == (1985).to_bytes(2, "little"))
        check("zxArt: a rating of 3.9 stars is 39, a picture, no download",
              recs[9] == record(0x01, 2, 39, b"Go 9x9 for ZX Spectrum Next", year=2026), recs[9])
        check("zxArt: no rating is 255, the genre is the category",
              recs[10] == record(0x01, 2, 255, b"Santa demo", category=b"demo (#1)", year=1999),
              recs[10])
        check("zxArt: a rating of 0 is 0, an empty year is 0",
              recs[11] == record(0x01, 2, 0, b"Pic four"), recs[11])

        st, body3, _ = http(P_MAIN, "/u/list?mode=latest&page=3")
        recs = records_of(body3)
        check("page 3: the last, short page", st == 200 and len(body3) == 16 + 3 * 96
              and body3[4:7] == bytes((3, 3, 3)), (st, len(body3), body3[:16].hex()))
        check("page 3: a year that is not one is 0", recs[0] == record(0x01, 2, 255, b"Pic five"))
        check("entries known to have no picture are the last of the whole list",
              recs[1] == record(0x00, 2, 50, b"No picture one", year=1991)
              and recs[2] == record(0x00, 2, 255, b"No picture two"), recs[1:])
        st, body4, _ = http(P_MAIN, "/u/list?mode=latest&page=4")
        check("a page past the end: the header alone, count 0",
              st == 200 and body4 == bytes((0x55, 0x4C, 1, 0, 0, 4, 3, 0, 27, 0, 0x34, 0x12,
                                            0, 96, 0, 0)), (st, body4.hex()))
        st, bodyn, _ = http(P_MAIN, "/u/list?mode=latest&n=5&page=6")
        check("n=5: 6 pages, the last holds 2", st == 200 and bodyn[4:7] == bytes((2, 6, 6))
              and len(bodyn) == 16 + 2 * 96, bodyn[:16].hex())
        st, bodyn, _ = http(P_MAIN, "/u/list?mode=latest&n=1")
        check("n=1: one record, 27 pages", st == 200 and len(bodyn) == 112
              and bodyn[4:7] == bytes((1, 1, 27)), bodyn[:16].hex())
        st, bodyp, _ = http(P_MAIN, "/u/list?mode=latest&n=1&page=300")
        check("page and pages are capped at 255 in the header",
              st == 200 and bodyp[4:7] == bytes((0, 255, 27)), bodyp[:16].hex())
        check("all of it from ONE question to each source",
              [len(s.calls) for s in src.values()] == [1, 1, 1], [s.calls for s in src.values()])

        # ---- the download flag follows the app's switches, read when asked ----
        zxnu_config.ZX_NEXT_UNITE_ZXDB_ENABLE_DOWNLOAD_BUTTONS = True
        recs = records_of(http(P_MAIN, "/u/list?mode=latest&page=2")[1])
        check("ZXDB switch on: download offered (0x08 -> 0x0A), zxArt untouched",
              recs[1][0] == 0x0A and recs[9][0] == 0x01 and recs[0][0] == 0x03, recs[1][0])
        zxnu_config.ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS = True
        recs = records_of(http(P_MAIN, "/u/list?mode=latest&page=2")[1])
        check("zxArt switch on: download offered (0x01 -> 0x03)",
              recs[9][0] == 0x03 and recs[1][0] == 0x0A, recs[9][0])
        j = json.loads(http(P_MAIN, "/u/list?mode=latest&page=2&json=1")[1])
        check("the JSON twin says the same",
              [e["download"] for e in j["entries"][:2]] == [True, True]
              and j["entries"][9]["download"] is True)
        zxnu_config.ZX_NEXT_UNITE_ZXDB_ENABLE_DOWNLOAD_BUTTONS = False
        zxnu_config.ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS = False
        recs = records_of(http(P_MAIN, "/u/list?mode=latest&page=2")[1])
        check("both switches off again: no download for ZXDB and zxArt, GetIt always",
              recs[1][0] == 0x08 and recs[9][0] == 0x01 and recs[0][0] == 0x03)

        # ---- the JSON twin ----
        st, body, hd = http(P_MAIN, "/u/list?mode=latest&json=1")
        j = json.loads(body)
        check("JSON: the envelope", st == 200 and hd.get("Content-Type", "").startswith(
            "application/json") and {k: j[k] for k in j if k != "entries"} ==
            {"ok": True, "state": "complete", "t": 0x1234, "page": 1, "pages": 3, "total": 27,
             "sources": {"getit": "ok", "zxdb": "ok", "zxart": "ok"}}, {k: j[k] for k in j if k != "entries"})
        check("JSON: entry 0", j["entries"][0] ==
              {"i": 0, "source": "getit", "id": "022dd3", "title": "Santa & The Magic Wagon",
               "author": "Hi8Bytes - Julien Clauzel", "category": "Game", "size": "364KB",
               "year": 0, "rating": None, "picture": True, "download": True}, j["entries"][0])
        check("JSON: titles are the source's own text, not folded",
              j["entries"][1]["title"] == ACCENTS and j["entries"][2]["title"] == SIXTY)
        j = json.loads(http(P_MAIN, "/u/list?mode=latest&json=1&page=2&n=12")[1])
        check("JSON page 2: i runs on from 12", [e["i"] for e in j["entries"]] == list(range(12, 24)))
        check("JSON: ZXDB picture is null, year a number",
              j["entries"][1]["picture"] is None and j["entries"][1]["year"] == 2026
              and j["entries"][1]["download"] is False, j["entries"][1])
        check("JSON: zxArt rating in tenths", j["entries"][9]["rating"] == 39
              and j["entries"][9]["picture"] is True)
        j = json.loads(http(P_MAIN, "/u/list?mode=latest&json=1&page=3")[1])
        check("JSON: picture false for an entry with none",
              [e["picture"] for e in j["entries"]] == [True, False, False])
        j = json.loads(http(P_MAIN, "/u/list?mode=latest&json=1&page=9")[1])
        check("JSON: a page past the end has no entry",
              j["ok"] and j["entries"] == [] and j["page"] == 9 and j["total"] == 27, j)

        # ---- 400 ----
        for path, word in (("/u/list", "mode"), ("/u/list?mode=newest", "mode"),
                           ("/u/list?mode=search&q=ab", "3 characters"),
                           ("/u/list?mode=search", "3 characters"),
                           ("/u/list?mode=search&q=" + "x" * 65, "64 characters"),
                           ("/u/list?mode=latest&n=0", "bad n"), ("/u/list?mode=latest&n=13", "bad n"),
                           ("/u/list?mode=latest&n=x", "bad n"), ("/u/list?mode=latest&n=-1", "bad n"),
                           ("/u/list?mode=latest&page=0", "bad page"),
                           ("/u/list?mode=latest&page=1.5", "bad page"),
                           ("/u/list?mode=latest&t=0", "bad t"), ("/u/list?mode=latest&t=65536", "bad t"),
                           ("/u/list?mode=latest&t=abc", "bad t"),
                           ("/u/list?mode=newest&t=4660", "mode")):
            st, body, _ = http(P_MAIN, path)
            check(f"400: {path[:44]}", st == 400 and body.startswith(b"ERR ") and word.encode() in body,
                  (st, body))
        st, body, _ = http(P_MAIN, "/u/list?mode=search&q=ab&json=1")
        j = json.loads(body)
        check("400: the JSON error shape", st == 400 and j["ok"] is False and j["status"] == 400
              and "3 characters" in j["error"], body)
        st, body, _ = http(P_MAIN, "/u/list?mode=latest&session=zz")
        check("a malformed session selector is still refused by its own hook",
              st == 400 and b"bad session selector" in body, (st, body))
        st, body, _ = http(P_MAIN, "/u/list?mode=latest&session=7")
        check("a session selector's value is not looked at (no Next is needed)",
              st == 200 and len(body) == 1168, (st, len(body)))
    finally:
        (zxnu_config.ZX_NEXT_UNITE_ZXDB_ENABLE_DOWNLOAD_BUTTONS,
         zxnu_config.ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS) = saved
        bridge.stop()


def phase_tokens():
    print("=== result tokens: re-read, 410, the join, the cap, the expiry ===")
    clock = Clock()
    service, src = make_service(clock=clock)
    calls = lambda: [len(s.calls) for s in src.values()]          # noqa: E731
    bridge = start(P_MAIN, service)
    try:
        b1 = http(P_MAIN, "/u/list?mode=latest")[1]
        t1 = int.from_bytes(b1[10:12], "little")
        check("the first token is the one the service was told to start at", t1 == 0x1234, t1)
        st, b2, _ = http(P_MAIN, f"/u/list?mode=latest&t={t1}")
        check("the same t reads the same result again", st == 200 and b2 == b1 and calls() == [1, 1, 1])
        st, b2, _ = http(P_MAIN, f"/u/list?t={t1}&page=2")
        check("with t the mode may be left out", st == 200 and b2[5] == 2 and b2[10:12] == b1[10:12])
        st, body, _ = http(P_MAIN, "/u/list?mode=latest&t=999")
        check("an unknown t -> 410", st == 410 and body == b"ERR result expired\n", (st, body))
        st, body, _ = http(P_MAIN, "/u/list?mode=latest&t=999&json=1")
        check("410, the JSON shape", st == 410 and json.loads(body) ==
              {"ok": False, "error": "result expired", "status": 410}, body)

        clock.t += 59
        b2 = http(P_MAIN, "/u/list?mode=latest")[1]
        check("Latest with no t, 59 s later: joins the result, asks no source",
              b2[10:12] == b1[10:12] and calls() == [1, 1, 1], calls())
        clock.t += 2
        b3 = http(P_MAIN, "/u/list?mode=latest")[1]
        t3 = int.from_bytes(b3[10:12], "little")
        check("Latest with no t, 61 s after it was made: a new result",
              t3 == t1 + 1 and calls() == [2, 2, 2], (t3, calls()))
        st, b2, _ = http(P_MAIN, f"/u/list?mode=latest&t={t1}")
        check("the older result is still there under its t", st == 200 and b2 == b1)

        clock.t += 1                     # t1 is now the least recently used of all
        ta = int.from_bytes(http(P_MAIN, "/u/list?mode=random")[1][10:12], "little")
        tb = int.from_bytes(http(P_MAIN, "/u/list?mode=random")[1][10:12], "little")
        check("Random never joins: two results, the sources asked twice",
              ta != tb and len({t1, t3, ta, tb}) == 4 and calls() == [4, 4, 4], (ta, tb, calls()))
        check("Random was asked as random", src["getit"].calls[-1] == ("random", ""))

        s1 = http(P_MAIN, "/u/list?mode=search&q=Santa")[1]
        s2 = http(P_MAIN, "/u/list?mode=search&q=%20sAnTa%20")[1]
        check("a search joins the same words whatever their case",
              s1[10:12] == s2[10:12] and calls() == [5, 5, 5], calls())
        check("the sources got the words as typed", src["zxdb"].calls[-1] == ("search", "Santa"))
        s3 = http(P_MAIN, "/u/list?mode=search&q=santas")[1]
        check("other words are another result", s3[10:12] != s1[10:12] and calls() == [6, 6, 6])
        check("a search does not join a Latest", s1[10:12] not in (b1[10:12], b3[10:12]))

        # Held so far: latest x2, random x2, search x2 = 6. Two more fill the store.
        tokens = [t1, t3, ta, tb, int.from_bytes(s1[10:12], "little"),
                  int.from_bytes(s3[10:12], "little")]
        for word in ("seven", "eight"):
            clock.t += 1
            tokens.append(int.from_bytes(
                http(P_MAIN, f"/u/list?mode=search&q={word}")[1][10:12], "little"))
        check("eight results held, eight tokens", len(set(tokens)) == 8, tokens)
        clock.t += 1
        st, _b, _ = http(P_MAIN, f"/u/list?t={tokens[1]}")      # use t3: t1 is now the oldest
        check("a re-read counts as a use", st == 200)
        clock.t += 1
        st, b9, _ = http(P_MAIN, "/u/list?mode=search&q=nine")
        t9 = int.from_bytes(b9[10:12], "little")
        st1, _b, _ = http(P_MAIN, f"/u/list?t={t1}")
        st3, _b, _ = http(P_MAIN, f"/u/list?t={t3}")
        check("a ninth result pushes out the least recently used one (410), not another",
              st == 200 and st1 == 410 and st3 == 200 and t9 not in tokens, (st1, st3, t9))
        check("never more than eight", len(service._results) == 8, len(service._results))

        clock.t += 599
        st, _b, _ = http(P_MAIN, f"/u/list?t={t9}")
        check("599 s after its last use a result is still there", st == 200)
        clock.t += 601
        st, body, _ = http(P_MAIN, f"/u/list?t={t9}")
        check("601 s after its last use it is forgotten: 410",
              st == 410 and not service._results, (st, len(service._results)))
    finally:
        bridge.stop()

    svc = BrowseService(sources={"getit": FakeSource([])}, first_token=65535)
    a, b = svc.query("random")["t"], svc.query("random")["t"]
    check("tokens are 16 bits and wrap to 1, never 0", (a, b) == (65535, 1), (a, b))
    svc = BrowseService(sources={"getit": FakeSource([])}, first_token=3)
    held = [svc.query("random")["t"] for _ in range(3)]
    svc._token = 2                       # the counter comes round to tokens still held
    check("a token a result still holds is not given to another",
          svc.query("random")["t"] == 6 and held == [3, 4, 5], held)
    t = BrowseService(sources={"getit": FakeSource([])}).query("random")["t"]
    check("with no start given the first token is still 1..65535", 1 <= t <= 65535, t)
    try:
        BrowseService(sources={"amazon": FakeSource([])})
        check("an unknown source name is refused", False)
    except ValueError:
        check("an unknown source name is refused", True)


def phase_failed_source():
    print("=== a source that fails is flagged, never an empty answer ===")
    logs = []
    src = {"getit": FakeSource(getit_entries()),
           "zxdb": FakeSource([], fail=ValueError("Expecting value: line 1 column 1")),
           "zxart": ObjectSource(zxart_entries())}
    service = BrowseService(sources=src, first_token=5)
    bridge = start(P_MAIN, service, log=logs.append)
    try:
        st, body, _ = http(P_MAIN, "/u/list?mode=latest&page=2")
        check("complete, ZXDB's bit set in the failed byte, nothing pending",
              st == 200 and body[3] == 0 and body[7] == 0x02 and body[12] == 0, body[:16].hex())
        check("the others are listed: 13 + 6 = 19", body[8:10] == (19).to_bytes(2, "little")
              and body[4] == 7 and records_of(body)[1][1] == 2, body[:16].hex())
        j = json.loads(http(P_MAIN, "/u/list?t=5&json=1")[1])
        check("JSON says which", j["sources"] == {"getit": "ok", "zxdb": "failed", "zxart": "ok"}
              and j["state"] == "complete" and j["total"] == 19, j["sources"])
        check("the bridge's log names the failure, once",
              len([ln for ln in logs if "/u/list: zxdb did not answer" in ln
                   and "ValueError" in ln]) == 1, [ln for ln in logs if "zxdb" in ln])
        check("a source given as an object was asked through its methods",
              src["zxart"].calls == [("latest", "")], src["zxart"].calls)
        t1 = int.from_bytes(body[10:12], "little")
        b2 = http(P_MAIN, "/u/list?mode=latest")[1]
        check("a result with a failed source is not joined: asking again asks the sources again",
              int.from_bytes(b2[10:12], "little") != t1 and len(src["getit"].calls) == 2)
        src["zxdb"].fail = None
        src["zxdb"].entries = zxdb_entries()
        b3 = http(P_MAIN, "/u/list?mode=latest")[1]
        check("and when the source is back the list is whole",
              b3[7] == 0 and b3[8:10] == (27).to_bytes(2, "little"), b3[:16].hex())
        j = json.loads(http(P_MAIN, "/u/list?mode=search&q=santa&json=1&page=2")[1])
        check("an object source's search(q) is used for a search",
              ("search", "santa") in src["zxart"].calls
              and [e["title"] for e in j["entries"] if e["source"] == "zxart"] == ["Santa demo"])
    finally:
        bridge.stop()

    everything = {n: FakeSource([], fail=OSError("no network")) for n in ("getit", "zxdb", "zxart")}
    snap = BrowseService(sources=everything).query("latest")
    body = BrowseService(sources=everything).page_bytes(snap)
    check("every source failed: complete, three bits, no entry - and not an error",
          snap["state"] == "complete" and body[7] == 0x07 and body[4] == 0 and len(body) == 16
          and sorted(snap["errors"]) == ["getit", "zxart", "zxdb"], body.hex())
    snap = BrowseService(sources={"zxart": FakeSource(zxart_entries())}).query("latest")
    check("a service with one source lists that source alone",
          snap["sources"] == {"zxart": "ok"} and len(snap["entries"]) == 6)
    try:
        BrowseService(sources={}).query("sideways")
        check("the service itself refuses a bad mode with 400", False)
    except BrowseError as ex:
        check("the service itself refuses a bad mode with 400", ex.http_status == 400)


def phase_slow_source():
    print("=== a slow source: pending, then complete, the indices kept ===")
    gate = threading.Event()
    src = {"getit": FakeSource(getit_entries()), "zxdb": FakeSource(zxdb_entries(), delay=0.3),
           "zxart": FakeSource(zxart_entries(), gate=gate)}
    service = BrowseService(sources=src, first_token=100)
    bridge = start(P_SLOW, service)
    try:
        t0 = time.monotonic()
        st, b1, _ = http(P_SLOW, "/u/list?mode=search&q=santa&page=2")
        took = time.monotonic() - t0
        check("the first answer comes about 2 s after the first source answered",
              st == 200 and 1.7 <= took <= 3.2, round(took, 2))
        check("it is pending, with zxArt's bit in the pending byte and none failed",
              b1[3] == 1 and b1[12] == 0x04 and b1[7] == 0, b1[:16].hex())
        check("it lists the fast sources' entries: 13 + 8 = 21",
              b1[8:10] == (21).to_bytes(2, "little") and b1[4] == 9 and b1[5:7] == bytes((2, 2)),
              b1[:16].hex())
        j1 = json.loads(http(P_SLOW, "/u/list?t=100&json=1&page=2")[1])
        check("JSON: pending, zxArt pending",
              j1["state"] == "pending" and j1["sources"]["zxart"] == "pending"
              and j1["sources"]["getit"] == "ok" and j1["total"] == 21, j1["sources"])
        t0 = time.monotonic()
        st, b2, _ = http(P_SLOW, "/u/list?t=100&page=2")
        took = time.monotonic() - t0
        check("asking again while it is pending holds about 2 s, no more",
              st == 200 and b2[3] == 1 and 1.7 <= took <= 3.2, round(took, 2))
        t0 = time.monotonic()
        st, b2w, _ = http(P_SLOW, "/u/list?t=100&page=2&w=0")
        took = time.monotonic() - t0
        check("w=0 answers at once with what there is, still pending",
              st == 200 and b2w == b2 and took < 0.7, round(took, 2))
        check("a w that is not 0..6 is a 400",
              http(P_SLOW, "/u/list?t=100&w=7")[0] == 400 and http(P_SLOW, "/u/list?t=100&w=x")[0] == 400)
        threading.Timer(0.4, gate.set).start()
        t0 = time.monotonic()
        st, b3, _ = http(P_SLOW, "/u/list?t=100&page=2")
        took = time.monotonic() - t0
        check("the answer comes as soon as the last source does, not at the end of the hold",
              st == 200 and took < 1.5, round(took, 2))
        check("now complete: 27 entries, 3 pages, the same t, nothing pending",
              b3[3] == 0 and b3[12] == 0 and b3[8:10] == (27).to_bytes(2, "little")
              and b3[4:7] == bytes((12, 2, 3)) and b3[10:12] == b1[10:12], b3[:16].hex())
        check("the records of the first answer are where they were",
              records_of(b3)[:9] == records_of(b1), "page 2 changed")
        check("the late source's entries come after them, its no-picture ones last",
              [r[4:20].rstrip(b"\x00") for r in records_of(b3)[9:]] ==
              [b"Go 9x9 for ZX Sp", b"Santa demo", b"Pic four"]
              and [r[4:20].rstrip(b"\x00") for r in records_of(http(P_SLOW, "/u/list?t=100&page=3")[1])]
              == [b"Pic five", b"No picture one", b"No picture two"])
        check("each source was asked once", [len(s.calls) for s in src.values()] == [1, 1, 1])
    finally:
        gate.set()
        bridge.stop()

    # The order is the tab's when everything is in before the first answer,
    # whichever source answered first.
    src = {"getit": FakeSource(getit_entries(), delay=0.4), "zxdb": FakeSource(zxdb_entries()),
           "zxart": FakeSource(zxart_entries(), delay=0.2)}
    snap = BrowseService(sources=src).query("latest")
    check("GetIt first even when GetIt answered last",
          snap["state"] == "complete" and [e["source"] for e in snap["entries"]] ==
          ["getit"] * 13 + ["zxdb"] * 8 + ["zxart"] * 6
          and [e["has_picture"] for e in snap["entries"][-2:]] == [False, False])

    # A source that answers after an answer was given out goes after it,
    # whatever its place in the usual order.
    gate = threading.Event()
    src = {"getit": FakeSource(getit_entries(), gate=gate), "zxdb": FakeSource(zxdb_entries()),
           "zxart": FakeSource(zxart_entries())}
    svc = BrowseService(sources=src)
    svc.HOLD_AFTER = 0.3
    snap = svc.query("latest")
    first = [(e["source"], e["id"]) for e in snap["entries"]]
    check("pending without GetIt: ZXDB then zxArt, zxArt's no-picture entries last",
          snap["state"] == "pending" and [s for s, _ in first] == ["zxdb"] * 8 + ["zxart"] * 6
          and first[-2:] == [("zxart", "z1"), ("zxart", "z3")], first[-3:])
    gate.set()
    snap = svc.query("", t=snap["t"])
    after = [(e["source"], e["id"]) for e in snap["entries"]]
    check("GetIt, arriving late, is listed after them: no index changes",
          snap["state"] == "complete" and after[:14] == first and [s for s, _ in after[14:]] == ["getit"] * 13)

    # The limits of the hold.
    gate = threading.Event()
    slow = {n: FakeSource([{"id": n, "title": n}], gate=gate) for n in ("getit", "zxdb", "zxart")}
    svc = BrowseService(sources=slow)
    svc.HOLD_FIRST = 0.6
    t0 = time.monotonic()
    snap = svc.query("latest")
    took = time.monotonic() - t0
    check("no source has answered: the hold is HOLD_FIRST, then pending with no entry",
          snap["state"] == "pending" and snap["entries"] == [] and 0.5 <= took <= 1.5
          and set(snap["sources"].values()) == {"pending"}, round(took, 2))
    t0 = time.monotonic()
    snap = svc.query("latest", t=snap["t"], hold=0)
    check("hold=0 never waits", snap["state"] == "pending" and time.monotonic() - t0 < 0.2)
    svc.SOURCE_TIMEOUT = 0.2
    time.sleep(0.25)
    snap = svc.query("", t=snap["t"])
    check("a source later than SOURCE_TIMEOUT has failed: the result is complete",
          snap["state"] == "complete" and set(snap["sources"].values()) == {"failed"}
          and "no answer after" in snap["errors"]["getit"], snap["sources"])
    gate.set()
    time.sleep(0.2)
    snap = svc.query("", t=snap["t"])
    check("its answer, when it comes at last, changes nothing",
          snap["entries"] == [] and set(snap["sources"].values()) == {"failed"})

    gate = threading.Event()
    slow = {"getit": FakeSource([], fail=OSError("down")), "zxdb": FakeSource(zxdb_entries(), gate=gate)}
    svc = BrowseService(sources=slow)
    svc.HOLD_FIRST, svc.HOLD_AFTER = 0.8, 0.1
    t0 = time.monotonic()
    snap = svc.query("latest")
    took = time.monotonic() - t0
    gate.set()
    check("a failure is not an answer: it does not start the short hold",
          snap["state"] == "pending" and snap["sources"] == {"getit": "failed", "zxdb": "pending"}
          and 0.7 <= took <= 1.6, round(took, 2))


def solid(back, record):
    """The one 3-bit colour a decoded record shows; None when it has no picture
    or shows several."""
    indices = set(record["pixels"] or b"")
    return back["palette"][indices.pop()] if len(indices) == 1 else None


def sheet_ready(port, t, page=1, extra=""):
    return wait_until(lambda: http(port, f"/u/sheet?t={t}&page={page}&w=0{extra}")[1][3:4] == b"\x00")


def phase_sheet():
    print("=== /u/sheet: the prefetch, pending then whole, from=, the JSON twin, the 400s ===")
    gate = threading.Event()
    # Page 2 waits for the gate. One GetIt picture fails, one is not a picture,
    # one ZXDB entry turns out to have none.
    page2 = ("g00012",) + tuple(e["id"] for e in zxdb_entries()) + ("606941", "z2", "z4")
    pics = FakePictures(fail=("g00005",), junk=("g00007",), none=("0000003",), slow=page2, gate=gate)
    service, _src = make_service(pictures=pics)
    bridge = start(P_MAIN, service)
    try:
        st, body, _ = http(P_MAIN, "/u/sheet?t=4660")
        check("a sheet of a result nobody made: 410, like the list's",
              st == 410 and body == b"ERR result expired\n" and pics.calls == [], (st, body))
        st, body, _ = http(P_MAIN, "/u/sheet?t=4660&json=1")
        check("410, the JSON shape", st == 410 and json.loads(body) ==
              {"ok": False, "error": "result expired", "status": 410}, body)

        lst = http(P_MAIN, "/u/list?mode=latest")[1]
        t = int.from_bytes(lst[10:12], "little")
        page1 = [e["id"] for e in getit_entries()[:12]]
        check("serving a page of the list starts fetching its twelve pictures (the prefetch)",
              wait_until(lambda: sorted(pics.calls) == sorted(page1)), pics.calls)
        check("and its pictures only: no other page's", len(pics.calls) == 12)
        check("the fetcher is handed the entry as the result holds it",
              all(set(e) >= {"source", "id", "title", "picture_url", "has_picture"}
                  for e in pics.entries) and pics.entries[0]["source"] == "getit")
        check("the sheet is whole a moment later, with nobody having asked for it",
              wait_until(lambda: service.sheet(t, hold=0)["state"] == "complete"))
        st, body, hd = http(P_MAIN, f"/u/sheet?t={t}&w=0")
        back = decode_sheet(body)
        # US, version 1, the sheet follows, 12 records, page 1, 64 x 48, from 0, 12 cells, t,
        # 512 bytes of palette, zero.
        want = bytes((0x55, 0x53, 1, 0, 12, 1, 64, 48, 0, 12, 0x34, 0x12, 0x00, 0x02, 0, 0))
        check("the sheet: 200, its header byte for byte", st == 200 and body[:16] == want,
              (st, body[:16].hex()))
        check("application/octet-stream with a Content-Length",
              hd.get("Content-Type") == "application/octet-stream"
              and hd.get("Content-Length") == str(len(body)), hd)
        recs = back["records"]
        check("twelve records, cells 0 to 11 in order", [r["cell"] for r in recs] == list(range(12)))
        check("each picture is its entry's, cell by cell",
              all(solid(back, recs[k]) == colour_of(page1[k]) for k in range(12) if k not in (5, 7)),
              [(solid(back, recs[k]), colour_of(page1[k])) for k in range(12)])
        check("a plain picture is coded: 48 bytes for its 3072 pixels",
              all(recs[k]["flags"] == 0x01 and recs[k]["length"] == 48
                  for k in range(12) if k not in (5, 7)), [r["length"] for r in recs])
        check("a picture that could not be fetched is flagged: bit 7, length 0",
              recs[5]["flags"] == 0x80 and recs[5]["length"] == 0 and recs[5]["pixels"] is None, recs[5])
        check("and so is one that is not a picture", recs[7]["flags"] == 0x80 and recs[7]["length"] == 0)
        check("the body is 16 + 512 + twelve records, no more",
              len(body) == 16 + 512 + 12 * 4 + 10 * 48, len(body))
        pal = body[16:528]
        check("the palette: the sixteen reserved entries in place, no first byte 0xE3",
              all(pal[2 * i] == i and pal[2 * i + 1] == (1 if i & 3 else 0) for i in RESERVED)
              and 0xE3 not in pal[0::2])
        st, again, _ = http(P_MAIN, f"/u/sheet?t={t}")
        check("asked again: the same bytes, and no picture is fetched twice",
              st == 200 and again == body and len(pics.calls) == 12, len(pics.calls))
        st, again, _ = http(P_MAIN, f"/u/sheet?t={t}&page=1&n=12&pw=64&ph=48&from=0&w=0")
        check("every parameter at its default value is the same sheet", again == body)

        # ---- from= ----
        st, part, _ = http(P_MAIN, f"/u/sheet?t={t}&from=7&w=0")
        pback = decode_sheet(part)
        check("from=7: the header says so, five records, cells 7 to 11",
              st == 200 and part[:16] == bytes((0x55, 0x53, 1, 0, 5, 1, 64, 48, 7, 12, 0x34, 0x12,
                                                0x00, 0x02, 0, 0))
              and [r["cell"] for r in pback["records"]] == [7, 8, 9, 10, 11], part[:16].hex())
        check("from=7: the same palette, and the bytes the whole sheet ends with",
              part[16:528] == pal and body.endswith(part[528:]))
        st, part, _ = http(P_MAIN, f"/u/sheet?t={t}&from=11&w=0")
        check("from=11: the last cell alone", st == 200 and part[4] == 1 and part[8] == 11
              and decode_sheet(part)["records"][0]["cell"] == 11)

        # ---- pending, then whole ----
        st, lst2, _ = http(P_MAIN, f"/u/list?t={t}&page=2&w=0")
        check("page 2 of the list is served, and its pictures are asked for",
              st == 200 and lst2[4] == 12 and wait_until(lambda: len(pics.calls) > 12), len(pics.calls))
        t0 = time.monotonic()
        st, pend, hd = http(P_MAIN, f"/u/sheet?t={t}&page=2&w=0")
        took = time.monotonic() - t0
        check("its sheet, asked with w=0 while they are fetched: pending, at once, 16 bytes",
              st == 200 and took < 0.7 and pend == bytes((0x55, 0x53, 1, 1, 0, 2, 64, 48, 0, 12,
                                                          0x34, 0x12, 0, 0, 0, 0)),
              (st, round(took, 2), pend.hex()))
        check("a pending answer has its Content-Length too", hd.get("Content-Length") == "16", hd)
        j = json.loads(http(P_MAIN, f"/u/sheet?t={t}&page=2&w=0&json=1")[1])
        check("pending, the JSON twin", j == {"ok": True, "state": "pending", "t": t, "page": 2,
                                              "pw": 64, "ph": 48, "from": 0, "cells": 12, "fetched": 0,
                                              "bytes": 16, "records": []}, j)
        check("four pictures are being fetched at once, and no more: the eight others wait",
              wait_until(lambda: pics.active == 4) and pics.most == 4 and len(pics.calls) == 16,
              (pics.most, pics.active, len(pics.calls)))
        t0 = time.monotonic()
        st, pend2, _ = http(P_MAIN, f"/u/sheet?t={t}&page=2&w=1")
        took = time.monotonic() - t0
        check("w=1 waits a second for it, no more, and says pending",
              st == 200 and pend2 == pend and 0.8 <= took <= 2.0, round(took, 2))
        threading.Timer(0.4, gate.set).start()
        t0 = time.monotonic()
        st, body2, _ = http(P_MAIN, f"/u/sheet?t={t}&page=2")
        took = time.monotonic() - t0
        back2 = decode_sheet(body2)
        check("without w the request waits for the sheet, and answers as soon as it is made",
              st == 200 and back2["state"] == 0 and back2["count"] == 12 and took < 3.0, round(took, 2))
        check("page 2: GetIt's 13th, eight of ZXDB (one without a picture), three of zxArt",
              [solid(back2, r) for r in back2["records"]] ==
              [None if i == "0000003" else colour_of(i) for i in page2],
              [solid(back2, r) for r in back2["records"]])
        check("the entry whose source turned out to list no picture is flagged",
              page2[4] == "0000003" and back2["records"][4]["flags"] == 0x80
              and back2["records"][4]["length"] == 0
              and [r["flags"] for r in back2["records"]].count(0x80) == 1)
        check("page 1's sheet has not changed meanwhile",
              http(P_MAIN, f"/u/sheet?t={t}&w=0")[1] == body)

        # ---- the last page, the JSON twin ----
        st, j3, hd = http(P_MAIN, f"/u/sheet?t={t}&page=3&json=1")
        j3 = json.loads(j3)
        check("page 3 was never listed: asking for its sheet is what starts it",
              st == 200 and hd.get("Content-Type", "").startswith("application/json")
              and j3["state"] == "complete", j3)
        check("JSON: the same facts without the pixels",
              j3 == {"ok": True, "state": "complete", "t": t, "page": 3, "pw": 64, "ph": 48, "from": 0,
                     "cells": 3, "fetched": 3, "bytes": 16 + 512 + 3 * 4 + 48, "records": [
                         {"cell": 0, "flags": 1, "length": 48, "picture": True, "coded": True, "why": ""},
                         {"cell": 1, "flags": 128, "length": 0, "picture": False, "coded": False,
                          "why": "the source lists no picture"},
                         {"cell": 2, "flags": 128, "length": 0, "picture": False, "coded": False,
                          "why": "the source lists no picture"}]}, j3)
        check("an entry known to have no picture is not asked for one",
              "z1" not in pics.calls and "z3" not in pics.calls and pics.calls.count("z5") == 1)
        st, body3, _ = http(P_MAIN, f"/u/sheet?t={t}&page=3&w=0")
        check("the compact form of the same: 3 cells, 3 records, the lengths the JSON gave",
              st == 200 and body3[4] == 3 and body3[9] == 3 and len(body3) == j3["bytes"])
        j1 = json.loads(http(P_MAIN, f"/u/sheet?t={t}&json=1&from=5&w=0")[1])
        check("JSON says why a picture is missing",
              [r["cell"] for r in j1["records"]] == list(range(5, 12))
              and "404" in j1["records"][0]["why"] and "not a picture" in j1["records"][2]["why"]
              and j1["records"][1]["why"] == "", j1["records"][:3])
        st, body9, _ = http(P_MAIN, f"/u/sheet?t={t}&page=9&w=0")
        check("a page past the end: the header and the palette, no record, not an error",
              st == 200 and len(body9) == 528 and body9[:10] == bytes((0x55, 0x53, 1, 0, 0, 9, 64, 48,
                                                                       0, 0)), (st, body9[:16].hex()))
        st, bodyp, _ = http(P_MAIN, f"/u/sheet?t={t}&page=300&w=0")
        check("the page is capped at 255 in the header", st == 200 and bodyp[5] == 255)
        st, body5, _ = http(P_MAIN, f"/u/sheet?t={t}&from=5&page=3&w=0")
        check("from past the page's last cell: no record", st == 200 and body5[4] == 0
              and body5[8] == 5 and body5[9] == 3 and len(body5) == 528)

        # ---- other sizes and other n ----
        before = len(pics.calls)
        st, small, _ = http(P_MAIN, f"/u/sheet?t={t}&pw=32&ph=24&n=5&page=2")
        sback = decode_sheet(small)
        check("pw=32&ph=24&n=5&page=2: entries 5 to 9, 32 x 24 each",
              st == 200 and small[6:8] == bytes((32, 24)) and sback["cells"] == 5
              and [solid(sback, r) for r in sback["records"]] ==
              [None if i in ("g00005", "g00007") else colour_of(i) for i in page1[5:10]]
              and all(len(r["pixels"]) == 32 * 24 for r in sback["records"] if r["picture"]),
              small[:16].hex())
        check("a sheet of another size is another sheet: page 1's is as it was",
              http(P_MAIN, f"/u/sheet?t={t}&w=0")[1] == body and len(pics.calls) == before + 5)
        st, big, _ = http(P_MAIN, f"/u/sheet?t={t}&pw=96&ph=72&page=3")
        check("the largest thumbnail, 96 x 72", st == 200 and big[6:8] == bytes((96, 72))
              and len(decode_sheet(big)["records"][0]["pixels"]) == 6912)
        st, tiny, _ = http(P_MAIN, f"/u/sheet?t={t}&pw=16&ph=16&page=3")
        check("the smallest, 16 x 16", st == 200 and len(decode_sheet(tiny)["records"][0]["pixels"]) == 256)

        # ---- 400 ----
        for path, word in (("/u/sheet", "missing ?t="), ("/u/sheet?page=1", "missing ?t="),
                           ("/u/sheet?t=0", "bad t"), ("/u/sheet?t=65536", "bad t"),
                           ("/u/sheet?t=abc", "bad t"), (f"/u/sheet?t={t}&page=0", "bad page"),
                           (f"/u/sheet?t={t}&page=x", "bad page"), (f"/u/sheet?t={t}&n=0", "bad n"),
                           (f"/u/sheet?t={t}&n=13", "bad n"), (f"/u/sheet?t={t}&pw=15", "bad pw"),
                           (f"/u/sheet?t={t}&pw=97", "bad pw"), (f"/u/sheet?t={t}&pw=6x", "bad pw"),
                           (f"/u/sheet?t={t}&ph=15", "bad ph"), (f"/u/sheet?t={t}&ph=73", "bad ph"),
                           (f"/u/sheet?t={t}&from=12", "bad from"), (f"/u/sheet?t={t}&from=-1", "bad from"),
                           (f"/u/sheet?t={t}&w=7", "bad w"), (f"/u/sheet?t={t}&w=x", "bad w")):
            st, body, _ = http(P_MAIN, path)
            check(f"400: {path[:40]}", st == 400 and body.startswith(b"ERR ") and word.encode() in body,
                  (st, body))
        st, body, _ = http(P_MAIN, f"/u/sheet?t={t}&pw=200&json=1")
        check("400: the JSON error shape", st == 400 and json.loads(body) ==
              {"ok": False, "error": "bad pw (want 16..96)", "status": 400}, body)
        check("a bad number is refused before the result is looked for (400, not 410)",
              http(P_MAIN, "/u/sheet?t=999&pw=5")[0] == 400 and http(P_MAIN, "/u/sheet?t=999")[0] == 410)
        st, body, _ = http(P_MAIN, f"/u/sheet?t={t}&session=zz")
        check("a malformed session selector is refused by its own hook, as on any route",
              st == 400 and b"bad session selector" in body, (st, body))
    finally:
        gate.set()
        bridge.stop()

    # The JSON form of the list is for people and scripts: it starts no picture.
    pics = FakePictures()
    service, _src = make_service(pictures=pics)
    bridge = start(P_MAIN, service)
    try:
        j = json.loads(http(P_MAIN, "/u/list?mode=latest&json=1")[1])
        time.sleep(0.3)
        check("the list asked as JSON fetches no picture", pics.calls == [] and j["t"] == 0x1234)
        st, body, _ = http(P_MAIN, "/u/sheet?t=4660&w=0")
        check("then the sheet's own request starts them, and says pending or whole",
              st == 200 and body[:3] == b"US\x01" and wait_until(lambda: len(pics.calls) == 12),
              (st, len(pics.calls)))
        check("and it is whole soon after", sheet_ready(P_MAIN, 0x1234))
    finally:
        bridge.stop()


def phase_sheet_slow_pictures():
    print("=== a picture that does not come is flagged, and holds up no other ===")
    stuck = threading.Event()
    late = ("022dd3", "aa0001", "aa0002")                # cells 0, 1 and 2 never answer
    pics = FakePictures(slow=late, gate=stuck)
    service, _src = make_service(pictures=pics)
    service.PICTURE_TIMEOUT = 0.6
    service.PICTURE_WORKERS = 2
    bridge = start(P_SLOW, service)
    try:
        t = int.from_bytes(http(P_SLOW, "/u/list?mode=latest")[1][10:12], "little")
        t0 = time.monotonic()
        st, body, _ = http(P_SLOW, f"/u/sheet?t={t}")
        took = time.monotonic() - t0
        back = decode_sheet(body)
        # Two workers: cells 0 and 1 are given up on after 0.6 s, then cell 2 after 0.6 s more.
        check("three pictures never come: the sheet is whole after two timeouts, not never",
              st == 200 and back["state"] == 0 and 1.0 <= took <= 4.0, round(took, 2))
        check("they are flagged, the nine others are there",
              [r["flags"] for r in back["records"]] == [0x80] * 3 + [0x01] * 9,
              [r["flags"] for r in back["records"]])
        check("each of the nine is its entry's picture",
              all(solid(back, back["records"][k]) == colour_of(e["id"])
                  for k, e in enumerate(getit_entries()[:12]) if k >= 3))
        j = json.loads(http(P_SLOW, f"/u/sheet?t={t}&json=1&w=0")[1])
        check("JSON says the picture did not come in time",
              j["records"][0]["why"] == "no picture after 0.6 s" and j["records"][3]["why"] == "", j["records"][0])
        stuck.set()
        time.sleep(0.3)
        check("their answer, when it comes at last, changes nothing: the sheet is kept as made",
              http(P_SLOW, f"/u/sheet?t={t}&w=0")[1] == body and len(pics.calls) == 12)
    finally:
        stuck.set()
        bridge.stop()

    # The pictures of a page are fetched a few at a time, not one after the other.
    pics = FakePictures(delay=0.25)
    service, _src = make_service(pictures=pics)
    t = service.query("latest")["t"]
    t0 = time.monotonic()
    got = service.sheet(t)
    took = time.monotonic() - t0
    check("twelve pictures of 0.25 s each take three rounds of four, not twelve waits",
          got["state"] == "complete" and 0.7 <= took <= 2.2 and pics.most == 4, (round(took, 2), pics.most))

    # The service's own picture fetcher failing in every way at once.
    everything = FakePictures(fail=[e["id"] for e in getit_entries()])
    service, _src = make_service(pictures=everything)
    got = service.sheet(service.query("latest")["t"])
    back = decode_sheet(got["body"])
    check("every picture of a page failed: a whole sheet of twelve flagged cells, and its palette",
          got["state"] == "complete" and [r["flags"] for r in back["records"]] == [0x80] * 12
          and len(got["body"]) == 16 + 512 + 12 * 4 and len(back["palette"]) == 256)


def phase_sheet_of_a_growing_page():
    print("=== a pending result: the sheet is of the page as listed, and is made again when it grew ===")
    gate = threading.Event()
    pics = FakePictures()
    src = {"getit": FakeSource(getit_entries()), "zxdb": FakeSource(zxdb_entries()),
           "zxart": FakeSource(zxart_entries(), gate=gate)}
    service = BrowseService(sources=src, first_token=200, pictures=pics)
    service.HOLD_AFTER = 0.2
    bridge = start(P_SLOW, service)
    try:
        st, lst, _ = http(P_SLOW, "/u/list?mode=latest&page=2")
        check("page 2 of a pending result holds nine entries", st == 200 and lst[3] == 1 and lst[4] == 9,
              lst[:16].hex())
        st, body, _ = http(P_SLOW, "/u/sheet?t=200&page=2")
        back = decode_sheet(body)
        nine = ["g00012"] + [e["id"] for e in zxdb_entries()]
        check("its sheet: nine cells, nine records", st == 200 and back["cells"] == 9
              and [solid(back, r) for r in back["records"]] == [colour_of(i) for i in nine])
        check("nine pictures were fetched", sorted(pics.calls) == sorted(nine), pics.calls)
        gate.set()
        check("the late source answers", wait_until(lambda: service._results[200].complete))
        st, same, _ = http(P_SLOW, "/u/sheet?t=200&page=2&w=0")
        check("until a list hands the new entries out, the sheet is the one of the page as listed",
              st == 200 and same == body)
        st, lst, _ = http(P_SLOW, "/u/list?t=200&page=2")
        check("the list, asked again, now holds twelve", st == 200 and lst[3] == 0 and lst[4] == 12)
        st, body2, _ = http(P_SLOW, "/u/sheet?t=200&page=2")
        back2 = decode_sheet(body2)
        twelve = nine + ["606941", "z2", "z4"]
        check("the page grew: a new sheet of twelve cells",
              st == 200 and back2["cells"] == 12 and back2["count"] == 12
              and [solid(back2, r) for r in back2["records"]] == [colour_of(i) for i in twelve])
        check("the nine pictures it had were not fetched again",
              sorted(pics.calls) == sorted(twelve), pics.calls)
        check("and that sheet is now the page's, asked as often as one likes",
              http(P_SLOW, "/u/sheet?t=200&page=2&w=0")[1] == body2 and len(pics.calls) == 12)
    finally:
        gate.set()
        bridge.stop()


def phase_sheet_service():
    print("=== the service's own sheet(): the expiry, the refusals, the cap, a failure ===")
    clock = Clock()
    pics = FakePictures()
    service, _src = make_service(clock=clock, pictures=pics)
    t = service.query("latest")["t"]
    check("prefetch says it started something", service.prefetch(t, 1, 12) is True)
    check("a prefetch of an unknown result, of a page with no entry or of a bad number: False, no error",
          service.prefetch(999) is False and service.prefetch(t, 9) is False
          and service.prefetch(t, 0) is False and service.prefetch(t, 1, 13) is False
          and service.prefetch(t, 1, 12, 500, 48) is False and service.prefetch(None) is False
          and service.prefetch(t, "x") is False)
    got = service.sheet(t)
    check("sheet() returns the facts and the body",
          got["state"] == "complete" and got["t"] == t and got["cells"] == 12 and got["fetched"] == 12
          and got["page"] == 1 and (got["pw"], got["ph"], got["from"]) == (64, 48, 0)
          and len(got["records"]) == 12 and decode_sheet(got["body"])["count"] == 12)
    check("prefetch and sheet() fetched each picture once", len(pics.calls) == 12, len(pics.calls))
    for args, word in (((t, 0), "bad page"), ((t, 1, 0), "bad n"), ((t, 1, 13), "bad n"),
                       ((t, 1, 12, 15), "bad pw"), ((t, 1, 12, 97), "bad pw"),
                       ((t, 1, 12, 64, 15), "bad ph"), ((t, 1, 12, 64, 73), "bad ph"),
                       ((t, 1, 12, 64, 48, 12), "bad from"), ((t, 1, 12, 64, 48, -1), "bad from"),
                       ((t, "x"), "whole")):
        try:
            service.sheet(*args)
            check(f"sheet{args[1:]} is refused", False)
        except BrowseError as ex:
            check(f"sheet{args[1:]} is refused with 400", ex.http_status == 400 and word in str(ex), ex)
    for bad in (999, None, "4660"):
        try:
            service.sheet(bad)
            check(f"sheet({bad!r}) is refused", False)
        except BrowseError as ex:
            check(f"sheet({bad!r}): 410", ex.http_status == 410)
    clock.t += 599
    check("599 s after its last use the result still has its sheet",
          service.sheet(t, hold=0)["body"] == got["body"])
    clock.t += 599
    check("asking for a sheet is a use of the result: 599 s more and the list is still there",
          service.query("", t=t)["t"] == t)
    clock.t += 601
    try:
        service.sheet(t)
        check("601 s after its last use: 410, the sheet went with the result", False)
    except BrowseError as ex:
        check("601 s after its last use: 410, the sheet went with the result",
              ex.http_status == 410 and not service._results)

    # The sheets held for one result are capped.
    service, _src = make_service(pictures=FakePictures())
    service.MAX_SHEETS = 3
    t = service.query("latest")["t"]
    first = service.sheet(t, 1, 12, 64, 48)["body"]
    for pw in (32, 33, 34):
        service.sheet(t, 1, 12, pw, 24)
    check("never more sheets than the cap for one result", len(service._results[t].sheets) == 3)
    check("the one pushed out is made again when asked, the same bytes",
          service.sheet(t, 1, 12, 64, 48)["body"] == first)

    # A sheet that cannot be made is the service failing: 502, not a hang.
    service, _src = make_service(pictures=FakePictures())
    bridge = start(P_MAIN, service)
    saved = zxnu_browse.nextpic.make_sheet
    try:
        def broken(thumbs, pw, ph):
            raise MemoryError("no room")
        zxnu_browse.nextpic.make_sheet = broken
        t = int.from_bytes(http(P_MAIN, "/u/list?mode=latest")[1][10:12], "little")
        t0 = time.monotonic()
        st, body, _ = http(P_MAIN, f"/u/sheet?t={t}")
        check("the converter failing: 502 with the reason, at once",
              st == 502 and body.startswith(b"ERR the catalogue service failed (")
              and b"no room" in body and time.monotonic() - t0 < 3.0, (st, body))
        st, body, _ = http(P_MAIN, f"/u/list?t={t}")
        check("the list of that result is untouched", st == 200 and len(body) == 1168)
    finally:
        zxnu_browse.nextpic.make_sheet = saved
        bridge.stop()

    # A service that has no sheet (an older one, or another's): 501, the list still served.
    class ListsOnly:
        def __init__(self, inner):
            self.hello, self.query = inner.hello, inner.query
            self.page_json, self.page_bytes = inner.page_json, inner.page_bytes

    bridge = start(P_MAIN, ListsOnly(make_service()[0]))
    try:
        st, body, _ = http(P_MAIN, "/u/list?mode=latest")
        check("a service with no pictures: the list is served all the same", st == 200 and len(body) == 1168)
        st, body, _ = http(P_MAIN, "/u/sheet?t=4660")
        check("and /u/sheet is a 501", st == 501, (st, body))
    finally:
        bridge.stop()


def phase_token_guard():
    print("=== the bearer token guards /u/ routes like the others ===")
    service, _src = make_service()
    bridge = start(P_TOKEN, service, auth_token="S3cret-token")
    try:
        want = f"ERR missing or invalid {BRIDGE_TOKEN_HEADER}\n".encode()
        for path in ("/u/hello", "/u/list?mode=latest", "/u/sheet?t=4660"):
            st, body, _ = http(P_TOKEN, path)
            check(f"no token: {path} -> 401, the bridge's own body", st == 401 and body == want,
                  (st, body))
            st, body, _ = http(P_TOKEN, path, {BRIDGE_TOKEN_HEADER: "wrong"})
            check(f"a wrong token: {path} -> 401", st == 401 and body == want, (st, body))
        st, body, _ = http(P_TOKEN, "/u/list?mode=latest&json=1")
        check("401, the JSON shape", st == 401 and json.loads(body) ==
              {"ok": False, "error": f"missing or invalid {BRIDGE_TOKEN_HEADER}", "status": 401})
        check("a refused request asked the catalogues nothing", not service._results)
        st, body, _ = http(P_TOKEN, "/u/hello", {BRIDGE_TOKEN_HEADER: "S3cret-token"})
        check("the right token: hello", st == 200 and body.startswith(b"OK unite-browser 1 "))
        st, body, _ = http(P_TOKEN, "/u/list?mode=latest", {BRIDGE_TOKEN_HEADER: "S3cret-token"})
        check("the right token: the list", st == 200 and len(body) == 1168)
        st, body, _ = http(P_TOKEN, "/u/sheet?t=4660", {BRIDGE_TOKEN_HEADER: "S3cret-token"})
        check("the right token: the sheet", st == 200 and body[:2] == b"US" and body[3] == 0
              and body[4] == 12, (st, body[:16].hex()))
        st, body, _ = http(P_TOKEN, "/u/sheet?t=4660&json=1")
        check("the sheet without it: 401 still, in the JSON shape",
              st == 401 and json.loads(body)["status"] == 401, (st, body))
    finally:
        bridge.stop()


def phase_connection_limit():
    print("=== /u/ routes take no slot of the connection limit ===")
    hold = threading.Event()
    adapter = FakeAdapter(hold=hold)
    gate = threading.Event()
    src = {"getit": FakeSource(getit_entries(), gate=gate)}
    service = BrowseService(sources=src)
    service.HOLD_FIRST = 1.0
    bridge = start(P_LIMIT, service, adapter=adapter, connection_limit=1)
    done = {}

    def ask(name, path):
        t0 = time.monotonic()
        st, body, _ = http(P_LIMIT, path)
        done[name] = (st, round(time.monotonic() - t0, 2), body[:20])

    try:
        ls = threading.Thread(target=ask, args=("ls", "/ls?path=/"), daemon=True)
        ls.start()
        check("a NextSync route is in flight, holding the one slot",
              wait_until(lambda: adapter.ran == ["ls"] and bridge.inflight == 1), adapter.ran)
        helper = threading.Thread(target=ask, args=("help", "/help"), daemon=True)
        helper.start()
        t0 = time.monotonic()
        st, body, _ = http(P_LIMIT, "/u/hello", timeout=10)
        took = time.monotonic() - t0
        check("/u/hello answers at once all the same", st == 200 and took < 1.0, (st, round(took, 2)))
        lst = threading.Thread(target=ask, args=("list", "/u/list?mode=latest"), daemon=True)
        lst.start()
        check("a /u/list waiting on its sources is in flight too, with no slot",
              wait_until(lambda: len(src["getit"].calls) == 1 and bridge.inflight == 2),
              bridge.inflight)
        st, body, _ = http(P_LIMIT, "/u/hello", timeout=10)
        check("and /u/hello still answers", st == 200)
        t = next(iter(service._results))
        st, body, _ = http(P_LIMIT, f"/u/sheet?t={t}", timeout=10)
        check("and so does /u/sheet (of a page with no entry yet: the palette, no record)",
              st == 200 and len(body) == 528 and body[4] == 0 and body[9] == 0, (st, len(body)))
        lst.join(timeout=10)
        check("that /u/list came back pending after its hold",
              done.get("list", (0,))[0] == 200 and 0.8 <= done["list"][1] <= 2.5, done.get("list"))
        check("meanwhile /help, an ordinary route, is still waiting for the slot",
              "help" not in done and helper.is_alive(), done)
        hold.set()
        ls.join(timeout=10)
        helper.join(timeout=10)
        check("once the slot is free both come back",
              done.get("ls", (0,))[0] == 503 and done.get("help", (0,))[0] == 200, done)
        check("nothing is left in flight", wait_until(lambda: bridge.inflight == 0), bridge.inflight)
    finally:
        hold.set()
        gate.set()
        bridge.stop()


def phase_trace():
    print("=== the tracer never prints a binary body ===")
    logs = []
    service, _src = make_service()
    bridge = start(P_VERBOSE, service, log=logs.append, verbose=True)
    try:
        st, body, _ = http(P_VERBOSE, "/u/list?mode=latest")
        check("the list, with tracing on", st == 200 and len(body) == 1168)
        wait_until(lambda: any("200 GET /u/list" in ln for ln in logs))
        check("the request is traced", any(ln.startswith("HTTP -> ") and "/u/list?mode=latest" in ln
                                           for ln in logs), logs)
        check("the outcome line gives the status and the size",
              any("HTTP bridge: 200 GET /u/list (1,168 bytes" in ln for ln in logs), logs)
        check("no line carries the body (no NUL, no title of the page)",
              not any("\x00" in ln or "Magic Wagon" in ln for ln in logs), logs)
        st, body, _ = http(P_VERBOSE, "/u/sheet?t=4660")
        check("the sheet, with tracing on", st == 200 and body[:2] == b"US" and len(body) > 528)
        wait_until(lambda: any("200 GET /u/sheet" in ln for ln in logs))
        check("its outcome line gives the status and the size",
              any(f"HTTP bridge: 200 GET /u/sheet ({len(body):,} bytes" in ln for ln in logs),
              [ln for ln in logs if "/u/sheet" in ln])
        check("and no line carries its body either",
              not any("\x00" in ln or "US\x01" in ln for ln in logs))
    finally:
        bridge.stop()


def phase_real_sources():
    print("=== the real sources ask what the tabs ask (zxnu_api faked: no network) ===")
    asked = []
    saved = (zxnu_api.getit_fetch, zxnu_api.zxdb_fetch_json, zxnu_api.zxart_fetch_json,
             zxnu_api.zxart_client_search)

    def getit_fetch(path, timeout=10):
        asked.append(("getit", path))
        return "^R^40^022dd3^Santa & The Magic Wagon^Hi8Bytes^364KB^Game^b^Two^Me^1KB^Demo^END^"

    def zxdb_fetch_json(path, **_kw):
        asked.append(("zxdb", path))
        return {"hits": {"total": {"value": 1}, "hits": [{"_id": "0046485", "_source": {
            "title": "Atlantis", "originalYearOfRelease": 2026, "authors": [{"name": "Daleman"}],
            "genreType": "Arcade Game", "machineType": "ZX-Spectrum 48K"}}]}}

    def zxart_fetch_json(path, **_kw):
        asked.append(("zxart", path))
        return {"totalAmount": 60, "responseData": {"zxProd": [
            {"id": 606941, "title": "Go 9x9", "year": 2026, "votes": 3.91,
             "imagesUrls": ["https://zxart.ee/a.webp", "https://zxart.ee/b.webp"]},
            {"id": 7, "title": "Bare", "year": 1990, "votes": 0, "compo": "demo", "partyPlace": 2,
             "groups": ["Some Group"]}]}}

    def zxart_client_search(query, progress_cb=None):
        asked.append(("zxart-search", query))
        return zxnu_api.zxart_parse_prod_list(zxart_fetch_json("x"))

    try:
        (zxnu_api.getit_fetch, zxnu_api.zxdb_fetch_json, zxnu_api.zxart_fetch_json,
         zxnu_api.zxart_client_search) = (getit_fetch, zxdb_fetch_json, zxart_fetch_json,
                                          zxart_client_search)
        svc = BrowseService()
        snap = svc.query("latest")
        check("Latest: GetIt's list, ZXDB WITH the slash before the query, zxArt by date",
              sorted(asked) == sorted([
                  ("getit", "/f?s="),
                  ("zxdb", "/search/?size=20&offset=0&mode=compact&sort=date_desc"
                           "&contenttype=SOFTWARE"),
                  ("zxart", "/export:zxProd/language:eng/start:0/limit:20/order:date,desc")]), asked)
        e = snap["entries"]
        check("Latest: 2 + 1 + 2 entries, GetIt first, the one with no picture last",
              snap["state"] == "complete" and [x["source"] for x in e] ==
              ["getit", "getit", "zxdb", "zxart", "zxart"] and e[-1]["title"] == "Bare", e)
        check("GetIt: the picture's address follows from the id",
              e[0] == {"source": "getit", "id": "022dd3", "title": "Santa & The Magic Wagon",
                       "author": "Hi8Bytes", "category": "Game", "size": "364KB", "year": 0,
                       "rating": None, "picture_url": "https://zxnext.uk/nx/022dd3/i/",
                       "has_picture": True}, e[0])
        check("ZXDB: the genre is the category, the picture is one more request away",
              e[2] == {"source": "zxdb", "id": "0046485", "title": "Atlantis", "author": "Daleman",
                       "category": "Arcade Game", "size": "", "year": 2026, "rating": None,
                       "picture_url": None, "has_picture": None}, e[2])
        check("zxArt: votes 3.91 are a rating of 39, the first picture, no author (ids only)",
              e[3] == {"source": "zxart", "id": "606941", "title": "Go 9x9", "author": "",
                       "category": "", "size": "", "year": 2026, "rating": 39,
                       "picture_url": "https://zxart.ee/a.webp", "has_picture": True}, e[3])
        check("zxArt: no votes, no picture, a name the list itself carries",
              e[4]["rating"] is None and e[4]["has_picture"] is False
              and e[4]["author"] == "Some Group" and e[4]["category"] == "demo (#2)", e[4])
        del asked[:]
        svc.query("search", "Jet Pac")
        check("Search: GetIt in lower case, ZXDB by title, zxArt's own search",
              sorted(asked) == sorted([
                  ("getit", "/f?s=jet%20pac"),
                  ("zxdb", "/search/titles/Jet%20Pac?size=20&offset=0&mode=compact&sort=rel_desc"
                           "&contenttype=SOFTWARE"),
                  ("zxart-search", "Jet Pac"), ("zxart", "x")]), asked)
        del asked[:]
        svc.query("random")
        check("Random: ZXDB's random 20, a page of GetIt and of zxArt after a first look",
              ("zxdb", "/entries/random/20") in asked and asked.count(("getit", "/f?s=")) >= 1
              and len([a for a in asked if a[0] == "getit"]) in (1, 2)
              and len([a for a in asked if a[0] == "zxart"]) == 2
              and all(a[1].startswith(("/f?s=", "/export:zxProd/", "/entries/random/"))
                      for a in asked), asked)
    finally:
        (zxnu_api.getit_fetch, zxnu_api.zxdb_fetch_json, zxnu_api.zxart_fetch_json,
         zxnu_api.zxart_client_search) = saved

    print("=== the real picture fetcher asks what the tabs' thumbnails ask (no network) ===")
    asked = []
    saved = (zxnu_api.zxdb_fetch_json, zxnu_api._http_fetch_bytes_with_retry)
    screens = {"0046485": [{"url": "/zxscreens/0046485/Atlantis-run-1.png", "type": "Running screen"},
                           {"url": "/zxscreens/0046485/Atlantis-load-1.png", "type": "Loading screen"}],
               "0000009": []}

    def zxdb_fetch_json(path, **kw):
        asked.append(("zxdb-json", path, kw.get("timeout")))
        return {"_id": path.rsplit("/", 1)[1],
                "_source": {"title": "Atlantis", "screens": screens[path.rsplit("/", 1)[1]]}}

    def fetch_bytes(url, **kw):
        asked.append(("bytes", url, (kw.get("headers") or {}).get("User-Agent"), kw.get("timeout")))
        return b"the picture"

    try:
        zxnu_api.zxdb_fetch_json, zxnu_api._http_fetch_bytes_with_retry = zxdb_fetch_json, fetch_bytes
        wait = zxnu_browse.PICTURE_REQUEST_TIMEOUT
        got = REAL_FETCH_PICTURE({"source": "getit", "id": "022dd3", "has_picture": True,
                                  "picture_url": "https://zxnext.uk/nx/022dd3/i/"})
        check("GetIt: the picture's address, with no User-Agent of its own",
              got == b"the picture" and asked == [("bytes", "https://zxnext.uk/nx/022dd3/i/", None, wait)],
              asked)
        del asked[:]
        got = REAL_FETCH_PICTURE({"source": "zxdb", "id": "0046485", "has_picture": None,
                                  "picture_url": None})
        first = zxnu_api.zxdb_parse_game_detail(
            {"_id": "0046485", "_source": {"screens": screens["0046485"]}})["screenshots"][0]["url"]
        check("ZXDB: one request for the entry, then the first screen the app's own parser lists",
              got == b"the picture" and first.startswith(zxnu_api._ZXDB_MEDIA_PRIMARY + "/zxscreens/")
              and asked == [("zxdb-json", "/entries/0046485", wait),
                            ("bytes", first, zxnu_config.ZXDB_USER_AGENT, wait)], asked)
        del asked[:]
        got = REAL_FETCH_PICTURE({"source": "zxdb", "id": "0000009", "has_picture": None,
                                  "picture_url": None})
        check("ZXDB: an entry with no screen has no picture, and nothing is downloaded",
              got is None and asked == [("zxdb-json", "/entries/0000009", wait)], asked)
        del asked[:]
        got = REAL_FETCH_PICTURE({"source": "zxart", "id": "7", "has_picture": True,
                                  "picture_url": f"https://zxart.ee/zximages/{chr(0x416)}.png"})
        check("zxArt: the address made safe to send, as the app",
              got == b"the picture" and asked == [
                  ("bytes", "https://zxart.ee/zximages/%D0%96.png", zxnu_config.ZXART_USER_AGENT, wait)],
              asked)
        del asked[:]
        check("an entry with no address has no picture, and nothing is asked",
              REAL_FETCH_PICTURE({"source": "zxart", "id": "8", "picture_url": None}) is None
              and REAL_FETCH_PICTURE({"source": "getit", "id": "9", "picture_url": ""}) is None
              and asked == [])
    finally:
        zxnu_api.zxdb_fetch_json, zxnu_api._http_fetch_bytes_with_retry = saved
    check("a service made with no fetcher of its own uses the module's (here, this file's fake)",
          BrowseService(sources={})._pictures is None
          and zxnu_browse.fetch_picture is DEFAULT_PICTURES)


def phase_wiring():
    print("=== the app hands the bridge a service ===")
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    with open(os.path.join(root, "zxnu_nextsync_pane.py"), encoding="utf-8") as f:
        pane = f.read()
    check("zxnu_nextsync_pane builds a BrowseService and passes it on",
          "from zxnu_browse import BrowseService" in pane
          and "browse_service=host._browse_service" in pane)
    with open(os.path.join(root, "zxnu_http_bridge.py"), encoding="utf-8") as f:
        head = f.read().split("class BridgeReply")[0]
    check("the bridge module still imports nothing of the app",
          "import zxnu_" not in head and "from zxnu_" not in head)


def main():
    phase_folding()
    phase_hello_and_no_service()
    phase_list()
    phase_tokens()
    phase_failed_source()
    phase_slow_source()
    phase_sheet()
    phase_sheet_slow_pictures()
    phase_sheet_of_a_growing_page()
    phase_sheet_service()
    phase_token_guard()
    phase_connection_limit()
    phase_trace()
    phase_real_sources()
    phase_wiring()
    print("\nALL PASS" if ok else "\nSOME FAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
