# extra/unite-browser - measurements for the Unite! browser on the Next

Two measurement scripts for a planned feature: a light "Unite!" catalogue browser inside ZX Next Remote /
Transfer, fed by new HTTP routes of this app. The plan is `docs/UNITE-BROWSER-PLAN.md` in the ZXNextRemote
repo; these are its stages 0d and 0c. **Nothing here is part of the app**: no module imports these files,
they are not packaged, and they change no setting.

| File | What it settles |
|---|---|
| `Probe-Catalogue.py` | 0d: can Latest, Random and Search be made from `zxnu_api` alone, with no tab? How long? |
| `Make-NextPics.py` | 0c: can `QImage` alone (no Pillow) make the Next's pictures? Bytes, PSNR, time, mocks |
| `Try-BrowseRoutes.py` | Stages 1, 3 and 4, a live check: the bridge's `/u/hello`, `/u/list`, `/u/sheet`, `/u/item`, `/u/pic`, `/u/files` and `/u/file` on the real catalogues |

`Try-BrowseRoutes.py` starts a bridge of its own on 127.0.0.1:18299 with the app's catalogue service
(`zxnu_browse.BrowseService`, which IS part of the app) and no Next, asks Latest and a search the way ZX
Next Remote will, then the pictures of their pages (`/u/sheet`, read back with `zxnu_nextpic.decode_sheet`)
and the detail view of one entry of each source (`/u/item`, then `/u/pic`), and prints the size, state and
time of each answer. It needs Flask, so run it with a Python that has it
(`python -B extra\unite-browser\Try-BrowseRoutes.py`); it does not touch a running app. On 2026-12-04 a
sheet of twelve real pictures at 64x48 was whole about a second after it was first asked for (0.7 s
when measured inside the service), 20 to 28 KB; an entry's detail came in 0.3 s (GetIt, ZXDB) to 1.1 s
(zxArt: three requests and the names), a picture at 160x120 in 0.3 to 0.8 s (8 to 14 KB), and the same
picture at 256x192 in 0.3 s more (13 to 31 KB), its file not fetched again. Last, it downloads the
smallest GetIt entry of the page (`/u/files`) and takes its files back (`/u/file`, whole and in
slices, the CRC-32 compared): a 37 KB zip was fetched, unpacked and listed in half a second. That
download goes into a temporary folder the script removes, never into the app's own `downloads`.

The spike's wire format became `zxnu_nextpic.py` in stage 3, with three changes: the sixteen reserved
entries are the ones `HTTP_BRIDGE.md` lists, the palette gives no entry to a colour a reserved one
already shows and gives the key's two colours a stand-in (the two variants this script measures), and
a picture is sent raw only when coding it would make it longer.

## Running them

Use the app's own interpreter (PySide6, no Pillow). `-B` keeps `__pycache__` out of the checkout; `-I` is
for the second script, which reads downloaded pictures. Both put this checkout first on `sys.path`.

```powershell
$cache = "$env:TEMP\unite-cache"     # the lists and every downloaded picture: outside the repo
$out   = "$env:TEMP\unite-out"       # tables, mocks, sheets: outside the repo

python -B extra\unite-browser\Probe-Catalogue.py measure --save $cache   # the timing table (about 90 s)
python -B extra\unite-browser\Probe-Catalogue.py latest --json -         # one merged list as JSON
python -B extra\unite-browser\Probe-Catalogue.py search santa

python -B -I extra\unite-browser\Make-NextPics.py --cache $cache --out $out
```

* Both make the public, read-only GET requests the tabs make (zxnext.uk, api.zxinfo.dk, zxart.ee), through
  `zxnu_api`'s own fetch helpers. `measure` is about 190 small requests; the pictures are about 40
  downloads the first time and none after (`--max-downloads`, 80 by default).
* `Make-NextPics.py` reads `latest.json` and `search-santa.json` from the cache (what `measure --save`
  left) and asks for them itself when they are missing.
* `--crosscheck <python with Pillow> <Measure-Thumbs.py>` compares the 64x48 sheet with the plan's own
  Pillow tool (`extra/unite-browser/Measure-Thumbs.py` in ZXNextRemote).
* The mocks' text is the ZX Spectrum ROM font, read from bytes 0x3D00..0x3FFF of a 48K ROM that is **not
  in this repo and must not be added to it**: `--rom <file>`, or the two paths in `ROMS`. With no ROM a
  painted monospace face is used and the output says so.
* Output: `results-0c.txt`, `mock-A-grid-4x3-64x48.png`, `mock-B-grid-3x2-96x72.png`,
  `mock-A2-grid-4x3-page2.png` (a page with empty cells), `mock-C-detail-160x120.png`, each also `-x3`,
  and the sheets as the bytes the Next would receive (`*.sheet`).

## What `Probe-Catalogue.py` gives

`latest()`, `random_page()` and `search(q)` return a `Catalogue`: a list of plain dicts in the tab's
default order (GetIt, ZXDB, zxArt; entries known to have no picture last) with `source`, `id`, `title`,
`author`, `category`, `size`, `year`, `rating` (zxArt's votes, else `None`), `picture_url`, `has_picture`
(`None` = not known before asking), `picture_needs_request` and `picture_request` (ZXDB: the exact
request), `download_offered`. `.sources[name]` says what each source did: `ok`, `flag` (a failure or a
timeout, never an empty list that looks like an answer), `count`, `seconds`, `requests`.
`zxdb_picture(id)` / `zxdb_pictures(ids)` make ZXDB's one extra request per entry.

## What `Make-NextPics.py` makes

The planned wire format (the script's docstring has it in full): 9-bit colour, one palette of 256 entries
(two bytes each, sixteen indices fixed, the other 240 the page's most used colours, never 0xE3), pictures
stored column by column and PackBits-coded, raw when the code is not smaller. The container around a sheet
(palette, then cell / flags / length / bytes) is this tool's guess, to be fixed by the plan's stage 1.

Three ways to map pixels to the palette are measured: `plain` (the rule as written, pure Python, slow),
`qt` (`QImage.convertToFormat(Format_Indexed8, colorTable)`) and `snap` (`bytes.translate`, then a table).

## Found on 2026-12-04 (the numbers of that day's run)

* **Qt-free lists work.** Latest 0.6 s, Random 1.1 to 1.3 s, Search 9 to 10 s (zxArt's search is 18 small
  requests, one after the other; GetIt and ZXDB answer in 0.2 to 0.3 s). `zxnu_api` needs PySide6
  installed (`zxnu_config` imports `Qt` and `QColor`) but no application object and no widget.
* **ZXDB is missing from the tab's Latest today.** The tab asks `/v5/search?size=20&...`; the API answers
  its catch-all text (HTTP 200, not JSON), so Latest is 38 entries, not 58. `/v5/search/?size=20&...` (a
  slash before the query) answers the list. The probe says so and uses the second one.
* A ZXDB picture is one more request per entry: 12 in 0.65 s, 20 in 1.0 s with 4 workers. 5 of the 20
  latest entries have no picture, 8 have a `.scr`, and three name another game's screenshot.
* **QImage needs no application object and no main thread**: decoding (PNG, GIF, JPEG and WebP plugins
  included), smooth scaling, `convertToFormat` and PNG writing gave the same bytes on the main thread, in
  a thread and in two threads at once, with no application, a QCoreApplication or a QGuiApplication.
* A sheet of 12 at 64x48: 28,848 bytes for page 1 of Latest (24% saved by the code, two pictures sent
  raw), 20,654 to 24,199 for the other pages; at 96x72 40,154 to 59,136. Conversion 26 ms with `qt`
  (0.09% of indices differ from `plain`, -0.02 dB), 40 ms with `snap` (2.6%, -0.15 dB), 630 ms with
  `plain`; decoding the 12 sources adds 15 to 85 ms.
* PSNR at 64x48, mean of a page: shared palette 30.3 to 31.2 dB, fixed identity palette 26.5 to 28.4 dB,
  the 512-colour ceiling 30.6 to 31.4 dB.
* **The 0xE3 rule loses the Spectrum's BRIGHT magenta** (255, 0, 255): skipped as written, its pixels fall
  to whatever entry is nearest. Putting its nearest allowed colour (219, 0, 255) in the palette instead is
  measured by the self-test (8.5 dB against 24.2 dB on a synthetic picture).
