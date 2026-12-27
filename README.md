# ZX-Next-Unite

Cross-platform (Windows, Linux, macOS) desktop app for ZX Spectrum Next users.
It unites two great tools — **Hdfm-Gooey** and **NextSync** — in a single GUI,
and adds a built-in browser to discover ZX Spectrum / Spectrum Next software
across **GetIt**, **ZXDB/ZXInfo**, **zxArt** and **itch.io**.

By Julien Clauzel, based on **HDFM-GOOEY** by em00k and **NextSync** by Jari
Komppa (with the Sync4 extensions by Julien Clauzel).

Co-developed with the assistance of **Claude** (Anthropic's AI).

![A tour of the ZX-Next-Unite tabs](docs/zx-next-unite-tour.gif)

*The main tabs, in Retro mode: Transfer tools — SD Card Utility · Remote
Explorer (NextSync) · GetIt · ZXArt.ee · ZXDB/ZXInfo.dk · Unite! · Alien
Floyd's. Every tab is documented in the
**[User Manual](https://github.com/jclauzel/ZX-Next-Unite/wiki/User-Manual)**.*

## Showcase

**The Remote Explorer, live** — a Spectrum Next's SD card browsed over
Wi-Fi from the app (the Next runs `.sync5`): full two-pane file
management, files and whole folders in both directions, each file sent
checked by its CRC-32, remote zip/unzip included.

![Remote Explorer session: a game sent to the Next, a folder fetched back](docs/media/remote-explorer-live.gif)

*Recorded with a stand-in for the Next that speaks the `.sync5` protocol.*

**Meet Wizzy** — the built-in onboarding wizard tours every tab, offers
in-depth guides for the SD Card and NextSync tools, speaks seven languages
(switching live with the app language), tells Speccy jokes, offers to put
the `.sync5` dot into a freshly loaded disk image, has a friendly word about
[ZX Next Remote](https://jclauzel.itch.io/zxnextremote) — the companion app
on the Next itself, files both ways over Wi-Fi and even Next to Next — and
walks like an Egyptian:

![Wizzy the wizard touring the tabs](docs/media/wizzy-tour.gif)

**The SD Card Utility** in the dark "Next" chrome — PC on the left, the
mounted NextZXOS image on the right, drag & drop and clipboard both ways,
emulator launch buttons below:

![SD Card Utility, dark theme](docs/media/sd-card-utility-dark.png)

## Features

- **Create NextZXOS Image** — one click builds a fresh 2, 4 or 8 GB SD card
  image holding the latest System/Next distribution from specnext.com, FAT32
  so that both CSpect and MAME boot it (9.7.65). And when an image MAME
  cannot boot is loaded — the official 26.11a "image for emulators" is FAT32
  with too few clusters for the Next firmware's card driver — the app says
  so and offers to rebuild it as a fresh FAT32 image; the image explorer's
  right-click menu has the same "Make this image MAME-bootable" action.
- **Basic settings first** — the Settings tab opens in *Basic* mode (9.7.63),
  showing the dozen settings most people need; the Basic / Advanced switch at
  its top right shows everything, with the MAME, CSpect and RS232 ESP
  emulation settings grouped in their own boxes. The choice is remembered.
- **Transfer tools → SD Card Utility** — mount an HDF image, copy files in/out
  with a built-in explorer, then launch **CSpect** or **MAME** directly. No
  emulator command lines to remember. The emulator runs alongside the app
  (since 9.7.51 CSpect no longer freezes the window until it is closed),
  and while an emulator started from the app has the card mounted, the app
  does not write into that image.
- **Network for the emulated Next, no hardware** — tick *RS232 ESP Emulation*
  in Settings and the Next inside **MAME** or **CSpect** gets a working ESP
  (Wi-Fi module): `.sync5`, ZX Next Remote and the NextZXOS WiFi tools reach
  your real network through the PC. For CSpect (9.7.58) the app installs its
  own small plugin, **UARTRS232**, beside `CSpect.exe` at launch — no USB ESP
  module, and every UART speed works. It sits happily next to the
  UARTReplacement plugin if you also use a real module: the Settings box
  switches between the two. After an itch.io CSpect install or update the
  app offers the plugin - and the Settings box - for the new build; after an
  in-app MAME install or update it offers the MAME box the same way (9.7.63).
  See [extra/UARTRS232](extra/UARTRS232/README.md).
- **Transfer tools → NextSync** — push files over Wi-Fi from your PC to a real Spectrum Next
  (KS1/KS2 or clones with an ESP module) using the `.sync5` dot command.
  The Next can push files back the other way with `-send`, served by the
  **Legacy NextSync** server (the one-way "Classic sync" of earlier
  releases: its sub-tab is hidden by default since 9.7.80 — tick Settings →
  Advanced → **Enable legacy NextSync tab**, then start it from Transfer
  tools → Legacy NextSync, after choosing a sync root — that is where
  uploads land). **Quote a
  drive-qualified path**, because `:` is BASIC's statement separator and the
  editor rejects the line without quotes:

      .sync5 -send "c:/somedir/somefile.tap"

  A path with no drive letter needs no quotes: `.sync5 -send somefile.tap`
  sends from the folder you are in. On a first run the sync root defaults to
  the folder the app was started from, so the Remote Explorer server can
  start straight away, with nothing asked. From then on the sync root is
  simply the folder the Remote Explorer's left pane shows: browse to another
  folder and the sync root follows, with no button to press. One exception,
  for safety: a drive's root, your home folder (or a folder above it) and a
  system folder never become the sync root just because you walked there —
  a Legacy sync sends everything under its root. You can still browse and
  transfer there; the sync root stays the last folder that may be one, and
  the path box's tooltip shows which. The Remote Explorer's listener does not
  serve `-send`, and `-send` cannot be combined with `-listen`.
- ⭐ **Remote Explorer** — a two-pane file manager for your Next's **real
  filesystem over Wi-Fi**: browse, drag & drop, upload/download and manage files
  (new folder, delete) directly — no SD-card swapping. The folder the left
  pane shows is the NextSync sync root: there is nothing to set. Run `.sync5`
  on the Next to connect, and launch the app with the
  `-start-remote-explorer-listener` switch to have the listen server running
  from startup with no clicks. Since 9.8.4 a transfer's progress is a panel
  under the Next's file list, not a dialog over the window: the local pane
  and the rest of the app stay usable, and with several Nexts connected you
  can click another one's tab and start a second transfer while the first
  carries on. See the
  [Wiki](https://github.com/jclauzel/ZX-Next-Unite/wiki#remote-file-explorer)
  and [While a transfer runs](https://github.com/jclauzel/ZX-Next-Unite/wiki/NextSync-tab#while-a-transfer-runs).
- ⭐ **`.sync5` deployed into your disk image for you** — emulator users
  need the Next-side half of NextSync, the `.sync5` dot command, in the
  image's `/dot` folder before the Remote Explorer can talk to the emulated
  Next. When an image is loaded on the SD Card Utility and `/dot` has no
  `.sync5` (or an older build than this version ships), the app offers to
  download the latest from GitHub and put it there — Wizzy asks when the
  wizard is on, a 15-second toast otherwise — reads it back to check its
  version banner, and stays quiet for a current or newer dot, or an image
  an emulator is holding. Settings → "Auto update and deploy .sync5
  command in an .img file" (on by default) switches the offer off.
- ⭐ **Remote self-update over the wire** — a running `.sync5` dot (v5.9+) or
  [ZX Next Remote](https://jclauzel.itch.io/zxnextremote) `.nex` (1.0.3+) is updated over its own live `-listen`
  session — no card pulling: the new build is staged, verified against the
  CRC-32 the Next computes of it (read back and byte-compared on builds
  that predate the crc op), then swapped in place, and the previous build always stays
  on the card as `<name>.bak` for an instant revert. A ZX Next Remote
  package that ships a **`deploypak.txt`** beside its `.nex` (one file or
  folder per line — its `.nxi` menus, `.spr` sprite banks, whole folders
  sent recursively) has those sent to the same folder on the Next
  **first**, each checked against the Next's CRC-32 and re-sent up to
  three times, before the build itself is swapped — they are written in
  place, so the `.bak` revert does not cover them. The package's **other
  flavours** (`httpbridge`, `n2n` and, from ZX Next Remote 1.6.0, `zxnt`
  — ZX Next Transfer, the n2n build with a landing screen that is already
  listening) travel the same way ahead of the swap, so every `.nex` on the
  card stays in step (a package missing a flavour its release ships is
  refused — a 1.5.x package is whole with two; the console's `force` pushes
  what is there). A Sinclair QL running QLNextRemote (0.5.0+) is updated the
  same way, its job swapped in HOME and restarted; from QLNextRemote 1.7.0
  the package holds a second job, **QL Next Transfer**
  (`qlnexttransfer_exe`, ident `qlnt`, the QL twin of ZX Next Transfer),
  and whichever job the QL runs, the other one is sent into the same folder
  first so both stay in step — header-checked, since a headerless copy would
  replace a working job with a data file (ZX-Next-Unite 9.7.50 or later; an
  older one never offers a QL Next Transfer machine an update). Driven from the Remote
  Explorer (an "Update to x.y.z" link appears when the connected build is
  older), from the itch.io tab's **Send via NextSync** on the ZX Next
  Remote item, or from the `nextsync5` console. Both in-app doors now open
  a **build picker** listing every version installed on this PC, newest
  selected: you can re-flash the running build to repair a bad copy, or
  deliberately roll back to an older one (each asks first). From the
  itch.io tab, a Next that is *not* running ZX Next Remote instead gets a
  plain copy of the package — both `.nex` and every `deploypak.txt` file —
  landing **directly** in a folder you name, no sub-folders. CLI examples
  and the manifest format in the
  [z88dk README](nextsync/sync/z88dk/README.md#updating-and-reverting-over-the-wire),
  full story on the
  [NextSync wiki page](https://github.com/jclauzel/ZX-Next-Unite/wiki/NextSync-tab).
- ⭐ **HTTP bridge** — remote access to a Next's file system over plain **HTTP**:
  a built-in web server (Flask) republishes the Remote Explorer's `-listen`
  session as HTTP routes, so you can browse, download, upload and manage the
  Next's SD card from a browser, `curl` — or from **another Next** using the
  built-in `.http` dot command. Enable it in the Settings tab (the port —
  80 by default — is set in the box next to the toggle). See the
  [HTTP bridge documentation](nextsync/sync/server/HTTP_BRIDGE.md).
  Since 9.7.81 the same bridge also answers **ZX Next Remote's Unite!
  browser** (ZX Next Remote and ZX Next Transfer 1.19.0, key **U**): the
  Next lists what the Unite! tab lists — GetIt, ZXDB and zxArt, and in a
  search your own itch.io library while the app is connected to itch.io,
  with pictures made for its screen — and downloads an entry to its own SD
  card, with no Next connected to NextSync. The bridge must be on; nothing
  else is to set. Since 9.7.82 the Next can also ask **one source alone**
  (its **U** key walks Unite!, GetIt, ZXDB, zxArt and itch.io): itch.io by
  itself lists your whole library, what you own or made first.
  Since 9.8.0 itch.io also has its **public lists** there, with no itch.io
  account or API key (ZX Next Remote 1.30.4, key **T**): the free games
  tagged *zx-spectrum-next*, newest first or in itch.io's order, every game
  with that tag, and itch.io's free games for any machine. A free game
  downloads for anybody, a sold one for the account that bought it.
  Since 9.7.83 a Next can **ask for the bridge's bearer token** (ZX Next
  Remote and ZX Next Transfer 1.20.0, Settings → Token → **a**): the app
  asks you, Yes or No, whether to send it to that machine's address -
  unencrypted, as everything on the bridge is - after first offering to
  turn the protection on if it is off. Nothing is sent without your Yes.
- ⭐ **MCP server (AI agents)** — Settings → *Enable MCP server* starts a
  [Model Context Protocol](https://modelcontextprotocol.io) server on this PC
  (loopback, port 2050) so an AI agent such as **Claude Code** or **Claude
  Desktop** can drive the app: load or download a disk image, put files into
  it, start MAME or CSpect on it, search the catalogues (*"what are the latest
  Next games? put the newest three on the card"*), start the RS232 ESP emulation, start the
  NextSync listener, list the Nexts seated on it, push a build to one and
  **run it** (`next_deploy`: upload + CRC verify + the autoexec loop), read the
  consoles. One command connects Claude Code (shown under the toggle:
  `claude mcp add --transport http zx-next-unite http://127.0.0.1:2050/mcp`);
  stdio-only clients run `zx-next-unite --mcp-stdio`. CSpect 4.2.0+ has an MCP
  server of its own: *Start CSpect with its MCP server* launches it with
  `-mcp=<port>`, so an agent drives both at once. No extra package needed.
  See the [MCP server documentation](docs/MCP_SERVER.md).
- ⭐ **PowerShell module (`ZxNextRemote`)** — drive a connected Next's SD card
  from a script or a prompt, with no HTTP call in sight: list the seated
  machines, `Ls`/`Get`/`Put`/`Ren`/`Rcpy`, and `Verify` an upload against the
  **CRC-32 the Next computes of it** (`Crc`/`VerifyCrc`; the size + checksum
  read-back stays as the fallback for older listeners). Runs on Windows PowerShell 5.1 and
  PowerShell 7 (macOS/Linux included), with typed errors that tell the
  bridge's two different 401s apart — a wrong bearer token vs a write the
  remote machine's OS protection refused. It powers `PS-Send-ToNext.ps1`, a
  **build → push → verify → run-on-hardware loop bound to `Ctrl+Shift+B`**
  in VS Code. See the
  [PowerShell helper guide](PowerShell/PowerShellHelperClass.md), and
  [SampleNex](https://github.com/jclauzel/SampleNex) for a ready-made demo
  project you can clone and push to your Next in one key.
- **Online libraries** — search and download from GetIt, ZXDB/ZXInfo, zxArt and
  (optionally) itch.io.
- 🎁 **Starter pack** — one click on the GetIt tab fills your SD image with
  20 hand-picked modern homebrew titles from the freely-distributable GetIt
  catalogue, each in its own folder under `/games/StarterPack` — exactly what
  a new Next owner wants on day one, rights-clean by construction.

## Quick start

**Windows:** download the latest `zx-next-unite-v9.x.x.exe` from the
[Releases](https://github.com/jclauzel/ZX-Next-Unite/releases) page — no Python needed.

**Linux (x86_64):** download `zx-next-unite-v9.x.x-linux-x86_64.tar.gz` from the
same page, extract it and run the binary inside. A **Flatpak** package is also
available: grab `zx-next-unite.flatpak` from the
[flatpak workflow](.github/workflows/flatpak.yml) artifacts and
`flatpak install --user zx-next-unite.flatpak` (see [flatpak/](flatpak/) for
details and the Flathub roadmap).

**macOS (Apple Silicon):** download `zx-next-unite-v9.x.x-macos-arm64.zip`,
extract it and start the app. The app is not code-signed, so the first launch
needs right-click → Open (or `xattr -cr` on the .app) to get past Gatekeeper.

All three packages are built by CI from the tagged source
([release workflow](.github/workflows/release.yml)), and the app's built-in
update check offers the right package for your platform when a newer release
is published.

**Via pipx (any platform, from PyPI):**

    pipx install "zx-next-unite[full]"

installs the `zx-next-unite` command (plus the `nextsync5` command-line sync
server) in its own isolated environment — one line, no repo checkout. Drop
`[full]` to skip the optional extras (retro pygame views, itch.io tab,
Recycle-Bin deletes, HTTP bridge).

**Via Docker (any platform), for the NextSync HTTP bridge:**

    docker run -d --name zxnu -p 80:80 -p 2048:2048 -v zxnu-data:/data jclauzel/zx-next-unite

runs the app's servers with no window: the HTTP bridge (the proxy behind ZX
Next Remote's *Unite!* browser and the `.http` command), the NextSync listener
and the MCP server. Each time it starts it updates itself to the latest
release (`-noautoupdate` at the end of the line opts out). The switches, a
token, the app itself in your browser: [docker/](docker/README.md).

**From source (any platform):**

    git clone https://github.com/jclauzel/ZX-Next-Unite
    cd ZX-Next-Unite
    python -m pip install -r REQUIREMENTS.txt
    python zx-next-unite.py

Requires **Python 3.10 or newer** (the stock Python of Ubuntu 22.04 / Debian
12 and later works out of the box; CI runs the test suite on 3.10 and 3.13).
Use `python3` on Linux/macOS. Only **PySide6** is required; `pygame-ce`,
`itch-dl` and `flask` are optional (`flask` powers the NextSync HTTP bridge —
the web server that lets a Next drive another Next's SD card via the `.http`
dot command; without it the Settings toggle is simply greyed out).

**With no window (any install):**

    python zx-next-unite.py -headless -allservers

or any of `-httpserver`, `-nserver` (the NextSync listener) and `-mcpserver`
in place of `-allservers`. `-httpserverbearertoken <token>` makes the HTTP
bridge require a token, `-itchioapikey <key>` connects to itch.io. They
override the saved settings for that run, and are not saved.

## Documentation

Full setup, emulator / hdfmonkey / Mono configuration and troubleshooting are in
the **[Wiki](https://github.com/jclauzel/ZX-Next-Unite/wiki)**:

- [Home / overview](https://github.com/jclauzel/ZX-Next-Unite/wiki)
- [Installation](https://github.com/jclauzel/ZX-Next-Unite/wiki/Installation)
- 📖 **[User Manual](https://github.com/jclauzel/ZX-Next-Unite/wiki/User-Manual)**
  — **new:** a page per tab, with screenshots, aimed at first-time users. What
  each tab is for, a quick start, and a reference for every control:
  [SD Card Utility](https://github.com/jclauzel/ZX-Next-Unite/wiki/SD-Card-Utility-tab) ·
  [NextSync](https://github.com/jclauzel/ZX-Next-Unite/wiki/NextSync-tab) ·
  [Unite!](https://github.com/jclauzel/ZX-Next-Unite/wiki/Unite-tab) ·
  [GetIt](https://github.com/jclauzel/ZX-Next-Unite/wiki/GetIt-tab) ·
  [ZXArt.ee](https://github.com/jclauzel/ZX-Next-Unite/wiki/zxArt-tab) ·
  [ZXDB/ZXInfo.dk](https://github.com/jclauzel/ZX-Next-Unite/wiki/ZXDB-tab) ·
  [itch.io](https://github.com/jclauzel/ZX-Next-Unite/wiki/itch-io-tab) ·
  [Favorites](https://github.com/jclauzel/ZX-Next-Unite/wiki/Favorites-tab) ·
  [Alien Floyd's](https://github.com/jclauzel/ZX-Next-Unite/wiki/Alien-Floyds-tab) ·
  [Settings](https://github.com/jclauzel/ZX-Next-Unite/wiki/Settings-tab) ·
  [Help](https://github.com/jclauzel/ZX-Next-Unite/wiki/Help-tab)

### PowerShell automation

- 🧰 **[PowerShell helper guide](PowerShell/PowerShellHelperClass.md)** — the
  `ZxNextRemote` module: install/uninstall, the class and error reference,
  the bearer-token pattern, `PS-Send-ToNext.ps1`, and the VS Code
  integration (`PowerShell/vscode-sample/tasks.json`).
- 🎮 **[SampleNex](https://github.com/jclauzel/SampleNex)** — a tiny z88dk ZX
  Spectrum Next app wired to all of the above, ready to clone. It prints
  `Hello Dev Builders <n>!` with a number that increments on every build, so
  one glance at the TV proves the bytes running are the ones you just
  compiled. `Ctrl+Shift+B` builds it, pushes it, verifies it and runs it on
  real hardware.

### .NET library

- 📦 **[NextSync Listener for .NET](extra/NextSyncListener/README.md)** — the
  PC half of the `.sync5 -listen` Remote Explorer protocol as a C# class
  library (`net45` + `netstandard2.0`: a .NET Framework 4.5 app and a .NET 8
  app can both use it), ported from the app's own listener worker. Wait for
  a Next, then list, get and put with the dot's framing and retries,
  mkdir/rmdir/rm/rename, drives, free space, the version ident, CRC-32
  computed on the Next, release, quit. Ships with each release as
  `NextSyncListener-<tag>.zip` and on NuGet as `NextSyncListener`; proven
  against an in-process fake Next and, for the handshake, listing and
  status ops, on a real Next (put, get and CRC are not hardware-tested
  yet). API reference and quick starts for both frameworks:
  [NextSync .NET library](https://github.com/jclauzel/ZX-Next-Unite/wiki/NextSync-.NET-library).

## License

Released under the **MIT** license (see [LICENSE](LICENSE)). Built on
**PySide6** (Qt for Python, LGPL v3) and optionally **pygame-ce** (LGPL v2.1),
[itch-dl](https://github.com/DragoonAethis/itch-dl) by Dragoon Aethis (MIT),
[Flask](https://flask.palletsprojects.com/) by the Pallets team (BSD-3-Clause),
the web server that powers the NextSync HTTP bridge, and
[Send2Trash](https://github.com/arsenetar/send2trash) by Andrew Senetar and
contributors (BSD-3-Clause), which sends locally-deleted files to the system
Recycle Bin / Trash.

Provenance and license details for every third-party component — including
NextSync (Jari Komppa, Unlicense), HDFM-Gooey (em00k), hdfmonkey (GPL v3),
CSpect and MAME — are in
[THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md).

## Legal disclaimer — third-party content

> **The author of ZX-Next-Unite does NOT distribute any files, ROMs, games, demos, graphics, music, or any other content obtained through the GetIt, ZXDB, or zxArt integrations.**

All content is served exclusively by the respective third-party services listed above. ZX-Next-Unite acts solely as a frontend client that queries their public APIs and downloads files directly from the URLs those APIs return.

**It is the sole responsibility of the end user to ensure that any content they download or use through this application complies with the applicable copyright, licensing, and legal requirements in their jurisdiction.**

If in doubt, consult the terms of service of the relevant platform and seek appropriate legal advice before downloading or using any content.

The first time you open the GetIt, ZXDB, or zxArt pane, the application will display this disclaimer and ask you to acknowledge it. You can dismiss the dialog to continue using the pane; the dialog will reappear on the next visit until you check *"I agree and understand. Do not show this message again"*, at which point your acknowledgement is saved to `hdfg.cfg` and the dialog will not be shown again.
