"""Shared constants, data tables and pure helpers for zx-next-unite.

Extracted from zx-next-unite.py to reduce the size of the main module.
Contains no GUI/window logic — only configuration constants, lookup
tables, small pure helpers and the zxArt language state."""

import io
import logging
import os
import platform
import re
import secrets
import shutil
import stat
import string
import struct
import subprocess
import sys
import tarfile
import zipfile
from array import array as _array
from collections import namedtuple as _namedtuple
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
# The MCP server's defaults live with the server (zxnu_mcp is stdlib-only,
# so this import pulls in nothing): one spelling for the port the Settings
# box, the restore and the stdio shim all mean.
from zxnu_mcp import MCP_DEFAULT_PORT  # noqa: F401  (re-exported by the star import)


ZX_NEXT_UNITE_VERSION = "9.7.88"
# Version of the bundled NextSync .sync5 dotN command (nextsync/sync/server/
# dot/syncdev, also attached to GitHub releases as the "sync5" asset). MUST be
# kept in sync with the banner in nextsync/sync/z88dk/nextsync.c ("NextSync
# X.Y Clauzel/Komppa") whenever the dot is rebuilt with a version bump: the
# startup dotN-updated advisory compares this against the dotn_last_version
# persisted in hdfg.cfg, so the user is told to refresh the copy on their
# Next (which the app cannot deploy automatically).
ZX_NEXT_UNITE_DOTN_VERSION = "5.9.19"
# Self-update check (Settings toggle, default on): the app's own releases.
ZXNU_GITHUB_LATEST_RELEASE_API = "https://api.github.com/repos/jclauzel/ZX-Next-Unite/releases/latest"
# Per-tag lookup: the remote .sync5 self-update fetches THIS app version's
# release (whose 'sync5' asset CI byte-copied from the checked-in dotN),
# never whatever happens to be latest.
ZXNU_GITHUB_RELEASE_TAG_API = "https://api.github.com/repos/jclauzel/ZX-Next-Unite/releases/tags/{tag}"
ZXNU_GITHUB_RELEASES_PAGE = "https://github.com/jclauzel/ZX-Next-Unite/releases"
# Set to False to hide all Download / Send to SD Card / Send via NextSync
# buttons and context-menu actions for the respective pane.
ZX_NEXT_UNITE_ZXDB_ENABLE_DOWNLOAD_BUTTONS  = False
ZX_NEXT_UNITE_ZXART_ENABLE_DOWNLOAD_BUTTONS = False
ZX_NEXT_UNITE_SHOW_ZXDB_PANE = True
ZX_NEXT_UNITE_SHOW_ZXART_PANE = True

ZX_NEXT_UNITE_ICON_IMAGE_FILE = "zx-next-unite.png"
ZX_NEXT_UNITE_VERBOSE_LOG_MODE = False
ZX_NEXT_UNITE_UI_SIZE_MULTIPLIER = 1
ZX_NEXT_UNITE_UI_WIDTH = 900 * ZX_NEXT_UNITE_UI_SIZE_MULTIPLIER
ZX_NEXT_UNITE_UI_HEIGTH = 650 * ZX_NEXT_UNITE_UI_SIZE_MULTIPLIER
# ── Per-user data root ───────────────────────────────────────────────────────
# EVERYTHING the app writes — hdfg.cfg, the rotating/crash logs and the whole
# downloads/ tree (which all emulator/hdfmonkey detection is rooted in: the
# itch.io CSpect walk, downloads/hdfmonkey/<platform>/, downloads/mame/) —
# resolves through this ONE root so config, downloads and detection can never
# point at different places. zxnu_main.py's early logging block mirrors this
# resolution in _zxnu_early_state_dir() (it must run before heavy imports);
# keep the two in sync.

def _zxnu_migrate_legacy_state(root):
    """One-time move of state a pre-data-root pipx install (9.1.9) left next
    to the launcher script (e.g. ~/.local/bin): hdfg.cfg and downloads/ move
    into *root* when *root* has none yet. Logs are left behind (disposable);
    every move is best-effort."""
    legacy_dir = os.path.dirname(os.path.abspath(sys.argv[0]))
    if os.path.normcase(legacy_dir) == os.path.normcase(root):
        return
    for name in ("hdfg.cfg", "downloads"):
        src = os.path.join(legacy_dir, name)
        dst = os.path.join(root, name)
        if os.path.exists(src) and not os.path.exists(dst):
            try:
                shutil.move(src, dst)
                logging.info(f"data root: migrated {src} -> {dst}")
            except (OSError, shutil.Error):
                logging.exception(
                    f"data root: could not migrate {src} to {dst}")


def _zxnu_compute_data_root():
    """Resolve where per-user state lives.

    1. ``ZX_NEXT_UNITE_HOME`` env var — explicit override (power users,
       tests, USB-stick setups).
    2. Frozen (PyInstaller) build — the executable's directory: the portable
       layout every existing install already uses.
    3. ``ZX_NEXT_UNITE_MODE=installed`` (set by the PyPI entry point,
       zxnu_app.main) — the platform's per-user app-data dir:
       ``%APPDATA%\\zx-next-unite`` / ``~/Library/Application Support/zx-next-unite``
       / ``$XDG_DATA_HOME|~/.local/share/zx-next-unite``. Deliberately ONE
       root (not split config/cache) so settings + downloads travel together.
    4. Otherwise (source checkout / the zx-next-unite.py shim) — the launched
       script's directory, exactly as always.
    """
    override = os.environ.get("ZX_NEXT_UNITE_HOME", "").strip()
    if override:
        root = os.path.abspath(os.path.expanduser(override))
        try:
            os.makedirs(root, exist_ok=True)
        except OSError:
            logging.exception(f"data root: cannot create {root}")
        return root
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    if os.environ.get("ZX_NEXT_UNITE_MODE", "").strip().lower() == "installed":
        if sys.platform == "win32":
            base = os.environ.get("APPDATA") or os.path.expanduser("~")
        elif sys.platform == "darwin":
            base = os.path.expanduser("~/Library/Application Support")
        else:
            base = (os.environ.get("XDG_DATA_HOME", "").strip()
                    or os.path.expanduser("~/.local/share"))
        root = os.path.join(base, "zx-next-unite")
        try:
            os.makedirs(root, exist_ok=True)
            _zxnu_migrate_legacy_state(root)
        except OSError:
            logging.exception(f"data root: cannot create {root}")
        return root
    return os.path.dirname(os.path.abspath(sys.argv[0]))


ZXNU_DATA_ROOT = _zxnu_compute_data_root()

# The folder the app was STARTED from - the working directory at import, which
# is as early as anything can read it. Nothing in the app calls os.chdir, but
# it is captured once anyway so a later caller can never ask the wrong folder.
# It is the first-run default NextSync sync root (9.7.52, see
# default_nextsync_sync_root): Jari Komppa's original NextSync server synced
# the folder it was started in, and the shipped syncignore defaults
# (IGNOREFILE_DEFAULT_CONTENT) still carry that heritage.
try:
    ZXNU_START_DIR = os.getcwd()
except OSError:                       # the folder it was started in is gone
    ZXNU_START_DIR = ""

ZX_NEXT_UNITE_CONFIG_FILE_NAME = os.path.join(ZXNU_DATA_ROOT, "hdfg.cfg")
# Debounce window (ms) for the NextSync "prepare" file scan: rapid explorer
# selection changes are coalesced so the recursive scan runs once after settling.
NEXTSYNC_PREPARE_DEBOUNCE_MS = 300

# The merged transfer tab (9.7.38). "TOOL: SD Card Utility" and
# "TOOL: NextSync" used to be two sibling main tabs; they are one tab now,
# whose sub-tab bar carries the SD Card Utility beside the two NextSync
# experiences. The two old constants survive ONLY as the identities the
# legacy-config migration and the wizard's tour steps address the SD Card
# and NextSync sub-tabs by - nothing adds a main tab under them any more.
# The '&&' is a literal ampersand, not a typo: Qt reads a single '&' in a tab
# label as a mnemonic marker and strips it from what is drawn (measured - the
# tab read "Transfer tools (SD card  NextSync)"). It is escaped HERE rather
# than at the addTab call because tabText() hands back exactly what was set,
# so every `tabText(i).startswith(THIS)` dispatch has to compare against the
# same escaped spelling. Use ..._TRANSFER_PLAIN for anything shown to a human
# outside a tab label.
ZX_NEXT_UNITE_TAB_TITLE_TRANSFER = "Transfer tools (SD card && NextSync)"
ZX_NEXT_UNITE_TAB_TITLE_TRANSFER_PLAIN = (
    ZX_NEXT_UNITE_TAB_TITLE_TRANSFER.replace("&&", "&"))
ZX_NEXT_UNITE_TAB_TITLE_GOOEY = "TOOL: SD Card Utility"
ZX_NEXT_UNITE_TAB_TITLE_NEXTSYNC = "TOOL: NextSync"
ZX_NEXT_UNITE_TAB_TITLE_NEXTSYNC_SYNCON = "NextSync - Sync ON"
ZX_NEXT_UNITE_TAB_TITLE_GETIT = "🌍 GetIt"
ZX_NEXT_UNITE_TAB_TITLE_ZXDB  = "🌍 ZXDB/ZXinfo.dk"
ZX_NEXT_UNITE_TAB_TITLE_ZXART = "🌍 ZXArt.ee"
ZX_NEXT_UNITE_TAB_TITLE_FAVORITES = "🌍 ♥ Favorites"
ZX_NEXT_UNITE_TAB_TITLE_ALLINONE  = "🌍 Unite!"
ZX_NEXT_UNITE_TAB_TITLE_ITCHIO    = "🌍 itch.io"

# Sub-tab indices of the merged Transfer tools tab's QTabBar
# (host.nextsync_mode_tabs). The bar predates the merge and carried just the
# two NextSync experiences at 0/1; the SD Card Utility took index 0 in
# 9.7.38 and pushed both along, so EVERY historical "currentIndex() == 0
# means Remote Explorer" test had to be renumbered. They are named here
# rather than spelled as literals precisely so the next insertion is a
# one-line change instead of another hunt through five modules.
TRANSFER_SUBTAB_SDCARD  = 0
TRANSFER_SUBTAB_REMOTE  = 1
TRANSFER_SUBTAB_CLASSIC = 2
# Persisted tokens for SETTING_TRANSFER_SUBTAB. Stored as WORDS, not the
# indices above: the index is a layout detail that has already moved once,
# and a saved "1" that silently changes meaning is exactly the migration
# bug this merge had to fix for the main tab bar.
TRANSFER_SUBTAB_TOKENS = {
    TRANSFER_SUBTAB_SDCARD:  "sdcard",
    TRANSFER_SUBTAB_REMOTE:  "remote",
    TRANSFER_SUBTAB_CLASSIC: "classic",
}
TRANSFER_SUBTAB_BY_TOKEN = {v: k for k, v in TRANSFER_SUBTAB_TOKENS.items()}
# The third sub-tab's title. It read "Classic sync" until 9.7.80, which
# renamed it and HID it by default (SETTING_LEGACY_NEXTSYNC_TAB): the one-way
# NextSync push is the legacy road, and a tab called "Classic" beside the
# Remote Explorer read as an equal choice. The index, the "classic" token and
# every TRANSFER_SUBTAB_CLASSIC name keep their spelling - saved cfgs carry
# the token.
TRANSFER_SUBTAB_LEGACY_TITLE = "🔄 Legacy NextSync"


def transfer_relisten_allowed(subtab_index, last_experience="remote"):
    """May the Remote Explorer listen server restart itself after a Next
    hung up, with the sub-tab bar at *subtab_index*?

    Only the user CHOOSING Classic says no. Before 9.7.51 this was
    `index == TRANSFER_SUBTAB_REMOTE`, the pre-merge meaning of index 0, so a
    Next hanging up while the user was on the SD Card page - launching
    CSpect, for one - never got its listener back. The SD Card page leaves
    the NextSync experience as it was, so there the answer is the experience
    last shown (*last_experience*, ``"remote"`` or ``"classic"``).
    """
    if subtab_index == TRANSFER_SUBTAB_REMOTE:
        return True
    if subtab_index == TRANSFER_SUBTAB_SDCARD:
        return last_experience != "classic"
    return False


def migrate_legacy_tab_index(legacy, remote_explorer_pref=False):
    """Map a PRE-9.7.38 saved main-tab index onto the current tab bar.

    Returns ``("transfer", <sub-tab token>)`` when the saved index named one
    of the two tabs that merged, or ``("index", n)`` for any other tab.

    Back then index 0 was "TOOL: SD Card Utility" and index 1 "TOOL:
    NextSync". They are one tab now, so both map to it - index 1 choosing the
    NextSync experience from *remote_explorer_pref*, which is what
    SETTING_NEXTSYNC_REMOTE_EXPLORER has always recorded - and every tab from
    index 2 up has moved exactly ONE to the left.

    That -1 is exact, not approximate, whichever optional tabs (itch.io,
    Alien Floyd's, zxArt, ZXDB, Favorites) happened to be present when the
    value was written: every one of them is inserted RELATIVE to a neighbour
    it finds by ``indexOf`` or by title, never at an absolute index, so
    removing one tab from the front shifts the whole remainder uniformly and
    preserves their order. A negative index is nonsense from a corrupt cfg
    and is reported as ``("index", -1)`` for the caller to reject.
    """
    try:
        legacy = int(legacy)
    except (TypeError, ValueError):
        return ("index", -1)
    if legacy < 0:
        return ("index", -1)
    if legacy == 0:
        return ("transfer", "sdcard")
    if legacy == 1:
        return ("transfer", "remote" if remote_explorer_pref else "classic")
    return ("index", legacy - 1)

GETIT_BASE_URL = "https://zxnext.uk"
GETIT_USER_AGENT = f"ZX-Next-Unite/{ZX_NEXT_UNITE_VERSION}"
GETIT_PAGE_SIZE = 18

# ── GetIt curated starter pack ──────────────────────────────────────────
# The "fill my card" day-one selection: hand-picked modern homebrew from
# the GetIt catalogue (zxnext.uk). Rights-clean by construction — GetIt
# only hosts freely-distributable software. Each entry is
# (getit_id, title); resolution (getit_resolve_starter_pack in
# zxnu_api.py) matches the id first and falls back to the title, so a
# re-uploaded entry (which gets a new id) keeps working as long as its
# title survives, and a retired one is skipped with a note.
GETIT_STARTER_PACK = (
    ("efb3aa", "Sonic Spectrum Next"),
    ("e4df40", "Bubble Booble Next"),
    ("b6f7a0", "Wonderful Dizzy"),
    ("80d2bf", "Operation Jeff"),
    ("285bd1", "Wonderland"),
    ("41c6b6", "Corrupt"),
    ("8e80bf", "The Scholar"),
    ("7ac71b", "Celeste (remake)"),
    ("b45c2f", "Bean Bros"),
    ("f2ed27", "Trainyard Express"),
    ("d3a56f", "Bubble Gum Bros"),
    ("ddd93f", "Vradark's Revenge [DEMO]"),
    ("ab34fd", "Delta's Shadow Demo"),
    ("356611", "Crowley's World Tour"),
    ("5937d2", "Scramble"),
    ("44cfed", "PacNext"),
    ("f7c929", "Go Mummy!"),
    ("0b4c6b", "DougieDo"),
    ("1bb38c", "Galaxy of Errors"),
    ("5a8574", "BaSoko"),
)
# Destination folder inside the loaded disk image (one sub-folder per
# title is created underneath).
GETIT_STARTER_PACK_IMAGE_DIR = "/games/StarterPack"

# Minimum number of characters required before a keyword search is accepted.
SEARCH_MIN_CHARS = 3

# ZXInfo moved to v5 and is retiring v3 (the API's author gave notice in
# August 2026). The rename is not cosmetic: v3's "games" became "entries",
# and v5 answers an UNKNOWN PATH WITH HTTP 200 and the plain-text body
# "Hello World! api-v5 catch all ...". So a wrong path does not 404 - it
# succeeds and returns a string where JSON was expected. Every mapping in
# this app was verified against the live API by comparing RESULT SETS, not
# status codes; see zxdb_fetch_json for the v3 -> v5 table.
ZXDB_BASE_URL = "https://api.zxinfo.dk/v5"
# Magazines never made it to v5 - /v5/magazines/{name} is a catch-all, and
# the documents live in a separate Elasticsearch index from entries, so no
# /entries route reaches them. v4 carries them, byte-identical to v3
# (same _index, _id, _score and issue list), and is what zxinfo.dk's own
# frontend uses. One endpoint, one base URL, kept apart so it is obvious.
ZXDB_MAGAZINES_BASE_URL = "https://api.zxinfo.dk/v4"
ZXDB_USER_AGENT = f"ZX-Next-Unite/{ZX_NEXT_UNITE_VERSION}"
ZXDB_PAGE_SIZE = 20

ZXART_BASE_URL = "https://zxart.ee/api"
ZXART_USER_AGENT = f"ZX-Next-Unite/{ZX_NEXT_UNITE_VERSION}"
ZXART_PAGE_SIZE = 20

# itch.io — optional tab driven by the 'itch-dl' package. Browsing uses the
# public itch.io API directly (api.itch.io) with the user's personal API key;
# the actual install/download of a collection item is delegated to itch-dl.
ITCH_API_BASE = "https://api.itch.io"
ITCH_USER_AGENT = f"ZX-Next-Unite/{ZX_NEXT_UNITE_VERSION}"
ITCH_PAGE_SIZE = 30
# Canonical itch.io page for CSpect (Mike Dailly's emulator). The startup
# update check builds a minimal game dict from this URL to look up the account's
# owned CSpect download key and the newest available build (see
# zxnu_itchio.latest_cspect_upload / install_cspect_update).
CSPECT_ITCH_URL = "https://mdf200.itch.io/cspect"
# Canonical itch.io page for ZX Next Remote (the user's own project). Its
# startup update check and the Settings link both use it; the author/slug
# parsed from it (jclauzel/zxnextremote) is also the downloads/itchio
# folder every fetched build lands under - the layout the future
# send-via-NextSync automation will read.
ZXNEXTREMOTE_ITCH_URL = "https://jclauzel.itch.io/zxnextremote"
# The QL port (QLNextRemote, a Sinclair QL job that seats itself as a
# 'qlnextremote' listener): its own itch.io page, and so its own
# downloads/itchio/jclauzel/qlnextremote folder for fetched packages.
QLNEXTREMOTE_ITCH_URL = "https://jclauzel.itch.io/qlnextremote"
# Safety bound on how many API pages the owned-games / collection / library
# walks will follow. The walks stop naturally on the last (short) page; this is
# only a runaway guard. Set high so large libraries (a user with 1000s of
# purchases or a big collection) load in full rather than being truncated.
ITCH_MAX_PAGES = 1000

# AllInOne pane aggregates results from GetIt + ZXDB + zxArt (+ itch.io when a
# key is configured). Paging is applied client-side on the merged result list.
ALLINONE_PAGE_SIZE = GETIT_PAGE_SIZE + ZXDB_PAGE_SIZE + ZXART_PAGE_SIZE

# Caps how many gallery thumbnail/asset fetches do their HTTP + image-decode
# work at once (enforced by a semaphore). A full Unite! page can have ~58 cells,
# each kicking off an image (and sometimes a metadata) fetch; letting them all
# run simultaneously starves the UI thread (Python GIL) and floods the remote
# servers, hanging the UI on Latest/Random. High enough to download several in
# parallel, low enough to keep the UI responsive. Tune up for faster bulk loads,
# down for a smoother UI.
GALLERY_THUMB_FETCH_WORKERS = 16


# Legacy single-platform Windows build (kept only as a manual fallback URL in
# messages). The pre-compiled binary it ships has a known bug (issue #50), so the
# in-app auto-download now uses HDF_MONKEY_JJJS_URL below instead.
HDF_MONKEY_WINDOWS_URL = "https://uto.speccy.org/downloads/hdfmonkey_windows.zip"

# Current in-app auto-download source for hdfmonkey: a jjjs-packaged release that
# bundles fixed builds for every platform (windows-64 / linux-musl / macos-intel
# / macos-mn). The forum attachment is served by id; the session token (sid) in a
# copy-pasted browser link expires, so we deliberately omit it. The archive is a
# zip-inside-a-zip: the outer zip holds a ZipCrypto-encrypted inner zip plus a
# 'password.txt' whose contents (currently "jjjs") unlock it. See
# extract_hdfmonkey_from_jjjs_zip().
HDF_MONKEY_JJJS_URL = "https://www.specnext.com/forum/download/file.php?id=1159"
HDF_MONKEY_JJJS_ZIP_PASSWORD = b"jjjs"
# File name the in-app auto-download saves the jjjs archive under (inside the
# top-level downloads folder). Also the name the manual-fallback message suggests
# so find_hdfmonkey_jjjs_zip_in_downloads re-discovers a hand-placed copy.
HDF_MONKEY_JJJS_ZIP_FILENAME = "hdfmonkey_jjjs.zip"

# OpenAL 1.1 runtime (Windows only) — CSpect needs it for sound there. The
# official installer ships zipped (oalinst.zip -> oalinst.exe); running the exe
# triggers Windows' own UAC elevation prompt via its manifest, so the app never
# needs to run elevated itself. See is_openal_installed() /
# extract_oalinst_from_zip() below and the offer chain in zxnu_emulator_ops.
OPENAL_WEBSITE_URL = "https://www.openal.org/"
OPENAL_DOWNLOAD_URL = "https://www.openal.org/downloads/oalinst.zip"
OPENAL_INSTALLER_ZIP_FILENAME = "oalinst.zip"
OPENAL_INSTALLER_EXE_FILENAME = "oalinst.exe"

SETTING_HDDFILE = "hddffile"
SETTING_EXPLORERPATH = "explorerpath"
# Remembered folders of the SD Card tab's local path box (9.7.22):
# '|'-delimited, most-recent-first, each canonical (forward slashes, no
# trailing '/'), capped at MAX_PATH_HISTORY. The image box's twin is
# SETTING_IMAGE_HISTORY; the Remote Explorer's is the key below.
SETTING_EXPLORERPATH_HISTORY = "explorerpath_history"
# Last target folder inside the loaded SD-card image (the disk image explorer's
# path box); restored after the startup image load when it still exists.
SETTING_IMAGE_EXPLORERPATH = "image_explorerpath"
SETTING_SCREENSIZE = "screensize"
SETTING_SOUND = "sound"
SETTING_VSYNC = "vsync"
SETTING_HERTZ = "hertz"
SETTING_JOYSTICK = "joy"
SETTING_MOUSE = "mouse"
SETTING_CUSTOM = "custom"
SETTING_ESC = "esc"                                                # combo index into CSPECT_ESC (ESC-exit disable on/off; default 1 = on, passes -esc)
SETTING_MAME_COMMAND_LINE_PARAMETERS = "mame_command_line_parameters"
SETTING_MAME_ROM_CHOICE              = "mame_rom_choice"            # MAME system/ROM, e.g. "tbblue" (default)
SETTING_MAME_UPDATE_CHECK            = "mame_update_check"          # "false" => skip the startup MAME update check (default on)
SETTING_MAME_INSTALLED_TAG           = "mame_installed_tag"         # GitHub release tag of the MAME build installed via the app (e.g. "mame0272")
SETTING_MAME_ASPECT                  = "mame_aspect"               # combo index into MAME_ASPECT (display aspect ratio, e.g. 2:1 / 1:1)
SETTING_MAME_SOUND                   = "mame_sound"                # combo index into MAME_SOUND (audio on/off)
SETTING_MAME_MOUSE                   = "mame_mouse"                # combo index into MAME_MOUSE (mouse capture on/off)
SETTING_MAME_JOYSTICK                = "mame_joystick"             # combo index into MAME_JOYSTICK (joystick input on/off)
SETTING_MAME_ESC                     = "mame_esc"                  # combo index into MAME_ESC (ESC-exit disable on/off; default 1 = on, passes -confirm_quit)
SETTING_MAME_RS232_ESP               = "mame_rs232_esp"            # bool: RS232 ESP emulation for MAME - start the espemu AT proxy and pass -rs232_esp/-bitb at launch (default off)
SETTING_MAME_RS232_ESP_PORT          = "mame_rs232_esp_port"       # TCP port the espemu proxy listens on for MAME's -bitb socket (default 2222)
SETTING_MAME_RS232_ESP_VERBOSE       = "mame_rs232_esp_verbose"    # bool: trace espemu commands/traffic into the SD Card log console AND the file log (9.7.35) (default off; rate-limited)
SETTING_MAME_RS232_ESP_IP            = "mame_rs232_esp_ip"         # IPv4 address the RS232 ESP emulation reports to the emulated Next as its own (AT+CIFSR / AT+CIPSTA?); "" = this PC's primary address (9.7.54)
SETTING_CSPECT_RS232_ESP             = "cspect_rs232_esp"          # bool: RS232 ESP emulation for CSpect - deploy the UARTRS232 plugin beside CSpect.exe, start the same espemu worker and hand the plugin its endpoint at launch (default off, 9.7.58). The port, verbose and IP settings above are shared: there is ONE worker
SETTING_MAME_FLATPAK                 = "mame_flatpak"              # bool (Linux): launch MAME via `flatpak run org.mamedev.MAME` instead of a local binary (default off)
SETTING_MAME_FLATPAK_ROMPATH         = "mame_flatpak_rompath"      # rom directory passed as `-rompath` when launching MAME via Flatpak (default ~/roms)
SETTING_EMULATOR_COLORS              = "emulator_colors"            # JSON {"mame"|"cspect": "#rrggbb"} background tint for BOTH emulator strips and the SD Card tab's Launch buttons (empty = the theme's own look)
SETTING_DISABLE_NO_EMULATOR_TOAST  = "disable_no_emulator_toast"   # bool (default False)
SETTING_NEXTSYNC_EXPLORERPATH = "nextsync_explorerpath"
# Remembered sync roots of the Remote Explorer's local path box (9.7.22),
# same '|'-delimited canonical form as SETTING_EXPLORERPATH_HISTORY. Kept
# DISTINCT from it on purpose: the two panes browse for different reasons,
# and one shared list would drop a sync root into the SD Card tab's box.
SETTING_NEXTSYNC_EXPLORERPATH_HISTORY = "nextsync_explorerpath_history"
# The additional folders the emulator / hdfmonkey detection looks into
# (9.7.73), joined by "|" in priority order - see find_in_search_paths.
SETTING_EMULATOR_SEARCH_PATHS = "emulator_search_paths"
SETTING_NEXTSYNC_SYNCONCE = "nextsync_synconce"
SETTING_NEXTSYNC_ALWAYSSYNC = "nextsync_alwayssync"
SETTING_NEXTSYNC_SLOWTRANSFER = "nextsync_slowtransfer"
# The main tab to reopen on. Stored as the page's `tab_name_private`
# identity since 9.7.38, NOT the raw index it used to be: the index shifted
# by one when the SD Card and NextSync tabs merged, and it was already
# fragile across a session that toggled the optional itch.io or Alien
# Floyd's tab off. A purely numeric value is read as a pre-9.7.38 index and
# migrated (see _restore_selected_tab in zxnu_config_io).
SETTING_DEFAULT_TAB_WHEN_OPENING = "default_tab"
# Which sub-tab of the merged Transfer tools tab to reopen on: one of
# TRANSFER_SUBTAB_TOKENS' values. Kept SEPARATE from
# SETTING_NEXTSYNC_REMOTE_EXPLORER, which still means "the NextSync
# experience is Remote Explorer" - a user parked on the SD Card sub-tab
# must still return to the NextSync experience they last chose, so both
# facts have to survive independently.
SETTING_TRANSFER_SUBTAB = "transfer_subtab"
SETTING_WARN_IMAGE_NEARLY_FULL = "warn_image_nearly_full"
SETTING_NO_PROMPT_ON_DELETION  = "no_prompt_on_deletion"
SETTING_AVAIL_CHECK            = "avail_check"
SETTING_MULTI_SEARCH           = "multi_search"
SETTING_SEARCH_AUTOCOMPLETE    = "search_autocomplete"
SETTING_SEARCH_SORT_MODE       = "search_sort_mode"        # "getit_first" (default) | "mixed" | "classic"
SETTING_CRASH_LOG_ENABLED      = "crash_log_enabled"
SETTING_ZXDB_LAST_MODE         = "zxdb_last_mode"
SETTING_ZXDB_LAST_QUERY        = "zxdb_last_query"
SETTING_ZXART_LAST_MODE        = "zxart_last_mode"
SETTING_ZXART_LAST_QUERY       = "zxart_last_query"
# Explorer/app background colour. Unlike the seven colours below it is not a
# FOREGROUND: it paints the file-explorer view backgrounds and the window
# fill, so a light/classic desktop theme can no longer leave the panes stock
# white under the bright item colours (which are tuned for a dark ground).
SETTING_COLOR_BACKGROUND  = "color_background"
SETTING_COLOR_UP_DIRECTORY = "color_up_directory"
SETTING_COLOR_DIR_NAME    = "color_dir_name"
SETTING_COLOR_DIR_TYPE    = "color_dir_type"
SETTING_COLOR_FILE_NAME   = "color_file_name"
SETTING_COLOR_FILE_EXT    = "color_file_ext"
SETTING_COLOR_FILE_SIZE   = "color_file_size"
SETTING_COLOR_GENERAL_TEXT = "color_general_text"   # app-wide Classic-mode text colour
SETTING_COLOR_RETRO_LOG   = "color_retro_log"       # retro (pygame) log console text colour
SETTING_DESKTOP_THEME     = "desktop_theme"     # "automatic" (default) | "dark" | "custom"
SETTING_UI_LANGUAGE       = "ui_language"       # "en" (default) | "es" | "pt" | "pl" | "ru" | "cs" | "fr"
SETTING_IMAGE_HISTORY     = "image_history"
SETTING_BG_OPACITY        = "bg_opacity"
SETTING_BG_IMAGE          = "bg_image"          # "" = Random, else filename (basename only)
SETTING_CONTENT_DISCLAIMER_AGREED = "content_disclaimer_agreed"
# Onboarding Wizard assistant (zxnu_wizard.py): "false" => hidden (default
# shown), whether the first-run introduction has already been played, and
# the speech-bubble font size in px ("" => the built-in default).
SETTING_WIZARD_ENABLED     = "wizard_enabled"
SETTING_LEGACY_NEXTSYNC_TAB = "legacy_nextsync_tab"  # "true" => the Transfer tools tab shows its third sub-tab, Legacy NextSync (the one-way push, "Classic sync" until 9.7.80); default off = hidden, unset means off (legacy_nextsync_tab_enabled; 9.7.80)
SETTING_SETTINGS_ADVANCED  = "settings_advanced"  # "true" => the Settings tab shows EVERY row; default off = Basic, the rows most people need (SETTINGS_BASIC_ROWS in zxnu_settings_pane; 9.7.63)
SETTING_WIZARD_INTRO_SHOWN = "wizard_intro_shown"
SETTING_WIZARD_FONT_SIZE   = "wizard_font_size"
# "true" once Wizzy has made his one-time image-loaded starter-pack offer.
SETTING_WIZARD_SP_OFFERED  = "wizard_starterpack_offered"
SETTING_NEXTSYNC_SEND_CONFLICT = "nextsync_send_conflict"   # "prompt" (default) | "overwrite" | "ignore"
# NextSync HTTP bridge (zxnu_http_bridge): a self-hosted Flask web server that
# republishes the Remote Explorer's -listen session as HTTP routes, so a Next
# with the .http dot command (port 80, no TLS) can drive the connected Next's
# file system. Off by default; when enabled the server starts with the app.
SETTING_NEXTSYNC_HTTP_BRIDGE   = "nextsync_http_bridge"     # "true"/"false" (default false)
SETTING_NEXTSYNC_HTTP_PORT     = "nextsync_http_port"       # int, default 80 (.http's default)
SETTING_NEXTSYNC_HTTP_CONNECTION_LIMIT = "nextsync_http_connection_limit"  # int, default 1 (serial -listen session)
# Optional bearer-token protection for the HTTP bridge. When enabled the bridge
# answers a request only if it carries the ZXNEXTUNITE-BRIDGE-TOKEN header equal
# to the persisted token; otherwise it returns HTTP 401. Off by default.
SETTING_NEXTSYNC_HTTP_VERBOSE = "nextsync_http_verbose"  # "true"/"false" (default false): trace every bridge request
SETTING_NEXTSYNC_HTTP_TOKEN_ENABLED = "nextsync_http_token_enabled"  # "true"/"false" (default false)
SETTING_NEXTSYNC_HTTP_TOKEN         = "nextsync_http_token"          # the shared secret (alphanumeric)
# HTTP header the bridge reads the shared secret from (kept here so the app,
# the bridge and nextsync5 all agree on one spelling).
NEXTSYNC_BRIDGE_TOKEN_HEADER = "ZXNEXTUNITE-BRIDGE-TOKEN"


def generate_bridge_token(length=64):
    """A fresh cryptographically-random alphanumeric bridge token (letters +
    digits). Used for the HTTP bridge's optional bearer-token protection."""
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


# MCP server (zxnu_mcp / zxnu_mcp_ops, 9.7.57): a loopback Streamable-HTTP
# endpoint speaking the Model Context Protocol, so an AI agent (Claude Code,
# Claude Desktop, ...) can drive the app - load images, put files, start
# MAME/CSpect, start the listener, push files to a seated Next. Off by
# default; when enabled the server starts with the app. The optional bearer
# token is the HTTP bridge's rule (generate_bridge_token mints it too).
SETTING_MCP_SERVER        = "mcp_server"          # "true"/"false" (default false)
SETTING_MCP_PORT          = "mcp_port"            # int, default MCP_DEFAULT_PORT (2050)
SETTING_MCP_TOKEN_ENABLED = "mcp_token_enabled"   # "true"/"false" (default false)
SETTING_MCP_TOKEN         = "mcp_token"           # the shared secret (alphanumeric)


def mcp_server_enabled(cfg):
    """Settings 'Enable MCP server' (9.7.57), default OFF: only an explicit
    true/1/yes/on starts a server that lets another process drive the app."""
    v = cfg.get(SETTING_MCP_SERVER, "") if cfg else ""
    return str(v or "").strip().lower() in ("true", "1", "yes", "on")


def mcp_server_port(cfg):
    """The MCP server's TCP port: the saved value when it is a valid port,
    else MCP_DEFAULT_PORT (a never-saved key is "", an edited cfg may hold
    anything)."""
    try:
        port = int((cfg.get(SETTING_MCP_PORT) if cfg else "") or MCP_DEFAULT_PORT)
    except (TypeError, ValueError):
        return MCP_DEFAULT_PORT
    return port if 1 <= port <= 65535 else MCP_DEFAULT_PORT


def mcp_token_enabled(cfg):
    """Settings 'Require bearer token' of the MCP server, default OFF."""
    v = cfg.get(SETTING_MCP_TOKEN_ENABLED, "") if cfg else ""
    return str(v or "").strip().lower() in ("true", "1", "yes", "on")


# CSpect's OWN MCP server (CSpect 4.2.0+: "-mcp[=port]"; 9.7.57). Settings ->
# "Start CSpect with its MCP server" makes launch_cspect add "-mcp=<port>" to
# the command line, so an agent can drive the app through this MCP server AND
# the emulator through CSpect's, each on its own port, at the same time. The
# port is always given: CSpect's own default is not documented, and two
# servers on one PC must be told apart by number.
SETTING_CSPECT_MCP      = "cspect_mcp"        # "true"/"false" (default false)
SETTING_CSPECT_MCP_PORT = "cspect_mcp_port"   # int, default CSPECT_MCP_DEFAULT_PORT
CSPECT_MCP_DEFAULT_PORT = 2051                # next to this app's 2050; 2048 NextSync, 2222 espemu


def cspect_mcp_enabled(cfg):
    """Settings 'Start CSpect with its MCP server', default OFF."""
    v = cfg.get(SETTING_CSPECT_MCP, "") if cfg else ""
    return str(v or "").strip().lower() in ("true", "1", "yes", "on")


# ── CSpect updates the account cannot install (9.7.58) ──────────────────
# CSpect's itch.io page also lists builds for a few people only - "Beta",
# "Patreons" and "Builders" uploads are password protected - and the startup
# update check offered them to everybody (reported with
# CSpect4_5_3_0_BuilderPatrons). Settings -> "CSpect - Discard Beta or
# Patreons, Builders updates" drops every upload whose file or version name
# carries one of these words (case-insensitive) before the newest is picked,
# so the newest PUBLIC build is what gets compared and offered.
#
# BOTH spellings of the Patreon builds, on purpose (9.7.80): the page wrote
# "BuilderPatrons" for 4.5.3.0 and "Patreons" for 4.6.0.0, and "patron" is
# not a substring of "patreons" - so with only "patron" listed (9.7.58) the
# setting let CSpect4_6_0_0_Patreons through and the update prompt came up
# with the box ticked.
SETTING_CSPECT_DISCARD_RESTRICTED_UPDATES = "cspect_discard_restricted_updates"   # "true"/"false" (default false)
CSPECT_RESTRICTED_BUILD_WORDS = ("beta", "patron", "patreon", "builder")


def cspect_discard_restricted_updates(cfg):
    """Settings 'CSpect - Discard Beta or Patreons, Builders updates',
    default OFF."""
    v = cfg.get(SETTING_CSPECT_DISCARD_RESTRICTED_UPDATES, "") if cfg else ""
    return str(v or "").strip().lower() in ("true", "1", "yes", "on")


def cspect_build_is_restricted(*names, words=CSPECT_RESTRICTED_BUILD_WORDS):
    """True when any of *names* (an upload's file name, its version name)
    carries one of *words*, case-insensitively and anywhere in it - a
    substring on purpose: the page writes "BuilderPatrons", "Patreons",
    "builders", "BETA2" as it pleases."""
    for name in names:
        low = str(name or "").lower()
        if any(str(word).lower() in low for word in words if word):
            return True
    return False


def cspect_rs232_esp_enabled(cfg):
    """Settings 'RS232 ESP Emulation (CSpect)', default OFF (9.7.58)."""
    v = cfg.get(SETTING_CSPECT_RS232_ESP, "") if cfg else ""
    return str(v or "").strip().lower() in ("true", "1", "yes", "on")


def mame_rs232_esp_enabled(cfg):
    """Settings 'RS232 ESP Emulation (Mame)', default OFF - the decoder the
    post-install offer reads (9.7.63); launch_mame and the config restore
    keep their inline reads of the same key."""
    v = cfg.get(SETTING_MAME_RS232_ESP, "") if cfg else ""
    return str(v or "").strip().lower() in ("true", "1", "yes", "on")


def settings_advanced_enabled(cfg):
    """Settings tab Basic / Advanced switch (9.7.63), default OFF = Basic:
    only an explicit true shows every row."""
    v = cfg.get(SETTING_SETTINGS_ADVANCED, "") if cfg else ""
    return str(v or "").strip().lower() in ("true", "1", "yes", "on")


def legacy_nextsync_tab_enabled(cfg):
    """Settings 'Enable legacy NextSync tab' (9.7.80), default OFF: the
    one-way Legacy NextSync sub-tab (the former "Classic sync") shows only on
    an explicit true. A key never saved - a new user, or a cfg written before
    9.7.80 - means OFF, on purpose: the Remote Explorer is the way in."""
    v = cfg.get(SETTING_LEGACY_NEXTSYNC_TAB, "") if cfg else ""
    return str(v or "").strip().lower() in ("true", "1", "yes", "on")


def cspect_mcp_port(cfg):
    """The port CSpect's MCP server is asked for: the saved value when it is
    a valid port, else CSPECT_MCP_DEFAULT_PORT."""
    try:
        port = int((cfg.get(SETTING_CSPECT_MCP_PORT) if cfg else "") or CSPECT_MCP_DEFAULT_PORT)
    except (TypeError, ValueError):
        return CSPECT_MCP_DEFAULT_PORT
    return port if 1 <= port <= 65535 else CSPECT_MCP_DEFAULT_PORT


def cspect_mcp_argument(enabled, port):
    """The command-line token for CSpect's MCP server: "-mcp=<port>" when
    enabled, "" otherwise. Pure, for the launcher and its test."""
    if not enabled:
        return ""
    try:
        p = int(port)
    except (TypeError, ValueError):
        p = CSPECT_MCP_DEFAULT_PORT
    if not 1 <= p <= 65535:
        p = CSPECT_MCP_DEFAULT_PORT
    return "-mcp=%d" % p


def strip_cspect_mcp_tokens(params):
    """``params`` (the Settings launch-parameters string) without any
    hand-typed "-mcp" / "-mcp=N" token. Applied only while the toggle is ON,
    so the toggle's port rules (a copy typed in the box would otherwise make
    CSpect see two "-mcp" switches); with the toggle off a typed token stays,
    an explicit choice. Whitespace between the surviving tokens is kept."""
    out = []
    for tok in str(params or "").split(" "):
        if tok.lower() == "-mcp" or tok.lower().startswith("-mcp="):
            continue
        out.append(tok)
    return " ".join(out)
SETTING_GALLERY_ANIM_MODE      = "gallery_anim_mode"        # "hover" (default), "timer" or "none"
SETTING_GALLERY_ROWS_PER_PAGE  = "gallery_rows_per_page"    # int 1..10, default 2
SETTING_GALLERY_COLS           = "gallery_cols"             # int: 2 | 4 (default) | 8
SETTING_GALLERY_IMG_SIZE       = "gallery_img_size"         # "small" | "medium" (default) | "large"
SETTING_GALLERY_SLIDESHOW_SECS = "gallery_slideshow_secs"   # int seconds: 5 (default) | 10 | 15 | 30 | 60
SETTING_GETIT_VIEW_MODE        = "getit_view_mode"          # "table" (default) or "gallery"
SETTING_ZXDB_VIEW_MODE         = "zxdb_view_mode"
SETTING_ZXART_VIEW_MODE        = "zxart_view_mode"
SETTING_ZXART_LANGUAGE         = "zxart_language"          # "eng" | "pol" | "spa"
SETTING_FAVORITES              = "favorites"               # JSON list of favorite entries
SETTING_FAVORITES_VIEW_MODE    = "favorites_view_mode"     # "gallery" (default) or "table"
SETTING_ALLINONE_VIEW_MODE     = "allinone_view_mode"      # "gallery" (default) or "table"
SETTING_ALLINONE_PYGAME_MODE   = "allinone_pygame_mode"    # "true" => pygame visualization, else classic
SETTING_NEXTSYNC_PYGAME_MODE   = "nextsync_pygame_mode"    # "true" => retro 8-bit pygame log window on the NextSync tab, else classic list
SETTING_SDCARD_PYGAME_LOG      = "sdcard_pygame_log"       # "true" => retro 8-bit pygame log window on the SD Card utility tab, else classic list
SETTING_SDCARD_SPLITTER        = "sdcard_splitter_sizes"   # "top,bottom" pane heights (px) of the SD Card explorers ⇄ log splitter
SETTING_GETIT_SPLITTER         = "getit_splitter_sizes"    # "top,bottom" pane heights (px) of the GetIt results ⇄ MOTD splitter
SETTING_SDCARD_HSPLITTER       = "sdcard_hsplitter_sizes"  # "left,right" pane widths (px) of the SD Card local ⇄ disk-image explorers splitter (9.7.2)
SETTING_NEXTSYNC_RE_SPLITTER   = "nextsync_re_splitter_sizes"  # "left,right" pane widths (px) of the Remote Explorer local ⇄ Next splitter (9.7.2)
SETTING_NEXTSYNC_RE_LOG_SPLITTER = "nextsync_re_log_splitter_sizes"  # "top,bottom" pane heights (px) of the Remote Explorer explorers ⇄ log splitter (9.7.21)

#: Largest pane size (px) a saved splitter value may claim before it is read
#: as corruption and ignored (9.7.21). No display makes a pane this big, and
#: a number past a C int makes Qt's setSizes raise OverflowError - an
#: ArithmeticError, so the TypeError/ValueError clauses around every restore
#: would let it escape and abandon the rest of that restore.
SPLITTER_MAX_PANE_PX = 100000
SETTING_HELP_PYGAME_LOG        = "help_pygame_log"         # "true" => retro 8-bit pygame console on the "?" Help tab, else classic list
SETTING_RETRO_LOG_FONT_SIZE    = "retro_log_font_size"    # int point size for the retro 8-bit log windows (SD Card + NextSync)
SETTING_GENERAL_FONT_SIZE      = "general_font_size"      # int point size of the application (Qt) font; "" = the platform default (9.7.2)
# ---- the last-look UX set (9.5.14): captured at every save (so the final
# closeEvent save carries the shutdown truth), restored before first paint —
# the user returns to the monitor, window size and explorer layouts they
# left. Column widths are "w1,w2,..." px strings; anything missing or
# garbled leaves Qt's defaults untouched.
SETTING_WINDOW_SCREEN          = "window_screen"           # QScreen.name() the window sat on at shutdown
SETTING_WINDOW_SIZE            = "window_size"             # "WxH" px of the main window at shutdown
SETTING_SDCARD_TREE_COLS       = "sdcard_tree_columns"     # SD Card utility: LOCAL explorer column widths
SETTING_IMAGE_TREE_COLS        = "image_tree_columns"      # SD Card utility: IMAGE explorer column widths
SETTING_RE_LOCAL_COLS          = "re_local_tree_columns"   # Remote Explorer: local pane column widths
SETTING_RE_NEXT_COLS           = "re_next_tree_columns"    # Remote Explorer: Next pane column widths
SETTING_SDCARD_TREE_FONT       = "sdcard_tree_font"        # SD Card utility: LOCAL explorer item font pt (Ctrl+wheel zoom; "" = default)
SETTING_IMAGE_TREE_FONT        = "image_tree_font"         # SD Card utility: IMAGE explorer item font pt (Ctrl+wheel zoom)
SETTING_RE_LOCAL_FONT          = "re_local_tree_font"      # Remote Explorer: local pane item font pt (Ctrl+wheel zoom)
SETTING_RE_NEXT_FONT           = "re_next_tree_font"       # Remote Explorer: Next pane item font pt (Ctrl+wheel zoom)
SETTING_NEXTSYNC_TREE_FONT     = "nextsync_tree_font"      # NextSync Classic sync: local tree item font pt (Ctrl+wheel zoom, 9.7.39)
SETTING_RE_REMOTE_CWDS         = "re_remote_cwds"          # JSON {"ip": "/last/folder"} per connected Next (multi-Next; capped at 24, oldest out)
SETTING_ITCHIO_API_KEY         = "itchio_api_key"          # str: personal itch.io API key (https://itch.io/user/settings/api-keys)
SETTING_SHOW_ITCHIO_TAB        = "show_itchio_tab"         # "false" => hide the itch.io tab (default shown when itch-dl is installed)
SETTING_ITCHIO_VIEW_MODE       = "itchio_view_mode"        # "gallery" (default) or "table"
SETTING_CSPECT_UPDATE_CHECK    = "cspect_update_check"     # "false" => skip the startup itch.io CSpect update check (default on)
SETTING_ZXNEXTREMOTE_UPDATE_CHECK = "zxnextremote_update_check"  # "false" => skip the startup itch.io ZX Next Remote update check (default on)
SETTING_ZXNU_UPDATE_CHECK      = "zxnu_update_check"       # "false" => skip the startup ZX Next Unite GitHub release check (default on)
SETTING_RE_UPDATE_PROMPT       = "re_update_prompt"       # "false" => no toast offering to update an older .sync5 / ZXNR when a Next connects (default on, 9.7.2)
SETTING_SYNC5_IMG_AUTODEPLOY   = "sync5_img_autodeploy"   # "false" => never offer to download + deploy the .sync5 dot into a loaded disk image's /dot (default on, 9.7.8)
SETTING_DELETE_TO_RECYCLE_BIN  = "delete_to_recycle_bin"   # "false" => local explorer deletes are permanent; default on = send to the Recycle Bin (needs Send2Trash)
SETTING_DOTN_LAST_VERSION      = "dotn_last_version"       # bundled .sync5 dotN version last seen by this cfg (drives the "update the dot on your Next" advisory)
SETTING_ZXNR_UPDATE_PATH       = "zxnr_update_path"        # last full Next-side path a ZX Next Remote self-update swapped (Remote Explorer; empty => ZXNR_HOME_DIR + "/zxnextremote-<flavor>.nex", i.e. c:/home/…; 9.7.2)
SETTING_QLNEXTREMOTE_UPDATE_CHECK = "qlnextremote_update_check"  # "true" => check itch.io for a newer QLNextRemote package at startup (default OFF: the QL port's page may still be a draft, and the check needs an API key)
SETTING_QLNR_UPDATE_PATH       = "qlnr_update_path"        # last full QL-side path a QLNextRemote self-update swapped (Remote Explorer; empty => QLNR_HOME_DIR + "/qlnextremote_exe", i.e. W:/HOME/qlnextremote_exe)
# Per-pane item-viewer mode: "true" => open items in the Retro (pygame) viewer
# (renders .txt/instruction pages as a log console), else the Classic Qt viewer.
SETTING_GETIT_ITEM_RETRO       = "getit_item_retro"
SETTING_ZXDB_ITEM_RETRO        = "zxdb_item_retro"
SETTING_ZXART_ITEM_RETRO       = "zxart_item_retro"
SETTING_ITCHIO_ITEM_RETRO      = "itchio_item_retro"
SETTING_FAVORITES_ITEM_RETRO   = "favorites_item_retro"
SETTING_NEXTSYNC_PYGAME_ANIM   = "nextsync_pygame_anim"    # "false" => freeze the starfield in the NextSync retro log (default on)
SETTING_NEXTSYNC_REMOTE_EXPLORER = "nextsync_remote_explorer"  # "true" => reopen the NextSync tab in Remote Explorer view (unset/false = the Legacy NextSync view, which only still applies while SETTING_LEGACY_NEXTSYNC_TAB shows that tab - 9.7.80)
SETTING_NEXTSYNC_RE_AUTOSTART  = "nextsync_re_autostart"   # "true" => start the Remote Explorer '.sync5 -listen' server on startup (default off; needs a sync root)
SETTING_NEXTSYNC_VERIFY_CRC    = "nextsync_verify_crc"     # "false" => skip the post-upload CRC-32 read-back (+ delete-on-mismatch) of Remote Explorer '-listen' puts (default on, 9.7.3)
SETTING_NEXTSYNC_SESSIONS      = "nextsync_sessions"       # "false" => the Remote Explorer '-listen' server seats ONE Next: a newcomer is the same machine dialing back in and replaces the held link (default on = up to RE_MAX_PEERS seats, 9.7.20)
SETTING_NEXTSYNC_DROP_SILENT_NEXT = "nextsync_drop_silent_next"  # "false" => a ZX Spectrum Next seat that dials from another machine keeps the old 620 s silence limit and Disconnect never drops it (default on = gone after NEXT_PEER_SILENCE_LIMIT, 2 min, of silence; Disconnect drops a silent one after ~10 s; 9.7.47). QLNextRemote seats keep their own rule either way
SETTING_RE_MACHINE_NAMES       = "nextsync_re_machine_names"  # JSON {address: friendly name} for the Remote Explorer's machine combo ("10.0.0.185 #1 - N-Go")
SETTING_RE_MACHINE_COLORS      = "nextsync_re_machine_colors"  # JSON {address: "#rrggbb"} tint for the Remote Explorer's machine combo and session tabs (empty = untinted)
SETTING_NEXTSYNC_REMOTE_CWD    = "nextsync_remote_cwd"     # last Next-side folder browsed in the Remote Explorer, restored on reconnect (falls back to "/" if gone)
SETTING_NEXTSYNC_RE_LOCAL_DIR  = "nextsync_re_local_dir"   # the folder the Remote Explorer's LOCAL pane was browsing, reopened on the next build (9.7.62); this is where the pane IS; since 9.7.85 the sync root (SETTING_NEXTSYNC_EXPLORERPATH) follows it, except onto a folder that may not be one (a drive root, the home folder: zxnu_remote_explorer.sync_root_may_not_follow), where the saved root stays
SETTING_NEXTSYNC_RE_LOCAL_SORT = "nextsync_re_local_sort"  # Remote Explorer local pane sort, "<name|size|type>:<asc|desc>" (default "name:asc")
SETTING_NEXTSYNC_RE_NEXT_SORT  = "nextsync_re_next_sort"   # Remote Explorer Next pane sort, "<name|size|type>:<asc|desc>" (default "name:asc")
SETTING_NEXTSYNC_EXTRA_DRIVES  = "nextsync_extra_drives"   # user-declared extra Next drives (e.g. "DE"): the dot only reports C/M/current, extra SD-reader letters are added by hand
SETTING_ALLINONE_PYGAME_ANIM   = "allinone_pygame_anim"    # "false" => disable the Space-Invaders background (default on)
SETTING_ALIEN_FLOYD_BG         = "alien_floyd_bg"          # "true" => pygame-ce "Alien Floyd's" animated background on all tabs (default off)
SETTING_ALIEN_FLOYD_TAB        = "alien_floyd_tab"         # "true" => show the dedicated "Alien Floyd's" tab (default off)
SETTING_ALIEN_FLOYD_HISCORE    = "alien_floyd_hiscore"     # int: legacy single best score (superseded by the table below)
SETTING_ALIEN_FLOYD_HISCORES   = "alien_floyd_hiscores"    # str: "Alien Floyd's" top-5 table, "NAME:SCORE;NAME:SCORE;…"
DEFAULT_ZXART_LANGUAGE         = "eng"
ZXART_LANGUAGE_CHOICES         = (
    ("English", "eng"),
    ("Polish",  "pol"),
    ("Spanish", "spa"),
)
ZXART_LEGAL_STATUS_LABELS = {
    "":            "",
    "unknown":     "Unknown",
    "original":    "Original",
    "rerelease":   "Re-release",
    "adaptation":  "Adaptation",
    "localization": "Localization",
    "mod":         "Modification",
    "crack":       "Cracked",
    "mia":         "Missing in action",
    "corrupted":   "Corrupted",
    "compilation": "Compilation",
    "incomplete":  "Incomplete",
    "demoversion": "Demo version",
    "forbidden":   "Forbidden by author",
    "unreleased":  "Unreleased",
    "recovered":   "Recovered",
    "illegal":     "Illegal",
    "allowed":     "Distribution allowed",
}
ZXART_LEGAL_STATUS_CACHE = dict(ZXART_LEGAL_STATUS_LABELS)
def resource_path(relative_path):
    if hasattr(sys, "_MEIPASS"):
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(os.path.abspath("."), relative_path)

def subprocess_no_window_kwargs(extra_flags=0, gui_app=False):
    """Return subprocess kwargs that prevent a console window from flashing.

    On Windows, command-line tools such as hdfmonkey would otherwise briefly
    pop up a console window every time they run (e.g. when deleting or sending
    a file). Passing CREATE_NO_WINDOW plus a STARTUPINFO with a hidden window
    keeps them invisible. On other platforms this is a no-op. ``extra_flags``
    lets callers OR in additional Windows creation flags (e.g.
    CREATE_NEW_PROCESS_GROUP).

    Set ``gui_app=True`` when launching a *graphical* program (e.g. the MAME
    emulator) rather than a CLI tool. Such a program creates its own top-level
    window and, when it does so with SW_SHOWDEFAULT, inherits the initial
    show-state from ``STARTUPINFO.wShowWindow`` — so the SW_HIDE startupinfo used
    for CLI tools would make the program's own window open *invisible*. For GUI
    apps we therefore still suppress a stray console window (CREATE_NO_WINDOW)
    but leave the show-state alone so the app's window appears normally.
    """
    if platform.system() != "Windows":
        return {}
    CREATE_NO_WINDOW = 0x08000000
    kwargs = {"creationflags": CREATE_NO_WINDOW | extra_flags}
    if not gui_app:
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        kwargs["startupinfo"] = startupinfo
    return kwargs

# ---- CSpect runs in the BACKGROUND (9.7.51) -------------------------------
# launch_cspect (zxnu_emulator_ops) used to start CSpect with a blocking
# subprocess.run on the UI thread, so the whole window sat "Not Responding"
# for as long as CSpect ran. It now starts it with Popen and watches it from a
# reader thread, the way launch_mame always has. These are the pure pieces of
# that, kept here so tests/test_cspect_launch.py can pin them headlessly.
CSPECT_QUICK_EXIT_S = 10.0       # a non-zero exit sooner than this = "did not start"
CSPECT_OUTPUT_TAIL_LINES = 12    # output lines kept for a failure report
CSPECT_OUTPUT_LOG_LINES = 200    # output lines copied to the file log per run

# Exit codes that mean the SHELL could not find the program at all, counted
# only for an exit inside CSPECT_QUICK_EXIT_S. MEASURED on Windows 11 (and
# pinned by tests/test_cspect_launch.py, which re-measures on every run):
# `cmd /c` exits with 1 both for "is not recognized" and for "The system
# cannot find the path specified" - 9009 and 3 are only the %ERRORLEVEL% it
# sets INSIDE the shell, kept here for a cmd build that passes them out. A 1
# is ambiguous (CSpect can exit 1 itself), so cspect_exit_kind only reads it
# as "not found" when the program was not already known to exist. sh answers
# 127 for "not found" and 126 for "found but not executable".
CSPECT_NOT_FOUND_EXIT_CODES_WINDOWS = frozenset({1, 3, 9009})
CSPECT_NOT_FOUND_EXIT_CODES_POSIX = frozenset({126, 127})

# hdfmonkey verbs that WRITE into the image. execute_hdf_monkey refuses these
# while an emulator this app launched still holds the image (see
# _image_write_blocker in zxnu_emulator_ops): CSpect opens -mmc with full
# read/write sharing, so nothing in the OS stops hdfmonkey rewriting the FAT
# under a running NextZXOS. The frozen UI used to be the only thing that did.
HDFMONKEY_WRITE_VERBS = frozenset({"put", "mkdir", "rm", "rmdir", "rename",
                                   "format",
                                   # 9.7.65: the image creator / rebuild
                                   "create", "putdir"})


def cspect_popen_kwargs(cwd=None, windows=None):
    """The Popen keyword arguments for a background CSpect launch.

    shell=True on purpose: the command is the SAME string the old blocking
    run() was given, with the user-editable "CSpect default launch parameters"
    in it, and the shell is what has always split those. The handle Popen
    returns is therefore cmd.exe (or sh), which waits for the console-subsystem
    CSpect.exe, so poll() tracks CSpect's lifetime - never put `start` or
    anything else that detaches in front of the command.

    stdout is a pipe the reader thread drains to EOF (an undrained pipe would
    block CSpect once it filled) with stderr folded into it, so a crash's .NET
    stack trace reaches the failure report. stdin is left as it always was.
    Deliberately NOT subprocess_no_window_kwargs: Python already hides the
    shell's own console for shell=True, and a CREATE_NO_WINDOW or SW_HIDE
    reaching CSpect is untested. CREATE_NEW_PROCESS_GROUP / a new session
    detach CSpect from Unite's console, so a Ctrl+C in the terminal a source
    checkout runs from does not take CSpect with it.
    """
    if windows is None:
        windows = platform.system() == "Windows"
    kwargs = {"shell": True, "cwd": cwd,
              "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}
    if windows:
        kwargs["creationflags"] = 0x00000200     # CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    return kwargs


def cspect_exit_kind(returncode, elapsed_s, windows=None, program_known=False):
    """Classify how a background CSpect ended.

    ``"ok"`` (exit code 0, a normal close), ``"not-found"`` (the shell could
    not run the program), ``"early"`` (any other non-zero exit within
    CSPECT_QUICK_EXIT_S - it never really started) or ``"error"`` (a non-zero
    exit after a real session, i.e. a crash).

    *program_known* is True when the launch named a CSpect.exe the app had
    already found on disk (the bundled itch.io copy, by absolute path). cmd's
    "not found" code is then impossible, and a quick exit 1 is CSpect's own.
    On POSIX it does not matter: 127/126 there name mono as often as CSpect.
    """
    if windows is None:
        windows = platform.system() == "Windows"
    if returncode == 0:
        return "ok"
    try:
        elapsed = float(elapsed_s)
    except (TypeError, ValueError):
        elapsed = 0.0
    if elapsed >= CSPECT_QUICK_EXIT_S:
        return "error"
    if windows:
        if not program_known and returncode in CSPECT_NOT_FOUND_EXIT_CODES_WINDOWS:
            return "not-found"
    elif returncode in CSPECT_NOT_FOUND_EXIT_CODES_POSIX:
        return "not-found"
    return "early"


_EXIT_STATUS_NAMES = {
    0xC0000005: "access violation",
    0xC00000FD: "stack overflow",
    0xC000013A: "closed with Ctrl+C or its console",
    0xC0000409: "stack buffer overrun",
    0xE0434352: "unhandled .NET exception",
}


def describe_exit_code(returncode):
    """An exit code in words for the log - a diagnostic, kept in English.

    Windows reports an NTSTATUS crash as a large unsigned number
    (3221225477), which says nothing until it is shown in hex and named;
    POSIX reports a process killed by a signal as a negative one.
    """
    if returncode is None:
        return "unknown"
    try:
        code = int(returncode)
    except (TypeError, ValueError):
        return str(returncode)
    if code < 0:
        return f"{code} (killed by signal {-code})"
    name = _EXIT_STATUS_NAMES.get(code & 0xFFFFFFFF)
    if code >= 0x80000000 or name:
        text = f"{code} (0x{code & 0xFFFFFFFF:08X}"
        return text + (f", {name})" if name else ")")
    return str(code)


def decode_console_line(raw, windows=None, encoding=None):
    """One line of an emulator's captured output, as text, never raising.

    A console program on Windows writes in the OEM code page (437/850 here),
    not the ANSI one Python's text mode would assume - and a strict decoder
    raising on one stray byte is how a reader thread dies early and reports
    an exit that has not happened. Undecodable bytes become U+FFFD instead.

    *encoding* names the program's own encoding when it has one: MAME writes
    UTF-8 on every platform (9.7.52 - its reader used the strict locale codec,
    cp1252 here, in which bytes such as 0x81 or 0x9D are undefined, so one
    accented character in MAME's output could end the reader early).
    """
    if isinstance(raw, str):
        return raw.rstrip("\r\n")
    if windows is None:
        windows = platform.system() == "Windows"
    data = bytes(raw or b"")
    text = None
    if encoding:
        try:
            text = data.decode(encoding, errors="replace")
        except LookupError:               # an unknown codec name: fall through
            text = None
    if text is None and windows:
        try:
            text = data.decode("oem", errors="replace")
        except LookupError:               # the "oem" codec exists on Windows only
            text = None
    if text is None:
        text = data.decode("utf-8", errors="replace")
    return text.rstrip("\r\n")


# ---- the first-run NextSync sync root (9.7.52) ----------------------------
# With no sync root saved, the Remote Explorer's Start button stayed disabled
# until the user browsed to a folder and pressed "Set current folder as new
# sync root folder". The folder the app was started from is the default now,
# so the server can start straight away. The ONE sync root serves both the
# Remote Explorer and Classic sync, and a Classic sync sends everything under
# it, recursively - so a folder that would make that a disaster (the whole
# home folder or one above it, a drive root, a system folder) is never
# proposed; the app's own data folder stands in for it. That folder - and the
# start folder too in the common cases (a portable exe double-clicked, a
# source checkout) - holds hdfg.cfg, the logs and downloads/, which Classic
# sync never sends: see app_state_matcher, applied by getFileList.

def nextsync_root_unsuitable(path, home=None, env=None):
    """Why *path* must not be the DEFAULT sync root, or "" when it may be.

    Reasons are short English diagnostics for the log. *home* and *env* are
    for tests (default: the real home folder and ``os.environ``).
    """
    if not path:
        return "no folder"
    try:
        real = os.path.realpath(os.path.abspath(path))
    except (OSError, ValueError):
        return "unresolvable"
    if not os.path.isdir(real):
        return "not a folder"
    if os.path.dirname(real) == real:
        return "a drive or filesystem root"
    key = os.path.normcase(real)
    try:
        home_dir = os.path.realpath(home if home is not None
                                    else os.path.expanduser("~"))
    except (OSError, ValueError):
        home_dir = ""
    if home_dir:
        home_key = os.path.normcase(home_dir)
        if key == home_key:
            return "the home folder itself"
        # An ANCESTOR of home (C:\Users, /home) holds every user's home.
        if home_key.startswith(key.rstrip("\\/") + os.sep):
            return "a folder above the home folder"
    env = os.environ if env is None else env
    for var in ("SystemRoot", "windir", "ProgramFiles", "ProgramFiles(x86)",
                "ProgramW6432"):
        base = (env.get(var) or "").strip()
        if not base:
            continue
        try:
            base_key = os.path.normcase(os.path.realpath(base))
        except (OSError, ValueError):
            continue
        if key == base_key or key.startswith(base_key.rstrip("\\/") + os.sep):
            return "a system folder"
    if os.name == "nt":
        # os.access(W_OK) consults only the read-only ATTRIBUTE on Windows,
        # which a folder ignores, so it answers True for System32 itself
        # (measured): ask the file system instead - ONE create attempt of a
        # file that deletes itself on close. Never tempfile: its Windows
        # retry loop goes round while os.access says yes, i.e. for ever on a
        # folder, and TMP_MAX is 2**31-1 before Python 3.13 (measured: a
        # TemporaryFile in System32 was still looping after two minutes).
        probe = os.path.join(real, f".zxnu-write-test-{os.getpid()}-"
                                   f"{secrets.token_hex(4)}")
        try:
            fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                         | getattr(os, "O_TEMPORARY", 0))
        except OSError:
            return "not writable"
        os.close(fd)
        if not getattr(os, "O_TEMPORARY", 0):
            try:
                os.remove(probe)
            except OSError:
                pass
    elif not os.access(real, os.W_OK):
        return "not writable"
    return ""


def default_nextsync_sync_root(start_dir=None, fallback=None, home=None, env=None):
    """The sync root a run with none saved defaults to, or "" for none.

    The folder the app was started from (*start_dir*, default
    ``ZXNU_START_DIR``), else the app's data folder (*fallback*, default
    ``ZXNU_DATA_ROOT``) when the first is unsuitable
    (``nextsync_root_unsuitable``). Spelled the way every sync-root writer
    stores it: forward slashes and a trailing "/".
    """
    for candidate in (ZXNU_START_DIR if start_dir is None else start_dir,
                      ZXNU_DATA_ROOT if fallback is None else fallback):
        if candidate and not nextsync_root_unsuitable(candidate, home=home, env=env):
            path = os.path.abspath(candidate).replace("\\", "/")
            return path if path.endswith("/") else path + "/"
    return ""


def app_state_matcher(sync_root, data_root=None):
    """A predicate for the paths ``glob(sync_root + "**")`` yields that are
    this app's OWN files, or None when its data folder is not under the root.

    Classic sync sends everything under its root, and since 9.7.52 the
    default root is the folder the app was started from - in the common
    cases (a portable exe double-clicked, a source checkout) the data folder
    itself. Its own files must never reach the Next: hdfg.cfg holds the
    itch.io API key and the bridge's bearer token in plain text, and
    downloads/ holds gigabytes of emulators. Matched: anything under
    <data root>/downloads/, and files directly in the data root named
    hdfg.cfg* or zx-next-unite* (the logs, the crash log, the executable and
    the self-updater's downloads, the icon, the launcher script) - the same
    family IGNOREFILE_DEFAULT_CONTENT has always listed.

    The containment test resolves the two folders ONCE (junctions included);
    the per-file test is string work on the glob's own spelling, because a
    sync of 20,000 files must not stat each one twice.
    """
    data_root = ZXNU_DATA_ROOT if data_root is None else data_root
    if not data_root:
        return None
    base_in = sync_root or "."
    try:
        sr = os.path.realpath(os.path.abspath(base_in))
        dr = os.path.realpath(os.path.abspath(data_root))
    except (OSError, ValueError):
        return None
    srk, drk = os.path.normcase(sr), os.path.normcase(dr)
    if drk == srk:
        rel = ""
    elif drk.startswith(srk.rstrip("\\/") + os.sep):
        rel = dr[len(sr.rstrip("\\/")) + 1:]
    else:
        return None
    base = os.path.join(os.path.abspath(base_in), rel) if rel else os.path.abspath(base_in)
    base_k = os.path.normcase(os.path.normpath(base))
    downloads_k = os.path.join(base_k, os.path.normcase("downloads")) + os.sep

    def _is_app_state(path):
        k = os.path.normcase(os.path.abspath(path))
        if k.startswith(downloads_k):
            return True
        if os.path.dirname(k) == base_k:
            name = os.path.basename(k)
            return (name.startswith(os.path.normcase("hdfg.cfg"))
                    or name.startswith(os.path.normcase("zx-next-unite")))
        return False

    _is_app_state.base_key = base_k
    return _is_app_state


# File types never written into the data folder's top level by a Sync4
# upload (.sync -send): a planted zipfile.py beside zx-next-unite.py shadows
# the standard library on the next source run, and a planted DLL beside the
# portable exe is loaded by it.
UPLOAD_REFUSED_CODE_EXTENSIONS = frozenset({
    ".py", ".pyw", ".pyc", ".pyd", ".dll", ".exe", ".com", ".bat", ".cmd",
    ".ps1", ".vbs", ".msi", ".lnk", ".so", ".dylib", ".sh"})


def app_upload_guard(sync_root, data_root=None):
    """A predicate saying whether a Sync4 upload must NOT write a path, or
    None when the data folder is not under the sync root (9.7.52).

    The other half of app_state_matcher: Classic sync's default root is the
    folder the app was started from, often the data folder itself, and the
    Classic server accepts an upload from any machine on the network. So a
    file the app reads (hdfg.cfg), runs (anything under downloads/, which
    emulator and hdfmonkey detection walks) or would load as code (a program
    or library file directly in the data folder) is refused, whatever the
    conflict policy says. The user's own files anywhere else are untouched.
    """
    match = app_state_matcher(sync_root, data_root)
    if match is None:
        return None
    base_k = match.base_key

    def _refused(path):
        if match(path):
            return True
        k = os.path.normcase(os.path.abspath(path))
        return (os.path.dirname(k) == base_k
                and os.path.splitext(k)[1] in UPLOAD_REFUSED_CODE_EXTENSIONS)

    return _refused


def open_path_with_system_shell(path):
    """Hand ``path`` to the operating system so whatever the OS associates
    with it opens it: the default browser for a .html, the image viewer for
    a .png, the file manager for a folder. Used by the local explorers'
    context-menu "Open". Returns True when the hand-off happened — what the
    launched application does afterwards is the OS's business, so there is
    nothing more to report. False means the path is gone or the OS refused
    (no association, no handler); the caller owns telling the user."""
    if not path or not os.path.exists(path):
        return False
    try:
        if sys.platform == "win32":
            os.startfile(path)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
        return True
    except OSError:
        return False

def zxart_legal_status_label(code) -> str:
    """Return a human-readable label for a zxArt ``legalStatus`` code.

    Unknown codes are passed through (prettified) and memoised so they are
    only formatted once per session.
    """
    if code is None:
        return ""
    key = str(code).strip()
    if not key:
        return ""
    lk = key.lower()
    cached = ZXART_LEGAL_STATUS_CACHE.get(lk)
    if cached is not None:
        return cached
    # Unknown code: prettify (e.g. "some_value" -> "Some Value") and cache.
    label = key.replace("_", " ").replace("-", " ").strip()
    label = label[:1].upper() + label[1:] if label else key
    ZXART_LEGAL_STATUS_CACHE[lk] = label
    return label
ZXART_UI_TRANSLATIONS = {
    # Toolbar / controls
    "Search":           {"pol": "Szukaj",         "spa": "Buscar"},
    "Deep":             {"pol": "Głęboko",        "spa": "Profundo"},
    "Productions":      {"pol": "Produkcje",      "spa": "Producciones"},
    "By letter":        {"pol": "Wg litery",      "spa": "Por letra"},
    "Pictures":         {"pol": "Obrazy",         "spa": "Imágenes"},
    "Page:":            {"pol": "Strona:",        "spa": "Página:"},
    "< Prev":           {"pol": "< Poprzednia",   "spa": "< Anterior"},
    "Next >":           {"pol": "Następna >",     "spa": "Siguiente >"},
    "View:":            {"pol": "Widok:",         "spa": "Vista:"},
    "Table":            {"pol": "Tabela",         "spa": "Tabla"},
    "Gallery":          {"pol": "Galeria",        "spa": "Galería"},
    "Language:":        {"pol": "Język:",         "spa": "Idioma:"},
    # Detail / metadata field names
    "Title:":           {"pol": "Tytuł:",         "spa": "Título:"},
    "Year:":            {"pol": "Rok:",           "spa": "Año:"},
    "Authors:":         {"pol": "Autorzy:",       "spa": "Autores:"},
    "Groups:":          {"pol": "Grupy:",         "spa": "Grupos:"},
    "Produced by:":     {"pol": "Wyprodukowane przez:", "spa": "Producido por:"},
    "Compo:":           {"pol": "Konkurs:",       "spa": "Concurso:"},
    "Place:":           {"pol": "Miejsce:",       "spa": "Puesto:"},
    "Languages:":       {"pol": "Języki:",        "spa": "Idiomas:"},
    "Legal:":           {"pol": "Status prawny:", "spa": "Estado legal:"},
    "Description:":     {"pol": "Opis:",          "spa": "Descripción:"},
    "Type:":            {"pol": "Typ:",           "spa": "Tipo:"},
    "Rating:":          {"pol": "Ocena:",         "spa": "Valoración:"},
    "Views:":           {"pol": "Wyświetlenia:",  "spa": "Vistas:"},
    "Tags:":            {"pol": "Tagi:",          "spa": "Etiquetas:"},
    # ("Language:" already defined above — the duplicate was found by ruff F601)
    # Table headers
    "ID":               {"pol": "ID",             "spa": "ID"},
    "Title":            {"pol": "Tytuł",          "spa": "Título"},
    "Year":             {"pol": "Rok",            "spa": "Año"},
    "Author / Group":   {"pol": "Autor / Grupa",  "spa": "Autor / Grupo"},
    "Author(s)":        {"pol": "Autor(zy)",      "spa": "Autor(es)"},
    "Genre / Compo":    {"pol": "Gatunek / Konkurs", "spa": "Género / Concurso"},
    "Tags":             {"pol": "Tagi",           "spa": "Etiquetas"},
    # Action buttons / context menu
    "Download":         {"pol": "Pobierz",        "spa": "Descargar"},
    "Download File":    {"pol": "Pobierz plik",   "spa": "Descargar archivo"},
    "Send to SD card":  {"pol": "Wyślij na kartę SD", "spa": "Enviar a tarjeta SD"},
    "Send via NextSync":{"pol": "Wyślij przez NextSync", "spa": "Enviar por NextSync"},
    # Status/messages
    "No preview":       {"pol": "Brak podglądu",  "spa": "Sin vista previa"},
}


def _zxart_tr(text: str) -> str:
    """Translate a zxArt UI string into the currently-selected language."""
    if not isinstance(text, str) or not text:
        return text
    lang = _zxart_lang()
    if lang == "eng":
        return text
    entry = ZXART_UI_TRANSLATIONS.get(text)
    if not entry:
        return text
    return entry.get(lang, text)
DEFAULT_NEXTSYNC_SEND_CONFLICT = "prompt"   # how to handle a received file/dir that already exists locally
DEFAULT_GALLERY_ANIM_MODE      = "hover"
DEFAULT_GALLERY_ROWS_PER_PAGE  = 2
DEFAULT_GALLERY_COLS           = 4
DEFAULT_GALLERY_IMG_SIZE       = "medium"
# Gallery slideshow pause time (seconds): how long each screenshot stays on
# screen before the auto-advancing slideshow moves on. Shared by every gallery
# item viewer (Qt + pygame) and the ZXDB / zxArt detail slideshows.
DEFAULT_GALLERY_SLIDESHOW_SECS = 5
GALLERY_SLIDESHOW_SECS_CHOICES = (5, 10, 15, 30, 60)
# Retro 8-bit log window (SD Card + NextSync) Consolas font size, in points.
# The default matches the original hardcoded size in
# zxnu_pygame.RetroLogWidget so existing configs render identically.
DEFAULT_RETRO_LOG_FONT_SIZE    = 13
RETRO_LOG_FONT_SIZE_CHOICES    = (9, 10, 11, 12, 13, 14, 16, 18, 20, 24)
# Application (Qt) font point size (9.7.2): the size every label, button,
# combo, tab and the explorers' default text inherit from QApplication.
# 0 / "" = the platform default zxnu_main resolves at startup (Consolas at
# the system size); smaller sizes let the whole window fit a laptop screen.
GENERAL_FONT_SIZE_CHOICES      = (7, 8, 9, 10, 11, 12, 13, 14)
# The live slideshow pause time (seconds) is kept in a module-level global so
# every viewer shares one user-configurable cadence without threading a getter
# through each constructor. MainWindow calls set_gallery_slideshow_secs() on
# config load and whenever the Settings combo changes; the viewers read the
# interval back via gallery_slideshow_interval_ms() each time they (re)arm.
_gallery_slideshow_secs = DEFAULT_GALLERY_SLIDESHOW_SECS

def set_gallery_slideshow_secs(secs):
    """Set the shared slideshow pause time (seconds). Silently ignores anything
    that is not one of GALLERY_SLIDESHOW_SECS_CHOICES."""
    global _gallery_slideshow_secs
    try:
        s = int(secs)
    except (TypeError, ValueError):
        return
    if s in GALLERY_SLIDESHOW_SECS_CHOICES:
        _gallery_slideshow_secs = s

def gallery_slideshow_secs():
    """Current slideshow pause time, in seconds."""
    return _gallery_slideshow_secs

def gallery_slideshow_interval_ms():
    """Current slideshow pause time in milliseconds (for QTimer.setInterval)."""
    return _gallery_slideshow_secs * 1000
# Unite! multi-search result sort/render modes. These decide the *base* order
# of the merged result list before the gallery's image-first re-sort lifts
# picture-bearing items to the top (that image-first rule is common to all
# modes — it is only the per-source ordering that differs).
#   • getit_first : GetIt catalogue leads, then ZXDB, zxArt, itch.io (default).
#   • mixed       : sources are round-robin interleaved so GetIt is scattered
#                   among the others rather than leading the list.
#   • classic     : ZXDB / zxArt (and itch.io) lead, GetIt content trails last.
SEARCH_SORT_GETIT_FIRST        = "getit_first"
SEARCH_SORT_MIXED              = "mixed"
SEARCH_SORT_CLASSIC            = "classic"
DEFAULT_SEARCH_SORT_MODE       = SEARCH_SORT_GETIT_FIRST
GALLERY_COLS                   = 4
GALLERY_MIN_ROWS               = 1
GALLERY_MAX_ROWS               = 10
MAX_ALT_TEXT_LINES             = 5
MAX_IMAGE_HISTORY         = 10
# Folders are reached far more often than disk images are loaded, so the two
# path boxes get their own, roomier cap (9.7.22). MAX_IMAGE_HISTORY stays 10.
MAX_PATH_HISTORY          = 15

# Explorer/window background. The value the app has always rendered its views
# with (views_background_qss below); used for the light column too, because the
# item colours above are tuned for a dark ground and the Desktop Theme is
# documented as choosing FONT colours, not backgrounds.
DEFAULT_COLOR_BACKGROUND  = "#0d0d20"
DEFAULT_COLOR_UP_DIRECTORY = "#ff0000"
DEFAULT_COLOR_DIR_NAME    = "#0000ff"
DEFAULT_COLOR_DIR_TYPE    = "#0000ff"
DEFAULT_COLOR_FILE_NAME   = "#00ff00"
DEFAULT_COLOR_FILE_EXT    = "#00ff00"
DEFAULT_COLOR_FILE_SIZE   = "#00ff00"
# General app-wide UI text (labels, checkboxes, section headers, …) in Classic
# (non-pygame) mode. The tab panes are always rendered dark regardless of the OS
# theme, so this defaults to a light colour that stays readable even when the OS
# desktop uses a light/White palette (which would otherwise leave the text black
# and invisible — see issue #118).
DEFAULT_COLOR_GENERAL_TEXT = "#e8e8e8"
# Retro 8-bit (pygame) log console text. Matches the classic phosphor green the
# consoles have always used (RetroLogWidget._C_LOG / _C_LOG_GREEN = 120,255,140).
DEFAULT_COLOR_RETRO_LOG = "#78ff8c"

# ── Desktop theme (SD Card explorer font colours) ───────────────────────────
# Mode meanings:
#   "automatic" - follow the OS: high-contrast/accessibility -> all-black
#                 palette, else dark desktop -> the dark tweaks, else -> the
#                 light (white) palette (the plain defaults above).
#   "white"     - force the light palette (Directory name/type stay blue).
#   "dark"      - force the dark tweaks (orange/yellow).
#   "black"     - high-contrast: every font colour is black (accessibility).
#   "custom"    - user hand-picked colours; leave them alone.
DESKTOP_THEME_AUTOMATIC = "automatic"
DESKTOP_THEME_WHITE     = "white"
DESKTOP_THEME_DARK      = "dark"
DESKTOP_THEME_BLACK     = "black"
DESKTOP_THEME_CUSTOM    = "custom"
DEFAULT_DESKTOP_THEME   = DESKTOP_THEME_AUTOMATIC
# In dark mode only the two hard-to-read blue entries change; every other colour
# keeps its default.
DARK_COLOR_DIR_NAME     = "#ffa500"   # Directory name : orange (was blue)
DARK_COLOR_DIR_TYPE     = "#ffff00"   # Directory type : yellow (was blue)
# High-contrast (accessibility): every explorer font colour becomes black.
HIGH_CONTRAST_COLOR     = "#000000"
# General UI text in high-contrast mode: the tab panes stay dark, so the most
# readable / highest-contrast choice for the app chrome is pure white.
HIGH_CONTRAST_TEXT_COLOR = "#ffffff"
# Explorer/window background in high-contrast mode: every explorer font turns
# black (HIGH_CONTRAST_COLOR), so the ground under them must be white.
HIGH_CONTRAST_BACKGROUND = "#ffffff"

def detect_system_dark_theme():
    """Best-effort detection of whether the OS desktop theme is dark.

    Returns True for dark, False for light/unknown. Cross-platform (Windows and
    Linux desktops — GNOME, KDE, Commodore OS, …), trying in order:
      1. Qt's own colour-scheme hint (Qt 6.5+, reads the OS setting directly),
      2. the Windows registry (AppsUseLightTheme),
      3. GNOME gsettings / KDE kdeglobals,
      4. the active QPalette's lightness (covers any other Qt-themed desktop).
    """
    import sys as _sys
    try:
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import Qt as _Qt
        app = QApplication.instance()
    except Exception:
        app = None

    # 1) Qt colour-scheme hint (most reliable when present).
    if app is not None:
        try:
            hints = app.styleHints()
            if hasattr(hints, "colorScheme"):
                scheme = hints.colorScheme()
                if scheme == _Qt.ColorScheme.Dark:
                    return True
                if scheme == _Qt.ColorScheme.Light:
                    return False
        except Exception:
            pass

    # 2) Windows registry (authoritative when the Qt hint is unavailable).
    if _sys.platform.startswith("win"):
        try:
            import winreg
            k = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
            val, _ = winreg.QueryValueEx(k, "AppsUseLightTheme")
            winreg.CloseKey(k)
            return int(val) == 0
        except Exception:
            pass

    # 3) Linux desktops: GNOME (gsettings) then KDE (kdeglobals).
    try:
        import subprocess
        for _key in ("color-scheme", "gtk-theme"):
            out = subprocess.run(
                ["gsettings", "get", "org.gnome.desktop.interface", _key],
                capture_output=True, text=True, timeout=1.5)
            if out.returncode == 0 and "dark" in out.stdout.lower():
                return True
    except Exception:
        pass
    try:
        import os as _os
        _kg = _os.path.expanduser("~/.config/kdeglobals")
        if _os.path.isfile(_kg):
            with open(_kg, "r", errors="ignore") as _f:
                for _line in _f:
                    _l = _line.strip().lower()
                    if _l.startswith("colorscheme") and "dark" in _l:
                        return True
    except Exception:
        pass

    # 4) Fallback: compare the active palette's window vs text lightness. Works
    #    on any desktop that themes Qt (incl. Commodore OS) once an app exists.
    if app is not None:
        try:
            from PySide6.QtGui import QPalette
            pal = app.palette()
            win = pal.color(QPalette.ColorRole.Window)
            txt = pal.color(QPalette.ColorRole.WindowText)
            return win.lightness() < txt.lightness()
        except Exception:
            pass
    return False

def detect_system_high_contrast():
    """Best-effort detection of an OS high-contrast / accessibility theme.

    Returns True when the user has a high-contrast accessibility mode enabled
    (Windows "High Contrast", GNOME a11y high-contrast, or a HighContrast GTK
    theme). Used so Automatic mode can switch the explorer fonts to the
    all-black high-contrast palette for readability.
    """
    import sys as _sys
    if _sys.platform.startswith("win"):
        try:
            import winreg
            k = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Control Panel\Accessibility\HighContrast")
            flags, _ = winreg.QueryValueEx(k, "Flags")
            winreg.CloseKey(k)
            return (int(flags) & 1) == 1   # HCF_HIGHCONTRASTON
        except Exception:
            return False
    # Linux GNOME: explicit a11y high-contrast toggle, or a HighContrast theme.
    try:
        import subprocess
        out = subprocess.run(
            ["gsettings", "get", "org.gnome.desktop.a11y.interface", "high-contrast"],
            capture_output=True, text=True, timeout=1.5)
        if out.returncode == 0 and "true" in out.stdout.lower():
            return True
        out = subprocess.run(
            ["gsettings", "get", "org.gnome.desktop.interface", "gtk-theme"],
            capture_output=True, text=True, timeout=1.5)
        if out.returncode == 0 and "highcontrast" in out.stdout.lower().replace("-", "").replace(" ", ""):
            return True
    except Exception:
        pass
    return False

PORT = 2048    # Port to listen on (non-privileged ports are > 1023)
VERSION3 = "NextSync3"
# Sync4 adds the bidirectional ("-send") upload direction (Next -> PC). Old Sync3
# dots keep working unchanged (PC -> Next only); only Sync4 dots can push files
# to the app. VERSION below doubles as the banner text and the Sync4 reply.
VERSION4 = "NextSync4"
VERSION = "NextSync4"
IGNOREFILE = "syncignore.txt"
SYNCPOINT = "syncpoint.dat"
MAX_PAYLOAD = 1024
NEXTSYNC_UI_HEIGTH_MULTIPLIER = 1
NEXTSYNC_UI_HEIGTH = 300 * ZX_NEXT_UNITE_UI_SIZE_MULTIPLIER
IGNOREFILE_DEFAULT_CONTENT = (("syncignore.txt"), ("syncpoint.dat"), ("zx-next-unite.png"),("*.bak"), ("*.py"), ("*.pyproj"), ("*.pyproj"), ("hdfmonkey.exe"), ("hdfg.cfg"))

# Shared welcome banner, shown as the first line of both the SD Card and the
# NextSync log windows at startup.
WELCOME_BANNER = f"Welcome to ZX Next Unite {ZX_NEXT_UNITE_VERSION}"
INIT_LOG = ((WELCOME_BANNER), ("NextSync - by Jari Komppa and Julien Clauzel"), ("MAME - ZX Spectrum Next support by Holub https://wiki.specnext.dev/MAME:Installing"), ("HDF Monkey - by Matt Westcott"), ("CSpect - by Mike Dailly http://cspect.org"), ("Inspired by HDFM-GOOEY - by em00k"), ("RS232 ESP emulation inspired by jesperl - by Janko Stamenović"), ("zx-next-unite - by Julien Clauzel 2024"))
INIT_HELP = ((f"Welcome to zx-next-unite {ZX_NEXT_UNITE_VERSION} help"),
             (""),
             ("Introduction:"),
             ("--------"),
             ("HdfmGooey was initially created by em00k and NextSync by Jari Komppa."),
             ("A while back I rambled with the idea of an all in one bootstrapper transfer tool to"),
             ("avoid manipulating SD cards for the Spectrum Next and that was the initial idea of it."),
             ("Last but not least some source code was lost from HDFM Gooey and the tool was stuck back in that time,"),
             ("with the agreement of em00k I started a rewrite in Python and later with Jari."),
             ("The point of using Python was that it would also provide MacOS and Linux portability."),
             ("Later down the line I then extended the NextSync functionality from Sync3 to Sync4."),
             ("The new .sync5 command for the Next speaks Sync4 and therefore allows sending files and directories using the -send command line option."),
             ("There is as well a new nextsync5.py command line located at the root of the repository that supports the new Sync4 protocol."),
             ("Here we are now you have it!"),
             (""),
             (""),
             ("Keyboard shortcuts"),
             ("------------------"),
             ("The three file explorers (SD Card local, SD Card disk image and NextSync local) share these shortcuts. Copy / Cut / Paste work across all three explorers and also exchange with the operating-system clipboard (e.g. copy in Windows Explorer, paste into the disk image, and vice-versa):"),
             ("    Ctrl+C  -  Copy the selected file(s)/folder(s) to the shared clipboard."),
             ("    Ctrl+X  -  Cut the selection (moved to the destination on the next paste)."),
             ("    Ctrl+V  -  Paste into the selected / currently shown folder."),
             ("    F2      -  Rename the selected file or folder."),
             ("    Delete  -  Delete the selected file or folder (disk-image & NextSync explorers)."),
             (""),
             ("In the picture (gallery) item viewer (double-click an item in the GetIt, ZXDB, zxArt or itch.io tabs):"),
             ("    Esc           -  Close the viewer and return to the gallery."),
             ("    Left / Right  -  Show the previous / next screenshot."),
             (""),
             (""),
             ("Third party license"),
             ("-------------------"),
             ("zx-next-unite is released under the MIT license. It is a Qt Application using PySide6 (Qt for Python) on top of Qt6, used under the GNU LGPL v3."),
             ("Please refer to the LICENSE and THIRD-PARTY-NOTICES.md files on github: https://github.com/jclauzel/ZX-Next-Unite/blob/main/LICENSE and https://github.com/jclauzel/ZX-Next-Unite/blob/main/THIRD-PARTY-NOTICES.md."),
             (""),
             ("ZX Spectrum Next is a trademark of SpecNext Ltd - see https://www.specnext.com/"),
             (""),
             ("PySide6 is not bundled when performing a manual python install and needs to be installed separately (see installation instructions). The pre-built release executables do include PySide6/Qt; since the app's full source code is published, they can be rebuilt with a modified Qt."),
             (""),
             ("zx-next-unite also uses pygame-ce (the community edition of pygame) for its animated backgrounds and visualizations (e.g. the 'Alien Floyd's' effects). Many thanks to the pygame and pygame-ce communities - see https://pyga.me and https://www.pygame.org."),
             (""),
             ("pygame-ce is distributed under the GNU LGPL v2.1 license and, like PySide6, is not bundled when performing a manual python install and needs to be installed separately (see installation instructions)."),
             (""),
             ("zx-next-unite optionally uses itch-dl by Dragoon Aethis to power the itch.io tab (browsing and installing your itch.io collections). Many thanks to its author - see https://github.com/DragoonAethis/itch-dl."),
             (""),
             ("itch-dl is distributed under the MIT license (Copyright (c) 2022 Dragoon Aethis) and, like PySide6 and pygame-ce, is not bundled when performing a manual python install and needs to be installed separately (see installation instructions). The itch.io tab is only shown when itch-dl is installed."),
             (""),
             ("zx-next-unite optionally uses Flask by the Pallets team to power the NextSync HTTP bridge - the web server behind the Next's .http dot command that lets one Next drive another Next's SD card. Many thanks to its authors - see https://flask.palletsprojects.com and https://github.com/pallets/flask."),
             (""),
             ("Flask is distributed under the BSD-3-Clause license and, like the other optional packages, is not bundled when performing a manual python install and needs to be installed separately (see installation instructions). The HTTP bridge toggle in Settings is greyed out until Flask is installed."),
             (""),
             ("zx-next-unite optionally uses Send2Trash by Andrew Senetar and contributors (originally by Virgil Dupras) to send files deleted in the local file explorers to the system Recycle Bin / Trash instead of removing them permanently. Many thanks to its authors - see https://github.com/arsenetar/send2trash."),
             (""),
             ("Send2Trash is distributed under the BSD license and, like the other optional packages, is not bundled when performing a manual python install and needs to be installed separately (see installation instructions). The 'Send deleted files to the Recycle Bin' toggle in Settings is greyed out until Send2Trash is installed."),
             (""),
             ("zx-next-unite's optional pre-compiled Windows binary is built with PyInstaller by the PyInstaller Development Team, which bundles the app and all of its dependencies into a single standalone executable. Many thanks to its authors - see https://pyinstaller.org and https://github.com/pyinstaller/pyinstaller."),
             (""),
             ("PyInstaller is distributed under its GPL 2.0 license with a special exception that explicitly permits packaging applications of any license. It is a build-time tool only - used to produce the pre-compiled binary - and is not needed when running zx-next-unite from source with a manual python install."),
             (""),
             ("The pre-compiled Windows binary is additionally compressed with UPX (the Ultimate Packer for eXecutables) by Markus Oberhumer, Laszlo Molnar and John Reiser. Many thanks to its authors - see https://upx.github.io and https://github.com/upx/upx."),
             (""),
             ("UPX is distributed under its own liberal license (based on the GPL, with a special exception covering the compressed executables it produces). Like PyInstaller it is a build-time tool only and is not needed when running from source."),
             (""),
             ("The optional RS232 ESP Emulation for MAME (Settings) is a clean full reimplementation in Python of an idea from jesperl by Janko Stamenović - an ESP-AT emulator bridging MAME's emulated Wi-Fi module to the real network. Many thanks for the inspirational idea - see https://sourceforge.net/projects/jesperl/."),
             (""),
             ("A MAME build that carries the built-in ESP8266 card (esp8266_at, in the ZX Spectrum Next MAME fork since October 2026) is launched with that card instead of the RS232 ESP emulation: it follows the Next's UART speed, so '.sync5' and ZX Next Remote connect at every speed (slow, default and fast). Through the RS232 ESP emulation (older MAME builds, the null_modem card) transfers need the Next side on its SLOW pacing: use '.sync5 -s' for the dot, or set UART speed to Slow in ZX Next Remote's settings."),
             (""),
             ("One RS232 ESP emulation serves every running MAME: launch a second MAME on another disk image and it joins the same emulation with its own separate session, so several emulated Nexts can be on the network at once. The emulation stops when the last MAME exits. When two of them ask for the same server port (a Next listening for incoming connections), the second one is moved to the next free port and the log says which port to connect to."),
             ("CSpect can use the same RS232 ESP emulation: tick 'RS232 ESP Emulation (CSpect)' in Settings and every CSpect launch installs the UARTRS232 plugin (UARTRS232.dll) beside CSpect.exe and connects the emulated Next's ESP to the emulation - no USB ESP module needed. That link has no baud rate, so '.sync5' and ZX Next Remote connect at every speed. If the UARTReplacement plugin (a real ESP on a serial port) is installed in the same CSpect folder, the box switches between the emulated ESP (ticked) and the real one (unticked). The plugin's source is in extra/UARTRS232."),
             ("The IP address the RS232 ESP emulation reports to the emulated Next - what ZX Next Remote's listener screen and the NextZXOS WiFi wizard show, and what someone on another PC types to reach it - is this PC's primary address. A PC with several addresses (VPN, virtual machines, WSL) can pick another one in Settings, under 'IP address shown to the emulated Next', or type one; a running emulation takes the change live."),
             (""),
             ("MCP server (AI agents):"),
             ("-----------------------"),
             ("The Settings tab opens in Basic mode, showing the settings most people need; the Basic / Advanced switch at its top right shows every setting, with the MAME, CSpect and RS232 ESP emulation settings grouped in their own boxes. The choice is saved."),
             ("Settings -> 'Enable MCP server' starts a Model Context Protocol server on this PC only (127.0.0.1, port 2050 by default) that lets an AI agent such as Claude Code or Claude Desktop drive zx-next-unite: load or download a disk image, put files into it, start MAME or CSpect on it, start the RS232 ESP emulation, start the NextSync listener, list the Nexts seated on it, push a build to one and run it, read the consoles. Every tool is the same operation the buttons perform, so an agent can do what you can and nothing more."),
             ("Connect Claude Code with the one-line command shown under the toggle (claude mcp add --transport http zx-next-unite http://127.0.0.1:2050/mcp). A client that can only spawn a stdio server (Claude Desktop) runs 'zx-next-unite --mcp-stdio' (or the zx-next-unite-mcp command of a pipx install), which relays to the running app. 'Require bearer token' makes every request carry the token shown next to it."),
             ("CSpect 4.2.0 and later has an MCP server of its own ('-mcp[=port]' on its command line). Settings -> 'Start CSpect with its MCP server' launches CSpect with it on the port set beside the toggle (2051 by default), so an agent can drive both at once: zx-next-unite through this server, the running CSpect through CSpect's. The emulator_start tool reports that port, and app_status shows it for every CSpect started from the app."),
             (""),
             ("Setup & How to:"),
             ("---------------"),
             ("Check out the main setup & demo video available at: https://youtu.be/-gUxV4fM1yo  (and the full python install is covered in the old py-hdfm-gooey since ZX-Next-Unite is an evolution of it : https://youtu.be/FJG-Z0DCIjQ )"),
             ("NextSync Head Over Heels demo: https://www.youtube.com/watch?v=D3_WqTPvjOE"),
             ("NextSync Night Knight demo: https://www.youtube.com/watch?v=eN1eMIqMCm4"),
             (""),
             ("hdfmonkey:"),
             ("----------"),
             ("Is a required external component developed by Matt Westcott that allows browsing the image."),
             ("You will need to install it to get this application up and fully running."),
             (""),
             ("If hdfmonkey is not present you will see an error message in the main log window as it is missing."),
             (""),
             ("If that is the case you will see a 'Download and install HDF Monkey' button bottom right,"),
             ("once clicked it will download a pre-compiled hdfmonkey build for your platform (Windows/Linux/macOS) and install it under the app's downloads folder."),
             ("If the above automated install is successful, you should then be able to select an image and navigate it."),
             (""),
             ("hdfmonkey can also be installed manually based on the instructions for your platform that can be found at: https://github.com/gasman/hdfmonkey"),
             (""),
             ("NextSync:"),
             ("---------"),
             ("zx-next-unite implements the <Server> side code and protocol of NextSync by Jari Komppa."),
             ("It does not require any dot .sync modification and it uses the same very close python logic as nextsync.py."),
             (""),
             ("Initial release on specnext: https://www.specnext.com/forum/viewtopic.php?f=17&t=1715&fbclid=IwAR1njrmr-wEU0DndAxBjO64K_NwY0E2zbqJVaVfiytHE2-A0eL8HWYeDKf8"),
             ("As a result you will need to run the same dot .sync command on your Next as with the console version and the same network protocol."),
             (""),
             ("The latest release v1.2 of the .sync command can be found here https://github.com/Threetwosevensixseven/specnext/releases/tag/nextsync_v1.2 ."),
             (""),
             ("You may follow the same instructions as provided in the readme.txt of that release."),
             ("On your Spectrum Next, clone or image copy the SYNC command that is located in the above release zip file into your Next dot folder."),
             ("In Settings (Advanced mode) tick 'Enable legacy NextSync tab', then open Transfer tools → Legacy NextSync and select the root folder to sync on the left."),
             ("Once you have selected the folder hit the 'Prepare Classic NextSync server' button, check the NextSync log window on the right."),
             ("The first time you run .sync on your Next you will be prompted to select the <server> IP address, this machine running NextSync."),
             ("From the log window pick the IP address from this machine you want to use and type it on your Next."),
             ("Then start the sync server on this machine using the 'Start Classic NextSync server' button and then run the .sync command on your Next."),
             ("At this point your Spectrum Next will connect to your machine using a network socket and the files will be sent to your Next."),
             ("As it is your Next that will connect to this machine check your firewall allows inbound calls to this machine on port: 2048 by default."),
             (""),
             ("The same syncignore.txt and syncpoint.dat file logic applies and allows you to control the sync (please check Jari's documentation)."),
             (""),
             ("NextSync source code can be found here: https://github.com/jarikomppa/specnext/tree/master/sync"),
             (""),
             ("If you run into any type of issue using the NextSync integration please run first Jari's command line version to see if it works as expected."),
             (""),
             ("OpenAL sound engine (on Windows)"),
             ("--------------------------------"),
             ("The OpenAL library is required on Windows for CSpect to play sound, you may download it here: https://openal.org/"),
             (""),
             ("Mono (on Linux & MacOS Only)"),
             ("-------"),
             ("You will also need to manually install the mono-complete package for example using: sudo apt-get install mono-complete"),
             (""),
             ("Third-Party Content Sources (GetIt / ZXDB / zxArt):"),
             ("----------------------------------------------------"),
             ("zx-next-unite integrates three external databases to let you browse and download"),
             ("Spectrum-related software and artwork directly from within the application."),
             ("The application consumes their public APIs — it does not host, mirror, or"),
             ("redistribute any of the files itself."),
             (""),
             ("GetIt:"),
             ("  GetIt is a community-maintained archive of ZX Spectrum Next software."),
             (f"  API base URL : {GETIT_BASE_URL}"),
             ("  The application queries the GetIt API to list and search files, then"),
             ("  downloads them directly from the URLs returned by that API."),
             (""),
             ("ZXDB:"),
             ("  ZXDB is an open-source database of ZX Spectrum and related software,"),
             ("  maintained by the community at https://github.com/zxdb/ZXDB ."),
             (f"  API base URL : {ZXDB_BASE_URL}"),
             ("  The application queries the ZXDB REST API for titles, releases, screenshots"),
             ("  and inlays, then downloads files directly from the URLs returned by that API."),
             (""),
             ("zxArt:"),
             ("  zxArt (https://zxart.ee) is a gallery and archive dedicated to ZX Spectrum"),
             ("  visual art, music, and productions."),
             (f"  API base URL : {ZXART_BASE_URL}"),
             ("  The application sends requests to the zxArt API to search productions and"),
             ("  pictures, retrieve metadata and preview images, and download productions"),
             ("  directly from the URLs returned by that API."),
             (""),
             ("Mame:"),
             ("  Mame emulator brought to you by Holub for the ZX Spectrum Next can be installed following this documentation: https://wiki.specnext.dev/MAME:Installing"),
             ("  Official Windows Binary Packages can be found here: https://www.mamedev.org/release.html"),
             ("  Put the file tbblue.zip (the Next boot ROM package: four boot-*.bin files built from the GPLv3 FPGA sources) into MAME's roms folder. How to build it: https://github.com/jclauzel/ZX-Next-Unite/blob/main/extra/MAME_ROM_HOWTO_CREATE.md"),
             ("  Important note: Don't extract the tbblue.zip file; MAME will look for the zip file when the 'tbblue' machine is selected."),
             (""),
             ("CSpect:"),
             ("  Mike Dailly's CSpect is a downloadable emulator for Windows, macOS, and Linux"),
             ("  Sites and links:"),
             ("  https://mdf200.itch.io/cspect"),
             ("  https://dailly.blogspot.com/"),
             ("  https://www.patreon.com/mikedailly"),
             ("  https://lemmings.info"),
             ("  https://www.instagram.com/_mikedailly"),
             (""),
             ("Legal disclaimer:"),
             ("  The author of zx-next-unite does NOT distribute any files, ROMs, games,"),
             ("  demos, graphics, music, or any other content obtained through these APIs."),
             ("  All content is served exclusively by the respective third-party services."),
             ("  This application and author do not control third-party content."),
             ("  It is the sole responsibility of the end user to ensure that any content"),
             ("  they download or use through this application complies with the applicable"),
             ("  copyright, licensing, and legal requirements in their jurisdiction."),
             ("  If in doubt, consult the terms of service of the relevant platform and"),
             ("  seek appropriate legal advice before downloading or using any content."),
             ("  For inquiries you may reach out to me on my github page: https://github.com/jclauzel/ZX-Next-Unite"),
             (""),
             ("Enjoy!"),
             ("")
            )
CONFIG_FILE_SETTINGS = (SETTING_EMULATOR_SEARCH_PATHS, SETTING_HDDFILE, SETTING_EXPLORERPATH, SETTING_EXPLORERPATH_HISTORY, SETTING_IMAGE_EXPLORERPATH, SETTING_SCREENSIZE, SETTING_SOUND, SETTING_VSYNC, SETTING_HERTZ, SETTING_JOYSTICK, SETTING_MOUSE, SETTING_CUSTOM, SETTING_ESC, SETTING_NEXTSYNC_EXPLORERPATH, SETTING_NEXTSYNC_EXPLORERPATH_HISTORY, SETTING_NEXTSYNC_SYNCONCE,
SETTING_NEXTSYNC_ALWAYSSYNC, SETTING_NEXTSYNC_SLOWTRANSFER, SETTING_DEFAULT_TAB_WHEN_OPENING, SETTING_TRANSFER_SUBTAB, SETTING_WARN_IMAGE_NEARLY_FULL, SETTING_NO_PROMPT_ON_DELETION, SETTING_COLOR_UP_DIRECTORY, SETTING_COLOR_DIR_NAME, SETTING_COLOR_DIR_TYPE, SETTING_COLOR_FILE_NAME,
SETTING_COLOR_FILE_EXT, SETTING_COLOR_FILE_SIZE, SETTING_COLOR_GENERAL_TEXT, SETTING_COLOR_RETRO_LOG, SETTING_COLOR_BACKGROUND, SETTING_DESKTOP_THEME, SETTING_IMAGE_HISTORY, SETTING_ZXDB_LAST_MODE, SETTING_ZXDB_LAST_QUERY, SETTING_CONTENT_DISCLAIMER_AGREED, SETTING_BG_OPACITY, SETTING_AVAIL_CHECK, SETTING_MULTI_SEARCH, SETTING_SEARCH_AUTOCOMPLETE, SETTING_SEARCH_SORT_MODE, SETTING_GALLERY_ANIM_MODE,
SETTING_GALLERY_ROWS_PER_PAGE, SETTING_GALLERY_COLS, SETTING_GALLERY_IMG_SIZE, SETTING_GALLERY_SLIDESHOW_SECS, SETTING_GETIT_VIEW_MODE, SETTING_ZXDB_VIEW_MODE,
SETTING_ZXART_VIEW_MODE, SETTING_ZXART_LANGUAGE, SETTING_FAVORITES, SETTING_FAVORITES_VIEW_MODE,
SETTING_ALLINONE_VIEW_MODE, SETTING_ALLINONE_PYGAME_MODE, SETTING_ALLINONE_PYGAME_ANIM, SETTING_BG_IMAGE, SETTING_CRASH_LOG_ENABLED, SETTING_MAME_COMMAND_LINE_PARAMETERS,
SETTING_DISABLE_NO_EMULATOR_TOAST, SETTING_MAME_ROM_CHOICE, SETTING_MAME_UPDATE_CHECK, SETTING_MAME_INSTALLED_TAG, SETTING_MAME_ASPECT, SETTING_MAME_SOUND, SETTING_MAME_MOUSE, SETTING_MAME_JOYSTICK, SETTING_MAME_ESC, SETTING_MAME_FLATPAK, SETTING_MAME_FLATPAK_ROMPATH, SETTING_MAME_RS232_ESP, SETTING_MAME_RS232_ESP_PORT, SETTING_MAME_RS232_ESP_VERBOSE, SETTING_MAME_RS232_ESP_IP, SETTING_CSPECT_RS232_ESP, SETTING_ALIEN_FLOYD_BG, SETTING_ALIEN_FLOYD_TAB, SETTING_ALIEN_FLOYD_HISCORE, SETTING_ALIEN_FLOYD_HISCORES,
SETTING_NEXTSYNC_SEND_CONFLICT, SETTING_NEXTSYNC_PYGAME_MODE, SETTING_NEXTSYNC_PYGAME_ANIM, SETTING_NEXTSYNC_REMOTE_EXPLORER, SETTING_NEXTSYNC_RE_AUTOSTART, SETTING_NEXTSYNC_VERIFY_CRC, SETTING_NEXTSYNC_SESSIONS, SETTING_NEXTSYNC_DROP_SILENT_NEXT, SETTING_NEXTSYNC_REMOTE_CWD, SETTING_NEXTSYNC_RE_LOCAL_DIR, SETTING_NEXTSYNC_RE_LOCAL_SORT, SETTING_NEXTSYNC_RE_NEXT_SORT, SETTING_NEXTSYNC_EXTRA_DRIVES, SETTING_NEXTSYNC_HTTP_BRIDGE, SETTING_NEXTSYNC_HTTP_PORT, SETTING_NEXTSYNC_HTTP_CONNECTION_LIMIT, SETTING_NEXTSYNC_HTTP_VERBOSE, SETTING_NEXTSYNC_HTTP_TOKEN_ENABLED, SETTING_NEXTSYNC_HTTP_TOKEN, SETTING_MCP_SERVER, SETTING_MCP_PORT, SETTING_MCP_TOKEN_ENABLED, SETTING_MCP_TOKEN, SETTING_SDCARD_PYGAME_LOG, SETTING_SDCARD_SPLITTER, SETTING_GETIT_SPLITTER, SETTING_SDCARD_HSPLITTER, SETTING_NEXTSYNC_RE_SPLITTER, SETTING_NEXTSYNC_RE_LOG_SPLITTER, SETTING_HELP_PYGAME_LOG, SETTING_RETRO_LOG_FONT_SIZE, SETTING_GENERAL_FONT_SIZE, SETTING_RE_UPDATE_PROMPT, SETTING_SYNC5_IMG_AUTODEPLOY,
SETTING_ITCHIO_API_KEY, SETTING_SHOW_ITCHIO_TAB, SETTING_ITCHIO_VIEW_MODE, SETTING_CSPECT_UPDATE_CHECK, SETTING_CSPECT_DISCARD_RESTRICTED_UPDATES, SETTING_CSPECT_MCP, SETTING_CSPECT_MCP_PORT, SETTING_ZXNEXTREMOTE_UPDATE_CHECK, SETTING_ZXNU_UPDATE_CHECK, SETTING_DOTN_LAST_VERSION, SETTING_ZXNR_UPDATE_PATH, SETTING_DELETE_TO_RECYCLE_BIN, SETTING_QLNEXTREMOTE_UPDATE_CHECK, SETTING_QLNR_UPDATE_PATH,
SETTING_GETIT_ITEM_RETRO, SETTING_ZXDB_ITEM_RETRO, SETTING_ZXART_ITEM_RETRO, SETTING_ITCHIO_ITEM_RETRO, SETTING_FAVORITES_ITEM_RETRO, SETTING_UI_LANGUAGE,
SETTING_WIZARD_ENABLED, SETTING_WIZARD_INTRO_SHOWN, SETTING_WIZARD_FONT_SIZE, SETTING_WIZARD_SP_OFFERED, SETTING_SETTINGS_ADVANCED, SETTING_LEGACY_NEXTSYNC_TAB,
SETTING_WINDOW_SCREEN, SETTING_WINDOW_SIZE, SETTING_SDCARD_TREE_COLS, SETTING_IMAGE_TREE_COLS, SETTING_RE_LOCAL_COLS, SETTING_RE_NEXT_COLS, SETTING_RE_REMOTE_CWDS, SETTING_RE_MACHINE_NAMES, SETTING_RE_MACHINE_COLORS,
SETTING_SDCARD_TREE_FONT, SETTING_IMAGE_TREE_FONT, SETTING_RE_LOCAL_FONT, SETTING_RE_NEXT_FONT, SETTING_NEXTSYNC_TREE_FONT,
SETTING_EMULATOR_COLORS)


def nextsync_verify_crc_enabled(cfg):
    """Settings 'NextSync — Verify CRC …' (9.7.3), decoded the default-ON way:
    a key never saved is "" (the CONFIG_FILE_SETTINGS pre-seed) and an
    upgraded cfg carries `nextsync_verify_crc=` empty after its first save -
    both mean ON. Only an explicit false/0/no turns the check off."""
    v = cfg.get(SETTING_NEXTSYNC_VERIFY_CRC, "") if cfg else ""
    return str(v or "").strip().lower() not in ("false", "0", "no")


def log_size(n):
    """A byte count as the NextSync console spells it (9.7.21): KILOBYTES,
    and megabytes beside them once it passes a megabyte —

        40 B · 512 B · 1.5 KB · 6.8 KB · 100 KB · 4096 KB (4.0 MB)

    A decimal only below 10 KB, where one matters; whole kilobytes above,
    where it is noise. Deliberately its own function and not the panes'
    ``_human_size`` ("6.8 K"): a Size column wants every row one width,
    a log line has room to say what the unit is and to carry both.

    Under a kilobyte the count is spelled in BYTES. Kilobytes all the way
    down would print "0.0 KB" for the 40 bytes a transfer managed before
    it died — a line whose whole job is to say how far it got, saying
    nothing. The megabyte suffix is decided by the kilobyte figure that is
    actually SHOWN, so 1048575 bytes cannot print "1024 KB" bare while one
    byte more prints "1024 KB (1.0 MB)".

    Lives in this module because the -listen WORKER writes those lines and
    the dependency runs config -> workers -> explorer."""
    if n is None:
        return ""
    n = float(n)
    if n < 1024:
        return f"{int(n)} B"
    kb = n / 1024.0
    shown = round(kb)
    text = f"{kb:.1f} KB" if kb < 10 else f"{shown:.0f} KB"
    if shown >= 1024:
        text += f" ({kb / 1024.0:.1f} MB)"
    return text


def nextsync_sessions_enabled(cfg):
    """Settings 'NextSync — Sessions' (9.7.20), decoded the default-ON way
    nextsync_verify_crc_enabled uses: "" (never saved / an upgraded cfg) and
    anything but an explicit false/0/no mean ON — the multi-Next roster of
    up to RE_MAX_PEERS seats every release since 9.5.x has had. OFF is the
    single-seat mode: the '-listen' server treats a Next dialing in while
    one is seated as the SAME machine coming back over a dead link (ESP
    reset, Wi-Fi blink), drops the held link and seats the newcomer in its
    place at once, keeping the seat's id and the pane it drives. That is
    the pairing for ZX Next Remote 1.2.5's Listener, which re-dials up to
    six times after a lost link, and for its own n2n "Sessions" row, whose
    Off means the same one-seat assertion."""
    v = cfg.get(SETTING_NEXTSYNC_SESSIONS, "") if cfg else ""
    return str(v or "").strip().lower() not in ("false", "0", "no")


def nextsync_drop_silent_next_enabled(cfg):
    """Settings 'Drop a silent Next after 2 minutes' (9.7.47), decoded the
    default-ON way nextsync_sessions_enabled uses: "" (never saved / an
    upgraded cfg) and anything but an explicit false/0/no mean ON. On, a
    ZX Spectrum Next seat dialing from another machine (a real Next, or an
    emulator on another PC) that has said nothing for
    zxnu_workers.NEXT_PEER_SILENCE_LIMIT (120 s) is taken for gone, and
    Disconnect drops a silent one after NEXT_DROP_SILENCE (10 s) - the cure
    for a Next hard-reset under a live ESP link, which sends no FIN. OFF
    keeps such a seat on the pre-9.7.47 620 s PEER_SILENCE_LIMIT path with
    no Disconnect drop (counted, since 9.7.47, from the end of the last turn
    and past a freeze of this PC; the TCP keepalive and the purge of a dead
    seat's quits apply to every such seat either way): the setting for a
    CSpect (UART Replacement plugin) or another Next held paused in a
    debugger. Read by
    the '-listen' worker at every idle tick through a 0-arg hook, so a flip
    applies at once. QLNextRemote seats keep their own 9.7.45 rule either
    way, and seats dialing from this PC (MAME through Unite, loopback)
    keep the 620 s path either way."""
    v = cfg.get(SETTING_NEXTSYNC_DROP_SILENT_NEXT, "") if cfg else ""
    return str(v or "").strip().lower() not in ("false", "0", "no")


def apply_tree_column_widths(tree, pref):
    """Apply a saved ``"w1,w2,..."`` column-width string to a QTreeView.

    The restore half of the last-look UX set (9.5.14). Forgiving on
    purpose: a missing/garbled value leaves Qt's defaults exactly as
    before the feature existed, extra widths beyond the model's columns
    are ignored by Qt, and widths under 24 px are skipped so a stray 0
    can never vanish a column for good."""
    if tree is None:
        return
    try:
        widths = [int(v) for v in str(pref).split(",") if v.strip()]
    except (TypeError, ValueError):
        return
    for i, w in enumerate(widths):
        if w >= 24:
            tree.setColumnWidth(i, w)


# Ctrl+wheel explorer font zoom: the clamp both halves agree on (the live
# zoom in zxnu_workers.bind_tree_font_zoom and the restore below).
TREE_FONT_MIN_PT = 6
TREE_FONT_MAX_PT = 28


def apply_tree_font_pt(tree, pref):
    """Apply a saved item font size (pt) to an explorer QTreeView.

    The restore half of the Ctrl+wheel font zoom (the live half is
    zxnu_workers.bind_tree_font_zoom). Forgiving like
    apply_tree_column_widths: a missing/garbled/out-of-range value leaves
    the widget's default font untouched. The header inherits the view
    font, so it follows by itself."""
    if tree is None:
        return
    try:
        pt = int(str(pref).strip())
    except (TypeError, ValueError):
        return
    if TREE_FONT_MIN_PT <= pt <= TREE_FONT_MAX_PT:
        f = tree.font()
        f.setPointSize(pt)
        tree.setFont(f)

IMAGE_BUTTONS_SIZE = 190
DISK_ARROWS_BUTTONS_SIZE = 30

# ── The "Next" chrome ────────────────────────────────────────────────────
# App-wide widget-chrome stylesheet (applied once to the QApplication):
# deep navy surfaces with the app's magenta/cyan retro accents, matching
# the wizard bubble and the sidebar sprites. It deliberately styles ONLY
# the chrome — buttons, inputs, combos, group boxes, scrollbars, menus,
# tooltips, headers, selections — and never touches QLabel, the tab bar,
# item foreground colors or pane backgrounds, which stay owned by the
# desktop-theme engine (the panes are always dark by design, so this
# chrome reads correctly under every theme). Widget-level stylesheets
# (color swatches, splitter pills, wizard bubble) override it as before.
NEXT_CHROME_QSS = (
    "QPushButton, QToolButton {"
    " background-color: #222248; color: #e6e6fa;"
    " border: 1px solid #4a4a8a; border-radius: 4px; padding: 3px 10px; }"
    "QPushButton:hover, QToolButton:hover {"
    " background-color: #2a2a58; border-color: #ff3cff; }"
    "QPushButton:pressed, QToolButton:pressed {"
    " background-color: #191938; }"
    "QPushButton:checked, QToolButton:checked {"
    " background-color: #35356a; border-color: #3cd8e8; }"
    "QPushButton:disabled, QToolButton:disabled {"
    " color: #8888aa; background-color: #1b1b38; border-color: #33335a; }"
    "QLineEdit, QSpinBox, QPlainTextEdit {"
    " background-color: #101024; color: #e6e6fa;"
    " border: 1px solid #4a4a8a; border-radius: 3px; padding: 2px 6px;"
    " selection-background-color: #ff3cff; selection-color: #ffffff; }"
    "QLineEdit:focus, QSpinBox:focus { border-color: #3cd8e8; }"
    "QComboBox {"
    " background-color: #1c1c3c; color: #e6e6fa;"
    " border: 1px solid #4a4a8a; border-radius: 3px; padding: 2px 8px; }"
    "QComboBox:hover { border-color: #ff3cff; }"
    "QComboBox QAbstractItemView {"
    " background-color: #16162e; color: #e6e6fa;"
    " border: 1px solid #4a4a8a;"
    " selection-background-color: rgba(255, 60, 255, 80); }"
    "QGroupBox {"
    " border: 1px solid #4a4a8a; border-radius: 6px; margin-top: 12px; }"
    "QGroupBox::title {"
    " color: #3cd8e8; subcontrol-origin: margin; left: 10px;"
    " padding: 0 6px; }"
    "QScrollBar:vertical {"
    " background: transparent; width: 12px; margin: 0; }"
    "QScrollBar:horizontal {"
    " background: transparent; height: 12px; margin: 0; }"
    "QScrollBar::handle {"
    " background: #3a3a6e; border-radius: 5px; }"
    "QScrollBar::handle:vertical { min-height: 24px; }"
    "QScrollBar::handle:horizontal { min-width: 24px; }"
    "QScrollBar::handle:hover { background: #5a5ab0; }"
    "QScrollBar::add-line, QScrollBar::sub-line {"
    " height: 0; width: 0; }"
    "QCheckBox::indicator, QRadioButton::indicator {"
    " width: 14px; height: 14px;"
    " background-color: #101024; border: 1px solid #4a4a8a; }"
    "QCheckBox::indicator { border-radius: 3px; }"
    "QRadioButton::indicator { border-radius: 7px; }"
    "QCheckBox::indicator:hover, QRadioButton::indicator:hover {"
    " border-color: #3cd8e8; }"
    "QCheckBox::indicator:checked, QRadioButton::indicator:checked {"
    " background-color: #ff3cff; border-color: #ff3cff; }"
    "QCheckBox::indicator:disabled, QRadioButton::indicator:disabled {"
    " background-color: #1b1b38; border-color: #33335a; }"
    "QProgressBar {"
    " background-color: #101024; color: #e6e6fa;"
    " border: 1px solid #4a4a8a; border-radius: 4px; text-align: center; }"
    "QProgressBar::chunk {"
    " border-radius: 3px; background: qlineargradient(x1:0, y1:0,"
    " x2:1, y2:0, stop:0 #ff3cff, stop:1 #3cd8e8); }"
    "QMenu {"
    " background-color: #16162e; color: #e6e6fa;"
    " border: 1px solid #4a4a8a; }"
    "QMenu::item:selected { background-color: rgba(255, 60, 255, 80); }"
    "QMenu::separator { height: 1px; background: #33335a; margin: 3px 8px; }"
    "QToolTip {"
    " background-color: #101028; color: #ffff9c;"
    " border: 1px solid #ff3cff; }"
    "QHeaderView::section {"
    " background-color: #1c1c3c; color: #cfcfef;"
    " border: 1px solid #33335a; padding: 3px 6px; }"
    "QAbstractItemView {"
    " selection-background-color: rgba(255, 60, 255, 70);"
    " selection-color: #ffffff; }")

# Alpha the explorer viewports are painted at, so the animated
# BackgroundWidget behind them keeps showing through - the look the app has
# always had. It lives HERE and not in the stored colour on purpose:
# qcolor_to_hex serialises #rrggbb only, so a translucent pick would lose its
# alpha on the round-trip through hdfg.cfg.
NEXT_VIEWS_BG_ALPHA = 216


def contrasting_text_hex(background_hex):
    """The default item text colour for a given ground: light on a dark one,
    black on a light one.

    Derived rather than a setting of its own, because it has to hold for ANY
    colour the user picks. It only decides the rows that carry no foreground
    brush of their own. It was written for the two local explorers that used
    to be plain QFileSystemModels (SD Card, NextSync classic): they took the
    OS palette's text colour, so a light Windows theme drew them BLACK - fine
    on the stock white viewport they used to have, invisible once the ground
    became dark. Both are painted by ColoredFileSystemModel now (the SD Card
    pane since 9.7.37, the Classic sync tree since 9.7.39), and the image
    explorer and both Remote Explorer sides set their own brushes too, so in
    the file explorers this is only the fallback for a cell nobody paints (a
    folder's blank Size); it still colours any other view the rule covers
    whose items set no brush.
    """
    col = QColor(background_hex)
    if not col.isValid():
        col = QColor(DEFAULT_COLOR_BACKGROUND)
    # Rec. 601 luma - the cheap perceptual brightness, good enough to pick a
    # side. The threshold sits well clear of both defaults (#0d0d20 -> 15,
    # #ffffff -> 255).
    luma = 0.299 * col.red() + 0.587 * col.green() + 0.114 * col.blue()
    return HIGH_CONTRAST_COLOR if luma > 140 else DEFAULT_COLOR_GENERAL_TEXT


def views_background_qss(background_hex, alpha=NEXT_VIEWS_BG_ALPHA):
    """The app-wide viewport rule for the file explorers, built from the
    user's "Background" colour (Settings -> Local file explorers & App Text
    Colors).

    Companion to NEXT_CHROME_QSS, appended to it by the desktop-theme
    engine. Applied under EVERY variant: this used to be a constant that the
    engine skipped for the "light" variant, which left the panes on the
    platform's stock white while the item colours stayed tuned for a dark
    ground - green file names on white, unreadable on a Windows classic/light
    theme. The ground is now a setting instead of a consequence of the OS
    theme, and the Desktop Theme is what its tooltip always said it was: a
    chooser of FONT colours.
    """
    col = QColor(background_hex)
    if not col.isValid():
        col = QColor(DEFAULT_COLOR_BACKGROUND)
    return ("QTreeView, QTableView, QListView, QTextBrowser {"
            f" background-color: rgba({col.red()}, {col.green()}, {col.blue()}, {alpha});"
            f" color: {contrasting_text_hex(background_hex)};"
            " border: 1px solid #33335a; }")


# Splitter-handle style for Qt.Vertical splitters (SD Card explorers ⇄ log,
# GetIt results ⇄ MOTD): the default handle is invisible on dark themes, so
# users never discover they can resize the panes. Paint a centered
# translucent "grab pill" (the 120px side margins only shrink the painted
# box — the full handle stays grabbable) with the app's magenta accent on
# hover. Translucent grays read on light AND dark themes.
#
# Qt.VERTICAL SPLITTERS ONLY. Applied to a Qt.Horizontal splitter, Qt folds
# this rule's 120px side margins into the handle's WIDTH: measured offscreen,
# a 10px handle came out 250px wide — the big translucent square that sat
# between the Remote Explorer / SD Card panes when 9.7.2 first added their
# side-by-side splitters. Those use SPLITTER_HANDLE_QSS_HORIZONTAL below.
SPLITTER_HANDLE_QSS = (
    "QSplitter::handle:vertical {"
    " background: rgba(150, 150, 190, 70);"
    " border-top: 1px solid rgba(180, 180, 220, 110);"
    " border-bottom: 1px solid rgba(180, 180, 220, 110);"
    " border-radius: 4px; margin: 1px 120px; }"
    "QSplitter::handle:vertical:hover {"
    " background: rgba(255, 60, 255, 140);"
    " border-top: 1px solid rgba(255, 130, 255, 210);"
    " border-bottom: 1px solid rgba(255, 130, 255, 210); }")

# The Qt.Horizontal twin (Remote Explorer local ⇄ Next, SD Card local ⇄ image
# explorers, 9.7.2): a thin full-height translucent bar, same colours, same
# hover accent. The width is EXPLICIT and there is no vertical inset: on this
# orientation Qt turns margins into handle width rather than a shorter
# painted pill (the 250px square above), so the bar simply runs the pane's
# full height — which also keeps it visible on a short pane. 10px matches
# setHandleWidth(10) at every call site.
#
# The trailing ':vertical { margin: 0 }' is load-bearing, not tidiness. A
# stylesheet CASCADES to descendants, and the SD Card tab's horizontal
# splitter is nested inside sdcard_splitter, whose SPLITTER_HANDLE_QSS
# carries the ':vertical' rule with the 120px side margins — which Qt then
# folds into the NESTED handle's width exactly as above (measured offscreen:
# 250px inside a styled vertical splitter, 10px with this override, the
# parent's own pill unchanged). A rule on the child wins the cascade, so
# every horizontal splitter carrying this constant is immune wherever it
# is nested — no per-call-site remembering.
SPLITTER_HANDLE_QSS_HORIZONTAL = (
    "QSplitter::handle:horizontal {"
    " width: 10px; margin: 0 1px;"
    " background: rgba(150, 150, 190, 70);"
    " border-left: 1px solid rgba(180, 180, 220, 110);"
    " border-right: 1px solid rgba(180, 180, 220, 110);"
    " border-radius: 4px; }"
    "QSplitter::handle:horizontal:hover {"
    " background: rgba(255, 60, 255, 140);"
    " border-left: 1px solid rgba(255, 130, 255, 210);"
    " border-right: 1px solid rgba(255, 130, 255, 210); }"
    "QSplitter::handle:vertical { margin: 0px; }")

CSPECT_SCREEN_SIZES = (("Screen Size X1", "-w1"),("Screen Size X2", "-w2"),("Screen Size X3", "-w3"), ("Screen Size X4", "-w4"), ("Fullscreen", "-fullscreen"))
CSPECT_SOUND = (("Sound On", ""),("Sound Off", "-sound"))
CSPECT_SCREEN_SYNC = (("VSync On", "-vsync"),("VSync Off", ""))
CSPECT_JOYSTICK = (("Joystick On", "-joystick"),("Joystick Off", ""))
# CSpect captures the mouse by default; "-mouse" *disables* mouse capture. So
# "Mouse On" (default) passes nothing and "Mouse Off" passes "-mouse".
CSPECT_MOUSE = (("Mouse On", ""),("Mouse Off", "-mouse"))
CSPECT_FREQUENCY = (("50Hz", ""),("60Hz", "-60"))
# CSpect "-esc" *disables* the ESC key from quitting the emulator. On by default
# (index 1) so ESC does not accidentally quit CSpect: "Disable ESC Key On"
# (default) passes "-esc"; "Disable ESC Key Off" (index 0) passes nothing so ESC
# still exits.
CSPECT_ESC = (("Disable ESC Key Off", ""),("Disable ESC Key On", "-esc"))
# Default CSpect command-line parameters, editable in the Settings tab ("CSpect
# default launch parameters") and persisted to hdfg.cfg (SETTING_CUSTOM). Mirrors
# MAME_DEFAULT_COMMAND_LINE: the SD Card Utility group options (screen size,
# sound, VSync, joystick, mouse, frequency, ESC) are appended on top at launch.
CSPECT_DEFAULT_LAUNCH_PARAMETERS = "-basickeys -zxnext"

FONT_GREEN = QColor(0, 255, 0)
FONT_BLUE = QColor(0, 0, 255)
FONT_RED = QColor(255, 0, 0)

MAME_ROM_CHOICE = (("tbblue"), ("specnext_ks1"), ("specnext_ks2"), ("specnext_ks3"))
MAME_EXECUTABLE_NAME = "mame"

# MAME per-launch options exposed as combo boxes in the SD Card Utility's MAME
# group, mirroring the CSpect options. Each tuple is (label, argument); the
# first entry is the first-run default. These are appended dynamically at launch
# (see launch_mame) and are NOT baked into MAME_DEFAULT_COMMAND_LINE, so the
# user can flip them from the UI without editing the raw command line. Option
# names follow the specnext MAME guide (https://wiki.specnext.dev/MAME:Installing)
# and `mame -showusage`:
#   -aspect W:H            display aspect ratio (2:1 is the crisp-pixel default)
#   -sound <method>        audio output method: wasapi, xaudio2, portaudio or
#                          none ("Sound On" leaves MAME's own default backend)
#   -mouse                 enable host mouse capture (Kempston mouse)
#   -mouse_device none     disable the mouse control (wiki's recommended default)
#   -joystick              enable joystick input
#   -joystickprovider none disable joystick detection
MAME_ASPECT = (("Aspect 2:1", "-aspect 2:1"), ("Aspect 1:1", "-aspect 1:1"))
# MAME's "-sound" selects the audio output backend (per `mame -showusage`), not a
# simple on/off. "Sound On" (the first-run default) passes nothing so MAME keeps
# its own default backend; the middle entries force a specific method; "Sound
# Off" mutes with "-sound none". wasapi/xaudio2 are Windows-only backends.
MAME_SOUND = (
    ("Sound On", ""),
    ("Sound WASAPI", "-sound wasapi"),
    ("Sound XAudio2", "-sound xaudio2"),
    ("Sound PortAudio", "-sound portaudio"),
    ("Sound Off", "-sound none"),
)
MAME_MOUSE = (("Mouse Off", "-mouse_device none"), ("Mouse On", "-mouse"))
MAME_JOYSTICK = (("Joystick On", "-joystick"), ("Joystick Off", "-joystickprovider none"))
# MAME has no "-esc" option. "-confirm_quit" makes MAME prompt for confirmation
# before quitting, so pressing ESC no longer instantly exits — effectively
# disabling the ESC-to-quit behaviour. On by default (index 1) so ESC does not
# accidentally quit MAME: "Disable ESC Key On" (default) passes "-confirm_quit";
# "Disable ESC Key Off" (index 0) passes nothing so ESC still exits.
MAME_ESC = (("Disable ESC Key Off", ""), ("Disable ESC Key On", "-confirm_quit"))


# File types CSpect can load and start straight from the command line (passed
# as its trailing argument, resolved against the -mmc root). Used to decide
# whether the SD Card tab offers its "start CSpect with this file" actions —
# offering them on a readme.txt would just be noise.
CSPECT_AUTOSTART_EXTENSIONS = (".nex", ".sna", ".z80", ".tap", ".tzx", ".trd",
                               ".scl", ".dsk", ".slt", ".szx")


def cspect_can_autostart(path):
    """True when *path* looks like something CSpect can boot directly."""
    return bool(path) and str(path).lower().endswith(CSPECT_AUTOSTART_EXTENSIONS)


# File types MAME can load straight from the command line on the Next drivers,
# grouped by the media switch that takes them. The extension lists come from
# `mame -listmedia tbblue` (identical for specnext_ks1/ks2/ks3).
#
# Contrary to a widespread belief, a raw file needs NO software-list entry and
# no copy into a software/<system> folder: `mame tbblue -snapshot <host path>`
# boots an arbitrary .nex. The software-list route (hash/specnext_sd.xml) is
# for hash-matched SD-card images, which is a different mechanism entirely and
# cannot describe a file it has never seen. The path must be a HOST path — a
# path inside the mounted image means nothing to MAME's file loader.
#
# MAME also accepts .wav/.flac as cassettes and .raw as a quickload; those are
# deliberately left out. On an SD card such a name is far more likely to be
# ordinary audio or generic data than a Spectrum tape, and the point of these
# tables is to decide when the "start with this file" actions are worth
# offering — same reason CSPECT_AUTOSTART_EXTENSIONS stops short of .txt.
MAME_SNAPSHOT_EXTENSIONS = (".nex", ".sna", ".snx", ".snp", ".z80", ".sp",
                            ".spg", ".zx", ".ach", ".frz", ".sem", ".sit")
MAME_QUICKLOAD_EXTENSIONS = (".scr",)
MAME_CASSETTE_EXTENSIONS = (".tap", ".tzx", ".blk")


def mame_autostart_argument(path):
    """The MAME media switch that loads *path* (``-snapshot`` / ``-quickload``
    / ``-cassette``), or ``""`` when MAME cannot boot that file type."""
    lowered = str(path or "").lower()
    if not lowered:
        return ""
    if lowered.endswith(MAME_SNAPSHOT_EXTENSIONS):
        return "-snapshot"
    if lowered.endswith(MAME_QUICKLOAD_EXTENSIONS):
        return "-quickload"
    if lowered.endswith(MAME_CASSETTE_EXTENSIONS):
        return "-cassette"
    return ""


def mame_can_autostart(path):
    """True when *path* looks like something MAME can load directly."""
    return bool(mame_autostart_argument(path))


# What the "Start <emulator> with <file>" actions actually OFFER — narrower
# than what either emulator can technically be handed.
#
# CSpect CRASHES on a .tap passed as its trailing argument: observed exit
# 0xC0000094 (integer divide by zero) on gplotter.tap and 0xE0434352 (unhandled
# .NET exception) on sanxion128v3.tap, while every .nex launched normally. And
# MAME's -cassette only INSERTS a tape — the user still has to LOAD "" — so it
# is not a "start this file" experience either.
#
# The per-emulator tables above still describe what each emulator ACCEPTS
# (that knowledge is correct and used to pick MAME's media switch); this is the
# separate question of what is worth putting in a menu.
EMULATOR_AUTOSTART_OFFER_EXTENSIONS = (".nex",)


def emulator_offers_autostart(path):
    """True when a "Start <emulator> with <file>" action should be offered."""
    return bool(path) and str(path).lower().endswith(
        EMULATOR_AUTOSTART_OFFER_EXTENSIONS)


def mame_autostart_staging_dir():
    """Where to put a file extracted from the SD image before handing it to
    FLATPAK MAME.

    The obvious ``tempfile.mkdtemp()`` is wrong here: Flatpak gives every app a
    private ``/tmp``, and ``--filesystem=host`` deliberately excludes ``/tmp``
    (it is one of Flatpak's reserved root directories), so a copy left there is
    invisible to Flatpak MAME no matter what permissions it holds.

    A path under the user's home works from both sides: this app's manifest
    grants ``--filesystem=home`` (so the directory is written to the real home,
    not a sandbox-private one) and Flathub's org.mamedev.MAME grants
    ``--filesystem=home`` too, so it can read the file back.

    One fixed directory, cleared before each use, rather than a fresh temp dir
    per launch — nothing under ``~`` is cleaned up by the OS, so accumulating
    copies would just leak disk space.
    """
    return os.path.join(os.path.expanduser("~"), ".cache",
                        "zx-next-unite", "mame-autostart")


# Starting a file in MAME's ZX Spectrum Next (9.7.55): NextZXOS loads it, not
# MAME's -snapshot.
#
# Every MAME_ROM_CHOICE machine is a Next driver, and each boots the TBBlue
# firmware from the SD card, which loads the ROMs and soft-resets into
# NextZXOS about five seconds in. MAME's snapshot device has no delay on these
# drivers, so "-snapshot x.nex" poked the program into RAM at POWER-ON, before
# the firmware ran: the firmware then loaded over it and hung after its own
# reset (measured on MAME 0.289, specnext_ks2 and tbblue alike: the corrupted
# firmware screen, PC parked at $6011). Loading the same file later, once
# NextZXOS is up, starts a self-contained game, but not a program that leans
# on the OS: ZX Next Remote asks NextZXOS for memory (IDE_BANK) and finds
# its own files on the card, and a .nex poked in from the PC is neither
# booked by the OS nor on the card. So the file goes ON THE CARD and NextZXOS
# starts it the way a user would - the Command Line, CD into its folder,
# .nexload it - typed by a Lua autoboot script on the emulated membrane.
# MAME's natural keyboard is no use for that: on the Next it drops every
# symbol (", :, /, . and -, measured), so the script presses the SYMBOL
# SHIFT chords itself.
#
# A file already on the card is started IN PLACE (its folder is the current
# directory, as when the Browser starts it). One only on the PC, or whose card
# path cannot be typed with the characters below, is put into this folder
# first.
MAME_NEXT_CARD_STAGING_DIR = "/zxnu-start"
# Frames after the LAST machine reset before typing starts. The firmware's
# hand-over is a reset and NextZXOS reached its menu ~120 frames after it
# (MAME 0.289, NextZXOS 2.09), so 200 leaves a margin.
MAME_NEXTZXOS_SETTLE_FRAMES = 200
# No reset at all after this many frames: no NextZXOS to type into (the card
# does not boot), so the script says so and types nothing.
MAME_NEXTZXOS_GIVE_UP_FRAMES = 1500
# A typed line longer than this takes the staging route instead (~4 frames a
# character, and the Command Line is one editor line).
MAME_NEXTZXOS_MAX_LINE = 120
# What the script can type: letters (capitals through CAPS SHIFT), digits and
# the few symbols below (SYMBOL SHIFT chords). A FILE name gets no space, no
# quote and no colon - .nexload reads its argument raw - and must not start
# with "-" (an option to a dot command). A FOLDER may hold spaces: the CD
# line quotes it.
_NEXTZXOS_NAME_CHARS = frozenset(string.ascii_letters + string.digits + "._-")
_NEXTZXOS_DIR_CHARS = _NEXTZXOS_NAME_CHARS | frozenset(" /")
# Every character a generated line can contain, i.e. what the Lua typist must
# know. Pinned against the Lua's own table by tests/test_mame_autostart.py.
NEXTZXOS_TYPED_CHARS = _NEXTZXOS_DIR_CHARS | frozenset('":')


def nextzxos_card_launch_lines(card_path):
    """The two Command Line entries that start the .nex at *card_path* (a
    path on the image's first partition, as hdfmonkey names it): ``cd
    "c:/<folder>"`` and ``.nexload <name>``. ``None`` when the path cannot be
    typed (see ``_NEXTZXOS_*_CHARS``), names no .nex, or makes a line longer
    than ``MAME_NEXTZXOS_MAX_LINE`` - the caller stages the file then."""
    p = str(card_path or "").replace("\\", "/").strip()
    if not p:
        return None
    parts = [c for c in p.split("/") if c]
    if not parts or any(c in (".", "..") or c != c.strip() for c in parts):
        return None
    name, folders = parts[-1], parts[:-1]
    if (not name.lower().endswith(".nex") or name[0] == "-"
            or any(ch not in _NEXTZXOS_NAME_CHARS for ch in name)):
        return None
    folder = "/" + "/".join(folders)
    if any(ch not in _NEXTZXOS_DIR_CHARS for ch in folder):
        return None
    lines = ('cd "c:%s"' % folder, ".nexload " + name)
    if max(len(line) for line in lines) > MAME_NEXTZXOS_MAX_LINE:
        return None
    return lines


def nextzxos_staged_name(file_name):
    """The name a file gets in ``MAME_NEXT_CARD_STAGING_DIR``: the original
    when it can be typed (ZX Next Remote looks for its own files by name),
    else every untypeable character replaced by "_", kept short."""
    base = str(file_name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    stem, dot, ext = base.rpartition(".")
    if not dot:
        stem, ext = base, "nex"
    ext = "".join(ch for ch in ext if ch in _NEXTZXOS_NAME_CHARS) or "nex"
    stem = "".join(ch if ch in _NEXTZXOS_NAME_CHARS else "_" for ch in stem)
    stem = stem[:48].strip(".") or "start"
    if stem[0] == "-":
        stem = "_" + stem[1:]
    return stem + "." + ext


# MAME's own spellings of the autoboot options (with their short aliases).
# A launch that types into NextZXOS owns the autoboot script, so any the user
# typed into the MAME parameters box are dropped for that launch.
_MAME_AUTOBOOT_OPTIONS = ("-autoboot_script", "-script", "-autoboot_command",
                          "-ab", "-autoboot_delay")


def strip_mame_autoboot_options(tokens):
    """``(kept, dropped)``: *tokens* without any autoboot option and its value
    (see ``_MAME_AUTOBOOT_OPTIONS``), and the dropped pairs joined for a log
    line."""
    kept, dropped = [], []
    it = iter(list(tokens))
    for tok in it:
        if str(tok).lower() in _MAME_AUTOBOOT_OPTIONS:
            value = next(it, "")
            dropped.append(f"{tok} {value}".strip())
            continue
        kept.append(tok)
    return kept, dropped


def lua_string_literal(text):
    """*text* as a double-quoted Lua string literal: printable ASCII as is,
    every other UTF-8 byte as a three-digit decimal escape (three digits, so
    a digit that follows can never be read into the escape)."""
    out = ['"']
    for b in str(text).encode("utf-8"):
        if b == 0x5C:
            out.append("\\\\")
        elif b == 0x22:
            out.append('\\"')
        elif 32 <= b < 127:
            out.append(chr(b))
        else:
            out.append("\\%03d" % b)
    out.append('"')
    return "".join(out)


# The autoboot script. MAME runs it at power-on and AGAIN after every machine
# reset in the same Lua state, so the first run keeps its state in a global
# and a later run only restarts the settle count - until the typing has
# begun, after which a reset (the program's own, or the user's) changes
# nothing. Keys are held HOLD frames and released GAP frames, with a longer
# gap between two presses of the same key (the ROM's key scan must see it
# released): ~4 frames a character, measured reliable on a 63-character pair
# of lines including capitals, digits, "_", "-", a doubled digit and a space
# in a quoted folder. "l" is the NextZXOS menu's hotkey for Command Line.
_MAME_NEXTZXOS_LUA = r'''-- ZX-Next-Unite: start @@LABEL@@ through NextZXOS (generated per launch).
local LINES = { @@LINES@@ }
local LABEL = @@LABEL_LITERAL@@
local SETTLE, GIVE_UP = @@SETTLE@@, @@GIVE_UP@@
local HOLD, GAP, SAME_KEY_GAP, MENU_WAIT, LINE_WAIT = 2, 2, 6, 25, 30

local st = _G.zxnu_nexload
if st then
  if not st.started then st.left = SETTLE end
  return
end
st = { left = nil, started = false, frames = 0, plan = {}, step = 1,
       wait = 0, down = {}, ok = true }
_G.zxnu_nexload = st

local function say(text) print("ZX-Next-Unite: " .. text) end

local keys = {}
for _, port in pairs(manager.machine.ioport.ports) do
  if port.tag:match(":LINE%d$") then
    for name, field in pairs(port.fields) do
      local n = tostring(name)
      if n == "CAPS SHIFT" or n == "SYMBOL SHIFT" or n == "ENTER"
          or n == "SPACE" then
        keys[n] = field
      elseif n:match("^%w%s") then
        keys[n:sub(1, 1)] = field
      end
    end
  end
end

local SYM = { ['"'] = "p", [":"] = "z", ["/"] = "v", ["."] = "m",
              ["-"] = "j", ["_"] = "0" }

local function chord(ch)
  local names
  if ch == " " then names = { "SPACE" }
  elseif ch == "\r" then names = { "ENTER" }
  elseif SYM[ch] then names = { "SYMBOL SHIFT", SYM[ch] }
  elseif ch:match("%u") then names = { "CAPS SHIFT", ch:lower() }
  else names = { ch } end
  local fields = {}
  for _, n in ipairs(names) do
    if not keys[n] then return nil, n end
    table.insert(fields, keys[n])
  end
  return fields
end

local function add(fields, frames)
  table.insert(st.plan, { fields = fields, frames = frames })
end

local function plan_text(text)
  local prev
  for ch in text:gmatch(".") do
    local c, missing = chord(ch)
    if not c then
      say("cannot type '" .. ch .. "' (this machine has no " .. missing
          .. " key); " .. LABEL .. " was not started.")
      st.ok = false
      return
    end
    if prev and prev[#prev] == c[#c] then add({}, SAME_KEY_GAP) end
    add(c, HOLD)
    add({}, GAP)
    prev = c
  end
end

plan_text("l")
add({}, MENU_WAIT)
for _, line in ipairs(LINES) do
  plan_text(line .. "\r")
  add({}, LINE_WAIT)
end

local function on_frame()
  st.frames = st.frames + 1
  if not st.started then
    if st.left == nil then
      if st.frames == GIVE_UP then
        say("NextZXOS did not start (no reset after " .. GIVE_UP
            .. " frames), so " .. LABEL .. " was not started.")
      end
      return
    end
    st.left = st.left - 1
    if st.left > 0 then return end
    st.started = true
    if st.ok then say("typing the commands that start " .. LABEL) end
  end
  if not st.ok or st.finished then return end
  if st.wait > 0 then st.wait = st.wait - 1 return end
  for _, f in ipairs(st.down) do f:clear_value() end
  st.down = {}
  local s = st.plan[st.step]
  if not s then
    st.finished = true
    return
  end
  st.step = st.step + 1
  for _, f in ipairs(s.fields) do
    f:set_value(1)
    table.insert(st.down, f)
  end
  st.wait = s.frames - 1
end

if emu.add_machine_frame_notifier then
  st.sub = emu.add_machine_frame_notifier(on_frame)
else
  emu.register_frame_done(on_frame)
end
'''


def mame_nextzxos_autostart_lua(lines, label,
                                settle=MAME_NEXTZXOS_SETTLE_FRAMES,
                                give_up=MAME_NEXTZXOS_GIVE_UP_FRAMES):
    """The Lua autoboot script that types *lines* (each followed by ENTER) at
    NextZXOS's Command Line once the machine has booted. *label* names the
    program in the script's console lines. Refuses a line holding a
    character the script cannot type, rather than typing something else."""
    for line in lines:
        bad = sorted(set(line) - NEXTZXOS_TYPED_CHARS)
        if bad:
            raise ValueError(f"cannot type {bad!r} at the NextZXOS Command Line")
    label_text = str(label)
    values = {
        "LINES": ", ".join(lua_string_literal(x) for x in lines),
        "LABEL_LITERAL": lua_string_literal(label_text),
        # The first line is a Lua comment: no newline may end it early.
        "LABEL": "".join(ch if ch.isprintable() else "?" for ch in label_text),
        "SETTLE": str(int(settle)),
        "GIVE_UP": str(int(give_up)),
    }
    # One pass, so a file name that happens to spell a placeholder is
    # never substituted a second time.
    return re.sub(r"@@([A-Z_]+)@@", lambda m: values[m.group(1)],
                  _MAME_NEXTZXOS_LUA)


def emulator_option_argument(options, index):
    """The command-line argument for entry *index* of an emulator option tuple
    (any of the ``CSPECT_*`` / ``MAME_*`` ``(label, argument)`` tuples above),
    or ``""`` when the index is out of range.

    Position — never the label — identifies the entry. The SD Card tab's option
    combos show TRANSLATED labels, so ``currentText()`` no longer matches the
    English tuple entry and a label lookup would silently return nothing,
    dropping the option from the launch command line. The index is what
    ``hdfg.cfg`` has always stored for these combos anyway, which makes it the
    one stable key.
    """
    try:
        return options[int(index)][1]
    except (IndexError, TypeError, ValueError):
        return ""

# Options now driven by the MAME group combos above. They are stripped from any
# user-edited command-line params at launch so the combo selections are the
# single source of truth (never duplicated or in conflict). Flag options take no
# value; value options consume the following token.
MAME_COMBO_FLAG_OPTIONS = frozenset({"-mouse", "-nomouse", "-joystick", "-nojoystick", "-confirm_quit", "-noconfirm_quit"})
MAME_COMBO_VALUE_OPTIONS = frozenset({"-aspect", "-sound", "-mouse_device", "-joystickprovider"})

def strip_mame_combo_options(tokens):
    """Remove the aspect/mouse/joystick options (and their values) from a list of
    MAME command-line tokens so the values chosen in the MAME group combos are
    authoritative. Returns a new list; the input is left unchanged."""
    result = []
    skip_next = False
    for token in tokens:
        if skip_next:
            skip_next = False
            continue
        if token in MAME_COMBO_VALUE_OPTIONS:
            skip_next = True
            continue
        if token in MAME_COMBO_FLAG_OPTIONS:
            continue
        result.append(token)
    return result

# ── MAME's ESP (Wi-Fi module) card, 9.7.48 ────────────────────────────────
# The emulated Next's ESP8266 sits in MAME's "rs232_esp" slot, and the slot
# takes ONE card. Two can give the Next a network:
#
#   esp8266_at  MAME's own ESP8266 AT-firmware card (holub/mame PR #9,
#               October 2026): the AT dialect, the real networking (inside
#               MAME) and - the point - a serial rate that FOLLOWS the
#               AT+UART_CUR the dot sends, up to 2,000,000 baud. Every
#               .sync5 speed works through it, and nothing on this PC is
#               involved: no proxy, no -bitb socket.
#   null_modem  the bitbanger card espemu sits behind ("-bitb socket.<host>:
#               <port>"). Its baud is pinned to MAME's Machine Configuration
#               list, which tops out at 115200, while the Next's UART in
#               MAME has always followed its prescaler - so the moment
#               .sync5 switches to 1152000 or 2000000 the two ends cannot
#               hear each other and the dot says "No fast esp". Slow only.
#
# The launcher asks the installed MAME which cards it offers ("-listslots
# <machine>", ~0.2 s, cached per binary) and picks the built-in card when it
# is there, the proxy otherwise - a stock MAME, a Flatpak MAME or a build
# predating the PR keep working exactly as before. A hand-typed
# "-rs232_esp <card>" in the Settings MAME parameters box is an explicit
# choice and wins over the automatic pick (see choose_mame_esp_card).
MAME_ESP_SLOT = "rs232_esp"
MAME_ESP_CARD_BUILTIN = "esp8266_at"
MAME_ESP_CARD_PROXY = "null_modem"
# "-listslots" loads MAME's whole driver list; the native binary answers in
# ~0.2 s, a Flatpak launch in a few seconds. Bounded so a wedged binary can
# never hang the launch click - the probe then answers None and the launch
# falls back to the proxy, which is what every MAME could do before.
MAME_ESP_SLOT_PROBE_TIMEOUT_S = 20


def parse_mame_listslots(text):
    """Parse the output of ``mame -listslots <machine>`` into
    ``{slot_name: [option, ...]}`` for the ONE machine it was asked about.

    MAME prints fixed-width columns under a header line::

        SYSTEM           SLOT NAME        SLOT OPTIONS     SLOT DEVICE NAME
        ---------------- ---------------- ---------------- ------------------
        specnext_ks2     ram              2m               RAM

                         rs232_esp        esp8266_at       ESP8266 WiFi ...
                                          null_modem       RS-232 Null Modem

    The column edges are read from the header, never assumed: the widths
    are MAME's to change, and a parser that split on runs of spaces would
    mistake the "RS-232 Null Modem" description for extra columns. A slot
    name appears only on its block's first line (later lines carry the
    option alone), and blank lines separate blocks. Anything that is not
    that shape - an error message, an empty string, None - answers ``{}``,
    which the chooser reads as "unknown", never as "the slot is empty".
    """
    if not text:
        return {}
    lines = str(text).replace("\r\n", "\n").split("\n")
    header = None
    for i, line in enumerate(lines):
        up = line.upper()
        if "SLOT NAME" in up and "SLOT OPTIONS" in up:
            header = i
            break
    if header is None:
        return {}
    head = lines[header].upper()
    c_slot = head.find("SLOT NAME")
    c_opt = head.find("SLOT OPTIONS")
    c_dev = head.find("SLOT DEVICE")
    if c_dev < 0:
        c_dev = len(head) + 4096
    slots = {}
    current = None
    for line in lines[header + 1:]:
        if not line.strip():
            current = None
            continue
        if set(line.strip()) <= {"-", " "}:
            continue                      # the dashed underline
        slot = line[c_slot:c_opt].strip()
        option = line[c_opt:c_dev].strip()
        if slot:
            current = slot
            slots.setdefault(current, [])
        if current is None or not option:
            continue
        if option not in slots[current]:
            slots[current].append(option)
    return slots


def mame_typed_esp_card(tokens):
    """The card a hand-typed ``-rs232_esp <card>`` names in the MAME
    parameters, or ``""`` when there is none (a trailing ``-rs232_esp`` with
    no value counts as none). The LAST one wins, as MAME itself reads
    repeated options."""
    card = ""
    toks = [str(t) for t in (tokens or ())]
    for i, tok in enumerate(toks):
        if tok == "-" + MAME_ESP_SLOT and i + 1 < len(toks):
            nxt = toks[i + 1].strip()
            # A dangling "-rs232_esp" followed by another OPTION names no
            # card; reading "-aspect" as one would strip that option too.
            card = "" if nxt.startswith("-") else nxt
    return card


def esp_station_ip_setting(raw):
    """The saved RS232 ESP station address (``SETTING_MAME_RS232_ESP_IP``),
    normalised: a dotted quad, or ``""`` for automatic - this PC's primary
    address, resolved by the emulation itself when each emulator connects.
    Anything the emulation would refuse (a hand-edited hdfg.cfg, a host
    name, an address with a port, 0.0.0.0, a broadcast or a multicast
    address) reads as automatic rather than being handed to a Next as its
    address. ONE rule, the emulation's own (``espemu.is_station_ipv4``),
    so the saved value, the Settings box and the server can never
    disagree about what is an address."""
    import espemu    # stdlib-only leaf module; imported here, not at the top,
    #                  so this module's import stays as light as it was
    text = str(raw or "").strip()
    return text if espemu.is_station_ipv4(text) else ""


def choose_mame_esp_card(slot_options, typed=""):
    """Which card to put in the rs232_esp slot, as ``(card, reason)``.

    *slot_options* is the list the installed MAME offers for the slot (from
    ``parse_mame_listslots``), or None when the probe could not answer.
    *typed* is a hand-typed card from the MAME parameters box.

    Reasons, for the launch log: ``typed`` (the hand-typed card, offered -
    or unverifiable - so honoured), ``typed-missing`` (one of the two cards
    was typed but an ANSWERED probe does not list it: the automatic pick is
    taken instead, since passing it would make MAME refuse to start),
    ``typed-unsupported`` (the typed card is not one of the two this
    launcher wires - "pty", a typo - whether or not MAME offers it: the
    automatic pick, and the log must not claim the build lacks it),
    ``builtin`` (the MAME offers the built-in card), ``proxy`` (it does
    not), ``unknown`` (no probe answer: the proxy, the path every MAME
    could take before).

    An unknown probe never selects the built-in card: a wrong "esp8266_at"
    is a MAME that fails to start, a wrong "null_modem" is a Next that
    still connects at slow speed.
    """
    known = [str(o).strip().lower() for o in (slot_options or ())]
    want = (typed or "").strip().lower()
    reason = ""
    if want:
        if want not in (MAME_ESP_CARD_BUILTIN, MAME_ESP_CARD_PROXY):
            reason = "typed-unsupported"
        elif slot_options is None or want in known:
            return want, "typed"
        else:
            reason = "typed-missing"
    if slot_options is None:
        return MAME_ESP_CARD_PROXY, reason or "unknown"
    if MAME_ESP_CARD_BUILTIN in known:
        return MAME_ESP_CARD_BUILTIN, reason or "builtin"
    return MAME_ESP_CARD_PROXY, reason or "proxy"


def mame_esp_launch_tokens(tokens, card, port=None, host="127.0.0.1"):
    """The MAME argv with the chosen ESP card wired in: every hand-typed
    ``-rs232_esp``/``-bitb`` pair stripped (MAME must never see an option
    twice, and ``-bitb`` is an unknown option once the card is not the
    null_modem - the bitbanger "stream" device exists only there), then
    the card appended: ``-rs232_esp esp8266_at`` alone, or
    ``-rs232_esp null_modem -bitb socket.<host>:<port>`` for the proxy.
    Returns a new list; the input is left unchanged."""
    cleaned, skip = [], 0
    toks = [str(t) for t in (tokens or ())]
    for i, tok in enumerate(toks):
        if skip:
            skip -= 1
            continue
        if tok in ("-" + MAME_ESP_SLOT, "-bitb"):
            # Consume the VALUE only - a dangling option followed by another
            # "-option" must not take that option (and orphan its value).
            if i + 1 < len(toks) and not toks[i + 1].startswith("-"):
                skip = 1
            continue
        cleaned.append(tok)
    card = (card or "").strip().lower()
    if card == MAME_ESP_CARD_BUILTIN:
        return cleaned + ["-" + MAME_ESP_SLOT, MAME_ESP_CARD_BUILTIN]
    if port is None:
        raise ValueError("the null_modem card needs the espemu port")
    return cleaned + ["-" + MAME_ESP_SLOT, MAME_ESP_CARD_PROXY,
                      "-bitb", f"socket.{host}:{int(port)}"]


# The ROM/system (e.g. "tbblue"), the aspect/mouse/joystick options (chosen via
# the combos above) and the "-hard1 <image>" arguments are NOT part of this
# default: the ROM is chosen by the user (SETTING_MAME_ROM_CHOICE), the combo
# options are appended at launch, and "-hard1 <image>" is appended dynamically
# so the image is always the last argument passed to MAME.
MAME_DEFAULT_COMMAND_LINE = "{MAME_EXECUTABLE_NAME} -ui_active -nounevenstretch -video bgfx -bgfx_screen_chains unfiltered -window -skip_gameinfo"
# Previous defaults a saved cfg may still carry verbatim; each is migrated to
# MAME_DEFAULT_COMMAND_LINE on load so the Settings command-line box no longer
# shows now combo-controlled options — the hard-coded "-aspect 2:1" (aspect is a
# combo) and "-confirm_quit" (the ESC-confirm combo owns it). Launch-time
# stripping still handles any other custom occurrences (see launch_mame).
MAME_DEFAULT_COMMAND_LINE_LEGACY = "{MAME_EXECUTABLE_NAME} -ui_active -nounevenstretch -aspect 2:1 -video bgfx  -bgfx_screen_chains unfiltered -window -skip_gameinfo -confirm_quit"
# The prior default that hard-coded "-confirm_quit" before it became combo-driven.
MAME_DEFAULT_COMMAND_LINE_LEGACY_CONFIRM_QUIT = "{MAME_EXECUTABLE_NAME} -ui_active -nounevenstretch -video bgfx -bgfx_screen_chains unfiltered -window -skip_gameinfo -confirm_quit"
# Every legacy default that should migrate to MAME_DEFAULT_COMMAND_LINE on load.
MAME_DEFAULT_COMMAND_LINE_LEGACY_ALL = (
    MAME_DEFAULT_COMMAND_LINE_LEGACY,
    MAME_DEFAULT_COMMAND_LINE_LEGACY_CONFIRM_QUIT,
)
# Appended right before the image path at launch time.
MAME_HARD_DISK_PARAMETER = "-hard1"
# Setup guide for the ZX Spectrum Next MAME support. Notably it documents the
# one manual step the auto-install can't do for the user: obtaining the TBBLUE
# "boot ROM" (e.g. boot-30204.bin) without which MAME aborts with "Required
# files are missing". Surfaced after a successful install and when a launch
# fails for that reason.
MAME_INSTALL_WIKI_URL = "https://wiki.specnext.dev/MAME:Installing"
# The boot ROM package itself, tbblue.zip: the repo's own guide to building it
# from the GPLv3 FPGA sources - which four boot-*.bin go in it and why. The
# pair MAME shipped as v3.02.04 from 0.267 on turned out to be a release
# candidate; the package carries the FINAL pair under those names (what the
# Next driver's upstream, holub/mame, has hashed since 2026-07), so official
# MAME 0.289 shows a "ROMs incorrect" box and boots it. The RC pair is left
# out on purpose (2026-11-12): MAME finds zip members by CRC before name, so
# with it present official MAME booted the RC and never the final pair. Every
# "boot ROM missing" message and the Help tab link HERE (2026-11): the Help
# used to name a third-party copy on GitHub (NexCreator) that is gone (404),
# and the wiki page's own copy sits behind an anti-robot check and predates
# the final pair. The wiki URL above stays for MAME itself.
MAME_ROM_HOWTO_URL = "https://github.com/jclauzel/ZX-Next-Unite/blob/main/extra/MAME_ROM_HOWTO_CREATE.md"

# Flatpak launch support (Linux). When the user enables "Launch Mame with
# Flatpak" (SETTING_MAME_FLATPAK), MAME is started via the Flatpak CLI instead of
# a local binary — handy on distros where MAME is only available from Flathub
# (org.mamedev.MAME). The user-provided rom directory is appended as `-rompath`.
MAME_FLATPAK_APP_ID = "org.mamedev.MAME"
MAME_FLATPAK_COMMAND = ("flatpak", "run", MAME_FLATPAK_APP_ID)


def mame_flatpak_command():
    """The argv prefix that launches Flatpak MAME, sandbox-aware.

    When ZX Next Unite itself runs inside a Flatpak sandbox (FLATPAK_ID set),
    there is no `flatpak` binary on the sandbox PATH — the launch must be
    delegated to the host through `flatpak-spawn --host` (present in every
    Flatpak runtime; needs the org.freedesktop.Flatpak talk-name granted in
    the manifest). Unsandboxed installs keep calling `flatpak` directly.
    """
    if os.environ.get("FLATPAK_ID"):
        return ("flatpak-spawn", "--host") + MAME_FLATPAK_COMMAND
    return MAME_FLATPAK_COMMAND


def mame_flatpak_supported():
    """True where the "Launch Mame with Flatpak" option is offered — Linux only,
    since Flatpak is a Linux packaging system."""
    return platform.system() == "Linux"


def default_mame_flatpak_rompath():
    """Default ``-rompath`` for a Flatpak MAME launch: a ``roms`` folder in the
    user's home directory (e.g. ``/home/<user>/roms``). Flatpak MAME is
    sandboxed, so the user points it at a directory they control that holds the
    boot ROM (tbblue.zip) and any others."""
    return os.path.join(os.path.expanduser("~"), "roms")


def find_mame_executable():
    """Return the full path to the MAME executable if it can be found on the
    system PATH, otherwise None.

    On Windows the executable is typically ``mame.exe``; on Linux/macOS it is
    ``MAME_EXECUTABLE_NAME`` (``mame``). ``shutil.which`` already appends the
    platform's executable extensions, but we check the explicit ``.exe`` name
    on Windows as a fallback for robustness.
    """
    # The additional search paths first (9.7.73): a folder named on purpose
    # outranks whatever is on PATH.
    exe = (MAME_EXECUTABLE_NAME + ".exe" if platform.system() == "Windows"
           else MAME_EXECUTABLE_NAME)
    candidate = find_in_search_paths((exe,))
    if candidate:
        return candidate
    candidate = shutil.which(MAME_EXECUTABLE_NAME)
    if candidate is None and platform.system() == "Windows":
        candidate = shutil.which(MAME_EXECUTABLE_NAME + ".exe")
    return candidate


# ── MAME auto-install (Windows) ───────────────────────────────────────────
# The official MAME Windows binaries are published on GitHub as self-extracting
# 7-Zip archives named ``mame<ver>b_x64.exe`` / ``mame<ver>b_arm64.exe`` (the
# ``b`` = binaries; ``s`` is the source build). These SFX .exe files extract
# silently from the command line with ``<sfx> -o<dir> -y``, so no external 7-Zip
# or extra Python dependency is needed. We query the "latest release" endpoint,
# pick the asset matching this CPU architecture, download it, and unpack it into
# ``downloads/mame/`` (see the UI's install_mame flow and find_mame_in_downloads).
MAME_GITHUB_LATEST_RELEASE_API = "https://api.github.com/repos/mamedev/mame/releases/latest"
# The full release list (https://github.com/mamedev/mame/releases) behind the
# install picker: rather than silently taking the newest build, the install
# offers the recent releases so a specific one can be chosen — handy to put an
# older MAME back and exercise the startup update check against it.
MAME_GITHUB_RELEASES_API = "https://api.github.com/repos/mamedev/mame/releases"
# How many recent releases that picker lists, and how many the API is asked
# for: a few spare so releases without a Windows build still leave ten choices.
MAME_RELEASE_PICKER_COUNT = 10
MAME_RELEASE_FETCH_COUNT = 15


def mame_windows_asset_arch():
    """Return the MAME Windows binary architecture tag for this machine — either
    ``"x64"`` or ``"arm64"`` — or ``None`` when the automatic install is not
    supported here (non-Windows, or an unrecognised CPU). MAME publishes only
    64-bit Windows binaries, so 32-bit hosts return ``None``."""
    if platform.system() != "Windows":
        return None
    machine = (platform.machine() or "").lower()
    if machine in ("arm64", "aarch64"):
        return "arm64"
    if machine in ("amd64", "x86_64", "x64"):
        return "x64"
    return None


def mame_auto_install_supported():
    """True only on platforms where the app can download/update a precompiled
    MAME build itself: 64-bit Windows (the ``…b_<arch>.exe`` self-extractors).

    ``False`` on Linux and macOS — neither ships an official precompiled MAME
    binary in the mamedev/mame GitHub release (the ``mame<ver>lx.zip`` asset is
    just the ``-listxml`` machine database, not a build; macOS has nothing). On
    those platforms the app only *detects* an existing MAME (``downloads/mame``
    first, then PATH; see :func:`resolve_mame_executable`) and shows the MAME
    group + Launch button — it never offers an install or a startup update
    check. Users install MAME via their distro/Flatpak (Linux) or Homebrew/
    SDLMAME (macOS)."""
    return mame_windows_asset_arch() is not None


def parse_mame_version_number(text):
    """Extract MAME's integer minor version from *text*, or ``None``.

    MAME versions increase monotonically (0.271, 0.272, 0.273 …) so the integer
    after the ``0.`` is enough to compare releases. This accepts either the
    GitHub release-tag form (``"mame0272"`` → 272) or a version string emitted by
    the binary (``"0.272"`` / ``"MAME v0.272 (mame0272)"`` → 272), so the same
    helper works for both the latest-release tag and the installed build's
    self-reported version.

    The dotted form must win over the tag form: a custom-patched build reports
    e.g. ``"0.288 (mame0238-18438-g4d332b6484f)"``, where the parenthesised part
    is a ``git describe`` of some older base tag — only the leading ``0.288`` is
    the build's real version.
    """
    if not text:
        return None
    s = str(text).lower()
    m = re.search(r"0\.(\d+)", s)         # version-string form, e.g. 0.272
    if not m:
        m = re.search(r"mame0*(\d+)", s)  # release-tag form, e.g. mame0272
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def mame_version_is_patched(text):
    """True when a ``mame -version`` output looks like a custom-patched build.

    An official build reports e.g. ``"0.288 (mame0288)"`` — the parenthesised
    tag matches the dotted version. A custom build's parenthesised part is a
    ``git describe`` of whatever base tag it was built from, e.g.
    ``"0.288 (mame0238-18438-g4d332b6484f)"`` — a different base number
    and/or a ``-<commits>-g<hash>`` suffix. Either disagreement means
    "patched"."""
    if not text:
        return False
    s = str(text).lower()
    dotted = re.search(r"0\.(\d+)", s)
    tag = re.search(r"mame0*(\d+)(-\S+)?", s)
    if not dotted or not tag:
        return False
    return tag.group(2) is not None or int(tag.group(1)) != int(dotted.group(1))


def select_mame_release_asset(release, arch):
    """Pick the Windows binaries self-extractor for *arch* out of a parsed GitHub
    "latest release" object.

    *release* is the decoded JSON dict from ``MAME_GITHUB_LATEST_RELEASE_API``
    and *arch* is a tag from :func:`mame_windows_asset_arch` (``"x64"`` /
    ``"arm64"``). MAME names the binary self-extractors ``mame<ver>b_<arch>.exe``
    (the ``b`` distinguishes them from the ``s`` source build), so match on that
    suffix. Up to and including 0.280 there was no arch in the name at all —
    the single 64-bit Windows build was ``mame<ver>b_64bit.exe`` — so that
    older spelling counts as an x64 build too, which keeps the install picker
    able to reach back past the 0.281 rename (arm64 builds only start there,
    and must never match it). Returns ``(tag_name, asset_name, download_url,
    size_bytes, sha256_or_None)`` for the first match — the hash comes from the
    GitHub API's per-asset ``digest`` field ("sha256:<hex>", None when the API
    doesn't publish one) and lets the installer verify the download before
    running the self-extractor. Returns ``None`` when the release carries no
    build for this arch.
    """
    if not isinstance(release, dict) or not arch:
        return None
    tag = release.get("tag_name") or ""
    suffixes = [f"b_{arch}.exe".lower()]
    if arch == "x64":
        suffixes.append("b_64bit.exe")
    assets = release.get("assets") or []
    for suffix in suffixes:
        for asset in assets:
            name = asset.get("name") or ""
            url = asset.get("browser_download_url") or ""
            if url and name.lower().endswith(suffix):
                try:
                    size = int(asset.get("size") or 0)
                except (TypeError, ValueError):
                    size = 0
                digest = str(asset.get("digest") or "")
                sha256 = (digest[7:].lower()
                          if digest.lower().startswith("sha256:") else None)
                return (tag, name, url, size, sha256)
    return None


def select_mame_release_assets(releases, arch, limit=MAME_RELEASE_PICKER_COUNT):
    """Pick this architecture's self-extractor out of every entry of a parsed
    GitHub *releases* list, newest MAME first — the choices the install picker
    offers so a specific build (not only the newest) can be installed.

    *releases* is the decoded JSON list from ``MAME_GITHUB_RELEASES_API``.
    Drafts and pre-releases are skipped, as is any release publishing no build
    for *arch* (a source-only or half-uploaded release). Ordering is by MAME's
    own version number rather than the API's chronological order, so a late
    re-upload of an old release cannot jump the queue. At most *limit* entries
    are returned (pass 0 for all of them).

    Each entry is a dict carrying what the install flow needs: ``tag``,
    ``asset_name``, ``url``, ``size``, ``sha256``, ``notes`` and ``version``
    (the integer from :func:`parse_mame_version_number`, ``None`` when the tag
    doesn't parse).
    """
    found = []
    for release in releases or []:
        if not isinstance(release, dict):
            continue
        if release.get("draft") or release.get("prerelease"):
            continue
        picked = select_mame_release_asset(release, arch)
        if not picked:
            continue
        tag, asset_name, url, size, sha256 = picked
        found.append({
            "tag": tag,
            "asset_name": asset_name,
            "url": url,
            "size": size,
            "sha256": sha256,
            "notes": str(release.get("body") or "").strip(),
            "version": parse_mame_version_number(tag),
        })
    # Unparseable tags sort last rather than blowing up the comparison.
    found.sort(key=lambda r: (r["version"] is not None, r["version"] or 0),
               reverse=True)
    return found[:limit] if limit else found


def zxnu_optional_install_hint(package):
    """Multi-line how-to-install hint for an optional package, shown on the
    greyed-out Settings toggles (and similar gates). Covers both a plain pip
    environment and a pipx install — a bare ``pip install`` cannot reach the
    isolated venv a pipx install runs from."""
    return (f"Install with:  python -m pip install {package}\n"
            f"For a pipx install:  pipx inject zx-next-unite {package}\n"
            "  (or everything:  pipx install --force \"zx-next-unite[full]\")\n"
            "then restart ZX-Next-Unite.")


def _zxnu_normalized_machine(machine=None):
    """Map platform.machine() spellings onto the two arch tags the release
    workflow uses in asset names ('x86_64' / 'arm64'); '' when unknown."""
    m = (machine if machine is not None else platform.machine()).strip().lower()
    if m in ("amd64", "x86_64", "x64"):
        return "x86_64"
    if m in ("arm64", "aarch64"):
        return "arm64"
    return m


def select_zxnu_release_asset(release, sys_platform=None, machine=None):
    """Pick this app's own update package for the current platform out of a
    parsed GitHub "latest release" object (the decoded JSON dict from
    ``ZXNU_GITHUB_LATEST_RELEASE_API``).

    The release workflow (.github/workflows/release.yml) publishes one
    package per platform:

    - Windows: the single ``.exe`` asset (``zx-next-unite-v<ver>.exe``)
    - Linux:   ``zx-next-unite-v<ver>-linux-<arch>.tar.gz`` — a tarball
      holding one version-stamped onefile binary
    - macOS:   ``zx-next-unite-v<ver>-macos-<arch>.zip`` — a zip holding one
      version-stamped ``.app`` bundle

    Returns ``(asset_name, download_url, size_bytes, sha256_or_None)`` — the
    hash comes from the GitHub API's per-asset ``digest`` field — or ``None``
    when the release carries no package for this platform. When several
    archives match (e.g. macOS builds for two architectures), one whose name
    carries the current machine's arch tag is preferred, otherwise the first
    match wins.
    """
    if not isinstance(release, dict):
        return None
    plat = sys_platform if sys_platform is not None else sys.platform
    arch = _zxnu_normalized_machine(machine)

    def _matches(name):
        n = name.lower()
        if plat == "win32":
            return n.endswith(".exe")
        if plat.startswith("linux"):
            return n.endswith((".tar.gz", ".tgz")) and "linux" in n
        if plat == "darwin":
            return n.endswith(".zip") and "macos" in n
        return False

    candidates = []
    for asset in release.get("assets") or []:
        name = str(asset.get("name") or "")
        url = asset.get("browser_download_url") or ""
        if url and _matches(name):
            try:
                size = int(asset.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            digest = str(asset.get("digest") or "")
            sha256 = (digest[7:].lower()
                      if digest.lower().startswith("sha256:") else None)
            candidates.append((name, url, size, sha256))
    if not candidates:
        return None
    if arch:
        for cand in candidates:
            if arch in cand[0].lower():
                return cand
    return candidates[0]


def extract_zxnu_update_archive(archive_path, dest_dir):
    """Unpack a downloaded ZX-Next-Unite update package into *dest_dir* and
    return the absolute path of the runnable that came out of it (the Linux
    binary, or the macOS ``.app`` bundle directory).

    Only archives need this — the Windows update is a bare ``.exe``. Tarballs
    are extracted with the stdlib ``data`` filter (refuses absolute paths and
    parent-directory escapes; skipped on Pythons predating the PEP 706
    backport) and the binary gets its executable bit back.
    Zips are unpacked with macOS's ``ditto`` when available — it preserves
    the ``.app``'s internal symlinks and permissions — falling back to
    ``zipfile`` with mode/symlink restoration elsewhere (the fallback also
    keeps the tests runnable on Windows/Linux). Raises ``ValueError`` for an
    archive that holds nothing recognisable; propagates tar/zip/subprocess
    errors for corrupt downloads.
    """
    name = os.path.basename(archive_path).lower()
    dest_dir = os.path.abspath(dest_dir)
    os.makedirs(dest_dir, exist_ok=True)

    if name.endswith((".tar.gz", ".tgz")):
        with tarfile.open(archive_path, "r:gz") as tf:
            members = tf.getmembers()
            try:
                tf.extractall(dest_dir, filter="data")
            except TypeError:
                # Python without the PEP 706 backport (< 3.10.12, e.g. the
                # last python.org Windows installer for 3.10). The archive
                # was already SHA-256-verified against the GitHub asset
                # digest, so extracting without the filter is acceptable.
                tf.extractall(dest_dir)
        for member in members:
            if member.isfile() and "/" not in member.name.strip("./"):
                out = os.path.join(dest_dir, member.name)
                os.chmod(out, os.stat(out).st_mode
                         | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                return os.path.abspath(out)
        raise ValueError(
            f"{os.path.basename(archive_path)} holds no top-level binary")

    if name.endswith(".zip"):
        ditto = shutil.which("ditto") if sys.platform == "darwin" else None
        if ditto:
            subprocess.run([ditto, "-x", "-k", archive_path, dest_dir],
                           check=True, capture_output=True)
            top_names = []
            with zipfile.ZipFile(archive_path) as zf:
                top_names = [i.filename for i in zf.infolist()]
        else:
            top_names = []
            with zipfile.ZipFile(archive_path) as zf:
                for info in zf.infolist():
                    fname = info.filename
                    target = os.path.abspath(os.path.join(dest_dir, fname))
                    if not target.startswith(dest_dir + os.sep):
                        raise ValueError(f"unsafe path in zip: {fname!r}")
                    top_names.append(fname)
                    mode = info.external_attr >> 16
                    if stat.S_ISLNK(mode):
                        link = zf.read(info).decode("utf-8", "replace")
                        os.makedirs(os.path.dirname(target), exist_ok=True)
                        if os.path.lexists(target):
                            os.remove(target)
                        os.symlink(link, target)
                        continue
                    zf.extract(info, dest_dir)
                    if mode and not info.is_dir():
                        os.chmod(target, stat.S_IMODE(mode))
        tops = []
        for fname in top_names:
            top = fname.strip("/").split("/")[0]
            if top and top not in tops:
                tops.append(top)
        for top in tops:
            if top.lower().endswith(".app"):
                return os.path.abspath(os.path.join(dest_dir, top))
        if len(tops) == 1:
            return os.path.abspath(os.path.join(dest_dir, tops[0]))
        raise ValueError(
            f"{os.path.basename(archive_path)} holds no .app bundle")

    raise ValueError(f"unsupported update package type: {name!r}")


CSPECT_EXECUTABLE_NAME = "CSpect"

def find_cspect_executable():
    """Return the path to the CSpect executable if it can be found, otherwise
    None.

    CSpect is a .NET assembly (``CSpect.exe``) that is conventionally placed in
    the same directory as zx-next-unite (see the in-app help). We therefore
    check the application directory first and then fall back to the system PATH
    so users who put CSpect on their PATH are also covered. On Linux/macOS
    CSpect is launched through mono, but the assembly file is still named
    ``CSpect.exe``.
    """
    exe_name = CSPECT_EXECUTABLE_NAME + ".exe"
    local_dir = os.path.dirname(os.path.abspath(sys.argv[0]))
    for candidate_dir in (local_dir, ZXNU_DATA_ROOT):
        local_candidate = os.path.join(candidate_dir, exe_name)
        if os.path.isfile(local_candidate):
            return local_candidate
    # The additional search paths (9.7.73), before the system PATH; of
    # several builds side by side in one of them, the newest.
    candidate = find_in_search_paths((exe_name,), rank=build_version_key)
    if candidate:
        return candidate
    candidate = shutil.which(CSPECT_EXECUTABLE_NAME)
    if candidate is None:
        candidate = shutil.which(exe_name)
    return candidate


def qcolor_to_hex(color: QColor) -> str:
    """Return a lowercase #rrggbb hex string for the given QColor."""
    return color.name().lower()

def hex_to_qcolor(hex_str: str) -> QColor:
    """Return a QColor from a #rrggbb hex string, falling back to white on error."""
    color = QColor(hex_str)
    return color if color.isValid() else QColor(255, 255, 255)


def readable_text_color(background: QColor) -> QColor:
    """Black or white - whichever reads on the given background.

    Used wherever the user picks a background colour freely (the Remote
    Explorer's per-machine tint): a hardcoded foreground is legible on
    half the colour wheel and invisible on the other half. sRGB relative
    luminance (Rec. 709 coefficients) with the usual 0.5-ish split, which
    is what the WCAG contrast ratio reduces to for a black/white choice.
    """
    r, g, b = background.redF(), background.greenF(), background.blueF()
    lum = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return QColor(0, 0, 0) if lum > 0.55 else QColor(255, 255, 255)


def emulator_color_key(name) -> str:
    """The cfg key under which ONE emulator's picked colour is stored.

    Keyed on the emulator, never on the label, because the same emulator
    wears three of them: "Mame" in the vertical strips, "Mame (flatpak)"
    once the Linux Flatpak toggle is on, and "🕹  Launch Mame" on the SD
    Card tab's button. There is one colour per emulator and all three
    surfaces have to find it, so every label collapses to "mame" /
    "cspect" here. An unrecognised label keeps its own lowercased
    alphanumerics, so a future emulator gets a stable key for free.
    """
    text = str(name or "").lower()
    for known in ("cspect", "mame"):
        if known in text:
            return known
    return "".join(ch for ch in text if ch.isalnum()) or "emulator"


def emulator_button_stylesheet(color) -> str:
    """The QPushButton rule painting an emulator's picked colour.

    Used for the SD Card tab's Launch buttons — the vertical strip tabs
    are hand-painted widgets and take the colour as a ``tint`` instead.
    The label flips between black and white (readable_text_color) because
    a fixed foreground is invisible on half the colour wheel, and the
    hover/pressed states are derived from the pick so the button still
    reacts. ``None`` returns "", which restores the app theme's own look.
    """
    if color is None:
        return ""
    if not isinstance(color, QColor):
        color = QColor(str(color))
    if not color.isValid():
        return ""
    fg = qcolor_to_hex(readable_text_color(color))
    return (f"QPushButton {{ background-color: {qcolor_to_hex(color)};"
            f" color: {fg}; border: 1px solid {qcolor_to_hex(color.darker(140))};"
            " border-radius: 3px; padding: 3px 8px; }"
            f"QPushButton:hover {{ background-color: {qcolor_to_hex(color.lighter(115))};"
            f" color: {fg}; }}"
            f"QPushButton:pressed {{ background-color: {qcolor_to_hex(color.darker(115))};"
            f" color: {fg}; }}"
            f"QPushButton:disabled {{ background-color: {qcolor_to_hex(color.darker(160))};"
            " color: #999; }")


def normalize_sd_image_path(raw) -> str:
    """Tidy an SD-card image path for display and storage.

    Strips any surrounding quotes and leading/trailing whitespace — older
    hdfg.cfg files and the file picker used to wrap the path in double quotes,
    e.g. ``"C:/temp/next.img"`` — and, on Windows, rewrites forward slashes to
    native backslashes so a mixed value like ``"C:/temp\\next.img"`` displays as
    ``C:\\temp\\next.img``.  On Linux/macOS separators are left untouched (a
    backslash is a legal filename character there), only the quotes/whitespace
    are removed, e.g. ``/home/user/next.img``.

    Paths containing spaces are preserved verbatim: hdfmonkey is run via an argv
    list and the emulators re-quote the path themselves at launch, so no
    surrounding quotes are needed here for ``C:\\temp\\ha ha\\next.img`` to load.
    Returns ``""`` for blank/empty input."""
    if not raw:
        return ""
    s = str(raw).strip()
    # Peel off one or more layers of matched surrounding quotes ("..." or '...').
    while len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        s = s[1:-1].strip()
    if platform.system() == "Windows":
        s = s.replace("/", "\\")
    return s


def normalize_history_folder(raw) -> str:
    """Tidy a FOLDER path for the two path boxes' remembered lists (9.7.22).

    The folder twin of :func:`normalize_sd_image_path`, and deliberately NOT
    the same function: this one writes FORWARD slashes on every platform,
    because both panes already speak forward slashes internally (the Remote
    Explorer's ``_sync_root`` / ``_browse_root``, the SD pane's ``dest``) and
    one canonical spelling is what lets ``history_index`` match a remembered
    row against a path the tree has just handed us.

    Strips surrounding quotes and whitespace, rewrites ``\\`` to ``/`` and drops
    a trailing ``/`` so ``C:/temp`` and ``C:/temp/`` are one entry - EXCEPT on a
    drive root, where the slash is put back: a bare ``C:`` is a PER-DRIVE
    relative path on Windows that ``os.path.isdir`` still answers True for, so
    a remembered drive root would quietly navigate somewhere else entirely.

    Returns ``""`` for blank input, and for any path carrying a character
    that hdfg.cfg cannot round-trip: ``|``, the separator the lists are
    stored under, or a newline, which would end the key's line. Both are
    illegal in a Windows path but legal in a POSIX folder name, and a value
    that cannot be read back must never be written - so such a folder is
    simply never remembered."""
    if not raw:
        return ""
    s = str(raw).strip()
    # Peel off one or more layers of matched surrounding quotes ("..." or '...').
    while len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        s = s[1:-1].strip()
    if not s:
        return ""         # BEFORE the rstrip below, or "   " would answer "/"
    s = s.replace("\\", "/")
    trimmed = s.rstrip("/")
    # Put the slash back on a root: a bare "C:" is a per-drive relative path,
    # and "/" rstrips to nothing at all.
    s = trimmed + "/" if (not trimmed or trimmed.endswith(":")) else trimmed
    return "" if any(ch in s for ch in ("|", "\n", "\r")) else s


# ---------------------------------------------------------------------------
# "Can an emulator still open this disk image?"  (9.6.2)
# ---------------------------------------------------------------------------
# CSpect and MAME each hold the .img/.hdf they were handed for as long as they
# run, and a second emulator handed the same file dies on it. The launch
# affordances ask these helpers first so a launch that cannot work is greyed
# out with a reason instead of failing inside the emulator.
#
# The three verdicts below are all a caller ever needs to branch on. Only BUSY
# greys anything: DENIED (a read-only file, an ACL, a Flatpak sandbox that
# cannot see the path) and MISSING are other failures with their own existing
# messages, and calling them "in use" would be a lie the user cannot clear.
IMAGE_WRITE_OK = "ok"
IMAGE_WRITE_BUSY = "busy"
IMAGE_WRITE_DENIED = "denied"
IMAGE_WRITE_MISSING = "missing"

# CreateFileW arguments for the Windows probe. The share mode is ZERO — an
# EXCLUSIVE request — and that is the whole trick, measured against both
# emulators on Windows 11:
#
#   MAME   opens -hard1 with FILE_SHARE_READ, so it refuses any second writer.
#          A plain open(path, "r+b") is enough to see it.
#   CSpect opens -mmc with full read/write sharing, so it refuses nobody. A
#          plain write-open SUCCEEDS while CSpect is running and the gate would
#          never fire — but an EXCLUSIVE request fails (ERROR_SHARING_VIOLATION)
#          because CSpect's handle exists at all.
#
# Asking for exclusive access therefore catches both, at the cost of also
# catching any other opener (a backup agent, an AV scanner mid-read). That
# trade is deliberate: a spurious grey-out clears on the next probe, whereas a
# missed one is the crash this feature exists to prevent.
_WIN_GENERIC_READ = 0x80000000
_WIN_GENERIC_WRITE = 0x40000000
_WIN_OPEN_EXISTING = 3
_WIN_ERROR_FILE_NOT_FOUND = 2
_WIN_ERROR_PATH_NOT_FOUND = 3
_WIN_ERROR_ACCESS_DENIED = 5
_WIN_ERROR_SHARING_VIOLATION = 32
_WIN_ERROR_LOCK_VIOLATION = 33


def probe_image_write_access(path):
    """Can this process take the disk image for writing right now?

    Returns one of IMAGE_WRITE_OK / _BUSY / _DENIED / _MISSING. Never raises
    and never modifies the file: the handle is opened and closed, nothing is
    read or written (r+b / O_RDWR do not truncate).

    PLATFORM HONESTY, because this is the whole limit of the feature:

    * Windows gets a real answer. The probe asks for EXCLUSIVE access, which
      Windows refuses with ERROR_SHARING_VIOLATION while any other process
      holds the file — which is exactly the state both emulators put it in.
    * Linux and macOS CANNOT answer. POSIX has no mandatory locking (Linux
      removed what little it had in 5.15) and neither emulator takes an
      advisory flock, so open(O_RDWR) succeeds no matter how many emulators
      have the image mounted. This returns OK there, and BUSY is only ever
      reached through the caller's own record of emulators IT launched.

    Cheap enough to call on a click: it is a metadata operation, no I/O on the
    2 GB of image behind it. Not cheap enough to call from a paint or hover
    path on a network/removable path, so callers cache the verdict.

    Related but different: ``_check_image_writable`` in zxnu_sdcard_ops.py is
    the pre-flight for a TRANSFER — same open(), plus a FAT free-cluster scan,
    and it reports its own message. This one answers only the launch question.
    """
    clean = normalize_sd_image_path(path)
    if not clean:
        return IMAGE_WRITE_MISSING
    if platform.system() == "Windows":
        try:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateFileW.restype = wintypes.HANDLE
            kernel32.CreateFileW.argtypes = [
                wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                wintypes.HANDLE]
            handle = kernel32.CreateFileW(
                clean, _WIN_GENERIC_READ | _WIN_GENERIC_WRITE,
                0,                     # share mode 0 == exclusive; see above
                None, _WIN_OPEN_EXISTING, 0, None)
            if handle != wintypes.HANDLE(-1).value:
                kernel32.CloseHandle(handle)
                return IMAGE_WRITE_OK
            err = ctypes.get_last_error()
        except Exception:              # noqa: BLE001 - a probe must never throw
            logging.exception("image write probe failed for %s", clean)
            return IMAGE_WRITE_OK      # unknown: never grey a button on a bug
        if err in (_WIN_ERROR_SHARING_VIOLATION, _WIN_ERROR_LOCK_VIOLATION):
            return IMAGE_WRITE_BUSY
        if err == _WIN_ERROR_ACCESS_DENIED:
            return IMAGE_WRITE_DENIED
        if err in (_WIN_ERROR_FILE_NOT_FOUND, _WIN_ERROR_PATH_NOT_FOUND):
            return IMAGE_WRITE_MISSING
        logging.info("image write probe: unexpected Windows error %s for %s",
                     err, clean)
        return IMAGE_WRITE_OK
    # POSIX. errno cannot distinguish "held by an emulator" (it never reports
    # that) from "not writable", so only the permission answers are real here.
    try:
        fd = os.open(clean, os.O_RDWR)
    except FileNotFoundError:
        return IMAGE_WRITE_MISSING
    except PermissionError:
        return IMAGE_WRITE_DENIED
    except OSError:
        logging.exception("image write probe failed for %s", clean)
        return IMAGE_WRITE_OK
    os.close(fd)
    return IMAGE_WRITE_OK


# ── How full is the FAT volume inside a disk image? ─────────────────────────
# The SD Card tab's usage gauge, its "nearly full" warning and the "volume is
# full" pre-flight of every transfer all ask this one reader. Each used to
# carry its own copy of a parser that read the partition table at byte 446 of
# the FILE - and a .hdf is not a bare disk: it starts with an RS-IDE header
# (0x216 bytes in v1.1, 0x80 in v1.0), so that parser read the header as the
# MBR, found garbage, and gave up. Every .hdf image showed "No image loaded"
# under its own listing, and the full-volume check never fired for one.
#
# The rule is to measure THE VOLUME HDFMONKEY MOUNTS, since hdfmonkey is what
# lists the image above the gauge and writes into it. Its FatFs finds it so:
#   * past an optional RS-IDE header, skipped by its own data-offset field. A
#     "halved" image (flag bit 0: one byte of every 16-bit word stored) is a
#     different layout, and is refused rather than misread;
#   * sector 0 FIRST, if it is a FAT boot sector (a jump instruction and a
#     valid BPB) - an unpartitioned "superfloppy", or a sector that is both a
#     boot sector and a partition table, which hdfmonkey mounts as the former;
#   * otherwise, when sector 0 carries 0x55AA, the four partition entries in
#     order: the first whose start sector is a FAT boot sector.
# FAT32 is recognised by the SHAPE of its boot sector (a 16-bit FAT size of
# zero), as Linux and hdfmonkey do, and not by cluster count: mkfs.fat -F 32
# and BusyBox write FAT32 volumes with fewer than 65525 clusters, and reading
# one as FAT16 counted the zero upper half of every used entry as free - the
# gauge stuck at ~50% on a full volume, the full-volume check never firing
# while hdfmonkey silently truncated the file being put. Cluster count then
# only splits FAT12 from FAT16, at FatFs's limits. The geometry is validated before a byte of the
# FAT is read, so a stray byte pattern answers None - never a plausible wrong
# number - and the gauge says "Usage unavailable".
FatUsage = _namedtuple("FatUsage", "free_clusters total_clusters cluster_bytes fat_bits")

_RS_IDE_MAGIC = b"RS-IDE\x1a"
_RS_IDE_HALVED = 0x01
_BOOT_JUMPS = (0xEB, 0xE9, 0xE8)     # what FatFs accepts as a boot sector's jump
# FAT12/16 cluster-count limits, INCLUSIVE, as hdfmonkey's FatFs draws them
# (MAX_FAT12 0xFF5, MAX_FAT16 0xFFF5) - one above Microsoft's and Linux's on
# purpose, since hdfmonkey is the reference: a plain `hdfmonkey create`
# of 2147450000 bytes makes a FAT16 volume of exactly 65525 clusters, which
# it reads and writes, and Microsoft's limit refused it.
_FAT12_MAX_CLUSTERS = 4085
_FAT16_MAX_CLUSTERS = 65525
_FAT32_MAX_CLUSTERS = 0x0FFFFFF4
_LOW_NIBBLE = bytes(b & 0x0F for b in range(256))


def _image_disk_offset(head):
    """Where the disk starts inside an image whose first bytes are *head*:
    past an RS-IDE header, else 0. None for a layout this cannot read."""
    if not head.startswith(_RS_IDE_MAGIC):
        return 0
    if len(head) < 11 or head[8] & _RS_IDE_HALVED:
        return None
    offset = struct.unpack_from("<H", head, 9)[0]
    # 0x16 is where the header's own fields end; the spec's two versions
    # use 0x80 and 0x216. Anything less overlaps the header itself.
    return offset if offset >= 0x16 else None


def _fat_geometry(vbr):
    """(bytes/sector, reserved sectors, FAT sectors, clusters, bytes/cluster,
    FAT bits) of a FAT boot sector, or None unless it is one hdfmonkey mounts.

    These are the tests of hdfmonkey's FatFs (check_fs, then mount_volume),
    because a sector hdfmonkey passes over sends it on to the partition table
    - and a reader that accepted it would measure a phantom volume while the
    explorer lists another (a FAT32 BPB without its "FAT32   " label, a FAT12
    one with no root entries and a 1024-byte sector were all measured that
    way, and all refused by hdfmonkey). So: a jump instruction; 512-byte
    sectors (hdfmonkey's only size); a power-of-two cluster size; reserved
    sectors; one or two FATs. FAT32 needs 0x55AA, its "FAT32   " label and no
    fixed root directory; FAT12/16 a root directory of whole sectors and at
    least 128 sectors. And a FAT with room for every cluster it claims. exFAT
    (sector-size field zero) and NTFS (no reserved sectors) fail here, as do
    an MBR's boot code and a sector that is not a boot sector at all."""
    if len(vbr) < 512 or vbr[0] not in _BOOT_JUMPS:
        return None
    bps = struct.unpack_from("<H", vbr, 11)[0]
    spc = vbr[13]
    rsvd = struct.unpack_from("<H", vbr, 14)[0]
    nfats = vbr[16]
    root_entries = struct.unpack_from("<H", vbr, 17)[0]
    total16 = struct.unpack_from("<H", vbr, 19)[0]
    fat_sz16 = struct.unpack_from("<H", vbr, 22)[0]
    total32 = struct.unpack_from("<I", vbr, 32)[0]
    fat_sz32 = struct.unpack_from("<I", vbr, 36)[0]
    if bps != 512:
        return None
    if spc == 0 or spc & (spc - 1):
        return None
    if rsvd == 0 or nfats not in (1, 2):
        return None
    fat_sz = fat_sz16 or fat_sz32
    total = total16 or total32
    if not fat_sz or not total:
        return None
    root_sectors = (root_entries * 32 + bps - 1) // bps
    data_start = rsvd + nfats * fat_sz + root_sectors
    if total <= data_start:
        return None
    clusters = (total - data_start) // spc
    if clusters < 1:
        return None
    if fat_sz16 == 0:                  # the FAT32 shape: see the section comment
        if (vbr[510:512] != b"\x55\xaa" or vbr[82:90] != b"FAT32   "
                or root_entries or clusters > _FAT32_MAX_CLUSTERS):
            return None
        bits = 32
    elif not root_entries or root_entries % 16 or not (
            total16 >= 128 or total32 >= 0x10000):
        return None
    elif clusters <= _FAT12_MAX_CLUSTERS:
        bits = 12
    elif clusters <= _FAT16_MAX_CLUSTERS:
        bits = 16
    else:
        return None                    # a FAT16 BPB cannot address this many
    # The FAT must have room for every cluster it claims to track - true of
    # every real volume, and the cheapest test that turns away a sector whose
    # numbers only happened to pass the ones above.
    if fat_sz * bps < _fat_bytes_needed(bits, clusters):
        return None
    return bps, rsvd, fat_sz, clusters, bps * spc, bits


def _fat_bytes_needed(bits, clusters):
    """Bytes of FAT that hold the entries of clusters 2 .. clusters+1."""
    if bits == 12:
        return ((clusters + 1) * 3) // 2 + 2
    return (clusters + 2) * (bits // 8)


def _count_free_clusters(fat, bits, clusters):
    """Free entries among clusters 2 .. clusters+1 of *fat* (bytes)."""
    if bits == 12:
        free = 0
        for c in range(2, clusters + 2):
            off = c * 3 // 2
            v = fat[off] | (fat[off + 1] << 8)
            if not ((v >> 4) if c & 1 else (v & 0xFFF)):
                free += 1
        return free
    size = bits // 8
    words = bytearray(fat[2 * size:(clusters + 2) * size])
    if bits == 32:
        # FAT32 entries are 28 bits wide; the top four are reserved and may
        # be set on a free entry. Clear them in the high byte of every
        # (little-endian) entry, and a free entry is then four zero bytes.
        words[3::4] = words[3::4].translate(_LOW_NIBBLE)
    # A zero word is zero in either byte order, so no byteswap is needed. One
    # C-speed count: ~7 ms for a million FAT32 entries (a Python loop, or 16
    # count() passes over the unmasked words, took 100+ ms, on the UI thread).
    entries = _array("H" if bits == 16 else "I")
    if entries.itemsize != size:        # no such platform today; stay exact
        return sum(1 for i in range(0, len(words), size)
                   if not any(words[i:i + size]))
    entries.frombytes(words)
    return entries.count(0)


def read_image_fat_usage(path):
    """The free space of the FAT volume in the .img / .hdf at *path*, as a
    FatUsage, or None when it cannot be read or is not FAT12/16/32.

    Never raises and never writes. Reads the boot sectors and the part of
    the FAT that maps the volume - a few MB on the largest cards - and
    nothing of the data area. See the section comment above for which volume
    it picks: the one hdfmonkey mounts."""
    clean = normalize_sd_image_path(path)
    if not clean:
        return None
    try:
        with open(clean, "rb") as f:
            base = _image_disk_offset(f.read(512))
            if base is None:
                return None

            def sector(byte_offset):
                f.seek(byte_offset)
                return f.read(512)

            first = sector(base)
            candidates = [base]                 # sector 0 first, as FatFs does
            if first[510:512] == b"\x55\xaa":
                for i in range(4):
                    lba = struct.unpack_from("<I", first, 446 + 16 * i + 8)[0]
                    if lba:
                        candidates.append(base + lba * 512)
            for volume in candidates:
                geometry = _fat_geometry(first if volume == base else sector(volume))
                if geometry is None:
                    continue
                bps, rsvd, _fat_sz, clusters, cluster_bytes, bits = geometry
                f.seek(volume + rsvd * bps)
                need = _fat_bytes_needed(bits, clusters)
                fat = f.read(need)
                if len(fat) < need:
                    return None                 # a truncated image: no guess
                free = _count_free_clusters(fat, bits, clusters)
                return FatUsage(free, clusters, cluster_bytes, bits)
    except Exception:                  # noqa: BLE001 - a gauge must never throw
        logging.debug("image FAT usage unreadable: %s", clean, exc_info=True)
    return None


UP_DIRECTORY = "[Up Directory..]"
DIRECTORY_CREATION_NOT_ALLOWED_CHARACTERS = ('"', '<', '>', ':', '\\', '/', '|', '?', '*', '!', '(',')', '.', "'", '$', '@')
HDFMONKEY_EXECUTABLE = "hdfmonkey"

# Top-level downloads folder (relative to the application directory). This is
# where the manual-fallback flow asks the user to drop a hand-downloaded
# hdfmonkey archive when the automatic download from specnext.com is blocked.
DOWNLOADS_ROOT_DIRNAME = "downloads"

# Root (relative to the application directory) scanned for an itch.io CSpect
# install. itch.io downloads land in per-author/game/version sub-folders here
# (e.g. itchio/mdf200/cspect/files/CSpect3_1_4_0/), and the exact author/slug
# depends on the item — plus a user may drop a manually-downloaded build here —
# so the whole itchio tree is walked rather than one hardcoded sub-path. The
# Windows builds ship hdfmonkey.exe alongside CSpect.exe.
DOWNLOADS_CSPECT_DIRNAME = os.path.join("downloads", "itchio")

# Sub-directory (relative to the application directory) where the standalone
# hdfmonkey auto-download (HDF_MONKEY_JJJS_URL) unpacks the build for the current
# platform, mirroring the itch.io CSpect layout: downloads/hdfmonkey/<platform>/.
DOWNLOADS_HDFMONKEY_DIRNAME = os.path.join("downloads", "hdfmonkey")

# Sub-directory (relative to the application directory) where the MAME
# auto-install (see MAME_GITHUB_LATEST_RELEASE_API) unpacks the latest official
# Windows binaries. The self-extractor drops mame.exe and its support tree here.
DOWNLOADS_MAME_DIRNAME = os.path.join("downloads", "mame")

# Sub-directory (relative to the application directory) where the OpenAL
# guided install (OPENAL_DOWNLOAD_URL) saves the official Windows installer
# archive and unpacks oalinst.exe before launching it.
DOWNLOADS_OPENAL_DIRNAME = os.path.join("downloads", "openal")


def hdfmonkey_platform_dirs():
    """Return candidate ``(platform_dirname, exe_filename)`` pairs, in priority
    order, naming the per-platform sub-folder that carries an hdfmonkey build
    runnable on the *current* platform.

    Both the itch.io CSpect package and the standalone hdfmonkey release
    (``hdfmonkey-…-jjjs.zip``) lay their builds out under the same per-platform
    folder names::

        windows-64/hdfmonkey.exe   (Windows)
        linux-musl/hdfmonkey       (Linux)
        macos-intel/hdfmonkey      (macOS, Intel)
        macos-mn/hdfmonkey         (macOS, Apple Silicon / "MN")

    The bare file name is shared across the Linux and both macOS builds, so
    callers must key off the platform folder rather than the file name. Returns
    an empty list on unrecognised platforms.
    """
    system = platform.system()
    if system == "Windows":
        exe = HDFMONKEY_EXECUTABLE + ".exe"
        return [("windows-64", exe)]
    exe = HDFMONKEY_EXECUTABLE
    if system == "Linux":
        return [("linux-musl", exe)]
    if system == "Darwin":
        machine = (platform.machine() or "").lower()
        # Prefer the build native to this Mac; fall back to the other. Apple
        # Silicon ("MN") can run the Intel binary through Rosetta 2, but an Intel
        # Mac can never run the arm64 build, so order accordingly.
        dirs = (["macos-mn", "macos-intel"]
                if machine in ("arm64", "aarch64")
                else ["macos-intel", "macos-mn"])
        return [(d, exe) for d in dirs]
    return []


def hdfmonkey_bundle_subpaths():
    """Return candidate ``(relative_subpath, exe_filename)`` pairs, in priority
    order, where the itch.io CSpect bundle ships an hdfmonkey build runnable on
    the *current* platform.

    The itch.io CSpect package carries hdfmonkey builds for every platform side
    by side under ``hdfmonkey/<platform>/`` (see ``hdfmonkey_platform_dirs`` for
    the per-platform folder names):

        hdfmonkey/windows-64/hdfmonkey.exe   (Windows)
        hdfmonkey/linux-musl/hdfmonkey       (Linux)
        hdfmonkey/macos-intel/hdfmonkey      (macOS, Intel)
        hdfmonkey/macos-mn/hdfmonkey         (macOS, Apple Silicon / "MN")

    Because the Linux and both macOS builds all share the bare file name
    ``hdfmonkey``, callers must match the full platform-specific *sub-path*
    rather than the file name — otherwise a binary built for another OS could be
    handed back. Returns an empty list on unrecognised platforms.
    """
    return [(os.path.join("hdfmonkey", d, exe), exe)
            for d, exe in hdfmonkey_platform_dirs()]


def hdfmonkey_needs_exec_bit():
    """True on Linux/macOS, where a freshly extracted itch.io hdfmonkey binary
    has no executable permission bit and must be ``chmod +x`` before it runs."""
    return platform.system() in ("Linux", "Darwin")


def hdfmonkey_chmod_instruction(hdfmonkey_path):
    """The exact shell command the user must run to make a bundled itch.io
    hdfmonkey executable. The path is quoted so spaces are handled."""
    return f'sudo chmod +x "{hdfmonkey_path}"'


def ensure_hdfmonkey_executable(hdfmonkey_path):
    """On Linux/macOS, make a bundled hdfmonkey binary executable if it isn't
    already, so it launches like a manually compiled build instead of failing
    with EACCES ("Permission denied").

    The itch.io CSpect package ships the Linux/macOS hdfmonkey without its
    executable permission bit. The binary lives under the user's own downloads
    directory, so a plain ``os.chmod`` (no sudo) is enough to add the bits.

    Returns True if the file is (now) executable, False on any failure. No-op
    that returns True on Windows; returns False for the bare ``hdfmonkey`` PATH
    default (not a real file) so callers don't assume a fix was applied."""
    if not hdfmonkey_needs_exec_bit():
        return True
    if not hdfmonkey_path or not os.path.isfile(hdfmonkey_path):
        return False
    try:
        mode = os.stat(hdfmonkey_path).st_mode
        if mode & 0o111:
            return True  # already executable
        os.chmod(hdfmonkey_path, mode | 0o111)
        return True
    except OSError:
        return False


def cspect_version_key(name):
    """Natural-order sort key for a CSpect build name so versioned names compare
    numerically rather than lexically (``CSpect3_1_4_0`` > ``CSpect3_1_3_0`` >
    ``CSpect3_0_15_2``).

    Any file extension (e.g. the ``.zip`` on an itch.io upload filename) is
    stripped first, so the key computed for an installed build folder
    (``CSpect3_1_4_0``) equals the one for its source archive
    (``CSpect3_1_4_0.zip``) — otherwise the trailing ``.zip`` token would make an
    identical version compare as *newer* and trigger a spurious update. Digit
    runs compare as ints, other runs as lower-case text."""
    stem = _version_stem(name)
    return [int(tok) if tok.isdigit() else tok.lower()
            for tok in re.split(r"(\d+)", stem)]


def _version_stem(name):
    """The build name with a real archive extension stripped and nothing else.

    ``os.path.splitext`` is the wrong tool here: on a DOTTED version it takes
    the last component for an extension, so ``zxnextremote-1.0.7`` became
    ``zxnextremote-1.0`` and every patch level of ZX Next Remote (1.0.3, 1.0.7,
    1.0.10) collapsed onto one key — the update sender then pushed whichever
    install folder it listed first, and the startup check compared an itch.io
    upload name that had kept its patch digit (its ``.zip`` really is an
    extension) against an install folder that had lost it. Only a suffix that
    is not purely numeric is an extension (``.zip``, ``.7z``); ``.7`` is a
    version component. CSpect's underscore names never hit this."""
    base = os.path.basename(name or "")
    root, ext = os.path.splitext(base)
    return root if ext and not ext[1:].isdigit() else base


def build_version_key(name):
    """Ordering key for an emulator/companion BUILD name that compares the
    version DIGITS first and only falls back to the surrounding text.

    :func:`cspect_version_key` splits the whole name into text/number runs, so
    the LEADING TEXT RUN decides a comparison before a single digit is looked
    at. That is right while every candidate carries the same prefix - and
    wrong the moment one does not. A ZX Next Remote release uploaded to
    itch.io as ``zxnextremote-zxnextremote-1.1.8.zip`` (the prefix typed
    twice) therefore beat ``zxnextremote-1.2.0`` on BOTH sides of the update
    check at once: ``zxnextremote-zxnextremote-`` > ``zxnextremote-``, so the
    doubled folder was picked as the newest INSTALL and the doubled upload as
    the newest RELEASE. The check compared 1.1.8 with itself and said "up to
    date", and because the version suffix then read ``zxnextremote-1.1.8``
    the remote self-update offer was suppressed outright (9.7.19).

    The digit runs in order are the primary key - ``(1, 2, 0)`` beats
    ``(1, 1, 8)`` whatever sits around them - and the lower-cased stem breaks
    the tie, so builds of the SAME version keep a stable order. Every
    same-prefix family compares exactly as it did before (CSpect's
    ``CSpect3_1_10_0`` > ``CSpect3_1_4_0``, the dotted
    ``zxnextremote-1.0.10`` > ``zxnextremote-1.0.7``), and an archive
    extension still keys equal to its extracted folder because
    :func:`_version_stem` strips it. Unlike ``cspect_version_key`` this key
    can never raise ``TypeError``: both halves are totally ordered.

    The tie-break is length-DESCENDING on purpose: every consumer sorts
    with ``reverse=True`` or compares with ``>``, so the SHORTER,
    canonical spelling has to come first - ``zxnextremote-1.1.7`` above
    the malformed ``zxnextremote-zxnextremote-1.1.7`` sitting beside it
    on disk. It orders a LIST and nothing else; the "is this newer?"
    comparators deliberately read the version half alone."""
    stem = _version_stem(name or "")
    digits = tuple(int(tok) for tok in re.findall(r"\d+", stem))
    return (digits, -len(stem), stem.lower())


def zxnextremote_name_version(name):
    """The bare version a ZX Next Remote package name carries - ``"1.2.0"``
    for ``zxnextremote-1.2.0`` - or ``""`` when it carries none.

    The prefix is stripped REPEATEDLY. A release uploaded to itch.io as
    ``zxnextremote-zxnextremote-1.1.8.zip`` extracts to a folder of that same
    name, and taking the suffix after ONE prefix left the version string
    ``"zxnextremote-1.1.8"`` - which ``_parse_dot_version`` rejects, so the
    remote self-update offer went silent instead of showing a wrong number
    (9.7.19). A name that does not start with the prefix at all still answers
    ``""``, exactly as the hand-rolled suffix slice this replaces did: the
    callers refuse an unknown version rather than send a build under one, and
    that refusal must not become unreachable for an arbitrary folder name. An
    archive extension is stripped too, so an upload filename and its
    extracted folder answer identically.

    What is left is then VALIDATED as three dotted integers, the same
    shape ``nextsync5._zxnr_staged_ver`` demands of a staged build;
    anything else is UNKNOWN and answers ``""``. Stripping alone is not
    enough: ``zxnextremote-beta`` would answer ``"beta"``, which is
    non-empty (so the callers' explicit refusal never fires) and
    unparseable (so the offer goes silent with no reason given) - the
    same silent shape as the bug above. A two-part ``"1.2"`` is worse
    than silent: the macro's step-0 check greps the version as a bare
    SUBSTRING of the .nex, and ``1.2`` matches inside a 1.2.0 build,
    staging a file under a version that is not its own.

    If ZX Next Remote ever ships a version that is not three dotted
    integers, this and its ``nextsync5`` twin must be relaxed together."""
    prefix = "zxnextremote-"
    stem = os.path.basename(_version_stem(name or ""))
    if not stem.lower().startswith(prefix):
        return ""
    while stem.lower().startswith(prefix):
        stem = stem[len(prefix):]
    stem = stem.strip()
    parts = stem.split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return ""
    return stem


def cspect_version_newer(candidate_name, installed_name):
    """True when the CSpect build *candidate_name* is a newer version than
    *installed_name* (both compared with :func:`build_version_key`).

    The key is version-digits-first (see that function): comparing the raw
    :func:`cspect_version_key` here let a longer TEXT prefix outrank a higher
    version number, which is how a ``zxnextremote-zxnextremote-1.1.8`` upload
    hid ``zxnextremote-1.2.0`` from both halves of the update check (9.7.19).
    ``build_version_key`` is totally ordered, so the old ``TypeError``
    fallback for heterogeneous names is no longer reachable.

    Only the VERSION half of the key is compared - a spelling is not a
    version. Letting the tie-break decide made the same build read as an
    upgrade over itself whenever the two sides spelled it differently (a
    canonical 1.1.8 install against the doubled 1.1.8 upload still listed
    on itch.io), and the startup check then offers that "update" on every
    single run, forever."""
    return (build_version_key(candidate_name)[0]
            > build_version_key(installed_name)[0])


def zxnextremote_sort_key(name):
    """Ordering key for a ZX Next Remote package/upload NAME (sort with
    ``reverse=True`` for newest first).

    :func:`build_version_key` is brand-agnostic and harvests every digit
    run in whatever text surrounds the version. That is right for CSpect,
    where every candidate is a ``CSpect<digits>`` folder, and wrong here:
    the ZXNR finder deliberately does NOT require a ``.nex``, so any
    directory a user parks in ``files/`` is a candidate, and a dated copy
    such as ``2026-backup-zxnextremote-1.0.0`` keys as ``(2026, 1, 0, 0)``
    and outranks 1.2.0 outright - which silences the update offer exactly
    as the doubled prefix did. This key asks
    :func:`zxnextremote_name_version` instead: a name that does not reduce
    to a real version is UNKNOWN and sorts BELOW every name that does, in
    both directions - never "newer", never the picker's top row (9.7.19).

    Ties on the version fall back to the shorter (canonical) spelling, so
    ``zxnextremote-1.1.7`` heads ``zxnextremote-zxnextremote-1.1.7``. Like
    build_version_key's, that tie-break orders a LIST and must never
    decide an update verdict - see :func:`zxnextremote_version_newer`."""
    version = zxnextremote_name_version(name)
    parts = tuple(int(p) for p in version.split(".")) if version else ()
    stem = _version_stem(name or "")
    return (1 if parts else 0, parts, -len(stem), stem.lower())


def zxnextremote_version_newer(candidate_name, installed_name):
    """True when ZX Next Remote build *candidate_name* is a newer VERSION
    than *installed_name* - the ZXNR twin of :func:`cspect_version_newer`.

    Only the known-flag and the version tuple of
    :func:`zxnextremote_sort_key` are compared, so an unknown name is
    never newer than a known one in either direction and a redundant
    spelling is never an upgrade over the same version."""
    return (zxnextremote_sort_key(candidate_name)[:2]
            > zxnextremote_sort_key(installed_name)[:2])


def find_installed_cspect_version(base_dir):
    """Return ``(version_name, cspect_exe_path)`` for the newest CSpect build
    installed under ``<base_dir>/downloads/itchio``, or ``(None, None)`` when no
    itch.io CSpect install is present.

    The version is taken from the executable's parent folder name (e.g.
    ``CSpect3_1_4_0``), which is exactly how the itch.io archive extracts (see
    ``zxnu_itchio.extract_zip``: ``files/CSpect3_1_4_0.zip`` →
    ``files/CSpect3_1_4_0/CSpect.exe``). Used by the startup update check to know
    which build to compare against the latest itch.io upload. The recursive walk
    can be slow, so callers run it on a background thread."""
    search_root = os.path.join(base_dir, DOWNLOADS_CSPECT_DIRNAME)
    if not os.path.isdir(search_root):
        return (None, None)
    target = (CSPECT_EXECUTABLE_NAME + ".exe").lower()
    best_name = None
    best_path = None
    for dirpath, _dirnames, filenames in os.walk(search_root):
        for filename in filenames:
            if filename.lower() != target:
                continue
            folder = os.path.basename(dirpath)
            # The full key, not the digits-only comparator: a same-version
            # tie must be settled by the key rather than by os.walk order.
            if best_name is None or (build_version_key(folder)
                                     > build_version_key(best_name)):
                best_name = folder
                best_path = os.path.join(dirpath, filename)
    return (best_name, best_path)


def find_installed_zxnextremote_version(base_dir):
    """Return ``(version_name, folder_path)`` for the newest ZX Next Remote
    build installed under ``<base_dir>/downloads/itchio/jclauzel/zxnextremote/
    files``, or ``(None, None)`` when none is present.

    The CSpect probe hunts an executable; ZX Next Remote ships ``.nex`` files,
    so the version is simply the newest EXTRACTED folder name (the archive
    stem, e.g. ``zxnextremote-1.0.2``) - exactly how the shared extract step
    lays versions out side by side, one folder per fetched build. Compared
    Ordered by :func:`zxnextremote_sort_key` - version digits first, and a
    folder whose name carries no readable version can never win - so a
    doubled ``zxnextremote-zxnextremote-1.1.8`` cannot hide 1.2.0 from the
    startup check that resolves through here (9.7.19). The unfiltered
    semantics are unchanged: no ``.nex`` is required, on purpose."""
    try:
        author, slug = "jclauzel", "zxnextremote"
        files_dir = os.path.join(base_dir, DOWNLOADS_CSPECT_DIRNAME,
                                 author, slug, "files")
        if not os.path.isdir(files_dir):
            return (None, None)
        best_name, best_path = None, None
        for name in os.listdir(files_dir):
            full = os.path.join(files_dir, name)
            if not os.path.isdir(full):
                continue
            if best_name is None or (zxnextremote_sort_key(name)
                                     > zxnextremote_sort_key(best_name)):
                best_name, best_path = name, full
        return (best_name, best_path)
    except OSError:
        return (None, None)


# The builds a ZX Next Remote release ships, spelled exactly like the
# artifact names (zxnextremote-<flavor>.nex) and like the listener's 'Y' ident
# type — one string has served both since ZXNR 1.0.2. It lives here rather than
# beside zxnu_remote_explorer's ZXNR_IDENT_TYPES (which is now an alias of it)
# because this module may not import the widget layer, and the itch.io tab
# needs the spelling to find a package's builds on disk (9.7.11). Three since
# 9.7.49: "zxnt" is ZX Next Transfer (ZXNR 1.6.0) — the n2n binary with a
# landing screen that is already listening, a third .nex in the package on the
# same wire, answering the same 'U' and 'K' ops. The order here is the order
# the remote update sends the OTHER flavors' builds alongside, so a reader
# that iterates it never needs a flavor name of its own.
ZXNR_NEX_FLAVORS = ("httpbridge", "n2n", "zxnt")

# The release each flavor FIRST shipped in (9.7.49). A package is complete when
# it holds every flavor its VERSION is due — so a 1.5.x package (two .nex) is
# still whole and still updates an n2n or httpbridge machine, while a 1.6.0
# package without its zxnt build is the half extract it looks like and is
# refused as one. A version that does not parse is due EVERY flavor: unknown
# is never "old" (the update refuses an unversioned package anyway,
# zxnextremote_package_binary). Hand-kept twin: nextsync5.ZXNR_FLAVOR_SINCE.
ZXNR_FLAVOR_SINCE = {"httpbridge": (0, 8, 0), "n2n": (0, 8, 0),
                     "zxnt": (1, 6, 0)}

# The title literal each .nex embeds: the remote update greps it as a bare
# substring of the staged blob and of every sibling's, as the wrong-file check
# (9.7.49). ZX Next Transfer's title bar reads "ZXNextTransfer <version>"
# (zxnr.h ZXNR_TITLE under ZXNR_ZXNT), the other two "ZXNextRemote <version>".
# The trap: the zxnt binary STILL carries the word "ZXNextRemote" in one of
# its messages, so the brand alone would pass an n2n build misnamed as the
# zxnt one — only the per-file banner tells them apart. The BRAND the macro
# carries ("ZXNextRemote", what the toast is titled after) is not this.
ZXNR_NEX_BANNERS = {"zxnt": "ZXNextTransfer"}
ZXNR_NEX_BANNER_DEFAULT = "ZXNextRemote"


def zxnextremote_nex_banner(nex_name):
    """The title banner ``zxnextremote-<flavor>.nex`` embeds, by the file's
    NAME (a path or a bare name, case-blind like the FAT it lands on):
    ``"ZXNextTransfer"`` for the zxnt build, ``"ZXNextRemote"`` for every
    other — a name that is no flavor's canonical one included, which keeps
    the pre-9.7.49 check for a hand-renamed .nex. Hand-kept twin:
    ``nextsync5._zxnr_nex_banner``."""
    base = os.path.basename(str(nex_name or "").replace("\\", "/")).lower()
    for flavor in ZXNR_NEX_FLAVORS:
        if base == "zxnextremote-{}.nex".format(flavor):
            return ZXNR_NEX_BANNERS.get(flavor, ZXNR_NEX_BANNER_DEFAULT)
    return ZXNR_NEX_BANNER_DEFAULT


def zxnextremote_flavors_due(version):
    """The flavors a ZX Next Remote package of *version* must hold to be
    complete, in :data:`ZXNR_NEX_FLAVORS` order: every flavor whose
    :data:`ZXNR_FLAVOR_SINCE` release is at or below it. *version* is the
    bare ``"1.6.0"`` a package folder's name carries
    (:func:`zxnextremote_name_version`); one that does not parse is due
    EVERY flavor. Hand-kept twin: ``nextsync5._zxnr_flavors_due``."""
    try:
        parsed = tuple(int(p) for p in str(version or "").strip().split("."))
    except ValueError:
        parsed = ()
    if not parsed:
        return tuple(ZXNR_NEX_FLAVORS)
    return tuple(f for f in ZXNR_NEX_FLAVORS
                 if parsed >= ZXNR_FLAVOR_SINCE.get(f, (0, 0, 0)))


def zxnextremote_package_flavors(folder):
    """The builds a ZX Next Remote package folder actually holds, as a subset
    of :data:`ZXNR_NEX_FLAVORS` in that order — ``()`` when it holds no
    ``.nex`` at all, i.e. it is not a package.

    One ``os.listdir`` and a case-insensitive name compare: the Next's FAT and
    the Windows disk a package is usually authored on are case-blind while a
    Linux checkout is not, the same rule :func:`read_deploypak` resolves its
    manifest entries under."""
    try:
        names = {n.lower() for n in os.listdir(folder)}
    except OSError:
        return ()
    return tuple(f for f in ZXNR_NEX_FLAVORS
                 if "zxnextremote-{}.nex".format(f) in names)


def find_installed_zxnextremote_versions(base_dir):
    """EVERY ZX Next Remote build extracted under ``<base_dir>/downloads/
    itchio/jclauzel/zxnextremote/files``, newest first (9.7.11).

    Returns a list of ``(folder_name, folder_path, version, flavors)``: the
    extract folder's name (``zxnextremote-1.1.4``), its absolute path, the
    bare version the name carries (``"1.1.4"``, or ``""`` when the folder
    carries none - :func:`zxnextremote_name_version`, which strips a
    REPEATED prefix) and the builds it holds
    (:func:`zxnextremote_package_flavors`). Folders holding no ``.nex`` are
    NOT listed — a half-extracted directory is not a build a user could send —
    and the ``.zip`` the extract step leaves beside each folder drops out on
    ``isdir``.

    :func:`find_installed_zxnextremote_version` answers with the newest ONE
    and is deliberately left as it is (it does not check for a ``.nex``, and
    the startup update check resolves through it). This is the same layout,
    the same walk and the same key (:func:`zxnextremote_sort_key`),
    so a version picker built on it can never disagree with that check about
    which build is the newest COMPLETE one."""
    try:
        author, slug = "jclauzel", "zxnextremote"
        files_dir = os.path.join(base_dir, DOWNLOADS_CSPECT_DIRNAME,
                                 author, slug, "files")
        names = os.listdir(files_dir)
    except OSError:
        return []
    found = []
    for name in names:
        full = os.path.join(files_dir, name)
        if not os.path.isdir(full):
            continue
        flavors = zxnextremote_package_flavors(full)
        if not flavors:
            continue
        version = zxnextremote_name_version(name)
        found.append((name, full, version, flavors))
    # zxnextremote_sort_key, not cspect_version_key: the latter ranks by
    # the text prefix first, which floated a doubled zxnextremote-
    # zxnextremote-1.1.8 folder above zxnextremote-1.2.0 in this very
    # picker (9.7.19). It is totally ordered, so the old TypeError
    # fallback goes with it - and it is the SAME key
    # find_installed_zxnextremote_version uses, so the two can never
    # disagree about which build is the newest.
    found.sort(key=lambda row: zxnextremote_sort_key(row[0]), reverse=True)
    return found


def zxnextremote_package_binary(folder, flavor):
    """The ``zxnextremote-<flavor>.nex`` inside ONE chosen package folder, as
    ``(path, version, reason)`` — the per-package twin of
    ``zxnu_emulator_ops._resolve_zxnr_update_binary``, which always answers
    with the NEWEST install (9.7.11).

    The version is read with :func:`zxnextremote_name_version` (the prefix
    stripped repeatedly, then validated as three dotted integers), the
    same rule that resolver uses, so a chosen package and an automatic one are
    versioned identically — and an unnamed folder is refused rather than sent
    with an empty version, because the remote update's step-0 blob check
    degrades to a banner-only check without one and the httpbridge and n2n
    builds carry the same banner bytes (:func:`zxnextremote_nex_banner`). The
    reasons stay English (self-update advisories are
    documented untranslated); the caller frames them."""
    name = os.path.basename(os.path.normpath(folder)) if folder else ""
    version = zxnextremote_name_version(name)
    if not version:
        return None, None, (
            "the chosen folder ({}) does not carry a zxnextremote-<version> "
            "name, so its version is unknown".format(name or folder))
    nex = os.path.join(folder, "zxnextremote-{}.nex".format(flavor))
    if not os.path.isfile(nex):
        return None, None, (
            "the chosen build ({}) has no zxnextremote-{}.nex — this Next "
            "runs the {} transport, so that is the file the swap "
            "needs".format(name, flavor, flavor))
    return nex, version, ""


# ── QLNextRemote: the QL port's package, the ZXNR helpers' twins ─────────
# A QLNextRemote release is one zip, qlnextremote-X.Y.Z.zip, extracted (like
# a ZXNR build) into downloads/itchio/jclauzel/qlnextremote/files/
# qlnextremote-X.Y.Z/. The file the remote update pushes is the package's
# qemulator/qlnextremote_exe (and, from 1.7.0, qemulator/qlnexttransfer_exe
# for a QL Next Transfer seat — QLNR_FLAVOR_JOBS below; the other job rides
# alongside as a sibling): the form that starts with the 30-byte
# "]!QDOS File Header" (type 1 and the dataspace travel in the bytes, and the
# QL job sets them on its own file header when it receives the put). The
# version comes from the package folder's name, as for ZXNextRemote. The
# helpers are deliberate twins, not a prefix parameter on the ZXNR ones: the
# ZXNR path must stay byte for byte what it was.
QLNR_PACKAGE_PREFIX = "qlnextremote-"
QLNR_EXE_NAME = "qlnextremote_exe"
QLNR_EXE_RELPATH = os.path.join("qemulator", QLNR_EXE_NAME)
# The 30-byte prefix of the qemulator form: 18 magic bytes, the header
# length in words (15), the access byte, the type (1 = executable), the
# dataspace (big-endian) and 4 reserved bytes.
QLNR_QDOS_HEADER_MAGIC = b"]!QDOS File Header"
QLNR_QDOS_HEADER_LEN = 30

# The QL jobs a QLNextRemote release ships, by their Listener's 'Y' ident type
# (9.7.50). Two since QLNextRemote 1.7.0: "qlnt" is QL Next Transfer — the same
# job with the Home menu replaced by a landing screen that is already
# listening (ZX Next Transfer's QL twin), shipped in the SAME
# qlnextremote-X.Y.Z package as a second job, qemulator/qlnexttransfer_exe.
# The order is the order the remote update sends the OTHER job alongside, so a
# reader that iterates it never needs a flavor name of its own.
# zxnu_workers.RE_QLNR_IDENT_TYPES is derived from it (the QL rules: the short
# silence limit, Disconnect's drop, the exit purge); hand-kept twin:
# nextsync5.QLNR_FLAVORS.
QLNR_FLAVORS = ("qlnextremote", "qlnt")
# Each flavor's JOB file name — inside the package's qemulator/ folder and in
# the QL's HOME alike. NEVER format a job name from the ident: unlike ZXNR's
# zxnextremote-<flavor>.nex the ident is not the file stem ("qlnt" ->
# qlnexttransfer_exe). The two names are suffix-disjoint (neither ends with
# the other), which is what lets the QL Listener's relaunch rule (listener.c
# do_rename, a case-blind suffix test on its OWN job's name) and the gates
# below match by suffix without ever confusing the two jobs.
QLNR_FLAVOR_JOBS = {"qlnextremote": QLNR_EXE_NAME,
                    "qlnt": "qlnexttransfer_exe"}
# The release each job FIRST shipped in: a package is complete when it holds
# every job its VERSION is due — so a 1.3.x package (one job) still updates a
# QLNextRemote machine, while a 1.7.0 package without qlnexttransfer_exe is
# the half extract it looks like and is refused as one. 1.7.0 is the shared
# build number QLNextRemote jumped to for this release (from 1.3.6). A version
# that does not parse is due EVERY job: unknown is never "old". Hand-kept
# twin: nextsync5.QLNR_FLAVOR_SINCE.
QLNR_FLAVOR_SINCE = {"qlnextremote": (0, 0, 0), "qlnt": (1, 7, 0)}
# The per-job BANNER the wrong-file check greps (9.7.50, the 9.7.49 ZXNR rule
# for the QL): QL Next Transfer's title reads "QLNextTransfer <version>"
# (version.h QLNR_BRAND under QLNR_QLNT), and its _prog_name is the
# NUL-delimited "QLNextTransfer". The trap: the qlnt job STILL carries the
# word "QLNextRemote" — "A QLNextRemote Listener ..." names the PEER product
# on its Controller screen — so the brand alone would pass a qlnextremote
# build misnamed as the qlnt one. The BRAND the macro carries for both jobs
# stays "QLNextRemote" (the toast's title and the nine QL gates of the
# worker); only this banner differs.
QLNR_EXE_BANNERS = {"qlnt": "QLNextTransfer"}
QLNR_EXE_BANNER_DEFAULT = "QLNextRemote"


def qlnr_job_flavor(name):
    """The QL flavor whose JOB a file or wire *name* is, by a case-blind
    SUFFIX test — the QL Listener's own relaunch rule (listener.c do_rename:
    ``ci_suffix(to, QLNR_JOB)``), so "W:/HOME/qlnexttransfer_exe", its QDOS
    form "win1_HOME_qlnexttransfer_exe" and a package's
    ``…\\qemulator\\qlnexttransfer_exe`` all answer ``"qlnt"``. ``""`` for a
    name that is no job's (a ``.bak``/``.new``, a hand-renamed file). The
    suffixes are disjoint, so at most one flavor matches. Hand-kept twin:
    ``nextsync5._qlnr_job_flavor``."""
    s = str(name or "").strip().lower()
    for flavor in QLNR_FLAVORS:
        if s.endswith(QLNR_FLAVOR_JOBS[flavor]):
            return flavor
    return ""


def qlnextremote_exe_banner(name):
    """The banner a QL job of this *name* embeds (9.7.50):
    ``"QLNextTransfer"`` for ``…qlnexttransfer_exe``, ``"QLNextRemote"`` for
    every other name — a non-job name included, which keeps the pre-9.7.50
    check for a hand-renamed file. Keyed on the NAME, like
    :func:`zxnextremote_nex_banner`. Hand-kept twin:
    ``nextsync5._qlnr_exe_banner``."""
    return QLNR_EXE_BANNERS.get(qlnr_job_flavor(name), QLNR_EXE_BANNER_DEFAULT)


def qlnextremote_exe_foreign_banner(name, blob):
    """The OTHER job's banner a QL job of this *name* must not carry, when
    *blob* carries it; ``""`` when it is clean (9.7.50). Only the distinct
    banners count (:data:`QLNR_EXE_BANNERS`), never the default
    "QLNextRemote": every job names the PEER product with that word, so its
    presence proves nothing. What it closes is the residual 9.7.49 left open
    for ZXNR: a qlnt build misnamed qlnextremote_exe contains "QLNextRemote"
    and would pass the banner check alone. Hand-kept twin:
    ``nextsync5._qlnr_exe_foreign_banner``."""
    own = qlnextremote_exe_banner(name)
    data = blob or b""
    for banner in QLNR_EXE_BANNERS.values():
        if banner != own and banner.encode() in data:
            return banner
    return ""


def qlnextremote_flavors_due(version):
    """The QL jobs a QLNextRemote package of *version* must hold to be
    complete, in :data:`QLNR_FLAVORS` order: every flavor whose
    :data:`QLNR_FLAVOR_SINCE` release is at or below it. *version* is the bare
    ``"1.7.0"`` a package folder's name carries
    (:func:`qlnextremote_name_version`); one that does not parse is due EVERY
    job. The ZXNR rule (:func:`zxnextremote_flavors_due`), twinned. Hand-kept
    twin: ``nextsync5._qlnr_flavors_due``."""
    try:
        parsed = tuple(int(p) for p in str(version or "").strip().split("."))
    except ValueError:
        parsed = ()
    if not parsed:
        return tuple(QLNR_FLAVORS)
    return tuple(f for f in QLNR_FLAVORS
                 if parsed >= QLNR_FLAVOR_SINCE.get(f, (0, 0, 0)))


def qlnextremote_name_version(name):
    """The bare version a QLNextRemote package name carries - ``"0.5.0"``
    for ``qlnextremote-0.5.0`` (or that name with a ``.zip``) - or ``""``
    when it carries none. The ZXNR rule, twinned: the prefix is stripped
    repeatedly, what is left must be three dotted integers."""
    stem = os.path.basename(_version_stem(name or ""))
    if not stem.lower().startswith(QLNR_PACKAGE_PREFIX):
        return ""
    while stem.lower().startswith(QLNR_PACKAGE_PREFIX):
        stem = stem[len(QLNR_PACKAGE_PREFIX):]
    stem = stem.strip()
    parts = stem.split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return ""
    return stem


def qlnextremote_sort_key(name):
    """Ordering key for a QLNextRemote package/upload NAME (``reverse=True``
    for newest first): a name with no readable version sorts below every
    name that has one, ties fall to the shorter spelling (see
    :func:`zxnextremote_sort_key`)."""
    version = qlnextremote_name_version(name)
    parts = tuple(int(p) for p in version.split(".")) if version else ()
    stem = _version_stem(name or "")
    return (1 if parts else 0, parts, -len(stem), stem.lower())


def qlnextremote_version_newer(candidate_name, installed_name):
    """True when QLNextRemote package *candidate_name* is a newer VERSION
    than *installed_name*; only the version halves of the keys compare, so
    a different spelling of the same version is never an update."""
    return (qlnextremote_sort_key(candidate_name)[:2]
            > qlnextremote_sort_key(installed_name)[:2])


def qlnextremote_files_dir(base_dir):
    """``<base_dir>/downloads/itchio/jclauzel/qlnextremote/files`` - where
    every fetched or dropped QLNextRemote package is extracted."""
    author, slug = "jclauzel", "qlnextremote"
    return os.path.join(base_dir, DOWNLOADS_CSPECT_DIRNAME, author, slug,
                        "files")


def install_loose_qlnextremote_zips(base_dir):
    """Adopt a ``qlnextremote-X.Y.Z.zip`` the user dropped into the
    downloads root (``<base_dir>/downloads``) or straight into the package
    files folder: move it under ``files/`` and extract it into its own
    version folder, exactly where the itch.io fetch would have put it.
    Returns the list of folders extracted this call (``[]`` when nothing
    was waiting). Errors are swallowed per archive: a broken zip must not
    silence the resolver that calls this on every menu open."""
    done = []
    files_dir = qlnextremote_files_dir(base_dir)
    roots = [os.path.join(base_dir, "downloads"), files_dir]
    for root in roots:
        try:
            names = os.listdir(root)
        except OSError:
            continue
        for name in names:
            if (not name.lower().endswith(".zip")
                    or not qlnextremote_name_version(name)):
                continue
            src = os.path.join(root, name)
            if not os.path.isfile(src):
                continue
            dst = os.path.join(files_dir, name)
            target = os.path.join(files_dir, _version_stem(name))
            try:
                if os.path.isdir(target):
                    # Already extracted once: a leftover in the downloads
                    # root is simply tidied under files/ beside its folder.
                    if os.path.abspath(src) != os.path.abspath(dst):
                        os.makedirs(files_dir, exist_ok=True)
                        shutil.move(src, dst)
                    continue
                os.makedirs(files_dir, exist_ok=True)
                if os.path.abspath(src) != os.path.abspath(dst):
                    shutil.move(src, dst)
                with zipfile.ZipFile(dst) as zf:
                    zf.extractall(target)
                done.append(target)
            except (OSError, zipfile.BadZipFile, shutil.Error) as exc:
                logging.info(f"QLNextRemote: loose package {src} skipped: {exc}")
    return done


def find_installed_qlnextremote_version(base_dir):
    """``(version_name, folder_path)`` for the newest QLNextRemote package
    extracted under the files folder (see :func:`qlnextremote_files_dir`),
    or ``(None, None)``. Ordered by :func:`qlnextremote_sort_key`."""
    try:
        files_dir = qlnextremote_files_dir(base_dir)
        if not os.path.isdir(files_dir):
            return (None, None)
        best_name, best_path = None, None
        for name in os.listdir(files_dir):
            full = os.path.join(files_dir, name)
            if not os.path.isdir(full):
                continue
            if best_name is None or (qlnextremote_sort_key(name)
                                     > qlnextremote_sort_key(best_name)):
                best_name, best_path = name, full
        return (best_name, best_path)
    except OSError:
        return (None, None)


def qlnextremote_package_binary(folder, flavor):
    """The ``qemulator/<job>`` of QL *flavor* (a :data:`QLNR_FLAVORS` ident:
    ``qlnextremote_exe`` for "qlnextremote", ``qlnexttransfer_exe`` for
    "qlnt", :data:`QLNR_FLAVOR_JOBS`) inside ONE package folder, as
    ``(path, version, reason)``. The version is the folder name's; a folder
    with no readable version is refused (the macro's step-0 check greps the
    version bytes in the blob, and an empty version would weaken it to a
    banner-only check). There is NO default flavor (9.7.50): a caller left
    unchanged must fail loudly, never send qlnextremote_exe to a QL Next
    Transfer machine. Reasons stay English like the ZXNR resolver's."""
    job = QLNR_FLAVOR_JOBS.get(str(flavor or "").strip().lower())
    if not job:
        return None, None, (
            "'{}' is not a QLNextRemote job flavor (known: {})".format(
                flavor, ", ".join(QLNR_FLAVORS)))
    relpath = os.path.join("qemulator", job)
    name = os.path.basename(os.path.normpath(folder)) if folder else ""
    version = qlnextremote_name_version(name)
    if not version:
        return None, None, (
            "the package folder ({}) does not carry a qlnextremote-<version> "
            "name, so its version is unknown".format(name or folder))
    exe = os.path.join(folder, relpath)
    if not os.path.isfile(exe):
        _flv = str(flavor).strip().lower()
        if _flv not in qlnextremote_flavors_due(version):
            # A package from before the job existed (QL Next Transfer
            # ships from 1.7.0): say so rather than "missing".
            return None, None, (
                "the package ({}) predates {} (first shipped in "
                "QLNextRemote {}) - fetch a newer package".format(
                    name, qlnextremote_exe_banner(job),
                    ".".join(str(n) for n in QLNR_FLAVOR_SINCE[_flv])))
        return None, None, (
            "the package ({}) has no {} - the remote update needs the "
            "Q-emuLator form, whose QDOS header travels in the "
            "bytes".format(name, relpath.replace(os.sep, "/")))
    return exe, version, ""


def qlnextremote_blob_has_header(blob):
    """True when *blob* starts with the 30-byte Q-emuLator header of a type-1
    (executable) file: the magic, the length word 15 and type 1. The remote
    update refuses any other form before a byte moves - a put of the bare
    body would land a data file the QL cannot EXEC."""
    return (len(blob) >= QLNR_QDOS_HEADER_LEN
            and blob[:18] == QLNR_QDOS_HEADER_MAGIC
            and blob[19] == 15 and blob[21] == 1)


# The QLNextRemote Listener's wire drive letters -> QDOS devices: a twin of
# the drives[] table in QLNextRemote's src/qlfs.c (9.7.46). Only these are
# reachable over the wire; QPC2's dos1_ and every other device are not.
QLNR_WIRE_DRIVES = {"W": "win1", "X": "win2", "F": "flp1", "G": "flp2",
                    "R": "ram1", "M": "mdv1", "N": "mdv2"}


def qlnr_wire_to_qdos(path):
    """The QDOS name the QLNextRemote Listener opens for a wire *path* - a
    twin of its qlfs_wire_to_qdos (9.7.46): "W:/HOME/qlnextremote_exe" ->
    "win1_HOME_qlnextremote_exe". Separators are "/" or "\\", "." segments
    vanish, segments are joined by "_". None when the answer would depend on
    the QL's current drive (no drive letter), for a letter the Listener does
    not serve, or for a ".." the Listener refuses. Used to tell the user the
    SuperBASIC command that starts a job the update installed."""
    p = (path or "").lstrip(" ")
    if len(p) < 2 or p[1] != ":":
        return None
    root = QLNR_WIRE_DRIVES.get(p[0].upper())
    if root is None:
        return None
    segs = []
    for seg in p[2:].replace("\\", "/").split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            return None
        segs.append(seg)
    return "_".join([root] + segs)


# ── deploypak.txt: extra files an itch.io package ships alongside its build ──
# A ZX Next Remote package (the zxnextremote-X.Y.Z extract folder the remote
# self-update reads its .nex from) may carry a plain-text manifest naming the
# OTHER files the build needs on the Next — its .nxi menu screens, .spr
# sprite banks, a whole folder — one path per line, relative to the folder
# the manifest sits in. The remote update sends every listed item to the
# folder the .nex lives in on the Next (keeping the relative path) BEFORE
# swapping the .nex in, so a build and its data files never go out of step.
DEPLOYPAK_FILENAME = "deploypak.txt"
# A listed folder is walked in full; this caps a runaway manifest (a line
# naming the whole package root would otherwise be legal and unbounded).
DEPLOYPAK_MAX_FILES = 2000


def read_deploypak(folder, skip_names=()):
    """Parse ``<folder>/deploypak.txt`` into a send plan.

    Returns ``(plan, problems)``. ``plan`` is the ordered list of steps the
    remote update macro runs for the extras: ``("mkdir", rel)`` and
    ``("put", local_abs, rel)`` where ``rel`` is a forward-slash path
    relative to the remote folder the .nex lives in (the caller prefixes
    it). A listed FILE yields one put; a listed FOLDER yields its mkdir,
    then — top-down, names sorted — a mkdir per sub-folder and a put per
    file (symlinked folders are not followed). ``problems`` lists what the
    manifest got wrong, one string per line; the caller REFUSES the update
    when it is non-empty (a broken manifest is a broken package, and the
    refusal has to land before a byte moves — the macro's own rule).

    Manifest rules: UTF-8 (a BOM is fine); leading/trailing whitespace is
    stripped; blank lines and lines starting with ``#`` are comments; a
    forward slash and a backslash both separate; a trailing separator is allowed on a folder.
    The package is UNTRUSTED input (it came off itch.io), so a line may
    name nothing outside the manifest's own folder: absolute paths,
    drive-anchored paths (``c:foo``), UNC paths and any ``..`` component
    are problems, and so is an entry that RESOLVES outside the folder (a
    symlink or junction planted in the package). Names in ``skip_names``
    (the .nex the macro swaps itself) and the manifest are silently left
    out at the top level — listing them is not an error, sending them
    twice would be. A missing entry is a problem. Every name compare is
    case-insensitive and an entry is matched to the package's files
    letter-case-blind, component by component, then sent under its ON-DISK
    spelling: the Next's FAT is case-insensitive and so is the Windows disk
    a package is usually authored on, but a Linux or macOS checkout is not,
    and a manifest must mean the same thing on every PC (two package names
    differing only by case are a problem — the Next could not tell them
    apart either). No manifest at all is ``([], [])``."""
    manifest = os.path.join(folder, DEPLOYPAK_FILENAME)
    if not os.path.isfile(manifest):
        return [], []
    try:
        with open(manifest, "rb") as fh:
            raw = fh.read()
    except OSError as ex:
        return [], [f"{DEPLOYPAK_FILENAME} could not be read: {ex}"]
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return [], [f"{DEPLOYPAK_FILENAME} is not UTF-8 text"]
    root = os.path.realpath(folder)
    skip = {str(s).lower() for s in skip_names if s}
    skip.add(DEPLOYPAK_FILENAME.lower())

    def _inside(path):
        real = os.path.normcase(os.path.realpath(path))
        top = os.path.normcase(root)
        return real == top or real.startswith(top + os.sep)

    def _resolve(parts):
        # Match the components against the package letter-case-blind: the
        # exact name when it exists, else the ONE name that matches
        # case-insensitively. Returns (on_disk_parts, None), (None, None)
        # for a missing level, (None, "ambiguous") for two names that
        # differ only by case.
        cur = root
        found = []
        for p in parts:
            try:
                names = os.listdir(cur)
            except OSError:
                return None, None
            if p in names:
                hit = p
            else:
                cands = [n for n in names if n.lower() == p.lower()]
                if len(cands) != 1:
                    return None, ("ambiguous" if cands else None)
                hit = cands[0]
            found.append(hit)
            cur = os.path.join(cur, hit)
        return found, None

    plan, problems = [], []
    dirs_done, files_done = set(), set()
    n_files = 0
    for lineno, line in enumerate(text.splitlines(), 1):
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        where = f"{DEPLOYPAK_FILENAME} line {lineno} ({entry})"
        if "\x00" in entry:
            problems.append(f"{where}: contains a NUL byte")
            continue
        unix = entry.replace("\\", "/")
        if unix.startswith("/") or ":" in unix or os.path.isabs(entry):
            problems.append(f"{where}: must be relative to the package "
                            "folder, not absolute")
            continue
        parts = [p for p in unix.split("/") if p not in ("", ".")]
        if any(p == ".." for p in parts):
            problems.append(f"{where}: may not reach outside the package "
                            "folder ('..')")
            continue
        if any(p != p.rstrip(". ") for p in parts):
            # Illegal on FAT and on Windows anyway — and on Windows a
            # trailing dot is an ALIAS ("build.nex." opens build.nex), which
            # would slip the swapped .nex past the skip below.
            problems.append(f"{where}: a name may not end in a dot or a "
                            "space")
            continue
        parts, ambiguity = _resolve(parts)
        if parts is None:
            problems.append(f"{where}: " + (
                "matches more than one name in the package (they differ "
                "only by letter case)" if ambiguity else
                "not found in the package"))
            continue
        rel = "/".join(parts)
        local = os.path.join(root, *parts) if parts else root
        if not _inside(local):
            problems.append(f"{where}: resolves outside the package folder")
            continue
        if os.path.isdir(local):
            def _unlistable(err, _w=where):
                # A folder the walk cannot read is a problem, not a
                # silently empty one.
                problems.append(f"{_w}: {getattr(err, 'filename', '')} "
                                f"could not be listed ({err})")
            for droot, dnames, fnames in os.walk(local, followlinks=False,
                                                 onerror=_unlistable):
                dnames.sort()
                fnames.sort()
                if not _inside(droot):
                    dnames[:] = []
                    continue
                drel = os.path.relpath(droot, root).replace(os.sep, "/")
                drel = "" if drel == "." else drel
                if drel and drel.lower() not in dirs_done:
                    dirs_done.add(drel.lower())
                    plan.append(("mkdir", drel))
                for name in fnames:
                    frel = (drel + "/" + name) if drel else name
                    if ((not drel and name.lower() in skip)
                            or frel.lower() in files_done):
                        continue
                    fpath = os.path.join(droot, name)
                    if not _inside(fpath):
                        continue
                    files_done.add(frel.lower())
                    plan.append(("put", fpath, frel))
                    n_files += 1
        elif os.path.isfile(local):
            if len(parts) == 1 and rel.lower() in skip:
                continue
            if rel.lower() in files_done:
                continue
            files_done.add(rel.lower())
            plan.append(("put", local, rel))
            n_files += 1
        else:
            problems.append(f"{where}: not found in the package")
    if n_files > DEPLOYPAK_MAX_FILES:
        problems.append(f"{DEPLOYPAK_FILENAME} lists {n_files} files - "
                        f"more than the {DEPLOYPAK_MAX_FILES} an update "
                        "sends")
    return plan, problems


def deploypak_counts(plan):
    """``(files, folders)`` a read_deploypak plan sends — for confirm
    dialogs and log lines."""
    files = sum(1 for step in plan if step[0] == "put")
    folders = sum(1 for step in plan if step[0] == "mkdir")
    return files, folders


def zxnextremote_package_plan(folder):
    """What ONE ZX Next Remote package folder sends to a Next as a PLAIN copy
    (9.7.11).

    Returns ``(plan, problems)`` in :func:`read_deploypak`'s own step shape —
    ``("mkdir", rel)`` / ``("put", local_abs, rel)``, *rel* relative to the
    folder the package is installed into — so the itch.io tab's send puts
    exactly the files the package says it needs, with no PC-side directory
    level recreated on the card. The caller REFUSES on any problem, before a
    byte moves (the remote update's rule for a broken manifest).

    Order: every ``.nex`` build the package holds first, in
    :data:`ZXNR_NEX_FLAVORS` order (a card whose flavors disagree on version
    is a support call), then deploypak.txt's items. A package
    predating the manifest (0.9.x) falls back to its ROOT files,
    non-recursively: it carries a manual and a notices file the newer packages
    list explicitly, and dropping them only for the older build would be a
    difference nobody could explain. Never included: ``deploypak.txt`` itself
    (PC-side metadata), a ``.new``/``.bak`` staging leftover, and archives (the
    ``zxnextremote-X.Y.Z.zip`` the extract step leaves BESIDE the folder is not
    in it at all).

    This is NOT the remote self-update's companions plan: that one is built in
    ``RemoteExplorerWidget._update_zxnr_on_session``, leaves out the .nex it
    stages and leads with the OTHER flavors' builds as ``("sibling", …)``
    steps (one per flavor the package holds, 9.7.49). The
    two stay apart ON PURPOSE — converging them would give a manifest-less
    package's UPDATE the fallback set above, a wire behaviour change on the one
    path this feature must not touch."""
    flavors = zxnextremote_package_flavors(folder)
    if not flavors:
        return [], ["{} holds no zxnextremote-<flavor>.nex, so it is not a "
                    "ZX Next Remote package".format(
                        os.path.basename(os.path.normpath(folder or "")))]
    skip = [DEPLOYPAK_FILENAME]
    for f in ZXNR_NEX_FLAVORS:
        n = "zxnextremote-{}.nex".format(f)
        skip += [n, n + ".new", n + ".bak"]
    extras, problems = read_deploypak(folder, skip)
    if problems:
        return [], problems
    if not os.path.isfile(os.path.join(folder, DEPLOYPAK_FILENAME)):
        # No manifest (a 0.9.x package): its root files, non-recursively. The
        # gate is the manifest FILE, not an empty plan — a manifest holding
        # only "." is legal and means "everything but the skip names", which
        # must not be confused with having no manifest at all.
        low = {t.lower() for t in skip}
        try:
            names = sorted(os.listdir(folder))
        except OSError as ex:
            return [], ["{} could not be listed: {}".format(folder, ex)]
        extras = [("put", os.path.join(folder, n), n) for n in names
                  if n.lower() not in low
                  and not n.lower().endswith((".zip", ".7z"))
                  and os.path.isfile(os.path.join(folder, n))]
    builds = [("put", os.path.join(folder, "zxnextremote-{}.nex".format(f)),
               "zxnextremote-{}.nex".format(f)) for f in flavors]
    return builds + extras, []


def find_emulators_in_downloads(base_dir, scan_for_cspect=True, scan_for_hdfmonkey=True):
    """Recursively search ``<base_dir>/downloads/itchio`` for a CSpect.exe and a
    bundled hdfmonkey executable built for the current platform.

    Returns ``(cspect_path, hdfmonkey_path)`` where each element is the full path
    to the matching executable found, or ``None`` if not found / not searched
    for. This is the fallback used when neither tool is present in the
    application directory or on PATH — itch.io CSpect installs land under
    ``downloads/itchio`` in a per-author/game/version sub-folder (and a manually
    downloaded build dropped anywhere under that tree is picked up too).

    When several CSpect builds are installed side by side (e.g. an earlier
    ``CSpect3_1_3_0`` left in place next to a freshly updated ``CSpect3_1_4_0``),
    the *newest* one is returned — chosen by the version encoded in each
    executable's parent folder name (see ``cspect_version_key``) — so the app
    always launches the latest available build.

    The hdfmonkey search now covers Windows, Linux and macOS (Intel + Apple
    Silicon): the itch.io CSpect package ships an hdfmonkey build for each of
    these under ``hdfmonkey/<platform>/`` (see ``hdfmonkey_bundle_subpaths``).
    The walk is potentially slow (many files), so callers run it on a background
    thread.
    """
    search_root = os.path.join(base_dir, DOWNLOADS_CSPECT_DIRNAME)
    if not os.path.isdir(search_root):
        return (None, None)

    want_cspect = bool(scan_for_cspect)
    want_hdfmonkey = bool(scan_for_hdfmonkey)

    cspect_target = (CSPECT_EXECUTABLE_NAME + ".exe").lower()
    # Platform-specific bundle locations for hdfmonkey, in priority order. We
    # match the full sub-path (e.g. .../hdfmonkey/linux-musl/hdfmonkey) rather
    # than the bare file name: on Linux/macOS the bundle ships several same-named
    # "hdfmonkey" binaries (one per platform) and only the one under the matching
    # platform folder can actually run here.
    hdf_candidates = hdfmonkey_bundle_subpaths() if want_hdfmonkey else []
    want_hdfmonkey = want_hdfmonkey and bool(hdf_candidates)
    # (path-suffix, priority rank) pairs; a leading separator anchors the match
    # to whole path components.
    hdf_suffixes = [(os.sep + sp.lower(), rank)
                    for rank, (sp, _exe) in enumerate(hdf_candidates)]

    cspect_path = None
    cspect_best_name = None  # parent-folder name of the best CSpect match so far
    hdfmonkey_path = None
    hdf_best_rank = None  # priority rank of the best hdfmonkey match so far
    for dirpath, _dirnames, filenames in os.walk(search_root):
        for filename in filenames:
            low = filename.lower()
            if want_cspect and low == cspect_target:
                # Keep the newest build when multiple versions coexist: compare
                # the version encoded in each exe's parent folder name so a
                # freshly-updated CSpect3_1_4_0 wins over a lingering
                # CSpect3_1_3_0, regardless of os.walk() visit order.
                folder = os.path.basename(dirpath)
                if cspect_best_name is None or \
                   (build_version_key(folder)
                        > build_version_key(cspect_best_name)):
                    cspect_path = os.path.join(dirpath, filename)
                    cspect_best_name = folder
                continue
            # Keep looking for hdfmonkey until the top-priority (rank 0) build is
            # found, so a native build wins over a lower-priority fallback.
            if want_hdfmonkey and (hdf_best_rank is None or hdf_best_rank > 0):
                full = os.path.join(dirpath, filename)
                full_low = full.lower()
                for suffix, rank in hdf_suffixes:
                    if full_low.endswith(suffix) and \
                       (hdf_best_rank is None or rank < hdf_best_rank):
                        hdfmonkey_path = full
                        hdf_best_rank = rank
                        break
        # When scanning for CSpect we can't stop at the first hit — a newer build
        # may sit in a later-visited folder — so only the hdfmonkey search can
        # short-circuit the walk (and only when CSpect isn't wanted).
        cspect_done = not want_cspect
        hdf_done = (not want_hdfmonkey) or hdf_best_rank == 0
        if cspect_done and hdf_done:
            break  # everything we were asked to find has been located

    # Tie hdfmonkey to the *newest* CSpect we selected. Each itch.io CSpect build
    # ships its own hdfmonkey under <build>/hdfmonkey/<platform>/, so the generic
    # walk above can hand back an older lingering build's copy. When we have a
    # winning CSpect, prefer the hdfmonkey bundled with it so updating CSpect also
    # switches to that build's hdfmonkey. Fall back to the walk result only when
    # the newest build ships none.
    if want_hdfmonkey and cspect_path:
        near = find_hdfmonkey_near_cspect(cspect_path)
        if near:
            hdfmonkey_path = near
    return (cspect_path, hdfmonkey_path)


def find_hdfmonkey_near_cspect(cspect_path):
    """Locate an hdfmonkey executable shipped alongside a manually installed
    CSpect, for the current platform.

    CSpect distributions bundle hdfmonkey under
    ``hdfmonkey/<platform>/hdfmonkey[.exe]`` next to the CSpect executable (and a
    copy is sometimes placed directly beside it). So when CSpect was found on
    PATH or in the application directory but hdfmonkey is otherwise missing, this
    picks up that bundled copy without needing the itch.io downloads scan. The
    platform-specific sub-folders (windows-64 / linux-musl / macos-intel /
    macos-mn) come from ``hdfmonkey_bundle_subpaths``.

    Returns the full path to the executable, or ``None`` when ``cspect_path`` is
    falsy or when no copy is found for this platform.
    """
    if not cspect_path:
        return None
    cspect_dir = os.path.dirname(os.path.abspath(cspect_path))
    # Platform-specific bundle locations first (in priority order)...
    candidates = [os.path.join(cspect_dir, subpath)
                  for subpath, _exe in hdfmonkey_bundle_subpaths()]
    # ...then the binary dropped directly beside CSpect (some manual installs).
    exe = HDFMONKEY_EXECUTABLE + (".exe" if platform.system() == "Windows" else "")
    candidates.append(os.path.join(cspect_dir, exe))
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def flatpak_stray_download_root():
    """Extra base directory to scan for hand-dropped hdfmonkey copies when the
    app runs inside a Flatpak sandbox: ``~/.var/app/<app-id>``.

    The real data root there is ``~/.var/app/<app-id>/data/zx-next-unite``
    (the XDG data dir), but every Flatpak how-to presents ``~/.var/app/<id>``
    itself as "the app's folder", so manual copies routinely land in
    ``~/.var/app/<id>/downloads/`` — one level too shallow to ever be found.
    Scanning that stray location too turns the mistake into a working install.
    Returns ``None`` when not sandboxed.
    """
    app_id = os.environ.get("FLATPAK_ID")
    if not app_id:
        return None
    return os.path.join(os.path.expanduser("~"), ".var", "app", app_id)


def _hdfmonkey_scan_bases(base_dir):
    """The candidate base directories for the downloads-folder scans: the
    caller's data root plus, inside a Flatpak, the stray ``~/.var/app/<id>``
    location (see :func:`flatpak_stray_download_root`)."""
    bases = [base_dir] if base_dir else []
    stray = flatpak_stray_download_root()
    if stray and stray not in bases:
        bases.append(stray)
    return bases


def _hdfmonkey_adopt_binary(path):
    """Return ``path`` after making sure it is runnable: zip extractors (and
    manual copies) routinely lose the executable bit the POSIX platforms need."""
    if platform.system() != "Windows" and not os.access(path, os.X_OK):
        try:
            os.chmod(path, os.stat(path).st_mode
                     | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except OSError:
            logging.exception(f"hdfmonkey: could not set the exec bit on {path}")
    return path


def find_hdfmonkey_in_downloads(base_dir):
    """Locate an hdfmonkey executable installed by the standalone auto-download
    (HDF_MONKEY_JJJS_URL) under ``<base_dir>/downloads/hdfmonkey/<platform>/``.

    This is the persistence hook for the "install hdfmonkey only" button: the
    extracted binary lands in a per-platform sub-folder there (see
    ``extract_hdfmonkey_from_jjjs_zip``), so a later launch re-discovers it the
    same cheap way ``find_hdfmonkey_near_cspect`` picks up a CSpect-bundled copy.

    Hand-extracted copies are accepted too: the per-platform folder may sit at
    any depth below ``downloads/hdfmonkey`` (unzipping the jjjs archive adds
    nesting levels), and a bare binary dropped straight into
    ``downloads/hdfmonkey/`` counts as well. The bare file name is shared
    across the Linux and macOS builds, so only the current platform's folder
    name is trusted at depth — never a loose file under some other platform's
    folder. Inside a Flatpak the stray ``~/.var/app/<id>/downloads`` location
    is scanned in addition to the real data root.

    Returns the full path to the first matching build for this platform, or
    ``None`` when none is present.
    """
    plat_pairs = hdfmonkey_platform_dirs()
    for scan_base in _hdfmonkey_scan_bases(base_dir):
        root = os.path.join(scan_base, DOWNLOADS_HDFMONKEY_DIRNAME)
        # The canonical layout the auto-download produces.
        for plat_dir, exe in plat_pairs:
            candidate = os.path.join(root, plat_dir, exe)
            if os.path.isfile(candidate):
                return _hdfmonkey_adopt_binary(candidate)
        if not os.path.isdir(root):
            continue
        # A bare binary dropped straight into downloads/hdfmonkey/.
        for _plat_dir, exe in plat_pairs:
            candidate = os.path.join(root, exe)
            if os.path.isfile(candidate):
                return _hdfmonkey_adopt_binary(candidate)
        # This platform's folder at any depth (hand-extracted archive).
        for plat_dir, exe in plat_pairs:
            for walk_root, dirs, _files in os.walk(root):
                dirs.sort()
                if os.path.basename(walk_root) == plat_dir:
                    candidate = os.path.join(walk_root, exe)
                    if os.path.isfile(candidate):
                        return _hdfmonkey_adopt_binary(candidate)
    return None


def _looks_like_hdfmonkey_jjjs_zip(outer_zip):
    """Return True when an already-opened ``zipfile.ZipFile`` has the shape of the
    jjjs hdfmonkey archive: an outer zip carrying a nested ``.zip`` member, plus
    either the ``password.txt`` that unlocks it or an entry name hinting at
    hdfmonkey / jjjs. Keeps the manual-drop scan from mistaking an unrelated zip
    in the downloads folder (an itch.io payload, say) for the hdfmonkey build."""
    try:
        names = [n.lower() for n in outer_zip.namelist()]
    except Exception:
        return False
    if not any(n.endswith(".zip") for n in names):
        return False
    if any(os.path.basename(n) == "password.txt" for n in names):
        return True
    return any(("hdfm" in n or "jjjs" in n) for n in names)


def find_hdfmonkey_jjjs_zip_in_downloads(base_dir):
    """Locate a jjjs hdfmonkey archive the user manually downloaded and dropped
    into the ``downloads`` folder.

    When the in-app auto-download from ``HDF_MONKEY_JJJS_URL`` is blocked (e.g.
    specnext.com serves a login or anti-robot page instead of the attachment),
    the app invites the user to fetch the zip in a browser and drop it into
    ``<base_dir>/downloads/``. This scans that folder (and the per-platform
    ``downloads/hdfmonkey`` sub-folder) for a zip whose shape matches the jjjs
    archive — see :func:`_looks_like_hdfmonkey_jjjs_zip` — so
    :func:`extract_hdfmonkey_from_jjjs_zip` can then unpack it.

    Returns the full path to the first matching archive, or ``None`` when none is
    found.
    """
    search_dirs = []
    for scan_base in _hdfmonkey_scan_bases(base_dir):
        search_dirs.append(os.path.join(scan_base, DOWNLOADS_ROOT_DIRNAME))
        search_dirs.append(os.path.join(scan_base, DOWNLOADS_HDFMONKEY_DIRNAME))
    seen = set()
    for d in search_dirs:
        if not os.path.isdir(d):
            continue
        try:
            entries = sorted(os.listdir(d))
        except OSError:
            continue
        for name in entries:
            if not name.lower().endswith(".zip"):
                continue
            path = os.path.join(d, name)
            if not os.path.isfile(path):
                continue
            real = os.path.realpath(path)
            if real in seen:
                continue
            seen.add(real)
            try:
                if not zipfile.is_zipfile(path):
                    continue
                with zipfile.ZipFile(path) as outer:
                    if _looks_like_hdfmonkey_jjjs_zip(outer):
                        return path
            except (OSError, zipfile.BadZipFile):
                continue
    return None


def find_mame_in_downloads(base_dir):
    """Locate a MAME executable installed by the in-app auto-install under
    ``<base_dir>/downloads/mame/``.

    This is the persistence hook for the "Install MAME" button: the
    self-extractor drops ``mame.exe`` at the top of that folder (see the UI's
    install_mame flow), so a later launch re-discovers it cheaply — the same way
    :func:`find_hdfmonkey_in_downloads` re-adopts a standalone hdfmonkey build.

    The direct ``downloads/mame/mame.exe`` hit is checked first; a bounded walk
    is the fallback in case a future layout nests it in a sub-folder. Returns the
    full path to the executable, or ``None`` when none is present.
    """
    if not base_dir:
        return None
    root = os.path.join(base_dir, DOWNLOADS_MAME_DIRNAME)
    if not os.path.isdir(root):
        return None
    exe = MAME_EXECUTABLE_NAME + ".exe" if platform.system() == "Windows" else MAME_EXECUTABLE_NAME
    direct = os.path.join(root, exe)
    if os.path.isfile(direct):
        return direct
    for dirpath, _dirnames, filenames in os.walk(root):
        if exe in filenames:
            return os.path.join(dirpath, exe)
    return None


def resolve_mame_executable(base_dir):
    """Return the MAME executable path the app should launch, applying the
    platform's search precedence, or ``None`` when MAME is not installed.

    On Windows the PATH copy is preferred (a user who installed MAME system-wide
    expects that build), falling back to an app-managed install under
    ``downloads/mame`` (only Windows has an in-app installer). On Linux/macOS the
    precedence is *reversed*: a build under ``downloads/mame`` wins over whatever
    ``mame`` is on PATH, because the distro/PATH copy is frequently an older MAME
    that predates the ZX Spectrum Next (tbblue) driver — so a user who drops a
    newer build into ``downloads/mame`` gets it launched in preference. Combines
    the two independent lookups the startup detection used to run inline, with the
    Linux/macOS ordering flipped."""
    on_path = find_mame_executable()
    in_downloads = find_mame_in_downloads(base_dir) if base_dir else None
    if platform.system() == "Windows":
        return on_path or in_downloads
    return in_downloads or on_path


# ── Additional search paths for the emulators and hdfmonkey (9.7.73) ───────
# CSpect, MAME and hdfmonkey were looked for in the app's own folders, under
# downloads/ and on the system PATH. Some users cannot add to PATH (no
# rights) or will not: Settings (Advanced) holds a list of folders that are
# searched as well - BEFORE the system PATH, in the list's own order, since
# a folder somebody named on purpose outranks whatever happens to be on PATH.
#
# Each folder is checked itself and one level down (its direct sub-folders):
# a tools folder holding "CSpect3_3_1_0/", "mame/" and "hdfmonkey/" side by
# side is the layout people actually have. Never deeper - this runs on the
# UI thread at startup, and a folder such as a drive root must stay cheap.
#
# The list lives in module state because the first lookups run long before
# hdfg.cfg is loaded (the widgets are built from what they find): startup
# reads the one key directly (read_search_paths_from_cfg), Settings rewrites
# it. A folder that has gone away is skipped, never an error, and reported
# through invalid_search_paths().
MAX_EMULATOR_SEARCH_PATHS = 20
#: How many sub-folders of one search path are looked into.
SEARCH_PATH_SUBFOLDER_LIMIT = 200
_EXTRA_SEARCH_PATHS = []


def _search_path_key(path):
    """What two spellings of one folder share: used to refuse a duplicate."""
    try:
        return os.path.normcase(os.path.abspath(str(path))).rstrip("\\/")
    except (OSError, ValueError):
        return str(path)


def parse_search_paths(raw):
    """The stored value (folders joined by ``|``) as a list: tidied the way
    the folder histories are (normalize_history_folder - forward slashes, no
    trailing slash, a path the cfg cannot hold dropped), duplicates removed,
    at most MAX_EMULATOR_SEARCH_PATHS. Accepts a list too."""
    parts = raw if isinstance(raw, (list, tuple)) else str(raw or "").split("|")
    out, seen = [], set()
    for part in parts:
        p = normalize_history_folder(part)
        if not p:
            continue
        k = _search_path_key(p)
        if k in seen:
            continue
        seen.add(k)
        out.append(p)
        if len(out) >= MAX_EMULATOR_SEARCH_PATHS:
            break
    return out


def format_search_paths(paths):
    """The list as hdfg.cfg stores it."""
    return "|".join(parse_search_paths(list(paths or [])))


def set_extra_search_paths(paths):
    """Replace the live list (Settings, the cfg restore, startup)."""
    _EXTRA_SEARCH_PATHS[:] = parse_search_paths(list(paths or []))
    return list(_EXTRA_SEARCH_PATHS)


def extra_search_paths():
    """The live list, in priority order (a copy)."""
    return list(_EXTRA_SEARCH_PATHS)


def read_search_paths_from_cfg(cfg_path=None):
    """The saved list, read straight from hdfg.cfg - for the first lookups,
    which run before the configuration is loaded. [] on any trouble."""
    cfg_path = cfg_path or ZX_NEXT_UNITE_CONFIG_FILE_NAME
    try:
        if not os.path.isfile(cfg_path):
            return []
        with open(cfg_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if "=" not in line:
                    continue
                k, v = line.strip().split("=", 1)
                if k.strip() == SETTING_EMULATOR_SEARCH_PATHS:
                    return parse_search_paths(v.strip())
    except Exception:
        logging.exception("could not read the search paths from %s", cfg_path)
    return []


def invalid_search_paths(paths=None):
    """The listed folders that are not there (any more): removed, renamed,
    on a drive that is not plugged in, or out of a sandbox's sight."""
    paths = extra_search_paths() if paths is None else list(paths)
    bad = []
    for p in paths:
        try:
            if not os.path.isdir(p):
                bad.append(p)
        except (OSError, ValueError):
            bad.append(p)
    return bad


def _search_path_hit(folder, names):
    """*folder*/<one of names> when it is a file this platform can run."""
    try:
        listed = os.listdir(folder)
    except (OSError, ValueError):
        return None
    lowered = {n.lower(): n for n in listed}
    for name in names:
        real = lowered.get(name.lower())
        if real is None:
            continue
        full = os.path.join(folder, real)
        try:
            if not os.path.isfile(full):
                continue
            # A native binary must be executable; an .exe (CSpect runs under
            # mono off Windows) needs no bit.
            if (platform.system() != "Windows"
                    and not real.lower().endswith(".exe")
                    and not os.access(full, os.X_OK)):
                continue
        except (OSError, ValueError):
            continue
        return os.path.normpath(full)
    return None


def find_in_search_paths(names, paths=None, rank=None, skip_dirs=()):
    """The first of *names* found under the additional search paths, or None.

    The folders are tried in order; each one itself first, then its direct
    sub-folders (name order, the first SEARCH_PATH_SUBFOLDER_LIMIT). With
    *rank* (a key over the sub-folder's name) the best-ranked sub-folder of
    a search path wins instead of the first - the newest of several CSpect
    builds. *skip_dirs*: sub-folder names never looked into (lower-case).
    Never raises: a folder that is gone or unreadable is skipped."""
    paths = extra_search_paths() if paths is None else list(paths)
    names = tuple(names)
    skip = {str(d).lower() for d in skip_dirs}
    for root in paths:
        try:
            if not os.path.isdir(root):
                continue
            hit = _search_path_hit(root, names)
            if hit:
                return hit
            subs = sorted(d for d in os.listdir(root)
                          if d.lower() not in skip)[:SEARCH_PATH_SUBFOLDER_LIMIT]
        except (OSError, ValueError):
            continue
        hits = []
        for sub in subs:
            folder = os.path.join(root, sub)
            try:
                if not os.path.isdir(folder):
                    continue
            except (OSError, ValueError):
                continue
            hit = _search_path_hit(folder, names)
            if hit:
                if rank is None:
                    return hit
                hits.append((sub, hit))
        if hits:
            try:
                return max(hits, key=lambda h: rank(h[0]))[1]
            except Exception:
                return hits[0][1]
    return None


def search_path_of(path, paths=None):
    """The additional search path *path* was found under ("" when none):
    the file's own folder or that folder's parent is a listed one."""
    if not path:
        return ""
    paths = extra_search_paths() if paths is None else list(paths)
    try:
        folder = os.path.dirname(os.path.abspath(str(path)))
    except (OSError, ValueError):
        return ""
    cands = {_search_path_key(folder), _search_path_key(os.path.dirname(folder))}
    for p in paths:
        if _search_path_key(p) in cands:
            return p
    return ""


def find_hdfmonkey_in_search_paths(paths=None):
    """An hdfmonkey for THIS platform under the additional search paths.

    The Linux and macOS builds share one file name, and the archives lay
    them out in per-platform folders (hdfmonkey_platform_dirs): a sub-folder
    named for another platform is never looked into."""
    mine = [d for d, _exe in hdfmonkey_platform_dirs()]
    others = [d for d in ("windows-64", "linux-musl", "macos-intel", "macos-mn")
              if d not in mine]
    exe = (HDFMONKEY_EXECUTABLE + ".exe" if platform.system() == "Windows"
           else HDFMONKEY_EXECUTABLE)
    return find_in_search_paths((exe,), paths, skip_dirs=others)


def extract_hdfmonkey_from_jjjs_zip(outer_zip_path, dest_root,
                                    password=HDF_MONKEY_JJJS_ZIP_PASSWORD):
    """Extract the hdfmonkey build for the *current* platform out of a downloaded
    jjjs-packaged archive and return the full path to the installed executable.

    The archive downloaded from ``HDF_MONKEY_JJJS_URL`` is a zip-inside-a-zip:

        hdfmonkey-…-jjjs.zip            (outer, unencrypted)
          ├── hdfm-…-jjjs.zip           (inner, ZipCrypto-encrypted)
          │     ├── windows-64/hdfmonkey.exe
          │     ├── linux-musl/hdfmonkey
          │     ├── macos-intel/hdfmonkey
          │     └── macos-mn/hdfmonkey
          └── password.txt              ("jjjs")

    Only the single binary matching this platform is written, to
    ``<dest_root>/<platform>/hdfmonkey[.exe]``. The password bundled in
    ``password.txt`` is preferred over *password* so a future re-pack that
    changes it keeps working; ZipCrypto (not AES) means Python's stdlib
    ``zipfile`` can decrypt it with no extra dependency. On Linux/macOS the
    freshly written binary is made executable.

    Raises ``RuntimeError`` when the platform is unsupported or the expected
    build is absent; propagates ``zipfile``/OS errors for the caller to report.
    """
    plat_dirs = hdfmonkey_platform_dirs()
    if not plat_dirs:
        raise RuntimeError(
            f"No hdfmonkey build is available for this platform "
            f"({platform.system()}).")

    with zipfile.ZipFile(outer_zip_path) as outer:
        outer_names = outer.namelist()
        # Prefer the password shipped alongside the inner zip; fall back to the
        # documented default if it is missing or empty.
        pwd = password
        if "password.txt" in outer_names:
            try:
                shipped = outer.read("password.txt").decode("utf-8", "replace").strip()
                if shipped:
                    pwd = shipped.encode("utf-8")
            except Exception:
                pass  # keep the default password
        # The inner archive is the (only) nested .zip entry.
        inner_name = next(
            (n for n in outer_names if n.lower().endswith(".zip")), None)
        if inner_name is None:
            raise RuntimeError(
                "Downloaded hdfmonkey archive does not contain the expected "
                "inner zip.")
        try:
            inner_bytes = outer.read(inner_name, pwd=pwd)
        except RuntimeError:
            # A future re-pack might drop the encryption; retry without a
            # password rather than failing outright.
            inner_bytes = outer.read(inner_name)

    with zipfile.ZipFile(io.BytesIO(inner_bytes)) as inner:
        inner_names = set(inner.namelist())
        for plat_dir, exe in plat_dirs:
            # Zip entries always use forward slashes regardless of host OS.
            member = f"{plat_dir}/{exe}"
            if member not in inner_names:
                continue
            target_dir = os.path.join(dest_root, plat_dir)
            os.makedirs(target_dir, exist_ok=True)
            dest = os.path.join(target_dir, exe)
            with inner.open(member) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
            # Linux/macOS builds ship without the executable bit; add it so the
            # binary launches straight away (it lives in the user's own
            # downloads dir, so no elevation is needed).
            ensure_hdfmonkey_executable(dest)
            return dest

    raise RuntimeError(
        f"Downloaded hdfmonkey archive has no build for this platform "
        f"({platform.system()} {platform.machine()}).")


def _openal_in_add_remove_programs():
    """True when an OpenAL entry exists in the Windows Add/Remove Programs
    (Uninstall) registry keys — READ-ONLY registry access, which needs no
    elevation for a standard user (only writing does). Covers an OpenAL
    runtime registered by another game/installer even if its DLL was placed
    somewhere unexpected. Split out so tests can stub it."""
    try:
        import winreg
    except ImportError:
        return False                    # non-Windows Python
    uninstall = r"Microsoft\Windows\CurrentVersion\Uninstall"
    roots = (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE" + "\\" + uninstall),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node" + "\\" + uninstall),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE" + "\\" + uninstall),
    )
    for root, path in roots:
        try:
            key = winreg.OpenKey(root, path)
        except OSError:
            continue
        with key:
            try:
                count = winreg.QueryInfoKey(key)[0]
            except OSError:
                continue
            for i in range(count):
                try:
                    with winreg.OpenKey(key, winreg.EnumKey(key, i)) as entry:
                        name = winreg.QueryValueEx(entry, "DisplayName")[0]
                except OSError:
                    continue
                if "openal" in str(name).lower():
                    return True
    return False


def is_openal_installed(windir=None):
    """True when the OpenAL 1.1 runtime CSpect needs for sound is present.

    This is a Windows-only question: on Linux/macOS OpenAL comes from the
    system, so every other platform returns True (nothing to install). The
    checks are deliberately privilege-free — no elevation, no process
    launches:

      1. the router DLL the official oalinst.exe drops into the Windows
         system folders (System32 for 64-bit, SysWOW64 for 32-bit; both are
         checked, which also rides out WOW64 filesystem redirection);
      2. a read-only scan of the Add/Remove Programs Uninstall keys for an
         "OpenAL" DisplayName (see _openal_in_add_remove_programs).

    ``windir`` overrides the Windows directory (tests)."""
    if platform.system() != "Windows":
        return True
    windir = (windir or os.environ.get("SystemRoot")
              or os.environ.get("windir") or r"C:\Windows")
    for sub in ("System32", "SysWOW64"):
        try:
            if os.path.isfile(os.path.join(windir, sub, "OpenAL32.dll")):
                return True
        except OSError:
            pass
    try:
        return _openal_in_add_remove_programs()
    except Exception:
        logging.exception("OpenAL Add/Remove Programs scan failed")
        return False


def extract_oalinst_from_zip(zip_path, dest_root):
    """Extract the official OpenAL installer (oalinst.exe) out of a downloaded
    ``OPENAL_DOWNLOAD_URL`` archive and return the full path to it.

    The archive carries a single oalinst.exe (historically at the zip root,
    but a sub-folder is tolerated); it is written flat into *dest_root*.
    Raises ``RuntimeError`` when the archive holds no oalinst.exe; propagates
    ``zipfile``/OS errors for the caller to report."""
    with zipfile.ZipFile(zip_path) as zf:
        member = None
        for name in zf.namelist():
            norm = name.replace("\\", "/").lower()
            if norm.endswith("/"):
                continue                # directory entry
            if norm.rsplit("/", 1)[-1] == OPENAL_INSTALLER_EXE_FILENAME:
                member = name
                break
        if member is None:
            raise RuntimeError(
                "Downloaded OpenAL archive does not contain oalinst.exe.")
        os.makedirs(dest_root, exist_ok=True)
        dest = os.path.join(dest_root, OPENAL_INSTALLER_EXE_FILENAME)
        with zf.open(member) as src, open(dest, "wb") as out:
            shutil.copyfileobj(src, out)
    return dest


FILTER_LABEL_TEXT = "Filter: "
FILTER_TEXT_WIDTH = 320
_zxart_current_language: str = DEFAULT_ZXART_LANGUAGE


def _zxart_lang() -> str:
    """Return the currently-selected zxART API language code."""
    lang = (_zxart_current_language or DEFAULT_ZXART_LANGUAGE).strip().lower()
    if lang not in ("eng", "pol", "spa"):
        lang = DEFAULT_ZXART_LANGUAGE
    return lang


def _zxart_set_language(code: str) -> None:
    """Update the global zxART API language."""
    global _zxart_current_language
    code = (code or DEFAULT_ZXART_LANGUAGE).strip().lower()
    if code not in ("eng", "pol", "spa"):
        code = DEFAULT_ZXART_LANGUAGE
    _zxart_current_language = code


# Export every public/private module-level name (including the
# underscore-prefixed helpers and caches) so `from <module> import *`
# in the main file picks them all up.
def is_filetype_a_directory(file_type: str):
    """True for the type column hdfmonkey's ls prints for directories."""
    ft = file_type.strip()
    return ft == "[DIR]" or ft == "b'[DIR]" or ft == 'b"[DIR]'


def send2trash_available():
    """True when the optional Send2Trash package is importable. Gates the
    "send deleted files to the Recycle Bin" Settings toggle the same way
    flask_available() gates the HTTP bridge — checked without importing."""
    import importlib.util
    try:
        return importlib.util.find_spec("send2trash") is not None
    except Exception:
        return False


def sha256_of_file(path, chunk_size=1024 * 1024):
    """Hex SHA-256 of *path*, streamed in chunks (downloads can be ~100 MB)."""
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def sync5_blob_has_banner(blob: bytes, version: str) -> bool:
    """True when *blob* (the raw bytes of a .sync5 dotN build) embeds the
    ``NextSync <version>`` startup banner. The banner is compiled verbatim
    into the dot (nextsync/sync/z88dk/nextsync.c), so its presence is the
    cheap wrong-or-stale-build check every sync5 consumer shares: the remote
    self-update macro refuses a blob without it before a byte moves
    (zxnu_workers, the "update_dot" macro), the update-binary resolver in
    zxnu_emulator_ops vets both the checked-in syncdev and a downloaded
    'sync5' release asset with it, and the release workflow gates on the
    same bytes so a ZX_NEXT_UNITE_DOTN_VERSION bump without a rebuilt dot
    cannot ship."""
    return (b"NextSync " + version.encode()) in blob


def sync5_blob_version(blob) -> str:
    """The version a .sync5 dotN build embeds in its startup banner
    (``NextSync <x.y.z> …``), or ``""`` when the bytes carry none — a
    pre-banner dot, or not a dot at all. The companion of
    :func:`sync5_blob_has_banner` for the callers that need the NUMBER
    rather than a yes/no: the disk-image auto-deploy (9.7.8) compares it
    with ZX_NEXT_UNITE_DOTN_VERSION to tell an older dot on the card."""
    m = re.search(rb"NextSync (\d+\.\d+\.\d+)", blob or b"")
    return m.group(1).decode("ascii") if m else ""


def sync5_version_key(version) -> tuple:
    """``"5.9.2"`` → ``(5, 9, 2)``; anything unparseable → ``()`` (sorts
    below every real version, which is how an unknown build reads as
    older)."""
    try:
        return tuple(int(p) for p in str(version or "").strip().split("."))
    except ValueError:
        return ()


# Pinned SHA-256 of the jjjs hdfmonkey archive at HDF_MONKEY_JJJS_URL (a static
# forum attachment — see extract_hdfmonkey_from_jjjs_zip). The auto-download
# verifies the fetched zip against this before extracting anything, so a
# corrupted or tampered download is refused instead of run. If jjjs ever
# publishes a new archive, recompute with sha256_of_file and update this pin.
HDF_MONKEY_JJJS_SHA256 = "41266e54ce27ef0be52c9b1fc5cabd377b9f490d632891e681a44814f7c1ddcc"


# ── Drag-and-drop arming (9.7.29) ──────────────────────────────────────
# DRAG IS OFF UNTIL THE APP IS READY, because an accidental drag during
# startup does not merely misfire - it can park the whole application.
#
# QDrag::exec() is a BLOCKING nested event loop that returns only when the
# gesture is dropped or cancelled. If the button-release never reaches it,
# the MAIN THREAD stays in it indefinitely: the OS still reports the
# process as responding (that loop is faithfully pumping messages), no
# dialog appears, and every queued signal behind it stops being delivered,
# so the log simply STOPS with no error.
#
# Field report 2026-09-17. The last line written was the GitHub update
# check, so it read as "the update check hung" - those four checks had in
# fact finished in milliseconds and their results were sitting undelivered
# behind the drag loop. A thread stack settled it: QDrag::exec+0xb7
# directly on user32!GetMessageW, reached from a QTreeView startDrag. Esc
# could not cancel it (the drag loop only sees the key while the app holds
# focus) and the process had to be killed. Startup had taken eight seconds
# that day, and a click that travels while the UI is busy is processed as
# a drag once Qt catches up.
#
# WHY ARMING FROM A TIMER IS THE WHOLE TRICK: a QTimer callback cannot run
# until the event loop is free, so "armed" is by construction "the app is
# already responsive". There is no interval to tune and no guess about how
# long startup takes on a slow machine - a slower startup simply arms
# later. See arm_drag_views()'s call site in zxnu_main.
#
# AT setDragEnabled, NOT in the startDrag handlers: a guard there runs only
# once a drag has already begun - the gesture itself is what has to be
# refused. (All five views assign their own startDrag since 9.7.39, when
# the NextSync Classic sync tree, the last one on Qt's default, got one; a
# view added later on the default would slip past a handler guard too.)
#
# CALL IT AFTER setDragDropMode, NEVER BEFORE (9.7.39). Qt's
# setDragDropMode(DragDrop) calls setDragEnabled(True) itself, so a view
# registered first and given its drag mode second was armed again on the
# very next line. That was the order on all three trees that set a mode -
# the SD Card local and image trees and the NextSync Classic sync tree - so
# from 9.7.29 to 9.7.38 this guard protected only the two Remote Explorer
# panes, which set no mode. While disarmed, such a view reports
# dragDropMode() == DropOnly (Qt derives it from dragEnabled/acceptDrops):
# drops keep working throughout, only dragging OUT waits. The order is
# tripwired in tests/test_transfer_tab.py and the disarmed-then-armed state
# is checked live in offscreen phase 4.
_DRAG_VIEWS = []
_DRAG_ARMED = False


def register_drag_view(view):
    """Start *view* with dragging DISABLED and arm it later (9.7.29).

    Views built after arming - the Remote Explorer panes are created when
    their tab is first opened, long after startup - are enabled at once,
    so this is safe to call from anywhere at any time - but AFTER the view's
    setDragDropMode, which would otherwise switch dragging straight back on
    (see the block comment above)."""
    if _DRAG_ARMED:
        view.setDragEnabled(True)
        return
    view.setDragEnabled(False)
    _DRAG_VIEWS.append(view)


def arm_drag_views():
    """Enable dragging on every registered view. Idempotent."""
    global _DRAG_ARMED
    _DRAG_ARMED = True
    pending, _DRAG_VIEWS[:] = list(_DRAG_VIEWS), []
    for view in pending:
        try:
            view.setDragEnabled(True)
        except RuntimeError:
            pass          # the C++ side was destroyed; nothing to arm


__all__ = [_n for _n in dir() if not _n.startswith('__')]
