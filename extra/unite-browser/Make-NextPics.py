#!/usr/bin/env python3
"""Make-NextPics.py - the pictures the Next would show, made with QImage alone (stage 0c of the Unite!
browser plan).

Question: can the PC make the Unite! browser's pictures with PySide6's QImage and the standard library (no
Pillow), what do they cost in bytes, and what does the 320x256 screen look like? It works on a real Latest
(the lists Probe-Catalogue.py saved, or a fresh one), not on test pictures.

    python -B -I extra/unite-browser/Make-NextPics.py --cache <folder> --out <folder>

Both folders must be outside the repo. --cache holds the lists and every downloaded picture, so a second
run fetches nothing; --out gets results-0c.txt, the mocks (PNG, 320x256 and x3) and the sheets as bytes.
Nothing here is part of the app.

The picture format (the planned wire format):
  * the Next shows RRRGGGBBB, 512 colours; a 3-bit gun level v shows as round(v * 255 / 7);
  * a SHEET is one palette and up to 12 thumbnails (a results page); a thumbnail is the picture scaled to
    fit W x H (smooth, aspect kept), centred on black; a single picture is a sheet of one;
  * the palette is 256 entries of 2 bytes: RRRGGGBB, then the lowest blue bit. Sixteen indices are fixed
    (UI_INDICES and CHROME_INDICES: the identity colour); the other 240 hold the page's 240 most used of
    the 512 colours, never one whose first byte is 0xE3 (the screen's transparency key);
  * a pixel is the index of the nearest palette entry (plain RGB distance, no dithering);
  * a picture is stored column by column from the left, each column top to bottom, then PackBits-coded:
    c in 0..127 = c + 1 literals follow; c in 128..255 = the next byte c - 126 times. Raw when the code
    would not be smaller.
The container around it (SHEET HEADER below) is this tool's guess: the plan leaves it to stage 1.
"""
import argparse
import collections
import hashlib
import importlib.util
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
if REPO in sys.path:
    sys.path.remove(REPO)
sys.path.insert(0, REPO)                      # this checkout's modules, not another checkout's

from PySide6.QtCore import QBuffer, QByteArray, QCoreApplication, QIODevice, Qt  # noqa: E402
from PySide6.QtGui import QGuiApplication, QImage, QImageReader                 # noqa: E402

import zxnu_api as api                        # noqa: E402
import zxnu_config as cfg                     # noqa: E402
from zxnu_media import zxscr_is_screen_bytes, zxscr_qimage_from_bytes           # noqa: E402

LEVEL3 = [round(v * 255 / 7) for v in range(8)]                 # a 3-bit gun as 0..255
SNAP = bytes(min(range(8), key=lambda k: (abs(LEVEL3[k] - v), k)) for v in range(256))   # 0..255 -> level
SNAPV = bytes(LEVEL3[k] for k in SNAP)                          # 0..255 -> that level as 0..255
KEY_BYTE = 0xE3                                                 # RRRGGGBB of the transparency key
UI_INDICES = (0x00, 0x01, 0x02, 0x1C, 0x1F, 0x24, 0x6D, 0xC0, 0xF0, 0xFC, 0xFF)
CHROME_INDICES = (0x03, 0x04, 0x05, 0x06, 0x07)
RESERVED = frozenset(UI_INDICES + CHROME_INDICES)
FREE = [i for i in range(256) if i not in RESERVED]             # the 240
SIZES = ((64, 48), (96, 72))
BIG_SIZES = ((160, 120), (256, 192))
PAGE = 12
ROMS = (r"C:\temp\sn-complete-24.11\machines\next\48.rom", r"C:\temp\Next Backup\machines\next\48.rom")
BLACK, BAR, CYAN, HOLE, GREY, YELLOW, WHITE = 0x00, 0x01, 0x1F, 0x24, 0x6D, 0xFC, 0xFF
LABELS = {"getit": "GetIt", "zxdb": "ZXDB", "zxart": "zxArt"}
# SHEET HEADER (a guess): the palette (512 bytes), then for each cell: cell number (1), flags (1),
# length (2, low byte first), the bytes. Flags: bit 0 = PackBits-coded (0 = raw), bit 7 = no picture.
CELL_HEADER = 4
F_CODED, F_EMPTY = 0x01, 0x80

OUT = []


def say(text=""):
    print(text)
    OUT.append(text)


# --- colours and the palette --------------------------------------------------------------------------

def identity9(i):
    """Index i's power-on colour: RRRGGGBB = i, the lowest blue bit the OR of the two it has."""
    return (i << 1) | (1 if i & 3 else 0)


def rgb9(c):
    return (LEVEL3[c >> 6], LEVEL3[(c >> 3) & 7], LEVEL3[c & 7])


IDENTITY = [identity9(i) for i in range(256)]


def snap9(rgb):
    """Every pixel of interleaved RGB bytes as its nearest 9-bit colour (a list of 0..511)."""
    t = rgb.translate(SNAP)
    return [(r << 6) | (g << 3) | b for r, g, b in zip(t[0::3], t[1::3], t[2::3])]


def build_palette(counts, dedupe=False, substitute=False):
    """256 colours (0..511 each): the reserved sixteen, then the most used. `dedupe` and `substitute` are
    the two variants measured beside the rule as written (see the report)."""
    counts = dict(counts)
    key_pixels = sum(n for c, n in counts.items() if c >> 1 == KEY_BYTE)
    if substitute:                            # the key colour's pixels vote for its nearest allowed colour
        for c in [c for c in counts if c >> 1 == KEY_BYTE]:
            near = min((k for k in range(512) if k >> 1 != KEY_BYTE), key=lambda k: (dist2(rgb9(k), rgb9(c)), k))
            counts[near] = counts.get(near, 0) + counts.pop(c)
    pal = [0] * 256
    for i in RESERVED:
        pal[i] = IDENTITY[i]
    shown = {pal[i] for i in RESERVED} if dedupe else ()
    ranked = [c for c in sorted(counts, key=lambda c: (-counts[c], c)) if c >> 1 != KEY_BYTE and c not in shown]
    for i, c in zip(FREE, ranked):
        pal[i] = c
    assert all(pal[i] >> 1 != KEY_BYTE for i in FREE)
    info = {"seen": len(counts), "placed": min(len(ranked), len(FREE)),
            "left_out": max(0, len(ranked) - len(FREE)),
            "left_out_pixels": sum(counts[c] for c in ranked[len(FREE):]), "key_pixels": key_pixels}
    return pal, info


def palette_bytes(pal):
    return b"".join(bytes((c >> 1, c & 1)) for c in pal)


def dist2(a, b):
    return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2


def entries_of(pal):
    """(r, g, b, index) of each distinct colour, lowest index first: a tie goes to the lowest index."""
    seen, out = set(), []
    for i, c in enumerate(pal):
        if c not in seen:
            seen.add(c)
            out.append(rgb9(c) + (i,))
    return out


# --- three ways to map pixels to the palette ----------------------------------------------------------

def map_plain(rgb, ents, memo):
    """The rule as written: each true-colour pixel to its nearest entry, plain RGB distance."""
    out = bytearray(len(rgb) // 3)
    it = iter(rgb)
    for k, px in enumerate(zip(it, it, it)):
        i = memo.get(px)
        if i is None:
            r, g, b = px
            best = 1 << 30
            for pr, pg, pb, pi in ents:
                d = (r - pr) * (r - pr) + (g - pg) * (g - pg) + (b - pb) * (b - pb)
                if d < best:
                    best, i = d, pi
            memo[px] = i
        out[k] = i
    return bytes(out)


def map_snap(c9, ents, memo):
    """Fast, no Qt: the pixel's nearest 9-bit colour (bytes.translate), then that colour's nearest entry
    (a table of 512 at most)."""
    for c in set(c9) - memo.keys():
        r, g, b = rgb9(c)
        memo[c] = min(ents, key=lambda e: ((r - e[0]) ** 2 + (g - e[1]) ** 2 + (b - e[2]) ** 2, e[3]))[3]
    return bytes(memo[c] for c in c9)


def map_qt(rgb, w, h, pal):
    """Fast, in C++: QImage.convertToFormat(Format_Indexed8, colorTable)."""
    table = [0xFF000000 | (r << 16) | (g << 8) | b for r, g, b in map(rgb9, pal)]
    q = QImage(rgb, w, h, w * 3, QImage.Format_RGB888).convertToFormat(QImage.Format_Indexed8, table)
    bpl, raw = q.bytesPerLine(), bytes(q.constBits())
    return raw[:w * h] if bpl == w else b"".join(raw[y * bpl:y * bpl + w] for y in range(h))


# --- the code -----------------------------------------------------------------------------------------

def packbits(data):
    """0..127: that many + 1 literals follow; 128..255: the next byte, n - 126 times."""
    out = bytearray()
    i, n = 0, len(data)
    while i < n:
        run = 1
        while i + run < n and run < 129 and data[i + run] == data[i]:
            run += 1
        if run >= 2:
            out += bytes((126 + run, data[i]))
            i += run
            continue
        j = i + 1
        while j < n and j - i < 128 and not (j + 1 < n and data[j] == data[j + 1]):
            j += 1
        out += bytes((j - i - 1,)) + data[i:j]
        i = j
    return bytes(out)


def unpack(data):
    out = bytearray()
    i = 0
    while i < len(data):
        c = data[i]
        if c < 128:
            out += data[i + 1:i + 2 + c]
            i += 2 + c
        else:
            out += bytes((data[i + 1],)) * (c - 126)
            i += 2
    return bytes(out)


def to_columns(idx, w):
    return b"".join(idx[x::w] for x in range(w))


def to_rows(cols, h):
    return b"".join(cols[y::h] for y in range(h))


def shown_rgb(idx, pal):
    lut = [bytes(rgb9(c)) for c in pal]
    return b"".join(lut[i] for i in idx)


def psnr(a, b):
    se = sum((x - y) * (x - y) for x, y in zip(a, b))
    return 99.0 if se == 0 else 10 * math.log10(255 * 255 * len(a) / se)


# --- pictures: fetch, decode, scale -------------------------------------------------------------------

def sniff(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:2] == b"\xff\xd8":
        return "jpg"
    if data[:4] == b"GIF8":
        return "gif"
    if data[:2] == b"BM":
        return "bmp"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return "scr" if len(data) == 6912 else "bin"


def decode(data):
    """(QImage or None, format, frames, error). An animation gives its first frame."""
    if zxscr_is_screen_bytes(data):
        img = zxscr_qimage_from_bytes(data)
        return (img, "scr", 1, "") if img is not None and not img.isNull() else (None, "scr", 0, "bad .scr")
    held = QByteArray(data)
    buf = QBuffer(held)
    buf.open(QIODevice.ReadOnly)
    reader = QImageReader(buf)
    fmt = reader.format().data().decode("ascii", "replace") or sniff(data)
    frames = reader.imageCount() if reader.supportsAnimation() else 1
    buf.close()
    img = QImage.fromData(data)
    if img.isNull():
        return None, fmt, 0, f"QImage could not decode it ({len(data)} bytes, starts {data[:8]!r})"
    return img, fmt, max(1, frames), ""


def fit(img, w, h):
    """The picture scaled to fit w x h (smooth, aspect kept), centred on black: interleaved RGB bytes.
    Premultiplied RGBA is what a transparent picture looks like on black, so no painter is needed."""
    s = min(w / img.width(), h / img.height())
    nw, nh = max(1, round(img.width() * s)), max(1, round(img.height() * s))
    small = img.convertToFormat(QImage.Format_RGBA8888_Premultiplied).scaled(
        nw, nh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    bpl, raw = small.bytesPerLine(), bytes(small.constBits())
    out = bytearray(w * h * 3)
    x0, y0 = (w - nw) // 2, (h - nh) // 2
    for y in range(nh):
        row = raw[y * bpl:y * bpl + nw * 4]
        o = ((y0 + y) * w + x0) * 3
        out[o:o + nw * 3:3] = row[0::4]
        out[o + 1:o + nw * 3:3] = row[1::4]
        out[o + 2:o + nw * 3:3] = row[2::4]
    return bytes(out)


def get_picture(entry, cache, probe, budget):
    """The entry's main picture, from the cache or the source: a dict with img (QImage or None), error."""
    pic = {"entry": entry, "img": None, "error": "", "fmt": "", "w": 0, "h": 0, "frames": 0, "bytes": 0,
           "seconds": None, "path": "", "url": entry.get("picture_url")}
    if entry.get("picture_needs_request"):
        info = probe.zxdb_picture(entry["id"], cache)
        if info["error"]:
            pic["error"] = "the ZXDB entry request failed: " + info["error"]
            return pic
        pic["url"] = info["urls"][0] if info["urls"] else None
    url = pic["url"]
    if not url:
        pic["error"] = "the source lists no picture"
        return pic
    folder = os.path.join(cache, "pics")
    os.makedirs(folder, exist_ok=True)
    key = hashlib.sha1(url.encode("utf-8")).hexdigest()[:20]
    have = [f for f in os.listdir(folder) if f.startswith(key + ".")]
    note = os.path.join(folder, key + "-fetch.json")       # how long the download took, when it was made
    if have:
        pic["path"] = os.path.join(folder, have[0])
        with open(pic["path"], "rb") as f:
            data = f.read()
        if os.path.isfile(note):
            with open(note, encoding="utf-8") as f:
                pic["earlier"] = json.load(f)["seconds"]
        if have[0].endswith(".err"):
            pic["error"] = data.decode("utf-8", "replace")
            return pic
    else:
        if budget[0] <= 0:
            pic["error"] = "not fetched: this run's download budget is spent"
            return pic
        budget[0] -= 1
        t0 = time.perf_counter()
        try:
            # The requests of the tabs' own thumbnail fetchers (the GetIt one sends no User-Agent of its own).
            if entry["source"] == "getit":
                data = api._http_fetch_bytes_with_retry(url, timeout=20)
            elif entry["source"] == "zxdb":
                data = api._http_fetch_bytes_with_retry(url, headers={"User-Agent": cfg.ZXDB_USER_AGENT},
                                                        timeout=20)
            else:
                data = api._http_fetch_bytes_with_retry(api.zxart_safe_url(url),
                                                        headers={"User-Agent": cfg.ZXART_USER_AGENT}, timeout=20)
        except Exception as exc:
            pic["seconds"] = time.perf_counter() - t0
            pic["error"] = f"download failed: {type(exc).__name__}: {exc}"
            with open(os.path.join(folder, key + ".err"), "w", encoding="utf-8") as f:
                f.write(pic["error"])
            return pic
        pic["seconds"] = time.perf_counter() - t0
        pic["path"] = os.path.join(folder, f"{key}.{sniff(data)}")
        with open(pic["path"], "wb") as f:
            f.write(data)
        with open(note, "w", encoding="utf-8") as f:
            json.dump({"url": url, "seconds": round(pic["seconds"], 3), "bytes": len(data)}, f)
    pic["bytes"] = len(data)
    pic["img"], pic["fmt"], pic["frames"], pic["error"] = decode(data)
    if pic["img"] is not None:
        pic["w"], pic["h"] = pic["img"].width(), pic["img"].height()
    return pic


# --- a sheet ------------------------------------------------------------------------------------------

def make_sheet(thumbs, w, h, rule="plain", pal=None, dedupe=False, substitute=False):
    """`thumbs`: interleaved RGB bytes or None for each cell. The palette is the page's unless `pal` is
    given. Returns {'pal', 'info', 'cells': [None or {'idx', 'coded', 'data', 'flags'}], 'ms': {...}}."""
    ms = collections.OrderedDict((k, 0.0) for k in ("count", "palette", "map", "pack"))
    t = time.perf_counter()
    nines = [snap9(rgb) if rgb is not None else None for rgb in thumbs]
    counts = collections.Counter()
    for c9 in nines:
        if c9 is not None:
            counts.update(c9)
    ms["count"] = time.perf_counter() - t
    t = time.perf_counter()
    info = {"seen": len(counts)}
    if pal is None:
        pal, info = build_palette(counts, dedupe, substitute)
    ents = entries_of(pal)
    ms["palette"] = time.perf_counter() - t
    memo, cells = {}, []
    for rgb, c9 in zip(thumbs, nines):
        if rgb is None:
            cells.append(None)
            continue
        t = time.perf_counter()
        if rule == "plain":
            idx = map_plain(rgb, ents, memo)
        elif rule == "snap":
            idx = map_snap(c9, ents, memo)
        else:
            idx = map_qt(rgb, w, h, pal)
        ms["map"] += time.perf_counter() - t
        t = time.perf_counter()
        cols = to_columns(idx, w)
        coded = packbits(cols)
        raw = len(coded) >= len(cols)
        cells.append({"idx": idx, "coded": len(coded), "data": cols if raw else coded,
                      "flags": 0 if raw else F_CODED})
        ms["pack"] += time.perf_counter() - t
    return {"w": w, "h": h, "pal": pal, "info": info, "cells": cells, "ms": ms}


def sheet_body(sheet):
    out = bytearray(palette_bytes(sheet["pal"]))
    for n, cell in enumerate(sheet["cells"]):
        if cell is None:
            out += bytes((n, F_EMPTY, 0, 0))
        else:
            size = len(cell["data"])
            out += bytes((n, cell["flags"], size & 255, size >> 8)) + cell["data"]
    return bytes(out)


def decode_body(body, w, h):
    """The other end: {cell: RGB bytes} from the bytes alone (what the Next's screen would hold)."""
    lut = []
    for i in range(256):
        c = (body[2 * i] << 1) | (body[2 * i + 1] & 1)
        lut.append(bytes(rgb9(c)))
    out, at = {}, 512
    while at < len(body):
        cell, flags, size = body[at], body[at + 1], body[at + 2] | (body[at + 3] << 8)
        data = body[at + CELL_HEADER:at + CELL_HEADER + size]
        at += CELL_HEADER + size
        if flags & F_EMPTY:
            continue
        cols = unpack(data) if flags & F_CODED else data
        assert len(cols) == w * h, (cell, len(cols))
        out[cell] = b"".join(lut[i] for i in to_rows(cols, h))
    return out


def round_trip(sheet):
    back = decode_body(sheet_body(sheet), sheet["w"], sheet["h"])
    want = {n: shown_rgb(c["idx"], sheet["pal"]) for n, c in enumerate(sheet["cells"]) if c is not None}
    return back == want


# --- the tables ---------------------------------------------------------------------------------------

def page_tables(name, pics):
    """Per thumbnail and per sheet, at both thumbnail sizes. Returns {(w, h): sheet}."""
    say()
    say(f"== {name} ==")
    rows = [[] for _ in pics]
    sheets, sums = {}, {}
    for w, h in SIZES:
        thumbs = [fit(p["img"], w, h) if p["img"] is not None else None for p in pics]
        sheet = make_sheet(thumbs, w, h)
        fixed = make_sheet(thumbs, w, h, pal=IDENTITY)
        deduped = make_sheet(thumbs, w, h, dedupe=True)
        assert round_trip(sheet)
        a = b = c = d = 0.0
        coded = n = raws = chrome = 0
        for k, rgb in enumerate(thumbs):
            cell = sheet["cells"][k]
            if cell is None:
                rows[k].append(f"{'-':>5} {'-':>5}  {'-':>5} {'-':>5} {'-':>5}")
                continue
            pa = psnr(rgb, shown_rgb(cell["idx"], sheet["pal"]))
            pb = psnr(rgb, shown_rgb(fixed["cells"][k]["idx"], IDENTITY))
            pc = psnr(rgb, rgb.translate(SNAPV))
            d += psnr(rgb, shown_rgb(deduped["cells"][k]["idx"], deduped["pal"]))
            a, b, c, n = a + pa, b + pb, c + pc, n + 1
            coded += len(cell["data"])
            raws += 0 if cell["flags"] & F_CODED else 1
            chrome += sum(1 for i in cell["idx"] if i in CHROME_INDICES)
            rows[k].append(f"{w * h:5} {len(cell['data']):5}{' ' if cell['flags'] & F_CODED else 'R'} "
                           f"{pa:5.1f} {pb:5.1f} {pc:5.1f}")
        sheets[(w, h)] = sheet
        sums[(w, h)] = (n, coded, raws, chrome, a, b, c, d, len(sheet_body(sheet)))
    say(f"{'#':>2} {'src':5} {'title':20} {'picture':14} |  64x48: raw coded shared fixed   512 |"
        f"  96x72: raw coded shared fixed   512")
    for k, p in enumerate(pics):
        e = p["entry"]
        what = f"{p['fmt']} {p['w']}x{p['h']}" if p["img"] is not None else "(none)"
        say(f"{k + 1:2} {LABELS[e['source']]:5} {fold(e['title'])[:20]:20} {what[:14]:14} |"
            f"         {rows[k][0]} |         {rows[k][1]}")
    for k, p in enumerate(pics):
        if p["img"] is None:
            say(f"   cell {k + 1} is empty ({LABELS[p['entry']['source']]} {p['entry']['id']}): {p['error']}")
    for (w, h), (n, coded, raws, chrome, a, b, c, d, body) in sums.items():
        info = sheets[(w, h)]["info"]
        if not n:
            say(f"{w}x{h} sheet: no picture at all")
            continue
        say(f"{w}x{h} sheet: {n} pictures, raw {n * w * h} bytes, coded {coded} ({100 * coded // (n * w * h)}%, "
            f"{coded // n} a picture, {raws} sent raw); body {body} bytes = 512 palette + "
            f"{len(pics)} x {CELL_HEADER} headers + the pictures")
        say(f"   mean PSNR: (a) this shared palette {a / n:.2f} dB, (b) the fixed identity palette {b / n:.2f} dB, "
            f"(c) the 512-colour ceiling {c / n:.2f} dB")
        say(f"   the page used {info['seen']} distinct 9-bit colours; {info['placed']} got an entry, "
            f"{info['left_out']} did not ({info['left_out_pixels']} pixels of {n * w * h}); "
            f"{info['key_pixels']} pixels were the key colour (0xE3)")
        say(f"   {chrome} pixels landed on the chrome indices 0x03..0x07; without giving entries to colours the "
            f"reserved sixteen already show: {d / n:.2f} dB")
    return sheets


def rule_tables(pics):
    say()
    say("== Conversion time for a sheet of 12, and the fast paths (page 1 of Latest) ==")
    t = time.perf_counter()
    for p in pics:
        if p["path"] and not p["path"].endswith(".err"):
            with open(p["path"], "rb") as f:
                decode(f.read())
    t_decode = time.perf_counter() - t
    say(f"decoding the {sum(1 for p in pics if p['img'] is not None)} source pictures (QImage.fromData, or "
        f"the .scr decoder): {t_decode * 1000:.0f} ms")
    say(f"{'size':7} {'rule':6} {'scale':>6} {'count':>6} {'palette':>7} {'map':>7} {'col+rle':>7} {'total':>7}  "
        f"{'PSNR':>6} {'coded':>6}  against the plain rule")
    for w, h in SIZES:
        t = time.perf_counter()
        thumbs = [fit(p["img"], w, h) if p["img"] is not None else None for p in pics]
        t_scale = time.perf_counter() - t
        base = None
        for rule in ("plain", "snap", "qt"):
            sheet = make_sheet(thumbs, w, h, rule)
            ms = sheet["ms"]
            cells = [(rgb, c) for rgb, c in zip(thumbs, sheet["cells"]) if c is not None]
            db = sum(psnr(rgb, shown_rgb(c["idx"], sheet["pal"])) for rgb, c in cells) / max(1, len(cells))
            coded = sum(len(c["data"]) for _rgb, c in cells)
            if base is None:
                base, note = sheet, "-"
            else:
                diff = sum(sum(1 for x, y in zip(c["idx"], bc["idx"]) if x != y)
                           for c, bc in zip(sheet["cells"], base["cells"]) if c is not None)
                note = f"{diff} of {len(cells) * w * h} indices differ ({100 * diff / (len(cells) * w * h):.3f}%)"
            total = t_scale + sum(ms.values())
            say(f"{w}x{h:<4} {rule:6} {t_scale * 1000:6.0f} {ms['count'] * 1000:6.0f} {ms['palette'] * 1000:7.0f} "
                f"{ms['map'] * 1000:7.0f} {ms['pack'] * 1000:7.0f} {total * 1000:7.0f}  {db:6.2f} {coded:6}  {note}")
    say("(milliseconds; 'total' leaves the decoding out. plain = each true-colour pixel to its nearest entry in")
    say(" pure Python; snap = bytes.translate to the nearest 9-bit colour, then a table; qt = convertToFormat.)")


def big_tables(chosen):
    say()
    say("== One picture with a palette of its own ==")
    say(f"{'entry':26} {'picture':14} {'size':8} {'raw':>6} {'coded':>6} {'body':>6} {'own pal':>7} {'fixed':>6} "
        f"{'512':>6} {'colours':>7} {'plain ms':>8} {'snap ms':>7}")
    made = {}
    for p in chosen:
        e = p["entry"]
        for w, h in BIG_SIZES:
            rgb = fit(p["img"], w, h)
            t = time.perf_counter()
            sheet = make_sheet([rgb], w, h)
            t_plain = time.perf_counter() - t
            t = time.perf_counter()
            make_sheet([rgb], w, h, "snap")
            t_snap = time.perf_counter() - t
            fixed = make_sheet([rgb], w, h, pal=IDENTITY)
            assert round_trip(sheet)
            cell = sheet["cells"][0]
            made[(e["id"], w, h)] = (sheet, rgb)
            what = f"{p['fmt']} {p['w']}x{p['h']}"
            say(f"{LABELS[e['source']]:5} {fold(e['title'])[:20]:20} {what[:14]:14} "
                f"{w}x{h:<4} {w * h:6} {len(cell['data']):6}{' ' if cell['flags'] & F_CODED else 'R'}"
                f"{len(sheet_body(sheet)):6} {psnr(rgb, shown_rgb(cell['idx'], sheet['pal'])):7.2f} "
                f"{psnr(rgb, shown_rgb(fixed['cells'][0]['idx'], IDENTITY)):6.2f} {psnr(rgb, rgb.translate(SNAPV)):6.2f} "
                f"{sheet['info']['seen']:7} {t_plain * 1000:8.0f} {t_snap * 1000:7.0f}")
    say("(body = 512 palette + 4 header + the picture; 'colours' = distinct 9-bit colours in the picture.)")
    return made


# --- the checks ---------------------------------------------------------------------------------------

def selftest():
    say("== Self-test ==")
    samples = [bytes(range(256)) * 3, bytes(300), bytes((7,)) * 129 + bytes((8,)), b"ab" * 200, b"",
               bytes((i * 7 + i // 5) & 255 for i in range(5000)), bytes((1, 1, 2, 2, 3)) * 99]
    assert all(unpack(packbits(s)) == s for s in samples)
    say(f"PackBits: {len(samples)} patterns survive the coder and the decoder")
    theirs = bytes(min(7, (v * 7 + 127) // 255) for v in range(256))
    say(f"nearest 3-bit level: {sum(1 for a, b in zip(SNAP, theirs) if a != b)} of 256 values differ from "
        f"Measure-Thumbs.py's (v * 7 + 127) // 255")
    ties = [v for v in range(256) if sum(1 for k in range(8) if abs(LEVEL3[k] - v) == abs(LEVEL3[SNAP[v]] - v)) > 1]
    say(f"values exactly between two levels (a tie, taken downwards here): {ties}")
    assert all(IDENTITY[i] >> 1 == i for i in range(256)) and IDENTITY[0xFF] == 511 and IDENTITY[0x01] == 3
    key = [c for c in range(512) if c >> 1 == KEY_BYTE]
    say("the key: first byte 0xE3 is the 9-bit colours " + ", ".join(f"{c:#05x} = RGB {rgb9(c)}" for c in key)
        + " (the second is the Spectrum's BRIGHT magenta)")
    # An animated GIF made by hand (1 x 1, a white frame then a black one): the first frame is the picture.
    frame = bytes.fromhex("21f904000a000000" "2c000000000100010000" "0202440100")
    gif = (b"GIF89a" + bytes.fromhex("01000100800000" "ffffff000000") + frame
           + frame.replace(b"\x44\x01", b"\x4c\x01") + b";")
    img, fmt, frames, error = decode(gif)
    first = f"{img.pixel(0, 0) & 0xFFFFFF:06x}" if img is not None else error
    say(f"animated GIF (hand-made, 2 frames): format {fmt}, {frames} frames seen, the first frame's pixel is {first} "
        f"({'white, as it should be' if first == 'ffffff' else 'WRONG'})")
    # A synthetic page: half bright magenta, a little of five other colours.
    w, h = 64, 48
    rgb = bytearray(w * h * 3)
    for k in range(w * h):
        rgb[3 * k:3 * k + 3] = (255, 0, 255) if k % 2 else ((k % 5) * 50, 80, 40)
    rgb = bytes(rgb)
    for label, sub in (("as written (skipped)", False), ("with its nearest allowed colour put in", True)):
        sheet = make_sheet([rgb], w, h, substitute=sub)
        assert round_trip(sheet)
        used = collections.Counter(sheet["cells"][0]["idx"][1::2])
        idx = used.most_common(1)[0][0]
        say(f"  bright magenta, {label}: shown as index {idx:#04x} = RGB {rgb9(sheet['pal'][idx])}, "
            f"PSNR {psnr(rgb, shown_rgb(sheet['cells'][0]['idx'], sheet['pal'])):.1f} dB")


def probe_job(paths):
    t0 = time.perf_counter()
    imgs = []
    for path in paths:
        with open(path, "rb") as f:
            imgs.append(decode(f.read())[0])
    t1 = time.perf_counter()
    thumbs = [fit(i, 64, 48) if i is not None else None for i in imgs]
    t2 = time.perf_counter()
    qt = make_sheet(thumbs, 64, 48, "qt")
    snap = make_sheet(thumbs, 64, 48, "snap")
    t3 = time.perf_counter()
    held = QByteArray()
    buf = QBuffer(held)
    buf.open(QIODevice.WriteOnly)
    wrote = QImage(thumbs[0], 64, 48, 192, QImage.Format_RGB888).save(buf, "PNG") if thumbs[0] else False
    return {"decoded": sum(1 for i in imgs if i is not None), "of": len(imgs),
            "qt": hashlib.sha1(sheet_body(qt)).hexdigest()[:12],
            "snap": hashlib.sha1(sheet_body(snap)).hexdigest()[:12], "png": bool(wrote) and held.size() > 0,
            "ms": [round((b - a) * 1000) for a, b in ((t0, t1), (t1, t2), (t2, t3))]}


def thread_probe(mode, list_file):
    """Run in a process of its own: the conversion on the main thread, in one thread, in two at once."""
    app = QCoreApplication([]) if mode == "core" else QGuiApplication([]) if mode == "gui" else None
    with open(list_file, encoding="utf-8") as f:
        paths = json.load(f)
    out = {"mode": mode, "app": type(QCoreApplication.instance()).__name__,
           "formats": sorted(f.data().decode() for f in QImageReader.supportedImageFormats())}
    out["main"] = probe_job(paths)
    box = {}

    def work(name):
        try:
            box[name] = probe_job(paths)
        except Exception as exc:
            box[name] = {"error": f"{type(exc).__name__}: {exc}"}

    for names in (("thread",), ("pair-1", "pair-2")):
        threads = [threading.Thread(target=work, args=(n,)) for n in names]
        for t in threads:
            t.start()
        while any(t.is_alive() for t in threads):
            if app is not None:
                app.processEvents()           # the app's main thread turns its event loop meanwhile
            time.sleep(0.005)
    out.update(box)
    print("PROBE " + json.dumps(out))
    return 0


def thread_tables(pics, out_dir):
    say()
    say("== QImage off the main thread, with and without an application object ==")
    paths = [p["path"] for p in pics if p["img"] is not None]
    list_file = os.path.join(out_dir, "probe-files.json")
    with open(list_file, "w", encoding="utf-8") as f:
        json.dump(paths, f)
    say(f"Each row is a new process converting the same {len(paths)} cached pictures to a 64x48 sheet: on the main")
    say("thread, in one threading.Thread, and in two threads at once. sheet = SHA-1 of the sheet's bytes")
    say("(convertToFormat mapping / translate mapping). ms = decode / scale / both conversions.")
    say(f"{'application':18} {'where':8} {'decoded':>7} {'sheet (qt / snap)':27} {'PNG':>4} {'ms':>16}")
    seen = set()
    for mode in ("none", "core", "gui"):
        run = subprocess.run([sys.executable, "-B", "-I", os.path.abspath(__file__), "--thread-probe", mode,
                              "--probe-files", list_file], capture_output=True, text=True, timeout=300)
        line = next((ln for ln in run.stdout.splitlines() if ln.startswith("PROBE ")), None)
        if line is None:
            say(f"{mode:18} FAILED (exit {run.returncode}): {(run.stderr or run.stdout).strip()[-300:]}")
            continue
        res = json.loads(line[6:])
        label = {"none": "none created", "core": "QCoreApplication", "gui": "QGuiApplication"}[mode]
        for where in ("main", "thread", "pair-1", "pair-2"):
            r = res[where]
            if "error" in r:
                say(f"{label:18} {where:8} FAILED {r['error']}")
                continue
            seen.add((r["qt"], r["snap"]))
            say(f"{label:18} {where:8} {r['decoded']:4}/{r['of']:<2} {r['qt'] + ' / ' + r['snap']:27} "
                f"{'yes' if r['png'] else 'NO':>4} {'/'.join(str(m) for m in r['ms']):>16}")
        say(f"{'':18} formats: {' '.join(res['formats'])}")
        noise = [ln for ln in run.stderr.splitlines() if ln.strip()]
        say(f"{'':18} Qt said on stderr: {'; '.join(noise)[:200] if noise else 'nothing'}")
    say(f"All runs gave the same sheet bytes: {'YES' if len(seen) == 1 else 'NO - ' + str(len(seen)) + ' versions'}")


def crosscheck(python, tool, pics, sheet, out_dir):
    """Measure-Thumbs.py (Pillow) on the same source pictures, and on this tool's own 64x48 thumbnails."""
    say()
    say("== Cross-check with Pillow: Measure-Thumbs.py, 64x48, no dithering ==")
    cells = [(p, c) for p, c in zip(pics, sheet["cells"]) if c is not None]
    thumbs = [fit(p["img"], 64, 48) for p, _c in cells]
    n = len(cells)
    mine = {"coded": sum(len(c["data"]) for _p, c in cells) / n,
            "shared": sum(psnr(t, shown_rgb(c["idx"], sheet["pal"])) for t, (_p, c) in zip(thumbs, cells)) / n,
            "512": sum(psnr(t, t.translate(SNAPV)) for t in thumbs) / n}
    fixed = make_sheet(thumbs, 64, 48, pal=IDENTITY)
    mine["fixed"] = sum(psnr(t, shown_rgb(c["idx"], IDENTITY)) for t, c in zip(thumbs, fixed["cells"])) / n
    mine["fixed coded"] = sum(len(c["data"]) for c in fixed["cells"]) / n
    folder = os.path.join(out_dir, "xcheck")
    os.makedirs(folder, exist_ok=True)
    own = []
    for k, t in enumerate(thumbs):
        own.append(os.path.join(folder, f"thumb-{k + 1:02}.png"))
        QImage(t, 64, 48, 192, QImage.Format_RGB888).save(own[-1], "PNG")
    say(f"{'':44} {'coded':>7} {'shared':>7} {'fixed':>7} {'fixed coded':>11} {'512':>6} {'colours':>8}")
    say(f"{'this tool (QImage, 16 reserved, no 0xE3)':44} {mine['coded']:7.0f} {mine['shared']:7.2f} "
        f"{mine['fixed']:7.2f} {mine['fixed coded']:11.0f} {mine['512']:6.2f} {sheet['info']['seen']:8}")
    for label, files in (("Pillow on the same source pictures", [p["path"] for p, _c in cells]),
                         ("Pillow on this tool's 64x48 thumbnails", own)):
        run = subprocess.run([python, "-I", tool] + files, capture_output=True, text=True, timeout=600)
        got = {}
        for ln in run.stdout.splitlines():
            m = re.match(r"\s*64x48\s+(fixed|shared)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+([\d.]+)", ln)
            if m:
                got[m.group(1)] = (int(m.group(3)), float(m.group(6)))
            m = re.match(r"\s*64x48\s+the 512 colours.*?: ([\d.]+) dB; (\d+) of them", ln)
            if m:
                got["512"] = (float(m.group(1)), int(m.group(2)))
        if len(got) < 3:
            say(f"{label:44} FAILED (exit {run.returncode}): {(run.stderr or run.stdout).strip()[-200:]}")
            continue
        say(f"{label:44} {got['shared'][0]:7} {got['shared'][1]:7.1f} {got['fixed'][1]:7.1f} "
            f"{got['fixed'][0]:11} {got['512'][0]:6.1f} {got['512'][1]:8}")
        say(f"{'   difference (this tool - Pillow)':44} {mine['coded'] - got['shared'][0]:+7.0f} "
            f"{mine['shared'] - got['shared'][1]:+7.2f} {mine['fixed'] - got['fixed'][1]:+7.2f} "
            f"{mine['fixed coded'] - got['fixed'][0]:+11.0f} {mine['512'] - got['512'][0]:+6.2f} "
            f"{sheet['info']['seen'] - got['512'][1]:+8}")
    say("(Measure-Thumbs.py scales with LANCZOS, has no reserved entries and no 0xE3 rule, and prints one decimal.)")


# --- the font and the 320x256 screen ------------------------------------------------------------------

_FOLD = {"\u2013": "-", "\u2014": "-", "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
         "\u00a9": "\x7f", "\u00a3": "`", "`": "'", "\u00d7": "x", "\u00df": "ss", "\u00f8": "o", "\u00d8": "O"}


def fold(text):
    """The text in the ROM font's 96 characters: accents stripped, anything else '?'."""
    out = []
    for ch in unicodedata.normalize("NFKD", str(text)):
        if unicodedata.combining(ch):
            continue
        ch = _FOLD.get(ch, ch)
        out.append(ch if all(32 <= ord(c) <= 127 for c in ch) else "?")
    return "".join(out)


def wrap(text, width, lines):
    """Word wrap to `lines` lines of `width`; '..' ends the last one when the text was cut."""
    out, cur = [], ""
    for word in fold(text).split():
        while len(word) > width:
            if cur:
                out.append(cur)
                cur = ""
            out.append(word[:width])
            word = word[width:]
        if not word:
            continue
        if not cur:
            cur = word
        elif len(cur) + 1 + len(word) <= width:
            cur += " " + word
        else:
            out.append(cur)
            cur = word
    if cur:
        out.append(cur)
    if len(out) > lines:
        out = out[:lines]
        out[-1] = out[-1][:width - 2].rstrip() + ".."
    return out


def load_font(rom):
    """96 glyphs of 8 rows from a 48K ROM (0x3D00..0x3FFF); a painted monospace face when there is none."""
    for path in [rom] if rom else ROMS:
        if path and os.path.isfile(path) and os.path.getsize(path) >= 0x4000:
            with open(path, "rb") as f:
                f.seek(0x3D00)
                data = f.read(768)
            return [list(data[g * 8:g * 8 + 8]) for g in range(96)], f"the ZX Spectrum ROM font ({path})"
    from PySide6.QtGui import QColor, QFont, QPainter
    if QCoreApplication.instance() is None:
        QGuiApplication([])                   # a font needs it; nothing else in this tool does
    font = QFont("Courier New")
    font.setPixelSize(8)
    font.setStyleStrategy(QFont.NoAntialias)
    glyphs = []
    for g in range(96):
        img = QImage(8, 8, QImage.Format_RGB32)
        img.fill(QColor(0, 0, 0))
        painter = QPainter(img)
        painter.setFont(font)
        painter.setPen(QColor(255, 255, 255))
        painter.drawText(0, 7, chr(32 + g))
        painter.end()
        glyphs.append([sum(0x80 >> x for x in range(8) if img.pixelColor(x, y).red() > 127) for y in range(8)])
    return glyphs, "a QPainter monospace face (NO ROM FILE WAS FOUND: not the Next's font)"


class Screen:
    """320x256 palette indices, row by row; text in the font's glyphs at 8 or 7 pixels a character."""
    W, H = 320, 256

    def __init__(self, glyphs):
        self.px = bytearray(self.W * self.H)
        self.glyphs = glyphs
        self.narrow, self.clipped = [], 0
        for rows in glyphs:
            if not any(r & 0x80 for r in rows):
                self.narrow.append([(r << 1) & 0xFF for r in rows])       # the blank left column goes
            else:
                self.clipped += 1 if any(r & 0x01 for r in rows) else 0    # no blank column: the right one
                self.narrow.append(list(rows))

    def rect(self, x, y, w, h, c):
        for yy in range(max(0, y), min(self.H, y + h)):
            self.px[yy * self.W + x:yy * self.W + x + w] = bytes((c,)) * w

    def frame(self, x, y, w, h, c):
        self.rect(x, y, w, 1, c)
        self.rect(x, y + h - 1, w, 1, c)
        self.rect(x, y, 1, h, c)
        self.rect(x + w - 1, y, 1, h, c)

    def blit(self, x, y, w, h, idx):
        for yy in range(h):
            self.px[(y + yy) * self.W + x:(y + yy) * self.W + x + w] = idx[yy * w:(yy + 1) * w]

    def text(self, x, y, text, ink, narrow=False):
        step = 7 if narrow else 8
        for ch in fold(text):
            rows = (self.narrow if narrow else self.glyphs)[ord(ch) - 32]
            for r, bits in enumerate(rows):
                for b in range(step):
                    if bits & (0x80 >> b) and 0 <= x + b < self.W and 0 <= y + r < self.H:
                        self.px[(y + r) * self.W + x + b] = ink
            x += step
        return x

    def save(self, path, pal):
        table = [0xFF000000 | (r << 16) | (g << 8) | b for r, g, b in map(rgb9, pal)]
        img = QImage(bytes(self.px), self.W, self.H, self.W, QImage.Format_Indexed8).copy()
        img.setColorTable(table)
        ok = img.save(path, "PNG")
        big = img.scaled(self.W * 3, self.H * 3, Qt.IgnoreAspectRatio, Qt.FastTransformation)
        ok = big.save(path[:-4] + "-x3.png", "PNG") and ok
        back = QImage(path).convertToFormat(QImage.Format_RGB888)
        raw, bpl = bytes(back.constBits()), back.bytesPerLine()
        same = all(raw[y * bpl:y * bpl + self.W * 3] ==
                   shown_rgb(self.px[y * self.W:(y + 1) * self.W], pal) for y in range(self.H))
        margins = not any(self.px[:8 * self.W]) and not any(self.px[248 * self.W:])
        return ok and same and back.width() == self.W and back.height() == self.H, margins


def fit_status(parts, room):
    """title - author - category - size in `room` characters: the title and the author give way, the
    longer of the two first, each keeping eight characters at least."""
    parts = [fold(p) for p in parts]
    while len(" - ".join(p for p in parts if p)) > room and max(len(parts[0]), len(parts[1])) > 8:
        k = 0 if len(parts[0]) >= len(parts[1]) else 1
        cut = parts[k][:-2] if parts[k].endswith("..") else parts[k][:-1]
        parts[k] = cut[:-1].rstrip() + ".."
    return " - ".join(p for p in parts if p)[:room]


def status_line(scr, e):
    """The selected entry at y 240, at 7 pixels a character; returns the length of the untrimmed line."""
    label = LABELS[e["source"]]
    parts = [e["title"], e["author"] or e.get("author_hint", ""), e["category"], e["size"] or e["year"]]
    x = scr.text(6, 240, label, CYAN, narrow=True)
    scr.text(x + 14, 240, fit_status(parts, 44 - len(label) - 2), WHITE, narrow=True)
    return len(" - ".join(fold(p) for p in parts if p)) + len(label) + 2


def top_lines(scr, left, right, buttons, address):
    scr.text(8, 8, left, YELLOW)
    scr.text(312 - 8 * len(right), 8, right, YELLOW)
    scr.rect(0, 17, 320, 10, BAR)
    scr.text(8, 18, buttons, WHITE, narrow=True)
    scr.text(312 - 7 * len(address), 18, address, WHITE, narrow=True)


def grid_mock(glyphs, title, entries, pics, sheet, total, page, cols, rows, cell_w, cell_h, chars, address):
    w, h = sheet["w"], sheet["h"]
    scr = Screen(glyphs)
    pages = max(1, (total + PAGE - 1) // PAGE)
    top_lines(scr, f"Unite!  {title}", f"page {page}/{pages}   {total} results",
              "[S Search] [L Latest] [R Random]", address)
    x_left = (320 - cols * cell_w) // 2
    selected = 1
    for n in range(cols * rows):
        if n >= len(entries):
            break
        cx, cy = x_left + (n % cols) * cell_w, 30 + (n // cols) * cell_h
        px, py = cx + (cell_w - w) // 2, cy + 1
        cell = sheet["cells"][n]
        if cell is None:
            scr.rect(px, py, w, h, HOLE)
            scr.frame(px, py, w, h, GREY)
            name = LABELS[entries[n]["source"]]
            scr.text(px + (w - 8 * len(name)) // 2, py + h // 2 - 4, name, CYAN)
        else:
            scr.blit(px, py, w, h, cell["idx"])
        if n == selected:
            scr.frame(px - 1, py - 1, w + 2, h + 2, YELLOW)
        for k, line in enumerate(wrap(entries[n]["title"], chars, 2)):
            scr.text(cx + (cell_w - 7 * len(line)) // 2, py + h + 2 + 8 * k, line, WHITE, narrow=True)
    full = status_line(scr, entries[selected])
    return scr, full


def detail_mock(glyphs, e, detail, sheet, number, total, address):
    scr = Screen(glyphs)
    top_lines(scr, "Unite!  Detail", f"{number} of {total}", "[D Download] [Z Zoom] [<> Pics]", address)
    scr.blit(8, 30, 160, 120, sheet["cells"][0]["idx"])
    x, y = 176, 30
    for line in wrap(e["title"], 20, 3):
        scr.text(x, y, line, YELLOW, narrow=True)
        y += 8
    y += 4
    props = [("From", LABELS[e["source"]]), ("By", detail.get("AUTH") or e["author"]), ("Type", e["category"]),
             ("Size", e["size"]), ("Date", detail.get("DATE", "")), ("Ver", detail.get("VER", "")),
             ("Hits", detail.get("HITS", "")), ("Rate", "-"), ("File", detail.get("LINK", ""))]
    for name, value in props:
        lines = wrap(str(value), 15, 2) if value else []
        if not lines or y + 8 * len(lines) > 150:
            continue
        scr.text(x, y, name, CYAN, narrow=True)
        for line in lines:
            scr.text(x + 5 * 7, y, line, WHITE, narrow=True)
            y += 8
    desc = wrap(detail.get("DESC", "") or "(no description)", 44, 10)
    for k, line in enumerate(desc):
        scr.text(6, 156 + 8 * k, line, WHITE, narrow=True)
    x = scr.text(6, 240, "D Download", YELLOW, narrow=True)
    name = fold(detail.get("LINK", ""))[:44 - 10 - 2 - 2 - len(e["size"])]
    scr.text(x + 14, 240, f"{name}  {e['size']}", WHITE, narrow=True)
    return scr, len(fold(detail.get("DESC", ""))), len(desc)


# --- main ---------------------------------------------------------------------------------------------

def load_probe():
    spec = importlib.util.spec_from_file_location("probe_catalogue", os.path.join(HERE, "Probe-Catalogue.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_list(cache, name, make):
    path = os.path.join(cache, name)
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f), f"read from {path}"
    cat = make()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cat.as_json(), f, indent=1)
    return cat.as_json(), f"asked now ({cat.seconds:.2f} s) and kept as {path}"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--cache", help="folder outside the repo for the lists and the downloaded pictures")
    ap.add_argument("--out", help="folder outside the repo for the results, the mocks and the sheets")
    ap.add_argument("--rom", help="a 16K 48K ROM file to read the font from (never copied)")
    ap.add_argument("--search", default="santa", help="the search whose first page is measured")
    ap.add_argument("--address", default="10.0.0.31", help="the PC's address shown on the mocks")
    ap.add_argument("--max-downloads", type=int, default=80, help="pictures this run may fetch")
    ap.add_argument("--crosscheck", nargs=2, metavar=("PYTHON", "MEASURE_THUMBS"),
                    help="a Python with Pillow and the plan's Measure-Thumbs.py, to compare with")
    ap.add_argument("--thread-probe", choices=("none", "core", "gui"), help=argparse.SUPPRESS)
    ap.add_argument("--probe-files", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.thread_probe:
        return thread_probe(args.thread_probe, args.probe_files)
    if not args.cache or not args.out:
        ap.error("--cache and --out are needed")
    for folder in (args.cache, args.out):
        if os.path.abspath(folder).lower().startswith(REPO.lower() + os.sep):
            ap.error(f"{folder} is inside the repo: generated files stay out of it")
        os.makedirs(folder, exist_ok=True)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    t_start = time.perf_counter()
    say(f"Make-NextPics.py, PySide6 {__import__('PySide6').__version__}, Python {sys.version.split()[0]}; "
        f"application object: {QCoreApplication.instance()}")
    say(f"modules from {os.path.dirname(api.__file__)}")
    selftest()

    probe = load_probe()
    say()
    say("== The lists ==")
    latest, how = load_list(args.cache, "latest.json", probe.latest)
    say(f"Latest: {len(latest['entries'])} entries, {how}")
    name = "search-" + re.sub(r"[^a-z0-9]+", "-", args.search.lower()) + ".json"
    found, how = load_list(args.cache, name, lambda: probe.search(args.search))
    say(f"Search '{args.search}': {len(found['entries'])} entries, {how}")
    for label, cat in (("Latest", latest), (f"Search '{args.search}'", found)):
        for src, s in cat["sources"].items():
            if not s["ok"]:
                say(f"  {label}: {LABELS[src]} is missing from this list: {s['flag']}")

    pages = [("Latest, page 1 (entries 1-12)", latest["entries"][:PAGE]),
             ("Latest, page 2 (entries 13-24)", latest["entries"][PAGE:2 * PAGE]),
             ("Latest, page 4 (entries 37-48)", latest["entries"][3 * PAGE:4 * PAGE]),
             (f"Search '{args.search}', page 1", found["entries"][:PAGE])]
    tags = ("latest-p1", "latest-p2", "latest-p4", "search-p1")
    budget = [args.max_downloads]
    say()
    say("== The source pictures ==")
    say(f"{'page':6} {'#':>2} {'src':5} {'title':24} {'picture':16} {'frames':>6} {'bytes':>8} {'fetched in':>10}")
    page_pics, stats, seen_urls = [], collections.defaultdict(list), set()
    for p, (_label, entries) in enumerate(pages, 1):
        pics = [get_picture(e, args.cache, probe, budget) for e in entries]
        page_pics.append(pics)
        for k, pic in enumerate(pics, 1):
            e = pic["entry"]
            what = f"{pic['fmt']} {pic['w']}x{pic['h']}" if pic["img"] is not None else "-"
            secs = pic["seconds"] if pic["seconds"] is not None else pic.get("earlier")
            took = "cache" if secs is None else f"{secs:.2f} s{' ' if pic['seconds'] is not None else '*'}"
            say(f"{p:6} {k:2} {LABELS[e['source']]:5} {fold(e['title'])[:24]:24} {what[:16]:16} "
                f"{pic['frames'] or '-':>6} {pic['bytes'] or '-':>8} {took:>10}"
                f"{'  ' + pic['error'] if pic['error'] else ''}")
            if secs is not None and not pic["error"] and pic["url"] not in seen_urls:
                seen_urls.add(pic["url"])
                stats[e["source"]].append((secs, pic["bytes"]))
    for src, got in stats.items():
        secs = sorted(s for s, _b in got)
        say(f"{LABELS[src]}: {len(got)} pictures, {secs[0]:.2f} / {secs[len(secs) // 2]:.2f} / "
            f"{secs[-1]:.2f} s each to fetch (min / median / max), {sum(b for _s, b in got) // len(got)} bytes "
            f"on average")
    say(f"{args.max_downloads - budget[0]} downloads this run; * = from the cache, timed when it was fetched; "
        f"'cache' = fetched before the timing was kept")

    say()
    say("== Bytes and PSNR ==")
    say("raw / coded = bytes of one picture (R = sent raw, the code was not smaller). PSNR against the")
    say("true-colour thumbnail, in dB: shared = this page's palette; fixed = all 256 entries at their identity")
    say("colour; 512 = every pixel at its nearest 9-bit colour (no palette can do better without dithering).")
    all_sheets = []
    for (label, _entries), pics in zip(pages, page_pics):
        all_sheets.append(page_tables(label, pics))
    rule_tables(page_pics[0])

    # Three single pictures: the detail entry, one more GetIt entry, and a Spectrum screen if there is one.
    usable = [p for pics in page_pics for p in pics if p["img"] is not None]
    getits = [p for p in page_pics[0] if p["img"] is not None and p["entry"]["source"] == "getit"]
    detail_pic = next((p for p in getits if "santa" in p["entry"]["title"].lower()), None) \
        or (getits[1] if len(getits) > 1 else usable[0])
    chosen = [detail_pic]
    chosen += [p for p in getits if p is not detail_pic][1:2]
    zx = [p for p in usable if p["fmt"] == "scr"]
    chosen += zx[:1] if zx else [p for p in usable if not any(p is c for c in chosen)][:1]
    made = big_tables(chosen)
    if not zx:
        say("(none of the three pages had a ZX Spectrum screen: the third picture is another entry.)")

    thread_tables(page_pics[0], args.out)
    if args.crosscheck:
        crosscheck(args.crosscheck[0], args.crosscheck[1], page_pics[0], all_sheets[0][(64, 48)], args.out)

    say()
    say("== The sheets and the mocks ==")
    for tag, sheets in zip(tags, all_sheets):
        for (w, h), sheet in sheets.items():
            path = os.path.join(args.out, f"{tag}-{w}x{h}.sheet")
            with open(path, "wb") as f:
                f.write(sheet_body(sheet))
    say(f"sheets as bytes (512 palette, then cell / flags / length / bytes): {args.out}{os.sep}*.sheet")
    glyphs, face = load_font(args.rom)
    say(f"text face: {face}")
    total = len(latest["entries"])
    mocks = []
    scr, full = grid_mock(glyphs, "Latest", pages[0][1], page_pics[0], all_sheets[0][(64, 48)], total, 1,
                          4, 3, 80, 68, 11, args.address)
    mocks.append(("mock-A-grid-4x3-64x48.png", scr, all_sheets[0][(64, 48)]["pal"]))
    say(f"status line of the selected entry: {full} characters; 40 fit at 8 pixels, 44 at 7 (it is drawn at 7)")
    scr, _full = grid_mock(glyphs, "Latest", pages[0][1], page_pics[0], all_sheets[0][(96, 72)], total, 1,
                           3, 2, 106, 100, 14, args.address)
    mocks.append(("mock-B-grid-3x2-96x72.png", scr, all_sheets[0][(96, 72)]["pal"]))
    scr, _full = grid_mock(glyphs, "Latest", pages[1][1], page_pics[1], all_sheets[1][(64, 48)], total, 2,
                           4, 3, 80, 68, 11, args.address)
    mocks.append(("mock-A2-grid-4x3-page2.png", scr, all_sheets[1][(64, 48)]["pal"]))
    e = detail_pic["entry"]
    detail_path = os.path.join(args.cache, f"getit-detail-{e['id']}.json")
    if e["source"] == "getit" and not os.path.isfile(detail_path):
        with open(detail_path, "w", encoding="utf-8") as f:
            json.dump(api.getit_parse_detail(api.getit_fetch(f"/nx/{e['id']}/f/")), f)
    detail = {}
    if os.path.isfile(detail_path):
        with open(detail_path, encoding="utf-8") as f:
            detail = json.load(f)
    sheet = made[(e["id"], 160, 120)][0]
    scr, desc_len, desc_lines = detail_mock(glyphs, e, detail, sheet, latest["entries"].index(e) + 1, total,
                                            args.address)
    mocks.append(("mock-C-detail-160x120.png", scr, sheet["pal"]))
    say(f"detail: {LABELS[e['source']]} {e['id']} '{fold(e['title'])}'; its description is {desc_len} characters, "
        f"{desc_lines} lines of 44 are drawn")
    for name, scr, pal in mocks:
        path = os.path.join(args.out, name)
        ok, margins = scr.save(path, pal)
        say(f"{path}  (and -x3): {'320x256, every pixel a palette colour' if ok else 'CHECK FAILED'}; "
            f"rows 0-7 and 248-255 {'untouched' if margins else 'TOUCHED'}")
    say(f"7-pixel glyphs: {scr.clipped} of 96 have no blank column and lose their right one")
    say()
    say(f"whole run: {time.perf_counter() - t_start:.1f} s")
    with open(os.path.join(args.out, "results-0c.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(OUT) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
