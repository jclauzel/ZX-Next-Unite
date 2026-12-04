"""zxnu_browse.py - the catalogue service behind the HTTP bridge's /u/ routes.

ZX Next Remote's "Unite!" browser asks this PC for what the Unite! tab lists:
Latest, Random and Search over GetIt, ZXDB and zxArt (itch.io is not in this
stage). This module is that list with no widget, no tab and no application
object: the fetchers and parsers of zxnu_api, the tab's merge rule, a small
store of results, and the two shapes a page of a result travels in (JSON, and
the compact records the Next reads). The layouts are documented in
nextsync/sync/server/HTTP_BRIDGE.md.

    service = BrowseService()
    snap = service.query("search", "santa")          # {'t', 'state', 'entries', ...}
    body = service.page_bytes(snap, page=1, n=12)    # 16 + 12 * 96 bytes at most
    while snap["state"] == "pending":
        snap = service.query("search", "santa", t=snap["t"])
    service.prefetch(snap["t"], page=1)              # the pictures, meanwhile
    got = service.sheet(snap["t"], page=1)           # {'state', 'body', ...}

A source that fails is flagged failed, never shown as an empty answer. The
service starts no thread until it is asked something, logs nothing and holds
every result in memory only.

The pictures of a page (its "sheet") are fetched and converted in the
background, a few at a time, by zxnu_nextpic: one palette for the page and a
thumbnail for each entry. A picture that is missing or does not come is
flagged in the sheet and never holds up the others.

What is NOT here yet (the plan's later stages): one picture at its full size
(/u/pic), the detail record, downloads, itch.io, and zxArt's author names
(the list carries ids; resolving them costs about 1.3 s, so they stay empty).
"""
import collections
import random
import threading
import time
import unicodedata
import urllib.parse

import zxnu_api as api
import zxnu_config as cfg
import zxnu_nextpic as nextpic

SERVICE_NAME = "unite-browser"
PROTOCOL = 1

#: The sources in the tab's default order ("GetIt first"), and their numbers
#: in a compact record. 3 is kept for itch.io.
SOURCE_CODES = {"getit": 0, "zxdb": 1, "zxart": 2, "itchio": 3}
SOURCE_ORDER = ("getit", "zxdb", "zxart", "itchio")
MODES = ("latest", "random", "search")
MAX_QUERY_CHARS = 64

# ---- the compact list (see HTTP_BRIDGE.md) ---------------------------------
LIST_MAGIC = b"UL"
LIST_VERSION = 1
LIST_HEADER_LEN = 16
RECORD_LEN = 96
TITLE_LEN, AUTHOR_LEN, CATEGORY_LEN, SIZE_LEN = 48, 24, 10, 8
MAX_PAGE_ENTRIES = 12
FLAG_PICTURE = 0x01           # the entry has a picture
FLAG_DOWNLOAD = 0x02          # a download is offered
FLAG_FAVOURITE = 0x04         # kept for later, always 0
FLAG_PICTURE_UNKNOWN = 0x08   # one more request tells whether there is one
NO_RATING = 255

# ---- the sheet of a page: its pictures (zxnu_nextpic has the layout) -------
SHEET_PW, SHEET_PH = 64, 48   # the thumbnail the Next's 4 x 3 grid shows
PICTURE_REQUEST_TIMEOUT = 8   # seconds each request of a picture may take


class BrowseError(Exception):
    """A question the service refuses. `http_status` is what a route answers:
    400 (a bad mode, a search too short) or 410 (a result that is gone)."""

    def __init__(self, http_status, message):
        super().__init__(message)
        self.http_status = int(http_status)


# ---------------------------------------------------------------------------
# Text for the Next
# ---------------------------------------------------------------------------

# Code points, so this file stays ASCII: single quotes and primes, double
# quotes and guillemets, hyphens and dashes and the minus sign, the fraction
# slash (what NFKD makes of a one-half sign).
_FOLD = {}
for _to, _points in (
        ("'", (0x2018, 0x2019, 0x201A, 0x201B, 0x2032)),
        ('"', (0x201C, 0x201D, 0x201E, 0x201F, 0x2033, 0x00AB, 0x00BB)),
        ("-", (0x2010, 0x2011, 0x2012, 0x2013, 0x2014, 0x2015, 0x2212)),
        ("/", (0x2044,))):
    for _point in _points:
        _FOLD[chr(_point)] = _to
COPYRIGHT = chr(0x00A9)       # the ZX ROM font draws it as character 127


def fold_text(text, capacity=None):
    """`text` in the characters the Next's ROM font has (32..126, and 127 for
    the copyright sign): compatibility-decomposed, combining marks dropped,
    typographic quotes and dashes as their ASCII twins, every other character
    as '?', runs of white space as one space, no space at either end. Cut to
    `capacity` characters when given - no ellipsis, no space left at the cut.
    """
    out = []
    for ch in unicodedata.normalize("NFKD", "" if text is None else str(text)):
        if unicodedata.combining(ch):
            continue
        if ch == COPYRIGHT:
            out.append("\x7f")
        elif ch.isspace():
            out.append(" ")
        else:
            ch = _FOLD.get(ch, ch)
            out.append(ch if 32 <= ord(ch) <= 126 else "?")
    folded = " ".join("".join(out).split())
    if capacity is not None:
        folded = folded[:max(0, int(capacity))].rstrip()
    return folded


def _field(text, length):
    """`text` folded into a field of `length` bytes that always ends with a
    NUL: at most length - 1 characters, the rest NUL bytes."""
    raw = fold_text(text, length - 1).encode("latin-1", "replace")
    return raw + bytes(length - len(raw))


def _field_words(text, length):
    """_field for a short label the Next shows whole (the category): a text
    too long for the field is cut after its last whole word that fits, so
    'Arcade Game' in ten bytes is 'Arcade', not 'Arcade Ga'. A first word
    too long by itself is cut like any field."""
    folded = fold_text(text)
    if len(folded) > length - 1:
        whole = folded[:length].rpartition(" ")[0].rstrip(" :,;-/")
        folded = whole or folded
    return _field(folded, length)


# ---------------------------------------------------------------------------
# One entry, the same keys for every source
# ---------------------------------------------------------------------------

def _year(value):
    try:
        year = int(str(value).strip()[:4] or 0)
    except ValueError:
        return 0
    return year if 0 < year <= 0xFFFF else 0


def _rating(value):
    """Tenths of a star on a 0..5 scale (0..50), or None."""
    if value in (None, "", 0, "0"):
        return None
    try:
        return max(0, min(50, int(round(float(value) * 10))))
    except (TypeError, ValueError):
        return None


def clean_entry(source, entry):
    """What a result keeps of a source's entry: every key present, every type
    as the layouts want it. `has_picture` is True, False, or None when one
    more request must be made to know."""
    has = entry.get("has_picture")
    rating = entry.get("rating")
    return {
        "source": source,
        "id": str(entry.get("id") or ""),
        "title": str(entry.get("title") or ""),
        "author": str(entry.get("author") or ""),
        "category": str(entry.get("category") or ""),
        "size": str(entry.get("size") or ""),
        "year": _year(entry.get("year")),
        "rating": None if rating is None else max(0, min(50, int(rating))),
        "picture_url": entry.get("picture_url") or None,
        "has_picture": None if has is None else bool(has),
    }


def download_offered(source):
    """Whether the app's own tab offers a download for this source. Read from
    zxnu_config each time it is asked: the value is the app's to change."""
    if source == "getit":
        return True
    if source == "zxdb":
        return bool(cfg.ZX_NEXT_UNITE_ZXDB_ENABLE_DOWNLOAD_BUTTONS)
    if source == "zxart":
        return bool(cfg.ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS)
    return False


# ---------------------------------------------------------------------------
# The real sources. The tab's own requests are closures inside its pane
# builders, so each is written again here and names where it comes from.
# ---------------------------------------------------------------------------

class GetItSource:
    """zxnext.uk (zxnu_getit_pane.py: getit_run_search, getit_on_random)."""

    @staticmethod
    def _list(query="", offset=0):
        path = "/f?s=" + (urllib.parse.quote(query.lower()) if query else "")
        if offset > 0:
            path += f"&o={offset}"
        entries, total, _page, _pages = api.getit_parse_file_list(
            api.getit_fetch(path))
        return entries, total

    @staticmethod
    def _plain(e):
        # The picture's address follows from the id. Whether a picture is
        # there is learnt by fetching it: like the tab, say yes until then.
        return {"id": e.get("id"), "title": e.get("title"),
                "author": e.get("author"), "category": e.get("category"),
                "size": e.get("size"),
                "picture_url": f"{cfg.GETIT_BASE_URL}/nx/{e.get('id')}/i/",
                "has_picture": True}

    def latest(self):
        return [self._plain(e) for e in self._list()[0]]

    def search(self, query):
        return [self._plain(e) for e in self._list(query)[0]]

    def random(self):
        first, total = self._list()
        size = cfg.GETIT_PAGE_SIZE
        pages = max(1, (total + size - 1) // size) if total else 1
        page = random.randint(1, pages)
        entries = (self._list(offset=(page - 1) * size)[0] if page > 1
                   else list(first))
        random.shuffle(entries)
        return [self._plain(e) for e in entries]


class ZxdbSource:
    """api.zxinfo.dk (zxnu_zxdb_pane.py: zxdb_run_search in "games" mode,
    zxdb_run_random, zxdb_run_latest)."""

    #: The browse request with a slash before the query. The pane asks
    #: "/search?..." and, on 2026-12-04, the API answered that with its
    #: catch-all text (HTTP 200, not JSON); "/search/?..." answers the list.
    LATEST_PATH = "/search/?"

    @staticmethod
    def _params(sort):
        return urllib.parse.urlencode({
            "size": str(cfg.ZXDB_PAGE_SIZE), "offset": "0", "mode": "compact",
            "sort": sort, "contenttype": "SOFTWARE"})

    @staticmethod
    def _plain(e):
        # The picture is one more request per entry (GET /entries/<id>).
        return {"id": e.get("id"), "title": e.get("title"),
                "author": e.get("author"), "category": e.get("genre"),
                "year": e.get("year"), "picture_url": None,
                "has_picture": None}

    def _ask(self, path):
        return [self._plain(e)
                for e in api.zxdb_parse_search(api.zxdb_fetch_json(path))[0]]

    def latest(self):
        return self._ask(self.LATEST_PATH + self._params("date_desc"))

    def search(self, query):
        return self._ask(f"/search/titles/{urllib.parse.quote(query)}?"
                         + self._params("rel_desc"))

    def random(self):
        return self._ask(f"/entries/random/{cfg.ZXDB_PAGE_SIZE}")


class ZxartSource:
    """zxart.ee (zxnu_zxart_pane.py: zxart_run_search in "prods" mode,
    zxart_on_random, _zxart_has_image)."""

    @staticmethod
    def _page(offset=0):
        path = (f"/export:zxProd/language:{cfg._zxart_lang()}/start:{offset}"
                f"/limit:{cfg.ZXART_PAGE_SIZE}/order:date,desc")
        return api.zxart_parse_prod_list(api.zxart_fetch_json(path))

    @staticmethod
    def _plain(e):
        src = e.get("_source") or {}
        urls = [u for u in (src.get("imagesUrls") or []) if u]
        # Names only when the list itself has them (it usually has ids).
        names = [str(n) for key in ("groups", "authors")
                 for n in (src.get(key) or []) if isinstance(n, str) and n]
        return {"id": e.get("id"), "title": e.get("title"),
                "author": ", ".join(names), "category": e.get("genre"),
                "year": e.get("year"), "rating": _rating(src.get("votes")),
                "picture_url": urls[0] if urls else None,
                "has_picture": bool(urls)}

    def latest(self):
        return [self._plain(e) for e in self._page()[0]]

    def search(self, query):
        return [self._plain(e) for e in api.zxart_client_search(query)[0]]

    def random(self):
        _first, total = self._page()
        size = cfg.ZXART_PAGE_SIZE
        pages = max(1, (max(1, int(total or 1)) + size - 1) // size)
        entries = self._page((random.randint(1, pages) - 1) * size)[0]
        random.shuffle(entries)
        return [self._plain(e) for e in entries]


def default_sources():
    return {"getit": GetItSource(), "zxdb": ZxdbSource(),
            "zxart": ZxartSource()}


def fetch_picture(entry, timeout=PICTURE_REQUEST_TIMEOUT):
    """The bytes of an entry's main picture as its source serves it, or None
    when the source lists none. The requests are the ones the tabs' own
    thumbnails make (zxnu_getit_pane.py, _zxdb_thumb_fetch in
    zxnu_zxdb_pane.py, zxnu_zxart_pane.py). A ZXDB entry does not carry its
    picture's address: one more request (GET /entries/<id>) tells it, and
    whether there is one at all. Raises what the request raises."""
    source, url = entry.get("source"), entry.get("picture_url")
    if source == "zxdb" and not url:
        detail = api.zxdb_parse_game_detail(api.zxdb_fetch_json(
            f"/entries/{urllib.parse.quote(str(entry.get('id') or ''))}",
            timeout=timeout))
        shots = detail.get("screenshots") or []
        if not shots and detail.get("screenshot_url"):
            shots = [{"url": detail["screenshot_url"]}]
        urls = [s["url"] for s in shots if isinstance(s, dict) and s.get("url")]
        url = urls[0] if urls else None
    if not url:
        return None
    if source == "getit":       # the tab sends no User-Agent of its own here
        return api._http_fetch_bytes_with_retry(url, timeout=timeout)
    if source == "zxdb":
        return api._http_fetch_bytes_with_retry(
            url, headers={"User-Agent": cfg.ZXDB_USER_AGENT}, timeout=timeout)
    return api._http_fetch_bytes_with_retry(
        api.zxart_safe_url(url),
        headers={"User-Agent": cfg.ZXART_USER_AGENT}, timeout=timeout)


# ---------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------

class _Result:
    """One Latest, Random or Search: what each source said so far."""

    def __init__(self, token, mode, query, names, now):
        self.token = token
        self.mode = mode
        self.query = query
        self.key = (mode, query.lower())
        self.created = now
        self.last_used = now
        self.state = {name: "pending" for name in names}
        self.errors = {}
        self.told = set()          # sources whose failure was handed out
        self.arrived = {}          # name -> entries not numbered yet
        self.entries = []          # numbered: the index is the place here
        self.first_ok = None       # when the first source answered
        self.sheets = {}           # (page, n, pw, ph) -> _Sheet

    @property
    def complete(self):
        return "pending" not in self.state.values()


class _Picture:
    """One entry's thumbnail at one size. `state` goes from 'queued' to
    'fetching' to 'ok' (rgb holds it) or 'none' (why says why not)."""

    __slots__ = ("result", "entry", "pw", "ph", "state", "rgb", "why",
                 "started")

    def __init__(self, result, entry, pw, ph):
        self.result, self.entry, self.pw, self.ph = result, entry, pw, ph
        self.state, self.rgb, self.why, self.started = "queued", None, "", 0.0

    @property
    def settled(self):
        return self.state in ("ok", "none")


class _Sheet:
    """The pictures of one page of a result at one size: one _Picture a
    cell, then `made` (zxnu_nextpic.make_sheet's) once all are settled."""

    def __init__(self, pw, ph, pictures, now):
        self.pw, self.ph, self.pictures = pw, ph, pictures
        self.made = None
        self.error = ""            # why it could not be made
        self.last_used = now


class BrowseService:
    """Latest, Random and Search over the catalogues, for the bridge's /u/
    routes. `sources` maps a name of SOURCE_CODES to an object with
    latest(), random() and search(q), or to a callable taking (mode, q);
    each returns a list of dicts (see clean_entry). The default is the real
    GetIt, ZXDB and zxArt. `pictures` is a callable taking an entry and
    returning the bytes of its picture file, or None when it has none; the
    default is fetch_picture."""

    MAX_RESULTS = 8            # results held; the least recently used goes
    RESULT_TTL = 600.0         # seconds a result outlives its last use
    JOIN_WINDOW = 60.0         # a same question this young is not asked again
    HOLD_FIRST = 6.0           # query() waits this long for a first answer
    HOLD_AFTER = 2.0           # and this long once a source has answered
    SOURCE_TIMEOUT = 30.0      # a source this late has failed
    PICTURE_WORKERS = 4        # pictures fetched at the same time
    PICTURE_TIMEOUT = 10.0     # a picture this late is flagged as missing
    MAX_SHEETS = 12            # sheets held for one result; the least used goes

    def __init__(self, sources=None, clock=time.monotonic, first_token=None,
                 pictures=None):
        sources = default_sources() if sources is None else dict(sources)
        unknown = sorted(set(sources) - set(SOURCE_CODES))
        if unknown:
            raise ValueError("unknown source(s): " + ", ".join(unknown))
        self._sources = {n: sources[n] for n in SOURCE_ORDER if n in sources}
        self._clock = clock
        self._cond = threading.Condition()
        self._results = {}         # token -> _Result
        self._token = (int(first_token) - 1 if first_token
                       else random.randrange(0xFFFF))
        self._pictures = pictures
        self._queue = collections.deque()      # _Picture waiting for a worker
        self._fetching = []                    # _Picture being fetched

    # ---- identity -----------------------------------------------------
    @property
    def version(self):
        return str(cfg.ZX_NEXT_UNITE_VERSION)

    def hello(self):
        return {"service": SERVICE_NAME, "protocol": PROTOCOL,
                "version": self.version}

    # ---- the store ----------------------------------------------------
    def _new_token(self):
        for _ in range(0xFFFF):
            self._token = self._token % 0xFFFF + 1          # 1..65535
            if self._token not in self._results:
                return self._token
        raise BrowseError(503, "no result token is free")

    def _forget_old(self, now):
        for token in [t for t, r in self._results.items()
                      if now - r.last_used > self.RESULT_TTL]:
            del self._results[token]

    def _start(self, mode, query, now):
        while len(self._results) >= self.MAX_RESULTS:
            oldest = min(self._results.values(), key=lambda r: r.last_used)
            del self._results[oldest.token]
        result = _Result(self._new_token(), mode, query, self._sources, now)
        self._results[result.token] = result
        for name, source in self._sources.items():
            threading.Thread(
                target=self._work, args=(result, name, source, mode, query),
                daemon=True, name=f"zxnu-browse-{name}").start()
        return result

    def _work(self, result, name, source, mode, query):
        entries, error = None, ""
        try:
            if hasattr(source, mode):
                fn = getattr(source, mode)
                raw = fn(query) if mode == "search" else fn()
            else:
                raw = source(mode, query)
            entries = [clean_entry(name, e) for e in (raw or [])
                       if isinstance(e, dict)]
        except Exception as exc:        # noqa: BLE001 - a failed question is
            error = f"{type(exc).__name__}: {exc}"   # never read as an answer
        with self._cond:
            if result.state.get(name) != "pending":
                return                  # too late: it was given up on
            if entries is None:
                result.state[name] = "failed"
                result.errors[name] = error
            else:
                result.state[name] = "ok"
                result.arrived[name] = entries
                if result.first_ok is None:
                    result.first_ok = self._clock()
            self._cond.notify_all()

    def _give_up_on_late(self, result, now):
        if now - result.created < self.SOURCE_TIMEOUT:
            return
        for name, state in result.state.items():
            if state == "pending":
                result.state[name] = "failed"
                result.errors[name] = (
                    f"no answer after {self.SOURCE_TIMEOUT:g} s")

    @staticmethod
    def _number(result):
        """Give an index to everything that arrived since the last answer:
        the sources in the tab's order, then, among THESE entries only, the
        ones known to have no picture last. An index, once given out, is
        never given to another entry."""
        fresh = []
        for name in SOURCE_ORDER:
            fresh.extend(result.arrived.pop(name, ()))
        result.entries.extend(
            [e for e in fresh if e["has_picture"] is not False]
            + [e for e in fresh if e["has_picture"] is False])

    def _snapshot(self, result):
        self._number(result)
        fresh = {n: result.errors[n] for n in result.errors
                 if n not in result.told}
        result.told.update(fresh)
        return {"t": result.token, "mode": result.mode, "q": result.query,
                "state": "complete" if result.complete else "pending",
                "sources": dict(result.state), "errors": dict(result.errors),
                "new_errors": fresh, "entries": list(result.entries)}

    # ---- the one question ---------------------------------------------
    def query(self, mode, q="", t=None, hold=None):
        """Start a result, or read one again by its token `t`.

        Returns a snapshot: {'t', 'mode', 'q', 'state' ('complete' or
        'pending'), 'sources' {name: 'ok' | 'failed' | 'pending'}, 'errors'
        {name: text}, 'new_errors' (the failures not handed out before),
        'entries' [...]}. A pending snapshot holds what has arrived; ask
        again with its `t`. Entries keep their place from one snapshot of a
        result to the next.

        The call waits for the sources: HOLD_FIRST seconds at most while
        none has answered, HOLD_AFTER seconds at most from the first answer
        (or from the call, when one had answered before it). `hold` lowers
        both limits; 0 never waits. Raises BrowseError (400, 410)."""
        mode = (mode or "").strip().lower()
        query = " ".join(str(q or "").split())
        if t is None or mode:
            if mode not in MODES:
                raise BrowseError(400, f"bad mode '{mode}' (want latest, "
                                       "random or search)")
        with self._cond:
            started = self._clock()
            self._forget_old(started)
            if t is not None:
                result = self._results.get(t) if isinstance(t, int) else None
                if result is None:
                    raise BrowseError(410, "result expired")
            else:
                if mode != "search":
                    query = ""
                elif len(query) < cfg.SEARCH_MIN_CHARS:
                    raise BrowseError(400, "a search needs "
                                      f"{cfg.SEARCH_MIN_CHARS} characters at least")
                elif len(query) > MAX_QUERY_CHARS:
                    raise BrowseError(400, "a search takes "
                                      f"{MAX_QUERY_CHARS} characters at most")
                result = None if mode == "random" else self._joinable(
                    (mode, query.lower()), started)
                if result is None:
                    result = self._start(mode, query, started)
            result.last_used = started
            first = self.HOLD_FIRST if hold is None else min(
                self.HOLD_FIRST, max(0.0, float(hold)))
            after = self.HOLD_AFTER if hold is None else min(
                self.HOLD_AFTER, max(0.0, float(hold)))
            while True:
                now = self._clock()
                self._give_up_on_late(result, now)
                if result.complete:
                    break
                limit = started + first
                if result.first_ok is not None:
                    limit = min(limit, max(started, result.first_ok) + after)
                if now >= limit:
                    break
                wake = min(limit, result.created + self.SOURCE_TIMEOUT)
                self._cond.wait(max(0.01, min(0.5, wake - now)))
            result.last_used = self._clock()
            return self._snapshot(result)

    def _joinable(self, key, now):
        """A result of the same question made less than JOIN_WINDOW ago. One
        that ended with a failed source is not joined: asking again is how a
        user retries."""
        best = None
        for result in self._results.values():
            if result.key != key or now - result.created >= self.JOIN_WINDOW:
                continue
            if "failed" in result.state.values():
                continue
            if best is None or result.created > best.created:
                best = result
        return best

    # ---- a page of a snapshot, in its two shapes ----------------------
    @staticmethod
    def _slice(snap, page, n):
        page, n = int(page), int(n)
        if not 1 <= n <= MAX_PAGE_ENTRIES:
            raise BrowseError(400, f"bad n (want 1..{MAX_PAGE_ENTRIES})")
        if page < 1:
            raise BrowseError(400, "bad page (want 1 or more)")
        total = len(snap["entries"])
        pages = max(1, (total + n - 1) // n)
        first = (page - 1) * n
        return first, snap["entries"][first:first + n], pages, total

    def page_json(self, snap, page=1, n=MAX_PAGE_ENTRIES):
        """The page as the dict the route sends with &json=1. Text is the
        source's own, not folded."""
        first, rows, pages, total = self._slice(snap, page, n)
        return {
            "ok": True, "state": snap["state"], "t": snap["t"],
            "page": int(page), "pages": pages, "total": total,
            "sources": dict(snap["sources"]),
            "entries": [{
                "i": first + k, "source": e["source"], "id": e["id"],
                "title": e["title"], "author": e["author"],
                "category": e["category"], "size": e["size"],
                "year": e["year"], "rating": e["rating"],
                "picture": e["has_picture"],
                "download": download_offered(e["source"]),
            } for k, e in enumerate(rows)]}

    def page_bytes(self, snap, page=1, n=MAX_PAGE_ENTRIES):
        """The page as the compact body: a 16-byte header, then one 96-byte
        record per entry."""
        _first, rows, pages, total = self._slice(snap, page, n)

        def bits(state):
            return sum(1 << SOURCE_CODES[name]
                       for name, s in snap["sources"].items() if s == state)

        out = bytearray(LIST_MAGIC)
        out += bytes((LIST_VERSION, 0 if snap["state"] == "complete" else 1,
                      len(rows), min(int(page), 255), min(pages, 255),
                      bits("failed")))
        out += min(total, 0xFFFF).to_bytes(2, "little")
        out += int(snap["t"]).to_bytes(2, "little")
        out += bytes((bits("pending"), RECORD_LEN, 0, 0))
        for e in rows:
            flags = ((FLAG_PICTURE if e["has_picture"] else 0)
                     | (FLAG_DOWNLOAD if download_offered(e["source"]) else 0)
                     | (FLAG_PICTURE_UNKNOWN if e["has_picture"] is None else 0))
            out += bytes((flags, SOURCE_CODES[e["source"]],
                          NO_RATING if e["rating"] is None else e["rating"], 0))
            out += _field(e["title"], TITLE_LEN)
            out += _field(e["author"], AUTHOR_LEN)
            out += _field_words(e["category"], CATEGORY_LEN)
            out += _field(e["size"], SIZE_LEN)
            out += e["year"].to_bytes(2, "little")
        return bytes(out)

    # ---- the sheet of a page: its pictures ----------------------------
    @staticmethod
    def _sheet_args(page, n, pw, ph, first=0):
        try:
            page, n, pw, ph, first = (int(page), int(n), int(pw), int(ph),
                                      int(first))
        except (TypeError, ValueError):
            raise BrowseError(400, "a sheet's numbers must be whole") from None
        if not 1 <= n <= MAX_PAGE_ENTRIES:
            raise BrowseError(400, f"bad n (want 1..{MAX_PAGE_ENTRIES})")
        if page < 1:
            raise BrowseError(400, "bad page (want 1 or more)")
        if not nextpic.MIN_W <= pw <= nextpic.MAX_W:
            raise BrowseError(
                400, f"bad pw (want {nextpic.MIN_W}..{nextpic.MAX_W})")
        if not nextpic.MIN_H <= ph <= nextpic.MAX_H:
            raise BrowseError(
                400, f"bad ph (want {nextpic.MIN_H}..{nextpic.MAX_H})")
        if not 0 <= first < MAX_PAGE_ENTRIES:
            raise BrowseError(400, f"bad from (want 0..{MAX_PAGE_ENTRIES - 1})")
        return page, n, pw, ph, first

    def _sheet_for(self, result, page, n, pw, ph):
        """The sheet of that page of `result`, started when there is none
        or when the page holds more entries than the one there was made
        for (a pending result grows at its end). The pictures the older one
        fetched are not fetched again. Call with the lock held."""
        now = self._clock()
        key = (page, n, pw, ph)
        first = (page - 1) * n
        entries = result.entries[first:first + n]
        sheet = result.sheets.get(key)
        if sheet is not None and len(sheet.pictures) == len(entries):
            sheet.last_used = now
            return sheet
        pictures = list(sheet.pictures) if sheet is not None else []
        for entry in entries[len(pictures):]:
            picture = _Picture(result, entry, pw, ph)
            if entry["has_picture"] is False:
                picture.state = "none"
                picture.why = "the source lists no picture"
            else:
                self._queue.append(picture)
            pictures.append(picture)
        sheet = _Sheet(pw, ph, pictures, now)
        if not pictures:           # an empty page: nothing to fetch or keep
            sheet.made = nextpic.make_sheet([], pw, ph)
            return sheet
        result.sheets[key] = sheet
        while len(result.sheets) > self.MAX_SHEETS:
            del result.sheets[min(
                (k for k in result.sheets if k != key),
                key=lambda k: result.sheets[k].last_used)]
        self._pump()
        threading.Thread(target=self._sheet_work, args=(sheet,), daemon=True,
                         name="zxnu-browse-sheet").start()
        return sheet

    def _pump(self):
        """Give up on the pictures that are too late, then start the queued
        ones while a worker is free. Giving up frees the worker's place: a
        picture that never comes does not hold up the ones behind it. Call
        with the lock held."""
        now = time.monotonic()
        for picture in [p for p in self._fetching
                        if now - p.started >= self.PICTURE_TIMEOUT]:
            self._fetching.remove(picture)
            picture.state = "none"
            picture.why = f"no picture after {self.PICTURE_TIMEOUT:g} s"
        while self._queue and len(self._fetching) < self.PICTURE_WORKERS:
            picture = self._queue.popleft()
            if self._results.get(picture.result.token) is not picture.result:
                picture.state, picture.why = "none", "the result is gone"
                continue
            picture.state, picture.started = "fetching", now
            self._fetching.append(picture)
            threading.Thread(target=self._picture_work, args=(picture,),
                             daemon=True, name="zxnu-browse-picture").start()

    def _picture_work(self, picture):
        rgb, why = None, ""
        try:
            data = (self._pictures or fetch_picture)(dict(picture.entry))
            if not data:
                why = "the source lists no picture"
            else:
                rgb = nextpic.thumbnail(data, picture.pw, picture.ph)
                if rgb is None:
                    why = f"not a picture ({len(data)} bytes)"
        except Exception as exc:        # noqa: BLE001 - a picture that fails
            why = f"{type(exc).__name__}: {exc}"    # is flagged, no more
        with self._cond:
            if picture.state == "fetching":     # else it was given up on
                self._fetching.remove(picture)
                picture.rgb, picture.why = rgb, why
                picture.state = "none" if rgb is None else "ok"
            self._pump()
            self._cond.notify_all()

    def _sheet_work(self, sheet):
        with self._cond:
            while True:
                self._pump()
                if all(p.settled for p in sheet.pictures):
                    break
                self._cond.wait(0.25)
            thumbs = [p.rgb for p in sheet.pictures]
        made, error = None, ""
        try:
            made = nextpic.make_sheet(thumbs, sheet.pw, sheet.ph)
        except Exception as exc:        # noqa: BLE001 - said to who asks
            error = f"{type(exc).__name__}: {exc}"
        with self._cond:
            sheet.made, sheet.error = made, error
            self._cond.notify_all()

    def prefetch(self, t, page=1, n=MAX_PAGE_ENTRIES, pw=SHEET_PW,
                 ph=SHEET_PH):
        """Start fetching and converting the pictures of that page of the
        result `t`, so that its sheet is ready when it is asked for. Never
        waits and never raises: False when there is nothing to start (an
        unknown `t`, a bad number, a page with no entry)."""
        try:
            page, n, pw, ph, _first = self._sheet_args(page, n, pw, ph)
            with self._cond:
                result = self._results.get(t) if isinstance(t, int) else None
                if result is None:
                    return False
                return bool(self._sheet_for(result, page, n, pw, ph).pictures)
        except Exception:               # noqa: BLE001 - a prefetch is a hint
            return False

    def sheet(self, t, page=1, n=MAX_PAGE_ENTRIES, pw=SHEET_PW, ph=SHEET_PH,
              first=0, hold=None):
        """The pictures of one page of the result `t`: a thumbnail of `pw`
        by `ph` for each entry, and one palette for them all.

        Returns {'t', 'state' ('complete' or 'pending'), 'page', 'pw', 'ph',
        'from', 'cells' (the entries on the page), 'fetched' (the pictures
        settled so far), 'records' [{'cell', 'flags', 'length', 'why'}] and
        'body', the bytes /u/sheet answers}. Pending, the body is a header
        alone and there is no record: ask again. Complete, there is a
        record for each cell from `first` on; a cell whose entry has no
        picture, or whose picture did not come, is flagged and its `why`
        says so.

        The page is the one /u/list numbers (`page`, `n`), as the lists
        handed out so far know it. The work starts with the first call (or
        with prefetch) and goes on between calls. A finished sheet is kept
        while the result lives, so the palette of a page does not change -
        unless the page has grown since (a pending result): then a new
        sheet is made, with a palette of its own. (A result holds
        MAX_SHEETS sheets; past that the least recently used is dropped,
        and made again from the sources if it is asked for.)

        The call waits for the sheet HOLD_FIRST seconds at most; `hold`
        lowers that, 0 never waits. Raises BrowseError (400, 410)."""
        page, n, pw, ph, first = self._sheet_args(page, n, pw, ph, first)
        with self._cond:
            started = self._clock()
            self._forget_old(started)
            result = self._results.get(t) if isinstance(t, int) else None
            if result is None:
                raise BrowseError(410, "result expired")
            result.last_used = started
            limit = started + (self.HOLD_FIRST if hold is None else min(
                self.HOLD_FIRST, max(0.0, float(hold))))
            while True:
                sheet = self._sheet_for(result, page, n, pw, ph)
                now = self._clock()
                if sheet.made is not None or sheet.error or now >= limit:
                    break
                self._cond.wait(max(0.01, min(0.5, limit - now)))
            result.last_used = self._clock()
            if sheet.error:
                raise RuntimeError("the sheet could not be made: "
                                   + sheet.error)
            out = {"t": result.token, "state": "pending", "page": page,
                   "pw": pw, "ph": ph, "from": first,
                   "cells": len(sheet.pictures),
                   "fetched": sum(1 for p in sheet.pictures if p.settled),
                   "records": []}
            if sheet.made is None:
                out["body"] = nextpic.pending_bytes(
                    result.token, page, pw, ph, first, len(sheet.pictures))
                return out
            out["state"] = "complete"
            out["records"] = [
                {"cell": cell, "flags": flags, "length": len(pixels),
                 "why": sheet.pictures[cell].why}
                for cell, (flags, pixels) in enumerate(sheet.made["cells"])
                if cell >= first]
            out["body"] = nextpic.sheet_bytes(sheet.made, result.token, page,
                                              first)
            return out

    @staticmethod
    def sheet_json(got):
        """What sheet() returned as the dict the route sends with &json=1:
        the same facts, without the palette and the pixels."""
        return {
            "ok": True, "state": got["state"], "t": got["t"],
            "page": got["page"], "pw": got["pw"], "ph": got["ph"],
            "from": got["from"], "cells": got["cells"],
            "fetched": got["fetched"], "bytes": len(got["body"]),
            "records": [{
                "cell": r["cell"], "flags": r["flags"], "length": r["length"],
                "picture": not r["flags"] & nextpic.FLAG_NO_PICTURE,
                "coded": bool(r["flags"] & nextpic.FLAG_CODED),
                "why": r["why"],
            } for r in got["records"]]}
