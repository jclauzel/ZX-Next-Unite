"""A run with no NextSync sync root saved gets one by default (9.7.52).

Until 9.7.52 the Remote Explorer's Start button stayed disabled on a first
run until the user browsed to a folder and pressed "Set current folder as new
sync root folder". The folder the app was started from is the default now -
Jari Komppa's original NextSync server synced the folder it was started in -
so the server can start straight away.

The ONE sync root serves Classic sync too, which sends everything under it,
recursively: a folder that would make that a disaster (the home folder itself,
a drive root, a system folder, an unwritable one) is never proposed, and the
app's data folder stands in for it.

Since the sync root FOLLOWS the Remote Explorer's local pane (the "Set current
folder as new sync root folder" button is gone), the fill is SILENT and also
covers a saved root that is no longer on disk. Julien: "I don't want to annoy
the user with that sync root folder the first time he uses the app since he
likely doesn't know what that is (and the button is now gone)."

Covered here, headlessly (CI runs this): the chooser and its guard on real
temporary folders; the fill itself, run for real out of its source on a
scratch configuration (empty, gone, gone with a parent, a chosen root) with
nothing to say a word through; and source tripwires on the restore pipeline
(before the restore, on the first-run path the restore never reaches) and on
every guard that used to refuse without a sync root.

Run with: python tests/test_default_sync_root.py
"""
import ast
import logging
import os
import stat
import sys
import tempfile
import textwrap

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, REPO)

import zxnu_config as zc  # noqa: E402

FAIL = []
WIN = sys.platform == "win32"


def check(label, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + label
          + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAIL.append(label)


base = tempfile.mkdtemp(prefix="zxnu-syncroot-")
start = os.path.join(base, "started here")       # a space, on purpose
data = os.path.join(base, "data")
home = os.path.join(base, "home")
sysroot = os.path.join(base, "Windows")
for d in (start, data, home, sysroot, os.path.join(sysroot, "System32")):
    os.makedirs(d)
ENV = {"SystemRoot": sysroot}            # a system folder the test owns


def norm(p):
    p = os.path.abspath(p).replace("\\", "/")
    return p if p.endswith("/") else p + "/"


# ---- the guard -------------------------------------------------------------------
U = zc.nextsync_root_unsuitable
check("an ordinary writable folder is suitable", U(start, home=home, env=ENV) == "",
      U(start, home=home, env=ENV))
check("a missing folder is not", U(os.path.join(base, "gone"), home=home, env=ENV) != "")
check("an empty path is not", U("", home=home, env=ENV) != "")
check("the home folder itself is not (a Classic sync would send all of it)",
      U(home, home=home, env=ENV) == "the home folder itself")
check("...but a folder INSIDE home is fine",
      U(start, home=base, env=ENV) == "", U(start, home=base, env=ENV))
check("a folder ABOVE home is not (C:\\Users, /home: every user's home)",
      U(base, home=home, env=ENV) == "a folder above the home folder",
      U(base, home=home, env=ENV))
root = os.path.abspath(os.sep)
check("a drive or filesystem root is not", U(root, home=home, env=ENV)
      == "a drive or filesystem root", U(root, home=home, env=ENV))
check("the Windows folder is not", U(sysroot, home=home, env=ENV) == "a system folder")
check("...nor anything under it (System32 is where some launchers start a program)",
      U(os.path.join(sysroot, "System32"), home=home, env=ENV) == "a system folder")
check("a folder merely NAMED like it next door is fine",
      U(sysroot + "Old", home=home, env=ENV) in ("not a folder", ""),
      U(sysroot + "Old", home=home, env=ENV))
os.makedirs(sysroot + "Old")
check("...and once it exists it is suitable",
      U(sysroot + "Old", home=home, env=ENV) == "", U(sysroot + "Old", home=home, env=ENV))
check("Program Files is a system folder too",
      U(start, home=home, env={"ProgramFiles": base}) == "a system folder")
if not WIN and os.geteuid() != 0:
    ro = os.path.join(base, "readonly")
    os.makedirs(ro)
    os.chmod(ro, stat.S_IRUSR | stat.S_IXUSR)
    check("an unwritable folder is not", U(ro, home=home, env=ENV) == "not writable",
          U(ro, home=home, env=ENV))
    os.chmod(ro, stat.S_IRWXU)

# Windows' os.access(W_OK) ignores a folder's ACL (it answers True for
# System32), so the write test there is a real file that deletes itself.
_src_cfg = open(os.path.join(REPO, "zxnu_config.py"), encoding="utf-8").read()
_g = _src_cfg[_src_cfg.index("def nextsync_root_unsuitable"):]
_g = _g[:_g.index("\ndef ")]
check("the Windows write test is a real probe, not os.access",
      'os.name == "nt"' in _g and "fd = os.open(probe" in _g
      and _g.index("fd = os.open(probe") < _g.index("elif not os.access(real"))
# ONE attempt: tempfile's Windows retry loop goes round while os.access says
# yes - always, for a folder - and TMP_MAX is 2**31-1 before Python 3.13, so
# a TemporaryFile in an unwritable folder hung startup (measured, 3.10/3.12).
check("...a single bounded attempt, never tempfile's retry loop",
      "TemporaryFile(" not in _g and "mkstemp(" not in _g
      and "os.O_EXCL" in _g and "O_TEMPORARY" in _g)
_probe_dir = tempfile.mkdtemp(prefix="zxnu-probe-")
check("the probe leaves nothing behind",
      U(_probe_dir, home=home, env=ENV) == "" and os.listdir(_probe_dir) == [],
      repr(os.listdir(_probe_dir)))

# ---- the chooser -----------------------------------------------------------------
D = zc.default_nextsync_sync_root
got = D(start, data, home=home, env=ENV)
check("the start folder is the default", got == norm(start), got)
check("...spelled the way every sync-root writer stores it",
      got.endswith("/") and "\\" not in got, got)
check("a start folder that is the home folder falls back to the data folder",
      D(home, data, home=home, env=ENV) == norm(data))
check("a start folder that is a system folder falls back too",
      D(os.path.join(sysroot, "System32"), data, home=home, env=ENV) == norm(data))
check("a vanished start folder falls back too",
      D(os.path.join(base, "gone"), data, home=home, env=ENV) == norm(data))
check("with neither usable there is no default (the old behaviour)",
      D(home, root, home=home, env=ENV) == "")
check("the real start folder was captured at import",
      isinstance(zc.ZXNU_START_DIR, str))

# ---- Classic sync never sends the app's own files -----------------------------------
# The default root is the start folder, which in the common cases IS the data
# folder: hdfg.cfg (the itch.io API key, the bridge token), the logs and the
# gigabytes in downloads/ must never reach the Next, syncignore.txt or not.
app_root = os.path.join(base, "portable app")
for rel in ("downloads/mame/mame.exe", "downloads/itchio/x/files/CSpect.exe",
            "hdfg.cfg", "zx-next-unite.log", "zx-next-unite.log.2",
            "zx-next-unite-crash.log", "zx-next-unite-v9.7.52.exe",
            "games/beast.nex", "games/hdfg.cfg", "games/zx-next-unite.txt",
            "readme.txt"):
    full = os.path.join(app_root, *rel.split("/"))
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w") as fh:
        fh.write("x")
M = zc.app_state_matcher
m = M(app_root + "/", data_root=app_root)
check("the matcher applies when the data folder IS the sync root", m is not None)
outer = M(base + "/", data_root=app_root)
check("...and when it sits UNDER the sync root", outer is not None
      and outer(os.path.join(app_root, "hdfg.cfg"))
      and not outer(os.path.join(base, "hdfg.cfg")))
check("...and not at all when it is elsewhere",
      M(os.path.join(app_root, "games") + "/", data_root=app_root) is None)

import zxnu_workers  # noqa: E402

files = sorted(os.path.relpath(f, app_root).replace("\\", "/")
               for f, _size in zxnu_workers.getFileList(app_root + "/", True,
                                                        data_root=app_root))
check("Classic sync sends the user's files, nested names included",
      files == ["games/beast.nex", "games/hdfg.cfg", "games/zx-next-unite.txt",
                "readme.txt"], repr(files))
check("...and never the app's config, logs, binaries or downloads",
      not any(f.startswith("downloads/") or f in ("hdfg.cfg", "zx-next-unite.log")
              or f.startswith("zx-next-unite") for f in files), repr(files))
other = os.path.join(base, "elsewhere")
os.makedirs(other)
with open(os.path.join(other, "hdfg.cfg"), "w") as fh:
    fh.write("x")
check("a hdfg.cfg in a folder that is not the data folder is the user's own file",
      [os.path.basename(f) for f, _ in zxnu_workers.getFileList(
          other + "/", True, data_root=app_root)] == ["hdfg.cfg"])

# ---- ...and a Sync4 upload (.sync -send) never writes them -------------------------
# The Classic server takes an upload from any machine on the network, and the
# default root is now often the data folder: a file the app reads, runs or
# would load as code must not be writable through it.
G = zc.app_upload_guard
g = G(app_root + "/", data_root=app_root)
check("the upload guard applies when the data folder is the sync root", g is not None)
for rel, refused in (("hdfg.cfg", True), ("zx-next-unite.log", True),
                     ("downloads/hdfmonkey/windows-64/hdfmonkey.exe", True),
                     ("zipfile.py", True), ("version.dll", True), ("evil.bat", True),
                     ("game.nex", False), ("readme.txt", False),
                     ("games/tool.py", False), ("games/hdfg.cfg", False)):
    check(f"an upload of {rel} is {'refused' if refused else 'allowed'}",
          bool(g(os.path.join(app_root, *rel.split("/")))) == refused)
check("no guard when the data folder is elsewhere",
      G(other + "/", data_root=app_root) is None)
wk = open(os.path.join(REPO, "zxnu_workers.py"), encoding="utf-8").read()
check("the Sync4 upload builds the guard once per Send",
      "upload_refused = app_upload_guard(upload_root)" in wk)
check("...and asks it BEFORE the conflict policy can overwrite",
      "if not refused and os.path.exists(cur_path):" in wk
      and wk.index("refused = (upload_refused is not None")
      < wk.index("if not refused and os.path.exists(cur_path):"))

# ---- the Retro toggle leaves the Remote Explorer view alone ------------------------
# On a first run started with -start-remote-explorer-listener the first-run
# pygame default flipped the toggle after the view opened, and the Classic
# retro log replaced the whole Remote Explorer view.
pane = open(os.path.join(REPO, "zxnu_nextsync_pane.py"), encoding="utf-8").read()
tog = pane[pane.index("def _nextsync_on_pygame_toggled"):]
tog = tog[:tog.index("host.nextsync_pygame_button.toggled.connect")]
check("both faces of the Retro toggle switch the stack only off the Remote Explorer",
      tog.count("if _classic_log_showing():") == 2
      and tog.count("host.nextsync_log_stack.setCurrentWidget(") == 2)

# ---- the restore pipeline (source tripwires) ---------------------------------------
src = open(os.path.join(REPO, "zxnu_config_io.py"), encoding="utf-8").read()
tree = ast.parse(src)


def fn(name):
    node = next(n for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef) and n.name == name)
    return ast.get_source_segment(src, node)


fill = fn("_fill_default_nextsync_root")
check("the default is written into the shared sync-root setting",
      "configuration_dictionary[SETTING_NEXTSYNC_EXPLORERPATH] = root" in fill)
check("the fill says NOTHING on screen: no console line, no toast, no dialog, "
      "no deferred speech",
      "add_nextsync_log_window" not in fill and "_show_toast" not in fill
      and "QMessageBox" not in fill and "QTimer" not in fill
      and "ui_tr_now" not in fill)
check("...and no longer names the button that is gone",
      "Set current folder as new sync root folder" not in fill)


def run_fill(cfg, start_dir, data_dir):
    """Run _fill_default_nextsync_root FOR REAL, out of its own source, on a
    scratch configuration. The namespace holds only what a silent fill may
    use: anything else (a log window, a toast, a timer) is a NameError."""
    node = next(n for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef)
                and n.name == "_fill_default_nextsync_root")
    code = textwrap.dedent(" " * node.col_offset + fill)
    ns = {
        "os": os, "logging": logging,
        "configuration_dictionary": cfg,
        "SETTING_NEXTSYNC_EXPLORERPATH": zc.SETTING_NEXTSYNC_EXPLORERPATH,
        "SETTING_NEXTSYNC_RE_LOCAL_DIR": zc.SETTING_NEXTSYNC_RE_LOCAL_DIR,
        "normalize_history_folder": zc.normalize_history_folder,
        "nextsync_root_unsuitable":
            lambda p: zc.nextsync_root_unsuitable(p, home=home, env=ENV),
        "default_nextsync_sync_root":
            lambda: zc.default_nextsync_sync_root(
                start_dir=start_dir, fallback=data_dir, home=home, env=ENV),
        "ZXNU_START_DIR": start_dir, "ZXNU_DATA_ROOT": data_dir,
    }
    exec(code, ns)                                    # noqa: S102
    return ns["_fill_default_nextsync_root"]()


KEY, LAST = zc.SETTING_NEXTSYNC_EXPLORERPATH, zc.SETTING_NEXTSYNC_RE_LOCAL_DIR
gone = os.path.join(base, "no such parent", "gone")       # parent gone too
orphan = os.path.join(start, "deleted since")             # parent is there
chosen = os.path.join(base, "chosen")
last_dir = os.path.join(base, "last browsed")
for d in (chosen, last_dir):
    os.makedirs(d)

cfg = {KEY: "", LAST: ""}
check("an EMPTY configuration is filled, with nothing asked",
      run_fill(cfg, start, data) is True and cfg[KEY] == norm(start), cfg[KEY])
cfg = {}
check("...and so is one that does not hold the keys at all (a first run)",
      run_fill(cfg, start, data) is True and cfg[KEY] == norm(start), str(cfg))
cfg = {KEY: "", LAST: ""}
check("...the data folder standing in for an unsuitable start folder",
      run_fill(cfg, home, data) is True and cfg[KEY] == norm(data), cfg[KEY])
cfg = {KEY: "", LAST: last_dir}
check("with none saved, the folder the local pane was last in is taken first "
      "(the pane opens on it, and the sync root follows the pane)",
      run_fill(cfg, start, data) is True and cfg[KEY] == norm(last_dir), cfg[KEY])
cfg = {KEY: gone, LAST: ""}
check("a saved root that is GONE (its parent too) is replaced by the default",
      run_fill(cfg, start, data) is True and cfg[KEY] == norm(start), cfg[KEY])
cfg = {KEY: gone, LAST: last_dir}
check("...or by the folder the local pane was last in, when that is still there",
      run_fill(cfg, start, data) is True and cfg[KEY] == norm(last_dir), cfg[KEY])
cfg = {KEY: gone, LAST: os.path.join(base, "also gone")}
check("...a last folder that is gone as well falls through to the default",
      run_fill(cfg, start, data) is True and cfg[KEY] == norm(start), cfg[KEY])
cfg = {KEY: orphan, LAST: last_dir}
check("a saved root that is gone but whose PARENT is there is left to the "
      "restore, which has always moved up to the parent",
      run_fill(cfg, start, data) is False and cfg[KEY] == orphan, cfg[KEY])
cfg = {KEY: chosen, LAST: last_dir}
check("a root the user chose, and that is there, is NEVER replaced",
      run_fill(cfg, start, data) is False and cfg[KEY] == chosen, cfg[KEY])
cfg = {KEY: "", LAST: ""}
check("no usable folder at all: nothing is filled, and still nothing is said",
      run_fill(cfg, home, home) is False and cfg[KEY] == "", cfg[KEY])

load = fn("load_configuration_file")
check("the default is filled BEFORE the restore pushes it into the UI",
      "_fill_default_nextsync_root()\n            _restore_nextsync_root_ui()" in
      load.replace("\r\n", "\n"))
check("...and before the Remote Explorer autostart further down",
      load.index("_fill_default_nextsync_root()") < load.index("_re_auto_on"))
first = load[load.rindex("if not config_loaded_with_success:"):]
check("a first run (no hdfg.cfg) gets the default too",
      "_fill_default_nextsync_root()" in first and "_restore_nextsync_root_ui()" in first)
check("...and honours -start-remote-explorer-listener, which it ignored before",
      "_zxnu_start_re_listener() and" in first and "_start_re_view_and_listener()" in first)
sd_src = open(os.path.join(REPO, "zxnu_sdcard_ops.py"), encoding="utf-8").read()
_ls = sd_src[sd_src.index("def _local_start_re_server"):]
_ls = _ls[:_ls.index("\n    def ")]
check("the SD Card pane opens the Remote Explorer view BEFORE testing the root",
      _ls.index("tabs.setCurrentIndex(TRANSFER_SUBTAB_REMOTE)")
      < _ls.index('if not getattr(host, "_re_sync_root", ""):'))

# ---- nobody refuses for want of a sync root before trying to adopt one ---------------
# Every guard that used to send the user to find a sync root ("Set a sync root
# folder first…", "Please select a sync root first…", "Define a sync root
# folder first…", MCP's "no sync root is set") asks the pane's
# _re_adopt_sync_root first: the folder the local pane shows, the saved root
# while the pane is not built, or the default. What is left to refuse is the
# real error - no folder at all can be used.
pane_src = open(os.path.join(REPO, "zxnu_nextsync_pane.py"), encoding="utf-8").read()
check("the pane exposes the silent adoption to the other modules",
      "host._re_adopt_sync_root = _re_adopt_sync_root" in pane_src)
_adopt = pane_src[pane_src.index("def _re_adopt_sync_root"):]
_adopt = _adopt[:_adopt.index("host._re_adopt_sync_root = _re_adopt_sync_root")]
check("the adoption is silent: no console line, no toast, no dialog",
      "add_nextsync_log_window" not in _adopt and "_show_toast" not in _adopt
      and "QMessageBox" not in _adopt)
check("...and falls back to the default sync root, after the pane and the saved one",
      _adopt.index("widget.sync_root()") < _adopt.index("default_nextsync_sync_root()")
      and _adopt.index("SETTING_NEXTSYNC_EXPLORERPATH")
      < _adopt.index("default_nextsync_sync_root()"))
_start = pane_src[pane_src.index("def _nextsync_start_listen_server"):]
_start = _start[:_start.index("\n    def ")]
check("the listener's start guard adopts before it refuses",
      "if not _re_adopt_sync_root():" in _start
      and 'if not getattr(host, "_re_sync_root", ""):' not in _start)
check("...and its refusal no longer names the button that is gone",
      "Set current folder as new sync root folder" not in _start)
_sync = pane_src[pane_src.index("def _re_on_sync_root_changed"):]
_sync = _sync[:_sync.index("def _re_adopt_sync_root")]
check("a sync root that follows the pane is saved unless it is the value already "
      "on record (a build rewrites nothing), and never spoken of on screen",
      "!= host._re_sync_root:" in _sync and "_re_save_soon()" in _sync
      and "add_nextsync_log_window" not in _sync and "_show_toast" not in _sync)


def _handler(name):
    body = pane_src[pane_src.index(f"    def {name}("):]
    return body[:body.index("\n    def ", 10)]


check("...by the ONE save a navigation step makes: the folder browsed, the sync root "
      "and the remembered list set their key and share _re_save_soon, none saves "
      "by itself (tests/test_ui_offscreen.py phase 11 counts the writes)",
      all("_re_save_soon()" in _handler(name)
          and "save_configuration_file()" not in _handler(name)
          for name in ("_re_on_local_dir_changed", "_re_on_sync_root_changed",
                       "_re_on_local_history_changed")))
check("a root that is no longer a folder is no root: the adoption checks the one in "
      "hand before it returns it, and the pane's own before it takes it",
      "os.path.isdir(host._re_sync_root)" in _adopt
      and _adopt.index("os.path.isdir(host._re_sync_root)")
      < _adopt.index("return host._re_sync_root")
      and "if shown and os.path.isdir(shown):" in _adopt)
_build = pane_src[pane_src.index("def _nextsync_build_remote_explorer"):]
_build = _build[:_build.index("widget = RemoteExplorerWidget(")]
check("the Remote Explorer is never built on nothing: the default stands in when "
      "neither saved folder is there",
      "default_nextsync_sync_root()" in _build)
check("the SD Card pane's start adopts before it refuses",
      _ls.index('getattr(host, "_re_adopt_sync_root", None)')
      < _ls.index('if not getattr(host, "_re_sync_root", ""):'))
_auto = fn("_start_re_view_and_listener")
check("the startup autostart adopts before it refuses",
      '"_re_adopt_sync_root"' in _auto
      and _auto.index('"_re_adopt_sync_root"') < _auto.index("host._show_toast("))
set_src = open(os.path.join(REPO, "zxnu_settings_pane.py"), encoding="utf-8").read()
_tick = set_src[set_src.index("def _settings_re_autostart_changed"):]
_tick = _tick[:_tick.index("host.settings_re_autostart_checkbox = QCheckBox(")]
check("the Settings autostart tick adopts before it refuses",
      '"_re_adopt_sync_root"' in _tick
      and _tick.index('"_re_adopt_sync_root"') < _tick.index("host._show_toast("))
mcp_src = open(os.path.join(REPO, "zxnu_mcp_ops.py"), encoding="utf-8").read()
_ml = mcp_src[mcp_src.index("def listener_start"):]
_ml = _ml[:_ml.index("def listener_stop")]
check("MCP's nextsync_listener_start adopts before it refuses",
      '"_re_adopt_sync_root"' in _ml
      and _ml.index('"_re_adopt_sync_root"') < _ml.index("return False, ("))
_ms = mcp_src[mcp_src.index("def set_sync_root"):]
_ms = _ms[:_ms.index("def listener_start")]
check("MCP's nextsync_set_sync_root moves the pane (the sync root follows it)",
      "widget.set_local_dir(norm)" in _ms and "_commit_sync_root" not in mcp_src)
check("...after refusing, with the reason, a folder that must not be a sync root (a "
      "drive root, the home folder...): the pane would go there and keep the old "
      "root, and the tool would have answered \"set\"",
      "nextsync_root_unsuitable(norm)" in _ms
      and _ms.index("nextsync_root_unsuitable(norm)") < _ms.index("widget.set_local_dir(norm)")
      and "cannot be the sync root" in _ms)

# ---- the texts no longer send the user to SET a sync root (the button is gone) --------
i18n_src = open(os.path.join(REPO, "zxnu_i18n.py"), encoding="utf-8").read()
_GONE = ("Please set a sync root folder on the left local file explorer",
         "Next: Select a sync root folder",
         "Set a sync root folder first: navigate to the folder in the left local file explorer.",
         "Define a sync root folder first, on the NextSync tab's Remote Explorer view.",
         "Please select a sync root first on the NextSync Remote Explorer tab and retry.")
_everything = pane_src + sd_src + set_src + i18n_src + open(
    os.path.join(REPO, "zxnu_config_io.py"), encoding="utf-8").read()
check("no text tells the user to set, select or define a sync root any more",
      not any(text in _everything for text in _GONE),
      str([text for text in _GONE if text in _everything]))
check("...they say what is true now: browse to a folder, it becomes the sync root",
      'Browse to a folder on the left: it becomes the sync root"' in pane_src
      and '"Next: Browse to a folder on the left"' in pane_src
      and pane_src.count("it becomes the sync root") >= 2
      and "it becomes the sync root" in set_src and "it becomes the sync root" in sd_src)

print()
if FAIL:
    print(f"{len(FAIL)} FAILURE(S): " + ", ".join(FAIL))
    sys.exit(1)
print("all default sync root checks passed")
sys.exit(0)
