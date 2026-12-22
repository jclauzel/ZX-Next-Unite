# extra/ — maintainer tooling

Odds and ends that support the project but are not part of the app.

| File | Role |
|---|---|
| `tour_build_demo_env.py` | Builds the throwaway demo environment (`C:\Users\Public\ZX-Next-Unite-demo`) the README GIFs are captured from: app copy, junctioned emulators, sample sync folder, demo HDF (made with the hdfmonkey it finds under `downloads/`), seeded `hdfg.cfg`. Run it before EVERY capture - see [Regenerating the README GIFs](#regenerating-the-readme-gifs) |
| `tour_capture.py` | Drives the demo app through every tab and grabs the animation frames (real Qt platform - a window appears; host name/IPs are masked to placeholders; English forced first). `--wizzy` records Wizzy's own tour instead, `--live` a working Remote Explorer session |
| `tour_fake_next.py` | The Next of `--live`: a stand-in that speaks the `.sync5 -listen` protocol and serves a small in-memory SD card |
| `tour_assemble_gif.py` | Assembles the frames into `zx-next-unite-tour.gif` (140 ms frames, crossfades, ffmpeg palette pipeline), with `--wizzy` into `wizzy-tour.gif`, with `--live` into `remote-explorer-live.gif`. `--sheet` writes a one-image contact sheet of every stop for the verification look instead. Needs **Pillow** - `pip install pillow` |
| `MAME_ROM_HOWTO_CREATE.md` | How to (re)build the `tbblue.zip` boot-ROM package MAME's `tbblue` / `specnext_ks1..3` machines need: which **four** ROMs go in it (since 2026-11-12, the **final** v3.02.04 pair: the pair MAME shipped from 0.267 turned out to be a release candidate, and the RC is left out on purpose because MAME finds zip members by CRC before name, so with it in the archive official MAME booted the RC and never the final pair), what that costs (official MAME 0.289's checksum warning, the holub fork's two RC BIOS options) and how to tell which boot ROM MAME loaded, where each one comes from (the FPGA repo's `30204` branch at a pinned commit plus the two VHDL-embedded ones), why the whole thing is GPLv3 and therefore yours to rebuild and pass on, and what the System/Next 26.11a (core 3.03.03) distribution does and does not change for MAME — including that its official emulator image does not boot in MAME (measured; its FAT32 volume has fewer than 65,525 clusters) |
| `flowcontrolinfo.md` | What was **measured** about UART hardware flow control (`.sync5 -fc`, the default since 5.9.12 with `-nfc` to refuse it): why the board gate is a closed set, what `Flow on` does and does not prove, and the N-GO experiment that showed the ESP module *accepts* `,3` and then goes permanently mute - which is what justified the 5.9.10 fallback fix, and which killed the obvious cheaper fix |
| `Get-PyLineCounts.ps1` | Per-module line-count report for the Python sources |
| `UARTRS232/` | The CSpect plugin behind Settings → "RS232 ESP Emulation (CSpect)": C# source (`UARTRS232.cs`), the built `UARTRS232.dll` and `build_plugin.py`, which also regenerates `zxnu_cspect_esp_blob.py` - the copy the app carries and installs beside `CSpect.exe`. It connects the emulated Next's ESP UART to the app's RS232 ESP emulation; not to be confused with UARTReplacement (a real ESP on a serial port). See its [README](UARTRS232/README.md) |
| `NextSyncListener/` | The NextSync Listener as a C# .NET class library (`net45` + `netstandard2.0`): the PC half of the `.sync5 -listen` Remote Explorer protocol, ported from the app's own worker (`run_remote_listen_server` / `_re_session`), with an xUnit suite against a fake Next, a net8.0 sample and its own workflow (`.github/workflows/dotnet-nextsync.yml`: build, test, pack, attach `NextSyncListener-<tag>.zip` + the `.nupkg` to the draft release, NuGet on publish). See its [README](NextSyncListener/README.md) and the wiki's *NextSync .NET library* page |
| `detectenvironnement.bas` / `.txt` | NextBASIC environment-detection helper and its notes |
| `Send-ToNext.ps1` | Push a build to a real Next over Unite's NextSync HTTP bridge, verified end-to-end (see below) |
| `ZxNextRemote/` | PowerShell module (classes + cmdlets, PS 5.1 and 7): a typed client for the NextSync HTTP bridge - sessions, ls/get/put/ren/rcpy..., `Verify`/`Crc`/`VerifyCrc` (the CRC-32 computed **on the Next**; `Verify` falls back to the `/sum` read-back on a listener that predates the op, the strict two throw), bridge-scoped bearer token, and typed errors that tell the two 401s apart (token vs OS protection). Docs: `PowerShell/PowerShellHelperClass.md`; tests: `tests/test_powershell_module.py` |
| `PS-Send-ToNext.ps1` | `Send-ToNext.ps1` rebuilt on that module - same cfg/exit codes, verified by the Next's own CRC-32 (`/crc`; falls back to the `/sum` read-back on a listener older than ZX Next Remote 1.0.8 / `.sync5` 5.9.2), plus `-autoexec:On/Off/Deploy` to manage the Next-side loop file remotely and `-AndSend` to combine it with a push. VS Code one-click sample: `PowerShell/vscode-sample/`; a ready-made demo project: [SampleNex](https://github.com/jclauzel/SampleNex) |
| `autoexec.bas` / `.txt` | The Next-side loop `Send-ToNext.ps1` pushes into: listen, receive, run, repeat — in either ZX Next Remote flavour. Drop `autoexec.bas` into `/nextzxos/` on the card as-is |

## Regenerating the README GIFs

The README's three GIFs are generated by the `tour_*` scripts. None of them
shows the Legacy NextSync ("Classic sync") tab, which is hidden by default
since 9.7.80:

| GIF | Shown in | Made by |
|---|---|---|
| `docs/zx-next-unite-tour.gif` | the README's opening tour, and the wiki's Home page (which embeds it from `main` by raw URL, so the wiki updates itself when the PR merges) | `tour_capture.py` + `tour_assemble_gif.py` |
| `docs/media/wizzy-tour.gif` | the README's "Meet Wizzy" | the same two scripts, with `--wizzy` |
| `docs/media/remote-explorer-live.gif` | the README's live Remote Explorer showcase | the same two scripts, with `--live` |

### Before you start

- **Windows.** The builder uses junctions and `rmdir /s /q`, and the capture
  needs the REAL Qt platform (pygame-ce crashes under `offscreen`), so an app
  window appears. Leave it alone while it runs, about 5 minutes per tour.
- **`downloads/` populated**: MAME, plus the itch.io CSpect, whose bundled
  hdfmonkey the builder finds by searching `downloads/` (the newest CSpect
  wins; the jjjs "Download and install HDF Monkey" copy works too). The
  emulators are junctioned into the demo environment, not copied. **In a git
  worktree `downloads/` is absent** (it is gitignored), so junction it in from
  the main checkout first:
  ```powershell
  New-Item -ItemType Junction -Path <worktree>\downloads -Target <main checkout>\downloads
  ```
- `ffmpeg` on PATH and **Pillow** (`pip install pillow`). The assembler imports
  `PIL`, which is deliberately not in `REQUIREMENTS.txt` because the app never
  needs it. The app's own requirements, pygame-ce included, must be installed.
- **Network access.** The galleries and Wizzy's "From the manual" teasers are
  fetched live.
- **The capture films the code in THIS checkout.** `tour_capture.py` imports
  the app from the folder above `extra/`. Any uncommitted edit, yours or
  another session's working in the same checkout, ends up in the GIF. Capture
  from a clean checkout of the commit you want pictured.

### Run

The tabs tour:

```powershell
python extra\tour_build_demo_env.py     # (re)build C:\Users\Public\ZX-Next-Unite-demo
python extra\tour_capture.py            # ~5 min; a 1500x950 window appears
python extra\tour_assemble_gif.py --sheet   # contact sheet -> VERIFY (below)
python extra\tour_assemble_gif.py       # writes %TEMP%\zxnu-tour\zx-next-unite-tour.gif
Copy-Item $env:TEMP\zxnu-tour\zx-next-unite-tour.gif docs\zx-next-unite-tour.gif
```

Wizzy's tour:

```powershell
python extra\tour_build_demo_env.py     # rebuild first, every time (see below)
python extra\tour_capture.py --wizzy    # ~5 min; a 1440x974 window appears
python extra\tour_assemble_gif.py --wizzy --sheet   # contact sheet -> VERIFY
python extra\tour_assemble_gif.py --wizzy           # writes %TEMP%\zxnu-tour\wizzy-tour.gif
Copy-Item $env:TEMP\zxnu-tour\wizzy-tour.gif docs\media\wizzy-tour.gif
```

The live Remote Explorer:

```powershell
python extra\tour_build_demo_env.py     # rebuild first, every time
python extra\tour_capture.py --live     # under a minute; a 1500x950 window appears
python extra\tour_assemble_gif.py --live --sheet    # contact sheet -> VERIFY
python extra\tour_assemble_gif.py --live            # writes %TEMP%\zxnu-tour\remote-explorer-live.gif
Copy-Item $env:TEMP\zxnu-tour\remote-explorer-live.gif docs\media\remote-explorer-live.gif
```

**All at once.** The three recordings can run side by side when each has a
demo folder of its own: set `ZXNU_TOUR_DEMO` (for example
`C:\Users\Public\zxnu-tour-wizzy\ZX-Next-Unite-demo`) before both the build and
the capture. Do not run two assemblies of the same tour at once.

Then commit on a branch and open a PR; `main` is branch-protected.

**Rebuild before every capture.** `tour_build_demo_env.py` is not a one-off
setup step. On exit, the app writes its last-look UX state (window size,
explorer column widths, splitter positions) back into the demo `hdfg.cfg`, so
a second capture against the same demo environment inherits the first run's
geometry. Symptom seen in the field: a left explorer came out squeezed to
~230 px, while the frames
from the freshly seeded run were a clean 50/50 split. Rebuilding takes
seconds; debugging the squeezed frames does not. The rebuild also deletes the
demo run's log, so copy that aside first if you still need it.

### What a run leaves behind

Everything goes to `%TEMP%\zxnu-tour\` (override it with `ZXNU_TOUR_WORK`):

| | Tabs tour | Wizzy tour | Live |
|---|---|---|---|
| Frames | `tour_frames\seg<n>_<stop>_<ii>.png` | `wizzy_frames\seg<n>_<stop>_<ii>.png` | `live_frames\seg0_live_<iii>.png` |
| Status log | `capture_status.txt` | `capture_status_wizzy.txt` | `capture_status_live.txt` |
| Stops | 0 sdcard, 1 nextsync_re, 2 getit, 3 zxart, 4 zxdb, 5 unite, 6 alienfloyds | 0 language, 1 sdcard, 2 nextsync, 3 getit, 4 zxdb, 5 itchio, 6 finale, 7 stroll | one continuous recording |
| Per stop | 16 frames, 140 ms apart; the GIF uses 12, plus a 4-frame crossfade | 24 frames, 200 ms apart; the GIF uses 22, plus 4 | ~95 frames, 160 ms apart, all used, plus 4 |
| GIF | 1500x950, ~8 MB | captured at 1440x974, halved to 720x487, ~5 MB | 1500x950, ~1 MB |
| `--sheet` | `tour-sheet.png` | `wizzy-sheet.png` | `live-sheet.png`, twelve moments |

The status log names every step and every wait's outcome (`ok after N ms` or
`TIMED OUT`). It also records `UI language: en` and, per gallery,
`<gallery>: N/12 pictures`. The demo run's own log is
`C:\Users\Public\ZX-Next-Unite-demo\zx-next-unite.log`.

Keep each GIF under ~10 MB, because GitHub stops rendering bigger images
inline. To trim one, change `WIZZY_GRAB` (the Wizzy stops that are recorded)
or `FRAMES` / `FRAME_MS` in `tour_capture.py`, or `PER_SEG` in
`tour_assemble_gif.py`.

### Verify before assembling

1. **The status log.** It must contain no `STEP FAILED`, `ORCHESTRATE FAILED`
   or `PRIVATE DATA ON SCREEN` (the last also ends the run with an error).
   For `--live` it must say `peer error: None`. It must show `UI language: en`, and every gallery at
   `12/12 pictures` with its waits `ok`. A `TIMED OUT` wait means thumbnails
   were still loading when the frames were taken.
2. **Privacy.** Read the host banner in `tour_frames\seg1_nextsync_re_08.png`
   (the Remote Explorer's idle overlay and its log). For Wizzy, read it in
   `wizzy_frames\seg2_nextsync_*.png`, and the "IP address shown to the
   emulated Next" row in `seg0_language_*.png`; for the live session, in
   `live_frames\seg0_live_000.png`. Every line must be a
   placeholder:

   ```
   Running on host:
       <your PC name>
   IP addresses:
       <your LAN address 1>
       <your LAN address 2>
   Primary IP:
       <your primary IP>
   ```

   A real address means the masking did not take, so do **not** assemble.
   As a cheap cross-check, the demo run's log must be clean too:

   ```powershell
   Select-String -Path C:\Users\Public\ZX-Next-Unite-demo\zx-next-unite.log `
     -Pattern '10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.'
   ```
3. **Content, on the `--sheet` contact sheet.** Check each of the following:
   - Every stop shows the right tab and sub-tab.
   - The SD Card stop's gauge, under the disk image's listing, shows a
     percentage (about "0.6 % used"), not "No image loaded".
   - Every gallery shows real pictures. A cell showing just a big word such
     as **FILE**, **TAP** or **HTML** on a dark box is a typed placeholder
     for an entry that has no picture; it is NOT a loaded thumbnail. The
     ZXDB stop showed nothing else until 2026-09-30, and a first
     verification pass called it "loaded".
   - Everything is in English.
   - No dialog or toast sits over the content.
   - For Wizzy: exactly one speech bubble, bottom right, and the stroll
     actually moves.

### The wiki's tab screenshots

`tour_capture.py --stills` takes the twelve pictures of the wiki's tab pages in
the same demo environment, four takes of each, into
`%TEMP%\zxnu-tour\stills_frames\<picture>_<take>.png`. Names after it retake
only those: `--stills settings-tab help-tab`. About three minutes for all.

```powershell
python extra\tour_build_demo_env.py
python extra\tour_capture.py --stills
```

Pick the clearest take of each by eye (tab titles cycle through colours, and the
dark blue one cannot be read), read the Retro logs for a real name or address,
then copy it without its `_<take>` over the wiki's `images/`. Check the caption
under it: some quote result counts. The last picture is the only one that shows
the Legacy NextSync sub-tab, for the page that documents it.

### Publish

- Commit the copied GIF(s) on a branch and open a PR.
- The wiki's Home page embeds `docs/zx-next-unite-tour.gif` from `main`,
  so there is nothing to upload. The caption under it lives in the wiki
  repository's `Home.md` (`https://github.com/jclauzel/ZX-Next-Unite.wiki.git`,
  branch `master`). Keep it naming the same stops as the README caption,
  and update both if the stops change.

### Notes (learned the hard way)

- **Real Qt platform.** The capture needs the REAL Qt platform, because
  pygame-ce crashes natively under `QT_QPA_PLATFORM=offscreen`, so a window
  is visible while it runs.
- **Privacy, and the trap that got past it once.** `socket.gethostname` and
  `gethostbyname_ex` are patched before the app imports. That masks the host
  name and the addresses `gethostbyname_ex` reports, but **not the PRIMARY
  address**. `detect_local_ipv4` works that one out by opening a UDP socket
  and reading `getsockname()`, which no socket patch here touches. The
  orchestrator's own `patch_ip` step cannot save it either: the NextSync tab
  prints its host/IP banner once at STARTUP, long before that step runs. The
  result shipped in the frames as a real `Primary IP: 10.0.0.31`.
  `tour_capture.py` therefore rebinds `zxnu_network.detect_local_ipv4` at
  module scope, **before the app imports anything**, so every
  `from zxnu_network import detect_local_ipv4` in the app binds the fake.
  Keep it there, because moving it into the orchestrator re-opens the hole.
  Verify anyway (above), since the app is free to grow another way of
  asking. It did: the RS232 ESP address row in Settings asks `espemu`, and
  showed "Automatic (<the real address>)" in the first 9.8.0 Wizzy frames. That is
  masked too now, and `leaks()` searches the visible widgets for this PC's
  real name and addresses before every stop, failing the run on a hit. It
  cannot read the Retro logs, which are drawn rather than widgets. The July 2026 Wizzy GIF, captured by hand before this tooling
  existed, showed real LAN addresses in that banner.
- **Everything in the GIFs is English.** The demo cfg seeds `ui_language=en`
  and `zxart_language=eng`. Both tours still begin by switching the app to
  English through the Settings language combo (`force_english` in
  `tour_capture.py`), re-applied even when it already says English. A blank
  `ui_language` adopts the OS language on a first run, and nothing else would
  stop that from reaching the frames. Wizzy's opening step invites a language
  pick; the GIF deliberately does not take it up.
- **The content-disclaimer gate.** The demo cfg seeds
  `content_disclaimer_agreed=1` (the gate checks the literal `"1"`). Without
  it, the online panes block the run on a modal.
- **The Remote Explorer split.** The demo cfg also seeds
  `nextsync_re_splitter_sizes=636,734`, the split the tour has always shown.
  It is no longer a workaround. Until 9.7.41 (PR #376), an unseeded first
  open divided that view by size hints, and the local pane came out ~480 px
  at the tour's 1500 px, its Date column clipped to "202".
  A first open now splits the view evenly (about 685 px a side there). The
  seed keeps the frames matching the earlier GIFs instead of following that
  default.
- **ZXDB uses a Random page, never Latest.** ZXDB's newest rows are entries
  created before anyone uploads media for them, so a Latest page is a grid of
  typed "FILE" tiles. On 2026-09-30, 0 of the 12 visible Latest entries had a
  screenshot, against 12 of 12 on each of three Random pages. Every tour GIF
  up to 9.7.40 showed that FILE grid, and no wait could have fixed it. The
  capture waits until at least 10 of the 12 visible cells hold a real
  picture, and rolls another page, twice at most, when one comes up short.
- **Unite! puts ZXDB back on Latest.** Its "Latest" fan-out drives the ZXDB
  pane through `zxdb_on_latest`, so anything that records ZXDB must come
  before Unite! or re-roll it. The tabs tour records ZXDB first; Wizzy's
  unrecorded warm-up runs Unite! first and ZXDB last.
- **In Retro mode the pygame scene is what loads.** The demo runs the
  galleries in Retro (pygame) mode, where the grid on screen is a pygame
  `GalleryScene`: delivered thumbnails land in its `_surfs`, and entries with
  only a typed tile land in `_no_image_ids`. The Qt `GalleryView` cells
  (`_loaded_ok` / `_placeholder_shown`) stay unloaded there. The waits read
  both (`load_state` in `tour_capture.py`). A first cut that read only the Qt
  cells saw nothing, so every wait ran to its timeout.
- **The other galleries.** They keep their fixed waits, then also wait (up
  to 20 s) until every visible cell has settled on a picture or a typed tile.
  A slow day then extends the wait instead of recording half-loaded
  thumbnails.
- **Wizzy is switched on for the capture run only**
  (`set_enabled(persist=False)`); the demo cfg keeps him off so the tabs tour
  never shows him. His tour is driven through the methods his **Next** button
  calls (`start_tour` / `next_tour_step`). His idle timer is stopped (no
  random gestures, strolls or ZX Next Remote pitch), every tab offer is
  marked as already made, and every "From the manual" teaser is fetched
  before the tour starts, so none lands halfway through a recording. The
  stroll is started by hand, full length, on the GetIt gallery.
- **The demo disk image.** It comes from `hdfmonkey create ... 64M`: an
  RS-IDE `.hdf` wrapping an MBR and a FAT16 partition at sector 63. It is
  partitioned; the old belief that it was "unpartitioned" was wrong. Up to
  9.7.40 the usage gauge read every `.hdf`'s header as its partition table,
  so the SD Card stop showed "No image loaded" under the image's own
  listing. 9.7.41 fixed it and the GIF was recaptured: the stop now reads
  about "0.6 % used". A frame that says "No image loaded" or "Usage
  unavailable" there is a regression, not a quirk of the demo image.
- **The Windows Firewall prompt.** It may appear once per Python interpreter
  for the NextSync port; approve it or pre-authorize.
- **Only `--live` clicks Start.** The two tours show the Remote Explorer's
  idle overlay, with no server running.
- **Another running copy of Unite is harmless.** The two tours start no
  server, and `--live` serves its stand-in Next on a free port, never 2048
  (its log line prints 2048, the port a reader would have to open). Do not
  read a "port already in use" line in the demo log as a capture failure.
- The live session fetches a folder and then opens it: up to 9.8.0 a single file
  downloaded into the folder shown stayed at "0 B" in the local pane.


## Push-to-hardware from VS Code (`Send-ToNext.ps1` + `autoexec`)

Save in the editor, run one task, watch the build on real hardware. The two
halves are `extra\Send-ToNext.ps1` (PC) and `extra\autoexec.bas` (Next).

Since 9.7.57 an AI agent can run the same loop through the app's MCP server
(Settings → *Enable MCP server*; see [docs/MCP_SERVER.md](../docs/MCP_SERVER.md)):
`next_deploy local_path=build\game.nex` is the push, the CRC verify and the
`/forceexit` of this script in one tool call, and `emulator_start
emulator=MAME file=build\game.nex image_dir=/home` is the same build landing
on an emulated Next instead. The Next-side half below is unchanged either way.

**On the Next, once:**

1. Decide what serves the push. Three choices, and the loop asks you on
   first boot:
   * **`.sync5` (the default).** Just the dot command — no `.nex` on the
     card at all. Put `sync5` in the **`/dot/`** folder at the card root
     (it is an asset on every
     [release](https://github.com/jclauzel/ZX-Next-Unite/releases)). The
     lightest option, and the one that returns to BASIC when a session
     ends, so the loop closes itself.
   * **`zxnextremote-n2n.nex`** or **`zxnextremote-httpbridge.nex`**, copied
     to `/home/` on the SD card. Both carry the NextSync **Listener**, and
     the Listener is what Unite's HTTP bridge drives, so a push lands the
     same way either way. The flavour only decides which transport you
     *also* get as a Controller when you are not pushing builds.
2. *(the `.nex` flavours only)* In its Settings, set
   **NextSync → controller IP** to the PC running
   Unite. That is the field the Listener dials out on — *not* the bridge IP
   and port, which belong to Http Bridge (Controller) mode and play no part
   in receiving a push. The two are separate on purpose, so the two modes
   can face different machines.
3. *(the `.nex` flavours only)* Set **Auto start** to `2 Listener`.
   Without it every cycle stops at the Home menu waiting for a keypress,
   and the loop is not unattended. Since ZX Next Remote 0.9.56 that setting
   also drops the goodbye banner on exit, so each cycle is ~2 s quicker.

   Using `.sync5` instead? Run `.sync5 <PC ip>` once to save the server
   address; the dot keeps it in `c:/sys/config/nextsync.cfg` and the loop
   passes only `-listen`, your speed switch and, if you turned it off,
   `-nfc` after that.
4. Copy `autoexec.bas` into the **`/nextzxos/` folder** on the card — not
   the card root, where NextZXOS will not run it. No renaming: the file
   ships under the name the machine looks for.
5. Boot it. With no `autoexec.cfg` yet the loop opens **configuration
   mode** and asks for all of the above — flavour, `.sync5` speed, whether
   `.sync5` may use flow control, the two folders, and what to do when a new
   push would overwrite the previous build. It saves your answers to
   `c:/nextzxos/autoexec.cfg` and starts
   the loop. Nothing needs re-tokenising to change your mind: press **`b`**
   at the overwrite prompt, or **hold `B` while the machine boots**, to get
   back in. Every boot says so on screen before it carries on.

   > It is `B` because both `C` and `A` are already claimed by the Next's
   > own boot sequence (`C` picks a core) — a loop taking either would fight
   > the machine underneath it for the same keypress.

On screen the loop announces itself as **`nextdev:`** — that is the prefix
to look for in its messages (`nextdev: waiting for a push...`).

### The settings file

`c:/nextzxos/autoexec.cfg`, plain text, eight lines, hand-editable on the card:

```
ZXNU1      format marker - anything else means "reconfigure"
1          flavour: 1 .sync5, 2 n2n .nex, 3 httpbridge .nex
-f         .sync5 speed: -s (slow, and what MAME needs) | -default | -f
/home      transfer folder - where pushes land
/home      folder holding the .nex flavours
ask        when a push would overwrite the previous build:
           ask | always (retire it) | never (discard it)
loop       at boot: loop (serve a push) | menu (hand the machine
           straight to the boot menu instead)
(empty)    .sync5 flow control: an empty line (on where the board has
           the pins - the default) | -nfc (off, for a module whose
           firmware refuses it and prints "Flow off esp" every run).
           A cfg written before this line reads it as empty.
```

Both folders must be **absolute** — starting `/` or a drive letter. The loop
`CD`s into the transfer folder *and* probes paths inside it, so a relative
name would be applied twice and every push would land somewhere the loop
never looks.

**Picking flavour 2 or 3 is checked immediately.** If that `.nex` is not in
the `.nex` folder, configuration says so — flashing, on its own screen — and
offers to take a different folder there and then. Give it one holding the
file and the flavour stands; decline, or name a folder that does not hold it
either, and it keeps `.sync5` (which needs no `.nex` at all) rather than
saving a setting whose file is not on the card. The same check runs again if
you change the `.nex` folder later in the walk.

**Switching the loop off** is entry `4` on the first configuration screen, and
it toggles — pick `4` again to switch it back on. It is deliberately not a
fourth flavour: your transport choice survives being switched off, so turning
it back on does not make you pick one again. While it is off the program still
*runs* at boot (NextZXOS starts it before anything else) but hands the machine
straight back, so you land at the boot menu. **Hold `B` at boot** to get back
into configuration and re-enable it.

Delete the file and the next boot re-enters configuration mode. Anything the
loop cannot find — a missing `/dot/sync5`, a missing `.nex`, a transfer
folder that is not there — says so, waits for ENTER, and takes you there too,
rather than halting.

`always` and `never` are what make the loop truly unattended: `ask` is the one
setting that stops it for a keypress. With either of the other two, **hold `B`
at boot** is how you get back into configuration.

> **The transfer folder must match the PC.** Configuration mode prints the
> exact line to put in `Send-ToNext.cfg` (`remote_path = /home/incoming.nex`).
> A PC writing to one folder while the Next watches another fails silently —
> the push succeeds and nothing ever runs.

> **`/home`, not `/dev` (9.6.3).** Earlier versions defaulted to `/dev/`, which
> does not exist on a stock NextZXOS card and had to be created by hand.
> `/home` ships with the OS. If you have an existing setup on `/dev`, either
> keep it (set the transfer folder to `/dev` in configuration mode and leave
> `remote_path` alone) or move both halves together.

The loop runs at every boot: if a pushed file is waiting it moves it aside
and `.nexload`s it; otherwise it hands the machine to your chosen flavour,
which enters the Listener and waits. ZX Next Remote soft-resets when it
exits, which is what closes the loop — the reset IS the `GO TO`.

A pushed build runs **once**. Before loading anything, the loop retires the
previous build to `/home/last.nex`, so `/home/run.nex` only ever holds a
freshly pushed one: exit the game, and the next boot lands back on the
Listener ready for your next push instead of re-running the old build for
ever. The retired copy is kept, not deleted — `.nexload /home/last.nex`
re-runs it by hand whenever you want it again.

It cannot be done the other way round: a successful `.nexload` never comes
back, so anything written *after* it — a tidy-up, a prompt — never runs at
all on the one path that matters.

The PC side is even more agnostic: anything that puts a NextSync Listener
behind Unite satisfies `Send-ToNext.ps1` — even a `.sync5 -listen` dot
session, since the script only ever talks to the bridge — but the
unattended loop wants the `.nex` flavours, whose exit-and-soft-reset is
what closes the cycle.

**In Unite, once:** turn on **Settings → Enable NextSync HTTP bridge**
(port 80 by default), then open the **NextSync** tab and start the
**Remote Explorer** listen server. Both are prerequisites, and neither is
optional: without the bridge the script cannot reach Unite at all, and
without the listen server there is nothing for the Next's Listener to dial
out to — the script just polls for ever, printing *"bridge is up but NOT
listening"*.

**On the PC, once:** run the script; it writes a commented
`Send-ToNext.cfg` beside itself and stops. Set `bridge_ip` (the PC running
Unite, not the Next), `bridge_port` if you moved the bridge off port 80
(Unite's Settings has its own port box next to the bridge toggle), `file`
(your build), `token` only if Unite's Settings has "Require bearer token"
on, and `wait_timeout` if you want the script to give up rather than wait
for a Next indefinitely — it ships as `0`, meaning wait for ever (the
`-TimeoutSeconds` parameter overrides it).

**Then, every build:**

```powershell
extra\Send-ToNext.ps1
```

(or `extra\PS-Send-ToNext.ps1`, the module-based rebuild - same cfg and
exit codes, plus the `-autoexec` loop management; see
`PowerShell/PowerShellHelperClass.md` for it, the ZxNextRemote module and
the ready-to-copy VS Code tasks in `PowerShell/vscode-sample/`)

It polls `/status` every 2 s until a Next appears, PUTs the file, and then
**verifies it**: `/sum` returns the 16-bit additive checksum and size of the
file *as it landed*, compared against the same sum computed locally. A
transfer is only ever reported as success when those match — an HTTP 200 on
its own is not proof the bytes arrived intact. Finally `/forceexit` tells the
Next to exit and reboot into the pushed build. (`PS-Send-ToNext.ps1`, the
module-based rebuild, verifies with the **CRC-32 the Next computes** of the
file instead — `/crc`, 8 hex digits over the wire, no read-back — and only
falls back to this `/sum` check on a listener that predates the crc op.)

Exit codes, for a VS Code task or CI to branch on:

| Code | Meaning |
|---|---|
| 0 | sent and **verified** on the Next |
| 1 | configuration problem (missing `.cfg` value, missing file) |
| 2 | the bridge refused the token (HTTP 401) |
| 3 | the send itself failed |
| 4 | sent, but **not verified** — the bytes on the Next differ, or the checksum could not be read back |
| 5 | timed out waiting for a Next — only reachable once `wait_timeout` / `-TimeoutSeconds` is set (it ships as wait-for-ever) |

A `tasks.json` entry that fails the task on anything but a verified send:

```json
{
  "label": "Send to Next",
  "type": "shell",
  "command": "pwsh -File extra/Send-ToNext.ps1",
  "problemMatcher": []
}
```

### A ready-made demo project: SampleNex

Rather than wiring a project up from scratch to try this, clone
**[SampleNex](https://github.com/jclauzel/SampleNex)** — a deliberately tiny z88dk
ZX Spectrum Next app that exists purely to demo this integration, already
assembled and confirmed working on real hardware:

* a `build.ps1` that finds z88dk, bumps a build counter and compiles a
  `.nex` (modelled on this project's sibling build script),
* a `.vscode/tasks.json` where **`Ctrl+Shift+B`** runs *build → push →
  verify → run on the Next*, plus tasks for the three `-autoexec` actions,
* `tools/` carrying the vendored trio, so the repo is self-contained.

The app prints `Hello Dev Builders <n>!` where `n` increments on **every**
build — so the number on the TV is proof the Next is running the build you
just made, not a stale copy on the SD card. It ends with a soft reset,
which hands the machine back to the `autoexec` loop and re-arms the
Listener for the next push.

Vendoring into your own project means copying **three** things from here —
`PS-Send-ToNext.ps1`, the `ZxNextRemote/` module folder (imported relative
to the script) and `autoexec.bas` (what `-autoexec:Deploy` sends, looked up
beside the script). SampleNex's README documents refreshing them.

### Editing the loop

`autoexec.txt` is the readable source; `autoexec.bas` is the tokenised
NextBASIC the Next loads.

**Most changes need no editing at all.** Flavour, `.sync5` speed and flow
control, both folders, the retire rule and the boot rule all live in
`autoexec.cfg` on the card and are
set from configuration mode on the Next — that is the whole point of it.
Edit the source only to change the loop's *behaviour*.

After any edit, re-tokenise with
[txt2bas](https://www.npmjs.com/package/txt2bas) — the Next loads the `.bas`,
so an edited `.txt` alone changes nothing:

```powershell
txt2bas -i extra\autoexec.txt -o extra\autoexec.bas
```

Worth reading it back to be sure the tokeniser understood you:

```powershell
bas2txt -i extra\autoexec.bas -o roundtrip.txt
```

Then copy the rebuilt `autoexec.bas` into `/nextzxos/` on the card. Editing
the `.txt`, or even re-tokenising, changes nothing on the machine until the
`.bas` is back on the SD card.
