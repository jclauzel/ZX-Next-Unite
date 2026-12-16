"""The catalogue routes of the NextSync HTTP bridge (/u/hello, /u/list,
/u/sheet, /u/item, /u/feedback, /u/pic, /u/files, /u/file) and the service behind them
(zxnu_browse.BrowseService), for ZX Next Remote's Unite! browser.

The bridge runs in this process on ports of its own (18200 and up) over a fake
adapter; the catalogues are fake sources with controllable delays and
failures, and so are the fetchers of their pictures, details and downloads. No
network, no Next, no application object. A download lands in a temporary
folder made here and removed at the end, never in the app's own.

Run with: python test_browse_routes.py
"""
import atexit
import inspect
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from PySide6.QtCore import QBuffer, QByteArray, QIODevice         # noqa: E402
from PySide6.QtGui import QImage                                   # noqa: E402

import zxnu_api                                                    # noqa: E402
import zxnu_browse                                                 # noqa: E402
import zxnu_config                                                 # noqa: E402
import zxnu_itchio                                                 # noqa: E402
from zxnu_browse import BrowseError, BrowseService, fold_text      # noqa: E402
from zxnu_http_bridge import BRIDGE_TOKEN_HEADER, NextSyncHttpBridge   # noqa: E402
from zxnu_nextpic import RESERVED, decode_sheet                    # noqa: E402

P_MAIN, P_NOSVC, P_TOKEN, P_SLOW, P_LIMIT, P_VERBOSE, P_PAD, P_SRC = range(18200, 18208)
P_PROPS, P_UPDATE, P_UPDATE_TOKEN, P_UPDATE_NOSVC, P_KIND = range(18208, 18213)
P_FEEDBACK = 18213
P_KINDS = 18214
P_FAV = 18215
P_ITCHPUB = 18216
VERSION = zxnu_config.ZX_NEXT_UNITE_VERSION
LEVEL = [round(v * 255 / 7) for v in range(8)]

ok = True


def check(name, cond, detail=""):
    global ok
    # The detail in ASCII: a console of another code page must not stop a run.
    shown = str(detail).encode("ascii", "backslashreplace").decode() if detail else ""
    print(("PASS " if cond else "FAIL ") + name + ("  " + shown if shown else ""))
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


def pic_url(entry_id, k=0):
    """The address the fake details give picture k of an entry."""
    return f"pic://{entry_id}/{k}"


class FakePictures:
    """The pictures, as a callable (entry[, url]) like
    zxnu_browse.fetch_picture: a PNG of one colour, the entry's own for its
    main picture (no url, or pic_url(id, 0)) and the url's own for any other.
    `files` maps a url to the bytes to give in its place. An id or a url in
    `none` has no picture (None), one in `fail` raises, one in `junk` is not a
    picture; one in `slow` waits for `gate` first (everything does when `slow`
    is None); `delay` is slept by all. `calls` lists the ids asked for, `urls`
    the urls (None for a main picture), `most` is the most asked at once."""

    def __init__(self, none=(), fail=(), junk=(), slow=(), gate=None, delay=0.0, files=None):
        self.none, self.fail, self.junk, self.slow = none, fail, junk, slow
        self.gate, self.delay, self.files = gate, delay, files or {}
        self.calls, self.urls, self.entries = [], [], []
        self.active = self.most = 0
        self.lock = threading.Lock()

    def __call__(self, entry, url=None):
        key = entry["id"] if url in (None, pic_url(entry["id"])) else url
        with self.lock:
            self.calls.append(entry["id"])
            self.urls.append(url)
            self.entries.append(entry)
            self.active += 1
            self.most = max(self.most, self.active)
        try:
            if self.gate is not None and (self.slow is None or key in self.slow):
                self.gate.wait(30)
            if self.delay:
                time.sleep(self.delay)
            if key in self.fail:
                raise OSError("HTTP Error 404: Not Found")
            if key in self.none:
                return None
            if key in self.junk:
                return b"<html>not a picture</html>"
            return self.files.get(key) or picture_file(key)
        finally:
            with self.lock:
                self.active -= 1


class FakeDetails:
    """The details, as a callable (entry) like zxnu_browse.fetch_detail: what
    `table` holds for the entry's id, else a one-line description and one
    picture. An id in `fail` raises; one in `slow` waits for `gate` first.
    `calls` lists the ids asked for."""

    def __init__(self, table=None, fail=(), slow=(), gate=None):
        self.table, self.fail, self.slow, self.gate = table or {}, fail, slow, gate
        self.calls = []

    def __call__(self, entry):
        self.calls.append(entry["id"])
        if self.gate is not None and entry["id"] in self.slow:
            self.gate.wait(30)
        if entry["id"] in self.fail:
            raise OSError("timed out")
        if entry["id"] in self.table:
            return dict(self.table[entry["id"]])
        return {"description": f"All about {entry['title']}.", "pictures": [pic_url(entry["id"])]}


# No service of this file reaches the network for a picture or a detail: one
# made without a fetcher of its own gets these. The real fetch_picture and
# fetch_detail are kept for the phase that checks their requests (with
# zxnu_api faked).
REAL_FETCH_PICTURE = zxnu_browse.fetch_picture
REAL_FETCH_DETAIL = zxnu_browse.fetch_detail
DEFAULT_PICTURES = FakePictures()
DEFAULT_DETAILS = FakeDetails()
zxnu_browse.fetch_picture = DEFAULT_PICTURES
zxnu_browse.fetch_detail = DEFAULT_DETAILS

# ---- downloads: a temporary folder, never the app's own ---------------------
TMP = tempfile.mkdtemp(prefix="zxnu-bt-")
atexit.register(shutil.rmtree, TMP, True)
_roots = [0]


def new_root():
    """A fresh downloads folder under the temporary one (short: Windows paths)."""
    _roots[0] += 1
    root = os.path.join(TMP, f"r{_roots[0]}")
    os.makedirs(root)
    return root


class FakeDownloads:
    """The downloads, as a callable (entry, root, progress) like
    zxnu_browse.fetch_download: it writes what `table` holds for the entry's
    id ({relative path: bytes}; a path ending with '/' is an empty folder),
    else one small file, into <root>/<id>, and returns that folder. An id in
    `fail` raises as a source that does not answer, one in `nothing` has
    nothing to download, one in `stray` returns the folder given in its
    place; one in `slow` says it is `percent` of the way and waits for
    `gate`. `calls` lists the ids asked for."""

    def __init__(self, table=None, fail=(), nothing=(), stray=None, slow=(), gate=None, percent=40):
        self.table, self.fail, self.nothing = table or {}, fail, nothing
        self.stray, self.slow, self.gate, self.percent = stray or {}, slow, gate, percent
        self.calls = []

    def __call__(self, entry, root, progress):
        self.calls.append(entry["id"])
        if entry["id"] in self.slow:
            if self.percent is not None:
                progress(self.percent, 100)
            self.gate.wait(30)
        if entry["id"] in self.fail:
            raise urllib.error.URLError("timed out")
        if entry["id"] in self.nothing:
            raise zxnu_browse.DownloadError("Nothing to download")
        if entry["id"] in self.stray:
            return self.stray[entry["id"]]
        folder = os.path.join(root, entry["id"])
        for rel, data in self.table.get(entry["id"], {"file.bin": b"one small file"}).items():
            path = os.path.join(folder, *rel.strip("/").split("/"))
            if rel.endswith("/"):
                os.makedirs(path, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)
        os.makedirs(folder, exist_ok=True)
        return folder


def no_network(*_args, **_kw):
    raise AssertionError("a test reached for the network")


# No service of this file downloads anything for real, and none can write in
# the app's own downloads folder: one made without a fetcher and a folder of
# its own gets these. The real fetch_download is kept for the phases that run
# it with zxnu_api faked.
REAL_FETCH_DOWNLOAD = zxnu_browse.fetch_download
REAL_DOWNLOADS_ROOT = zxnu_browse.default_downloads_root()       # looked at, never written to
DEFAULT_DOWNLOADS = FakeDownloads()
zxnu_browse.fetch_download = DEFAULT_DOWNLOADS
zxnu_browse.default_downloads_root = lambda: os.path.join(TMP, "default")
zxnu_browse.stream_bytes = no_network


class FakeFeedback:
    """The feedback, as a callable (entry) like zxnu_browse.fetch_feedback:
    what `table` holds for the entry's id ({'items', 'score', 'votes'}), else
    None, an entry nobody wrote about. An id in `fail` raises; one in `slow`
    waits for `gate` first. `calls` lists the ids asked for."""

    def __init__(self, table=None, fail=(), slow=(), gate=None):
        self.table, self.fail, self.slow, self.gate = table or {}, fail, slow, gate
        self.calls = []

    def __call__(self, entry):
        self.calls.append(entry["id"])
        if self.gate is not None and entry["id"] in self.slow:
            self.gate.wait(30)
        if entry["id"] in self.fail:
            raise OSError("timed out")
        found = self.table.get(entry["id"])
        return None if found is None else dict(found)


# No service of this file asks GetIt for a details page or zxArt for comments:
# one made without a fetcher of feedback of its own gets this one, which has
# none for anybody, and the one-attempt fetcher under the real fetch_feedback
# reaches no network either (until 9.7.86 the property lines of a GetIt entry
# asked zxnext.uk for its rating from here, for want of this). The real two
# are kept for the phase that checks their one request, with a fake under it.
REAL_FETCH_FEEDBACK = zxnu_browse.fetch_feedback
REAL_FETCH_ONCE = zxnu_browse._fetch_once
DEFAULT_FEEDBACK = FakeFeedback()
zxnu_browse.fetch_feedback = DEFAULT_FEEDBACK
zxnu_browse._fetch_once = no_network


# ---- the known catalogue: 13 GetIt + 8 ZXDB + 6 zxArt = 27 entries ----------
E_ACUTE, E_DIAERESIS = chr(0xE9), chr(0xEB)
ACCENTS = (f"  Caf{E_ACUTE}  {chr(0x201C)}No{E_DIAERESIS}l{chr(0x201D)} {chr(0x2013)} "
           f"{chr(0xA9)} 2026\t{chr(0x2026)} {chr(0x4E2D)}x ")   # a CJK character:
                                         # the unknown (a Cyrillic letter until 9.7.88)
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
    kw.setdefault("details", FakeDetails())
    kw.setdefault("downloads", FakeDownloads())
    kw.setdefault("downloads_root", new_root())
    kw.setdefault("feedback", FakeFeedback())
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
    # Cyrillic in Latin letters (9.7.88): it was question marks. The strings
    # are code points, so this file stays ASCII.
    def cyr(*points):
        return "".join(chr(p) for p in points)
    lost_orbit = " ".join((
        cyr(0x42D, 0x43A, 0x441, 0x442, 0x440, 0x435, 0x43D, 0x43D, 0x430, 0x44F),
        cyr(0x43F, 0x43E, 0x441, 0x430, 0x434, 0x43A, 0x430), cyr(0x441),
        cyr(0x43D, 0x435, 0x43E, 0x436, 0x438, 0x434, 0x430, 0x43D, 0x43D, 0x44B, 0x43C, 0x438),
        cyr(0x43F, 0x43E, 0x441, 0x43B, 0x435, 0x434, 0x441, 0x442, 0x432, 0x438, 0x44F, 0x43C, 0x438)))
    check("a Russian sentence in Latin letters (zxArt's line for Lost Orbit)",
          fold_text(lost_orbit) == "Ekstrennaya posadka s neozhidannymi posledstviyami",
          repr(fold_text(lost_orbit)))
    check("it wraps at its own spaces",
          zxnu_browse.wrap_text(lost_orbit)[0]
          == ["Ekstrennaya posadka s neozhidannymi", "posledstviyami"],
          repr(zxnu_browse.wrap_text(lost_orbit)))
    check("a word in capitals stays in capitals: ZH, YU, SH",
          fold_text(" ".join((cyr(0x41D, 0x410, 0x416, 0x41C, 0x418),
                              cyr(0x41B, 0x42E, 0x411, 0x423, 0x42E),
                              cyr(0x41A, 0x41B, 0x410, 0x412, 0x418, 0x428, 0x423))))
          == "NAZHMI LYUBUYU KLAVISHU")
    check("a capital before small letters: Shch, Yo; the short i is y, the signs go",
          fold_text(" ".join((cyr(0x429, 0x443, 0x43A, 0x430), cyr(0x401, 0x436),
                              cyr(0x439, 0x43E, 0x434), cyr(0x43E, 0x431, 0x44A, 0x451, 0x43C),
                              cyr(0x434, 0x435, 0x43D, 0x44C))))
          == "Shchuka Yozh yod obyom den")
    check("a short i written as a letter and a mark is the same letter",
          fold_text(cyr(0x438, 0x306, 0x43E, 0x434)) == "yod")
    check("Ukrainian and Serbian letters",
          fold_text(cyr(0x457, 0x436, 0x430, 0x20, 0x491, 0x430, 0x43D, 0x43E, 0x43A, 0x20,
                        0x409, 0x443, 0x431, 0x430, 0x432)) == "yizha ganok Ljubav")
    check("Latin letters with no ASCII base: sharp s, ligatures, slashed l and o",
          fold_text(f"Stra{chr(0xDF)}e {chr(0xC6)}ther {chr(0x141)}{chr(0xF3)}d{chr(0x17A)} "
                    f"S{chr(0xF8)}ren c{chr(0x153)}ur") == "Strasse Aether Lodz Soren coeur")
    check("the cut counts the Latin letters", fold_text(cyr(0x416, 0x443, 0x43A), 3) == "Zhu")
    check("a character of no alphabet here is still a question mark",
          fold_text(chr(0x4E2D) + chr(0x3B1)) == "??")
    check("a file's name on the card is in Latin letters too",
          zxnu_browse.fold_name(cyr(0x418, 0x433, 0x440, 0x430) + ".tap") == "Igra.tap")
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
              all(route in body for route in (b"/u/hello", b"/u/list", b"/u/sheet", b"/u/item",
                                              b"/u/feedback", b"/u/pic", b"/u/files", b"/u/file?")))
        st, body, _ = http(P_MAIN, "/u/nothing")
        check("an unknown /u/ path is a plain 404", st == 404, st)
    finally:
        bridge.stop()

    bridge = start(P_NOSVC, None)
    try:
        for path in ("/u/hello", "/u/list?mode=latest", "/u/list", "/u/sheet?t=1", "/u/sheet",
                     "/u/item?t=1&i=0", "/u/item", "/u/feedback?t=1&i=0", "/u/feedback",
                     "/u/feedback?t=1&i=0&n=99", "/u/pic?t=1&i=0", "/u/pic",
                     "/u/files?t=1&i=0", "/u/files", "/u/file?t=1&i=0&f=0", "/u/file"):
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
            {"ok": True, "state": "complete", "t": 0x1234, "src": "", "page": 1, "pages": 3,
             "total": 27, "sources": {"getit": "ok", "zxdb": "ok", "zxart": "ok"}},
            {k: j[k] for k in j if k != "entries"})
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
    logs = []
    bridge = start(P_MAIN, service, log=logs.append)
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
        check("the sheet is whole a moment later: a request that does not wait (w=0) gets it",
              sheet_ready(P_MAIN, t))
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
        told = [ln for ln in logs if "/u/sheet: " in ln and "no picture for" in ln]
        check("the bridge's log names the two pictures that could not be fetched, in one line, once",
              len(told) == 1 and told[0].startswith(f"HTTP bridge: /u/sheet: t={t} page 1: no picture for ")
              and "cell 5 (getit g00005: OSError: HTTP Error 404: Not Found)" in told[0]
              and "cell 7 (getit g00007: not a picture (26 bytes))" in told[0]
              and told[0].count("cell ") == 2, told)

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
        check("a picture its source does not list is no failure: page 2's sheet logs nothing",
              len([ln for ln in logs if "no picture for" in ln]) == 1, logs)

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
              http(P_MAIN, f"/u/sheet?t={t}&w=0")[1] == body)
        check("the files page 1's sheet fetched are not fetched again for another size: "
              "only the two that had not come are asked for once more",
              sorted(pics.calls[before:]) == ["g00005", "g00007"], pics.calls[before:])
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
        check("and so are /u/item and /u/pic", http(P_MAIN, "/u/item?t=4660&i=0")[0] == 501
              and http(P_MAIN, "/u/pic?t=4660&i=0")[0] == 501)
        check("and /u/files and /u/file", http(P_MAIN, "/u/files?t=4660&i=0")[0] == 501
              and http(P_MAIN, "/u/file?t=4660&i=0&f=0")[0] == 501)
    finally:
        bridge.stop()


SANTA_TEXT = ("Help Santa <b>deliver</b> every present before the sun comes up over the frozen "
              f"north pole.<br>Caf{E_ACUTE} &amp; cake after.")
SANTA_LINES = [b"Help Santa deliver every present before the",
               b"sun comes up over the frozen north pole.",
               b"Cafe & cake after."]
LONG_TEXT = " ".join(f"word{k:03}" for k in range(80))        # 80 words of 7: five fit a line


def item_fields(body):
    """The six text fields of a /u/item body, as they are on the wire."""
    cut, out = 16, []
    for length in (48, 24, 24, 8, 12, 12):
        out.append(body[cut:cut + length])
        cut += length
    return out


def item_lines(body):
    return [body[144 + 45 * k:144 + 45 * (k + 1)] for k in range((len(body) - 144) // 45)]


def phase_wrapping():
    print("=== a description: its tags dropped, wrapped at 44 for the Next ===")
    wrap, plain = zxnu_browse.wrap_text, zxnu_browse.plain_text
    check("tags are dropped, a break, a paragraph and a list item start a line, entities are decoded",
          plain("a<br>b<BR/>c<p>d</p><ul><li>e &amp; f</li><li>g&nbsp;h</ul>&lt;i&gt;")
          == f"a\nb\nc\nd\n- e & f\n- g{chr(0xA0)}h<i>", repr(plain("a<br>b<BR/>c<p>d</p><ul><li>e &amp; f</li><li>g&nbsp;h</ul>&lt;i&gt;")))
    check("nothing is nothing", plain(None) == "" and plain("") == "" and wrap("") == ([], False)
          and wrap(None) == ([], False) and wrap("   \n ") == ([], False))
    check("a line of exactly 44 characters is one line", wrap("a" * 44) == (["a" * 44], False))
    nine = " ".join(["abcd"] * 9)                       # 9 * 4 + 8 spaces = 44
    check("nine words that make 44 with their spaces fit; a tenth starts a line",
          wrap(nine) == ([nine], False) and wrap(nine + " abcd") == ([nine, "abcd"], False))
    check("a line is cut at a space, and neither end keeps it",
          wrap("Help Santa deliver every present before the sun comes up")
          == (["Help Santa deliver every present before the", "sun comes up"], False))
    check("a word longer than a line starts one and goes on across the next",
          wrap("x " + "w" * 100 + " y") == (["x", "w" * 44, "w" * 44, "w" * 12 + " y"], False),
          wrap("x " + "w" * 100 + " y"))
    check("new lines and runs of spaces are one space",
          wrap("one\n\ntwo \t three") == (["one two three"], False))
    check("the text is folded to the ROM font before it is measured",
          wrap(f"caf{E_ACUTE} {chr(0x2014)} {chr(0xA9)} {chr(0x4E2D)}") == (["cafe - \x7f ?"], False))
    ten = " ".join(["m" * 44] * 10)
    check("ten lines are whole: not cut", wrap(ten) == (["m" * 44] * 10, False))
    check("an eleventh is left out, and said to be", wrap(ten + " z") == (["m" * 44] * 10, True))
    lines, cut = wrap(LONG_TEXT)
    check("eighty words of seven: five a line, ten lines kept of sixteen",
          cut and len(lines) == 10 and lines[0] == " ".join(f"word{k:03}" for k in range(5))
          and lines[9] == " ".join(f"word{k:03}" for k in range(45, 50)), lines[:2])
    check("no line is longer than 44, whatever the text",
          all(len(ln) <= 44 for ln in lines) and all(len(ln) <= 44 for ln in wrap("q" * 999, lines=99)[0]))


def item_service(**kw):
    """A service whose details are the table below."""
    table = {
        "022dd3": {"title": "Santa & The Magic Wagon", "author": "Hi8Bytes - Julien Clauzel",
                   "size": "364KB", "date": "2026-11-30", "version": "1.2.0",
                   "description": SANTA_TEXT,
                   "pictures": [pic_url("022dd3"), pic_url("022dd3", 1), pic_url("022dd3", "scr")]},
        "aa0001": {"description": "", "pictures": [pic_url("aa0001"), pic_url("aa0001", "bad")]},
        "aa0002": {"description": LONG_TEXT, "version": "v" * 20, "date": "2026-11-30T10:00:00"},
        "0046485": {"category": "Arcade Game: Maze", "author": "Daleman, Somebody Else & Co Ltd",
                    "description": "A maze.",
                    "pictures": [pic_url("0046485", k) for k in range(3)]},
        "0000001": {},
        "606941": {"author": "Some Group, Some Coder", "description": "<p>Go.</p>",
                   "pictures": [pic_url("606941")]},
        "z1": {"pictures": []},
    }
    kw.setdefault("details", FakeDetails(table))
    return make_service(**kw)[0]


def phase_item():
    print("=== /u/item: pending then whole, the fields, the lines, the 400s, a source that fails ===")
    gate, never = threading.Event(), threading.Event()
    service = item_service()
    details = service._details
    details.slow, details.gate, details.fail = ("022dd3",), gate, ("g00004",)
    logs = []
    bridge = start(P_MAIN, service, log=logs.append)
    saved = (zxnu_config.ZX_NEXT_UNITE_ZXDB_ENABLE_DOWNLOAD_BUTTONS,
             zxnu_config.ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS)
    try:
        zxnu_config.ZX_NEXT_UNITE_ZXDB_ENABLE_DOWNLOAD_BUTTONS = False
        zxnu_config.ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS = False
        st, body, _ = http(P_MAIN, "/u/item?t=4660&i=0")
        check("an entry of a result nobody made: 410", st == 410 and body == b"ERR result expired\n",
              (st, body))
        t = int.from_bytes(http(P_MAIN, "/u/list?mode=latest")[1][10:12], "little")
        check("the list alone asks no source for a detail", details.calls == [])

        # ---- pending, then whole ----
        t0 = time.monotonic()
        st, pend, hd = http(P_MAIN, f"/u/item?t={t}&i=0&w=0")
        took = time.monotonic() - t0
        # UI, version 1, pending, flags (a picture, a download), GetIt, no rating, no picture
        # counted yet, no line, lines of 45, t, i, zero.
        check("the first ask starts on it and, with w=0, says pending at once: the header alone",
              st == 200 and took < 0.7 and pend == bytes((0x55, 0x49, 1, 1, 0x03, 0, 255, 0, 0, 45,
                                                          0x34, 0x12, 0, 0, 0, 0)),
              (st, round(took, 2), pend.hex()))
        check("pending: application/octet-stream, Content-Length 16",
              hd.get("Content-Type") == "application/octet-stream" and hd.get("Content-Length") == "16")
        j = json.loads(http(P_MAIN, f"/u/item?t={t}&i=0&w=0&json=1")[1])
        check("pending, the JSON twin: the list's own line meanwhile",
              j["ok"] and j["state"] == "pending" and j["title"] == "Santa & The Magic Wagon"
              and j["lines"] == [] and j["pictures"] == 0 and j["bytes"] == 16, j)
        t0 = time.monotonic()
        st, again, _ = http(P_MAIN, f"/u/item?t={t}&i=0&w=1")
        took = time.monotonic() - t0
        check("w=1 waits a second for it, no more", st == 200 and again == pend and 0.8 <= took <= 2.0,
              round(took, 2))
        threading.Timer(0.3, gate.set).start()
        t0 = time.monotonic()
        st, body, hd = http(P_MAIN, f"/u/item?t={t}&i=0")
        took = time.monotonic() - t0
        check("without w the request waits for the source, and answers as soon as it has",
              st == 200 and body[3] == 0 and took < 3.0, (st, round(took, 2)))
        check("the source was asked once for all of that", details.calls == ["022dd3"], details.calls)

        # ---- the body ----
        # UI, version 1, the entry follows, a picture and a download, GetIt, no rating, 3 pictures,
        # 3 lines of 45, t, i = 0, zero.
        check("the header, byte for byte",
              body[:16] == bytes((0x55, 0x49, 1, 0, 0x03, 0, 255, 3, 3, 45, 0x34, 0x12, 0, 0, 0, 0)),
              body[:16].hex())
        check("16 + 128 + 3 x 45 bytes, with a Content-Length",
              len(body) == 16 + 128 + 135 and hd.get("Content-Length") == str(len(body)), len(body))
        check("the six fields: title 48, author 24, category 24, size 8, date 12, version 12",
              item_fields(body) == [field(b"Santa & The Magic Wagon", 48),
                                    field(b"Hi8Bytes - Julien Clauz", 24), field(b"Game", 24),
                                    field(b"364KB", 8), field(b"2026-11-30", 12), field(b"1.2.0", 12)],
              item_fields(body))
        check("the description: three lines of 45 bytes, wrapped at a space, tags dropped, folded",
              item_lines(body) == [field(ln, 45) for ln in SANTA_LINES], item_lines(body))
        check("asked again, with or without w: the same bytes, and the source is not asked twice",
              http(P_MAIN, f"/u/item?t={t}&i=0&w=0")[1] == body
              and http(P_MAIN, f"/u/item?t={t}&i=0")[1] == body and details.calls == ["022dd3"])
        st, jb, hd = http(P_MAIN, f"/u/item?t={t}&i=0&json=1")
        j = json.loads(jb)
        check("JSON: the same facts, the description as the source wrote it and as the Next gets it",
              st == 200 and hd.get("Content-Type", "").startswith("application/json") and j ==
              {"ok": True, "t": t, "i": 0, "state": "complete", "source": "getit", "id": "022dd3",
               "title": "Santa & The Magic Wagon", "author": "Hi8Bytes - Julien Clauzel",
               "category": "Game", "size": "364KB", "date": "2026-11-30", "version": "1.2.0",
               "rating": None, "picture": True, "pictures": 3, "download": True,
               "favourite": False,
               "description": "Help Santa deliver every present before the sun comes up over the "
                              f"frozen north pole.\nCaf{E_ACUTE} & cake after.",
               "lines": [ln.decode() for ln in SANTA_LINES], "cut": False, "bytes": 279}, j)

        # ---- no description; a long one ----
        st, body, _ = http(P_MAIN, f"/u/item?t={t}&i=1")
        check("an entry with no description: the header and the fields, 144 bytes, no line",
              st == 200 and len(body) == 144 and body[8] == 0 and body[4] == 0x03 and body[7] == 2
              and body[12:14] == bytes((1, 0)), (st, len(body), body[:16].hex()))
        check("its title is folded like the list's, its other fields are the list's own",
              item_fields(body) == [field(ACCENTS_FOLDED, 48), field(b"Jose", 24), field(b"Demo", 24),
                                    field(b"12KB", 8), bytes(12), bytes(12)], item_fields(body))
        st, body, _ = http(P_MAIN, f"/u/item?t={t}&i=2")
        lines = item_lines(body)
        check("a long description: ten lines, bit 3 of the flags, 594 bytes in all",
              st == 200 and len(body) == 594 and body[8] == 10 and body[4] == 0x0B and len(lines) == 10,
              (st, len(body), body[:16].hex()))
        check("each line is 44 characters at most and ends with a NUL; the words are whole",
              all(ln[44] == 0 and b"\x00" not in ln.rstrip(b"\x00") for ln in lines)
              and lines[0] == field(b"word000 word001 word002 word003 word004", 45)
              and lines[9] == field(b"word045 word046 word047 word048 word049", 45), lines[:1] + lines[9:])
        check("every field is cut to its length less one: version 12, date 12, title 48",
              item_fields(body)[5] == b"v" * 11 + b"\x00" and item_fields(body)[4] == b"2026-11-30T\x00"
              and item_fields(body)[0] == SIXTY[:47].encode() + b"\x00"
              and item_fields(body)[2] == field(b"SysTool-long", 24), item_fields(body))
        check("a detail that names no picture keeps the list's one", body[7] == 1 and body[4] & 1)

        # ---- ZXDB and zxArt ----
        st, body, _ = http(P_MAIN, f"/u/item?t={t}&i=13")
        check("ZXDB: the category whole (the list cut it to 'Arcade'), three pictures, no download",
              st == 200 and item_fields(body)[2] == field(b"Arcade Game: Maze", 24)
              and body[4] == 0x01 and body[5] == 1 and body[7] == 3 and body[12:14] == bytes((13, 0)),
              (item_fields(body)[2], body[:16].hex()))
        check("ZXDB: the list's year is the date, the author is cut with no space left, no size, no version",
              item_fields(body)[4] == field(b"2026", 12)
              and item_fields(body)[1] == field(b"Daleman, Somebody Else", 24)
              and item_fields(body)[3] == bytes(8) and item_fields(body)[5] == bytes(12),
              item_fields(body))
        check("ZXDB: its one line", item_lines(body) == [field(b"A maze.", 45)])
        zxnu_config.ZX_NEXT_UNITE_ZXDB_ENABLE_DOWNLOAD_BUTTONS = True
        check("the download flag follows the app's switch, read when asked, as the list's does",
              http(P_MAIN, f"/u/item?t={t}&i=13&w=0")[1][4] == 0x03
              and json.loads(http(P_MAIN, f"/u/item?t={t}&i=13&json=1")[1])["download"] is True)
        zxnu_config.ZX_NEXT_UNITE_ZXDB_ENABLE_DOWNLOAD_BUTTONS = False
        st, body, _ = http(P_MAIN, f"/u/item?t={t}&i=14")
        check("ZXDB: a source that says nothing more leaves the list's line: no line, no picture",
              st == 200 and len(body) == 144 and body[4] == 0x00 and body[7] == 0
              and item_fields(body) == [field(b"ZXDB game 1", 48), field(b"Publisher", 24),
                                        field(b"Adventure", 24), bytes(8), field(b"1985", 12), bytes(12)],
              (body[:16].hex(), item_fields(body)))
        st, body, _ = http(P_MAIN, f"/u/item?t={t}&i=21")
        check("zxArt: the rating, the names the list did not have, a paragraph as a line",
              st == 200 and body[5] == 2 and body[6] == 39 and body[7] == 1 and body[4] == 0x01
              and item_fields(body)[1] == field(b"Some Group, Some Coder", 24)
              and item_fields(body)[4] == field(b"2026", 12) and item_lines(body) == [field(b"Go.", 45)],
              (body[:16].hex(), item_fields(body)))
        st, body, _ = http(P_MAIN, f"/u/item?t={t}&i=25")
        check("an entry with no picture: bit 0 clear, 0 pictures, rating 50",
              st == 200 and body[4] == 0x00 and body[7] == 0 and body[6] == 50
              and item_fields(body)[0] == field(b"No picture one", 48), body[:16].hex())
        st, body, _ = http(P_MAIN, f"/u/item?t={t}&i=26")
        check("the last entry of the result is there", st == 200 and body[12:14] == bytes((26, 0))
              and item_fields(body)[0] == field(b"No picture two", 48))

        # ---- 400 ----
        for path, word in (("/u/item", "missing ?t="), ("/u/item?i=0", "missing ?t="),
                           (f"/u/item?t={t}", "missing ?i="), ("/u/item?t=0&i=0", "bad t"),
                           ("/u/item?t=65536&i=0", "bad t"), (f"/u/item?t={t}&i=x", "bad i"),
                           (f"/u/item?t={t}&i=-1", "bad i"), (f"/u/item?t={t}&i=65536", "bad i"),
                           (f"/u/item?t={t}&i=27", "the result has 27 entries"),
                           (f"/u/item?t={t}&i=65535", "the result has 27 entries"),
                           (f"/u/item?t={t}&i=0&w=7", "bad w"), (f"/u/item?t={t}&i=0&w=x", "bad w")):
            st, body, _ = http(P_MAIN, path)
            check(f"400: {path[:40]}", st == 400 and body.startswith(b"ERR ") and word.encode() in body,
                  (st, body))
        st, body, _ = http(P_MAIN, f"/u/item?t={t}&i=27&json=1")
        check("400: the JSON error shape", st == 400 and json.loads(body) ==
              {"ok": False, "error": "bad i (the result has 27 entries)", "status": 400}, body)
        check("a bad number is refused before the result is looked for; an unknown t is a 410",
              http(P_MAIN, "/u/item?t=999&i=x")[0] == 400 and http(P_MAIN, "/u/item?t=999&i=0")[0] == 410)

        # ---- a source that fails, or never answers ----
        st, body, _ = http(P_MAIN, f"/u/item?t={t}&i=4")
        check("the source failed for this entry: 502 with the service's own line, never an empty entry",
              st == 502 and body == b"ERR GetIt did not answer for this entry (OSError: timed out)\n",
              (st, body))
        st, body, _ = http(P_MAIN, f"/u/item?t={t}&i=4&json=1")
        check("502, the JSON shape; and the source is not asked again at once",
              st == 502 and json.loads(body)["status"] == 502 and details.calls.count("g00004") == 1,
              (st, body, details.calls))
        told = [ln for ln in logs if "gave no detail" in ln]
        check("the bridge's log names the failure, once",
              told == [f"HTTP bridge: /u/item: t={t} entry 4: getit g00004 gave no detail "
                       "(OSError: timed out)"], told)
        service.ITEM_RETRY = 0.0
        details.fail = ()
        st, body, _ = http(P_MAIN, f"/u/item?t={t}&i=4")
        check("asked again later, the source is asked again; back, it answers",
              st == 200 and details.calls.count("g00004") == 2
              and item_lines(body) == [field(b"All about GetIt game 4.", 45)], (st, details.calls))
        service.ITEM_TIMEOUT, service.ITEM_RETRY = 0.5, 30.0
        details.slow, details.gate = ("g00005",), never
        t0 = time.monotonic()
        st, body, _ = http(P_MAIN, f"/u/item?t={t}&i=5")
        took = time.monotonic() - t0
        check("a source that has not answered in time has failed: 502, not a wait without end",
              st == 502 and body == b"ERR GetIt did not answer for this entry (no answer after 0.5 s)\n"
              and took < 3.0, (st, body, round(took, 2)))
        never.set()
        time.sleep(0.2)
        check("its answer, when it comes at last, is not taken",
              http(P_MAIN, f"/u/item?t={t}&i=5&w=0")[0] == 502 and details.calls.count("g00005") == 1)
    finally:
        (zxnu_config.ZX_NEXT_UNITE_ZXDB_ENABLE_DOWNLOAD_BUTTONS,
         zxnu_config.ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS) = saved
        gate.set()
        never.set()
        bridge.stop()

    # The service's own item(): a use of the result, and gone with it.
    clock = Clock()
    service = item_service(clock=clock)
    t = service.query("latest")["t"]
    got = service.item(t, 0)
    check("item() returns the facts and the body", got["state"] == "complete" and got["i"] == 0
          and got["pictures"] == 3 and got["lines"] == [ln.decode() for ln in SANTA_LINES]
          and len(got["body"]) == 279 and service.item_json(got)["bytes"] == 279)
    for bad in (27, -1, "x", None):
        try:
            service.item(t, bad)
            check(f"item(t, {bad!r}) is refused", False)
        except BrowseError as ex:
            check(f"item(t, {bad!r}) is refused with 400", ex.http_status == 400, ex)
    clock.t += 599
    service.item(t, 0, hold=0)
    clock.t += 599
    check("asking for an entry is a use of the result", service.query("", t=t)["t"] == t)
    clock.t += 601
    try:
        service.item(t, 0)
        check("601 s after its last use: 410", False)
    except BrowseError as ex:
        check("601 s after its last use: 410", ex.http_status == 410)


def scr_file():
    """A ZX Spectrum screen of 6912 bytes: no pixel set, BRIGHT red paper on the left half,
    BRIGHT white on the right."""
    return bytes(6144) + bytes((0x50 if k % 32 < 16 else 0x78) for k in range(768))


def phase_pic():
    print("=== /u/pic: one picture with a palette of its own, the sheet's format ===")
    gate = threading.Event()
    pics = FakePictures(files={pic_url("022dd3", "scr"): scr_file()}, fail=(pic_url("aa0001", "bad"),),
                        slow=(pic_url("0046485", 2),), gate=gate)
    service = item_service(pictures=pics)
    details = service._details
    details.fail = ("g00004",)
    logs = []
    bridge = start(P_MAIN, service, log=logs.append)
    try:
        st, body, _ = http(P_MAIN, "/u/pic?t=4660&i=0")
        check("a picture of a result nobody made: 410", st == 410, (st, body))
        t = int.from_bytes(http(P_MAIN, "/u/list?mode=latest")[1][10:12], "little")
        check("the list's sheet is made (twelve pictures fetched)", sheet_ready(P_MAIN, t)
              and len(pics.calls) == 12)

        # ---- pending, then whole ----
        st, pend, hd = http(P_MAIN, f"/u/pic?t={t}&i=0&w=0")
        # US, version 1, pending, no record, page 0, 160 x 120, from 0, 1 entry, t, no palette.
        check("the first ask, with w=0: pending, the sheet's header alone",
              st == 200 and pend == bytes((0x55, 0x53, 1, 1, 0, 0, 160, 120, 0, 1, 0x34, 0x12, 0, 0, 0, 0))
              and hd.get("Content-Length") == "16", (st, pend.hex()))
        check("it started on the entry's detail, which lists its pictures",
              wait_until(lambda: details.calls == ["022dd3"]), details.calls)
        st, body, hd = http(P_MAIN, f"/u/pic?t={t}&i=0")
        back = decode_sheet(body)
        # US, version 1, the sheet follows, 1 record, page 0, 160 x 120, from 0, 1 entry, t, 512.
        check("without w the request waits for it: the header, byte for byte",
              st == 200 and body[:16] == bytes((0x55, 0x53, 1, 0, 1, 0, 160, 120, 0, 1, 0x34, 0x12,
                                                0x00, 0x02, 0, 0)), (st, body[:16].hex()))
        check("application/octet-stream with a Content-Length",
              hd.get("Content-Type") == "application/octet-stream"
              and hd.get("Content-Length") == str(len(body)))
        rec = back["records"][0]
        check("one record, cell 0, 160 x 120 pixels, and nothing after it",
              len(back["records"]) == 1 and rec["cell"] == 0 and len(rec["pixels"]) == 160 * 120
              and len(body) == 16 + 512 + 4 + rec["length"], (len(body), rec["length"]))
        check("picture 0 is the picture the sheet's thumbnail is made from",
              solid(back, rec) == colour_of("022dd3"), solid(back, rec))
        pal = body[16:528]
        check("a palette of its own under the sheet's two rules",
              all(pal[2 * i] == i and pal[2 * i + 1] == (1 if i & 3 else 0) for i in RESERVED)
              and 0xE3 not in pal[0::2])
        check("the file the sheet fetched is not fetched again for the detail view",
              pics.calls.count("022dd3") == 1 and len(pics.calls) == 12, pics.calls)
        check("asked again: the same bytes", http(P_MAIN, f"/u/pic?t={t}&i=0&k=0&pw=160&ph=120&w=0")[1] == body)

        # ---- the other pictures, the whole screen ----
        st, body1, _ = http(P_MAIN, f"/u/pic?t={t}&i=0&k=1")
        back1 = decode_sheet(body1)
        check("picture 1 is another picture, fetched by its own address",
              st == 200 and solid(back1, back1["records"][0]) == colour_of(pic_url("022dd3", 1))
              and pics.urls[-1] == pic_url("022dd3", 1), (st, pics.urls[-1]))
        st, big1, _ = http(P_MAIN, f"/u/pic?t={t}&i=0&k=1&pw=256&ph=192")
        bback = decode_sheet(big1)
        check("at 256 by 192 the width is written 0 in the header (the field is a byte)",
              st == 200 and big1[:16] == bytes((0x55, 0x53, 1, 0, 1, 0, 0, 192, 0, 1, 0x34, 0x12,
                                                0x00, 0x02, 0, 0)), big1[:16].hex())
        check("and it is 256 x 192 = 49152 pixels of the same picture, fetched once for both sizes",
              bback["pw"] == 256 and len(bback["records"][0]["pixels"]) == 49152
              and solid(bback, bback["records"][0]) == colour_of(pic_url("022dd3", 1))
              and pics.urls.count(pic_url("022dd3", 1)) == 1, pics.urls)
        st, scr, _ = http(P_MAIN, f"/u/pic?t={t}&i=0&k=2&pw=256&ph=192")
        sback = decode_sheet(scr)
        px = sback["records"][0]["pixels"]
        check("a Spectrum screen at 256 by 192 comes out pixel for pixel: a sharp edge at column 128",
              st == 200 and len(px) == 49152
              and all(sback["palette"][px[x * 192 + y]] == ((7, 0, 0) if x < 128 else (7, 7, 7))
                      for x in range(256) for y in range(192)))
        check("its two colours are two reserved entries", sorted(set(px)) == [0xE0, 0xFF], sorted(set(px)))
        st, small, _ = http(P_MAIN, f"/u/pic?t={t}&i=0&k=2&pw=16&ph=16")
        check("the smallest picture, 16 by 16", st == 200 and small[6:8] == bytes((16, 16))
              and len(decode_sheet(small)["records"][0]["pixels"]) == 256)

        # ---- pending while the picture is fetched ----
        st, pend, _ = http(P_MAIN, f"/u/pic?t={t}&i=13&k=2&w=0")
        check("another entry: pending while its detail is asked", st == 200 and pend[3] == 1 and len(pend) == 16)
        check("then, asked again, pending while the picture itself is fetched",
              wait_until(lambda: http(P_MAIN, f"/u/pic?t={t}&i=13&k=2&w=0")[1] == pend
                         and pics.urls.count(pic_url("0046485", 2)) == 1)
              and http(P_MAIN, f"/u/pic?t={t}&i=13&k=2&w=0")[1] == pend, pics.urls)
        j = json.loads(http(P_MAIN, f"/u/pic?t={t}&i=13&k=2&w=0&json=1")[1])
        check("pending, the JSON twin", j == {"ok": True, "state": "pending", "t": t, "i": 13, "k": 2,
                                              "pw": 160, "ph": 120, "flags": 0, "length": 0, "bytes": 16,
                                              "picture": False, "coded": False, "why": ""}, j)
        threading.Timer(0.3, gate.set).start()
        t0 = time.monotonic()
        st, body, _ = http(P_MAIN, f"/u/pic?t={t}&i=13&k=2")
        took = time.monotonic() - t0
        back = decode_sheet(body)
        check("whole as soon as it has come",
              st == 200 and took < 3.0 and solid(back, back["records"][0]) == colour_of(pic_url("0046485", 2)),
              (st, round(took, 2)))
        j = json.loads(http(P_MAIN, f"/u/pic?t={t}&i=13&k=2&json=1")[1])
        check("whole, the JSON twin", j == {"ok": True, "state": "complete", "t": t, "i": 13, "k": 2,
                                            "pw": 160, "ph": 120, "flags": 1,
                                            "length": back["records"][0]["length"], "bytes": len(body),
                                            "picture": True, "coded": True, "why": ""}, j)

        # ---- a picture that does not come ----
        st, body, _ = http(P_MAIN, f"/u/pic?t={t}&i=1&k=1")
        back = decode_sheet(body)
        check("a picture that could not be fetched: a whole answer, its record flagged (bit 7, length 0)",
              st == 200 and back["state"] == 0 and back["records"][0]["flags"] == 0x80
              and back["records"][0]["length"] == 0 and len(body) == 16 + 512 + 4, (st, len(body)))
        http(P_MAIN, f"/u/pic?t={t}&i=1&k=1&w=0")
        told = [ln for ln in logs if "/u/pic: " in ln]
        check("the bridge's log names it, once",
              told == [f"HTTP bridge: /u/pic: t={t} entry 1 picture 1: no picture for "
                       "(getit aa0001: OSError: HTTP Error 404: Not Found)"], told)
        st, body, _ = http(P_MAIN, f"/u/pic?t={t}&i=4")
        check("an entry whose source gave no detail: the detail's own 502",
              st == 502 and body == b"ERR GetIt did not answer for this entry (OSError: timed out)\n",
              (st, body))

        # ---- 400 ----
        for path, word in (("/u/pic", "missing ?t="), (f"/u/pic?t={t}", "missing ?i="),
                           (f"/u/pic?t={t}&i=27", "the result has 27 entries"),
                           (f"/u/pic?t={t}&i=0&k=3", "the entry has 3 picture(s)"),
                           (f"/u/pic?t={t}&i=0&k=255", "the entry has 3 picture(s)"),
                           (f"/u/pic?t={t}&i=25&k=0", "the entry has 0 picture(s)"),
                           (f"/u/pic?t={t}&i=0&k=256", "bad k"), (f"/u/pic?t={t}&i=0&k=x", "bad k"),
                           (f"/u/pic?t={t}&i=0&pw=15", "bad pw"), (f"/u/pic?t={t}&i=0&pw=257", "bad pw"),
                           (f"/u/pic?t={t}&i=0&ph=15", "bad ph"), (f"/u/pic?t={t}&i=0&ph=193", "bad ph"),
                           (f"/u/pic?t={t}&i=0&w=7", "bad w"), ("/u/pic?t=0&i=0", "bad t")):
            st, body, _ = http(P_MAIN, path)
            check(f"400: {path[:40]}", st == 400 and body.startswith(b"ERR ") and word.encode() in body,
                  (st, body))
        check("a bad number is refused before the result is looked for; an unknown t is a 410",
              http(P_MAIN, "/u/pic?t=999&i=0&pw=5")[0] == 400 and http(P_MAIN, "/u/pic?t=999&i=0")[0] == 410)
    finally:
        gate.set()
        bridge.stop()

    # The service's own picture(): the refusals, the cap, the files kept.
    service = item_service(pictures=FakePictures())
    pics = service._pictures
    t = service.query("latest")["t"]
    got = service.picture(t, 13, 1)
    check("picture() returns the facts and the body; with no sheet made, the file is fetched",
          got["state"] == "complete" and (got["i"], got["k"], got["pw"], got["ph"]) == (13, 1, 160, 120)
          and decode_sheet(got["body"])["count"] == 1 and pics.urls == [pic_url("0046485", 1)], pics.urls)
    got0 = service.picture(t, 13, 0)
    back = decode_sheet(got0["body"])
    check("picture 0 asked before any sheet is the entry's main picture all the same",
          solid(back, back["records"][0]) == colour_of("0046485"))
    sheet = decode_sheet(service.sheet(t, 2)["body"])
    check("and the sheet made after it shows that picture, without fetching it again",
          solid(sheet, sheet["records"][1]) == colour_of("0046485") and pics.calls.count("0046485") == 2,
          pics.calls)
    for args, word in (((t, 13, 3), "3 picture(s)"), ((t, 13, 256), "bad k"), ((t, 13, -1), "bad k"),
                       ((t, 13, 0, 15), "bad pw"), ((t, 13, 0, 257), "bad pw"),
                       ((t, 13, 0, 160, 15), "bad ph"), ((t, 13, 0, 160, 193), "bad ph"),
                       ((t, 27), "27 entries"), ((t, 0, "x"), "whole")):
        try:
            service.picture(*args)
            check(f"picture{args[1:]} is refused", False)
        except BrowseError as ex:
            check(f"picture{args[1:]} is refused with 400", ex.http_status == 400 and word in str(ex), ex)
    service.MAX_PICTURES = 2
    first = service.picture(t, 0, 0)["body"]
    service.picture(t, 0, 1)
    service.picture(t, 0, 2)
    check("never more single pictures than the cap for one result", len(service._results[t].pics) == 2)
    before = len(pics.calls)
    check("the one pushed out is made again when asked, the same bytes, from the file that was kept",
          service.picture(t, 0, 0)["body"] == first and len(pics.calls) == before)
    service.FILES_BYTES = 200
    result = service._results[t]
    service._keep_file(result, (99, 0), b"x" * 40)
    check("the files kept for a result are capped, the oldest going first",
          result.files_bytes <= 200 and (99, 0) in result.files and sum(map(len, result.files.values()))
          == result.files_bytes, result.files_bytes)
    service._keep_file(result, (98, 0), b"x" * 60)
    check("a file a quarter of the cap is not kept", (98, 0) not in result.files)


TOP = "Santa & The Magic Wagon"                        # entry 0's folder on the Next
LONG_NAME = "L" * 100 + ".txt"
CYRILLIC = "".join(chr(c) for c in (0x418, 0x433, 0x440, 0x430)) + ".tap"


def crc_of(data):
    return f"{zlib.crc32(data) & 0xFFFFFFFF:08X}"


def santa_files():
    """What entry 0's archive holds: {name in the zip: bytes}."""
    blob = bytes((k * 7 + k // 3) & 255 for k in range(3000))
    return {"santa.nex": blob,
            "docs/Read Me.txt": b"Read me first.\r\n",
            f"docs/Caf{E_ACUTE} No{E_DIAERESIS}l.txt": b"with accents",
            "docs/Cafe Noel.txt": b"without",
            f"levels/deep/{LONG_NAME}": b"a long name",
            "empty.dat": b"",
            CYRILLIC: b"a Cyrillic name",
            "big.bin": bytes(8 * 1024 * 1024 + 1)}


def zip_of(files, folders=()):
    held = io.BytesIO()
    with zipfile.ZipFile(held, "w", zipfile.ZIP_DEFLATED) as z:
        for name in folders:
            z.writestr(name.rstrip("/") + "/", b"")
        for name, data in files.items():
            z.writestr(name, data)
    return held.getvalue()


# The manifest of that archive: (path on the Next, the name in the zip), in
# the order of the files' places on the PC.
SANTA_MANIFEST = [
    (f"{TOP}/big.bin", "big.bin"),
    (f"{TOP}/docs/Cafe Noel.txt", "docs/Cafe Noel.txt"),
    (f"{TOP}/docs/Cafe Noel~2.txt", f"docs/Caf{E_ACUTE} No{E_DIAERESIS}l.txt"),
    (f"{TOP}/docs/Read Me.txt", "docs/Read Me.txt"),
    (f"{TOP}/empty.dat", "empty.dat"),
    (f"{TOP}/levels/deep/{'L' * 83}.txt", f"levels/deep/{LONG_NAME}"),
    (f"{TOP}/santa.nex", "santa.nex"),
    (f"{TOP}/Igra.tap", CYRILLIC),         # in Latin letters since 9.7.88: it
]                                          # was ____.tap


def file_records(body):
    """[(length, CRC, path)] of a /u/files body."""
    out = []
    for k in range((len(body) - 16) // 136):
        rec = body[16 + 136 * k:16 + 136 * (k + 1)]
        out.append((int.from_bytes(rec[:4], "little"), rec[4:12].decode("ascii"),
                    rec[12:].rstrip(b"\x00").decode("ascii")))
    return out


class FakeGetIt:
    """zxnu_api's GetIt requests, and zxnu_browse's own streamed one, faked:
    `archives` maps an entry's id to (title, the file's name, its bytes)."""

    def __init__(self, archives):
        self.archives, self.asked = archives, []
        self.gate, self.broken_stream, self.disposition = None, False, None

    def detail(self, path, timeout=10):
        self.asked.append(("detail", path))
        title, link, _data = self.archives[path.split("/")[2]]
        return f"^IDID^x^TITL^{title}^LINK^{link}^FSIZ^1KB^AUTH^A^DESC^D^"

    def _body(self, url):
        _title, link, data = self.archives[url.rstrip("/").rsplit("/", 1)[1]]
        cd = self.disposition if self.disposition is not None else f'attachment; filename="{link}"'
        return cd, data

    def stream(self, url, headers=None, timeout=60, progress=None):
        self.asked.append(("stream", url, (headers or {}).get("User-Agent")))
        if self.broken_stream:
            raise OSError("connection reset")
        cd, data = self._body(url)
        progress(len(data) * 3 // 10, len(data))
        if self.gate is not None:
            self.gate.wait(30)
        progress(len(data), len(data))
        return cd, data

    def retry(self, url, headers=None, timeout=60, **_kw):
        self.asked.append(("retry", url, (headers or {}).get("User-Agent")))
        return self._body(url)

    def install(self):
        saved = (zxnu_api.getit_fetch, zxnu_api._http_fetch_with_cd_retry, zxnu_browse.stream_bytes)
        zxnu_api.getit_fetch, zxnu_api._http_fetch_with_cd_retry = self.detail, self.retry
        zxnu_browse.stream_bytes = self.stream
        return saved

    @staticmethod
    def restore(saved):
        zxnu_api.getit_fetch, zxnu_api._http_fetch_with_cd_retry, zxnu_browse.stream_bytes = saved


def phase_paths():
    print("=== a manifest's paths: folded for FAT and the ROM font, distinct, 123 characters ===")
    name, paths = zxnu_browse.fold_name, zxnu_browse.manifest_paths
    check("a plain name is untouched", name("Read Me (v1.2).txt") == "Read Me (v1.2).txt")
    check("accents are dropped, the copyright sign is (c), what the font has not is _",
          name(f"Caf{E_ACUTE} {chr(0xA9)} {chr(0x4E2D)}.tap") == "Cafe (c) _.tap",
          name(f"Caf{E_ACUTE} {chr(0xA9)} {chr(0x4E2D)}.tap"))
    check("none of \\ / : * ? \" < > | comes through",
          name('a\\b/c:d*e?f"g<h>i|j') == "a_b_c_d_e_f_g_h_i_j", name('a\\b/c:d*e?f"g<h>i|j'))
    check("no dot and no space at either end", name("  .hidden.  ") == "hidden" and name("name. .") == "name")
    check("never empty, never . or ..", [name(x) for x in ("", ".", "..", " . ", None, "...")] == ["_"] * 6,
          [name(x) for x in ("", ".", "..", " . ", None, "...")])
    check("control characters and a real character 127 are _", name("a\x01b\x7fc\td") == "a_b_c d",
          repr(name("a\x01b\x7fc\td")))

    got = paths("Santa & The Magic Wagon", [("santa.nex",), ("docs", "Read Me.txt")])
    check("the first part is the entry's own folder, / between the parts",
          got == ["Santa & The Magic Wagon/santa.nex", "Santa & The Magic Wagon/docs/Read Me.txt"], got)
    check("the entry's folder is its title folded, 40 characters at most, nothing left at its end",
          paths("AC/DC: Live?", [("a",)]) == ["AC_DC_ Live_/a"]
          and paths("x" * 39 + " yz", [("a",)]) == ["x" * 39 + "/a"]
          and paths("...", [("a",)]) == ["_/a"] and paths("", [("a",)]) == ["_/a"],
          (paths("AC/DC: Live?", [("a",)]), paths("x" * 39 + " yz", [("a",)])))
    check("a part that would be .. on the Next is not: no path climbs out of the entry's folder",
          paths("T", [("..", "..", "evil.txt"), (".", "x")]) == ["T/_/_/evil.txt", "T/_/x"],
          paths("T", [("..", "..", "evil.txt"), (".", "x")]))
    got = paths("T", [("README.TXT",), ("readme.txt",), (f"r{E_ACUTE}adme.txt",), ("ReadMe",), ("README",)])
    check("paths alike after folding, or but for their case, are made distinct before the extension",
          got == ["T/README.TXT", "T/readme~2.txt", "T/readme~3.txt", "T/ReadMe", "T/README~2"], got)
    got = paths("T", [("docs",), ("docs", "a.txt"), ("DOCS", "A.TXT")])
    check("a file named as a folder beside it is renamed; two folders alike are one on the Next",
          got == ["T/docs~2", "T/docs/a.txt", "T/DOCS/A~2.TXT"], got)
    longest = "n" * 116 + ".bin"                          # T/ + 120 = 122
    got = paths("T", [(longest,), ("n" * 117 + ".bin",), ("n" * 200 + ".tap",), ("d" * 30, "x" * 200)])
    check("a path of 123 characters or less is whole; a longer one has its name cut, the extension kept",
          got[0] == "T/" + longest and got[1] == "T/" + "n" * 117 + ".bin" and len(got[1]) == 123
          and got[2] == "T/" + "n" * 117 + ".tap" and got[3] == "T/" + "d" * 30 + "/" + "x" * 90,
          [len(g) for g in got])
    deep = ("a" * 60, "b" * 60)
    got = paths("Title", [deep + ("game.nex",), deep + ("game.nex",), deep + ("g" * 200 + ".tap",),
                          ("game.nex",)])
    check("folders that leave no room for a name: the file goes into the entry's own folder, and no "
          "file is left out",
          got == ["Title/game.nex", "Title/game~2.nex", "Title/" + "g" * 113 + ".tap", "Title/game~3.nex"],
          got)
    many = paths("T" * 60, [("d" * k, f"f{chr(0xE9)}:{k}" * (k % 9 + 1) + ".x") for k in range(1, 120)]
                 + [("same.txt",)] * 30)
    bad = set('\\:*?"<>|')
    check("whatever comes in: 123 at most, the font's characters, no forbidden one, no empty or dotted "
          "part, all distinct",
          len(many) == 149 and len({m.lower() for m in many}) == 149
          and all(len(m) <= 123 and not bad & set(m) and all(32 <= ord(c) <= 126 for c in m)
                  and all(p and p not in (".", "..") and p == p.strip(". ") for p in m.split("/"))
                  for m in many), max(len(m) for m in many))
    check("the same files give the same paths again",
          paths("T", [("b",), ("a",), ("B",)]) == paths("T", [("b",), ("a",), ("B",)]) == ["T/b", "T/a", "T/B~2"])


def phase_files():
    print("=== /u/files and /u/file: a real download of a zip (zxnu_api faked), the manifest, the bytes ===")
    files = santa_files()
    getit = FakeGetIt({"022dd3": ("Santa & The Magic Wagon", "santa.zip", zip_of(files, ("extras",))),
                       "aa0001": ("Second", "second.tap", b"a tape"),
                       "aa0002": ("..", "evil.zip", zip_of({"inside.txt": b"in"}))})
    getit.gate = threading.Event()
    root = new_root()
    service, _src = make_service(downloads=REAL_FETCH_DOWNLOAD, downloads_root=root)
    logs = []
    saved = getit.install()
    bridge = start(P_MAIN, service, log=logs.append)
    try:
        st, body, _ = http(P_MAIN, "/u/files?t=4660&i=0")
        check("the files of a result nobody made: 410", st == 410 and body == b"ERR result expired\n")
        lst = http(P_MAIN, "/u/list?mode=latest")[1]
        t = int.from_bytes(lst[10:12], "little")
        check("listing a result downloads nothing", getit.asked == [] and os.listdir(root) == [])
        st, body, _ = http(P_MAIN, f"/u/file?t={t}&i=0&f=0")
        check("a file asked before its manifest: 409, and that starts no download",
              st == 409 and body == b"ERR the manifest is not ready: ask /u/files for this entry first\n"
              and getit.asked == [], (st, body))

        # ---- preparing, then ready ----
        st, pend, hd = http(P_MAIN, f"/u/files?t={t}&i=0&w=0")
        # UF, version 1, preparing, percent not known, no record, records of 136, zero, 0 files,
        # t, 0 bytes.
        check("the first ask starts the download and, with w=0, says preparing at once: 16 bytes",
              st == 200 and pend[:4] == bytes((0x55, 0x46, 1, 1)) and pend[5:] == bytes(
                  (0, 136, 0, 0, 0, 0x34, 0x12, 0, 0, 0, 0)) and hd.get("Content-Length") == "16",
              (st, pend.hex()))
        size = len(getit.archives["022dd3"][2])
        want = (size * 3 // 10) * 100 // size
        check("the source gave a length: the percentage is in byte 4",
              wait_until(lambda: http(P_MAIN, f"/u/files?t={t}&i=0&w=0")[1][4] == want),
              (http(P_MAIN, f"/u/files?t={t}&i=0&w=0")[1][4], want))
        j = json.loads(http(P_MAIN, f"/u/files?t={t}&i=0&w=0&json=1")[1])
        check("preparing, the JSON twin", j == {"ok": True, "t": t, "i": 0, "state": "preparing",
                                                "percent": want, "files": 0, "bytes": 0, "from": 0,
                                                "reason": "", "records": []}, j)
        check("a file asked while it is preparing: 409", http(P_MAIN, f"/u/file?t={t}&i=0&f=0")[0] == 409)
        t0 = time.monotonic()
        st, again, _ = http(P_MAIN, f"/u/files?t={t}&i=0&w=1")
        took = time.monotonic() - t0
        check("w=1 waits a second for it, no more", st == 200 and again[3] == 1 and 0.8 <= took <= 2.0,
              round(took, 2))
        threading.Timer(0.3, getit.gate.set).start()
        t0 = time.monotonic()
        st, body, hd = http(P_MAIN, f"/u/files?t={t}&i=0")
        took = time.monotonic() - t0
        total = sum(len(d) for d in files.values())
        # UF, version 1, ready, 100, 8 records of 136, zero, 8 files, t, the bytes of them all.
        check("without w the request waits, and answers as soon as the manifest is made: the header",
              st == 200 and took < 5.0 and body[:16] == bytes((0x55, 0x46, 1, 0, 100, 8, 136, 0, 8, 0,
                                                               0x34, 0x12)) + total.to_bytes(4, "little"),
              (st, round(took, 2), body[:16].hex()))
        check("16 + 8 x 136 bytes, application/octet-stream, a Content-Length",
              len(body) == 16 + 8 * 136 and hd.get("Content-Type") == "application/octet-stream"
              and hd.get("Content-Length") == str(len(body)), len(body))
        recs = file_records(body)
        check("the paths: the entry's folder first, accents folded, the two alike made distinct, the "
              "long one cut to 123 with its extension, the Cyrillic name in Latin letters",
              [r[2] for r in recs] == [p for p, _z in SANTA_MANIFEST], [r[2] for r in recs])
        check("the longest path is 123 characters and its field still ends with a NUL",
              max(len(r[2]) for r in recs) == 123
              and all(body[16 + 136 * k + 135] == 0 for k in range(8)))
        check("each length is the file's, low byte first",
              [r[0] for r in recs] == [len(files[z]) for _p, z in SANTA_MANIFEST], [r[0] for r in recs])
        check("each CRC is zlib.crc32 of the file, eight capital digits",
              [r[1] for r in recs] == [crc_of(files[z]) for _p, z in SANTA_MANIFEST]
              and recs[4][1] == "00000000", [r[1] for r in recs])
        check("the file over 8 MB is listed like any other", recs[0][0] == 8 * 1024 * 1024 + 1)
        check("a folder has no record: the archive's empty one is not listed",
              not any("extras" in r[2] for r in recs))

        # ---- where it went on this PC, and what was asked ----
        folder = os.path.join(root, "Santa & The Magic Wagon")
        check("the download is in a folder of the entry's own under the downloads folder given, the "
              "archive unpacked and removed",
              os.listdir(root) == ["Santa & The Magic Wagon"]
              and sorted(os.listdir(folder)) == sorted(["big.bin", "docs", "empty.dat", "levels",
                                                        "santa.nex", CYRILLIC]),
              (os.listdir(root), os.listdir(folder)))
        check("GetIt was asked what the app asks: the entry's record, then its file, with the app's "
              "User-Agent, once",
              getit.asked == [("detail", "/nx/022dd3/f/"),
                              ("stream", f"{zxnu_config.GETIT_BASE_URL}/nx/022dd3/",
                               zxnu_config.GETIT_USER_AGENT)], getit.asked)
        st, again, _ = http(P_MAIN, f"/u/files?t={t}&i=0&w=0")
        check("asked again: the same manifest, and nothing is downloaded twice",
              again == body and len(getit.asked) == 2)
        told = [ln for ln in logs if "downloaded to" in ln]
        check("the bridge's log says once what was downloaded, and where",
              told == [f"HTTP bridge: /u/files: t={t} entry 0: getit 022dd3 downloaded to {folder} "
                       f"(8 file(s), {total:,} bytes)"], told)
        j = json.loads(http(P_MAIN, f"/u/files?t={t}&i=0&json=1&from=6")[1])
        check("ready, the JSON twin: state, percent, files, bytes, each path, length and CRC",
              j == {"ok": True, "t": t, "i": 0, "state": "ready", "percent": 100, "files": 8,
                    "bytes": total, "from": 6, "reason": "", "records": [
                        {"f": 6, "path": f"{TOP}/santa.nex", "length": 3000,
                         "crc": crc_of(files["santa.nex"])},
                        {"f": 7, "path": f"{TOP}/Igra.tap", "length": 15,
                         "crc": crc_of(files[CYRILLIC])}]}, j)

        # ---- from and n ----
        st, part, _ = http(P_MAIN, f"/u/files?t={t}&i=0&from=2&n=3&w=0")
        check("from=2&n=3: three records, files 2 to 4, the whole manifest's counts in the header",
              st == 200 and part[:16] == bytes((0x55, 0x46, 1, 0, 100, 3, 136, 0, 8, 0, 0x34, 0x12))
              + total.to_bytes(4, "little") and file_records(part) == recs[2:5], part[:16].hex())
        st, part, _ = http(P_MAIN, f"/u/files?t={t}&i=0&from=7&n=6&w=0")
        check("from=7&n=6: the last file alone", st == 200 and part[5] == 1 and file_records(part) == recs[7:])
        st, part, _ = http(P_MAIN, f"/u/files?t={t}&i=0&from=8&w=0")
        check("from past the last file: the header and no record, not an error",
              st == 200 and len(part) == 16 and part[5] == 0 and part[8] == 8)
        pages = b"".join(http(P_MAIN, f"/u/files?t={t}&i=0&from={k}&n=1&w=0")[1][16:] for k in range(8))
        check("eight asks of one record add up to the manifest", pages == body[16:])

        # ---- the files ----
        for f, (path, z) in enumerate(SANTA_MANIFEST):
            st, data, hd = http(P_MAIN, f"/u/file?t={t}&i=0&f={f}")
            check(f"file {f} ({path[len(TOP) + 1:][:28]}): its bytes, whole, with its Content-Length",
                  st == 200 and data == files[z] and hd.get("Content-Length") == str(len(files[z]))
                  and hd.get("Content-Type") == "application/octet-stream" and crc_of(data) == recs[f][1],
                  (st, len(data)))
        slices = [http(P_MAIN, f"/u/file?t={t}&i=0&f=6&s={s}") for s in range(3)]
        check("slices of 1024: 1024, 1024 and what is left, each with its Content-Length",
              [(st, len(d), h.get("Content-Length")) for st, d, h in slices]
              == [(200, 1024, "1024"), (200, 1024, "1024"), (200, 952, "952")],
              [(st, len(d)) for st, d, _h in slices])
        check("the slices add up to the file", b"".join(d for _st, d, _h in slices) == files["santa.nex"])
        st, data, _ = http(P_MAIN, f"/u/file?t={t}&i=0&f=6&s=3")
        check("a slice past the end: 400", st == 400 and data == b"ERR bad s (file 6 has 3 slice(s))\n",
              (st, data))
        st, data, _ = http(P_MAIN, f"/u/file?t={t}&i=0&f=0&s=8192")
        check("the last slice of the file over 8 MB is its one last byte",
              st == 200 and data == b"\x00" and http(P_MAIN, f"/u/file?t={t}&i=0&f=0&s=8193")[0] == 400)
        check("an empty file: nothing, whole or as slice 0; it has no slice 1",
              http(P_MAIN, f"/u/file?t={t}&i=0&f=4")[1] == b""
              and http(P_MAIN, f"/u/file?t={t}&i=0&f=4&s=0")[:2] == (200, b"")
              and http(P_MAIN, f"/u/file?t={t}&i=0&f=4&s=1")[0] == 400)
        check("only the first and the last slice of a file are logged",
              len([ln for ln in logs if "200 GET /u/file (" in ln]) == 8 + 2 + 1 + 2,
              [ln for ln in logs if "GET /u/file (" in ln])

        # ---- 400 ----
        for path, word in (("/u/files", "missing ?t="), (f"/u/files?t={t}", "missing ?i="),
                           (f"/u/files?t={t}&i=27", "the result has 27 entries"),
                           (f"/u/files?t={t}&i=0&from=65536", "bad from"),
                           (f"/u/files?t={t}&i=0&from=x", "bad from"), (f"/u/files?t={t}&i=0&n=0", "bad n"),
                           (f"/u/files?t={t}&i=0&n=13", "bad n"), (f"/u/files?t={t}&i=0&w=7", "bad w"),
                           ("/u/file", "missing ?t="), (f"/u/file?t={t}&f=0", "missing ?i="),
                           (f"/u/file?t={t}&i=0", "missing ?f="), (f"/u/file?t={t}&i=0&f=x", "bad f"),
                           (f"/u/file?t={t}&i=0&f=65536", "bad f"),
                           (f"/u/file?t={t}&i=0&f=8", "the manifest has 8 file(s)"),
                           (f"/u/file?t={t}&i=0&f=65535", "the manifest has 8 file(s)"),
                           (f"/u/file?t={t}&i=0&f=0&s=x", "bad s"), (f"/u/file?t={t}&i=0&f=0&s=65536", "bad s"),
                           (f"/u/file?t={t}&i=27&f=0", "the result has 27 entries")):
            st, data, _ = http(P_MAIN, path)
            check(f"400: {path[:40]}", st == 400 and data.startswith(b"ERR ") and word.encode() in data,
                  (st, data))
        check("an unknown t is a 410 on both routes, a bad number before it a 400",
              http(P_MAIN, "/u/files?t=999&i=0")[0] == 410 and http(P_MAIN, "/u/file?t=999&i=0&f=0")[0] == 410
              and http(P_MAIN, "/u/files?t=999&i=0&n=99")[0] == 400)
        check("no parameter is a path: one sent all the same changes nothing",
              http(P_MAIN, f"/u/file?t={t}&i=0&f=6&path=../../secret&name=..%2Fx")[1] == files["santa.nex"])

        # ---- only what the manifest holds, only inside the download's folder ----
        outside = os.path.join(root, "outside.bin")
        with open(outside, "wb") as f:
            f.write(b"x" * 3000)                          # the length of santa.nex, on purpose
        job = service._results[t].downloads[0]
        kept = job.files[6]
        job.files[6] = (os.path.join(folder, "..", "outside.bin"),) + kept[1:]
        st, data, _ = http(P_MAIN, f"/u/file?t={t}&i=0&f=6")
        check("a manifest entry made to point out of the folder with .. is refused, whole and in slices",
              st == 502 and data == b"ERR file 6 of this download is no longer in its folder\n"
              and http(P_MAIN, f"/u/file?t={t}&i=0&f=6&s=0")[0] == 502, (st, data))
        job.files[6] = (outside,) + kept[1:]
        check("and so is one given a path outside it", http(P_MAIN, f"/u/file?t={t}&i=0&f=6")[0] == 502)
        job.files[6] = kept
        real = kept[0]
        os.replace(real, real + ".kept")
        linked = True
        try:
            os.symlink(outside, real)
        except (OSError, NotImplementedError, AttributeError):
            linked = False
        if linked:
            st, data, _ = http(P_MAIN, f"/u/file?t={t}&i=0&f=6")
            check("the listed file replaced by a link to a file outside: refused, the link not followed",
                  st == 502 and b"x" * 10 not in data, (st, data[:60]))
            other = os.path.join(root, "probe")
            os.makedirs(other)
            os.symlink(outside, os.path.join(other, "link.bin"))
            with open(os.path.join(other, "real.bin"), "wb") as f:
                f.write(b"real")
            listed = zxnu_browse.build_manifest(other, "Probe")
            check("a link found in a download is not listed", [m[1] for m in listed] == ["Probe/real.bin"],
                  [m[1] for m in listed])
            os.remove(real)
        else:
            check("(this PC lets no link be made here: the .. and the outside path above are the "
                  "check)", True)
        st, data, _ = http(P_MAIN, f"/u/file?t={t}&i=0&f=6")
        check("a listed file that is gone: 502, never a short body",
              st == 502 and b"is no longer in its folder" in data, (st, data))
        with open(real, "wb") as f:
            f.write(b"shorter")
        st, data, _ = http(P_MAIN, f"/u/file?t={t}&i=0&f=6")
        check("a listed file whose length changed: 502",
              st == 502 and data == b"ERR file 6 of this download has changed since it was listed\n",
              (st, data))
        os.replace(real + ".kept", real)
        check("put back, it is served again", http(P_MAIN, f"/u/file?t={t}&i=0&f=6")[1] == files["santa.nex"])
        check("the bridge's log names each refusal with the file on this PC",
              len([ln for ln in logs if "/u/file: " in ln and "of this download" in ln]) >= 4)

        # ---- the plain request failing: the app's own, which tries again ----
        getit.broken_stream = True
        del getit.asked[:]
        st, body, _ = http(P_MAIN, f"/u/files?t={t}&i=1")
        check("when the streamed request fails, the app's own request is made: the file comes all the same",
              st == 200 and body[3] == 0 and file_records(body) == [(6, crc_of(b"a tape"), "Cafe _Noel_ - (c) 2026 ... _x/second.tap")]
              and [a[0] for a in getit.asked] == ["detail", "stream", "retry"], (file_records(body), getit.asked))
        check("a file that is no archive is the download as it is",
              http(P_MAIN, f"/u/file?t={t}&i=1&f=0")[1] == b"a tape"
              and os.listdir(os.path.join(root, "Second")) == ["second.tap"])
        getit.broken_stream, getit.disposition = False, 'attachment; filename="..\\..\\evil.zip"'
        getit.gate = None
        st, body, _ = http(P_MAIN, f"/u/files?t={t}&i=2")
        check("a title of '..' and a file named to climb out: the folder is the entry's id, the name "
              "its base name, and nothing is written outside",
              st == 200 and body[3] == 0 and [r[2] for r in file_records(body)] == [SIXTY[:40] + "/inside.txt"]
              and os.listdir(os.path.join(root, "aa0002")) == ["inside.txt"]
              and sorted(os.listdir(root)) == ["Santa & The Magic Wagon", "Second", "aa0002", "outside.bin",
                                               "probe"][:None if linked else 4]
              and not os.path.exists(os.path.join(TMP, "evil.zip")),
              (file_records(body), sorted(os.listdir(root))))
    finally:
        FakeGetIt.restore(saved)
        getit.gate and getit.gate.set()
        bridge.stop()


def phase_files_failures():
    print("=== a download that fails says why; a source's files are a folder of the entry's own ===")
    gate = threading.Event()
    root = new_root()
    downs = FakeDownloads(
        table={"022dd3": {"game/a.nex": b"aaaa", "game/data/b.bin": b"bb", "game/empty/": b"",
                          "readme.txt": b"r"},
               "g00006": {"only/": b""}},
        fail=("aa0001",), nothing=("aa0002",), slow=("g00003", "g00007"), gate=gate,
        stray={"g00004": root, "g00005": TMP})
    service, _src = make_service(downloads=downs, downloads_root=root)
    logs = []
    bridge = start(P_MAIN, service, log=logs.append)
    try:
        t = int.from_bytes(http(P_MAIN, "/u/list?mode=latest")[1][10:12], "little")
        st, body, _ = http(P_MAIN, f"/u/files?t={t}&i=0")
        check("nested folders: files only, an empty folder is not listed",
              st == 200 and file_records(body) == [
                  (4, crc_of(b"aaaa"), f"{TOP}/game/a.nex"), (2, crc_of(b"bb"), f"{TOP}/game/data/b.bin"),
                  (1, crc_of(b"r"), f"{TOP}/readme.txt")], file_records(body))
        st, body, hd = http(P_MAIN, f"/u/files?t={t}&i=1")
        # UF, version 1, failed, percent not known, no record, 136, zero, no file, t, no byte.
        check("the source did not answer: state 2 and a reason of 64 bytes, NUL-ended",
              st == 200 and len(body) == 80 and body[:16] == bytes((0x55, 0x46, 1, 2, 255, 0, 136, 0, 0, 0,
                                                                    0x34, 0x12, 0, 0, 0, 0))
              and body[16:] == field(b"The source did not answer", 64), (st, body.hex()))
        j = json.loads(http(P_MAIN, f"/u/files?t={t}&i=1&json=1")[1])
        check("failed, the JSON twin", j["state"] == "failed" and j["reason"] == "The source did not answer"
              and j["records"] == [] and j["files"] == 0, j)
        check("a file of a failed download: 409", http(P_MAIN, f"/u/file?t={t}&i=1&f=0")[0] == 409)
        told = [ln for ln in logs if "failed" in ln and "/u/files" in ln]
        check("the bridge's log names the failure, once, and the source is not asked again at once",
              told == [f"HTTP bridge: /u/files: t={t} entry 1: the download of getit aa0001 failed "
                       "(URLError: <urlopen error timed out>)"] and downs.calls.count("aa0001") == 1, told)
        service.DOWNLOAD_RETRY = 0.0
        downs.fail = ()
        st, body, _ = http(P_MAIN, f"/u/files?t={t}&i=1")
        check("asked again later, the download is tried again; this time it is there",
              st == 200 and body[3] == 0 and body[8] == 1 and downs.calls.count("aa0001") == 2, body[:16].hex())
        service.DOWNLOAD_RETRY = 30.0
        st, body, _ = http(P_MAIN, f"/u/files?t={t}&i=2")
        check("nothing to download: state 2, the reason as the Next prints it",
              st == 200 and body[3] == 2 and body[16:] == field(b"Nothing to download", 64), body[16:40])
        st, body, _ = http(P_MAIN, f"/u/files?t={t}&i=6")
        check("a download that holds no file (an empty folder): nothing to download either",
              st == 200 and body[3] == 2 and body[16:] == field(b"Nothing to download", 64))
        for i, what in ((4, "the downloads folder itself"), (5, "a folder outside it")):
            st, body, _ = http(P_MAIN, f"/u/files?t={t}&i={i}")
            check(f"a fetcher that gives back {what}: refused, never listed",
                  st == 200 and body[3] == 2 and body[16:] == field(b"The download failed", 64)
                  and body[8:10] == bytes(2), body[:40])

        # ---- preparing with a percentage; one that takes too long ----
        st, body, _ = http(P_MAIN, f"/u/files?t={t}&i=3&w=0")
        check("preparing, percentage not known yet", st == 200 and body[3] == 1 and body[4] in (255, 40))
        check("then the percentage the download gives",
              wait_until(lambda: http(P_MAIN, f"/u/files?t={t}&i=3&w=0")[1][3:5] == bytes((1, 40))))
        downs.percent = None
        st, body, _ = http(P_MAIN, f"/u/files?t={t}&i=7&w=0")
        time.sleep(0.2)
        check("a download that gives no length stays at 255",
              http(P_MAIN, f"/u/files?t={t}&i=7&w=0")[1][3:5] == bytes((1, 255)))
        service.DOWNLOAD_TIMEOUT = 0.4
        t0 = time.monotonic()
        st, body, _ = http(P_MAIN, f"/u/files?t={t}&i=3")
        took = time.monotonic() - t0
        check("a download that takes too long has failed: a reason, not a wait without end",
              st == 200 and body[3] == 2 and body[16:] == field(b"The download took too long", 64)
              and took < 3.0, (body[:40], round(took, 2)))
        gate.set()
        time.sleep(0.3)
        check("its end, when it comes at last, is not taken",
              http(P_MAIN, f"/u/files?t={t}&i=3&w=0")[1][3] == 2)
    finally:
        gate.set()
        bridge.stop()

    # The service's own files() and file().
    clock = Clock()
    service, _src = make_service(clock=clock)
    t = service.query("latest")["t"]
    got = service.files(t, 0)
    check("files() returns the facts and the body",
          got["state"] == "ready" and got["files"] == 1 and got["bytes"] == 14 and got["percent"] == 100
          and got["records"] == [{"f": 0, "path": f"{TOP}/file.bin", "length": 14,
                                  "crc": crc_of(b"one small file")}] and len(got["body"]) == 152, got)
    one = service.file(t, 0, 0)
    check("file() returns the length and an iterator of the bytes",
          one["length"] == 14 and one["of"] == 14 and one["last"] and one["s"] is None
          and one["path"] == f"{TOP}/file.bin" and b"".join(one["chunks"]) == b"one small file")
    here = service._results[t].downloads[0].files[0][0]
    os.replace(here, here + ".moved")
    os.replace(here + ".moved", here)
    check("once the bytes are read the file is closed (it can be renamed)", os.path.isfile(here))
    # A body that takes longer than RESULT_TTL to go out (9.7.92): the
    # result is in use until its last piece has gone, so the next file of
    # the download still finds it. Until then it was marked when the
    # request began, and a file of 5.4 MB or more ended the download.
    slow = service.file(t, 0, 0)["chunks"]
    clock.t += 601
    check("a file's bytes are still given 601 s after it was asked", b"".join(slow) == b"one small file")
    clock.t += 599
    try:
        again = service.files(t, 0)["state"]
    except BrowseError as ex:
        again = ex.http_status
    check("the result lives RESULT_TTL from the END of a file's body, not from its request",
          again == "ready", again)
    clock.t += 601
    try:
        service.files(t, 0)
        check("and is forgotten ten minutes after that, as before", False)
    except BrowseError as ex:
        check("and is forgotten ten minutes after that, as before", ex.http_status == 410, ex)
    # A result with a download lives three times the download's time on
    # the wire past its last use, when that is more than RESULT_TTL
    # (9.7.93): 27 MB are 3000 s at 9000 bytes a second, so 9000 s.
    t = service.query("latest")["t"]
    check("a small download leaves the ten minutes as they were",
          service.files(t, 0)["state"] == "ready" and service._results[t].patience < 1,
          service._results[t].patience)
    clock.t += 61                      # past the join: the next one is new
    service.DOWNLOAD_PATIENCE = 3.0 * 27_000_000 / 14     # this entry's 14 bytes count as 27 MB
    big = service.query("latest")["t"]
    check("a 27 MB download: 9000 s of patience",
          big != t and service.files(big, 0)["state"] == "ready"
          and round(service._results[big].patience) == 9000, service._results[big].patience)
    clock.t += 8999
    check("8999 s after its last use the result is still held",
          service.files(big, 0, hold=0)["state"] == "ready")
    clock.t += 9001
    try:
        service.files(big, 0)
        check("and 9001 s after it is forgotten: 410", False)
    except BrowseError as ex:
        check("and 9001 s after it is forgotten: 410", ex.http_status == 410, ex)
    del service.DOWNLOAD_PATIENCE
    t = service.query("latest")["t"]
    service.files(t, 0)
    here = service._results[t].downloads[0].files[0][0]
    for call, args, word in ((service.files, (t, 0, -1), "bad from"), (service.files, (t, 0, 0, 0), "bad n"),
                             (service.files, (t, 0, 0, 13), "bad n"), (service.files, (t, 27), "27 entries"),
                             (service.files, (t, 0, "x"), "whole"), (service.file, (t, 0, 1), "1 file(s)"),
                             (service.file, (t, 0, -1), "bad f"), (service.file, (t, 0, 0, 1), "1 slice(s)"),
                             (service.file, (t, 0, 0, -1), "bad s"), (service.file, (t, 0, "x"), "whole")):
        try:
            call(*args)
            check(f"{call.__name__}{args[1:]} is refused", False)
        except BrowseError as ex:
            check(f"{call.__name__}{args[1:]} is refused with 400", ex.http_status == 400 and word in str(ex), ex)
    try:
        service.file(t, 1, 0)
        check("file() of an entry with no manifest: 409", False)
    except BrowseError as ex:
        check("file() of an entry with no manifest: 409", ex.http_status == 409)
    clock.t += 599
    service.file(t, 0, 0)
    clock.t += 599
    check("taking a file is a use of the result", service.files(t, 0, hold=0)["state"] == "ready")
    clock.t += 601
    for call, args in ((service.files, (t, 0)), (service.file, (t, 0, 0))):
        try:
            call(*args)
            check(f"601 s after its last use: {call.__name__}() is a 410", False)
        except BrowseError as ex:
            check(f"601 s after its last use: {call.__name__}() is a 410", ex.http_status == 410)
    check("a service given no folder uses the app's own downloads folder (here, this file's)",
          BrowseService(sources={})._downloads_root is None
          and zxnu_browse.default_downloads_root() == os.path.join(TMP, "default")
          and os.path.basename(REAL_DOWNLOADS_ROOT) == zxnu_config.DOWNLOADS_ROOT_DIRNAME
          and os.path.dirname(REAL_DOWNLOADS_ROOT) == zxnu_config.ZXNU_DATA_ROOT, REAL_DOWNLOADS_ROOT)


def phase_download_rule():
    print("=== which entries may be downloaded is the app's rule: off, a 403 on both routes; on, a manifest ===")
    asked = []
    saved_api = (zxnu_api.zxdb_fetch_json, zxnu_api.zxdb_fetch_bytes, zxnu_api.zxart_fetch_json,
                 zxnu_api.zxart_fetch_bytes, zxnu_api.getit_fetch)
    saved = (zxnu_config.ZX_NEXT_UNITE_ZXDB_ENABLE_DOWNLOAD_BUTTONS,
             zxnu_config.ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS)

    def zxdb_fetch_json(path, **_kw):
        asked.append(("zxdb", path))
        return {"_id": "0046485", "_source": {"title": "Atlantis: The Game", "releases": [{"files": [
            {"path": "/pub/sinclair/games/a/Atlantis.tap.zip", "format": "Tape image"},
            {"path": "/pub/sinclair/games/a/Atlantis.z80", "format": "Snapshot"},
            {"path": "/pub/sinclair/games/a/Broken.tzx", "format": "Tape image"}]}]}}

    def zxdb_fetch_bytes(url, timeout=30):
        asked.append(("zxdb-file", url))
        if url.endswith("Broken.tzx"):
            raise OSError("HTTP Error 404: Not Found")
        return zip_of({"Atlantis.tap": b"the tape"}) if url.endswith(".zip") else b"the snapshot"

    def zxart_fetch_json(path, **_kw):
        asked.append(("zxart", path))
        return {"responseData": {"zxRelease": [
            {"file": "https://zxart.ee/file/id:1/filename:Go9x9.zip", "fileName": "Go 9x9.zip"},
            {"file": "https://zxart.ee/file/id:2/filename:go.tap", "fileName": "..\\..\\go.tap"},
            {"file": "https://zxart.ee/file/id:3/", "fileName": "page"}, {"file": ""}, "junk"]}}

    def zxart_fetch_bytes(url, timeout=30):
        asked.append(("zxart-file", url))
        return zip_of({"go9x9.nex": b"the game", "docs/manual.txt": b"how"}) if "Go9x9" in url else b"tape"

    root = new_root()
    service, _src = make_service(downloads=REAL_FETCH_DOWNLOAD, downloads_root=root)
    bridge = start(P_MAIN, service)
    try:
        (zxnu_api.zxdb_fetch_json, zxnu_api.zxdb_fetch_bytes, zxnu_api.zxart_fetch_json,
         zxnu_api.zxart_fetch_bytes, zxnu_api.getit_fetch) = (
             zxdb_fetch_json, zxdb_fetch_bytes, zxart_fetch_json, zxart_fetch_bytes, no_network)
        zxnu_browse._ZXDB_ENTRIES.clear()
        t = int.from_bytes(http(P_MAIN, "/u/list?mode=latest")[1][10:12], "little")
        for name, i, label in (("ZXDB", 13, b"ZXDB"), ("zxArt", 21, b"zxArt")):
            zxnu_config.ZX_NEXT_UNITE_ZXDB_ENABLE_DOWNLOAD_BUTTONS = False
            zxnu_config.ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS = False
            before, there = len(asked), sorted(os.listdir(root))
            rec = records_of(http(P_MAIN, f"/u/list?t={t}&page={i // 12 + 1}&w=0")[1])[i % 12]
            check(f"{name}, switch off: the list's download flag is 0, and the item's",
                  rec[0] & 0x02 == 0 and http(P_MAIN, f"/u/item?t={t}&i={i}")[1][4] & 0x02 == 0, rec[0])
            st, body, _ = http(P_MAIN, f"/u/files?t={t}&i={i}")
            check(f"{name}, switch off: /u/files is a 403",
                  st == 403 and body == b"ERR no download is offered for this entry (" + label + b")\n",
                  (st, body))
            st, body, _ = http(P_MAIN, f"/u/file?t={t}&i={i}&f=0")
            check(f"{name}, switch off: /u/file is a 403 (not a 409: the rule comes first)",
                  st == 403 and body.startswith(b"ERR no download is offered"), (st, body))
            st, body, _ = http(P_MAIN, f"/u/files?t={t}&i={i}&json=1&w=0&from=0&n=12")
            check(f"{name}, switch off: whatever is asked, 403, in the JSON shape too",
                  st == 403 and json.loads(body)["status"] == 403, (st, body))
            check(f"{name}, switch off: the source was asked nothing, and nothing was written",
                  len(asked) == before and sorted(os.listdir(root)) == there
                  and (name != "ZXDB" or there == []), (asked[before:], os.listdir(root)))
            if name == "ZXDB":
                zxnu_config.ZX_NEXT_UNITE_ZXDB_ENABLE_DOWNLOAD_BUTTONS = True
            else:
                zxnu_config.ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS = True
            rec = records_of(http(P_MAIN, f"/u/list?t={t}&page={i // 12 + 1}&w=0")[1])[i % 12]
            check(f"{name}, switch on: the flag is 1", rec[0] & 0x02 == 0x02
                  and http(P_MAIN, f"/u/item?t={t}&i={i}")[1][4] & 0x02 == 0x02, rec[0])
            st, body, _ = http(P_MAIN, f"/u/files?t={t}&i={i}")
            recs = file_records(body)
            if name == "ZXDB":
                check("ZXDB, switch on: a manifest of every file the entry lists that came, its zip "
                      "unpacked, the one that failed left out",
                      st == 200 and body[3] == 0 and recs == [
                          (8, crc_of(b"the tape"), "Atlantis/Atlantis.tap"),
                          (12, crc_of(b"the snapshot"), "Atlantis/Atlantis.z80")], (st, recs))
                check("ZXDB: asked as the app asks, into the folder its tab would use",
                      [a[0] for a in asked if a[0].startswith("zxdb")] == ["zxdb", "zxdb-file", "zxdb-file",
                                                                           "zxdb-file"]
                      and sorted(os.listdir(os.path.join(root, "atlantis the game")))
                      == ["Atlantis.tap", "Atlantis.z80"], (asked, os.listdir(root)))
            else:
                check("zxArt, switch on: the file of each release, the zip unpacked; a name that "
                      "climbs is its base name",
                      st == 200 and body[3] == 0 and recs == [
                          (3, crc_of(b"how"), "Go 9x9 for ZX Spectrum Next/docs/manual.txt"),
                          (4, crc_of(b"tape"), "Go 9x9 for ZX Spectrum Next/go.tap"),
                          (8, crc_of(b"the game"), "Go 9x9 for ZX Spectrum Next/go9x9.nex")], (st, recs))
                check("zxArt: its releases asked, into the folder its tab would use, nothing outside",
                      ("zxart", "/action:filter/export:zxRelease/filter:zxProdId=606941") in asked
                      and sorted(os.listdir(root)) == ["atlantis the game", "go 9x9 for zx spectrum next"],
                      (asked, os.listdir(root)))
            st, data, _ = http(P_MAIN, f"/u/file?t={t}&i={i}&f=0")
            check(f"{name}, switch on: its first file", st == 200 and crc_of(data) == recs[0][1], (st, data))
            zxnu_config.ZX_NEXT_UNITE_ZXDB_ENABLE_DOWNLOAD_BUTTONS = False
            zxnu_config.ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS = False
            check(f"{name}, switched off again: 403 on both, even with the manifest made",
                  http(P_MAIN, f"/u/files?t={t}&i={i}&w=0")[0] == 403
                  and http(P_MAIN, f"/u/file?t={t}&i={i}&f=0")[0] == 403
                  and http(P_MAIN, f"/u/file?t={t}&i={i}&f=0&s=0")[0] == 403)
        check("GetIt is always offered", http(P_MAIN, f"/u/files?t={t}&i=3&w=0")[0] == 200)
        try:
            REAL_FETCH_DOWNLOAD({"source": "itchio", "id": "1", "title": "x"}, root)
            check("a source with no download of its own has nothing to download", False)
        except zxnu_browse.DownloadError:
            check("a source with no download of its own has nothing to download", True)
    finally:
        (zxnu_config.ZX_NEXT_UNITE_ZXDB_ENABLE_DOWNLOAD_BUTTONS,
         zxnu_config.ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS) = saved
        (zxnu_api.zxdb_fetch_json, zxnu_api.zxdb_fetch_bytes, zxnu_api.zxart_fetch_json,
         zxnu_api.zxart_fetch_bytes, zxnu_api.getit_fetch) = saved_api
        zxnu_browse._ZXDB_ENTRIES.clear()
        bridge.stop()


# ---- itch.io: the user's own library, as the app's itch.io tab holds it -----
ITCH_COVER = "https://img.itch.zone/aW1n/{}.png"
ITCH_TEXT = "Move files to and from a Next over Wi-Fi."


def itchio_games():
    """A library as zxnu_itchio.library_games makes it. 1001 and 1003 are the
    two the app sets up from its itch.io tab; 1004 has no cover and matches
    "transfer" by its author's name only."""
    def game(gid, title, url, author, text="", kind="game", cover=True):
        return {"id": gid, "title": title, "url": url,
                "cover_url": ITCH_COVER.format(gid) if cover else "", "author": author,
                "short_text": text, "classification": kind, "min_price": 0,
                "_fav_source": "itchio", "source": "itchio"}
    return [game("1001", "CSpect", "https://mdf200.itch.io/cspect", "mdf200", "An emulator.", "tool"),
            game("1002", "ZX Next Transfer", "https://jclauzel.itch.io/zxnexttransfer", "Hi8Bytes",
                 ITCH_TEXT, "tool"),
            game("1003", "ZX Next Remote", zxnu_config.ZXNEXTREMOTE_ITCH_URL, "Hi8Bytes",
                 "Drive a Next from a PC.", "tool"),
            game("1004", "Wanted", "https://someone.itch.io/wanted", "Transfer Studio", cover=False),
            game("1005", "Night Drive", "https://someone.itch.io/night-drive", "Someone", "A game.")]


class FakeItchApp:
    """What the app holds of itch.io, in the shape zxnu_browse.ItchioApp gives
    it: `on` is whether the app is connected, `games` None is a library it
    has not loaded yet, `owned` the ids the account has a download for.
    `asked` counts the times the library was read."""

    def __init__(self, games, owned=(), on=True, collections=(), purchased=None, created=None):
        self.games, self.owned, self.on = games, set(owned), on
        self.collections, self.asked = list(collections), 0
        # The three lists apart (9.7.94): None is an app that does not say.
        self.purchased, self.created = purchased, created

    def key(self):
        return "the-key" if self.on else ""

    def library(self):
        self.asked += 1
        if not self.on:
            return None
        games = self.games
        held = {"key": "the-key", "owned": set(self.owned),
                "games": None if games is None else [dict(g) if isinstance(g, dict) else g for g in games],
                "collections": [dict(c) for c in self.collections]}
        if self.purchased is not None:
            held["purchased"] = set(self.purchased)
        if self.created is not None:
            held["created"] = [dict(g) for g in self.created]
        return held


def itch_details(entry):
    """The real detail fetcher for an itch.io entry (it asks nothing), this
    file's fake for every other."""
    return (REAL_FETCH_DETAIL if entry["source"] == "itchio" else DEFAULT_DETAILS)(entry)


def itch_service(app, **kw):
    """One GetIt entry, one zxArt entry with no picture, and the itch.io
    library `app` holds; the first token is 0x2000."""
    src = {"getit": FakeSource(getit_entries()[:1]), "zxart": FakeSource(zxart_entries()[1:2])}
    kw.setdefault("pictures", FakePictures())
    kw.setdefault("details", itch_details)
    kw.setdefault("downloads", FakeDownloads())
    kw.setdefault("downloads_root", new_root())
    return BrowseService(sources=src, first_token=0x2000, itchio=app, **kw), src


def phase_itchio():
    print("=== itch.io: the user's library in a Search, and only while the app is connected ===")
    app = FakeItchApp(itchio_games() + ["junk"], owned=("1001", "1002", "1003"))
    pics = FakePictures()
    service, _src = itch_service(app, pictures=pics)
    downs = service._downloads
    logs = []
    bridge = start(P_MAIN, service, log=logs.append)
    saved_fetch = zxnu_api._http_fetch_bytes_with_retry
    try:
        # ---- the list: GetIt's Santa, ZX Next Transfer, then the two with no picture, the library's
        # ---- Wanted before zxArt's entry (RESULT_ORDER: GetIt, the library, ZXDB, zxArt) ----
        st, body, _ = http(P_MAIN, "/u/list?mode=search&q=transfer")
        t = int.from_bytes(body[10:12], "little")
        recs = records_of(body)
        # UL, version 1, complete, 4 records, page 1 of 1, no failure, 4 entries, t, nothing pending.
        check("a search lists the library's matches with the catalogues': 4 entries, complete, no "
              "source failed, none pending",
              st == 200 and body[:16] == bytes((0x55, 0x4C, 1, 0, 4, 1, 1, 0, 4, 0, 0x00, 0x20, 0, 96,
                                                0, 0)), (st, body[:16].hex()))
        check("right after GetIt's entries, source 3: a cover is a picture, a game the account "
              "owns a download (0x03)",
              recs[0][1] == 0 and recs[1] == record(0x03, 3, 255, b"ZX Next Transfer", b"Hi8Bytes", b"tool"),
              recs[1])
        check("a game found by its author's name; no cover, so it is among the entries with no "
              "picture, the library's before zxArt's; not owned, so no download (0x00)",
              recs[3][1] == 2 and recs[2] == record(0x00, 3, 255, b"Wanted", b"Transfer Studio", b"game"),
              recs[2])
        j = json.loads(http(P_MAIN, f"/u/list?t={t}&json=1")[1])
        check("JSON: itch.io among the sources",
              j["sources"] == {"getit": "ok", "zxart": "ok", "itchio": "ok"} and j["total"] == 4
              and j["state"] == "complete", j["sources"])
        check("JSON: the entry, with the same keys as any other's",
              j["entries"][1] == {"i": 1, "source": "itchio", "id": "1002", "title": "ZX Next Transfer",
                                  "author": "Hi8Bytes", "category": "tool", "size": "", "year": 0,
                                  "rating": None, "picture": True, "download": True}
              and j["entries"][2]["source"] == "itchio" and j["entries"][2]["picture"] is False
              and j["entries"][2]["download"] is False and j["entries"][3]["source"] == "zxart",
              j["entries"][1])

        # ---- its picture: the cover, through the sheet like any other ----
        check("the page's sheet is made", sheet_ready(P_MAIN, t))
        j = json.loads(http(P_MAIN, f"/u/sheet?t={t}&json=1")[1])
        check("the sheet: the cover is fetched as any picture is; an entry with no cover is flagged "
              "and nothing is asked for it",
              [r["picture"] for r in j["records"]] == [True, True, False, False]
              and j["records"][3]["why"] == "the source lists no picture"
              and sorted(pics.calls) == ["022dd3", "1002"]
              and [e["picture_url"] for e in pics.entries if e["id"] == "1002"] == [ITCH_COVER.format("1002")],
              (j["records"], pics.calls))
        asked = []

        def fetch_bytes(url, **kw):
            asked.append((url, (kw.get("headers") or {}).get("User-Agent"), kw.get("timeout")))
            return b"the cover"

        zxnu_api._http_fetch_bytes_with_retry = fetch_bytes
        got = REAL_FETCH_PICTURE({"source": "itchio", "id": "1002", "picture_url": ITCH_COVER.format("1002")})
        check("the real picture fetcher asks for the cover as the itch.io tab does, with no User-Agent "
              "of its own",
              got == b"the cover"
              and asked == [(ITCH_COVER.format("1002"), None, zxnu_browse.PICTURE_REQUEST_TIMEOUT)], asked)
        check("no cover: no picture, and nothing is asked",
              REAL_FETCH_PICTURE({"source": "itchio", "id": "1004", "picture_url": None}) is None
              and len(asked) == 1)
        zxnu_api._http_fetch_bytes_with_retry = saved_fetch

        # ---- its detail: the library's record, nothing asked of itch.io ----
        st, body, _ = http(P_MAIN, f"/u/item?t={t}&i=1")
        # UI, version 1, the entry follows, a picture and a download, itch.io, no rating, 1 picture,
        # 1 line of 45, t, i = 1, zero.
        check("/u/item: the header, byte for byte",
              st == 200 and body[:16] == bytes((0x55, 0x49, 1, 0, 0x03, 3, 255, 1, 1, 45, 0x00, 0x20,
                                                1, 0, 0, 0)), (st, body[:16].hex()))
        check("/u/item: title, author and type from the library's record; its short text is the description",
              item_fields(body) == [field(b"ZX Next Transfer", 48), field(b"Hi8Bytes", 24),
                                    field(b"tool", 24), bytes(8), bytes(12), bytes(12)]
              and item_lines(body) == [field(ITCH_TEXT.encode(), 45)], body[16:])
        j = json.loads(http(P_MAIN, f"/u/item?t={t}&i=1&json=1")[1])
        check("/u/item, the JSON form",
              j == {"ok": True, "t": t, "i": 1, "state": "complete", "source": "itchio", "id": "1002",
                    "title": "ZX Next Transfer", "author": "Hi8Bytes", "category": "tool", "size": "",
                    "date": "", "version": "", "rating": None, "picture": True, "pictures": 1,
                    "download": True, "favourite": False, "description": ITCH_TEXT,
                    "lines": [ITCH_TEXT], "cut": False,
                    "bytes": 16 + 128 + 45}, j)
        j = json.loads(http(P_MAIN, f"/u/item?t={t}&i=2&json=1")[1])
        check("/u/item: a record with no cover and no text has no picture and no line",
              j["state"] == "complete" and j["pictures"] == 0 and j["picture"] is False
              and j["description"] == "" and j["lines"] == [] and j["download"] is False
              and j["author"] == "Transfer Studio" and j["bytes"] == 144, j)
        j = json.loads(http(P_MAIN, f"/u/pic?t={t}&i=1&k=0&json=1")[1])
        check("/u/pic: picture 0 is the cover", j["state"] == "complete" and j["picture"] is True, j)
        st, body, _ = http(P_MAIN, f"/u/pic?t={t}&i=1&k=1")
        check("/u/pic: the cover is its one picture",
              st == 400 and body == b"ERR bad k (the entry has 1 picture(s))\n", (st, body))

        # ---- the matching rule: the itch.io tab's ----
        def found(q):
            got = json.loads(http(P_MAIN, "/u/list?mode=search&json=1&q=" + urllib.parse.quote(q))[1])
            return [(e["title"], e["download"]) for e in got["entries"] if e["source"] == "itchio"]

        check("the words anywhere in the title, whatever the case",
              found("CSPECT") == [("CSpect", False)] and found("ext tra") == [("ZX Next Transfer", True)],
              (found("CSPECT"), found("ext tra")))
        check("or anywhere in the author's name; in the library's order; spaces around are not counted",
              found("hi8b") == found("  next ") == [("ZX Next Transfer", True), ("ZX Next Remote", False)],
              (found("hi8b"), found("  next ")))
        j = json.loads(http(P_MAIN, "/u/list?mode=search&q=xyzzy&json=1")[1])
        check("nothing matches: itch.io answered, with no entry",
              j["sources"]["itchio"] == "ok" and found("xyzzy") == [] and j["total"] == 2, j["sources"])

        # ---- which entries may be downloaded ----
        for q, i, what in (("cspect", 1, "CSpect, though the account owns it"),
                           ("next", 2, "ZX Next Remote, though the account owns it"),
                           ("transfer", 2, "a game the account does not own")):
            body = http(P_MAIN, f"/u/list?mode=search&q={q}")[1]
            tq = int.from_bytes(body[10:12], "little")
            st, refused, _ = http(P_MAIN, f"/u/files?t={tq}&i={i}")
            check(f"{what}: no download flag in the list nor in the item, a 403 on /u/files and "
                  "/u/file, nothing fetched",
                  records_of(body)[i][1] == 3 and records_of(body)[i][0] & 0x02 == 0
                  and http(P_MAIN, f"/u/item?t={tq}&i={i}")[1][4] & 0x02 == 0
                  and st == 403 and refused == b"ERR no download is offered for this entry (itch.io)\n"
                  and http(P_MAIN, f"/u/file?t={tq}&i={i}&f=0")[0] == 403 and downs.calls == [],
                  (records_of(body)[i][:2], st, refused, downs.calls))
        st, body, _ = http(P_MAIN, f"/u/files?t={t}&i=1")
        check("a game the account owns: its manifest, like any entry's",
              st == 200 and body[3] == 0 and downs.calls == ["1002"]
              and file_records(body) == [(14, crc_of(b"one small file"), "ZX Next Transfer/file.bin")],
              (st, file_records(body), downs.calls))
        j = json.loads(http(P_MAIN, f"/u/files?t={t}&i=1&json=1")[1])
        check("/u/files, the JSON form",
              j == {"ok": True, "t": t, "i": 1, "state": "ready", "percent": 100, "files": 1, "bytes": 14,
                    "from": 0, "reason": "",
                    "records": [{"f": 0, "path": "ZX Next Transfer/file.bin", "length": 14,
                                 "crc": crc_of(b"one small file")}]}, j)
        st, data, _ = http(P_MAIN, f"/u/file?t={t}&i=1&f=0")
        check("/u/file: its file", st == 200 and data == b"one small file", (st, data))

        # ---- Latest and Random have no itch.io ----
        read = app.asked
        for mode in ("latest", "random"):
            st, body, _ = http(P_MAIN, f"/u/list?mode={mode}")
            j = json.loads(http(P_MAIN, f"/u/list?mode={mode}&json=1")[1])
            check(f"{mode}: no itch.io - no entry, no state, no bit - and the library is not read",
                  st == 200 and body[3] == 0 and body[7] == 0 and body[12] == 0 and body[4] == 2
                  and all(r[1] != 3 for r in records_of(body))
                  and j["sources"] == {"getit": "ok", "zxart": "ok"} and app.asked == read,
                  (body[:16].hex(), j["sources"], app.asked - read))

        # ---- not connected: absent, not empty and not failed ----
        app.on = False
        st, body, _ = http(P_MAIN, "/u/list?mode=search&q=transfer")
        t_off = int.from_bytes(body[10:12], "little")
        j = json.loads(http(P_MAIN, f"/u/list?t={t_off}&json=1")[1])
        check("not connected: a search has no itch.io at all - no entry, not failed, not pending, "
              "nothing in the log",
              st == 200 and body[3] == 0 and body[7] == 0 and body[12] == 0 and body[4] == 2
              and j["sources"] == {"getit": "ok", "zxart": "ok"}
              and not [ln for ln in logs if "itchio" in ln and "did not answer" in ln],
              (body[:16].hex(), j["sources"]))
        check("it is a result of its own: the one made while connected is not joined", t_off != t)
        check("disconnected since: the download flag is off in the list and in the item, and both "
              "routes are a 403, even with the manifest made",
              records_of(http(P_MAIN, f"/u/list?t={t}&w=0")[1])[1][0] == 0x01
              and http(P_MAIN, f"/u/item?t={t}&i=1")[1][4] == 0x01
              and http(P_MAIN, f"/u/files?t={t}&i=1&w=0")[0] == 403
              and http(P_MAIN, f"/u/file?t={t}&i=1&f=0")[0] == 403 and downs.calls == ["1002"])
        app.on = True
        body = http(P_MAIN, "/u/list?mode=search&q=transfer")[1]
        check("connected again: the same search joins the result made with itch.io, not the one "
              "made without, and the download is offered again",
              int.from_bytes(body[10:12], "little") == t and body[4] == 4
              and records_of(body)[1][0] == 0x03
              and http(P_MAIN, f"/u/files?t={t}&i=1&w=0")[0] == 200, body[:16].hex())
    finally:
        zxnu_api._http_fetch_bytes_with_retry = saved_fetch
        bridge.stop()

    class Broken:
        def key(self):
            raise RuntimeError("the app is closing")

        library = key

    snap = BrowseService(sources={"getit": FakeSource([])}, itchio=Broken()).query("search", "transfer")
    check("an app that cannot say whether it is connected: no itch.io either",
          snap["sources"] == {"getit": "ok"} and snap["state"] == "complete", snap["sources"])
    check("a service given no itch.io has none",
          "itchio" not in BrowseService(sources={})._sources
          and "itchio" not in zxnu_browse.default_sources())

    # ---- a library the app has not loaded yet ----
    asked, broken = [], []
    saved = zxnu_itchio.library_games

    def library_games(key, collections, **_kw):
        asked.append((key, collections))
        if broken:
            raise OSError("no network")
        return itchio_games()

    try:
        zxnu_itchio.library_games = library_games
        shelves = [{"id": "77", "title": "Next things", "count": 3}]
        lazy = FakeItchApp(None, owned=("1002",), collections=shelves)
        service = BrowseService(sources={"getit": FakeSource(getit_entries()[:1])}, itchio=lazy)
        snap = service.query("search", "transfer")
        check("a library the app has not loaded yet is asked of itch.io as its tab asks: the "
              "account's key, its collections",
              asked == [("the-key", shelves)] and snap["sources"] == {"getit": "ok", "itchio": "ok"}
              and [(e["id"], e["download"]) for e in snap["entries"] if e["source"] == "itchio"]
              == [("1002", True), ("1004", False)], (asked, snap["sources"]))
        lazy.games = itchio_games()[:1]
        snap = service.query("search", "cspect")
        check("once the app has loaded it, the app's own copy is read and itch.io is not asked",
              len(asked) == 1 and [e["id"] for e in snap["entries"] if e["source"] == "itchio"] == ["1001"],
              asked)
        lazy.games = None
        broken.append(1)
        snap = service.query("search", "wanted")
        body = service.page_bytes(snap)
        check("that request failing is itch.io FAILED (bit 3), never an empty library; the others "
              "are listed",
              snap["state"] == "complete" and snap["sources"] == {"getit": "ok", "itchio": "failed"}
              and body[7] == 0x08 and body[12] == 0 and body[4] == 1
              and snap["new_errors"] == {"itchio": "OSError: no network"}, (snap["sources"], body[:16].hex()))
    finally:
        zxnu_itchio.library_games = saved


def phase_itchio_download():
    print("=== itch.io: the account's own download, through zxnu_itchio (faked: no network) ===")
    games = itchio_games()
    games.append(dict(games[4], id="1006", title="Lost Night", url="https://someone.itch.io/lost-night"))
    games.append(dict(games[4], id="1007", title="Night Climb",
                      url="https://a.itch.io/..\\..\\..\\zxnu-bt-climb"))
    app = FakeItchApp(games, owned=("1002", "1005", "1006", "1007"))
    # What the account can list for a game: (the game's number, its download key or None for a
    # game it made, the files, the newest first), or None.
    listed = {"1002": (9002, 77, [{"id": 501, "filename": "..\\..\\zxnt-1.8.0.zip", "size": 1},
                                  {"id": 400, "filename": "zxnt-1.7.0.zip"}]),
              "1005": (9005, None, [{"id": 502, "filename": "night.nex"}]),
              "1006": None, "1007": None}
    held = {501: zip_of({"zxnt.nex": b"the program", "docs/manual.txt": b"how"}), 502: b"a game"}
    asked = []

    def list_installable_uploads(game, key):
        asked.append(("list", dict(game), key))
        return listed[game["id"]]

    def download_api_upload(upload_id, key_id, key, dest_path, log_cb=None, progress_cb=None):
        asked.append(("fetch", upload_id, key_id, key))
        progress_cb(len(held[upload_id]), len(held[upload_id]))
        with open(dest_path, "wb") as f:
            f.write(held[upload_id])

    root = new_root()
    service, _src = itch_service(app, downloads=None, downloads_root=root)
    logs = []
    bridge = start(P_MAIN, service, log=logs.append)
    saved = (zxnu_itchio.list_installable_uploads, zxnu_itchio._download_api_upload)
    try:
        zxnu_itchio.list_installable_uploads = list_installable_uploads
        zxnu_itchio._download_api_upload = download_api_upload
        t = int.from_bytes(http(P_MAIN, "/u/list?mode=search&q=transfer")[1][10:12], "little")
        st, body, _ = http(P_MAIN, f"/u/files?t={t}&i=1")
        check("a game the account owns: the newest file it can list, its zip unpacked - the manifest "
              "is what the zip held, under the entry's title",
              st == 200 and body[3] == 0 and file_records(body) == [
                  (3, crc_of(b"how"), "ZX Next Transfer/docs/manual.txt"),
                  (11, crc_of(b"the program"), "ZX Next Transfer/zxnt.nex")], (st, file_records(body)))
        check("asked as the app's own download asks: the files the account can list for the game, "
              "then the first, with its download key",
              asked == [("list", {"id": "1002", "title": "ZX Next Transfer",
                                  "url": "https://jclauzel.itch.io/zxnexttransfer"}, "the-key"),
                        ("fetch", 501, 77, "the-key")], asked)
        there = os.path.join(root, "zx next transfer (itch.io 501)", "jclauzel", "zxnexttransfer", "files")
        check("into a folder of the entry's own under the downloads folder, laid out as the itch.io "
              "tab's; a name that climbs is its base name, the zip is gone; not the tab's own folder",
              os.listdir(root) == ["zx next transfer (itch.io 501)"]
              and sorted(os.listdir(there)) == ["docs", "zxnt.nex"], (os.listdir(root), there))
        st, data, _ = http(P_MAIN, f"/u/file?t={t}&i=1&f=1")
        check("/u/file: one of its files", st == 200 and data == b"the program", (st, data))
        check("the bridge's log says where it was put, once",
              [ln for ln in logs if "downloaded to" in ln] == [
                  f"HTTP bridge: /u/files: t={t} entry 1: itchio 1002 downloaded to {there} "
                  "(2 file(s), 14 bytes)"], [ln for ln in logs if "downloaded" in ln])

        del asked[:]
        body = http(P_MAIN, "/u/list?mode=search&q=night")[1]
        t = int.from_bytes(body[10:12], "little")
        check("three games of the library, each with the download flag",
              [(r[1], r[0]) for r in records_of(body)] == [(0, 3), (3, 3), (3, 3), (3, 3), (2, 0)],
              [(r[1], r[0]) for r in records_of(body)])
        st, body, _ = http(P_MAIN, f"/u/files?t={t}&i=1")
        check("a game the account made (no download key), a file that is no archive: that one file",
              st == 200 and body[3] == 0 and file_records(body) == [(6, crc_of(b"a game"),
                                                                    "Night Drive/night.nex")]
              and asked[-1] == ("fetch", 502, None, "the-key"), (st, file_records(body), asked))
        st, body, _ = http(P_MAIN, f"/u/files?t={t}&i=2")
        check("a game itch.io lists no file of for this account: nothing to download, said to the Next",
              st == 200 and body[3] == 2 and body[16:] == field(b"Nothing to download", 64)
              and asked[-1][0] == "list" and asked[-1][1]["id"] == "1006", (st, body[:40], asked))
        before = len(asked)
        st, body, _ = http(P_MAIN, f"/u/files?t={t}&i=3")
        check("a page address that climbs out of the entry's folder: nothing to download, and "
              "nothing is fetched or written",
              st == 200 and body[3] == 2 and body[16:] == field(b"Nothing to download", 64)
              and not [a for a in asked[before:] if a[0] == "fetch"]
              and (os.sep != "\\" or len(asked) == before)
              and sorted(os.listdir(root)) == ["night drive (itch.io 502)", "zx next transfer (itch.io 501)"]
              and not os.path.exists(os.path.join(os.path.dirname(TMP), "zxnu-bt-climb")),
              (st, body[:40], asked[before:], os.listdir(root)))

        # ---- the source's own guard, whatever the service asked ----
        source, before, kept = service._sources["itchio"], len(asked), sorted(os.listdir(root))
        for what, entry in (
                ("an entry its search did not flag", {"id": "1002", "title": "ZX Next Transfer",
                                                      "url": "https://jclauzel.itch.io/zxnexttransfer",
                                                      "download": False}),
                ("CSpect", {"id": "1001", "title": "CSpect", "url": "https://mdf200.itch.io/cspect",
                            "download": True}),
                ("a page whose address holds 'cspect'", {"id": "9", "title": "An emulator",
                                                         "url": "https://x.itch.io/my-CSpect-build",
                                                         "download": True}),
                ("ZX Next Remote", {"id": "1003", "title": "Something else",
                                    "url": zxnu_config.ZXNEXTREMOTE_ITCH_URL + "/", "download": True}),
                ("an entry with no page", {"id": "1", "title": "x", "url": "", "download": True})):
            try:
                source.download(entry, root)
                check(f"the source refuses {what}", False)
            except zxnu_browse.DownloadError:
                check(f"the source refuses {what}", len(asked) == before and sorted(os.listdir(root)) == kept)
        app.on = False
        try:
            source.download({"id": "1005", "title": "Night Drive", "download": True,
                             "url": "https://someone.itch.io/night-drive"}, root)
            check("and any entry once the app is no longer connected", False)
        except zxnu_browse.DownloadError:
            check("and any entry once the app is no longer connected", len(asked) == before)
        check("the app's rule, as the MCP server's catalog_download has it: CSpect by its name or its "
              "address, ZX Next Remote by its page alone",
              zxnu_browse.itchio_set_up_by_the_app({"title": "cspect plugin", "url": "https://a.itch.io/p"})
              and zxnu_browse.itchio_set_up_by_the_app({"title": "x", "url": zxnu_config.CSPECT_ITCH_URL})
              and not zxnu_browse.itchio_set_up_by_the_app({"title": "ZX Next Remote",
                                                            "url": "https://fan.itch.io/zxnextremote"})
              and not zxnu_browse.itchio_set_up_by_the_app({"title": "ZX Next Transfer",
                                                            "url": "https://jclauzel.itch.io/zxnexttransfer"}))
        owned = zxnu_browse.itchio_download_offered
        check("offered: owned or made, with a page, and not one of those two",
              owned({"id": 7, "url": "https://a.itch.io/g", "title": "G"}, {"7"})
              and not owned({"id": "7", "url": "https://a.itch.io/g", "title": "G"}, {"8"})
              and not owned({"id": "7", "url": "", "title": "G"}, {"7"})
              and not owned({"id": "7", "url": zxnu_config.CSPECT_ITCH_URL, "title": "CSpect"}, {"7"}))
    finally:
        zxnu_itchio.list_installable_uploads, zxnu_itchio._download_api_upload = saved
        bridge.stop()


def phase_itchio_app():
    print("=== what the app hands the service of itch.io: plain values, read and copied ===")

    class Watched(dict):
        """A dictionary that notes the keys read from it."""
        read = ()

        def get(self, key, default=None):
            self.read += (key,)
            return super().get(key, default)

    class Widget:
        """Anything of Qt the window holds: to touch it from here is the fault."""

        def __getattribute__(self, name):
            raise AssertionError(f"a widget was touched ({name})")

    called = []
    library = itchio_games() + ["junk"]
    library[0]["_pixmap"] = Widget()                    # what a tab may hang on a record
    shelves = [{"id": "77", "title": "Next things", "count": 3}]
    state = Watched({"_itchio_connected": False, "_itchio_library": library,
                     "_itchio_collections": shelves + ["junk"], "_itchio_owned": {"1001", 1002},
                     "_itchio_created": [{"id": 1003, "title": "ZX Next Remote"}, {"title": "no id"}, None],
                     "_itchio_cross_search": lambda *a: called.append(a),
                     "itchio_gallery_view": Widget(), "itchio_search_input": Widget()})
    settings = Watched({zxnu_config.SETTING_ITCHIO_API_KEY: "  the-key \n", "other": Widget()})
    app = zxnu_browse.ItchioApp(state, settings)
    check("not connected: no key, no library", app.key() == "" and app.library() is None)
    state["_itchio_connected"] = True
    got = app.library()
    check("connected: the saved key, stripped; the ids the account owns and those it made, as text; "
          "the collections, copied",
          app.key() == got["key"] == "the-key" and got["owned"] == {"1001", "1002", "1003"}
          and got["collections"] == shelves and got["collections"][0] is not shelves[0], got)
    check("the games: a copy of each record's own seven values, nothing a tab hung on it, junk left out",
          [g["id"] for g in got["games"]] == ["1001", "1002", "1003", "1004", "1005"]
          and all(tuple(g) == zxnu_browse.ItchioApp.KEYS for g in got["games"])
          and got["games"][1] == {"id": "1002", "title": "ZX Next Transfer",
                                  "url": "https://jclauzel.itch.io/zxnexttransfer",
                                  "cover_url": ITCH_COVER.format("1002"), "author": "Hi8Bytes",
                                  "short_text": ITCH_TEXT, "classification": "tool"}, got["games"][:2])
    got["games"][1]["title"] = "changed"
    del got["games"][2:]
    check("what it gives is the caller's: the app's own list and records are as they were",
          len(library) == 6 and library[1]["title"] == "ZX Next Transfer" and len(app.library()["games"]) == 5)
    box = []
    worker = threading.Thread(target=lambda: box.append(app.library()))
    worker.start()
    worker.join(10)
    check("the same from another thread", box and box[0]["owned"] == {"1001", "1002", "1003"}
          and len(box[0]["games"]) == 5)
    snap = BrowseService(sources={}, itchio=app).query("search", "TRANSFER")
    check("a service over it finds the library's entries, the owned one with its download",
          snap["sources"] == {"itchio": "ok"}
          and [(e["id"], e["download"], e["has_picture"]) for e in snap["entries"]]
          == [("1002", True, True), ("1004", False, False)], snap["entries"])
    state["_itchio_library"] = None
    check("a library not loaded yet is None, not an empty list", app.library()["games"] is None
          and app.library()["collections"] == shelves)
    del state["_itchio_created"]
    check("an account that made nothing", app.library()["owned"] == {"1001", "1002"})
    settings[zxnu_config.SETTING_ITCHIO_API_KEY] = "  "
    check("connected with no key saved: as not connected", app.key() == "" and app.library() is None)
    settings[zxnu_config.SETTING_ITCHIO_API_KEY] = "the-key"
    del state["_itchio_cross_search"]
    check("no itch.io tab was built (itch-dl is not installed): as not connected, whatever the flag says",
          app.key() == "" and app.library() is None
          and not zxnu_browse.ItchioSource(app).takes_part("search"))
    names = {"_itchio_connected", "_itchio_cross_search", "_itchio_library", "_itchio_collections",
             "_itchio_owned", "_itchio_created"}
    check("it read six values of the window and one setting, and called nothing",
          set(state.read) == names and set(settings.read) == {zxnu_config.SETTING_ITCHIO_API_KEY}
          and called == [], (sorted(set(state.read)), set(settings.read), called))
    source = zxnu_browse.ItchioSource(FakeItchApp([], on=True))
    check("the source takes part in a search alone, and has nothing for Latest and Random",
          source.takes_part("search") and not source.takes_part("latest")
          and not source.takes_part("random") and source.latest() == [] and source.random() == [])


def phase_token_guard():
    print("=== the bearer token guards /u/ routes like the others ===")
    service, _src = make_service()
    bridge = start(P_TOKEN, service, auth_token="S3cret-token")
    try:
        want = f"ERR missing or invalid {BRIDGE_TOKEN_HEADER}\n".encode()
        for path in ("/u/hello", "/u/list?mode=latest", "/u/sheet?t=4660", "/u/item?t=4660&i=0",
                     "/u/item?t=4660&i=0&p=1", "/u/feedback?t=4660&i=0", "/u/update?f=n2n&v=1.21.0",
                     "/u/pic?t=4660&i=0", "/u/files?t=4660&i=0", "/u/file?t=4660&i=0&f=0"):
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
        st, body, _ = http(P_TOKEN, "/u/item?t=4660&i=0", {BRIDGE_TOKEN_HEADER: "S3cret-token"})
        check("the right token: the entry", st == 200 and body[:4] == b"UI\x01\x00", (st, body[:16].hex()))
        st, body, _ = http(P_TOKEN, "/u/feedback?t=4660&i=0", {BRIDGE_TOKEN_HEADER: "S3cret-token"})
        check("the right token: its feedback", st == 200 and body[:4] == b"UB\x01\x00" and len(body) == 16,
              (st, body[:16].hex()))
        st, body, _ = http(P_TOKEN, "/u/pic?t=4660&i=0", {BRIDGE_TOKEN_HEADER: "S3cret-token"})
        check("the right token: its picture", st == 200 and body[:4] == b"US\x01\x00" and body[4] == 1,
              (st, body[:16].hex()))
        check("a refused request downloaded nothing", service._downloads.calls == [])
        st, body, _ = http(P_TOKEN, "/u/files?t=4660&i=0", {BRIDGE_TOKEN_HEADER: "S3cret-token"})
        check("the right token: its files", st == 200 and body[:4] == b"UF\x01\x00" and body[5] == 1,
              (st, body[:16].hex()))
        st, body, _ = http(P_TOKEN, "/u/file?t=4660&i=0&f=0", {BRIDGE_TOKEN_HEADER: "S3cret-token"})
        check("the right token: a file", st == 200 and body == b"one small file", (st, body))
        check("without it, a file is a 401 even with its manifest made",
              http(P_TOKEN, "/u/file?t=4660&i=0&f=0")[0] == 401)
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
        zxnu_browse._ZXDB_ENTRIES.clear()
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
        got = REAL_FETCH_PICTURE({"source": "zxdb", "id": "0046485", "picture_url": None},
                                 "https://zxinfo.dk/media/zxscreens/0046485/other.png")
        check("another picture than the main one is fetched by its address, the entry not asked",
              got == b"the picture" and asked == [
                  ("bytes", "https://zxinfo.dk/media/zxscreens/0046485/other.png",
                   zxnu_config.ZXDB_USER_AGENT, wait)], asked)
    finally:
        zxnu_api.zxdb_fetch_json, zxnu_api._http_fetch_bytes_with_retry = saved

    print("=== the real detail fetcher asks what the tabs' detail views ask (no network) ===")
    asked = []
    saved = (zxnu_api.getit_fetch, zxnu_api.zxdb_fetch_json, zxnu_api.zxart_fetch_json,
             zxnu_api._http_fetch_bytes_with_retry)
    broken = set()

    link = ["santa.nex"]

    def getit_fetch(path, timeout=10):
        asked.append(("getit", path, timeout))
        return (f"^IDID^022dd3^TITL^Santa & The Magic Wagon^LINK^{link[0]}^FSIZ^364KB^AUTH^Hi8Bytes"
                "^HITS^12^MD5^abc^VER^1.2^DESC^A game.\r\nIts second line.^DATE^2026-11-30^URL^http://x^")

    def zxdb_fetch_json(path, **kw):                                       # noqa: F811
        asked.append(("zxdb", path, kw.get("timeout")))
        return {"_id": "0046485", "_source": {
            "title": "Atlantis", "genreType": "Arcade Game: Maze", "originalYearOfRelease": 2026,
            "authors": [{"name": "Daleman"}], "publishers": [{"name": "Daleman Soft"}],
            "machineType": "ZX-Spectrum 48K", "language": "English", "remarks": "A remark.",
            "screens": [{"url": "/zxscreens/0046485/a-run-1.png", "type": "Running screen"},
                        {"url": "/zxscreens/0046485/a-load-1.png", "type": "Loading screen"}]}}

    def zxart_fetch_json(path, **kw):
        asked.append(("zxart", path, kw.get("timeout")))
        if any(path.startswith(b) for b in broken):
            raise OSError("no answer")
        if path.startswith("/export:zxProd/"):
            return {"responseData": {"zxProd": [{
                "id": 606941, "title": "Go 9x9", "year": 2026, "description": "<p>A board game.</p>",
                "votes": 3.91, "votesAmount": 7,
                "imagesUrls": ["https://zxart.ee/a.webp", "https://zxart.ee/b.webp"],
                "authorsInfo": [{"authorId": 5001}, {"authorId": 5002}],
                # 9002: a group zxArt has no name for (it answers no row)
                "groupsIds": [9001, 9002]}]}}
        if path.startswith("/action:filter/export:zxRelease/"):
            return {"responseData": {"zxRelease": [
                {"inlays": ["https://zxart.ee/inlay.jpg"], "ads": [],
                 "instructions": ["https://zxart.ee/a.webp",
                                  "https://zxart.ee/release/id:1/mode:download/filename:Read_Me.txt",
                                  "https://zxart.ee/release/id:2/mode:download/filename:Manual(EN).PDF"]},
                {"inlays": ["https://zxart.ee/release/id:3/mode:download/filename:Side(A).JPG"],
                 "ads": None, "instructions": None}]}}
        if path.startswith("/export:author/filter:zxProdId="):
            return {"responseData": {"author": [{"id": 5001, "title": "First Coder"}]}}
        if path.startswith("/export:author/filter:authorId=5002"):
            return {"responseData": {"author": [{"id": 5002, "title": "Second Coder"}]}}
        if path.startswith("/export:group/filter:groupId=9001"):
            return {"responseData": {"group": [{"id": 9001, "title": "Some Group"}]}}
        return {}

    try:
        (zxnu_api.getit_fetch, zxnu_api.zxdb_fetch_json, zxnu_api.zxart_fetch_json,
         zxnu_api._http_fetch_bytes_with_retry) = (getit_fetch, zxdb_fetch_json, zxart_fetch_json,
                                                   fetch_bytes)
        zxnu_browse._ZXDB_ENTRIES.clear()
        wait = zxnu_browse.DETAIL_REQUEST_TIMEOUT
        served, heads = [True], []

        def zxart_serves(url, timeout):
            heads.append((url, timeout))
            return served[0]
        real_serves, zxnu_browse._zxart_serves = zxnu_browse._zxart_serves, zxart_serves
        got = REAL_FETCH_DETAIL({"source": "getit", "id": "022dd3",
                                 "picture_url": "https://zxnext.uk/nx/022dd3/i/"})
        check("GetIt: the entry's own record, in ONE request: its description on one line, version, "
              "date, one picture; as facts its file and its downloads - and no rating asked",
              asked == [("getit", "/nx/022dd3/f/", wait)] and got ==
              {"title": "Santa & The Magic Wagon", "author": "Hi8Bytes", "size": "364KB",
               "date": "2026-11-30", "version": "1.2", "description": "A game. Its second line.",
               "pictures": ["https://zxnext.uk/nx/022dd3/i/"],
               "facts": {"file": "santa.nex", "downloads": "12"}},
              (asked, got))
        for said in ("https://zxnext.uk/files/games/santa.nex", "games/2026/santa.nex",
                     "games\\2026\\santa.nex", "/santa.nex"):
            link[0] = said
            got = REAL_FETCH_DETAIL({"source": "getit", "id": "022dd3", "picture_url": "u"})
            check(f"GetIt: the File fact is the link's base name ({said})",
                  got["facts"]["file"] == "santa.nex", got["facts"])
        link[0] = ""
        check("GetIt: no link is no File fact",
              REAL_FETCH_DETAIL({"source": "getit", "id": "022dd3"})["facts"]["file"] == "")
        link[0] = "santa.nex"
        del asked[:]
        entry = {"source": "zxdb", "id": "0046485", "picture_url": None}
        got = REAL_FETCH_DETAIL(entry)
        shots = [zxnu_api._ZXDB_MEDIA_PRIMARY + "/zxscreens/0046485/a-load-1.png",
                 zxnu_api._ZXDB_MEDIA_PRIMARY + "/zxscreens/0046485/a-run-1.png"]
        check("ZXDB: the entry's record: the whole genre, the remarks when there is no description, "
              "every screen in the app's order",
              asked == [("zxdb", "/entries/0046485", wait)] and got ==
              {"title": "Atlantis", "author": "Daleman", "category": "Arcade Game: Maze",
               "date": "2026", "description": "A remark.", "pictures": shots,
               "facts": {"publisher": "Daleman Soft", "machine": "ZX-Spectrum 48K",
                         "language": "English"}}, (asked, got))
        del asked[:]
        picture = REAL_FETCH_PICTURE(entry)
        check("ZXDB: the thumbnail after the detail asks for the record no second time, and is "
              "its first picture",
              picture == b"the picture" and asked == [("bytes", shots[0], zxnu_config.ZXDB_USER_AGENT,
                                                       zxnu_browse.PICTURE_REQUEST_TIMEOUT)], asked)
        del asked[:]
        got = REAL_FETCH_DETAIL({"source": "zxart", "id": "606941"})
        check("zxArt: the production, its releases, its authors, and the names the ids stand for",
              [a[1] for a in asked] == [
                  "/export:zxProd/language:eng/filter:zxProdId=606941",
                  "/action:filter/export:zxRelease/filter:zxProdId=606941",
                  "/export:author/filter:zxProdId=606941/limit:200/",
                  "/export:author/filter:authorId=5002/", "/export:group/filter:groupId=9001/",
                  "/export:group/filter:groupId=9002/"],
              [a[1] for a in asked])
        side = "https://zxart.ee/release/id:3/mode:download/filename:Side(A).JPG"
        check("zxArt: the description as written, groups then authors - a group with no name left "
              "out, never its number - the releases' PICTURES added once each: a .txt and a .pdf "
              "among their files are not pictures",
              got == {"title": "Go 9x9", "author": "Some Group, First Coder, Second Coder",
                      "date": 2026, "description": "<p>A board game.</p>",
                      "pictures": ["https://zxart.ee/a.webp", "https://zxart.ee/b.webp",
                                   "https://zxart.ee/inlay.jpg", side],
                      "facts": {"votes": 7}}, got)
        check("zxArt: asked ONCE whether it serves the releases' files, for the first of them",
              heads == [("https://zxart.ee/inlay.jpg", wait)], heads)
        served[0] = False
        got = REAL_FETCH_DETAIL({"source": "zxart", "id": "606941"})
        check("zxArt: when it has nothing at a release's file, the releases add no picture "
              "(no blank one on the Next)",
              got["pictures"] == ["https://zxart.ee/a.webp", "https://zxart.ee/b.webp"], got)
        served[0] = True
        del heads[:]
        broken.update(("/action:filter/export:zxRelease/", "/export:author/filter:zxProdId="))
        got = REAL_FETCH_DETAIL({"source": "zxart", "id": "606941"})
        check("zxArt: without its releases and its author list, fewer pictures and the names one by one "
              "- and nothing asked about files it did not list",
              not heads and got["pictures"] == ["https://zxart.ee/a.webp", "https://zxart.ee/b.webp"]
              and got["author"] in ("Some Group, Second Coder", "Some Group, 5001, Second Coder",
                                    "Some Group, First Coder, Second Coder"), got)
        broken.add("/export:zxProd/")
        try:
            REAL_FETCH_DETAIL({"source": "zxart", "id": "606941"})
            check("zxArt: the production itself not answering is a failure", False)
        except OSError:
            check("zxArt: the production itself not answering is a failure", True)
        check("an entry of a source with no detail has none",
              REAL_FETCH_DETAIL({"source": "itchio", "id": "1"}) == {})
        full = BrowseService._detail_of(
            {"title": "T", "author": "A", "category": "C", "size": "", "year": 1999,
             "picture_url": "https://x/p.png"},
            {"title": "", "description": "<b>D</b>", "date": 2001,
             "facts": {"file": " a.zip ", "downloads": 595, "score": "", "votes": None}})
        check("the service fills what a source left out from the list's own line, and keeps of its "
              "facts the ones that are known",
              full == {"title": "T", "author": "A", "category": "C", "size": "", "date": "2001",
                       "version": "", "description": "D", "pictures": ["https://x/p.png"],
                       "facts": {"file": "a.zip", "downloads": "595"}}, full)
        zxnu_browse._zxart_serves = real_serves
    finally:
        (zxnu_api.getit_fetch, zxnu_api.zxdb_fetch_json, zxnu_api.zxart_fetch_json,
         zxnu_api._http_fetch_bytes_with_retry) = saved
        zxnu_browse._ZXDB_ENTRIES.clear()
    check("a service made with no fetcher of its own uses the module's (here, this file's fake)",
          BrowseService(sources={})._pictures is None
          and zxnu_browse.fetch_picture is DEFAULT_PICTURES)


def prop_records(body):
    """The property lines of a /u/item body, as they are on the wire: where
    the header says they are (after its description lines), 23 bytes each."""
    at = 144 + 45 * body[8]
    return [body[at + 23 * k:at + 23 * (k + 1)] for k in range((len(body) - at) // 23)]


def prop(ink, label_len, text):
    """A 23-byte property line assembled by hand, for comparison."""
    return bytes((ink, label_len)) + field(text, 20) + b"\0"


# ---- canned feedback: GetIt's details page, zxArt's comments ----------------
STAR = "&#9733;"


def getit_page(score="", votes="", reviews=None):
    """GetIt's details page of an entry, in the markup of the real one (the
    page of GetIT-II, read once on 2026-12-07): a table of facts that ends
    with the rating, `score`/10 (`votes` votes) when a score is given; then,
    unless `reviews` is None, the Reviews heading and one block a review in
    the order given (the site's: newest first). A review is (author, score
    out of ten, date, text), the author and the text already written as HTML;
    a text of None is a review with no text block at all."""
    out = ['<!doctype html>\n<html lang="en"><head><title>X - GetIt</title></head>\n'
           '<body class="stage"><div class="table-responsive"><table class="table"><tbody>\n'
           "<tr><td><img src='/nxuploads/screenshots/x.png'><td><table class=\"table\"><tbody>"
           "<tr><td>Title</td><td>X</td></tr><tr><td>Downloads</td><td>596</td></tr>"]
    if score != "":
        out.append(f'<tr><td>Rating</td><td id="rating-display"><span style="color:#ffd700">'
                   f'{STAR * 10}</span> <span id="avg-text">{score}/10 ({votes} votes)</span></td></tr>')
    out.append('</tbody></table><div class="mt-2"><a href="/login">Log in</a> to rate this item.'
               "</div></td></tr>")
    if reviews is not None:
        out.append('<tr><td colspan="2"><h6 class="mt-2">Reviews</h6>')
        for author, mark, date, text in reviews:
            out.append('<div class="mb-3 pb-2" style="border-bottom:1px solid #333">'
                       '<div style="font-size:13px;color:#aaa">'
                       f'<strong style="color:#ddd">{author}</strong> '
                       f'<span style="color:#ffd700">{STAR * int(mark)}</span> {mark}/10 &middot; '
                       f"{date}</div>")
            if text is not None:
                out.append(f'<div style="white-space:pre-wrap">{text}</div>')
            out.append("</div>")
        out.append("</td></tr>")
    out.append("                </tbody>\n</table></div>\n<script>var done = false;</script>\n"
               "<div id=\"shot-zoom\"><strong>9</strong> 9/10 never a review</div></body></html>\n")
    return "".join(out)


# GetIT-II, the entry of the spec: 9.9/10 from 10 votes and two reviews, the newest first.
GETIT_II_PAGE = getit_page("9.9", "10", [
    ("SpeccyRay", 9, "4 Dec 2026",
     "A big step up from the first GetIt, and that one was good. It&#039;s part of my Next toolkit "
     "now."),
    ("uniforix", 10, "19 Nov 2026", "Day two with a Next and this was the first thing I installed.")])
GETIT_II_LINES = [(0xFC, b"SpeccyRay  ***** 9/10  4 Dec 2026"),
                  (0xFF, b"A big step up from the first GetIt, and that"),
                  (0xFF, b"one was good. It's part of my Next toolkit"),
                  (0xFF, b"now."),
                  (0xFF, b""),
                  (0xFC, b"uniforix  ***** 10/10  19 Nov 2026"),
                  (0xFF, b"Day two with a Next and this was the first"),
                  (0xFF, b"thing I installed.")]


class FakeOnce:
    """The one-attempt fetcher (zxnu_browse._fetch_once) under the real
    fetch_feedback: what `pages` holds for the id an address names (GetIt's
    ?item=<id>, zxArt's /id:<id>/) - a text, or an exception to raise - else
    a 404. An id in `slow` waits for `gate` first. `calls` lists (address,
    headers, wait) and `limits` how many bytes each call would read."""

    def __init__(self, pages, slow=(), gate=None):
        self.pages, self.slow, self.gate = pages, slow, gate
        self.calls, self.limits = [], []

    def __call__(self, url, headers=None, timeout=None, limit=None):
        self.calls.append((url, dict(headers or {}), timeout))
        self.limits.append(limit)
        if "/id:" in url:
            key = url.split("/id:")[1].split("/")[0]
        else:
            key = (urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("item") or [""])[0]
        if self.gate is not None and key in self.slow:
            self.gate.wait(30)
        found = self.pages.get(key, OSError("HTTP Error 404: Not Found"))
        if isinstance(found, Exception):
            raise found
        data = found if isinstance(found, bytes) else found.encode("utf-8")
        return data if limit is None else data[:limit]

    def asked(self, key):
        """How many of the calls named that id."""
        return len([1 for url, _h, _w in self.calls if f"item={key}&" in url or f"/id:{key}/" in url])


def phase_props():
    print("=== /u/item?p=1: the property lines (GetIt-II's facts), and absent p as it always was ===")
    table = {
        # GetIt-II's own screen: Author em00k / File GetIt-II.zip / Size 37KB / Downloads 595 /
        # GetIt id e1a936 / Date 05-11-26 / Rating five stars 9.9 (10).
        "022dd3": {"title": "GetIT-II", "author": "em00k", "size": "37KB", "date": "05-11-26",
                   "description": "New GetIT client.", "pictures": [pic_url("022dd3")],
                   "facts": {"file": "GetIt-II.zip", "downloads": "595", "score": "9.9", "votes": "10"}},
        # Every fact at once, a version too: nine for eight rows.
        "aa0001": {"author": f"Jos{E_ACUTE} {chr(0xA9)}", "size": "12KB", "date": "2026-11-30",
                   "version": "1.2", "description": "",
                   "facts": {"file": "A-very-long-file-name-indeed.zip", "downloads": "7",
                             "score": "7.4", "votes": "1234"}},
        # No rating, no file, no downloads: fewer lines, nothing made up.
        "aa0002": {"author": "Ann", "category": "Tool", "size": "9KB", "description": "",
                   "facts": {"score": "", "votes": ""}},
        "0046485": {"category": "Arcade Game: Maze", "author": "Daleman", "date": "2026",
                    "description": "A maze.",
                    "facts": {"publisher": "Daleman Soft", "machine": "ZX-Spectrum 48K",
                              "language": "English"}},
        "606941": {"author": "Some Group, First Coder, Second Coder", "description": "<p>Go.</p>",
                   "facts": {"votes": 7}},
        "z1": {"pictures": []},
        "z3": {"author": "Someone", "pictures": []},
        "z5": {"pictures": []},
    }
    gate = threading.Event()
    service, _src = make_service(details=FakeDetails(table, slow=("g00003",), gate=gate))
    bridge = start(P_PROPS, service)
    white, yellow = 0xFF, 0xFC
    try:
        t = int.from_bytes(http(P_PROPS, "/u/list?mode=latest")[1][10:12], "little")
        where = {}
        for page in (1, 2, 3):
            where.update({e["id"]: e["i"] for e in json.loads(http(
                P_PROPS, f"/u/list?mode=latest&t={t}&n=12&page={page}&json=1")[1])["entries"]})

        def item(entry_id, extra=""):
            return http(P_PROPS, f"/u/item?t={t}&i={where[entry_id]}{extra}")

        # ---- absent p: what 9.7.84 sends, to the byte ----
        st, plain, hd = item("022dd3")
        check("absent p: the record as it always was - 16 + 128 + 45 a line, header bytes 14 and 15 "
              "both 0",
              st == 200 and len(plain) == 144 + 45 and plain[8] == 1 and plain[14:16] == b"\0\0"
              and hd.get("Content-Length") == str(144 + 45), (st, len(plain), plain[:16].hex()))
        for extra in ("&p=0", "&p=2", "&p=", "&p=yes", "&p=11"):
            check(f"{extra[1:]}: anything else than p=1 is the same answer, byte for byte",
                  item("022dd3", extra)[1] == plain)
        j = json.loads(item("022dd3", "&json=1")[1])
        check("absent p, the JSON twin has no props either", "props" not in j and j["bytes"] == 189, j)

        # ---- p=1: GetIt, eight lines ----
        st, body, hd = item("022dd3", "&p=1")
        want = [prop(white, 10, b"Author    em00k"), prop(white, 5, b"File GetIt-II.zip"),
                prop(white, 10, b"Size      37KB"), prop(white, 10, b"Downloads 595"),
                prop(white, 10, b"GetIt id  022dd3"), prop(white, 10, b"Date      05-11-26"),
                prop(white, 10, b"Category  Game"), prop(yellow, 7, b"Rating ***** 9.9(10)")]
        check("p=1: Content-Length is 144 + 45 x lines + 23 x props, exactly; header byte 14 the "
              "number of lines, byte 15 their length, 23",
              st == 200 and len(body) == 144 + 45 + 23 * 8 == int(hd.get("Content-Length"))
              and body[14] == 8 and body[15] == 23, (st, len(body), body[:16].hex()))
        check("p=1: everything before the property lines is the record without them, but the two "
              "header bytes", body[:14] == plain[:14] and body[16:189] == plain[16:], body[:16].hex())
        check("p=1, GetIt: GetIt-II's own facts in its order, then the category, the rating last "
              "in yellow with its stars, score and votes; a value that does not fit beside a "
              "padded label is pulled left, not cut",
              prop_records(body) == want, prop_records(body))
        j = json.loads(item("022dd3", "&p=1&json=1")[1])
        check("p=1, the JSON twin: props as {label, value, ink}, the values whole",
              j["props"] == [
                  {"label": "Author", "value": "em00k", "ink": white},
                  {"label": "File", "value": "GetIt-II.zip", "ink": white},
                  {"label": "Size", "value": "37KB", "ink": white},
                  {"label": "Downloads", "value": "595", "ink": white},
                  {"label": "GetIt id", "value": "022dd3", "ink": white},
                  {"label": "Date", "value": "05-11-26", "ink": white},
                  {"label": "Category", "value": "Game", "ink": white},
                  {"label": "Rating", "value": "***** 9.9(10)", "ink": yellow}]
              and j["bytes"] == len(body), j.get("props"))

        # ---- nine facts for eight rows; a value cut; a text that is not ASCII ----
        st, body, _ = item("aa0001", "&p=1")
        got = prop_records(body)
        check("nine facts: still eight lines, none dropped - the version shares the size's line",
              st == 200 and body[14] == 8 and len(body) == 144 + 23 * 8
              and prop(white, 10, b"Size      12KB v1.2") in got
              and not any(r[2:].startswith(b"Version") for r in got), got)
        check("a value too long for its line, no row to spare: cut by the PC, ending with '..'",
              prop(white, 5, b"File A-very-long-f..") in got, got)
        check("a text that is not ASCII is transliterated; the copyright sign spelled out (32..126 "
              "alone on these lines)",
              prop(white, 10, b"Author    Jose (c)") in got
              and all(32 <= c <= 126 for r in got for c in r[2:22].rstrip(b"\0")), got)
        check("four digits of votes: the rating gives up its space before its votes",
              got[-1] == prop(yellow, 7, b"Rating ****7.4(1234)"), got[-1])
        check("every line: 23 bytes, an ink, a label length of 0 to 20, 20 bytes of text, a NUL",
              all(len(r) == 23 and r[1] <= 20 and r[22] == 0 for r in got))

        # ---- fewer facts: fewer lines, never a made-up value ----
        st, body, _ = item("aa0002", "&p=1")
        got = prop_records(body)
        check("an entry with no file, no downloads, no date and no rating has no such line",
              st == 200 and body[14] == len(got) == 4 and body[15] == 23
              and [r[2:22].rstrip(b"\0").split(b" ")[0] for r in got]
              == [b"Author", b"Size", b"GetIt", b"Category"], got)

        # ---- 0 and 1 line ----
        st, body, hd = item("z5", "&p=1")
        check("0 lines: an entry its source knows nothing of - byte 14 is 0, byte 15 is 0, and the "
              "length is the record's alone",
              st == 200 and body[14:16] == b"\0\0" and len(body) == 144 + 45 * body[8]
              and hd.get("Content-Length") == str(len(body)), (len(body), body[:16].hex()))
        j = json.loads(item("z5", "&p=1&json=1")[1])
        check("0 lines, the JSON twin: an empty list", j["props"] == [], j.get("props"))
        st, body, _ = item("z3", "&p=1")
        check("1 line: 144 + 45 x lines + 23",
              st == 200 and body[14] == 1 and body[15] == 23 and len(body) == 144 + 45 * body[8] + 23
              and prop_records(body) == [prop(white, 10, b"Author    Someone")], prop_records(body))

        # ---- zxArt: its rating stays, with its votes when zxArt gives them ----
        st, body, _ = item("606941", "&p=1")
        check("zxArt: author (on two lines while a row is spare), year, and the rating it always "
              "showed - stars, 3.9/5, the votes",
              st == 200 and prop_records(body) == [
                  prop(white, 7, b"Author Some Group,"), prop(white, 0, b"  First Coder, Sec.."),
                  prop(white, 10, b"Year      2026"), prop(yellow, 7, b"Rating **** 3.9/5(7)")],
              prop_records(body))
        st, body, _ = item("z1", "&p=1")
        check("zxArt: a rating with no vote count known is the rating alone",
              prop_records(body) == [prop(white, 10, b"Year      1991"),
                                     prop(yellow, 7, b"Rating ***** 5.0/5")], prop_records(body))
        check("...and the header's own rating byte is what it was", body[6] == 50)

        # ---- ZXDB ----
        st, body, _ = item("0046485", "&p=1")
        check("ZXDB: author, publisher, genre, year, machine, language - a long value on a second "
              "line while rows are spare, cut once they are not",
              st == 200 and prop_records(body) == [
                  prop(white, 10, b"Author    Daleman"),
                  prop(white, 10, b"Publisher Daleman"), prop(white, 0, b"  Soft"),
                  prop(white, 6, b"Genre Arcade Game:"), prop(white, 0, b"  Maze"),
                  prop(white, 10, b"Year      2026"),
                  prop(white, 8, b"Machine ZX-Spectru.."),
                  prop(white, 10, b"Language  English")], prop_records(body))

        # ---- x=1: the source and the page's address after the lines (9.7.91) ----
        green = zxnu_browse.INK_GREEN
        st, body, hd = item("0046485", "&p=1&x=1")
        got = prop_records(body)
        check("x=1, ZXDB: its eight lines as they were, then the source and its page on zxinfo.dk "
              "without 'https://', in green, twenty characters a line - eleven lines, counted",
              st == 200 and body[14] == 11 == len(got) and body[15] == 23
              and got[:8] == prop_records(item("0046485", "&p=1")[1])
              and got[8:] == [prop(white, 10, b"Source    ZXDB"),
                              prop(green, 0, b"zxinfo.dk/details/00"), prop(green, 0, b"46485")]
              and hd.get("Content-Length") == str(len(body)), got)
        j = json.loads(item("0046485", "&p=1&x=1&json=1")[1])
        check("x=1, the JSON twin: the address whole, and props what they were",
              j.get("web") == "https://zxinfo.dk/details/0046485"
              and j["props"] == json.loads(item("0046485", "&p=1&json=1")[1])["props"], j.get("web"))
        got = prop_records(item("606941", "&p=1&x=1")[1])
        check("x=1, zxArt: four lines, so the source and the address come right after them",
              got[4:] == [prop(white, 10, b"Source    zxArt"),
                          prop(green, 0, b"zxart.ee/prod/606941")] and len(got) == 6, got)
        got = prop_records(item("022dd3", "&p=1&x=1")[1])
        check("x=1, GetIt: no page for an entry (its /nx/<id>/ is the file), so the catalogue's "
              "address", got[8:] == [prop(white, 10, b"Source    GetIt"),
                                     prop(green, 0, b"zxnext.uk")], got[8:])
        check("x=1 without p=1 is the answer it always was; p=1 without x has no line more",
              item("022dd3", "&x=1")[1] == plain
              and len(prop_records(item("022dd3", "&p=1")[1])) == 8)
        line, web = (white, 4, "Fact"), (green, 0, "w")
        check("seven lines and three more: an empty line makes the eighth, so that the three stay "
              "together under the Next's two own rows; five and three follow on",
              zxnu_browse.with_web_lines([line] * 7, [web] * 3)
              == [line] * 7 + [(white, 0, "")] + [web] * 3
              and zxnu_browse.with_web_lines([line] * 5, [web] * 3) == [line] * 5 + [web] * 3)
        long = zxnu_browse.web_lines({"source": "itchio", "id": "1",
                                      "url": "https://somebody.itch.io/" + "a" * 40})
        check("an address longer than two lines is cut, ending with '..'; an entry with no address "
              "has its source alone",
              len(long) == 3 and long[2][2].endswith("..") and all(len(t) <= 20 for _i, _n, t in long)
              and zxnu_browse.web_lines({"source": "itchio", "id": "1"})
              == [(white, 10, "Source    itch.io")], long)

        # ---- pending ----
        st, body, _ = item("g00003", "&p=1&w=0")
        check("p=1, pending: the header alone, no line counted yet",
              st == 200 and len(body) == 16 and body[3] == 1 and body[14:16] == b"\0\0", body.hex())
        j = json.loads(item("g00003", "&p=1&w=0&json=1")[1])
        check("p=1, pending, the JSON twin: no props yet", j["state"] == "pending" and j["props"] == [], j)
        gate.set()
        check("...then whole, with its lines",
              wait_until(lambda: item("g00003", "&p=1&w=0")[1][3:4] == b"\0")
              and item("g00003", "&p=1")[1][14] >= 3)

        # ---- the service's own item() ----
        got = service.item(t, where["022dd3"], props=True)
        check("item(props=True): the props, and a body that carries their lines",
              [p["label"] for p in got["props"]] == ["Author", "File", "Size", "Downloads", "GetIt id",
                                                    "Date", "Category", "Rating"]
              and len(got["body"]) == 144 + 45 + 23 * 8 and "_prop_lines" not in got, got["props"])
        got = service.item(t, where["022dd3"])
        check("item(): without props, neither the key nor the lines",
              "props" not in got and len(got["body"]) == 189)
    finally:
        gate.set()
        bridge.stop()

    # ---- the composers by themselves: itch.io, the update, the limits ----
    entry = {"source": "itchio", "id": "1002", "title": "ZX Next Transfer", "rating": None}
    detail = {"author": "Hi8Bytes", "category": "tool", "size": "", "date": "", "version": "", "facts": {}}
    check("itch.io: what the library's record gives - the author and the type",
          zxnu_browse.prop_lines(zxnu_browse.entry_props(entry, detail))
          == [(white, 10, "Author    Hi8Bytes"), (white, 10, "Type      tool")])
    entry = {"source": "itchio", "id": "u", "rating": None,
             "update": {"flavor": "zxnt", "version": "1.22.0", "product": "ZX Next Transfer"}}
    check("the program's own update: Version, For, Size",
          zxnu_browse.prop_lines(zxnu_browse.entry_props(entry, dict(detail, size=""), "197KB"))
          == [(white, 10, "Version   1.22.0"), (white, 4, "For ZX Next Transfer"),
              (white, 10, "Size      197KB")])
    many = [{"label": f"L{k}", "value": "v", "ink": white} for k in range(12)]
    check("never more than eight lines, each of twenty characters at the most",
          len(zxnu_browse.prop_lines(many)) == 8
          and all(len(text) <= 20 for _ink, _n, text in zxnu_browse.prop_lines(
              [{"label": "A label far too long", "value": "x" * 90, "ink": white}] * 8)))
    check("a rating of nothing is no line; nor is one that is not a number",
          zxnu_browse.rating_prop("", 10) is None and zxnu_browse.rating_prop("0", 10, 3) is None
          and zxnu_browse.rating_prop("n/a", 10) is None)
    check("GetIt-II's rounding: 9.9 of 10 is five stars, 7.4 is four, 0.9 none",
          [zxnu_browse.rating_prop(s, 10, 1)["value"] for s in ("9.9", "7.4", "0.9")]
          == ["***** 9.9(1)", "**** 7.4(1)", "0.9(1)"])

    # ---- zxArt's party facts: a name or nothing, a place or nothing ----
    pic = {"source": "zxart", "id": "p", "title": "A picture", "rating": None, "picture": True}

    def shown(**facts):
        return [(p["label"], p["value"]) for p in zxnu_browse.entry_props(
            pic, dict(detail, author="", category="", facts=facts))]
    check("a party is shown by its name, its place when it is one",
          shown(party="Chaos Constructions 2019", place="3")
          == [("Party", "Chaos Constructions 2019"), ("Place", "3")], shown(party="CC", place="3"))
    check("place 0 is no place: no line for 0, '0', nothing, or what is no number",
          all(shown(place=v) == [] for v in (0, "0", " 0 ", "", None, "-1", "n/a")),
          [shown(place=v) for v in (0, "0", " 0 ", "", None, "-1", "n/a")])
    check("a party that is only a number (zxArt's partyId) is no line: a party is shown by name",
          all(shown(party=v) == [] for v in (311, "311", " 311 ", "", None, 0)),
          [shown(party=v) for v in (311, "311", " 311 ", "", None, 0)])

    # ---- GetIt's rating comes with its reviews (9.7.86): ONE request, one attempt, one switch ----
    check("GetIt's details request is ON as shipped (its rating and its reviews are what was asked for)",
          zxnu_browse.GETIT_DETAILS_REQUEST is True)
    check("nothing asks GetIt's /nx/<id>/r/ any more: the details page gives the rating too",
          '/r/"' not in inspect.getsource(zxnu_browse) and not hasattr(zxnu_browse, "_getit_rating"))
    once = FakeOnce({"022dd3": GETIT_II_PAGE, "aa0001": getit_page("0", "0")})
    saved = (zxnu_browse._fetch_once, zxnu_browse.GETIT_DETAILS_REQUEST)
    zxnu_browse._fetch_once = once
    try:
        check("the one request is no retrying fetcher: _fetch_once has no loop and no sleep",
              not any(word in inspect.getsource(REAL_FETCH_ONCE)
                      for word in ("for ", "while ", "sleep", "retry")))

        def rating_service(fail=()):
            return make_service(details=FakeDetails(fail=set(fail)), feedback=REAL_FETCH_FEEDBACK)

        def rating_of(got):
            return [p["value"] for p in got["props"] if p["label"] == "Rating"]

        # Off (the switch): nothing leaves the PC, whatever is asked.
        zxnu_browse.GETIT_DETAILS_REQUEST = False
        service, _src = rating_service()
        t = service.query("latest", src="getit")["t"]
        first = service.item(t, 0, props=True)
        check("switched off: the property lines are asked and NO request is made; the entry is "
              "complete, with no rating of GetIt's and no feedback",
              once.calls == [] and first["state"] == "complete" and rating_of(first) == []
              and first["feedback"] == 0 and service.feedback(t, 0)["total"] == 0 and once.calls == [],
              (once.calls, first["state"]))

        # On: once per entry, for the property lines (and the feedback) alone.
        zxnu_browse.GETIT_DETAILS_REQUEST = True
        service, _src = rating_service()
        t = service.query("latest", src="getit")["t"]
        plain = service.item(t, 0)
        check("switched on: the detail asked WITHOUT its property lines makes no such request",
              once.calls == [] and plain["state"] == "complete" and "feedback" not in plain, once.calls)
        got = service.item(t, 0, props=True)
        check("...asked WITH them: ONE request, GetIt's details page of the entry, with GetIt's user "
              "agent and the short wait - and nothing under /nx/",
              once.calls == [(zxnu_config.GETIT_BASE_URL + "/details?item=022dd3&modal=1",
                              {"User-Agent": zxnu_config.GETIT_USER_AGENT},
                              zxnu_browse.FEEDBACK_REQUEST_TIMEOUT)], once.calls)
        check("...and it serves both: the rating with its votes is a fact of the entry, and its "
              "reviews are counted",
              got["state"] == "complete" and rating_of(got) == ["***** 9.9(10)"]
              and got["feedback"] == 2, (got["state"], got.get("props"), got.get("feedback")))
        for _again in range(3):
            service.item(t, 0, props=True)
            service.feedback(t, 0)
        check("...asked again and again, the feedback too: still that one request (the answer is "
              "kept with the entry)", len(once.calls) == 1, once.calls)
        del once.calls[:]
        got = service.item(t, 1, props=True)
        check("an entry nobody rated (0/10, 0 votes) has no rating line", rating_of(got) == []
              and got["state"] == "complete" and got["feedback"] == 0, got.get("props"))
        del once.calls[:]
        got = service.item(t, 2, props=True)        # the fake has no page for it: its request fails
        for _again in range(3):
            service.item(t, 2, props=True)
        check("a details request that fails: the entry is complete without it, and it is not asked "
              "again - one attempt, in all",
              len(once.calls) == 1 and got["state"] == "complete" and rating_of(got) == []
              and got["feedback"] == 0, (once.calls, got["state"]))

        # Asked beside the entry's own record, not after it: once, whatever becomes of the record.
        del once.calls[:]
        service, _src = rating_service(fail={getit_entries()[0]["id"]})
        t = service.query("latest", src="getit")["t"]
        for _again in range(2):
            try:
                service.item(t, 0, props=True)
                check("an entry whose source gave no detail: its 502", False)
            except BrowseError as ex:
                check("an entry whose source gave no detail: its 502, as before",
                      ex.http_status == 502, ex.http_status)
        check("...and its details page was asked once, beside the record, never again",
              wait_until(lambda: len(once.calls) == 1) and len(once.calls) == 1, once.calls)
        del once.calls[:]
        service, _src = rating_service()
        snap = service.query("latest")
        for k, e in enumerate(snap["entries"]):
            if e["source"] == "zxdb":
                service.item(snap["t"], k, props=True)
        check("no such request for an entry of ZXDB, which has no feedback to ask for",
              once.calls == [], once.calls)
    finally:
        zxnu_browse._fetch_once, zxnu_browse.GETIT_DETAILS_REQUEST = saved


def feedback_records(body):
    """The lines of a /u/feedback body as they are on the wire: (ink, text)
    for each 46-byte record after the 16-byte header, the text without its
    NULs."""
    return [(body[at], body[at + 1:at + 45].rstrip(b"\0")) for at in range(16, len(body), 46)]


def feedback_header(state, count, total, first, t, i, reviews):
    """A /u/feedback header assembled by hand, for comparison."""
    return (b"UB" + bytes((1, state, count, 46)) + total.to_bytes(2, "little")
            + first.to_bytes(2, "little") + t.to_bytes(2, "little") + i.to_bytes(2, "little")
            + bytes((reviews, 0)))


SIXTY_NAME = "Reviewer" * 7 + "Name"                   # an author of 60 characters
CYRILLIC_TEXT = "".join(chr(c) for c in (0x422, 0x43E, 0x447, 0x43D, 0x44F, 0x43A)) + " =)"


def zxart_comments():
    """What zxArt answers GET /comments-data/id:<id>/ (its api/comments.yaml,
    and the shape read once on 2026-12-07): the comments in the site's order,
    the oldest first, each with its replies under it."""
    def comment(number, author, date, text, translated="", children=()):
        return {"id": number, "author": author and {"name": author, "url": "/author/1", "badges": []},
                "date": date, "content": text.replace("\n", "<br />\n"), "originalContent": text,
                "translated": translated, "canEdit": False, "canDelete": False,
                "target": {"title": "Go 9x9", "url": "/prod/606941", "type": "zxProd"},
                "parentId": None, "children": list(children)}
    return [
        comment(700001, "ref", "05.12.2026 15:57", "Use the ESXDOS release as a base.\nIt has every intro.",
                children=[comment(700004, f"Zo{E_DIAERESIS}", "06.12.2026 10:18", CYRILLIC_TEXT,
                                  'Exactly =)<br />\nSee <a href="https://example.org/x">example.org/x</a>')]),
        comment(700002, None, "05.12.2026 17:27", "An old comment with no author."),
        comment(700003, "Nobody", "05.12.2026 18:00", "")]


ZXART_LINES = [(0x1F, b"Zoe  06.12.2026 10:18"), (0xFF, b"Exactly =)"), (0xFF, b"See example.org/x"),
               (0xFF, b""),
               (0x1F, b"05.12.2026 17:27"), (0xFF, b"An old comment with no author."),
               (0xFF, b""),
               (0x1F, b"ref  05.12.2026 15:57"), (0xFF, b"Use the ESXDOS release as a base."),
               (0xFF, b"It has every intro.")]


def phase_feedback():
    print("=== /u/feedback, and the flag of /u/item?p=1: GetIt's reviews, zxArt's comments (9.7.86) ===")
    gate = threading.Event()
    pages = {
        "022dd3": GETIT_II_PAGE,
        # Rated, and nobody wrote a word: no Reviews heading at all.
        "aa0001": getit_page("8.0", "3"),
        # A page that does not parse.
        "aa0002": "<html><body><h1>503 Service Unavailable</h1></body></html>",
        # A review of three lines with blank lines in it, under an author of 60 characters; a text
        # that is not ASCII, with a word longer than a line; a review with no text.
        "g00003": getit_page("7.5", "3", [
            (SIXTY_NAME, 3, "1 Jan 2026",
             "First line.\n\n\nSecond line, after two blank ones.\nThird line."),
            ("Zo&euml; &amp; Co &copy;", 10, "31 Dec 2025",
             "Caf&eacute; &lt;b&gt;bold&lt;/b&gt;\n" + "x" * 50 + " end"),
            ("Quiet", 6, "30 Dec 2025", None)]),
        "g00004": OSError("timed out"),
        "g00005": getit_page("9", "1", [("Late", 9, "2 Feb 2026", "Worth the wait.")]),
        # Thirty reviews of one line: 30 x 2 lines and 29 empty ones between them, 89 in all.
        "g00006": getit_page("8", "30", [(f"User{k:02}", 8, f"{k + 1} Mar 2026", f"Review number {k:02}.")
                                         for k in range(30)]),
        # The heading, and no review under it.
        "g00007": getit_page("", "", []),
        "g00008": getit_page("9", "1", [("Never", 9, "3 Feb 2026", "Too late.")]),
        "606941": json.dumps(zxart_comments()),
    }
    once = FakeOnce(pages, slow=("g00005", "g00008"), gate=gate)
    retried = []
    saved = (zxnu_browse._fetch_once, zxnu_api._http_fetch_bytes_with_retry, zxnu_api.getit_fetch,
             zxnu_api.zxart_fetch_json)

    def retrying(*args, **_kw):
        retried.append(args)
        raise AssertionError("the feedback reached for a retrying fetcher")

    (zxnu_browse._fetch_once, zxnu_api._http_fetch_bytes_with_retry, zxnu_api.getit_fetch,
     zxnu_api.zxart_fetch_json) = once, retrying, retrying, retrying
    service, _src = make_service(feedback=REAL_FETCH_FEEDBACK)
    plain_service, _src = make_service()                # no feedback for anybody: 9.7.85's answers
    logs = []
    bridge = start(P_FEEDBACK, service, log=logs.append)
    yellow, white, cyan = 0xFC, 0xFF, 0x1F
    try:
        t = int.from_bytes(http(P_FEEDBACK, "/u/list?mode=latest")[1][10:12], "little")
        where = {}
        for page in (1, 2, 3):
            where.update({e["id"]: e["i"] for e in json.loads(http(
                P_FEEDBACK, f"/u/list?mode=latest&t={t}&n=12&page={page}&json=1")[1])["entries"]})
        tp = plain_service.query("latest")["t"]

        def item(entry_id, extra=""):
            return http(P_FEEDBACK, f"/u/item?t={t}&i={where[entry_id]}{extra}")

        def feedback(entry_id, extra=""):
            return http(P_FEEDBACK, f"/u/feedback?t={t}&i={where[entry_id]}{extra}")

        # ---- the flag: bit 4 of /u/item's flags byte, with p=1 only ----
        st, old, hd = item("022dd3")
        check("/u/item without p: byte for byte what 9.7.85 sends (the answer of a service that "
              "knows of no feedback), its flags a picture and a download, and nothing was asked",
              st == 200 and old == plain_service.item(tp, where["022dd3"])["body"] and old[4] == 0x03
              and len(old) == 144 + 45 == int(hd["Content-Length"]) and once.calls == [],
              (st, old[:16].hex(), once.calls))
        check("...and its JSON twin has no feedback key",
              "feedback" not in json.loads(item("022dd3", "&json=1")[1]) and once.calls == [])
        st, body, hd = item("022dd3", "&p=1")
        check("p=1, an entry with reviews: bit 4 (0x10) of the flags is set, beside the picture and "
              "the download; nothing else of the record moved",
              st == 200 and body[4] == 0x13 and body[:4] == old[:4] and body[5:14] == old[5:14]
              and body[16:189] == old[16:] and int(hd["Content-Length"]) == len(body),
              (st, body[:16].hex()))
        check("p=1: the rating line is the details page's own - one request served both",
              prop_records(body)[-1] == prop(yellow, 7, b"Rating ***** 9.9(10)")
              and once.asked("022dd3") == 1, (prop_records(body)[-1:], once.calls))
        j = json.loads(item("022dd3", "&p=1&json=1")[1])
        check("p=1, the JSON twin: feedback is the number of reviews", j["feedback"] == 2, j.get("feedback"))
        check("without p again, after all that: the same bytes as before, to the byte",
              item("022dd3")[1] == old and item("022dd3", "&p=0")[1] == old)
        for entry_id, why in (("aa0001", "rated, with no review"), ("aa0002", "a page that does not parse"),
                              ("g00004", "a request that fails"), ("g00007", "the heading and no review")):
            st, body, _ = item(entry_id, "&p=1")
            j = json.loads(item(entry_id, "&p=1&json=1")[1])
            check(f"p=1, {why}: the entry is served whole, bit 4 clear, feedback 0",
                  st == 200 and body[3] == 0 and body[4] & 0x10 == 0 and j["state"] == "complete"
                  and j["feedback"] == 0, (st, body[:16].hex(), j.get("feedback")))
        check("...and a rating the page gives is shown though nobody wrote a review",
              prop_records(item("aa0001", "&p=1")[1])[-1] == prop(yellow, 7, b"Rating **** 8.0(3)"),
              prop_records(item("aa0001", "&p=1")[1])[-1:])
        st, body, _ = item("0046485", "&p=1")
        check("p=1, ZXDB: no feedback to ask for, bit 4 clear, served at once, nothing asked",
              st == 200 and body[3] == 0 and body[4] & 0x10 == 0 and once.asked("0046485") == 0,
              (st, body[:16].hex()))

        # ---- pending, then whole; a read that never comes ----
        st, body, _ = item("g00005", "&p=1&w=0")
        check("p=1 while the details page is still read: the header alone, pending, bit 4 clear",
              st == 200 and len(body) == 16 and body[3] == 1 and body[4] & 0x10 == 0, body.hex())
        st, body, hd = feedback("g00005", "&w=0")
        check("/u/feedback meanwhile: state 1 (pending), no line, 16 bytes, total 0",
              st == 200 and body == feedback_header(1, 0, 0, 0, t, where["g00005"], 0)
              and hd.get("Content-Length") == "16", (st, body.hex()))
        j = json.loads(feedback("g00005", "&w=0&json=1")[1])
        check("...its JSON twin says pending, with nothing yet",
              j == {"ok": True, "t": t, "i": where["g00005"], "state": "pending", "count": 0,
                    "feedback": []}, j)
        service.FEEDBACK_GIVE_UP = 0.4
        t0 = time.monotonic()
        st, body, _ = item("g00008", "&p=1")
        took = time.monotonic() - t0
        check("a details page that does not come: the entry is still served in time, bit 4 clear",
              st == 200 and body[3] == 0 and body[4] & 0x10 == 0 and took < 3.0,
              (st, body[:16].hex(), round(took, 2)))
        service.FEEDBACK_GIVE_UP = BrowseService.FEEDBACK_GIVE_UP
        gate.set()
        check("the page that was only slow: whole once it is read, bit 4 set",
              wait_until(lambda: item("g00005", "&p=1&w=0")[1][3:5] == bytes((0, 0x13))))
        check("...and its line", feedback_records(feedback("g00005")[1])
              == [(yellow, b"Late  ***** 9/10  2 Feb 2026"), (white, b"Worth the wait.")])
        time.sleep(0.2)
        check("the page that came after it was given up on is not looked at: what was said stays said",
              item("g00008", "&p=1")[1][4] & 0x10 == 0
              and feedback("g00008")[1] == feedback_header(0, 0, 0, 0, t, where["g00008"], 0))

        # ---- /u/feedback: the header, the lines, the lengths ----
        st, body, hd = feedback("022dd3")
        check("the header, byte for byte: 'U' 'B', format 1, state 0, 8 lines of 46, 8 in all from "
              "line 0, t, i, 2 reviews, 0",
              st == 200 and body[:16] == feedback_header(0, 8, 8, 0, t, where["022dd3"], 2)
              and body[:16] == bytes((0x55, 0x42, 1, 0, 8, 46, 8, 0, 0, 0, 0x34, 0x12,
                                      where["022dd3"], 0, 2, 0)), body[:16].hex())
        check("16 + 46 x 8 bytes, application/octet-stream, the Content-Length exact",
              len(body) == 16 + 46 * 8 and hd.get("Content-Length") == str(len(body))
              and hd.get("Content-Type") == "application/octet-stream", (len(body), hd))
        check("the lines: the newest review first - its head in yellow (the author, five stars for "
              "9/10, the score and the date as GetIt writes them), its text in white wrapped at a "
              "space, one empty line, then the older review",
              feedback_records(body) == GETIT_II_LINES, feedback_records(body))
        check("each record: an ink, 44 bytes of characters 32..126 NUL-padded, and a NUL",
              all(len(body[at:at + 46]) == 46 and body[at + 45] == 0
                  and all(32 <= c <= 126 for c in body[at + 1:at + 45].rstrip(b"\0"))
                  and b"\0" not in body[at + 1:at + 45].rstrip(b"\0")
                  for at in range(16, len(body), 46)))
        st, jb, hd = feedback("022dd3", "&json=1")
        check("the JSON twin: the reviews whole, in the same order",
              st == 200 and hd.get("Content-Type", "").startswith("application/json")
              and json.loads(jb) == {
                  "ok": True, "t": t, "i": where["022dd3"], "state": "complete", "count": 2,
                  "feedback": [
                      {"author": "SpeccyRay", "date": "4 Dec 2026", "score": "9/10", "stars": 5,
                       "text": "A big step up from the first GetIt, and that one was good. It's part "
                               "of my Next toolkit now."},
                      {"author": "uniforix", "date": "19 Nov 2026", "score": "10/10", "stars": 5,
                       "text": "Day two with a Next and this was the first thing I installed."}]}, jb)

        # ---- none: 200 with a total of 0 ----
        for entry_id, why in (("aa0001", "an entry with no review"), ("aa0002", "a page that does not parse"),
                              ("g00007", "the heading and no review"), ("g00004", "a request that fails"),
                              ("0046485", "a ZXDB entry"), ("z1", "a zxArt entry whose id is no number")):
            st, body, hd = feedback(entry_id)
            check(f"{why}: 200, the header alone, no line, total 0, no review",
                  st == 200 and body == feedback_header(0, 0, 0, 0, t, where[entry_id], 0)
                  and hd.get("Content-Length") == "16", (st, body.hex()))
        j = json.loads(feedback("aa0002", "&json=1")[1])
        check("none, the JSON twin: complete, count 0, an empty list",
              j == {"ok": True, "t": t, "i": where["aa0002"], "state": "complete", "count": 0,
                    "feedback": []}, j)
        feedback("g00004")
        told = [ln for ln in logs if "gave no feedback" in ln]
        check("a source that did not answer is named on the console, once each (the request that "
              "failed, the page that never came); a page with no review is not",
              sorted(told) == sorted([
                  f"HTTP bridge: /u/feedback: t={t} entry {where['g00004']}: getit g00004 gave no "
                  "feedback (OSError: timed out)",
                  f"HTTP bridge: /u/feedback: t={t} entry {where['g00008']}: getit g00008 gave no "
                  "feedback (no answer after 0.4 s)"]), told)

        # ---- the head line's cut, the text's own line breaks, the wrap ----
        st, body, _ = feedback("g00003")
        got = feedback_records(body)
        check("an author of 60 characters: the head line is 44 characters, the AUTHOR cut with '..', "
              "the stars, the score and the date whole",
              got[0] == (yellow, b"ReviewerReviewerRevie..  ** 3/10  1 Jan 2026") and len(got[0][1]) == 44,
              got[0])
        check("a review of three lines: its own line breaks kept, the run of blank lines one empty line",
              got[1:5] == [(white, b"First line."), (white, b""),
                           (white, b"Second line, after two blank ones."), (white, b"Third line.")], got[1:5])
        check("one empty line after each review but the last",
              got[5] == (white, b"") and got[10] == (white, b"") and got[-1][1] != b""
              and body[:16] == feedback_header(0, 12, 12, 0, t, where["g00003"], 3), (got, body[:16].hex()))
        check("a text that is not ASCII is folded like every text, its entities decoded, the "
              "copyright sign spelled out; a word longer than a line is split",
              got[6:10] == [(yellow, b"Zoe & Co (c)  ***** 10/10  31 Dec 2025"), (white, b"Cafe <b>bold</b>"),
                            (white, b"x" * 44), (white, b"xxxxxx end")], got[6:10])
        check("a review with no text is its head line alone", got[11] == (yellow, b"Quiet  *** 6/10  30 Dec 2025"),
              got[11:])
        j = json.loads(feedback("g00003", "&json=1")[1])
        check("the JSON twin has the sources' own text: the author whole, the text not folded",
              j["count"] == 3 and j["feedback"][0]["author"] == SIXTY_NAME
              and j["feedback"][0]["text"] == "First line.\n\n\nSecond line, after two blank ones.\nThird line."
              and j["feedback"][1]["author"] == f"Zo{E_DIAERESIS} & Co {chr(0xA9)}"
              and j["feedback"][1]["text"].startswith(f"Caf{E_ACUTE} <b>bold</b>\n")
              and j["feedback"][2] == {"author": "Quiet", "date": "30 Dec 2025", "score": "6/10",
                                       "stars": 3, "text": ""}, j)

        # ---- paging by from and n ----
        st, body, hd = feedback("g00006")
        every = []
        for first in range(0, 89, 24):
            st, part, _ = feedback("g00006", f"&from={first}&n=24")
            every += feedback_records(part)
        check("89 lines: without from and n the first 24, 16 + 46 x 24 bytes, total 89, 30 reviews",
              st == 200 and body[:16] == feedback_header(0, 24, 89, 0, t, where["g00006"], 30)
              and len(body) == 16 + 46 * 24 == int(hd["Content-Length"]), (len(body), body[:16].hex()))
        check("read 24 at a time, the pages put end to end are every line once, in order",
              len(every) == 89 and every[0] == (yellow, b"User00  **** 8/10  1 Mar 2026")
              and every[1] == (white, b"Review number 00.") and every[2] == (white, b"")
              and every[87] == (yellow, b"User29  **** 8/10  30 Mar 2026")
              and every[88] == (white, b"Review number 29."), every[:3] + every[87:])
        st, body, _ = feedback("g00006", "&from=40&n=5")
        check("the middle: from=40&n=5 is lines 40 to 44, the header says count 5 and from 40",
              st == 200 and body[:16] == feedback_header(0, 5, 89, 40, t, where["g00006"], 30)
              and feedback_records(body) == every[40:45] and len(body) == 16 + 46 * 5
              and every[40] == (white, b"Review number 13.")
              and every[42] == (yellow, b"User14  **** 8/10  15 Mar 2026"), feedback_records(body))
        st, body, _ = feedback("g00006", "&from=72&n=24")
        check("the last page is short: from=72 has 17 lines", st == 200 and body[4] == 17
              and len(body) == 16 + 46 * 17 and feedback_records(body) == every[72:], body[:16].hex())
        st, body, _ = feedback("g00006", "&from=88&n=1")
        check("n=1: one line", st == 200 and body[4] == 1 and feedback_records(body) == every[88:])
        for first in (89, 90, 65535):
            st, body, hd = feedback("g00006", f"&from={first}")
            check(f"past the end (from={first}): 200, count 0, the total still said, no line",
                  st == 200 and body == feedback_header(0, 0, 89, first, t, where["g00006"], 30)
                  and hd.get("Content-Length") == "16", (st, body.hex()))

        # ---- zxArt's comments ----
        st, body, _ = item("606941", "&p=1")
        j = json.loads(item("606941", "&p=1&json=1")[1])
        check("zxArt, p=1: bit 4 for its comments (the replies count, a comment with no text does not)",
              st == 200 and body[4] == 0x11 and j["feedback"] == 3, (st, body[:16].hex(), j.get("feedback")))
        st, body, _ = feedback("606941")
        check("zxArt: the newest comment first, a reply among them; a head line in cyan with the "
              "author and the date as zxArt writes it; the translation when zxArt gives one, its "
              "line break kept and its link as text; a comment with no author shown without one",
              st == 200 and body[:16] == feedback_header(0, 10, 10, 0, t, where["606941"], 3)
              and feedback_records(body) == ZXART_LINES, feedback_records(body))
        j = json.loads(feedback("606941", "&json=1")[1])
        check("zxArt, the JSON twin: a comment has no score and no stars",
              j["count"] == 3 and [c["author"] for c in j["feedback"]] == [f"Zo{E_DIAERESIS}", "", "ref"]
              and all(c["score"] is None and c["stars"] is None for c in j["feedback"])
              and j["feedback"][2]["text"] == "Use the ESXDOS release as a base.\nIt has every intro.", j)
        check("zxArt: ONE request, the documented read of an element's comments at the site's root, "
              "with zxArt's user agent and the short wait",
              [c for c in once.calls if "zxart" in c[0]] == [
                  ("https://zxart.ee/comments-data/id:606941/?lang=eng",
                   {"User-Agent": zxnu_config.ZXART_USER_AGENT, "Accept": "application/json"},
                   zxnu_browse.FEEDBACK_REQUEST_TIMEOUT)], [c for c in once.calls if "zxart" in c[0]])

        # ---- the 400s, the 410 ----
        i0 = where["022dd3"]
        for path, word in (("/u/feedback", "missing ?t="), ("/u/feedback?i=0", "missing ?t="),
                           (f"/u/feedback?t={t}", "missing ?i="), ("/u/feedback?t=0&i=0", "bad t"),
                           ("/u/feedback?t=65536&i=0", "bad t"), ("/u/feedback?t=x&i=0", "bad t"),
                           (f"/u/feedback?t={t}&i=x", "bad i"), (f"/u/feedback?t={t}&i=-1", "bad i"),
                           (f"/u/feedback?t={t}&i=65536", "bad i"),
                           (f"/u/feedback?t={t}&i=27", "the result has 27 entries"),
                           (f"/u/feedback?t={t}&i={i0}&from=x", "bad from (want 0..65535)"),
                           (f"/u/feedback?t={t}&i={i0}&from=-1", "bad from (want 0..65535)"),
                           (f"/u/feedback?t={t}&i={i0}&from=65536", "bad from (want 0..65535)"),
                           (f"/u/feedback?t={t}&i={i0}&from=1.5", "bad from (want 0..65535)"),
                           (f"/u/feedback?t={t}&i={i0}&n=0", "bad n (want 1..24)"),
                           (f"/u/feedback?t={t}&i={i0}&n=25", "bad n (want 1..24)"),
                           (f"/u/feedback?t={t}&i={i0}&n=x", "bad n (want 1..24)"),
                           (f"/u/feedback?t={t}&i={i0}&w=7", "bad w")):
            st, body, _ = http(P_FEEDBACK, path)
            check(f"400: {path[:44]}", st == 400 and body.startswith(b"ERR ") and word.encode() in body,
                  (st, body))
        st, body, _ = http(P_FEEDBACK, f"/u/feedback?t={t}&i={i0}&n=25&json=1")
        check("400: the JSON error shape", st == 400 and json.loads(body) ==
              {"ok": False, "error": "bad n (want 1..24)", "status": 400}, body)
        gone = t + 1000 if t < 60000 else t - 1000
        st, body, _ = http(P_FEEDBACK, f"/u/feedback?t={gone}&i=0")
        check("a result that is gone: 410", st == 410 and body == b"ERR result expired\n", (st, body))
        check("a bad number is refused before the result is looked for",
              http(P_FEEDBACK, f"/u/feedback?t={gone}&i=0&n=99")[0] == 400)

        # ---- the single request ----
        for _again in range(3):
            item("022dd3", "&p=1")
            feedback("022dd3")
            feedback("g00006", "&from=24")
        counts = {key: once.asked(key) for key in pages}
        check("every entry's source was asked ONCE, whatever was asked of this PC, and how often",
              all(n == 1 for n in counts.values()), counts)
        check("...by the one-attempt fetcher, never by a retrying one; and the whole page is read "
              "(the real one is past the 4096 bytes the rating's answer took)",
              retried == [] and all(limit == zxnu_browse.FEEDBACK_READ_LIMIT for limit in once.limits)
              and zxnu_browse.FEEDBACK_READ_LIMIT > len(pages["g00006"]) > 4096, (retried, once.limits[:3]))
        check("...and of GetIt nothing but the details page: no address under /nx/",
              all(c[0].startswith(zxnu_config.GETIT_BASE_URL + "/details?item=") and c[0].endswith("&modal=1")
                  for c in once.calls if "zxart" not in c[0]) and not any("/nx/" in c[0] for c in once.calls),
              [c[0] for c in once.calls])
        check("/u/feedback asked first, before any /u/item: it starts on the source itself (g00006 "
              "was never opened)", where["g00006"] not in service._results[t].items)
    finally:
        gate.set()
        bridge.stop()
        (zxnu_browse._fetch_once, zxnu_api._http_fetch_bytes_with_retry, zxnu_api.getit_fetch,
         zxnu_api.zxart_fetch_json) = saved

    # ---- the service's own feedback() ----
    many = {"022dd3": {"items": [{"author": f"A{k}", "date": "1 Jan 2026", "score": "8/10", "stars": 4,
                                  "text": "One line."} for k in range(300)]}}
    clock = Clock()
    service, _src = make_service(feedback=FakeFeedback(many), clock=clock)
    t = service.query("latest")["t"]
    got = service.feedback(t, 0)
    check("feedback(): the facts and the body; 300 reviews are 899 lines, and the count's byte "
          "stops at 255",
          got["state"] == "complete" and got["count"] == 300 and got["total"] == 899
          and len(got["lines"]) == 24 and got["body"][:16] == feedback_header(0, 24, 899, 0, t, 0, 255)
          and service.feedback_json(got)["count"] == 300, (got["count"], got["total"]))
    text = service.feedback_text(t, 0).split("\n")
    check("feedback_text(): every line, page after page, as one text (the MCP tool's)",
          len(text) == 899 and text[:3] == ["A0  **** 8/10  1 Jan 2026", "One line.", ""]
          and text[-2:] == ["A299  **** 8/10  1 Jan 2026", "One line."]
          and service.feedback_text(t, 1) == "", (len(text), text[:3], text[-2:]))
    for args in ((27,), (-1,), ("x",), (0, -1), (0, 65536), (0, "x"), (0, 0, 0), (0, 0, 25), (0, 0, None)):
        try:
            service.feedback(t, *args)
            check(f"feedback(t, {args}) is refused", False)
        except BrowseError as ex:
            check(f"feedback(t, {args}) is refused with 400", ex.http_status == 400, ex)
    clock.t += 599
    service.feedback(t, 0, hold=0)
    clock.t += 599
    check("asking for an entry's feedback is a use of the result", service.query("", t=t)["t"] == t)
    clock.t += 601
    try:
        service.feedback(t, 0)
        check("601 s after its last use: 410", False)
    except BrowseError as ex:
        check("601 s after its last use: 410", ex.http_status == 410)

    # ---- the lines by themselves: the cap, the shapes ----
    long = zxnu_browse.clean_feedback({"items": [
        {"author": "A", "date": "D", "score": "5/10", "stars": 3, "text": "one\ntwo"} for _k in range(900)]})
    lines = zxnu_browse.feedback_lines(long["items"])
    check("the whole is capped at 2000 lines, and never ends on an empty one",
          len(long["items"]) == 900 and 1990 <= len(lines) <= 2000 and lines[-1][1] != ""
          and zxnu_browse.MAX_FEEDBACK_LINES == 2000, len(lines))
    check("a text of one very long word is not cut: it goes on line after line",
          [text for _ink, text in zxnu_browse.feedback_lines(zxnu_browse.clean_feedback(
              {"items": [{"author": "A", "text": "y" * 100}]})["items"])] == ["A", "y" * 44, "y" * 44, "y" * 12])
    check("a head line never passes 44 characters, whatever the author, and keeps its score and date",
          all(len(zxnu_browse.feedback_head(
              {"author": "N" * size, "date": "19 Nov 2026", "score": "10/10", "stars": 5})) <= 44
              and zxnu_browse.feedback_head(
                  {"author": "N" * size, "date": "19 Nov 2026", "score": "10/10", "stars": 5}
              ).endswith("  ***** 10/10  19 Nov 2026") for size in range(1, 70))
          and zxnu_browse.feedback_head({"author": "", "date": "19 Nov 2026", "score": "10/10", "stars": 5})
          == "***** 10/10  19 Nov 2026")
    check("what is not feedback is none: nothing, a text, a list, items that are no dicts",
          all(zxnu_browse.clean_feedback(bad) == {"items": [], "score": "", "votes": ""}
              for bad in (None, "", "x", [], 7, {"items": "x"}, {"items": [1, "a", None]})))

    # ---- GetIt's page, read defensively ----
    parse = zxnu_browse.getit_parse_feedback
    check("GetIT-II's page: 9.9 from 10 votes, two reviews, the page's own order",
          parse(GETIT_II_PAGE)["score"] == "9.9" and parse(GETIT_II_PAGE)["votes"] == "10"
          and [(r["author"], r["score"], r["stars"], r["date"]) for r in parse(GETIT_II_PAGE)["items"]]
          == [("SpeccyRay", "9/10", 5, "4 Dec 2026"), ("uniforix", "10/10", 5, "19 Nov 2026")],
          parse(GETIT_II_PAGE))
    check("what follows the table of the reviews is never read as one",
          len(parse(GETIT_II_PAGE)["items"]) == 2 and "never a review" in GETIT_II_PAGE)
    for bad in (None, "", "junk", "<html>", b"\xff\xfe".decode("utf-8", "replace"), "<h6>Reviews</h6>",
                '<span id="avg-text">n/a</span>', '<span id="avg-text">9.9/10</span><h6>Reviews</h6><strong>'):
        check(f"a page that is not one ({ascii(str(bad)[:24])}): no rating, no review, no exception",
              parse(bad) == {"score": "", "votes": "", "items": []}, parse(bad))
    check("one vote is a vote; single quotes and other spacing are read too",
          parse("<span id = 'avg-text' class=x> 7 / 10 ( 1 vote ) </span>")["score"] == "7"
          and parse("<span id = 'avg-text' class=x> 7 / 10 ( 1 vote ) </span>")["votes"] == "1")
    check("GetIt's score is out of ten: halved and rounded as the rating line's stars are",
          [parse(getit_page("5", "1", [("A", mark, "1 Jan 2026", "t")]))["items"][0]["stars"]
           for mark in range(0, 11)] == [0, 1, 1, 2, 2, 3, 3, 4, 4, 5, 5])

    # ---- zxArt's comments, read defensively; the language asked ----
    for bad in (None, "", {}, {"errorMessage": "No ID provided"}, [1, "a", None], [{"id": "x"}]):
        check(f"zxArt: an answer that is no list of comments ({str(bad)[:24]!r}) is none, no exception",
              zxnu_browse.zxart_parse_comments(bad) == [], zxnu_browse.zxart_parse_comments(bad))
    once = FakeOnce({"606941": "[]", "7": "not json"})
    saved = zxnu_browse._fetch_once
    zxnu_browse._fetch_once = once
    try:
        entry = {"source": "zxart", "id": "606941"}
        asked = []
        for lang in ("pol", "spa", "eng"):
            zxnu_config._zxart_set_language(lang)
            REAL_FETCH_FEEDBACK(entry)
            asked.append(once.calls[-1][0].rsplit("=", 1)[1])
        check("zxArt translates comments into English, Russian and Spanish: the tab's Spanish asks "
              "for Spanish, its Polish for English", asked == ["eng", "spa", "eng"], asked)
        try:
            REAL_FETCH_FEEDBACK({"source": "zxart", "id": "7"})
            check("zxArt: an answer that is no JSON raises (the service reads that as none)", False)
        except ValueError:
            check("zxArt: an answer that is no JSON raises (the service reads that as none)", True)
        del once.calls[:]
        check("nothing is asked for an entry with no feedback source: ZXDB, itch.io, the program's "
              "own update, a zxArt id that is no number, an entry with no id",
              all(REAL_FETCH_FEEDBACK(e) is None for e in (
                  {"source": "zxdb", "id": "0046485"}, {"source": "itchio", "id": "1002"},
                  {"source": "itchio", "id": "u", "update": {"flavor": "n2n"}},
                  {"source": "zxart", "id": "7/../x"}, {"source": "getit", "id": ""}))
              and once.calls == [], once.calls)
        saved_switch = zxnu_browse.ZXART_COMMENTS_REQUEST
        zxnu_browse.ZXART_COMMENTS_REQUEST = False
        check("zxArt's switch off: no request, no feedback",
              REAL_FETCH_FEEDBACK(entry) is None and once.calls == [], once.calls)
        zxnu_browse.ZXART_COMMENTS_REQUEST = saved_switch
        try:
            REAL_FETCH_FEEDBACK({"source": "getit", "id": "a b&c"})
        except OSError:                 # the fake has no such page: a 404
            pass
        check("an id is quoted into the address, never pasted",
              [c[0] for c in once.calls] == [zxnu_config.GETIT_BASE_URL + "/details?item=a%20b%26c&modal=1"],
              once.calls)
    finally:
        zxnu_browse._fetch_once = saved
        zxnu_config._zxart_set_language("eng")


class UpdateFolder:
    """An update source that points at a folder: `versions` maps a flavor to
    the version it offers (a Next that has that one or a newer is offered
    nothing), the file being <folder>/zxnextremote-<flavor>.nex. `gate` holds
    a fetch; `fail` makes it raise. `asked` lists the asks, `fetched` the
    fetches. Like ZxnrUpdateSource it has ask(), which gives the reason
    WITH the answer, and holds no reason of its own."""

    def __init__(self, folder, versions, gate=None, fail=None):
        self.folder, self.versions, self.gate, self.fail = folder, versions, gate, fail
        self.asked, self.fetched = [], []
        self.raises = self.says = None

    def __call__(self, flavor, have):
        return self.ask(flavor, have)[0]

    def ask(self, flavor, have):
        self.asked.append((flavor, have))
        if self.raises is not None:
            raise self.raises
        if self.says is not None:
            return self.says, ""
        version = self.versions.get(flavor)
        mine = tuple(int(p) for p in have.split(".") if p)
        if not version or tuple(int(p) for p in version.split(".")) <= mine:
            return None, "up to date (the folder has %s)" % (version or "nothing")

        def fetch():
            self.fetched.append(flavor)
            if self.gate is not None:
                self.gate.wait(30)
            if self.fail is not None:
                raise self.fail
            return os.path.join(self.folder, f"zxnextremote-{flavor}.nex")
        return {"version": version, "fetch": fetch}, ""


def phase_update():
    print("=== /u/update: the program's own update, asked by the Next, and its one-entry result ===")
    folder = os.path.join(new_root(), "pkg")
    os.makedirs(folder)
    nex = b"Next" + bytes(range(256)) * 9 + b"the end"         # 2315 bytes: three slices
    for flavor in ("n2n", "zxnt"):
        with open(os.path.join(folder, f"zxnextremote-{flavor}.nex"), "wb") as f:
            f.write(nex)
    with open(os.path.join(folder, "not-for-the-next.txt"), "wb") as f:
        f.write(b"a neighbour of the .nex, never listed and never served")
    source = UpdateFolder(folder, {"n2n": "1.22.0", "zxnt": "1.22.0", "httpbridge": "1.21.0"})
    service, _src = make_service(update_source=source)
    logs = []
    bridge = start(P_UPDATE, service, log=logs.append)
    bare = start(P_UPDATE_NOSVC, None)
    try:
        # ---- 501, and the 400s ----
        st, body, _ = http(P_UPDATE_NOSVC, "/u/update?f=n2n&v=1.21.0")
        check("a bridge with no catalogue service: 501",
              st == 501 and body == b"ERR this bridge has no catalogue service\n", (st, body))
        for path, why in (("/u/update", "no f"), ("/u/update?v=1.21.0", "no f"),
                          ("/u/update?f=n2n", "no v"), ("/u/update?f=n2n&v=", "an empty v"),
                          ("/u/update?f=next&v=1.21.0", "a flavor that is none"),
                          ("/u/update?f=n2n&v=1.21a", "a v with a letter"),
                          ("/u/update?f=n2n&v=1.21.0-beta", "a v with more than digits and dots"),
                          ("/u/update?f=n2n&v=...", "a v with no digit"),
                          ("/u/update?f=n2n&v=1.", "a v that ends on a dot"),
                          ("/u/update?f=n2n&v=1..2", "a v with two dots in a row"),
                          ("/u/update?f=n2n&v=.1", "a v that starts with a dot"),
                          ("/u/update?f=n2n&v=1.21.", "a version and a dot"),
                          ("/u/update?f=n2n&v=123456789.12", "a v of twelve characters")):
            st, body, _ = http(P_UPDATE, path)
            check(f"{why}: 400, the usual refusal", st == 400 and body.startswith(b"ERR "), (st, body))
        st, body, _ = http(P_UPDATE, "/u/update?f=n2n&json=1")
        check("a 400, the JSON shape", st == 400 and json.loads(body)["status"] == 400, (st, body))
        check("a refused ask asked the update source nothing", source.asked == [])

        # ---- 204: nothing newer ----
        for have, why in (("1.22.0", "the same version"), ("1.22.1", "a Next that is newer"),
                          ("2.0", "a Next that is much newer")):
            st, body, hd = http(P_UPDATE, f"/u/update?f=n2n&v={have}")
            check(f"{why}: 204, Content-Length 0, no body",
                  st == 204 and body == b"" and hd.get("Content-Length") == "0", (st, body, hd))
        st, body, _ = http(P_UPDATE, "/u/update?f=httpbridge&v=1.21.0")
        check("a flavor the source has nothing newer for: 204", st == 204 and body == b"")
        st, body, _ = http(P_UPDATE, "/u/update?f=n2n&v=1.22.0&json=1")
        check("nothing newer, the JSON twin: 200 and update false",
              st == 200 and json.loads(body) == {"ok": True, "update": False}, (st, body))
        check("each of those asks is a line on the console, with who asked and why not",
              sum("asked for an update: up to date (the folder has 1.22.0)" in ln for ln in logs) == 4
              and any("127.0.0.1 (ZX Next Remote n2n 1.22.1) asked for an update: up to date" in ln
                      for ln in logs), logs)
        check("an ask that offers nothing makes no result", not service._results)

        # ---- a source that is not to be believed, or fails: 204, with the reason ----
        for says, why in (({"version": "1.22.0-beta", "fetch": lambda: ""}, "a version with a letter"),
                          ({"version": "", "fetch": lambda: ""}, "an empty version"),
                          ({"version": "123456789.12", "fetch": lambda: ""}, "twelve characters"),
                          ({"version": "....", "fetch": lambda: ""}, "no digit"),
                          ({"version": "1.22.", "fetch": lambda: ""}, "a version that ends on a dot"),
                          ({"version": "1..22", "fetch": lambda: ""}, "two dots in a row"),
                          ({"version": "1.22.0"}, "no fetch"), ("1.22.0", "not a dict")):
            source.says = says
            st, body, _ = http(P_UPDATE, "/u/update?f=n2n&v=1.21.0")
            check(f"the source answers {why}: refused, 204", st == 204 and body == b"", (st, body))
        source.says, source.raises = None, OSError("no network")
        st, body, _ = http(P_UPDATE, "/u/update?f=n2n&v=1.21.0")
        check("the source raises: 204, never an update made of a failure", st == 204 and body == b"")
        source.raises = None
        check("...and the console says why each time",
              sum("the update source's answer cannot be sent" in ln for ln in logs) == 8
              and any("the update source failed (OSError: no network)" in ln for ln in logs), logs[-10:])
        check("still no result", not service._results)

        # ---- the plain hook, with no ask(): update_source(flavor, have) ----
        plain = make_service(update_source=lambda flavor, have: None)[0]
        check("a source that is only a callable still answers: None is nothing newer, the reason "
              "the service's own",
              plain.update("n2n", "1.21.0") == {"update": False, "why": "up to date"})
        fetched = make_service(update_source=lambda flavor, have: {
            "version": "9.9", "fetch": lambda: ""})[0].update("zxnt", "1.21.0")
        check("...and its dict is the update", fetched["update"] and fetched["version"] == "9.9", fetched)

        # ---- the reason comes back with the answer: never another Next's ----
        class TwoAtOnce:
            """Two asks inside the source at the same moment, each with its own reason."""
            def __init__(self):
                self.inside = threading.Barrier(2, timeout=10)

            def ask(self, flavor, have):
                self.inside.wait()              # both asks are in before either answers
                return None, f"up to date for {flavor} {have}"
        both, said = make_service(update_source=TwoAtOnce())[0], {}

        def one(flavor, have):
            said[flavor] = both.update(flavor, have)["why"]
        pair = [threading.Thread(target=one, args=a) for a in (("n2n", "1.1"), ("zxnt", "2.2"))]
        for th in pair:
            th.start()
        for th in pair:
            th.join(15)
        check("two Nexts asking at the same moment are each told their own reason",
              said == {"n2n": "up to date for n2n 1.1", "zxnt": "up to date for zxnt 2.2"}, said)

        # ---- no source at all: 204 ----
        check("a service with no update source: nothing newer, ever",
              make_service()[0].update("n2n", "0.0.1") == {
                  "update": False, "why": "this service has no update source"})

        # ---- 200 ----
        del logs[:]
        st, body, hd = http(P_UPDATE, "/u/update?f=n2n&v=1.21.0")
        t = int.from_bytes(body[3:5], "little")
        check("a newer version: 200, 'U' 'P' 1, the result's token, the version's text and nothing "
              "after it",
              st == 200 and body == b"UP\x01" + t.to_bytes(2, "little") + b"1.22.0" and 1 <= t <= 65535
              and hd.get("Content-Type") == "application/octet-stream"
              and hd.get("Content-Length") == "11", (st, body, hd))
        check("the console: who asked, and what was offered",
              any("127.0.0.1 (ZX Next Remote n2n 1.21.0) asked for an update: 1.22.0 offered" in ln
                  for ln in logs), logs)
        check("the ask fetched nothing: the file is had when the manifest is asked for",
              source.fetched == [])
        st, body, _ = http(P_UPDATE, "/u/update?f=n2n&v=1.21.0&json=1")
        check("the JSON twin, and the same result for the same update asked again",
              st == 200 and json.loads(body) == {"ok": True, "update": True, "version": "1.22.0", "t": t},
              (st, body))
        st, body, _ = http(P_UPDATE, "/u/update?f=n2n&v=1.9.3")
        check("1.9.3 is older than 1.22.0: dotted numbers, not text", st == 200 and body[5:] == b"1.22.0")

        # ---- the result walked: list ----
        st, body, _ = http(P_UPDATE, f"/u/list?mode=latest&page=1&n=12&t={t}&w=0")
        title = b"ZX Next Remote 1.22.0"
        check("/u/list with that t: one page, one entry, complete, no source failed or pending",
              st == 200 and len(body) == 16 + 96 and body[:8] == bytes((0x55, 0x4C, 1, 0, 1, 1, 1, 0))
              and body[8:10] == b"\x01\x00" and int.from_bytes(body[10:12], "little") == t
              and body[12] == 0 and body[13] == 96 and body[14] == 0, body[:16].hex())
        check("the entry: a download offered, no picture, the program's name and the new version, "
              "its author",
              records_of(body) == [record(0x02, 3, 255, title, b"Julien Clauzel Hi8Bytes", b"Update")],
              records_of(body))
        wrong = []
        for extra, code in (("&src=getit", 1), ("&src=zxdb", 2), ("&src=zxart", 3), ("&src=itchio", 4),
                            ("&src=all", 0), ("", 0)):
            for mode in ("latest", "random", "search&q=santa"):
                st, again, _ = http(P_UPDATE, f"/u/list?mode={mode}&page=1&n=12&t={t}&w=0{extra}")
                if not (st == 200 and again[14] == code and again[16:] == body[16:]
                        and again[:14] == body[:14]):
                    wrong.append((mode, extra, st, again[:16].hex()))
        check("/u/list with that t answers its one page whatever mode and src say, and says back "
              "the src it was asked (a Next refuses a list under another name)", not wrong, wrong)
        j = json.loads(http(P_UPDATE, f"/u/list?t={t}&json=1&src=zxart")[1])
        check("the list's JSON twin",
              j["total"] == 1 and j["state"] == "complete" and j["src"] == "zxart" and j["entries"] == [{
                  "i": 0, "source": "itchio", "id": "zxnextremote-n2n-1.22.0",
                  "title": "ZX Next Remote 1.22.0", "author": "Julien Clauzel Hi8Bytes",
                  "category": "Update", "size": "", "year": 0, "rating": None, "picture": False,
                  "download": True}], j)
        st, sheet, _ = http(P_UPDATE, f"/u/sheet?t={t}&page=1&n=12&w=2")
        check("its sheet: one cell, no picture, and nothing fetched for it",
              st == 200 and sheet[:2] == b"US" and service._pictures.calls == [], (st, sheet[:16].hex()))

        # ---- item ----
        st, body, _ = http(P_UPDATE, f"/u/item?t={t}&i=0&p=1")
        lines = [ln.rstrip(b"\0").decode() for ln in item_lines(body[:144 + 45 * body[8]])]
        check("/u/item: the entry, a download offered, no picture, its few lines of 44 characters "
              "at the most",
              st == 200 and body[:8] == bytes((0x55, 0x49, 1, 0, 0x02, 3, 255, 0))
              and 3 <= body[8] <= 6 and all(len(ln) <= 44 for ln in lines)
              and item_fields(body)[:2] == [field(title, 48), field(b"Julien Clauzel Hi8Bytes", 24)]
              and item_fields(body)[5] == field(b"1.22.0", 12), (body[:16].hex(), lines))
        said = " ".join(lines)
        check("...which say what it is, where D writes it, and to start the program again",
              "update of the program you are running" in said and "c:/games" in said
              and "start it again" in said, said)
        check("its property lines: Version and For; the size is not known before the file is had",
              prop_records(body) == [prop(0xFF, 10, b"Version   1.22.0"),
                                     prop(0xFF, 4, b"For ZX Next Remote")], prop_records(body))

        # ---- files, file ----
        st, body, _ = http(P_UPDATE, f"/u/files?t={t}&i=0")
        crc = crc_of(nex)
        check("/u/files: ready, ONE file, '@zxnextremote-n2n.nex' - the '@' for \"the program "
              "itself\" - with its real size and CRC-32",
              st == 200 and body[:8] == bytes((0x55, 0x46, 1, 0, 100, 1, 136, 0))
              and body[8:10] == b"\x01\x00" and int.from_bytes(body[12:16], "little") == len(nex)
              and file_records(body) == [(len(nex), crc, "@zxnextremote-n2n.nex")],
              (body[:16].hex(), file_records(body)))
        check("the file was had once, when the manifest was asked for", source.fetched == ["n2n"])
        j = json.loads(http(P_UPDATE, f"/u/files?t={t}&i=0&json=1")[1])
        check("the manifest's JSON twin",
              j["state"] == "ready" and j["files"] == 1 and j["records"] == [
                  {"f": 0, "path": "@zxnextremote-n2n.nex", "length": len(nex), "crc": crc}], j)
        st, body, hd = http(P_UPDATE, f"/u/file?t={t}&i=0&f=0")
        check("/u/file: the .nex whole", st == 200 and body == nex
              and hd.get("Content-Length") == str(len(nex)), (st, len(body)))
        pieces = [http(P_UPDATE, f"/u/file?t={t}&i=0&f=0&s={s}")[1] for s in range(3)]
        check("/u/file: and in slices of 1024 bytes",
              [len(p) for p in pieces] == [1024, 1024, len(nex) - 2048] and b"".join(pieces) == nex,
              [len(p) for p in pieces])
        check("/u/file: a slice past its end, and a second file, are 400s: the folder's other file "
              "is not in the manifest",
              http(P_UPDATE, f"/u/file?t={t}&i=0&f=0&s=3")[0] == 400
              and http(P_UPDATE, f"/u/file?t={t}&i=0&f=1")[0] == 400)
        st, body, _ = http(P_UPDATE, f"/u/item?t={t}&i=0&p=1")
        check("once the file is on this PC the entry's lines give its size",
              prop_records(body)[-1] == prop(0xFF, 10, b"Size      2KB"), prop_records(body))
        check("an entry past the one: 400", http(P_UPDATE, f"/u/item?t={t}&i=1")[0] == 400)

        # ---- ZX Next Transfer: its own name, its own file ----
        st, body, _ = http(P_UPDATE, "/u/update?f=zxnt&v=1.21.0")
        t2 = int.from_bytes(body[3:5], "little")
        st, body, _ = http(P_UPDATE, f"/u/list?mode=latest&t={t2}&w=0")
        check("flavor zxnt: another result, titled ZX Next Transfer",
              t2 != t and records_of(body)[0][4:52] == field(b"ZX Next Transfer 1.22.0", 48),
              records_of(body))
        j = json.loads(http(P_UPDATE, f"/u/files?t={t2}&i=0&json=1")[1])
        check("...and its manifest names '@zxnextremote-zxnt.nex'",
              [r["path"] for r in j["records"]] == ["@zxnextremote-zxnt.nex"], j)

        # ---- a fetch that takes its time, then one that fails ----
        gate = threading.Event()
        slow = UpdateFolder(folder, {"n2n": "1.23.0"}, gate=gate)
        service._update_source = slow
        t3 = int.from_bytes(http(P_UPDATE, "/u/update?f=n2n&v=1.22.0")[1][3:5], "little")
        st, body, _ = http(P_UPDATE, f"/u/files?t={t3}&i=0&w=0")
        check("while the package is still being fetched the manifest is \"being prepared\" (state 1)",
              st == 200 and body[3] == 1 and body[5] == 0 and len(body) == 16, body.hex())
        check("...and its file is not to be had yet: 409",
              http(P_UPDATE, f"/u/file?t={t3}&i=0&f=0")[0] == 409)
        gate.set()
        check("...then ready, as for any entry",
              wait_until(lambda: http(P_UPDATE, f"/u/files?t={t3}&i=0&w=0")[1][3] == 0))
        broken = UpdateFolder(folder, {"n2n": "1.24.0"}, fail=RuntimeError("itch.io said no"))
        service._update_source = broken
        t4 = int.from_bytes(http(P_UPDATE, "/u/update?f=n2n&v=1.22.0")[1][3:5], "little")
        st, body, _ = http(P_UPDATE, f"/u/files?t={t4}&i=0")
        check("a fetch that raises: the manifest has failed, with a line for the Next",
              st == 200 and body[3] == 2 and body[16:80] == field(b"The download failed", 64),
              body[:40])
        gone = UpdateFolder(os.path.join(folder, "nowhere"), {"n2n": "1.25.0"})
        service._update_source = gone
        t5 = int.from_bytes(http(P_UPDATE, "/u/update?f=n2n&v=1.22.0")[1][3:5], "little")
        st, body, _ = http(P_UPDATE, f"/u/files?t={t5}&i=0")
        check("a fetch that gives a file that is not there: failed, and said so",
              st == 200 and body[3] == 2
              and body[16:80] == field(b"The update's file is not on the PC", 64), body[:60])
        check("the results of five updates are five results; none was joined by a Latest",
              len({t, t2, t3, t4, t5}) == 5
              and int.from_bytes(http(P_UPDATE, "/u/list?mode=latest")[1][10:12], "little")
              not in (t, t2, t3, t4, t5))
    finally:
        bridge.stop()
        bare.stop()

    # ---- the token guard ----
    source = UpdateFolder(folder, {"n2n": "1.22.0"})
    service, _src = make_service(update_source=source)
    bridge = start(P_UPDATE_TOKEN, service, auth_token="S3cret-token")
    try:
        st, body, _ = http(P_UPDATE_TOKEN, "/u/update?f=n2n&v=1.21.0")
        check("behind the token guard like every /u/ route: no token, 401, and nothing asked",
              st == 401 and source.asked == [], (st, body))
        st, body, _ = http(P_UPDATE_TOKEN, "/u/update?f=n2n&v=1.21.0", {BRIDGE_TOKEN_HEADER: "S3cret-token"})
        check("with the token: the update", st == 200 and body[:3] == b"UP\x01" and body[5:] == b"1.22.0")
        st, body, _ = http(P_UPDATE_TOKEN, "/u/update?f=n2n&v=1.22.0", {BRIDGE_TOKEN_HEADER: "S3cret-token"})
        check("with the token: nothing newer", st == 204 and body == b"")
    finally:
        bridge.stop()


def phase_update_source():
    print("=== ZxnrUpdateSource: the package on this PC, then what itch.io lists (no network) ===")
    Source = zxnu_browse.ZxnrUpdateSource
    key_check, key_api = zxnu_config.SETTING_ZXNEXTREMOTE_UPDATE_CHECK, zxnu_config.SETTING_ITCHIO_API_KEY

    def data_root(*versions, flavors=("n2n", "httpbridge", "zxnt")):
        """A data root holding those extracted packages, as the itch.io tab lays them out."""
        root = new_root()
        files = os.path.join(root, zxnu_config.DOWNLOADS_CSPECT_DIRNAME, "jclauzel", "zxnextremote",
                             "files")
        os.makedirs(files)
        for version in versions:
            os.makedirs(os.path.join(files, f"zxnextremote-{version}"))
            for flavor in flavors:
                with open(os.path.join(files, f"zxnextremote-{version}",
                                       f"zxnextremote-{flavor}.nex"), "wb") as f:
                    f.write(f"{flavor} {version}".encode())
        return root, files

    def no_itch(_key):
        raise AssertionError("itch.io was asked with no API key set")

    # ---- rule 1: the newest package on this PC ----
    root, files = data_root("1.20.0", "1.22.0")
    source = Source({}, data_root=root, latest=no_itch)
    offer = source("n2n", "1.21.0")
    nex = os.path.join(files, "zxnextremote-1.22.0", "zxnextremote-n2n.nex")
    check("the newest package on this PC is newer than the Next: offered, its .nex the file",
          offer is not None and offer["version"] == "1.22.0" and offer["fetch"]() == nex
          and offer["size"] == os.path.getsize(nex), offer)
    check("the same version, or an older package, is no update - and why not is said",
          source("n2n", "1.22.0") is None
          and source.ask("n2n", "1.22.0") == (None, "up to date (this PC has 1.22.0)")
          and source("n2n", "1.30.0") is None, source.ask("n2n", "1.22.0"))
    check("the reason comes back with the answer: the source keeps none of its own to be read "
          "by the next ask", not hasattr(source, "why"))
    check("dotted numbers, not text: 1.22.0 is newer than 1.9.3", source("n2n", "1.9.3") is not None)
    check("a version is its numbers, whatever their count: a Next on 1.22 or 1.22.0.0 HAS 1.22.0 "
          "(it was offered it again: (1, 22, 0) > (1, 22))",
          source("n2n", "1.22") is None and source("n2n", "1.22.0.0") is None
          and source("n2n", "01.022.0") is None and source("n2n", "1.21") is not None
          and source("n2n", "1.21.9.9") is not None and source("n2n", "1.22.0.1") is None)
    served = BrowseService(sources={}, update_source=source)
    check("...so the route's answer to v=1.22 is nothing newer (204), and to v=1.21 the update",
          served.update("n2n", "1.22") == {"update": False, "why": "up to date (this PC has 1.22.0)"}
          and served.update("n2n", "1.21")["update"], served.update("n2n", "1.22"))
    check("the check switched off in Settings: nothing, whatever is on the PC",
          all(Source({key_check: off}, data_root=root, latest=no_itch)("n2n", "1.0.0") is None
              for off in ("false", "0", "no", "False"))
          and Source({key_check: "true"}, data_root=root, latest=no_itch)("n2n", "1.0.0") is not None)
    off = Source({key_check: "false"}, data_root=root, latest=no_itch).ask("n2n", "1.0.0")
    check("...and the console is told", off[0] is None and "switched off in Settings" in off[1], off)
    root2, _files2 = data_root("1.22.0", flavors=("n2n", "httpbridge"))
    source = Source({}, data_root=root2, latest=no_itch)
    none = source.ask("zxnt", "1.21.0")
    check("the newest package has no .nex of this flavor: nothing, and said",
          none[0] is None and "has no zxnextremote-zxnt.nex" in none[1]
          and source("n2n", "1.21.0") is not None, none)
    source = Source({}, data_root=new_root(), latest=no_itch)
    check("no package on this PC and no itch.io key: nothing, and said",
          source.ask("n2n", "1.21.0")
          == (None, "no ZX Next Remote package is on this PC; no itch.io API key is set"),
          source.ask("n2n", "1.21.0"))

    # ---- rule 2: itch.io, when an API key is set ----
    clock = Clock()
    asked, installed = [], []

    def latest(key):
        asked.append(key)
        return listing[0]

    def install(game, key, dest, upload, key_id=None, **_kw):
        installed.append((game.get("url"), key, dest, upload.get("filename"), key_id))
        folder = os.path.join(dest, "jclauzel", "zxnextremote", "files", "zxnextremote-1.23.0")
        os.makedirs(folder, exist_ok=True)
        for flavor in ("n2n", "httpbridge"):
            with open(os.path.join(folder, f"zxnextremote-{flavor}.nex"), "wb") as f:
                f.write(b"1.23.0 from itch.io")
        return folder

    listing = [{"game": {"url": zxnu_config.ZXNEXTREMOTE_ITCH_URL, "title": "ZX Next Remote"},
                "game_id": 1, "key_id": 77, "filename": "zxnextremote-1.23.0.zip",
                "version_name": "zxnextremote-1.23.0",
                "uploads": [{"id": 9, "filename": "zxnextremote-1.23.0.zip"}]}]
    source = Source({key_api: " the-key "}, data_root=root, clock=clock, latest=latest, install=install)
    offer = source("n2n", "1.21.0")
    check("itch.io lists a version newer than the Next's and the package's: THAT one is offered",
          offer is not None and offer["version"] == "1.23.0" and asked == ["the-key"], (offer, asked))
    check("...and nothing was downloaded by the ask", installed == [])
    path = offer["fetch"]()
    check("its fetch downloads and extracts the package where the Settings tab's update check "
          "puts it, and gives the flavor's .nex",
          installed == [(zxnu_config.ZXNEXTREMOTE_ITCH_URL, "the-key",
                         os.path.join(root, zxnu_config.DOWNLOADS_CSPECT_DIRNAME),
                         "zxnextremote-1.23.0.zip", 77)]
          and path.endswith(os.path.join("zxnextremote-1.23.0", "zxnextremote-n2n.nex"))
          and open(path, "rb").read() == b"1.23.0 from itch.io", (installed, path))
    check("a second fetch finds it on this PC: it is not downloaded twice",
          offer["fetch"]() == path and len(installed) == 1)
    offer = source("n2n", "1.21.0")
    check("...and from then on it IS the package on this PC (rule 1), itch.io not asked again "
          "within ten minutes",
          offer["version"] == "1.23.0" and offer["fetch"]() == path and asked == ["the-key"]
          and "size" in offer, (offer, asked))
    # ---- one writer of the package at a time: the bridge's fetch and the Settings updater ----
    check("the Settings tab's updater (zxnu_itchio.install_zxnextremote_update) installs under "
          "ZXNR_INSTALL_LOCK",
          "with ZXNR_INSTALL_LOCK:" in inspect.getsource(zxnu_itchio.install_zxnextremote_update))
    installed_before, held = len(installed), threading.Event()
    waiting = Source({key_api: "k"}, data_root=data_root("1.20.0")[0], clock=clock, latest=latest,
                     install=install)("n2n", "1.21.0")
    got = []

    def fetch_it():
        held.set()
        got.append(waiting["fetch"]())
    with zxnu_itchio.ZXNR_INSTALL_LOCK:         # the Settings updater is writing the zip
        th = threading.Thread(target=fetch_it)
        th.start()
        held.wait(5)
        time.sleep(0.3)
        check("while the Settings updater holds the install lock the bridge's fetch downloads "
              "nothing: it waits its turn", len(installed) == installed_before and not got,
              (len(installed), got))
    th.join(15)
    check("...and has the package once the lock is free",
          len(installed) == installed_before + 1 and got
          and got[0].endswith("zxnextremote-n2n.nex"), (len(installed), got))

    try:
        Source({key_api: "k"}, data_root=data_root("1.20.0")[0], latest=latest,
               install=install)("zxnt", "1.21.0")["fetch"]()
        check("a package from itch.io with no .nex of this flavor: the fetch says so", False)
    except zxnu_browse.DownloadError as ex:
        check("a package from itch.io with no .nex of this flavor: the fetch says so",
              str(ex) == "The update has no file for this program", ex)
    clock.t += 599
    source("n2n", "1.21.0")
    check("599 s later: still not asked again", asked.count("the-key") == 1, asked)
    clock.t += 2
    source("n2n", "1.21.0")
    check("after ten minutes itch.io is asked again", asked.count("the-key") == 2, asked)

    listing[0] = dict(listing[0], filename="zxnextremote-1.22.0.zip")
    root3, files3 = data_root("1.22.0")
    source = Source({key_api: "k"}, data_root=root3, latest=latest, install=install)
    offer = source("n2n", "1.21.0")
    check("itch.io lists what the PC already has: the package on the PC is the offer",
          offer["version"] == "1.22.0" and offer["fetch"]() == os.path.join(
              files3, "zxnextremote-1.22.0", "zxnextremote-n2n.nex"))
    check("itch.io and the PC both no newer than the Next: nothing, both named",
          source.ask("n2n", "1.22.0")
          == (None, "up to date (this PC has 1.22.0 and itch.io lists 1.22.0)"),
          source.ask("n2n", "1.22.0"))
    listing[0] = None
    source = Source({key_api: "k"}, data_root=root3, latest=latest, install=install)
    check("itch.io lists nothing for the account: the package on the PC still answers",
          source("n2n", "1.21.0")["version"] == "1.22.0")

    def broken(_key):
        raise OSError("no network")
    source = Source({key_api: "k"}, data_root=root3, latest=broken, install=install)
    check("itch.io does not answer: the package on the PC still answers",
          source("n2n", "1.21.0")["version"] == "1.22.0")

    # ---- itch.io never holds an ask ----
    gate = threading.Event()
    listing[0] = {"filename": "zxnextremote-1.30.0.zip", "uploads": [{}]}

    def slow(key):
        asked.append("slow")
        gate.wait(30)
        return listing[0]
    source = Source({key_api: "k"}, data_root=root3, latest=slow, install=install)
    source.ITCH_WAIT = 0.2
    t0 = time.monotonic()
    offer = source("n2n", "1.21.0")
    took = time.monotonic() - t0
    check("itch.io is late: the ask is answered from what is known, within its wait",
          offer["version"] == "1.22.0" and took < 2.0, (offer["version"], round(took, 2)))
    offer = source("n2n", "1.21.0")
    check("...a second ask does not start a second question of itch.io",
          asked.count("slow") == 1 and offer["version"] == "1.22.0", asked)
    gate.set()
    check("...and the answer that came later serves the next ask",
          wait_until(lambda: source("n2n", "1.21.0")["version"] == "1.30.0"))

    # ---- the hook as the service is given it ----
    service = BrowseService(sources={}, update_source=Source({}, data_root=root, latest=no_itch))
    got = service.update("httpbridge", "1.21.0")
    check("BrowseService(update_source=ZxnrUpdateSource(settings)): the update, end to end",
          got["update"] and got["version"] == "1.23.0" and got["body"][:3] == b"UP\x01", got)
    files = service.files(got["t"], 0)
    check("...its manifest: the package's own .nex, under '@zxnextremote-httpbridge.nex'",
          files["state"] == "ready" and [r["path"] for r in files["records"]]
          == ["@zxnextremote-httpbridge.nex"], files)


class FakeZxart:
    """zxArt's API as zxnu_api.zxart_fetch_json asks it, from canned lists:
    `prods` and `pics` in the order of their dates, newest first (what
    'order:date,desc' answers); 'order:title,asc' answers them by title;
    'filter:zxProdId=' / 'zxPictureId=' one of them; 'export:author' the
    `authors`. 'filter:title~...' is IGNORED, as zxArt ignores it today.
    `asked` lists the paths."""

    def __init__(self, prods, pics, authors):
        self.prods, self.pics, self.authors, self.asked = prods, pics, authors, []

    def __call__(self, path, **_kw):
        self.asked.append(path)
        parts = dict(p.split(":", 1) for p in path.strip("/").split("/") if ":" in p)
        export, filt = parts.get("export"), parts.get("filter", "")
        if export == "author":
            return {"responseData": {"author": [dict(a) for a in self.authors]}}
        rows = {"zxProd": self.prods, "zxPicture": self.pics}.get(export)
        if rows is None:
            return {"responseData": {}}
        if filt.startswith(("zxProdId=", "zxPictureId=")):
            rows = [r for r in rows if r["id"] == filt.split("=", 1)[1]]
            return {"totalAmount": len(rows), "responseData": {export: [dict(r) for r in rows]}}
        if parts.get("order") == "title,asc":
            rows = sorted(rows, key=lambda r: r["title"].lower())
        start, limit = int(parts.get("start", 0)), int(parts.get("limit", 20))
        return {"totalAmount": len(rows),
                "responseData": {export: [dict(r) for r in rows[start:start + limit]]}}


def phase_favourites():
    print("=== the favourites: src=fav lists them, an entry's flag says it is one, /u/fav sets the heart ===")
    from zxnu_browse import FavoritesApp, favourite_record
    records = [
        {"source": "getit", "_fav_source": "getit", "id": "022dd3", "title": "Santa & The Magic Wagon",
         "author": "Hi8Bytes - Julien Clauzel", "category": "Game", "size": "364KB"},
        {"source": "zxdb", "_fav_source": "zxdb", "id": "0046485", "title": "Atlantis",
         "author": "Daleman", "genre": "Arcade Game", "year": 2026, "_kind": "game"},
        {"source": "zxart", "_fav_source": "zxart", "id": "606941", "title": "Go 9x9 for ZX Spectrum Next",
         "year": 2026, "_kind": "zxart_prod", "_source": {"imagesUrls": ["u"], "votes": 3.9}},
        {"_fav_source": "zxart", "id": "2001", "title": "ZX Format V", "year": "1994",
         "_kind": "zxart_picture",
         "_source": {"imageUrl": "p", "originalUrl": "https://zxart.ee/file/id:2001/filename:V.scr",
                     "type": "standard", "rating": "4.25"}},
        {"source": "itchio", "_fav_source": "itchio", "id": "1002", "title": "ZX Next Transfer",
         "author": "Hi8Bytes", "url": "https://x.itch.io/t", "cover_url": "c", "classification": "tool"},
        {"source": "amazon", "id": "1", "title": "Not a source"},
        {"source": "getit", "title": "No id"},
        "junk",
    ]
    state = {"_favorites": list(records)}
    settings = {}
    saved = []
    app = FavoritesApp(state, settings, save=lambda: saved.append(1))
    check("has(): by source and id, whatever the case of the source; not what is not there",
          app.has("getit", "022dd3") and app.has("ZXDB", "0046485") and app.has("zxart", "2001")
          and not app.has("getit", "aa0001") and not app.has("", "022dd3") and not app.has("getit", ""))
    service, _src = make_service(favorites=app, first_token=0x3000)
    bridge = start(P_FAV, service)
    try:
        # ---- the list of its own ----
        st, body, _ = http(P_FAV, "/u/list?mode=latest&src=fav")
        recs = records_of(body)
        check("src=fav: 200, complete, the header's source byte is 5, no failed and no pending bit",
              st == 200 and body[:2] == b"UL" and body[3] == 0 and body[14] == 5 and body[15] == 0
              and body[9] == 0 and body[12] == 0, body[:16].hex())
        check("the newest heart first; what names no source, or has no id, is left out",
              [r[1] for r in recs] == [3, 2, 2, 1, 0]
              and recs[0][4:4 + 16] == b"ZX Next Transfer" and recs[4][4:4 + 5] == b"Santa",
              [(r[1], bytes(r[4:20])) for r in recs])
        check("each is an entry of its own source, and each has the favourite's bit (0x04)",
              all(r[0] & 0x04 for r in recs), [r[0] for r in recs])
        check("GetIt's download is offered as in its own list; ZXDB's and zxArt's follow the app's "
              "switches (off); an itch.io one the account does not hold is not",
              recs[4][0] & 0x02 and not recs[3][0] & 0x02 and not recs[2][0] & 0x02
              and not recs[0][0] & 0x02, [r[0] for r in recs])
        j = json.loads(http(P_FAV, "/u/list?mode=latest&src=fav&json=1")[1])
        t = j["t"]
        check("JSON: src is fav, its one source is 'fav', five entries",
              j["src"] == "fav" and j["sources"] == {"fav": "ok"} and j["total"] == 5
              and [e["source"] for e in j["entries"]] == ["itchio", "zxart", "zxart", "zxdb", "getit"],
              (j.get("src"), j.get("sources")))
        j2 = json.loads(http(P_FAV, "/u/list?mode=search&q=santa&src=fav&json=1")[1])
        check("Search: the favourites whose title or author holds the text",
              [e["id"] for e in j2["entries"]] == ["022dd3"], j2["entries"])
        j3 = json.loads(http(P_FAV, "/u/list?mode=random&src=fav&json=1")[1])
        check("Random: the same five, in any order",
              sorted(e["id"] for e in j3["entries"]) == sorted(e["id"] for e in j["entries"]))
        check("asked twice, it is asked afresh: another result (a heart set since must show)",
              json.loads(http(P_FAV, "/u/list?mode=latest&src=fav&json=1")[1])["t"] != t)

        # ---- an entry of it is the store's own ----
        st, body, _ = http(P_FAV, f"/u/item?t={t}&i=4&w=6")
        check("/u/item of a favourite: the source's own entry (GetIt, code 0), bit 2 of its flags set",
              st == 200 and body[:2] == b"UI" and body[5] == 0 and body[4] & 0x04, body[:16].hex())
        check("its JSON says so", json.loads(http(P_FAV, f"/u/item?t={t}&i=4&json=1")[1])["favourite"] is True)

        # ---- the flag in any other list ----
        st, body, _ = http(P_FAV, "/u/list?mode=latest")
        recs = records_of(body)
        tl = int.from_bytes(body[10:12], "little")
        check("a list of every source: the entry that is a favourite has the bit, the others not",
              recs[0][0] == 0x07 and recs[1][0] == 0x03 and body[14] == 0, [r[0] for r in recs])

        # ---- the heart ----
        st, body, hd = http(P_FAV, f"/u/fav?t={tl}&i=1&on=1")
        check("/u/fav on=1: 200, 'U' 'F' 1 1", st == 200 and body == b"UF\x01\x01", (st, body))
        made = state["_favorites"][-1]
        check("the record is one the GetIt tab would have made: its source, id, title, category, size",
              made == {"source": "getit", "_fav_source": "getit", "id": "aa0001",
                       "title": getit_entries()[1]["title"].strip().replace("\t", " "),
                       "author": getit_entries()[1]["author"], "category": "Demo", "size": "12KB"}
              or (made["id"] == "aa0001" and made["source"] == "getit" and made["category"] == "Demo"
                  and made["size"] == "12KB"), made)
        check("kept in the settings as JSON, and the configuration file written once",
              json.loads(settings[zxnu_config.SETTING_FAVORITES])[-1]["id"] == "aa0001"
              and saved == [1], saved)
        check("the list says it at once", records_of(http(P_FAV, f"/u/list?t={tl}")[1])[1][0] & 0x04)
        st, body, _ = http(P_FAV, f"/u/fav?t={tl}&i=1&on=1")
        check("on=1 again: still one, and only once in the list",
              body == b"UF\x01\x01" and sum(1 for r in app.records() if r.get("id") == "aa0001") == 1)
        st, body, _ = http(P_FAV, f"/u/fav?t={tl}&i=1&on=0")
        check("on=0: 'U' 'F' 1 0, and it is gone", body == b"UF\x01\x00" and not app.has("getit", "aa0001"))
        st, body, _ = http(P_FAV, f"/u/fav?t={tl}&i=1")
        check("no on: turned over (on again)", body == b"UF\x01\x01" and app.has("getit", "aa0001"))
        j = json.loads(http(P_FAV, f"/u/fav?t={tl}&i=1&on=0&json=1")[1])
        check("JSON: ok, t, i, favourite", j == {"ok": True, "t": tl, "i": 1, "favourite": False}, j)
        check("the refusals: 400 a bad on, 400 no t, 400 no such entry, 410 a result that is gone",
              [http(P_FAV, p)[0] for p in (f"/u/fav?t={tl}&i=1&on=2", "/u/fav?i=1", f"/u/fav?t={tl}&i=999",
                                           "/u/fav?t=9&i=0")] == [400, 400, 400, 410],
              [http(P_FAV, p)[:2] for p in (f"/u/fav?t={tl}&i=1&on=2", f"/u/fav?t={tl}&i=999")])
        # a ZXDB entry and a zxArt one: the keys their tabs list them with
        zi = next(k for k, r in enumerate(records_of(http(P_FAV, f"/u/list?t={tl}&page=2")[1])) if r[1] == 1) + 12
        http(P_FAV, f"/u/fav?t={tl}&i={zi}&on=1")
        made = state["_favorites"][-1]
        check("a ZXDB heart: genre and _kind 'game', as the ZXDB tab's entries have them",
              made["source"] == "zxdb" and made["_kind"] == "game" and "genre" in made, made)
        check("favourite_record of a zxArt picture keeps its image and its original file",
              favourite_record({"source": "zxart", "id": "2001", "title": "V", "author": "", "category": "standard",
                                "year": 1994, "picture": True, "picture_url": "p", "original": "o"})
              == {"source": "zxart", "_fav_source": "zxart", "id": "2001", "title": "V", "year": 1994,
                  "_kind": "zxart_picture",
                  "_source": {"imageUrl": "p", "originalUrl": "o", "type": "standard"}})
    finally:
        bridge.stop()

    # ---- with a window: the tab's own toggle, on the UI thread ----
    calls, threads = [], []
    ui = {"_favorites": []}

    def toggle(record):
        calls.append(record["id"])
        threads.append(threading.current_thread().name)
        ui["_favorites"] = ui["_favorites"] + [dict(record)]
    ui["_fav_toggle"] = toggle

    def post(job):
        threading.Thread(target=job, name="ui-thread").start()
    app2 = FavoritesApp(ui, {}, post=post)
    check("with a window, set() runs the tab's toggle on the thread post() reaches, and waits for it",
          app2.set({"source": "getit", "id": "x1", "title": "X"}, True) is True
          and calls == ["x1"] and threads == ["ui-thread"], (calls, threads))
    check("...and asks nothing of it when the heart is already as wanted",
          app2.set({"source": "getit", "id": "x1", "title": "X"}, True) is True and calls == ["x1"])

    # ---- a service that keeps none ----
    plain, _ = make_service()
    try:
        plain.query("latest", src="fav")
        refused = None
    except BrowseError as ex:
        refused = ex.http_status
    check("no favourites in the service: src=fav is a 502 that says so", refused == 502, refused)
    try:
        plain.favourite(1, 0, True)
        refused = None
    except BrowseError as ex:
        refused = ex.http_status
    check("...and the heart a 501", refused == 501, refused)
    snap = plain.query("latest")
    check("...and no entry has the bit", not any(r[0] & 0x04 for r in records_of(plain.page_bytes(snap))))


def phase_kind():
    print("=== k=: zxArt's three lists (productions, By letter, Pictures) for the Next's T key ===")
    prods = [{"id": str(1000 + i), "title": title, "year": 2026 - i, "votes": 3.9,
              "imagesUrls": [f"https://zxart.ee/image/id:{1000 + i}/filename:shot.webp"]}
             for i, title in enumerate(("Zebra", "Banana boat", "Amber", "Santa run", "Alpha",
                                        "apple pie", "Beta", "Sand castle", "Aardvark", "Bz"))]
    pics = [{"id": str(2000 + i), "title": title, "year": "1994", "rating": "4.25",
             "type": "standard", "views": "244", "authorIds": [5001, 5002],
             "tags": ["Cat", "Mockup"], "description": "A picture.",
             "imageUrl": f"https://zxart.ee/zximages/id={2000 + i};border=0;zoom=1",
             "originalUrl": f"https://zxart.ee/file/id:{2000 + i}/filename:Artist_-_Pic{i}_(1994).scr"}
            for i, title in enumerate(("Combat Lynx", "ZX Format V", "Cat nap", "Catalogue",
                                       "Dog", "castle"))]
    # What zxArt's records say of a party today: its NUMBER (never its name), the compo, and a
    # place that is "0" for a picture placed nowhere. One picture was placed; one has no original.
    for pic in pics:
        pic.update(partyId=311, compo="standard", partyPlace="0")
    pics[1]["partyPlace"] = "23"
    del pics[4]["originalUrl"]
    fake = FakeZxart(prods, pics, [{"id": 5001, "title": "First Artist"},
                                   {"id": 5002, "title": "Second Artist"}])
    fetched = []

    def fetch_bytes(url, timeout=30):
        fetched.append(url)
        return b"the original .scr of " + url.rsplit(":", 1)[-1].encode()

    folder = os.path.join(new_root(), "pkg")
    os.makedirs(folder)
    with open(os.path.join(folder, "zxnextremote-n2n.nex"), "wb") as f:
        f.write(b"a .nex")
    saved = (zxnu_api.zxart_fetch_json, zxnu_api.zxart_fetch_bytes,
             zxnu_browse.ZxartSource.LETTERS,
             zxnu_config.ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS)
    zxnu_api.zxart_fetch_json, zxnu_api.zxart_fetch_bytes = fake, fetch_bytes
    service = BrowseService(
        sources={"getit": FakeSource(getit_entries()[:2]), "zxart": zxnu_browse.ZxartSource()},
        first_token=0x2000, pictures=FakePictures(), details=REAL_FETCH_DETAIL,
        downloads=REAL_FETCH_DOWNLOAD, downloads_root=new_root(),
        update_source=UpdateFolder(folder, {"n2n": "1.22.0"}))
    bridge = start(P_KIND, service)
    try:
        def lst(query):
            return http(P_KIND, "/u/list?" + query)

        def titles(body):
            return [r[4:52].rstrip(b"\0").decode() for r in records_of(body)]

        # ---- absent k, and k=0: zxArt's productions, as they always were ----
        st, plain, _ = lst("mode=latest&src=zxart")
        check("absent k: zxArt's productions, newest first; byte 14 names zxArt, byte 15 is 0",
              st == 200 and plain[14] == 3 and plain[15] == 0
              and titles(plain) == [p["title"] for p in prods], (plain[:16].hex(), titles(plain)))
        st, same, _ = lst("mode=latest&src=zxart&k=0")
        check("k=0 is the same answer, byte for byte", st == 200 and same == plain)
        j = json.loads(lst("mode=latest&src=zxart&json=1")[1])
        check("its JSON twin says the kind as a word: productions", j.get("kind") == "productions", j)

        # ---- k=1: By letter ----
        st, body, _ = lst("mode=latest&src=zxart&k=1")
        t1 = int.from_bytes(body[10:12], "little")
        check("k=1, Latest (no text yet): the letter is 'a' - the productions whose title starts "
              "with it, in the order of their titles",
              st == 200 and titles(body) == ["Aardvark", "Alpha", "Amber", "apple pie"],
              titles(body))
        check("...byte 15 says the kind back: 1 (and byte 14 zxArt)", body[14] == 3 and body[15] == 1,
              body[:16].hex())
        check("...not by the tab's 'filter:title~' request, which zxArt ignores, but by the walk "
              "over the title order",
              not any("filter:title~" in p for p in fake.asked)
              and any("order:title,asc" in p for p in fake.asked), fake.asked[-4:])
        for extra in ("", "&k=0", "&k=2", "&k=1", "&src=zxart", "&src=getit&k=2"):
            st, page2, _ = lst(f"t={t1}&page=2&n=3{extra}")
            if not (st == 200 and page2[15] == 1 and titles(page2) == ["apple pie"]):
                check(f"a later page asked by its token ({extra or 'no k'}): byte 15 is still 1",
                      False, (st, page2[:16].hex(), titles(page2)))
                break
        else:
            check("every page of the result says its kind, 1, whatever k the request carries when "
                  "it is asked again by its token", True)
        st, body, _ = lst("mode=search&q=b&src=zxart&k=1")
        check("k=1 takes a q of ONE character: the letter b",
              st == 200 and body[15] == 1 and titles(body) == ["Banana boat", "Beta", "Bz"],
              (st, titles(body)))
        st, body, _ = lst("mode=search&q=sa&src=zxart&k=1")
        check("...or more: 'sa'", st == 200 and titles(body) == ["Sand castle", "Santa run"],
              titles(body))
        st, body, _ = lst("mode=search&q=&src=zxart&k=1")
        check("...but not none", st == 400 and b"1 character at least" in body, (st, body))
        for kind in ("", "&k=0", "&k=2"):
            st, body, _ = lst(f"mode=search&q=b&src=zxart{kind}")
            check(f"one character is too short for the other searches ({kind or 'no k'}): 400",
                  st == 400 and b"3 characters at least" in body, (st, body))
        zxnu_browse.ZxartSource.LETTERS = "z"
        st, body, _ = lst("mode=random&src=zxart&k=1")
        check("k=1, Random: a letter drawn at random (here the alphabet is 'z')",
              st == 200 and body[15] == 1 and titles(body) == ["Zebra"], titles(body))
        j = json.loads(lst(f"t={t1}&json=1")[1])
        check("the JSON twin: letter", j.get("kind") == "letter" and j["src"] == "zxart", j)

        # ---- k=2: Pictures ----
        st, body, _ = lst("mode=latest&src=zxart&k=2")
        t2 = int.from_bytes(body[10:12], "little")
        check("k=2, Latest: zxArt's pictures, newest first, as the tab's Pictures view lists them",
              st == 200 and titles(body) == [p["title"] for p in pics] and body[14] == 3
              and body[15] == 2, (body[:16].hex(), titles(body)))
        recs = records_of(body)
        check("a picture is an entry like any other: zxArt's source byte, a picture, its rating, "
              "its type and its year",
              all(r[1] == 2 and r[0] & 0x01 and r[2] == 42 for r in recs)
              and recs[0][76:86] == field(b"standard", 10)
              and int.from_bytes(recs[0][94:96], "little") == 1994, recs[0])
        st, page2, _ = lst(f"t={t2}&page=2&n=4")
        check("...and its later pages say 2", st == 200 and page2[15] == 2
              and titles(page2) == ["Dog", "castle"], (page2[:16].hex(), titles(page2)))
        st, body, _ = lst("mode=search&q=cat&src=zxart&k=2")
        check("k=2, Search: the pictures whose title starts with the text",
              st == 200 and body[15] == 2 and titles(body) == ["Cat nap", "Catalogue"], titles(body))
        st, body, _ = lst("mode=random&src=zxart&k=2")
        check("k=2, Random: a page of pictures drawn at random",
              st == 200 and body[15] == 2
              and sorted(titles(body)) == sorted(p["title"] for p in pics), titles(body))
        j = json.loads(lst(f"t={t2}&json=1")[1])
        check("the JSON twin: pictures", j.get("kind") == "pictures"
              and j["entries"][0]["title"] == "Combat Lynx" and j["entries"][0]["picture"] is True, j)

        # ---- a picture entry, opened ----
        st, sheet, _ = http(P_KIND, f"/u/sheet?t={t2}&page=1&n=12&w=5")
        check("/u/sheet: its thumbnail, like any entry's (the picture's own address)",
              st == 200 and sheet[:2] == b"US" and sheet[3] == 0
              and any(e.get("picture_url") == pics[0]["imageUrl"]
                      for e in service._pictures.entries), sheet[:16].hex())
        st, body, _ = http(P_KIND, f"/u/item?t={t2}&i=0&p=1")
        check("/u/item: the picture's own record - its authors by name, its text, the picture "
              "itself as its one picture",
              st == 200 and body[5] == 2 and body[7] == 1
              and item_fields(body)[:3] == [field(b"Combat Lynx", 48),
                                            field(b"First Artist, Second Artist"[:23], 24),
                                            field(b"standard", 24)]
              and item_lines(body[:144 + 45 * body[8]]) == [field(b"A picture.", 45)],
              (body[:16].hex(), item_fields(body)))
        check("...asked the way the tab loads a picture",
              any(p.endswith("/filter:zxPictureId=2000") for p in fake.asked)
              and any("export:author/filter:zxPictureId=2000" in p for p in fake.asked), fake.asked[-3:])
        check("its property lines: Author, Type, Year, Views, Tags, and its rating (zxArt counts "
              "no votes for a picture). Its record has a party's NUMBER and the place \"0\": neither "
              "is a line - a party is shown by its name alone, and 0 is no place",
              prop_records(body) == [
                  prop(0xFF, 7, b"Author First Artist,"), prop(0xFF, 0, b"  Second Artist"),
                  prop(0xFF, 10, b"Type      standard"), prop(0xFF, 10, b"Year      1994"),
                  prop(0xFF, 10, b"Views     244"), prop(0xFF, 5, b"Tags Cat, Mockup"),
                  prop(0xFC, 10, b"Rating    **** 4.2/5")],
              prop_records(body))
        zxnu_config.ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS = False
        check("its download follows the tab's own rule for zxArt: not offered there, a 403 here",
              http(P_KIND, f"/u/files?t={t2}&i=0")[0] == 403 and fetched == [])
        zxnu_config.ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS = True
        j = json.loads(http(P_KIND, f"/u/files?t={t2}&i=0&json=1")[1])
        check("...offered there, its manifest is the original file, as its author made it",
              j["state"] == "ready" and [r["path"] for r in j["records"]]
              == ["Combat Lynx/Artist_-_Pic0_(1994).scr"] and fetched == [pics[0]["originalUrl"]],
              (j, fetched))
        st, body, _ = http(P_KIND, f"/u/file?t={t2}&i=0&f=0")
        check("...and the file", st == 200 and body == b"the original .scr of Artist_-_Pic0_(1994).scr",
              (st, body))
        st, body, _ = http(P_KIND, f"/u/item?t={t2}&i=1&p=1")
        check("a picture that was placed at a party: its Place is a line, the party's number still "
              "is not",
              st == 200 and prop(0xFF, 10, b"Place     23") in prop_records(body)
              and not any(b"Party" in p or b"311" in p for p in prop_records(body)), prop_records(body))

        # ---- a picture with no original file: to look at, never offered as a download ----
        dog, had = [p["title"] for p in pics].index("Dog"), len(fetched)
        st, body, _ = lst(f"t={t2}&page=1&n=12")
        flags = [r[0] for r in records_of(body)]
        check("a picture with no original file carries NO download flag in the list, while the app "
              "offers zxArt's downloads and every other picture carries it",
              st == 200 and flags[dog] & 0x01 and not flags[dog] & 0x02
              and all(f & 0x02 for k, f in enumerate(flags) if k != dog), flags)
        j = json.loads(lst(f"t={t2}&json=1")[1])
        check("...its JSON twin: download false for that one alone",
              [e["download"] for e in j["entries"]] == [k != dog for k in range(len(pics))],
              [e["download"] for e in j["entries"]])
        st, body, _ = http(P_KIND, f"/u/item?t={t2}&i={dog}")
        check("...nor in its detail view, which still shows its picture",
              st == 200 and body[4] & 0x01 and not body[4] & 0x02 and body[7] == 1, body[:16].hex())
        st, body, _ = http(P_KIND, f"/u/files?t={t2}&i={dog}")
        check("...and its manifest is refused like any download that is not offered: 403, nothing "
              "fetched", st == 403 and len(fetched) == had, (st, body, fetched[had:]))

        # ---- k elsewhere, and a k that is none ----
        st, plain, _ = lst("mode=latest&src=getit")
        for extra in ("&k=1", "&k=2"):
            st, body, _ = lst(f"mode=latest&src=getit{extra}")
            check(f"another source{extra}: k is ignored - GetIt's own list, byte 15 0",
                  st == 200 and body[15] == 0 and body[14] == 1 and body[16:] == plain[16:],
                  body[:16].hex())
        st, plain, _ = lst("mode=latest")
        st, body, _ = lst("mode=latest&k=2")
        check("no source at all: k is ignored - every source's list, byte 15 0",
              st == 200 and body[15] == 0 and body[14] == 0 and body[16:] == plain[16:],
              body[:16].hex())
        j = json.loads(lst("mode=latest&src=getit&k=2&json=1")[1])
        check("...and its JSON twin names no kind", "kind" not in j, j)
        for bad in ("3", "9", "x", "-1", "1.5"):
            for src in ("&src=zxart", "&src=getit", ""):
                st, body, _ = lst(f"mode=latest{src}&k={bad}")
                if not (st == 400 and b"bad k (want 0, 1 or 2)" in body):
                    check(f"k={bad}{src}: 400", False, (st, body))
        check("a k that is not 0, 1 or 2 is a 400, whatever the source",
              lst("mode=latest&src=zxart&k=3")[0] == 400 and lst("mode=latest&k=3")[0] == 400)
        try:
            service.query("latest", src="zxart", kind=7)
            check("query(kind=7) is refused", False)
        except BrowseError as ex:
            check("query(kind=7) is refused with 400", ex.http_status == 400, ex)

        # ---- the update's one-entry result says back the kind it is asked under ----
        tu = int.from_bytes(http(P_KIND, "/u/update?f=n2n&v=1.21.0")[1][3:5], "little")
        for extra, src_code, kind in (("&src=zxart&k=2", 3, 2), ("&src=zxart&k=1", 3, 1),
                                      ("&src=zxart", 3, 0), ("&src=getit&k=2", 1, 0), ("", 0, 0)):
            st, body, _ = lst(f"mode=latest&t={tu}&w=0{extra}")
            check(f"the update's list asked with '{extra}': bytes 14 and 15 are what was asked",
                  st == 200 and body[4] == 1 and body[14] == src_code and body[15] == kind,
                  body[:16].hex())
    finally:
        bridge.stop()
        (zxnu_api.zxart_fetch_json, zxnu_api.zxart_fetch_bytes, zxnu_browse.ZxartSource.LETTERS,
         zxnu_config.ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS) = saved


def phase_wiring():
    print("=== the app hands the bridge a service ===")
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    with open(os.path.join(root, "zxnu_nextsync_pane.py"), encoding="utf-8") as f:
        pane = f.read()
    check("zxnu_nextsync_pane builds a BrowseService and passes it on",
          "from zxnu_browse import BrowseService" in pane
          and "browse_service=host._browse_service" in pane)
    check("it gives the service what the app holds of itch.io: the window's own dictionary and "
          "the settings, never the window itself",
          "from zxnu_browse import BrowseService, ItchioApp" in pane
          and "itchio=ItchioApp(vars(host), configuration_dictionary)" in pane)
    service = BrowseService(itchio=zxnu_browse.ItchioApp({}, {}))
    check("a service given that has the account's library as one more source, after the three "
          "catalogues; one given nothing has no itch.io",
          list(service._sources) == ["getit", "zxdb", "zxart", "itchio"]
          and isinstance(service._sources["itchio"], zxnu_browse.ItchioSource)
          and list(BrowseService()._sources) == ["getit", "zxdb", "zxart"], list(service._sources))
    for name in ("zxnu_browse.py", "zxnu_itchio.py"):
        with open(os.path.join(root, name), encoding="utf-8") as f:
            check(f"{name} itself imports nothing of Qt", "PySide6" not in f.read())
    with open(os.path.join(root, "zxnu_http_bridge.py"), encoding="utf-8") as f:
        head = f.read().split("class BridgeReply")[0]
    check("the bridge module still imports nothing of the app",
          "import zxnu_" not in head and "from zxnu_" not in head)


def phase_pad():
    print("=== pad=: filler after a streamed answer, counted in its length ===")
    service, _src = make_service()
    bridge = start(P_PAD, service)
    try:
        st, body, _ = http(P_PAD, "/u/list?mode=latest")
        t = int.from_bytes(body[10:12], "little")
        http(P_PAD, f"/u/files?t={t}&i=0")
        for path in (f"/u/sheet?t={t}", f"/u/pic?t={t}&i=0", f"/u/file?t={t}&i=0&f=0",
                     f"/u/file?t={t}&i=0&f=0&s=0"):
            st, plain, hd = http(P_PAD, path)
            check(f"{path}: an answer without pad", st == 200 and len(plain) > 0
                  and int(hd["Content-Length"]) == len(plain), (st, len(plain)))
            st, same, _ = http(P_PAD, path + "&pad=0")
            check(f"{path}&pad=0 is the same answer", st == 200 and same == plain)
            for pad in (1, 5840, 8192):
                st, body, hd = http(P_PAD, f"{path}&pad={pad}")
                check(f"{path}&pad={pad}: the answer, then {pad} zeros, in the Content-Length",
                      st == 200 and body == plain + bytes(pad)
                      and int(hd["Content-Length"]) == len(plain) + pad, (st, len(body)))
            for bad in ("8193", "x", "-1", "1.5"):
                st, body, _ = http(P_PAD, f"{path}&pad={bad}")
                check(f"{path}&pad={bad} -> 400", st == 400 and b"bad pad (want 0..8192)" in body,
                      (st, body[:60]))
        st, body, _ = http(P_PAD, f"/u/pic?t={t}&i=0&pad=100&json=1")
        check("the JSON form carries no filler", st == 200 and isinstance(json.loads(body), dict))
        st, body, _ = http(P_PAD, "/u/pic?t=999&i=0&pad=100")
        check("a refusal carries none either", st == 410 and not body.endswith(bytes(100)), (st, body))
        st, plain, _ = http(P_PAD, f"/u/list?t={t}&page=1")
        st2, body, _ = http(P_PAD, f"/u/list?t={t}&page=1&pad=100")
        check("/u/list takes no pad (one small answer): the parameter is ignored",
              st == st2 == 200 and body == plain)
    finally:
        bridge.stop()


def phase_src():
    print("=== src=: one source alone (the Next's U key walks the sources) ===")
    app = FakeItchApp(itchio_games(), owned=("1002", "1005"))
    service, src = itch_service(app)        # GetIt: 1 entry; zxArt: 1; the library: 5
    bridge = start(P_SRC, service)
    try:
        st, body, _ = http(P_SRC, "/u/list?mode=latest")
        t_all = int.from_bytes(body[10:12], "little")
        check("no src: every source that takes part (Latest leaves itch.io out), byte 14 is 0",
              st == 200 and body[4] == 2 and body[14] == 0
              and [r[1] for r in records_of(body)] == [0, 2], (st, body[:16].hex()))
        asked = len(src["zxart"].calls)

        st, body, _ = http(P_SRC, "/u/list?mode=latest&src=getit")
        t_getit = int.from_bytes(body[10:12], "little")
        check("src=getit: GetIt's entries alone, byte 14 is its code + 1, and a result of its own",
              st == 200 and body[4] == 1 and body[14] == 1 and records_of(body)[0][1] == 0
              and t_getit != t_all, (st, body[:16].hex()))
        check("the other sources were not asked", len(src["zxart"].calls) == asked)
        j = json.loads(http(P_SRC, f"/u/list?t={t_getit}&json=1")[1])
        check("JSON: the one source, and src says which",
              j["sources"] == {"getit": "ok"} and j["src"] == "getit" and j["total"] == 1, j)
        j = json.loads(http(P_SRC, f"/u/list?t={t_all}&json=1")[1])
        check("JSON: src is empty for a result of every source", j["src"] == "", j.get("src"))

        st, body, _ = http(P_SRC, "/u/list?mode=latest&src=zxart")
        check("src=zxart: its entry alone, byte 14 is 3",
              st == 200 and body[4] == 1 and body[14] == 3 and records_of(body)[0][1] == 2,
              (st, body[:16].hex()))

        st, body, _ = http(P_SRC, "/u/list?mode=latest&src=itchio")
        t_itch = int.from_bytes(body[10:12], "little")
        recs = records_of(body)
        titles = [r[4:52].rstrip(b"\0") for r in recs]
        check("src=itchio, Latest: the whole library (5), byte 14 is 4, every entry source 3",
              st == 200 and body[4] == 5 and body[14] == 4 and all(r[1] == 3 for r in recs),
              (st, body[:16].hex()))
        check("the games the account owns or made come first (a download is offered), then the "
              "ones that are only held, each group in the library's order; those with no picture "
              "last among what arrived together",
              titles == [b"ZX Next Transfer", b"Night Drive", b"CSpect", b"ZX Next Remote", b"Wanted"]
              and [r[0] & 0x02 for r in recs] == [2, 2, 0, 0, 0], (titles, [r[0] for r in recs]))
        st, body, _ = http(P_SRC, f"/u/list?t={t_itch}&src=getit")
        check("a result read again by its token keeps its source, whatever src says",
              st == 200 and body[14] == 4 and body[4] == 5, (st, body[:16].hex()))

        st, body, _ = http(P_SRC, "/u/list?mode=random&src=itchio")
        check("src=itchio, Random: the same five, shuffled",
              st == 200 and body[4] == 5 and body[14] == 4
              and sorted(r[4:52].rstrip(b"\0") for r in records_of(body)) == sorted(titles),
              (st, body[:16].hex()))
        st, body, _ = http(P_SRC, "/u/list?mode=search&q=transfer&src=itchio")
        check("src=itchio, Search: the library's matches and nothing of the catalogues'",
              st == 200 and body[14] == 4
              and [r[4:52].rstrip(b"\0") for r in records_of(body)] == [b"ZX Next Transfer", b"Wanted"],
              (st, [r[4:52].rstrip(b"\0") for r in records_of(body)]))

        for same in ("all", "unite", "ALL", ""):
            st, body, _ = http(P_SRC, f"/u/list?mode=latest&src={same}")
            check(f"src={same or '(empty)'} is every source", st == 200 and body[14] == 0
                  and body[4] == 2, (st, body[:16].hex()))
        for bad in ("nope", "get it"):
            st, body, _ = http(P_SRC, "/u/list?mode=latest&src=" + bad.replace(" ", "+"))
            check(f"src={bad} (no such source) -> 400",
                  st == 400 and b"bad src" in body, (st, body[:60]))
        st, body, _ = http(P_SRC, "/u/list?mode=latest&src=zxdb")
        check("a source this service was made without reads as not connected: 502 and its line",
              st == 502 and body.strip() == b"ERR ZXDB: not connected in ZX-Next-Unite", (st, body))

        app.on = False
        st, body, _ = http(P_SRC, "/u/list?mode=latest&src=itchio")
        check("src=itchio while the app is not connected: 502 with a line a Next can show "
              "(45 characters at most with its ERR)",
              st == 502 and body.strip() == b"ERR itch.io: not connected in ZX-Next-Unite"
              and len(body.strip()) <= 45, (st, body))
        st, body, _ = http(P_SRC, "/u/list?mode=search&q=transfer")
        check("...and among the others it is simply absent, as before",
              st == 200 and body[14] == 0 and all(r[1] != 3 for r in records_of(body)),
              (st, body[:16].hex()))
    finally:
        bridge.stop()


def phase_itchio_kinds():
    print("=== itch.io alone: its three lists (k=), the purchases first ===")
    games = itchio_games()                  # 1001 .. 1005
    # Bought: 1002 and 1005. Made: 1003. In collections: 1004 (in both) and 1005.
    app = FakeItchApp(games, owned=("1002", "1003", "1005"), purchased=("1002", "1005"),
                      created=[games[2]], collections=[{"id": "7"}, {"id": "8"}, {"title": "no id"}])
    service, _src = itch_service(app)
    asked = []

    def collection_games(key, cid, **_kw):
        asked.append((key, cid))
        return [dict(games[3])] + ([dict(games[4])] if cid == "8" else [])

    saved = (zxnu_itchio.collection_games, zxnu_itchio.owned_games, zxnu_itchio.created_games)
    zxnu_itchio.collection_games = collection_games
    bridge = start(P_KINDS, service)

    def titles(path):
        st, body, _ = http(P_KINDS, path)
        return st, body, [r[4:52].rstrip(b"\0") for r in records_of(body)] if st == 200 else []
    try:
        st, body, got = titles("/u/list?mode=latest&src=itchio")
        check("no k: the purchases alone (2 of the library's 5), byte 14 is 4 and byte 15 is 0",
              st == 200 and got == [b"ZX Next Transfer", b"Night Drive"] and body[14] == 4 and body[15] == 0,
              (st, got, body[:16].hex()))
        st, body, got = titles("/u/list?mode=latest&src=itchio&k=1")
        check("k=1: the collections' games, one of two collections listed once, byte 15 is 1",
              st == 200 and got == [b"Night Drive", b"Wanted"] and body[15] == 1, (st, got, body[:16].hex()))
        check("each collection with an id was asked of itch.io once, with the account's key",
              asked == [("the-key", "7"), ("the-key", "8")], asked)
        check("a game in a collection that the account bought offers its download, the other does not",
              [r[0] & 0x02 for r in records_of(body)] == [2, 0], [r[0] for r in records_of(body)])
        st, body, got = titles("/u/list?mode=latest&src=itchio&k=2")
        check("k=2: the projects, byte 15 is 2", st == 200 and got == [b"ZX Next Remote"] and body[15] == 2,
              (st, got, body[:16].hex()))
        j = json.loads(http(P_KINDS, "/u/list?mode=latest&src=itchio&k=1&json=1")[1])
        check("JSON: the kind as a word", j.get("kind") == "collections" and j["src"] == "itchio", j.get("kind"))
        j = json.loads(http(P_KINDS, "/u/list?mode=latest&src=itchio&json=1")[1])
        check("JSON: 'purchases' with no k", j.get("kind") == "purchases", j.get("kind"))
        st, body, got = titles("/u/list?mode=search&q=transfer&src=itchio")
        check("Search with no k looks in the purchases alone", st == 200 and got == [b"ZX Next Transfer"], got)
        st, body, got = titles("/u/list?mode=search&q=transfer&src=itchio&k=1")
        check("Search with k=1 looks in the collections (an author's name counts)",
              st == 200 and got == [b"Wanted"] and body[15] == 1, got)
        st, body, got = titles("/u/list?mode=random&src=itchio&k=1")
        check("Random with k=1: the same two", st == 200 and sorted(got) == [b"Night Drive", b"Wanted"], got)
        st, body, got = titles("/u/list?mode=search&q=transfer")
        check("a Search of every source still looks in the whole library",
              st == 200 and b"ZX Next Transfer" in got and b"Wanted" in got and body[15] == 0, got)
        st, body, _ = http(P_KINDS, "/u/list?mode=latest&src=itchio&k=7")
        check("k=7 -> 400", st == 400 and b"bad k" in body, (st, body[:40]))
        st, body, _ = http(P_KINDS, "/u/list?mode=latest&src=getit&k=1")
        check("k with a source that has one list is ignored: byte 15 is 0", st == 200 and body[15] == 0,
              (st, body[:16].hex()))

        # The app connected, its library not loaded yet: the two lists are asked of itch.io.
        app.games, app.created = None, None
        zxnu_itchio.owned_games = lambda key, **_kw: [dict(games[1])]
        zxnu_itchio.created_games = lambda key, **_kw: [dict(games[2]), dict(games[0])]
        clock_gap = service.JOIN_WINDOW
        service.JOIN_WINDOW = 0.0           # the same questions again, as new ones
        st, body, got = titles("/u/list?mode=latest&src=itchio")
        check("no library held: the purchases are asked of itch.io", st == 200 and got == [b"ZX Next Transfer"], got)
        st, body, got = titles("/u/list?mode=latest&src=itchio&k=2")
        check("no projects held: they are asked of itch.io",
              st == 200 and sorted(got) == [b"CSpect", b"ZX Next Remote"], got)
        service.JOIN_WINDOW = clock_gap

        def failing(key, cid, **_kw):
            raise OSError("itch.io is away")
        zxnu_itchio.collection_games = failing
        st, body, _ = http(P_KINDS, "/u/list?mode=random&src=itchio&k=1")
        check("a collection that cannot be read is the source failing, not an empty list",
              st == 200 and body[4] == 0 and body[7] == 1 << 3, (st, body[:16].hex()))
    finally:
        (zxnu_itchio.collection_games, zxnu_itchio.owned_games, zxnu_itchio.created_games) = saved
        bridge.stop()


PUBLIC_XML = ('<?xml version="1.0" encoding="UTF-8" ?><rss version="2.0"><channel><title>t</title>{}'
              '</channel></rss>')
PUBLIC_ITEM = ('<item><guid>{u}</guid><title>{t} [Free]</title><plainTitle>{t}</plainTitle>'
               '<imageurl>https://img.itch.zone/{t}.png</imageurl><price>{p}</price><currency>{c}</currency>'
               '<link>{u}</link><description><![CDATA[Text of {t}. <img src="x"/>]]></description></item>')


def public_feed(rows):
    return PUBLIC_XML.format("".join(PUBLIC_ITEM.format(u=u, t=t, p=p, c=c)
                                     for t, u, p, c in rows)).encode("utf-8")


def phase_itchio_public():
    print("=== itch.io's public lists (9.8.0): no account, no key (faked: no network) ===")
    it, zb = zxnu_itchio, zxnu_browse
    rows = [("Alpha", "https://ann.itch.io/alpha", "$0.00", "USD"),
            ("Beta", "https://bob.itch.io/Beta", "\u00a38.95", "GBP"),
            ("Gamma", "https://cat.itch.io/gamma", "0.00\u20ac", "EUR"),
            ("CSpect", "https://mdf200.itch.io/cspect", "$0.00", "USD"),
            ("Drive", "https://someone.itch.io/night-drive", "$4.99", "USD"),
            ("Bad", "https://itch.io/b/1/bundle", "$0.00", "USD")]
    got = it.parse_public_feed(public_feed(rows))
    check("a feed's games: id from the page, price in letters, the text without its picture; no game, no entry",
          [(g["id"], g["price"], g["free"]) for g in got]
          == [("ann/alpha", "Free", True), ("bob/beta", "8.95 GBP", False), ("cat/gamma", "Free", True),
              ("mdf200/cspect", "Free", True), ("someone/night-drive", "$4.99", False)]
          and got[0]["short_text"] == "Text of Alpha." and got[0]["author"] == "ann", got)
    check("no price is not free", not it.price_is_free("") and not it.price_is_free(None)
          and not it.price_is_free("$0.50") and it.price_is_free("0"))
    check("the addresses are the four asked for", [u for _n, u, _p in it.PUBLIC_FEEDS] == [
        "https://itch.io/games/newest/free/tag-zx-spectrum-next.xml",
        "https://itch.io/games/free/tag-zx-spectrum-next.xml",
        "https://itch.io/games/tag-zx-spectrum-next.xml", "https://itch.io/games/free.xml"])

    asked, now = [], [0.0]

    def pages(url):
        asked.append(url)
        if "page=3" in url:
            return public_feed([("Last", "https://z.itch.io/last", "$0.00", "USD"), rows[0]])
        return public_feed([(f"G{len(asked)}x{i}", f"https://z.itch.io/g{len(asked)}-{i}", "$0.00", "USD")
                            for i in range(36)])
    it._public_kept.clear()
    games = it.public_games(0, get=pages, clock=lambda: now[0])
    again = it.public_games(0, get=pages, clock=lambda: now[0] + 599)
    check("every page is read, up to one that is not full, and kept ten minutes",
          len(games) == 74 and len(asked) == 3 and again == games, (len(games), asked))
    it.public_games(0, get=pages, clock=lambda: now[0] + 601)
    check("then it is read again", len(asked) == 6, asked)
    it._public_kept.clear()

    def half(url):
        if "page=2" in url:
            raise OSError("no network")
        return pages(url)
    check("a later page failing: the list so far, not kept",
          len(it.public_games(0, get=half)) == 36 and not it._public_kept)
    try:
        it.public_games(0, get=lambda u: (_ for _ in ()).throw(OSError("down")))
        check("the first page failing raises", False)
    except OSError:
        check("the first page failing raises", True)

    it._public_kept.clear()
    ticks = iter(range(0, 1000, 7))
    slow = it.public_games(0, get=pages, clock=lambda: float(next(ticks)))
    check("a slow itch.io: what came in twenty seconds, not kept", 36 <= len(slow) < 432 and not it._public_kept,
          len(slow))

    class Body(io.BytesIO):
        headers = {}
    root = tempfile.mkdtemp()
    target, seen = os.path.join(root, "f.zip"), []

    def guard(size):
        seen.append(size)
        if sum(seen) > 100000:
            raise RuntimeError("too large")
    try:
        it._stream_response_to_file(Body(bytes(200000)), target, guard=guard)
        check("a file larger than it said is stopped, and leaves nothing", False)
    except RuntimeError:
        check("a file larger than it said is stopped, and leaves nothing", os.listdir(root) == [], os.listdir(root))

    def up(name, size=1000, elsewhere=False):
        return {"name": name, "size": size, "elsewhere": elsewhere}
    pick = lambda *u: [x["name"] for x in it.uploads_for_a_next(list(u))]    # noqa: E731
    check("the files for a Next: its own kinds, and the archives marked for no other machine",
          pick(up("a.nex", elsewhere=True), up("b.zip"), up("win.zip", elsewhere=True), up("c.exe"))
          == ["a.nex", "b.zip"])
    check("every box ticked by the author: the archive still, never an installer nor a huge one",
          pick(up("all.zip", elsewhere=True), up("x.dmg"), up("big.zip", 65 << 20)) == ["all.zip"]
          and pick(up("x.apk")) == [])
    page = ('<form><input type="hidden" name="csrf_token" value="a&amp;b"/></form>'
            '<a data-upload_id="11">D</a><div class="upload_name"><strong class="name" title="One &amp; only.nex">'
            'x</strong> <span class="file_size"><span>593 kB</span></span> <span class="download_platforms"></span>'
            '</div><a data-upload_id="12">D</a><div class="upload_name"><strong title="w.zip" class="name">w</strong>'
            '<strong class="name" title="w.zip">w</strong> <span class="file_size"><span>2 MB</span></span>'
            ' <span class="download_platforms"><span class="icon icon-windows8"></span></span></div>')
    check("a page's form token and its files", it._page_token(page) == "a&b" and it._page_uploads(page) == [
        {"id": "11", "name": "One & only.nex", "size": 593 << 10, "elsewhere": False},
        {"id": "12", "name": "w.zip", "size": 2 << 20, "elsewhere": True}], it._page_uploads(page))

    saved = it.public_games, it.public_details, it.download_free_game
    fetched = []

    def free_game(url, dest, api_key="", progress_cb=None):
        fetched.append((url, api_key))
        os.makedirs(dest, exist_ok=True)
        path = os.path.join(dest, "game.nex")
        with open(path, "wb") as f:
            f.write(b"NextV1.2")
        return [path]
    it.public_games = lambda which, **_k: [dict(g) for g in it.parse_public_feed(public_feed(rows))]
    it.public_details = lambda url, get=None: {"id": "77", "author": "Ann Example", "tags": ["8-bit", "retro"],
                                               "pictures": ["cover", "https://img.itch.zone/2.png"]}
    it.download_free_game = free_game
    root = tempfile.mkdtemp()
    try:
        app = FakeItchApp(itchio_games(), owned=("1005",), on=False, purchased=("1005",))
        service, _src = itch_service(app, downloads=None, downloads_root=root)
        bridge = start(P_ITCHPUB, service)
        try:
            def lst(tail):
                return http(P_ITCHPUB, "/u/list?mode=" + tail)
            st, body, _ = lst("latest&src=itchio")
            check("no account, an older Next (no k=): the same refusal as ever",
                  st == 502 and b"not connected" in body, (st, body[:60]))
            st, body, _ = lst("latest&src=itchio&k=1")
            check("no account, k=1: the same", st == 502, (st, body[:60]))
            st, body, _ = lst("latest&src=itchio&k=0")
            check("no account, k=0 given: the newest free games, and byte 15 says so",
                  st == 200 and body[14] == 4 and body[15] == 3 and body[4] == 5, (st, body[:16].hex()))
            flags = [body[16 + 96 * i] & 2 for i in range(5)]
            check("the free ones are offered; CSpect, set up by the app, and the paid ones are not",
                  flags == [2, 0, 2, 0, 0], flags)
            t = int.from_bytes(body[10:12], "little")
            st, body, _ = lst(f"latest&src=itchio&k=3&t={t}&w=0")
            check("the same result read again", st == 200 and body[15] == 3)
            for k, word in ((3, "newest"), (4, "free"), (5, "next"), (6, "itchfree")):
                st, body, _ = lst(f"latest&src=itchio&k={k}&json=1")
                check(f"k={k} is '{word}'", st == 200 and json.loads(body)["kind"] == word, (st, body[:80]))
            st, body, _ = lst("search&q=gam&src=itchio&k=5&json=1")
            check("a search looks in the list", [e["title"] for e in json.loads(body)["entries"]] == ["Gamma"], body)
            st, body, _ = lst("latest&src=zxart&k=3")
            check("zxArt still has three", st == 400 and b"want 0, 1 or 2" in body, (st, body[:60]))
            got = service.item_json(service.item(t, 0))
            check("an entry's detail: its author's name and its pictures", got["author"] == "Ann Example"
                  and got["pictures"] == 2, got)
            lot = service.files(t, 0)
            for _ in range(50):
                if lot["state"] != "pending":
                    break
                time.sleep(0.1)
                lot = service.files(t, 0)
            check("a free game's files, with no account", lot["state"] == "ready"
                  and fetched == [("https://ann.itch.io/alpha", "")], (lot["state"], fetched))
            st, body, _ = http(P_ITCHPUB, f"/u/files?t={t}&i=1")
            check("a paid one: 403", st == 403, (st, body[:60]))
            app.on = True
            st, body, _ = lst("latest&src=itchio&k=0&json=1")
            check("connected: k=0 is the purchases, as ever", json.loads(body)["kind"] == "purchases", body[:120])
            st, body, _ = lst("latest&src=itchio&k=5&json=1")
            e = [x for x in json.loads(body)["entries"] if x["title"] == "Drive"][0]
            check("connected: a bought game of a public list is offered, under the library's id",
                  e["id"] == "1005" and e["download"] is True, e)
        finally:
            bridge.stop()
        favs = zb.FavoritesApp({}, {zxnu_config.SETTING_FAVORITES: json.dumps(
            [{"source": "itchio", "_fav_source": "itchio", "id": "someone/night-drive", "title": "Drive",
              "url": "https://someone.itch.io/night-drive", "public": True, "free": False}])})
        hearts = BrowseService(sources={}, itchio=app, favorites=favs)
        numbered = zb.clean_entry("itchio", {"id": "1005", "title": "Drive",
                                             "url": "https://someone.itch.io/night-drive"})
        check("a heart set with no account is the game's once one is connected, and its download is offered",
              hearts._is_favourite(numbered) and hearts._heart_id(numbered) == "someone/night-drive"
              and zb.FavoritesSource(favs, app).latest()[0]["download"] is True,
              zb.FavoritesSource(favs, app).latest())
        twins = [zb.ItchioSource(app).download(
            {"id": f"{a}/snake", "title": "Snake", "url": f"https://{a}.itch.io/snake", "free": True}, root)
            for a in ("ann", "bob")]
        check("two games of one title have a folder each", twins[0] != twins[1], twins)
        entry = zb.clean_entry("itchio", {"id": "ann/alpha", "title": "Alpha", "url": "https://ann.itch.io/alpha",
                                          "category": "Free", "public": True, "free": True})
        record = zb.favourite_record(entry)
        back = zb.FavoritesSource(None)._plain(record, ())
        check("a free game's heart still offers it", record["free"] and back["free"]
              and service._offers([zb.clean_entry("itchio", back)]) == [True], record)
        check("its price is a property line", any(b"Price" in bytes(str(p), "ascii", "replace")
              for p in zb.entry_props(entry, {"category": "Free"})), zb.entry_props(entry, {"category": "Free"}))
        check("a public id is never an API number", it._creator_game_id({"id": "ann/alpha"}, "k") is None)
    finally:
        it.public_games, it.public_details, it.download_free_game = saved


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
    phase_wrapping()
    phase_item()
    phase_pic()
    phase_paths()
    phase_files()
    phase_files_failures()
    phase_download_rule()
    phase_itchio()
    phase_itchio_download()
    phase_itchio_app()
    phase_token_guard()
    phase_pad()
    phase_src()
    phase_itchio_kinds()
    phase_itchio_public()
    phase_props()
    phase_feedback()
    phase_update()
    phase_update_source()
    phase_kind()
    phase_favourites()
    phase_connection_limit()
    phase_trace()
    phase_real_sources()
    phase_wiring()
    print("\nALL PASS" if ok else "\nSOME FAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
