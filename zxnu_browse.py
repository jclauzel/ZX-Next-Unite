"""zxnu_browse.py - the catalogue service behind the HTTP bridge's /u/ routes.

ZX Next Remote's "Unite!" browser asks this PC for what the Unite! tab lists:
Latest, Random and Search over GetIt, ZXDB and zxArt, and for a Search the
user's own itch.io library too, while the app is connected to itch.io. This
module is that list with no widget, no tab and no application object: the
fetchers and parsers of zxnu_api, the tab's merge rule, a small store of
results, and the two shapes a page of a result travels in (JSON, and the
compact records the Next reads). The layouts are documented in
nextsync/sync/server/HTTP_BRIDGE.md.

    service = BrowseService()
    snap = service.query("search", "santa")          # {'t', 'state', 'entries', ...}
    body = service.page_bytes(snap, page=1, n=12)    # 16 + 12 * 96 bytes at most
    while snap["state"] == "pending":
        snap = service.query("search", "santa", t=snap["t"])
    service.prefetch(snap["t"], page=1)              # the pictures, meanwhile
    got = service.sheet(snap["t"], page=1)           # {'state', 'body', ...}
    one = service.item(snap["t"], 0)                 # entry 0: its detail
    pic = service.picture(snap["t"], 0, k=0, pw=160, ph=120)
    said = service.feedback(snap["t"], 0)            # its reviews or comments
    lot = service.files(snap["t"], 0)                # its download: the files
    one = service.file(snap["t"], 0, f=0)            # {'length', 'chunks', ...}

A source that fails is flagged failed, never shown as an empty answer. The
service starts no thread until it is asked something, logs nothing and holds
every result in memory only.

The pictures of a page (its "sheet") are fetched and converted in the
background, a few at a time, by zxnu_nextpic: one palette for the page and a
thumbnail for each entry. A picture that is missing or does not come is
flagged in the sheet and never holds up the others.

The detail of one entry (what its source says when asked for that entry
alone: a description, a version, its pictures) is asked for in the background
too, when the entry is first opened, and so is each of its pictures at the
size the detail view wants.

An entry's feedback (9.7.86) is what people wrote about it: GetIt's reviews,
which come with its rating, and zxArt's comments. It is ONE more request an
entry, one attempt (fetch_feedback), made when the detail is asked with its
property lines or when the feedback itself is: a flag of the detail says
there is some, and feedback() hands it out as lines ready to print, newest
first. A source that does not answer has no feedback: never a failure.

A download is the app's own, made on this PC when a Next asks for an entry's
files: fetched into the app's downloads folder, unpacked, then listed (the
"manifest") and handed out file by file. WHICH entries may be downloaded is
download_offered's rule, the one the app's tabs follow; it is asked again at
every request.

itch.io is a source of another kind (ItchioSource): not a catalogue, but what
the user's own account made, bought or put in a collection, which the app's
itch.io tab holds once it is connected. It takes part in a Search only, as in
the Unite! tab, and only while the app is connected: otherwise a result has no
itch.io at all, neither an entry nor a failure. The service runs on the
bridge's threads and the tab lives on the UI thread, so the app hands it
ItchioApp, which reads plain values and calls nothing of Qt. An entry's
download is offered when the account owns it or made it, CSpect and ZX Next
Remote left to the itch.io tab, which sets them up.

Asked alone, itch.io has four PUBLIC lists too (9.8.0, ITCHIO_KINDS): what
anybody sees of its site, with no account and no key. A game of those that
is free is offered to everybody; one that is sold, to the account that bought
it.

What is NOT here: itch.io in the Latest and Random of every source, and a
search of the whole of itch.io's site. In the LIST, zxArt's author names stay empty (it carries ids; resolving
them costs about 1.3 s); the detail of an entry has them.
"""
import collections
import html
import http.client
import json
import os
import random
import re
import shutil
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zlib

import zxnu_api as api
import zxnu_config as cfg
import zxnu_itchio as itch          # no Qt: the itch.io API and its downloads
import zxnu_nextpic as nextpic

SERVICE_NAME = "unite-browser"
PROTOCOL = 1

#: The sources in the tab's default order ("GetIt first"), and their numbers
#: in a compact record.
SOURCE_CODES = {"getit": 0, "zxdb": 1, "zxart": 2, "itchio": 3}
SOURCE_ORDER = ("getit", "zxdb", "zxart", "itchio")
#: The order of the entries that arrive together in a result: GetIt first,
#: then the account's own itch.io library, then the two archives. A Next
#: shows twelve entries a page, and the library's matches are the few the
#: user owns: after ZXDB's and zxArt's twenty each they sat on the last page
#: (Julien, searching "transfer" for his ZX Next Transfer: page 4 of 4).
RESULT_ORDER = ("getit", "itchio", "zxdb", "zxart")
SOURCE_LABELS = {"getit": "GetIt", "zxdb": "ZXDB", "zxart": "zxArt",
                 "itchio": "itch.io", "fav": "Favorites"}
#: The user's favourites (9.7.96): a list that can be asked for alone, as a
#: source is (src=fav), and whose entries are entries of the four sources.
#: It has no number in a record - an entry says its own source - and the
#: next one in a list's header, where a source asked alone says its code + 1.
FAVORITES = "fav"
ALONE_CODES = dict({name: code + 1 for name, code in SOURCE_CODES.items()},
                   fav=len(SOURCE_CODES) + 1)
MODES = ("latest", "random", "search")
MAX_QUERY_CHARS = 64
#: zxArt's three lists, the views of the ZXArt.ee tab's combo, as /u/list's
#: k= numbers them (9.7.85) and as the JSON form names them. Only a result
#: asked of zxArt alone has a kind other than 0.
ZXART_KINDS = ("productions", "letter", "pictures")
#: itch.io's three lists, those of the itch.io tab's Collection box, under
#: the same k= (9.7.94): what the account bought, what is in its
#: collections, what it made. Only a result asked of itch.io alone has one.
#: Then itch.io's four public lists (9.8.0), which need no account: the
#: free games tagged zx-spectrum-next, the newest first; the same, itch.io's
#: own order; every game with that tag, the paid ones too; and the free
#: games of the whole of itch.io (zxnu_itchio.PUBLIC_FEEDS).
ITCHIO_KINDS = ("purchases", "collections", "projects", "newest", "free", "next", "itchfree")
ITCHIO_PUBLIC = 3              # the first of the public ones
#: The lists of the sources that have more than one, by the source's name.
SOURCE_KINDS = {"zxart": ZXART_KINDS, "itchio": ITCHIO_KINDS}

# ---- the compact list (see HTTP_BRIDGE.md) ---------------------------------
LIST_MAGIC = b"UL"
LIST_VERSION = 1
LIST_HEADER_LEN = 16
RECORD_LEN = 96
TITLE_LEN, AUTHOR_LEN, CATEGORY_LEN, SIZE_LEN = 48, 24, 10, 8
MAX_PAGE_ENTRIES = 12
FLAG_PICTURE = 0x01           # the entry has a picture
FLAG_DOWNLOAD = 0x02          # a download is offered
FLAG_FAVOURITE = 0x04         # the entry is one of the user's favourites
#                               (9.7.96; always 0 before)
FLAG_PICTURE_UNKNOWN = 0x08   # one more request tells whether there is one
NO_RATING = 255
#: /u/fav's answer (9.7.96): 'U' 'F', the version, then 0 or 1 - whether the
#: entry is a favourite now.
FAVOURITE_MAGIC = b"UF"
FAVOURITE_VERSION = 1

# ---- the sheet of a page: its pictures (zxnu_nextpic has the layout) -------
SHEET_PW, SHEET_PH = 64, 48   # the thumbnail the Next's 4 x 3 grid shows
PICTURE_REQUEST_TIMEOUT = 8   # seconds each request of a picture may take

# ---- one entry: its detail record, and one of its pictures by itself -------
ITEM_MAGIC = b"UI"
ITEM_VERSION = 1
ITEM_HEADER_LEN = 16
ITEM_CATEGORY_LEN, ITEM_DATE_LEN, ITEM_VERSION_LEN = 24, 12, 12
ITEM_FIELDS_LEN = 128         # title, author, category, size, date, version
LINE_LEN = 45                 # a description line: 44 characters and a NUL
MAX_LINES = 10
FLAG_CUT = 0x08               # the description was longer than its lines
PIC_PW, PIC_PH = 160, 120     # the picture the Next's detail view shows
DETAIL_REQUEST_TIMEOUT = 10   # seconds each request of a detail may take

# ---- one entry's property lines (/u/item with p=1) -------------------------
# Ready-made lines for the Next's detail view, "Author    em00k": which facts,
# in which order and under which words is decided HERE, source by source.
PROP_LEN = 23                 # ink, label length, 20 characters, NUL
PROP_TEXT_LEN = 20            # the Next's area is 20 columns wide
MAX_PROPS = 8                 # ...and 8 rows high
PROP_LABEL_WIDTH = 10         # a label and its spaces, when the value fits
INK_WHITE, INK_YELLOW, INK_CYAN = 0xFF, 0xFC, 0x1F     # RRRGGGBB
INK_GREEN, INK_RED, INK_GREY = 0x1C, 0xE0, 0xB6

# ---- one entry's feedback: GetIt's reviews, zxArt's comments (/u/feedback) -
# Lines ready to print, newest review or comment first: a head line (who,
# the stars and the score of a review, when), the text wrapped, an empty
# line between two. /u/item with p=1 says whether there is any (a flag).
FEEDBACK_MAGIC = b"UB"
FEEDBACK_VERSION = 1
FEEDBACK_HEADER_LEN = 16
FEEDBACK_LINE_LEN = 46        # the ink, 44 characters, a NUL
FEEDBACK_TEXT_LEN = 44
FEEDBACK_PAGE_LINES = 24      # the lines of one answer, at the most
MAX_FEEDBACK_LINES = 2000     # ...and of an entry's whole feedback
FEEDBACK_SCORE_MAX = 8        # a score as its source writes it: '10/10'
FEEDBACK_DATE_MAX = 20        # a date as its source writes it: '4 Dec 2026'
FLAG_FEEDBACK = 0x10          # /u/item with p=1: the entry has feedback
FEEDBACK_REQUEST_TIMEOUT = 4  # seconds the ONE request of a feedback may take
FEEDBACK_READ_LIMIT = 1 << 20  # the most of its answer that is read

# ---- the program's own update (/u/update) ----------------------------------
UPDATE_MAGIC = b"UP"
UPDATE_VERSION = 1
UPDATE_FLAVORS = ("n2n", "httpbridge", "zxnt")
UPDATE_PRODUCTS = {"n2n": "ZX Next Remote", "httpbridge": "ZX Next Remote",
                   "zxnt": "ZX Next Transfer"}
UPDATE_AUTHOR = "Julien Clauzel Hi8Bytes"
UPDATE_VERSION_MAX = 11       # a version: 1 to 11 characters, digits and dots
#: What the update's one entry says of itself, wrapped for the Next like any
#: description (44 characters a line).
UPDATE_TEXT = (
    "This is the update of the program you are running. D downloads it over "
    "the program's own file if it was started from its own folder, otherwise "
    "into c:/games. Then leave the program and start it again.")

# ---- a download: its manifest, and its files one by one --------------------
FILES_MAGIC = b"UF"
FILES_VERSION = 1
FILES_HEADER_LEN = 16
FILE_RECORD_LEN = 136         # length 4, CRC-32 as 8 digits, path 124
FILE_PATH_LEN = 124           # a path: 123 characters at most and a NUL
REASON_LEN = 64               # why a download failed: a line and a NUL
STATE_READY, STATE_PREPARING, STATE_FAILED = 0, 1, 2
PERCENT_UNKNOWN = 255
SLICE_LEN = 1024              # a slice of /u/file
FOLDER_NAME_MAX = 40          # the entry's own folder on the Next
DOWNLOAD_REQUEST_TIMEOUT = 60  # seconds each request of a download may take
#: What a path's part may not hold on FAT. fold_text has already left only
#: the ROM font's characters, where '?' stands for what it does not have.
FAT_REFUSES = '\\/:*?"<>|'


class BrowseError(Exception):
    """A question the service refuses. `http_status` is what a route answers:
    400 (a bad mode, a search too short), 410 (a result that is gone) or
    502 (a source that did not answer for an entry). `log` is a line for
    the app's console the first time a failure is handed out, else ''."""

    def __init__(self, http_status, message, log=""):
        super().__init__(message)
        self.http_status = int(http_status)
        self.log = log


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

# LETTERS THE FONT LACKS, IN LATIN LETTERS (9.7.88). zxArt's catalogue is
# largely Russian, and a description sent as it was reached the Next as a
# row of question marks (Julien, of Lost Orbit, zxart.ee/prod/607075: "I
# think that's because of Cyrillic characters, can we easily fix?"). A
# second font on the Next would be some 530 bytes on pages that are full;
# the same words in Latin letters cost the Next nothing.
#
# The lower-case letter's code point and what is written for it. Cyrillic:
# Russian first, in the plain romanization a reader guesses back (zh, kh,
# ts, ch, sh, shch, yu, ya; the hard and soft signs are dropped), then the
# letters Ukrainian, Belarusian, Serbian and Macedonian add. The language
# is not known, so a letter read differently in two of them (the Ukrainian
# g/h, the Bulgarian hard sign) is written the Russian way. Then the Latin
# letters that have no decomposition: sharp s, the ligatures, the slashed
# and barred letters, thorn and eth, the dotless i.
_LATIN = {}
for _point, _to in zip(
        range(0x430, 0x450),
        ("a", "b", "v", "g", "d", "e", "zh", "z", "i", "y", "k", "l", "m",
         "n", "o", "p", "r", "s", "t", "u", "f", "kh", "ts", "ch", "sh",
         "shch", "", "y", "", "e", "yu", "ya")):
    _LATIN[chr(_point)] = _to
for _point, _to in (
        (0x451, "yo"), (0x452, "dj"), (0x453, "g"), (0x454, "ye"),
        (0x455, "dz"), (0x456, "i"), (0x457, "yi"), (0x458, "j"),
        (0x459, "lj"), (0x45A, "nj"), (0x45B, "c"), (0x45C, "k"),
        (0x45E, "u"), (0x45F, "dz"), (0x491, "g"),
        (0x00DF, "ss"), (0x00E6, "ae"), (0x0153, "oe"), (0x00F8, "o"),
        (0x0142, "l"), (0x0111, "d"), (0x00FE, "th"), (0x00F0, "d"),
        (0x0131, "i")):
    _LATIN[chr(_point)] = _to


def _latin(text):
    """`text` with the letters of _LATIN written in Latin letters, the others
    as they are. Done on composed characters, before fold_text decomposes
    them: the short i and the yo are a letter and a mark to NFKD, and would
    come out as "i" and "e". A capital is the capital of what its small
    letter gives - "Zh", or "ZH" inside a word in capitals (the letter
    before or after it is a capital too)."""
    text = unicodedata.normalize("NFC", text)
    out = []
    for k, ch in enumerate(text):
        low = ch.lower()
        to = _LATIN.get(low) if len(low) == 1 else None
        if to is None:
            out.append(ch)
        elif ch == low:
            out.append(to)
        elif text[k + 1:k + 2].isupper() or (k and text[k - 1].isupper()):
            out.append(to.upper())
        else:
            out.append(to.capitalize())
    return "".join(out)


def fold_text(text, capacity=None):
    """`text` in the characters the Next's ROM font has (32..126, and 127 for
    the copyright sign): Cyrillic and the Latin letters without an ASCII
    base written in Latin letters (_latin), then compatibility-decomposed,
    combining marks dropped, typographic quotes and dashes as their ASCII
    twins, every other character as '?', runs of white space as one space,
    no space at either end. Cut to `capacity` characters when given - no
    ellipsis, no space left at the cut.
    """
    out = []
    for ch in unicodedata.normalize(
            "NFKD", _latin("" if text is None else str(text))):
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


def plain_text(value):
    """A description as plain text: the tags a source may put in it are
    dropped the way the app's own detail view drops them (a line break, a
    paragraph and a list item start a new line), the entities decoded."""
    raw = "" if value is None else str(value)
    raw = re.sub(r"<br\s*/?>|</?(p|div)(\s[^>]*)?>|</li\s*>", "\n", raw,
                 flags=re.IGNORECASE)
    raw = re.sub(r"<li(\s[^>]*)?>", "\n- ", raw, flags=re.IGNORECASE)
    raw = html.unescape(re.sub(r"<[^>]+>", "", raw))
    return re.sub(r"\n\s*\n+", "\n", raw).strip()


def wrap_text(text, width=LINE_LEN - 1, lines=MAX_LINES):
    """`text` folded for the Next (fold_text: one paragraph) and wrapped at
    a space into lines of `width` characters at most; a word longer than a
    line starts one and is cut across the next. Returns (the first `lines`
    lines, whether there were more)."""
    out, line = [], ""
    for word in fold_text(text).split(" "):
        while word:
            if not line:
                line, word = word[:width], word[width:]
            elif len(line) + 1 + len(word) <= width:
                line, word = line + " " + word, ""
            else:
                out.append(line)
                line = ""
    if line:
        out.append(line)
    return out[:lines], len(out) > lines


def _fold_ascii(text):
    """fold_text in characters 32..126 ALONE, for the lines the Next prints
    as they come (the property lines, the feedback): the copyright sign,
    which a description line sends as the font's character 127, is spelled
    out."""
    return fold_text(str("" if text is None else text).replace(
        COPYRIGHT, "(c)"))


# ---------------------------------------------------------------------------
# One entry's property lines: "Author    em00k", ready for the Next to print
# ---------------------------------------------------------------------------

def _prop(label, value, ink=INK_WHITE, forms=None):
    """One fact of an entry, or None when it is not known (a line that is
    left out: a value is never made up). `forms`, for a rating: the same
    fact from its richest writing to its barest, the first that fits a line
    being the one sent."""
    value = " ".join(str("" if value is None else value).split())
    if not value:
        return None
    out = {"label": label, "value": value, "ink": ink}
    if forms:
        out["_forms"] = [f for f in forms if f]
    return out


def _size_text(size):
    """A number of bytes the way the catalogues write a size ('37KB',
    '1.4MB'), or '' for none."""
    try:
        size = int(size)
    except (TypeError, ValueError):
        return ""
    if size <= 0:
        return ""
    if size < 1024 * 1024:
        return f"{max(1, (size + 512) // 1024)}KB"
    return f"{size / (1024 * 1024):.1f}MB"


def _stars_of(score, out_of):
    """A score as stars out of five, rounded to the nearest (9.9 of 10 is
    five, as GetIt-II shows it; 3.9 of 5 is four)."""
    return "*" * max(0, min(5, int(float(score) * 5.0 / out_of + 0.5)))


def rating_prop(score, out_of, votes=None, text=None):
    """The rating line: the stars, the score (`text`, or the number as it
    is) and the number of votes in brackets when it is known, in yellow -
    '***** 9.9(10)'. None when there is no score: an entry nobody rated has
    no line."""
    try:
        number = float(score)
    except (TypeError, ValueError):
        return None
    try:
        votes = int(str(votes).strip())
    except (TypeError, ValueError):
        votes = 0
    if number <= 0 or out_of <= 0:
        return None
    stars = _stars_of(number, out_of)
    said = str(text or score).strip()
    lead = stars + " " if stars else ""
    count = f"({votes})" if votes > 0 else ""
    return _prop("Rating", lead + said + count, INK_YELLOW,
                 forms=[lead + said + count, stars + said + count, lead + said])


def entry_props(entry, detail, size=""):
    """The facts the detail view shows of an entry, the most useful first,
    MAX_PROPS at most: [{'label', 'value', 'ink'}]. WHICH facts, in which
    order and under which words is decided here, source by source; a fact
    the source does not give is left out, never made up.

    * GetIt, after GetIt-II's own screen: Author, File, Size, Downloads,
      GetIt id, Date, then the category and the version the list and the
      record give, and last the rating with its votes.
    * ZXDB: Author, Publisher, Genre, Year, Machine, Language.
    * zxArt: Author, Genre, Year, and the rating with its votes; one of its
      pictures: Author, Type (its format), Year, Party and Place when its
      record has them, Views, Tags, and its rating (zxArt counts no votes
      for a picture).
    * itch.io (the account's library): Author, Type.
    * the program's own update: Version, For, Size.

    Nothing the record's fixed fields show is lost: author, category, size,
    date, version and rating each have their line when they are known."""
    facts = detail.get("facts") or {}
    update = entry.get("update")
    source = entry.get("source")
    if update:
        found = [_prop("Version", update.get("version")),
                 _prop("For", update.get("product")),
                 _prop("Size", size or detail.get("size"))]
    elif source == "getit":
        found = [_prop("Author", detail.get("author")),
                 _prop("File", facts.get("file")),
                 _prop("Size", detail.get("size")),
                 _prop("Downloads", facts.get("downloads")),
                 _prop("GetIt id", entry.get("id")),
                 _prop("Date", detail.get("date")),
                 _prop("Category", detail.get("category")),
                 _prop("Version", detail.get("version")),
                 rating_prop(facts.get("score"), 10, facts.get("votes"))]
    else:
        rating = entry.get("rating")
        picture = bool(entry.get("picture"))    # one of zxArt's pictures
        found = [_prop("Author", detail.get("author")),
                 _prop("Publisher", facts.get("publisher")),
                 _prop("Price" if entry.get("public") else
                       "Type" if source == "itchio" or picture else "Genre",
                       detail.get("category")),
                 _prop("Size", detail.get("size")),
                 _prop("Year" if source in ("zxdb", "zxart") else "Date",
                       detail.get("date")),
                 _prop("Version", detail.get("version")),
                 _prop("Machine", facts.get("machine")),
                 _prop("Language", facts.get("language")),
                 _prop("Party", _party_name(facts.get("party"))),
                 _prop("Place", _party_place(facts.get("place"))),
                 _prop("Views", facts.get("views")),
                 _prop("Tags", facts.get("tags")),
                 None if rating is None else rating_prop(
                     rating / 10.0, 5, facts.get("votes"),
                     text=f"{rating / 10.0:.1f}/5")]
    found = [p for p in found if p]
    if len(found) > MAX_PROPS:
        # One fact too many for the eight rows (a GetIt entry with every
        # one of them): the version shares the size's line, "37KB v1.2",
        # so that none is dropped.
        size_at = next((k for k, p in enumerate(found)
                        if p["label"] == "Size"), None)
        version = next((p for p in found if p["label"] == "Version"), None)
        if size_at is not None and version is not None:
            said = version["value"]
            said = said if said[:1] in "vV" else "v" + said
            found[size_at] = _prop("Size",
                                   f"{found[size_at]['value']} {said}")
            found.remove(version)
    if len(found) > MAX_PROPS:          # the rating keeps its place: last
        found = found[:MAX_PROPS - 1] + found[-1:]
    return found


def prop_lines(props):
    """`props` (entry_props') as the lines the Next prints, one a row:
    [(ink, label length, text)], MAX_PROPS at most, each text
    PROP_TEXT_LEN characters at most, folded to the ROM font.

    A label is padded with spaces to PROP_LABEL_WIDTH, so that the values
    stand in a column, when its value then fits the twenty columns; a value
    too long for that is pulled left to one space after its label; one too
    long even so goes on over a second line of its own while there is a
    row to spare, and is otherwise cut, ending with '..' as the Next's own
    cuts do. The label length is what the Next paints again in its label
    colour: the label and the spaces after it."""
    fold = _fold_ascii                  # 32..126 alone on these lines
    props = list(props)[:MAX_PROPS]
    spare = MAX_PROPS - len(props)
    lines = []
    for prop in props:
        ink = int(prop.get("ink", INK_WHITE)) & 0xFF
        label = fold(prop.get("label"))[:PROP_LABEL_WIDTH - 1].rstrip()
        head = label + " " if label else ""
        room = PROP_TEXT_LEN - len(head)
        forms = [fold(f) for f in prop.get("_forms") or ()] or [
            fold(prop.get("value"))]
        value = next((f for f in forms if len(f) <= room), None)
        if value is not None:
            if label and PROP_LABEL_WIDTH + len(value) <= PROP_TEXT_LEN:
                head = label.ljust(PROP_LABEL_WIDTH)
            lines.append((ink, len(head), head + value))
            continue
        value = forms[0]
        if spare > 0 and not prop.get("_forms"):
            first = value[:room]
            if " " in first.strip() and value[room:room + 1] != " ":
                first = first[:first.rstrip().rfind(" ")]
            rest = "  " + value[len(first):].strip()
            if len(rest) > PROP_TEXT_LEN:
                rest = rest[:PROP_TEXT_LEN - 2].rstrip() + ".."
            lines.append((ink, len(head), head + first.rstrip()))
            lines.append((ink, 0, rest))
            spare -= 1
        else:
            lines.append((ink, len(head),
                          head + value[:room - 2].rstrip() + ".."))
    return lines


# ---- where an entry comes from, and its page on the web (/u/item, x=1) ----
MAX_WEB_LINES = 3             # "Source    ZXDB", then the address on two


def entry_web(entry):
    """The address of an entry's own page on the web, for somebody to open
    on a PC, or '' when its catalogue has none: ZXDB's page on zxinfo.dk,
    zxArt's production or picture, the itch.io page of a game of the
    account's library. GetIt has no page for an entry - its /nx/<id>/ is
    the file itself - so its address is the catalogue's."""
    source = entry.get("source")
    eid = str(entry.get("id") or "").strip()
    if source == "getit":
        return cfg.GETIT_BASE_URL
    if source == "zxdb":
        return api.zxdb_entry_website_url(eid)
    if source == "zxart" and eid.isdigit():
        kind = "picture" if entry.get("picture") else "prod"
        return f"https://zxart.ee/{kind}/{eid}"
    if source == "itchio":
        return str(entry.get("url") or "")
    return ""


def web_lines(entry):
    """The lines a Next of 1.26.1 prints under an entry's facts when it asks
    for them (x=1): its catalogue's name - the detail view showed it only
    for an entry that cannot be downloaded - and the address of its page,
    without 'https://' so that it fits: twenty characters a line, two
    lines, a longer one ending with '..'. In green, as an address."""
    lines = [(INK_WHITE, PROP_LABEL_WIDTH, "Source".ljust(PROP_LABEL_WIDTH)
              + _fold_ascii(SOURCE_LABELS.get(entry.get("source"), "")))]
    url = _fold_ascii(entry_web(entry)).strip()
    for scheme in ("https://", "http://"):
        if url.startswith(scheme):
            url = url[len(scheme):]
    url = url.rstrip("/")
    if len(url) > 2 * PROP_TEXT_LEN:
        url = url[:2 * PROP_TEXT_LEN - 2] + ".."
    while url:
        lines.append((INK_GREEN, 0, url[:PROP_TEXT_LEN]))
        url = url[PROP_TEXT_LEN:]
    return lines[:MAX_WEB_LINES]


def with_web_lines(lines, web):
    """An entry's property lines with its source and address after them.
    The Next prints lines 0 to 7 on its eight rows and any after them
    UNDER the two rows of its own (the picture's number, the download), so
    the three are kept together: right after the facts when the eight rows
    hold them all, else after empty lines up to the eighth."""
    lines = list(lines)[:MAX_PROPS]
    if len(lines) + len(web) > MAX_PROPS:
        lines += [(INK_WHITE, 0, "")] * (MAX_PROPS - len(lines))
    return lines + list(web)


def prop_bytes(line):
    """One property line as its PROP_LEN bytes: the ink, the label's
    length, the text NUL-padded to twenty, and a NUL."""
    ink, label_len, text = line
    raw = text.encode("latin-1", "replace")[:PROP_TEXT_LEN]
    return (bytes((ink & 0xFF, min(label_len, PROP_TEXT_LEN))) + raw
            + bytes(PROP_LEN - 2 - len(raw)))


# ---------------------------------------------------------------------------
# One entry's feedback: its reviews or its comments, as lines to print
# ---------------------------------------------------------------------------

def clean_feedback(found):
    """What a fetcher of feedback gave (see fetch_feedback) with every key
    present and every type as the lines want it: {'items', 'score',
    'votes'}, each item {'author', 'date', 'score', 'stars', 'text'}. A
    review has a score (as its source writes it, '9/10') and its stars out
    of five; a comment has None for both. Anything that is not that shape
    is no feedback, never an error."""
    found = found if isinstance(found, dict) else {}

    def said(value, most=None):
        return " ".join(str("" if value is None else value).split())[:most]

    items, raw = [], found.get("items")
    for one in raw if isinstance(raw, (list, tuple)) else ():
        if not isinstance(one, dict):
            continue
        score = said(one.get("score"), FEEDBACK_SCORE_MAX) or None
        try:
            stars = None if score is None else max(0, min(5, int(
                one.get("stars") or 0)))
        except (TypeError, ValueError):
            stars = 0
        text = str("" if one.get("text") is None else one.get("text"))
        items.append({"author": said(one.get("author")),
                      "date": said(one.get("date"), FEEDBACK_DATE_MAX),
                      "score": score, "stars": stars,
                      "text": text.replace("\r\n", "\n").replace(
                          "\r", "\n").strip()})
        if len(items) >= MAX_FEEDBACK_LINES:
            break
    return {"items": items, "score": said(found.get("score")),
            "votes": said(found.get("votes"))}


def feedback_head(item):
    """The head line of a review or a comment, FEEDBACK_TEXT_LEN characters
    at most: the author, then for a review its stars and its score, then
    the date - 'SpeccyRay  ***** 9/10  4 Dec 2026'. A line that would be
    too long gives up the end of the AUTHOR's name, which then ends with
    '..': never the score, never the date."""
    tail = []
    if item.get("score"):
        tail.append(" ".join(part for part in (
            "*" * int(item.get("stars") or 0),
            _fold_ascii(item["score"])) if part))
    if item.get("date"):
        tail.append(_fold_ascii(item["date"]))
    tail = "  ".join(part for part in tail if part)[:FEEDBACK_TEXT_LEN]
    author = _fold_ascii(item.get("author"))
    room = FEEDBACK_TEXT_LEN - (len(tail) + 2 if tail else 0)
    if len(author) > room:
        author = author[:room - 2].rstrip() + ".." if room > 2 else ""
    return "  ".join(part for part in (author, tail) if part)


def feedback_lines(items):
    """`items` (clean_feedback's, newest first) as the lines the Next
    prints, a row each: [(ink, text)], MAX_FEEDBACK_LINES at most, each
    text FEEDBACK_TEXT_LEN characters at most and of characters 32..126
    alone.

    For each review or comment: its head line (feedback_head), yellow for
    a review and cyan for a comment; its text in white, folded like every
    text and wrapped at a space (a word longer than a line is split), its
    own line breaks kept and a run of blank lines kept as one; then one
    empty line, but not after the last. A long text is not cut: the Next
    pages through the lines."""
    out = []
    for item in items:
        if out:
            out.append((INK_WHITE, ""))
        out.append((INK_YELLOW if item.get("score") else INK_CYAN,
                    feedback_head(item)))
        rows = []
        for row in str(item.get("text") or "").split("\n"):
            wrapped = wrap_text(row.replace(COPYRIGHT, "(c)"),
                                FEEDBACK_TEXT_LEN, MAX_FEEDBACK_LINES)[0]
            if wrapped:
                rows.extend(wrapped)
            elif rows and rows[-1]:
                rows.append("")         # a run of blank lines is one
        while rows and not rows[-1]:
            rows.pop()
        out.extend((INK_WHITE, row) for row in rows)
        if len(out) >= MAX_FEEDBACK_LINES:
            break
    out = out[:MAX_FEEDBACK_LINES]
    while out and not out[-1][1] and out[-1][0] == INK_WHITE:
        out.pop()                       # the cap never ends on a blank line
    return out


def feedback_bytes(line):
    """One line of feedback as its FEEDBACK_LINE_LEN bytes: the ink, the
    text NUL-padded to 44, and a NUL."""
    ink, text = line
    raw = text.encode("ascii", "replace")[:FEEDBACK_TEXT_LEN]
    return bytes((ink & 0xFF,)) + raw + bytes(FEEDBACK_LINE_LEN - 1 - len(raw))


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
    more request must be made to know. An itch.io entry keeps three keys
    more, which its source has no request to ask again by: 'url' (its page:
    the account's download is found by it), 'description' (the record's
    short text) and 'download' (whether its search found one to offer)."""
    has = entry.get("has_picture")
    rating = entry.get("rating")
    out = {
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
    if source == "itchio":
        out.update(url=str(entry.get("url") or ""),
                   description=str(entry.get("description") or ""),
                   download=bool(entry.get("download")))
        if entry.get("public"):
            # Out of itch.io's public lists: its price, and whether that is
            # nothing, which offers the download with no account.
            out.update(public=True, free=bool(entry.get("free")))
    if source == "zxart" and entry.get("picture"):
        # One of zxArt's pictures (ZxartSource.pictures), not a production:
        # its detail and its download are asked another way.
        out.update(picture=True, original=str(entry.get("original") or ""))
    return out


def download_offered(source):
    """Whether the app's own tab offers a download for this source. Read from
    zxnu_config each time it is asked: the value is the app's to change.
    itch.io has no rule for the whole source: an entry has its own (see
    itchio_download_offered, and BrowseService._offers)."""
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

    # ---- the tab's two other views (9.7.85: /u/list's k=) -------------
    # The ZXArt.ee tab's combo has three: Productions (everything above),
    # By letter and Pictures. A Next whose one source is zxArt switches
    # between them; listing() is what a result of kind 1 or 2 is asked.

    LETTERS = "abcdefghijklmnopqrstuvwxyz"

    def letter(self, mode, query):
        """By letter: the productions whose title STARTS WITH the text - a
        letter, or more - in the order of their titles. Latest (no text
        yet) is the letter 'a', Random a letter drawn at random.

        The list the tab's "By letter" view shows for that letter
        (zxnu_api.zxart_letter_search, which both call: '#' is the titles
        that start with a digit): the walk over zxArt's title order, since
        zxArt ignores the 'filter:title~<letter>' the view used to ask."""
        if mode == "search":
            text = query
        elif mode == "random":
            text = random.choice(self.LETTERS)
        else:
            text = "a"
        return [self._plain(e) for e in api.zxart_letter_search(text)[0]]

    @staticmethod
    def _picture(e):
        """A picture of zxArt's (its graphics) as an entry. It has its
        picture's address from the start; its authors are numbers here
        (the detail has their names). 'picture' marks it for the detail
        and the download, 'original' is the file as its author made it
        (.scr and the like)."""
        src = e.get("_source") or {}
        url = src.get("imageUrl") or src.get("originalUrl") or None
        return {"id": e.get("id"), "title": e.get("title"), "author": "",
                "category": src.get("type"), "year": e.get("year"),
                "rating": _rating(src.get("rating")),
                "picture_url": url, "has_picture": bool(url),
                "picture": True, "original": src.get("originalUrl") or ""}

    @staticmethod
    def _picture_page(offset=0):
        path = (f"/export:zxPicture/language:{cfg._zxart_lang()}"
                f"/start:{offset}/limit:{cfg.ZXART_PAGE_SIZE}/order:date,desc")
        return api.zxart_parse_picture_list(api.zxart_fetch_json(path))

    def pictures(self, mode, query):
        """Pictures, as the tab's Pictures view lists them: Latest is the
        newest (zxart_run_search with no text), Random a page drawn at
        random and shuffled (zxart_on_random). Search is the pictures
        whose title starts with the text, by the walk over the title order
        the productions' search uses - the tab's picture search too, since
        zxArt ignores the 'filter:title~<text>' it used to ask."""
        if mode == "search":
            found = api.zxart_prefix_search(query, export="zxPicture")[0]
        elif mode == "random":
            _first, total = self._picture_page()
            size = cfg.ZXART_PAGE_SIZE
            pages = max(1, (max(1, int(total or 1)) + size - 1) // size)
            found = self._picture_page(
                (random.randint(1, pages) - 1) * size)[0]
            random.shuffle(found)
        else:
            found = self._picture_page()[0]
        return [self._picture(e) for e in found]

    def listing(self, kind, mode, query):
        """The list of `kind` (ZXART_KINDS: 1 by letter, 2 pictures) for a
        question; kind 0 is latest(), random() and search()."""
        if kind == 1:
            return self.letter(mode, query)
        if kind == 2:
            return self.pictures(mode, query)
        raise ValueError(f"zxArt has no list of kind {kind}")


# ---------------------------------------------------------------------------
# itch.io: the user's own library, held by the app's itch.io tab
# ---------------------------------------------------------------------------

class ItchioApp:
    """What the app holds of itch.io now, for ItchioSource, read from plain
    values alone. `state` is the dict of the app window's own attributes
    (vars(window), taken once, on the UI thread) and `settings` the app's
    configuration dictionary.

    The itch.io tab (zxnu_itchio_pane.py) keeps these in the window, from
    the UI thread: _itchio_connected; _itchio_cross_search (there only when
    the tab was built); _itchio_library, the games of the account (None
    until they are loaded, and again after each Connect); and
    _itchio_collections, _itchio_owned and _itchio_created, loaded when it
    connects. It puts a new value in each and never changes one in place,
    so a read from another thread sees the old one or the new one whole.

    This is called on the service's threads. It reads those two
    dictionaries and copies what it finds; it calls no method of the window
    or of a widget, touches no signal and waits for nothing."""

    KEYS = ("id", "title", "url", "cover_url", "author", "short_text",
            "classification")

    def __init__(self, state, settings):
        self._state, self._settings = state, settings

    def key(self):
        """The account's API key while the app is connected to itch.io,
        else '' (the rule of the MCP server's catalog_sources: the tab is
        built, and connected)."""
        state = self._state
        if not (state.get("_itchio_connected")
                and callable(state.get("_itchio_cross_search"))):
            return ""
        return str(self._settings.get(cfg.SETTING_ITCHIO_API_KEY, "")
                   or "").strip()

    def library(self):
        """None while the app is not connected to itch.io, else a copy of
        what it holds: {'key', 'games' (the library's records, the KEYS of
        each; None while the app has not loaded them), 'collections' (what
        zxnu_itchio.library_games takes) and 'owned' (the ids of the games
        the account holds a download key for, or made)}."""
        key = self.key()
        if not key:
            return None
        state = self._state
        games = state.get("_itchio_library")
        owned = {str(i) for i in list(state.get("_itchio_owned") or ())}
        owned.update(str(g["id"])
                     for g in list(state.get("_itchio_created") or ())
                     if isinstance(g, dict) and g.get("id"))
        made = [{k: g.get(k) for k in self.KEYS}
                for g in list(state.get("_itchio_created") or ())
                if isinstance(g, dict) and g.get("id")]
        return {"key": key,
                "games": None if games is None else [
                    {k: g.get(k) for k in self.KEYS}
                    for g in list(games) if isinstance(g, dict)],
                "collections": [
                    dict(c) for c in list(state.get("_itchio_collections")
                                          or ()) if isinstance(c, dict)],
                "owned": owned,
                # The three lists apart (9.7.94, ItchioSource.listing): the
                # ids the account holds a download key for, and the games
                # it made, as the tab's Collection box has them.
                "purchased": {str(i) for i in
                              list(state.get("_itchio_owned") or ())},
                "created": made}


def itchio_set_up_by_the_app(game):
    """Whether an itch.io entry is one the app installs from its itch.io
    tab only, where it sets it up (emulator detection, the plugin offer,
    the update checks): CSpect and ZX Next Remote. The rule of the MCP
    server's catalog_download (zxnu_mcp_ops.py), which refuses them."""
    text = (str(game.get("url") or "") + " "
            + str(game.get("title") or "")).lower()
    return "cspect" in text or itch.is_zxnextremote_entry(game)


def itchio_download_offered(game, owned):
    """Whether the download of a game of the account's library is offered:
    the account holds a download key for it or made it (its id is in
    `owned`), which is what zxnu_itchio.list_installable_uploads can list,
    and the app does not set it up itself. A game the account neither owns
    nor made is not offered: the app's tab falls back to itch-dl for those,
    which reads itch.io's pages and runs for as long as it likes."""
    return (str(game.get("id") or "") in owned
            and bool(game.get("url")) and not itchio_set_up_by_the_app(game))


# ---------------------------------------------------------------------------
# The user's favourites (9.7.96): the hearts of the app's own tabs, as one
# more list a Next can ask for alone (/u/list?src=fav) and a heart it can set
# on an entry (/u/fav). Not a catalogue: nothing is fetched, and a favourite
# is an entry of the source it was found in - its detail, its pictures and
# its download are that source's, asked the usual way.
# ---------------------------------------------------------------------------

class FavoritesApp:
    """What the app holds of the favourites, for FavoritesSource and the
    service. `state` is the main window's attributes (vars(host)): its
    _favorites, the list of records the Favorites tab shows, each a copy of
    the entry a tab listed with its 'source' and 'id'; and, with a window,
    _fav_is and _fav_toggle (zxnu_favorites_pane.py). `settings` is the
    app's configuration dictionary: SETTING_FAVORITES holds the same list
    as JSON, and is all there is when the app runs with no window. `post`
    runs a callable on the UI thread (the window's widgets are refreshed
    when a heart changes: that is the UI thread's work); `save` writes the
    configuration file, for a change made with no window.

    records() and has() are called on the service's threads: they copy the
    list, which the UI thread replaces or appends to, and touch no widget."""

    WAIT = 3.0                 # seconds set() waits for the UI thread

    def __init__(self, state, settings, post=None, save=None):
        self._state, self._settings = state, settings
        self._post, self._save = post, save
        self._lock = threading.Lock()

    def _held(self):
        held = self._state.get("_favorites")
        if held is None:
            try:
                held = json.loads(self._settings.get(cfg.SETTING_FAVORITES)
                                  or "[]")
            except (TypeError, ValueError):
                held = []
        return [r for r in list(held or ()) if isinstance(r, dict)]

    @staticmethod
    def _key(record):
        return (str(record.get("_fav_source") or record.get("source")
                    or "").lower(), str(record.get("id") or ""))

    def records(self):
        """A copy of the records, the oldest heart first."""
        return [dict(r) for r in self._held()]

    def has(self, source, entry_id):
        key = (str(source or "").lower(), str(entry_id or ""))
        return bool(key[0] and key[1]) and any(
            self._key(r) == key for r in self._held())

    def set(self, record, on):
        """Give the entry `record` describes (a record as the tabs make
        them: see favourite_record) its heart, or take it away. Returns
        whether it has one afterwards."""
        key, on = self._key(record), bool(on)
        if not (key[0] and key[1]):
            raise ValueError("a favourite needs a source and an id")
        toggle = self._state.get("_fav_toggle")
        if callable(toggle) and self._post is not None:
            # With a window: its own toggle, on its own thread, so the tab,
            # its count and every gallery's hearts follow.
            done = threading.Event()

            def job():
                try:
                    if self.has(*key) != on:
                        toggle(record)
                finally:
                    done.set()
            self._post(job)
            done.wait(self.WAIT)
            return self.has(*key)
        with self._lock:
            held = [r for r in self._held() if self._key(r) != key]
            if on:
                held.append(dict(record))
            self._settings[cfg.SETTING_FAVORITES] = json.dumps(
                held, ensure_ascii=False, separators=(",", ":"))
            if "_favorites" in self._state:
                self._state["_favorites"] = held
            if self._save is not None:
                self._save()
        return on


def favourite_record(entry):
    """The record the Favorites tab keeps for `entry`, an entry of a result
    (see clean_entry): the keys that source's own tab lists it with, so the
    tab shows it and opens it like a heart set there."""
    source = entry["source"]
    record = {"source": source, "_fav_source": source, "id": entry["id"],
              "title": entry["title"]}
    if entry.get("author"):
        record["author"] = entry["author"]
    if entry.get("year"):
        record["year"] = entry["year"]
    if source == "getit":
        record.update(category=entry["category"], size=entry["size"])
    elif source == "zxdb":
        record.update(genre=entry["category"], _kind="game")
    elif source == "zxart":
        if entry.get("picture"):
            record.update(_kind="zxart_picture", _source={
                "imageUrl": entry.get("picture_url") or "",
                "originalUrl": entry.get("original") or "",
                "type": entry["category"]})
        else:
            urls = [entry["picture_url"]] if entry.get("picture_url") else []
            record.update(genre=entry["category"], _kind="zxart_prod",
                          _source={"imagesUrls": urls})
    elif source == "itchio":
        record.update(url=entry.get("url") or "",
                      cover_url=entry.get("picture_url") or "",
                      short_text=entry.get("description") or "",
                      classification=entry["category"])
        if entry.get("public"):
            record.update(public=True, free=bool(entry.get("free")))
    return record


class FavoritesSource:
    """The favourites as a list: Latest is every heart, the newest first;
    Random the same ones shuffled; Search those whose title or author
    holds the text. Each entry says which source it is of ('source'), and
    is from there on an entry of that source. `itchio` is the service's
    ItchioApp, or None: an itch.io favourite offers its download when the
    account still holds it, as in a list of itch.io's own."""

    def __init__(self, app, itchio=None):
        self._app, self._itchio = app, itchio

    def ready(self):
        return True

    def _owned(self):
        try:
            held = self._itchio.library() if self._itchio is not None else None
        except Exception:               # noqa: BLE001 - not connected
            held = None
        owned = {str(i) for i in (held or {}).get("owned") or ()}
        # A heart set on a public list while no account was connected holds
        # 'author/game' for an id: owned under that name too.
        return owned | {itch.public_id(g.get("url"))
                        for g in (held or {}).get("games") or ()
                        if isinstance(g, dict) and g.get("url")
                        and str(g.get("id") or "") in owned}

    def _plain(self, record, owned):
        source = str(record.get("_fav_source") or record.get("source")
                     or "").lower()
        if source == "getit":
            out = GetItSource._plain(record)
        elif source == "zxdb":
            out = ZxdbSource._plain(record)
            if not out.get("category"):
                out["category"] = record.get("category")
        elif source == "zxart":
            out = (ZxartSource._picture(record)
                   if record.get("_kind") == "zxart_picture"
                   else ZxartSource._plain(record))
            if not out.get("author"):
                out["author"] = record.get("author")
        elif source == "itchio":
            cover = str(record.get("cover_url") or "").strip()
            out = {"id": record.get("id"), "title": record.get("title"),
                   "author": record.get("author"),
                   "category": record.get("classification"),
                   "picture_url": cover or None, "has_picture": bool(cover),
                   "url": record.get("url"),
                   "description": record.get("short_text"),
                   "download": itchio_download_offered(record, owned),
                   "public": record.get("public"),
                   "free": record.get("free")}
        else:
            return None
        if not out.get("id"):
            return None
        out["source"] = source
        return out

    def _all(self):
        owned = self._owned()
        plain = (self._plain(r, owned) for r in reversed(self._app.records()))
        return [e for e in plain if e is not None]

    def latest(self):
        return self._all()

    def random(self):
        entries = self._all()
        random.shuffle(entries)
        return entries

    def search(self, query):
        q = str(query or "").strip().lower()
        return [e for e in self._all()
                if q in str(e.get("title") or "").lower()
                or q in str(e.get("author") or "").lower()]


class ItchioSource:
    """The user's own itch.io library, as the itch.io tab searches it
    (zxnu_itchio_pane.py: _itchio_cross_search): what the account made,
    bought or put in a collection, never itch.io's whole site. Search only
    when every source is asked: the Unite! tab's Latest and Random leave
    itch.io out.

    ASKED ALONE (`src=itchio`, 9.7.82: the Next's U key walks the sources)
    it answers all three modes, over ONE OF THREE LISTS (9.7.94, the
    route's k=, ITCHIO_KINDS): what the account bought (0, the list it
    opens on), what is in its collections (1) and what it made (2) - the
    itch.io tab's Collection box. Julien: "when the user is on the itch.io
    tab I'd like that we can toggle between the purchases (by default), the
    collections and the projects like in the ZX Next Unite tab". Latest is
    the list, Random the list shuffled, Search the list's titles and
    authors. Until 9.7.94 it had one list alone, the whole library.
    ready() says whether it can be asked alone.

    `app` says what the app holds (ItchioApp, or anything with its key()
    and library()). While it is not connected the source takes no part in a
    result (takes_part): it is absent, not empty and not failed.

    When the app is connected and has not loaded the library yet (the tab
    loads it in the background right after it connects, or at its first
    search), this asks itch.io for it as the tab would, on the thread a
    source is asked on, and keeps nothing: the app's own copy is the one
    read once it is there. That request failing is this source failing."""

    def __init__(self, app):
        self._app = app

    def key(self):
        try:
            return str(self._app.key() or "").strip()
        except Exception:               # noqa: BLE001 - not connected
            return ""

    def takes_part(self, mode):
        return mode == "search" and bool(self.key())

    def ready(self):
        """Asked alone, it answers once the app is connected to itch.io."""
        return bool(self.key())

    def latest(self):
        return self.listing(0, "latest", "")

    def random(self):
        return self.listing(0, "random", "")

    def alone(self, mode, query):
        """Asked alone with no k=: the list it opens on, the purchases."""
        return self.listing(0, mode, query)

    def listing(self, kind, mode, query):
        """The list of `kind` (ITCHIO_KINDS) for a question asked of
        itch.io alone. Latest puts the games whose download is offered
        before the others, each group in the list's order; Random shuffles
        the list; Search keeps the games whose title or author holds the
        text.

        The purchases and the projects are read from what the app holds
        (the library's games whose id is among the bought ones; the games
        it made), and asked of itch.io when the app has not loaded them.
        The collections are asked of itch.io each time, one request a
        collection, as the tab does when one is picked in its box: a game
        in two of them is listed once. An app that does not say what was
        bought (no 'purchased' in its library()) gets the whole library
        for the purchases, as before 9.7.94."""
        if not 0 <= kind < len(ITCHIO_KINDS):
            raise ValueError(f"itch.io has no list of kind {kind}")
        if kind >= ITCHIO_PUBLIC:
            return self._public(kind - ITCHIO_PUBLIC, mode, query)
        held = self._app.library()
        if not held:
            return []                   # disconnected since it was asked
        key = held["key"]
        if kind == 1:
            games, seen = [], set()
            for c in held.get("collections") or []:
                cid = c.get("id") if isinstance(c, dict) else c
                if not cid:
                    continue
                for g in itch.collection_games(key, cid):
                    if g["id"] not in seen:
                        seen.add(g["id"])
                        games.append(g)
        elif kind == 2:
            games = held.get("created")
            if games is None:
                games = itch.created_games(key)
        else:
            bought = held.get("purchased")
            games = held.get("games")
            if bought is None:
                return self._entries(held, games, mode, query)
            if games is None:
                games = itch.owned_games(key)
            else:
                games = [g for g in games if isinstance(g, dict)
                         and str(g.get("id") or "") in bought]
        return self._entries(held, games, mode, query)

    def _public(self, which, mode, query):
        """One of itch.io's public lists (9.8.0), asked with no account.
        Julien: "if a user has not setup an access api key should still be
        able to see these", and "if the user can download because he
        purchased and/or the game is free allow to download". Latest is
        itch.io's own order, Random the list shuffled, Search its titles
        and authors. A game of the account's own (its page is in the
        library) takes the library's id, so that its download is the
        account's and its heart the one the itch.io tab shows."""
        began = time.monotonic()
        games = itch.public_games(which)
        mine, owned = {}, ()
        try:
            held = self._app.library()
            if held:
                owned = held.get("owned") or ()
                rows = held.get("games")
                if rows is None:
                    # Not loaded yet. Not when the feed was slow: the list
                    # matters more, and the source has 30 seconds in all.
                    rows = (itch.owned_games(held["key"], max_pages=4,
                                             timeout=4)
                            if time.monotonic() - began < 8 else [])
                    owned = {str(g["id"]) for g in rows}
                mine = {itch.public_id(g.get("url")): str(g.get("id"))
                        for g in rows if isinstance(g, dict)}
        except Exception:               # noqa: BLE001 - the list is public:
            pass                        # it is shown whatever the account says
        q = str(query or "").strip().lower() if mode == "search" else ""
        out = []
        for g in games:
            if q not in g["title"].lower() and q not in g["author"].lower():
                continue
            g["id"] = mine.get(g["id"]) or g["id"]
            out.append({"id": g["id"], "title": g["title"],
                        "author": g["author"], "category": g["price"],
                        "picture_url": g["cover_url"] or None,
                        "has_picture": bool(g["cover_url"]), "url": g["url"],
                        "description": g["short_text"], "public": True,
                        "free": (g["free"]
                                 and not itchio_set_up_by_the_app(g)),
                        "download": itchio_download_offered(g, owned)})
        if mode == "random":
            random.shuffle(out)
        return out

    def _entries(self, held, games, mode, query):
        """`games` (None: the whole library) as the entries a question of
        `mode` lists: see listing()."""
        out = self._matching(held, games, query if mode == "search" else "")
        if mode == "random":
            random.shuffle(out)
        elif mode != "search":
            out = ([g for g in out if g["download"]]
                   + [g for g in out if not g["download"]])
        return out

    def search(self, query):
        """The games of the whole library whose title or author holds
        `query`, whatever the case: the tab's own rule, in the library's
        order. This is what a Search of every source lists."""
        held = self._app.library()
        if not held:
            return []                   # disconnected since it was asked
        return self._matching(held, None, query)

    def _matching(self, held, games, query):
        if games is None:
            games = held.get("games")
        if games is None:
            games = itch.library_games(held["key"],
                                       held.get("collections") or [])
        q = str(query or "").strip().lower()
        owned = held.get("owned") or ()
        out = []
        for g in games:
            if not isinstance(g, dict) or not (
                    q in str(g.get("title") or "").lower()
                    or q in str(g.get("author") or "").lower()):
                continue
            cover = str(g.get("cover_url") or "").strip()
            out.append({"id": g.get("id"), "title": g.get("title"),
                        "author": g.get("author"),
                        "category": g.get("classification"),
                        "picture_url": cover or None,
                        "has_picture": bool(cover), "url": g.get("url"),
                        "description": g.get("short_text"),
                        "download": itchio_download_offered(g, owned)})
        return out

    def download(self, entry, root, progress=None):
        """What fetch_download does for the other sources, for an entry of
        this one: the account's own download, made through zxnu_itchio as
        the MCP server's catalog_download makes it. The newest file the
        account can list for the game (list_installable_uploads: with its
        download key, or as its maker) is fetched by download_owned_upload
        into a folder of the entry's own under `root`,
        '<title> (itch.io <the file's number>)', where it lands as in the
        itch.io tab's folder: <author>/<game>/files/<name>. A zip is
        unpacked there and removed, like every other download. Returns
        that 'files' folder: what the Next is to get, and nothing else.

        Not the itch.io tab's own folder (downloads/itchio): what the tab
        installs there is its own, every version side by side, and a
        manifest lists a folder whole. Raises DownloadError when there is
        nothing the account can download, else what the request raises."""
        key = self.key()
        game = {"id": entry.get("id"), "title": entry.get("title"),
                "url": entry.get("url")}
        if entry.get("free") and not (key and entry.get("download")):
            # A free game of the public lists, for anybody (9.8.0): every
            # file of it a Next can use, in a folder of its own.
            if (not itch.public_id(game["url"])
                    or itchio_set_up_by_the_app(game)):
                raise DownloadError("Nothing to download")
            title = _tab_folder_name(entry.get("title"))[:FOLDER_NAME_MAX]
            # The page's own name in it: two games may share a title. And
            # empty: what an earlier version left is not this game's now.
            page = itch.public_id(game["url"]).replace("/", " ")
            own = _own_folder(root, f"{title.rstrip('. ')} (itch.io {page})",
                              str(entry.get("id") or ""))
            shutil.rmtree(own, ignore_errors=True)
            paths = itch.download_free_game(game["url"], own, key,
                                            progress_cb=progress)
            if not paths:
                raise DownloadError("itch.io has no file of it for a Next")
            from zxnu_mcp import unpack_downloaded_archives  # stdlib only
            unpack_downloaded_archives(own, paths)
            return own
        if (not key or not entry.get("download") or not game["url"]
                or itchio_set_up_by_the_app(game)):
            raise DownloadError("Nothing to download")
        # Where download_owned_upload writes, under the folder it is given:
        # <author>/<game>/files, both read from the page's address. One
        # that would climb out of that folder is refused before anything
        # is asked or made.
        where = tuple(itch._author_slug_from_url(game["url"])) + ("files",)
        if not _inside(root, os.path.join(root, *where)):
            raise DownloadError("Nothing to download")
        listed = itch.list_installable_uploads(game, key)
        if listed is None or not listed[2]:
            raise DownloadError("Nothing to download")
        _game_id, key_id, uploads = listed
        upload = dict(uploads[0])
        # Only the base name: what itch.io says must not choose the folder.
        name = os.path.basename(str(upload.get("filename") or "")
                                .replace("\\", "/"))
        if name in ("", ".", ".."):
            name = "file.bin"
        upload["filename"] = name
        title = _tab_folder_name(entry.get("title"))[:FOLDER_NAME_MAX]
        number = re.sub(r"[^A-Za-z0-9_-]", "_", str(upload.get("id")))
        own = _own_folder(root, f"{title.rstrip('. ')} (itch.io {number})",
                          str(entry.get("id") or ""))
        files = os.path.join(own, *where)
        itch.download_owned_upload(game, key, own, upload, key_id,
                                   progress_cb=progress)
        path = os.path.join(files, name)
        if not os.path.isfile(path):
            raise RuntimeError("itch.io's file is not where it was put "
                               f"({path})")
        from zxnu_mcp import unpack_downloaded_archives     # stdlib only
        unpack_downloaded_archives(files, [path])
        return files


def default_sources():
    return {"getit": GetItSource(), "zxdb": ZxdbSource(),
            "zxart": ZxartSource()}


# ---------------------------------------------------------------------------
# The program's own update: what the app knows of a newer ZX Next Remote
# ---------------------------------------------------------------------------

class ZxnrUpdateSource:
    """The app's answer to BrowseService's `update_source` (see the class):
    is there a newer ZX Next Remote than the one that asks? Julien: "when
    entering into the ZXNR Unite browser we could make a request to unite,
    that would check if there is a app update on itch.io if the user is
    connected in Unite with its itch.io account". Called on the bridge's
    threads: it reads plain values and files, and calls nothing of Qt.
    `settings` is the app's configuration dictionary, read at every ask.

    Where the newer version comes from, in this order:

    1. the newest ZX Next Remote package already on this PC - the newest
       extracted itch.io folder under the data root
       (zxnu_config.find_installed_zxnextremote_version), when it holds
       zxnextremote-<flavor>.nex: what the Remote Explorer's own "Update
       to X" sends;
    2. when an itch.io API key is set ("the user is connected with its
       itch.io account"): what itch.io lists for the account
       (zxnu_itchio.latest_zxnextremote_upload), asked ITCH_EVERY seconds
       apart at the most, in the background, an ask waiting ITCH_WAIT
       seconds for it and no longer - the answer that comes later serves
       the next ask. When itch.io has a version newer than both the Next's
       and the package's, THAT one is offered; it is downloaded and
       extracted (zxnu_itchio.install_zxnextremote_update, into the folder
       the Settings tab's update check uses) by the offer's fetch(), when
       the Next asks for the update's manifest, never by the ask itself.

    Nothing is offered while Settings -> the ZX Next Remote update check
    is switched off. "Newer" compares the dotted numbers: 1.21.0 is newer
    than 1.9.3, 1.21 and 1.21.0 are one version, and an equal or an older
    version is no update. ask() gives the reason nothing is offered with
    its answer, for the console.

    `latest` and `install` stand in for the two zxnu_itchio calls (tests).
    """

    ITCH_EVERY = 600.0         # itch.io is asked this many seconds apart
    ITCH_WAIT = 4.0            # an ask waits this long for it, at the most

    def __init__(self, settings, data_root=None, clock=time.monotonic,
                 latest=None, install=None):
        self._settings = settings
        self._root = data_root
        self._clock = clock
        self._latest = latest
        self._install = install
        self._lock = threading.Lock()
        self._listed = None        # (when, key, itch.io's answer or None)
        self._asking = None        # the Event of the ask under way

    def _setting(self, name):
        try:
            return str(self._settings.get(name, "") or "").strip()
        except Exception:               # noqa: BLE001 - reads as not set
            return ""

    @staticmethod
    def _numbers(version):
        """'1.21.0' as (1, 21, 0); () for a text that is no version."""
        parts = str(version or "").split(".")
        return (tuple(int(p) for p in parts)
                if parts and all(p.isdigit() for p in parts) else ())

    @classmethod
    def _newer(cls, version, than):
        """Whether `version` is a NEWER version than `than`: their numbers,
        the shorter padded with zeros - 1.21 and 1.21.0 are one version,
        and neither is newer. A text that is no version is never newer;
        any version is newer than none."""
        a, b = cls._numbers(version), cls._numbers(than)
        if not a:
            return False
        width = max(len(a), len(b))
        return (a + (0,) * (width - len(a))) > (b + (0,) * (width - len(b)))

    def _local(self, flavor):
        """(version, path of its .nex for `flavor`, why not) of the newest
        package on this PC."""
        root = self._root or cfg.ZXNU_DATA_ROOT
        name, folder = cfg.find_installed_zxnextremote_version(root)
        if not name or not folder:
            return "", "", "no ZX Next Remote package is on this PC"
        version = cfg.zxnextremote_name_version(name)
        if not version:
            return "", "", (f"the newest package ({name}) carries no "
                            "version in its name")
        nex = os.path.join(folder, f"zxnextremote-{flavor}.nex")
        if not os.path.isfile(nex):
            return "", "", (f"the newest package ({name}) has no "
                            f"zxnextremote-{flavor}.nex")
        return version, nex, ""

    def _itch(self, key):
        """What itch.io lists for the account (latest_zxnextremote_upload's
        dict), or None: nothing listed, or not known yet. Asked in the
        background, ITCH_EVERY seconds apart at the most; this waits
        ITCH_WAIT seconds for an ask under way."""
        with self._lock:
            kept, now = self._listed, self._clock()
            if (kept is not None and kept[1] == key
                    and now - kept[0] < self.ITCH_EVERY):
                return kept[2]
            done = self._asking
            if done is None:
                done = self._asking = threading.Event()
                threading.Thread(target=self._ask_itch, args=(key, done),
                                 daemon=True,
                                 name="zxnu-browse-update").start()
        done.wait(self.ITCH_WAIT)
        with self._lock:
            kept = self._listed
            if kept is not None and kept[1] == key and done.is_set():
                return kept[2]
        return None                     # late: the next ask has it

    def _ask_itch(self, key, done):
        info = None
        try:
            info = (self._latest or itch.latest_zxnextremote_upload)(key)
        except Exception:               # noqa: BLE001 - reads as not listed
            info = None
        with self._lock:
            self._listed = (self._clock(), key,
                            info if isinstance(info, dict) else None)
            self._asking = None
        done.set()

    def _fetch_itch(self, flavor, info, key, version):
        """Download and extract the package itch.io listed (unless it is
        on this PC by now) and return its .nex for `flavor`. May take as
        long as the download; raises with the reason.

        Under zxnu_itchio's own install lock, the one the Settings tab's
        updater takes through install_zxnextremote_update: the two write
        the same zip into the same folder, and must not at once. Whoever
        comes second finds the package on the PC and downloads nothing."""
        with itch.ZXNR_INSTALL_LOCK:
            have, nex, _why = self._local(flavor)
            if have == version and nex:
                return nex              # fetched meanwhile: not twice
            root = self._root or cfg.ZXNU_DATA_ROOT
            game = info.get("game") or {"url": cfg.ZXNEXTREMOTE_ITCH_URL,
                                        "title": "ZX Next Remote"}
            folder = (self._install or itch.install_zxnextremote_update)(
                game, key, os.path.join(root, cfg.DOWNLOADS_CSPECT_DIRNAME),
                (info.get("uploads") or [{}])[0], key_id=info.get("key_id"))
            nex = os.path.join(str(folder or ""),
                               f"zxnextremote-{flavor}.nex")
            if not os.path.isfile(nex):
                raise DownloadError("The update has no file for this program")
            return nex

    def ask(self, flavor, have):
        """(the offer or None, why there is none): the reason travels with
        the answer it belongs to, never through this object, which every
        Next that asks shares."""
        if self._setting(cfg.SETTING_ZXNEXTREMOTE_UPDATE_CHECK).lower() in (
                "false", "0", "no"):
            return None, ("the ZX Next Remote update check is switched off "
                          "in Settings")
        local, nex, why_not = self._local(flavor)
        offer = None
        if local and self._newer(local, have):
            offer = {"version": local, "size": os.path.getsize(nex),
                     "fetch": lambda path=nex: path}
        key = self._setting(cfg.SETTING_ITCHIO_API_KEY)
        listed = ""
        if key:
            info = self._itch(key)
            listed = cfg.zxnextremote_name_version(
                (info or {}).get("filename") or "")
            if (listed and self._newer(listed, have)
                    and self._newer(listed, local)):
                offer = {"version": listed,
                         "fetch": lambda: self._fetch_itch(
                             flavor, info, key, listed)}
        if offer is not None:
            return offer, ""
        known = " and ".join(
            [f"this PC has {local}"] * bool(local)
            + [f"itch.io lists {listed}"] * bool(listed))
        return None, (f"up to date ({known})" if known else
                      why_not + ("" if key else "; no itch.io API key is set"))

    def __call__(self, flavor, have):
        """The hook as BrowseService documents it: the offer, or None."""
        return self.ask(flavor, have)[0]


#: ZXDB's own record of an entry, as the app's parser reads it: id -> (when,
#: detail). A sheet's thumbnail and the detail view ask for the same record,
#: one after the other; it is asked for once.
_ZXDB_ENTRIES = collections.OrderedDict()
_ZXDB_ENTRIES_LOCK = threading.Lock()
ZXDB_ENTRY_TTL = 600.0
ZXDB_ENTRY_MAX = 128


def _zxdb_entry(entry_id, timeout):
    """GET /entries/<id> through zxdb_parse_game_detail (zxnu_zxdb_pane.py:
    _zxdb_thumb_fetch, zxdb_on_row_selected), kept ten minutes."""
    entry_id = str(entry_id or "")
    now = time.monotonic()
    with _ZXDB_ENTRIES_LOCK:
        kept = _ZXDB_ENTRIES.get(entry_id)
        if kept is not None and now - kept[0] < ZXDB_ENTRY_TTL:
            return kept[1]
    detail = api.zxdb_parse_game_detail(api.zxdb_fetch_json(
        f"/entries/{urllib.parse.quote(entry_id)}", timeout=timeout))
    with _ZXDB_ENTRIES_LOCK:
        _ZXDB_ENTRIES[entry_id] = (now, detail)
        _ZXDB_ENTRIES.move_to_end(entry_id)
        while len(_ZXDB_ENTRIES) > ZXDB_ENTRY_MAX:
            _ZXDB_ENTRIES.popitem(last=False)
    return detail


def _zxdb_pictures(detail):
    """The addresses of a ZXDB entry's pictures, in the order the app's own
    viewer shows them."""
    shots = detail.get("screenshots") or []
    if not shots and detail.get("screenshot_url"):
        shots = [{"url": detail["screenshot_url"]}]
    return [s["url"] for s in shots if isinstance(s, dict) and s.get("url")]


# What a release of a zxArt production carries beside its program comes as
# plain lists of files: inlays, ads, instructions. They are not all pictures
# (Knightmare ZX, prod 171897: two .txt and a .pdf among its instructions),
# and the Next was told "Picture 8 of 8" and shown six blank ones (fixed in
# 9.7.97). Only a
# file whose name ends like a picture counts as one.
PICTURE_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp")


def _is_picture_file(url):
    """Whether the file `url` names is a picture, by the end of its name."""
    name = urllib.parse.urlsplit(str(url)).path.rsplit("/", 1)[-1]
    return name.lower().endswith(PICTURE_SUFFIXES)


def _zxart_serves(url, timeout):
    """Whether zxArt has something at `url`: one HEAD request, False only
    when it answers that there is nothing (404, 410). Anything else - no
    answer, a refusal of HEAD - is not a no."""
    request = urllib.request.Request(
        api.zxart_safe_url(url), method="HEAD",
        headers={"User-Agent": cfg.ZXART_USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout):
            return True
    except urllib.error.HTTPError as e:
        return e.code not in (404, 410)
    except Exception:                   # noqa: BLE001 - not a no
        return True


def _zxart_detail(entry, timeout):
    """zxArt's record of a production, the way its tab loads one
    (zxnu_zxart_pane.py: _zxart_load_prod): the production, its releases
    (for the pictures they add) and the names of its authors and groups,
    which the list carries as numbers. Only the first request must answer:
    without the others the pictures and the names are fewer."""
    pid = urllib.parse.quote(str(entry.get("id") or ""))
    found = (api.zxart_fetch_json(
        f"/export:zxProd/language:{cfg._zxart_lang()}/filter:zxProdId={pid}",
        timeout=timeout).get("responseData") or {}).get("zxProd") or []
    prod = found[0] if found and isinstance(found[0], dict) else {}
    pictures = [u for u in (prod.get("imagesUrls") or []) if u]
    try:
        releases = (api.zxart_fetch_json(
            f"/action:filter/export:zxRelease/filter:zxProdId={pid}",
            timeout=timeout).get("responseData") or {}).get("zxRelease") or []
    except Exception:                   # noqa: BLE001 - fewer pictures
        releases = []
    extra = []
    for release in releases:
        if isinstance(release, dict):
            for key in ("inlays", "ads", "instructions"):
                extra.extend(u for u in (release.get(key) or [])
                             if u and _is_picture_file(u))
    extra = [u for u in dict.fromkeys(extra) if u not in pictures]
    # The releases' files all sit behind one route of zxArt's
    # (/release/id:N/mode:download/...), and in December 2026 it answered
    # 404 for every one its own export listed, inlays included: each was a
    # blank picture on the Next. One question, for the first: when zxArt
    # has nothing there, the releases add no picture.
    if extra and not _zxart_serves(extra[0], timeout):
        extra = []
    pictures.extend(extra)
    names = {}
    try:
        rows = (api.zxart_fetch_json(
            f"/export:author/filter:zxProdId={pid}/limit:200/",
            timeout=timeout).get("responseData") or {}).get("author") or []
        names = {int(a["id"]): str(a.get("title") or "")
                 for a in rows if isinstance(a, dict) and a.get("id")}
    except Exception:                   # noqa: BLE001 - one by one, below
        pass
    authors = []
    for info in prod.get("authorsInfo") or []:
        if isinstance(info, dict) and info.get("authorId"):
            try:
                key = int(info["authorId"])
            except (TypeError, ValueError):
                continue
            authors.append(names.get(key)
                           or api._zxart_resolve_author_name(key))
    # A group zxArt gives no name for is left out. The tab's own helper
    # (_zxart_resolve_group_names) puts the number in its place, and the
    # Next then showed "Author 177955, Imagine, ..." (Renegade III, prod
    # 107654: its publisher's id is among its groups and export:group has
    # no row for it). A number is no author's name.
    groups = [api._zxart_resolve_group_name(g)
              for g in prod.get("groupsIds") or []]
    return {"title": prod.get("title"),
            "author": ", ".join(n for n in groups + authors if n),
            "date": prod.get("year"),
            "description": prod.get("description"),
            "pictures": list(dict.fromkeys(pictures)),
            # How many votes the rating the list gave is made of.
            "facts": {"votes": prod.get("votesAmount")}}


def _zxart_picture_detail(entry, timeout):
    """zxArt's record of one of its pictures, the way its tab loads one
    (zxnu_zxart_pane.py: _zxart_load_picture): the picture, and the names
    of its authors, which the record carries as numbers. Only the first
    request must answer. Its one picture is the picture itself."""
    pid = urllib.parse.quote(str(entry.get("id") or ""))
    found = (api.zxart_fetch_json(
        f"/export:zxPicture/language:{cfg._zxart_lang()}"
        f"/filter:zxPictureId={pid}",
        timeout=timeout).get("responseData") or {}).get("zxPicture") or []
    pic = found[0] if found and isinstance(found[0], dict) else {}
    ids = pic.get("authorIds") or []
    ids = ids if isinstance(ids, (list, tuple)) else []
    names = {}
    try:
        rows = (api.zxart_fetch_json(
            f"/export:author/filter:zxPictureId={pid}/limit:200/",
            timeout=timeout).get("responseData") or {}).get("author") or []
        names = {int(a["id"]): str(a.get("title") or "")
                 for a in rows if isinstance(a, dict) and a.get("id")}
    except Exception:                   # noqa: BLE001 - one by one, below
        pass
    authors = []
    for one in ids:
        try:
            key = int(one)
        except (TypeError, ValueError):
            continue
        authors.append(names.get(key) or api._zxart_resolve_author_name(key))
    if not ids:
        authors = list(names.values())
    tags = pic.get("tags") or []
    url = pic.get("imageUrl") or entry.get("picture_url")
    return {"title": pic.get("title"),
            "author": ", ".join(str(n) for n in authors if n),
            "category": pic.get("type"), "date": pic.get("year"),
            "description": pic.get("description"),
            "pictures": [url] if url else [],
            # zxArt gives a picture no vote count. Its record names a party
            # by a NUMBER (partyId), which is not a thing to show: a party
            # line is sent only when the record carries a name. Its place at
            # the party is sent when it is one: 0 means it had none.
            "facts": {"views": pic.get("views"),
                      "tags": ", ".join(str(t) for t in tags)
                      if isinstance(tags, (list, tuple)) else "",
                      "party": _party_name(pic.get("partyName")
                                           or pic.get("party")),
                      "place": _party_place(pic.get("partyPlace"))}}


def _party_name(value):
    """A party's name as a fact, or '' for none: never a number (zxArt's
    records carry the party's id, which says nothing to a reader)."""
    text = " ".join(str("" if value is None else value).split())
    return "" if not text or text.isdigit() else text


def _party_place(value):
    """A place at a party as a fact ('1', '23'), or '' for none: zxArt
    writes 0 for a picture that was placed nowhere."""
    try:
        place = int(str(value).strip())
    except (TypeError, ValueError):
        return ""
    return str(place) if place > 0 else ""


#: Whether GetIt is asked for an entry's details page, the site's own public
#: view of an entry (GET /details?item=<id>&modal=1, what the page
#: zxnext.uk/p opens an entry with): its reviews, and its rating with its
#: votes. ON. Since 9.7.86 it is the ONE request a GetIt entry costs beyond
#: its record: it replaces 9.7.85's GET /nx/<id>/r/, which gave the rating
#: alone, and nothing under /nx/<id>/ is asked for it. Set this False and no
#: such request leaves the PC: a GetIt entry then has no Rating line (a
#: rating a `details` stand-in gives is still shown) and no feedback.
GETIT_DETAILS_REQUEST = True

#: Whether zxArt is asked for an entry's comments (GET
#: /comments-data/id:<id>/, see zxart_parse_comments). ON. Set this False
#: and no such request leaves the PC: a zxArt entry then has no feedback.
ZXART_COMMENTS_REQUEST = True
#: zxArt's comments of one of its elements, a production or a picture: the
#: read its own OpenAPI description documents (api/comments.yaml in its
#: public repository, github.com/moroz1999/zxart: "Get comments tree for an
#: entity"), at the site's root and not under ZXART_BASE_URL.
ZXART_COMMENTS_URL = "https://zxart.ee/comments-data"
#: The languages that read gives a comment's translation in.
ZXART_COMMENT_LANGUAGES = ("eng", "rus", "spa")


def _fetch_once(url, headers=None, timeout=FEEDBACK_REQUEST_TIMEOUT,
                limit=FEEDBACK_READ_LIMIT):
    """One GET, ONE attempt, a short wait: the first `limit` bytes of the
    answer. Not zxnu_api's fetchers, which try three times with a back-off
    (sixteen seconds when the server hangs)."""
    request = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(limit)


def _feedback_text(raw):
    """A review's or a comment's text as plain text that keeps its own line
    breaks: a <br> is one (with the line end its source writes after it),
    any other tag is dropped, the entities are decoded."""
    raw = str("" if raw is None else raw).replace("\r\n", "\n").replace(
        "\r", "\n")
    raw = re.sub(r"<br\s*/?>\n?", "\n", raw, flags=re.IGNORECASE)
    return html.unescape(re.sub(r"<[^>]+>", "", raw)).strip()


# GetIt's details page is HTML written for people. What is read of it:
#   <span id="avg-text">9.9/10 (10 votes)</span>
#   <h6 class="mt-2">Reviews</h6> then, for each review, newest first:
#   <div ...><strong ...>SpeccyRay</strong> <span ...>(its stars)</span>
#   9/10 &middot; 4 Dec 2026</div><div style="white-space:pre-wrap">The
#   review's text</div>
_GETIT_AVERAGE = re.compile(
    r"""id\s*=\s*["']avg-text["'][^>]*>\s*(\d+(?:\.\d+)?)\s*/\s*10\s*"""
    r"""\(\s*(\d+)\s*votes?\s*\)""", re.IGNORECASE)
_GETIT_REVIEWS = re.compile(r"<h6[^>]*>\s*Reviews\s*</h6>", re.IGNORECASE)
_GETIT_REVIEW = re.compile(
    r"<strong[^>]*>(?P<author>[^<]*)</strong>\s*"
    r"(?:<span[^>]*>[^<]*</span>\s*)?"
    r"(?P<score>\d+(?:\.\d+)?)\s*/\s*10\b(?P<date>[^<]*)</div>"
    r"(?:\s*<div[^>]*pre-wrap[^>]*>(?P<text>.*?)</div>)?",
    re.IGNORECASE | re.DOTALL)


def getit_parse_feedback(page):
    """What GetIt's details page says of an entry's rating and reviews:
    {'score', 'votes', 'items'} - the average out of ten and how many
    votes it is made of, as two texts ('9.9', '10'; two '' for an entry
    nobody rated), and the reviews in the page's own order, newest first,
    each {'author', 'date' ('4 Dec 2026'), 'score' ('9/10'), 'stars' (out
    of five, the score halved and rounded as the rating line's is),
    'text'}. Read defensively: what is not found is left out, and a page
    that is not one has no rating and no review. Never raises."""
    page = str("" if page is None else page)
    out = {"score": "", "votes": "", "items": []}
    found = _GETIT_AVERAGE.search(page)
    if found and float(found.group(1)) > 0 and int(found.group(2)) > 0:
        out["score"], out["votes"] = found.group(1), found.group(2)
    head = _GETIT_REVIEWS.search(page)
    if head is None:
        return out
    # The reviews end with the table they are a row of.
    end = page.find("</table>", head.end())
    for one in _GETIT_REVIEW.finditer(page, head.end(),
                                      len(page) if end < 0 else end):
        date = " ".join(html.unescape(one.group("date")).split())
        out["items"].append({
            "author": html.unescape(one.group("author")),
            "date": date.strip(" -|," + chr(0x00B7)),   # '· 4 Dec 2026'
            "score": one.group("score") + "/10",
            "stars": len(_stars_of(one.group("score"), 10)),
            "text": _feedback_text(one.group("text"))})
    return out


def zxart_parse_comments(tree):
    """zxArt's comments of an entry (the answer of its /comments-data/id:
    read: a list of comments, each with its replies under 'children') as
    one list, NEWEST first, the replies among them: [{'author', 'date'
    ('07.12.2026 18:14', as zxArt writes it), 'score' None, 'stars' None,
    'text'}]. The text is the translation zxArt gives for the language
    asked when it has one, else the comment as it was written. Newest
    first is the order of the comments' own numbers, which zxArt gives out
    as they are written. A comment with no text is left out; one with no
    author (zxArt has some) is shown without one. Never raises."""
    found, stack = [], list(tree) if isinstance(tree, list) else []
    while stack and len(found) < MAX_FEEDBACK_LINES:
        one = stack.pop()
        if not isinstance(one, dict):
            continue
        replies = one.get("children")
        if isinstance(replies, list):
            stack.extend(replies)
        text = _feedback_text(one.get("translated")
                              or one.get("originalContent")
                              or one.get("content"))
        if not text:
            continue
        author = one.get("author")
        try:
            number = int(one.get("id") or 0)
        except (TypeError, ValueError):
            number = 0
        found.append((number, {
            "author": str(author.get("name") or "") if isinstance(
                author, dict) else "",
            "date": str(one.get("date") or ""), "score": None, "stars": None,
            "text": text}))
    found.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _number, item in found]


def feedback_asked(entry):
    """Whether fetch_feedback has a request to make for this entry: one of
    GetIt's or of zxArt's, while that source's switch is on; never the
    program's own update, which no catalogue lists."""
    entry_id = str(entry.get("id") or "").strip()
    if entry.get("update") or not entry_id:
        return False
    source = entry.get("source")
    if source == "getit":
        return bool(GETIT_DETAILS_REQUEST)
    # zxArt's numbers are numbers: anything else is not asked about.
    return bool(source == "zxart" and ZXART_COMMENTS_REQUEST
                and entry_id.isascii() and entry_id.isdigit())


def fetch_feedback(entry, timeout=FEEDBACK_REQUEST_TIMEOUT):
    """An entry's feedback, asked of its source: {'items', 'score',
    'votes'} (see clean_feedback), the reviews or comments NEWEST first;
    None for an entry whose source has none to ask (feedback_asked). ONE
    request, ONE attempt (_fetch_once), a wait of four seconds:

    * GetIt: GET /details?item=<id>&modal=1, the site's public details view
      of the entry (getit_parse_feedback): its reviews, and its rating
      with its votes, which the property lines show. No other address of
      GetIt's is asked for either.
    * zxArt: GET /comments-data/id:<id>/?lang=<language> at the site's
      root (zxart_parse_comments), for a production as for a picture: its
      comments, replies included. The language is the one the app's
      ZXArt.ee tab is set to when zxArt translates comments into it
      (Spanish), else English: a comment written in another language
      comes translated.

    Raises what the request raises, and for an answer that is no JSON: the
    service reads either as no feedback, never as a failure of the entry."""
    if not feedback_asked(entry):
        return None
    entry_id = urllib.parse.quote(str(entry.get("id")).strip(), safe="")
    if entry.get("source") == "getit":
        return getit_parse_feedback(_fetch_once(
            f"{cfg.GETIT_BASE_URL}/details?item={entry_id}&modal=1",
            headers={"User-Agent": cfg.GETIT_USER_AGENT}, timeout=timeout,
            limit=FEEDBACK_READ_LIMIT).decode("utf-8", "replace"))
    lang = cfg._zxart_lang()
    lang = lang if lang in ZXART_COMMENT_LANGUAGES else "eng"
    return {"items": zxart_parse_comments(json.loads(_fetch_once(
        f"{ZXART_COMMENTS_URL}/id:{entry_id}/?lang={lang}",
        headers={"User-Agent": cfg.ZXART_USER_AGENT,
                 "Accept": "application/json"}, timeout=timeout,
        limit=FEEDBACK_READ_LIMIT).decode("utf-8", "replace")))}


def fetch_detail(entry, timeout=DETAIL_REQUEST_TIMEOUT):
    """What the app's own detail view shows of an entry beyond its line of
    the list, asked of its source the way the tab asks: a dict with some of
    'title', 'author', 'category', 'size', 'date', 'version', 'description'
    and 'pictures' (the addresses of its pictures; the first is the one
    fetch_picture gives). A key left out, or empty, is one the source says
    nothing new about: the service keeps the list's own value. 'facts'
    holds what the source knows beyond those fields, for the property
    lines of the Next's detail view (entry_props): a dict whose empty
    values are facts not known.

    * GetIt: GET /nx/<id>/f/ (getit_parse_detail): DESC, VER, DATE, and one
      picture, the one its address is made from; as facts, LINK (the
      download's file name) and HITS (how often it was downloaded). Its
      rating is NOT asked here: it comes with the entry's reviews, in one
      more request, which the service makes by itself, for the property
      lines and the feedback alone and only when it is allowed to
      (fetch_feedback, GETIT_DETAILS_REQUEST, BrowseService._feedback_for).
    * ZXDB: GET /entries/<id> (zxdb_parse_game_detail): the description or
      the remarks, the whole genre, every screen and inlay; as facts, the
      publisher when it is not the author, the machine and the language.
    * zxArt: see _zxart_detail; as a fact, the number of votes.
    * itch.io: nothing is asked, but for a game of the public lists (9.8.0:
      public_details). The library's record came whole with the list: its short text is the description (what the MCP server's
      catalog_detail gives), and its cover, the list's own picture, is its
      one picture.

    Raises what the request raises."""
    source, entry_id = entry.get("source"), str(entry.get("id") or "")
    if source == "itchio":
        text = entry.get("description")
        out = {"description": text} if text else {}
        if entry.get("public"):
            # A public list says little: the game's page has its author's
            # name, its tags and its screenshots. Not answering, the list's
            # own words stand.
            try:
                more = itch.public_details(
                    entry["url"],
                    lambda u: itch._public_get(u, timeout=timeout))
                out.update(author=more["author"],
                           facts={"tags": ", ".join(more["tags"])})
                if more["pictures"]:
                    first = entry.get("picture_url") or more["pictures"][0]
                    out["pictures"] = [first] + [
                        p for p in more["pictures"][1:] if p != first]
            except Exception:           # noqa: BLE001
                pass
        return out
    if source == "getit":
        d = api.getit_parse_detail(api.getit_fetch(
            f"/nx/{urllib.parse.quote(entry_id)}/f/", timeout=timeout))
        url = entry.get("picture_url")
        # The file's name alone: LINK may be a path (fetch_download takes
        # its base name too).
        link = os.path.basename(str(d.get("LINK") or "").replace("\\", "/"))
        return {"title": d.get("TITL"), "author": d.get("AUTH"),
                "size": d.get("FSIZ"), "date": d.get("DATE"),
                "version": d.get("VER"), "description": d.get("DESC"),
                "pictures": [url] if url else [],
                "facts": {"file": link, "downloads": d.get("HITS")}}
    if source == "zxdb":
        d = _zxdb_entry(entry_id, timeout)
        return {"title": d.get("title"),
                "author": d.get("authors") or d.get("publishers"),
                "category": d.get("genre"), "date": d.get("year"),
                "description": d.get("description") or d.get("remarks"),
                "pictures": _zxdb_pictures(d),
                "facts": {"publisher": (
                              d.get("publishers") if d.get("authors")
                              and d.get("publishers") != d.get("authors")
                              else ""),
                          "machine": d.get("machine"),
                          "language": d.get("language")}}
    if source == "zxart":
        if entry.get("picture"):        # one of its pictures, not a production
            return _zxart_picture_detail(entry, timeout)
        return _zxart_detail(entry, timeout)
    return {}


def fetch_picture(entry, url=None, timeout=PICTURE_REQUEST_TIMEOUT):
    """The bytes of a picture of an entry as its source serves it: the one
    at `url` (one of fetch_detail's), or with no `url` the entry's main
    picture; None when the source lists none. The requests are the ones the
    tabs' own thumbnails make (zxnu_getit_pane.py, _zxdb_thumb_fetch in
    zxnu_zxdb_pane.py, zxnu_zxart_pane.py, _itchio_thumb_fetch in
    zxnu_itchio_pane.py: an itch.io entry's picture is its cover). A ZXDB
    entry does not carry its picture's address: one more request (GET
    /entries/<id>) tells it, and whether there is one at all. Raises what
    the request raises."""
    source = entry.get("source")
    url = url or entry.get("picture_url")
    if source == "zxdb" and not url:
        urls = _zxdb_pictures(_zxdb_entry(entry.get("id"), timeout))
        url = urls[0] if urls else None
    if not url:
        return None
    if source in ("getit", "itchio"):
        # These two tabs send no User-Agent of their own here.
        return api._http_fetch_bytes_with_retry(url, timeout=timeout)
    if source == "zxdb":
        return api._http_fetch_bytes_with_retry(
            url, headers={"User-Agent": cfg.ZXDB_USER_AGENT}, timeout=timeout)
    return api._http_fetch_bytes_with_retry(
        api.zxart_safe_url(url),
        headers={"User-Agent": cfg.ZXART_USER_AGENT}, timeout=timeout)


# ---------------------------------------------------------------------------
# A download: the files on this PC, and their paths on the Next
# ---------------------------------------------------------------------------

class DownloadError(Exception):
    """A download that cannot be made, for a reason the Next prints as it
    is: a line of 63 characters at most ("Nothing to download")."""


def default_downloads_root():
    """The app's own downloads folder, where its tabs and its MCP server
    put what they fetch."""
    return os.path.join(cfg.ZXNU_DATA_ROOT, cfg.DOWNLOADS_ROOT_DIRNAME)


def _inside(folder, path):
    """Whether `path` is under `folder` once every link of both is
    followed; the folder itself is not."""
    try:
        root = os.path.normcase(os.path.realpath(folder))
        real = os.path.normcase(os.path.realpath(path))
        return real != root and os.path.commonpath([root, real]) == root
    except (OSError, ValueError):       # another drive, a name no OS takes
        return False


def fold_name(name):
    """One part of a path as FAT and the Next's ROM font take it: folded
    like any text (32 to 126; the copyright sign as "(c)"), the characters
    FAT refuses and those the font does not have as '_', no dot and no
    space at either end, never empty. So never '.' or '..'."""
    text = fold_text(str("" if name is None else name).replace(COPYRIGHT,
                                                               "(c)"))
    text = "".join("_" if ch in FAT_REFUSES or not 32 <= ord(ch) <= 126
                   else ch for ch in text)
    return text.strip(". ") or "_"


def _short_name(name, room, tag=""):
    """A file's name in `room` characters at most, `tag` put before its
    extension ('~2'): the extension is kept, the rest is cut."""
    if not tag and len(name) <= room:
        return name
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem or len(ext) > 8:
        stem, ext = name, ""
    else:
        ext = "." + ext
    stem = stem[:max(1, room - len(ext) - len(tag))].rstrip(". ") or "_"
    return stem + tag + ext


def manifest_paths(title, files):
    """The path the Next is to write each file of a download at. `files`
    holds, in the manifest's order, the parts of each file's path under the
    download's folder on this PC; `title` names the entry.

    A path is relative, '/' between its parts; the first part is the
    entry's own folder (its title through fold_name, FOLDER_NAME_MAX
    characters at most) and every other part is the PC's, through
    fold_name. Two files whose paths are the same after that - FAT takes
    'A' and 'a' for one name - are made distinct with '~2', '~3' before
    the extension, and so is a file named as a folder beside it. A path is
    123 characters at most: one that is longer has its file's name cut
    (extension kept), and when its folders alone leave no room for a name
    the file goes straight into the entry's own folder. No file is ever
    left out."""
    top = fold_name(title)[:FOLDER_NAME_MAX].rstrip(". ") or "_"
    folded = [[top] + [fold_name(part) for part in parts] for parts in files]
    folders = {"/".join(parts[:depth]).lower()
               for parts in folded for depth in range(1, len(parts))}
    taken, out = set(), []
    for parts in folded:
        room = FILE_PATH_LEN - 2 - len("/".join(parts[:-1]))
        if room < 16:
            parts = [top, parts[-1]]
            room = FILE_PATH_LEN - 2 - len(top)
        name, n = _short_name(parts[-1], room), 1
        while True:
            path = "/".join(parts[:-1] + [name])
            if path.lower() not in taken and path.lower() not in folders:
                break
            n += 1
            name = _short_name(parts[-1], room, f"~{n}")
        taken.add(path.lower())
        out.append(path)
    return out


def _crc32_of(path):
    crc = 0
    with open(path, "rb") as handle:
        while True:
            piece = handle.read(1 << 20)
            if not piece:
                return f"{crc & 0xFFFFFFFF:08X}"
            crc = zlib.crc32(piece, crc)


def build_manifest(folder, title):
    """Every file under `folder` (a download, on this PC) as the Next is to
    take it: [(the file here, its path there, its length, its CRC-32 as
    eight capital digits)], in the order of their places under the folder,
    which is the manifest's and never changes. A folder is not listed, so
    an empty one is not made on the Next. A link is neither followed nor
    listed: nothing outside the folder is read. A file of 4 GB or more has
    no length the record can hold, and is left out."""
    root = os.path.realpath(folder)
    found = []
    for where, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(where, d))]
        for name in names:
            path = os.path.join(where, name)
            if (os.path.islink(path) or not os.path.isfile(path)
                    or not _inside(root, path)):
                continue
            length = os.path.getsize(path)
            if length <= 0xFFFFFFFF:
                parts = tuple(os.path.relpath(path, root).split(os.sep))
                found.append((parts, path, length))
    found.sort(key=lambda f: ([part.lower() for part in f[0]], f[0]))
    if len(found) > 0xFFFF:
        raise DownloadError("Too many files to list")
    paths = manifest_paths(title, [f[0] for f in found])
    return [(path, there, length, _crc32_of(path))
            for (_parts, path, length), there in zip(found, paths)]


def stream_bytes(url, headers=None, timeout=DOWNLOAD_REQUEST_TIMEOUT,
                 progress=None):
    """(Content-Disposition, body) of one GET, read piece by piece:
    `progress(done, total)` is called as it comes, total 0 when the server
    gives no length. No retry: see _fetch_telling."""
    request = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(request, timeout=timeout) as answer:
        try:
            total = int(answer.headers.get("Content-Length") or 0)
        except ValueError:
            total = 0
        pieces, done = [], 0
        while True:
            piece = answer.read(65536)
            if not piece:
                break
            pieces.append(piece)
            done += len(piece)
            if progress is not None:
                progress(done, total)
        return (answer.headers.get("Content-Disposition") or "",
                b"".join(pieces))


def _fetch_telling(progress):
    """What getit_download_entry takes as `fetch`: the request read piece
    by piece, so that the download says how far it is; when that fails,
    the app's own request, which tries again as the tabs' downloads do."""
    def fetch(url, headers=None, timeout=DOWNLOAD_REQUEST_TIMEOUT):
        try:
            return stream_bytes(url, headers, timeout, progress)
        except (OSError, http.client.HTTPException):
            progress(0, 0)
            return api._http_fetch_with_cd_retry(url, headers=headers,
                                                 timeout=timeout)
    return fetch


def _own_folder(root, name, entry_id):
    """The folder a download is put in, under `root`: the name its tab
    gives it, or one made of the entry's id when that name would not stay
    under `root` ('..')."""
    folder = os.path.join(root, name) if name not in ("", ".", "..") else root
    if not _inside(root, folder):
        folder = os.path.join(
            root, re.sub(r"[^A-Za-z0-9_-]", "_", entry_id) or "download")
    os.makedirs(folder, exist_ok=True)
    return folder


def _tab_folder_name(title):
    """The folder the ZXDB and zxArt tabs put an entry in (their
    zxdb_sanitize_folder and zxart_sanitize_folder: one rule)."""
    name = (title or "").strip().lower()
    for ch in '<>:"/\\|?*':
        name = name.replace(ch, "")
    return " ".join(name.split()) or "untitled"


def fetch_download(entry, root, progress=None,
                   timeout=DOWNLOAD_REQUEST_TIMEOUT):
    """Do for an entry what the app's own download does for its source, with
    no widget: fetch its file(s) into a folder of the entry's own under
    `root` (the app's downloads folder), unpack a zip (the Next cannot),
    and return that folder. `progress(done, total)` is told how far it is:
    bytes of the file when there is one and its length is known (total 0
    when it is not), files when there are several.

    * GetIt: the entry's record for its title and its file's name, then
      getit_download_entry into <root>/<title> - what "Send using NextSync"
      and the MCP server's catalog_download do.
    * ZXDB: every file the entry lists (its tapes, snapshots, disks and
      additions), each fetched into <root>/<title in lower case> as
      _zxdb_send_to_path does. A file that fails is left out; when all
      fail, the download has.
    * zxArt: the file of every release of the production, the same way
      (_zxart_send_to_path).
    * itch.io: not here. It takes the account's key, which its source
      holds: the service asks ItchioSource.download instead.

    WHETHER an entry may be downloaded is not decided here: the service
    asks download_offered before it calls this. Raises DownloadError when
    there is nothing to fetch, else what the request raises."""
    progress = progress or (lambda done, total: None)
    source, entry_id = entry.get("source"), str(entry.get("id") or "")
    if source == "getit":
        detail = api.getit_parse_detail(api.getit_fetch(
            f"/nx/{urllib.parse.quote(entry_id)}/f/"))
        title, link = detail.get("TITL", ""), detail.get("LINK", "")
        if not (title or link):
            raise DownloadError("Nothing to download")
        folder = _own_folder(
            root, api.getit_safe_folder_name(title or link, entry_id), entry_id)
        files = [api.getit_download_entry(
            entry_id, folder, os.path.basename(link) if link else "",
            timeout=timeout, fetch=_fetch_telling(progress))]
    elif source in ("zxdb", "zxart"):
        if source == "zxdb":
            detail = _zxdb_entry(entry_id, DETAIL_REQUEST_TIMEOUT)
            wanted, get = detail.get("downloads") or [], api.zxdb_fetch_bytes
            title = detail.get("title") or entry.get("title")
        elif entry.get("picture"):
            # One of zxArt's pictures: the file as its author made it (.scr
            # and the like), the tab's "original" download. Its address
            # ends '.../filename:<name>': the name is what follows.
            original = str(entry.get("original") or "")
            name = urllib.parse.unquote(urllib.parse.urlparse(
                original).path.rsplit("/", 1)[-1]).split("filename:")[-1]
            wanted = [{"url": original, "filename": name}] if original else []
            title, get = entry.get("title"), api.zxart_fetch_bytes
        else:
            releases = (api.zxart_fetch_json(
                "/action:filter/export:zxRelease/filter:zxProdId="
                + urllib.parse.quote(entry_id)).get("responseData")
                or {}).get("zxRelease") or []
            wanted = [{"url": r.get("file"), "filename": r.get("fileName")}
                      for r in releases if isinstance(r, dict)]
            title, get = entry.get("title"), api.zxart_fetch_bytes
        wanted = api._filter_download_urls(
            [w for w in wanted if isinstance(w, dict) and w.get("url")])
        if not wanted:
            raise DownloadError("Nothing to download")
        folder = _own_folder(root, _tab_folder_name(title), entry_id)
        files, failed = [], None
        for done, item in enumerate(wanted):
            progress(done, len(wanted))
            # Only the base name: what a source says must not choose the
            # folder.
            name = os.path.basename(str(
                item.get("filename")
                or urllib.parse.urlparse(item["url"]).path
            ).replace("\\", "/"))
            if name in ("", ".", ".."):
                name = "file.bin"
            try:
                data = get(item["url"], timeout=timeout)
            except Exception as exc:    # noqa: BLE001 - the others go on
                failed = exc
                continue
            path = os.path.join(folder, name)
            with open(path, "wb") as handle:
                handle.write(data)
            files.append(path)
        if not files:
            raise failed
    else:
        raise DownloadError("Nothing to download")
    progress(1, 1)
    from zxnu_mcp import unpack_downloaded_archives     # stdlib only
    unpack_downloaded_archives(folder, files)
    return folder


# ---------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------

class _Result:
    """One Latest, Random or Search: what each source said so far."""

    def __init__(self, token, mode, query, names, now, src="", kind=0):
        self.token = token
        self.mode = mode
        self.query = query
        self.src = src             # "" = every source, else the one asked
        self.kind = kind           # SOURCE_KINDS: 0 unless zxArt or itch.io
        #                            was asked alone
        self.key = (mode, query.lower()) + ((kind,) if kind else ())
        self.created = now
        self.last_used = now
        self.state = {name: "pending" for name in names}
        self.errors = {}
        self.told = set()          # sources whose failure was handed out
        self.arrived = {}          # name -> entries not numbered yet
        self.entries = []          # numbered: the index is the place here
        self.first_ok = None       # when the first source answered
        self.sheets = {}           # (page, n, pw, ph) -> _Sheet
        self.items = {}            # entry number -> _Item
        self.pics = {}             # (entry number, k, pw, ph) -> _Sheet
        self.files = collections.OrderedDict()   # (number, k) -> file bytes
        self.files_bytes = 0
        self.downloads = {}        # entry number -> _Download
        self.patience = 0.0        # seconds it outlives its last use, when
        #                            that is more than RESULT_TTL: see
        #                            BrowseService._forget_old
        self.feedback = {}         # entry number -> _Feedback
        # The program's own update (BrowseService.update): what its one
        # entry is the update of, and how its file is had.
        self.update = None         # {'flavor', 'version', 'product', 'size'}
        self.update_fetch = None   # () -> the path of the .nex on this PC

    @property
    def complete(self):
        return "pending" not in self.state.values()


class _Picture:
    """Picture `k` of the entry numbered `index`, at one size. `url` is its
    address, or None for the entry's main picture (the fetcher finds it).
    `state` goes from 'queued' to 'fetching' to 'ok' (rgb holds it) or
    'none' (why says why not; `failed` when it should have been there)."""

    __slots__ = ("result", "entry", "index", "k", "url", "pw", "ph", "state",
                 "rgb", "why", "failed", "started")

    def __init__(self, result, entry, index, pw, ph, k=0, url=None):
        self.result, self.entry, self.index = result, entry, index
        self.k, self.url, self.pw, self.ph = k, url, pw, ph
        self.state, self.rgb, self.why, self.started = "queued", None, "", 0.0
        self.failed = False

    @property
    def settled(self):
        return self.state in ("ok", "none")

    def missing(self, why, failed=True):
        self.state, self.why, self.failed = "none", why, failed


class _Sheet:
    """The pictures of one page of a result at one size: one _Picture a
    cell, then `made` (zxnu_nextpic.make_sheet's) once all are settled.
    With `single`, one picture by itself (make_picture's), for /u/pic."""

    def __init__(self, pw, ph, pictures, now, single=False):
        self.pw, self.ph, self.pictures = pw, ph, pictures
        self.single = single
        self.made = None
        self.error = ""            # why it could not be made
        self.told = False          # its failed pictures were handed out
        self.last_used = now


class _Item:
    """The detail of one entry: 'pending' while its source is asked, then
    'ok' (detail holds it) or 'failed' (why says why)."""

    def __init__(self, entry, now):
        self.entry = entry
        self.state, self.detail, self.why = "pending", None, ""
        self.started = self.ended = now
        self.told = False          # its failure was handed out


class _Feedback:
    """The feedback of one entry (GetIt's reviews and its rating, zxArt's
    comments), asked apart from its detail: 'pending' while its source is
    asked, then 'ok' - with `items` (clean_feedback's, newest first),
    `lines` (feedback_lines'), and `score` and `votes`, GetIt's rating. A
    source that did not answer leaves them empty and says why in `why`,
    for the console: no feedback is never a failure of the entry."""

    def __init__(self, entry, now):
        self.entry = entry
        self.state, self.started = "pending", now
        self.items, self.lines = [], []
        self.score = self.votes = self.why = ""
        self.told = False          # why there is none was handed out


class _Download:
    """The download of one entry: 'preparing' while it is fetched, unpacked
    and listed, then 'ready' (`files` holds the manifest, see
    build_manifest) or 'failed' (`reason` for the Next, `why` for the
    console)."""

    def __init__(self, entry, now):
        self.entry = entry
        self.state, self.percent = "preparing", PERCENT_UNKNOWN
        self.folder, self.files, self.total = "", [], 0
        self.reason = self.why = ""
        self.started = self.ended = now
        self.told = False          # its end was handed out
        self.fetch = None          # the program's own update: its file

    def fail(self, reason, why, now):
        self.state, self.reason, self.why, self.ended = "failed", reason, why, now


class BrowseService:
    """Latest, Random and Search over the catalogues, for the bridge's /u/
    routes. `sources` maps a name of SOURCE_CODES to an object with
    latest(), random() and search(q), or to a callable taking (mode, q);
    each returns a list of dicts (see clean_entry). The default is the real
    GetIt, ZXDB and zxArt. A source may also have takes_part(mode): False
    leaves it out of a result of that mode, with no entry and no failure;
    and download(entry, root, progress), its own way to make a download.
    `itchio` is what the app holds of itch.io (see ItchioApp): given, the
    account's library is one more source (ItchioSource), for Search alone
    and while the app is connected; not given, there is no itch.io at all.
    `pictures` is a callable taking an entry, and
    for another picture than its main one the picture's address too, and
    returning the bytes of the picture file, or None when there is none;
    the default is fetch_picture. `details` is a callable taking an entry
    and returning its detail (see fetch_detail, the default). `downloads`
    is a callable taking an entry, a folder and a progress callback, which
    fetches the entry into a folder of its own under that folder and
    returns it (see fetch_download, the default); `downloads_root` is that
    folder, the app's own downloads folder when not given. `feedback`
    (9.7.86) is a callable taking an entry and returning its reviews or
    comments (see fetch_feedback, the default), or None for none.

    `update_source` (9.7.85) answers update(): is there a newer build of
    the ZX Next Remote that asks? It is a callable

        update_source(flavor, have) -> None | {"version": str, "fetch": callable}

    given the flavor ("n2n", "httpbridge" or "zxnt") and the version the
    Next runs ("1.21.0"). None: nothing newer. Else the newer version (1
    to 11 characters, digits and dots) and `fetch`, a callable with no
    argument that returns the path on this PC of
    zxnextremote-<flavor>.nex; it may block (an itch.io download) and may
    raise. WHAT is newer is the source's to say: the service trusts an
    answer that is not None. Two things are optional and read when they
    are there: a 'size' in the answer (the file's bytes, for the entry's
    line), and a method ask(flavor, have) on the source, called in its
    place, that returns (that same answer, why it is None): the reason is
    for the console, and comes back with the answer it belongs to. With no
    source there is never an update."""

    MAX_RESULTS = 8            # results held; the least recently used goes
    RESULT_TTL = 600.0         # seconds a result outlives its last use
    WIRE_RATE = 9000.0         # bytes a second a Next takes at 115200
    DOWNLOAD_PATIENCE = 3.0    # a result with a download outlives its last
    #                            use by this many times the download's
    #                            whole time on that wire: see _forget_old
    JOIN_WINDOW = 60.0         # a same question this young is not asked again
    HOLD_FIRST = 6.0           # query() waits this long for a first answer
    HOLD_AFTER = 2.0           # and this long once a source has answered
    SOURCE_TIMEOUT = 30.0      # a source this late has failed
    PICTURE_WORKERS = 4        # pictures fetched at the same time
    PICTURE_TIMEOUT = 10.0     # a picture this late is flagged as missing
    MAX_SHEETS = 12            # sheets held for one result; the least used goes
    ITEM_TIMEOUT = 20.0        # a detail this late has failed
    ITEM_RETRY = 5.0           # a failed detail is asked for again after this
    MAX_PICTURES = 12          # single pictures held for one result
    FILES_BYTES = 4 << 20      # picture files kept for one result, so that a
    #                            picture asked at another size is not fetched
    #                            again (the thumbnail, then the detail view's)
    DOWNLOAD_TIMEOUT = 600.0   # a download this long has failed
    DOWNLOAD_RETRY = 5.0       # a failed download is tried again after this
    FEEDBACK_GIVE_UP = FEEDBACK_REQUEST_TIMEOUT + 2.0   # this late: none

    def __init__(self, sources=None, clock=time.monotonic, first_token=None,
                 pictures=None, details=None, downloads=None,
                 downloads_root=None, itchio=None, update_source=None,
                 feedback=None, favorites=None):
        sources = default_sources() if sources is None else dict(sources)
        if itchio is not None and "itchio" not in sources:
            sources["itchio"] = ItchioSource(itchio)
        # The favourites (9.7.96, FavoritesApp): given, src=fav lists them,
        # every entry says whether it is one, and favourite() sets a heart.
        self._favorites = favorites
        self._favorites_source = (None if favorites is None
                                  else FavoritesSource(favorites, itchio))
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
        self._details = details
        self._downloads = downloads
        self._downloads_root = downloads_root
        self._feedback = feedback
        self._update_source = update_source
        self._updates = {}         # (flavor, version) -> its result's token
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
        """Forget the results nobody used for RESULT_TTL seconds - or, for
        a result with a download ready, for DOWNLOAD_PATIENCE times what
        the whole download takes at WIRE_RATE, when that is longer (9.7.93).

        The clock starts again at every use, and a file being sent is a
        use (_read). That left the times nothing is asked: a Next walking
        the CRC-32 of a 26 MB file off its card, a "Skip this file?" left
        unanswered, a wait before a retry - and a Next served by a bridge
        older than 9.7.92, for which a body was no use at all. Julien, with
        the 178 files of Shovel Adventure and its 26 MB manual: "we need
        probably as well to compute the time of the slide cache based on
        the average time it takes to download the total size, we can use
        9kb per second as a basis and then triple that time so we give
        room for retries". Those 27.5 MB are 51 minutes of wire: their
        result now lives two and a half hours past its last use, where a
        list nobody downloads from still goes after ten minutes."""
        for token in [t for t, r in self._results.items()
                      if now - r.last_used > max(self.RESULT_TTL, r.patience)]:
            del self._results[token]

    def _taking_part(self, mode):
        """The names of the sources a question of `mode` is put to: every
        source, less one whose takes_part(mode) says no (itch.io for Latest
        and Random, and while the app is not connected to it). Such a
        source is not in the result at all: no entry, no state, no bit."""
        names = []
        for name, source in self._sources.items():
            part = getattr(source, "takes_part", None)
            try:
                if part is None or part(mode):
                    names.append(name)
            except Exception:           # noqa: BLE001 - it cannot say: out
                pass
        return names

    def _start(self, mode, query, now, names, src="", kind=0):
        while len(self._results) >= self.MAX_RESULTS:
            oldest = min(self._results.values(), key=lambda r: r.last_used)
            del self._results[oldest.token]
        result = _Result(self._new_token(), mode, query, names, now, src,
                         kind)
        self._results[result.token] = result
        for name in names:
            threading.Thread(
                target=self._work,
                args=(result, name,
                      self._favorites_source if name == FAVORITES
                      else self._sources[name], mode, query),
                daemon=True, name=f"zxnu-browse-{name}").start()
        return result

    def _work(self, result, name, source, mode, query):
        entries, error = None, ""
        try:
            if result.kind:
                # Another of the source's lists (zxArt's By letter, its
                # Pictures; itch.io's collections, its projects): its
                # listing(kind, mode, q) answers it.
                listing = getattr(source, "listing", None)
                if listing is None:
                    raise RuntimeError("this source has one list only")
                raw = listing(result.kind, mode, query)
            elif result.src == name and hasattr(source, "alone"):
                # Asked alone, it has a list of its own to open on
                # (itch.io's purchases), which is not what it gives a
                # question put to every source.
                raw = source.alone(mode, query)
            elif hasattr(source, mode):
                fn = getattr(source, mode)
                raw = fn(query) if mode == "search" else fn()
            else:
                raw = source(mode, query)
            if name == FAVORITES:
                # Each favourite is an entry of the source it says.
                entries = [clean_entry(e["source"], e) for e in (raw or [])
                           if isinstance(e, dict)
                           and e.get("source") in SOURCE_CODES]
            else:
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
        the sources in RESULT_ORDER, then, among THESE entries only, the
        ones known to have no picture last. An index, once given out, is
        never given to another entry."""
        fresh = []
        for name in RESULT_ORDER:
            fresh.extend(result.arrived.pop(name, ()))
        # The favourites keep their own order: the newest heart first.
        result.entries.extend(result.arrived.pop(FAVORITES, ()))
        result.entries.extend(
            [e for e in fresh if e["has_picture"] is not False]
            + [e for e in fresh if e["has_picture"] is False])

    def _snapshot(self, result):
        self._number(result)
        fresh = {n: result.errors[n] for n in result.errors
                 if n not in result.told}
        result.told.update(fresh)
        return {"t": result.token, "mode": result.mode, "q": result.query,
                "src": result.src, "kind": result.kind,
                "state": "complete" if result.complete else "pending",
                "sources": dict(result.state), "errors": dict(result.errors),
                "new_errors": fresh, "entries": list(result.entries)}

    # ---- the one question ---------------------------------------------
    def query(self, mode, q="", t=None, hold=None, src="", kind=None):
        """Start a result, or read one again by its token `t`.

        `kind` (9.7.85, the route's k=) is for a NEW question put to zxArt
        alone (`src='zxart'`): 0 its productions, as ever; 1 By letter, the
        productions whose title starts with `q` - one character is enough
        there, Latest is the letter 'a' and Random a letter drawn at
        random; 2 its Pictures, Latest, Random and Search as the tab's
        Pictures view has them (see ZxartSource). With any other `src`, or
        none, it is ignored. The snapshot's 'kind' says it back, as does
        byte 15 of every page of the result. 400 for a kind that is none.

        `src` (9.7.82) puts a NEW question to one source alone: 'getit',
        'zxdb', 'zxart' or 'itchio'; '' (or 'all', 'unite') is every source
        that takes part, as before. Alone, itch.io answers Latest and
        Random too (ItchioSource), and a source that cannot be asked - the
        app not connected to itch.io - is a 502 that says so, where among
        the others it is simply absent. A result read again by its token
        keeps the sources it was started with, whatever `src` says.
        itch.io's kinds are ITCHIO_KINDS: from ITCHIO_PUBLIC on they are
        public lists, which answer with no account (9.8.0); and kind=0
        GIVEN, while no account is connected, is the first of those.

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
        src = str(src or "").strip().lower()
        if src in ("all", "unite"):
            src = ""
        try:
            said, kind = kind is not None, int(kind or 0)
        except (TypeError, ValueError):
            said, kind = True, -1
        if not 0 <= kind < len(SOURCE_KINDS.get(src, ZXART_KINDS)):
            raise BrowseError(400, "bad k (want 0, 1 or 2)"
                              if src != "itchio" else "bad k (want 0..6)")
        if src not in SOURCE_KINDS:
            kind = 0                    # zxArt's and itch.io's alone:
            #                             ignored elsewhere
        if t is None or mode:
            if mode not in MODES:
                raise BrowseError(400, f"bad mode '{mode}' (want latest, "
                                       "random or search)")
        if t is None and src == FAVORITES:
            if self._favorites_source is None:
                raise BrowseError(502, "Favorites: not kept by this "
                                       "ZX-Next-Unite")
        elif t is None and src:
            if src not in SOURCE_CODES:
                raise BrowseError(400, f"bad src '{src}' (want one of "
                                       f"{', '.join(SOURCE_ORDER)}, "
                                       f"{FAVORITES}, or none)")
            if (src == "itchio" and said and src in self._sources
                    and not self._itchio_key() and not kind):
                # No account, and the question names the list it opens on
                # (k=0, which no Next before 1.30.3 sends): itch.io's
                # newest free games for a Next instead (Julien: "if the
                # user has no api key setup the default view"). Byte 15
                # says which list it is. Without a k=, the refusal below.
                kind = ITCHIO_PUBLIC
            # A source this service does not have (itch.io, in a service
            # made without the app) reads as one that is not connected.
            ready = getattr(self._sources.get(src), "ready", None)
            try:
                able = src in self._sources and (
                    ready is None or bool(ready())
                    or (src == "itchio" and kind >= ITCHIO_PUBLIC))
            except Exception:           # noqa: BLE001 - it cannot say: no
                able = False
            if not able:
                raise BrowseError(
                    502, f"{SOURCE_LABELS.get(src, src)}: not connected in "
                         "ZX-Next-Unite")
        with self._cond:
            started = self._clock()
            self._forget_old(started)
            if t is not None:
                result = self._results.get(t) if isinstance(t, int) else None
                if result is None:
                    raise BrowseError(410, "result expired")
            else:
                # By letter takes one character: a letter is its question.
                least = 1 if kind == 1 else cfg.SEARCH_MIN_CHARS
                if mode != "search":
                    query = ""
                elif len(query) < least:
                    raise BrowseError(400, "a search needs "
                                      f"{least} character{'s' * (least > 1)} "
                                      "at least")
                elif len(query) > MAX_QUERY_CHARS:
                    raise BrowseError(400, "a search takes "
                                      f"{MAX_QUERY_CHARS} characters at most")
                names = [src] if src else self._taking_part(mode)
                # The favourites are asked afresh each time: a heart set
                # or taken away since must show. So are itch.io's public
                # lists, for an account connected since: their feeds are
                # kept (zxnu_itchio.PUBLIC_KEEP), so nothing is fetched.
                afresh = src == FAVORITES or (src == "itchio"
                                              and kind >= ITCHIO_PUBLIC)
                result = None if mode == "random" or afresh \
                    else self._joinable(
                    (mode, query.lower()) + ((kind,) if kind else ()),
                    started, names)
                if result is None:
                    result = self._start(mode, query, started, names, src,
                                         kind)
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
            snap = self._snapshot(result)
            if result.update is not None:
                # The program's own update (see update()): its one page is
                # the answer whatever `mode` and `src` say, and the `src`
                # that was asked is said back - a Next shows a list under
                # the source it asked, and refuses one that names another.
                # So is the kind of zxArt's list it asked for (byte 15).
                snap["src"] = src if src in ALONE_CODES else ""
                snap["kind"] = kind
            return snap

    def _joinable(self, key, now, names):
        """A result of the same question made less than JOIN_WINDOW ago. One
        that ended with a failed source is not joined: asking again is how a
        user retries. Nor is one that was put to other sources than `names`,
        those the question would be put to now (the app connected to
        itch.io, or left it, in between)."""
        best = None
        for result in self._results.values():
            if result.key != key or now - result.created >= self.JOIN_WINDOW:
                continue
            if "failed" in result.state.values() or list(result.state) != names:
                continue
            if best is None or result.created > best.created:
                best = result
        return best

    # ---- the program's own update -------------------------------------
    @staticmethod
    def _version_text(value):
        """Whether `value` is a version as /u/update carries one: numbers
        with a dot between them ('1.21.0', '2'), UPDATE_VERSION_MAX
        characters at the most. '1.', '.1' and '1..2' are none: read as
        numbers they would be older than everything."""
        value = str(value or "")
        return bool(len(value) <= UPDATE_VERSION_MAX
                    and re.fullmatch(r"\d+(\.\d+)*", value))

    def update(self, flavor, have):
        """Whether a newer build of the ZX Next Remote that asks can be
        had (the route /u/update): `flavor` is its .nex ('n2n',
        'httpbridge' or 'zxnt'), `have` the version it runs ('1.21.0').

        Returns {'update': False, 'why'} - nothing newer; `why` is a line
        for the console - or {'update': True, 'version', 't', 'body'}: the
        newer version, the token of a RESULT that holds one entry, the
        update, and the bytes /u/update answers ('U' 'P' 1, the token, the
        version's text).

        That result is read like any other: query() with its `t` gives its
        one page whatever the mode and the source asked, item() its detail,
        files() its manifest - ONE file, '@zxnextremote-<flavor>.nex', the
        '@' being the protocol's mark for "the program itself" - and file()
        that file. The file is had from the update source's fetch() when
        the manifest is first asked for, never here: an ask is answered at
        once.

        WHAT is newer is the update source's to say (see the class): this
        only refuses a version it could not send. Raises BrowseError(400)
        for a flavor or a version that is not one."""
        flavor = str(flavor or "").strip().lower()
        have = str(have or "").strip()
        if flavor not in UPDATE_FLAVORS:
            raise BrowseError(400, "bad f (want n2n, httpbridge or zxnt)")
        if not self._version_text(have):
            raise BrowseError(400, "bad v (want the program's own version: "
                                   "numbers with dots between them, "
                                   f"{UPDATE_VERSION_MAX} characters at the "
                                   "most, such as 1.21.0)")
        source = self._update_source
        if source is None:
            return {"update": False,
                    "why": "this service has no update source"}
        # A source may also have ask(flavor, have) -> (the answer, why not):
        # the reason comes back WITH the answer, so two Nexts asking at once
        # can never be told each other's (it was an attribute of the source
        # once, which they shared).
        ask, why = getattr(source, "ask", None), ""
        try:
            if callable(ask):
                offer, why = ask(flavor, have)
            else:
                offer = source(flavor, have)
        except Exception as exc:        # noqa: BLE001 - a failed question is
            return {"update": False,    # never read as "there is an update"
                    "why": "the update source failed "
                           f"({type(exc).__name__}: {exc})"[:240]}
        if offer is None:
            return {"update": False, "why": str(why or "up to date")}
        version = str(offer.get("version") or "") if isinstance(
            offer, dict) else ""
        fetch = offer.get("fetch") if isinstance(offer, dict) else None
        if not self._version_text(version) or not callable(fetch):
            return {"update": False,
                    "why": "the update source's answer cannot be sent "
                           f"(version {version!r:.40}: want numbers with "
                           f"dots between them, {UPDATE_VERSION_MAX} "
                           "characters at the most, and a fetch)"}
        with self._cond:
            now = self._clock()
            self._forget_old(now)
            self._updates = {k: t for k, t in self._updates.items()
                             if t in self._results}
            result = self._results.get(self._updates.get((flavor, version)))
            if result is None:
                result = self._start_update(flavor, version,
                                            offer.get("size"), now)
            result.update_fetch = fetch         # the answer just given
            result.last_used = now
            token = result.token
        return {"update": True, "version": version, "t": token,
                "body": (UPDATE_MAGIC + bytes((UPDATE_VERSION,))
                         + token.to_bytes(2, "little")
                         + version.encode("ascii"))}

    def _start_update(self, flavor, version, size, now):
        """The result of one entry that an update is. Call with the lock
        held. The entry travels as itch.io's (where the program comes
        from): a source the Next knows, with no source asked for it."""
        while len(self._results) >= self.MAX_RESULTS:
            oldest = min(self._results.values(), key=lambda r: r.last_used)
            del self._results[oldest.token]
        result = _Result(self._new_token(), "latest", "", [], now)
        result.key = ("update", flavor)         # joined by no question
        product = UPDATE_PRODUCTS[flavor]
        entry = clean_entry("itchio", {
            "id": f"zxnextremote-{flavor}-{version}",
            "title": f"{product} {version}", "author": UPDATE_AUTHOR,
            "category": "Update", "size": _size_text(size),
            "has_picture": False, "description": UPDATE_TEXT,
            "download": True})
        entry["update"] = {"flavor": flavor, "version": version,
                           "product": product, "size": size}
        result.entries = [entry]
        result.update = entry["update"]
        self._results[result.token] = result
        self._updates[(flavor, version)] = result.token
        return result

    @staticmethod
    def update_json(got):
        """What update() returned as the dict the route sends with
        &json=1."""
        if not got.get("update"):
            return {"ok": True, "update": False}
        return {"ok": True, "update": True, "version": got["version"],
                "t": got["t"]}

    # ---- whether an entry's download is offered -----------------------
    def _itchio_key(self):
        """The account's API key while the app is connected to itch.io,
        else '' (and '' for a service with no itch.io)."""
        key = getattr(self._sources.get("itchio"), "key", None)
        try:
            return str(key() or "").strip() if callable(key) else ""
        except Exception:               # noqa: BLE001 - not connected
            return ""

    def _offers(self, entries):
        """For each of `entries`, whether its download is offered now: its
        source's rule (download_offered), and for an itch.io entry what its
        search found (see itchio_download_offered) for as long as the app
        stays connected to itch.io. Asked at every request."""
        connected, out = None, []
        for entry in entries:
            if entry.get("update"):     # the program's own update: always
                out.append(True)
                continue
            if entry.get("picture") and not entry.get("original"):
                # One of zxArt's pictures with no original file to give:
                # to look at, whatever the app offers for zxArt. With the
                # flag up the Next would offer D and be told "Nothing to
                # download".
                out.append(False)
                continue
            if entry["source"] != "itchio":
                out.append(download_offered(entry["source"]))
                continue
            if connected is None:
                connected = bool(self._itchio_key())
            out.append(bool(entry.get("free"))
                       or (connected and bool(entry.get("download"))))
        return out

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
        offers = self._offers(rows)
        out = {
            "ok": True, "state": snap["state"], "t": snap["t"],
            "src": snap.get("src") or "",
            "page": int(page), "pages": pages, "total": total,
            "sources": dict(snap["sources"]),
            "entries": [{
                "i": first + k, "source": e["source"], "id": e["id"],
                "title": e["title"], "author": e["author"],
                "category": e["category"], "size": e["size"],
                "year": e["year"], "rating": e["rating"],
                "picture": e["has_picture"],
                "download": offers[k],
            } for k, e in enumerate(rows)]}
        if out["src"] in SOURCE_KINDS:
            # Which of zxArt's three lists this is, as a word (9.7.85), or
            # of itch.io's (9.7.94).
            out["kind"] = SOURCE_KINDS[out["src"]][snap.get("kind") or 0]
        return out

    def page_bytes(self, snap, page=1, n=MAX_PAGE_ENTRIES):
        """The page as the compact body: a 16-byte header, then one 96-byte
        record per entry."""
        _first, rows, pages, total = self._slice(snap, page, n)

        def bits(state):
            return sum(1 << SOURCE_CODES[name]
                       for name, s in snap["sources"].items()
                       if s == state and name in SOURCE_CODES)

        out = bytearray(LIST_MAGIC)
        out += bytes((LIST_VERSION, 0 if snap["state"] == "complete" else 1,
                      len(rows), min(int(page), 255), min(pages, 255),
                      bits("failed")))
        out += min(total, 0xFFFF).to_bytes(2, "little")
        out += int(snap["t"]).to_bytes(2, "little")
        # Byte 14 (9.7.82): the one source the result was asked of, as its
        # code + 1, or 0 for every source. A Next that asked for one reads
        # it back: a bridge older than `src=` ignores the parameter and
        # answers with every source, and sends a 0 here.
        # Byte 15 (9.7.85): which of zxArt's lists the result is (k=: 0 its
        # productions, 1 By letter, 2 Pictures), on every page of it. It
        # was always 0: a Next that asked for a kind reads it back, and
        # refuses the list of a bridge too old to know k=. Since 9.7.94 it
        # is itch.io's list too (0 the purchases, 1 the collections, 2 the
        # projects), the same way.
        alone = snap.get("src") or ""
        out += bytes((bits("pending"), RECORD_LEN,
                      ALONE_CODES.get(alone, 0),
                      (snap.get("kind") or 0) if alone in SOURCE_KINDS
                      else 0))
        for e, offered in zip(rows, self._offers(rows)):
            flags = ((FLAG_PICTURE if e["has_picture"] else 0)
                     | (FLAG_DOWNLOAD if offered else 0)
                     | (FLAG_FAVOURITE if self._is_favourite(e) else 0)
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
            picture = _Picture(result, entry, first + len(pictures), pw, ph)
            if entry["has_picture"] is False:
                picture.missing("the source lists no picture", failed=False)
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
            picture.missing(f"no picture after {self.PICTURE_TIMEOUT:g} s")
        while self._queue and len(self._fetching) < self.PICTURE_WORKERS:
            picture = self._queue.popleft()
            if self._results.get(picture.result.token) is not picture.result:
                picture.missing("the result is gone", failed=False)
                continue
            picture.state, picture.started = "fetching", now
            self._fetching.append(picture)
            threading.Thread(target=self._picture_work, args=(picture,),
                             daemon=True, name="zxnu-browse-picture").start()

    def _picture_work(self, picture):
        result, key = picture.result, (picture.index, picture.k)
        with self._cond:
            data = result.files.get(key)        # fetched for another size
        rgb, why, failed, fetched = None, "", True, None
        try:
            if data is None:
                fetch = self._pictures or fetch_picture
                data = fetched = (fetch(dict(picture.entry))
                                  if picture.url is None
                                  else fetch(dict(picture.entry), picture.url))
            if not data:
                why, failed = "the source lists no picture", False
            else:
                rgb = nextpic.thumbnail(data, picture.pw, picture.ph)
                if rgb is None:
                    why = f"not a picture ({len(data)} bytes)"
        except Exception as exc:        # noqa: BLE001 - a picture that fails
            why = f"{type(exc).__name__}: {exc}"    # is flagged, no more
        with self._cond:
            if picture.state == "fetching":     # else it was given up on
                self._fetching.remove(picture)
                if rgb is None:
                    picture.missing(why, failed)
                else:
                    picture.rgb, picture.state = rgb, "ok"
                    if fetched:
                        self._keep_file(result, key, fetched)
            self._pump()
            self._cond.notify_all()

    def _keep_file(self, result, key, data):
        """Keep a picture's file with its result, the oldest going when the
        result holds FILES_BYTES; a file a quarter of that is not kept."""
        if len(data) > self.FILES_BYTES // 4 or key in result.files:
            return
        result.files[key] = data
        result.files_bytes += len(data)
        while result.files_bytes > self.FILES_BYTES:
            _key, old = result.files.popitem(last=False)
            result.files_bytes -= len(old)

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
            if sheet.single:
                made = nextpic.make_picture(thumbs[0], sheet.pw, sheet.ph)
            else:
                made = nextpic.make_sheet(thumbs, sheet.pw, sheet.ph)
        except Exception as exc:        # noqa: BLE001 - said to who asks
            error = f"{type(exc).__name__}: {exc}"
        with self._cond:
            sheet.made, sheet.error = made, error
            if sheet.single:            # its pixels are in `made` now
                sheet.pictures[0].rgb = None
            self._cond.notify_all()

    @staticmethod
    def _untold(sheet, where):
        """One line for the app's console naming the pictures of a finished
        sheet that should have come and did not, in a list; an empty list
        when there is none or when the line was handed out before. A
        picture its source does not list is not named: nothing failed.
        Call with the lock held."""
        if sheet.told:
            return []
        sheet.told = True
        lost = [f"{'' if sheet.single else f'cell {cell} '}"
                f"({p.entry['source']} {p.entry['id']}: {p.why[:120]})"
                for cell, p in enumerate(sheet.pictures) if p.failed]
        return [f"{where}: no picture for " + ", ".join(lost)] if lost else []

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
        settled so far), 'records' [{'cell', 'flags', 'length', 'why'}],
        'new_errors' and 'body', the bytes /u/sheet answers}. Pending, the
        body is a header alone and there is no record: ask again. Complete,
        there is a record for each cell from `first` on; a cell whose entry
        has no picture, or whose picture did not come, is flagged and its
        `why` says so. `new_errors` is one line naming the pictures that
        could not be fetched, the first time a finished sheet is handed
        out; an empty list every other time.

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
            result, limit = self._held(t, hold)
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
                   "records": [], "new_errors": []}
            if sheet.made is None:
                out["body"] = nextpic.pending_bytes(
                    result.token, page, pw, ph, first, len(sheet.pictures))
                return out
            out["state"] = "complete"
            out["new_errors"] = self._untold(
                sheet, f"t={result.token} page {page}")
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

    def _held(self, t, hold):
        """The result `t`, marked as used, and the time until which a call
        may wait for its answer: HOLD_FIRST seconds, or `hold` when that is
        less (0 never waits). 410 for a `t` nobody holds. Call with the
        lock held."""
        started = self._clock()
        self._forget_old(started)
        result = self._results.get(t) if isinstance(t, int) else None
        if result is None:
            raise BrowseError(410, "result expired")
        result.last_used = started
        return result, started + (self.HOLD_FIRST if hold is None else min(
            self.HOLD_FIRST, max(0.0, float(hold))))

    # ---- one entry: its detail, and one of its pictures by itself -----
    @staticmethod
    def _index(result, i):
        try:
            i = int(i)
        except (TypeError, ValueError):
            raise BrowseError(400, "bad i (want a whole number)") from None
        if not 0 <= i < min(len(result.entries), 0x10000):
            raise BrowseError(
                400, f"bad i (the result has {len(result.entries)} entries)")
        return i

    @staticmethod
    def _detail_of(entry, raw):
        """An entry's detail with every key: what the source said (see
        fetch_detail), and the list's own value where it said nothing."""
        raw = raw if isinstance(raw, dict) else {}

        def text(key, kept=""):
            value = raw.get(key)
            value = "" if value is None else " ".join(str(value).split())
            return value or str(kept or "")

        pictures = raw.get("pictures")
        if pictures is None:
            pictures = [entry.get("picture_url")]
        facts = raw.get("facts")
        return {"title": text("title", entry["title"]),
                "author": text("author", entry["author"]),
                "category": text("category", entry["category"]),
                "size": text("size", entry["size"]),
                "date": text("date", entry["year"]),
                "version": text("version"),
                "description": plain_text(raw.get("description")),
                "pictures": [str(u) for u in pictures if u][:255],
                # What the source knows beyond the fields above, for the
                # property lines: the facts it gave, the unknown left out.
                "facts": {str(k): " ".join(str(v).split())
                          for k, v in (facts.items() if isinstance(
                              facts, dict) else ())
                          if v not in (None, "") and str(v).strip()}}

    def _item_for(self, result, i):
        """The detail of entry `i` of `result`, its source asked when it
        was not yet, or when it failed ITEM_RETRY seconds ago or more. One
        that has not answered after ITEM_TIMEOUT seconds has failed. Call
        with the lock held."""
        now = time.monotonic()
        item = result.items.get(i)
        if (item is not None and item.state == "pending"
                and now - item.started >= self.ITEM_TIMEOUT):
            item.state, item.ended = "failed", now
            item.why = f"no answer after {self.ITEM_TIMEOUT:g} s"
        if item is None or (item.state == "failed"
                            and now - item.ended >= self.ITEM_RETRY):
            item = result.items[i] = _Item(result.entries[i], now)
            threading.Thread(target=self._item_work, args=(item,),
                             daemon=True, name="zxnu-browse-item").start()
        return item

    def _item_work(self, item):
        detail, why = None, ""
        try:
            update = item.entry.get("update")
            if update:
                # The program's own update: nothing is asked of a source,
                # the service wrote the entry itself.
                raw = {"description": UPDATE_TEXT, "pictures": [],
                       "version": update.get("version")}
            else:
                raw = (self._details or fetch_detail)(dict(item.entry))
            detail = self._detail_of(item.entry, raw)
        except Exception as exc:        # noqa: BLE001 - a failed question is
            why = f"{type(exc).__name__}: {exc}"     # never read as an answer
        with self._cond:
            if item.state == "pending":         # else it was given up on
                item.detail, item.why = detail, why
                item.state = "failed" if detail is None else "ok"
                item.ended = time.monotonic()
            self._cond.notify_all()

    @staticmethod
    def _item_failed(result, i, item):
        """The refusal for a detail its source did not give: a 502 that
        names the source, with a line for the console the first time."""
        entry = item.entry
        log = "" if item.told else (
            f"t={result.token} entry {i}: {entry['source']} {entry['id']} "
            f"gave no detail ({item.why[:200]})")
        item.told = True
        return BrowseError(
            502, f"{SOURCE_LABELS[entry['source']]} did not answer for this "
                 f"entry ({item.why[:120]})", log)

    def _feedback_for(self, result, i):
        """The feedback of entry `i` of `result` (GetIt's reviews with its
        rating, zxArt's comments), asked ONCE for the entry while the
        result lives, by itself, in the background: one request, one
        attempt (see fetch_feedback). An entry whose source has none to
        ask (feedback_asked) is settled at once, with none. Feedback that
        has not come FEEDBACK_GIVE_UP seconds later is no feedback, and an
        answer that comes after that is not looked at: what was said of an
        entry stays said. It is asked apart from the entry's detail and
        never fails it. Asked for the property lines (their rating line,
        and the flag that says there is feedback) and for the feedback
        itself: a caller that asks for neither never starts it. Call with
        the lock held."""
        now = time.monotonic()
        job = result.feedback.get(i)
        if job is None:
            job = result.feedback[i] = _Feedback(result.entries[i], now)
            if feedback_asked(job.entry):
                threading.Thread(target=self._feedback_work, args=(job,),
                                 daemon=True,
                                 name="zxnu-browse-feedback").start()
            else:
                job.state = "ok"
        elif (job.state == "pending"
                and now - job.started >= self.FEEDBACK_GIVE_UP):
            job.state = "ok"
            job.why = f"no answer after {self.FEEDBACK_GIVE_UP:g} s"
        return job

    def _feedback_work(self, job):
        found, why = None, ""
        try:
            found = (self._feedback or fetch_feedback)(dict(job.entry))
        except Exception as exc:        # noqa: BLE001 - no feedback, and why
            why = f"{type(exc).__name__}: {exc}"
        found = clean_feedback(found)
        lines = feedback_lines(found["items"])
        with self._cond:
            if job.state == "pending":          # else it was given up on
                job.items, job.lines = found["items"], lines
                job.score, job.votes = found["score"], found["votes"]
                job.why, job.state = why, "ok"
            self._cond.notify_all()

    def item(self, t, i, hold=None, props=False, web=False):
        """What the detail view shows of entry `i` of the result `t` (its
        number in the result, from 0): the list's line, and what its source
        says more when asked for that entry alone (see fetch_detail).

        With `props` (the route's p=1, 9.7.85) the answer also carries the
        entry's property lines: 'props' [{'label', 'value', 'ink'}] (see
        entry_props) and, in the body, the lines the Next prints (see
        prop_lines) after the description, counted in two bytes of the
        header. Without it the answer is what it always was, to the byte.

        With `web` as well (the route's x=1, 9.7.91) up to three lines
        more follow the property lines: the entry's source and the address
        of its page on the web (see web_lines, with_web_lines), 'web' in
        the answer. Only a Next that asks gets them: one before 1.26.1
        refuses an answer with more than eight property lines.

        With `props` the entry's feedback is asked too (9.7.86: see
        _feedback_for), at the same time as its detail: GetIt's gives the
        rating line, and 'feedback' is how many reviews or comments the
        entry has - bit 4 of the body's flags (FLAG_FEEDBACK) says there
        is at least one, and feedback() gives them. Feedback that does
        not come leaves the count 0 and the entry is served all the same.

        Returns {'t', 'i', 'state' ('complete' or 'pending'), 'source',
        'id', 'title', 'author', 'category', 'size', 'date', 'version',
        'rating', 'picture', 'pictures' (how many picture() can give),
        'download', 'description' (the source's text, tags dropped),
        'lines' (it, folded and wrapped for the Next: MAX_LINES lines of 44
        characters at most), 'cut' (whether there was more) and 'body', the
        bytes /u/item answers}. Pending, the body is a header alone: ask
        again.

        The source is asked by the first call, in the background, and its
        answer is kept while the result lives. The call waits for it
        HOLD_FIRST seconds at most; `hold` lowers that, 0 never waits.
        Raises BrowseError: 400 (an `i` the result does not have), 410, and
        502 when the source did not answer (it is asked again by a call
        made ITEM_RETRY seconds later or more)."""
        with self._cond:
            result, limit = self._held(t, hold)
            i = self._index(result, i)
            while True:
                item = self._item_for(result, i)
                # The feedback is asked, and waited for, only by a caller
                # that asked for the property lines; a detail that failed
                # does not wait for it.
                said = self._feedback_for(result, i) if props else None
                now = self._clock()
                due = item.state == "pending" or (
                    item.state == "ok" and said is not None
                    and said.state == "pending")
                if not due or now >= limit:
                    break
                self._cond.wait(max(0.01, min(0.5, limit - now)))
            result.last_used = self._clock()
            if item.state == "failed":
                raise self._item_failed(result, i, item)
            entry = item.entry
            done = item.state == "ok" and not (
                said is not None and said.state == "pending")
            detail = item.detail if item.state == "ok" else self._detail_of(
                entry, {"pictures": []})
            if said is not None and said.state == "ok" and said.score:
                # GetIt's rating, which comes with its reviews.
                detail = dict(detail, facts=dict(
                    detail["facts"], score=said.score, votes=said.votes))
            lines, cut = wrap_text(detail["description"])
            out = {"t": result.token, "i": i,
                   "state": "complete" if done else "pending",
                   "source": entry["source"], "id": entry["id"],
                   "title": detail["title"], "author": detail["author"],
                   "category": detail["category"], "size": detail["size"],
                   "date": detail["date"], "version": detail["version"],
                   "rating": entry["rating"],
                   "picture": (bool(detail["pictures"]) if done
                               else bool(entry["has_picture"])),
                   "pictures": len(detail["pictures"]),
                   "download": self._offers([entry])[0],
                   "favourite": self._is_favourite(entry),
                   "description": detail["description"],
                   "lines": lines, "cut": cut}
            if props:
                # The size of the program's own update is known once its
                # file is on this PC (or when its source said it).
                job = result.downloads.get(i)
                size = entry.get("update", {}).get("size") or (
                    job.total if job is not None and job.state == "ready"
                    else 0)
                found = entry_props(entry, detail, _size_text(size)) if done else []
                out["props"] = [{k: p[k] for k in ("label", "value", "ink")}
                                for p in found]
                out["_prop_lines"] = prop_lines(found)[:MAX_PROPS]
                if web and done:
                    out["web"] = entry_web(entry)
                    out["_prop_lines"] = with_web_lines(
                        out["_prop_lines"], web_lines(entry))
                # How many reviews or comments the entry has: the flag.
                out["feedback"] = len(said.items) if done else 0
            out["body"] = self._item_bytes(out)
            out.pop("_prop_lines", None)
            return out

    @staticmethod
    def _item_bytes(out):
        """The compact body: a 16-byte header, then, unless it is pending,
        128 bytes of fields and a 45-byte record for each line - and, when
        the property lines were asked for (p=1), a 23-byte record for each
        of them after the last description line. Header bytes 14 and 15
        say how many and how long (23); both are 0 when they were not
        asked for, as they always were, and when there is none. Asked
        with them, bit 4 of the flags says the entry has feedback."""
        pending = out["state"] != "complete"
        flags = ((FLAG_PICTURE if out["picture"] else 0)
                 | (FLAG_DOWNLOAD if out["download"] else 0)
                 | (FLAG_FAVOURITE if out.get("favourite") else 0)
                 | (FLAG_CUT if out["cut"] else 0)
                 | (FLAG_FEEDBACK if out.get("feedback") else 0))
        props = [] if pending else list(out.get("_prop_lines") or ())
        body = bytearray(ITEM_MAGIC)
        body += bytes((ITEM_VERSION, 1 if pending else 0, flags,
                       SOURCE_CODES[out["source"]],
                       NO_RATING if out["rating"] is None else out["rating"],
                       out["pictures"], len(out["lines"]), LINE_LEN))
        body += out["t"].to_bytes(2, "little") + out["i"].to_bytes(2, "little")
        body += bytes((len(props), PROP_LEN if props else 0))
        if pending:
            return bytes(body)
        body += _field(out["title"], TITLE_LEN)
        body += _field(out["author"], AUTHOR_LEN)
        body += _field(out["category"], ITEM_CATEGORY_LEN)
        body += _field(out["size"], SIZE_LEN)
        body += _field(out["date"], ITEM_DATE_LEN)
        body += _field(out["version"], ITEM_VERSION_LEN)
        for line in out["lines"]:       # folded already: not to fold twice
            raw = line.encode("latin-1", "replace")
            body += raw + bytes(LINE_LEN - len(raw))
        for line in props:
            body += prop_bytes(line)
        return bytes(body)

    @staticmethod
    def item_json(got):
        """What item() returned as the dict the route sends with &json=1."""
        out = {"ok": True}
        out.update((k, v) for k, v in got.items() if k != "body")
        out["bytes"] = len(got["body"])
        return out

    # ---- one entry's feedback: its reviews or its comments ------------
    def feedback(self, t, i, first=0, n=FEEDBACK_PAGE_LINES, hold=None):
        """The feedback of entry `i` of the result `t` - GetIt's reviews,
        zxArt's comments, the newest first - as lines ready to print (see
        feedback_lines): the lines from number `first` on, `n` at the most
        (1 to FEEDBACK_PAGE_LINES).

        Returns {'t', 'i', 'state' ('complete' or 'pending'), 'count' (the
        reviews or comments in all), 'total' (the lines in all), 'from',
        'lines' [(ink, text)] of this answer, 'feedback' [{'author',
        'date', 'score', 'stars', 'text'}] (all of it, the sources' own
        text), 'news' and 'body', the bytes /u/feedback answers}. Pending,
        the source is still being asked: no line, ask again. An entry with
        no feedback - its source has none, was not asked, or did not
        answer - is complete with a total of 0, and `first` past the last
        line is complete with no line: neither is an error. `news` is a
        line for the console the first time a source that did not answer
        is handed out.

        The source is asked once for the entry (see _feedback_for), by
        item() with its property lines or by the first call here, and its
        answer is kept while the result lives. The call waits HOLD_FIRST
        seconds at most; `hold` lowers that, 0 never waits. Raises
        BrowseError: 400 (an `i` the result does not have, a bad `first`
        or `n`), 410."""
        try:
            first, n = int(first), int(n)
        except (TypeError, ValueError):
            raise BrowseError(400, "a feedback's numbers must be whole") from None
        if not 0 <= first <= 0xFFFF:
            raise BrowseError(400, "bad from (want 0..65535)")
        if not 1 <= n <= FEEDBACK_PAGE_LINES:
            raise BrowseError(400, f"bad n (want 1..{FEEDBACK_PAGE_LINES})")
        with self._cond:
            result, limit = self._held(t, hold)
            i = self._index(result, i)
            while True:
                job = self._feedback_for(result, i)
                now = self._clock()
                if job.state != "pending" or now >= limit:
                    break
                self._cond.wait(max(0.01, min(0.5, limit - now)))
            result.last_used = self._clock()
            done = job.state == "ok"
            out = {"t": result.token, "i": i,
                   "state": "complete" if done else "pending",
                   "count": len(job.items) if done else 0,
                   "total": len(job.lines) if done else 0, "from": first,
                   "lines": job.lines[first:first + n] if done else [],
                   "feedback": [dict(one) for one in job.items] if done else [],
                   "news": []}
            if done and job.why and not job.told:
                job.told = True
                entry = job.entry
                out["news"] = [
                    f"t={result.token} entry {i}: {entry['source']} "
                    f"{entry['id']} gave no feedback ({job.why[:200]})"]
            out["body"] = self._feedback_bytes(out)
            return out

    @staticmethod
    def _feedback_bytes(out):
        """The compact body: a 16-byte header, then a 46-byte record for
        each line of this answer. Pending, the header alone."""
        body = bytearray(FEEDBACK_MAGIC)
        body += bytes((FEEDBACK_VERSION, 0 if out["state"] == "complete" else 1,
                       len(out["lines"]), FEEDBACK_LINE_LEN))
        body += out["total"].to_bytes(2, "little")
        body += out["from"].to_bytes(2, "little")
        body += out["t"].to_bytes(2, "little") + out["i"].to_bytes(2, "little")
        body += bytes((min(out["count"], 255), 0))
        for line in out["lines"]:
            body += feedback_bytes(line)
        return bytes(body)

    @staticmethod
    def feedback_json(got):
        """What feedback() returned as the dict the route sends with
        &json=1: the reviews or comments whole, in the same order, and not
        the lines. `state` says whether they are all there yet."""
        return {"ok": True, "t": got["t"], "i": got["i"],
                "state": got["state"], "count": got["count"],
                "feedback": got["feedback"]}

    def feedback_text(self, t, i, hold=None):
        """Every line of the feedback of entry `i` (see feedback()) as one
        text, a line a row, read FEEDBACK_PAGE_LINES at a time as a Next
        reads them: for a reader that is no Next (the MCP server's
        nextsync_browser_feedback). '' while it is pending, and for none."""
        lines, total = [], 1
        while len(lines) < total:
            got = self.feedback(t, i, len(lines), hold=hold)
            total = got["total"]
            if not got["lines"]:
                break
            lines += got["lines"]
        return "\n".join(text for _ink, text in lines)

    def _pic_for(self, result, i, k, pw, ph, item):
        """Picture `k` of entry `i` at that size, started when it was not
        yet. Call with the lock held, the entry's detail known."""
        now = self._clock()
        key = (i, k, pw, ph)
        job = result.pics.get(key)
        if job is not None:
            job.last_used = now
            return job
        picture = _Picture(result, item.entry, i, pw, ph, k,
                           item.detail["pictures"][k])
        self._queue.append(picture)
        job = result.pics[key] = _Sheet(pw, ph, [picture], now, single=True)
        while len(result.pics) > self.MAX_PICTURES:
            del result.pics[min(
                (old for old in result.pics if old != key),
                key=lambda old: result.pics[old].last_used)]
        self._pump()
        threading.Thread(target=self._sheet_work, args=(job,), daemon=True,
                         name="zxnu-browse-pic").start()
        return job

    def picture(self, t, i, k=0, pw=PIC_PW, ph=PIC_PH, hold=None):
        """Picture `k` of entry `i` of the result `t`, scaled to fit `pw`
        by `ph` (up to 256 by 192), with a palette of its own. `k` counts
        from 0 and stays under the 'pictures' item() gives; picture 0 is
        the one a sheet's thumbnail is made from.

        Returns {'t', 'i', 'k', 'state' ('complete' or 'pending'), 'pw',
        'ph', 'flags', 'length', 'why', 'new_errors' and 'body', the bytes
        /u/pic answers: a sheet of one cell}. Pending, the body is a header
        alone: ask again. A picture that did not come is a record flagged
        as a sheet's is, and `new_errors` names it once.

        The entry's detail is needed first (it lists the pictures), and is
        asked for as item() asks; then the picture is fetched, unless a
        sheet or another size already fetched its file. The answer is kept
        with the result (MAX_PICTURES of them). The call waits HOLD_FIRST
        seconds at most; `hold` lowers that, 0 never waits. Raises
        BrowseError: 400 (an `i` or a `k` that is not there), 410, 502."""
        try:
            k, pw, ph = int(k), int(pw), int(ph)
        except (TypeError, ValueError):
            raise BrowseError(400, "a picture's numbers must be whole") from None
        if not 0 <= k <= 255:
            raise BrowseError(400, "bad k (want 0..255)")
        if not nextpic.MIN_W <= pw <= nextpic.PIC_MAX_W:
            raise BrowseError(
                400, f"bad pw (want {nextpic.MIN_W}..{nextpic.PIC_MAX_W})")
        if not nextpic.MIN_H <= ph <= nextpic.PIC_MAX_H:
            raise BrowseError(
                400, f"bad ph (want {nextpic.MIN_H}..{nextpic.PIC_MAX_H})")
        with self._cond:
            result, limit = self._held(t, hold)
            i = self._index(result, i)
            while True:
                item, job = self._item_for(result, i), None
                if item.state == "failed":
                    break
                if item.state == "ok":
                    count = len(item.detail["pictures"])
                    if k >= count:
                        raise BrowseError(400, "bad k (the entry has "
                                          f"{count} picture(s))")
                    job = self._pic_for(result, i, k, pw, ph, item)
                    if job.made is not None or job.error:
                        break
                now = self._clock()
                if now >= limit:
                    break
                self._cond.wait(max(0.01, min(0.5, limit - now)))
            result.last_used = self._clock()
            if item.state == "failed":
                raise self._item_failed(result, i, item)
            if job is not None and job.error:
                raise RuntimeError("the picture could not be made: "
                                   + job.error)
            out = {"t": result.token, "i": i, "k": k, "state": "pending",
                   "pw": pw, "ph": ph, "flags": 0, "length": 0, "why": "",
                   "new_errors": []}
            if job is None or job.made is None:
                out["body"] = nextpic.picture_pending_bytes(
                    result.token, pw, ph)
                return out
            flags, pixels = job.made["cells"][0]
            out.update(state="complete", flags=flags, length=len(pixels),
                       why=job.pictures[0].why,
                       new_errors=self._untold(
                           job, f"t={result.token} entry {i} picture {k}"))
            out["body"] = nextpic.picture_bytes(job.made, result.token)
            return out

    @staticmethod
    def picture_json(got):
        """What picture() returned as the dict the route sends with
        &json=1: the same facts, without the palette and the pixels."""
        return {"ok": True, "state": got["state"], "t": got["t"],
                "i": got["i"], "k": got["k"], "pw": got["pw"],
                "ph": got["ph"], "flags": got["flags"],
                "length": got["length"], "bytes": len(got["body"]),
                "picture": (got["state"] == "complete"
                            and not got["flags"] & nextpic.FLAG_NO_PICTURE),
                "coded": bool(got["flags"] & nextpic.FLAG_CODED),
                "why": got["why"]}

    # ---- the favourites (9.7.96) ---------------------------------------
    def _is_favourite(self, entry):
        """Whether `entry` has the user's heart. False with no favourites
        (a service made without the app), for the program's own update, and
        whenever the app cannot say."""
        if self._favorites is None or entry.get("update"):
            return False
        try:
            return bool(self._favorites.has(entry["source"],
                                            self._heart_id(entry)))
        except Exception:               # noqa: BLE001 - it cannot say: no
            return False

    def _heart_id(self, entry):
        """The id `entry`'s heart is kept under. Its own, but for an itch.io
        game: one known by its page alone (a public list's, with no account)
        and by its number once an account is connected is one game, so a
        heart there is already on its page is the one."""
        page = (itch.public_id(entry.get("url"))
                if entry["source"] == "itchio" else "")
        if page:
            for r in self._favorites.records():
                if (str(r.get("_fav_source") or r.get("source") or "")
                        == "itchio"
                        and itch.public_id(r.get("url")) == page):
                    return str(r.get("id") or "") or entry["id"]
        return entry["id"]

    def favourite(self, t, i, on=None):
        """Give entry `i` of result `t` its heart (`on` true), take it away
        (false), or turn it over (None): the route /u/fav. Returns {'t',
        'i', 'favourite' (what it is now), 'body'}: the bytes 'U' 'F' 1 and
        0 or 1. Raises BrowseError: 410 for a result that is gone, 400 for
        an entry it does not have, 501 when this service keeps no
        favourites, 400 for the program's own update, which is no entry of
        a catalogue."""
        if self._favorites is None:
            raise BrowseError(501, "this ZX-Next-Unite keeps no favourites")
        with self._cond:
            now = self._clock()
            self._forget_old(now)
            result = self._results.get(t) if isinstance(t, int) else None
            if result is None:
                raise BrowseError(410, "result expired")
            result.last_used = now
            self._number(result)
            if not isinstance(i, int) or not 0 <= i < len(result.entries):
                raise BrowseError(400, "no such entry in this result")
            entry = dict(result.entries[i])
        if entry.get("update"):
            raise BrowseError(400, "the program's own update is no favourite")
        if on is None:
            on = not self._is_favourite(entry)
        try:
            record = favourite_record(entry)
            record["id"] = self._heart_id(entry)
            state = bool(self._favorites.set(record, on))
        except Exception as exc:        # noqa: BLE001
            raise BrowseError(502, "the favourite could not be kept: "
                              f"{type(exc).__name__}: {exc}") from exc
        return {"t": t, "i": i, "favourite": state,
                "body": FAVOURITE_MAGIC + bytes((FAVOURITE_VERSION,
                                                 1 if state else 0))}

    # ---- a download: its manifest, and its files one by one -----------
    def _offered(self, entry):
        """Refuse (403) an entry whose download the app's own tab does not
        offer (see _offers). Asked at every call, of the manifest and of
        each file, so that nothing a caller sends gets round it."""
        if not self._offers([entry])[0]:
            raise BrowseError(403, "no download is offered for this entry "
                              f"({SOURCE_LABELS[entry['source']]})")

    def _download_for(self, result, i):
        """The download of entry `i` of `result`, started when it was not
        yet, or when it failed DOWNLOAD_RETRY seconds ago or more. Call
        with the lock held, the entry's download known to be offered."""
        now = time.monotonic()
        job = result.downloads.get(i)
        if (job is not None and job.state == "preparing"
                and now - job.started >= self.DOWNLOAD_TIMEOUT):
            job.fail("The download took too long",
                     f"not done after {self.DOWNLOAD_TIMEOUT:g} s", now)
        if job is None or (job.state == "failed"
                           and now - job.ended >= self.DOWNLOAD_RETRY):
            job = result.downloads[i] = _Download(result.entries[i], now)
            if result.update is not None:
                job.fetch = result.update_fetch
            threading.Thread(target=self._download_work, args=(job, result),
                             daemon=True, name="zxnu-browse-download").start()
        return job

    def _download_work(self, job, result):
        root = self._downloads_root or default_downloads_root()

        def progress(done, total):
            job.percent = (max(0, min(100, done * 100 // total))
                           if total and total > 0 else PERCENT_UNKNOWN)

        folder, files, reason, why = "", [], "", ""
        try:
            if job.entry.get("update"):
                folder, files = self._update_files(job)
            else:
                os.makedirs(root, exist_ok=True)
                # The fetcher this service was given; else the source's
                # own way (itch.io's, which holds the account's key); else
                # the module's.
                fetch = self._downloads or getattr(
                    self._sources.get(job.entry["source"]), "download",
                    None) or fetch_download
                folder = fetch(dict(job.entry), root, progress)
                # The manifest lists a folder whole: it must be the
                # entry's own, never the downloads folder itself or one
                # outside it.
                if not folder or not os.path.isdir(folder) or not _inside(
                        root, folder):
                    raise RuntimeError("the download is not a folder of "
                                       f"its own under {root}")
                files = build_manifest(
                    folder, job.entry["title"] or job.entry["id"])
            if not files:
                raise DownloadError("Nothing to download")
        except DownloadError as exc:
            reason = why = str(exc)
        except Exception as exc:        # noqa: BLE001 - said to the Next
            reason = ("The source did not answer" if isinstance(exc, (
                urllib.error.URLError, TimeoutError, ConnectionError,
                http.client.HTTPException)) else "The download failed")
            why = f"{type(exc).__name__}: {exc}"
        with self._cond:
            if job.state == "preparing":        # else it was given up on
                now = time.monotonic()
                if reason:
                    job.fail(reason, why, now)
                else:
                    job.folder, job.files = folder, files
                    job.total = sum(f[2] for f in files)
                    job.state, job.percent, job.ended = "ready", 100, now
                    result.patience = max(
                        result.patience, self.DOWNLOAD_PATIENCE
                        * job.total / self.WIRE_RATE)
            self._cond.notify_all()

    @staticmethod
    def _update_files(job):
        """The manifest of the program's own update: ONE file, the .nex its
        source's fetch() gives (it may download it first, and may raise),
        under the path '@zxnextremote-<flavor>.nex'. The '@' is the
        protocol's mark for "the program itself": the Next writes the file
        beside the one it was started from and swaps it in once its CRC-32
        is right. Returns (the file's folder, the manifest); file() then
        serves that one file and nothing else of the folder."""
        flavor = job.entry["update"]["flavor"]
        if job.fetch is None:
            raise DownloadError("The update is no longer offered")
        path = job.fetch()
        if not path or not os.path.isfile(path):
            raise DownloadError("The update's file is not on the PC")
        path = os.path.abspath(path)
        length = os.path.getsize(path)
        if not 0 < length <= 0xFFFFFFFF:
            raise DownloadError("The update's file cannot be sent")
        return os.path.dirname(path), [
            (path, f"@zxnextremote-{flavor}.nex", length, _crc32_of(path))]

    def files(self, t, i, first=0, n=MAX_PAGE_ENTRIES, hold=None):
        """The files a download of entry `i` of the result `t` is made of.
        The first call starts the download on this PC, in the background
        (see fetch_download), into the app's downloads folder.

        Returns {'t', 'i', 'state' ('preparing', 'ready' or 'failed'),
        'percent' (how far it is, 0 to 100, or 255 when that is not
        known), 'files' and 'bytes' (of the whole manifest), 'from',
        'reason' (a failure, as a line for the Next), 'records' [{'f',
        'path', 'length', 'crc'}], 'news' and 'body', the bytes /u/files
        answers}. Ready, the records are the files from `first` on, `n` at
        the most; `f` is a file's number, for file(); `path` is where the
        Next writes it (see manifest_paths). `news` is a line for the
        console the first time the download's end is handed out.

        The manifest is kept while the result lives. A download that
        failed is tried again by a call made DOWNLOAD_RETRY seconds later
        or more. The call waits HOLD_FIRST seconds at most; `hold` lowers
        that, 0 never waits. Raises BrowseError: 400, 403 (the app does
        not offer this entry's download), 410."""
        try:
            first, n = int(first), int(n)
        except (TypeError, ValueError):
            raise BrowseError(400, "a manifest's numbers must be whole") from None
        if not 0 <= first <= 0xFFFF:
            raise BrowseError(400, "bad from (want 0..65535)")
        if not 1 <= n <= MAX_PAGE_ENTRIES:
            raise BrowseError(400, f"bad n (want 1..{MAX_PAGE_ENTRIES})")
        with self._cond:
            result, limit = self._held(t, hold)
            i = self._index(result, i)
            entry = result.entries[i]
            self._offered(entry)
            while True:
                job = self._download_for(result, i)
                now = self._clock()
                if job.state != "preparing" or now >= limit:
                    break
                self._cond.wait(max(0.01, min(0.5, limit - now)))
            result.last_used = self._clock()
            out = {"t": result.token, "i": i, "state": job.state,
                   "percent": job.percent, "files": len(job.files),
                   "bytes": job.total, "from": first, "reason": job.reason,
                   "records": [], "news": []}
            if job.state == "ready":
                out["records"] = [
                    {"f": f, "path": there, "length": length, "crc": crc}
                    for f, (_here, there, length, crc)
                    in enumerate(job.files) if first <= f < first + n]
            if job.state != "preparing" and not job.told:
                job.told = True
                who = f"{entry['source']} {entry['id']}"
                out["news"] = [
                    f"t={result.token} entry {i}: {who} downloaded to "
                    f"{job.folder} ({len(job.files)} file(s), {job.total:,} "
                    "bytes)" if job.state == "ready" else
                    f"t={result.token} entry {i}: the download of {who} "
                    f"failed ({job.why[:200]})"]
            out["body"] = self._files_bytes(out)
            return out

    @staticmethod
    def _files_bytes(out):
        """The compact body: a 16-byte header, then the reason (64 bytes)
        of a failure, or a 136-byte record for each file."""
        state = {"ready": STATE_READY, "preparing": STATE_PREPARING,
                 "failed": STATE_FAILED}[out["state"]]
        body = bytearray(FILES_MAGIC)
        body += bytes((FILES_VERSION, state, out["percent"],
                       len(out["records"]), FILE_RECORD_LEN, 0))
        body += min(out["files"], 0xFFFF).to_bytes(2, "little")
        body += out["t"].to_bytes(2, "little")
        body += min(out["bytes"], 0xFFFFFFFF).to_bytes(4, "little")
        if state == STATE_FAILED:
            body += _field(out["reason"], REASON_LEN)
        for record in out["records"]:
            path = record["path"].encode("ascii")
            body += record["length"].to_bytes(4, "little")
            body += record["crc"].encode("ascii")
            body += path + bytes(FILE_PATH_LEN - len(path))
        return bytes(body)

    @staticmethod
    def files_json(got):
        """What files() returned as the dict the route sends with &json=1."""
        out = {"ok": True}
        out.update((k, v) for k, v in got.items() if k not in ("body", "news"))
        return out

    def file(self, t, i, f, s=None):
        """The bytes of file `f` of the manifest of entry `i` (see files()),
        whole, or with `s` its slice `s`: the SLICE_LEN bytes from
        s * SLICE_LEN, fewer in the last one.

        Returns {'t', 'i', 'f', 's', 'path', 'crc', 'length' (of what is
        given), 'of' (the whole file's), 'last' (the whole file, or its
        last slice) and 'chunks', an iterator of the bytes, read from the
        disk as it is consumed}. The result counts as used for as long as
        that iterator is being consumed, however long the body takes.

        No path comes in: the file is the one the manifest holds under that
        number, and it is opened only if, every link followed, it is still
        inside the download's folder and still the length that was listed.
        Raises BrowseError: 400 (an `f` or a slice that is not there), 403
        (see files()), 409 (no manifest is ready for this entry: ask
        files() first), 410, 502 (the file is not what was listed)."""
        try:
            f, s = int(f), None if s is None else int(s)
        except (TypeError, ValueError):
            raise BrowseError(400, "a file's numbers must be whole") from None
        if not 0 <= f <= 0xFFFF:
            raise BrowseError(400, "bad f (want 0..65535)")
        if s is not None and not 0 <= s <= 0xFFFF:
            raise BrowseError(400, "bad s (want 0..65535)")
        with self._cond:
            result, _limit = self._held(t, 0)
            i = self._index(result, i)
            self._offered(result.entries[i])
            job = result.downloads.get(i)
            if job is None or job.state != "ready":
                raise BrowseError(409, "the manifest is not ready: ask "
                                  "/u/files for this entry first")
            if f >= len(job.files):
                raise BrowseError(
                    400, f"bad f (the manifest has {len(job.files)} file(s))")
            here, there, length, crc = job.files[f]
            folder, token = job.folder, result.token
        slices = max(1, -(-length // SLICE_LEN))
        if s is not None and s >= slices:
            raise BrowseError(400, f"bad s (file {f} has {slices} slice(s))")

        def gone(what):
            text = f"file {f} of this download {what}"
            return BrowseError(502, text, f"t={token} entry {i}: {text} "
                                          f"({here})")

        if not _inside(folder, here) or not os.path.isfile(here):
            raise gone("is no longer in its folder")
        try:
            handle = open(here, "rb")
        except OSError as exc:
            raise gone(f"cannot be read ({exc.strerror or exc})") from None
        if os.fstat(handle.fileno()).st_size != length:
            handle.close()
            raise gone("has changed since it was listed")
        start = 0 if s is None else s * SLICE_LEN
        size = length if s is None else min(SLICE_LEN, length - start)
        return {"t": token, "i": i, "f": f, "s": s, "path": there,
                "crc": crc, "length": size, "of": length,
                "last": s is None or s == slices - 1,
                "chunks": self._read(result, handle, start, size)}

    def _read(self, result, handle, start, size):
        """The bytes, a piece at a time as they are consumed - and THE
        RESULT IS IN USE WHILE THEY GO OUT (9.7.92): marked after each
        piece, and when the last has gone. Until then a result was marked
        only when a request for it began, so a file that took longer than
        RESULT_TTL to reach the Next (ten minutes: 5.4 MB at the 9 KB a
        second of a Next's wire) left its result forgotten by the time the
        next file was asked, and the rest of the download answered 410.
        (Since 9.7.93 such a result also lives longer past its last use:
        _forget_old.)
        A plain store: nothing reads it but _forget_old, under the lock."""
        try:
            handle.seek(start)
            while size > 0:
                piece = handle.read(min(65536, size))
                if not piece:
                    break
                size -= len(piece)
                yield piece
                result.last_used = self._clock()
        finally:
            handle.close()
            result.last_used = self._clock()
