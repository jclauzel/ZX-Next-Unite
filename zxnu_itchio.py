"""itch.io integration helpers for zx-next-unite.

This module is intentionally self-contained and dependency-light:

* Detection — :func:`itchdl_available` reports whether the optional ``itch-dl``
  package is importable. The whole itch.io tab is gated on this so the feature
  stays optional.
* Browsing — collections, collection games, owned games, the user's OWN
  created projects (drafts included) and search are read
  straight from the public itch.io API (``api.itch.io``) with the user's
  personal API key (https://itch.io/user/settings/api-keys), via ``urllib``.
  This needs no third-party code and keeps the browsing UI responsive.
* Installing — the actual download of a collection item is delegated to
  ``itch-dl`` (run as a subprocess), matching its supported interface.

Every network call raises on failure; callers run them on a background thread
(see ``getit_run_in_thread`` in the main app) and surface errors in the UI.
"""

import contextlib
import html
import io
import json
import logging
import os
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from zxnu_config import (ITCH_API_BASE, ITCH_USER_AGENT, ITCH_PAGE_SIZE,
                         ITCH_MAX_PAGES, CSPECT_ITCH_URL,
                         ZXNEXTREMOTE_ITCH_URL, QLNEXTREMOTE_ITCH_URL,
                         _version_stem,
                         build_version_key, cspect_version_key,
                         zxnextremote_sort_key, qlnextremote_sort_key)


# ── optional-dependency detection ──────────────────────────────────────────

def itchdl_available():
    """Return ``(ok, reason)``. *ok* is True when the optional ``itch-dl``
    package can be imported; *reason* is a short human-readable string used to
    hint the user how to enable the feature when it is missing."""
    try:
        import itch_dl  # noqa: F401
        return True, "itch-dl is installed"
    except Exception as exc:  # ImportError or a broken install
        from zxnu_config import zxnu_optional_install_hint
        return False, (
            "The optional 'itch-dl' package is not installed.\n"
            + zxnu_optional_install_hint("itch-dl")
            + f"\n({exc})"
        )


# ── low-level API access ───────────────────────────────────────────────────

def _api_get(path, api_key, params=None, timeout=20):
    """GET ``{ITCH_API_BASE}{path}`` authenticated with *api_key* and return the
    decoded JSON object. Raises urllib/JSON errors on failure."""
    url = ITCH_API_BASE + path
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "User-Agent": ITCH_USER_AGENT,
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw.decode("utf-8", errors="replace") or "{}")


def _normalise_game(game):
    """Map an itch.io API ``game`` object to the flat dict shape the gallery
    widgets expect (``id``, ``title``, ``url``, ``cover_url``, ``author`` …)."""
    if not isinstance(game, dict):
        return None
    user = game.get("user") or {}
    return {
        "id": str(game.get("id") or ""),
        "title": game.get("title") or "",
        "url": game.get("url") or "",
        "cover_url": game.get("cover_url") or game.get("still_cover_url") or "",
        "author": (user.get("display_name") or user.get("username") or ""),
        "short_text": game.get("short_text") or "",
        "classification": game.get("classification") or "",
        "min_price": game.get("min_price"),
        "_fav_source": "itchio",
        "source": "itchio",
    }


# ── public API used by the UI ──────────────────────────────────────────────

def validate_key(api_key, timeout=20):
    """Return ``(ok, message)``. On success *message* is the itch.io display
    name; on failure it is a short error suitable for the status label."""
    api_key = (api_key or "").strip()
    if not api_key:
        return False, "No API key entered."
    try:
        data = _api_get("/profile", api_key, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return False, "Invalid API key (itch.io rejected it)."
        return False, f"itch.io error: HTTP {exc.code}"
    except Exception as exc:
        return False, f"Connection failed: {exc}"
    user = (data or {}).get("user") or {}
    name = user.get("display_name") or user.get("username") or ""
    if not name:
        return False, "Invalid API key."
    return True, name


def list_collections(api_key, timeout=20):
    """Return a list of ``{'id', 'title', 'count'}`` for the user's
    collections (https://itch.io/my-collections)."""
    data = _api_get("/profile/collections", api_key, timeout=timeout)
    out = []
    for c in (data or {}).get("collections", []) or []:
        if not isinstance(c, dict):
            continue
        out.append({
            "id": str(c.get("id") or ""),
            "title": c.get("title") or f"Collection {c.get('id')}",
            "count": int(c.get("games_count") or 0),
        })
    return out


def collection_games(api_key, collection_id, max_pages=ITCH_MAX_PAGES, timeout=20):
    """Return the normalised game dicts in a collection, following pagination."""
    games = []
    page = 1
    while page <= max_pages:
        data = _api_get(
            f"/collections/{collection_id}/collection-games",
            api_key, params={"page": page}, timeout=timeout,
        )
        rows = (data or {}).get("collection_games") or []
        if not rows:
            break
        for row in rows:
            g = _normalise_game((row or {}).get("game"))
            if g and g["id"]:
                games.append(g)
        per_page = int((data or {}).get("per_page") or len(rows) or 1)
        if len(rows) < per_page:
            break
        page += 1
    return games


def owned_game_ids(api_key, max_pages=ITCH_MAX_PAGES, timeout=20):
    """Return a set of game-id strings the user owns (their itch.io library).
    Used to flag collection items the user already owns."""
    owned = set()
    page = 1
    while page <= max_pages:
        try:
            data = _api_get("/profile/owned-keys", api_key,
                            params={"page": page}, timeout=timeout)
        except Exception:
            break
        rows = (data or {}).get("owned_keys") or []
        if not rows:
            break
        for row in rows:
            g = (row or {}).get("game") or {}
            gid = g.get("id")
            if gid is not None:
                owned.add(str(gid))
        per_page = int((data or {}).get("per_page") or len(rows) or 1)
        if len(rows) < per_page:
            break
        page += 1
    return owned


def owned_games(api_key, max_pages=ITCH_MAX_PAGES, timeout=20):
    """Return the normalised game dicts the user owns (their itch.io library /
    purchases), following pagination. Like :func:`owned_game_ids` but returns
    the full game records so they can be browsed/searched."""
    games = []
    seen = set()
    page = 1
    while page <= max_pages:
        data = _api_get("/profile/owned-keys", api_key,
                        params={"page": page}, timeout=timeout)
        rows = (data or {}).get("owned_keys") or []
        if not rows:
            break
        for row in rows:
            g = _normalise_game((row or {}).get("game"))
            if g and g["id"] and g["id"] not in seen:
                seen.add(g["id"])
                games.append(g)
        per_page = int((data or {}).get("per_page") or len(rows) or 1)
        if len(rows) < per_page:
            break
        page += 1
    return games


def created_games(api_key, timeout=20):
    """Return the normalised games the AUTHENTICATED USER has created (or has
    edit access to) - ``GET /profile/games``, the dashboard's "My projects".
    Unlike owned/collection games this INCLUDES unpublished drafts (the API
    game object carries a ``published`` boolean), which is the whole point:
    a creator preparing a release sees the draft here before anyone else
    can - the first rung of the release automation this category exists
    for. Drafts are marked in the title so both views show it."""
    games = []
    data = _api_get("/profile/games", api_key, timeout=timeout)
    for row in (data or {}).get("games", []) or []:
        g = _normalise_game(row)
        if not g:
            continue
        published = bool(row.get("published"))
        g["published"] = published
        if not published:
            g["title"] = (g["title"] or "?") + "  [draft]"
        games.append(g)
    return games


def library_games(api_key, collections, max_pages=ITCH_MAX_PAGES, timeout=20):
    """Return the user's combined library — purchased/owned games plus every
    game across *collections* — de-duplicated by game id. Used to search the
    user's own itch.io content (collections + purchases)."""
    seen = set()
    out = []
    try:
        for g in created_games(api_key, timeout=timeout):
            gid = g.get("id")
            if gid and gid not in seen:
                seen.add(gid)
                out.append(g)
    except Exception:
        pass          # a creator listing failure must not sink the search
    for g in owned_games(api_key, max_pages=max_pages, timeout=timeout):
        if g["id"] not in seen:
            seen.add(g["id"])
            out.append(g)
    for c in (collections or []):
        cid = c.get("id") if isinstance(c, dict) else c
        if not cid:
            continue
        try:
            for g in collection_games(api_key, cid, max_pages=max_pages,
                                      timeout=timeout):
                if g["id"] not in seen:
                    seen.add(g["id"])
                    out.append(g)
        except Exception:
            continue
    return out


def search_library(api_key, collections, query, timeout=20):
    """Return the user's library games (collections + purchases) whose title or
    author matches *query* (case-insensitive substring)."""
    q = (query or "").strip().lower()
    if not q:
        return []
    lib = library_games(api_key, collections, timeout=timeout)
    return [g for g in lib
            if q in (g.get("title") or "").lower()
            or q in (g.get("author") or "").lower()]


def search_games(api_key, query, timeout=20):
    """Return normalised game dicts matching *query* via the global itch.io
    search API (the whole catalogue, not just the user's library)."""
    query = (query or "").strip()
    if not query:
        return []
    data = _api_get("/search/games", api_key,
                    params={"query": query}, timeout=timeout)
    out = []
    for g in (data or {}).get("games", []) or []:
        ng = _normalise_game(g)
        if ng and ng["id"]:
            out.append(ng)
    return out[:ITCH_PAGE_SIZE]


# ── itch.io's public lists (9.8.0) ─────────────────────────────────────────
# What anybody sees of itch.io with no account: its browse pages, each of
# which is an RSS feed too when its address ends in .xml. No key is sent.
# And the download of a game that costs nothing, the way its own page gives
# it to a visitor ("No thanks, just take me to the downloads").

#: The four lists, in the order the Next's T key walks them. The last is
#: every free game of itch.io, for any machine: it has thousands of pages,
#: and the first few are read.
PUBLIC_FEEDS = (
    ("newest", "https://itch.io/games/newest/free/tag-zx-spectrum-next.xml", 12),
    ("free", "https://itch.io/games/free/tag-zx-spectrum-next.xml", 12),
    ("next", "https://itch.io/games/tag-zx-spectrum-next.xml", 12),
    # http://itch.io/games/price-free.xml is sent here by itch.io itself.
    ("itchfree", "https://itch.io/games/free.xml", 4),
)
PUBLIC_PAGE = 36               # items a full page of a feed has
PUBLIC_KEEP = 600.0            # seconds a feed read is not read again
PUBLIC_PATIENCE = 20.0         # seconds its pages may take: what came by then
#                                is the list (its asker gives up at 30)
_public_kept = {}              # feed's address -> (when, its games)
_public_lock = threading.Lock()


def public_id(url):
    """'author/game', the id of a game known by its page alone: a feed does
    not say itch.io's number for it. '' for an address that is no game's."""
    m = re.fullmatch(r"https?://([A-Za-z0-9_-]+)\.itch\.io/([^/?#]+)/?",
                     str(url or "").strip())
    return f"{m.group(1)}/{m.group(2)}".lower() if m else ""


def price_is_free(price):
    """Whether a feed's price ('$0.00', '0.00€') asks for nothing. A price
    that is missing or cannot be read is not free."""
    digits = re.findall(r"\d+", str(price or ""))
    return bool(digits) and not any(int(d) for d in digits)


def price_text(price, currency):
    """A feed's price in letters every font has: '$4.99' stays, and
    '\u00a38.95' or '9.95\u20ac' is '8.95 GBP', '9.95 EUR'."""
    price = str(price or "").strip()
    if price.isascii():
        return price
    return (re.sub(r"[^\d.,]", "", price) + " " + str(currency or "")).strip()


def parse_public_feed(raw):
    """The games of a feed's bytes, in the shape of _normalise_game with
    'price' ('Free', '$4.99'), 'free' and 'public' more."""
    import xml.etree.ElementTree as ET
    out = []
    for item in ET.fromstring(raw).iter("item"):
        def text(tag):
            return (item.findtext(tag) or "").strip()
        url = text("link") or text("guid")
        gid = public_id(url)
        if not gid:
            continue
        free = price_is_free(text("price"))
        out.append({
            "id": gid, "title": text("plainTitle") or text("title"),
            "url": url, "cover_url": text("imageurl"),
            # The feed has no author: the page's own address names them.
            "author": gid.split("/")[0],
            "short_text": re.sub(r"<[^>]*>", " ", text("description")).strip(),
            "classification": "", "price": ("Free" if free else
                      price_text(text("price"), text("currency"))),
            "free": free, "public": True,
            "_fav_source": "itchio", "source": "itchio"})
    return out


def _public_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": ITCH_USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def public_games(which, get=None, clock=None):
    """The games of PUBLIC_FEEDS[which], every page of it up to its limit,
    each game once. Read one page after the other, until one is not full,
    and kept for PUBLIC_KEEP seconds. The first page failing raises; a later
    one ends the list there, as PUBLIC_PATIENCE running out does, and that
    shorter list is not kept."""
    import time
    get, clock = get or _public_get, clock or time.monotonic
    _name, url, pages = PUBLIC_FEEDS[which]
    with _public_lock:
        when, games = _public_kept.get(url, (None, None))
        if games is not None and clock() - when < PUBLIC_KEEP:
            return [dict(g) for g in games]
    games, seen, whole, began = [], set(), True, clock()
    for page in range(1, pages + 1):
        left = PUBLIC_PATIENCE - (clock() - began)
        if page > 1 and left < 2.0:
            whole = False
            break
        try:
            rows = parse_public_feed(
                get(url if page == 1 else f"{url}?page={page}"))
        except Exception:
            if page == 1:
                raise
            whole = False
            break
        for g in rows:
            if g["id"] not in seen:
                seen.add(g["id"])
                games.append(g)
        if len(rows) < PUBLIC_PAGE // 2:     # a page short of a few items is
            break                            # not the last: some are no game
    if whole:
        with _public_lock:
            _public_kept[url] = (clock(), [dict(g) for g in games])
    return games


def public_details(url, get=None):
    """What a game's page says of it as data ('<page>/data.json'): {'id'
    (itch.io's number, as text, or ''), 'author', 'tags', 'pictures' (its
    cover, then its screenshots)}."""
    data = json.loads((get or _public_get)(url.rstrip("/") + "/data.json")
                      .decode("utf-8", "replace"))
    if not isinstance(data, dict):
        data = {}
    names = [str(a.get("name")) for a in data.get("authors") or []
             if isinstance(a, dict) and a.get("name")]
    pictures = [str(p) for p in [data.get("cover_image")]
                + list(data.get("screenshots") or []) if p]
    return {"id": str(data.get("id") or ""), "author": ", ".join(names),
            "tags": [str(t) for t in data.get("tags") or []],
            "pictures": pictures}


#: Names of files a Next can do something with, and of the files that are
#: for another machine whatever their author says.
_NEXT_FILES = (".nex", ".tap", ".tzx", ".sna", ".snx", ".z80", ".bas",
               ".dsk", ".trd", ".scl", ".p", ".dot", ".nxt", ".mdr")
_OTHER_FILES = (".exe", ".msi", ".dmg", ".pkg", ".apk", ".xapk", ".appimage",
                ".deb", ".rpm", ".jar", ".ipa")
PUBLIC_FILE_MAX = 64 << 20     # an archive larger than this is no Next's
PUBLIC_GAME_MAX = 256 << 20    # nor more than this for all of a game's files
PUBLIC_GAME_TIME = 540.0       # seconds they may take: the service has given
#                                the download up at 600


def uploads_for_a_next(uploads):
    """Of the files a free game offers, those to give a Next. `uploads`:
    dicts with 'name', 'size' (bytes, or None) and 'elsewhere' (its author
    says it is for Windows, macOS, Linux or Android). The files with a
    Spectrum's extension, and the archives nobody marked for another
    machine; none of those, the archives that are, since many authors tick
    every box. Never an installer, nor anything over PUBLIC_FILE_MAX."""
    fit = [u for u in uploads
           if not str(u["name"]).lower().endswith(_OTHER_FILES)
           and (u.get("size") or 0) <= PUBLIC_FILE_MAX]
    return ([u for u in fit if str(u["name"]).lower().endswith(_NEXT_FILES)
             or not u.get("elsewhere")] or fit)


def _page_size(text):
    m = re.match(r"\s*([\d.,]+)\s*(bytes?|kB|MB|GB)", text or "", re.I)
    if not m:
        return None
    unit = {"b": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30}
    try:
        return int(float(m.group(1).replace(",", ""))
                   * unit[m.group(2)[0].lower()])
    except ValueError:
        return None


def _page_token(page):
    for tag in re.findall(r"<input[^>]*>", page):
        if 'name="csrf_token"' in tag:
            m = re.search(r'value="([^"]*)"', tag)
            return html.unescape(m.group(1)) if m else ""
    return ""


def _page_uploads(page):
    """The files a game's page (or its download page) offers."""
    out = []
    parts = re.split(r'data-upload_id="(\d+)"', page)
    for number, rest in zip(parts[1::2], parts[2::2]):
        name = re.search(r'class="name"[^>]*title="([^"]*)"', rest)
        size = re.search(r'class="file_size">\s*<span>([^<]*)<', rest)
        where = re.search(r'class="download_platforms">(.*?)</span>\s*</div>',
                          rest, re.S)
        out.append({"id": number,
                    "name": html.unescape(name.group(1)) if name else "",
                    "size": _page_size(size.group(1)) if size else None,
                    "elsewhere": bool(where and "icon-" in where.group(1))})
    return out


def _file_name(resp, url):
    """The name a file is sent under: its Content-Disposition's, else its
    address's. The base name alone."""
    name = ""
    try:
        name = resp.headers.get_filename() or ""
    except AttributeError:
        pass
    name = name or urllib.parse.unquote(urllib.parse.urlparse(url).path)
    name = os.path.basename(name.replace("\\", "/"))
    return re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip(". ")


def download_free_game(url, dest, api_key="", progress_cb=None):
    """Fetch the files of the free game at `url` that a Next can use into
    the folder `dest`, and return their paths ([]: it has none).

    With a key, through itch.io's API, as the app's own downloads. Without
    one, or when the API does not answer for this game, as a visitor of its
    page with no account: the page's own form gives the list of files, and
    each file its address. A game that costs something gives neither, and a
    page that wants more than a visitor has (a check for robots, a password)
    raises like any refused request: nothing here tries to pass it."""
    import time
    os.makedirs(dest, exist_ok=True)
    taken, came, until = [], [0], time.monotonic() + PUBLIC_GAME_TIME

    def guarded():
        """What one file is read under: a size that was not said, or not
        the true one, is found out here."""
        here = [0]

        def guard(size):
            here[0] += size
            came[0] += size
            if here[0] > PUBLIC_FILE_MAX or came[0] > PUBLIC_GAME_MAX:
                raise RuntimeError("itch.io's files are too large for a Next")
            if time.monotonic() > until:
                raise TimeoutError("itch.io's files took too long")
        return guard

    def place(name, number):
        name = name or f"upload-{number}"
        stem, ext = os.path.splitext(name)
        while os.path.join(dest, name) in taken:
            stem += "_"
            name = stem + ext
        path = os.path.join(dest, name)
        taken.append(path)
        return path

    if api_key:
        try:
            number = public_details(url)["id"]
            data = _api_get(f"/games/{number}/uploads", api_key)
            offered = [{"id": u["id"], "name": str(u.get("filename") or ""),
                        "size": u.get("size"),
                        # "traits": ["p_windows"], or "p_windows": true
                        "elsewhere": any(
                            str(t).startswith("p_") for t in
                            list(u.get("traits") or ())
                            + [k for k, v in u.items() if v is True])}
                       for u in ((data or {}).get("uploads") or [])
                       if isinstance(u, dict) and u.get("id")
                       # on somebody else's site: a page, not the file
                       and u.get("storage") != "external"]
            for u in uploads_for_a_next(offered):
                name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", os.path.basename(
                    u["name"].replace("\\", "/"))).strip(". ")
                _download_api_upload(u["id"], None, api_key,
                                     place(name, u["id"]),
                                     progress_cb=progress_cb,
                                     guard=guarded())
            if offered:
                return taken
        except Exception:
            if time.monotonic() > until or came[0] > PUBLIC_FILE_MAX:
                raise
            for path in taken:         # the page, below, from the start
                with contextlib.suppress(OSError):
                    os.remove(path)
            taken.clear()
            came[0] = 0

    import http.cookiejar
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    opener.addheaders = [("User-Agent", ITCH_USER_AGENT)]
    game = url.rstrip("/")

    def page_at(address):
        with opener.open(address, timeout=30) as resp:
            return resp.read().decode("utf-8", "replace")

    def ask(address, token):
        req = urllib.request.Request(
            address, urllib.parse.urlencode({"csrf_token": token}).encode(),
            {"X-Requested-With": "XMLHttpRequest", "Referer": game})
        with opener.open(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        link = str((data or {}).get("url") or "")
        if not link.startswith("https://"):
            raise RuntimeError("itch.io gave no address for it")
        return link, bool(data.get("external"))

    page = page_at(game)
    token = _page_token(page)
    offered = _page_uploads(page)
    if not offered:
        # "Name your own price": the files are a page further on.
        page = page_at(ask(game + "/download_url", token)[0])
        token = _page_token(page) or token
        offered = _page_uploads(page)
    for u in uploads_for_a_next(offered):
        link, external = ask(f"{game}/file/{u['id']}", token)
        if external:
            continue                   # on somebody else's site: not fetched
        with opener.open(link, timeout=300) as resp:
            _stream_response_to_file(resp, place(_file_name(resp, link),
                                                 u["id"]),
                                     progress_cb=progress_cb,
                                     guard=guarded())
    return taken


# ── install / installed-status ─────────────────────────────────────────────

def _game_slug(game):
    """Best-effort slug for a game from its url (``author.itch.io/the-game``)."""
    url = (game or {}).get("url") or ""
    m = re.search(r"itch\.io/([^/?#]+)", url)
    if m:
        return m.group(1)
    title = (game or {}).get("title") or ""
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")


def _itchdl_command(game_url, api_key, dest_dir):
    """Build the itch-dl invocation. Prefer ``python -m itch_dl`` (works in the
    current venv); the caller falls back to the ``itch-dl`` script on failure."""
    base = [sys.executable, "-m", "itch_dl"]
    return base + [game_url, "--api-key", api_key, "--download-to", dest_dir]


class _StreamToLog(io.TextIOBase):
    """A minimal writable text stream that forwards completed lines to a callback.

    A ``--windowed`` PyInstaller build has ``sys.stdout`` / ``sys.stderr`` set to
    ``None``, so itch-dl's tqdm progress bar (stderr) and ``print()`` summary
    (stdout) raise ``'NoneType' object has no attribute 'write'`` and abort the
    download. Substituting this stream keeps those writes working. tqdm redraws a
    line in place with ``\\r``; we only emit on ``\\n`` (keeping the text after the
    last ``\\r``) so progress redraws don't flood the log."""

    def __init__(self, emit):
        super().__init__()
        self._emit = emit
        self._buf = ""

    def writable(self):
        return True

    def write(self, s):
        if not s:
            return 0
        if not isinstance(s, str):
            try:
                s = s.decode("utf-8", "replace")
            except Exception:
                s = str(s)
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            line = line.split("\r")[-1].rstrip()
            if line and self._emit:
                try:
                    self._emit(line)
                except Exception:
                    pass
        # Don't let an unterminated tqdm bar grow the buffer without bound.
        if len(self._buf) > 8192:
            self._buf = self._buf[-1024:]
        return len(s)

    def flush(self):
        return None


# Shown when itch-dl "succeeds" (exit 0 / no return value) but nothing actually
# downloaded. Since ~2025 itch.io fronts its game pages with a Cloudflare bot
# challenge that returns HTTP 403 to non-browser clients, so itch-dl can no
# longer scrape the page (or its data.json) to find the uploads — the itch.io
# *API* still works (the key validates and download keys are fetched), only the
# page/site fetch is blocked. This affects every itch-dl version (0.7.2 is the
# latest) regardless of user-agent, so the practical workaround is a manual
# browser download.
ITCHIO_BLOCKED_MSG = (
    "itch.io blocked the automated download: its game pages are now behind a "
    "Cloudflare bot challenge that returns HTTP 403 to itch-dl, so the page "
    "can't be read and nothing was downloaded. Open the item's itch.io page in "
    "your browser and download the file manually.")


def _itchdl_failure_from_output(text):
    """Return a user-facing message when itch-dl's captured output reports that a
    game download failed, otherwise "".

    itch-dl exits 0 and ``drive_downloads`` returns ``None`` even when a game
    fails — it merely prints ``Download failed for <url>:`` followed by the
    reason — so the exit code / return value cannot be trusted to detect
    failure. The Cloudflare 403 block gets a tailored, actionable message; any
    other failure surfaces itch-dl's own reason line."""
    if not text:
        return ""
    low = text.lower()
    reported = ("download failed for" in low
                or "could not download the game site" in low
                or "game data fetching failed" in low)
    if not reported:
        return ""
    if "403" in low or "forbidden" in low or "cloudflare" in low:
        return ITCHIO_BLOCKED_MSG
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("- ") and s[2:].strip():
            return s[2:].strip()
    return "itch-dl reported the download failed; nothing was downloaded."


def _download_produced_files(game, dest_dir):
    """True when a real file (not just an empty game folder) was downloaded for
    *game* under *dest_dir*.

    itch-dl creates the per-game folder even when the download fails, so an
    existing-but-empty folder must count as 'nothing downloaded'. Used as a
    catch-all backstop so a silently failed install is never reported as
    success regardless of how itch-dl signalled it."""
    path = installed_path(game, dest_dir)
    if not path or not os.path.isdir(path):
        return False
    for _root, _dirs, files in os.walk(path):
        if files:
            return True
    return False


def _install_in_process(game_url, api_key, dest_dir, log_cb=None):
    """Run itch-dl entirely in-process (no subprocess).

    This is required for the PyInstaller-frozen build: there ``sys.executable``
    is the GUI executable, not a Python interpreter, so
    ``[sys.executable, "-m", "itch_dl", …]`` does not run itch-dl — it relaunches
    the whole application (the "the app restarts and nothing downloads" symptom).
    itch-dl is bundled into the frozen exe and importable, and it downloads using
    threads (``tqdm.contrib.concurrent.thread_map``) rather than multiprocessing,
    so it is safe to drive its pipeline directly here.

    Mirrors ``itch_dl.cli.run()`` but without reading ``sys.argv`` / calling
    ``sys.exit``, and forwards itch-dl's logging (emitted on the root logger) to
    *log_cb*. Returns ``(ok, message)``; runs synchronously — call from a worker
    thread."""

    # Capture forwarded lines too: drive_downloads() prints "Download failed
    # for <url>:" and returns None even on failure, so scanning the output is
    # how the failure is actually detected below.
    _captured = []

    def _log(line):
        _captured.append(line)
        if log_cb:
            try:
                log_cb(line)
            except Exception:
                pass

    try:
        from itch_dl.config import Settings
        from itch_dl.handlers import get_jobs_for_url_or_path, preprocess_job_urls
        from itch_dl.downloader import drive_downloads
        from itch_dl.keys import get_download_keys
        from itch_dl.api import ItchApiClient
    except Exception as exc:
        return False, f"Could not load the bundled itch-dl: {exc}"

    # Forward itch-dl's progress (it logs on the root logger, level INFO) to the
    # UI log for the duration of the download, then detach again.
    class _CbHandler(logging.Handler):
        def emit(self, record):
            try:
                _log(self.format(record))
            except Exception:
                pass

    handler = _CbHandler()
    handler.setLevel(logging.INFO)
    handler.setFormatter(logging.Formatter("%(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)

    # In a --windowed frozen exe, sys.stdout/sys.stderr are None. itch-dl's
    # tqdm/print writes would crash on that; redirect them to a log-forwarding
    # stream. Also disable logging.raiseExceptions so that any pre-existing root
    # StreamHandler bound to the None stream fails silently (logging swallows the
    # error) instead of dumping tracebacks once we provide a real stderr.
    writer = _StreamToLog(_log)
    prev_raise = logging.raiseExceptions
    logging.raiseExceptions = False
    try:
        with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
            settings = Settings(api_key=api_key, download_to=dest_dir, parallel=1)

            # Validate the key up front (same check itch-dl's CLI makes).
            client = ItchApiClient(settings.api_key, settings.user_agent)
            profile_req = client.get("/profile")
            if not profile_req.ok:
                return False, f"itch.io rejected the API key: {profile_req.text}"

            jobs = get_jobs_for_url_or_path(game_url, settings)
            jobs = preprocess_job_urls(jobs, settings)
            if not jobs:
                return False, "itch-dl found nothing to download for this item."

            settings.download_to = os.path.normpath(settings.download_to or os.getcwd())
            os.makedirs(settings.download_to, exist_ok=True)

            keys = get_download_keys(client)
            drive_downloads(jobs, settings, keys)
            # drive_downloads never raises on a per-game failure; detect it from
            # the output it printed (e.g. the Cloudflare 403 page block).
            fail = _itchdl_failure_from_output("\n".join(_captured))
            if fail:
                return False, fail
            return True, f"Installed to {dest_dir}"
    except SystemExit as exc:
        # itch-dl internals call exit()/sys.exit() on fatal config problems.
        return False, f"itch-dl aborted: {exc}"
    except Exception as exc:
        return False, f"itch-dl failed: {exc}"
    finally:
        logging.raiseExceptions = prev_raise
        root.removeHandler(handler)


def _canonical_itch_url(url):
    """Normalise an itch.io URL for equality checks (drop scheme, trailing slash,
    case)."""
    if not url:
        return ""
    return re.sub(r"^https?://", "", url.strip().lower()).rstrip("/")


def _author_slug_from_url(url):
    """Return ``(author, game_slug)`` parsed from an itch.io URL such as
    ``https://mdf200.itch.io/cspect`` → ``("mdf200", "cspect")``. Mirrors the
    ``<author>/<game>`` layout itch-dl uses under the download dir, so the API
    download lands where ``installed_path`` / the emulator scan already look.
    Falls back to ``("itchio", <slug>)`` when the subdomain can't be parsed."""
    m = re.search(r"https?://([^./]+)\.itch\.io/([^/?#]+)", url or "")
    if m:
        return m.group(1), m.group(2)
    return "itchio", (_game_slug({"url": url}) or "item")


def is_zxnextremote_entry(entry):
    """True only for the canonical ZX Next Remote itch.io item (9.7.11).

    Compares the entry's URL as an ``(author, slug)`` pair against
    :data:`ZXNEXTREMOTE_ITCH_URL`'s — the same pair that names the on-disk
    download folder — rather than looking for "zxnextremote" in url+title the
    way the CSpect branches in the itch.io pane do: that substring also matches
    a fork, a mirror or a fan re-upload, and the branch behind this predicate
    sends OUR package with OUR deploypak semantics and, on a live ZX Next
    Remote listener, runs its self-update macro over a file the user names.
    The fallback branch of :func:`_author_slug_from_url` returns the author
    ``"itchio"``, which can never match a real subdomain, so a URL that does
    not parse is simply False; an entry with no URL is False too and takes the
    generic send."""
    url = ((entry or {}).get("url") or "").strip()
    if not url:
        return False
    want = tuple(t.lower() for t in _author_slug_from_url(ZXNEXTREMOTE_ITCH_URL))
    return tuple(t.lower() for t in _author_slug_from_url(url)) == want



def _owned_key_for_game(game, api_key):
    """Locate *game* among the user's owned itch.io download keys and return
    ``(game_id, download_key_id)``, or ``(None, None)`` when it isn't owned.

    itch.io now fronts its game *pages* with a Cloudflare bot challenge (HTTP
    403), which is what breaks itch-dl, but the ``api.itch.io`` endpoints — incl.
    ``/profile/owned-keys`` — are unaffected. So for anything the user owns
    (bought, or claimed for free like CSpect) this yields the download key
    needed to fetch the uploads directly, no page scrape required."""
    want_url = _canonical_itch_url((game or {}).get("url"))
    want_id = str((game or {}).get("id") or "")
    for page in range(1, ITCH_MAX_PAGES + 1):
        data = _api_get("/profile/owned-keys", api_key, params={"page": page})
        keys = (data or {}).get("owned_keys") or []
        if not keys:
            break
        for k in keys:
            g = k.get("game") or {}
            if (want_id and str(g.get("id")) == want_id) or \
               (want_url and _canonical_itch_url(g.get("url")) == want_url):
                return g.get("id"), k.get("id")
        # owned-keys is paginated; stop once a short page is returned.
        if len(keys) < int(data.get("per_page") or len(keys) or 1):
            break
    return None, None


def _stream_response_to_file(resp, dest_path, log_cb=None, progress_cb=None,
                             guard=None):
    """Stream an open HTTP response body to *dest_path* (via a .part temp file
    that is renamed on completion). Returns the byte count.

    When *progress_cb* is given it is called as ``progress_cb(read, total)`` as
    the download proceeds (``total`` is the ``Content-Length`` in bytes, or 0 if
    the server didn't advertise one). Callbacks are throttled to roughly one per
    512 KB so the UI log isn't flooded, plus a final 100% call on completion.

    *guard*, when given, is called with the size of each piece as it comes; what
    it raises ends the download, and the .part file goes."""
    tmp = dest_path + ".part"
    total = 0
    try:
        content_length = int(resp.headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        content_length = 0
    last_emit = 0
    try:
        with open(tmp, "wb") as fh:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                if guard is not None:
                    guard(len(chunk))
                fh.write(chunk)
                total += len(chunk)
                if progress_cb and (total - last_emit >= 524288):
                    last_emit = total
                    try:
                        progress_cb(total, content_length)
                    except Exception:
                        pass
    except Exception:
        if guard is not None:
            with contextlib.suppress(OSError):
                os.remove(tmp)
        raise
    os.replace(tmp, dest_path)
    if progress_cb:
        try:
            progress_cb(total, content_length or total)
        except Exception:
            pass
    if log_cb:
        try:
            log_cb(f"Downloaded {total} bytes → {os.path.basename(dest_path)}")
        except Exception:
            pass
    return total


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Redirect handler that refuses to auto-follow, so we can read the 302
    ``Location`` ourselves and fetch the signed CDN URL without re-sending the
    itch.io ``Authorization`` header (the CDN rejects it with HTTP 400)."""

    def redirect_request(self, *_args, **_kw):
        return None


def _download_api_upload(upload_id, download_key_id, api_key, dest_path,
                         log_cb=None, progress_cb=None, guard=None):
    """Download one owned upload to *dest_path* via the itch.io API.

    ``/uploads/{id}/download`` 302-redirects to a signed CDN URL that rejects the
    ``Authorization`` header, so the redirect is resolved first (authenticated,
    not auto-followed) and the CDN URL then fetched with a clean request.
    *progress_cb* (see :func:`_stream_response_to_file`) is forwarded so callers
    can report download progress."""
    api_url = ITCH_API_BASE + f"/uploads/{upload_id}/download"
    if download_key_id:
        # Owned item: the download key authorises the fetch. A CREATOR has
        # no key for their own project - the bare authenticated call is
        # what the itch.io dashboard itself uses (key_id=None path).
        api_url += f"?download_key_id={download_key_id}"
    req = urllib.request.Request(api_url, headers={
        "Authorization": f"Bearer {api_key}",
        "User-Agent": ITCH_USER_AGENT,
    })
    opener = urllib.request.build_opener(_NoRedirect)
    cdn_url = None
    try:
        with opener.open(req, timeout=60) as resp:
            # No redirect: the API streamed the file itself.
            _stream_response_to_file(resp, dest_path, log_cb, progress_cb,
                                     guard)
            return
    except urllib.error.HTTPError as exc:
        if exc.code in (301, 302, 303, 307, 308):
            cdn_url = exc.headers.get("Location")
        else:
            raise
    if not cdn_url:
        raise RuntimeError("itch.io did not return a download URL.")
    req2 = urllib.request.Request(cdn_url, headers={"User-Agent": ITCH_USER_AGENT})
    with urllib.request.urlopen(req2, timeout=300) as resp2:
        _stream_response_to_file(resp2, dest_path, log_cb, progress_cb, guard)


def list_owned_uploads(game, api_key):
    """List the downloadable files (uploads) for an *owned* itch.io item.

    itch.io can offer several uploads for one game — CSpect in particular ships
    every build side by side (``CSpect3_1_4_0.zip``, ``CSpect3_1_3_0.zip``,
    ``CSpect3_0_15_2.zip`` …) — so a caller that wants to let the user pick a
    specific version needs the full list, not just the newest.

    Returns ``(game_id, key_id, uploads)`` where *uploads* is a list of dicts
    sorted **newest/highest-version first** so index 0 is the sensible default::

        {"id", "filename", "size", "version_name", "version_key"}

    or ``None`` when the item isn't among the user's owned keys / has no download
    key / lists no uploads (the caller then falls back to itch-dl). Raises on a
    network/API error. Runs synchronously — call from a worker thread."""
    game_id, key_id = _owned_key_for_game(game, api_key)
    if not game_id or not key_id:
        return None  # not owned / no download key — let the caller fall back
    data = _api_get(f"/games/{game_id}/uploads", api_key,
                    params={"download_key_id": key_id})
    raw = [u for u in ((data or {}).get("uploads") or []) if u.get("id")]
    if not raw:
        return None
    # Newest build first (CSpect3_1_4_0 > CSpect3_1_3_0 > CSpect3_0_15_2).
    raw.sort(key=lambda u: _version_sort_key(u.get("filename") or ""),
             reverse=True)
    uploads = []
    for u in raw:
        filename = u.get("filename") or f"upload-{u['id']}"
        uploads.append({
            "id": u["id"],
            "filename": filename,
            "size": u.get("size"),
            # _version_stem, not splitext: on a DOTTED version splitext
            # takes the last component for an extension, so an
            # extension-less "zxnextremote-1.2.5" became
            # "zxnextremote-1.2" and its patch digit was lost - the
            # very trap _version_stem exists for (9.7.19).
            "version_name": _version_stem(filename),
            "version_key": cspect_version_key(filename),
        })
    return game_id, key_id, uploads


def _creator_game_id(game, api_key):
    """Resolve *game* to the id of one of the account's OWN projects, or
    ``None``. A dict fresh from :func:`created_games` already carries the id;
    a minimal ``{"url": ...}`` dict (the update checks build those) is matched
    against the creator listing by canonical URL."""
    gid = str((game or {}).get("id") or "").strip()
    if gid.isdigit():          # a public list's game has 'author/game' there
        return gid
    want = _canonical_itch_url((game or {}).get("url"))
    if not want:
        return None
    try:
        for g in created_games(api_key):
            if _canonical_itch_url(g.get("url")) == want:
                return g.get("id") or None
    except Exception:
        return None
    return None


def list_creator_uploads(game, api_key):
    """:func:`list_owned_uploads`, for the account's OWN project.

    A creator holds no download key for their own game - owned-keys will
    never list it, and an UNPUBLISHED draft has no public page at all - but
    ``GET /games/{id}/uploads`` answers the authenticated creator directly
    (it is what the itch.io dashboard uses). Returns ``(game_id, None,
    uploads)`` - the ``None`` download key flows through the download step,
    which omits it from the URL - or ``None`` when the game is not one of
    this account's projects / lists no uploads."""
    game_id = _creator_game_id(game, api_key)
    if not game_id:
        return None
    data = _api_get(f"/games/{game_id}/uploads", api_key)
    raw = [u for u in ((data or {}).get("uploads") or []) if u.get("id")]
    if not raw:
        return None
    raw.sort(key=lambda u: _version_sort_key(u.get("filename") or ""),
             reverse=True)
    uploads = []
    for u in raw:
        filename = u.get("filename") or f"upload-{u['id']}"
        uploads.append({
            "id": u["id"],
            "filename": filename,
            "size": u.get("size"),
            # _version_stem, not splitext: on a DOTTED version splitext
            # takes the last component for an extension, so an
            # extension-less "zxnextremote-1.2.5" became
            # "zxnextremote-1.2" and its patch digit was lost - the
            # very trap _version_stem exists for (9.7.19).
            "version_name": _version_stem(filename),
            "version_key": cspect_version_key(filename),
        })
    return game_id, None, uploads


def list_installable_uploads(game, api_key):
    """The install flows' front door: owned uploads when the account holds a
    download key, else the creator listing for the account's own projects.
    Same ``(game_id, key_id, uploads)`` / ``None`` contract - key_id is
    ``None`` on the creator path."""
    listed = list_owned_uploads(game, api_key)
    if listed is not None:
        return listed
    return list_creator_uploads(game, api_key)


def download_owned_upload(game, api_key, dest_dir, upload, key_id,
                          log_cb=None, progress_cb=None):
    """Download one specific *upload* dict (from :func:`list_owned_uploads`) of an
    owned item straight from the itch.io API.

    The file is saved under ``<dest>/<author>/<game>/files/`` so the existing
    post-install extract step unpacks it into a build-numbered folder and the
    emulator scan can discover it. Returns ``(True, message)``. *progress_cb*
    (``progress_cb(read, total)``), when given, is forwarded to the byte stream
    so callers can show download progress. Runs synchronously — call from a
    worker thread."""
    def _log(line):
        if log_cb:
            try:
                log_cb(line)
            except Exception:
                pass

    filename = upload.get("filename") or f"upload-{upload['id']}"
    author, slug = _author_slug_from_url((game or {}).get("url"))
    files_dir = os.path.join(dest_dir, author, slug, "files")
    os.makedirs(files_dir, exist_ok=True)
    zip_path = os.path.join(files_dir, filename)

    _log(f"Fetching {filename} …")
    _download_api_upload(upload["id"], key_id, api_key, zip_path,
                         log_cb=log_cb, progress_cb=progress_cb)
    return True, f"Installed to {os.path.join(dest_dir, author, slug)}"


def install_via_api(game, api_key, dest_dir, log_cb=None, progress_cb=None,
                    upload=None, key_id=None):
    """Download an *owned* itch.io item straight from the itch.io API, bypassing
    the Cloudflare-blocked game-page scrape that itch-dl relies on.

    Returns ``(ok, message)`` when the item is owned (so the API path applies),
    or ``None`` when it isn't among the user's owned keys — signalling the caller
    to fall back to itch-dl. By default the newest upload (by version-sorted
    filename) is downloaded; pass *upload* (a dict from :func:`list_owned_uploads`
    — and, ideally, its *key_id*) to download a specific version the user chose
    instead. *progress_cb* (``progress_cb(read, total)``), when given, is
    forwarded to the byte stream so callers can show download progress."""
    def _log(line):
        if log_cb:
            try:
                log_cb(line)
            except Exception:
                pass

    # When the caller already picked an upload we still need a download key; only
    # re-fetch the listing when we have to choose the newest ourselves.
    if upload is None or not key_id:
        listed = list_owned_uploads(game, api_key)
        if listed is None:
            # No listing available. If a specific upload was requested but the
            # item isn't owned, surface that; otherwise let the caller fall back.
            if upload is not None:
                return False, "itch.io returned no download key for this item."
            return None
        _game_id, key_id, uploads = listed
        if upload is None:
            upload = uploads[0]  # newest/highest version

    _log("Downloading via the itch.io API (bypassing the Cloudflare page block)…")
    return download_owned_upload(game, api_key, dest_dir, upload, key_id,
                                 log_cb=log_cb, progress_cb=progress_cb)


# ── CSpect startup update check (itch.io) ──────────────────────────────────

def latest_cspect_upload(api_key, game=None, discard_words=(), discarded=None):
    """Look up the newest CSpect build available to this itch.io account.

    *discard_words* (9.7.58, Settings -> "CSpect - Discard Beta or Patreons,
    Builders updates") drops, exactly as the beta rule below does, every
    upload whose file or version name carries one of the words - the
    password-protected Patreons / Builders builds most accounts cannot
    install. Dropped from the LIST, so the newest build left is what the
    caller compares and what the install downloads. *discarded*, when a
    list, receives the version names dropped for that reason (newest
    first), so the caller can say what it skipped; the always-on beta rule
    reports nothing, as before.

    Builds a minimal game dict from :data:`CSPECT_ITCH_URL` (unless *game* is
    supplied) and reuses :func:`list_owned_uploads` — CSpect exposes several
    builds at once, so this walks the full version list and reports the newest
    (index 0). **BETA builds are invisible to the updater**: any upload with
    "beta" (case-insensitive) in its file or version name is dropped before
    the newest is picked, so a pre-release is never offered as an update —
    while a stable build listed alongside it still is. Returns a dict
    describing the newest non-beta upload plus the (beta-free) list::

        {"game", "game_id", "key_id", "uploads",
         "filename", "version_name", "version_key"}

    or ``None`` when the account doesn't own CSpect / has no download key / the
    API lists no (non-beta) uploads (the caller then skips the update check
    quietly). Raises on a network/API error so the caller can log the reason.
    Runs synchronously — call from a worker thread."""
    game = game or {"url": CSPECT_ITCH_URL, "title": "CSpect"}
    listed = list_owned_uploads(game, api_key)
    if listed is None:
        return None  # not owned / no download key / no uploads
    game_id, key_id, uploads = listed
    # The install path downloads uploads[0] (exactly what the prompt named),
    # so the betas must be filtered OUT OF THE LIST, not merely skipped over
    # when choosing "newest" — otherwise the prompt and the download could
    # disagree about which build is meant.
    uploads = [u for u in uploads
               if "beta" not in (u.get("filename") or "").lower()
               and "beta" not in (u.get("version_name") or "").lower()]
    words = [str(w).lower() for w in (discard_words or ()) if w]
    if words:
        kept = []
        for u in uploads:
            names = ((u.get("filename") or "").lower(),
                     (u.get("version_name") or "").lower())
            if any(w in n for w in words for n in names):
                if discarded is not None:
                    discarded.append(u.get("version_name")
                                     or u.get("filename") or "")
            else:
                kept.append(u)
        uploads = kept
    if not uploads:
        return None  # only BETA (or discarded) builds listed — nothing to offer
    newest = uploads[0]
    return {
        "game": game,
        "game_id": game_id,
        "key_id": key_id,
        "uploads": uploads,
        "filename": newest["filename"],
        "version_name": newest["version_name"],
        "version_key": newest["version_key"],
    }


def install_cspect_update(game, api_key, dest_dir, log_cb=None, progress_cb=None,
                          upload=None, key_id=None):
    """Download a specific owned CSpect build from itch.io and extract it.

    Reuses :func:`install_via_api`, then extracts the downloaded archive into its
    build-numbered folder (``files/CSpect3_1_4_0/``) so the emulator scan can
    discover it. CSpect exposes several builds at once; by default the newest is
    fetched, but the caller can pass the *upload* dict (and its *key_id*) that the
    update check already identified so exactly that build is downloaded — no
    second version lookup, and no risk of a mismatch with what the user was told.
    Returns the full path to the extracted build folder. Raises ``RuntimeError``
    with a human-readable reason on any failure so the caller can surface it in
    the log. Runs synchronously — call from a worker thread."""
    def _log(line):
        if log_cb:
            try:
                log_cb(line)
            except Exception:
                pass

    result = install_via_api(game, api_key, dest_dir,
                             log_cb=log_cb, progress_cb=progress_cb,
                             upload=upload, key_id=key_id)
    if result is None:
        raise RuntimeError(
            "this itch.io account does not own CSpect (no download key was "
            "found), so it can't be downloaded via the API.")
    ok, msg = result
    if not ok:
        raise RuntimeError(msg)

    install_dir = installed_path(game, dest_dir)
    if not install_dir:
        author, slug = _author_slug_from_url((game or {}).get("url"))
        install_dir = os.path.join(dest_dir, author, slug)
    # include_extracted=True: the archive we just downloaded is the newest one,
    # and re-extracting an already-present folder is a harmless overwrite.
    zips = find_extractable_zips(install_dir, include_extracted=True)
    if not zips:
        raise RuntimeError(
            f"the CSpect archive was downloaded but could not be located under "
            f"{install_dir} to extract.")
    newest = zips[0]
    _log(f"Extracting {os.path.basename(newest)} …")
    extracted = extract_zip(newest)
    return extracted


def latest_zxnextremote_upload(api_key, game=None):
    """:func:`latest_cspect_upload`, for the user's own ZX Next Remote page.

    Same shape and same BETA filter, one difference: the lookup goes through
    :func:`list_installable_uploads`, because the maintainer's own account
    reaches the page as its CREATOR (no download key - a draft is not even
    ownable) while anyone else who grabbed it holds an ordinary owned key.
    ``key_id`` is ``None`` on the creator path and the download step omits
    it. Returns the newest-upload dict or ``None`` (nothing to offer)."""
    game = game or {"url": ZXNEXTREMOTE_ITCH_URL, "title": "ZX Next Remote"}
    listed = list_installable_uploads(game, api_key)
    if listed is None:
        return None
    game_id, key_id, uploads = listed
    uploads = [u for u in uploads
               if "beta" not in (u.get("filename") or "").lower()
               and "beta" not in (u.get("version_name") or "").lower()]
    if not uploads:
        return None
    # The listing sort (_version_sort_key -> build_version_key) is shared
    # with CSpect and keys off whatever digits a name carries. This list
    # is KNOWN to be ZX Next Remote, so order it by the validated version:
    # uploads[0] is what every "is there a newer one?" check reads as the
    # newest and what the version picker preselects, and an upload named
    # zxnextremote-zxnextremote-1.1.8.zip pinned that slot - hiding 1.2.0
    # from the check for good (9.7.19).
    uploads = sorted(uploads, key=lambda u: zxnextremote_sort_key(
        u.get("filename") or ""), reverse=True)
    newest = uploads[0]
    return {
        "game": game,
        "game_id": game_id,
        "key_id": key_id,
        "uploads": uploads,
        "filename": newest["filename"],
        "version_name": newest["version_name"],
        "version_key": newest["version_key"],
    }


def latest_qlnextremote_upload(api_key, game=None):
    """:func:`latest_zxnextremote_upload`, for the QL port's own itch.io
    page: the same creator-path lookup and BETA filter, the uploads ordered
    by the validated ``qlnextremote-X.Y.Z`` version (the ZXNR key reads no
    version out of a QL package name, so it could not order these)."""
    game = game or {"url": QLNEXTREMOTE_ITCH_URL, "title": "QLNextRemote"}
    listed = list_installable_uploads(game, api_key)
    if listed is None:
        return None
    game_id, key_id, uploads = listed
    uploads = [u for u in uploads
               if "beta" not in (u.get("filename") or "").lower()
               and "beta" not in (u.get("version_name") or "").lower()]
    if not uploads:
        return None
    uploads = sorted(uploads, key=lambda u: qlnextremote_sort_key(
        u.get("filename") or ""), reverse=True)
    newest = uploads[0]
    return {
        "game": game,
        "game_id": game_id,
        "key_id": key_id,
        "uploads": uploads,
        "filename": newest["filename"],
        "version_name": newest["version_name"],
        "version_key": newest["version_key"],
    }


def install_zxnextremote_update(game, api_key, dest_dir, upload, key_id=None,
                                log_cb=None, progress_cb=None):
    """Download one specific ZX Next Remote build and extract it into its
    version folder (``files/zxnextremote-1.0.2/``).

    The CSpect twin routes through :func:`install_via_api`, which re-derives
    an owned key - a dead end for the creator path - so this one calls
    :func:`download_owned_upload` directly with whatever *key_id* the lookup
    produced (``None`` = creator). The extract step is the shared one, so
    each build keeps its own folder side by side - the layout the future
    send-via-NextSync automation reads. Returns the extracted folder path;
    raises ``RuntimeError`` with a readable reason on failure.

    ONE install at a time (``ZXNR_INSTALL_LOCK``): the Settings tab's updater
    and the HTTP bridge's ``/u/update`` (a Next asking for the newer build,
    zxnu_browse.ZxnrUpdateSource) both come through here, for the same zip
    in the same folder, and two writers of one file leave a broken archive.
    The second waits for the first."""
    with ZXNR_INSTALL_LOCK:
        return _install_zxnextremote_update(
            game, api_key, dest_dir, upload, key_id, log_cb, progress_cb)


#: Held for a whole ZX Next Remote package install (download and extract).
#: Re-entrant: zxnu_browse takes it around its own "is it on the PC by now?"
#: check and the install that follows.
ZXNR_INSTALL_LOCK = threading.RLock()


def _install_zxnextremote_update(game, api_key, dest_dir, upload, key_id,
                                 log_cb, progress_cb):
    """install_zxnextremote_update's work, the lock held."""
    def _log(line):
        if log_cb:
            try:
                log_cb(line)
            except Exception:
                pass

    ok, msg = download_owned_upload(game, api_key, dest_dir, upload, key_id,
                                    log_cb=log_cb, progress_cb=progress_cb)
    if not ok:
        raise RuntimeError(msg)
    install_dir = installed_path(game, dest_dir)
    if not install_dir:
        author, slug = _author_slug_from_url((game or {}).get("url"))
        install_dir = os.path.join(dest_dir, author, slug)
    zips = find_extractable_zips(install_dir, include_extracted=True)
    if not zips:
        raise RuntimeError(
            f"the ZX Next Remote archive was downloaded but could not be "
            f"located under {install_dir} to extract.")
    # Extract exactly the build that was fetched, not merely the newest on
    # disk - the user may deliberately have picked an older version.
    want = (upload.get("filename") or "").lower()
    chosen = next((z for z in zips
                   if os.path.basename(z).lower() == want), zips[0])
    _log(f"Extracting {os.path.basename(chosen)} …")
    return extract_zip(chosen)


def manual_install_zip(game, zip_path, dest_dir):
    """Install a manually-downloaded itch.io ``.zip`` (the browser fallback used
    when the automated download is Cloudflare-blocked).

    Copies *zip_path* into the item's ``<dest>/<author>/<game>/files/`` folder —
    the same layout an API / itch-dl install uses, so ``installed_path`` and the
    emulator scan find it — then extracts it into a build-numbered subfolder
    (via :func:`extract_zip`). Returns the extracted directory path."""
    author, slug = _author_slug_from_url((game or {}).get("url"))
    files_dir = os.path.join(dest_dir, author, slug, "files")
    os.makedirs(files_dir, exist_ok=True)
    target = os.path.join(files_dir, os.path.basename(zip_path))
    if os.path.abspath(zip_path) != os.path.abspath(target):
        import shutil
        shutil.copy2(zip_path, target)
    return extract_zip(target)


def install_game(game, api_key, dest_dir, log_cb=None, timeout=3600):
    """Download/install a single game into *dest_dir*.

    Prefers the itch.io API (works for owned items, and bypasses the Cloudflare
    bot challenge that now blocks itch-dl's page scrape); falls back to itch-dl
    for items the user doesn't own. Returns ``(ok, message)``. *log_cb*, when
    given, receives streamed output lines so the UI can show progress. Runs
    synchronously — call from a worker thread."""
    api_key = (api_key or "").strip()
    game_url = (game or {}).get("url") or ""
    if not api_key:
        return False, "No API key configured."
    if not game_url:
        return False, "This item has no itch.io URL to install."
    os.makedirs(dest_dir, exist_ok=True)

    def _log(line):
        if log_cb:
            try:
                log_cb(line)
            except Exception:
                pass

    # 1) Preferred: the itch.io API. itch-dl scrapes the game page, which itch.io
    #    now Cloudflare-blocks (HTTP 403), but the API is unaffected — so this is
    #    what actually restores installs for owned items (e.g. CSpect).
    try:
        api_result = install_via_api(game, api_key, dest_dir, log_cb=_log)
    except Exception as exc:
        _log(f"itch.io API download failed: {exc}")
        api_result = (False, f"itch.io API download failed: {exc}")
    if api_result is not None:
        ok, msg = api_result
        if ok and not _download_produced_files(game, dest_dir):
            return False, ITCHIO_BLOCKED_MSG
        return ok, msg

    # 2) Not owned: fall back to itch-dl. In a PyInstaller-frozen build,
    #    sys.executable is the GUI exe (a "-m itch_dl" subprocess would relaunch
    #    the app), so itch-dl is driven in-process there; the source/venv build
    #    uses the isolated subprocess path.
    if getattr(sys, "frozen", False):
        _log("Running bundled itch-dl in-process (frozen build)…")
        ok, msg = _install_in_process(game_url, api_key, dest_dir, log_cb=_log)
    else:
        ok, msg = _run_itchdl_subprocess(game_url, api_key, dest_dir, _log, timeout)

    # Backstop: itch-dl can report success (exit 0 / no return) while itch.io
    # blocked the actual download, leaving an empty game folder. If nothing
    # landed on disk, override the phantom success with a clear message.
    if ok and not _download_produced_files(game, dest_dir):
        return False, ITCHIO_BLOCKED_MSG
    return ok, msg


def _run_itchdl_subprocess(game_url, api_key, dest_dir, _log, timeout):
    """Run itch-dl as a subprocess (source/venv build) and return ``(ok, msg)``.

    Tries ``python -m itch_dl`` first, then the ``itch-dl`` console script.
    Because itch-dl exits 0 even when a game download fails, the captured output
    is scanned for a failure report before success is declared."""
    attempts = [
        _itchdl_command(game_url, api_key, dest_dir),
        ["itch-dl", game_url, "--api-key", api_key, "--download-to", dest_dir],
    ]
    last_err = ""
    for cmd in attempts:
        _log(f"$ {' '.join(c if c != api_key else '***' for c in cmd)}")
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout,
            )
        except FileNotFoundError as exc:
            last_err = str(exc)
            continue
        except subprocess.TimeoutExpired:
            return False, "itch-dl timed out."
        out = (proc.stdout or "") + (proc.stderr or "")
        for ln in out.splitlines():
            _log(ln)
        # itch-dl exits 0 even when a game fails to download (it just prints
        # "Download failed for …"), so check the output before trusting success.
        fail = _itchdl_failure_from_output(out)
        if fail:
            return False, fail
        if proc.returncode == 0:
            return True, f"Installed to {dest_dir}"
        # A non-zero exit is a real failure (not a missing executable): stop.
        return False, f"itch-dl exited with code {proc.returncode}"
    return False, f"Could not launch itch-dl: {last_err}"


def installed_path(game, dest_dir):
    """Best-effort path to where *game* appears to be downloaded under
    *dest_dir*. itch-dl lays files out per game/author, so we look for a
    directory whose name matches the game slug or title (case-insensitive).
    Returns the matched directory path, or None if not found."""
    if not dest_dir or not os.path.isdir(dest_dir):
        return None
    slug = _game_slug(game).lower()
    title = re.sub(r"[^a-z0-9]+", "-", ((game or {}).get("title") or "").lower()).strip("-")
    wanted = {s for s in (slug, title) if s}
    if not wanted:
        return None
    try:
        for root, dirs, _files in os.walk(dest_dir):
            # Limit recursion depth to keep this cheap.
            depth = root[len(dest_dir):].count(os.sep)
            if depth >= 3:
                dirs[:] = []
                continue
            for d in dirs:
                norm = re.sub(r"[^a-z0-9]+", "-", d.lower()).strip("-")
                if norm in wanted or any(w and w in norm for w in wanted):
                    return os.path.join(root, d)
    except Exception:
        return None
    return None


def installed_status(game, dest_dir):
    """True when *game* appears to be already downloaded under *dest_dir*."""
    return installed_path(game, dest_dir) is not None


def installed_dir_names(dest_dir):
    """Return the set of normalised directory names found under *dest_dir*
    (same depth-limited walk and normalisation as :func:`installed_path`).

    Computed once and matched against many games with :func:`entry_installed`,
    this lets a gallery flag every installed cell without re-walking the
    downloads tree per item."""
    names = set()
    if not dest_dir or not os.path.isdir(dest_dir):
        return names
    try:
        for root, dirs, _files in os.walk(dest_dir):
            depth = root[len(dest_dir):].count(os.sep)
            if depth >= 3:
                dirs[:] = []
                continue
            for d in dirs:
                names.add(re.sub(r"[^a-z0-9]+", "-", d.lower()).strip("-"))
    except Exception:
        return names
    return names


def entry_installed(game, dir_names):
    """True when *game* matches one of the pre-scanned *dir_names* (from
    :func:`installed_dir_names`). Mirrors :func:`installed_path`'s slug/title
    matching, but against a cached name set instead of a fresh disk walk."""
    if not dir_names:
        return False
    slug = _game_slug(game).lower()
    title = re.sub(r"[^a-z0-9]+", "-", ((game or {}).get("title") or "").lower()).strip("-")
    wanted = {s for s in (slug, title) if s}
    if not wanted:
        return False
    for norm in dir_names:
        if norm in wanted or any(w and w in norm for w in wanted):
            return True
    return False


# ── post-install zip extraction ────────────────────────────────────────────
#
# itch-dl lays a downloaded item's payload out under a ``files`` directory. Some
# ZX tools (CSpect in particular) ship their build as one or more .zip archives
# in there which still need extracting before use. After an install we look for
# such archives and extract each into a subfolder named after the archive (so
# ``files/CSpect3_1_4_0.zip`` → ``files/CSpect3_1_4_0/…``).

def _zip_target_dir(zip_path):
    """The folder a *zip_path* should be extracted into: a sibling directory
    named after the archive without its ``.zip`` suffix."""
    stem = os.path.splitext(os.path.basename(zip_path))[0]
    return os.path.join(os.path.dirname(zip_path), stem)


def _version_sort_key(zip_path):
    """Natural-order key for a zip path so versioned names sort numerically
    (``CSpect3_1_4_0`` > ``CSpect3_1_3_0`` > ``CSpect3_0_15_2``) rather than
    lexically.

    Delegates to :func:`zxnu_config.build_version_key`, which ranks the
    version DIGITS ahead of the surrounding text. This used to be a private
    third copy of the plain token split, and it decided which UPLOAD itch.io
    listed as the newest: a release uploaded as
    ``zxnextremote-zxnextremote-1.1.8.zip`` sorted above
    ``zxnextremote-1.2.0.zip`` purely on its longer text prefix, so
    ``uploads[0]`` — the build every "is there a newer one?" check compares
    against — was the older one, and 1.2.0 was invisible on the remote side
    exactly as it was on the installed side (9.7.19). One key, both sides."""
    return build_version_key(os.path.basename(zip_path))


def find_extractable_zips(install_dir, include_extracted=False):
    """Return a list of ``.zip`` paths found in any ``files`` subfolder under
    *install_dir*, sorted newest/highest version first (so the latest build is
    the default selection when several are offered).

    By default archives that have already been extracted (their target subfolder
    exists) are skipped, so callers can re-run this without re-prompting. Pass
    *include_extracted* to list every archive regardless."""
    zips = []
    if not install_dir or not os.path.isdir(install_dir):
        return zips
    for root, _dirs, files in os.walk(install_dir):
        if os.path.basename(root).lower() != "files":
            continue
        for f in files:
            if not f.lower().endswith(".zip"):
                continue
            zp = os.path.join(root, f)
            if include_extracted or not os.path.isdir(_zip_target_dir(zp)):
                zips.append(zp)
    try:
        return sorted(zips, key=_version_sort_key, reverse=True)
    except TypeError:
        # Mixed int/str tokens at the same position (unusual, heterogeneous
        # names) can't be compared; fall back to a plain descending sort.
        return sorted(zips, reverse=True)


def extract_zip(zip_path):
    """Extract *zip_path* into a subfolder named after the archive and return
    that folder's path. Raises on a bad/unreadable archive — callers run this on
    a worker thread and surface errors in the UI."""
    target = _zip_target_dir(zip_path)
    os.makedirs(target, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(target)
    return target
