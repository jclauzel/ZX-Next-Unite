#!/usr/bin/env python3
"""Try-BrowseRoutes.py - the bridge's /u/ routes against the real catalogues, without the app.

Starts a NextSync HTTP bridge of its own on 127.0.0.1 (port 18299 by default) with a real
zxnu_browse.BrowseService and an adapter that has no Next, then asks what ZX Next Remote's Unite!
browser would ask and prints the size, the state and the time of each answer:

    /u/hello
    /u/list?mode=latest&json=1
    /u/sheet?t=&page=1&w=0             (the pictures of that page, asked again until they are there)
    /u/list?t=&page=2, then its sheet  (the compact list starts the pictures: how long is left?)
    /u/list?mode=search&q=santa        (compact, asked again with its t until it is complete)

    python -B extra/unite-browser/Try-BrowseRoutes.py [--port 18299] [--search santa]

Needs Flask (the bridge does) and the network: about 25 small read-only requests to zxnext.uk,
api.zxinfo.dk and zxart.ee, and the pictures of three pages (about 36 downloads, and a request more
for each ZXDB entry): the ones the app's own tabs make. It does not touch a running app, its bridge
or its settings. Nothing here is part of the app.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
if REPO in sys.path:
    sys.path.remove(REPO)
sys.path.insert(0, REPO)                      # this checkout's modules, not another checkout's

from zxnu_browse import BrowseService         # noqa: E402
from zxnu_http_bridge import NextSyncHttpBridge, flask_available   # noqa: E402
from zxnu_nextpic import decode_sheet         # noqa: E402

SOURCES = ("getit", "zxdb", "zxart", "itchio")


class NoNext:
    """The bridge's host when no Next is seated: the /u/ routes need none."""

    def state(self):
        return {"listening": False, "connected": False, "current": "", "drives": []}

    def run(self, op, a1="", a2="", body=None, timeout=None):
        return {"ok": False, "http": 503, "error": "no Next is connected"}


def get(port, path):
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=60) as r:
            status, body = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, body = e.code, e.read()
    return status, body, time.perf_counter() - t0


def bits(byte):
    return ",".join(SOURCES[b] for b in range(4) if byte & (1 << b)) or "-"


def show_compact(path, status, body, took):
    if status != 200 or body[:2] != b"UL":
        print(f"  {path}: HTTP {status} in {took:.2f} s: {body[:80]!r}")
        return None
    state = "pending" if body[3] else "complete"
    total, t = int.from_bytes(body[8:10], "little"), int.from_bytes(body[10:12], "little")
    print(f"  {path}: {len(body)} bytes in {took:.2f} s: {state}, {body[4]} records, page {body[5]}/"
          f"{body[6]}, {total} entries, t={t}, failed: {bits(body[7])}, pending: {bits(body[12])}")
    return state, t, total


def show_sheet(port, t, page):
    """Ask a page's sheet the way the Next does (w=0, again every quarter of a second until it is
    whole), check the body with zxnu_nextpic's own reader and print what it holds."""
    path = f"/u/sheet?t={t}&page={page}&w=0"
    t0 = time.perf_counter()
    asks = 0
    while True:
        status, body, took = get(port, path)
        asks += 1
        if status != 200 or body[:2] != b"US" or body[3] == 0 or asks >= 240:
            break
        time.sleep(0.25)
    whole = time.perf_counter() - t0
    if status != 200 or body[:2] != b"US" or body[3] != 0:
        print(f"  {path}: HTTP {status} after {asks} requests and {whole:.2f} s: {body[:80]!r}")
        return
    sheet = decode_sheet(body)
    recs = sheet["records"]
    pictures = [r for r in recs if r["picture"]]
    print(f"  {path}: whole after {asks} requests and {whole:.2f} s (the last took {took:.3f} s): "
          f"{len(body)} bytes, {sheet['pw']}x{sheet['ph']}, {len(recs)} records of {sheet['cells']} "
          f"cells, {len(pictures)} pictures ({sum(1 for r in pictures if not r['coded'])} raw), "
          f"{sum(r['length'] for r in pictures)} bytes of pixels for "
          f"{len(pictures) * sheet['pw'] * sheet['ph']}")
    status, body, took = get(port, path + "&json=1")
    for r in json.loads(body).get("records", []):
        if not r["picture"]:
            print(f"      cell {r['cell']:2} has no picture: {r['why'][:90]}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=18299)
    ap.add_argument("--search", default="santa")
    args = ap.parse_args()
    if not flask_available():
        sys.exit("Flask is not installed in this Python: the bridge cannot start here")
    log = []
    bridge = NextSyncHttpBridge(NoNext(), listen_host="127.0.0.1", port=args.port, log=log.append,
                                browse_service=BrowseService())
    started, err = bridge.start()
    if not started:
        sys.exit(f"the bridge did not start: {err}")
    try:
        status, body, took = get(args.port, "/u/hello")
        print(f"  /u/hello: HTTP {status}, {len(body)} bytes in {took:.3f} s: {body.decode().strip()}")

        path = "/u/list?mode=latest&json=1"
        status, body, took = get(args.port, path)
        j = json.loads(body)
        print(f"  {path}: HTTP {status}, {len(body)} bytes in {took:.2f} s: {j.get('state')}, "
              f"{len(j.get('entries', []))} entries of {j.get('total')}, page {j.get('page')}/"
              f"{j.get('pages')}, t={j.get('t')}, sources {j.get('sources')}")
        for e in j.get("entries", [])[:3]:
            print(f"      {e['i']:2} {e['source']:5} {e['title'][:34]:34} {e['author'][:20]:20} "
                  f"{e['category'][:8]:8} {e['size']:>6} pic={e['picture']} dl={e['download']}")
        # Page 1 was listed as JSON, which starts no picture: this sheet is made from nothing.
        show_sheet(args.port, j.get("t"), 1)
        status, body, took = get(args.port, f"/u/list?t={j.get('t')}&page=2")
        show_compact(f"/u/list?t={j.get('t')}&page=2", status, body, took)
        # The compact list started page 2's pictures; the Next asks for the sheet a moment later.
        show_sheet(args.port, j.get("t"), 2)

        path = "/u/list?mode=search&q=" + urllib.parse.quote(args.search)
        t0 = time.perf_counter()
        status, body, took = get(args.port, path)
        seen = show_compact(path, status, body, took)
        asks = 1
        while seen and seen[0] == "pending" and asks < 30:
            path = f"/u/list?t={seen[1]}"
            status, body, took = get(args.port, path)
            seen = show_compact(path, status, body, took)
            asks += 1
        print(f"  the search was complete after {asks} requests and {time.perf_counter() - t0:.2f} s")
        if seen:
            show_sheet(args.port, seen[1], 1)
        if seen:
            status, body, took = get(args.port, f"/u/list?t={seen[1]}&page=99")
            show_compact(f"/u/list?t={seen[1]}&page=99", status, body, took)
        free = next(x for x in (1, 2, 3) if x not in (j.get("t"), seen[1] if seen else 0))
        status, body, took = get(args.port, f"/u/list?t={free}")
        print(f"  a t nobody holds: HTTP {status} in {took:.3f} s: {body.decode().strip()}")
    finally:
        bridge.stop()
    print("the bridge's own log:")
    for line in log:
        print("    " + str(line))
    return 0


if __name__ == "__main__":
    sys.exit(main())
