"""Unit tests for zxnu_api — the pure online-catalogue API layer.

No Qt, no network: every function under test is a pure parser / URL builder,
which is exactly why the layer was extracted out of zx-next-unite.py.

Run with: python tests/test_api_parsers.py
"""
import os
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")))

from zxnu_api import (  # noqa: E402
    _filter_download_urls,
    _http_fetch_bytes_with_retry,
    _zxdb_media_mirror_url,
    getit_parse_detail,
    getit_parse_file_list,
    getit_resolve_starter_pack,
    zxart_entry_website_url,
    zxart_parse_picture_list,
    zxart_parse_prod_list,
    zxart_safe_url,
    zxdb_entry_website_url,
    zxdb_parse_game_detail,
    zxdb_parse_search,
    zxdb_pick,
)

FAIL = []
def check(label, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + label + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAIL.append(label)

# ---- GetIt caret format -----------------------------------------------------
entries, total, page, pages = getit_parse_file_list(
    "^R^2^id1^Title One^Author A^48K^Games^id2^Title Two^Author B^128K^Demos^END^")
check("getit list: two entries", len(entries) == 2, str(entries))
check("getit list: total", total == 2, str(total))
check("getit list: fields",
      entries[0] == {"id": "id1", "title": "Title One", "author": "Author A",
                     "size": "48K", "category": "Games"}, str(entries[:1]))
entries, total, _p, _tp = getit_parse_file_list("garbage without marker")
check("getit list: malformed -> empty", entries == [] and total == 0)

detail = getit_parse_detail(
    "^IDID^42^TITL^My Game^DESC^Line1\r\nLine2^URL^http://example.com/x.tap^")
check("getit detail: tags", detail.get("IDID") == "42" and detail.get("TITL") == "My Game",
      str(detail))
check("getit detail: DESC newlines flattened", detail.get("DESC") == "Line1 Line2",
      repr(detail.get("DESC")))
check("getit detail: URL", detail.get("URL") == "http://example.com/x.tap",
      str(detail.get("URL")))

# ---- GetIt curated starter pack ---------------------------------------------
from zxnu_config import GETIT_STARTER_PACK, GETIT_STARTER_PACK_IMAGE_DIR  # noqa: E402
from zxnu_config import log_size  # noqa: E402

# ---- log_size: the NextSync console's byte wording (9.7.21) ---------------
# Kilobytes, and megabytes beside them once it passes a megabyte. A decimal
# only below 10 KB, where one matters. Deliberately NOT the panes' terse
# "6.8 K" (_human_size in zxnu_remote_explorer) - a log line has the room.
check("log_size: nothing for None", log_size(None) == "")
# Under a kilobyte: BYTES. "0.0 KB" for the 40 bytes a dying transfer
# managed would say nothing at all, which is the one thing this line
# must never do.
check("log_size: zero", log_size(0) == "0 B", log_size(0))
check("log_size: a few bytes stay bytes", log_size(40) == "40 B", log_size(40))
check("log_size: sub-KB stays bytes", log_size(512) == "512 B", log_size(512))
check("log_size: a kilobyte exactly", log_size(1024) == "1.0 KB", log_size(1024))
check("log_size: single KB keeps a decimal", log_size(7000) == "6.8 KB", log_size(7000))
check("log_size: whole KB above ten", log_size(102400) == "100 KB", log_size(102400))
check("log_size: a megabyte carries both units",
      log_size(4 * 1024 * 1024) == "4096 KB (4.0 MB)", log_size(4 * 1024 * 1024))
check("log_size: and just over one too",
      log_size(1536 * 1024) == "1536 KB (1.5 MB)", log_size(1536 * 1024))
check("log_size: just UNDER a megabyte stays kilobytes only",
      log_size(1023 * 1024) == "1023 KB", log_size(1023 * 1024))
# The suffix follows the figure SHOWN: one byte under a megabyte already
# rounds to "1024 KB", so it must carry the megabytes too.
check("log_size: one byte under a megabyte agrees with itself",
      log_size(1024 * 1024 - 1) == "1024 KB (1.0 MB)",
      log_size(1024 * 1024 - 1))

check("starter pack: 20 curated titles", len(GETIT_STARTER_PACK) == 20,
      str(len(GETIT_STARTER_PACK)))
check("starter pack: ids unique",
      len({i for i, _t in GETIT_STARTER_PACK}) == len(GETIT_STARTER_PACK))
check("starter pack: titles unique (casefold)",
      len({t.casefold() for _i, t in GETIT_STARTER_PACK})
      == len(GETIT_STARTER_PACK))
check("starter pack: image dir is absolute",
      GETIT_STARTER_PACK_IMAGE_DIR.startswith("/")
      and not GETIT_STARTER_PACK_IMAGE_DIR.endswith("/"))

_cat = [
    {"id": "aa1", "title": "Sonic Spectrum Next"},
    {"id": "bb2", "title": "Wonderful Dizzy"},
    {"id": "cc3", "title": "Operation Jeff DX"},   # prefix-only match
    {"id": "dd4", "title": "Unrelated"},
]
_found, _missing = getit_resolve_starter_pack(
    _cat, pack=(("aa1", "Sonic Spectrum Next"),      # id hit
                ("zz9", "wonderful dizzy"),          # title hit, new id
                ("yy8", "Operation Jeff"),           # unique prefix hit
                ("xx7", "Retired Title")))           # gone
check("starter resolve: id match", _found and _found[0]["id"] == "aa1",
      str(_found[:1]))
check("starter resolve: title fallback survives a re-upload (new id)",
      len(_found) > 1 and _found[1]["id"] == "bb2", str(_found[1:2]))
check("starter resolve: unique title prefix matches",
      len(_found) > 2 and _found[2]["id"] == "cc3", str(_found[2:3]))
check("starter resolve: retired entry reported missing",
      _missing == [("xx7", "Retired Title")], str(_missing))
_found2, _missing2 = getit_resolve_starter_pack(
    [{"id": "aa1", "title": "Same Title"},
     {"id": "bb2", "title": "Same Title X"}],
    pack=(("aa1", "Same Title"), ("qq0", "Same Title")))
check("starter resolve: an entry is never taken twice",
      [e["id"] for e in _found2] == ["aa1", "bb2"] and _missing2 == [],
      f"{_found2} {_missing2}")
_found3, _missing3 = getit_resolve_starter_pack(
    [{"id": "a", "title": "Brickz! (Invaderz)"},
     {"id": "b", "title": "Brickz! (Geometrica)"}],
    pack=(("zz", "Brickz!"),))
check("starter resolve: ambiguous prefix is a miss, never a guess",
      _found3 == [] and _missing3 == [("zz", "Brickz!")],
      f"{_found3} {_missing3}")

# ---- ZXDB -------------------------------------------------------------------
check("zxdb_pick: first non-empty",
      zxdb_pick({"a": "", "b": None, "c": "hit"}, "a", "b", "c") == "hit")
check("zxdb_pick: default", zxdb_pick({}, "a", default="dflt") == "dflt")

es_payload = {
    "hits": {
        "total": {"value": 2},
        "hits": [
            {"_id": "0001234", "_score": 1.5,
             "_source": {"title": "Foo Fighter", "authors": [{"name": "Jane"}]}},
        ],
    },
}
entries, total, _page, _tp, _ps = zxdb_parse_search(es_payload)
check("zxdb search (ES): one entry", len(entries) == 1, str(entries))
check("zxdb search (ES): total", total == 2, str(total))
check("zxdb search (ES): id from _id", entries[0].get("id") == "0001234", str(entries[:1]))
check("zxdb search (ES): title", entries[0].get("title") == "Foo Fighter", str(entries[:1]))
check("zxdb search (ES): author resolved", "Jane" in str(entries[0].get("author")),
      str(entries[:1]))

flat_payload = {"items": [{"id": "9", "title": "Bar"}], "total": 1}
entries, total, _page, _tp, _ps = zxdb_parse_search(flat_payload)
check("zxdb search (flat): entry + total", len(entries) == 1 and total == 1,
      f"{entries} total={total}")
check("zxdb search: non-dict payload safe", zxdb_parse_search(None)[0] == [])

check("zxdb website url: zero-padded",
      zxdb_entry_website_url(1234) == "https://zxinfo.dk/details/0001234",
      zxdb_entry_website_url(1234))
check("zxdb website url: non-numeric passthrough",
      zxdb_entry_website_url("AB12").endswith("/AB12"), zxdb_entry_website_url("AB12"))
check("zxdb website url: empty", zxdb_entry_website_url("") == "")

# ---- ZXDB media-host routing ------------------------------------------------
# Root-relative asset paths from the ZXInfo API must all resolve against
# zxinfo.dk/media (the primary media host). Regression guard for the retro
# item viewer's "Loading text…" hang: /pub + /zxdb assets briefly routed to
# spectrumcomputing.co.uk, which later became unreachable.
_detail = zxdb_parse_game_detail({
    "_id": "0035805",
    "_source": {
        "title": "Willy's New Mansion - Special Edition",
        "screens": [
            {"url": "/zxscreens/0035805/0035805-load-1.png", "type": "Loading screen"},
        ],
        "additionalDownloads": [
            {"path": "/zxdb/sinclair/entries/0035805/0035805-run-1.scr",
             "type": "Running screen", "format": "Screen dump (SCR)"},
            {"path": "/pub/sinclair/games-info/w/WillysNewMansion-SpecialEdition.txt",
             "type": "Instructions", "format": "Document (TXT)"},
        ],
        "releases": [{"yearOfRelease": 2016, "files": [
            {"path": "/zxdb/sinclair/entries/0035805/WillysNewMansion-SpecialEdition.tap.zip",
             "type": "Tape image", "format": "Tape (TAP)"},
        ]}],
    },
})
_shot_urls = [s["url"] for s in _detail.get("screenshots", [])]
check("zxdb media routing: all screenshots on zxinfo.dk/media",
      _shot_urls and all(u.startswith("https://zxinfo.dk/media/") for u in _shot_urls),
      str(_shot_urls))
_txt_urls = [t["url"] for t in _detail.get("text_files", [])]
check("zxdb media routing: instructions .txt on zxinfo.dk/media",
      _txt_urls == ["https://zxinfo.dk/media/pub/sinclair/games-info/w/"
                    "WillysNewMansion-SpecialEdition.txt"], str(_txt_urls))
_dl_urls = [d["url"] for d in _detail.get("downloads", [])]
check("zxdb media routing: downloads on zxinfo.dk/media",
      _dl_urls and all(u.startswith("https://zxinfo.dk/media/") for u in _dl_urls),
      str(_dl_urls))

check("zxdb mirror map: primary -> mirror (/zxdb)",
      _zxdb_media_mirror_url("https://zxinfo.dk/media/zxdb/sinclair/entries/1/a.txt")
      == "https://spectrumcomputing.co.uk/zxdb/sinclair/entries/1/a.txt")
check("zxdb mirror map: mirror -> primary (/pub)",
      _zxdb_media_mirror_url("https://spectrumcomputing.co.uk/pub/sinclair/g/a.scr")
      == "https://zxinfo.dk/media/pub/sinclair/g/a.scr")
check("zxdb mirror map: /zxscreens is single-host",
      _zxdb_media_mirror_url("https://zxinfo.dk/media/zxscreens/1/a.png") is None)
check("zxdb mirror map: unrelated host untouched",
      _zxdb_media_mirror_url("https://zxart.ee/files/pub/x.tap") is None)
check("zxdb mirror map: empty/None safe",
      _zxdb_media_mirror_url("") is None and _zxdb_media_mirror_url(None) is None)

# Fetch fallback: a permanent 404 on the primary host must transparently
# retry the same asset on the mirror (once — no ping-pong). No network:
# urllib.request.urlopen is monkeypatched.
import io
import urllib.error
import urllib.request

_urlopen_calls = []
_real_urlopen = urllib.request.urlopen

def _fake_urlopen(req, timeout=None):
    _urlopen_calls.append(req.full_url)
    if req.full_url.startswith("https://zxinfo.dk/media/"):
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", None, io.BytesIO(b""))
    class _Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b"mirror-bytes"
    return _Resp()

urllib.request.urlopen = _fake_urlopen
try:
    _data = _http_fetch_bytes_with_retry(
        "https://zxinfo.dk/media/pub/sinclair/games-info/w/W.txt", _retries=1)
    check("zxdb fetch fallback: 404 on primary served from mirror",
          _data == b"mirror-bytes", repr(_data))
    check("zxdb fetch fallback: exactly one attempt per host",
          _urlopen_calls == [
              "https://zxinfo.dk/media/pub/sinclair/games-info/w/W.txt",
              "https://spectrumcomputing.co.uk/pub/sinclair/games-info/w/W.txt",
          ], str(_urlopen_calls))
    _urlopen_calls.clear()
    try:
        _http_fetch_bytes_with_retry("https://zxinfo.dk/media/zxscreens/1/a.png",
                                     _retries=1)
        _raised = None
    except urllib.error.HTTPError as exc:
        _raised = exc
    check("zxdb fetch fallback: single-host asset fails without mirror attempt",
          _raised is not None and _raised.code == 404
          and _urlopen_calls == ["https://zxinfo.dk/media/zxscreens/1/a.png"],
          f"raised={_raised} calls={_urlopen_calls}")
finally:
    urllib.request.urlopen = _real_urlopen

# ---- zxArt ------------------------------------------------------------------
check("zxart website url: direct url from _source",
      zxart_entry_website_url({"_source": {"url": " https://zxart.ee/eng/x/ "}})
      == "https://zxart.ee/eng/x/")
check("zxart website url: non-dict entry", zxart_entry_website_url("nope") == "")

# Regression: zxProd records carry NO url field, and the old title-search
# fallback (/eng/search/?searchString=...) is resolved by zxart.ee to an
# unrelated production literally titled "Search" (prod 504942) - every
# software item's "Open on zxart.ee" landed there. The link must be built
# from the entry's own id instead (NXPaint: prod 601619), and an entry
# with no url AND no usable id must yield "" (button greys out), never a
# search URL.
check("zxart website url: prod built from id",
      zxart_entry_website_url({"id": "601619", "title": "NXPaint",
                               "_kind": "zxart_prod", "_source": {}})
      == "https://zxart.ee/prod/601619")
check("zxart website url: picture built from id",
      zxart_entry_website_url({"id": "47111", "title": "Phantis",
                               "_kind": "zxart_picture", "_source": {}})
      == "https://zxart.ee/picture/47111")
check("zxart website url: _source url still wins over id",
      zxart_entry_website_url({"id": "47111", "_kind": "zxart_picture",
                               "_source": {"url": "https://zxart.ee/eng/authors/m/mac/phantis11/"}})
      == "https://zxart.ee/eng/authors/m/mac/phantis11/")
check("zxart website url: no id, no url -> empty, NEVER a search link",
      zxart_entry_website_url({"title": "NXPaint", "_kind": "zxart_prod",
                               "_source": {}}) == "")
check("zxart website url: unknown kind with id -> empty (no guessing)",
      zxart_entry_website_url({"id": "123", "_kind": "", "_source": {}}) == "")

filtered = _filter_download_urls([
    {"url": "https://zxart.ee/file/id:12345/"},     # browse URL — dropped
    {"url": "https://zxart.ee/files/game.tap"},     # real file — kept
    {"url": ""},                                    # empty — dropped
])
check("download url filter", [d["url"] for d in filtered] == ["https://zxart.ee/files/game.tap"],
      str(filtered))

ascii_url = "https://zxart.ee/files/plain.tap"
check("zxart_safe_url: ascii unchanged", zxart_safe_url(ascii_url) == ascii_url)
enc = zxart_safe_url("https://zxart.ee/files/привет.tap")
try:
    enc.encode("ascii")
    ascii_ok = True
except UnicodeEncodeError:
    ascii_ok = False
check("zxart_safe_url: cyrillic percent-encoded", ascii_ok and "%" in enc, enc)
# zxArt's .webp picture names have spaces, and http.client refuses an address
# that holds one ("URL can't contain control characters"): the picture of
# such a tile never came (9.7.84, "pictures ... simply show 'File'").
check("zxart_safe_url: a space is percent-encoded, the rest left as it is",
      zxart_safe_url("https://zxart.ee/image/type:prodImage/id:607013/filename:312rv .webp")
      == "https://zxart.ee/image/type:prodImage/id:607013/filename:312rv%20.webp")
semi = "https://zxart.ee/zximages/id=606948;pal=srgb;type=standard;zoom=1"
check("zxart_safe_url: zxArt's ';' and '=' addresses are unchanged", zxart_safe_url(semi) == semi)
check("zxart_safe_url: an escape that is already there is not escaped twice",
      zxart_safe_url("https://zxart.ee/a%20b c.png") == "https://zxart.ee/a%20b%20c.png")
check("zxart_safe_url: what it gives holds nothing http.client refuses",
      not any(ch <= " " or ch == "\x7f" for ch in zxart_safe_url("https://zxart.ee/x/a b\tc.webp")))

prods = {
    "totalAmount": "7",
    "responseData": {"zxProd": [{
        "id": 5, "title": "Prod", "year": 1999, "groupsIds": [1, 2],
        "hardwareRequired": ["ZX Spectrum 128"], "compo": "demo", "partyPlace": 3,
    }]},
}
entries, total = zxart_parse_prod_list(prods)
check("zxart prods: entry + total", len(entries) == 1 and total == 7,
      f"{entries} total={total}")
e = entries[0]
check("zxart prods: fields",
      e["id"] == "5" and e["author"] == "2 group(s)" and e["genre"] == "demo (#3)"
      and e["machine"] == "ZX Spectrum 128" and e["_kind"] == "zxart_prod", str(e))
check("zxart prods: non-dict safe", zxart_parse_prod_list(None) == ([], 0))

pics = {
    "totalAmount": 3,
    "responseData": {"zxPicture": [{
        "id": 11, "title": "Pic", "year": 2001, "rating": "4.5",
        "tags": ["pixel", "border", "third", "fourth"], "type": "standard",
    }]},
}
entries, total = zxart_parse_picture_list(pics)
check("zxart pictures: entry + total", len(entries) == 1 and total == 3,
      f"{entries} total={total}")
e = entries[0]
check("zxart pictures: fields",
      e["id"] == "11" and e["machine"] == "standard"
      and e["genre"] == "pixel, border, third" and e["_kind"] == "zxart_picture", str(e))

# ---- download-safety helpers (zxnu_config) ---------------------------------
import hashlib
import tempfile

from zxnu_config import (  # noqa: E402
    HDF_MONKEY_JJJS_SHA256,
    select_mame_release_asset,
    select_mame_release_assets,
    sha256_of_file,
)

with tempfile.NamedTemporaryFile(delete=False, suffix=".bin") as _tf:
    _tf.write(b"zx-next-unite hash check\x00\xff" * 1000)
    _tmp_hash_file = _tf.name
_expected = hashlib.sha256(open(_tmp_hash_file, "rb").read()).hexdigest()
check("sha256_of_file matches hashlib", sha256_of_file(_tmp_hash_file) == _expected)
os.unlink(_tmp_hash_file)
check("jjjs pin is a well-formed sha256 hex",
      len(HDF_MONKEY_JJJS_SHA256) == 64
      and all(c in "0123456789abcdef" for c in HDF_MONKEY_JJJS_SHA256),
      HDF_MONKEY_JJJS_SHA256)

_release = {"tag_name": "mame0278", "assets": [
    {"name": "mame0278b_x64.exe", "browser_download_url": "https://x/dl",
     "size": "123", "digest": "sha256:ABCDEF0123"},
]}
picked = select_mame_release_asset(_release, "x64")
check("mame asset picker returns the digest",
      picked == ("mame0278", "mame0278b_x64.exe", "https://x/dl", 123, "abcdef0123"),
      str(picked))
_release["assets"][0].pop("digest")
picked = select_mame_release_asset(_release, "x64")
check("mame asset picker: missing digest -> None sha",
      picked[4] is None, str(picked))
check("mame asset picker: no matching arch -> None",
      select_mame_release_asset(_release, "arm64") is None)

# Up to 0.280 the sole 64-bit Windows build was mame<ver>b_64bit.exe; the
# x64/arm64 split (and arm64 builds at all) only arrived with 0.281.
_legacy = {"tag_name": "mame0280", "assets": [
    {"name": "mame0280b_64bit.exe", "browser_download_url": "https://x/old",
     "size": 99},
]}
check("mame asset picker: pre-0.281 b_64bit.exe counts as the x64 build",
      select_mame_release_asset(_legacy, "x64")
      == ("mame0280", "mame0280b_64bit.exe", "https://x/old", 99, None),
      str(select_mame_release_asset(_legacy, "x64")))
check("mame asset picker: b_64bit.exe is never offered as arm64",
      select_mame_release_asset(_legacy, "arm64") is None)

def _rel(tag, arch_name=None, **extra):
    body = {"tag_name": tag, "body": f"notes for {tag}"}
    body.update(extra)
    body["assets"] = ([] if arch_name is None else
                      [{"name": arch_name, "browser_download_url": f"https://x/{tag}",
                        "size": 1048576}])
    return body

# Deliberately out of order, with entries the picker must drop.
_releases = [
    _rel("mame0284", "mame0284b_x64.exe"),
    _rel("mame0287", "mame0287b_x64.exe"),
    _rel("mame0286", "mame0286b_arm64.exe"),          # no x64 build
    _rel("mame0285", "mame0285b_x64.exe", draft=True),
    _rel("mame0288", "mame0288b_x64.exe", prerelease=True),
    _rel("mame0283", None),                            # source-only release
    _rel("mame0282", "mame0282b_64bit.exe"),           # legacy spelling
    "not a release dict",
]
_choices = select_mame_release_assets(_releases, "x64")
check("mame release list: newest first, drafts/prereleases/non-x64 dropped",
      [c["tag"] for c in _choices] == ["mame0287", "mame0284", "mame0282"],
      str([c["tag"] for c in _choices]))
check("mame release list: entries carry what the installer needs",
      _choices[0]["asset_name"] == "mame0287b_x64.exe"
      and _choices[0]["url"] == "https://x/mame0287"
      and _choices[0]["version"] == 287
      and _choices[0]["notes"] == "notes for mame0287",
      str(_choices[0]))
check("mame release list: limit caps the choices",
      [c["tag"] for c in select_mame_release_assets(_releases, "x64", limit=2)]
      == ["mame0287", "mame0284"])
check("mame release list: limit=0 means every match",
      len(select_mame_release_assets(_releases, "x64", limit=0)) == 3)
check("mame release list: an unparseable tag sorts last instead of raising",
      [c["tag"] for c in select_mame_release_assets(
          [_rel("nightly", "namelessb_x64.exe"), _rel("mame0281", "mame0281b_x64.exe")],
          "x64")] == ["mame0281", "nightly"])
check("mame release list: nothing for this arch -> empty list",
      select_mame_release_assets(_releases, "riscv") == [])

# ---- app self-update asset picker + archive unpacker (zxnu_config) ---------
import shutil
import tarfile
import zipfile

from zxnu_config import (  # noqa: E402
    extract_zxnu_update_archive,
    select_zxnu_release_asset,
)

_zxnu_release = {"tag_name": "v9.2.0", "assets": [
    {"name": "sync5", "browser_download_url": "https://x/sync5", "size": 24576},
    {"name": "zx-next-unite-v9.2.0.exe", "browser_download_url": "https://x/exe",
     "size": "1000", "digest": "sha256:AA11"},
    {"name": "zx-next-unite-v9.2.0-linux-x86_64.tar.gz",
     "browser_download_url": "https://x/lin", "size": 2000},
    {"name": "zx-next-unite-v9.2.0-macos-x86_64.zip",
     "browser_download_url": "https://x/mac-intel", "size": 3000},
    {"name": "zx-next-unite-v9.2.0-macos-arm64.zip",
     "browser_download_url": "https://x/mac-arm", "size": 3001},
]}
picked = select_zxnu_release_asset(_zxnu_release, "win32", "AMD64")
check("zxnu picker: win32 -> the exe (not sync5), digest parsed",
      picked == ("zx-next-unite-v9.2.0.exe", "https://x/exe", 1000, "aa11"),
      str(picked))
picked = select_zxnu_release_asset(_zxnu_release, "linux", "x86_64")
check("zxnu picker: linux -> the tar.gz",
      picked[0] == "zx-next-unite-v9.2.0-linux-x86_64.tar.gz", str(picked))
picked = select_zxnu_release_asset(_zxnu_release, "darwin", "arm64")
check("zxnu picker: darwin prefers the machine arch",
      picked[0] == "zx-next-unite-v9.2.0-macos-arm64.zip", str(picked))
picked = select_zxnu_release_asset(_zxnu_release, "darwin", "weird-arch")
check("zxnu picker: unknown arch falls back to the first match",
      picked[0] == "zx-next-unite-v9.2.0-macos-x86_64.zip", str(picked))
check("zxnu picker: exe-only release has no linux package",
      select_zxnu_release_asset(
          {"assets": [{"name": "zx-next-unite-v9.2.0.exe",
                       "browser_download_url": "https://x/exe"}]},
          "linux", "x86_64") is None)
check("zxnu picker: junk input -> None",
      select_zxnu_release_asset(None, "win32", "AMD64") is None
      and select_zxnu_release_asset({}, "win32", "AMD64") is None)

# The release also carries the NextSync dotN as a bare 'sync5' asset (byte-
# copied by release.yml; the remote .sync5 self-update downloads it by exact
# name). The app-update picker must NEVER select it on any platform —
# extensionless, it matches none of the platform matchers. That is a naming
# CONTRACT, not luck: the asset must stay extensionless, because a rename
# like "sync5-linux.tar.gz" WOULD satisfy the linux matcher (.tar.gz +
# "linux" in the name) and get offered as an app update.
_zxnu_platforms = (("win32", "AMD64"), ("linux", "x86_64"), ("darwin", "arm64"))
for _plat, _mach in _zxnu_platforms:
    _picked = select_zxnu_release_asset(_zxnu_release, _plat, _mach)
    check(f"zxnu picker: sync5 asset never picked on {_plat}",
          _picked is not None and _picked[0] != "sync5", str(_picked))
check("zxnu picker: a sync5-only release matches no platform",
      all(select_zxnu_release_asset(
              {"assets": [{"name": "sync5",
                           "browser_download_url": "https://x/sync5"}]},
              _plat, _mach) is None
          for _plat, _mach in _zxnu_platforms))
# Document the rename trap (the behavior a rename would actually buy).
check("zxnu picker: 'sync5-linux.tar.gz' WOULD match the linux matcher",
      select_zxnu_release_asset(
          {"assets": [{"name": "sync5-linux.tar.gz",
                       "browser_download_url": "https://x/trap"}]},
          "linux", "x86_64") is not None)

# ---- sync5 banner check (zxnu_config) ---------------------------------------
# Shared by the "update_dot" macro (zxnu_workers), the update-binary resolver
# (zxnu_emulator_ops) and the release workflow's stale-dot gate.
from zxnu_config import sync5_blob_has_banner  # noqa: E402

check("sync5 banner: present in the blob",
      sync5_blob_has_banner(
          b"\x00junk NextSync 9.9.9 Clauzel/Komppa\xff", "9.9.9"))
check("sync5 banner: absent -> False",
      not sync5_blob_has_banner(b"\x00no banner here\xff", "9.9.9"))
check("sync5 banner: a different version does not match",
      not sync5_blob_has_banner(b"NextSync 9.9.8 Clauzel/Komppa", "9.9.9"))
check("sync5 banner: the bare version without the prefix is not enough",
      not sync5_blob_has_banner(b"v9.9.9 something", "9.9.9"))
check("sync5 banner: empty blob -> False",
      not sync5_blob_has_banner(b"", "9.9.9"))

# ---- QLNextRemote wire path -> QDOS name (zxnu_config, 9.7.46) -------------
# The twin of the QL Listener's qlfs_wire_to_qdos: the update's fresh-install
# verdict names the EXEC_W command built from it.
from zxnu_config import qlnr_wire_to_qdos  # noqa: E402

check("qlnr wire->qdos: the default job path",
      qlnr_wire_to_qdos("W:/HOME/qlnextremote_exe") == "win1_HOME_qlnextremote_exe",
      repr(qlnr_wire_to_qdos("W:/HOME/qlnextremote_exe")))
check("qlnr wire->qdos: backslashes and a lower-case letter",
      qlnr_wire_to_qdos("w:\\HOME\\x") == "win1_HOME_x",
      repr(qlnr_wire_to_qdos("w:\\HOME\\x")))
check("qlnr wire->qdos: '.' segments and doubled separators vanish",
      qlnr_wire_to_qdos("X:/a/./b") == "win2_a_b"
      and qlnr_wire_to_qdos(" R:/a//b/") == "ram1_a_b",
      repr((qlnr_wire_to_qdos("X:/a/./b"), qlnr_wire_to_qdos(" R:/a//b/"))))
check("qlnr wire->qdos: every drive letter of the Listener's table",
      [qlnr_wire_to_qdos(d + ":/f") for d in "WXFGRMN"]
      == ["win1_f", "win2_f", "flp1_f", "flp2_f", "ram1_f", "mdv1_f", "mdv2_f"])
check("qlnr wire->qdos: a bare drive is its root device",
      qlnr_wire_to_qdos("W:") == "win1", repr(qlnr_wire_to_qdos("W:")))
check("qlnr wire->qdos: no drive letter, an unserved letter, '..' -> None",
      qlnr_wire_to_qdos("/HOME/x") is None
      and qlnr_wire_to_qdos("Q:/x") is None
      and qlnr_wire_to_qdos("W:/../x") is None
      and qlnr_wire_to_qdos("") is None
      and qlnr_wire_to_qdos(None) is None)
check("qlnr wire->qdos: QL Next Transfer's job (9.7.50) maps like the first",
      qlnr_wire_to_qdos("W:/HOME/qlnexttransfer_exe")
      == "win1_HOME_qlnexttransfer_exe",
      repr(qlnr_wire_to_qdos("W:/HOME/qlnexttransfer_exe")))

# ---- QLNextRemote's two jobs: the flavor table (zxnu_config, 9.7.50) --------
# QLNextRemote 1.7.0 ships QL Next Transfer (ident "qlnt", job
# qlnexttransfer_exe) in the SAME package: the remote update stages the job
# of the seat's own flavor and sends the other one alongside. The tables are
# pinned literally - a flavor added there is a job the update will send.
from zxnu_config import (QLNR_FLAVORS, QLNR_FLAVOR_JOBS,  # noqa: E402
                         QLNR_FLAVOR_SINCE, QLNR_EXE_BANNERS,
                         qlnextremote_exe_banner,
                         qlnextremote_exe_foreign_banner,
                         qlnextremote_flavors_due,
                         qlnextremote_package_binary, qlnr_job_flavor)

check("QL flavors: qlnextremote then qlnt, each with its own job name "
      "(never formatted from the ident), qlnt first shipped in 1.7.0",
      QLNR_FLAVORS == ("qlnextremote", "qlnt")
      and QLNR_FLAVOR_JOBS == {"qlnextremote": "qlnextremote_exe",
                               "qlnt": "qlnexttransfer_exe"}
      and QLNR_FLAVOR_SINCE == {"qlnextremote": (0, 0, 0), "qlnt": (1, 7, 0)}
      and QLNR_EXE_BANNERS == {"qlnt": "QLNextTransfer"},
      str((QLNR_FLAVORS, QLNR_FLAVOR_JOBS, QLNR_FLAVOR_SINCE)))
check("QL job flavor: a case-blind SUFFIX test (the QL relaunch rule's), "
      "disjoint; a .bak/.new or any other name is no job's",
      qlnr_job_flavor("qlnexttransfer_exe") == "qlnt"
      and qlnr_job_flavor("W:/HOME/QLNextTransfer_exe") == "qlnt"
      and qlnr_job_flavor("win1_HOME_qlnexttransfer_exe") == "qlnt"
      and qlnr_job_flavor("C:\\pkg\\qemulator\\qlnextremote_exe") == "qlnextremote"
      and qlnr_job_flavor("qlnexttransfer_exe.bak") == ""
      and qlnr_job_flavor("qlnextremote_exe.new") == ""
      and qlnr_job_flavor("mybuild") == "" and qlnr_job_flavor(None) == ""
      and not "qlnexttransfer_exe".endswith("qlnextremote_exe")
      and not "qlnextremote_exe".endswith("qlnexttransfer_exe"))
check("QL banner: QLNextTransfer for the qlnt job by NAME, QLNextRemote for "
      "every other",
      qlnextremote_exe_banner("qlnexttransfer_exe") == "QLNextTransfer"
      and qlnextremote_exe_banner("W:/HOME/qlnexttransfer_exe") == "QLNextTransfer"
      and qlnextremote_exe_banner("qlnextremote_exe") == "QLNextRemote"
      and qlnextremote_exe_banner("qlnexttransfer_exe.bak") == "QLNextRemote"
      and qlnextremote_exe_banner("") == "QLNextRemote")
check("QL foreign banner: a QLNextRemote-named job must not carry "
      "QLNextTransfer; the qlnt job may name its QLNextRemote peer",
      qlnextremote_exe_foreign_banner("qlnextremote_exe",
                                      b"QLNextRemote QLNextTransfer") == "QLNextTransfer"
      and qlnextremote_exe_foreign_banner("myjob_exe", b"QLNextTransfer") == "QLNextTransfer"
      and qlnextremote_exe_foreign_banner("qlnextremote_exe", b"QLNextRemote") == ""
      and qlnextremote_exe_foreign_banner(
          "qlnexttransfer_exe", b"QLNextTransfer A QLNextRemote Listener") == ""
      and qlnextremote_exe_foreign_banner("qlnextremote_exe", None) == "")
check("QL due: a 1.6.x package is due the one job, 1.7.0+ both, an "
      "unreadable version both",
      qlnextremote_flavors_due("1.3.6") == ("qlnextremote",)
      and qlnextremote_flavors_due("1.6.9") == ("qlnextremote",)
      and qlnextremote_flavors_due("1.7.0") == ("qlnextremote", "qlnt")
      and qlnextremote_flavors_due("2.0.0") == ("qlnextremote", "qlnt")
      and qlnextremote_flavors_due("") == ("qlnextremote", "qlnt")
      and qlnextremote_flavors_due("beta") == ("qlnextremote", "qlnt")
      and qlnextremote_flavors_due(None) == ("qlnextremote", "qlnt"))
with tempfile.TemporaryDirectory() as _qtd:
    _q17 = os.path.join(_qtd, "qlnextremote-1.7.0")
    _q13 = os.path.join(_qtd, "qlnextremote-1.3.6")
    for _d, _jobs in ((_q17, ("qlnextremote_exe", "qlnexttransfer_exe")),
                      (_q13, ("qlnextremote_exe",))):
        os.makedirs(os.path.join(_d, "qemulator"))
        for _j in _jobs:
            with open(os.path.join(_d, "qemulator", _j), "wb") as _f:
                _f.write(b"]!QDOS File Header")
    _p, _v, _r = qlnextremote_package_binary(_q17, "qlnt")
    check("QL binary: the qlnt flavor resolves qemulator/qlnexttransfer_exe "
          "and the folder's version",
          _p == os.path.join(_q17, "qemulator", "qlnexttransfer_exe")
          and _v == "1.7.0" and _r == "", str((_p, _v, _r)))
    _p, _v, _r = qlnextremote_package_binary(_q17, "qlnextremote")
    check("QL binary: the qlnextremote flavor resolves qemulator/qlnextremote_exe",
          _p == os.path.join(_q17, "qemulator", "qlnextremote_exe")
          and _v == "1.7.0", str((_p, _v, _r)))
    _p, _v, _r = qlnextremote_package_binary(_q13, "qlnt")
    check("QL binary: a package from before QL Next Transfer says so",
          _p is None and "predates QLNextTransfer" in _r
          and "1.7.0" in _r, _r)
    os.remove(os.path.join(_q17, "qemulator", "qlnexttransfer_exe"))
    _p, _v, _r = qlnextremote_package_binary(_q17, "qlnt")
    check("QL binary: a 1.7.0 package missing the qlnt job names the file",
          _p is None and "qemulator/qlnexttransfer_exe" in _r, _r)
    _p, _v, _r = qlnextremote_package_binary(_q17, "sync")
    check("QL binary: no default and no guess - an unknown flavor refuses",
          _p is None and "not a QLNextRemote job flavor" in _r, _r)
    try:
        qlnextremote_package_binary(_q17)
        _no_default = False
    except TypeError:
        _no_default = True
    check("QL binary: the flavor is REQUIRED (no default that would send "
          "qlnextremote_exe to a QL Next Transfer)", _no_default)

# tar.gz package: one version-stamped binary inside, exec bit restored.
_pkg_dir = tempfile.mkdtemp(prefix="zxnu-pkg-")
_bin_src = os.path.join(_pkg_dir, "zx-next-unite-v9.2.0")
with open(_bin_src, "wb") as _f:
    _f.write(b"\x7fELF fake binary")
_tar_path = os.path.join(_pkg_dir, "zx-next-unite-v9.2.0-linux-x86_64.tar.gz")
with tarfile.open(_tar_path, "w:gz") as _tf:
    _tf.add(_bin_src, arcname="zx-next-unite-v9.2.0")
_out_dir = os.path.join(_pkg_dir, "out")
_runnable = extract_zxnu_update_archive(_tar_path, _out_dir)
check("zxnu unpack: tar.gz -> the binary inside",
      os.path.basename(_runnable) == "zx-next-unite-v9.2.0"
      and os.path.isfile(_runnable), _runnable)
if os.name == "posix":
    check("zxnu unpack: tar.gz binary is executable",
          os.access(_runnable, os.X_OK), oct(os.stat(_runnable).st_mode))

# zip package: a .app bundle inside (zipfile fallback path everywhere but
# macOS, where ditto is used instead).
_zip_path = os.path.join(_pkg_dir, "zx-next-unite-v9.2.0-macos-arm64.zip")
with zipfile.ZipFile(_zip_path, "w") as _zf:
    _info = zipfile.ZipInfo("zx-next-unite-v9.2.0.app/Contents/MacOS/zx-next-unite")
    _info.external_attr = 0o100755 << 16
    _zf.writestr(_info, b"\xcf\xfa\xed\xfe fake mach-o")
    _zf.writestr("zx-next-unite-v9.2.0.app/Contents/Info.plist", b"<plist/>")
_out_dir2 = os.path.join(_pkg_dir, "out2")
_runnable2 = extract_zxnu_update_archive(_zip_path, _out_dir2)
check("zxnu unpack: zip -> the .app bundle inside",
      os.path.basename(_runnable2) == "zx-next-unite-v9.2.0.app"
      and os.path.isdir(_runnable2)
      and os.path.isfile(os.path.join(
          _runnable2, "Contents", "MacOS", "zx-next-unite")), _runnable2)

_bad = os.path.join(_pkg_dir, "nothing-useful.zip")
with zipfile.ZipFile(_bad, "w") as _zf:
    _zf.writestr("a.txt", b"x")
    _zf.writestr("b.txt", b"y")
try:
    extract_zxnu_update_archive(_bad, os.path.join(_pkg_dir, "out3"))
    check("zxnu unpack: zip without .app raises ValueError", False)
except ValueError:
    check("zxnu unpack: zip without .app raises ValueError", True)
try:
    extract_zxnu_update_archive(os.path.join(_pkg_dir, "u.rar"), _pkg_dir)
    check("zxnu unpack: unknown package type raises ValueError", False)
except ValueError:
    check("zxnu unpack: unknown package type raises ValueError", True)
shutil.rmtree(_pkg_dir, ignore_errors=True)

# ---- star-import tripwire ---------------------------------------------------
# `from zxnu_api import *` skips underscore-prefixed names, so every private
# zxnu_api helper the monolith still references must appear in its EXPLICIT
# import list. Missing one breaks features silently at runtime (this exact
# gap once killed every gallery's image loading — the shared fetcher calls
# _http_fetch_bytes_with_retry from a worker whose errors are swallowed).
import ast
import re

REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
_api_tree = ast.parse(open(os.path.join(REPO, "zxnu_api.py"), encoding="utf-8").read())
_api_private = set()
for _n in _api_tree.body:
    if isinstance(_n, (ast.FunctionDef, ast.ClassDef)) and _n.name.startswith("_"):
        _api_private.add(_n.name)
    elif isinstance(_n, ast.Assign):
        for _t in _n.targets:
            if isinstance(_t, ast.Name) and _t.id.startswith("_"):
                _api_private.add(_t.id)

_mono_src = open(os.path.join(REPO, "zx-next-unite.py"), encoding="utf-8").read()
_mono_tree = ast.parse(_mono_src)
_explicit = set()
for _n in _mono_tree.body:
    if isinstance(_n, ast.ImportFrom) and _n.module == "zxnu_api":
        for _a in _n.names:
            _explicit.add(_a.name)

# A private name is "used" when it appears outside the import statement and
# is not re-defined by the monolith itself.
_mono_defs = {n.name for n in ast.walk(_mono_tree)
              if isinstance(n, ast.FunctionDef)}
_missing = []
for _name in sorted(_api_private - _explicit - _mono_defs):
    _uses = len(re.findall(rf"(?<![\w.]){re.escape(_name)}\b", _mono_src))
    if _uses > 0:
        _missing.append(f"{_name} (x{_uses})")
check("all private zxnu_api names used by the monolith are explicitly imported",
      not _missing, "; ".join(_missing))

# Structural guard for the same trap: every module the monolith star-imports
# must carry the house catch-all __all__ (which exports underscore names too).
_CATCH_ALL = "__all__ = [_n for _n in dir() if not _n.startswith('__')]"
for _mod in ("zxnu_config.py", "zxnu_workers.py", "zxnu_api.py"):
    _src = open(os.path.join(REPO, _mod), encoding="utf-8").read()
    check(f"{_mod} carries the catch-all __all__", _CATCH_ALL in _src)

# --------------------------------------------------------------------------
# ZXInfo API v5 tripwires (9.6.x).
#
# The v3 endpoints are being retired. The migration is easy to REGRESS
# silently, because v5 answers an unknown path with HTTP 200 and the body
# "Hello World! api-v5 catch all ..." rather than a 404 -- so a wrong path
# does not raise, does not 404, and does not look wrong in a log. It just
# returns a string where JSON was expected.
#
# Two of the traps return valid JSON and so survive even a "did it parse"
# check: v5 silently DROPS the query= search parameter and the author=/
# publisher= filters, answering with the unfiltered index. The only tell is
# that the result set is wrong, which no offline test can see. Hence source
# tripwires: they cannot prove the API still behaves, but they can stop a
# refactor from quietly reintroducing a spelling we know is dead.
# --------------------------------------------------------------------------
from zxnu_config import ZXDB_BASE_URL, ZXDB_MAGAZINES_BASE_URL  # noqa: E402

check("ZXDB base URL is v5", ZXDB_BASE_URL.rstrip("/").endswith("/v5"),
      ZXDB_BASE_URL)
# Magazines never reached v5: /v5/magazines/{name} is a catch-all and the
# documents live in a separate index, so no /entries route reaches them.
check("ZXDB magazines base URL is v4",
      ZXDB_MAGAZINES_BASE_URL.rstrip("/").endswith("/v4"),
      ZXDB_MAGAZINES_BASE_URL)

_pane_src = open(os.path.join(REPO, "zxnu_zxdb_pane.py"), encoding="utf-8").read()
_api_src2 = open(os.path.join(REPO, "zxnu_api.py"), encoding="utf-8").read()

# v3 spelled entries "games". Every one of these is a catch-all on v5.
for _dead in ('f"/games/', '"/games/', "/authors/{qname}/games",
              "/publishers/{qname}/games"):
    check(f"no dead v3 path {_dead!r} in the ZXDB pane", _dead not in _pane_src)

# The search TERM must be a path segment. As ?query= it is dropped and the
# call returns the whole index with a 200.
check("search term goes in the path, not ?query=",
      "/search/titles/" in _pane_src and 'params["query"]' not in _pane_src)
# Matched against CODE, not prose: the v3->v5 map in zxdb_fetch_json's
# docstring names the dead spellings on purpose, and a bare substring ban
# would fail on the documentation that explains why they are dead.
_api_code = chr(10).join(l for l in _api_src2.splitlines()
                        if "zxdb_fetch_json(" in l or 'f"/search' in l)
check("the publisher lookup uses the v5 search path too",
      "/search/titles/" in _api_src2
      and "mode=tit" not in _api_code and "query=" not in _api_code)

# The v5 replacements are actually present.
for _live in ("/entries/", "/entries/byauthor/", "/entries/bypublisher/",
              "/entries/morelikethis/", "/entries/byletter/", "/entries/random/"):
    check(f"v5 path {_live!r} is used", _live in _pane_src)

# ---- stale-dot fast-fail ----------------------------------------------------
# The checked-in dotN binary (the release's 'sync5' asset, and the blob the
# remote .sync5 self-update stages) must embed the banner for the version the
# app claims. release.yml gates on the same bytes, but only at tag time —
# this check front-runs it, so a ZX_NEXT_UNITE_DOTN_VERSION bump without a
# rebuilt binary fails ordinary CI instead of the release.
from zxnu_config import ZX_NEXT_UNITE_DOTN_VERSION, sync5_blob_has_banner  # noqa: E402

_syncdev = os.path.join(REPO, "nextsync", "sync", "server", "dot", "syncdev")
check("dotN binary: nextsync/sync/server/dot/syncdev is checked in",
      os.path.isfile(_syncdev), _syncdev)
_dot_blob = open(_syncdev, "rb").read() if os.path.isfile(_syncdev) else b""
check(f"dotN binary: carries the 'NextSync {ZX_NEXT_UNITE_DOTN_VERSION}' "
      "banner (rebuild the dot after a version bump)",
      sync5_blob_has_banner(_dot_blob, ZX_NEXT_UNITE_DOTN_VERSION),
      f"{len(_dot_blob)} bytes read")

# ---- itch.io build-name ordering --------------------------------------------
# cspect_version_key's extension strip used os.path.splitext, which on a DOTTED
# version took the last component for an extension: zxnextremote-1.0.7 keyed as
# zxnextremote-1.0, so every ZX Next Remote patch level tied. The update sender
# then pushed whichever install folder it listed first, and the startup check
# compared an upload name that kept its digit against a folder that had lost
# it. CSpect's underscore names never hit it. Pins for both shapes.
import tempfile  # noqa: E402
from zxnu_config import (build_version_key,                        # noqa: E402
                         cspect_version_key, cspect_version_newer,
                         find_installed_zxnextremote_version,
                         zxnextremote_name_version,
                         zxnextremote_sort_key,
                         zxnextremote_version_newer)
import zxnu_itchio as _zxi                                       # noqa: E402

check("build order: zxnextremote-1.0.7 is newer than 1.0.3",
      cspect_version_newer("zxnextremote-1.0.7", "zxnextremote-1.0.3"))
check("build order: 1.0.3 is not newer than 1.0.7",
      not cspect_version_newer("zxnextremote-1.0.3", "zxnextremote-1.0.7"))
check("build order: 1.0.10 is newer than 1.0.7 (numeric, not lexical)",
      cspect_version_newer("zxnextremote-1.0.10", "zxnextremote-1.0.7"))
check("build order: a .zip upload keys equal to its extracted folder",
      cspect_version_key("zxnextremote-1.0.7.zip")
      == cspect_version_key("zxnextremote-1.0.7"))
check("build order: an identical version is not 'newer' (no spurious update)",
      not cspect_version_newer("zxnextremote-1.0.7.zip", "zxnextremote-1.0.7"))
check("build order: CSpect underscore names unchanged (3_1_10 > 3_1_4)",
      cspect_version_newer("CSpect3_1_10_0", "CSpect3_1_4_0"))

# 9.7.19: a ZX Next Remote release was uploaded to itch.io as
# "zxnextremote-zxnextremote-1.1.8.zip" (the prefix typed twice). The old key
# tokenised the WHOLE name, so the leading text run decided the comparison
# before a digit was read: "zxnextremote-zxnextremote-" > "zxnextremote-" made
# the doubled 1.1.8 outrank 1.2.0 on BOTH sides of the update check at once -
# the newest INSTALL on disk and the newest UPLOAD on itch.io - so the check
# compared 1.1.8 with itself, said "up to date", and the derived version
# string "zxnextremote-1.1.8" (one prefix stripped) failed _parse_dot_version,
# silencing the remote self-update offer too. Digits now outrank the prefix.
check("build order: a DOUBLED prefix does not outrank a higher version",
      cspect_version_newer("zxnextremote-1.2.0",
                           "zxnextremote-zxnextremote-1.1.8"))
check("build order: the doubled older build is not 'newer' than 1.2.0",
      not cspect_version_newer("zxnextremote-zxnextremote-1.1.8",
                               "zxnextremote-1.2.0"))
check("build order: doubled-vs-doubled still compares numerically",
      cspect_version_newer("zxnextremote-zxnextremote-1.1.8",
                           "zxnextremote-zxnextremote-1.1.7"))
check("build order: the itch.io upload sort agrees with the installed sort "
      "(one key, both sides)",
      _zxi._version_sort_key("zxnextremote-1.2.0.zip")
      > _zxi._version_sort_key("zxnextremote-zxnextremote-1.1.8.zip"))
check("build version: a doubled prefix still yields a PARSEABLE version",
      zxnextremote_name_version("zxnextremote-zxnextremote-1.1.8") == "1.1.8")
check("build version: a doubled .zip upload and its folder agree",
      zxnextremote_name_version("zxnextremote-zxnextremote-1.1.8.zip")
      == zxnextremote_name_version("zxnextremote-zxnextremote-1.1.8"))
check("build version: the ordinary single-prefix name is unchanged",
      zxnextremote_name_version("zxnextremote-1.2.0") == "1.2.0")
check("build version: a name carrying no prefix is still UNKNOWN (the "
      "callers refuse rather than send a build under a made-up version)",
      zxnextremote_name_version("CSpect3_3_1_0") == ""
      and zxnextremote_name_version("randomfolder") == ""
      and zxnextremote_name_version("zxnextremote-") == "")
check("build key: version digits outrank the surrounding text",
      build_version_key("zxnextremote-1.2.0")[0] == (1, 2, 0)
      and build_version_key("zxnextremote-zxnextremote-1.1.8")[0] == (1, 1, 8))
# A spelling is not a version. The doubled and the canonical 1.1.7 are BOTH
# on disk, so whichever way the sides happen to be spelled, the same build
# must never read as an upgrade over itself - or the startup check offers
# it on every run, forever.
check("build order: two spellings of ONE version are never 'newer', "
      "either way round",
      not cspect_version_newer("zxnextremote-zxnextremote-1.1.7",
                               "zxnextremote-1.1.7")
      and not cspect_version_newer("zxnextremote-1.1.7",
                                   "zxnextremote-zxnextremote-1.1.7"))
check("build order: a same-version CSpect beta is not an upgrade either",
      not cspect_version_newer("CSpect3_2_0_beta", "CSpect3_2_0"))
# ...but a LIST must still be deterministic, canonical spelling first.
check("build key: the canonical spelling heads a same-version tie",
      build_version_key("zxnextremote-1.1.7")
      > build_version_key("zxnextremote-zxnextremote-1.1.7"))
# build_version_key harvests every digit run, so a dated copy parked in
# files/ keys as (2026, ...) and outranks 1.2.0 - and the ZXNR finder has
# no .nex filter, so such a folder would win and silence the offer.
check("ZXNR order: a name carrying no readable version never outranks "
      "one that does, in either direction",
      not zxnextremote_version_newer("2026-backup-zxnextremote-1.0.0",
                                     "zxnextremote-1.2.0")
      and zxnextremote_version_newer("zxnextremote-1.2.0",
                                     "2026-backup-zxnextremote-1.0.0"))
check("ZXNR order: the doubled 1.1.8 is still not newer than 1.2.0",
      not zxnextremote_version_newer("zxnextremote-zxnextremote-1.1.8.zip",
                                     "zxnextremote-1.2.0"))
check("ZXNR version: a name that does not reduce to three dotted "
      "integers is UNKNOWN, so the callers refuse instead of going "
      "silent - and a two-part '1.2' can never be greped inside a "
      "1.2.0 blob",
      all(zxnextremote_name_version(n) == "" for n in
          ("zxnextremote-beta", "zxnextremote-v1.2.0", "zxnextremote-1.2",
           "zxnextremote-1.2.0 (1)", "zxnextremote-1.2.0.tar.gz",
           "zxnextremote-1.0.9-partial")))
check("ZXNR order key: an unknown name sorts BELOW every known one",
      zxnextremote_sort_key("zxnextremote-0.0.1")
      > zxnextremote_sort_key("2026-backup-zxnextremote-9.9.9"))
# The whole silenced chain, in two pure functions: the doubled install
# must parse for the update offer (zxnu_remote_explorer.py:3550).
import zxnu_remote_explorer as _zxre                              # noqa: E402
check("ZXNR offer: a doubled-prefix install parses for the update offer",
      _zxre._parse_dot_version(
          zxnextremote_name_version("zxnextremote-zxnextremote-1.1.8"))
      == (1, 1, 8))
check("build order: a CSpect .zip vs its folder still tie",
      not cspect_version_newer("CSpect3_1_4_0.zip", "CSpect3_1_4_0"))
with tempfile.TemporaryDirectory() as _td:
    _files = os.path.join(_td, "downloads", "itchio", "jclauzel",
                          "zxnextremote", "files")
    for _v in ("zxnextremote-1.0.3", "zxnextremote-1.0.10",
               "zxnextremote-1.0.7"):
        os.makedirs(os.path.join(_files, _v))
    open(os.path.join(_files, "zxnextremote-1.0.10.zip"), "wb").close()
    _name, _path = find_installed_zxnextremote_version(_td)
    check("installed ZXNR: the highest dotted FOLDER wins (1.0.10), not the "
          "first listed and not the .zip", _name == "zxnextremote-1.0.10",
          str(_name))

# ---- ZX Next Remote: every installed build, the picker's list (9.7.11) ------
from zxnu_config import (ZXNEXTREMOTE_ITCH_URL,                  # noqa: E402
                         ZXNR_FLAVOR_SINCE, ZXNR_NEX_FLAVORS,
                         find_installed_zxnextremote_versions,
                         zxnextremote_flavors_due,
                         zxnextremote_nex_banner,
                         zxnextremote_package_binary,
                         zxnextremote_package_flavors)


def _mkpkg(root, name, flavors=ZXNR_NEX_FLAVORS, extra=()):
    """Build a fake extracted package folder holding one .nex per flavor."""
    d = os.path.join(root, name)
    os.makedirs(d, exist_ok=True)
    for f in flavors:
        with open(os.path.join(d, "zxnextremote-%s.nex" % f), "wb") as fh:
            fh.write(b"NEX")
    for n in extra:
        with open(os.path.join(d, n), "wb") as fh:
            fh.write(b"x")
    return d


with tempfile.TemporaryDirectory() as _td:
    _files = os.path.join(_td, "downloads", "itchio", "jclauzel",
                          "zxnextremote", "files")
    os.makedirs(_files)
    _mkpkg(_files, "zxnextremote-1.0.3")
    _mkpkg(_files, "zxnextremote-1.0.10")
    _mkpkg(_files, "zxnextremote-1.0.7", flavors=("n2n",))
    _mkpkg(_files, "zxnextremote-zxnextremote-1.0.5")
    _mkpkg(_files, "zxnextremote-1.0.5")
    # Both .nex present, so ONLY the name can keep it off the top row.
    _mkpkg(_files, "2026-backup-zxnextremote-1.9.9")
    os.makedirs(os.path.join(_files, "zxnextremote-1.0.9-partial"))
    open(os.path.join(_files, "zxnextremote-1.0.10.zip"), "wb").close()

    _rows = find_installed_zxnextremote_versions(_td)
    check("ZXNR versions: newest first, NUMERIC (1.0.10 above 1.0.7), and a "
          "DOUBLED-prefix folder sorts by its version, not its prefix (9.7.19)",
          [r[0] for r in _rows] == ["zxnextremote-1.0.10",
                                    "zxnextremote-1.0.7",
                                    "zxnextremote-1.0.5",
                                    "zxnextremote-zxnextremote-1.0.5",
                                    "zxnextremote-1.0.3",
                                    "2026-backup-zxnextremote-1.9.9"],
          str([r[0] for r in _rows]))
    check("ZXNR versions: the .zip and the .nex-less folder are not listed",
          all("zip" not in r[0] and "partial" not in r[0] for r in _rows))
    check("ZXNR versions: row carries the bare version string, a doubled "
          "prefix fully stripped (9.7.19)",
          [r[2] for r in _rows] == ["1.0.10", "1.0.7", "1.0.5", "1.0.5",
                                    "1.0.3", ""],
          str([r[2] for r in _rows]))
    check("ZXNR versions: row carries the flavors it holds (every one of "
          "ZXNR_NEX_FLAVORS for a full package - three since 9.7.49)",
          _rows[0][3] == ZXNR_NEX_FLAVORS and _rows[1][3] == ("n2n",),
          str([r[3] for r in _rows]))
    check("ZXNR versions: the singular finder is NOT narrowed by the plural "
          "one (it still answers on a .nex-less tree), and agrees with it "
          "on the winner - 'is not None' passed under the broken key too",
          find_installed_zxnextremote_version(_td)[0]
          == "zxnextremote-1.0.10",
          str(find_installed_zxnextremote_version(_td)[0]))

    _both = os.path.join(_files, "zxnextremote-1.0.10")
    check("ZXNR flavors: every build, in ZXNR_NEX_FLAVORS order",
          zxnextremote_package_flavors(_both) == ZXNR_NEX_FLAVORS
          and ZXNR_NEX_FLAVORS == ("httpbridge", "n2n", "zxnt"))
    _two = _mkpkg(_files, "zxnextremote-1.5.9", flavors=("n2n", "httpbridge"))
    check("ZXNR flavors: a two-flavor (pre-1.6.0) package answers the two, "
          "still in ZXNR_NEX_FLAVORS order",
          zxnextremote_package_flavors(_two) == ("httpbridge", "n2n"),
          str(zxnextremote_package_flavors(_two)))
    check("ZXNR flavors: a folder with no .nex is not a package",
          zxnextremote_package_flavors(
              os.path.join(_files, "zxnextremote-1.0.9-partial")) == ())
    check("ZXNR flavors: an absent folder is not a package (OSError "
          "swallowed)",
          zxnextremote_package_flavors(os.path.join(_td, "nope")) == ())

    # zxnu_workers.py:2339-2341 greps this string as a bare substring of
    # the .nex, and b"zxnextremote-1.0.5" is not in one while b"1.0.5" is.
    check("ZXNR binary: a doubled folder name still yields the BARE "
          "version",
          zxnextremote_package_binary(
              os.path.join(_files, "zxnextremote-zxnextremote-1.0.5"),
              "n2n")[1] == "1.0.5")

    _case = _mkpkg(_td, "zxnextremote-9.9.9", flavors=())
    with open(os.path.join(_case, "ZXNEXTREMOTE-N2N.NEX"), "wb") as _fh:
        _fh.write(b"NEX")
    check("ZXNR flavors: the name compare is case-insensitive (FAT)",
          zxnextremote_package_flavors(_case) == ("n2n",),
          str(zxnextremote_package_flavors(_case)))

    # 9.7.49: the third flavor's two pure helpers. Which flavors a package
    # of a given version must hold (zxnt only from 1.6.0; an unparseable
    # version is due every flavor - unknown is never "old"), and the title
    # banner each .nex embeds (ZXNextTransfer for the zxnt build, by its
    # canonical NAME, case-blind, path or bare; ZXNextRemote for anything
    # else, a .bak or a hand-renamed file included).
    check("ZXNR since: zxnt first shipped in 1.6.0, the other two long before",
          ZXNR_FLAVOR_SINCE == {"httpbridge": (0, 8, 0), "n2n": (0, 8, 0),
                                "zxnt": (1, 6, 0)}, str(ZXNR_FLAVOR_SINCE))
    check("ZXNR due: a 1.5.x package is due two flavors, 1.6.0+ all three, "
          "an unreadable version all three",
          zxnextremote_flavors_due("1.5.9") == ("httpbridge", "n2n")
          and zxnextremote_flavors_due("1.6.0") == ("httpbridge", "n2n", "zxnt")
          and zxnextremote_flavors_due("2.0.0") == ("httpbridge", "n2n", "zxnt")
          and zxnextremote_flavors_due("") == ("httpbridge", "n2n", "zxnt")
          and zxnextremote_flavors_due("beta") == ("httpbridge", "n2n", "zxnt")
          and zxnextremote_flavors_due(None) == ("httpbridge", "n2n", "zxnt"),
          str([zxnextremote_flavors_due(v)
               for v in ("1.5.9", "1.6.0", "2.0.0", "", "beta", None)]))
    check("ZXNR banner: ZXNextTransfer for zxnextremote-zxnt.nex (any case, "
          "any path), ZXNextRemote for every other name",
          zxnextremote_nex_banner("zxnextremote-zxnt.nex") == "ZXNextTransfer"
          and zxnextremote_nex_banner("ZXNEXTREMOTE-ZXNT.NEX") == "ZXNextTransfer"
          and zxnextremote_nex_banner("C:\\pkg\\zxnextremote-zxnt.nex") == "ZXNextTransfer"
          and zxnextremote_nex_banner("/pkg/zxnextremote-zxnt.nex") == "ZXNextTransfer"
          and zxnextremote_nex_banner("zxnextremote-n2n.nex") == "ZXNextRemote"
          and zxnextremote_nex_banner("zxnextremote-httpbridge.nex") == "ZXNextRemote"
          and zxnextremote_nex_banner("zxnextremote-zxnt.nex.bak") == "ZXNextRemote"
          and zxnextremote_nex_banner("mybuild.nex") == "ZXNextRemote"
          and zxnextremote_nex_banner("") == "ZXNextRemote",
          str([zxnextremote_nex_banner(n) for n in
               ("zxnextremote-zxnt.nex", "zxnextremote-zxnt.nex.bak", "")]))

    _p, _v, _r = zxnextremote_package_binary(_both, "n2n")
    check("ZXNR binary: resolves the flavor's .nex and the folder's version",
          _p and os.path.basename(_p) == "zxnextremote-n2n.nex"
          and _v == "1.0.10" and _r == "", "%s %s %s" % (_p, _v, _r))
    _p, _v, _r = zxnextremote_package_binary(
        os.path.join(_files, "zxnextremote-1.0.7"), "httpbridge")
    check("ZXNR binary: a missing flavor is refused, and says which",
          _p is None and "has no zxnextremote-httpbridge.nex" in _r, _r)
    _p, _v, _r = zxnextremote_package_binary(_mkpkg(_td, "mybuild"), "n2n")
    check("ZXNR binary: an unversioned folder name is refused (the staged "
          "blob check needs the version)",
          _p is None and "does not carry a zxnextremote-<version> name" in _r,
          _r)

check("ZXNR entry: the canonical itch.io item matches",
      _zxi.is_zxnextremote_entry({"url": ZXNEXTREMOTE_ITCH_URL}))
check("ZXNR entry: a trailing slash and plain http still match",
      _zxi.is_zxnextremote_entry(
          {"url": ZXNEXTREMOTE_ITCH_URL.rstrip("/") + "/"})
      and _zxi.is_zxnextremote_entry(
          {"url": ZXNEXTREMOTE_ITCH_URL.replace("https://", "http://")}))
check("ZXNR entry: another author's fork does NOT match (the hole a "
      "substring test would reopen)",
      not _zxi.is_zxnextremote_entry(
          {"url": "https://someone.itch.io/zxnextremote"}))
check("ZXNR entry: a different slug by the same author does not match",
      not _zxi.is_zxnextremote_entry(
          {"url": "https://jclauzel.itch.io/zxnextremote-tools"}))
check("ZXNR entry: a title alone is not enough, and no entry is False",
      not _zxi.is_zxnextremote_entry({"title": "ZX Next Remote"})
      and not _zxi.is_zxnextremote_entry({})
      and not _zxi.is_zxnextremote_entry(None))


# ---- GetIt: the ONE download rule (9.7.58) ---------------------------------
# getit_download_entry is what the GetIt tab's "Send using NextSync" runs and
# what the MCP server's catalog_download runs, so an agent gets the very file
# the button would have fetched, in a folder named by the same rule.
import zxnu_api as _za  # noqa: E402

check("GetIt folder: the title minus what no file system takes",
      _za.getit_safe_folder_name('Knight: Lore/Next?', "570b3c") == "Knight LoreNext")
check("GetIt folder: every forbidden character goes",
      _za.getit_safe_folder_name('a<b>c:d"e/f\\g|h?i*j', "x") == "abcdefghij")
check("GetIt folder: nothing left, or no title, falls back to the id",
      _za.getit_safe_folder_name("***", "570b3c") == "570b3c"
      and _za.getit_safe_folder_name("", "570b3c") == "570b3c"
      and _za.getit_safe_folder_name(None, "570b3c") == "570b3c")

_real_cd_fetch = _za._http_fetch_with_cd_retry
_cd_calls = []
_cd_answer = {"cd": "", "data": b""}


def _fake_cd_fetch(url, headers=None, timeout=60, **_kw):
    _cd_calls.append((url, dict(headers or {}), timeout))
    return _cd_answer["cd"], _cd_answer["data"]


_za._http_fetch_with_cd_retry = _fake_cd_fetch
try:
    with tempfile.TemporaryDirectory() as _getit_tmp:
        _cd_answer.update(cd='attachment; filename="KnightLoreNextr1.zip"', data=b"PK-bytes")
        _p = _za.getit_download_entry("570b3c", _getit_tmp, "fallback.bin")
        check("GetIt download: asks the entry's own URL, as the tab does",
              _cd_calls[-1][0] == "https://zxnext.uk/nx/570b3c/"
              and "User-Agent" in _cd_calls[-1][1], str(_cd_calls[-1]))
        check("GetIt download: named by the server's Content-Disposition",
              os.path.basename(_p) == "KnightLoreNextr1.zip"
              and os.path.dirname(_p) == _getit_tmp, _p)
        with open(_p, "rb") as _fh:
            check("GetIt download: the bytes are written", _fh.read() == b"PK-bytes")
        _cd_answer.update(cd="", data=b"1")
        check("GetIt download: no header -> the entry's LINK name",
              os.path.basename(_za.getit_download_entry("570b3c", _getit_tmp, "game.tap"))
              == "game.tap")
        check("GetIt download: neither -> <id>.bin",
              os.path.basename(_za.getit_download_entry("570b3c", _getit_tmp)) == "570b3c.bin")
        # What the server says must never choose the folder.
        for _evil in ('attachment; filename="../../evil.exe"',
                      'attachment; filename="C:\\\\Windows\\\\evil.exe"',
                      "attachment; filename='/etc/evil.exe'"):
            _cd_answer.update(cd=_evil, data=b"x")
            _p = _za.getit_download_entry("570b3c", _getit_tmp, "")
            check(f"GetIt download: a path in the header stays in the folder ({_evil[22:34]}...)",
                  os.path.dirname(_p) == _getit_tmp and os.path.basename(_p) == "evil.exe", _p)
        _cd_answer.update(cd="", data=b"x")
        _p = _za.getit_download_entry("570b3c", _getit_tmp, "sub/dir/name.nex")
        check("GetIt download: the same for a LINK that carries a path",
              os.path.dirname(_p) == _getit_tmp and os.path.basename(_p) == "name.nex", _p)
finally:
    _za._http_fetch_with_cd_retry = _real_cd_fetch

with open(os.path.join(REPO, "zxnu_getit_pane.py"), encoding="utf-8") as _fh:
    _pane_src = _fh.read()
check("the GetIt tab's Send goes through that one rule (no second copy)",
      "return getit_download_entry(eid, folder, fname)" in _pane_src
      and "getit_safe_folder_name(title or default_name, eid)" in _pane_src)


print()
if FAIL:
    print(f"RESULT: {len(FAIL)} FAILURE(S)")
    sys.exit(1)
print("RESULT: ALL API PARSER CHECKS PASSED")
