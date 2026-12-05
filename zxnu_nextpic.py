"""zxnu_nextpic.py - pictures as the ZX Spectrum Next's Layer 2 stores them.

ZX Next Remote's "Unite!" browser shows a page of a catalogue as a grid of
thumbnails on the Next's 256-colour screen. This module makes what the Next
stores, on the PC: it decodes a picture, scales it to fit a thumbnail, picks
ONE palette for the whole page from the Next's 512 colours, turns every pixel
into the index of its nearest palette entry and codes the result. The layout
is the bridge's /u/sheet, documented in nextsync/sync/server/HTTP_BRIDGE.md.

    thumbs = [thumbnail(data, 64, 48) for data in pictures]   # None = none
    sheet = make_sheet(thumbs, 64, 48)
    body = sheet_bytes(sheet, t=4660, page=1)      # what /u/sheet answers
    back = decode_sheet(body)                      # the other end, for tests

One picture by itself (/u/pic, up to 256 x 192) is the same with one cell:
make_picture and picture_bytes.

QImage does the decoding, the scaling and the mapping; nothing else of Qt is
used. It needs no application object and no main thread (measured by
extra/unite-browser/Make-NextPics.py), so the bridge's threads call it.
Pillow is not a dependency of the app and is not used.

The Next's colours: three bits a gun (RRRGGGBBB, 512 colours); a level v
shows as round(v * 255 / 7). A palette entry travels as two bytes, the way
nextreg 0x44 takes them: RRRGGGBB, then the lowest blue bit.
"""
import collections

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage

from zxnu_media import zxscr_is_screen_bytes, zxscr_qimage_from_bytes

SHEET_MAGIC = b"US"
SHEET_VERSION = 1
SHEET_HEADER_LEN = 16
PALETTE_LEN = 512
RECORD_HEADER_LEN = 4
FLAG_CODED = 0x01             # the pixels are run-length coded (else raw)
FLAG_NO_PICTURE = 0x80        # no picture: nothing follows the record header
MIN_W, MAX_W = 16, 96         # a thumbnail's width, in pixels
MIN_H, MAX_H = 16, 72         # and its height
MAX_CELLS = 12                # pictures in a sheet
PIC_MAX_W, PIC_MAX_H = 256, 192   # one picture by itself: a whole screen

#: The first byte no palette entry may have: the screen's transparency key.
#: A pixel of it would show what is behind Layer 2.
KEY_BYTE = 0xE3
#: The entries the Next's user interface draws with. They keep the colour a
#: power-on palette gives them (entry i is RRRGGGBB = i), so text and frames
#: do not change colour when a sheet's palette loads. A picture may use them
#: as the colours they are.
#:
#: NINETEEN SINCE 9.7.82 (sixteen until then): 0x0C, 0x60 and 0x6C joined
#: them, a dark green, a dark red and a dark amber. ZX Next Remote 1.19.1
#: paints each title of its grid on a small "sky" - black, then those three
#: and the blue 0x02 - and a white letter is not read on the bright red,
#: yellow and green the sixteen had. Nothing changes on the wire: a sheet
#: carries all 256 entries, so a Next of any version loads what it is given,
#: and a page's pictures have 237 colours of their own where they had 240.
RESERVED = (0x00, 0x01, 0x02, 0x03, 0x0C, 0x1C, 0x1F, 0x24, 0x49, 0x60,
            0x6C, 0x6D, 0x92, 0xB6, 0xC0, 0xE0, 0xF0, 0xFC, 0xFF)
#: The 237 entries a sheet's own colours go to, in the order they are given.
FREE = tuple(i for i in range(256) if i not in RESERVED)

_LEVEL = tuple(round(v * 255 / 7) for v in range(8))     # a level as 0..255
# 0..255 -> the nearest level; a value exactly between two takes the lower.
_SNAP = bytes(min(range(8), key=lambda k: (abs(_LEVEL[k] - v), k))
              for v in range(256))


# ---------------------------------------------------------------------------
# Colours and the palette
# ---------------------------------------------------------------------------

def identity9(i):
    """Entry i's power-on colour, in nine bits: RRRGGGBB = i, and the lowest
    blue bit is the OR of the two it has."""
    return (i << 1) | (1 if i & 3 else 0)


def rgb_of(colour):
    """A nine-bit colour as the (r, g, b) a display shows, 0..255 each."""
    return (_LEVEL[colour >> 6], _LEVEL[(colour >> 3) & 7], _LEVEL[colour & 7])


def _snap9(rgb):
    """Every pixel of interleaved RGB bytes as its nearest nine-bit colour."""
    t = rgb.translate(_SNAP)
    return [(r << 6) | (g << 3) | b
            for r, g, b in zip(t[0::3], t[1::3], t[2::3])]


def _stand_in(colour):
    """The nearest colour to `colour` whose first byte is not the key."""
    r, g, b = rgb_of(colour)

    def far(k):
        kr, kg, kb = rgb_of(k)
        return ((kr - r) ** 2 + (kg - g) ** 2 + (kb - b) ** 2, k)

    return min((k for k in range(512) if k >> 1 != KEY_BYTE), key=far)


def build_palette(thumbs):
    """One palette for a set of thumbnails (interleaved RGB bytes, or None
    for a cell with no picture): 256 nine-bit colours.

    The sixteen RESERVED entries are their power-on colours. The 240 others
    hold the colours the pictures use most, each pixel counted as its
    nearest of the 512; a colour a reserved entry already shows takes none
    of them, and neither of the two colours whose first byte is the key
    does: their pixels count for the nearest colour that is allowed (the
    Spectrum's BRIGHT magenta becomes (219, 0, 255)). Entries left over are
    black. The same pictures always give the same palette."""
    counts = collections.Counter()
    for rgb in thumbs:
        if rgb is not None:
            counts.update(_snap9(rgb))
    for colour in [c for c in counts if c >> 1 == KEY_BYTE]:
        counts[_stand_in(colour)] += counts.pop(colour)
    palette = [0] * 256
    for i in RESERVED:
        palette[i] = identity9(i)
    shown = {palette[i] for i in RESERVED}
    ranked = [c for c in sorted(counts, key=lambda c: (-counts[c], c))
              if c not in shown]
    for i, colour in zip(FREE, ranked):
        palette[i] = colour
    return palette


def palette_bytes(palette):
    """The palette as its 512 bytes: RRRGGGBB, then the ninth bit."""
    return b"".join(bytes((c >> 1, c & 1)) for c in palette)


# ---------------------------------------------------------------------------
# A picture: decode, scale, map
# ---------------------------------------------------------------------------

def decode_picture(data):
    """`data` (the bytes of a PNG, JPEG, GIF, WebP or BMP file, or a
    6912-byte ZX Spectrum screen) as a QImage, or None when it is not a
    picture. An animation gives its first frame."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        return None
    data = bytes(data)
    # A Spectrum screen has no signature, only its length: a file of that
    # length that starts as a PNG, a JPEG or a GIF is what it says it is.
    if zxscr_is_screen_bytes(data) and not data.startswith(
            (b"\x89PNG", b"\xff\xd8", b"GIF8")):
        img = zxscr_qimage_from_bytes(data)
    else:
        img = QImage.fromData(data)
    if img is None or img.isNull() or img.width() < 1 or img.height() < 1:
        return None
    return img


def fit(img, pw, ph):
    """The picture scaled to fit pw x ph (smooth, its shape kept), centred
    on black: pw * ph * 3 interleaved RGB bytes, row by row. A transparent
    picture is shown on black too: premultiplied RGBA is that already."""
    scale = min(pw / img.width(), ph / img.height())
    nw = max(1, min(pw, round(img.width() * scale)))
    nh = max(1, min(ph, round(img.height() * scale)))
    small = img.convertToFormat(QImage.Format_RGBA8888_Premultiplied).scaled(
        nw, nh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    bpl, raw = small.bytesPerLine(), bytes(small.constBits())
    out = bytearray(pw * ph * 3)
    x0, y0 = (pw - nw) // 2, (ph - nh) // 2
    for y in range(nh):
        row = raw[y * bpl:y * bpl + nw * 4]
        o = ((y0 + y) * pw + x0) * 3
        out[o:o + nw * 3:3] = row[0::4]
        out[o + 1:o + nw * 3:3] = row[1::4]
        out[o + 2:o + nw * 3:3] = row[2::4]
    return bytes(out)


def thumbnail(data, pw, ph):
    """decode_picture then fit: the RGB bytes of a pw x ph thumbnail, or
    None when `data` is not a picture."""
    img = decode_picture(data)
    return None if img is None else fit(img, pw, ph)


def map_pixels(rgb, pw, ph, palette):
    """Each pixel of a thumbnail as the index of its nearest palette entry
    (no dithering; of two entries as near, the lower index): pw * ph bytes,
    row by row. QImage does it, in C++."""
    table = [0xFF000000 | (r << 16) | (g << 8) | b
             for r, g, b in map(rgb_of, palette)]
    mapped = QImage(rgb, pw, ph, pw * 3, QImage.Format_RGB888).convertToFormat(
        QImage.Format_Indexed8, table)
    bpl, raw = mapped.bytesPerLine(), bytes(mapped.constBits())
    if bpl == pw:
        return raw[:pw * ph]
    return b"".join(raw[y * bpl:y * bpl + pw] for y in range(ph))


def to_columns(rows, pw):
    """Pixels stored row by row, as the sheet stores them: column by column
    from the left, each column from its top."""
    return b"".join(rows[x::pw] for x in range(pw))


def to_rows(columns, ph):
    """The other way: a sheet's pixels row by row."""
    return b"".join(columns[y::ph] for y in range(ph))


# ---------------------------------------------------------------------------
# The run-length code
# ---------------------------------------------------------------------------
# A string of runs. A control byte c under 128: c + 1 pixels follow as they
# are. c of 128 or more: the next byte is repeated c - 126 times (2 to 129).

def rle_encode(data):
    """`data` coded. Three pixels alike or more are a repeat; two alike are
    one only where no literal run is open, because there they cost what a
    repeat costs and closing the run would cost a byte more."""
    out = bytearray()
    literal = bytearray()

    def close():
        for k in range(0, len(literal), 128):
            piece = literal[k:k + 128]
            out.append(len(piece) - 1)
            out.extend(piece)
        literal.clear()

    i, n = 0, len(data)
    while i < n:
        value, run = data[i], 1
        while run < 129 and i + run < n and data[i + run] == value:
            run += 1
        if run >= 3 or (run == 2 and not literal):
            close()
            out.append(126 + run)
            out.append(value)
        else:
            literal.extend(data[i:i + run])
        i += run
    close()
    return bytes(out)


def rle_decode(data):
    """The pixels a coded string stands for. ValueError when it stops in
    the middle of a run."""
    out = bytearray()
    i, n = 0, len(data)
    while i < n:
        c = data[i]
        if c < 128:
            if i + 2 + c > n:
                raise ValueError("the code stops inside a literal run")
            out += data[i + 1:i + 2 + c]
            i += 2 + c
        else:
            if i + 2 > n:
                raise ValueError("the code stops inside a repeat")
            out += bytes((data[i + 1],)) * (c - 126)
            i += 2
    return bytes(out)


# ---------------------------------------------------------------------------
# A sheet
# ---------------------------------------------------------------------------

def _size(pw, ph, max_w=MAX_W, max_h=MAX_H):
    pw, ph = int(pw), int(ph)
    if not (MIN_W <= pw <= max_w and MIN_H <= ph <= max_h):
        raise ValueError(f"a picture is {MIN_W}..{max_w} by "
                         f"{MIN_H}..{max_h} here, not {pw} by {ph}")
    return pw, ph


def make_sheet(thumbs, pw, ph):
    """The palette and the coded pictures of a page. `thumbs` holds, for
    each cell in order, the RGB bytes fit() gives or None for no picture.

    Returns {'pw', 'ph', 'palette' (its 512 bytes), 'cells': [(flags,
    pixels), ...]}: a cell with no picture is (FLAG_NO_PICTURE, b''); a
    picture is its pixels column by column, coded (FLAG_CODED) unless that
    would make it longer than the pw * ph bytes it is raw."""
    pw, ph = _size(pw, ph)
    thumbs = list(thumbs)
    if len(thumbs) > MAX_CELLS:
        raise ValueError(f"a sheet holds {MAX_CELLS} pictures at most")
    return _make(thumbs, pw, ph)


def make_picture(rgb, pw, ph):
    """One picture with a palette of its own, for /u/pic: what make_sheet
    returns, with one cell. `rgb` is what fit() gives, or None for no
    picture; the size may go up to PIC_MAX_W by PIC_MAX_H, a whole
    Spectrum screen."""
    pw, ph = _size(pw, ph, PIC_MAX_W, PIC_MAX_H)
    return _make([rgb], pw, ph)


def _make(thumbs, pw, ph):
    for rgb in thumbs:
        if rgb is not None and len(rgb) != pw * ph * 3:
            raise ValueError("a thumbnail is not pw * ph * 3 bytes")
    palette = build_palette(thumbs)
    cells = []
    for rgb in thumbs:
        if rgb is None:
            cells.append((FLAG_NO_PICTURE, b""))
            continue
        columns = to_columns(map_pixels(rgb, pw, ph, palette), pw)
        coded = rle_encode(columns)
        if len(coded) > len(columns):
            cells.append((0, columns))
        else:
            cells.append((FLAG_CODED, coded))
    return {"pw": pw, "ph": ph, "palette": palette_bytes(palette),
            "cells": cells}


def _header(state, records, page, pw, ph, first, cells, t, palette_len):
    # The width is a byte: 256, which only a single picture has, is 0.
    return (SHEET_MAGIC
            + bytes((SHEET_VERSION, state, records, min(int(page), 255),
                     pw & 0xFF, ph, first, cells))
            + int(t).to_bytes(2, "little")
            + palette_len.to_bytes(2, "little") + bytes(2))


def sheet_bytes(sheet, t, page=1, first=0):
    """The body /u/sheet answers for a finished sheet (make_sheet's): the
    16-byte header, the palette, then one record for each cell from `first`
    on (cell, flags, length low byte first, the pixels)."""
    first = int(first)
    if not 0 <= first < MAX_CELLS:
        raise ValueError(f"bad first cell (want 0..{MAX_CELLS - 1})")
    cells = sheet["cells"]
    out = bytearray(_header(0, len(cells[first:]), page, sheet["pw"],
                            sheet["ph"], first, len(cells), t, PALETTE_LEN))
    out += sheet["palette"]
    for cell, (flags, pixels) in enumerate(cells[first:], first):
        out += bytes((cell, flags)) + len(pixels).to_bytes(2, "little")
        out += pixels
    return bytes(out)


def pending_bytes(t, page, pw, ph, first=0, cells=0):
    """The body /u/sheet answers while the pictures are being fetched: the
    header alone, state 1, no palette and no record."""
    pw, ph = _size(pw, ph)
    return _header(1, 0, page, pw, ph, int(first), int(cells), t, 0)


def picture_bytes(picture, t):
    """The body /u/pic answers for a finished picture (make_picture's): the
    sheet's format with one record. In the header the page is 0, the first
    cell 0, the entries 1, and a width of 256 is written as 0."""
    flags, pixels = picture["cells"][0]
    return (_header(0, 1, 0, picture["pw"], picture["ph"], 0, 1, t,
                    PALETTE_LEN)
            + picture["palette"]
            + bytes((0, flags)) + len(pixels).to_bytes(2, "little") + pixels)


def picture_pending_bytes(t, pw, ph):
    """The body /u/pic answers while the picture is being fetched: that
    header alone, state 1."""
    pw, ph = _size(pw, ph, PIC_MAX_W, PIC_MAX_H)
    return _header(1, 0, 0, pw, ph, 0, 1, t, 0)


def decode_sheet(body):
    """The other end: what a /u/sheet body says, from its bytes alone.

    Returns {'version', 'state' (0 the sheet follows, 1 pending), 'count'
    (records), 'page', 'pw', 'ph', 'from', 'cells' (entries on the page),
    't', 'palette_len', 'palette': 256 (r, g, b) triples of three bits each
    (empty when pending), 'records': [{'cell', 'flags', 'length', 'coded',
    'picture', 'pixels'}]}. `pixels` is the picture decoded back to its
    pw * ph palette indices, column by column (to_rows turns them), or None
    for a cell with no picture. ValueError when the body is not a sheet,
    stops short, or goes on after its last record."""
    body = bytes(body)
    if len(body) < SHEET_HEADER_LEN or body[:2] != SHEET_MAGIC:
        raise ValueError("not a sheet: no 'US' header")
    out = {"version": body[2], "state": body[3], "count": body[4],
           "page": body[5], "pw": body[6] or 256, "ph": body[7],
           "from": body[8],
           "cells": body[9], "t": int.from_bytes(body[10:12], "little"),
           "palette_len": int.from_bytes(body[12:14], "little"),
           "palette": [], "records": []}
    if out["version"] != SHEET_VERSION:
        raise ValueError(f"sheet version {out['version']}, not {SHEET_VERSION}")
    if body[14:16] != bytes(2):
        raise ValueError("the header's last two bytes are not zero")
    at = SHEET_HEADER_LEN
    if out["state"] == 1:
        if out["palette_len"] or out["count"] or len(body) != at:
            raise ValueError("a pending sheet carries something")
        return out
    if out["state"] != 0 or out["palette_len"] != PALETTE_LEN:
        raise ValueError("bad state or palette length")
    if len(body) < at + PALETTE_LEN:
        raise ValueError("the palette stops short")
    for k in range(256):
        colour = (body[at + 2 * k] << 1) | (body[at + 2 * k + 1] & 1)
        out["palette"].append((colour >> 6, (colour >> 3) & 7, colour & 7))
    at += PALETTE_LEN
    size = out["pw"] * out["ph"]
    for _ in range(out["count"]):
        if len(body) < at + RECORD_HEADER_LEN:
            raise ValueError("a record's header stops short")
        cell, flags = body[at], body[at + 1]
        length = int.from_bytes(body[at + 2:at + 4], "little")
        data = body[at + RECORD_HEADER_LEN:at + RECORD_HEADER_LEN + length]
        if len(data) != length:
            raise ValueError(f"cell {cell}'s pixels stop short")
        at += RECORD_HEADER_LEN + length
        pixels = None
        if flags & FLAG_NO_PICTURE:
            if length:
                raise ValueError(f"cell {cell} has no picture, and bytes")
        else:
            pixels = rle_decode(data) if flags & FLAG_CODED else data
            if len(pixels) != size:
                raise ValueError(f"cell {cell} is {len(pixels)} pixels, "
                                 f"not {size}")
        out["records"].append({
            "cell": cell, "flags": flags, "length": length,
            "coded": bool(flags & FLAG_CODED),
            "picture": not flags & FLAG_NO_PICTURE, "pixels": pixels})
    if at != len(body):
        raise ValueError(f"{len(body) - at} bytes after the last record")
    return out
