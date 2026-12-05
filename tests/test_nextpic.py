"""zxnu_nextpic: the pictures of the bridge's /u/sheet, as the ZX Spectrum Next
stores them (one palette of the Next's colours for a page, thumbnails stored
column by column and run-length coded).

Every picture is made here, pixel by pixel, with QImage: no file, no network,
no application object. decode_sheet, the module's own "other end", reads each
body back.

Run with: python test_nextpic.py
"""
import os
import random
import sys
import threading

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from PySide6.QtCore import QBuffer, QByteArray, QCoreApplication, QIODevice    # noqa: E402
from PySide6.QtGui import QImage                                                # noqa: E402

import zxnu_nextpic as nextpic                                                  # noqa: E402
from zxnu_nextpic import (FLAG_CODED, FLAG_NO_PICTURE, FREE, RESERVED, decode_sheet,   # noqa: E402
                          make_picture, make_sheet, pending_bytes, picture_bytes,
                          picture_pending_bytes, rle_decode, rle_encode, sheet_bytes, thumbnail,
                          to_columns, to_rows)
from zxnu_media import zxscr_qimage_from_bytes                                  # noqa: E402

ok = True
LEVEL = [round(v * 255 / 7) for v in range(8)]          # a 3-bit level as a display shows it
# The nineteen entries of the user interface, as docs/PROTOCOL.md of ZXNextRemote lists them
# (sixteen until 9.7.82: 0x0C, 0x60 and 0x6C are the dark tints of the grid's titles).
DOCUMENTED = (0x00, 0x01, 0x02, 0x03, 0x0C, 0x1C, 0x1F, 0x24, 0x49, 0x60, 0x6C, 0x6D, 0x92, 0xB6,
              0xC0, 0xE0, 0xF0, 0xFC, 0xFF)
NFREE = 256 - len(DOCUMENTED)                           # 237: the entries a page's colours go to


def check(name, cond, detail=""):
    global ok
    print(("PASS " if cond else "FAIL ") + name + ("  " + str(detail) if detail else ""))
    if not cond:
        ok = False


def raises(fn, *args):
    try:
        fn(*args)
    except ValueError:
        return True
    return False


def rgb8(triple):
    """A colour of three 3-bit levels as 0..255 each."""
    return tuple(LEVEL[v] for v in triple)


def image(w, h, colour_at, fmt=QImage.Format_RGB32):
    """A QImage of w x h whose pixel (x, y) is colour_at(x, y): (r, g, b) or (r, g, b, a)."""
    img = QImage(w, h, fmt)
    for y in range(h):
        for x in range(w):
            c = colour_at(x, y)
            a = c[3] if len(c) > 3 else 255
            img.setPixel(x, y, (a << 24) | (c[0] << 16) | (c[1] << 8) | c[2])
    return img


def file_bytes(img, kind="PNG", quality=-1):
    held = QByteArray()
    buf = QBuffer(held)
    buf.open(QIODevice.WriteOnly)
    assert img.save(buf, kind, quality), kind
    return bytes(held.data())


def png(w, h, colour_at, fmt=QImage.Format_RGB32):
    return file_bytes(image(w, h, colour_at, fmt))


def pixel(rgb, pw, x, y):
    return tuple(rgb[(y * pw + x) * 3:(y * pw + x) * 3 + 3])


def shown(sheet_dict, record, x, y):
    """The 3-bit colour the Next shows at (x, y) of a decoded record."""
    return sheet_dict["palette"][record["pixels"][x * sheet_dict["ph"] + y]]


def one(thumb, pw=64, ph=48):
    """A sheet of one thumbnail, through the bytes and back: (decoded, its record)."""
    back = decode_sheet(sheet_bytes(make_sheet([thumb], pw, ph), 1))
    return back, back["records"][0]


def runs_of(code):
    """[(first pixel, pixels, is a repeat)] for each run of a coded string."""
    out, at, i = [], 0, 0
    while i < len(code):
        c = code[i]
        size = c + 1 if c < 128 else c - 126
        out.append((at, size, c >= 128))
        at += size
        i += 2 + c if c < 128 else 2
    return out


# 300 colours of the Next, none of them black, a reserved entry's or a key's: plenty for a page
# that wants more than its 237.
KEYS = {(7, 0, 6), (7, 0, 7)}
SHOWN = {(i >> 5, (i >> 2) & 7, ((i & 3) << 1) | (1 if i & 3 else 0)) for i in RESERVED}
MANY = [(r, g, b) for r in range(8) for g in range(8) for b in range(8)
        if (r, g, b) not in KEYS and (r, g, b) not in SHOWN][:300]


# =====================================================================
def phase_code():
    print("=== the run-length code ===")
    check("nothing codes to nothing", rle_encode(b"") == b"" and rle_decode(b"") == b"")
    check("c under 128: c + 1 pixels as they are",
          rle_decode(b"\x00\x09") == b"\x09" and rle_decode(b"\x02abc") == b"abc"
          and rle_decode(b"\x7f" + bytes(range(128))) == bytes(range(128)))
    check("c of 128 or more: the next byte c - 126 times, 2 to 129",
          rle_decode(b"\x80\x09") == b"\x09" * 2 and rle_decode(b"\x81\x09") == b"\x09" * 3
          and rle_decode(b"\xff\x09") == b"\x09" * 129)
    check("runs follow each other", rle_decode(b"\x01ab\x82\x07\x00c") == b"ab" + b"\x07" * 4 + b"c")
    check("a code that stops inside a run is refused",
          raises(rle_decode, b"\x02ab") and raises(rle_decode, b"\x81") and raises(rle_decode, b"\x00"))
    check("three alike are a repeat", rle_encode(b"\x05" * 3) == b"\x81\x05")
    check("129 alike are one repeat, 130 a repeat and a pixel",
          rle_encode(b"\x07" * 129) == b"\xff\x07" and rle_encode(b"\x07" * 130) == b"\xff\x07\x00\x07")
    check("258 alike are two repeats", rle_encode(b"\x07" * 258) == b"\xff\x07\xff\x07")
    check("pixels that differ are literal", rle_encode(b"abc") == b"\x02abc")
    check("two alike with no literal open are a repeat", rle_encode(b"aab") == b"\x80a\x00b")
    check("two alike inside a literal stay in it", rle_encode(b"baab") == b"\x03baab")
    check("three alike close the literal", rle_encode(b"baaab") == b"\x00b\x81a\x00b")
    check("128 literals are one run, 129 are two",
          rle_encode(bytes(range(128))) == b"\x7f" + bytes(range(128))
          and rle_encode(bytes(range(129))) == b"\x7f" + bytes(range(128)) + b"\x00\x80")
    rnd = random.Random(7)
    samples = [bytes(range(256)) * 3, bytes(300), b"\x07" * 129 + b"\x08", b"ab" * 200,
               bytes((1, 1, 2, 2, 3)) * 99, bytes(rnd.randrange(256) for _ in range(5000)),
               bytes(rnd.choice((3, 3, 3, 9)) for _ in range(5000)),
               b"".join(bytes((rnd.randrange(4),)) * rnd.randrange(1, 300) for _ in range(200))]
    check("every pattern survives the coder and the decoder",
          all(rle_decode(rle_encode(s)) == s for s in samples))
    check("the code is never longer than a byte in 128 more",
          all(len(rle_encode(s)) <= len(s) + (len(s) + 127) // 128 for s in samples))
    check("columns and rows are each other's inverse",
          to_rows(to_columns(bytes(range(12)), 4), 3) == bytes(range(12))
          and to_columns(bytes(range(12)), 4) == bytes((0, 4, 8, 1, 5, 9, 2, 6, 10, 3, 7, 11)))


def phase_palette():
    print("=== the palette: nineteen reserved entries, 237 for the page, never 0xE3 ===")
    check("the reserved entries are the nineteen of the document", RESERVED == DOCUMENTED
          and len(FREE) == NFREE and not set(FREE) & set(RESERVED) and len(set(FREE)) == NFREE)
    # A page of 260 colours, each used once less than the one before: 260 pixels of the first,
    # one of the last (33930 pixels of the page's 12 * 3072), and black after them.
    flat = [MANY[k] for k in range(260) for _ in range(260 - k)]
    flat += [(0, 0, 0)] * (12 * 3072 - len(flat))
    thumbs = []
    for k in range(12):
        part = flat[k * 3072:(k + 1) * 3072]
        thumbs.append(thumbnail(png(64, 48, lambda x, y: rgb8(part[y * 64 + x])), 64, 48))
    sheet = make_sheet(thumbs, 64, 48)
    pal = sheet["palette"]
    back = decode_sheet(sheet_bytes(sheet, 1))
    check("the palette is 512 bytes, two an entry", len(pal) == 512 and len(back["palette"]) == 256)
    check("the reserved entries keep their power-on value: RRRGGGBB = i, ninth bit = b1 OR b0",
          all(pal[2 * i] == i and pal[2 * i + 1] == (1 if i & 3 else 0) for i in RESERVED),
          [(i, pal[2 * i], pal[2 * i + 1]) for i in RESERVED])
    check("the second byte of every entry is 0 or 1", set(pal[1::2]) <= {0, 1})
    check("no entry's first byte is 0xE3", 0xE3 not in pal[0::2])
    check("the 237 free entries hold the page's 237 most used colours, the most used first",
          [back["palette"][i] for i in FREE] == MANY[:NFREE],
          [back["palette"][i] for i in FREE][:3])
    check("the same pictures give the same bytes again",
          sheet_bytes(make_sheet(thumbs, 64, 48), 1) == sheet_bytes(sheet, 1))
    counted = {c: 0 for c in MANY}
    wrong = 0
    for k, rec in enumerate(back["records"]):
        part = flat[k * 3072:(k + 1) * 3072]
        for y in range(48):
            for x in range(64):
                want, got = part[y * 64 + x], shown(back, rec, x, y)
                if want in MANY[:NFREE] or want == (0, 0, 0):
                    wrong += want != got
                else:
                    counted[want] += got in MANY[NFREE:]
    check("a colour that has an entry is shown exactly", wrong == 0, wrong)
    check("a colour left out is shown as a colour that has one", not any(counted.values()))

    # The colours a reserved entry shows take none of the 237.
    stripes = [(0, 0, 0), (7, 7, 7), (7, 0, 0), (0, 7, 0), (0, 0, 3), (2, 2, 3)]
    back, rec = one(thumbnail(png(64, 48, lambda x, y: rgb8(stripes[x * 6 // 64])), 64, 48))
    used = sorted(set(rec["pixels"]))
    check("black, white, red, green and two more are the reserved entries themselves",
          used == [0x00, 0x01, 0x1C, 0x49, 0xE0, 0xFF], [hex(i) for i in used])
    check("and the free entries stay black", all(back["palette"][i] == (0, 0, 0) for i in FREE))
    check("each stripe shows its own colour",
          all(shown(back, rec, x, 20) == stripes[x * 6 // 64] for x in range(64)))

    # The two colours whose first byte is the key.
    magenta = thumbnail(png(64, 48, lambda x, y: (255, 0, 255) if x < 32 else (255, 0, 219)), 64, 48)
    sheet = make_sheet([magenta], 64, 48)
    back, rec = one(magenta)
    check("a page of BRIGHT magenta has no 0xE3 in its palette all the same",
          0xE3 not in sheet["palette"][0::2])
    check("BRIGHT magenta is shown as its neighbour (219, 0, 255), the other as (219, 0, 219)",
          shown(back, rec, 5, 5) == (6, 0, 7) and shown(back, rec, 40, 5) == (6, 0, 6),
          (shown(back, rec, 5, 5), shown(back, rec, 40, 5)))
    check("no pixel of any sheet above is an entry of first byte 0xE3 (there is none to be)",
          all(sheet["palette"][2 * i] != 0xE3 for i in set(rec["pixels"])))
    back = decode_sheet(sheet_bytes(make_sheet([None, None], 64, 48), 1))
    check("a page with no picture at all still has its palette, reserved entries in place",
          len(back["palette"]) == 256 and back["palette"][0xFF] == (7, 7, 7)
          and back["palette"][0x1C] == (0, 7, 0) and back["palette"][0x03] == (0, 0, 7)
          and back["palette"][0x01] == (0, 0, 3) and all(back["palette"][i] == (0, 0, 0) for i in FREE))


def phase_decode_and_fit():
    print("=== decoding a picture, and the fit ===")
    red = (255, 0, 0)
    wide = thumbnail(png(128, 48, lambda x, y: red), 64, 48)
    check("a thumbnail is pw * ph * 3 bytes", len(wide) == 64 * 48 * 3)
    check("a wide picture: 64 x 24 in the middle, black above and below",
          all(pixel(wide, 64, x, y) == (red if 12 <= y < 36 else (0, 0, 0))
              for x in range(64) for y in range(48)))
    tall = thumbnail(png(24, 96, lambda x, y: red), 64, 48)
    check("a tall picture: 12 x 48 in the middle, black on both sides",
          all(pixel(tall, 64, x, y) == (red if 26 <= x < 38 else (0, 0, 0))
              for x in range(64) for y in range(48)))
    odd = thumbnail(png(100, 33, lambda x, y: red), 64, 48)
    rows = [y for y in range(48) if pixel(odd, 64, 0, y) == red]
    check("100 x 33 becomes 64 x 21, rows 13 to 33", rows == list(range(13, 34)), rows)
    small = thumbnail(png(4, 3, lambda x, y: red), 64, 48)
    check("a small picture of the same shape is scaled up to fill", small == bytes(red) * (64 * 48))
    exact = thumbnail(png(64, 48, lambda x, y: (x * 4, y * 5, 7)), 64, 48)
    check("a picture already 64 x 48 is not touched",
          all(pixel(exact, 64, x, y) == (x * 4, y * 5, 7) for x in range(64) for y in range(48)))
    line = thumbnail(png(600, 2, lambda x, y: red), 64, 48)
    check("a picture far too wide keeps one row at least",
          sum(1 for y in range(48) if pixel(line, 64, 32, y) == red) == 1)
    clear = thumbnail(png(64, 48, lambda x, y: (255, 255, 255, 0) if x < 32 else (255, 255, 255, 128),
                          QImage.Format_ARGB32), 64, 48)
    check("a transparent picture is shown on black",
          pixel(clear, 64, 5, 5) == (0, 0, 0) and pixel(clear, 64, 50, 5) == (128, 128, 128),
          (pixel(clear, 64, 5, 5), pixel(clear, 64, 50, 5)))
    for w, h in ((32, 24), (96, 72)):
        check(f"256 x 192 fills {w} x {h}",
              thumbnail(png(256, 192, lambda x, y: red), w, h) == bytes(red) * (w * h))
    square = thumbnail(png(256, 192, lambda x, y: red), 16, 16)
    check("256 x 192 in 16 x 16 is 16 x 12, two black rows above and below",
          [y for y in range(16) if pixel(square, 16, 8, y) == red] == list(range(2, 14)))

    solid = image(32, 24, lambda x, y: (0, 255, 0))
    for kind, quality in (("PNG", -1), ("JPG", 100), ("BMP", -1), ("WEBP", 90)):
        t = thumbnail(file_bytes(solid, kind, quality), 64, 48)
        got = pixel(t, 64, 32, 24) if t else None
        check(f"a {kind} file is decoded", t is not None and got[1] > 245 and got[0] < 10 and got[2] < 10, got)
    # An animated GIF made by hand (1 x 1, a white frame then a black one).
    frame = bytes.fromhex("21f904000a000000" "2c000000000100010000" "0202440100")
    gif = (b"GIF89a" + bytes.fromhex("01000100800000" "ffffff000000") + frame
           + frame.replace(b"\x44\x01", b"\x4c\x01") + b";")
    check("an animated GIF gives its first frame", thumbnail(gif, 16, 16) == b"\xff" * (16 * 16 * 3))
    # A ZX Spectrum screen: 6144 bytes of pixels (none set) and 768 attributes, BRIGHT red paper
    # on the left half and BRIGHT white paper on the right.
    scr = bytes(6144) + bytes((0x50 if k % 32 < 16 else 0x78) for k in range(768))
    t = thumbnail(scr, 64, 48)
    check("a 6912-byte Spectrum screen is decoded: 256 x 192, so it fills 64 x 48",
          t is not None and pixel(t, 64, 5, 5) == (255, 0, 0) and pixel(t, 64, 60, 40) == (255, 255, 255),
          t and (pixel(t, 64, 5, 5), pixel(t, 64, 60, 40)))
    back, rec = one(t)
    check("and its BRIGHT red and white are two reserved entries",
          sorted(set(rec["pixels"])) == [0xE0, 0xFF], sorted(set(rec["pixels"])))
    check("what is not a picture is None, never an exception",
          thumbnail(b"", 64, 48) is None and thumbnail(None, 64, 48) is None
          and thumbnail(b"<html>404 not found</html>", 64, 48) is None
          and thumbnail(bytes(6911), 64, 48) is None and thumbnail(b"GIF89a" + bytes(40), 64, 48) is None)
    check("6912 bytes that start as a GIF or a JPEG are not taken for a Spectrum screen",
          thumbnail(b"GIF8" + bytes(6908), 64, 48) is None
          and thumbnail(b"\xff\xd8" + bytes(6910), 64, 48) is None
          and thumbnail(bytes(6912), 64, 48) is not None)


def phase_sheet():
    print("=== a sheet: the header, the records, the column order, coded and raw ===")
    # Eight colours by column and by row, so that every pixel says where it is.
    colours = [(1, 0, 0), (2, 1, 0), (3, 2, 1), (4, 3, 2), (5, 4, 3), (6, 5, 4), (7, 6, 5), (1, 7, 6)]
    at = lambda x, y: colours[(x // 3 + 2 * (y // 5)) % 8]             # noqa: E731
    plaid = thumbnail(png(64, 48, lambda x, y: rgb8(at(x, y))), 64, 48)
    rnd = random.Random(11)
    noise_at = [rnd.choice(MANY[:200]) for _ in range(64 * 48)]
    noise = thumbnail(png(64, 48, lambda x, y: rgb8(noise_at[y * 64 + x])), 64, 48)
    solid = thumbnail(png(64, 48, lambda x, y: rgb8((3, 5, 2))), 64, 48)
    sheet = make_sheet([plaid, None, noise, solid], 64, 48)
    body = sheet_bytes(sheet, 0x1234, page=3)
    back = decode_sheet(body)
    recs = back["records"]
    # US, version 1, the sheet follows, 4 records, page 3, 64 x 48, from 0, 4 cells, t, 512, zero.
    check("the header, byte for byte",
          body[:16] == bytes((0x55, 0x53, 1, 0, 4, 3, 64, 48, 0, 4, 0x34, 0x12, 0x00, 0x02, 0, 0)),
          body[:16].hex())
    check("the palette follows the header", body[16:528] == sheet["palette"])
    check("decode_sheet reads the header back",
          {k: back[k] for k in ("version", "state", "count", "page", "pw", "ph", "from", "cells", "t",
                                "palette_len")} ==
          {"version": 1, "state": 0, "count": 4, "page": 3, "pw": 64, "ph": 48, "from": 0, "cells": 4,
           "t": 0x1234, "palette_len": 512})
    check("the records are the cells in order", [r["cell"] for r in recs] == [0, 1, 2, 3])
    check("the first record's header is at byte 528: cell, flags, length low byte first",
          body[528] == 0 and body[529] == recs[0]["flags"]
          and int.from_bytes(body[530:532], "little") == recs[0]["length"] == len(sheet["cells"][0][1]))
    check("the body is the header, the palette and the records, no more",
          len(body) == 16 + 512 + sum(4 + r["length"] for r in recs))

    check("the plaid picture is coded (bit 0), and shorter than raw",
          recs[0]["flags"] == FLAG_CODED and recs[0]["coded"] and recs[0]["length"] < 3072, recs[0]["length"])
    check("decoded, it is pw * ph pixels", len(recs[0]["pixels"]) == 3072)
    check("COLUMN by column from the left, each from its top: pixel (x, y) is at x * ph + y",
          all(shown(back, recs[0], x, y) == at(x, y) for x in range(64) for y in range(48)))
    check("to_rows gives the picture row by row",
          all(back["palette"][to_rows(recs[0]["pixels"], 48)[y * 64 + x]] == at(x, y)
              for x in range(64) for y in range(48)))

    check("a cell with no picture: bit 7, length 0, nothing after its four bytes",
          recs[1]["flags"] == FLAG_NO_PICTURE and recs[1]["length"] == 0 and recs[1]["pixels"] is None
          and not recs[1]["picture"] and sheet["cells"][1] == (FLAG_NO_PICTURE, b""))

    check("a picture that would code longer is sent raw: flags 0, length pw * ph",
          recs[2]["flags"] == 0 and recs[2]["length"] == 3072 and not recs[2]["coded"], recs[2]["length"])
    check("coding it would indeed have been longer",
          len(rle_encode(sheet["cells"][2][1])) > 3072, len(rle_encode(sheet["cells"][2][1])))
    check("raw, the pixels are in the same column order",
          all(shown(back, recs[2], x, y) == noise_at[y * 64 + x] for x in range(64) for y in range(48)))

    code = sheet["cells"][3][1]
    index = recs[3]["pixels"][0]
    check("a plain picture is 23 repeats of 129 and one of 105: 48 bytes for 3072 pixels",
          recs[3]["flags"] == FLAG_CODED and code == bytes((0xFF, index)) * 23 + bytes((126 + 105, index)),
          code.hex())
    check("so a run goes on from the foot of a column into the next (129 pixels, columns of 48)",
          runs_of(code)[0] == (0, 129, True) and len(code) < 64 * 2)
    check("and it decodes to the one colour", set(recs[3]["pixels"]) == {index}
          and back["palette"][index] == (3, 5, 2))

    # One run of 20 across the foot of column 0 (rows 40..47) and the top of column 1 (rows 0..11),
    # in a picture made of runs of four everywhere else, none of which crosses a column.
    def bridge_at(x, y):
        if 40 <= x * 48 + y < 60:
            return (7, 3, 1)
        return ((2, 2, 2), (4, 4, 4), (6, 6, 6))[(x * 48 + y) // 4 % 3]
    back1, rec1 = one(thumbnail(png(64, 48, lambda x, y: rgb8(bridge_at(x, y))), 64, 48))
    code = sheet_bytes(make_sheet([thumbnail(png(64, 48, lambda x, y: rgb8(bridge_at(x, y))), 64, 48)],
                                  64, 48), 1)[532:]
    crossing = [r for r in runs_of(code) if r[2] and r[0] < 48 < r[0] + r[1]]
    check("a run that starts in one column and ends in the next is one repeat",
          rec1["coded"] and crossing == [(40, 20, True)], crossing)
    check("and every pixel round it is where it was",
          all(shown(back1, rec1, x, y) == bridge_at(x, y) for x in range(64) for y in range(48)))

    # from: the records start at that cell, the palette is the same.
    part = sheet_bytes(sheet, 0x1234, page=3, first=2)
    back2 = decode_sheet(part)
    check("from = 2: the header says so, two records, cells 2 and 3",
          part[:16] == bytes((0x55, 0x53, 1, 0, 2, 3, 64, 48, 2, 4, 0x34, 0x12, 0x00, 0x02, 0, 0))
          and [r["cell"] for r in back2["records"]] == [2, 3], part[:16].hex())
    check("from = 2: the same palette and the same pixels as in the whole sheet",
          part[16:528] == body[16:528] and back2["records"][0]["pixels"] == recs[2]["pixels"]
          and back2["records"][1]["pixels"] == recs[3]["pixels"])
    check("the whole sheet ends with exactly what from = 2 holds", body.endswith(part[528:]))
    past = decode_sheet(sheet_bytes(sheet, 7, first=9))
    check("from past the last cell: the palette and no record",
          past["count"] == 0 and past["from"] == 9 and past["cells"] == 4 and len(past["palette"]) == 256)
    check("a page number over 255 is capped in the header", sheet_bytes(sheet, 7, page=300)[5] == 255)
    check("t is 16 bits, low byte first", sheet_bytes(sheet, 0xFFFE)[10:12] == b"\xfe\xff")

    pend = pending_bytes(0x1234, 2, 64, 48, first=3, cells=12)
    check("pending: the header alone, state 1, no palette",
          pend == bytes((0x55, 0x53, 1, 1, 0, 2, 64, 48, 3, 12, 0x34, 0x12, 0, 0, 0, 0)), pend.hex())
    back = decode_sheet(pend)
    check("decode_sheet reads a pending body", back["state"] == 1 and back["palette"] == []
          and back["records"] == [] and back["cells"] == 12 and back["from"] == 3)
    empty = decode_sheet(sheet_bytes(make_sheet([], 64, 48), 5, page=9))
    check("a page with no entry: 528 bytes, no record", empty["count"] == 0 and empty["cells"] == 0
          and len(sheet_bytes(make_sheet([], 64, 48), 5)) == 528)

    # Other sizes, a width that is not a multiple of four among them.
    for w, h in ((16, 16), (17, 23), (95, 71), (96, 72)):
        grid = lambda x, y: colours[(x + 3 * y) % 8]                    # noqa: E731
        noisy = [rnd.choice(MANY[:200]) for _ in range(w * h)]
        made = make_sheet([thumbnail(png(w, h, lambda x, y: rgb8(grid(x, y))), w, h),
                           thumbnail(png(w, h, lambda x, y: rgb8(noisy[y * w + x])), w, h)], w, h)
        back = decode_sheet(sheet_bytes(made, 1))
        a, b = back["records"]
        check(f"{w} x {h}: every pixel of a coded and of a raw picture comes back in its place",
              back["pw"] == w and back["ph"] == h and len(a["pixels"]) == w * h
              and all(back["palette"][a["pixels"][x * h + y]] == grid(x, y)
                      for x in range(w) for y in range(h))
              and b["flags"] == 0 and b["length"] == w * h
              and all(back["palette"][b["pixels"][x * h + y]] == noisy[y * w + x]
                      for x in range(w) for y in range(h)), (a["flags"], b["flags"]))
    check("96 x 72 raw is 6912 bytes: the length fits its two bytes", b["length"] == 6912)

    # Nearest colour, no dithering: a smooth picture of colours between the Next's.
    soft = thumbnail(png(64, 48, lambda x, y: (x * 4, y * 5, (x + y) * 2)), 64, 48)
    back, rec = one(soft)
    worst = max(abs(LEVEL[back["palette"][rec["pixels"][x * 48 + y]][k]] - pixel(soft, 64, x, y)[k])
                for x in range(64) for y in range(48) for k in range(3))
    check("a smooth picture: no gun of any pixel is more than a level away", worst <= 37, worst)
    flat = thumbnail(png(64, 48, lambda x, y: (100, 100, 100)), 64, 48)
    back, rec = one(flat)
    check("no dithering: a flat colour between two of the Next's is ONE index",
          len(set(rec["pixels"])) == 1 and back["palette"][rec["pixels"][0]] == (3, 3, 3))


def phase_picture():
    print("=== one picture by itself (/u/pic): up to 256 x 192, the sheet's format with one cell ===")
    colours = [(1, 0, 0), (2, 1, 0), (3, 2, 1), (4, 3, 2), (5, 4, 3), (6, 5, 4), (7, 6, 5), (1, 7, 6)]
    at = lambda x, y: colours[(x // 7 + 2 * (y // 5)) % 8]             # noqa: E731
    made = make_picture(thumbnail(png(160, 120, lambda x, y: rgb8(at(x, y))), 160, 120), 160, 120)
    body = picture_bytes(made, 0x1234)
    back = decode_sheet(body)
    # US, version 1, the sheet follows, 1 record, page 0, 160 x 120, from 0, 1 entry, t, 512, zero.
    check("160 x 120: the header, byte for byte",
          body[:16] == bytes((0x55, 0x53, 1, 0, 1, 0, 160, 120, 0, 1, 0x34, 0x12, 0x00, 0x02, 0, 0)),
          body[:16].hex())
    rec = back["records"][0]
    check("one record, cell 0, and the body ends with it",
          len(back["records"]) == 1 and rec["cell"] == 0 and body[528] == 0
          and len(body) == 16 + 512 + 4 + rec["length"])
    check("a palette of its own: the reserved entries in place, no 0xE3",
          all(body[16 + 2 * i] == i and body[17 + 2 * i] == (1 if i & 3 else 0) for i in RESERVED)
          and 0xE3 not in body[16:528:2])
    check("160 x 120 pixels, column by column, each where it was",
          len(rec["pixels"]) == 19200 and rec["coded"]
          and all(back["palette"][rec["pixels"][x * 120 + y]] == at(x, y)
                  for x in range(160) for y in range(120)))

    rnd = random.Random(5)
    noisy = [rnd.choice(MANY[:200]) for _ in range(256 * 192)]
    made = make_picture(thumbnail(png(256, 192, lambda x, y: rgb8(noisy[y * 256 + x])), 256, 192), 256, 192)
    body = picture_bytes(made, 7)
    back = decode_sheet(body)
    rec = back["records"][0]
    check("256 x 192: the width is written 0 in the header, the height 192",
          body[:16] == bytes((0x55, 0x53, 1, 0, 1, 0, 0, 192, 0, 1, 7, 0, 0x00, 0x02, 0, 0)), body[:16].hex())
    check("decode_sheet reads that 0 as 256", back["pw"] == 256 and back["ph"] == 192)
    check("a whole screen sent raw is 49152 bytes: the length still fits its two bytes",
          rec["flags"] == 0 and rec["length"] == 49152 and body[530:532] == (49152).to_bytes(2, "little")
          and len(body) == 16 + 512 + 4 + 49152, (rec["flags"], rec["length"]))
    check("and every pixel of it is where it was",
          all(back["palette"][rec["pixels"][x * 192 + y]] == noisy[y * 256 + x]
              for x in range(256) for y in range(192)))

    # A ZX Spectrum screen with every one of its fifteen colours: pseudo-random pixels, and an
    # attribute per character cell that walks through ink, paper and BRIGHT (no FLASH).
    bits = bytes(rnd.randrange(256) for _ in range(6144))
    attrs = bytes(((k * 7) % 8) | (((k * 3 + k // 32) % 8) << 3) | (0x40 if (k // 5) % 2 else 0)
                  for k in range(768))
    scr = bits + attrs
    app = zxscr_qimage_from_bytes(scr).convertToFormat(QImage.Format_RGB888)
    thumb = thumbnail(scr, 256, 192)
    check("the app's own decoder gives 256 x 192", (app.width(), app.height()) == (256, 192))
    check("a Spectrum screen asked at 256 x 192 is not scaled: the app's pixels, byte for byte",
          thumb == b"".join(bytes(app.constBits())[y * app.bytesPerLine():y * app.bytesPerLine() + 768]
                            for y in range(192)))
    back = decode_sheet(picture_bytes(make_picture(thumb, 256, 192), 1))
    rec = back["records"][0]

    def want(x, y):
        """The app's pixel as the Next's nearest colour; BRIGHT magenta, which the palette may
        not hold, as its neighbour."""
        o = (y * 256 + x) * 3
        got = tuple(min(range(8), key=lambda k: (abs(LEVEL[k] - v), k)) for v in thumb[o:o + 3])
        return (6, 0, 7) if got == (7, 0, 7) else got

    wrong = sum(1 for x in range(256) for y in range(192)
                if back["palette"][rec["pixels"][x * 192 + y]] != want(x, y))
    seen = {want(x, y) for x in range(0, 256, 3) for y in range(0, 192, 3)}
    check("through the sheet's format it comes out pixel for pixel, 49152 of them",
          len(rec["pixels"]) == 49152 and wrong == 0, wrong)
    check("with its fifteen colours, BRIGHT magenta as (219, 0, 255)",
          len(seen) == 15 and (6, 0, 7) in seen and (7, 0, 7) not in seen, sorted(seen))

    none = picture_bytes(make_picture(None, 256, 192), 9)
    back = decode_sheet(none)
    check("a picture that is not there: a whole answer, its one record flagged, length 0",
          len(none) == 16 + 512 + 4 and none[4] == 1 and back["records"][0]["flags"] == FLAG_NO_PICTURE
          and back["records"][0]["pixels"] is None and none[528:532] == bytes((0, 0x80, 0, 0)))
    pend = picture_pending_bytes(0x1234, 256, 192)
    check("pending: the header alone, state 1, page 0, from 0, 1 entry, no palette",
          pend == bytes((0x55, 0x53, 1, 1, 0, 0, 0, 192, 0, 1, 0x34, 0x12, 0, 0, 0, 0))
          and picture_pending_bytes(1, 160, 120)[6:8] == bytes((160, 120)), pend.hex())
    back = decode_sheet(pend)
    check("decode_sheet reads a pending picture", back["state"] == 1 and back["pw"] == 256
          and back["cells"] == 1 and back["records"] == [])
    for w, h in ((15, 48), (257, 192), (256, 193), (256, 15)):
        check(f"a picture of {w} x {h} is refused",
              raises(make_picture, None, w, h) and raises(picture_pending_bytes, 1, w, h))
    check("a sheet's thumbnails stay 96 x 72 at the most: 97 x 72 and 256 x 192 are refused there",
          raises(make_sheet, [], 97, 72) and raises(make_sheet, [], 256, 192)
          and raises(pending_bytes, 1, 1, 256, 192))
    check("a picture of another size than asked is refused",
          raises(make_picture, thumbnail(png(8, 6, lambda x, y: (9, 9, 9)), 64, 48), 160, 120))


def phase_refusals():
    print("=== what is refused ===")
    t = thumbnail(png(8, 6, lambda x, y: (9, 9, 9)), 64, 48)
    body = sheet_bytes(make_sheet([t, None], 64, 48), 1)
    check("a good body decodes", decode_sheet(body)["count"] == 2)
    check("not a sheet", raises(decode_sheet, b"UL" + body[2:]) and raises(decode_sheet, b"US"))
    check("another version", raises(decode_sheet, body[:2] + b"\x02" + body[3:]))
    check("a body that stops short: in the palette, in a record's header, in its pixels",
          raises(decode_sheet, body[:300]) and raises(decode_sheet, body[:530])
          and raises(decode_sheet, body[:535]))
    check("bytes after the last record", raises(decode_sheet, body + b"\x00"))
    check("a record of the wrong number of pixels",
          raises(decode_sheet, body[:6] + bytes((63,)) + body[7:]))
    check("a pending header that carries something",
          raises(decode_sheet, pending_bytes(1, 1, 64, 48) + b"\x00"))
    for w, h in ((15, 48), (97, 48), (64, 15), (64, 73)):
        check(f"a thumbnail of {w} x {h} is refused", raises(make_sheet, [], w, h)
              and raises(pending_bytes, 1, 1, w, h))
    check("thirteen pictures are refused", raises(make_sheet, [None] * 13, 64, 48))
    check("a thumbnail of another size than the sheet's is refused",
          raises(make_sheet, [thumbnail(png(8, 6, lambda x, y: (9, 9, 9)), 32, 24)], 64, 48))
    check("a first cell outside 0..11 is refused",
          raises(sheet_bytes, make_sheet([], 64, 48), 1, 1, 12)
          and raises(sheet_bytes, make_sheet([], 64, 48), 1, 1, -1))


def phase_threads():
    print("=== no application object, no main thread, no widget, no Pillow ===")
    check("this process has no application object", QCoreApplication.instance() is None)
    files = [png(96, 60, lambda x, y, k=k: ((x * k) & 255, (y * 4) & 255, (x ^ y) & 255)) for k in range(1, 7)]

    def job():
        return sheet_bytes(make_sheet([thumbnail(f, 64, 48) for f in files], 64, 48), 9)

    here = job()
    box = {}

    def work(name):
        try:
            box[name] = job()
        except Exception as exc:                     # noqa: BLE001
            box[name] = f"{type(exc).__name__}: {exc}"

    threads = [threading.Thread(target=work, args=(n,)) for n in ("a", "b", "c")]
    for th in threads:
        th.start()
    for th in threads:
        th.join(60)
    check("three threads at once make the bytes the main thread makes",
          box.get("a") == here and box.get("b") == here and box.get("c") == here,
          {k: (v if isinstance(v, str) else len(v)) for k, v in box.items()})
    check("still no application object", QCoreApplication.instance() is None)
    check("the module pulled in no widget and no Pillow",
          "PySide6.QtWidgets" not in sys.modules and "PIL" not in sys.modules)
    with open(nextpic.__file__, encoding="utf-8") as f:
        source = f.read()
    check("and names neither in an import", "QtWidgets" not in source and "import PIL" not in source
          and "from PIL" not in source)


def main():
    phase_code()
    phase_palette()
    phase_decode_and_fit()
    phase_sheet()
    phase_picture()
    phase_refusals()
    phase_threads()
    print("\nALL PASS" if ok else "\nSOME FAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
