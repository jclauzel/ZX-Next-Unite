#!/usr/bin/env python3
"""Probe-Catalogue.py - the Unite! tab's lists without the tab (stage 0d of the Unite! browser plan).

Question: can "Latest", "Random" and "Search" be produced from zxnu_api's fetchers and parsers alone, with
no Qt widget and no tab, and how long does each take?

    latest()        the tab's Latest: GetIt, ZXDB and zxArt (itch.io is left out: it needs the user's key)
    random_page()   the tab's Random: a random page of each source, shuffled inside each source
    search(q)       the tab's Search: three characters at least

Each returns a Catalogue: a list of plain dicts in the tab's default order ("GetIt first", then ZXDB, then
zxArt; entries known to have no picture last), with the per-source flags on `.sources`. A source that
fails or times out is a flag there, never an empty result that looks like an answer.

    python -B extra/unite-browser/Probe-Catalogue.py latest --json latest.json
    python -B extra/unite-browser/Probe-Catalogue.py search santa --json -
    python -B extra/unite-browser/Probe-Catalogue.py measure --save <folder outside the repo>

It makes the same public, read-only GET requests the app makes, through zxnu_api (the app's User-Agent and
retries). It imports no pane module and creates no Qt application. Nothing here is part of the app.

What it mirrors (the tab's code is closures inside the pane builders, so the request lines and the merge
rule are written again here; each function names its origin):
    zxnu_unite_pane.py   allinone_on_latest / _on_random / _on_search, _allinone_collect
    zxnu_getit_pane.py   getit_run_search, getit_on_random, _getit_thumb_fetch
    zxnu_zxdb_pane.py    zxdb_run_search ("games" mode), zxdb_run_random, zxdb_run_latest, _zxdb_thumb_fetch
    zxnu_zxart_pane.py   zxart_run_search ("prods" mode), zxart_on_random, _zxart_has_image
"""
import argparse
import json
import os
import random
import sys
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
if REPO in sys.path:
    sys.path.remove(REPO)
sys.path.insert(0, REPO)                      # this checkout's modules, not another checkout's

import zxnu_api as api                        # noqa: E402
import zxnu_config as cfg                     # noqa: E402

SOURCES = ("getit", "zxdb", "zxart")          # the tab's default order: "GetIt first class"
LABELS = {"getit": "GetIt", "zxdb": "ZXDB", "zxart": "zxArt"}
SOURCE_TIMEOUT = 30.0                         # the tab's own watchdog is 30 s (zxnu_unite_pane.py:766)
LOOKUP_WORKERS = 4
ZXDB_LATEST_TAB = "/search?"                  # what the tab asks (zxnu_zxdb_pane.py:1254)
ZXDB_LATEST_WORKS = "/search/?"               # what answered on 2026-12-04 (see _zxdb_latest)
ZXDB_LATEST_FALLBACK = True
_zxdb_latest_path = ZXDB_LATEST_TAB

_tls = threading.local()
_real_urlopen = urllib.request.urlopen


def _counting_urlopen(*args, **kwargs):
    """urlopen, counting the requests of the thread that set `_tls.count` (see _run_source)."""
    count = getattr(_tls, "count", None)
    if count is not None:
        count[0] += 1
    return _real_urlopen(*args, **kwargs)


def install_request_counter():
    """Count HTTP requests per source. zxnu_api calls urllib.request.urlopen by that name."""
    urllib.request.urlopen = _counting_urlopen


class Catalogue(list):
    """The merged list, with what each source said: .sources[name] = {ok, flag, count, seconds, ...}."""

    def __init__(self, entries=(), mode="", query="", sources=None, seconds=0.0):
        super().__init__(entries)
        self.mode = mode
        self.query = query
        self.sources = sources or {}
        self.seconds = seconds

    def as_json(self):
        return {"mode": self.mode, "query": self.query, "seconds": round(self.seconds, 3),
                "sources": self.sources, "entries": list(self)}


# --- GetIt (zxnu_getit_pane.py:574-590 and 696-712) ---------------------------------------------------

def _getit_list(query="", offset=0):
    path = "/f?s=" + (urllib.parse.quote(query.lower()) if query else "")
    if offset > 0:
        path += f"&o={offset}"
    entries, total, _page, _pages = api.getit_parse_file_list(api.getit_fetch(path))
    return entries, total


def _getit_latest():
    return _getit_list()[0]


def _getit_search(query):
    return _getit_list(query)[0]


def _getit_random():
    _entries, total = _getit_list()
    pages = max(1, (total + cfg.GETIT_PAGE_SIZE - 1) // cfg.GETIT_PAGE_SIZE) if total else 1
    page = random.randint(1, pages)
    # For page 1 the tab asks the same list a second time; the probe keeps the first answer.
    entries = _getit_list(offset=(page - 1) * cfg.GETIT_PAGE_SIZE)[0] if page > 1 else list(_entries)
    random.shuffle(entries)
    return entries


# --- ZXDB (zxnu_zxdb_pane.py:1000-1025, 1163-1202, 1247-1261) -----------------------------------------

def _zxdb_params(sort):
    return urllib.parse.urlencode({"size": str(cfg.ZXDB_PAGE_SIZE), "offset": "0", "mode": "compact",
                                   "sort": sort, "contenttype": "SOFTWARE"})


def _zxdb_latest():
    """The tab's request is /search?... (zxnu_zxdb_pane.py:1254). On 2026-12-04 the API answered it with
    its catch-all (HTTP 200, text/html, "Hello World! api-v5 catch all"), which is not JSON: the tab's
    Latest then has no ZXDB entries. /search/?... (a slash before the query) answered the list. With
    ZXDB_LATEST_FALLBACK the probe asks that one when the tab's own request is not JSON, and says so."""
    global _zxdb_latest_path
    try:
        payload = api.zxdb_fetch_json(_zxdb_latest_path + _zxdb_params("date_desc"))
    except ValueError:                        # json.JSONDecodeError: the catch-all text
        if not ZXDB_LATEST_FALLBACK or _zxdb_latest_path == ZXDB_LATEST_WORKS:
            raise
        _zxdb_latest_path = ZXDB_LATEST_WORKS
        _tls.note = f"the tab's own request {ZXDB_LATEST_TAB}... was not JSON; {ZXDB_LATEST_WORKS}... was used"
        payload = api.zxdb_fetch_json(_zxdb_latest_path + _zxdb_params("date_desc"))
    return api.zxdb_parse_search(payload)[0]


def _zxdb_search(query):
    path = f"/search/titles/{urllib.parse.quote(query)}?" + _zxdb_params("rel_desc")
    return api.zxdb_parse_search(api.zxdb_fetch_json(path))[0]


def _zxdb_random():
    # The pane parses this answer inline (zxnu_zxdb_pane.py:1163-1202); zxdb_parse_search reads the same
    # envelope and gives the same fields.
    return api.zxdb_parse_search(api.zxdb_fetch_json(f"/entries/random/{cfg.ZXDB_PAGE_SIZE}"))[0]


# --- zxArt (zxnu_zxart_pane.py:1247-1278, 1389-1424) --------------------------------------------------

def _zxart_page(offset=0):
    path = (f"/export:zxProd/language:{cfg._zxart_lang()}/start:{offset}"
            f"/limit:{cfg.ZXART_PAGE_SIZE}/order:date,desc")
    return api.zxart_parse_prod_list(api.zxart_fetch_json(path))


def _zxart_latest():
    return _zxart_page()[0]


def _zxart_search(query):
    return api.zxart_client_search(query)[0]


def _zxart_random():
    _entries, total = _zxart_page()
    total = max(1, int(total or 1))
    pages = max(1, (total + cfg.ZXART_PAGE_SIZE - 1) // cfg.ZXART_PAGE_SIZE)
    entries = _zxart_page((random.randint(1, pages) - 1) * cfg.ZXART_PAGE_SIZE)[0]
    random.shuffle(entries)
    return entries


def _zxart_has_image(entry):
    """zxnu_zxart_pane.py:632-640 (the only source whose list says there is no picture)."""
    return any(u for u in ((entry.get("_source") or {}).get("imagesUrls") or []))


# --- one plain dict per entry -------------------------------------------------------------------------

def zxdb_picture_request(eid):
    """The one request that tells a ZXDB entry's picture (zxnu_zxdb_pane.py:291)."""
    return f"{cfg.ZXDB_BASE_URL}/entries/{urllib.parse.quote(str(eid))}"


def _plain(source, e, names):
    out = {"source": source, "id": str(e.get("id") or ""), "title": str(e.get("title") or ""),
           "author": "", "category": "", "size": "", "year": "", "rating": None, "machine": "",
           "picture_url": None, "has_picture": None, "picture_needs_request": False,
           "picture_request": None, "download_offered": False}
    if source == "getit":
        # The picture's address is known from the id; whether a picture is THERE is learnt by asking for
        # it (the tab treats GetIt and ZXDB as "has a picture" until the fetch says otherwise).
        out.update(author=e.get("author", ""), category=e.get("category", ""), size=e.get("size", ""),
                   picture_url=f"{cfg.GETIT_BASE_URL}/nx/{out['id']}/i/", download_offered=True)
    elif source == "zxdb":
        out.update(author=e.get("author", ""), category=e.get("genre", ""), year=e.get("year", ""),
                   machine=e.get("machine", ""), picture_needs_request=True,
                   picture_request="GET " + zxdb_picture_request(out["id"]),
                   download_offered=bool(cfg.ZX_NEXT_UNITE_ZXDB_ENABLE_DOWNLOAD_BUTTONS))
    else:
        src = e.get("_source") or {}
        urls = [u for u in (src.get("imagesUrls") or []) if u]
        votes = src.get("votes")
        try:
            rating = float(votes) if votes not in (None, "", 0, "0") else None
        except (TypeError, ValueError):
            rating = None
        # The list gives ids, not names: the tab resolves them with one request per id, and a page
        # scrape when there is no publisher id (_zxart_prefetch_names_for_entries). Without that the
        # only text is the hint ("2 group(s)").
        author = api._zxart_author_col_cached(e)[0] if names else ""
        out.update(author=author, author_hint=e.get("author", ""), category=e.get("genre", ""),
                   year=e.get("year", ""), machine=e.get("machine", ""), rating=rating,
                   picture_url=urls[0] if urls else None, has_picture=bool(urls),
                   picture_count=len(urls),
                   download_offered=bool(cfg.ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS))
    return out


def _run_source(name, fn, names, box):
    _tls.count = count = [0]
    _tls.note = ""
    t0 = time.perf_counter()
    info = {"ok": False, "flag": "", "note": "", "count": 0, "seconds": 0.0, "requests": 0}
    try:
        raw = fn()
        info["note"] = _tls.note
        info["list_seconds"] = round(time.perf_counter() - t0, 3)
        info["list_requests"] = count[0]
        if name == "zxart" and names:
            api._zxart_prefetch_names_for_entries(raw)
        info.update(ok=True, count=len(raw))
        box["entries"] = [_plain(name, e, names) for e in raw if isinstance(e, dict)]
    except Exception as exc:                  # a failed question is never read as an answer
        info["flag"] = f"failed: {type(exc).__name__}: {exc}"
    info["seconds"] = round(time.perf_counter() - t0, 3)
    info["requests"] = count[0]
    box["info"] = info


def _fan_out(mode, query, actions, names, timeout):
    """The three sources in parallel threads, as the tab does, then the tab's merge rule."""
    t0 = time.perf_counter()
    boxes, threads = {}, {}
    for name in SOURCES:
        boxes[name] = {}
        threads[name] = threading.Thread(target=_run_source, args=(name, actions[name], names, boxes[name]),
                                         name=f"probe-{name}", daemon=True)
        threads[name].start()
    deadline = t0 + timeout
    merged, sources = [], {}
    for name in SOURCES:
        threads[name].join(max(0.0, deadline - time.perf_counter()))
        info = boxes[name].get("info")
        if info is None:                      # still running: it is late, not empty
            info = {"ok": False, "flag": f"timeout after {timeout:g} s", "count": 0,
                    "seconds": round(time.perf_counter() - t0, 3), "requests": 0}
        sources[name] = info
        if info["ok"]:
            merged.extend(boxes[name].get("entries") or [])
    # _allinone_order_image_first: a stable partition, known-imageless entries last.
    merged = [e for e in merged if e["has_picture"] is not False] + \
             [e for e in merged if e["has_picture"] is False]
    return Catalogue(merged, mode, query, sources, time.perf_counter() - t0)


def latest(names=False, timeout=SOURCE_TIMEOUT):
    """The tab's Latest (allinone_on_latest, zxnu_unite_pane.py:848-882)."""
    return _fan_out("latest", "", {"getit": _getit_latest, "zxdb": _zxdb_latest, "zxart": _zxart_latest},
                    names, timeout)


def random_page(names=False, timeout=SOURCE_TIMEOUT):
    """The tab's Random (allinone_on_random, zxnu_unite_pane.py:815-841)."""
    return _fan_out("random", "", {"getit": _getit_random, "zxdb": _zxdb_random, "zxart": _zxart_random},
                    names, timeout)


def search(q, names=False, timeout=SOURCE_TIMEOUT):
    """The tab's Search (allinone_on_search, zxnu_unite_pane.py:613-718)."""
    q = (q or "").strip()
    if len(q) < cfg.SEARCH_MIN_CHARS:
        raise ValueError(f"a search needs {cfg.SEARCH_MIN_CHARS} characters at least")
    return _fan_out("search", q, {"getit": lambda: _getit_search(q), "zxdb": lambda: _zxdb_search(q),
                                  "zxart": lambda: _zxart_search(q)}, names, timeout)


# --- the ZXDB picture: one more request per entry -----------------------------------------------------

def zxdb_picture(eid, cache_dir=None, use_cache=True):
    """{'urls': [...], 'seconds': s, 'error': ''} for one ZXDB entry (the rule of _zxdb_thumb_fetch)."""
    path = os.path.join(cache_dir, f"zxdb-entry-{eid}.json") if cache_dir else None
    if path and use_cache and os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            return dict(json.load(f), cached=True)
    t0 = time.perf_counter()
    out = {"urls": [], "error": ""}
    try:
        detail = api.zxdb_parse_game_detail(api.zxdb_fetch_json(f"/entries/{urllib.parse.quote(str(eid))}"))
        shots = detail.get("screenshots") or []
        if not shots and detail.get("screenshot_url"):
            shots = [{"url": detail["screenshot_url"]}]
        out["urls"] = [s["url"] for s in shots if isinstance(s, dict) and s.get("url")]
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
    out["seconds"] = round(time.perf_counter() - t0, 3)
    if path and not out["error"]:
        os.makedirs(cache_dir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(out, f)
    return out


def zxdb_pictures(ids, cache_dir=None, use_cache=True, workers=LOOKUP_WORKERS):
    """Every id's picture, `workers` at a time: ({id: info}, wall seconds)."""
    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        infos = list(pool.map(lambda i: zxdb_picture(i, cache_dir, use_cache), ids))
    return dict(zip(ids, infos)), time.perf_counter() - t0


# --- the measurements ---------------------------------------------------------------------------------

def _row(label, run, cat):
    cells = []
    for name in SOURCES:
        s = cat.sources[name]
        cells.append(f"{s['seconds']:6.2f}s {s['count']:3d} {s['requests']:3d}rq" if s["ok"]
                     else f"{s['flag'][:19]:>19}")
    at_once = sum(1 for e in cat if e["picture_url"] and not e["picture_needs_request"])
    none = sum(1 for e in cat if e["has_picture"] is False)
    need = sum(1 for e in cat if e["picture_needs_request"])
    print(f"{label:14} {run:4}  {cells[0]}  {cells[1]}  {cells[2]}  {cat.seconds:6.2f}s {len(cat):4d} "
          f"{at_once:6d} {need:5d} {none:5d}")


def measure(runs, save_dir, pause):
    print(f"zxnu_api: {api.__file__}")
    print(f"User-Agent: {cfg.GETIT_USER_AGENT}; per-source timeout {SOURCE_TIMEOUT:g} s; "
          f"page sizes {cfg.GETIT_PAGE_SIZE} + {cfg.ZXDB_PAGE_SIZE} + {cfg.ZXART_PAGE_SIZE}")
    print()
    print("Wall time for each source (its thread), entries, HTTP requests; then the whole call.")
    print("'at once' = entries whose picture URL is known with no other request; 'ask' = one more request")
    print("each (ZXDB); 'none' = entries the list says have no picture (zxArt).")
    print(f"{'mode':14} {'run':4}  {'GetIt':^19}  {'ZXDB':^19}  {'zxArt':^19}  {'total':>7} {'n':>4} "
          f"{'atonce':>6} {'ask':>5} {'none':>5}")
    cases = [("latest", latest), ("random", random_page),
             ("search santa", lambda: search("santa")), ("search manic", lambda: search("manic"))]
    kept = {}
    global ZXDB_LATEST_FALLBACK, _zxdb_latest_path
    ZXDB_LATEST_FALLBACK = False              # first, Latest exactly as the tab asks it
    cat = latest()
    _row("latest as tab", "cold", cat)
    as_tab_flag = cat.sources["zxdb"]["flag"]
    ZXDB_LATEST_FALLBACK = True
    if as_tab_flag:
        _zxdb_latest_path = ZXDB_LATEST_WORKS  # the runs below time the request that answers
    time.sleep(pause)
    for label, fn in cases:
        for run in range(1, runs + 1):
            cat = fn()
            _row(label, "cold" if run == 1 else f"w{run - 1}", cat)
            kept[label] = cat
            time.sleep(pause)
    print()
    if as_tab_flag:
        print(f"latest as tab: ZXDB {as_tab_flag}")
        print(f"  The tab asks {cfg.ZXDB_BASE_URL}{ZXDB_LATEST_TAB}{_zxdb_params('date_desc')}")
        print(f"  and the API answers its catch-all text. The 'latest' rows above ask {ZXDB_LATEST_WORKS}...")
        print("  (a slash before the query), which answers the list.")
    else:
        print("latest as tab: ZXDB answered the tab's own request.")
    for label, cat in kept.items():
        flags = [f"{LABELS[n]}: {s['flag']}" for n, s in cat.sources.items() if not s["ok"]]
        print(f"{label:14} last run flags: {'; '.join(flags) if flags else 'none'}")
        if save_dir:
            os.makedirs(save_dir, exist_ok=True)
            name = label.replace(" ", "-") + ".json"
            with open(os.path.join(save_dir, name), "w", encoding="utf-8") as f:
                json.dump(cat.as_json(), f, indent=1)

    print()
    print("ZXDB: the picture of an entry costs GET /v5/entries/<id> (the full entry, parsed by")
    print(f"zxdb_parse_game_detail). {LOOKUP_WORKERS} workers, nothing read from the cache:")
    sets = [("a page of 12 (Random's first 12)", [e["id"] for e in kept["random"] if e["source"] == "zxdb"][:12]),
            ("all 20 (Latest's)", [e["id"] for e in kept["latest"] if e["source"] == "zxdb"])]
    for label, ids in sets:
        if not ids:
            print(f"  {label}: no ZXDB entries to ask about (see the flags above)")
            continue
        infos, wall = zxdb_pictures(ids, save_dir, use_cache=False)
        secs = sorted(i["seconds"] for i in infos.values())
        with_pic = sum(1 for i in infos.values() if i["urls"])
        errors = sum(1 for i in infos.values() if i["error"])
        print(f"  {label}: {len(ids)} requests in {wall:.2f} s wall; one request {secs[0]:.2f} / "
              f"{secs[len(secs) // 2]:.2f} / {secs[-1]:.2f} s (min / median / max); "
              f"{with_pic} have a picture, {len(ids) - with_pic - errors} have none, {errors} failed")
        kinds = {}
        for i in infos.values():
            if i["urls"]:
                ext = os.path.splitext(urllib.parse.urlsplit(i["urls"][0]).path)[1].lower() or "(none)"
                kinds[ext] = kinds.get(ext, 0) + 1
        print(f"    first picture by type: {kinds}")

    print()
    print("zxArt: the list has ids, not names. The tab resolves them in the list's own thread")
    print("(_zxart_prefetch_names_for_entries: one request per group or publisher id, a page scrape when")
    print("there is none). Latest with the names, cold cache of names:")
    cat = latest(names=True, timeout=120.0)
    s = cat.sources["zxart"]
    if s["ok"]:
        named = sum(1 for e in cat if e["source"] == "zxart" and e["author"])
        print(f"  zxArt {s['seconds']:.2f} s in all: the list {s.get('list_seconds', 0):.2f} s "
              f"({s.get('list_requests', 0)} request), the names {s['seconds'] - s.get('list_seconds', 0):.2f} s "
              f"({s['requests'] - s.get('list_requests', 0)} requests); {named} of {s['count']} entries "
              f"got an author text")
        if save_dir:
            with open(os.path.join(save_dir, "latest-names.json"), "w", encoding="utf-8") as f:
                json.dump(cat.as_json(), f, indent=1)
    else:
        print(f"  zxArt: {s['flag']}")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("mode", choices=("latest", "random", "search", "measure"))
    ap.add_argument("query", nargs="?", default="")
    ap.add_argument("--json", metavar="FILE", help="write the merged list as JSON ('-' for the console)")
    ap.add_argument("--names", action="store_true", help="resolve zxArt's names, as the tab does")
    ap.add_argument("--timeout", type=float, default=SOURCE_TIMEOUT, help="seconds a source may take")
    ap.add_argument("--runs", type=int, default=3, help="measure: runs of each call (the first is cold)")
    ap.add_argument("--pause", type=float, default=1.0, help="measure: seconds between two calls")
    ap.add_argument("--save", metavar="DIR", help="measure: keep the last lists and the ZXDB answers here")
    ap.add_argument("--as-the-tab", action="store_true",
                    help="ZXDB Latest: ask only the tab's own request, even when it does not answer JSON")
    args = ap.parse_args()
    global ZXDB_LATEST_FALLBACK
    ZXDB_LATEST_FALLBACK = not args.as_the_tab
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    install_request_counter()
    if args.mode == "measure":
        return measure(args.runs, args.save, args.pause)
    if args.mode == "search":
        cat = search(args.query, args.names, args.timeout)
    else:
        cat = (latest if args.mode == "latest" else random_page)(args.names, args.timeout)
    if args.json == "-":
        json.dump(cat.as_json(), sys.stdout, indent=1)
        print()
        return 0
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(cat.as_json(), f, indent=1)
    for name in SOURCES:
        s = cat.sources[name]
        print(f"{LABELS[name]:6} {'ok' if s['ok'] else s['flag']:8} {s['count']:3d} entries "
              f"{s['seconds']:6.2f} s {s['requests']:3d} requests{'  (' + s['note'] + ')' if s.get('note') else ''}")
    print(f"{len(cat)} entries in {cat.seconds:.2f} s")
    for n, e in enumerate(cat, 1):
        pic = "ask" if e["picture_needs_request"] else ("yes" if e["picture_url"] else "none")
        print(f"{n:3} {LABELS[e['source']]:6} {e['id']:>8} pic={pic:4} {e['title'][:44]:44} "
              f"{(e['author'] or e.get('author_hint', ''))[:20]:20} {e['category'][:12]:12} "
              f"{e['size']:>7} {e['year']:>4} {e['rating'] if e['rating'] is not None else ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
