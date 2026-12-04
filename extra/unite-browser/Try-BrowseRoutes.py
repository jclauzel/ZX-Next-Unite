#!/usr/bin/env python3
"""Try-BrowseRoutes.py - the bridge's /u/ routes against the real catalogues, without the app.

Starts a NextSync HTTP bridge of its own on 127.0.0.1 (port 18299 by default) with a real
zxnu_browse.BrowseService and an adapter that has no Next, then asks what ZX Next Remote's Unite!
browser would ask and prints the size, the state and the time of each answer:

    /u/hello
    /u/list?mode=latest&json=1
    /u/sheet?t=&page=1&w=0             (the pictures of that page, asked again until they are there)
    /u/list?t=&page=2, then its sheet  (the compact list starts the pictures: how long is left?)
    /u/item?t=&i=, then /u/pic         (the detail view of one entry of each source)
    /u/files?t=&i=, then /u/file       (the download of the smallest GetIt entry of the page)
    /u/list?mode=search&q=santa        (compact, asked again with its t until it is complete)

    python -B extra/unite-browser/Try-BrowseRoutes.py [--port 18299] [--search santa]

Needs Flask (the bridge does) and the network: about 35 small read-only requests to zxnext.uk,
api.zxinfo.dk and zxart.ee, the pictures of three pages and three entries (about 40 downloads,
and a request more for each ZXDB entry) and one GetIt download: the ones the app's own tabs make.
That download goes into a TEMPORARY folder, removed at the end, not into the app's downloads
folder. It does not touch a running app, its bridge or its settings. Nothing here is part of the
app.
"""
import argparse
import json
import os
import shutil
import sys
import tempfile
import time
import zlib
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


def until_whole(port, path, magic):
    """Ask `path` with w=0 every quarter of a second, as the Next does, until the answer is no
    longer pending: (status, body, requests, seconds)."""
    t0 = time.perf_counter()
    asks = 0
    while True:
        status, body, _took = get(port, path + "&w=0")
        asks += 1
        if status != 200 or body[:2] != magic or body[3] == 0 or asks >= 240:
            return status, body, asks, time.perf_counter() - t0
        time.sleep(0.25)


def show_entry(port, t, total):
    """The detail view of the first entry of each source that has a picture: /u/item, then its
    picture 0 at 160x120 and at 256x192, and its last picture."""
    done, page = set(), 1
    while len(done) < 3 and (page - 1) * 12 < total:
        status, body, _took = get(port, f"/u/list?t={t}&page={page}&json=1")
        page += 1
        for e in json.loads(body).get("entries", []):
            if e["source"] in done or e["picture"] is False:
                continue
            done.add(e["source"])
            path = f"/u/item?t={t}&i={e['i']}"
            status, body, asks, whole = until_whole(port, path, b"UI")
            if status != 200 or body[3] != 0:
                print(f"  {path}: HTTP {status} after {asks} requests and {whole:.2f} s: {body[:90]!r}")
                continue
            status, jbody, _took = get(port, path + "&json=1")
            j = json.loads(jbody)
            print(f"  {path} ({e['source']}): whole after {asks} requests and {whole:.2f} s, "
                  f"{len(body)} bytes: {j['pictures']} pictures, {len(j['lines'])} lines"
                  f"{' (cut)' if j['cut'] else ''}, description {len(j['description'])} characters")
            print(f"      title {j['title'][:40]!r} author {j['author'][:30]!r} category "
                  f"{j['category']!r} size {j['size']!r} date {j['date']!r} version {j['version']!r}")
            for line in j["lines"][:2]:
                print(f"      | {line}")
            if not j["pictures"]:
                continue
            for k, pw, ph in ((0, 160, 120), (0, 256, 192), (j["pictures"] - 1, 160, 120)):
                path = f"/u/pic?t={t}&i={e['i']}&k={k}&pw={pw}&ph={ph}"
                status, body, asks, whole = until_whole(port, path, b"US")
                if status != 200 or body[3] != 0:
                    print(f"  {path}: HTTP {status} after {asks} requests: {body[:90]!r}")
                    continue
                rec = decode_sheet(body)["records"][0]
                print(f"  {path}: whole after {asks} requests and {whole:.2f} s: {len(body)} bytes, "
                      f"{'no picture' if not rec['picture'] else 'coded' if rec['coded'] else 'raw'}")


def kilobytes(text):
    """'364KB' as a number, for choosing a small download; a size it cannot read is huge."""
    try:
        return float(text.upper().replace("KB", "").strip())
    except ValueError:
        return 1e9


def show_download(port, t, entries):
    """The download of the smallest GetIt entry listed: /u/files until it is no longer preparing,
    the manifest, then every file of 8 MB or less whole (its CRC-32 against the manifest's) and the
    first one again in slices of 1024."""
    offered = [e for e in entries if e["source"] == "getit" and e["download"]]
    if not offered:
        print("  no GetIt entry on this page: no download tried")
        return
    e = min(offered, key=lambda e: kilobytes(e["size"]))
    path = f"/u/files?t={t}&i={e['i']}"
    t0 = time.perf_counter()
    asks, seen = 0, []
    while True:
        status, body, _took = get(port, path + "&w=0")
        asks += 1
        if status != 200 or body[:2] != b"UF" or body[3] != 1 or asks >= 480:
            break
        if not seen or seen[-1] != body[4]:
            seen.append(body[4])
        time.sleep(0.25)
    whole = time.perf_counter() - t0
    if status != 200 or body[3] != 0:
        print(f"  {path} ({e['title'][:30]}, {e['size']}): HTTP {status} after {asks} requests and "
              f"{whole:.2f} s: {body[:16].hex()} {body[16:80].rstrip(bytes(1))!r}")
        return
    j = json.loads(get(port, path + "&json=1&n=12")[1])
    print(f"  {path} ({e['title'][:30]}, {e['size']}): ready after {asks} requests and {whole:.2f} s "
          f"(percentages seen: {seen}): {j['files']} files, {j['bytes']} bytes")
    for r in j["records"]:
        line = f"      {r['f']:3} {r['length']:9} {r['crc']} {r['path']}"
        if r["length"] <= 8 * 1024 * 1024:
            status, data, took = get(port, f"/u/file?t={t}&i={e['i']}&f={r['f']}")
            good = status == 200 and f"{zlib.crc32(data) & 0xFFFFFFFF:08X}" == r["crc"]
            line += f"  whole in {took:.2f} s, CRC {'OK' if good else 'WRONG (HTTP %d)' % status}"
        print(line)
    if j["records"]:
        r, parts = j["records"][0], []
        for s in range(max(1, -(-r["length"] // 1024))):
            parts.append(get(port, f"/u/file?t={t}&i={e['i']}&f={r['f']}&s={s}")[1])
        good = f"{zlib.crc32(b''.join(parts)) & 0xFFFFFFFF:08X}" == r["crc"]
        print(f"      file {r['f']} again in {len(parts)} slices of 1024: CRC {'OK' if good else 'WRONG'}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=18299)
    ap.add_argument("--search", default="santa")
    args = ap.parse_args()
    if not flask_available():
        sys.exit("Flask is not installed in this Python: the bridge cannot start here")
    log = []
    downloads = tempfile.mkdtemp(prefix="zxnu-try-")       # never the app's own downloads folder
    bridge = NextSyncHttpBridge(NoNext(), listen_host="127.0.0.1", port=args.port, log=log.append,
                                browse_service=BrowseService(downloads_root=downloads))
    started, err = bridge.start()
    if not started:
        shutil.rmtree(downloads, ignore_errors=True)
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
        show_entry(args.port, j.get("t"), j.get("total") or 0)
        show_download(args.port, j.get("t"), j.get("entries", []))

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
        shutil.rmtree(downloads, ignore_errors=True)
    print("the bridge's own log:")
    for line in log:
        print("    " + str(line))
    return 0


if __name__ == "__main__":
    sys.exit(main())
