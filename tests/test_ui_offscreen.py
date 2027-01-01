"""Offscreen end-to-end UI suite for zx-next-unite.

Run everything:   python test_ui_offscreen.py
Run one phase:    python test_ui_offscreen.py <1..18>

Phases:
  1  SD Card tab: explorer path rows (Up / Refresh / labels / editable path
     boxes), local path box paste/file/invalid navigation, disk-image path
     navigation e2e on a generated test HDF (nested folder, file, root,
     unknown path), in-image path + retro-log color persistence to hdfg.cfg,
     both transfer-arrow buttons moving a TWO-file selection each way
     and ignoring a stale off-screen selection (9.7.42), and the Settings
     color-picker layout.                                   (needs hdfmonkey)
  2  Startup restore: image_explorerpath and color_retro_log from hdfg.cfg
     are applied after the startup image load.    (needs hdfmonkey + phase 1)
  3  Startup fallback: a saved in-image path missing from the image logs the
     advisory, stays at "/" and re-persists "/".  (needs hdfmonkey + phase 1)
  4  Both local explorers (NextSync Classic sync + SD Card local): drag &
     drop configuration, an OS-style drop that imports the file, and the
     painted model's VISUAL column order (Name/Type/Size/Modified) plus no
     in-place editing; the startup drag arm on the Classic, SD local and SD
     image trees (DropOnly while disarmed, DragDrop once armed). On the
     Classic sync tree also the painted model itself (Size/Type/Modified
     texts, item colours read live off the host, the repaint on a colour
     change), drag & drop through Qt's REAL event delivery - an OS drop on
     empty space, on a folder row's Type cell, on a file row inside an
     expanded subfolder and on the ".." row, an intra-tree copy, the
     same-folder no-op, non-local URLs and a non-file drag refused - the
     tree's OWN copy-only startDrag (9.7.39) recorded through a QDrag
     subclass (the selected file only, ".." never dragged, also via a real
     press-move-move gesture), and its Ctrl+wheel font zoom (restored from
     nextsync_tree_font, persisted per change).        (no hdfmonkey needed)
  5  Watched-folder delete regression on BOTH local explorers: expanding
     subfolders makes QFileSystemModel watch them; deleting the tree must
     fully remove it with ZERO 'FindNextChangeNotification failed' watcher
     warnings (the Windows UI-freeze bug).               (no hdfmonkey needed)
  6  Self-update Settings toggle (top row, cfg restore off, persist on) and
     the ".sync5 dot updated" advisory popup when dotn_last_version in the
     cfg is older than the bundled dotN.                 (no hdfmonkey needed)
  7  dotN advisory first-run silent persist (no popup) + the update-check
     toggle defaulting ON when the cfg has no key; and the three MAME
     Settings rows (ROM, parameters, update check) built and restored
     with NO MAME detected (9.7.53) - the scratch's downloads/ junction is
     dropped for this phase, so a dev box builds the pane the way CI and a
     fresh install do (a mame on PATH would still be found; the phase then
     says so); plus an AST tripwire against the detection gate coming
     back.                                               (no hdfmonkey needed)
  8  "Load an image" hint pulse: with an emulator (CSpect/MAME) detected and
     no image loaded, 'Select NextZXOS disk Image' + 'Download NextZXOS
     Image' breathe
     amber; loading the test HDF stops the pulse and restores their look.
     Without any emulator the pulse must stay off.   (needs hdfmonkey + phase 1)
  9  UI language (zxnu_i18n): ui_language=es in the cfg starts the app with
     the static UI in Spanish (button/checkbox/placeholder translated, tab
     titles untouched, Settings combo on Español); switching the combo back
     to English live restores the originals and persists ui_language=en.
                                                         (no hdfmonkey needed)
 10  First-run OS-language adoption: with NO saved ui_language and the OS
     locale forced to Spanish (ZX_NEXT_UNITE_UI_LANGUAGE=es), the app starts
     translated, persists ui_language=es once, and shows the 15 s advisory
     toast in the BOTTOM-LEFT corner (in Spanish).      (no hdfmonkey needed)
 11  NextSync Remote Explorer WITHOUT pygame: pygame drives the optional retro
     log, and the two share the NextSync tab's stacked widget, so this proves
     the dual explorer, its Up/Refresh/+ Drive buttons, the transfer arrows
     and the server-control button all render with pygame absent — and that
     arming the retro toggle then declines instead of crashing. Every phase
     blocks pygame (below), but this is the one that exercises that view.
                                                        (no hdfmonkey needed)
 12  SD Card tab with NO image loaded: the LOCAL (left) explorer must stay
     usable — it browses the PC and its right-click menu carries the "Start
     <emulator> with <file>" actions, neither of which needs an image. The
     image-side half must stay disabled, so this pins a targeted fix rather
     than "enable everything".                          (no hdfmonkey needed)

 17  A run with no sync root saved gets the folder it was started from, on
     the first-run path (9.7.52); legacy_nextsync_tab=true keeps the legacy
     view up, the state its checks were written for.     (no hdfmonkey needed)
 18  The Legacy NextSync sub-tab on a FIRST run (9.7.80): no saved choice
     means hidden, with the NextSync page opened on the Remote Explorer and
     the Settings box unticked. (Phase 7 covers the restore from a cfg and
     the Settings checkbox itself.)                      (no hdfmonkey needed)

Every phase cfg carries zxnu_update_check=false (except phase 7, which quits
before the delayed check can fire) so the suite never talks to GitHub.

Isolation: each phase runs a COPY of zx-next-unite.py from a scratch dir
under the OS temp folder with its own hdfg.cfg (the app resolves its cfg and
downloads/ from argv[0]'s directory), so the real configuration is never
touched. pygame is import-blocked (it crashes natively under offscreen Qt).
Phases that need hdfmonkey SKIP cleanly (exit 0, "SKIPPED" in the output)
when none can be found — e.g. on a fresh checkout or CI, where downloads/
(gitignored) doesn't exist.
"""
import os, sys, shutil, subprocess, runpy, time, tempfile, importlib.machinery

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
SCRATCH = os.path.join(tempfile.gettempdir(), "zxnu-ui-tests")

# The app writes its always-on log next to argv[0] — the SCRATCH copy — so it
# must never touch the repo. A developer who ran the real app from the repo
# will legitimately have a zx-next-unite.log there already, so we snapshot it
# BEFORE launching the scratch app and later assert this run left it untouched
# (rather than asserting the file is simply absent).
_REPO_LOG = os.path.join(REPO, "zx-next-unite.log")
_REPO_LOG_MTIME0 = os.path.getmtime(_REPO_LOG) if os.path.isfile(_REPO_LOG) else None
CFG = os.path.join(SCRATCH, "hdfg.cfg")
HDF = os.path.join(SCRATCH, "test.hdf")
PASTE_SUB = os.path.join(SCRATCH, "pastedir", "sub")
PASTE_FILE = os.path.join(PASTE_SUB, "afile.txt")
DROPZONE = os.path.join(SCRATCH, "dropzone")
DROPSRC = os.path.join(SCRATCH, "dropsrc.txt")
DELZONE = os.path.join(SCRATCH, "delzone")
# Phase 4's Classic sync fixtures (9.7.39): a folder the painted tree is
# pointed at, a subfolder to drop onto, and files whose Size / Type /
# Modified texts are known in advance. The mtime is a local wall-clock time
# well clear of any DST change, so the expected string is exact everywhere.
CLASSIC_ZONE = os.path.join(DROPZONE, "classic")
CLASSIC_INTO = os.path.join(CLASSIC_ZONE, "into")
# A second drop source, for the drop on the ".." row: its own name, so where
# it lands is unambiguous (the tree's own folder - never the parent).
UPDIR_SRC = os.path.join(SCRATCH, "updir-drop.txt")
# ...and one for the drop on a FILE row inside an expanded subfolder, where
# "that file's folder" and the tree's root fallback give different answers.
FILEROW_SRC = os.path.join(SCRATCH, "filerow-drop.txt")
CLASSIC_MTIME = time.mktime((2024, 1, 2, 3, 4, 0, 0, 0, -1))
CLASSIC_FILE_COLOR = "#a1b2c3"
CLASSIC_FONT_PT = 15        # well clear of any platform's default item font

PHASE = int(sys.argv[1]) if len(sys.argv) > 1 else None
ALL_PHASES = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18)

# Base cfg for the isolated app copy: update checks off (MAME/CSpect AND the
# app's own GitHub release check) so no phase ever hits the network, and the
# UI language pinned to English so the first-run OS-language adoption can't
# translate the texts these phases compare (phase 10 covers that flow).
BASE_CFG = ("mame_update_check=false\ncspect_update_check=false\n"
            "zxnu_update_check=false\nui_language=en\n"
            # The startup tab activation shows the one-time content disclaimer
            # for the online panes. It is a MODAL dialog, so a phase that has
            # not agreed to it blocks forever. (Before the tab titles were
            # matched by prefix, a badge on the restored tab made that branch
            # unreachable and the dialog never appeared — which is exactly the
            # bug that left ZXDB uninitialised on restart.)
            "content_disclaimer_agreed=1\n")


def find_hdfmonkey():
    """hdfmonkey from PATH, or via the app's own downloads-discovery helpers
    (downloads/ is gitignored, so this can legitimately come up empty).

    CRITICAL: zxnu_config computes ZX_NEXT_UNITE_CONFIG_FILE_NAME at IMPORT
    time from sys.argv[0]. Importing it here caches the module with the cfg
    path pointing at tests/hdfg.cfg; the app run by runpy later would reuse
    that cached module and read/write the WRONG cfg (this exact bug cost a
    debugging round). So purge every zxnu* module after the lookup — the app
    then re-imports them fresh with argv[0] already rewritten to its scratch
    copy."""
    p = shutil.which("hdfmonkey")
    if p:
        return p
    sys.path.insert(0, REPO)
    try:
        from zxnu_config import (find_hdfmonkey_in_downloads,
                                 find_emulators_in_downloads)
        p = find_hdfmonkey_in_downloads(REPO)
        if not p:
            _cspect, p = find_emulators_in_downloads(REPO, scan_for_cspect=False)
        return p
    except Exception:
        return None
    finally:
        for _m in [k for k in sys.modules if k.startswith("zxnu")]:
            del sys.modules[_m]


def skip(reason):
    print(f"PHASE {PHASE} SKIPPED: {reason}")
    sys.exit(0)


# ---- runner mode: no phase argument = run every phase in a subprocess ------
if PHASE is None:
    failed = []
    skipped = []
    for ph in ALL_PHASES:
        print(f"\n=== UI offscreen phase {ph} ===", flush=True)
        # TEE, do not capture: a phase can hang, and the output printed
        # before it hung is the only evidence of where. Reading line by line
        # keeps that live on the console (and in CI's log) while still
        # letting the runner see the SKIPPED marker.
        proc = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), str(ph)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1)
        saw_skip = False
        try:
            for line in proc.stdout:
                print(line, end="", flush=True)
                if f"PHASE {ph} SKIPPED" in line:
                    saw_skip = True
            rc = proc.wait(timeout=900)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            print(f"PHASE {ph} TIMED OUT (possible UI hang)")
            rc = 1
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
        if saw_skip:
            skipped.append(ph)
        if rc != 0:
            failed.append(ph)
    print()
    # Name the phases that did NOT run. A skip is not a pass, and hiding it
    # behind "(or skipped cleanly)" is how the SD Card filter regression
    # stayed green for ~35 commits: CI has no hdfmonkey, so phases 1-3 -
    # the only coverage of the local explorer's real navigate/filter/persist
    # pipeline - never executed there.
    if skipped:
        print(f"UI SUITE: {len(skipped)} phase(s) SKIPPED and therefore NOT "
              f"covered: {skipped}")
        print("          (phases 1-3 need hdfmonkey on PATH or in downloads/)")
    if failed:
        print(f"UI SUITE RESULT: FAILED phase(s): {failed}")
        sys.exit(1)
    if skipped:
        print(f"UI SUITE RESULT: {len(ALL_PHASES) - len(skipped)} phase(s) "
              f"passed, {len(skipped)} skipped")
    else:
        print("UI SUITE RESULT: ALL PHASES PASSED")
    sys.exit(0)


# ---- per-phase scratch setup ------------------------------------------------
def ensure_scratch(fresh):
    """(Re)create the isolated scratch dir: app copy, base cfg, and a junction
    to the repo's downloads/ (when it exists) so the app's hdfmonkey/emulator
    discovery works. The app copy is ALWAYS refreshed — later phases must run
    the current source, never a stale copy from an earlier phase."""
    if fresh and os.path.isdir(SCRATCH):
        j = os.path.join(SCRATCH, "downloads")
        if os.path.isdir(j):
            os.rmdir(j)          # junction: removes the link only, not the target
        shutil.rmtree(SCRATCH)
    os.makedirs(SCRATCH, exist_ok=True)
    shutil.copy(os.path.join(REPO, "zx-next-unite.py"),
                os.path.join(SCRATCH, "zx-next-unite.py"))
    if fresh or not os.path.isfile(CFG):
        with open(CFG, "w") as f:
            f.write(BASE_CFG)
    j = os.path.join(SCRATCH, "downloads")
    repo_dl = os.path.join(REPO, "downloads")
    if os.path.isdir(repo_dl) and not os.path.isdir(j):
        subprocess.run(["cmd", "/c", "mklink", "/J", j, repo_dl],
                       check=True, capture_output=True)


# Every phase starts from its own small, EMPTY folder (9.7.52). A run with
# no sync root saved now takes the folder it was started from as its
# default, and the phases' base cfg saves none - so each phase got the
# folder run_all was started from, the repo with its gigabytes of
# downloads/ on a dev box, for every Classic prepare scan to walk. Phase 17
# moves on to a start folder of its own.
if PHASE is not None:
    _PHASE_CWD = os.path.join(tempfile.gettempdir(), "zxnu-ui-cwd")
    os.makedirs(_PHASE_CWD, exist_ok=True)
    os.chdir(_PHASE_CWD)

if PHASE == 1:
    HDFMONKEY = find_hdfmonkey()
    if not HDFMONKEY:
        skip("hdfmonkey not found (PATH or downloads/) — phases 1-3 need it")
    ensure_scratch(fresh=True)
    with open(CFG, "a") as f:                # a saved local | image split (9.7.2)
        f.write("sdcard_hsplitter_sizes=520,680\n")
    os.makedirs(PASTE_SUB)
    with open(PASTE_FILE, "w") as f:
        f.write("x")
    subprocess.run([HDFMONKEY, "create", HDF, "64M"], check=True, capture_output=True)
    subprocess.run([HDFMONKEY, "mkdir", HDF, "/games"], check=True, capture_output=True)
    subprocess.run([HDFMONKEY, "mkdir", HDF, "/games/sub"], check=True, capture_output=True)
    subprocess.run([HDFMONKEY, "put", HDF, PASTE_FILE, "/games/sub/hello.txt"],
                   check=True, capture_output=True)
elif PHASE in (2, 3):
    # Reuse phase 1's scratch (test HDF + junction) with a cfg that points at
    # the HDF and pre-seeds the state whose startup restore is under test.
    if not os.path.isfile(HDF):
        skip("no test HDF (phase 1 did not run or was skipped)")
    # A STALE HDF from an earlier session must not un-skip these phases: when
    # hdfmonkey has since gone away (e.g. the itch.io CSpect install that
    # bundled it was removed), the app cannot list the image, the assertions
    # fail, and the missing-hdfmonkey install prompt — a modal — can hang the
    # offscreen run until the phase timeout.
    if not find_hdfmonkey():
        skip("hdfmonkey not found (PATH or downloads/) — phases 2-3 need it")
    ensure_scratch(fresh=False)
    saved = "/games/sub" if PHASE == 2 else "/gone"
    with open(CFG, "w") as f:
        f.write(BASE_CFG
                + f"hddffile={HDF}\nimage_explorerpath={saved}\n"
                + "color_retro_log=#112233\n"
                + "general_font_size=8\n"            # the application font (9.7.2)
                + "re_update_prompt=false\n"         # the connect-time update offer, off
                + "nextsync_verify_crc=false\n"   # the verify-after-put check, off (9.7.3)
                + "nextsync_sessions=false\n"     # the single-seat -listen mode (9.7.20)
                + "nextsync_drop_silent_next=false\n"   # Next seats on the 620 s path (9.7.47)
                # A hand-picked ground, with the Custom mode that picking one
                # leaves behind - the only mode in which a pick SURVIVES a
                # restart (every other mode recomputes the palette on load).
                + "color_background=#204060\ndesktop_theme=custom\n")
elif PHASE == 4:
    ensure_scratch(fresh=False)
    with open(CFG, "w") as f:
        # A restored file-name colour, with the Custom mode that lets a pick
        # survive a restart. The Classic sync tree is built long BEFORE the
        # cfg is read, so seeing this colour on it proves the tree reads the
        # host's colours live rather than a snapshot taken at build time.
        f.write(BASE_CFG + f"color_file_name={CLASSIC_FILE_COLOR}\n"
                + "desktop_theme=custom\n"
                # The Classic tree's Ctrl+wheel font size (9.7.39), restored
                # at startup like the SD Card pair's.
                + f"nextsync_tree_font={CLASSIC_FONT_PT}\n"
                # The Legacy NextSync sub-tab, hidden by default since
                # 9.7.80: this phase is about its tree, and its premise that
                # the Remote Explorer is never built needs the legacy view to
                # be the one the app opens on.
                + "legacy_nextsync_tab=true\n")
    if os.path.isdir(DROPZONE):
        shutil.rmtree(DROPZONE)
    os.makedirs(os.path.join(DROPZONE, "subdir"))
    with open(DROPSRC, "w") as f:
        f.write("drop me")
    with open(UPDIR_SRC, "w") as f:
        f.write("updir")
    with open(FILEROW_SRC, "w") as f:
        f.write("filerow")
    # Written BEFORE the app starts, so the model's file-info gatherer sees
    # the final sizes and times on its first listing.
    os.makedirs(CLASSIC_INTO)
    for _name, _size in (("size512.bin", 512), ("size1100.bin", 1100),
                         ("noext", 1), ("a.b.c", 1), ("moveme.txt", 7)):
        with open(os.path.join(CLASSIC_ZONE, _name), "wb") as f:
            f.write(b"x" * _size)
    os.utime(os.path.join(CLASSIC_ZONE, "size512.bin"),
             (CLASSIC_MTIME, CLASSIC_MTIME))
elif PHASE == 5:
    ensure_scratch(fresh=False)
    with open(CFG, "w") as f:
        f.write(BASE_CFG)
    if os.path.isdir(DELZONE):
        shutil.rmtree(DELZONE)
    for victim, sub in (("victim", "sub"), ("victim2", "sub2")):
        deep = os.path.join(DELZONE, victim, sub, "subsub")
        os.makedirs(deep)
        with open(os.path.join(DELZONE, victim, sub, "a.txt"), "w") as f:
            f.write("x")
        with open(os.path.join(deep, "b.txt"), "w") as f:
            f.write("y")
elif PHASE == 8:
    # Emulator present + NO image in the cfg -> the amber "load an image"
    # hint pulse. Loading the phase-1 HDF then stops it, so the phase needs
    # both the test HDF and hdfmonkey (skip cleanly like phases 2-3).
    if not os.path.isfile(HDF):
        skip("no test HDF (phase 1 did not run or was skipped)")
    # Same stale-HDF guard as phases 2-3: loading the image needs hdfmonkey.
    if not find_hdfmonkey():
        skip("hdfmonkey not found (PATH or downloads/) — phase 8 loads the HDF")
    ensure_scratch(fresh=False)
    with open(CFG, "w") as f:
        f.write(BASE_CFG)
elif PHASE == 9:
    # Saved non-English UI language -> the startup walk must translate the
    # static UI. Needs no image and no hdfmonkey. (BASE_CFG pins en; the es
    # line written after it wins — the cfg loader is last-value-wins.)
    ensure_scratch(fresh=False)
    # The additional search paths (9.7.73): one folder holding a CSpect one
    # level down, and one that does not exist. Read by the first lookups,
    # long before the cfg restore.
    _SP_DIR = os.path.join(SCRATCH, "sp-tools")
    _SP_GONE = os.path.join(SCRATCH, "sp-gone")
    shutil.rmtree(_SP_DIR, ignore_errors=True)
    shutil.rmtree(_SP_GONE, ignore_errors=True)
    os.makedirs(os.path.join(_SP_DIR, "CSpect9_9_9_0"))
    with open(os.path.join(_SP_DIR, "CSpect9_9_9_0", "CSpect.exe"), "wb") as f:
        f.write(b"not a real CSpect")
    with open(CFG, "w", encoding="utf-8") as f:
        f.write(BASE_CFG + "ui_language=es\n"
                + "emulator_search_paths=%s|%s\n" % (_SP_DIR.replace("\\", "/"),
                                                    _SP_GONE.replace("\\", "/")))
elif PHASE == 17:
    # A run with NO sync root saved gets the folder it was started from
    # (9.7.52), on the FIRST-RUN path in particular - where no hdfg.cfg means
    # load_configuration_file's restore body never runs. A real config-less
    # run would stop on the content-disclaimer modal, so the same path is
    # reached with the base cfg plus a last line the parser rejects: every
    # base key is read first, then the ValueError skips the whole restore,
    # exactly as the missing file does. The phase starts from its own fresh
    # folder, captured by zxnu_config at import as ZXNU_START_DIR.
    #
    # legacy_nextsync_tab=true (9.7.80): the keys are read before the bad
    # line, so the first-run branch sees it and keeps the legacy view up -
    # the state this phase's "Remote Explorer view was never opened" premise
    # needs. Phase 18 is the same path WITHOUT the key.
    ensure_scratch(fresh=False)
    with open(CFG, "w", encoding="utf-8") as f:
        f.write(BASE_CFG + "legacy_nextsync_tab=true\n"
                + "this line carries no equals sign\n")
    START17 = os.path.join(tempfile.gettempdir(), "zxnu-ui-start17")
    shutil.rmtree(START17, ignore_errors=True)
    os.makedirs(START17)
    os.chdir(START17)
elif PHASE == 18:
    # The FIRST-RUN path (see phase 17 for how it is reached) with no
    # legacy_nextsync_tab key, i.e. what a new user gets (9.7.80): the Legacy
    # NextSync sub-tab hidden and the NextSync page on the Remote Explorer.
    # The restore body never runs on this path, so this is the branch a
    # restore-only implementation would miss.
    ensure_scratch(fresh=False)
    with open(CFG, "w", encoding="utf-8") as f:
        f.write(BASE_CFG + "this line carries no equals sign\n")
elif PHASE == 10:
    # First-run OS-language adoption: NO ui_language key at all, and the OS
    # locale forced to Spanish via the env override the detection honours
    # (Qt ignores LANG/LC_ALL on Windows). Expect: UI in Spanish, the choice
    # persisted once, and the 15 s advisory toast in the BOTTOM-LEFT corner.
    ensure_scratch(fresh=False)
    with open(CFG, "w", encoding="utf-8") as f:
        f.write("mame_update_check=false\ncspect_update_check=false\n"
                "zxnu_update_check=false\ncontent_disclaimer_agreed=1\n")
    os.environ["ZX_NEXT_UNITE_UI_LANGUAGE"] = "es"
elif PHASE == 12:
    # No image loaded at all: the base cfg names no image, which is exactly
    # the resting state this phase is about.
    ensure_scratch(fresh=False)
    with open(CFG, "w") as f:
        f.write(BASE_CFG)
elif PHASE == 13:
    # REGRESSION (reported): the "Download NextZXOS Image" wizard downloaded
    # the zip but the user saw no extracted image, no path selected, and no
    # load — because the extracted image kept the ARCHIVE's internal path
    # (2gb/cspect-next-2gb.img), so a renamed save produced no artifact
    # carrying the chosen name, every download overwrote the same hidden
    # file, and the 2 GB single-call extract froze the UI. The wizard must
    # now extract the image NEXT TO the zip NAMED AFTER IT. The phase feeds
    # the wizard a locally built zip (urlopen patched — no network) whose
    # image member sits under the stock archives' internal folder layout.
    import zipfile as _zf
    ensure_scratch(fresh=False)
    with open(CFG, "w") as f:
        f.write(BASE_CFG)
    DLZIP_SRC = os.path.join(SCRATCH, "wizard-feed.zip")
    with _zf.ZipFile(DLZIP_SRC, "w", _zf.ZIP_DEFLATED) as z:
        z.writestr("2gb/cspect-next-2gb.img", b"\x00" * 65536)
        z.writestr("2gb/version.txt", "test feed")
elif PHASE == 14:
    # REGRESSION (reported): clicking the image-history dropdown arrow
    # populated the list and instantly closed it again, reloading the
    # already-loaded image — on Windows the opening click's own release
    # can "activate" the current entry when the (long-path-widened) popup
    # lands under the cursor. The fix: activating the ALREADY-LOADED image
    # is a no-op, and when it arrives within the opening half-second the
    # dropdown is put straight back up. The phantom itself needs real
    # cursor geometry, so this phase drives the GUARD directly.
    # NO hddffile on purpose: the startup load of a cfg image would pop
    # the MODAL missing-hdfmonkey install prompt on a runner without
    # hdfmonkey (CI) before the inspector could suppress it — the phases
    # 2-3 lesson, which cost this phase a 900 s hang on its first CI
    # run. The inspector fakes the loaded state directly instead.
    ensure_scratch(fresh=False)
    with open(CFG, "w") as f:
        f.write(BASE_CFG
                + "image_history=C:/imgs/one.img|C:/imgs/two.img\n")
elif PHASE == 15:
    # REGRESSION (reported): "I don't find a way to remove it from the list"
    # — the image-history dropdown was write-only, every successful load put
    # a path in and nothing ever took one out, so a stale entry (a deleted /
    # renamed / moved image) stayed for good; deleting the text and pressing
    # Enter only unloaded. 9.6.0 added the '✕' button, Delete on a dropdown
    # row and a right-click menu, all routed through one removal closure.
    # NO hddffile on purpose, exactly as in phase 14: a startup load would
    # pop the MODAL missing-hdfmonkey prompt on a runner without hdfmonkey.
    ensure_scratch(fresh=False)
    with open(CFG, "w") as f:
        f.write(BASE_CFG
                + "image_history=C:/imgs/one.img|C:/imgs/two.img|C:/imgs/three.img\n")
elif PHASE == 16:
    # 9.7.22: the SD Card tab's local path box remembers its folders, the
    # way the image box above it has since 9.6.0 (reported: "do the same
    # for the Local Path"). Needs phase 1's scratch for a real folder to
    # navigate to; NO hddffile, so nothing can reach the modal
    # missing-hdfmonkey prompt (the phase 14/15 lesson).
    if not os.path.isdir(PASTE_SUB):
        skip("no scratch folders (phase 1 did not run or was skipped)")
    ensure_scratch(fresh=False)
    with open(CFG, "w") as f:
        f.write(BASE_CFG
                + "explorerpath_history=C:/hist/one|C:/hist/two|C:/hist/three\n"
                # The Remote Explorer's own, separate key - the explicit
                # ask was two distinct values, so one must survive the
                # other being emptied.
                + "nextsync_explorerpath_history=C:/re/root\n")
elif PHASE == 11:
    # NextSync Remote Explorer with pygame absent (every phase blocks pygame —
    # see _NoPygame). The retro log needs pygame; the Remote Explorer's dual
    # explorer must NOT, so it has to build and show all the same. The cfg
    # pre-selects the Remote Explorer view so the tab opens straight into it,
    # which is also how a user who last used it gets there.
    ensure_scratch(fresh=False)
    with open(CFG, "w") as f:
        f.write(BASE_CFG + "nextsync_remote_explorer=true\n"
                # The phase also switches to the legacy view and back, so
                # its sub-tab is enabled (hidden by default since 9.7.80).
                + "legacy_nextsync_tab=true\n"
                + "nextsync_re_splitter_sizes=520,680\n"    # a saved local | Next split (9.7.2)
                + "nextsync_re_log_splitter_sizes=430,250\n"  # explorers | log (9.7.21)
                # Room for that 520:680 split to be honoured at all. At the
                # default size the splitter is ~770 px and the Next side's
                # floor alone (~766 px in offscreen metrics) is wider than
                # its share, so the split check only ever measured the local
                # pane's minimum - which passed by coincidence until 9.7.52's
                # default sync root hid the wide "Set current folder…" offer
                # and shrank that minimum (CI: [242, 528]).
                + "window_size=1600x900\n")
elif PHASE in (6, 7):
    # Phase 6: dotn_last_version older than the bundled dotN -> the ".sync5
    # needs updating on your Next" advisory popup must fire, and the Settings
    # toggle must restore a saved "false" and persist a re-check. Phase 7:
    # NO dotn key (first-run silent persist, no popup) and NO
    # zxnu_update_check key (the toggle must default ON); the phase quits
    # long before the 3.4s-delayed release check could fire, so it still
    # never talks to GitHub.
    ensure_scratch(fresh=False)
    with open(CFG, "w") as f:
        if PHASE == 6:
            # delete_to_recycle_bin=false also exercises the OFF restore path.
            f.write(BASE_CFG + "dotn_last_version=1.0\n"
                    + "delete_to_recycle_bin=false\n")
        else:
            f.write("mame_update_check=false\ncspect_update_check=false\n"
                    "ui_language=en\ncontent_disclaimer_agreed=1\n"
                    # The MAME rows' restore with NO MAME detected (9.7.53):
                    # a non-default ROM and a marked parameter string.
                    "mame_rom_choice=specnext_ks3\n"
                    "mame_command_line_parameters="
                    "{MAME_EXECUTABLE_NAME} -window -phase7\n"
                    # The RS232 ESP station address (9.7.54): one the
                    # PC's list cannot carry, so the restore must ADD it.
                    "mame_rs232_esp_ip=10.77.0.1\n"
                    # The CSpect twin of the RS232 ESP toggle (9.7.58), ON
                    # with the MAME one left off: the shared port / verbose
                    # / address widgets must be live for it alone.
                    "cspect_rs232_esp=true\n"
                    # "CSpect - Discard Beta or Patreons, Builders updates"
                    # (9.7.58), default off: saved ON here.
                    "cspect_discard_restricted_updates=true\n"
                    # The Settings tab's Basic / Advanced switch (9.7.63),
                    # default Basic: saved Advanced, so every row the
                    # checks below read is on screen and the restore is
                    # proven; the phase flips to Basic itself at the end.
                    "settings_advanced=true\n")
    if PHASE == 7:
        # No MAME for this phase (9.7.53): the junction to the repo's
        # downloads/, where a dev box keeps its downloads/mame/mame.exe, is
        # dropped, so the Settings pane is built as CI and a fresh install
        # build it (a mame on PATH is still found - Windows prefers it - and
        # the inspector prints a note rather than failing). The next phase's
        # ensure_scratch puts the junction back.
        _j = os.path.join(SCRATCH, "downloads")
        if os.path.isdir(_j):
            os.rmdir(_j)      # junction: removes the link only, not the target
else:
    print(f"Unknown phase {PHASE}")
    sys.exit(2)

# ---- block pygame (crashes natively under offscreen Qt) --------------------
class _NoPygame(importlib.machinery.PathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == "pygame" or name.startswith("pygame."):
            raise ModuleNotFoundError(name)
        return None
sys.meta_path.insert(0, _NoPygame())

os.environ["QT_QPA_PLATFORM"] = "offscreen"
# Keep the offscreen platform's STUB drag, which returns at once. Qt 6.13
# switches offscreen to a real in-process QSimpleDrag whose nested event loop
# ends only on a mouse release or Escape, so any real QDrag.exec reached by a
# phase would block (phase 4 records its drags through a QDrag subclass that
# never calls exec - this is the backstop). Older Qt ignores the variable.
os.environ.setdefault("QT_QPA_OFFSCREEN_NO_DND", "1")
sys.path.insert(0, REPO)

from PySide6.QtWidgets import (QApplication, QComboBox, QHBoxLayout, QLabel,
                               QLineEdit, QPlainTextEdit)
from PySide6.QtCore import QTimer, QCoreApplication

def settings_row(name):
    """The Settings tab's named row order — the position checks assert
    through it, so a widget placed with a hardcoded index (bypassing the
    registrar) fails the suite. Imported LATE on purpose: zxnu_config
    resolves its data root / cfg path at IMPORT time from sys.argv[0]
    (see find_hdfmonkey's CRITICAL note), so importing any zxnu module at
    this module's top level freezes the cfg onto tests/ before the phases
    point argv at the scratch copy — every phase then reads defaults and
    saves into the void (CI run 31783370146). By the time a phase calls
    this, the app import machinery has already cached the module with the
    right argv."""
    from zxnu_settings_pane import settings_grid_row
    return settings_grid_row(name)


def settings_group(name):
    """The group box key a Settings row lives in, "" for the main grid
    (9.7.63: the MAME, CSpect and RS232 ESP rows sit in group boxes with
    grids of their own). Late import, as above."""
    from zxnu_settings_pane import settings_grid_group
    return settings_grid_group(name)


def settings_anchor(group):
    """The main-grid row a group box occupies."""
    from zxnu_settings_pane import settings_group_anchor_row
    return settings_group_anchor_row(group)


def sref(name, col):
    """Where a named Settings row's widget must sit: (grid key, row, col) -
    the row being the one IN its grid. Compared with settings_pos(), so a
    widget placed on the raw main grid under a grouped name (a small
    main-grid row that would still equal its in-group index) fails."""
    return (settings_group(name), settings_row(name), col)


def settings_pos(win, w):
    """(grid key, row, col) of a widget among the Settings grids (the main
    one under "" and one per group box), or None when no grid holds it."""
    for key, grid in win._settings_grids.items():
        i = grid.indexOf(w)
        if i >= 0:
            return (key,) + tuple(grid.getItemPosition(i)[:2])
    return None


FAILURES = []
def check(label, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + label + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILURES.append(label)

def wait_until(cond, timeout=60.0, what=""):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QCoreApplication.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    print(f"TIMEOUT waiting for: {what}")
    return False

def cfg_lines():
    with open(CFG, encoding="utf-8") as f:
        return f.read().splitlines()

def recent_log(win, needle, n=10):
    return any(needle in win.listWidgetLog.item(i).text()
               for i in range(min(n, win.listWidgetLog.count())))

def find_win():
    for w in QApplication.instance().topLevelWidgets():
        if w.__class__.__name__ == "MainWindow":
            return w
    return None

def inspect_phase1():
    app = QApplication.instance()
    win = find_win()
    check("MainWindow found", win is not None)
    if win is None:
        app.quit(); return

    # Let the background emulator/hdfmonkey scan finish first: its callback
    # re-runs load_image once, which would otherwise race the checks below.
    wait_until(lambda: not getattr(win, "_emulator_scan_pending", False),
               what="emulator scan settled")

    # ---- layout ---------------------------------------------------------
    from zxnu_pathhistorycombo import FolderHistoryCombo
    # 9.7.22: a history combo, not a plain line edit. Both construction
    # properties are load-bearing and neither is visible on screen, so they
    # are pinned here: NoInsert is what stops QComboBox appending the typed
    # text as a row of its own every time Enter commits a path.
    check("local box is a FolderHistoryCombo",
          isinstance(win.local_file_explorer_path, FolderHistoryCombo))
    check("local box is editable and never self-inserts",
          win.local_file_explorer_path.isEditable()
          and win.local_file_explorer_path.insertPolicy()
          == QComboBox.InsertPolicy.NoInsert,
          str(win.local_file_explorer_path.insertPolicy()))
    check("image box is QLineEdit", isinstance(win.diskimageexplorerpathinput, QLineEdit))
    check("image label text", win.diskimageexplorerlabel.text() == "Disk Image Explorer: ",
          win.diskimageexplorerlabel.text())
    grid = win.sdcard_explorer_grid
    def pos(widget):
        i = grid.indexOf(widget)
        return None if i < 0 else grid.getItemPosition(i)[:2]
    # The Remote Explorer mirroring (9.5.19): nav bars above the trees.
    # The path boxes sat BELOW the trees until 9.7.73; they are each
    # side's first row now, and the image buttons ride in that row.
    # 9.7.2: the local column is ONE widget on the left of a horizontal
    # splitter (nav bar / tree row / path row stacked), and the image side
    # keeps the grid, re-indexed - column 0 the transfer buttons, column 1
    # the image widgets - so the two explorers' split is draggable.
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QSplitter
    _lcol = win.sdcard_explorer.local_column.layout()
    # 9.7.73: the PATH rows moved from under the trees to the top of each
    # side, right under the image row; the nav bars follow them.
    check("local nav bar is the left column's second row", _lcol.indexOf(win.local_nav_row_container) == 1, str(_lcol.indexOf(win.local_nav_row_container)))
    check("image nav bar at image-side grid (1,1)", pos(win.image_nav_row_container) == (1, 1), str(pos(win.image_nav_row_container)))
    _hs = getattr(win, "sdcard_hsplitter", None)
    check("SD Card local | image splitter exists", isinstance(_hs, QSplitter))
    if _hs is not None:
        check("SD Card split is horizontal", _hs.orientation() == Qt.Horizontal)
        check("SD Card split holds the local column and the image side",
              _hs.count() == 2 and _hs.widget(0) is win.sdcard_explorer.local_column
              and _hs.widget(1) is win.sdcard_explorer.image_side)
        check("transfer buttons at image-side grid (2,0), beside the tree",
              pos(win.centralbuttonscontainer) == (2, 0)
              and pos(win.sdcard_explorer.image_explorer_container) == (2, 1)
              and grid.rowStretch(2) == 1 and grid.rowStretch(1) == 0,
              str(pos(win.centralbuttonscontainer)))
        # Restored from the cfg (520,680 -> 43% left): compare the RATIO,
        # QSplitter rescales requested sizes to the actual width.
        wait_until(lambda: sum(_hs.sizes()) > 0 and _hs.handle(1).width() > 0, 10, "SD Card split laid out")
        _sz = _hs.sizes(); _ratio = (_sz[0] / float(sum(_sz))) if sum(_sz) else 0
        check("SD Card split restores its saved position on startup", abs(_ratio - 520 / 1200.0) < 0.08, str(_sz))
        # The caption keeps its text when there is room and clips when the
        # splitter squeezes the row - it must never resolve to 0px (review).
        _cap = win.sdcard_explorer.diskimageexplorerlabel
        _row = win.sdcard_explorer.image_path_row_container
        _row.resize(1200, 30); _row.layout().activate(); QApplication.processEvents()
        _wide = _cap.width()
        check("the Disk Image Explorer caption shows its text when there is room",
              _wide >= _cap.sizeHint().width() - 2 and _wide > 60, f"{_wide}px, hint {_cap.sizeHint().width()}px")
        # A layout-managed row cannot be resized below its minimum from a
        # test, so measure the minimum itself: the caption must add a pixel
        # to it (its explicit minimum), never its text width.
        _lay = _row.layout()
        _others = sum(_lay.itemAt(i).minimumSize().width() for i in range(_lay.count())
                      if _lay.itemAt(i).widget() is not _cap)
        _m = _lay.contentsMargins()
        _share = (_lay.minimumSize().width() - _others - _m.left() - _m.right()
                  - max(_lay.spacing(), 0) * (_lay.count() - 1))
        check("...but never holds the row open: its share of the row minimum is a pixel, not the text",
              _cap.minimumWidth() == 1 and _share <= 40 < _cap.sizeHint().width(),
              f"share {_share}px, hint {_cap.sizeHint().width()}px")
        check("SD Card split handle is a thin bar, not a square", 1 <= _hs.handle(1).width() <= 12, str(_hs.handle(1).width()))
        _hs.splitterMoved.emit(123, 1)          # what a real drag emits
        check("dragging the SD Card split persists it to the cfg",
              wait_until(lambda: any(l.startswith("sdcard_hsplitter_sizes=") for l in cfg_lines()),
                         3, "the debounced splitter save"),
              str([l for l in cfg_lines() if "splitter" in l]))
    # ONE ROW PER PANE (9.7.33). The drive combo and both filter boxes used
    # to sit on horizontal2, a full-width form row above the splitter, so
    # the tab spent two rows on one row of controls. Pinning indices 0 and 1
    # alone - which is all this used to do - would let the whole moved bar
    # ship untested, the same hole the path row's check below names.
    _lnav = win.local_nav_row_container.layout()
    _lorder = [_lnav.indexOf(w) for w in (win.local_explorer_up_button,
                                          win.local_explorer_refresh_button,
                                          win.zx_next_unite_diskdrive,
                                          win.filterlabel,
                                          win.filtertext)]
    # The drive combo is Windows-only and is simply not built elsewhere, so
    # it reports -1 there; every other item must be present and in order.
    check("local nav = Up|Refresh|drive|Search:|filter, in that order",
          _lorder[0] == 0 and _lorder[1] == 1
          and (_lorder[2] == -1 or _lorder[2] == 2)
          and _lorder[3] > _lorder[1] and _lorder[4] > _lorder[3],
          str(_lorder))
    # The box takes the slack and the row keeps a trailing stretch - without
    # one Qt hands the slack to the widgets and the combo and label balloon.
    check("local filter box owns the row's slack, with a stretch behind it",
          _lnav.stretch(_lorder[4]) == 3
          and _lnav.count() == _lorder[4] + 2
          and _lnav.itemAt(_lnav.count() - 1).widget() is None,
          "stretch=%d count=%d" % (_lnav.stretch(_lorder[4]), _lnav.count()))
    _inav = win.image_nav_row_container.layout()
    _iorder = [_inav.indexOf(w) for w in (win.image_explorer_up_button,
                                          win.image_explorer_refresh_button,
                                          win.image_filterlabel,
                                          win.image_filtertext)]
    check("image nav = Up|Refresh|...|Filter:|filter, in that order",
          _iorder[0] == 0 and _iorder[1] == 1
          and _iorder[2] > _iorder[1] and _iorder[3] == _iorder[2] + 1,
          str(_iorder))
    # Its stretch sits BEFORE the label, which is what keeps this box hard
    # right over the image explorer, where it has always been.
    check("image filter is right-anchored by a stretch before it",
          _inav.itemAt(_iorder[2] - 1).widget() is None,
          str(_iorder))
    # A MAXIMUM AND NO MINIMUM on both boxes. Inside the splitter a minimum
    # is added straight onto the pane's floor, and setChildrenCollapsible
    # (False) then makes the saved split unrestorable - measured, the local
    # pane's floor went 358 -> 684 with the old min+max pair.
    check("neither filter box sets a width FLOOR inside the splitter",
          win.filtertext.minimumWidth() == 0
          and win.image_filtertext.minimumWidth() == 0
          and win.filtertext.maximumWidth() > 0
          and win.image_filtertext.maximumWidth()
          == win.filtertext.maximumWidth(),
          "%d/%d" % (win.filtertext.minimumWidth(),
                     win.image_filtertext.minimumWidth()))
    check("local path row tops the left column", _lcol.indexOf(win.local_path_row_container) == 0, str(_lcol.indexOf(win.local_path_row_container)))
    check("image path row at image-side grid (0,1)", pos(win.image_path_row_container) == (0, 1), str(pos(win.image_path_row_container)))
    _lrow = win.local_path_row_container.layout()
    # The index check alone PASSES with the button appended, which would
    # ship it untested - so it is named, and the stretch pair with it
    # (mirroring the image row's own check below).
    check("local path row = label|path box|clear button",
          _lrow.indexOf(win.localexplorerlabel) == 0
          and _lrow.indexOf(win.local_file_explorer_path) == 1
          and _lrow.indexOf(win.local_path_clear) == 2,
          f"{_lrow.indexOf(win.localexplorerlabel)}/"
          f"{_lrow.indexOf(win.local_file_explorer_path)}/"
          f"{_lrow.indexOf(win.local_path_clear)}")
    check("local path box owns the row's slack (stretch 1, clear 0)",
          _lrow.stretch(1) == 1 and _lrow.stretch(2) == 0,
          f"{_lrow.stretch(1)}/{_lrow.stretch(2)}")
    check("local label text", win.localexplorerlabel.text() == "Local path: ",
          win.localexplorerlabel.text())
    _irow = win.image_path_row_container.layout()
    check("image path row = label|path box|buttons (one bottom row)",
          _irow.indexOf(win.diskimageexplorerlabel) == 0
          and _irow.indexOf(win.diskimageexplorerpathinput) == 1
          and _irow.indexOf(win.imageexplorerbuttonscontainer) == 2)
    check("path box owns the row's slack (stretch 1, buttons 0)",
          _irow.stretch(1) == 1 and _irow.stretch(2) == 0,
          f"{_irow.stretch(1)}/{_irow.stretch(2)}")
    check("buttons keep natural width (no 190px minimum)",
          win.button_new_folder.minimumWidth() < 100
          and win.button_rename.minimumWidth() < 100
          and win.button_delete_files.minimumWidth() < 100)
    check("button cluster flush against the box (no spacer labels, no margins)",
          win.imageexplorerbuttons.indexOf(win.hiddenspacelabel1) == -1
          and win.imageexplorerbuttons.indexOf(win.hiddenspacelabel2) == -1
          and win.imageexplorerbuttons.contentsMargins().left() == 0)
    # The local tree shares its grid cell with the emulator strip (9.5.30),
    # so the CONTAINER is what sits at (1,0) now - same cell, same column
    # stretch, one row inside it.
    _pane = win.sdcard_explorer
    check("local explorer row is the left column's last (stretch) row",
          _pane.local_column.layout().indexOf(_pane.local_tree_row_container) == 2,
          str(_pane.local_column.layout().indexOf(_pane.local_tree_row_container)))
    _ltree = _pane.local_tree_row_container.layout()
    check("local tree row = emulator strip|tree (strip on the OUTER edge)",
          _ltree.indexOf(_pane.local_emulator_strip) == 0
          and _ltree.indexOf(win.treeview) == 1,
          f"{_ltree.indexOf(_pane.local_emulator_strip)}"
          f"/{_ltree.indexOf(win.treeview)}")
    check("the tree owns the row's slack, the strip keeps its width",
          _ltree.stretch(0) == 0 and _ltree.stretch(1) == 1,
          f"{_ltree.stretch(0)}/{_ltree.stretch(1)}")

    # ---- emulator strip (9.5.30) -------------------------------------------
    # The NextSync tab's Remote Explorer strip, mirrored onto this pane: one
    # tab per INSTALLED emulator, a click launching it exactly as this tab's
    # own Launch button does, and NO strip at all when nothing is installed
    # (hidden, so a machine without an emulator loses no width). isHidden()
    # rather than isVisible(): the answer must not depend on which tab
    # happens to be showing while the suite runs.
    _found, _launched = [], []
    _saved_launchers = _pane._emulator_launchers
    _pane._emulator_launchers = lambda: [
        (n, (lambda name=n: _launched.append(name))) for n in _found]
    _pane.refresh_emulator_strip()
    check("emulator strip hidden while nothing is installed",
          _pane.local_emulator_strip.isHidden() and not _pane._emulator_tabs)
    _found.extend(["Mame", "CSpect"])
    _pane.refresh_emulator_strip()
    check("a tab per detected emulator, same order as the Remote Explorer",
          [t._text for t in _pane._emulator_tabs] == ["Mame", "CSpect"],
          str([t._text for t in _pane._emulator_tabs]))
    check("and the strip shows once there is something to launch",
          not _pane.local_emulator_strip.isHidden())
    _pane._emulator_tabs[0]._on_click()
    QApplication.processEvents()          # the launch is deferred by a timer
    check("clicking a tab launches THAT emulator, with no arguments",
          _launched == ["Mame"], str(_launched))
    _found.clear()
    _pane.refresh_emulator_strip()
    check("the strip retires when the last emulator goes",
          _pane.local_emulator_strip.isHidden() and not _pane._emulator_tabs)
    _pane._emulator_launchers = lambda: 1 / 0
    _pane.refresh_emulator_strip()
    check("a broken detection hook leaves the strip empty, not crashed",
          not _pane._emulator_tabs)
    _pane._emulator_launchers = _saved_launchers
    _pane.refresh_emulator_strip()

    # ---- hovering a GREYED launch surface re-checks its image (9.7.2) ----
    # The busy verdict is a cache; an emulator killed from outside leaves
    # it stale. Pointing at a greyed tab (or a disabled Launch button)
    # asks the host to re-probe THAT emulator - deferred, so a rebuild of
    # the strip never happens from inside the tab's own event. A working
    # tab and an enabled button ask nothing.
    from PySide6.QtCore import QEvent as _QEvent, QPointF as _QPointF
    from PySide6.QtGui import QEnterEvent as _QEnterEvent
    _rechecks = []
    _saved_recheck = win._recheck_emulator_launchability
    win._recheck_emulator_launchability = lambda n=None: _rechecks.append(n)
    _pane._emulator_launchers = lambda: [("Mame", lambda: None, "busy"),
                                         ("CSpect", lambda: None, "")]
    _pane.refresh_emulator_strip()
    _busy_tab, _free_tab = _pane._emulator_tabs

    def _enter(w):
        QApplication.sendEvent(w, _QEnterEvent(_QPointF(3, 3), _QPointF(3, 3), _QPointF(3, 3)))
        QApplication.processEvents()          # the re-check is deferred
    check("a busy emulator's tab is greyed, a free one is not",
          _busy_tab._blocked and not _free_tab._blocked)
    _enter(_free_tab)
    check("hovering a working tab asks nothing", _rechecks == [], str(_rechecks))
    _enter(_busy_tab)
    check("hovering a greyed tab re-checks THAT emulator", _rechecks == ["Mame"], str(_rechecks))
    check("both Launch buttons carry the hover re-check filter",
          set(getattr(win, "_launch_hover_filters", {}) or {}) == {"button_start_mame", "button_start_cspect"},
          str(sorted(getattr(win, "_launch_hover_filters", {}) or {})))
    _mame_was = win.button_start_mame.isEnabled()
    win.button_start_mame.setEnabled(False)
    _rechecks.clear()
    QApplication.sendEvent(win.button_start_mame, _QEvent(_QEvent.Type.Enter))
    QApplication.processEvents()
    check("hovering the greyed Launch Mame button re-checks MAME", _rechecks == ["MAME"], str(_rechecks))
    win.button_start_mame.setEnabled(True)
    _rechecks.clear()
    QApplication.sendEvent(win.button_start_mame, _QEvent(_QEvent.Type.Enter))
    QApplication.processEvents()
    check("an enabled Launch button does not re-check", _rechecks == [], str(_rechecks))
    win.button_start_mame.setEnabled(_mame_was)
    win._recheck_emulator_launchability = _saved_recheck
    _pane._emulator_launchers = _saved_launchers
    _pane.refresh_emulator_strip()

    # Both strips are drawn from ONE list, so they can never disagree.
    check("the host refreshes BOTH strips from one entry point",
          callable(getattr(win, "_refresh_emulator_strips", None)))

    # ---- per-emulator colour (9.6.0) --------------------------------------
    # The request was explicit that the three surfaces agree: the colour
    # picked for CSpect on the SD Card strip is the colour the Remote
    # Explorer's strip AND "Launch CSpect" wear. One host map, keyed by the
    # emulator rather than the label, persisted to hdfg.cfg.
    win.set_emulator_color("CSpect", "#33cc55")
    check("the picked colour is readable back under EVERY label that "
          "emulator wears",
          win.emulator_color_for("CSpect")
          == win.emulator_color_for("🕹  Launch CSpect") == "#33cc55",
          f"{win.emulator_color_for('CSpect')!r} / "
          f"{win.emulator_color_for('🕹  Launch CSpect')!r}")
    check("the Launch button is painted with it",
          "#33cc55" in win.button_start_cspect.styleSheet(),
          win.button_start_cspect.styleSheet()[:90])
    check("the other emulator is left on the app theme",
          win.button_start_mame.styleSheet() == "",
          win.button_start_mame.styleSheet()[:90])
    check("the SD Card strip reads the same map",
          _pane._emulator_color("CSpect") is not None
          and _pane._emulator_color("CSpect").name() == "#33cc55"
          and _pane._emulator_color("Mame") is None)
    check("and it reached hdfg.cfg",
          any(ln.startswith("emulator_colors=") and "#33cc55" in ln
              for ln in cfg_lines()),
          str([ln for ln in cfg_lines() if ln.startswith("emulator_colors=")]))
    win.set_emulator_color("CSpect", "")
    check("resetting puts the button back on the app theme and forgets it",
          win.button_start_cspect.styleSheet() == ""
          and win.emulator_color_for("CSpect") is None)
    check("image explorer at image-side grid (2,1)", pos(win.image_explorer_container) == (2, 1), str(pos(win.image_explorer_container)))
    check("button cluster no longer a grid row of its own",
          pos(win.imageexplorerbuttonscontainer) is None,
          str(pos(win.imageexplorerbuttonscontainer)))
    # The 'top row' this used to guard (horizontal2) no longer exists: its
    # last three occupants moved into the two nav rows at 9.7.33 and the
    # layout went with them. Keeping the check would have been worse than
    # useless - dereferencing the dead attribute raises inside a QTimer slot,
    # where Qt PRINTS the traceback and swallows it, so exec() never returns
    # and the phase hangs to the runner's timeout instead of failing.
    check("the two-row top bar is gone", not hasattr(win, "horizontal2"))
    check("no old attribute left", not hasattr(win, "diskimageexplorerlabelpath"))

    def view_dir():
        return win.model.filePath(win.proxy_model.mapToSource(win.treeview.rootIndex()))

    # ---- local box ---------------------------------------------------------
    check("local box seeded with drive root",
          win.local_file_explorer_path.text() == view_dir() and len(win.local_file_explorer_path.text()) >= 2,
          win.local_file_explorer_path.text())
    check("image box says load an image",
          win.diskimageexplorerpathinput.text() == "Please load an image.",
          win.diskimageexplorerpathinput.text())

    win.diskimageexplorerpathinput.setText("/games")
    win.diskimageexplorerpathinput.editingFinished.emit()
    QCoreApplication.processEvents()
    check("image box edit without image restores advisory",
          win.diskimageexplorerpathinput.text() == "Please load an image.",
          win.diskimageexplorerpathinput.text())

    win.local_file_explorer_path.setText(PASTE_SUB)
    win.local_file_explorer_path.editingFinished.emit()
    QCoreApplication.processEvents()
    want = PASTE_SUB.replace("\\", "/")
    check("paste folder navigates explorer", view_dir() == want, view_dir())
    check("paste folder updates box", win.local_file_explorer_path.text() == want,
          win.local_file_explorer_path.text())
    check("drive selector matches", win.zx_next_unite_diskdrive.currentText()[:1].upper() == want[0].upper(),
          win.zx_next_unite_diskdrive.currentText())

    win.local_file_explorer_path.setText(PASTE_FILE)
    win.local_file_explorer_path.editingFinished.emit()
    QCoreApplication.processEvents()
    check("paste file lands on parent folder", view_dir() == want, view_dir())

    _before = win.local_file_explorer_path.count()
    win.local_file_explorer_path.setText(r"Q:\definitely_not_there_xyz")
    win.local_file_explorer_path.editingFinished.emit()
    # A path that does not exist is never remembered - and NoInsert is what
    # stops QComboBox remembering it behind our back on the Enter key.
    check("a bogus path adds no history entry",
          win.local_file_explorer_path.count() == _before,
          f"{_before} -> {win.local_file_explorer_path.count()}")
    QCoreApplication.processEvents()
    check("invalid path restores box", win.local_file_explorer_path.text() == want,
          win.local_file_explorer_path.text())
    check("invalid path leaves explorer put", view_dir() == want, view_dir())

    # ---- image box e2e ----------------------------------------------------
    win.imageinput.setCurrentText(HDF)
    win.imageinput.lineEdit().returnPressed.emit()
    ok = wait_until(lambda: win.diskimageexplorerpathinput.text() == "/",
                    what="image load -> path box '/'")
    check("image loaded, box shows /", ok, win.diskimageexplorerpathinput.text())

    # The usage gauge under the image explorer measures the FAT volume INSIDE
    # the .hdf. It used to read the RS-IDE header as the MBR and said "No
    # image loaded" under this very listing, for every .hdf there was. The
    # image is `hdfmonkey create ... 64M`: an MBR partition at sector 63.
    import re as _re
    _gauge = win.image_usage_gauge
    ok = wait_until(lambda: _gauge.format().endswith("% used"),
                    what="usage gauge measures the .hdf")
    check("usage gauge measures the loaded .hdf", ok,
          f"{_gauge.format()!r} / {_gauge.toolTip()!r}")
    _m = _re.search(r"(\d+) MB used / (\d+) MB total", _gauge.toolTip())
    check("usage gauge reports the 64 MB volume",
          bool(_m) and 56 <= int(_m.group(2)) <= 64, _gauge.toolTip())

    # The real re-check (9.7.2): a stale BUSY verdict on the selected image
    # greys MAME; the hover re-probe finds the file free, clears it and
    # re-gates (True); asked again with nothing changed it does nothing
    # (False). The clock is reset between calls: hovers are throttled.
    from zxnu_config import IMAGE_WRITE_BUSY as _BUSY
    _img_key = win._image_state_key(win.imageinput.currentText())
    win._image_write_state[_img_key] = _BUSY
    check("a cached BUSY verdict greys MAME", bool(win._image_busy_reason("MAME")))
    # While a load holds every SD Card control, a hover must not re-gate:
    # the buttons are grey for the lock's sake, not the verdict's (review).
    win._sdcard_controls_locked = True
    win._launch_recheck_clock = 0.0
    check("hover re-check: skipped while the SD Card controls are locked",
          win._recheck_emulator_launchability("Mame") is False
          and win._image_write_state.get(_img_key) == _BUSY)
    win._sdcard_controls_locked = False
    win._launch_recheck_clock = 0.0
    check("hover re-check: a free file clears the stale verdict and re-gates",
          win._recheck_emulator_launchability("Mame") is True
          and not win._image_busy_reason("MAME"),
          str(win._image_busy_reason("MAME")))
    win._launch_recheck_clock = 0.0
    check("hover re-check: an unchanged verdict does not re-gate",
          win._recheck_emulator_launchability("Mame") is False)
    check("hover re-check: throttled within half a second",
          win._recheck_emulator_launchability("Mame") is False)

    if ok:
        # The image explorer is FLAT since 9.7.73: it shows one folder, and
        # the folder on show - not the selection - is the target.
        def _img_dir():
            return win.sdcard_explorer.image_dest_dir()

        def _img_rows():
            _r = win.image_treeview.rootIndex()
            return [win.image_model.index(r, 0, _r).data()
                    for r in range(win.image_model.rowCount(_r))
                    if not win.image_treeview.isRowHidden(r, _r)]

        check("image explorer: no expand arrows, not expandable",
              not win.image_treeview.rootIsDecorated()
              and not win.image_treeview.itemsExpandable())
        check("image explorer at the root: no '..' row",
              ".." not in _img_rows() and "games" in _img_rows(), str(_img_rows()))
        win.diskimageexplorerpathinput.setText("/games/sub")
        win.diskimageexplorerpathinput.editingFinished.emit()
        ok2 = wait_until(lambda: _img_dir() == "/games/sub",
                         what="navigate to /games/sub")
        check("navigate to nested image folder", ok2, _img_dir())
        check("box shows nested folder", win.diskimageexplorerpathinput.text() == "/games/sub",
              win.diskimageexplorerpathinput.text())
        check("the view shows that folder alone: '..' first, then its rows",
              win.image_treeview.rootIndex().isValid()
              and _img_rows()[:1] == [".."] and "hello.txt" in _img_rows()
              and "games" not in _img_rows(), str(_img_rows()))
        check("arriving in a folder selects nothing",
              win.image_selected_path == "" and not win.image_selected_paths,
              win.image_selected_path)

        win.diskimageexplorerpathinput.setText("/games/sub/hello.txt")
        win.diskimageexplorerpathinput.editingFinished.emit()
        ok3 = wait_until(lambda: win.image_selected_path == "/games/sub/hello.txt",
                         what="navigate to file in image")
        check("navigate to file selects it", ok3, win.image_selected_path)
        check("box shows file's folder", win.diskimageexplorerpathinput.text() == "/games/sub",
              win.diskimageexplorerpathinput.text())

        win.diskimageexplorerpathinput.setText("/")
        win.diskimageexplorerpathinput.editingFinished.emit()
        ok4 = wait_until(lambda: win.image_selected_path == "" and win.diskimageexplorerpathinput.text() == "/",
                         what="navigate back to image root")
        check("root path clears selection", ok4,
              f"sel={win.image_selected_path!r} box={win.diskimageexplorerpathinput.text()!r}")

        win.diskimageexplorerpathinput.setText("/nope")
        win.diskimageexplorerpathinput.editingFinished.emit()
        ok5 = wait_until(lambda: recent_log(win, "Image path not found: /nope"),
                         timeout=15.0, what="unknown-path advisory in log")
        check("unknown image path logs advisory", ok5)
        check("unknown image path restores box", win.diskimageexplorerpathinput.text() == "/",
              win.diskimageexplorerpathinput.text())

        # ---- persistence -------------------------------------------------
        win.diskimageexplorerpathinput.setText("/games/sub")
        win.diskimageexplorerpathinput.editingFinished.emit()
        ok6 = wait_until(lambda: _img_dir() == "/games/sub",
                         what="re-navigate for persistence")
        check("re-navigate for persistence", ok6, _img_dir())
        check("image path persisted to cfg", "image_explorerpath=/games/sub" in cfg_lines(),
              str([l for l in cfg_lines() if l.startswith("image_explorerpath")]))

        # ---- Up / Refresh buttons (enabled now that an image is loaded) ----
        check("buttons enabled with image loaded",
              win.local_explorer_up_button.isEnabled()
              and win.local_explorer_refresh_button.isEnabled()
              and win.image_explorer_up_button.isEnabled()
              and win.image_explorer_refresh_button.isEnabled())

        win.local_explorer_up_button.click()
        QCoreApplication.processEvents()
        parent1 = os.path.dirname(PASTE_SUB).replace("\\", "/")
        check("local Up navigates to parent", view_dir() == parent1, view_dir())
        check("local Up updates box", win.local_file_explorer_path.text() == parent1,
              win.local_file_explorer_path.text())
        check("local Up persists to cfg",
              any(l.startswith("explorerpath=") and l.rstrip("/").endswith("pastedir") for l in cfg_lines()),
              str([l for l in cfg_lines() if l.startswith("explorerpath")]))
        win.local_explorer_refresh_button.click()
        QCoreApplication.processEvents()
        check("local Refresh keeps folder", view_dir() == parent1, view_dir())

        # TYPING a filter that matches nothing - not Refresh - was the bug.
        # The pane re-roots through the proxy, and mapFromSource on a FILTERED
        # proxy is invalid whenever the displayed folder's own name does not
        # match (and nothing inside it does either), so the root index died
        # the moment the filter applied and the pane lost its folder. Refresh
        # then had nothing to restore, because local_current_view_dir() was
        # already empty. The proxy KEEPS the displayed folder now
        # (DotDotFirstProxyModel.set_keep_path), so the view never moves.
        win.filtertext.setText("zzz-no-such-name")
        QCoreApplication.processEvents()
        check("typing a filter that matches nothing keeps the folder",
              view_dir() == parent1, view_dir())
        check("...and the tree is still rooted on a valid index",
              win.treeview.rootIndex().isValid())
        # Everything INSIDE it is still filtered - the folder is exempt, its
        # contents are not. The ".." row is always shown (it is how you go up),
        # and whether QFileSystemModel has produced it yet varies, so count
        # only the rows that are not it.
        def _shown_rows():
            _p, _r = win.proxy_model, win.treeview.rootIndex()
            _names = [win.model.fileName(_p.mapToSource(_p.index(_i, 0, _r)))
                      for _i in range(_p.rowCount(_r))]
            return [_n for _n in _names if _n != ".."]
        check("...while its contents are still filtered away",
              not _shown_rows(), str(_shown_rows()))
        win.local_explorer_refresh_button.click()
        QCoreApplication.processEvents()
        check("local Refresh keeps the folder with a filter on",
              view_dir() == parent1, view_dir())
        check("local Refresh keeps the filter itself",
              win.filtertext.text() == "zzz-no-such-name", win.filtertext.text())
        # Clearing the filter must bring the contents back. This is what made
        # the old behaviour unrecoverable: a root index that has ceased to
        # exist cannot be restored by clearing the filter, so the folder was
        # gone until the user navigated to it by hand.
        win.filtertext.setText("")
        QCoreApplication.processEvents()
        check("clearing the filter leaves the pane on the same folder",
              view_dir() == parent1, view_dir())
        check("...with its contents back", bool(_shown_rows()),
              str(_shown_rows()))
        QCoreApplication.processEvents()

        win.image_explorer_refresh_button.click()
        QCoreApplication.processEvents()
        ok7 = wait_until(lambda: _img_dir() == "/games/sub"
                         and win.diskimageexplorerpathinput.text() == "/games/sub"
                         and "hello.txt" in _img_rows(),
                         timeout=15, what="image Refresh keeps the folder on show")
        check("image Refresh keeps the folder on show", ok7,
              f"dir={_img_dir()!r} box={win.diskimageexplorerpathinput.text()!r} rows={_img_rows()!r}")
        check("...with its '..' row back first, once",
              _img_rows()[:1] == [".."] and _img_rows().count("..") == 1, str(_img_rows()))

        # A re-listing of a folder ABOVE the one on show frees its item: the
        # view must walk back down to it rather than stay on the root.
        win.sdcard_explorer.image_reload_dir("/")
        ok7b = wait_until(lambda: _img_dir() == "/games/sub"
                          and win.image_treeview.rootIndex().isValid()
                          and "hello.txt" in _img_rows(),
                          timeout=20, what="back on /games/sub after a root re-listing")
        check("a root re-listing comes back to the folder on show", ok7b,
              f"dir={_img_dir()!r} rows={_img_rows()!r}")
        win.sdcard_explorer.image_reload_dir("/games")
        ok7c = wait_until(lambda: _img_dir() == "/games/sub"
                          and win.image_treeview.rootIndex().isValid()
                          and "hello.txt" in _img_rows(),
                          timeout=20, what="back on /games/sub after its parent's re-listing")
        check("...and so does a re-listing of its parent", ok7c,
              f"dir={_img_dir()!r} rows={_img_rows()!r}")

        # The filter works on the folder on show, a folder matched by its own
        # row like any file (what is inside it is not on screen), and it
        # survives a re-listing: rows come back visible from a refill, so the
        # listing re-applies it.
        win.image_filtertext.setText("zzz-matches-nothing-visible")
        QCoreApplication.processEvents()
        check("a filter matching nothing leaves only '..'", _img_rows() == [".."],
              str(_img_rows()))
        _relisted = []

        def _on_rows(*_a):
            _relisted.append(1)
        win.image_model.rowsInserted.connect(_on_rows)
        win.image_explorer_refresh_button.click()
        wait_until(lambda: len(_relisted) >= 2, timeout=15,
                   what="the folder re-listed under a filter")
        QCoreApplication.processEvents()
        win.image_model.rowsInserted.disconnect(_on_rows)
        ok7d = wait_until(lambda: _img_rows() == [".."] and _img_dir() == "/games/sub",
                          timeout=15, what="filtered Refresh")
        check("a Refresh under that filter still shows only '..'", ok7d, str(_img_rows()))
        win.image_filtertext.setText("HELLO")
        QCoreApplication.processEvents()
        check("the filter is case-blind and matches the row's name",
              _img_rows() == ["..", "hello.txt"], str(_img_rows()))
        win.image_filtertext.setText("")
        QCoreApplication.processEvents()
        check("clearing the filter gives the rows back", "hello.txt" in _img_rows(),
              str(_img_rows()))

        # A row the filter hides must stop being a TARGET. This tree filters
        # in the VIEW (setRowHidden), and hiding a row does NOT deselect it,
        # so a file taken off screen was still handed to Delete, Download and
        # drag-out - destroying or copying something the user cannot see.
        # tests/test_image_filter_selection.py covers the rule in full and
        # headlessly (CI cannot run this phase); this is the same invariant
        # end to end, which is what proves the pane's own widgets are wired
        # to it.
        from zxnu_sdcard_explorer import IMG_PATH_ROLE as _PATHROLE

        def _image_index_for(path):
            out = []

            def walk(item):
                for r in range(item.rowCount()):
                    child = item.child(r, 0)
                    if child is None:
                        continue
                    if (child.data(_PATHROLE) or "") == path:
                        out.append(child.index())
                    walk(child)
            walk(win.image_model.invisibleRootItem())
            return out[0] if out else None

        win.diskimageexplorerpathinput.setText("/games/sub/hello.txt")
        win.diskimageexplorerpathinput.editingFinished.emit()
        _okf = wait_until(
            lambda: win.image_selected_path == "/games/sub/hello.txt",
            what="select the nested file for the filter check")
        check("premise: the nested file is the selected target", _okf,
              win.image_selected_path)
        _hello = _image_index_for("/games/sub/hello.txt")
        check("premise: its row is findable", _hello is not None)
        if _okf and _hello is not None:
            win.image_filtertext.setText("zzz-no-such-name")
            QCoreApplication.processEvents()
            check("a filtered-away file stops being a Delete/Download target",
                  win.image_selected_path != "/games/sub/hello.txt"
                  and all(p != "/games/sub/hello.txt"
                          for p, _d in win.image_selected_paths),
                  f"{win.image_selected_path!r} {win.image_selected_paths!r}")
            check("...and is deselected, not merely skipped",
                  not win.image_treeview.selectionModel().isSelected(_hello))
            win.image_filtertext.setText("")
            QCoreApplication.processEvents()
        # The Up checks below start from /games/sub.
        win.sdcard_explorer.image_navigate_to_path("/games/sub")
        wait_until(lambda: _img_dir() == "/games/sub",
                   timeout=15, what="on /games/sub before the Up checks")
        QCoreApplication.processEvents()

        win.image_explorer_up_button.click()
        ok8 = wait_until(lambda: _img_dir() == "/games",
                         timeout=15, what="image Up shows the parent")
        check("image Up shows the parent", ok8, _img_dir())
        check("image Up updates box", win.diskimageexplorerpathinput.text() == "/games",
              win.diskimageexplorerpathinput.text())
        check("image Up selects nothing (a selected row is what Delete acts on)",
              win.image_selected_path == "" and not win.image_selected_paths,
              win.image_selected_path)
        check("the parent's rows: '..' first, the folder left among them",
              _img_rows()[:1] == [".."] and "sub" in _img_rows(), str(_img_rows()))
        # Selecting a folder row does not move the target into it; a
        # double-click enters it, and one on '..' comes back.
        _sub = _image_index_for("/games/sub")
        win.image_treeview.setCurrentIndex(_sub)
        QCoreApplication.processEvents()
        check("a selected folder row is the selection, not the target",
              win.image_selected_path == "/games/sub" and _img_dir() == "/games",
              f"{win.image_selected_path!r} {_img_dir()!r}")
        win.image_treeview.doubleClicked.emit(_sub)
        ok8b = wait_until(lambda: _img_dir() == "/games/sub" and "hello.txt" in _img_rows(),
                          timeout=15, what="double-click enters the folder")
        check("a double-click on a folder enters it", ok8b, f"{_img_dir()!r} {_img_rows()!r}")
        win.image_treeview.doubleClicked.emit(
            win.image_model.index(0, 0, win.image_treeview.rootIndex()))
        ok8c = wait_until(lambda: _img_dir() == "/games", timeout=15,
                          what="double-click on '..' goes up")
        check("a double-click on '..' goes up", ok8c, _img_dir())

        win.image_explorer_up_button.click()
        ok9 = wait_until(lambda: win.image_selected_path == ""
                         and win.diskimageexplorerpathinput.text() == "/",
                         timeout=15, what="image Up back to root")
        check("image Up to root clears selection", ok9,
              f"sel={win.image_selected_path!r} box={win.diskimageexplorerpathinput.text()!r}")

        win.image_explorer_up_button.click()
        QCoreApplication.processEvents()
        check("image Up at root is a no-op",
              win.image_selected_path == "" and win.diskimageexplorerpathinput.text() == "/",
              win.diskimageexplorerpathinput.text())

        # ---- both transfer-arrow buttons move the WHOLE selection (9.7.42) --
        # Select two local files, press '->:': both must land in the image.
        # Then select both image entries, press ':<-': both must come back,
        # byte-identical. Each button opens a MODAL HdfProgressDialog (exec),
        # so click() returns only when its worker has finished. The buttons
        # used to read the single-row slots the click handlers fill (one row
        # of a multi-selection / the current row), so exactly one file moved;
        # tests/test_transfer_buttons.py pins the closures headlessly, this is
        # the same gesture through the real trees, hdfmonkey and image.
        from PySide6.QtCore import QItemSelectionModel as _QISM
        _SEL = _QISM.SelectionFlag.Select | _QISM.SelectionFlag.Rows
        XFER = os.path.join(SCRATCH, "xfer")
        os.makedirs(XFER, exist_ok=True)
        _payloads = {"one.nex": b"1" * 1500, "two.nex": b"22" * 1000}
        for _n, _p in _payloads.items():
            with open(os.path.join(XFER, _n), "wb") as _f:
                _f.write(_p)
        win.sdcard_explorer.local_navigate_to_dir(XFER.replace("\\", "/") + "/")

        def _local_rows_named(names):
            found = {}
            root = win.treeview.rootIndex()
            for r in range(win.proxy_model.rowCount(root)):
                ix = win.proxy_model.index(r, 0, root)
                nm = win.model.fileName(win.proxy_model.mapToSource(ix))
                if nm in names:
                    found[nm] = ix
            return found

        _okl = wait_until(lambda: len(_local_rows_named(set(_payloads))) == 2,
                          timeout=20, what="local tree lists the two files")
        check("premise: the local tree lists both files to upload", _okl)
        win.diskimageexplorerpathinput.setText("/games")
        win.diskimageexplorerpathinput.editingFinished.emit()
        _okg = wait_until(lambda: _img_dir() == "/games",
                          timeout=15, what="image target /games")
        check("premise: /games is the image target", _okg, _img_dir())
        if _okl and _okg:
            _lsm = win.treeview.selectionModel()
            _lsm.clearSelection()
            for ix in _local_rows_named(set(_payloads)).values():
                _lsm.select(ix, _SEL)
            QCoreApplication.processEvents()
            check("premise: two local rows are selected",
                  len(_lsm.selectedRows(0)) == 2, len(_lsm.selectedRows(0)))
            win.button_to_image.click()        # modal: returns when uploaded
            QCoreApplication.processEvents()
            _ls = subprocess.run([HDFMONKEY, "ls", HDF, "/games"],
                                 capture_output=True, text=True).stdout
            check("'->:' uploads BOTH selected files",
                  "one.nex" in _ls and "two.nex" in _ls, _ls)
            _oki = wait_until(lambda: all(_image_index_for(f"/games/{n}") is not None
                                          for n in _payloads),
                              timeout=20, what="image tree lists both uploads")
            check("the image tree lists both uploads after '->:'", _oki)
            check("'->:' released the SD Card buttons",
                  win.button_to_image.isEnabled() and win.button_to_disk.isEnabled())

            DOWN = os.path.join(SCRATCH, "xfer-down")
            os.makedirs(DOWN, exist_ok=True)
            # The destination rule: a selected local FOLDER is the target
            # itself, and a navigation records the rooted folder as the slot.
            win.sdcard_explorer.local_navigate_to_dir(DOWN.replace("\\", "/") + "/")
            if _oki:
                _ism = win.image_treeview.selectionModel()
                _ism.clearSelection()
                for n in _payloads:
                    _ism.select(_image_index_for(f"/games/{n}"), _SEL)
                QCoreApplication.processEvents()
                check("premise: the pane records both image rows as selected",
                      sorted(p for p, _d in win.image_selected_paths)
                      == ["/games/one.nex", "/games/two.nex"],
                      str(win.image_selected_paths))
                win.button_to_disk.click()     # modal: returns when downloaded
                QCoreApplication.processEvents()
                _got = sorted(os.listdir(DOWN))
                check("':<-' downloads BOTH selected entries",
                      _got == ["one.nex", "two.nex"], _got)
                check("...byte-identical to what was uploaded",
                      all(open(os.path.join(DOWN, n), "rb").read() == _payloads.get(n)
                          for n in _got) and bool(_got))
                check("':<-' released the SD Card buttons",
                      win.button_to_image.isEnabled() and win.button_to_disk.isEnabled())

            # Review (9.7.42): the selection model SURVIVES a re-root. After
            # navigating INTO a folder its own row is still selected - as the
            # undrawn root. The arrow must not upload that invisible row: the
            # legacy slot applies and the folder's CONTENTS go in, as before.
            _xfer_fwd = XFER.replace("\\", "/")
            win.sdcard_explorer.local_navigate_to_dir(SCRATCH.replace("\\", "/") + "/")
            _okp = wait_until(lambda: "xfer" in _local_rows_named({"xfer"}),
                              timeout=20, what="the parent lists the xfer folder")
            check("premise: the parent folder lists xfer", _okp)
            if _okp:
                _lsm = win.treeview.selectionModel()
                _lsm.clearSelection()
                _lsm.select(_local_rows_named({"xfer"})["xfer"], _SEL)
                win.sdcard_explorer.local_navigate_to_dir(_xfer_fwd + "/")
                QCoreApplication.processEvents()
                _stale = [win.model.filePath(win.proxy_model.mapToSource(ix))
                          for ix in _lsm.selectedRows(0)]
                check("premise: the navigated-into folder's row is still selected (undrawn root)",
                      any(p.rstrip("/").lower() == _xfer_fwd.lower() for p in _stale), _stale)
                # Ctrl+C in that state must not put the invisible row on the
                # clipboard (the same reader shape, the same stale selection).
                win._explorer_clipboard = None
                win._local_explorer_copy_selection("copy")
                check("Ctrl+C after navigating INTO a folder copies nothing",
                      not win._explorer_clipboard, str(win._explorer_clipboard))
                win.diskimageexplorerpathinput.setText("/games/sub")
                win.diskimageexplorerpathinput.editingFinished.emit()
                _oks = wait_until(lambda: _img_dir() == "/games/sub",
                                  timeout=15, what="image target /games/sub")
                check("premise: /games/sub is the image target", _oks, _img_dir())
                if _oks:
                    win.button_to_image.click()    # modal: returns when uploaded
                    QCoreApplication.processEvents()
                    _ls = subprocess.run([HDFMONKEY, "ls", HDF, "/games/sub"],
                                         capture_output=True, text=True).stdout
                    check("'->:' after navigating INTO a folder uploads its CONTENTS, never the invisible selected row",
                          "one.nex" in _ls and "two.nex" in _ls and "xfer" not in _ls, _ls)
                    check("...and the pane is still rooted at that folder",
                          win.model.filePath(win.proxy_model.mapToSource(
                              win.treeview.rootIndex())).lower() == _xfer_fwd.lower())

    # The SD Card page zeroes only its TOP margin, so both tools start at the
    # same height under the sub-tab bar. Reading contentsMargins() before
    # setLayout() (where an unparented layout answers 0) zeroed the other three
    # as well and the whole page lost its padding.
    _sdm = win.zx_next_unite_form.contentsMargins()
    check("SD Card page keeps its left/right/bottom margins, top zeroed",
          _sdm.top() == 0 and _sdm.left() > 0 and _sdm.right() > 0
          and _sdm.bottom() > 0,
          f"{_sdm.left()},{_sdm.top()},{_sdm.right()},{_sdm.bottom()}")

    # ---- retro log console color picker (Settings tab) ---------------------
    def spos(w):
        return settings_pos(win, w)
    check("general-text swatch at its named row",
          spos(win.settings_btn_color_general_text)
          == sref("color_general_text", 1),
          str(spos(win.settings_btn_color_general_text)))
    check("retro-log swatch right under it",
          spos(win.settings_btn_color_retro_log)
          == sref("color_retro_log", 1),
          str(spos(win.settings_btn_color_retro_log)))
    check("retro font combo at its named row",
          spos(win.settings_retro_log_font_combo)
          == sref("retro_log_font", 1),
          str(spos(win.settings_retro_log_font_combo)))
    check("default retro color is phosphor green",
          win.img_color_retro_log.name().lower() == "#78ff8c", win.img_color_retro_log.name())
    check("default swatch shows phosphor green",
          "#78ff8c" in win.settings_btn_color_retro_log.styleSheet().lower(),
          win.settings_btn_color_retro_log.styleSheet())
    check("retro color persisted to cfg", "color_retro_log=#78ff8c" in cfg_lines(),
          str([l for l in cfg_lines() if l.startswith("color_retro_log")]))

    app.quit()

def inspect_phase2():
    app = QApplication.instance()
    win = find_win()
    check("MainWindow found", win is not None)
    if win is None:
        app.quit(); return
    ok = wait_until(lambda: win.sdcard_explorer.image_dest_dir() == "/games/sub", timeout=90,
                    what="startup restore of /games/sub")
    check("startup restores saved image path", ok, win.sdcard_explorer.image_dest_dir())
    check("box shows restored path", win.diskimageexplorerpathinput.text() == "/games/sub",
          win.diskimageexplorerpathinput.text())
    check("the image explorer is rooted at the restored folder, '..' first",
          win.image_treeview.rootIndex().isValid()
          and win.image_model.index(0, 0, win.image_treeview.rootIndex()).data() == "..")
    check("general font size restored from cfg (8 pt applied)",
          win.settings_general_font_combo.font().pointSize() == 8
          and win.settings_zxnu_update_check_checkbox.font().pointSize() == 8
          and win.settings_general_font_combo.currentData() == 8,
          f"{win.settings_general_font_combo.font().pointSize()} / {win.settings_general_font_combo.currentData()}")
    check("update-on-connect prompt restored unchecked from cfg",
          not win.settings_re_update_prompt_checkbox.isChecked())
    check("verify-CRC toggle restored unchecked from cfg",
          not win.settings_nextsync_verify_crc_checkbox.isChecked())
    check("NextSync Sessions toggle restored unchecked from cfg",
          not win.settings_nextsync_sessions_checkbox.isChecked())
    check("Drop-a-silent-Next toggle restored unchecked from cfg",
          not win.settings_nextsync_drop_silent_next_checkbox.isChecked())
    check("retro color restored from cfg",
          win.img_color_retro_log.name().lower() == "#112233", win.img_color_retro_log.name())
    check("retro swatch shows restored color",
          "#112233" in win.settings_btn_color_retro_log.styleSheet().lower(),
          win.settings_btn_color_retro_log.styleSheet())
    # The ground round-trips too, and reaches the app-wide stylesheet that the
    # two Remote Explorer panes read - through the Custom path, which returns
    # early and would otherwise never apply it.
    check("background colour restored from cfg",
          win.img_color_background.name().lower() == "#204060",
          win.img_color_background.name())
    check("background swatch shows restored color",
          "#204060" in win.settings_btn_color_background.styleSheet().lower(),
          win.settings_btn_color_background.styleSheet())
    check("restored ground reached the explorer viewports",
          "rgba(32, 64, 96, 216)" in QApplication.instance().styleSheet(),
          QApplication.instance().styleSheet()[-160:])
    check("restored ground reached the window fill",
          win._bg_widget._bg_color is not None
          and win._bg_widget._bg_color.name().lower() == "#204060",
          str(win._bg_widget._bg_color))
    app.quit()

def inspect_phase3():
    app = QApplication.instance()
    win = find_win()
    check("MainWindow found", win is not None)
    if win is None:
        app.quit(); return
    ok = wait_until(lambda: recent_log(win, "Image path not found: /gone"), timeout=90,
                    what="missing-path advisory at startup")
    check("missing saved path logs advisory", ok)
    check("box falls back to image root", win.diskimageexplorerpathinput.text() == "/",
          win.diskimageexplorerpathinput.text())
    check("selection stays clear", win.image_selected_path == "", win.image_selected_path)
    ok2 = wait_until(lambda: "image_explorerpath=/" in cfg_lines(), timeout=15,
                     what="root re-persisted to cfg")
    check("stale path re-persisted as /", ok2,
          str([l for l in cfg_lines() if l.startswith("image_explorerpath")]))
    app.quit()

def inspect_phase4():
    import re
    from PySide6.QtWidgets import QAbstractItemView
    from PySide6.QtCore import (QMimeData, QUrl, QPoint, QPointF, Qt,
                                QItemSelectionModel)
    from PySide6.QtGui import QColor, QWheelEvent
    # LATE zxnu imports are safe here: settings_row's rule is about
    # MODULE-LEVEL ones, and by now the app has cached these modules with
    # the scratch argv.
    from zxnu_remote_explorer import ColoredFileSystemModel
    from zxnu_workers import DotDotFirstProxyModel
    app = QApplication.instance()
    win = find_win()
    check("MainWindow found", win is not None)
    if win is None:
        app.quit(); return
    tv = win.nextsync_treeview
    proxy = win.nextsync_model             # the PROXY (naming quirk)
    model = win.nextsync_filesystem_model  # the SOURCE
    check("nextsync tree accepts drops", tv.acceptDrops())
    # The VIEWPORT is the widget Qt actually delivers drag events to.
    check("nextsync tree viewport accepts drops", tv.viewport().acceptDrops())

    # --- the startup drag guard (9.7.29, made to work in 9.7.39). This
    # inspector runs from a singleShot(0) as exec() starts, normally well
    # before the 3600 ms arm_drag_views timer, so every drag-enabled tree
    # must still be DISARMED here - it used to read armed, because each of
    # them called setDragDropMode(DragDrop) (which re-enables dragging) on
    # the line after register_drag_view. That ordering is not timing luck:
    # singleShot(0) POSTS the inspector as an event, every Qt dispatcher
    # sends posted events before it fires timers, and nothing pumps the loop
    # between the arm timer being scheduled and exec() - so even an OVERDUE
    # arm timer runs after this (measured with one 3.3 s overdue). Hence a
    # hard check, not a branch: an armed start means something now pumps the
    # loop during startup, which is worth failing on.
    import zxnu_config as _zc
    _drag_trees = (("classic", tv), ("sdcard local", win.treeview),
                   ("sdcard image", win.image_treeview))
    check("the inspector runs before the startup drag arm",
          not _zc._DRAG_ARMED)
    for _lbl, _v in _drag_trees:
        check(f"{_lbl} tree is still drag-disarmed at startup",
              not _v.dragEnabled(), str(_v.dragEnabled()))
        # Disarmed is DRAG-out only: Qt derives the mode from the two
        # flags, and drops must keep working throughout.
        check(f"{_lbl} tree still takes drops while disarmed",
              _v.acceptDrops()
              and _v.dragDropMode() == QAbstractItemView.DropOnly,
              str(_v.dragDropMode()))
    check("the arm timer fires once the app is up",
          wait_until(lambda: _zc._DRAG_ARMED, 15, "drag views armed"))
    for _lbl, _v in _drag_trees:
        check(f"{_lbl} tree drag enabled once armed", _v.dragEnabled())
        check(f"{_lbl} tree mode is DragDrop once armed",
              _v.dragDropMode() == QAbstractItemView.DragDrop,
              str(_v.dragDropMode()))
    check("nextsync tree default action Copy",
          tv.defaultDropAction() == Qt.CopyAction, str(tv.defaultDropAction()))
    # The drag & drop handlers are the pane's own closures, still on the
    # VIEW after the 9.7.39 model swap (an assigned closure reports its own
    # __name__; an unassigned attribute is the bound Qt method) - drag-OUT
    # included, which has its own copy-only startDrag since 9.7.39.
    for _attr, _name in (("dropEvent", "_nextsync_drop"),
                         ("dragEnterEvent", "_nextsync_drag_enter"),
                         ("dragMoveEvent", "_nextsync_drag_move"),
                         ("keyPressEvent", "_nextsync_tree_key_press"),
                         ("startDrag", "_nextsync_start_drag")):
        _got = getattr(getattr(tv, _attr), "__name__", "")
        check(f"classic {_attr} is the pane's closure", _got == _name, _got)

    # --- the PAINTED model (9.7.39): the Classic sync tree now shares the
    # other two local trees' ColoredFileSystemModel.
    check("classic source model is the painted one",
          isinstance(model, ColoredFileSystemModel), type(model).__name__)
    check("naming quirk intact: nextsync_model is the proxy over it",
          isinstance(proxy, DotDotFirstProxyModel)
          and proxy.sourceModel() is model and tv.model() is proxy)
    # Columns stay LOGICAL - only the header's visual order moved.
    hdr = tv.header()
    _visual = [hdr.visualIndex(i) for i in range(4)]
    check("classic tree shows Name/Type/Size/Modified",
          _visual == [0, 2, 1, 3], str(_visual))
    check("classic tree still sorts on the logical Name column",
          hdr.sortIndicatorSection() == 0, str(hdr.sortIndicatorSection()))
    check("classic tree is not in-place editable",
          tv.editTriggers() == QAbstractItemView.NoEditTriggers,
          str(tv.editTriggers()))
    check("classic tree uses uniform row heights", tv.uniformRowHeights())
    check("classic tree font restored from the cfg",
          tv.font().pointSize() == CLASSIC_FONT_PT, str(tv.font().pointSize()))
    check("classic model stays read-only (dropMimeData would refuse a drop)",
          model.isReadOnly())

    # A colour change repaints the tree. The premise is what makes this bite:
    # the Remote Explorer is built lazily and _re_apply_item_colors returns
    # early without it, so a repaint placed after that return would never run
    # for a user who only uses Classic sync.
    check("premise: the Remote Explorer was never built in this phase",
          getattr(win, "_re_widget", None) is None)
    _vp = tv.viewport()
    _hits = []
    _orig_update = _vp.update
    _vp.update = lambda *a: (_hits.append(a), _orig_update(*a))
    try:
        win._image_recolor_all()
        win._re_apply_item_colors()   # exactly what the Settings picker calls
    finally:
        del _vp.update
    check("a colour change repaints the classic tree", len(_hits) >= 1,
          str(len(_hits)))

    # Put the Classic sync view on screen: geometry (visualRect / indexAt)
    # means nothing on a view that was never shown and laid out. Classic
    # FIRST, then the main tab, so the Remote Explorer is never selected on
    # the way and never built.
    from zxnu_config import (TRANSFER_SUBTAB_CLASSIC,
                             ZX_NEXT_UNITE_TAB_TITLE_TRANSFER)
    win.nextsync_mode_tabs.setCurrentIndex(TRANSFER_SUBTAB_CLASSIC)
    main_tabs = win._bg_widget.tab
    _idx = next((i for i in range(main_tabs.count())
                 if main_tabs.tabText(i).startswith(
                     ZX_NEXT_UNITE_TAB_TITLE_TRANSFER)), None)
    check("Transfer tools tab present", _idx is not None)
    if _idx is not None:
        main_tabs.setCurrentIndex(_idx)
    check("the Classic sync tree is on screen",
          wait_until(tv.isVisible, 20, "classic tree visible"))

    # Every drop below goes through Qt's REAL delivery (DragEnter -> DragMove
    # -> Drop to the viewport) rather than calling the closure directly: that
    # is the path that also checks the viewport accepts drops, the widget is
    # enabled and the DragEnter was accepted. Empty space (10, 9000) resolves
    # to the folder the tree is showing, deterministically - unlike a point
    # near the top, which can land on the ".." row or a subfolder.
    check("classic tree shows the drop zone", _classic_goto(win, DROPZONE))
    md = QMimeData()
    md.setUrls([QUrl.fromLocalFile(DROPSRC)])
    enter, drop = _sim_drag(tv, md, (10, 9000))
    check("OS drag is accepted on enter", enter.isAccepted())
    check("OS drop is delivered and accepted",
          drop is not None and drop.isAccepted())
    ok = wait_until(lambda: os.path.isfile(os.path.join(DROPZONE, "dropsrc.txt")),
                    timeout=30, what="dropped file lands in drop zone")
    check("OS drop imports the file", ok)
    check("source file untouched (copy, not move)", os.path.isfile(DROPSRC))

    # --- display texts, read through the proxy the view reads (logical
    # columns: 1=Size, 2=Type, 3=Modified).
    check("classic tree shows the fixture folder", _classic_goto(win, CLASSIC_ZONE))
    s512 = os.path.join(CLASSIC_ZONE, "size512.bin")
    s1100 = os.path.join(CLASSIC_ZONE, "size1100.bin")
    for _p in (s512, s1100, CLASSIC_INTO,
               os.path.join(CLASSIC_ZONE, "noext"),
               os.path.join(CLASSIC_ZONE, "a.b.c")):
        check(f"classic row listed: {os.path.basename(_p)}",
              _classic_row(win, _p) is not None)

    def _txt(p, col, role=Qt.ItemDataRole.DisplayRole):
        ix = proxy.mapFromSource(model.index(p, col))
        return ix.data(role) if ix.isValid() else "<no row>"

    wait_until(lambda: _txt(s512, 1) == "512 B", 20, "size512 listed with its size")
    check("Size: bytes under 1 KB", _txt(s512, 1) == "512 B", repr(_txt(s512, 1)))
    check("Size: one decimal in K", _txt(s1100, 1) == "1.1 K", repr(_txt(s1100, 1)))
    check("Type: the extension", _txt(s512, 2) == "bin", repr(_txt(s512, 2)))
    _p = os.path.join(CLASSIC_ZONE, "noext")
    check("Type: blank without an extension", _txt(_p, 2) == "", repr(_txt(_p, 2)))
    _p = os.path.join(CLASSIC_ZONE, "a.b.c")
    check("Type: what follows the LAST dot (9.7.78)", _txt(_p, 2) == "c", repr(_txt(_p, 2)))
    _want = time.strftime("%Y-%m-%d %H:%M", time.localtime(CLASSIC_MTIME))
    check("Modified: ISO stamp in local time", _txt(s512, 3) == _want,
          f"{_txt(s512, 3)!r} != {_want!r}")
    check("folder: blank Size", _txt(CLASSIC_INTO, 1) == "", repr(_txt(CLASSIC_INTO, 1)))
    check("folder: Type DIR", _txt(CLASSIC_INTO, 2) == "DIR", repr(_txt(CLASSIC_INTO, 2)))
    check("folder: real date",
          bool(re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}",
                            str(_txt(CLASSIC_INTO, 3)))),
          repr(_txt(CLASSIC_INTO, 3)))
    _root = tv.rootIndex()
    _updir = next((proxy.index(r, 0, _root)
                   for r in range(proxy.rowCount(_root))
                   if proxy.index(r, 0, _root).data() == ".."), None)
    check("'..' row present and pinned first",
          _updir is not None and _updir.row() == 0)
    if _updir is not None:
        _cells = tuple(_updir.siblingAtColumn(c).data() for c in (1, 2, 3))
        check("'..' row reads blank / DIR / blank", _cells == ("", "DIR", ""),
              str(_cells))

    # '..' stays first through the VIEW's own sort (what a header click
    # ends in), every column, both orders: Qt's descending sort calls
    # lessThan(right, left), and a fixed "'..' is less" answer used to sink
    # it to the BOTTOM of every descending sort. The original sort is put
    # back afterwards. The root is read into a name of its OWN: `_root`
    # above is a plain QModelIndex that the colour check below still reads,
    # and a proxy index taken mid-loop names a ROW, which the restoring
    # sort can hand to another folder (timestamps tie on Linux, so the
    # Modified sort leaves the shown folder where the stable order put it).
    _hdr = tv.header()
    _was = (_hdr.sortIndicatorSection(), _hdr.sortIndicatorOrder())
    _sunk = []
    for _col in range(4):
        for _ord in (Qt.SortOrder.AscendingOrder, Qt.SortOrder.DescendingOrder):
            tv.sortByColumn(_col, _ord)
            _sroot = tv.rootIndex()
            _first = proxy.index(0, 0, _sroot).data() if proxy.rowCount(_sroot) else None
            if _first != "..":
                _sunk.append((_col, _ord.name, _first))
    tv.sortByColumn(*_was)
    # ...and `_root` itself is re-read from the view, whose root index IS
    # persistent: even the restored sort only reproduces the old rows while
    # the Name column has no ties. `_updir` is found again by NAME for the
    # same reason; the colour checks below read both.
    _root = tv.rootIndex()
    _updir = next((proxy.index(r, 0, _root)
                   for r in range(proxy.rowCount(_root))
                   if proxy.index(r, 0, _root).data() == ".."), None)
    check("'..' row stays first in every column, both orders", not _sunk,
          str(_sunk))

    # --- item colours: the one restored from the cfg AFTER the tree was
    # built, every column's colour family, and a REBIND followed live.
    FG = Qt.ItemDataRole.ForegroundRole

    def _fg(p, col):
        v = _txt(p, col, FG)
        return QColor(v).name() if v is not None and v != "<no row>" else None

    check("the cfg's file-name colour shows on the classic tree",
          _fg(s512, 0) == CLASSIC_FILE_COLOR, str(_fg(s512, 0)))
    check("file name uses the file-name colour",
          _fg(s512, 0) == win.img_color_file_name.name(), str(_fg(s512, 0)))
    check("folder name uses the folder colour",
          _fg(CLASSIC_INTO, 0) == win.img_color_dir_name.name(),
          str(_fg(CLASSIC_INTO, 0)))
    check("file Type uses the extension colour",
          _fg(s512, 2) == win.img_color_file_ext.name(), str(_fg(s512, 2)))
    check("folder Type uses the DIR colour",
          _fg(CLASSIC_INTO, 2) == win.img_color_dir_type.name(),
          str(_fg(CLASSIC_INTO, 2)))
    check("Size and Modified use the size colour",
          _fg(s512, 1) == _fg(s512, 3) == win.img_color_file_size.name(),
          f"{_fg(s512, 1)} {_fg(s512, 3)}")
    if _updir is not None:
        _v = _updir.data(FG)
        check("'..' uses the up-directory colour",
              _v is not None and QColor(_v).name()
              == win.img_color_up_directory.name(), str(_v))
    _bad = [(r, c) for r in range(proxy.rowCount(_root)) for c in range(4)
            if (lambda v: v is not None and not QColor(v).isValid())(
                proxy.index(r, c, _root).data(FG))]
    check("no cell paints with an invalid (black) colour", not _bad, str(_bad))
    _saved = win.img_color_file_name
    try:
        # Settings REBINDS the attribute (never mutates it) - a snapshot
        # would keep answering the old colour here.
        win.img_color_file_name = QColor("#13579b")
        check("a rebound host colour is followed live, no hook, no re-list",
              _fg(s512, 0) == "#13579b", str(_fg(s512, 0)))
    finally:
        win.img_color_file_name = _saved

    # --- the swapped Type column is drawn LEFT of Size, and a drop on it
    # still resolves to its row: the handlers never read the column. Every
    # row lookup below is a CHECK, not just a guard: a lookup that timed out
    # would otherwise skip its block and still report the phase green.
    pix = _classic_row(win, CLASSIC_INTO)
    check("classic folder row found for the Type-cell drop", pix is not None)
    if pix is not None:
        _rt = tv.visualRect(pix.siblingAtColumn(2))
        _rs = tv.visualRect(pix.siblingAtColumn(1))
        check("Type cell is drawn left of the Size cell",
              not _rt.isEmpty() and not _rs.isEmpty() and _rt.left() < _rs.left(),
              f"type={_rt} size={_rs}")
        md_into = QMimeData()
        md_into.setUrls([QUrl.fromLocalFile(DROPSRC)])
        enter, drop = _sim_drag(tv, md_into, (_rt.center().x(), _rt.center().y()))
        check("OS drop on a folder's Type cell is delivered",
              drop is not None and drop.isAccepted())
        check("...and imports INTO that folder",
              wait_until(lambda: os.path.isfile(
                  os.path.join(CLASSIC_INTO, "dropsrc.txt")), 30,
                  "drop lands in the folder row"))

    # --- intra-tree drag: a COPY into the folder it lands on, never a move.
    # A synthesized drop has no source(), so _DropFrom supplies the tree.
    moveme = os.path.join(CLASSIC_ZONE, "moveme.txt")
    check("classic tree back on the fixture folder", _classic_goto(win, CLASSIC_ZONE))
    pix = _classic_row(win, CLASSIC_INTO)
    check("classic folder row re-listed after the drop's refresh",
          pix is not None)
    if pix is not None:
        _r = tv.visualRect(pix)
        md_in = QMimeData()
        md_in.setUrls([QUrl.fromLocalFile(moveme)])
        enter, drop = _sim_drag(tv, md_in, (_r.center().x(), _r.center().y()),
                                source=tv)
        check("intra-tree drop onto a folder is delivered",
              drop is not None and drop.isAccepted())
        check("...and copies the file into it",
              wait_until(lambda: os.path.isfile(
                  os.path.join(CLASSIC_INTO, "moveme.txt")), 30,
                  "intra-tree copy lands"))
        check("...leaving the original where it was", os.path.isfile(moveme))

    # Dropping an item back into its own folder is a no-op, keyed on the
    # drag coming FROM this tree - the control proves an outside drag of the
    # same file does make the "-(copy)" duplicate, so the no-op is real.
    _dup = os.path.join(CLASSIC_ZONE, "moveme-(copy).txt")
    check("classic tree back on the fixture folder", _classic_goto(win, CLASSIC_ZONE))
    md_same = QMimeData()
    md_same.setUrls([QUrl.fromLocalFile(moveme)])
    enter, drop = _sim_drag(tv, md_same, (10, 9000), source=tv)
    _settle = time.monotonic() + 0.5
    while time.monotonic() < _settle:
        QCoreApplication.processEvents()
        time.sleep(0.02)
    check("same-folder intra-tree drop is refused",
          drop is not None and not drop.isAccepted())
    check("...and makes no duplicate", not os.path.exists(_dup))
    md_ctl = QMimeData()
    md_ctl.setUrls([QUrl.fromLocalFile(moveme)])
    enter, drop = _sim_drag(tv, md_ctl, (10, 9000))
    check("control: the same drop from OUTSIDE makes the duplicate",
          wait_until(lambda: os.path.isfile(_dup), 30, "outside drop duplicates"))
    # ...and EXACTLY one: a no-op that still imported late (after the 0.5 s
    # settle above) would leave a second "-(copy)" sibling here, which the
    # control's own duplicate would otherwise hide.
    _settle = time.monotonic() + 0.5
    while time.monotonic() < _settle:
        QCoreApplication.processEvents()
        time.sleep(0.02)
    _mm = sorted(n for n in os.listdir(CLASSIC_ZONE) if n.startswith("moveme"))
    check("...exactly one duplicate, the control's",
          _mm == ["moveme-(copy).txt", "moveme.txt"], str(_mm))

    # A drag carrying no files is refused at the door: no Drop is delivered.
    md_txt = QMimeData()
    md_txt.setText("not a file")
    enter, drop = _sim_drag(tv, md_txt, (10, 9000))
    check("a non-file drag is refused on enter",
          not enter.isAccepted() and drop is None)

    # A drop on a FILE row lands in that file's folder - the dirname branch
    # of the drop target, which the folder-row drops above never reach. The
    # file sits in an EXPANDED subfolder: a file at the root would land in
    # the root either way, so it could not tell that branch from the
    # root fallback.
    check("classic tree back on the fixture folder", _classic_goto(win, CLASSIC_ZONE))
    _nested = os.path.join(CLASSIC_INTO, "moveme.txt")   # the intra-tree copy's
    check("subfolder expanded for the file-row drop",
          _expand_and_watch(tv, proxy, model, CLASSIC_INTO))
    pix = _classic_row(win, _nested)
    check("nested file row found for the file-row drop", pix is not None)
    if pix is not None:
        _r = tv.visualRect(pix)
        md_file = QMimeData()
        md_file.setUrls([QUrl.fromLocalFile(FILEROW_SRC)])
        enter, drop = _sim_drag(tv, md_file, (_r.center().x(), _r.center().y()))
        check("OS drop on a file row is delivered",
              drop is not None and drop.isAccepted())
        check("...and lands in THAT file's folder, not the tree's root",
              wait_until(lambda: os.path.isfile(
                  os.path.join(CLASSIC_INTO, "filerow-drop.txt")), 30,
                  "file-row drop lands beside the file")
              and not os.path.exists(
                  os.path.join(CLASSIC_ZONE, "filerow-drop.txt")))
    _into_ix = proxy.mapFromSource(model.index(CLASSIC_INTO))
    if _into_ix.isValid():
        tv.collapse(_into_ix)

    # A drop on the ".." row lands in the folder the tree is SHOWING - ".."
    # is the way up, never a drop target for the parent.
    check("classic tree back on the fixture folder", _classic_goto(win, CLASSIC_ZONE))
    _root = tv.rootIndex()
    _updir = next((proxy.index(r, 0, _root)
                   for r in range(proxy.rowCount(_root))
                   if proxy.index(r, 0, _root).data() == ".."), None)
    check("'..' row found for the '..' drop", _updir is not None)
    if _updir is not None:
        _r = tv.visualRect(_updir)
        md_up = QMimeData()
        md_up.setUrls([QUrl.fromLocalFile(UPDIR_SRC)])
        enter, drop = _sim_drag(tv, md_up, (_r.center().x(), _r.center().y()))
        check("OS drop on the '..' row is delivered",
              drop is not None and drop.isAccepted())
        check("...and lands in the folder shown, not its parent",
              wait_until(lambda: os.path.isfile(
                  os.path.join(CLASSIC_ZONE, "updir-drop.txt")), 30,
                  "'..' drop lands in the shown folder")
              and not os.path.exists(os.path.join(DROPZONE, "updir-drop.txt")))

    # URLs that are not local files (a browser link): accepted as a drag -
    # they ARE urls - but the drop itself must refuse and copy nothing.
    check("classic tree back on the fixture folder", _classic_goto(win, CLASSIC_ZONE))
    md_web = QMimeData()
    md_web.setUrls([QUrl("https://example.invalid/web-drop.txt")])
    enter, drop = _sim_drag(tv, md_web, (10, 9000))
    _settle = time.monotonic() + 0.5
    while time.monotonic() < _settle:
        QCoreApplication.processEvents()
        time.sleep(0.02)
    check("a drop of non-local URLs is refused",
          drop is not None and not drop.isAccepted())
    check("...and copies nothing",
          not os.path.exists(os.path.join(CLASSIC_ZONE, "web-drop.txt")))

    # --- drag-OUT (9.7.39): the Classic tree's own startDrag carries only
    # real selected rows, and only as a COPY. Qt's default, which it ran
    # before, offered Copy|Move|Link (a same-drive Explorer drop could MOVE
    # the file out of the sync root) and carried the ".." row as the PARENT
    # folder. The module's QDrag is swapped for a recording subclass, so
    # what is asserted is exactly what the app hands Qt - the URLs and the
    # actions given to exec() - and no platform drag loop ever runs.
    check("classic tree back on the fixture folder", _classic_goto(win, CLASSIC_ZONE))
    _dir = _classic_row(win, CLASSIC_INTO)
    check("classic folder row found for the drop-flag check", _dir is not None)
    if _dir is not None:
        # A FOLDER row, because QFileSystemModel only ever makes a folder
        # drop-enabled (and only once it is not read-only) - a file row
        # would pass this whether or not the invariant held.
        check("a folder row is not drop-enabled (drops ride the view's handlers)",
              not proxy.flags(_dir) & Qt.ItemFlag.ItemIsDropEnabled)
    pix = _classic_row(win, s512)
    check("classic file row found for the drag-out checks", pix is not None)
    _nsp = sys.modules.get("zxnu_nextsync_pane")
    check("the pane module is loaded (to record its drags)", _nsp is not None)
    if pix is not None and _nsp is not None:
        # Qt starts a drag only on rows the MODEL flags draggable.
        check("a file row is drag-enabled",
              bool(proxy.flags(pix) & Qt.ItemFlag.ItemIsDragEnabled))
        _drags = []
        _RealDrag = _nsp.QDrag

        class _RecDrag(_RealDrag):
            def exec(self, *a):
                md = self.mimeData()
                _drags.append((
                    [os.path.normcase(os.path.abspath(u.toLocalFile()))
                     for u in md.urls()] if md is not None else [],
                    a[0] if a else None, self.parent()))
                return Qt.DropAction.IgnoreAction

        def _select(ix):
            tv.setCurrentIndex(ix)
            tv.selectionModel().select(
                ix, QItemSelectionModel.SelectionFlag.ClearAndSelect
                | QItemSelectionModel.SelectionFlag.Rows)

        _want = [os.path.normcase(os.path.abspath(s512))]
        _nsp.QDrag = _RecDrag
        try:
            # 1. A direct call, with the actions Qt's mouseMoveEvent passes.
            _select(pix)
            _sel = [i.row() for i in tv.selectionModel().selectedRows()]
            check("the file row is what is selected for the drag",
                  _sel == [pix.row()], str(_sel))
            tv.startDrag(proxy.supportedDragActions())
            check("drag-out starts exactly one drag", len(_drags) == 1,
                  str(_drags))
            if _drags:
                _urls, _acts, _src = _drags[-1]
                check("drag-out payload is exactly that file", _urls == _want,
                      str(_urls))
                check("drag-out offers a COPY only - never Move or Link",
                      _acts == Qt.DropAction.CopyAction, str(_acts))
                check("the drag's source is the tree (the intra-tree no-op "
                      "recognises its own drags by it)", _src is tv)
            # 2. The ".." row never travels: dragging it starts nothing.
            _root = tv.rootIndex()
            _up = next((proxy.index(r, 0, _root)
                        for r in range(proxy.rowCount(_root))
                        if proxy.index(r, 0, _root).data() == ".."), None)
            check("'..' row found for the drag-out check", _up is not None)
            if _up is not None:
                _n = len(_drags)
                _select(_up)
                tv.startDrag(proxy.supportedDragActions())
                check("dragging the '..' row starts no drag",
                      len(_drags) == _n, str(_drags[_n:]))
            # 3. A REAL mouse gesture - press, then two moves past the start
            # distance, which is how QAbstractItemView enters DraggingState
            # and calls startDrag - now that the drag views are armed.
            from PySide6.QtTest import QTest
            pix = _classic_row(win, s512)
            check("classic file row found for the drag gesture",
                  pix is not None)
            if pix is not None:
                _select(pix)
                _c = tv.visualRect(pix).center()
                _step = QApplication.startDragDistance() + 5
                _n = len(_drags)
                QTest.mousePress(tv.viewport(), Qt.MouseButton.LeftButton,
                                 Qt.KeyboardModifier.NoModifier, _c)
                QTest.mouseMove(tv.viewport(), _c + QPoint(_step, 0))
                QTest.mouseMove(tv.viewport(), _c + QPoint(2 * _step, 0))
                QTest.mouseRelease(tv.viewport(), Qt.MouseButton.LeftButton,
                                   Qt.KeyboardModifier.NoModifier,
                                   _c + QPoint(2 * _step, 0))
                check("a real mouse gesture starts the tree's own drag",
                      len(_drags) == _n + 1, str(_drags[_n:]))
                if len(_drags) > _n:
                    check("...carrying that file, as a copy only",
                          _drags[-1][0] == _want
                          and _drags[-1][1] == Qt.DropAction.CopyAction,
                          str(_drags[-1][:2]))
            # 4. A STALE selection never travels (9.7.42): the selection
            # model survives a re-root. Select the file, root the tree INTO
            # the subfolder - the file is still selected, off screen - and
            # a drag starts nothing; neither does Ctrl+C find anything.
            pix = _classic_row(win, s512)
            check("classic file row found for the stale-selection check",
                  pix is not None)
            if pix is not None:
                _select(pix)
                check("premise: the Classic tree re-roots into the subfolder",
                      _classic_goto(win, CLASSIC_INTO))
                _still = [os.path.normcase(os.path.abspath(model.filePath(
                              proxy.mapToSource(i))))
                          for i in tv.selectionModel().selectedRows(0)]
                check("premise: the file's row is still selected after the re-root",
                      _still == _want, str(_still))
                _n = len(_drags)
                tv.startDrag(proxy.supportedDragActions())
                check("a drag with only an off-screen row selected starts nothing",
                      len(_drags) == _n, str(_drags[_n:]))
                win._explorer_clipboard = None
                win._nextsync_explorer_copy_selection("copy")
                check("Classic Ctrl+C with only an off-screen row selected copies nothing",
                      not win._explorer_clipboard, str(win._explorer_clipboard))
                check("classic tree back on the fixture folder after the stale check",
                      _classic_goto(win, CLASSIC_ZONE))
        finally:
            _nsp.QDrag = _RealDrag
        check("...and the dragged file is still there", os.path.isfile(s512))

    # --- Ctrl + mouse-wheel font zoom (9.7.39): one point per notch over
    # the rows or the header, persisted to the cfg at once; a plain wheel
    # is left to scroll.
    def _wheel(target, dy, ctrl=True):
        QApplication.sendEvent(target, QWheelEvent(
            QPointF(20, 20), QPointF(20, 20), QPoint(), QPoint(0, dy),
            Qt.NoButton, Qt.ControlModifier if ctrl else Qt.NoModifier,
            Qt.NoScrollPhase, False))

    _wheel(tv.viewport(), 120)
    check("Ctrl+wheel-up over the classic rows grows the font one point",
          tv.font().pointSize() == CLASSIC_FONT_PT + 1,
          str(tv.font().pointSize()))
    check("...and persists it to the cfg",
          wait_until(lambda: f"nextsync_tree_font={CLASSIC_FONT_PT + 1}"
                     in cfg_lines(), 10, "classic tree font persisted"),
          str([ln for ln in cfg_lines() if ln.startswith("nextsync_tree_font")]))
    # A plain wheel must not zoom AND must still reach the tree to scroll: a
    # filter swallowing every wheel would pass the first half alone. The
    # viewport's wheel reaches the view's (Python-dispatched) wheelEvent.
    _wh = []
    tv.wheelEvent = lambda e: _wh.append(e)
    try:
        _wheel(tv.viewport(), 120, ctrl=False)
    finally:
        del tv.wheelEvent
    check("a plain wheel does not zoom the classic tree",
          tv.font().pointSize() == CLASSIC_FONT_PT + 1,
          str(tv.font().pointSize()))
    check("...and still reaches the tree to scroll", len(_wh) == 1,
          str(len(_wh)))
    _wheel(tv.header().viewport(), -120)
    _wheel(tv.header().viewport(), -120)
    check("Ctrl+wheel-down over the classic header shrinks it",
          tv.font().pointSize() == CLASSIC_FONT_PT - 1,
          str(tv.font().pointSize()))
    check("...and the cfg follows",
          wait_until(lambda: f"nextsync_tree_font={CLASSIC_FONT_PT - 1}"
                     in cfg_lines(), 10, "classic tree font re-persisted"))

    # --- the SD Card Utility's LOCAL tree: its drop properties (drag enabled
    # and the DragDrop mode are asserted by the arm checks at the top), a drop
    # through Qt's real delivery like the Classic tree's, and the 9.7.37
    # styling. That pane swapped its plain QFileSystemModel for the Remote
    # Explorer's ColoredFileSystemModel and gained header().swapSections(1, 2)
    # - a cosmetic change, but it landed on a widget whose drag & drop had no
    # test at all, so this is the net under it. The drag/drop wiring lives in
    # zxnu_main.py and is applied AFTER the pane is built, so what these pin
    # is that the pane never starts setting them itself and silently losing
    # to (or fighting) that wiring.
    sd = win.treeview
    check("sdcard local tree accepts drops", sd.acceptDrops())
    check("sdcard local tree viewport accepts drops", sd.viewport().acceptDrops())
    check("sdcard local tree default action Copy",
          sd.defaultDropAction() == Qt.CopyAction, str(sd.defaultDropAction()))

    # Columns stay LOGICAL - only the header's visual order moved - so a
    # failure here means either the swap was lost or someone reordered the
    # columns for real, which would break every selectedRows(0) in the app.
    hdr = sd.header()
    _visual = [hdr.visualIndex(i) for i in range(4)]
    check("sdcard local tree shows Name/Type/Size/Modified",
          _visual == [0, 2, 1, 3], str(_visual))
    check("sdcard local tree is not in-place editable",
          sd.editTriggers() == QAbstractItemView.NoEditTriggers,
          str(sd.editTriggers()))

    sd_drop = os.path.join(DROPZONE, "sdcard")
    os.makedirs(sd_drop, exist_ok=True)
    win.local_file_explorer_path.setText(sd_drop)
    win.local_file_explorer_path.editingFinished.emit()
    QCoreApplication.processEvents()
    md2 = QMimeData()
    md2.setUrls([QUrl.fromLocalFile(DROPSRC)])
    # Empty space, through Qt's real delivery (the SD page is not the one on
    # screen here, which neither delivery nor the drop target depends on).
    enter2, drop2 = _sim_drag(sd, md2, (10, 9000))
    check("sdcard local OS drop is delivered and accepted",
          drop2 is not None and drop2.isAccepted())
    ok2 = wait_until(lambda: os.path.isfile(os.path.join(sd_drop, "dropsrc.txt")),
                     timeout=30, what="dropped file lands in the sdcard drop zone")
    check("sdcard local tree OS drop imports the file", ok2)
    check("source file still untouched after sdcard drop", os.path.isfile(DROPSRC))
    # The SD pane's painted model (9.7.37), which nothing pinned: it now
    # reads its colours through the HostItemColors that moved beside the
    # model in 9.7.39, so the file-name colour restored from the cfg must
    # show here too.
    check("sdcard local source model is the painted one",
          isinstance(win.model, ColoredFileSystemModel), type(win.model).__name__)
    _sd_file = os.path.join(sd_drop, "dropsrc.txt")
    _sd_ix = _row_in(win.proxy_model, win.model, _sd_file)
    check("sdcard local row found for the painted-model check", _sd_ix is not None)
    if _sd_ix is not None:
        # Waited for: the model can list a just-copied file before its size
        # lands (on Linux inotify's directory watch reports no IN_MODIFY).
        def _sd_size():
            ix = _row_in(win.proxy_model, win.model, _sd_file)
            return ix.siblingAtColumn(1).data() if ix is not None else None
        wait_until(lambda: _sd_size() == "7 B", 10, "sdcard size listed")
        _sz = _sd_size()
        check("sdcard local Size uses the unified text", _sz == "7 B", repr(_sz))
        # RE-resolved, never the index taken before the wait: a QModelIndex
        # is not persistent, and a re-list in between (the watcher seeing
        # the copy land) leaves the old one answering None for every role.
        _sd_ix = _row_in(win.proxy_model, win.model, _sd_file)
        _v = (_sd_ix.data(Qt.ItemDataRole.ForegroundRole)
              if _sd_ix is not None else None)
        check("sdcard local file name uses the cfg's file-name colour",
              _v is not None and QColor(_v).name() == CLASSIC_FILE_COLOR, str(_v))
    app.quit()

def _expand_and_watch(tv, proxy, model, path):
    """Expand *path* in the tree and wait until its children are listed
    (which is what makes QFileSystemModel watch it). Offscreen the view never
    reaches the layout phase that calls fetchMore, so kick the source model
    directly — the gatherer's listing is also what attaches the watcher."""
    if not wait_until(lambda: model.index(path).isValid(), 20,
                      f"index for {path}"):
        return False
    tv.expand(proxy.mapFromSource(model.index(path)))

    def _fetched():
        ix = model.index(path)
        if model.canFetchMore(ix):
            model.fetchMore(ix)
        return model.rowCount(ix) >= 1
    return wait_until(_fetched, 20, f"children of {path}")

def _press_delete(tv):
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Delete,
                   Qt.KeyboardModifier.NoModifier)
    tv.keyPressEvent(ev)

def _sim_drag(view, mime, pos, source=None):
    """Deliver a drag to *view* the way Qt does, and return (enter, drop).

    DragEnter -> DragMove -> Drop, each sent to the VIEWPORT through
    QApplication.sendEvent. Qt delivers a Drop only to the widget whose
    DragEnter it ACCEPTED, and only while that widget is enabled and its
    viewport accepts drops; calling view.dropEvent(ev) directly skips all
    three gates, which is how a broken drop can stay green. The platform
    then drops only if the LAST DragMove was still accepted (Qt pre-accepts
    it with the enter's action in processDrag; Windows OLE never calls Drop
    after a DragOver of DROPEFFECT_NONE) - so a move handler that refuses
    kills the drop here as well. drop is None when the enter or the move
    was refused (a DragLeave is still sent, as Qt does, to keep enter and
    leave balanced). *source* stands in for QDropEvent.source(), which a
    synthesized event leaves None - pass the view itself to act as a drag
    from inside it. The caller keeps *mime* alive: the events do not own it."""
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import (QDragEnterEvent, QDragLeaveEvent,
                               QDragMoveEvent, QDropEvent)

    class _DropFrom(QDropEvent):
        def __init__(self, src, *a):
            super().__init__(*a)
            self._zx_src = src

        def source(self):
            return self._zx_src

    vp = view.viewport()
    p = QPoint(int(pos[0]), int(pos[1]))
    enter = QDragEnterEvent(p, Qt.CopyAction, mime, Qt.LeftButton,
                            Qt.NoModifier)
    QApplication.sendEvent(vp, enter)
    if not enter.isAccepted():
        QApplication.sendEvent(vp, QDragLeaveEvent())
        return enter, None
    move = QDragMoveEvent(p, Qt.CopyAction, mime, Qt.LeftButton,
                          Qt.NoModifier)
    move.setDropAction(enter.dropAction())
    move.accept()
    QApplication.sendEvent(vp, move)
    if not move.isAccepted():
        QApplication.sendEvent(vp, QDragLeaveEvent())
        return enter, None
    args = (QPointF(p), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
    drop = _DropFrom(source, *args) if source is not None else QDropEvent(*args)
    QApplication.sendEvent(vp, drop)
    return enter, drop

def _classic_goto(win, folder):
    """Point the Classic sync tree at *folder* through the sync-root box (the
    user's own route) and wait until the tree is rooted there."""
    win.nextsync_file_explorer_path.setText(folder)
    win.nextsync_file_explorer_path.editingFinished.emit()
    tv, proxy, model = (win.nextsync_treeview, win.nextsync_model,
                        win.nextsync_filesystem_model)
    want = os.path.normcase(os.path.abspath(folder))
    return wait_until(
        lambda: os.path.normcase(os.path.abspath(model.filePath(
            proxy.mapToSource(tv.rootIndex())) or ".")) == want,
        20, f"classic tree rooted at {folder}")

def _row_in(proxy, model, path):
    """The PROXY index of *path* in a local file tree once it is listed, else
    None. Offscreen the view may never reach the layout pass that calls
    fetchMore, so the parent folder's listing is kicked directly (the same
    trick _expand_and_watch uses). Callers record the lookup with check():
    a None silently skipping a block would otherwise read as a pass."""
    def _found():
        parent = model.index(os.path.dirname(path))
        if parent.isValid() and model.canFetchMore(parent):
            model.fetchMore(parent)
        ix = model.index(path)
        return ix.isValid() and proxy.mapFromSource(ix).isValid()
    if not wait_until(_found, 20, f"tree row for {path}"):
        return None
    return proxy.mapFromSource(model.index(path))

def _classic_row(win, path):
    """_row_in on the Classic sync tree (proxy = nextsync_model)."""
    return _row_in(win.nextsync_model, win.nextsync_filesystem_model, path)

def inspect_phase5():
    from PySide6.QtCore import qInstallMessageHandler
    app = QApplication.instance()
    win = find_win()
    check("MainWindow found", win is not None)
    if win is None:
        app.quit(); return

    # ---- always-on rotating diagnostic log --------------------------------
    # The app resolves its log path from argv[0]'s dir, i.e. the scratch copy,
    # so it must NOT touch the repo. It is created eagerly with a startup line.
    import logging as _logging
    _logging.getLogger().info("offscreen-test-marker-line")
    for _h in _logging.getLogger().handlers:
        try:
            _h.flush()
        except Exception:
            pass
    log_path = os.path.join(SCRATCH, "zx-next-unite.log")
    check("rotating log file created next to the app", os.path.isfile(log_path))
    if os.path.isfile(log_path):
        body = open(log_path, encoding="utf-8", errors="replace").read()
        check("log carries the startup banner", "starting" in body, body[:200])
        check("log captures live log lines", "offscreen-test-marker-line" in body)
    _repo_now = os.path.getmtime(_REPO_LOG) if os.path.isfile(_REPO_LOG) else None
    check("scratch app did not write to a repo log",
          _repo_now == _REPO_LOG_MTIME0,
          f"repo log mtime changed: {_REPO_LOG_MTIME0} -> {_repo_now}")

    # ---- delete-confirmation wording (Recycle Bin vs permanent) ------------
    # The sweeper CLOSES each dialog (= answers No), so nothing is deleted and
    # nothing ever lands in the user's real Recycle Bin.
    win.settings_no_prompt_on_deletion_checkbox.setChecked(False)
    victim = os.path.join(DELZONE, "victim")
    win.nextsync_file_explorer_path.setText(DELZONE)
    win.nextsync_file_explorer_path.editingFinished.emit()
    QCoreApplication.processEvents()
    tv, proxy, model = (win.nextsync_treeview, win.nextsync_model,
                        win.nextsync_filesystem_model)
    wait_until(lambda: model.index(victim).isValid(), 20, "victim index")
    tv.setCurrentIndex(proxy.mapFromSource(model.index(victim)))
    texts = []
    wtimer = _arm_msgbox_autoclose([], texts=texts)
    rb = win.settings_delete_to_recycle_bin_checkbox
    if rb.isEnabled():
        rb.setChecked(True)
        _press_delete(tv)
        ok = wait_until(lambda: any("Recycle Bin" in t for t in texts),
                        10, "recycle-bin wording")
        check("confirm dialog mentions the Recycle Bin when on", ok, str(texts[-1:]))
        check("no 'cannot be undone' while recycle is on",
              not any("cannot be undone" in t for t in texts), str(texts[-1:]))
        texts.clear()
    else:
        print("NOTE: Send2Trash not installed — recycle wording check skipped")
    rb.setChecked(False)
    _press_delete(tv)
    ok = wait_until(lambda: any("cannot be undone" in t for t in texts),
                    10, "permanent wording")
    check("confirm dialog warns permanent when off", ok, str(texts[-1:]))
    wtimer.stop()
    check("victim survived the rejected confirmations", os.path.exists(victim))

    # Permanent-delete assertions below: no prompts, recycle stays OFF so the
    # files are really removed (and the user's Recycle Bin stays untouched).
    win.settings_no_prompt_on_deletion_checkbox.setChecked(True)

    # Capture Qt warnings: the bug's signature is the watcher thread spamming
    # 'FindNextChangeNotification failed ... (Access is denied.)' when watched
    # directories get deleted under it. Post-fix there must be none.
    watcher_errs = []
    def _mh(_mode, _ctx, msg):
        if "FindNextChangeNotification" in msg:
            watcher_errs.append(msg)
    qInstallMessageHandler(_mh)

    # --- classic NextSync explorer: delete victim (sub + subsub watched) ---
    victim = os.path.join(DELZONE, "victim")
    win.nextsync_file_explorer_path.setText(DELZONE)
    win.nextsync_file_explorer_path.editingFinished.emit()
    QCoreApplication.processEvents()
    tv, proxy, model = (win.nextsync_treeview, win.nextsync_model,
                        win.nextsync_filesystem_model)
    ok = (_expand_and_watch(tv, proxy, model, victim)
          and _expand_and_watch(tv, proxy, model, os.path.join(victim, "sub"))
          and _expand_and_watch(tv, proxy, model,
                                os.path.join(victim, "sub", "subsub")))
    check("classic: victim subtree listed/watched", ok)
    end = time.monotonic() + 1.0
    while time.monotonic() < end:      # let the watcher attach its handles
        QCoreApplication.processEvents()
    tv.setCurrentIndex(proxy.mapFromSource(model.index(victim)))
    _press_delete(tv)
    ok = wait_until(lambda: not os.path.exists(victim), 30,
                    "classic delete removes watched tree")
    check("classic: watched folder tree fully deleted", ok,
          "left behind: " + str(os.path.exists(victim)))

    # --- SD Card local explorer: delete victim2 (sub2 + subsub watched) ----
    victim2 = os.path.join(DELZONE, "victim2")
    win.local_file_explorer_path.setText(DELZONE)
    win.local_file_explorer_path.editingFinished.emit()
    QCoreApplication.processEvents()
    tv, proxy, model = win.treeview, win.proxy_model, win.model
    ok = (_expand_and_watch(tv, proxy, model, victim2)
          and _expand_and_watch(tv, proxy, model, os.path.join(victim2, "sub2"))
          and _expand_and_watch(tv, proxy, model,
                                os.path.join(victim2, "sub2", "subsub")))
    check("sd-tab: victim2 subtree listed/watched", ok)
    end = time.monotonic() + 1.0
    while time.monotonic() < end:
        QCoreApplication.processEvents()
    tv.setCurrentIndex(proxy.mapFromSource(model.index(victim2)))
    _press_delete(tv)
    ok = wait_until(lambda: not os.path.exists(victim2), 30,
                    "sd-tab delete removes watched tree")
    check("sd-tab: watched folder tree fully deleted", ok,
          "left behind: " + str(os.path.exists(victim2)))

    check("delzone parent intact", os.path.isdir(DELZONE))
    end = time.monotonic() + 1.0
    while time.monotonic() < end:      # give the watcher thread time to spam
        QCoreApplication.processEvents()
    check("no watcher access-denied spam", not watcher_errs,
          f"{len(watcher_errs)} warning(s), first: {watcher_errs[:1]}")
    qInstallMessageHandler(None)
    app.quit()

def _arm_msgbox_autoclose(seen, texts=None):
    """Poll for visible QMessageBoxes, record their window titles (and, when
    *texts* is given, their body text) and close them. Modal boxes run their
    own event loop, so without this the inspector would deadlock the moment
    one opens — QTimer callbacks keep firing inside modal loops, which is what
    lets the sweep reach the box. Closing a QMessageBox.question answers No."""
    from PySide6.QtWidgets import QMessageBox
    t = QTimer()
    def _sweep():
        for w in QApplication.topLevelWidgets():
            if isinstance(w, QMessageBox) and w.isVisible():
                seen.append(w.windowTitle())
                if texts is not None:
                    texts.append(w.text())
                w.close()
    t.timeout.connect(_sweep)
    t.start(100)
    return t

def inspect_phase6():
    app = QApplication.instance()
    win = find_win()
    check("MainWindow found", win is not None)
    if win is None:
        app.quit(); return
    seen = []
    timer = _arm_msgbox_autoclose(seen)

    cb = win.settings_zxnu_update_check_checkbox
    def spos(w):
        return settings_pos(win, w)

    # ---- general font size + update-on-connect prompt rows (9.7.2) --------
    check("general font combo at its named row",
          spos(win.settings_general_font_combo) == sref("general_font", 1),
          str(spos(win.settings_general_font_combo)))
    check("general font row sits directly above the Background colour row",
          settings_row("general_font") + 1 == settings_row("color_background"))
    # Measured on BUILT widgets, not QApplication.font(): with the app
    # stylesheet installed, existing widgets only follow a setFont after a
    # re-polish (review) - which is exactly what these pins prove.
    _pt0 = win.settings_general_font_combo.font().pointSize()
    win.settings_general_font_combo.setCurrentIndex(win.settings_general_font_combo.findData(9))
    QApplication.processEvents()
    check("picking 9 applies the application font live, to widgets already built",
          win.settings_general_font_combo.font().pointSize() == 9
          and win.settings_zxnu_update_check_checkbox.font().pointSize() == 9
          and win.button_start_mame.font().pointSize() == 9,
          str((win.settings_general_font_combo.font().pointSize(),
               win.settings_zxnu_update_check_checkbox.font().pointSize(),
               win.button_start_mame.font().pointSize())))
    check("general font size persists to cfg", "general_font_size=9" in cfg_lines(),
          str([l for l in cfg_lines() if l.startswith("general_font")]))
    win.settings_general_font_combo.setCurrentIndex(0)
    QApplication.processEvents()
    check("Default restores the startup size and clears the cfg value",
          win.settings_general_font_combo.font().pointSize() == _pt0 and "general_font_size=" in cfg_lines(),
          f"{win.settings_general_font_combo.font().pointSize()} vs {_pt0}")
    check("update-on-connect prompt toggle sits directly below the ZXNU update check",
          spos(win.settings_re_update_prompt_checkbox) == sref("re_update_prompt", 0)
          and settings_row("re_update_prompt") == settings_row("zxnu_update_check") + 1,
          str(spos(win.settings_re_update_prompt_checkbox)))
    win.settings_re_update_prompt_checkbox.setChecked(False)
    QApplication.processEvents()
    check("update-on-connect prompt toggle persists to cfg", "re_update_prompt=false" in cfg_lines(),
          str([l for l in cfg_lines() if l.startswith("re_update")]))
    win.settings_re_update_prompt_checkbox.setChecked(True)
    # Row 0 is the ZXNextRemote itch.io check since 9.6.5; the GitHub one
    # sits right under it. Both resolved BY NAME - the pane's own rule
    # (SETTINGS_TAB_ROWS), so inserting a row never renumbers this test.
    check("update-check toggles at the top of Settings",
          spos(win.settings_zxnextremote_update_check_checkbox)
          == sref("zxnextremote_update_check", 0)
          and settings_row("zxnextremote_update_check") == 0
          and spos(cb) == sref("zxnu_update_check", 0)
          and settings_row("zxnu_update_check")
              > settings_row("zxnextremote_update_check"),
          str(spos(cb)))
    check("UI language row right under it",
          spos(win.settings_ui_language_combo)
          == sref("ui_language", 1),
          str(spos(win.settings_ui_language_combo)))
    check("wizard toggle right under the language row",
          spos(win.settings_wizard_checkbox)
          == sref("wizard", 0)
          and settings_row("wizard")
          == settings_row("ui_language") + 1,
          str(spos(win.settings_wizard_checkbox)))
    check("desktop theme at its named row",
          spos(win.settings_desktop_theme_combo)
          == sref("desktop_theme", 1),
          str(spos(win.settings_desktop_theme_combo)))

    # ---- "Background" colour + "Reset theme" (the white-panes fix) -------
    # The ground used to be whatever the platform painted behind the window:
    # on a light/classic OS theme that was white, under item colours tuned
    # for a dark ground (green file names on white). It is a setting now, and
    # it is applied under EVERY desktop-theme variant — including on this
    # runner, whose variant is whatever the OS reports.
    check("background swatch at its named row",
          spos(win.settings_btn_color_background)
          == sref("color_background", 1),
          str(spos(win.settings_btn_color_background)))
    check("background sits directly above the up-directory row",
          settings_row("color_background") + 1
          == settings_row("color_up_directory"),
          f'{settings_row("color_background")} vs {settings_row("color_up_directory")}')
    check("reset-theme button at its named row",
          spos(win.settings_btn_reset_theme)
          == sref("reset_theme", 1),
          str(spos(win.settings_btn_reset_theme)))
    check("default background is the dark ground",
          win.img_color_background.name().lower() == "#0d0d20",
          win.img_color_background.name())
    check("background swatch shows it",
          "#0d0d20" in win.settings_btn_color_background.styleSheet().lower(),
          win.settings_btn_color_background.styleSheet())
    # The ground reaches BOTH surfaces: the explorer viewports (app-wide QSS,
    # which is what the two Remote Explorer panes read) and the window fill.
    check("explorer viewports carry the ground",
          "rgba(13, 13, 32, 216)" in QApplication.instance().styleSheet(),
          QApplication.instance().styleSheet()[-160:])
    check("window fill carries the ground",
          win._bg_widget._bg_color is not None
          and win._bg_widget._bg_color.name().lower() == "#0d0d20",
          str(win._bg_widget._bg_color))
    # A hand-picked colour reaches both surfaces the same way.
    from PySide6.QtGui import QColor
    win.img_color_background = QColor("#123456")
    win._apply_background_color()
    QCoreApplication.processEvents()
    check("picked colour repaints the viewports",
          "rgba(18, 52, 86, 216)" in QApplication.instance().styleSheet(),
          QApplication.instance().styleSheet()[-160:])
    check("picked colour repaints the window fill",
          win._bg_widget._bg_color.name().lower() == "#123456",
          str(win._bg_widget._bg_color))
    # The ground carries a default TEXT colour with it. It was added for the
    # two local explorers that were plain QFileSystemModels (SD Card, NextSync
    # classic) and set no foreground brush - on a light Windows theme the OS
    # palette drew them black, invisible the moment the ground turned dark.
    # Both are painted by ColoredFileSystemModel now (9.7.37 / 9.7.39), but
    # the rule still colours whatever a view leaves unpainted, and it follows
    # the ground, so a light pick flips it back.
    check("a dark ground carries light item text",
          "color: #e8e8e8" in QApplication.instance().styleSheet(),
          QApplication.instance().styleSheet()[-160:])
    win.img_color_background = QColor("#f0f0f0")
    win._apply_background_color()
    QCoreApplication.processEvents()
    check("a light ground flips the item text to black",
          "color: #000000" in QApplication.instance().styleSheet(),
          QApplication.instance().styleSheet()[-160:])
    # "Reset theme": Custom is the mode a pick leaves behind, and it FREEZES
    # the palette — so the button has to leave the mode as well as the colours.
    win._desktop_theme_mode = "custom"
    win.img_color_retro_log = QColor("#ff00ff")
    win.settings_btn_reset_theme.click()
    QCoreApplication.processEvents()
    check("reset restores the default theme mode",
          win._desktop_theme_mode == "automatic", win._desktop_theme_mode)
    check("reset drops the hand-picked ground",
          win.img_color_background.name().lower() in ("#0d0d20", "#ffffff"),
          win.img_color_background.name())
    check("reset restores the phosphor-green retro log",
          win.img_color_retro_log.name().lower() == "#78ff8c",
          win.img_color_retro_log.name())
    check("reset persists the theme mode",
          "desktop_theme=automatic" in cfg_lines(),
          str([l for l in cfg_lines() if l.startswith("desktop_theme")]))
    # Also proves the key reached CONFIG_FILE_SETTINGS: a colour that is not
    # in that tuple is simply never written, and looks fine until a restart.
    check("reset persists the ground to cfg",
          f"color_background={win.img_color_background.name().lower()}"
          in cfg_lines(),
          str([l for l in cfg_lines() if l.startswith("color_background")]))
    # THE regression this row exists for: the White/light variant used to skip
    # the view rule altogether, leaving the explorer viewports on the platform's
    # stock white under item colours tuned for a dark ground - green file names
    # on white. Selecting it must now keep the ground.
    for _i in range(win.settings_desktop_theme_combo.count()):
        if win.settings_desktop_theme_combo.itemData(_i) == "white":
            win.settings_desktop_theme_combo.setCurrentIndex(_i)
            break
    QCoreApplication.processEvents()
    check("White theme still grounds the explorer viewports",
          "rgba(13, 13, 32, 216)" in QApplication.instance().styleSheet(),
          QApplication.instance().styleSheet()[-160:])
    check("White theme still fills the window",
          win._bg_widget._bg_color is not None
          and win._bg_widget._bg_color.name().lower() == "#0d0d20",
          str(win._bg_widget._bg_color))
    check("White theme still keeps the local explorers readable",
          "color: #e8e8e8" in QApplication.instance().styleSheet(),
          QApplication.instance().styleSheet()[-160:])
    check("cfg 'false' restored as unchecked", not cb.isChecked())
    cb.setChecked(True)
    QCoreApplication.processEvents()
    check("toggle persists to cfg", "zxnu_update_check=true" in cfg_lines(),
          str([l for l in cfg_lines() if l.startswith("zxnu_update_check")]))

    # Recycle Bin deletes toggle: sits right under the no-prompt checkbox.
    rb = win.settings_delete_to_recycle_bin_checkbox
    check("recycle toggle at its named row",
          spos(rb) == sref("delete_to_recycle_bin", 0),
          str(spos(rb)))
    check("no-prompt checkbox directly above it",
          spos(win.settings_no_prompt_on_deletion_checkbox)
          == sref("no_prompt_on_deletion", 0)
          and settings_row("no_prompt_on_deletion") + 1
          == settings_row("delete_to_recycle_bin"),
          str(spos(win.settings_no_prompt_on_deletion_checkbox)))
    # The RE-autostart toggle sits directly above the send-conflict row —
    # both placed by name through the SETTINGS_TAB_ROWS registrar.
    ac = win.settings_re_autostart_checkbox
    check("RE-autostart toggle at its named row",
          spos(ac) == sref("re_autostart", 0),
          str(spos(ac)))
    check("send-conflict combo directly under it",
          spos(win.settings_nextsync_send_conflict_combo)
          == sref("nextsync_send_conflict", 1)
          and settings_row("re_autostart") + 1
          == settings_row("nextsync_send_conflict"),
          str(spos(win.settings_nextsync_send_conflict_combo)))
    # Verify-after-put toggle (9.7.3): the row right under the send-conflict
    # combo, persisted both ways, and the red log line it uses.
    vc = win.settings_nextsync_verify_crc_checkbox
    check("verify-CRC toggle directly under the send-conflict row",
          spos(vc) == sref("nextsync_verify_crc", 0)
          and settings_row("nextsync_send_conflict") + 1 == settings_row("nextsync_verify_crc"),
          str(spos(vc)))
    vc.setChecked(False)
    QApplication.processEvents()
    check("verify-CRC toggle persists off to cfg", "nextsync_verify_crc=false" in cfg_lines(),
          str([l for l in cfg_lines() if l.startswith("nextsync_verify")]))
    vc.setChecked(True)
    QApplication.processEvents()
    check("verify-CRC toggle persists on to cfg", "nextsync_verify_crc=true" in cfg_lines())
    # NextSync Sessions (9.7.20): the row right under Verify CRC, persisted
    # both ways, and the worker hook that reads it per dial.
    ss = win.settings_nextsync_sessions_checkbox
    check("Sessions toggle directly under the verify-CRC row",
          spos(ss) == sref("nextsync_sessions", 0)
          and settings_row("nextsync_verify_crc") + 1 == settings_row("nextsync_sessions"),
          str(spos(ss)))
    ss.setChecked(False)
    QApplication.processEvents()
    check("Sessions toggle persists off to cfg", "nextsync_sessions=false" in cfg_lines(),
          str([l for l in cfg_lines() if l.startswith("nextsync_sessions")]))
    # Through the cfg file, the way the worker's hook will read it on the next
    # launch (zxnu_main is a runpy copy here - its globals are not reachable).
    _ss_val = next((l.split("=", 1)[1] for l in cfg_lines()
                    if l.startswith("nextsync_sessions=")), None)
    check("Sessions toggle off reads as single-seat through the shared decoder",
          _ss_val is not None and not sys.modules["zxnu_config"]
          .nextsync_sessions_enabled({"nextsync_sessions": _ss_val}),
          repr(_ss_val))
    ss.setChecked(True)
    QApplication.processEvents()
    check("Sessions toggle persists on to cfg", "nextsync_sessions=true" in cfg_lines())
    # Drop a silent Next after 2 minutes (9.7.47): the row right under
    # Sessions, default on, persisted both ways and read through the shared
    # decoder the worker's per-tick hook uses.
    dn = win.settings_nextsync_drop_silent_next_checkbox
    check("Drop-a-silent-Next toggle directly under the Sessions row",
          spos(dn) == sref("nextsync_drop_silent_next", 0)
          and settings_row("nextsync_sessions") + 1
          == settings_row("nextsync_drop_silent_next"),
          str(spos(dn)))
    check("Drop-a-silent-Next toggle on by default", dn.isChecked())
    dn.setChecked(False)
    QApplication.processEvents()
    check("Drop-a-silent-Next toggle persists off to cfg",
          "nextsync_drop_silent_next=false" in cfg_lines(),
          str([l for l in cfg_lines() if l.startswith("nextsync_drop_silent")]))
    _dn_val = next((l.split("=", 1)[1] for l in cfg_lines()
                    if l.startswith("nextsync_drop_silent_next=")), None)
    check("Drop-a-silent-Next off reads as off through the shared decoder",
          _dn_val is not None and not sys.modules["zxnu_config"]
          .nextsync_drop_silent_next_enabled(
              {"nextsync_drop_silent_next": _dn_val}),
          repr(_dn_val))
    dn.setChecked(True)
    QApplication.processEvents()
    check("Drop-a-silent-Next toggle persists on to cfg",
          "nextsync_drop_silent_next=true" in cfg_lines())
    _red = sys.modules["zxnu_config"].FONT_RED
    win.add_nextsync_log_window("crc pin", color=_red)
    _it = win.nextsync_log.item(0)
    check("NextSync log line takes a colour", _it.text() == "crc pin"
          and _it.foreground().color().name() == "#ff0000",
          f"{_it.text()!r} {_it.foreground().color().name()}")
    check("RE-autostart default off", not ac.isChecked())
    # Ticking it WITHOUT a sync root used to refuse (the box reverted, with
    # a toast advising to set one). A sync root is never asked for any
    # more - it follows the Remote Explorer's local pane, and Julien: "I
    # don't want to annoy the user with that sync root folder the first
    # time he uses the app" - so the tick ADOPTS one without a word
    # (host._re_adopt_sync_root) and sticks. Only when no folder at all can
    # be used is it still refused, visibly: the real error stays honest.
    # Since 9.7.52 a run with none saved gets the start folder as its
    # default sync root, so "none" is this check's own premise, set up here
    # (both places the toggle reads) and put back afterwards.
    _zc = sys.modules["zxnu_config"]
    # configuration_dictionary is local to MainWindow.__init__; Wizzy keeps
    # the very same dict (built with configuration_dictionary=...).
    _cfgd = win._wizard._cfg
    check("premise: the run started with a DEFAULT sync root (9.7.52)",
          bool((_cfgd.get(_zc.SETTING_NEXTSYNC_EXPLORERPATH) or "").strip()),
          repr(_cfgd.get(_zc.SETTING_NEXTSYNC_EXPLORERPATH)))
    _saved_root_cfg = _cfgd.get(_zc.SETTING_NEXTSYNC_EXPLORERPATH, "")
    _saved_root_re = getattr(win, "_re_sync_root", "")
    _tick_toasts = []
    _real_toast = win._show_toast
    _real_adopt = win._re_adopt_sync_root
    win._show_toast = lambda title, message="", **kw: _tick_toasts.append(
        (title, message))
    try:
        # The real error first: no folder at all can be a sync root.
        _cfgd[_zc.SETTING_NEXTSYNC_EXPLORERPATH] = ""
        win._re_sync_root = ""
        win._re_adopt_sync_root = lambda: ""
        ac.setChecked(True)
        QCoreApplication.processEvents()
        check("RE-autostart tick with NO usable folder reverts to off",
              not ac.isChecked())
        check("...is not persisted",
              not any(l.startswith("nextsync_re_autostart=true")
                      for l in cfg_lines()),
              str([l for l in cfg_lines()
                   if l.startswith("nextsync_re_autostart")]))
        check("...and says why, visibly", len(_tick_toasts) == 1,
              repr(_tick_toasts))
        # Then the first-run case: none on record, one is adopted silently.
        win._re_adopt_sync_root = _real_adopt
        _tick_toasts.clear()
        _cfgd[_zc.SETTING_NEXTSYNC_EXPLORERPATH] = ""
        win._re_sync_root = ""
        ac.setChecked(True)
        QCoreApplication.processEvents()
        check("RE-autostart tick without a sync root adopts one and sticks",
              ac.isChecked())
        check("...a real folder, on record for the listener and in the cfg",
              os.path.isdir(win._re_sync_root or "")
              and os.path.isdir(
                  _cfgd.get(_zc.SETTING_NEXTSYNC_EXPLORERPATH) or ""),
              f"{win._re_sync_root!r} "
              f"{_cfgd.get(_zc.SETTING_NEXTSYNC_EXPLORERPATH)!r}")
        check("...without a word to the user", _tick_toasts == [],
              repr(_tick_toasts))
        check("...and persists",
              "nextsync_re_autostart=true" in cfg_lines(),
              str([l for l in cfg_lines()
                   if l.startswith("nextsync_re_autostart")]))
        ac.setChecked(False)
        QCoreApplication.processEvents()
    finally:
        win._show_toast = _real_toast
        win._re_adopt_sync_root = _real_adopt
        _cfgd[_zc.SETTING_NEXTSYNC_EXPLORERPATH] = _saved_root_cfg
        win._re_sync_root = _saved_root_re
    # With a sync root on record the tick sticks and persists.
    win._re_sync_root = os.path.dirname(CFG)
    ac.setChecked(True)
    QCoreApplication.processEvents()
    check("RE-autostart tick with a sync root sticks", ac.isChecked())
    check("...and persists to cfg",
          "nextsync_re_autostart=true" in cfg_lines(),
          str([l for l in cfg_lines()
               if l.startswith("nextsync_re_autostart")]))
    win._re_sync_root = ""
    ac.setChecked(False)
    QCoreApplication.processEvents()
    check("unticking persists off", "nextsync_re_autostart=false" in cfg_lines(),
          str([l for l in cfg_lines()
               if l.startswith("nextsync_re_autostart")]))

    if rb.isEnabled():
        check("cfg 'false' restored as unchecked (recycle)", not rb.isChecked())
        rb.setChecked(True)
        QCoreApplication.processEvents()
        check("recycle toggle persists to cfg",
              "delete_to_recycle_bin=true" in cfg_lines(),
              str([l for l in cfg_lines() if l.startswith("delete_to_recycle_bin")]))
    else:
        print("NOTE: Send2Trash not installed — recycle restore/persist checks skipped")

    # The advisory fires ~1.2s after startup; the sweep timer closes it and
    # records its title. The bundled dotN version is read from the app's own
    # zxnu_config module (imported by runpy — safe to touch AFTER launch).
    dotv = sys.modules["zxnu_config"].ZX_NEXT_UNITE_DOTN_VERSION
    ok = wait_until(lambda: any(".sync5" in t for t in seen), timeout=15,
                    what=".sync5 advisory popup")
    check("dotN advisory popup shown", ok, str(seen))
    ok2 = wait_until(lambda: f"dotn_last_version={dotv}" in cfg_lines(),
                     timeout=10, what="dotn_last_version bumped in cfg")
    check("dotn_last_version bumped in cfg", ok2,
          str([l for l in cfg_lines() if l.startswith("dotn_last_version")]))
    check("advisory logged", recent_log(win, ".sync5 dot command updated", n=20))
    timer.stop()
    app.quit()

def inspect_phase7():
    app = QApplication.instance()
    win = find_win()
    check("MainWindow found", win is not None)
    if win is None:
        app.quit(); return
    seen = []
    timer = _arm_msgbox_autoclose(seen)
    check("update-check toggle defaults ON (no cfg key)",
          win.settings_zxnu_update_check_checkbox.isChecked())
    check("verify-CRC toggle defaults ON (no cfg key)",
          win.settings_nextsync_verify_crc_checkbox.isChecked())
    check("NextSync Sessions toggle defaults ON (no cfg key)",
          win.settings_nextsync_sessions_checkbox.isChecked())
    check("Drop-a-silent-Next toggle defaults ON (no cfg key)",
          win.settings_nextsync_drop_silent_next_checkbox.isChecked())
    check(".sync5 image auto-deploy toggle defaults ON (no cfg key)",
          win.settings_sync5_img_autodeploy_checkbox.isChecked())
    if win.settings_delete_to_recycle_bin_checkbox.isEnabled():
        check("recycle toggle defaults ON (no cfg key)",
              win.settings_delete_to_recycle_bin_checkbox.isChecked())
    dotv = sys.modules["zxnu_config"].ZX_NEXT_UNITE_DOTN_VERSION
    ok = wait_until(lambda: f"dotn_last_version={dotv}" in cfg_lines(),
                    timeout=15, what="first-run silent dotN persist")
    check("first run persists dotN version silently", ok,
          str([l for l in cfg_lines() if l.startswith("dotn_last_version")]))
    check("no advisory popup on first run",
          not any(".sync5" in t for t in seen), str(seen))

    # ---- the Help tab's Licences button -----
    win.help_licences_button.click()
    QApplication.processEvents()
    shown = win._licences_dialog.findChildren(QPlainTextEdit)
    texts = [w.toPlainText() for w in shown]
    check("the Licences button shows the notices (the whole texts in a release)",
          win._licences_dialog.isVisible() and any("PySide6" in t and "LGPL" in t for t in texts),
          str([t[:60] for t in texts]))
    win._licences_dialog.close()

    # ---- the MAME Settings rows exist with NO MAME detected (9.7.53) -----
    # The premise: this phase dropped the scratch's downloads/ junction, so
    # the only MAME the app could have found is one on PATH (none in CI).
    # The rows used to be gated on host._mame_usable() at build time, which
    # left a run without MAME no MAME settings at all.
    if win._mame_usable():
        print("NOTE: a MAME is on PATH here - the no-MAME premise is not "
              "exercised on this box (CI exercises it)")
    rom = getattr(win, "settings_mame_rom_combo", None)
    params = getattr(win, "settings_mame_params_edit", None)
    upd = getattr(win, "settings_mame_update_check_checkbox", None)
    check("MAME ROM combo built without MAME (9.7.53)", rom is not None)
    check("MAME parameters box built without MAME (9.7.53)",
          params is not None)
    def spos(w):
        return settings_pos(win, w)
    if rom is not None and params is not None:
        check("ROM combo at its named row",
              spos(rom) == sref("mame_rom", 1), str(spos(rom)))
        check("parameters box at its named row",
              spos(params) == sref("mame_params", 1),
              str(spos(params)))
        check("ROM combo restored from the cfg",
              rom.currentText() == "specnext_ks3", rom.currentText())
        check("parameters restored from the cfg",
              params.text() == "{MAME_EXECUTABLE_NAME} -window -phase7",
              params.text())
        check("neither MAME row is hidden",
              not rom.isHidden() and not params.isHidden())
    # ---- the RS232 ESP station-address picker (9.7.54) ----
    ipc = getattr(win, "settings_rs232_esp_ip_combo", None)
    check("RS232 ESP address combo built", ipc is not None)
    if ipc is not None:
        check("...its first row is Automatic, carrying '' (the setting's "
              "'this PC's primary address')",
              ipc.itemData(0) == "" and "Automatic" in ipc.itemText(0),
              ipc.itemText(0))
        check("...restored from the cfg to an address the list did NOT carry",
              ipc.currentData() == "10.77.0.1"
              and ipc.currentText() == "10.77.0.1",
              (ipc.currentData(), ipc.currentText()))
        check("...every other row is a dotted quad",
              all(sys.modules["espemu"].is_ipv4(ipc.itemData(i))
                  for i in range(1, ipc.count())),
              [ipc.itemData(i) for i in range(ipc.count())])
        # ---- the CSpect twin of the toggle (9.7.58): ONE worker serves
        # both emulators, so the port, the verbose switch and this address
        # belong to both and are live while EITHER box is ticked.
        cs_esp = getattr(win, "settings_cspect_rs232_esp_checkbox", None)
        mame_esp = win.settings_rs232_esp_checkbox
        check("CSpect RS232 ESP checkbox built", cs_esp is not None)
        if cs_esp is not None:
            check("...restored ON from the cfg, the MAME one left off",
                  cs_esp.isChecked() and not mame_esp.isChecked())
            check("...not hidden, labelled for CSpect",
                  not cs_esp.isHidden() and "CSpect" in cs_esp.text(),
                  cs_esp.text())
            check("...the shared widgets are live for CSpect alone",
                  ipc.isEnabled()
                  and win.settings_rs232_esp_port_spinbox.isEnabled()
                  and win.settings_rs232_esp_verbose_checkbox.isEnabled())
            cs_esp.setChecked(False)           # a user's click: both off now
            check("...greyed once neither box is ticked",
                  not ipc.isEnabled()
                  and not win.settings_rs232_esp_port_spinbox.isEnabled()
                  and not win.settings_rs232_esp_verbose_checkbox.isEnabled())
            check("...and the click was saved",
                  win._wizard._cfg.get("cspect_rs232_esp") == "false",
                  repr(win._wizard._cfg.get("cspect_rs232_esp")))
            mame_esp.setChecked(True)
            check("...the MAME box alone lights them again",
                  ipc.isEnabled()
                  and win.settings_rs232_esp_port_spinbox.isEnabled())
            mame_esp.setChecked(False)
            cs_esp.setChecked(True)
            check("...and back to the restored state",
                  ipc.isEnabled() and cs_esp.isChecked()
                  and win._wizard._cfg.get("cspect_rs232_esp") == "true")
        check("...greyed with the master toggles",
              ipc.isEnabled() == (mame_esp.isChecked()
                                  or bool(cs_esp is not None and cs_esp.isChecked())))
    # ---- "CSpect - Discard Beta or Patreons, Builders updates" (9.7.58):
    # the startup CSpect update check leaves the password-protected builds
    # out. Its own row right under the check it filters; off by default.
    discard = getattr(win, "settings_cspect_discard_restricted_checkbox", None)
    check("CSpect 'discard beta/patron/builder updates' checkbox built",
          discard is not None)
    if discard is not None:
        check("...at its named row, right under the update check",
              spos(discard) == sref("cspect_discard_restricted_updates", 0)
              and settings_row("cspect_discard_restricted_updates")
              == settings_row("cspect_update_check") + 1, str(spos(discard)))
        check("...restored ON from the cfg (off is the default)",
              discard.isChecked())
        check("...labelled as asked",
              discard.text() == "CSpect - Discard Beta or Patreons, Builders updates",
              discard.text())
        discard.setChecked(False)
        check("...a click is saved",
              win._wizard._cfg.get("cspect_discard_restricted_updates") == "false",
              repr(win._wizard._cfg.get("cspect_discard_restricted_updates")))
        discard.setChecked(True)
        check("...and back",
              win._wizard._cfg.get("cspect_discard_restricted_updates") == "true")
        check("...editable, never inserting a typed row on Return",
              ipc.isEditable() and ipc.insertPolicy() == type(ipc).NoInsert)
    if sys.modules["zxnu_config"].mame_auto_install_supported():
        check("MAME update-check toggle built without MAME (64-bit Windows)",
              upd is not None)
        if upd is not None:
            check("...at its named row",
                  spos(upd) == sref("mame_update_check", 0),
                  str(spos(upd)))
            check("...restored OFF from mame_update_check=false",
                  not upd.isChecked())
    else:
        check("no MAME update-check toggle where the app cannot install MAME",
              upd is None)
    # ---- Basic / Advanced and the group boxes (9.7.63) --------------------
    # The cfg saved settings_advanced=true, so the tab opened Advanced: the
    # switch is on and every row shows. A click is the user's Basic.
    sw = win.settings_mode_switch
    page = win.settings_tab_page
    tabs = win._tab_widget
    check("the Settings tab page carries the mode bar over the scroll area",
          tabs.indexOf(page) >= 0
          and getattr(page, "tab_name_private", "") == "Settings"
          and page.layout().indexOf(win.settings_mode_bar) == 0
          and page.layout().indexOf(win.settings_scroll) == 1,
          str((tabs.indexOf(page), page.layout().indexOf(win.settings_mode_bar),
               page.layout().indexOf(win.settings_scroll))))
    check("the switch sits at the right of its bar, Basic | switch | Advanced",
          win.settings_mode_bar.layout().indexOf(win.settings_mode_basic_label) + 1
          == win.settings_mode_bar.layout().indexOf(sw)
          and win.settings_mode_bar.layout().indexOf(sw) + 1
          == win.settings_mode_bar.layout().indexOf(win.settings_mode_advanced_label)
          and win.settings_mode_bar.layout().itemAt(0).spacerItem() is not None)
    check("Advanced restored from the cfg", sw.isChecked())
    groups = win._settings_group_boxes
    advanced_only = [w for w in (
        win.settings_no_prompt_on_deletion_checkbox,
        win.settings_rs232_esp_verbose_checkbox, win.settings_btn_reset_theme,
        win.settings_cspect_params_edit, win.settings_cspect_mcp_checkbox,
        win.settings_btn_color_background, win.settings_crash_log_enabled_checkbox,
        win.settings_http_token_checkbox, win.settings_http_token_edit,
        win.settings_mcp_token_checkbox, win.settings_mcp_token_generate_btn,
        params) if w is not None]
    basic_rows = [w for w in (
        win.settings_zxnu_update_check_checkbox, win.settings_ui_language_combo,
        win.settings_wizard_checkbox, win.settings_desktop_theme_combo,
        win.settings_delete_to_recycle_bin_checkbox, win.settings_re_autostart_checkbox,
        win.settings_nextsync_verify_crc_checkbox, win.settings_search_sort_combo,
        win.settings_general_font_combo, win.settings_retro_log_font_combo,
        win.settings_rs232_esp_checkbox, win.settings_rs232_esp_port_spinbox,
        win.settings_rs232_esp_ip_combo, win.settings_cspect_update_check_checkbox,
        win.settings_http_bridge_checkbox, win.settings_http_verbose_checkbox,
        win.settings_mcp_checkbox, win.settings_mcp_hint_label, win.settings_mcp_copy_btn,
        discard, cs_esp, upd, rom) if w is not None]   # rom: Basic since 9.7.64
    check("Advanced shows every row",
          all(not w.isHidden() for w in advanced_only + basic_rows),
          str([w.objectName() or type(w).__name__
               for w in advanced_only + basic_rows if w.isHidden()]))
    check("the Advanced label is the bold one",
          "bold" in win.settings_mode_advanced_label.styleSheet()
          and "bold" not in win.settings_mode_basic_label.styleSheet())
    check("three group boxes, titled as registered, all showing",
          set(groups) == {"mame", "cspect", "rs232_esp"}
          and groups["mame"].title() == "MAME"
          and groups["cspect"].title() == "CSpect"
          and groups["rs232_esp"].title() == "RS232 ESP emulation (MAME and CSpect)"
          and all(not b.isHidden() for b in groups.values()),
          str({k: b.title() for k, b in groups.items()}))
    check("the boxes sit in the main grid, MAME then CSpect then RS232 ESP",
          spos(groups["mame"]) == ("", settings_anchor("mame"), 0)
          and spos(groups["cspect"]) == ("", settings_anchor("cspect"), 0)
          and spos(groups["rs232_esp"]) == ("", settings_anchor("rs232_esp"), 0)
          and settings_anchor("mame") + 1 == settings_anchor("cspect")
          and settings_anchor("cspect") + 1 == settings_anchor("rs232_esp"),
          str((spos(groups["mame"]), spos(groups["cspect"]), spos(groups["rs232_esp"]))))
    check("the MAME rows live in the MAME box",
          all(w is None or w.parentWidget() is groups["mame"]
              for w in (rom, params, upd, win.settings_rs232_esp_checkbox))
          and spos(win.settings_rs232_esp_checkbox) == sref("mame_rs232_esp", 0))
    check("the CSpect rows live in the CSpect box",
          all(w.parentWidget() is groups["cspect"] for w in (
              win.settings_cspect_params_edit, win.settings_cspect_mcp_checkbox,
              win.settings_cspect_update_check_checkbox, discard, cs_esp))
          and spos(cs_esp) == sref("cspect_rs232_esp", 0)
          and spos(win.settings_cspect_update_check_checkbox)
          == sref("cspect_update_check", 0))
    check("the shared RS232 ESP rows live in their own box: port, address, verbose",
          all(w.parentWidget() is groups["rs232_esp"] for w in (
              win.settings_rs232_esp_port_spinbox, win.settings_rs232_esp_ip_combo,
              win.settings_rs232_esp_verbose_checkbox))
          and settings_row("rs232_esp_port") + 1 == settings_row("rs232_esp_ip")
          and settings_row("rs232_esp_ip") + 1 == settings_row("rs232_esp_verbose")
          and spos(win.settings_rs232_esp_verbose_checkbox) == sref("rs232_esp_verbose", 0))
    content = win.settings_scroll.widget()
    h_advanced = content.sizeHint().height()
    sw.click()                                   # the user's Basic
    QApplication.processEvents()
    check("Basic persists to cfg", "settings_advanced=false" in cfg_lines(),
          str([l for l in cfg_lines() if l.startswith("settings_advanced")]))
    check("Basic hides the advanced rows",
          all(w.isHidden() for w in advanced_only),
          str([type(w).__name__ for w in advanced_only if not w.isHidden()]))
    check("...and keeps the basic ones",
          all(not w.isHidden() for w in basic_rows),
          str([type(w).__name__ for w in basic_rows if w.isHidden()]))
    check("...the hidden rows take no height",
          content.sizeHint().height() < h_advanced - 200,
          f"{content.sizeHint().height()} vs {h_advanced}")
    check("...the three boxes stay, each with its basic rows",
          all(not b.isHidden() for b in groups.values()))
    check("...the Basic label is the bold one",
          "bold" in win.settings_mode_basic_label.styleSheet()
          and "bold" not in win.settings_mode_advanced_label.styleSheet())
    # A widget the app hid for its own reason (the availability check sits
    # behind the download-buttons feature flags) is never the switch's to
    # show.
    avail = win.settings_avail_check_checkbox
    avail_hidden = avail.isHidden()
    sw.click()                                   # Advanced again
    QApplication.processEvents()
    check("Advanced again persists and shows the rows",
          "settings_advanced=true" in cfg_lines()
          and all(not w.isHidden() for w in advanced_only + basic_rows))
    check("a widget the app hid stays as the app left it",
          avail.isHidden() == avail_hidden
          and not avail.property(sys.modules["zxnu_settings_pane"].SETTINGS_MODE_HIDDEN_PROP))
    # The config restore's entry sets the switch WITHOUT saving.
    _cfg_before = cfg_lines()
    win._settings_set_advanced(False)
    QApplication.processEvents()
    check("the restore entry applies Basic without a save",
          not sw.isChecked() and all(w.isHidden() for w in advanced_only)
          and cfg_lines() == _cfg_before)
    win._settings_set_advanced(True)
    QApplication.processEvents()
    check("...and Advanced back", sw.isChecked()
          and all(not w.isHidden() for w in advanced_only))

    # ---- the Legacy NextSync sub-tab (9.7.80) -----------------------------
    # This phase's cfg has no legacy_nextsync_tab key - an upgraded user's
    # cfg - and no key means OFF: the sub-tab ("Classic sync" before) is
    # hidden and the NextSync page is on the Remote Explorer. The Settings
    # box, an Advanced row, brings it back.
    zc = sys.modules["zxnu_config"]
    _sp = sys.modules["zxnu_settings_pane"]
    _LEG, _REM, _SD = (zc.TRANSFER_SUBTAB_CLASSIC, zc.TRANSFER_SUBTAB_REMOTE,
                       zc.TRANSFER_SUBTAB_SDCARD)
    ltabs = win.nextsync_mode_tabs
    lcb = win.settings_legacy_nextsync_tab_checkbox

    def _legacy_cfg():
        return sorted(ln for ln in cfg_lines() if ln.startswith(
            ("legacy_nextsync_tab=", "transfer_subtab=",
             "nextsync_remote_explorer=")))

    check("no legacy_nextsync_tab key: 'Enable legacy NextSync tab' is unticked",
          lcb.text() == "Enable legacy NextSync tab" and not lcb.isChecked(),
          repr((lcb.text(), lcb.isChecked())))
    check("...the sub-tab is hidden, at its index, under its new title",
          ltabs.count() == 3 and not ltabs.isTabVisible(_LEG)
          and ltabs.tabText(_LEG) == zc.TRANSFER_SUBTAB_LEGACY_TITLE
          and "Legacy NextSync" in ltabs.tabText(_LEG),
          repr((ltabs.count(), ltabs.tabText(_LEG))))
    check("...the other two sub-tabs still show",
          ltabs.isTabVisible(_SD) and ltabs.isTabVisible(_REM))
    check("...and the NextSync page opened on the Remote Explorer",
          ltabs.currentIndex() == _REM
          and getattr(win, "_re_container", None) is not None
          and win.nextsync_log_stack.currentWidget() is win._re_container,
          str(ltabs.currentIndex()))
    check("the row is an Advanced one, between the starfield and itch.io rows",
          "legacy_nextsync_tab" not in _sp.SETTINGS_BASIC_ROWS
          and settings_row("nextsync_pygame_anim") + 1
          == settings_row("legacy_nextsync_tab")
          == settings_row("itchio_tab") - 1
          and spos(lcb) == sref("legacy_nextsync_tab", 0), str(spos(lcb)))
    check("...so Basic hides it and Advanced (the mode now) shows it",
          lcb in advanced_only or not lcb.isHidden())
    lcb.click()                                  # the user enables the tab
    QApplication.processEvents()
    check("ticking it shows the sub-tab and persists",
          ltabs.isTabVisible(_LEG) and "legacy_nextsync_tab=true" in cfg_lines(),
          str(_legacy_cfg()))
    check("...without moving the user off the Remote Explorer",
          ltabs.currentIndex() == _REM)
    ltabs.setCurrentIndex(_LEG)
    QApplication.processEvents()
    check("the legacy view opens from its tab",
          win.nextsync_log_stack.currentWidget() is win.nextsync_log
          and "transfer_subtab=classic" in cfg_lines(), str(_legacy_cfg()))
    lcb.click()                                  # ...and turns it off there
    QApplication.processEvents()
    check("unticking it ON the legacy tab hides it and moves to the Remote Explorer",
          not ltabs.isTabVisible(_LEG) and ltabs.currentIndex() == _REM
          and win.nextsync_log_stack.currentWidget() is win._re_container)
    check("...persisting all three choices",
          _legacy_cfg() == ["legacy_nextsync_tab=false",
                            "nextsync_remote_explorer=true",
                            "transfer_subtab=remote"], str(_legacy_cfg()))
    # From the SD Card page with the legacy view behind it: the page stays,
    # only the NextSync experience behind it changes.
    lcb.click()
    ltabs.setCurrentIndex(_LEG)
    ltabs.setCurrentIndex(_SD)
    QApplication.processEvents()
    check("premise: on the SD Card page, the legacy view behind it",
          ltabs.currentIndex() == _SD
          and win.nextsync_log_stack.currentWidget() is win.nextsync_log
          and "nextsync_remote_explorer=false" in cfg_lines(), str(_legacy_cfg()))
    lcb.click()
    QApplication.processEvents()
    check("unticking it from the SD Card page keeps that page",
          not ltabs.isTabVisible(_LEG) and ltabs.currentIndex() == _SD
          and win.transfer_stack.currentIndex() == 0)
    check("...and switches the NextSync view behind it to the Remote Explorer",
          win.nextsync_log_stack.currentWidget() is win._re_container
          and _legacy_cfg() == ["legacy_nextsync_tab=false",
                                "nextsync_remote_explorer=true",
                                "transfer_subtab=sdcard"], str(_legacy_cfg()))
    # While the Classic server runs the tab cannot be hidden: its Stop button
    # lives there, and the Remote Explorer's server cannot start beside it.
    lcb.click()
    QApplication.processEvents()

    class _Alive:
        def is_alive(self):
            return True
    _missing = object()
    _real_thread = getattr(win, "_nextsync_thread", _missing)
    _real_toast = win._show_toast
    _toasts = []
    win._nextsync_thread = _Alive()
    win._show_toast = lambda title, message="", **kw: _toasts.append(
        (title, kw.get("variant")))
    try:
        lcb.click()
        QApplication.processEvents()
        check("hiding the tab is refused while the Classic server runs",
              lcb.isChecked() and ltabs.isTabVisible(_LEG)
              and "legacy_nextsync_tab=true" in cfg_lines(), str(_legacy_cfg()))
        check("...with a yellow toast saying so",
              _toasts == [("Legacy NextSync tab still shown", "yellow")],
              repr(_toasts))
    finally:
        win._show_toast = _real_toast
        if _real_thread is _missing:
            del win._nextsync_thread
        else:
            win._nextsync_thread = _real_thread
    lcb.click()
    QApplication.processEvents()
    check("...and allowed again once it stopped",
          not lcb.isChecked() and not ltabs.isTabVisible(_LEG)
          and "legacy_nextsync_tab=false" in cfg_lines())

    # The source tripwire: none of the three may sit under an if that tests
    # the detection again, in any if/elif/else shape - an AST walk over the
    # assignment's enclosing ifs, not a text match. An early return or a
    # conditional expression would slip past it; the widget checks above are
    # the backstop for those, run with no MAME (CI always, a dev box with no
    # mame on PATH).
    import ast
    with open(os.path.join(REPO, "zxnu_settings_pane.py"),
              encoding="utf-8") as f:
        _tree = ast.parse(f.read())
    _rows = {"settings_mame_rom_combo", "settings_mame_params_edit",
             "settings_mame_update_check_checkbox"}
    _gated = []
    def _mentions_usable(node):
        return any((isinstance(n, ast.Attribute) and n.attr == "_mame_usable")
                   or (isinstance(n, ast.Name) and n.id == "_mame_usable")
                   for n in ast.walk(node))
    def _scan(node, ifs):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Assign):
                for t in child.targets:
                    if (isinstance(t, ast.Attribute) and t.attr in _rows
                            and any(_mentions_usable(i.test) for i in ifs)):
                        _gated.append(t.attr)
            _scan(child, ifs + [child] if isinstance(child, ast.If) else ifs)
    _scan(_tree, [])
    check("no MAME Settings row is gated on _mame_usable() (source)",
          not _gated, str(_gated))
    timer.stop()
    app.quit()   # well before the 3.4s-delayed release check could fire

def inspect_phase8():
    app = QApplication.instance()
    win = find_win()
    check("MainWindow found", win is not None)
    if win is None:
        app.quit(); return
    # Wait out the async emulator scan first: a CSpect adopted from
    # downloads/cspect is one of the pulse's start sites.
    wait_until(lambda: not getattr(win, "_emulator_scan_pending", False),
               what="emulator scan settled")
    emulator = (getattr(win, "_cspect_executable_path", None) is not None
                or win._mame_usable())
    if not emulator:
        # No emulator on this machine: the hint must stay dark. (The pulse's
        # start/stop transitions need an emulator, so they are only covered
        # on machines that have one — same spirit as the hdfmonkey skips.)
        check("no emulator: hint pulse stays off",
              getattr(win, "_load_image_hint_anim_timer", None) is None
              and win.selectimage.styleSheet() == "")
        app.quit(); return

    ok = wait_until(lambda: getattr(win, "_load_image_hint_anim_timer", None)
                    is not None, timeout=10, what="hint pulse running")
    check("emulator + no image: hint pulse running", ok)
    ok2 = wait_until(lambda: "241,196,15" in win.selectimage.styleSheet()
                     and "241,196,15" in win.downloadimage.styleSheet(),
                     timeout=5, what="amber styling on both image buttons")
    check("pulse paints both image-picking buttons amber", ok2,
          f"sel={win.selectimage.styleSheet()!r}")

    # Loading an image must stop the pulse and restore the buttons' look.
    win.imageinput.setCurrentText(HDF)
    win.imageinput.lineEdit().returnPressed.emit()
    ok3 = wait_until(lambda: win.diskimageexplorerpathinput.text() == "/",
                     what="image load -> path box '/'")
    check("test HDF loaded", ok3, win.diskimageexplorerpathinput.text())
    ok4 = wait_until(lambda: getattr(win, "_load_image_hint_anim_timer", None)
                     is None and win.selectimage.styleSheet() == ""
                     and win.downloadimage.styleSheet() == "",
                     timeout=5, what="hint pulse stopped after load")
    check("loaded image stops the pulse and restores the look", ok4,
          f"timer={getattr(win, '_load_image_hint_anim_timer', None)} "
          f"sel={win.selectimage.styleSheet()!r} "
          f"dl={win.downloadimage.styleSheet()!r}")
    app.quit()

def _phase9_search_paths(win):
    """9.7.73: the additional search paths, end to end in the real app (the
    UI is in Spanish here, so the toasts are checked translated).
    tests/test_search_paths.py covers the rules headlessly."""
    sp_dir = os.path.join(SCRATCH, "sp-tools").replace("\\", "/")
    sp_gone = os.path.join(SCRATCH, "sp-gone").replace("\\", "/")
    fake = os.path.join(SCRATCH, "sp-tools", "CSpect9_9_9_0", "CSpect.exe")

    def _under(p, root):
        try:
            return bool(p) and os.path.normcase(os.path.abspath(p)).startswith(
                os.path.normcase(os.path.abspath(root)))
        except (OSError, ValueError):
            return False

    def _toast_texts():
        out = []
        for t in list(getattr(win, "_live_toasts", []) or []):
            try:
                out.append(" | ".join(l.text() for l in t.findChildren(QLabel)))
            except RuntimeError:
                pass
        return out

    check("search paths: CSpect was found through the listed folder at startup",
          _under(win._cspect_executable_path, sp_dir), str(win._cspect_executable_path))
    check("search paths: ...which makes CSpect launchable (its group is shown)",
          not win.cspect_group.isHidden())
    ed = getattr(win, "settings_search_paths_editor", None)
    check("search paths: the Settings editor is built", ed is not None)
    if ed is None:
        return
    check("search paths: the editor at its named row",
          settings_pos(win, ed) == sref("emulator_search_paths", 1), str(settings_pos(win, ed)))
    check("search paths: the saved list is restored, in order",
          ed.paths() == [sp_dir, sp_gone], str(ed.paths()))
    check("search paths: Advanced only - hidden while the tab is in Basic mode",
          ed.isHidden() == (not win.settings_mode_switch.isChecked()))
    check("search paths: the buttons are translated",
          ed.btn_add.text() == "Añadir carpeta…" and ed.btn_up.text() == "Subir",
          (ed.btn_add.text(), ed.btn_up.text()))
    check("search paths: the folder that is gone is marked in the list",
          bool(ed.list.item(1).toolTip()) and not ed.list.item(0).toolTip())
    # the detection toast: where the copy came from, and the invalid path
    win._show_emulator_detection_toast()
    QCoreApplication.processEvents()
    texts = _toast_texts()
    check("search paths: the detection toast marks the copy found that way",
          any("(ruta de búsqueda personalizada)" in t and "CSpect" in t for t in texts), str(texts))
    check("search paths: a yellow toast names the path that is not valid",
          any("Ruta de búsqueda no válida" in t and "sp-gone" in t for t in texts), str(texts))
    # live: remove the missing one - persisted, nothing else changes
    ed.list.setCurrentRow(1)
    ed.btn_remove.click()
    QCoreApplication.processEvents()
    check("search paths: Remove persists the shorter list",
          ("emulator_search_paths=" + sp_dir) in cfg_lines(),
          str([l for l in cfg_lines() if l.startswith("emulator_search_paths")]))
    check("search paths: CSpect is still the listed folder's",
          _under(win._cspect_executable_path, sp_dir), str(win._cspect_executable_path))
    # live: remove the folder CSpect came from - it is forgotten at once
    ed.list.setCurrentRow(0)
    ed.btn_remove.click()
    ok = wait_until(lambda: not _under(win._cspect_executable_path, sp_dir), timeout=20,
                    what="CSpect forgotten after its search path was removed")
    check("search paths: removing the folder forgets the CSpect found under it", ok,
          str(win._cspect_executable_path))
    check("search paths: an empty list is persisted as empty",
          "emulator_search_paths=" in cfg_lines(),
          str([l for l in cfg_lines() if l.startswith("emulator_search_paths")]))
    wait_until(lambda: not getattr(win, "_emulator_scan_pending", False), timeout=30,
               what="the rescan after the removal")
    # live: add it back - found again, no restart
    check("search paths: Add takes an existing folder", ed.add_path(sp_dir) is True)
    ok = wait_until(lambda: _under(win._cspect_executable_path, sp_dir), timeout=20,
                    what="CSpect found again after its search path was added")
    check("search paths: adding the folder finds its CSpect live", ok,
          str(win._cspect_executable_path))
    check("search paths: ...and the list is persisted again",
          ("emulator_search_paths=" + sp_dir) in cfg_lines())
    check("search paths: a folder that does not exist is refused",
          ed.add_path(sp_gone) is False and ed.paths() == [sp_dir])
    # live, MAME: a second folder holding a (fake) MAME one level down. A
    # listed folder outranks PATH - and on Windows the app's own
    # downloads/mame - so it is adopted whatever this box has installed.
    sp_mame = os.path.join(SCRATCH, "sp-mame").replace("\\", "/")
    shutil.rmtree(sp_mame, ignore_errors=True)
    _mexe = "mame.exe" if sys.platform.startswith("win") else "mame"
    os.makedirs(os.path.join(sp_mame, "mame0289"))
    _mpath = os.path.join(sp_mame, "mame0289", _mexe)
    with open(_mpath, "wb") as f:
        f.write(b"not a real MAME")
    if not sys.platform.startswith("win"):
        os.chmod(_mpath, 0o755)
    _mame_before = win._mame_executable_path
    _takes = sys.platform.startswith("win") or not _mame_before
    check("search paths: Add takes the MAME folder", ed.add_path(sp_mame) is True)
    QCoreApplication.processEvents()
    if _takes:
        check("search paths: a MAME under a listed folder is adopted live",
              _under(win._mame_executable_path, sp_mame), str(win._mame_executable_path))
        check("search paths: ...and MAME is launchable (its group is shown)",
              win._mame_usable() and not win.mame_group.isHidden())
    wait_until(lambda: not getattr(win, "_emulator_scan_pending", False), timeout=30,
               what="the rescan after the MAME add")
    ed.list.setCurrentRow(ed.paths().index(sp_mame))
    ed.btn_remove.click()
    QCoreApplication.processEvents()
    check("search paths: removing the folder lets go of that MAME",
          not _under(win._mame_executable_path, sp_mame), str(win._mame_executable_path))
    wait_until(lambda: not getattr(win, "_emulator_scan_pending", False), timeout=30,
               what="the rescan after the MAME removal")
    shutil.rmtree(sp_mame, ignore_errors=True)
    ed.list.setCurrentRow(0)
    wait_until(lambda: not getattr(win, "_emulator_scan_pending", False), timeout=30,
               what="the rescan after the add")
    # leave no fake emulator behind for the checks that follow
    ed.list.setCurrentRow(0)
    ed.btn_remove.click()
    wait_until(lambda: not _under(win._cspect_executable_path, sp_dir), timeout=20,
               what="CSpect forgotten again")
    wait_until(lambda: not getattr(win, "_emulator_scan_pending", False), timeout=30,
               what="the last rescan")
    try:
        os.remove(fake)
    except OSError:
        pass


def inspect_phase9():
    app = QApplication.instance()
    win = find_win()
    check("MainWindow found", win is not None)
    if win is None:
        app.quit(); return
    check("saved language restored in the combo",
          win.settings_ui_language_combo.currentData() == "es",
          win.settings_ui_language_combo.currentData())
    _phase9_search_paths(win)
    # The picker must live in the visible 0/1 column band (a column-2+ cell
    # sits outside the pane width unless the window is enlarged — the bug
    # this check pins down).
    _pos = settings_pos(win, win.settings_ui_language_combo)
    check("language combo on its own visible row",
          _pos == sref("ui_language", 1),
          str(_pos))
    check("button translated at startup",
          win.selectimage.text() == "Seleccionar imagen de disco NextZXOS",
          win.selectimage.text())
    check("checkbox translated at startup",
          win.settings_no_prompt_on_deletion_checkbox.text()
          == "No pedir confirmación al eliminar.",
          win.settings_no_prompt_on_deletion_checkbox.text())
    from zxnu_i18n import CATALOGS   # late: the settings_row rule
    check("verify-CRC checkbox translated at startup",
          win.settings_nextsync_verify_crc_checkbox.text()
          == CATALOGS["es"]["NextSync — Verify CRC of every file sent to the Next (Remote Explorer)"],
          win.settings_nextsync_verify_crc_checkbox.text())
    check("NextSync Sessions checkbox translated at startup",
          win.settings_nextsync_sessions_checkbox.text()
          == CATALOGS["es"]["NextSync — Sessions: seat several Nexts at once (Remote Explorer)"],
          win.settings_nextsync_sessions_checkbox.text())
    check("Drop-a-silent-Next checkbox translated at startup",
          win.settings_nextsync_drop_silent_next_checkbox.text()
          == CATALOGS["es"]["Drop a silent Next after 2 minutes"],
          win.settings_nextsync_drop_silent_next_checkbox.text())
    check("placeholder translated at startup",
          win.filtertext.placeholderText() == "Filtrar por nombre…",
          win.filtertext.placeholderText())
    check("tab titles untouched (dispatch keys)",
          any(win._tab_widget.tabText(i).startswith("Settings")
              for i in range(win._tab_widget.count())))
    check("Wizzy checkbox translated at startup (it had no entry at all)",
          win.settings_wizard_checkbox.text()
          == CATALOGS["es"]["Show Wizzy, the onboarding wizard (bottom-right assistant)"],
          win.settings_wizard_checkbox.text())
    check("no Settings checkbox carries a bare '&' (a mnemonic, shown as a gap)",
          "&" not in win.settings_multi_search_checkbox.text().replace("&&", ""),
          win.settings_multi_search_checkbox.text())
    # The Remote Explorer's server button is re-written at RUNTIME, and was
    # raw English: every language showed "Start/Stop Remote Explorer ...".
    _re_btn_src = ("⏹ Stop Remote Explorer NextSync server",
                   "▶ Start Remote Explorer NextSync server",
                   "Browse to a folder on the left: it becomes the sync root")
    check("Remote Explorer server button in the UI language",
          win.nextsync_re_start_button.text()
          in [CATALOGS["es"][s] for s in _re_btn_src],
          win.nextsync_re_start_button.text())
    # Make the app re-write it WHILE Spanish is applied, as picking a sync
    # root or starting the server does: only a text the app changed after
    # the walk is one the walk adopts and can no longer switch back. Written
    # once before the walk, it switches back by itself, and this check
    # passed with the _i18n_apply re-write removed. The state is picked so
    # the TEXT changes: the builder's initial "Start" shows even with no sync
    # root, so flipping the root blindly re-wrote the very same text.
    _saved_root = getattr(win, "_re_sync_root", "")
    _before = win.nextsync_re_start_button.text()
    _noroot_es = CATALOGS["es"][_re_btn_src[2]]
    win._re_sync_root = ("" if _before != _noroot_es
                         else os.path.join(SCRATCH, "re-root"))
    win._re_update_start_button()
    check("the server button changed text in Spanish (the premise)",
          win.nextsync_re_start_button.text() != _before
          and win.nextsync_re_start_button.text()
          in [CATALOGS["es"][s] for s in _re_btn_src],
          f"{_before!r} -> {win.nextsync_re_start_button.text()!r}")
    # Live switch back to English via the Settings combo.
    win.settings_ui_language_combo.setCurrentIndex(
        win.settings_ui_language_combo.findData("en"))
    QCoreApplication.processEvents()
    check("live switch restores English",
          win.selectimage.text() == "Select NextZXOS disk Image",
          win.selectimage.text())
    check("live switch restores placeholders",
          win.filtertext.placeholderText() == "Filter by name...",
          win.filtertext.placeholderText())
    # A text written at runtime through ui_tr_now is already translated when
    # the walk meets it, so the walk adopts it and cannot switch it: its
    # owner re-writes it from _i18n_apply. Without that, this stays Spanish.
    check("live switch re-writes the runtime-written server button too",
          win.nextsync_re_start_button.text() in _re_btn_src,
          win.nextsync_re_start_button.text())
    win._re_sync_root = _saved_root
    win._re_update_start_button()
    ok2 = wait_until(lambda: "ui_language=en" in cfg_lines(),
                     timeout=10, what="ui_language persisted")
    check("language change persisted", ok2,
          str([l for l in cfg_lines() if l.startswith("ui_language")]))
    app.quit()

def inspect_phase10():
    app = QApplication.instance()
    win = find_win()
    check("MainWindow found", win is not None)
    if win is None:
        app.quit(); return
    check("OS language adopted in the combo",
          win.settings_ui_language_combo.currentData() == "es",
          win.settings_ui_language_combo.currentData())
    check("UI translated on first run",
          win.selectimage.text() == "Seleccionar imagen de disco NextZXOS",
          win.selectimage.text())
    check("adoption persisted once", "ui_language=es" in cfg_lines(),
          str([l for l in cfg_lines() if l.startswith("ui_language")]))
    check("adoption logged", recent_log(win, "UI language set to 'es'", n=30))

    def find_toast():
        # Several toasts can be up at once (emulator detection is bottom-right
        # and English); the language advisory is the bottom-left one.
        for w in QApplication.instance().topLevelWidgets():
            try:
                if (w.objectName() == "zxnu_toast" and w.isVisible()
                        and w.property("zxnu_toast_corner") == "bottom-left"):
                    return w
            except RuntimeError:
                pass
        return None
    ok_toast = wait_until(lambda: find_toast() is not None, timeout=15,
                          what="language advisory toast")
    check("advisory toast shown", ok_toast)
    t = find_toast()
    if t is not None:
        check("toast in the BOTTOM-LEFT corner",
              t.x() < win.frameGeometry().center().x()
              and t.geometry().bottom() > win.frameGeometry().center().y(),
              f"toast={t.geometry()} win={win.frameGeometry()}")
        check("toast is in Spanish",
              any("Idioma ajustado a tu sistema" in c.text()
                  for c in t.findChildren(QLabel)),
              str([c.text() for c in t.findChildren(QLabel)]))
    app.quit()

def inspect_phase11():
    """The NextSync Remote Explorer must render with pygame absent.

    pygame drives the optional retro LOG, not the file manager, but both live
    in the same QStackedWidget behind the same NextSync tab — so a pygame
    import escaping into the Remote Explorer path would leave a user without
    pygame-ce staring at an empty tab. Every phase here runs with pygame
    blocked (see _NoPygame), so simply exercising the view proves it."""
    from PySide6.QtWidgets import QTreeView
    # Imported HERE, not at module scope: importing zxnu_* before runpy runs
    # the app would cache them with the wrong argv[0]-derived cfg path (see
    # find_hdfmonkey). By now the app has imported them itself.
    from zxnu_workers import CompactButton
    app = QApplication.instance()
    win = find_win()
    check("MainWindow found", win is not None)
    if win is None:
        app.quit()
        return

    # Guard the premise: if pygame were importable here the phase proves
    # nothing, so assert the block is actually in force.
    pygame_blocked = False
    try:
        import pygame            # noqa: F401
    except Exception:
        pygame_blocked = True
    check("premise: pygame really is unavailable in this phase", pygame_blocked)

    # Bring the NextSync tab to the front: children of a non-current tab are
    # never isVisible(), so every visibility check below would be meaningless.
    from zxnu_config import (TRANSFER_SUBTAB_CLASSIC, TRANSFER_SUBTAB_REMOTE,
                             ZX_NEXT_UNITE_TAB_TITLE_TRANSFER)
    main_tabs = win._bg_widget.tab
    # Match by PREFIX, never by equality: badges and spinners rewrite tabText
    # (the same rule test_startup_tab_activation pins for the startup path).
    idx = next((i for i in range(main_tabs.count())
                if main_tabs.tabText(i).startswith(
                    ZX_NEXT_UNITE_TAB_TITLE_TRANSFER)), None)
    check("Transfer tools tab present", idx is not None,
          str([main_tabs.tabText(i) for i in range(main_tabs.count())]))
    if idx is None:
        app.quit()
        return
    main_tabs.setCurrentIndex(idx)
    check("the app window is shown", wait_until(win.isVisible, 20, "window shown"))

    tabs = getattr(win, "nextsync_mode_tabs", None)
    # Guarded: an AttributeError here would be raised inside a QTimer slot,
    # where Qt prints the traceback and swallows it - exec() never returns
    # and the phase HANGS to the runner's timeout instead of failing.
    check("the Transfer tools sub-tab bar exists", tabs is not None)
    if tabs is None:
        app.quit()
        return
    check("...carrying SD Card Utility, Remote Explorer and Legacy NextSync",
          tabs.count() == 3, str(tabs.count()))
    check("...the third one renamed (9.7.80) and shown, as the cfg asks",
          "Legacy NextSync" in tabs.tabText(TRANSFER_SUBTAB_CLASSIC)
          and "Classic" not in tabs.tabText(TRANSFER_SUBTAB_CLASSIC)
          and tabs.isTabVisible(TRANSFER_SUBTAB_CLASSIC)
          and win.settings_legacy_nextsync_tab_checkbox.isChecked(),
          repr(tabs.tabText(TRANSFER_SUBTAB_CLASSIC)))
    # The cfg pre-selected the Remote Explorer, but drive it explicitly so the
    # phase does not depend on the restore having happened yet.
    tabs.setCurrentIndex(TRANSFER_SUBTAB_REMOTE)
    ok = wait_until(lambda: getattr(win, "_re_widget", None) is not None, 20,
                    "Remote Explorer widget built")
    check("Remote Explorer widget is built without pygame", ok)
    re_widget = getattr(win, "_re_widget", None)

    # The explorers | log splitter (9.7.21). The mini log used to be pinned
    # at setFixedHeight(110) with no way to make it bigger; it is the bottom
    # half of a Qt.Vertical splitter now, restored from the cfg on build
    # (this container is created lazily, long after load_configuration_file's
    # own splitter loop has run) and saved on every drag.
    from PySide6.QtWidgets import QSplitter as _QSplitter
    from PySide6.QtCore import Qt as _Qt
    _log_split = getattr(win, "_re_log_splitter", None)
    check("the Remote Explorer has an explorers/log splitter",
          isinstance(_log_split, _QSplitter))
    if isinstance(_log_split, _QSplitter):
        check("...running top/bottom, so its handle is horizontal",
              _log_split.orientation() == _Qt.Vertical,
              str(_log_split.orientation()))
        check("...holding the dual-pane widget over the log stack",
              _log_split.count() == 2
              and _log_split.widget(0) is re_widget
              and _log_split.widget(1) is getattr(win, "_re_mini_stack", None))
        # Qt SCALES restored sizes to the widget's real height, so the
        # exact pair is not the contract: what the saved value buys is the
        # LOG keeping the height it was saved with (stretchFactor(1, 0)
        # gives new height to the panes above instead).
        check("...with the saved log height restored from the cfg",
              _log_split.sizes()[1] == 250 and _log_split.sizes()[0] > 0,
              str(_log_split.sizes()))
        check("...and neither half collapsible to nothing",
              not _log_split.childrenCollapsible())
        # The log must be RESIZABLE now: a fixed height would pin it whatever
        # the splitter says. (Qt reports no maximum as QWIDGETSIZE_MAX.)
        _stack = getattr(win, "_re_mini_stack", None)
        check("...and the log stack is no longer a fixed height",
              _stack is not None
              and _stack.minimumHeight() != _stack.maximumHeight(),
              f"{_stack.minimumHeight()}..{_stack.maximumHeight()}"
              if _stack is not None else "no stack")
        # The handle's tooltip must be able to FOLLOW a language switch,
        # in both directions. It only can if its English source was cached,
        # which means it must have been set in English and translated by a
        # walk - set through ui_tr_now on this lazily built container it
        # would be cached as its own source and frozen for the session
        # (found in review, 9.7.21). Drive the real walk to prove it.
        from zxnu_i18n import CATALOGS as _CATS, translate_widget_tree as _tw
        _tip_en = "Drag to resize the file explorers / log window split."
        _handle = _log_split.handle(1)
        check("the splitter handle carries the shared drag tooltip",
              _handle is not None and _handle.toolTip() == _tip_en,
              _handle.toolTip() if _handle is not None else "no handle")
        _tw(win._re_container, "es")
        check("...which follows a switch to Spanish",
              _handle.toolTip() == _CATS["es"][_tip_en], _handle.toolTip())
        _tw(win._re_container, "en")
        check("...and comes back to English",
              _handle.toolTip() == _tip_en, _handle.toolTip())
        # That round trip runs in an ENGLISH session, where ui_tr_now is the
        # identity - so it would pass even with the bug it guards against.
        # What makes the freeze impossible is the tooltip being set from a
        # bare literal and translated by a walk over the whole lazily built
        # CONTAINER, so pin both at the source.
        _pane_src = open(os.path.join(REPO, "zxnu_nextsync_pane.py"),
                         encoding="utf-8").read()
        check("the handle tooltip is set in English, never pre-translated",
              'setToolTip(_re_log_tip)' in _pane_src
              and 'setToolTip(ui_tr_now(' not in _pane_src)
        check("...and the lazily built container is what gets walked",
              "translate_widget_tree(container, current_ui_language())"
              in _pane_src)
        # A corrupt saved size must not break the view: past a C int Qt's
        # setSizes raises OverflowError, an ArithmeticError that the
        # TypeError/ValueError clause would let escape the lazy build.
        check("a corrupt saved size is bounded before Qt sees it",
              "SPLITTER_MAX_PANE_PX" in _pane_src
              and "except (TypeError, ValueError, OverflowError):" in _pane_src)
        # The local/Next split beside it takes the same value from the
        # same file and was the one restore left unbounded (9.7.33). Two
        # separate things guard it and the tripwire must name both: the
        # BOUND in _parse_splitter_sizes, which is what keeps a corrupt
        # value away from Qt, and a try around the setSizes CALL, which
        # is the only place OverflowError can actually be raised.
        # Pinning the clause alone was the first cut and it pinned dead
        # code - nothing in that parse can overflow, because Python ints
        # are arbitrary precision.
        _rex_src = open(os.path.join(REPO, "zxnu_remote_explorer.py"),
                        encoding="utf-8").read()
        check("the local/Next split is bounded before Qt sees it",
              "SPLITTER_MAX_PANE_PX" in _rex_src)
        check("...and the setSizes call itself catches OverflowError",
              "self.hsplitter.setSizes(_sizes)" in _rex_src
              and _rex_src.split("self.hsplitter.setSizes(_sizes)")[0]
              .rstrip().endswith("try:"),
              "the setSizes call is not inside a try")

        # A drag must reach the cfg. splitterMoved only fires for real
        # drags, so emit it the way a drag does after moving the panes -
        # and read back the sizes Qt actually settled on, not the ones
        # asked for. The write itself is behind the shared 300 ms flush.
        _log_split.setSizes([360, 320])
        QApplication.processEvents()
        _want = "nextsync_re_log_splitter_sizes=" + ",".join(
            str(_s) for _s in _log_split.sizes())
        _log_split.splitterMoved.emit(360, 1)
        check("a drag persists the new split to hdfg.cfg",
              wait_until(lambda: _want in cfg_lines(), 5,
                         "the splitter flush to reach the cfg"),
              _want + " | " + str([ln for ln in cfg_lines()
                                   if ln.startswith("nextsync_re_log_splitter")]))
    if re_widget is None:
        app.quit()
        return

    # 9.7.2: the local | Next split is a horizontal splitter whose one
    # handle sits between the local pane and the arrows + Next pane; a drag
    # persists "left,right" to the cfg (restored on the next build).
    from PySide6.QtCore import Qt as _Qt
    from PySide6.QtWidgets import QSplitter as _QSplitter
    _hs = getattr(re_widget, "hsplitter", None)
    check("Remote Explorer local | Next splitter exists", isinstance(_hs, _QSplitter))
    if _hs is not None:
        check("Remote Explorer split is horizontal with two sides",
              _hs.orientation() == _Qt.Horizontal and _hs.count() == 2)
        check("Remote Explorer split: local pane left, arrows + Next pane right",
              _hs.widget(0).isAncestorOf(re_widget.local_view)
              and _hs.widget(1).isAncestorOf(re_widget.next_view)
              and _hs.widget(1).isAncestorOf(re_widget.btn_to_next))
        from PySide6.QtWidgets import QSizePolicy as _QSizePolicy
        wait_until(lambda: sum(_hs.sizes()) > 0 and _hs.handle(1).width() > 0, 10, "Remote Explorer split laid out")
        _sz = _hs.sizes(); _tot = sum(_sz)
        # The saved 520:680 position, as far as the two sides' MINIMUM widths
        # allow - QSplitter gives no side less than that. Without the clamp
        # this was a property of the screen: since 9.7.52 a run with no sync
        # root saved gets a default one, which hides the local pane's wide
        # "Set current folder as new sync root folder" offer, the window
        # comes up narrower on CI's xvfb screen, and the Next side's floor
        # decided the split (CI measured [242, 528] for a 770 px splitter).
        def _floor(w):
            return max(w.minimumWidth(), w.minimumSizeHint().width())
        _min0, _min1 = _floor(_hs.widget(0)), _floor(_hs.widget(1))
        _exp = min(max(_tot * 520 / 1200.0, _min0), _tot - _min1) if _tot else 0
        check("Remote Explorer split restores its saved position on startup",
              _tot > 0 and abs(_sz[0] - _exp) <= 0.08 * _tot,
              f"{_sz} expected left~{_exp:.0f} (floors {_min0}/{_min1})")
        check("Remote Explorer split handle is a thin bar, not a square", 1 <= _hs.handle(1).width() <= 12, str(_hs.handle(1).width()))
        # The status label's text grows on connect; it must not set the
        # Next pane's floor (that is what stopped the handle when connected).
        check("Next status label does not dictate the pane's minimum width",
              re_widget.next_path_label.sizePolicy().horizontalPolicy() == _QSizePolicy.Ignored)
        _hs.splitterMoved.emit(200, 1)
        check("dragging the Remote Explorer split persists it to the cfg",
              wait_until(lambda: any(l.startswith("nextsync_re_splitter_sizes=") for l in cfg_lines()),
                         3, "the debounced splitter save"),
              str([l for l in cfg_lines() if "splitter" in l]))
    # Del is the right-click "Delete" on BOTH panes: each handler prompts
    # before touching anything, so here they are stubbed to prove the key
    # ROUTES to them (the prompts themselves are covered by phase 5's
    # confirm-dialog pins on the SD Card tree).
    _calls = []
    re_widget._local_delete_selected = lambda: _calls.append("local")
    re_widget._delete_selected = lambda: _calls.append("next")
    _press_delete(re_widget.local_view)
    _was_connected = re_widget._connected
    re_widget._connected = True
    try:
        _press_delete(re_widget.next_view)
    finally:
        re_widget._connected = _was_connected
    check("Del on the Remote Explorer's local pane reaches its delete-with-prompt", "local" in _calls, str(_calls))
    check("Del on the Remote Explorer's Next pane reaches its delete-with-prompt", "next" in _calls, str(_calls))

    # Hovering a greyed emulator tab on THIS strip reaches the same host
    # re-check as the SD Card tab's (9.7.2), through the widget's hook.
    from PySide6.QtCore import QPointF as _QPointF
    from PySide6.QtGui import QEnterEvent as _QEnterEvent
    _rechecks = []
    _saved_recheck = win._recheck_emulator_launchability
    win._recheck_emulator_launchability = lambda n=None: _rechecks.append(n)
    _saved_launchers = re_widget._emulator_launchers
    re_widget._emulator_launchers = lambda: [("CSpect", lambda: None, "busy")]
    re_widget.refresh_emulator_strip()
    _tab = re_widget._emulator_tabs[0]
    QApplication.sendEvent(_tab, _QEnterEvent(_QPointF(3, 3), _QPointF(3, 3), _QPointF(3, 3)))
    QApplication.processEvents()
    check("Remote Explorer: hovering a greyed emulator tab re-checks it through the host",
          _rechecks == ["CSpect"], str(_rechecks))
    win._recheck_emulator_launchability = _saved_recheck
    re_widget._emulator_launchers = _saved_launchers
    re_widget.refresh_emulator_strip()

    # A toast can carry an offer (9.7.2): a second button that closes the
    # toast and then runs the callback from the event loop.
    from PySide6.QtWidgets import QPushButton as _QPushButton
    _hits = []
    win._show_toast("⚠  Update available for this Next", "body", variant="yellow",
                    duration_ms=5000, action=("Update now", lambda: _hits.append(1)))
    QApplication.processEvents()
    _toast = win._live_toasts[-1] if getattr(win, "_live_toasts", None) else None
    _btns = {b.text(): b for b in _toast.findChildren(_QPushButton)} if _toast is not None else {}
    check("the offer toast shows an Update now button beside Cancel (the refusal)",
          set(_btns) >= {"Update now", "Cancel"} and "OK" not in _btns, str(sorted(_btns)))
    if "Update now" in _btns:
        _btns["Update now"].click()
        wait_until(lambda: _hits == [1], 3, "the toast's accept callback")
    check("clicking it runs the accept callback", _hits == [1], str(_hits))

    # The bridge's bearer token asked by a machine (9.7.83, GET /asktoken):
    # the questions the person answers, driven as the bridge drives them
    # (win._token_question_ui) with the toasts' own buttons clicked.
    _zc = sys.modules["zxnu_config"]
    _cfgd = win._wizard._cfg          # MainWindow's configuration_dictionary
    _tok_on, _tok = _zc.SETTING_NEXTSYNC_HTTP_TOKEN_ENABLED, _zc.SETTING_NEXTSYNC_HTTP_TOKEN
    _tok_saved = (_cfgd.get(_tok_on), _cfgd.get(_tok))
    _cfgd[_tok_on], _cfgd[_tok] = "false", ""
    for _w, _set in ((win.settings_http_token_checkbox,
                      lambda: win.settings_http_token_checkbox.setChecked(False)),
                     (win.settings_http_token_edit,
                      lambda: win.settings_http_token_edit.setText(""))):
        _w.blockSignals(True)
        _set()
        _w.blockSignals(False)

    def _ask_toast():
        QApplication.processEvents()
        _t = win._live_toasts[-1]
        return (_t, {b.text(): b for b in _t.findChildren(_QPushButton)},
                " ".join(l.text() for l in _t.findChildren(QLabel)))

    _ans = []
    win._token_question_ui("10.0.0.7", _ans.append)
    _t1, _b, _txt = _ask_toast()
    check("no token set up: the first question offers to turn the protection on, Yes or No",
          set(_b) == {"Yes", "No"} and "generate a new random token" in _txt
          and "remains unencrypted" in _txt and "10.0.0.7" not in _txt, _txt[:80])
    _b["No"].click()
    wait_until(lambda: _ans == [None], 3, "the No to the first question")
    check("No to it: the machine is refused and nothing is turned on",
          _ans == [None] and _cfgd.get(_tok_on) == "false" and not _cfgd.get(_tok)
          and not win.settings_http_token_checkbox.isChecked(), repr(_ans))

    del _ans[:]
    win._token_question_ui("10.0.0.7", _ans.append)
    _t1, _b, _txt = _ask_toast()
    _b["Yes"].click()
    wait_until(lambda: win._live_toasts[-1] is not _t1, 3, "the second question")
    _t2, _b, _txt = _ask_toast()
    _made = (_cfgd.get(_tok) or "")
    check("Yes to it: the protection is on with a new 64-character token, saved and shown",
          _cfgd.get(_tok_on) == "true" and len(_made) == 64
          and win.settings_http_token_checkbox.isChecked()
          and win.settings_http_token_edit.text() == _made
          and "nextsync_http_token_enabled=true" in cfg_lines(), repr(len(_made)))
    check("...then the second question names the machine and says UNENCRYPTED",
          set(_b) == {"Yes", "No"} and "10.0.0.7" in _txt and "UNENCRYPTED" in _txt
          and _ans == [], _txt[:80])
    _b["Yes"].click()
    wait_until(lambda: len(_ans) == 1, 3, "the Yes to the second question")
    check("Yes to that: the machine is answered with the token", _ans == [_made],
          repr([len(a or "") for a in _ans]))

    del _ans[:]
    win._token_question_ui("10.0.0.8", _ans.append)
    _t3, _b, _txt = _ask_toast()
    check("the protection on: one question only, the machine's",
          _t3 is not _t2 and "10.0.0.8" in _txt and "UNENCRYPTED" in _txt, _txt[:80])
    _b["No"].click()
    wait_until(lambda: _ans == [None], 3, "the No to the second question")
    check("No to it: refused, and the token stays as it was",
          _ans == [None] and _cfgd.get(_tok) == _made and _cfgd.get(_tok_on) == "true",
          repr(_ans))
    check("the console never shows the token",
          not any(_made in win.nextsync_log.item(i).text()
                  for i in range(win.nextsync_log.count())))
    # As it was, saved: the box's own handler writes the file.
    _cfgd[_tok] = _tok_saved[1] or ""
    win.settings_http_token_edit.setText(_tok_saved[1] or "")
    win.settings_http_token_checkbox.setChecked(
        str(_tok_saved[0] or "").strip().lower() in ("true", "1", "yes", "on"))
    QApplication.processEvents()
    if win.settings_http_token_checkbox.isChecked() is False:
        _cfgd[_tok_on] = "false"

    # The stack page is the CONTAINER (explorer + mini log) since the RE
    # view grew its own log strip; the explorer widget lives inside it -
    # one level deeper since 9.7.21, which put the two on either side of a
    # splitter, so the test walks the ancestry rather than naming a parent.
    def _inside(child, ancestor):
        while child is not None:
            if child is ancestor:
                return True
            child = child.parent()
        return False
    check("the Remote Explorer container is the visible page of the log stack",
          win.nextsync_log_stack.currentWidget() is win._re_container
          and _inside(re_widget, win._re_container),
          str(win.nextsync_log_stack.currentWidget()))
    check("the Remote Explorer is actually visible", re_widget.isVisible())
    check("the mini log is built and visible below the panes",
          win._re_mini_log is not None and win._re_mini_log.isVisible())

    # Both file panes: the local tree and the Next tree.
    trees = re_widget.findChildren(QTreeView)
    check("both explorer panes rendered", len(trees) >= 2, f"{len(trees)} trees")
    check("both explorer panes are visible and have a width",
          all(t.isVisible() and t.width() > 0 for t in trees),
          str([(t.isVisible(), t.width()) for t in trees]))

    # The navigation buttons (Up / Refresh / + Drive) and the transfer arrows,
    # plus the sync-root box's history clear button (9.7.22) - a
    # CompactButton for the same reason as the rest, and this exhaustive
    # list is its guard here: a relapse to a plain QPushButton drops it.
    # "Cancel" is the embedded operation panel's button (built hidden with
    # the pane; it stands in for the modal progress dialog's).
    labels = sorted(b.text() for b in re_widget.findChildren(CompactButton))
    check("both navigation bars' buttons rendered",
          labels == ["+ Drive", "Cancel", "Disconnect", "Refresh", "Refresh",
                     "Up", "Up", "✕"], str(labels))
    # Both panes carry a name filter (9.7.33). This is the only place the
    # widget is built inside the REAL app, so it is the only place the
    # lazy container's translate_widget_tree walk runs over it and the
    # only place the bar has a real width - a box that was built but
    # never added to a layout, or squeezed to nothing by the status
    # label's stretch, passes every headless check and fails on screen.
    check("each explorer bar carries its own name filter",
          re_widget.next_filter_edit.isVisible()
          and re_widget.local_filter_edit.isVisible()
          and re_widget.next_filter_edit
          is not re_widget.local_filter_edit,
          "next=%d local=%d" % (re_widget.next_filter_edit.width(),
                                re_widget.local_filter_edit.width()))
    # PLACEMENT, not just existence. width() > 0 was the first cut and it
    # could not fail for either mode this comment names: the box is parented
    # to the widget 45 lines before it is added to the bar, so DELETING the
    # addWidget leaves an orphan at its unmanaged 100x30 default - visible,
    # non-zero, and painted under the local pane where nobody can see it.
    _bar = None
    for _b in re_widget.findChildren(QHBoxLayout):
        if any(_b.itemAt(_i).widget() is re_widget.next_filter_edit
               for _i in range(_b.count())):
            _bar = _b
            break
    check("the Next filter is really IN the Next bar, at its end",
          _bar is not None
          and _bar.itemAt(_bar.count() - 1).widget()
          is re_widget.next_filter_edit
          and any(_bar.itemAt(_i).widget() is re_widget.next_path_label
                  for _i in range(_bar.count())),
          "no bar" if _bar is None else "last=%r" % (
              _bar.itemAt(_bar.count() - 1).widget(),))
    # ...and a REAL width at a known window size. At the harness's default
    # 900px both stretch 0 and stretch 1 floor the box at ~31px, so the
    # resize is what makes this discriminate at all; it is undone straight
    # after so the rest of the phase sees the geometry it expects.
    #
    # BOTH floors are deliberately low. This bar carries Up, Refresh, the
    # machine combo, the rename button, Disconnect, the drive list and
    # + Drive before either of these two gets a pixel, so at a 1920 window
    # with the default split they measure ~53 and ~105. The check is here
    # to catch one of them being STARVED TO NOTHING by the other - which is
    # what stretch 0 on the box did (label 0 from 1600 down) - not to assert
    # a comfortable layout. Dragging the local/Next splitter is the real
    # recovery and it is persisted: measured at a 1400 pane, moving the
    # handle from 50/50 to 25/75 takes the box 62 -> 187 and the label
    # 123 -> 374.
    _was = win.size()
    win.resize(1920, 1000)
    QApplication.processEvents()
    check("neither the Next filter nor the status label is starved out",
          re_widget.next_filter_edit.width() >= 45
          and re_widget.next_path_label.width() >= 45,
          "box=%d label=%d" % (re_widget.next_filter_edit.width(),
                               re_widget.next_path_label.width()))
    win.resize(_was)
    QApplication.processEvents()
    # Enabled while OFFLINE, unlike every other Next-side control: the
    # machine switch runs _set_connected(False), so a box greyed there
    # would be wiped by the exact event the filter must survive.
    check("the Next filter stays live while nothing is connected",
          re_widget.next_filter_edit.isEnabled())
    # Both bars say the same word, and the label actually RENDERS - the
    # first cut shipped the Next box bare and it was reported at once.
    check("both bars are labelled Filter: , and both labels render",
          re_widget.next_filter_label.text() == "Filter: "
          and re_widget.local_filter_label.text() == "Filter: "
          and re_widget.next_filter_label.isVisible()
          and re_widget.next_filter_label.width() > 0,
          "%r/%d  %r" % (re_widget.next_filter_label.text(),
                         re_widget.next_filter_label.width(),
                         re_widget.local_filter_label.text()))

    # Disconnect (9.5.24) sits in the Next bar between the machine's name
    # and its drive, and is dead until a Next is actually connected.
    check("Disconnect is present but disabled while offline",
          re_widget.btn_disconnect.isVisible()
          and not re_widget.btn_disconnect.isEnabled())
    check("the transfer arrow buttons rendered",
          re_widget.btn_to_next.isVisible() and re_widget.btn_to_local.isVisible())
    check("the Remote Explorer server-control button is shown",
          win.nextsync_re_start_button.isVisible())
    # The retro toggle is the one thing pygame owns: it is hidden in this view
    # (and would be disabled anyway without pygame) — never a crash.
    check("the retro-log toggle is hidden in Remote Explorer mode",
          not win.nextsync_pygame_button.isVisible())

    # Switching back to Classic must not need pygame either.
    tabs.setCurrentIndex(TRANSFER_SUBTAB_CLASSIC)
    QCoreApplication.processEvents()
    check("Classic view falls back to the plain list log without pygame",
          win.nextsync_log_stack.currentWidget() is win.nextsync_log,
          str(win.nextsync_log_stack.currentWidget()))
    check("the retro toggle is back but cannot be armed without pygame",
          win.nextsync_pygame_button.isVisible())
    win.nextsync_pygame_button.setChecked(True)
    QCoreApplication.processEvents()
    check("arming the retro toggle without pygame declines instead of crashing",
          not win.nextsync_pygame_button.isChecked()
          and win.nextsync_log_stack.currentWidget() is win.nextsync_log,
          f"checked={win.nextsync_pygame_button.isChecked()}")

    # And back into the Remote Explorer once more (the widget is now cached).
    tabs.setCurrentIndex(TRANSFER_SUBTAB_REMOTE)
    QCoreApplication.processEvents()
    check("returning to the Remote Explorer still shows it",
          win.nextsync_log_stack.currentWidget() is win._re_container
          and re_widget.isVisible())

    # 9.7.62: browsing the LOCAL pane persists the folder it shows, so the
    # next build reopens on it (reported: the app closed with the pane on
    # one folder and reopened on the sync root). Drive the real widget and
    # read the real cfg. THE SYNC ROOT FOLLOWS: there is no 'Set current
    # folder as new sync root folder' button any more (Julien: "we set
    # automatically for the user the sync root folder to the root folder
    # he is in"), so the same move is on record as the sync root too -
    # in the host, in the cfg, with nothing asked and nothing said.
    _ldir = os.path.join(SCRATCH, "re_local_dir_11")
    os.makedirs(_ldir, exist_ok=True)
    _fwd_ldir = _ldir.replace("\\", "/")
    _root_before = [ln for ln in cfg_lines()
                    if ln.startswith("nextsync_explorerpath=")]
    _log_before = win.nextsync_log.count()
    _nav_toasts = []
    _real_toast = win._show_toast
    win._show_toast = lambda title, message="", **kw: _nav_toasts.append(
        (title, message))
    try:
        re_widget._set_local_dir(_ldir)
        QCoreApplication.processEvents()
        _want_ldir = "nextsync_re_local_dir=" + _fwd_ldir
        check("browsing the local pane persists the folder to hdfg.cfg",
              wait_until(lambda: _want_ldir in cfg_lines(), 5,
                         "the browsed local folder to reach the cfg"),
              _want_ldir + " | " + str([ln for ln in cfg_lines()
                                       if ln.startswith("nextsync_re_local")]))
        _want_root = "nextsync_explorerpath=" + _fwd_ldir
        check("...and the sync root follows it into hdfg.cfg",
              wait_until(lambda: _want_root in cfg_lines(), 5,
                         "the followed sync root to reach the cfg")
              and [_want_root] != _root_before,
              _want_root + " | " + str([ln for ln in cfg_lines()
                                       if ln.startswith("nextsync_explorerpath=")]))
        check("...the host's sync root is the folder the pane shows",
              win._re_sync_root == _fwd_ldir
              and re_widget.sync_root() == _fwd_ldir,
              f"{win._re_sync_root!r} {re_widget.sync_root()!r}")
        check("...with no 'Set current folder as new sync root folder' button",
              not hasattr(re_widget, "local_set_syncroot_button")
              and not any("sync root" in b.text().lower()
                          for b in re_widget.findChildren(_QPushButton)))
        check("...no toast, and not one line on the NextSync console",
              _nav_toasts == [] and win.nextsync_log.count() == _log_before,
              f"{_nav_toasts} {win.nextsync_log.count() - _log_before}")
        check("...and the Start button still ready",
              win.nextsync_re_start_button.isEnabled())
        _phase11_sync_root_review(win, re_widget, _ldir, _nav_toasts)
    finally:
        win._show_toast = _real_toast
    app.quit()


def _phase11_sync_root_review(win, re_widget, ldir, toasts):
    """The sync root FOLLOWS the local pane - but not anywhere (9.7.85, review).

    Driven through the real widget, the real host handlers and the real
    hdfg.cfg of this phase. `ldir` is the folder the pane is on, and so the
    sync root on record; `toasts` collects whatever the app says.

      A. a drive root or the home folder never becomes the saved sync root
         by being walked to (a Classic sync sends everything under its
         root): the pane shows it, the root stays, nothing is said, and the
         path box's tooltip names the real root. The Legacy tab's drive box
         moves this pane too: it must not rewrite the root either.
      B. a relative path typed in the box ('..') is read against the folder
         shown and saved ABSOLUTE.
      C. one navigation step writes hdfg.cfg ONCE (it used to be written by
         each of the three handlers the step reaches).
      D. a root that was deleted since is not handed back by the adoption.
    """
    import builtins
    fwd = ldir.replace("\\", "/")
    root_line = "nextsync_explorerpath=" + fwd

    def settle():
        for _ in range(4):               # the single-shot save, the box restore
            QCoreApplication.processEvents()
            time.sleep(0.02)

    def same(a, b):
        def n(p):
            return os.path.normcase((p or "").replace("\\", "/").rstrip("/"))
        return bool(a) and bool(b) and n(a) == n(b)

    def local_line():
        return next((ln.split("=", 1)[1] for ln in cfg_lines()
                     if ln.startswith("nextsync_re_local_dir=")), "")

    def quiet():
        """Let what else writes hdfg.cfg or the console by itself run dry,
        none of it this pane's doing: the Legacy tab's debounced "ready to
        sync" preview (the phase visited that tab: its timer prints six
        console lines and saves a moment later), and Wizzy's own start,
        2.2 s after launch, which records that its intro was shown."""
        timer = getattr(win, "_nextsync_prepare_timer", None)
        wait_until(lambda: timer is None or not timer.isActive(), 15,
                   "the Legacy tab's sync preview to settle")
        wizard = getattr(win, "_wizard", None)
        # (_started exists only once that step has run.)
        wait_until(lambda: wizard is None or getattr(wizard, "_started", False), 15,
                   "Wizzy's start-up step")
        settle()
    quiet()
    log_before = win.nextsync_log.count()
    del toasts[:]

    # ---- A: the drive root, the home folder, the Legacy tab's drive box ----
    drive = os.path.splitdrive(os.path.abspath(ldir))[0]
    drive_root = (drive + "/") if drive else "/"
    for name, folder in (("a drive root", drive_root),
                         ("the home folder", os.path.expanduser("~"))):
        re_widget.set_local_dir(folder)
        settle()
        check(f"{name}: the pane goes there", same(re_widget._browse_dir(), folder)
              or re_widget._browse_dir() == drive_root, repr(re_widget._browse_dir()))
        check(f"{name}: the sync root does NOT follow - the widget's, the host's",
              re_widget.sync_root() == fwd and win._re_sync_root == fwd,
              f"{re_widget.sync_root()!r} {win._re_sync_root!r}")
        check(f"{name}: the saved sync root is unchanged in hdfg.cfg",
              root_line in cfg_lines(),
              str([ln for ln in cfg_lines() if ln.startswith("nextsync_explorerpath=")]))
        check(f"{name}: ...while the folder the pane is on IS remembered, for the next start",
              wait_until(lambda f=folder: same(local_line(), f), 5,
                         "the browsed folder to reach the cfg"), repr(local_line()))
        tip = re_widget.local_path_edit.toolTip()
        check(f"{name}: the path box's tooltip shows the real sync root, and says it stays",
              fwd in tip and "The sync root stays" in tip
              and "it is the NextSync sync root" not in tip, repr(tip))
        check(f"{name}: Start stays ready (there is a sync root), and nothing is said",
              win.nextsync_re_start_button.isEnabled() and toasts == []
              and win.nextsync_log.count() == log_before,
              f"{toasts} {win.nextsync_log.count() - log_before}")
    re_widget.set_local_dir(ldir)
    settle()
    check("back on a folder that may be one: the tooltip is the usual one again",
          "it is the NextSync sync root" in re_widget.local_path_edit.toolTip()
          and "stays" not in re_widget.local_path_edit.toolTip())
    box = win.nextsync_diskdrive
    pick = next((k for k in range(box.count())
                 if same(box.itemText(k).rstrip("\\/"), drive)), -1)
    if drive and pick >= 0:
        box.setCurrentIndex(pick)
        win.nextsync_update_root_drive()     # what the box's `activated` calls
        settle()
        check("the Legacy tab's drive box moves this pane to the drive's root...",
              re_widget._browse_dir() == drive_root, repr(re_widget._browse_dir()))
        check("...and does not rewrite the saved sync root",
              root_line in cfg_lines() and win._re_sync_root == fwd,
              str([ln for ln in cfg_lines() if ln.startswith("nextsync_explorerpath=")]))
        re_widget.set_local_dir(ldir)
        settle()
    else:
        print("SKIP the Legacy drive box (no drive letter here)")

    # ---- B: a relative path typed in the box ----
    sub = os.path.join(ldir, "typed sub")
    os.makedirs(sub, exist_ok=True)
    fwd_sub = sub.replace("\\", "/")
    re_widget.set_local_dir(sub)
    settle()
    check("premise: the pane and the sync root are on the sub-folder",
          re_widget._browse_dir() == fwd_sub and win._re_sync_root == fwd_sub,
          f"{re_widget._browse_dir()!r} {win._re_sync_root!r}")
    re_widget.local_path_edit.setText("..")
    re_widget._on_path_edit()                # what pressing Enter in the box does
    settle()
    check("'..' typed in the box is read against the folder shown: its parent",
          re_widget._browse_dir() == fwd, repr(re_widget._browse_dir()))
    check("...and what is saved is ABSOLUTE: the sync root and the folder browsed",
          wait_until(lambda: root_line in cfg_lines(), 5, "the absolute root in the cfg")
          and local_line() == fwd and win._re_sync_root == fwd,
          str([ln for ln in cfg_lines() if ln.startswith("nextsync_")][:6]))
    check("...no relative path in the configuration, the remembered list included",
          not any(ln.startswith("nextsync_") and (".." in ln.split("=", 1)[1])
                  for ln in cfg_lines()),
          str([ln for ln in cfg_lines() if ".." in ln]))
    re_widget.local_path_edit.setText(".")
    re_widget._on_path_edit()
    settle()
    check("'.' is the folder shown: nothing moves, nothing relative is saved",
          re_widget._browse_dir() == fwd and root_line in cfg_lines()
          and local_line() == fwd, repr(re_widget._browse_dir()))

    # ---- C: one navigation step, one write of hdfg.cfg ----
    real_open, writes = builtins.open, []
    cfg_key = os.path.normcase(os.path.abspath(CFG))

    def counting_open(file, mode="r", *a, **kw):
        try:
            if "w" in str(mode) and os.path.normcase(os.path.abspath(
                    os.fspath(file))) == cfg_key:
                # Who asked for the write: the caller of the cfg writer.
                import traceback
                writes.append(" < ".join(
                    f"{fr.name}:{fr.lineno}"
                    for fr in reversed(traceback.extract_stack(limit=6)[:-1])))
        except Exception:               # noqa: BLE001 - not a path: not the cfg
            pass
        return real_open(file, mode, *a, **kw)
    step = os.path.join(ldir, "one step")
    os.makedirs(step, exist_ok=True)
    fwd_step = step.replace("\\", "/")
    quiet()
    builtins.open = counting_open
    try:
        # The fullest step there is: a path typed in the box reports the
        # folder, the sync root that followed AND the remembered list.
        re_widget.local_path_edit.setText(step)
        re_widget._on_path_edit()
        check("a navigation step writes nothing before the event loop turns "
              "(the three handlers set their keys)", writes == [], str(writes))
        settle()
        check("...then hdfg.cfg is written ONCE for the whole step",
              len(writes) == 1, str(writes))
        settle()
        check("...and not again afterwards", len(writes) == 1, str(writes))
    finally:
        builtins.open = real_open
    lines = cfg_lines()
    check("that one write holds all three: the folder, the sync root, the remembered list",
          "nextsync_explorerpath=" + fwd_step in lines
          and "nextsync_re_local_dir=" + fwd_step in lines
          and any(ln.startswith("nextsync_explorerpath_history=") and fwd_step in ln
                  for ln in lines),
          str([ln for ln in lines if ln.startswith("nextsync_")][:8]))

    # ---- MCP's nextsync_set_sync_root says what really happened ----
    adapter = getattr(win, "_mcp_host_adapter", None)
    if adapter is None:
        print("SKIP MCP's set_sync_root (no MCP adapter in this run)")
    else:
        good = os.path.join(ldir, "mcp root")
        os.makedirs(good, exist_ok=True)
        fwd_good = good.replace("\\", "/")
        done, msg = adapter.set_sync_root(good)
        settle()
        check("MCP set_sync_root, a folder that may be one: set - the pane goes there, the "
              "sync root follows, the cfg has it",
              done is True and win._re_sync_root == fwd_good
              and re_widget._browse_dir() == fwd_good
              and wait_until(lambda: "nextsync_explorerpath=" + fwd_good in cfg_lines(), 5,
                             "MCP's sync root in the cfg"), f"{done} {msg}")
        for name, folder in (("a drive root", drive_root),
                             ("the home folder", os.path.expanduser("~"))):
            done, msg = adapter.set_sync_root(folder)
            settle()
            check(f"MCP set_sync_root, {name}: REFUSED with the reason - it used to answer "
                  "\"set\" - and nothing moved: the pane, the sync root, the cfg",
                  done is False and "cannot be the sync root" in msg and fwd_good in msg
                  and win._re_sync_root == fwd_good and re_widget._browse_dir() == fwd_good
                  and "nextsync_explorerpath=" + fwd_good in cfg_lines(), f"{done} {msg}")
        done, msg = adapter.set_sync_root(os.path.join(ldir, "no such folder"))
        check("MCP set_sync_root, a folder that is not there: refused as ever",
              done is False and "not a folder" in msg, f"{done} {msg}")

    # ---- D: a sync root deleted since is not handed back ----
    doomed = os.path.join(ldir, "deleted since")
    os.makedirs(doomed, exist_ok=True)
    re_widget.set_local_dir(doomed)
    settle()
    # The pane walks on to a folder the root does not follow to, so the root
    # on record is still the one about to go - and nothing holds it open.
    re_widget.set_local_dir(drive_root)
    settle()
    check("premise: the sync root is the folder about to go",
          same(win._re_sync_root, doomed) and same(re_widget.sync_root(), doomed),
          repr(win._re_sync_root))

    def removed():
        try:
            os.rmdir(doomed)
        except OSError:
            pass
        return not os.path.isdir(doomed)
    check("premise: it is gone", wait_until(removed, 10, "the folder to be removed"))
    quiet()
    log_before = win.nextsync_log.count()
    del toasts[:]
    got = win._re_adopt_sync_root()
    settle()
    check("the adoption never returns a root that is no longer a folder",
          bool(got) and os.path.isdir(got) and not same(got, doomed), repr(got))
    check("...the host and the pane are on the folder it gave instead",
          same(win._re_sync_root, got) and same(re_widget._browse_dir(), got)
          and os.path.isdir(re_widget.sync_root() or ""),
          f"{win._re_sync_root!r} {re_widget._browse_dir()!r} {re_widget.sync_root()!r}")
    check("...silently: no toast, not one line on the NextSync console",
          toasts == [] and win.nextsync_log.count() == log_before,
          f"{toasts} {win.nextsync_log.count() - log_before}")


def _phase12_cspect_in_background(win, toasts):
    """CSpect runs in the BACKGROUND and the card it holds is gated (9.7.51).

    Reported 2026-10-19: the whole window sat "Not Responding" for as long
    as CSpect ran, because launch_cspect started it with a blocking
    subprocess.run on the UI thread. Driven here through the REAL launcher
    with Popen swapped for a fake (CI has no CSpect), the fake being a
    process that stays "running" until the test lets it go - the state the
    old code could never be inspected in, since nothing else ran then.
    """
    import subprocess as _real_subprocess
    import threading as _th
    import zxnu_emulator_ops as _zeo
    import zxnu_main as _zm
    from zxnu_config import (IMAGE_WRITE_BUSY, describe_exit_code,
                             normalize_sd_image_path)
    from zxnu_i18n import ui_tr_now as _tr

    class _FakeOut:
        def __init__(self, lines, gate):
            self._lines, self._gate = list(lines), gate

        def readline(self, size=-1):
            if self._lines:
                return self._lines.pop(0)
            self._gate.wait(30)            # "running" until finish()
            return b""

        def close(self):
            pass

    class _FakePopen:
        made = []
        next_code = 0
        next_lines = [b"fake CSpect up\r\n"]

        def __init__(self, cmd, **kw):
            self.cmd, self.kw = cmd, kw
            self.gate = _th.Event()
            self.returncode = None
            self._code = _FakePopen.next_code
            self.stdout = _FakeOut(_FakePopen.next_lines, self.gate)
            _FakePopen.made.append(self)
            self.pid = 40000 + len(_FakePopen.made)

        def poll(self):
            if self.gate.is_set():
                self.returncode = self._code
            return self.returncode

        def wait(self, timeout=None):
            self.gate.wait(30)
            self.returncode = self._code
            return self.returncode

        def finish(self):
            self.gate.set()

    class _Shim:
        """subprocess with ONLY Popen replaced, and only in that module:
        patching subprocess.Popen itself would also swap the Popen that
        every hdfmonkey call's subprocess.run uses underneath."""
        Popen = _FakePopen

        def __getattr__(self, name):
            return getattr(_real_subprocess, name)

    cs_img = os.path.join(SCRATCH, "phase12-cspect.img")
    fake_exe = os.path.join(SCRATCH, "phase12-cspect", "CSpect.exe")
    os.makedirs(os.path.dirname(fake_exe), exist_ok=True)
    with open(cs_img, "wb") as fh:
        fh.write(b"\0" * 512)
    with open(fake_exe, "wb") as fh:
        fh.write(b"MZ")
    saved = (win.right_disk_image_path, _zm.right_disk_image_explorer_content,
             getattr(win, "_cspect_executable_path", None),
             getattr(win, "_cspect_from_downloads", False))
    key = win._image_state_key(cs_img)

    def _finished(proc, what):
        """Let *proc* exit; wait until its finished signal was delivered."""
        proc.finish()
        return wait_until(
            lambda: not getattr(win, "_cspect_signals_live", set()), 10, what)

    # The phase's own select_emulator_image() above starts an image load,
    # which fails without hdfmonkey and then CLEARS the loaded listing - in
    # the middle of this block if it is still running. Let it settle first.
    wait_until(lambda: not getattr(win, "_sdcard_controls_locked", False), 30,
               "the phase's own image load to settle")
    _zeo.subprocess = _Shim()
    try:
        win.right_disk_image_path = cs_img
        _zm.right_disk_image_explorer_content = [["fake.nex", "", "", ""]]
        # Not bundled: the launcher runs a bare "CSpect.exe" through the
        # shell, the path the old blocking code took for a PATH install.
        win._cspect_executable_path = os.path.join(SCRATCH, "nowhere", "CSpect.exe")
        win._cspect_from_downloads = False
        win._image_write_state.pop(key, None)
        win._images_held_by_us.pop(key, None)

        toasts.clear()
        t0 = time.monotonic()
        win._launch_cspect_fn()
        took = time.monotonic() - t0
        check("launch_cspect returns at once (CSpect runs in the background)",
              took < 2.0 and len(_FakePopen.made) == 1,
              f"{took:.2f}s, {len(_FakePopen.made)} launch(es)")
        if not _FakePopen.made:
            return
        proc = _FakePopen.made[0]
        check("it is still started through the shell, -mmc=<image> and all",
              proc.kw.get("shell") is True and "-mmc=" in proc.cmd
              and os.path.basename(cs_img) in proc.cmd, proc.cmd)
        check("the card is recorded as held by THAT process",
              proc in win._images_held_by_us.get(key, []))
        # The MCP server's emulator_processes names the emulator from the
        # launcher's own stamp. It used to search the whole command line
        # for "cspect" first, so a MAME booting a stock cspect-next-*.img
        # was listed as CSpect (found 2026-11-05).
        check("the launcher says which emulator the process is",
              getattr(proc, "zxnu_emulator", "") == "CSpect")
        _mcp_adapter = getattr(win, "_mcp_host_adapter", None)
        if _mcp_adapter is not None:
            _mcp_rows = [r for r in _mcp_adapter._processes_ui()
                         if r.get("pid") == proc.pid]
            check("MCP emulator_processes lists it as CSpect, on its card",
                  [(r.get("emulator"), r.get("image")) for r in _mcp_rows]
                  == [("CSpect", key)], str(_mcp_rows))
            # The same record with MAME's stamp and the very command line
            # that was mislabelled: "cspect" is in the image's name.
            _mame_like = _FakePopen(
                ["mame.exe", "specnext_ks2", "-hard1",
                 os.path.join(SCRATCH, "cspect-next-4gb.img")])
            _mame_like.zxnu_emulator = "MAME"
            win._images_held_by_us.setdefault(key, []).append(_mame_like)
            try:
                check("...and a MAME whose card is named cspect-next-*.img as MAME",
                      [r.get("emulator") for r in _mcp_adapter._processes_ui()
                       if r.get("pid") == _mame_like.pid] == ["MAME"])
            finally:
                win._images_held_by_us[key].remove(_mame_like)
                _FakePopen.made.remove(_mame_like)
        check("the SD Card tab is not locked while CSpect runs",
              not getattr(win, "_sdcard_controls_locked", False))
        check("every launch surface sees the card as busy",
              bool(win._emulator_launch_blocker("CSpect")))
        check("the Launch CSpect button is greyed while it runs",
              not win.button_start_cspect.isEnabled())

        why = win._image_write_blocker(cs_img)
        check("the write gate refuses the held card", bool(why), repr(why))
        check("_check_image_writable refuses it with the same words",
              win._check_image_writable(cs_img) == why)
        res = win.execute_hdf_monkey("put", cs_img, extra_argv=[cs_img, "/x.img"])
        check("an hdfmonkey WRITE is refused without running hdfmonkey",
              res.returncode == -1 and list(res.args)[1:2] == ["put"]
              and (res.stderr or b"").decode("utf-8") == why, repr(res))
        res2 = win.execute_hdf_monkey("ls", cs_img, extra_argv=["/"],
                                      silent=True, prompt_if_missing=False)
        check("a READ is never refused",
              (res2.stderr or b"").decode("utf-8", "replace") != why)
        check("the refusal reaches the UI thread as one red toast",
              wait_until(lambda: any(t[0] == _tr("Disk image in use")
                                     and t[1] == why and t[2] == "red"
                                     for t in toasts), 5, "image-in-use toast"))

        # The same card under ANOTHER spelling (a local explorer's Unzip
        # target through a junction / symlink) is the same file: refused.
        alias = SCRATCH + "-alias"
        made_alias = False
        try:
            if sys.platform == "win32":
                import _winapi
                _winapi.CreateJunction(SCRATCH, alias)
            else:
                os.symlink(SCRATCH, alias)
            made_alias = True
        except (OSError, AttributeError):
            pass
        if made_alias:
            try:
                via = os.path.join(alias, os.path.basename(cs_img))
                # (The reason names the path the user acted on.)
                check("the held card is recognised through a junction/symlink",
                      win._image_state_key(via) != key
                      and bool(win._image_write_blocker(via)),
                      repr(win._image_write_blocker(via)))
            finally:
                # The LINK only - never a recursive delete through it.
                if sys.platform == "win32":
                    os.rmdir(alias)
                else:
                    os.unlink(alias)

        # A double click (or a click queued while the old code froze the
        # window) lands while the first CSpect is running: refused.
        toasts.clear()
        win._launch_cspect_fn()
        check("a second launch on the held card is refused, and says so",
              len(_FakePopen.made) == 1 and any(t[2] == "red" for t in toasts),
              f"{len(_FakePopen.made)} launch(es), {toasts}")

        toasts.clear()
        check("the exit is reported back to the UI thread",
              _finished(proc, "CSpect finished signal"))
        check("a normal close shows no failure toast",
              not [t for t in toasts if t[2] == "red"], str(toasts))
        check("the exit is logged",
              recent_log(win, _tr("CSpect exited with code {code}.").format(code=0), n=20))
        check("the card is free again by itself",
              win._image_write_blocker(cs_img) == ""
              and win._emulator_launch_blocker("CSpect") == "")
        check("the exited process is pruned from the record",
              key not in win._images_held_by_us)
        check("and the Launch CSpect button comes back",
              win.button_start_cspect.isEnabled())

        # A CSpect the app found on disk (bundled) that exits 1 at once
        # failed by itself: say it stopped, with its own last words.
        win._cspect_executable_path = fake_exe
        win._cspect_from_downloads = True
        _FakePopen.next_code = 1
        _FakePopen.next_lines = [b"Unhandled Exception: boom\r\n"]
        toasts.clear()
        win._launch_cspect_fn()
        proc2 = _FakePopen.made[-1]
        check("the bundled copy is launched by its absolute path, from its folder",
              fake_exe in proc2.cmd and proc2.kw.get("cwd") == os.path.dirname(fake_exe),
              f"{proc2.cmd} cwd={proc2.kw.get('cwd')}")
        _finished(proc2, "quick CSpect failure")
        early = _tr("CSpect stopped right after starting (exit code {code}).").format(
            code=describe_exit_code(1))
        check("a quick failure toasts that CSpect stopped right after starting",
              any(t[1] == early and t[2] == "red" for t in toasts), str(toasts))
        check("with CSpect's own last words in the log",
              recent_log(win, "CSpect: Unhandled Exception: boom", n=20))

        # A bare CSpect.exe the shell could not find: cmd /c answers 1
        # (measured - not 9009), sh answers 127.
        win._cspect_executable_path = os.path.join(SCRATCH, "nowhere", "CSpect.exe")
        win._cspect_from_downloads = False
        _FakePopen.next_code = 1 if sys.platform == "win32" else 127
        _FakePopen.next_lines = [b"'CSpect.exe' is not recognized\r\n"]
        toasts.clear()
        win._launch_cspect_fn()
        _finished(_FakePopen.made[-1], "CSpect not found")
        missing = (_tr("ERROR: CSpect.exe is not present in the same local "
                       "directory as zx-next-unite. Please install it from "
                       "http://cspect.org") if sys.platform == "win32" else
                   _tr("On MacOS and Linux mono is required as it runs under "
                       "it. Please make sure mono is installed."))
        check("a program the shell could not find says what to install",
              any(t[1] == missing and t[2] == "red" for t in toasts), str(toasts))

        # A CSpect this app did NOT start (one left by an earlier Unite, or
        # run by hand) holds -mmc with FULL read/write sharing, so the r+b
        # open in _check_image_writable succeeds against it. The probe sees
        # it; the write check re-probes that cached verdict and refuses.
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            _k32.CreateFileW.restype = wintypes.HANDLE
            _k32.CreateFileW.argtypes = [
                wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                wintypes.HANDLE]
            win.right_disk_image_path = cs_img
            win._images_held_by_us.pop(key, None)
            h = _k32.CreateFileW(cs_img, 0xC0000000, 0x00000003, None, 3, 0, None)
            if h != wintypes.HANDLE(-1).value:
                try:
                    win._reprobe_and_regate(cs_img)
                    busy_msg = _tr(".img file {path} already in use.").format(
                        path=normalize_sd_image_path(cs_img))
                    check("a CSpect-style shared lock this app did not start is probed busy",
                          win._image_write_state.get(key) == IMAGE_WRITE_BUSY,
                          repr(win._image_write_state.get(key)))
                    check("...and a write into that image is refused",
                          win._check_image_writable(cs_img) == busy_msg,
                          repr(win._check_image_writable(cs_img)))
                finally:
                    _k32.CloseHandle(h)
                check("a launch surface shows that holder while it lasts",
                      not win.button_start_cspect.isEnabled())
                check("once that holder is gone the write is allowed again",
                      win._check_image_writable(cs_img) is None,
                      repr(win._check_image_writable(cs_img)))
                # The write check's re-probe RE-GATES: the hover re-check
                # could not, since it compares against the (now free) cache.
                check("...and that re-probe gives the Launch button back by itself",
                      win.button_start_cspect.isEnabled())

        # ---- RS232 ESP emulation for CSpect (9.7.58): the UARTRS232 plugin.
        # Settings -> "RS232 ESP Emulation (CSpect)" makes the launch put
        # the plugin beside CSpect.exe, reuse or start the SAME espemu
        # worker MAME uses, and hand the plugin its endpoint in the
        # environment; unticked, the plugin is told "off" - a DLL left in
        # the folder must not decide for itself. The worker here is the
        # real one, really listening; only CSpect is the fake.
        import socket as _socket
        import zxnu_cspect_esp as _zce
        from zxnu_config import (SETTING_CSPECT_RS232_ESP, SETTING_CUSTOM,
                                 SETTING_MAME_RS232_ESP_PORT)
        cfgd = win._wizard._cfg          # MainWindow's configuration_dictionary
        plug_dir = os.path.dirname(fake_exe)
        plug_file = os.path.join(plug_dir, _zce.CSPECT_ESP_PLUGIN_FILE)
        ur_file = os.path.join(plug_dir, _zce.CSPECT_UART_REPLACEMENT_FILE)
        esp_keys = (SETTING_CSPECT_RS232_ESP, SETTING_CUSTOM,
                    SETTING_MAME_RS232_ESP_PORT)
        esp_saved = {k: cfgd.get(k) for k in esp_keys}
        with _socket.socket() as _probe:
            _probe.bind(("127.0.0.1", 0))
            esp_port = _probe.getsockname()[1]
        endpoint = f"127.0.0.1:{esp_port}"

        def _esp_launch(what):
            """One launch on the free card; the fake CSpect it made."""
            win.right_disk_image_path = cs_img
            win._images_held_by_us.pop(key, None)
            win._image_write_state.pop(key, None)
            before = len(_FakePopen.made)
            win._launch_cspect_fn()
            check(f"{what}: CSpect was launched",
                  len(_FakePopen.made) == before + 1,
                  f"{len(_FakePopen.made) - before} launch(es)")
            return _FakePopen.made[-1]

        def _esp_env_of(proc):
            return (proc.kw.get("env") or {}).get(_zce.CSPECT_ESP_ENV)

        try:
            win._cspect_executable_path = fake_exe
            win._cspect_from_downloads = True
            _FakePopen.next_code = 0
            _FakePopen.next_lines = [b"fake CSpect up\r\n"]
            check("with the box unticked the earlier launches told the "
                  "plugin to stay out",
                  _esp_env_of(proc2) == "off" and _esp_env_of(proc) == "off",
                  repr((_esp_env_of(proc), _esp_env_of(proc2))))
            check("...and put no plugin in the CSpect folder",
                  not os.path.exists(plug_file))

            cfgd[SETTING_MAME_RS232_ESP_PORT] = str(esp_port)
            cfgd[SETTING_CSPECT_RS232_ESP] = "true"
            p_on = _esp_launch("box ticked")
            check("ticked: the plugin is handed the worker's endpoint",
                  _esp_env_of(p_on) == endpoint, repr(_esp_env_of(p_on)))
            check("...in a full environment, not a bare one",
                  "PATH" in {k.upper() for k in (p_on.kw.get("env") or {})})
            check("the UARTRS232 plugin was put beside CSpect.exe, byte "
                  "for byte",
                  os.path.isfile(plug_file)
                  and open(plug_file, "rb").read() == _zce.plugin_bytes())
            srv = getattr(win, "_esp_emu", None)
            check("the RS232 ESP worker is running and this CSpect holds it",
                  srv is not None and srv.running and srv.port == esp_port
                  and win._esp_emu_users == 1,
                  f"{srv} users={getattr(win, '_esp_emu_users', None)}")
            try:
                _socket.create_connection(("127.0.0.1", esp_port), 3).close()
                listening = True
            except OSError:
                listening = False
            check("...and really listens where the plugin was told", listening)
            check("the log says how this launch reaches the network",
                  recent_log(win, _tr(
                      "RS232 ESP: CSpect uses the RS232 ESP emulation on "
                      "port {port} through the UARTRS232 plugin. That link "
                      "has no baud rate, so .sync5 and ZX Next Remote "
                      "connect at every speed (slow, default and "
                      "fast).").format(port=esp_port), n=30))
            check("...and that the plugin was installed",
                  recent_log(win, _tr(
                      "RS232 ESP: the UARTRS232 plugin {version} was "
                      "installed in the CSpect folder {folder}.").format(
                          version=_zce.plugin_version(), folder=plug_dir), n=30))
            check("the process says which port its ESP worker is on",
                  getattr(p_on, "zxnu_esp_port", None) == esp_port)
            _finished(p_on, "CSpect with the ESP emulation")
            check("the last emulator out stops the worker",
                  getattr(win, "_esp_emu", None) is None
                  and win._esp_emu_users == 0)

            # UARTReplacement (a REAL ESP on a serial port) installed in
            # the same folder: the emulation still takes the UART - the
            # plugin answers first - and the log says the real one rests.
            with open(ur_file, "wb") as fh:
                fh.write(b"MZ")
            p_ur = _esp_launch("UARTReplacement beside it")
            check("with UARTReplacement installed the emulation is still "
                  "used", _esp_env_of(p_ur) == endpoint, repr(_esp_env_of(p_ur)))
            check("...and the log says the real ESP is not used",
                  recent_log(win, _tr(
                      "RS232 ESP: the UARTReplacement plugin is installed "
                      "in this CSpect folder too. UARTRS232 takes the UART "
                      "for this launch; untick the CSpect RS232 ESP "
                      "emulation in Settings to use the real ESP instead."),
                      n=30))
            check("the plugin was already there: not announced again",
                  not recent_log(win, _tr(
                      "RS232 ESP: the UARTRS232 plugin {version} was "
                      "installed in the CSpect folder {folder}.").format(
                          version=_zce.plugin_version(), folder=plug_dir), n=6))
            _finished(p_ur, "CSpect beside UARTReplacement")
            os.remove(ur_file)

            # -com typed in the parameters: the user's real serial port.
            cfgd[SETTING_CUSTOM] = '-basickeys -zxnext -com="COM9:115200"'
            p_com = _esp_launch("-com typed")
            check("-com typed in the parameters keeps the emulation out",
                  _esp_env_of(p_com) == "off"
                  and getattr(win, "_esp_emu", None) is None,
                  repr(_esp_env_of(p_com)))
            check("...and the log says why",
                  recent_log(win, _tr(
                      "RS232 ESP: the CSpect launch parameters contain -com "
                      "(a real ESP on a serial port), so the RS232 ESP "
                      "emulation is not used for this launch."), n=30))
            _finished(p_com, "CSpect with -com")
            cfgd[SETTING_CUSTOM] = esp_saved[SETTING_CUSTOM] or ""

            # Two CSpects on the worker (the second launch is a file launch
            # with no card, so the image gate is not in its way): the first
            # one out must leave the worker to the other.
            p_a = _esp_launch("first of two")
            win.right_disk_image_path = ""
            win._launch_cspect_fn(fake_exe)
            p_b = _FakePopen.made[-1]
            check("a second CSpect joins the running worker",
                  p_b is not p_a and _esp_env_of(p_b) == endpoint
                  and win._esp_emu_users == 2 and win._esp_emu is not None
                  and win._esp_emu.port == esp_port,
                  f"users={win._esp_emu_users} env={_esp_env_of(p_b)!r}")
            p_a.finish()
            check("the first one out leaves the worker running for the other",
                  wait_until(lambda: win._esp_emu_users == 1, 10,
                             "one ESP reference dropped")
                  and win._esp_emu is not None and win._esp_emu.running)
            p_b.finish()
            check("...and the last one out stops it",
                  wait_until(lambda: getattr(win, "_esp_emu", None) is None, 10,
                             "the ESP worker to stop"))
            wait_until(lambda: not getattr(win, "_cspect_signals_live", set()),
                       10, "both CSpects to report")

            # Unticked again: "off", and the DLL stays where it is - the
            # toggle is the switch, nothing has to be deleted.
            cfgd[SETTING_CSPECT_RS232_ESP] = "false"
            p_off = _esp_launch("box unticked again")
            check("unticked again: the plugin is told off, the DLL is left "
                  "in the folder and no worker runs",
                  _esp_env_of(p_off) == "off" and os.path.isfile(plug_file)
                  and getattr(win, "_esp_emu", None) is None,
                  repr(_esp_env_of(p_off)))
            _finished(p_off, "CSpect with the box unticked")
        finally:
            for _k, _v in esp_saved.items():
                if _v is None:
                    cfgd.pop(_k, None)
                else:
                    cfgd[_k] = _v
            win._stop_esp_emulation()
            for _stale in (plug_file, ur_file):
                try:
                    os.remove(_stale)
                except OSError:
                    pass

        # ---- The UARTRS232 offer after an itch.io CSpect install / update
        # (9.7.58). A new build lands in its own version folder, without
        # the plugin: ask to install it there, then - only once it is there
        # and the Settings box is off - ask to tick the box. Nothing is
        # asked when there is nothing to do. The dialogs are faked (their
        # answers scripted); the deploy and the Settings checkbox are real.
        class _FakeButton:
            def __init__(self, text):
                self.text = text

        class _FakeBox:
            Question = Warning = AcceptRole = RejectRole = ActionRole = 0
            shown, answers, warnings = [], [], []

            def __init__(self, parent=None):
                self.title, self.text, self.buttons = "", "", []
                self._clicked = None

            def setIcon(self, _icon):
                pass

            def setTextFormat(self, _fmt):
                pass

            def setDefaultButton(self, _button):
                pass

            def setWindowTitle(self, title):
                self.title = title

            def setText(self, text):
                self.text = text

            def addButton(self, text, _role):
                self.buttons.append(_FakeButton(text))
                return self.buttons[-1]

            def exec(self):
                # True = the first button (accept), False = the last (not now).
                yes = _FakeBox.answers.pop(0) if _FakeBox.answers else False
                self._clicked = self.buttons[0] if yes else self.buttons[-1]
                _FakeBox.shown.append(
                    (self.title, self.text, [b.text for b in self.buttons]))

            def clickedButton(self):
                return self._clicked

            @staticmethod
            def warning(_parent, title, text):
                _FakeBox.warnings.append((title, text))

        class _FakeApp:
            busy = 0            # how many times a modal is "already up"

            @staticmethod
            def activeModalWidget():
                if _FakeApp.busy > 0:
                    _FakeApp.busy -= 1
                    return object()
                return None

        offer_title = _tr("Install the UARTRS232 plugin?")
        enable_title = _tr("Enable the RS232 ESP emulation for CSpect?")
        done_toast = _tr("✅  UARTRS232 plugin installed")
        cs_box = win.settings_cspect_rs232_esp_checkbox
        box_was = cs_box.isChecked()
        offer_saved = (_zeo.QMessageBox, _zeo.QApplication, _zeo.deploy_plugin)

        def _offer(answers, *, plugin, ticked):
            """One run of the offer from a known state; the dialogs shown."""
            if plugin:
                _zce.deploy_plugin(plug_dir)
            else:
                try:
                    os.remove(plug_file)
                except OSError:
                    pass
            cs_box.setChecked(ticked)
            _FakeBox.shown, _FakeBox.warnings = [], []
            _FakeBox.answers = list(answers)
            toasts.clear()
            result = win._offer_cspect_esp_plugin()
            return result, [s[0] for s in _FakeBox.shown]

        _zeo.QMessageBox, _zeo.QApplication = _FakeBox, _FakeApp
        try:
            win._cspect_executable_path = fake_exe
            win._cspect_from_downloads = True

            res, titles = _offer([True, True], plugin=False, ticked=False)
            check("a new CSpect: the plugin is offered first, then the "
                  "Settings box", titles == [offer_title, enable_title], str(titles))
            check("...the first question names the plugin, the folder and "
                  "offers a way out",
                  "UARTRS232.dll" in _FakeBox.shown[0][1]
                  and os.path.basename(plug_dir) in _FakeBox.shown[0][1]
                  and _FakeBox.shown[0][2] == [
                      _tr("Install the UARTRS232 plugin"), _tr("Not now")],
                  str(_FakeBox.shown[0]))
            check("yes: the plugin lands beside CSpect.exe, byte for byte",
                  res is True and os.path.isfile(plug_file)
                  and open(plug_file, "rb").read() == _zce.plugin_bytes())
            check("yes again: the Settings box is ticked and saved",
                  cs_box.isChecked()
                  and cfgd.get(SETTING_CSPECT_RS232_ESP) == "true",
                  repr(cfgd.get(SETTING_CSPECT_RS232_ESP)))
            check("...and one green toast says what was done",
                  any(t[0] == done_toast and t[2] == "green" for t in toasts),
                  str(toasts))

            res, titles = _offer([], plugin=True, ticked=True)
            check("nothing to do (plugin there, box ticked): nothing is asked",
                  res is True and titles == [] and not toasts, str(titles))

            res, titles = _offer([False], plugin=True, ticked=False)
            check("plugin already there, box off: only the box is offered",
                  titles == [enable_title], str(titles))
            check("...'not now' leaves it off",
                  not cs_box.isChecked()
                  and cfgd.get(SETTING_CSPECT_RS232_ESP) == "false")

            res, titles = _offer([False], plugin=False, ticked=False)
            check("'not now' to the plugin: nothing is installed",
                  res is False and not os.path.exists(plug_file))
            check("...and the Settings box is NOT offered (ticking it would "
                  "install the plugin at the next launch behind that answer)",
                  titles == [offer_title], str(titles))

            res, titles = _offer([True], plugin=False, ticked=True)
            check("box already ticked: the plugin is offered, the box is not",
                  res is True and titles == [offer_title]
                  and os.path.isfile(plug_file), str(titles))

            _zeo.deploy_plugin = lambda _folder: (_zce.DEPLOY_FAILED, "boom")
            res, titles = _offer([True], plugin=False, ticked=False)
            _zeo.deploy_plugin = offer_saved[2]
            check("a folder that cannot be written: a warning with the "
                  "reason, and no second question",
                  res is False and titles == [offer_title]
                  and len(_FakeBox.warnings) == 1
                  and _FakeBox.warnings[0][0] == _tr("UARTRS232 plugin not installed")
                  and "boom" in _FakeBox.warnings[0][1]
                  and not cs_box.isChecked(), str(_FakeBox.warnings))

            # Another dialog is up (the OpenAL offer opens 400 ms after the
            # same toast): wait for the screen, never stack on it.
            _FakeApp.busy = 2
            res, titles = _offer([False], plugin=False, ticked=False)
            check("with another dialog up the offer does not open",
                  res is False and titles == [])
            check("...and comes back once the screen is free",
                  wait_until(lambda: [s[0] for s in _FakeBox.shown] == [offer_title],
                             10, "the deferred UARTRS232 offer"))

            # The plumbing: the install paths arm a one-shot flag, the
            # detection toast consumes it and schedules the offer.
            called = []
            real_offer = win._offer_cspect_esp_plugin
            win._offer_cspect_esp_plugin = lambda: called.append(1)
            try:
                win._cspect_esp_plugin_offer_pending = False
                win._show_emulator_detection_toast()
                QApplication.processEvents()
                time.sleep(1.2)
                QApplication.processEvents()
                check("a plain detection toast offers nothing", called == [])
                win._cspect_esp_plugin_offer_pending = True
                win._show_emulator_detection_toast()
                check("an armed detection toast consumes the flag",
                      win._cspect_esp_plugin_offer_pending is False)
                check("...and schedules the offer, once",
                      wait_until(lambda: called == [1], 10, "the scheduled offer"))
            finally:
                win._offer_cspect_esp_plugin = real_offer

            # ---- the MAME twin (9.7.63): one question, no plugin, asked by
            # _mame_finish_install (the in-app installer AND the startup
            # update share it) while Settings -> "RS232 ESP Emulation (Mame)"
            # is off; a yes ticks that box through its own handler.
            mame_title = _tr("Enable the RS232 ESP emulation for MAME?")
            mame_toast = _tr("✅  RS232 ESP emulation enabled for MAME")
            mame_box = win.settings_rs232_esp_checkbox
            mame_was = mame_box.isChecked()
            try:
                mame_box.setChecked(False)
                _FakeBox.shown, _FakeBox.answers = [], [True]
                toasts.clear()
                res = win._offer_mame_esp_emulation()
                check("MAME, box off, yes: one question, the box ticked and saved",
                      res is True and [b[0] for b in _FakeBox.shown] == [mame_title]
                      and mame_box.isChecked() and cfgd.get("mame_rs232_esp") == "true",
                      str(([b[0] for b in _FakeBox.shown], mame_box.isChecked(),
                           cfgd.get("mame_rs232_esp"))))
                check("...the question names the built-in card and the Settings box",
                      "esp8266_at" in _FakeBox.shown[0][1]
                      and "RS232 ESP Emulation (Mame)" in _FakeBox.shown[0][1]
                      and _FakeBox.shown[0][2] == [_tr("Enable it now"), _tr("Not now")],
                      str(_FakeBox.shown[0][2]))
                check("...the shared port / address widgets are live",
                      win.settings_rs232_esp_port_spinbox.isEnabled()
                      and win.settings_rs232_esp_ip_combo.isEnabled())
                check("...and the green toast", any(t[0] == mame_toast for t in toasts),
                      str(toasts))
                _FakeBox.shown, _FakeBox.answers = [], [True]
                res = win._offer_mame_esp_emulation()
                check("MAME, box already on: nothing asked",
                      res is True and _FakeBox.shown == [])
                mame_box.setChecked(False)
                _FakeBox.shown, _FakeBox.answers = [], [False]
                res = win._offer_mame_esp_emulation()
                check("MAME, not now: the box stays off",
                      res is False and [b[0] for b in _FakeBox.shown] == [mame_title]
                      and not mame_box.isChecked()
                      and cfgd.get("mame_rs232_esp") == "false")
                _FakeApp.busy = 2
                _FakeBox.shown, _FakeBox.answers = [], [False]
                res = win._offer_mame_esp_emulation()
                check("MAME, another dialog up: the offer waits",
                      res is False and _FakeBox.shown == [])
                check("...and asks once the screen is free",
                      wait_until(lambda: [b[0] for b in _FakeBox.shown] == [mame_title],
                                 10, "the deferred MAME RS232 ESP offer"))
            finally:
                mame_box.setChecked(mame_was)
        finally:
            _zeo.QMessageBox, _zeo.QApplication, _zeo.deploy_plugin = offer_saved
            cs_box.setChecked(box_was)
            for _k, _v in esp_saved.items():
                if _v is None:
                    cfgd.pop(_k, None)
                else:
                    cfgd[_k] = _v
            try:
                os.remove(plug_file)
            except OSError:
                pass

        # With NO image loaded, running a file is never gated - whatever an
        # earlier launch held.
        win.right_disk_image_path = ""
        check("with no image loaded a file launch is never blocked",
              win._emulator_launch_blocker("CSpect", autostart=True) == "")
    finally:
        _zeo.subprocess = _real_subprocess
        for p in _FakePopen.made:
            p.finish()
        wait_until(lambda: not getattr(win, "_cspect_signals_live", set()), 10,
                   "the fake CSpects to report")
        (win.right_disk_image_path, _zm.right_disk_image_explorer_content,
         win._cspect_executable_path, win._cspect_from_downloads) = saved
        win._images_held_by_us.pop(key, None)
        win._image_write_state.pop(key, None)
        win._refresh_emulator_launchability()
        for _stale in (cs_img, fake_exe):
            try:
                os.remove(_stale)
            except OSError:
                pass


def _phase12_mcp_image_download_guard(win):
    """image_download_nextzxos never replaces a file, in the real app (9.7.60).

    The download is always saved under the archive's own name and the image
    extracted next to it under that name, so a second download into a folder
    used to write over the first image, with everything put on that card
    since. Checked on the app's own adapter, called from a worker thread as
    the MCP server's HTTP thread calls it, with the download replaced by one
    that writes a small archive (no network in the suite): what is refused,
    that a refusal fetches nothing and writes nothing, what a free folder and
    overwrite still do, that the emulator gate keeps the last word, and an
    image that appears while the archive is downloading."""
    import threading as _th
    import zipfile as _zip
    import zxnu_mcp_ops
    from zxnu_mcp import McpToolError

    adapter = getattr(win, "_mcp_host_adapter", None)
    if adapter is None:
        check("MCP image download: the host adapter exists", False)
        return
    missing = object()
    real_download = zxnu_mcp_ops.download_nextzxos_archive
    real_blocker = getattr(win, "_image_write_blocker", missing)
    fetched = []

    def fake_download(url, save_path, progress=None, pump=None, overwrite=True):
        fetched.append((os.path.basename(save_path), overwrite))
        with _zip.ZipFile(save_path, "w" if overwrite else "x") as archive:
            archive.writestr("2gb/cspect-next-2gb.img",
                             b"FRESH IMAGE %d" % len(fetched))

    def run(dest, overwrite=False):
        """adapter.image_download on a worker thread; {'r': ...} or {'e': ...}."""
        box = {}

        def job():
            try:
                box["r"] = adapter.image_download("2gb", dest, False, overwrite)
            except Exception as ex:                          # noqa: BLE001
                box["e"] = ex
        _th.Thread(target=job, daemon=True).start()
        wait_until(lambda: "r" in box or "e" in box, 30, "image_download")
        return box

    def read(path):
        with open(path, "rb") as fh:
            return fh.read()

    tmp = tempfile.mkdtemp(prefix="zxnu-mcp-download-")
    try:
        zxnu_mcp_ops.download_nextzxos_archive = fake_download

        held = os.path.join(tmp, "held")
        os.makedirs(held)
        img = os.path.join(held, "cspect-next-2gb.img")
        with open(img, "wb") as fh:
            fh.write(b"MY WORK")
        box = run(held)
        why = str(box.get("e") or "")
        check("MCP image download: an image of that name is there -> refused",
              isinstance(box.get("e"), McpToolError), box)
        check("...nothing was fetched and nothing was written",
              fetched == [] and read(img) == b"MY WORK"
              and os.listdir(held) == ["cspect-next-2gb.img"], f"{fetched} {os.listdir(held)}")
        check("...and the refusal names the file and the ways on",
              "cspect-next-2gb.img (7 bytes" in why and f"image_load {img}" in why
              and "another dest_dir" in why and "overwrite=true" in why, why)

        ziponly = os.path.join(tmp, "ziponly")
        os.makedirs(ziponly)
        old_zip = os.path.join(ziponly, "cspect-next-2gb.zip")
        with open(old_zip, "wb") as fh:
            fh.write(b"OLD ARCHIVE")
        box = run(ziponly)
        check("MCP image download: the archive alone is there -> refused, untouched",
              isinstance(box.get("e"), McpToolError) and fetched == []
              and read(old_zip) == b"OLD ARCHIVE"
              and os.listdir(ziponly) == ["cspect-next-2gb.zip"], box)

        fresh = os.path.join(tmp, "not", "there", "yet")
        fresh_img = os.path.join(fresh, "cspect-next-2gb.img")
        box = run(fresh)
        got = box.get("r") or {}
        check("MCP image download: a free folder is created, downloaded into and extracted",
              got.get("ok") is True and got.get("loaded") is False
              and got.get("image") == fresh_img and read(fresh_img) == b"FRESH IMAGE 1", box)
        check("...the download having been told not to replace anything",
              fetched == [("cspect-next-2gb.zip", False)], fetched)
        box = run(fresh)
        why = str(box.get("e") or "")
        check("MCP image download: the same call again is refused, naming both files",
              isinstance(box.get("e"), McpToolError) and len(fetched) == 1
              and "cspect-next-2gb.zip (" in why and "cspect-next-2gb.img (" in why
              and "replace them" in why and read(fresh_img) == b"FRESH IMAGE 1", why)

        box = run(fresh, overwrite=True)
        got = box.get("r") or {}
        check("MCP image download: overwrite=True replaces both",
              got.get("ok") is True and fetched[-1] == ("cspect-next-2gb.zip", True)
              and len(fetched) == 2 and read(fresh_img) == b"FRESH IMAGE 2", box)

        win._image_write_blocker = lambda path: "an emulator holds it"
        box = run(fresh, overwrite=True)
        why = str(box.get("e") or "")
        check("MCP image download: an image an emulator holds is not replaced even with overwrite",
              isinstance(box.get("e"), McpToolError) and "an emulator holds it" in why
              and read(fresh_img) == b"FRESH IMAGE 2", why)
        if real_blocker is missing:
            del win._image_write_blocker
        else:
            win._image_write_blocker = real_blocker

        race = os.path.join(tmp, "race")
        race_img = os.path.join(race, "cspect-next-2gb.img")

        def racing_download(url, save_path, progress=None, pump=None, overwrite=True):
            fake_download(url, save_path, progress, pump, overwrite)
            with open(race_img, "wb") as fh:
                fh.write(b"SOMEONE ELSE'S")
        zxnu_mcp_ops.download_nextzxos_archive = racing_download
        box = run(race)
        why = str(box.get("e") or "")
        check("MCP image download: an image that appears during the download is not replaced",
              isinstance(box.get("e"), McpToolError) and "appeared during the download" in why
              and "cspect-next-2gb.img" in why and read(race_img) == b"SOMEONE ELSE'S", why)
    finally:
        zxnu_mcp_ops.download_nextzxos_archive = real_download
        if real_blocker is missing:
            if "_image_write_blocker" in vars(win):
                del win._image_write_blocker
        else:
            win._image_write_blocker = real_blocker
        shutil.rmtree(tmp, ignore_errors=True)


def _phase12_mcp_catalog_adapter(win):
    """The MCP server's catalogue adapter (9.7.58), in the real app.

    catalog_search / catalog_latest / catalog_random do not query the
    catalogues themselves: the adapter calls, on the UI thread, the handler
    the tab's own button is wired to and hands back the list the tab then
    shows. Checked here with those handlers replaced by scripted ones and
    the adapter called from a worker thread - as the MCP server's HTTP
    thread calls it - while this thread keeps the Qt loop turning: which
    handler each (kind, source) reaches, the tagging and trimming of the
    entries, the Unite! path reading the fan-out's end off its bulk flag,
    and the three ways it must say no (a search that never reports back, a
    Unite! search already running, a source that is not available).

    The app's OWN network traffic is the one thing the scripted handlers do
    not stop: zxnu_main's deferred startup activation runs the Unite!
    "Latest" fan-out (GetIt, ZXDB, zxArt - real fetches) whatever tab was
    restored. Its end - every source answered, or its 30 s watchdog - lowers
    the bulk flag and rebuilds the aggregation through closures this test
    cannot reach, and a source answering AFTER the watchdog rebuilds it
    through host._allinone_repopulate, the way zxnu_zxart_pane's result
    handler does. On a CI runner zxart.ee answered ~45 s after startup,
    inside this block, and the merged-list check read the fake GetIt and
    ZXDB rows plus twenty live zxArt productions (run 43003617922,
    test (3.10), 2026-11-11; the 3.13 job and the re-run passed). So the
    block first waits for that fan-out to END (bounded by its watchdog),
    then holds the host-reachable rebuild off for its duration - the fake
    Unite! handler writes the aggregation itself - and proves the immunity
    by landing a late zxArt answer mid-window on purpose."""
    import threading as _th
    from zxnu_mcp import McpToolError

    adapter = getattr(win, "_mcp_host_adapter", None)
    check("MCP: the host adapter exists whether or not the server is on",
          adapter is not None)
    if adapter is None:
        return
    names = ("_cross_search_getit", "_cross_search_zxdb", "_cross_search_zxart",
             "_itchio_cross_search", "getit_on_latest", "zxdb_on_random",
             "_allinone_on_search", "_allinone_on_latest", "_allinone_on_random",
             "_allinone_repopulate",
             "_getit_last_entries", "_zxdb_last_entries", "_zxart_last_entries",
             "_itchio_last_entries", "_allinone_all_entries",
             "_allinone_bulk_active", "_allinone_ac_block", "_itchio_connected")
    missing = object()
    saved = {n: getattr(win, n, missing) for n in names}
    calls = []

    def run(kind, source, query="", timeout=5.0):
        """adapter.catalog_query on a worker thread; {'r': ...} or {'e': ...}."""
        box = {}

        def job():
            try:
                box["r"] = adapter.catalog_query(kind, source, query, timeout)
            except Exception as ex:                          # noqa: BLE001
                box["e"] = ex
        _th.Thread(target=job, daemon=True).start()
        wait_until(lambda: "r" in box or "e" in box, timeout + 15,
                   f"catalog_query {kind} {source}")
        return box

    def handler(source, kind, entries, answer=True):
        """A tab handler that fills the pane's list, then calls back."""
        def fn(*args):
            cb = args[-1] if args and callable(args[-1]) else None
            calls.append((source, kind) + tuple(a for a in args if not callable(a)))
            setattr(win, f"_{source}_last_entries", list(entries))
            if answer and cb:
                QTimer.singleShot(30, cb)
        return fn

    getit_rows = [{"id": "a1", "title": "Alpha", "author": "x", "size": "1KB",
                   "category": "Game"}]
    zxdb_rows = [{"id": "0002259", "title": "Jet Set Willy", "year": 1984,
                  "_kind": "game"}]
    zxart_rows = [{"id": 9001, "title": "Some Demo", "_kind": "zxart_prod",
                   "_source": {"a whole": "server payload"}}]
    try:
        # The startup "Latest" fan-out must be OVER before anything here
        # reads the bulk flag: its end lowers the flag and rebuilds through
        # closures no host attribute reaches. Bounded by its own 30 s
        # watchdog from startup; the phase's earlier blocks have usually
        # outlasted it, so this costs nothing on a normal run.
        check("the startup Unite! Latest fan-out has ended before the "
              "catalogue checks (its watchdog bounds it)",
              wait_until(lambda: not getattr(win, "_allinone_bulk_active", False),
                         45, "the startup Unite! Latest fan-out to end"))
        # From here on, a late real answer (a slow catalogue) reaches the
        # aggregation only through host._allinone_repopulate: held off for
        # the block, and counted.
        repops = []
        win._allinone_repopulate = lambda: repops.append(1)
        win._allinone_bulk_active = False
        win._itchio_connected = True
        win._cross_search_getit = handler("getit", "search", getit_rows)
        win._cross_search_zxdb = handler("zxdb", "search", zxdb_rows)
        win._cross_search_zxart = handler("zxart", "search", zxart_rows)
        win._itchio_cross_search = handler("itchio", "search", [
            {"id": 777, "title": "Mine", "url": "https://me.itch.io/mine",
             "_fav_source": "itchio", "source": "itchio"}])
        win.getit_on_latest = handler("getit", "latest", getit_rows)
        win.zxdb_on_random = handler("zxdb", "random", zxdb_rows)

        rows = adapter.catalog_sources()
        by = {r["source"]: r for r in rows}
        check("MCP catalog_sources: the five sources, Unite! first",
              [r["source"] for r in rows] == ["unite", "getit", "zxdb", "zxart", "itchio"],
              [r["source"] for r in rows])
        check("...GetIt downloads; ZXDB and zxArt do not (as in the app)",
              by["getit"]["download"] is True and by["zxdb"]["download"] is False
              and by["zxart"]["download"] is False, by)
        check("...itch.io has a search but no Latest and no Random",
              by["itchio"]["search"] and not by["itchio"]["latest"]
              and not by["itchio"]["random"], by["itchio"])

        out = run("search", "getit", "alp")
        ok, msg, entries = out.get("r", (False, repr(out.get("e")), []))
        check("MCP search getit: runs the tab's own cross-search with the query",
              ok and calls[-1] == ("getit", "search", "alp"), f"{msg} {calls[-1:]}")
        check("...returns the list the tab now shows, tagged with its source",
              [e.get("title") for e in entries] == ["Alpha"]
              and entries[0].get("_fav_source") == "getit", entries)
        check("...as copies - the pane's own entries are not handed to another "
              "thread", entries[0] is not win._getit_last_entries[0]
              and "_fav_source" not in win._getit_last_entries[0])

        out = run("latest", "getit")
        check("MCP latest getit: the tab's Latest handler",
              out.get("r", (False,))[0] and calls[-1] == ("getit", "latest"), calls[-1:])
        out = run("random", "zxdb")
        ok, msg, entries = out.get("r", (False, repr(out.get("e")), []))
        check("MCP random zxdb: the tab's Random handler, each entry with its page",
              ok and calls[-1] == ("zxdb", "random")
              and str(entries[0].get("_url", "")).startswith("http"), entries)
        out = run("search", "zxart", "demo")
        ok, msg, entries = out.get("r", (False, repr(out.get("e")), []))
        check("MCP search zxart: the server's whole payload is not passed on",
              ok and "_source" not in entries[0]
              and entries[0].get("_fav_source") == "zxart", entries)
        out = run("search", "itchio", "mine")
        ok, msg, entries = out.get("r", (False, repr(out.get("e")), []))
        check("MCP search itchio: the library search",
              ok and entries[0].get("url") == "https://me.itch.io/mine", entries)

        out = run("latest", "itchio")
        check("MCP: itch.io has no Latest - refused, not invented",
              isinstance(out.get("e"), McpToolError)
              and "no 'latest'" in str(out["e"]), repr(out))
        win._itchio_connected = False
        out = run("search", "itchio", "mine")
        check("MCP: itch.io not connected is refused with the reason",
              isinstance(out.get("e"), McpToolError) and "itchio" in str(out["e"]),
              repr(out))
        win._itchio_connected = True

        # A run the user replaced never calls back (the panes drop a stale
        # generation's callback): an error after the timeout, not a list.
        win._cross_search_getit = handler("getit", "search", getit_rows, answer=False)
        t0 = time.monotonic()
        out = run("search", "getit", "alp", timeout=1.0)
        ok, msg, entries = out.get("r", (True, "", ["?"]))
        check("MCP: a search that never reports back is an error after the "
              "timeout, never an empty success",
              ok is False and "did not finish" in msg and entries == []
              and 0.9 <= time.monotonic() - t0 < 8, f"{ok} {msg}")
        win._cross_search_getit = handler("getit", "search", getit_rows)
        out = run("search", "getit", "alp")
        check("...and the next one is served (the lock was released)",
              out.get("r", (False,))[0] is True, repr(out))

        # Unite!: its handlers take no callback; the end of the fan-out is
        # the bulk flag going down, after one merged rebuild.
        merged = [dict(getit_rows[0], _fav_source="getit"),
                  dict(zxdb_rows[0], _fav_source="zxdb"),
                  dict(zxart_rows[0], _fav_source="zxart")]

        live_zxart = [dict(id=606083, title="Gorbat Story", year="2025",
                           _kind="zxart_prod")]

        def late_landing():
            """A real zxArt answer landing late, exactly as the zxArt pane's
            result handler lands one: the pane's list, then the rebuild the
            host exposes. Fired mid-window and right after the flag drops -
            the two moments CI lost the race at."""
            win._zxart_last_entries = list(live_zxart)
            getattr(win, "_allinone_repopulate", lambda: None)()

        def unite(kind):
            def fn():
                calls.append(("unite", kind, win.allinone_search_input.text()))
                win._allinone_ac_block = True
                win._allinone_bulk_active = True
                win._allinone_all_entries = []          # mid-flight: nothing yet

                def finish():
                    win._allinone_all_entries = list(merged)
                    win._allinone_bulk_active = False
                QTimer.singleShot(200, late_landing)
                QTimer.singleShot(450, finish)
                QTimer.singleShot(460, late_landing)
            return fn
        win._allinone_on_search = unite("search")
        win._allinone_on_latest = unite("latest")
        win._allinone_on_random = unite("random")
        out = run("search", "unite", "alpha")
        ok, msg, entries = out.get("r", (False, repr(out.get("e")), []))
        check("MCP search unite: the query goes into the Unite! box and its own "
              "Search runs", ok and calls[-1] == ("unite", "search", "alpha"), calls[-1:])
        check("...the answer waits for the fan-out to END, then is the merged list",
              [e.get("_fav_source") for e in entries] == ["getit", "zxdb", "zxart"]
              and "_source" not in entries[2], entries)
        check("...a real catalogue answer landing late rebuilt nothing: the "
              "rebuild it reaches is held off for the block, and was reached",
              len(repops) >= 2 and [e.get("title") for e in entries]
              == ["Alpha", "Jet Set Willy", "Some Demo"],
              f"{len(repops)} {[e.get('title') for e in entries]}")
        out = run("latest", "unite")
        check("MCP latest unite: Unite!'s Latest",
              out.get("r", (False,))[0] and calls[-1][:2] == ("unite", "latest")
              and len(out["r"][2]) == 3, calls[-1:])
        out = run("random", "unite")
        check("MCP random unite: Unite!'s Random",
              out.get("r", (False,))[0] and calls[-1][:2] == ("unite", "random"), calls[-1:])
        win._allinone_bulk_active = True
        before = len(calls)
        out = run("latest", "unite")
        check("MCP: a Unite! search already running in the app is not trampled",
              isinstance(out.get("e"), McpToolError)
              and "already running" in str(out["e"]) and len(calls) == before, repr(out))
        win._allinone_bulk_active = False

        # Downloads the app does not offer are refused before any network.
        for source in ("zxdb", "zxart"):
            try:
                adapter.catalog_download(source, "1", None)
                refused = ""
            except McpToolError as ex:
                refused = str(ex)
            check(f"MCP: {source} downloads are refused, as in the app",
                  "does not offer downloads" in refused, refused)
        win._getit_last_entries = list(getit_rows)
        known = adapter._catalog_known_entry("getit", "a1")
        check("MCP: an entry the tabs listed is found again by its id",
              known is not None and known.get("title") == "Alpha", known)
        check("...and an id nobody listed is not",
              adapter._catalog_known_entry("getit", "nope") is None)
    finally:
        for n, v in saved.items():
            if v is missing:
                try:
                    delattr(win, n)
                except AttributeError:
                    pass
            else:
                setattr(win, n, v)
        try:
            win.allinone_search_input.blockSignals(True)
            win.allinone_search_input.clear()
            win.allinone_search_input.blockSignals(False)
        except (AttributeError, RuntimeError):
            pass


def _phase12_zxart_tiles_have_their_pictures(win):
    """The ZXArt.ee tab's gallery tiles show their PICTURE, not "FILE".

    Julien, with a screenshot of the tab in gallery view (9.7.84), every tile
    the grey "FILE" placeholder with the entry's title under it: "pictures
    are not rendering anymore and simply show 'File' instead".

    Two causes, both pinned here on the REAL tab with canned zxArt answers
    (no network: the pane's two fetchers are swapped for the phase):

    * Random in the Pictures view stamped its entries "zxart_pic", a kind
      nothing else in the app knows - every consumer asks for
      "zxart_picture". So the tile's fetcher took each picture for a
      production, found no imagesUrls on it and drew the typed placeholder,
      "FILE"; the table's detail and the downloads went the production's
      way too. Latest and Search were right all along (the parser's own
      kind), which is why it looked like something that used to work.
    * a picture address with a SPACE in it (zxArt's .webp file names have
      them: 'filename:312rv .webp') was handed to http.client as it was,
      which refuses it ("URL can't contain control characters"): that
      picture never came.

    The fetcher is driven directly (the gallery builds its cells only while
    it is on screen): what it hands a tile is what the tile shows."""
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    from PySide6.QtGui import QImage

    pane = sys.modules.get("zxnu_zxart_pane")
    view = getattr(win, "zxart_gallery_view", None)
    check("zxArt tiles: the pane and its gallery are there",
          pane is not None and view is not None)
    if pane is None or view is None:
        return

    def png():
        img = QImage(16, 12, QImage.Format_RGB32)
        img.fill(0xFF3366CC)
        held = QByteArray()
        buf = QBuffer(held)
        buf.open(QIODevice.WriteOnly)
        img.save(buf, "PNG")
        return bytes(held.data())

    picture_file = png()
    pictures = [{"id": str(700 + k), "title": title, "year": "1994",
                 "rating": "4.20", "type": "standard", "tags": [],
                 "imageUrl": "https://zxart.test/zximages/id=%d;border=0;"
                             "pal=srgb;type=standard;zoom=1" % (700 + k),
                 "originalUrl": "https://zxart.test/file/id:%d/filename:"
                                "p%d.scr" % (700 + k, k)}
                for k, title in enumerate(("Combat Lynx", "ZX Format V",
                                           "A third picture"))]
    prods = [{"id": "800", "title": "A production", "year": "2026",
              "votes": 3.9, "votesAmount": 2, "imagesUrls": [
                  "https://zxart.test/image/type:prodImage/id:801/"
                  "filename:312rv .webp"]},          # a space, as zxArt has
             {"id": "810", "title": "Another", "year": "2025", "imagesUrls": [
                 "https://zxart.test/image/type:prodImage/id:811/"
                 "filename:plain.webp"]}]
    asked, fetched = [], []

    def fetch_json(path, *_a, **_k):
        asked.append(path)
        if "/export:zxPicture/" in path:
            return {"totalAmount": len(pictures),
                    "responseData": {"zxPicture": [dict(p) for p in pictures]}}
        if "/export:zxProd/" in path:
            return {"totalAmount": len(prods),
                    "responseData": {"zxProd": [dict(p) for p in prods]}}
        return {"responseData": {}}            # releases, names: nothing

    def fetch_bytes(url, *_a, **_k):
        fetched.append(url)
        if any(ch <= " " for ch in url):
            # What http.client does with such an address.
            raise ValueError("URL can't contain control characters. "
                             f"{url!r} (found at least ' ')")
        return picture_file

    def tile(entry):
        """Run the tab's own thumbnail fetcher for one entry, as a gallery
        cell does, and return (the addresses it listed, the address of the
        picture it set or None)."""
        shots, shown = [], []
        view._thumb_fetch_cb(
            entry,
            lambda pm, url="": shown.append(url) if (
                pm is not None and not pm.isNull()) else None,
            lambda urls: shots.extend(urls or []),
            lambda _tags: None)
        # A long wait on purpose: the fetch shares the app's worker threads
        # with its own start-up lists, which are LIVE on a PC with a network
        # and can hold them for tens of seconds (seen once: 20 s was short).
        wait_until(lambda: bool(shown), 60, f"the picture of {entry.get('id')}")
        return shots, (shown[0] if shown else None)

    names = ("zxart_fetch_json", "_http_fetch_bytes_with_retry",
             "_zxart_prefetch_names_for_entries")
    saved = {n: getattr(pane, n) for n in names}
    combo = win.zxart_mode_combo
    mode_before = combo.currentIndex()
    # A tile's picture is fetched behind the gate every gallery shares (16
    # at a time), and this app's own start-up lists - live ones, on a
    # machine with a network - can hold all of it for a while: the phase's
    # fetches get a gate of their own.
    import threading as _th
    main = sys.modules.get(type(win).__module__)
    gate_before = getattr(main, "_THUMB_FETCH_SEM", None)
    # By letter walks zxArt's title order through zxnu_api's own fetcher
    # (zxart_letter_search), not the pane's: that one is canned too, so
    # that nothing of this phase reaches the network.
    api = sys.modules["zxnu_api"]
    api_fetch_before = api.zxart_fetch_json
    try:
        if gate_before is not None:
            main._THUMB_FETCH_SEM = _th.Semaphore(8)
        api.zxart_fetch_json = fetch_json
        pane.zxart_fetch_json = fetch_json
        pane._http_fetch_bytes_with_retry = fetch_bytes
        pane._zxart_prefetch_names_for_entries = lambda _entries: None

        def listed(view_key, action, what):
            combo.setCurrentIndex(combo.findData(view_key))
            QCoreApplication.processEvents()
            win._zxart_last_entries = []
            done = []
            action(lambda: done.append(True))
            wait_until(lambda: bool(done), 15, what)
            return list(win._zxart_last_entries)

        for action_name, action in (("Random", win.zxart_on_random),
                                    ("Latest", win.zxart_on_latest)):
            entries = listed("pictures", action,
                             f"zxArt Pictures, {action_name}")
            check(f"Pictures, {action_name}: the canned pictures are listed",
                  sorted(e.get("id") for e in entries) == ["700", "701", "702"],
                  str([e.get("id") for e in entries]))
            check(f"Pictures, {action_name}: every entry is of the kind the "
                  "whole app knows a picture by",
                  bool(entries) and all(e.get("_kind") == "zxart_picture"
                                        for e in entries),
                  str(sorted({e.get("_kind") for e in entries})))
            check(f"Pictures, {action_name}: the gallery counts each as an "
                  "entry with a picture",
                  bool(entries) and all(view._image_predicate(e)
                                        for e in entries))
            for e in entries:
                shots, shown = tile(e)
                want = (e.get("_source") or {}).get("imageUrl")
                check(f"Pictures, {action_name}: the tile of "
                      f"'{e.get('title')}' shows its picture, not the "
                      "\"FILE\" placeholder",
                      shots == [want] and shown == want
                      and not any(str(u).startswith("placeholder://")
                                  for u in shots), f"{shots} / {shown}")
        check("Pictures: no release was looked up for a picture (it is not "
              "a production)",
              not any("zxRelease" in p and p.endswith(("=700", "=701", "=702"))
                      for p in asked),
              str([p for p in asked if "zxRelease" in p][-6:]))

        # (By letter has its own test, on a zxArt that answers by title:
        # _phase12_zxart_letter_and_picture_search.)
        for view_key, action_name, action in (
                ("prods", "Random", win.zxart_on_random),
                ("prods", "Latest", win.zxart_on_latest)):
            entries = listed(view_key, action,
                             f"zxArt {view_key}, {action_name}")
            check(f"{view_key}, {action_name}: productions, as productions",
                  sorted(e.get("id") for e in entries) == ["800", "810"]
                  and all(e.get("_kind") == "zxart_prod" for e in entries),
                  str([(e.get("id"), e.get("_kind")) for e in entries]))
        del fetched[:]
        by_id = {e.get("id"): e for e in entries}
        shots, shown = tile(by_id["810"])
        check("a production's tile shows its first picture",
              shown == prods[1]["imagesUrls"][0] and shots == [shown],
              f"{shots} / {shown}")
        shots, shown = tile(by_id["800"])
        check("a picture address with a space in it is fetched all the "
              "same (the space escaped), and shown",
              shown == prods[0]["imagesUrls"][0]
              and any(u.endswith("filename:312rv%20.webp") for u in fetched),
              f"{shown} / {fetched}")
    finally:
        api.zxart_fetch_json = api_fetch_before
        for n, v in saved.items():
            setattr(pane, n, v)
        if gate_before is not None:
            main._THUMB_FETCH_SEM = gate_before
        try:
            combo.setCurrentIndex(mode_before)
            QCoreApplication.processEvents()
        except RuntimeError:
            pass


def _phase12_zxart_letter_and_picture_search(win):
    """The ZXArt.ee tab's "By letter" view and its picture search list what
    was asked for (9.7.85).

    Both asked zxArt for 'filter:title~<text>', which zxArt IGNORES today:
    whatever the letter and whatever the word, it answered the whole list,
    its totalAmount unchanged - so every letter showed the same productions
    and a picture search the newest pictures. Both now walk zxArt's title
    order (zxnu_api.zxart_letter_search / zxart_prefix_search), the list a
    Next is given for /u/list's k=1 and k=2.

    Driven on the REAL tab with a canned zxArt that behaves as the real one
    does - it ignores 'filter:title~' too, and answers 'order:title,asc' by
    title - so the old requests would fail here as they do out there. No
    network: zxnu_api's fetcher and the pane's are swapped for the phase.
    The walk is some dozen small requests: the test also holds that they
    are made off the UI thread, the tab busy but alive meanwhile."""
    import re as _re
    import threading as _th

    pane = sys.modules.get("zxnu_zxart_pane")
    api = sys.modules.get("zxnu_api")
    check("zxArt lists: the pane and the API module are there",
          pane is not None and api is not None)
    if pane is None or api is None:
        return
    prods = [{"id": str(900 + k), "title": title, "year": str(2026 - k)}
             for k, title in enumerate((
                 "Zebra", "Banana boat", "Amber", "Santa run", "3D Tanks", "Alpha",
                 "apple pie", "Beta", "Sand castle", "Aardvark", "Bz", "1942",
                 "Cobra", "Yeti", "Mole", "Night shift", "Quest", "Dizzy"))]
    pics = [{"id": str(950 + k), "title": title, "year": "1994", "type": "standard",
             "imageUrl": "https://zxart.test/zximages/id=%d" % (950 + k)}
            for k, title in enumerate(("Combat Lynx", "ZX Format V", "Cat nap",
                                       "Catalogue", "Dog", "castle", "Cathedral"))]
    asked, ui_thread, gate = [], _th.current_thread(), _th.Event()
    gate.set()

    def fetch_json(path, *_a, **_k):
        asked.append((path, _th.current_thread() is ui_thread))
        gate.wait(20)
        export = "zxPicture" if "/export:zxPicture/" in path else (
            "zxProd" if "/export:zxProd/" in path else "")
        if not export:
            return {"responseData": {}}
        rows = list(pics if export == "zxPicture" else prods)
        if "order:title,asc" in path:
            rows.sort(key=lambda r: r["title"].lower())
        # 'filter:title~...' is IGNORED, as zxArt ignores it: the whole list.
        start = int((_re.search(r"/start:(\d+)", path) or [0, 0])[1])
        limit = int((_re.search(r"/limit:(\d+)", path) or [0, len(rows)])[1])
        return {"totalAmount": len(rows),
                "responseData": {export: [dict(r) for r in rows[start:start + limit]]}}

    def titles():
        return [e.get("title") for e in win._zxart_last_entries]

    def settled(what):
        wait_until(lambda: not win._zxart_search_loading, 20, what)
        QCoreApplication.processEvents()

    def no_bytes(url, *_a, **_k):
        raise OSError("no picture is fetched in this test: " + str(url))

    not_yet = [{"title": "(not listed yet)"}]
    mode, letters = win.zxart_mode_combo, win.zxart_letter_combo
    before = (mode.currentIndex(), letters.currentIndex())
    saved = (api.zxart_fetch_json, pane.zxart_fetch_json,
             pane._zxart_prefetch_names_for_entries, pane._http_fetch_bytes_with_retry)
    try:
        api.zxart_fetch_json = pane.zxart_fetch_json = fetch_json
        pane._zxart_prefetch_names_for_entries = lambda _entries: None
        pane._http_fetch_bytes_with_retry = no_bytes
        settled("an earlier zxArt search")

        # ---- By letter ----
        mode.setCurrentIndex(mode.findData("byletter"))
        QCoreApplication.processEvents()
        settled("the view change")
        want = {"b": ["Banana boat", "Beta", "Bz"],
                "a": ["Aardvark", "Alpha", "Amber", "apple pie"],
                "s": ["Sand castle", "Santa run"], "x": []}
        for letter, expected in want.items():
            ix = letters.findData(letter)
            check(f"By letter: '{letter}' is in the list of letters", ix >= 0)
            if ix < 0:
                continue
            del asked[:]
            win._zxart_last_entries = list(not_yet)
            if letters.currentIndex() == ix:
                win.zxart_run_search("", 1)
            else:
                letters.setCurrentIndex(ix)          # the pick itself searches
            settled(f"By letter, {letter}")
            check(f"By letter '{letter}': the productions whose title STARTS WITH it, in the "
                  "order of their titles - and only those",
                  titles() == expected, str(titles()))
            check(f"By letter '{letter}': every one a production",
                  all(e.get("_kind") == "zxart_prod" for e in win._zxart_last_entries))
            check(f"By letter '{letter}': found by the walk over the title order, never by "
                  "'filter:title~', which zxArt ignores",
                  asked and not any("filter:title~" in p for p, _ui in asked)
                  and any("order:title,asc" in p for p, _ui in asked),
                  str([p for p, _ui in asked][-3:]))
            check(f"By letter '{letter}': every request was made off the UI thread",
                  not any(ui for _p, ui in asked), str([p for p, ui in asked if ui]))
        ix = letters.findData("#")
        if ix >= 0:
            letters.setCurrentIndex(ix)
            settled("By letter, #")
            check("By letter '#': the titles that start with a digit",
                  titles() == ["1942", "3D Tanks"], str(titles()))
        check("By letter: the status line counts what the letter has",
              "2 production(s)" in win.zxart_status_label.text(),
              win.zxart_status_label.text())

        # ---- the tab stays alive while the walk runs ----
        gate.clear()
        del asked[:]
        letters.setCurrentIndex(letters.findData("b"))
        check("the pick returns at once: the walk is under way on its own thread, the tab "
              "busy (its buttons held) and nothing listed yet",
              win._zxart_search_loading and not win.zxart_search_button.isEnabled())
        beats = []
        QTimer.singleShot(0, lambda: beats.append(1))
        wait_until(lambda: bool(asked), 10, "the walk's first request")
        for _ in range(5):
            QCoreApplication.processEvents()
            time.sleep(0.02)
        check("...while its first request is still out, the UI thread turns its event loop "
              "(a timer fires) and the walk says what it is doing",
              beats == [1] and win._zxart_search_loading
              and "starting with 'b'" in win.zxart_status_label.text(),
              f"{beats} {win.zxart_status_label.text()!r}")
        gate.set()
        settled("By letter, b, released")
        check("...and its list arrives when zxArt has answered",
              titles() == want["b"] and win.zxart_search_button.isEnabled(), str(titles()))

        # ---- the picture search ----
        mode.setCurrentIndex(mode.findData("pictures"))
        QCoreApplication.processEvents()
        settled("the Pictures view")
        for text, expected in (("cat", ["Cat nap", "Catalogue", "Cathedral"]),
                               ("combat", ["Combat Lynx"]), ("nothing", [])):
            del asked[:]
            win._zxart_last_entries = list(not_yet)
            win.zxart_run_search(text, 1)
            settled(f"Pictures, search {text}")
            check(f"Pictures, search '{text}': the pictures whose title starts with it, by title",
                  titles() == expected, str(titles()))
            check(f"Pictures, search '{text}': pictures, of the kind the app knows one by",
                  all(e.get("_kind") == "zxart_picture" for e in win._zxart_last_entries))
            check(f"Pictures, search '{text}': by the walk too, off the UI thread",
                  not any("filter:title~" in p for p, _ui in asked)
                  and any("export:zxPicture" in p and "order:title,asc" in p for p, _ui in asked)
                  and not any(ui for _p, ui in asked), str([p for p, _ui in asked][-3:]))
        del asked[:]
        win.zxart_run_search("", 1)
        settled("Pictures, no text")
        check("Pictures, no text: the newest, as ever (one request, by date)",
              titles() == [p["title"] for p in pics]
              and [p for p, _ui in asked if "export:zxPicture" in p]
              and all("order:date,desc" in p for p, _ui in asked if "export:zxPicture" in p),
              str(titles()))
    finally:
        gate.set()
        settled("the last zxArt search")
        api.zxart_fetch_json, pane.zxart_fetch_json = saved[0], saved[1]
        pane._zxart_prefetch_names_for_entries = saved[2]
        pane._http_fetch_bytes_with_retry = saved[3]
        try:
            # Signals held: a letter put back must not start a (live) search.
            letters.blockSignals(True)
            letters.setCurrentIndex(before[1])
            letters.blockSignals(False)
            mode.setCurrentIndex(before[0])      # a view change searches nothing
            QCoreApplication.processEvents()
        except RuntimeError:
            pass


def _phase12_favourite_of_an_old_random_picture(win):
    """A zxArt picture starred from Random pictures on 9.7.84 or earlier was
    saved with the kind "zxart_pic", one nothing knows: its Favourites tile
    drew "FILE" and its detail took a production's road. The configuration
    load reads it as what it is, "zxart_picture" (zxnu_api
    .zxart_repair_favorite, called on each favourite as it is loaded)."""
    api = sys.modules.get("zxnu_api")
    cfg_io = sys.modules.get("zxnu_config_io")
    check("favourites: the modules are there", api is not None and cfg_io is not None)
    if api is None or cfg_io is None:
        return
    old = {"source": "zxart", "_fav_source": "zxart", "id": "700", "title": "Combat Lynx",
           "_kind": "zxart_pic", "_source": {"imageUrl": "https://zxart.test/i/700"}}
    fixed = api.zxart_repair_favorite(dict(old))
    check("a favourite saved as 'zxart_pic' is read as a 'zxart_picture', nothing else touched",
          fixed == dict(old, _kind="zxart_picture"), str(fixed))
    untouched = [{"source": "zxart", "id": "1", "_kind": "zxart_picture"},
                 {"source": "zxart", "id": "2", "_kind": "zxart_prod"},
                 {"source": "zxdb", "id": "3", "_kind": "game"},
                 {"source": "getit", "id": "4"}]
    check("every other favourite comes back as it was",
          [api.zxart_repair_favorite(dict(e)) for e in untouched] == untouched
          and api.zxart_repair_favorite(None) is None and api.zxart_repair_favorite("x") == "x")
    with open(cfg_io.__file__, encoding="utf-8") as f:
        src = f.read()
    load = src[src.index("# Favorites\n"):]
    load = load[:load.index("config_loaded_with_success = True")]
    check("the configuration load repairs each favourite before it keeps it",
          "zxart_repair_favorite(_it)" in load
          and load.index("zxart_repair_favorite(_it)") < load.index("host._favorites.append(_it)"))
    view = getattr(win, "zxart_gallery_view", None)
    if view is not None:
        check("...and the gallery then counts it as an entry with a picture (it drew "
              "\"FILE\" for the old kind)",
              view._image_predicate(fixed) and not view._image_predicate(old),
              f"{view._image_predicate(fixed)} {view._image_predicate(old)}")


def inspect_phase12():
    # The resting state (no image loaded, or a failed load) must not hold
    # the SD Card lock: it would leave the hover re-check dead (review).
    _rw = find_win()
    check("SD Card controls are not locked in the resting state",
          _rw is not None and not getattr(_rw, "_sdcard_controls_locked", False))
    """With NO disk image loaded, the SD Card tab's LOCAL explorer must stay
    usable.

    The left pane browses the PC: it needs neither an image nor hdfmonkey, and
    its right-click menu carries the "Start <emulator> with <file>" actions,
    which boot a local file with no transfer. It was greyed out all the same,
    because the no-image resting state reuses set_all_buttons_disabled() — the
    blunt lock meant for transfers — so the actions were unreachable until an
    image happened to be loaded.

    The image-side half must STILL be disabled here: with no image there is
    nothing for it to act on, and that is what makes this a targeted fix rather
    than "enable everything"."""
    app = QApplication.instance()
    win = find_win()
    check("MainWindow found", win is not None)
    if win is None:
        app.quit()
        return

    # Guard the premise: this phase is only meaningful with no image loaded.
    img = (win.imageinput.currentText() or "").strip().strip('"')
    check("premise: no disk image is loaded", not img or not os.path.isfile(img),
          f"imageinput={img!r}")
    # With nothing loaded the gauge says so - and only then: a loaded image
    # it cannot measure says "Usage unavailable" (tests/test_image_usage.py).
    check("usage gauge says no image is loaded",
          win.image_usage_gauge.format() == "No image loaded",
          repr(win.image_usage_gauge.format()))

    local_widgets = (
        ("local file tree", win.treeview),
        ("local Up button", win.local_explorer_up_button),
        ("local Refresh button", win.local_explorer_refresh_button),
        ("local filter box", win.filtertext),
        ("local filter label", win.filterlabel),
        ("local drive combo", win.zx_next_unite_diskdrive),
    )
    for label, w in local_widgets:
        check(f"the {label} is usable without an image", w.isEnabled())

    # The image picker itself must obviously stay reachable, or no image could
    # ever be loaded.
    check("the image picker is still reachable",
          win.imageinput.isEnabled() and win.selectimage.isEnabled())

    # ...and the image-dependent half stays disabled: this is a targeted fix.
    for label, w in (("image tree", win.image_treeview),
                     ("->image transfer button", win.button_to_image),
                     ("->disk transfer button", win.button_to_disk),
                     ("in-image new-folder button", win.button_new_folder)):
        check(f"the {label} stays disabled with no image", not w.isEnabled())

    # A refusal to launch must be VISIBLE, not just logged. MAME needs an
    # image, and with the local explorer now usable without one, "Start MAME
    # with <file>" is reachable in exactly this state — from the NextSync tab
    # too, whose user never sees the SD Card tab's log window. So the refusal
    # has to toast. Driven through the real launcher, on the real refusal path.
    toasts = []
    real_toast = win._show_toast
    win._show_toast = lambda title, message="", **kw: toasts.append(
        (title, message, kw.get("variant")))
    try:
        launch_mame = getattr(win, "_launch_mame_fn", None)
        check("the MAME launcher is exposed on the window", launch_mame is not None)
        if launch_mame is not None:
            launch_mame()          # no image loaded -> must refuse
            check("refusing to launch MAME raises a toast, not just a log line",
                  len(toasts) == 1, f"{len(toasts)} toast(s)")
            if toasts:
                title, message, variant = toasts[0]
                check("the toast names the emulator", "MAME" in title, title)
                check("the toast body says what to do about it",
                      "image" in message.lower(), message)
                check("the toast is styled as a failure", variant == "red", str(variant))

        # REGRESSION (reported): "Start CSpect with file X" downloaded the file
        # and then nothing happened. launch_cspect wrapped its whole body in a
        # bare `if _right_disk_content():` with no else, so with no image
        # mounted it returned in total silence — no launch, no log, no toast.
        toasts.clear()
        launch_cspect = getattr(win, "_launch_cspect_fn", None)
        check("the CSpect launcher is exposed on the window",
              launch_cspect is not None)
        if launch_cspect is not None:
            launch_cspect()        # no image loaded -> must refuse, not vanish
            check("refusing to launch CSpect is never silent",
                  len(toasts) == 1, f"{len(toasts)} toast(s)")
            if toasts:
                check("the CSpect toast names the emulator",
                      "CSpect" in toasts[0][0], toasts[0][0])
                check("the CSpect toast says an image is needed",
                      "image" in toasts[0][1].lower(), toasts[0][1])

        # And the pre-flight check both emulators share reports the same thing,
        # so the Remote Explorer can ask BEFORE downloading anything.
        blocker = getattr(win, "_emulator_launch_blocker", None)
        check("a shared launch-precondition check is exposed",
              blocker is not None)
        if blocker is not None:
            # Launching the IMAGE needs an image — that is the Launch CSpect /
            # Launch Mame buttons' job, unchanged.
            check("with no image, launching the image itself is blocked (CSpect)",
                  bool(blocker("CSpect")), repr(blocker("CSpect")))
            check("with no image, launching the image itself is blocked (MAME)",
                  bool(blocker("MAME")), repr(blocker("MAME")))
            # Launching a downloaded FILE in CSpect does not: the Remote
            # Explorer fetches a program off the Next to the local disk and
            # runs it, with no SD image involved. Gating that on an image is
            # what produced the "Could not start CSpect — load a disk image
            # first" toast on a perfectly valid launch.
            check("running a downloaded FILE is never gated on an image (CSpect)",
                  blocker("CSpect", autostart=True) == "",
                  repr(blocker("CSpect", autostart=True)))
            # MAME does need one since 9.7.55: its Next boots NextZXOS from the
            # card (none: the firmware stalls at power-on) and NextZXOS is
            # what starts the file - said BEFORE the Remote Explorer downloads.
            check("running a FILE in MAME needs the image, and says why",
                  "NextZXOS" in blocker("MAME", autostart=True),
                  repr(blocker("MAME", autostart=True)))
            check("an unknown emulator is not reported as blocked",
                  blocker("Nonesuch") == "")

            # ---- the image is there, but another emulator holds it -------
            # An emulator keeps its .img open for its whole run, so a second
            # one handed the same file dies mounting it. Drive the cache
            # directly (a real holder would need a real emulator) and check
            # every launch surface goes grey with a reason naming the file.
            busy_img = os.path.join(SCRATCH, "phase12-busy.img")
            with open(busy_img, "wb") as fh:
                fh.write(b"\0" * 512)
            win.imageinput.setCurrentText(busy_img)
            win.right_disk_image_path = busy_img
            key = win._image_state_key(busy_img)
            from zxnu_config import IMAGE_WRITE_BUSY, IMAGE_WRITE_OK

            # On Windows take the file FOR REAL, the way MAME takes -hard1
            # (share=READ), and let the app's own probe discover it. That
            # exercises the whole chain - probe, cache, re-gate, tooltip -
            # rather than the UI half with a hand-set verdict. Elsewhere the
            # OS refuses nobody and no probe can see a holder, so the cache
            # is seeded instead and only the UI half is under test.
            holder = None
            if sys.platform == "win32":
                import ctypes
                from ctypes import wintypes
                _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                _k32.CreateFileW.restype = wintypes.HANDLE
                _k32.CreateFileW.argtypes = [
                    wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                    wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                    wintypes.HANDLE]
                handle = _k32.CreateFileW(busy_img, 0xC0000000, 0x00000001,
                                          None, 3, 0, None)
                if handle != wintypes.HANDLE(-1).value:
                    holder = handle
            if holder is not None:
                win._reprobe_and_regate(busy_img)
                check("a real MAME-style lock is discovered by the probe",
                      win._image_write_state.get(key) == IMAGE_WRITE_BUSY,
                      repr(win._image_write_state.get(key)))
            else:
                win._image_write_state[key] = IMAGE_WRITE_BUSY
                win._refresh_emulator_launchability()

            why = blocker("MAME")
            check("a busy image blocks the MAME launch", bool(why), repr(why))
            # The whole point of naming the file: with several images in the
            # history, "in use" alone does not say WHICH one to swap away from.
            check("the reason names the busy file",
                  os.path.basename(busy_img) in why, repr(why))
            # A FILE launch still MOUNTS the loaded image, and launch_mame
            # re-probes it and refuses when it is held - so the up-front
            # check has to say so too (9.7.51). It used to answer "" here,
            # and the strip offered "Start MAME with file" for the launcher
            # to refuse after the Remote Explorer had downloaded the file.
            # With NO image loaded a file launch is never gated: that half
            # is pinned in _phase12_cspect_in_background.
            #
            # A file launch is asked at the CLICK, so it re-probes a cached
            # BUSY the way the launcher does. With the real lock (Windows)
            # the probe still answers busy. Without one (POSIX, where the
            # probe sees nobody, or a lock that could not be taken) the
            # hand-seeded verdict is rightly found stale - there what
            # blocks is an emulator this app launched, so seed that instead
            # and leave the seeded verdict for the checks below untouched.
            if holder is not None:
                _file_why = blocker("MAME", autostart=True)
            else:
                class _Running:
                    def poll(self):
                        return None
                win._images_held_by_us[key] = [_Running()]
                try:
                    _file_why = blocker("MAME", autostart=True)
                finally:
                    win._images_held_by_us.pop(key, None)
            check("a busy LOADED image blocks running a downloaded file too",
                  bool(_file_why), repr(_file_why))
            if holder is None:
                check("...and a seeded BUSY nobody holds is re-probed at the click",
                      blocker("MAME", autostart=True) == ""
                      and win._image_write_state.get(key) != IMAGE_WRITE_BUSY,
                      repr(win._image_write_state.get(key)))
                win._image_write_state[key] = IMAGE_WRITE_BUSY   # for the checks below
                win._refresh_emulator_launchability()
            check("the greyed MAME button explains itself in its tooltip",
                  win.button_start_mame.toolTip() == why,
                  repr(win.button_start_mame.toolTip()))
            if win._mame_usable():
                check("the greyed MAME button is actually disabled",
                      not win.button_start_mame.isEnabled())

            # The strips are built from the same answer, so a tab there
            # cannot disagree with the button here.
            from zxnu_workers import emulator_launch_entries
            entries = {e.name: e for e in emulator_launch_entries(win)}
            if "Mame" in entries:
                check("the emulator strip carries the same reason",
                      entries["Mame"].blocked == why,
                      repr(entries["Mame"].blocked))

            # And it clears: this is the state the user gets out of by
            # picking another image, or by closing the emulator and re-picking.
            if holder is not None:
                _k32.CloseHandle(holder)
                holder = None
                # Re-probing the SAME path is what re-picking it from the
                # history dropdown does - the "I closed MAME, try again"
                # gesture. It has to be enough on its own.
                win._reprobe_and_regate(busy_img)
                check("releasing the real lock clears the verdict",
                      win._image_write_state.get(key) == IMAGE_WRITE_OK,
                      repr(win._image_write_state.get(key)))
            else:
                win._image_write_state[key] = IMAGE_WRITE_OK
                win._refresh_emulator_launchability()
            check("clearing the verdict un-blocks the launch",
                  blocker("MAME") == "", repr(blocker("MAME")))
            if win._mame_usable():
                check("and the Launch button comes back",
                      win.button_start_mame.isEnabled())

            # An emulator THIS APP LAUNCHED is tracked separately - the only
            # signal that exists on Linux/macOS, where the probe is blind.
            # Holders are PROCESSES, polled for liveness, not a count that an
            # exit handler has to remember to decrement.
            class _Holder:
                def __init__(self):
                    self.gone = False

                def poll(self):
                    return 0 if self.gone else None

            holder_proc = _Holder()
            win._images_held_by_us[key] = [holder_proc]
            check("an emulator we launched ourselves also blocks it",
                  bool(blocker("MAME")), repr(blocker("MAME")))
            # The click-time guard has to see it too. On POSIX the probe is
            # blind, so consulting the probe alone let a second emulator boot
            # the image the first one had mounted.
            check("the launch-time re-check also refuses our own holder",
                  win._reprobe_and_regate(busy_img) is False)
            # A holder that has exited stops counting on its own - no exit
            # handler required, and no window in which a probe can wrongly
            # clear a live one.
            holder_proc.gone = True
            check("a holder that has exited releases the image by itself",
                  blocker("MAME") == "", repr(blocker("MAME")))
            check("and the exited holder is pruned from the record",
                  key not in win._images_held_by_us)

            # The key must survive a non-canonical spelling: the image box is
            # free text ("Type a path directly"), and the launchers abspath
            # what they hand the emulator. Two spellings of one file that key
            # differently are a gate that silently never fires.
            odd = os.path.join(os.path.dirname(busy_img), ".",
                               os.path.basename(busy_img))
            check("one file has one cache key however it is spelled",
                  win._image_state_key(odd) == key,
                  f"{win._image_state_key(odd)!r} != {key!r}")
            check("a blank path never keys to the working directory",
                  win._image_state_key("") == ""
                  and win._image_state_key('""') == "")

            # ---- right-click: pick a writable image instead ------------
            # The way OUT of a greyed-out launch. Two images in the history,
            # one of them held; only the free one may be offered.
            free_img = os.path.join(SCRATCH, "phase12-free.img")
            with open(free_img, "wb") as fh:
                fh.write(b"\0" * 512)
            win.imageinput.clear()
            win.imageinput.addItem(busy_img)
            win.imageinput.addItem(free_img)
            win.imageinput.addItem(os.path.join(SCRATCH, "phase12-gone.img"))
            win.imageinput.setCurrentText(busy_img)
            win.right_disk_image_path = busy_img

            holder2 = None
            if sys.platform == "win32":
                holder2 = _k32.CreateFileW(busy_img, 0xC0000000, 0x00000001,
                                           None, 3, 0, None)
                if holder2 == wintypes.HANDLE(-1).value:
                    holder2 = None
            if holder2 is None:
                win._images_held_by_us[key] = [_Holder()]

            offered = [p for p, _cur in win.writable_image_choices()]
            check("the busy image is not offered as a choice",
                  busy_img not in offered, str(offered))
            check("a writable image IS offered", free_img in offered,
                  str(offered))
            check("an entry whose file has gone is skipped",
                  not any("phase12-gone" in p for p in offered), str(offered))

            # The menu must open from a DISABLED button. Qt drops mouse and
            # context-menu events for disabled widgets inside QWidget.event(),
            # so setContextMenuPolicy(CustomContextMenu) never fires there -
            # which is exactly when this menu is needed. An event filter runs
            # before event(); this is the tripwire against a relapse.
            from PySide6.QtCore import Qt as _Qt
            check("the Launch buttons do not rely on CustomContextMenu",
                  win.button_start_mame.contextMenuPolicy()
                  != _Qt.ContextMenuPolicy.CustomContextMenu,
                  str(win.button_start_mame.contextMenuPolicy()))

            import zxnu_main as _zm
            from PySide6.QtGui import QContextMenuEvent
            seen_menu = []
            _real_menu = _zm.emulator_color_menu

            def _spy(parent, label, current, on_picked, gpos,
                     image_choices=None, on_image_picked=None):
                seen_menu.append((label, list(image_choices or ()),
                                  on_image_picked))

            _zm.emulator_color_menu = _spy
            try:
                _btn = win.button_start_mame
                # Shown-but-disabled is the state under test. The button is
                # HIDDEN outright when MAME is not installed (which is the
                # case on CI), and a hidden button legitimately answers
                # nothing - so show it for the duration rather than skipping
                # the tripwire on every runner without MAME.
                _was_hidden = _btn.isHidden()
                _btn.setVisible(True)
                _btn.setEnabled(False)
                _centre = _btn.mapToGlobal(_btn.rect().center())

                def _right_click():
                    seen_menu.clear()
                    app.sendEvent(_btn, QContextMenuEvent(
                        QContextMenuEvent.Reason.Mouse,
                        _btn.mapFromGlobal(_centre), _centre))
                    return bool(seen_menu)

                check("right-clicking a GREYED-OUT Launch button opens the menu",
                      _right_click(), str(seen_menu))
                if seen_menu:
                    _label, _choices, _picker = seen_menu[0]
                    check("the menu offers the writable image",
                          any(p == free_img for p, _c in _choices),
                          str([p for p, _c in _choices]))
                    check("and knows how to act on the pick", _picker is not None)
                # ... and the guard's own rule: a button the app has HIDDEN
                # (no MAME installed) must not claim the click, because
                # whatever is drawn in its place now owns it.
                _btn.setVisible(False)
                check("a HIDDEN Launch button does not claim the right-click",
                      not _right_click())
            finally:
                _zm.emulator_color_menu = _real_menu
                # Release the lock here, not further down: a check that
                # raises would otherwise leave the handle open and the
                # phase's own cleanup could not delete the file.
                if holder2 is not None:
                    _k32.CloseHandle(holder2)
                    holder2 = None
                _btn.setVisible(not _was_hidden)   # leave the tab as found

            # Picking one makes it the loaded image - the same two steps the
            # history dropdown performs. A runner without hdfmonkey answers
            # that load with the MODAL install prompt, which a headless run
            # can never click away; the app's own once-flag suppresses it.
            win._hdfmonkey_prompt_shown = True
            win.select_emulator_image(free_img)
            check("picking an image puts it in the image box",
                  win._image_state_key(win.imageinput.currentText())
                  == win._image_state_key(free_img),
                  win.imageinput.currentText())

            win._images_held_by_us.pop(key, None)

            win.imageinput.clear()
            win.imageinput.setCurrentText("")
            win.right_disk_image_path = ""
            win._image_write_state.pop(key, None)
            for _stale in (busy_img, free_img):
                try:
                    os.remove(_stale)
                except OSError:
                    pass
        _phase12_cspect_in_background(win, toasts)
        _phase12_mcp_catalog_adapter(win)
        _phase12_mcp_image_download_guard(win)
        _phase12_zxart_tiles_have_their_pictures(win)
        _phase12_zxart_letter_and_picture_search(win)
        _phase12_favourite_of_an_old_random_picture(win)
    finally:
        win._show_toast = real_toast
    app.quit()


def inspect_phase13():
    """The Download-NextZXOS-Image wizard, fed a local zip through a patched
    urlopen and a renamed save target: the image must be extracted NEXT TO
    the zip NAMED AFTER IT (not at the archive's internal 2gb/... path),
    selected into the image input, and no error box may appear."""
    from PySide6.QtWidgets import (QDialog, QFileDialog, QMessageBox,
                                   QPushButton)
    app = QApplication.instance()
    win = find_win()
    check("MainWindow found", win is not None)
    if win is None:
        app.quit(); return

    wait_until(lambda: not getattr(win, "_emulator_scan_pending", False),
               what="emulator scan settled")

    # A runner without hdfmonkey (CI) answers the wizard's automatic load
    # with the MODAL install prompt — a headless run can never click it
    # away, so the phase hung 900 s on its first CI outing. The app's own
    # once-flag suppresses the prompt.
    win._hdfmonkey_prompt_shown = True

    feed = os.path.join(SCRATCH, "wizard-feed.zip")
    save_as = os.path.join(SCRATCH, "my-renamed-download.zip")
    expected_img = os.path.join(SCRATCH, "my-renamed-download.img")
    for stale in (save_as, expected_img,
                  os.path.join(SCRATCH, "2gb", "cspect-next-2gb.img")):
        if os.path.isfile(stale):
            os.remove(stale)

    boxes = []
    def _record(kind):
        def fn(*a, **k):
            boxes.append((kind, a[2] if len(a) > 2 else "?"))
            return QMessageBox.StandardButton.Ok
        return staticmethod(fn)
    QMessageBox.critical = _record("critical")
    QMessageBox.warning = _record("warning")
    QFileDialog.getSaveFileName = staticmethod(
        lambda *a, **k: (save_as, "Zip Archives (*.zip)"))

    class _FeedResponse:
        def __init__(self):
            self._f = open(feed, "rb")
            self._size = os.path.getsize(feed)
        def __enter__(self): return self
        def __exit__(self, *exc): self._f.close(); return False
        def read(self, n=-1): return self._f.read(n)
        def getheader(self, name, default=None):
            return (str(self._size)
                    if name.lower() == "content-length" else default)
    import urllib.request
    urllib.request.urlopen = lambda *a, **k: _FeedResponse()

    def click_download():
        dlg = next((w for w in app.topLevelWidgets()
                    if isinstance(w, QDialog) and w.isVisible()
                    and "Download NextZXOS" in w.windowTitle()), None)
        check("wizard dialog opened", dlg is not None)
        if dlg is None:
            return
        btn = next((b for b in dlg.findChildren(QPushButton)
                    if b.text() == "Download"), None)
        check("wizard has a Download button", btn is not None)
        if btn is not None:
            btn.click()

    QTimer.singleShot(300, click_download)
    win.download_nextzxos_image()

    check("the zip landed at the RENAMED save path", os.path.isfile(save_as))
    check("the image is extracted NEXT TO the zip, NAMED AFTER IT",
          os.path.isfile(expected_img),
          expected_img)
    check("the archive's internal folder path is NOT recreated",
          not os.path.isfile(os.path.join(SCRATCH, "2gb",
                                          "cspect-next-2gb.img")))
    check("the extracted image is selected into the image input",
          win.imageinput.currentText()
          and os.path.normcase(win.imageinput.currentText().strip('"'))
          == os.path.normcase(expected_img),
          win.imageinput.currentText())
    check("no error box appeared", not boxes, str(boxes))
    # The feed image is not a real FAT volume, so the automatic load is
    # allowed to FAIL — the wizard's contract ends at "selected and load
    # attempted". Let the async load settle so it cannot outlive the app.
    settle_end = time.monotonic() + 1.5
    while time.monotonic() < settle_end:
        QCoreApplication.processEvents()
        time.sleep(0.02)
    app.quit()


def inspect_phase14():
    """The image-history dropdown's phantom-activation guard: activating
    the ALREADY-LOADED entry right after the popup opened must not reload
    and must put the popup back up; activating a DIFFERENT entry must
    load it. The Windows phantom itself needs real cursor geometry, so the
    guard is driven directly via the combo's activated signal."""
    app = QApplication.instance()
    win = find_win()
    check("MainWindow found", win is not None)
    if win is None:
        app.quit(); return

    wait_until(lambda: not getattr(win, "_emulator_scan_pending", False),
               what="emulator scan settled")

    combo = win.imageinput
    # A runner without hdfmonkey (CI) turns any load into the MODAL
    # install prompt — a headless run can never click it away. The
    # genuine-pick check below DOES load, so suppress the prompt via the
    # app's own once-flag before anything can trigger it.
    win._hdfmonkey_prompt_shown = True
    # No image is really loaded (the history paths don't exist), so mark
    # history entry 0 as the loaded image by hand — taken from the combo
    # itself so the guard's normalized comparison matches on every
    # platform (normalize keeps '/' on POSIX, flips to '\' on Windows).
    win.right_disk_image_path = combo.itemText(0)
    combo.setCurrentIndex(0)
    win.diskimageexplorerpathinput.setText("(sentinel)")

    # Phantom: activation of the loaded entry, popup freshly opened.
    combo._popup_shown_at = time.monotonic()
    combo.activated.emit(0)
    ok = wait_until(lambda: combo.view().isVisible(), timeout=5,
                    what="popup re-shown after phantom")
    check("phantom activation re-opens the dropdown", ok)
    check("phantom activation does not reload",
          win.diskimageexplorerpathinput.text() == "(sentinel)",
          win.diskimageexplorerpathinput.text())
    combo.hidePopup()

    # Same no-op pick long after opening: no reload AND no re-open.
    combo._popup_shown_at = time.monotonic() - 5.0
    combo.activated.emit(0)
    settle_end = time.monotonic() + 0.7
    while time.monotonic() < settle_end:
        QCoreApplication.processEvents()
        time.sleep(0.02)
    check("late no-op pick neither reloads nor re-opens",
          win.diskimageexplorerpathinput.text() == "(sentinel)"
          and not combo.view().isVisible())

    # Genuine pick of a DIFFERENT entry loads it (timing irrelevant).
    combo._popup_shown_at = time.monotonic()
    combo.setCurrentIndex(1)
    combo.activated.emit(1)
    check("picking another entry loads it",
          win.diskimageexplorerpathinput.text() != "(sentinel)",
          win.diskimageexplorerpathinput.text())
    settle_end = time.monotonic() + 1.0
    while time.monotonic() < settle_end:
        QCoreApplication.processEvents()
        time.sleep(0.02)
    app.quit()


def inspect_phase15():
    """Forgetting a remembered image path (9.6.0).

    The reported hole: the history dropdown had no removal at all - the
    reporter's stale "C:\\temp\\cspect-next-2gb.img" could not be got rid of,
    and clearing the line edit + Enter only unloaded the image. This drives
    all three affordances: the '=' button beside the box, DELETE on the
    highlighted dropdown row, and the right-button gesture on a dropdown row
    (which must NOT be read as a pick). Plus the shared plumbing: the
    case-insensitive lookup, the '=' gating, and that a removal reaches
    hdfg.cfg.

    The two dropdown affordances get real synthesised events on purpose.
    Both were shipped broken first: `view.keyPressEvent = ...` is dead code
    on a combo popup (PySide6 only dispatches virtuals to Python attributes
    for objects built FROM Python, and the popup view is made in C++), and
    QComboBoxPrivateContainer selects a row on ANY button release - so a
    right-click LOADED the image it was offering to forget. A test that only
    emits the signals would have called both of those green.
    """
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QKeyEvent, QMouseEvent
    from PySide6.QtWidgets import QMessageBox
    app = QApplication.instance()
    win = find_win()
    check("MainWindow found", win is not None)
    if win is None:
        app.quit(); return

    wait_until(lambda: not getattr(win, "_emulator_scan_pending", False),
               what="emulator scan settled")
    # Nothing is loaded here so nothing should reach the modal hdfmonkey
    # install prompt - belt and braces anyway (the phase 2-3 / 14 lesson).
    win._hdfmonkey_prompt_shown = True

    combo = win.imageinput
    check("the cfg's three history entries were restored", combo.count() == 3,
          [combo.itemText(i) for i in range(combo.count())])

    # ---- the button is in the row, right after the path box ----------------
    check("the clear button sits between the path box and 'Select NextZXOS "
          "disk Image'",
          win.horizontal1.indexOf(win.imageclear)
          == win.horizontal1.indexOf(win.imageinput) + 1
          and win.horizontal1.indexOf(win.imageclear)
          < win.horizontal1.indexOf(win.selectimage),
          f"clear={win.horizontal1.indexOf(win.imageclear)} "
          f"input={win.horizontal1.indexOf(win.imageinput)} "
          f"select={win.horizontal1.indexOf(win.selectimage)}")

    # ---- DELETE on the highlighted dropdown row ----------------------------
    # The affordance that was dead: assign-the-virtual never ran, so this
    # drives the real event through the real popup view.
    combo.showPopup()
    view = combo.view()
    view.setCurrentIndex(combo.model().index(1, combo.modelColumn()))
    doomed = combo.itemText(1)
    app.sendEvent(view, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Delete,
                                  Qt.KeyboardModifier.NoModifier))
    check("Delete on a dropdown row forgets that row",
          combo.count() == 2
          and all(combo.itemText(i) != doomed for i in range(combo.count())),
          [combo.itemText(i) for i in range(combo.count())])

    # ---- a RIGHT-click on a dropdown row must not be read as a pick --------
    # The container selects on any release; without the filter this loaded
    # the image the menu was about to offer to forget.
    combo.showPopup()
    view = combo.view()
    picks = []
    combo.activated.connect(picks.append)
    # Inside the settle window on purpose: the menu is refused there, so
    # nothing modal can open while the swallowing itself is under test.
    combo._popup_shown_at = time.monotonic()
    spot = QPointF(view.viewport().rect().center())
    for etype in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
        app.sendEvent(view.viewport(), QMouseEvent(
            etype, spot, view.viewport().mapToGlobal(spot.toPoint()).toPointF(),
            Qt.MouseButton.RightButton, Qt.MouseButton.RightButton,
            Qt.KeyboardModifier.NoModifier))
    combo.activated.disconnect(picks.append)
    check("a right-click on a dropdown row does not activate/load it",
          not picks, picks)
    combo.hidePopup()

    # ---- the button forgets the path that is SHOWN -------------------------
    victim = combo.itemText(0)
    combo.setCurrentText(victim)
    check("the clear button is live while the box names something",
          win.imageclear.isEnabled())
    win.imageclear.click()
    check("the shown entry is gone from the list",
          combo.count() == 1
          and all(combo.itemText(i) != victim for i in range(combo.count())),
          [combo.itemText(i) for i in range(combo.count())])
    check("the box is emptied, not silently swapped for a neighbouring path",
          combo.currentText() == "", combo.currentText())
    check("the removal is announced in the log", recent_log(win, "one.img"))
    check("the clear button greys out once the box names nothing",
          not win.imageclear.isEnabled())

    # ---- Windows paths differing only in case are ONE path -----------------
    survivor = combo.itemText(0)
    if os.name == "nt":
        check("history_index matches case-insensitively",
              combo.history_index(survivor.upper()) == 0,
              f"{survivor.upper()!r} -> {combo.history_index(survivor.upper())}")

    # ---- the removals reached hdfg.cfg -------------------------------------
    line = next((ln for ln in cfg_lines() if ln.startswith("image_history=")), "")
    check("the forgotten paths are gone from hdfg.cfg",
          "one.img" not in line and "two.img" not in line
          and "three.img" in line, line)

    # ---- 'Clear the whole list' forgets the LIST, not the mounted image ----
    QMessageBox.question = staticmethod(
        lambda *a, **k: QMessageBox.StandardButton.Yes)
    combo.setCurrentText(survivor)
    combo.clearHistoryRequested.emit()
    check("clearHistoryRequested empties the list",
          combo.count() == 0, combo.count())
    check("and leaves the shown path alone - forgetting the history is not "
          "an unmount",
          combo.currentText() == survivor, combo.currentText())
    line = next((ln for ln in cfg_lines() if ln.startswith("image_history=")), "")
    check("hdfg.cfg's image history is empty too", line == "image_history=", line)

    settle_end = time.monotonic() + 0.5
    while time.monotonic() < settle_end:
        QCoreApplication.processEvents()
        time.sleep(0.02)
    app.quit()


def inspect_phase16():
    """Remembering local FOLDERS in the SD Card tab's path box (9.7.22).

    The reported ask: the image box above has remembered its paths since
    9.6.0 - "do the same for the Local path". This is the folder twin, and
    the interesting half is what must NOT happen: the box MIRRORS the tree,
    so if plain navigation fed the list, a 15-entry history would fill with
    folders merely passed through. Only a deliberate choice counts.

    The two dropdown affordances get real synthesised events for the same
    reason phase 15 does - both were shipped broken first on the image box
    (a combo popup view is made in C++, so assigning keyPressEvent is dead
    code, and QComboBoxPrivateContainer selects a row on ANY button
    release). The base class is now shared, so this proves the folder box
    inherited the working versions rather than a second broken copy.
    """
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QKeyEvent, QMouseEvent
    from PySide6.QtWidgets import QMessageBox
    app = QApplication.instance()
    win = find_win()
    check("MainWindow found", win is not None)
    if win is None:
        app.quit(); return
    wait_until(lambda: not getattr(win, "_emulator_scan_pending", False),
               what="emulator scan settled")
    win._hdfmonkey_prompt_shown = True          # nothing modal (phase 14's lesson)

    def view_dir():
        return win.model.filePath(
            win.proxy_model.mapToSource(win.treeview.rootIndex()))

    combo = win.local_file_explorer_path
    check("the cfg's three folder entries were restored", combo.count() == 3,
          [combo.itemText(i) for i in range(combo.count())])
    # The restore must not have stolen the box from the tree: addItem into an
    # empty editable combo overwrites the line edit, so without the capture in
    # set_history_from_cfg row 0 would sit here masquerading as the real
    # folder (and this box is the one MAME reads its start folder from).
    check("the restore left the box showing the folder the tree is in",
          combo.text() == view_dir() and len(combo.text()) >= 2,
          f"{combo.text()!r} vs {view_dir()!r}")

    # ---- the '=' is in the row and gated on the LIST ----------------------
    clear = win.local_path_clear
    check("the clear button is dead while the box shows an unlisted folder",
          not clear.isEnabled(), combo.text())

    # ---- walking never remembers -----------------------------------------
    before = combo.count()
    win.local_explorer_up_button.click()
    check("'Up' adds no history entry", combo.count() == before,
          f"{before} -> {combo.count()}")
    before = combo.count()
    win.local_explorer_refresh_button.click()
    check("'Refresh' adds no history entry", combo.count() == before,
          f"{before} -> {combo.count()}")

    # ---- typing a path DOES remember -------------------------------------
    want = PASTE_SUB.replace("\\", "/")
    combo.setText(PASTE_SUB)
    combo.editingFinished.emit()
    check("a typed path navigates there", view_dir().rstrip("/") == want,
          f"{view_dir()!r} vs {want!r}")
    check("...and is remembered, at the top",
          combo.itemText(0).rstrip("/") == want,
          [combo.itemText(i) for i in range(combo.count())])
    check("...and the clear button woke up for it", clear.isEnabled())
    check("...and it reached hdfg.cfg",
          "pastedir" in next((ln for ln in cfg_lines()
                              if ln.startswith("explorerpath_history=")), ""),
          next((ln for ln in cfg_lines()
                if ln.startswith("explorerpath_history=")), ""))

    # Re-committing the same folder must not duplicate it or grow the list.
    before = combo.count()
    combo.setText(PASTE_SUB)
    combo.editingFinished.emit()
    check("re-committing the same folder does not duplicate it",
          combo.count() == before, f"{before} -> {combo.count()}")

    # ---- 'Remember this folder' - the only way in for a walked-to folder --
    win.local_explorer_up_button.click()
    walked = view_dir().rstrip("/")
    before = combo.count()
    combo.rememberRequested.emit()
    check("'Remember this folder' adds exactly one entry",
          combo.count() == before + 1 and combo.itemText(0).rstrip("/") == walked,
          [combo.itemText(i) for i in range(combo.count())])

    # ---- DELETE on the highlighted dropdown row ---------------------------
    combo.showPopup()
    view = combo.view()
    view.setCurrentIndex(combo.model().index(1, combo.modelColumn()))
    doomed = combo.itemText(1)
    was_showing, was_rooted = combo.text(), view_dir()
    app.sendEvent(view, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Delete,
                                  Qt.KeyboardModifier.NoModifier))
    check("Delete on a dropdown row forgets that row",
          all(combo.itemText(i) != doomed for i in range(combo.count())),
          [combo.itemText(i) for i in range(combo.count())])
    combo.hidePopup()

    # ---- a RIGHT-click on a dropdown row must not be read as a pick -------
    combo.showPopup()
    view = combo.view()
    picks = []
    combo.pathActivated.connect(picks.append)
    combo._popup_shown_at = time.monotonic()      # inside the settle window
    spot = QPointF(view.viewport().rect().center())
    for etype in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
        app.sendEvent(view.viewport(), QMouseEvent(
            etype, spot, view.viewport().mapToGlobal(spot.toPoint()).toPointF(),
            Qt.MouseButton.RightButton, Qt.MouseButton.RightButton,
            Qt.KeyboardModifier.NoModifier))
    combo.pathActivated.disconnect(picks.append)
    check("a right-click on a dropdown row does not navigate", not picks, picks)
    combo.hidePopup()

    # ---- the '=' forgets the row, and moves NOTHING ------------------------
    # The opposite of the image box, whose '=' also has to unload the disk:
    # forgetting a folder must leave the tree and the box exactly as they are.
    combo.setText(was_showing)
    if combo.history_index(was_showing) < 0:      # make sure there IS a row
        combo.remember(was_showing)
        combo.setText(was_showing)
    check("the clear button is live while the box names a remembered folder",
          clear.isEnabled(), combo.text())
    victim = combo.text()
    n_before = combo.count()
    rooted_before = view_dir()
    clear.click()
    check("the '=' forgot exactly that entry",
          combo.count() == n_before - 1
          and combo.history_index(victim) < 0, combo.count())
    check("...and left the box showing it", combo.text() == victim, combo.text())
    check("...and did not move the tree", view_dir() == rooted_before,
          f"{view_dir()!r} vs {rooted_before!r}")
    check("...and greyed itself out again", not clear.isEnabled())
    check("...and the removal was announced in the log",
          recent_log(win, "from the list"))

    # ---- picking a remembered folder navigates there ----------------------
    combo.remember(want)
    idx = combo.history_index(want)
    check("the typed folder is back in the list", idx >= 0, idx)
    if idx >= 0 and view_dir().rstrip("/") != want:
        combo._pick_armed = True     # a bare activated() is not a pick
        combo.activated.emit(idx)
        check("picking it from the dropdown navigates there",
              view_dir().rstrip("/") == want,
              f"{view_dir()!r} vs {want!r}")

    # ---- 'Clear the whole list' keeps the folder the tree is in -----------
    QMessageBox.question = staticmethod(
        lambda *a, **k: QMessageBox.StandardButton.Yes)
    shown_before = combo.text()
    rooted_before = view_dir()
    combo.clearHistoryRequested.emit()
    check("clearHistoryRequested empties the list", combo.count() == 0,
          combo.count())
    check("...and leaves the box and the tree alone",
          combo.text() == shown_before and view_dir() == rooted_before,
          f"{combo.text()!r} vs {shown_before!r}")
    line = next((ln for ln in cfg_lines()
                 if ln.startswith("explorerpath_history=")), "")
    check("hdfg.cfg's folder history is empty too",
          line == "explorerpath_history=", line)

    # ---- the Remote Explorer's box is the same widget, its own list -------
    # Two DISTINCT cfg keys was the explicit ask; the widget is built lazily,
    # so this only checks the key exists and stayed independent of the one
    # just emptied (phase 11 drives the Remote Explorer itself).
    check("the Remote Explorer keeps its own, separate history key",
          any(ln.startswith("nextsync_explorerpath_history=")
              for ln in cfg_lines()),
          [ln for ln in cfg_lines() if "explorerpath_history" in ln])

    settle_end = time.monotonic() + 0.5
    while time.monotonic() < settle_end:
        QCoreApplication.processEvents()
        time.sleep(0.02)
    app.quit()


def inspect_phase17():
    """The default sync root reaches every consumer on the first-run path."""
    app = QApplication.instance()
    win = find_win()
    check("MainWindow found", win is not None)
    if win is None:
        app.quit()
        return
    zc = sys.modules["zxnu_config"]

    def _same(a, b):
        def n(p):
            return os.path.normcase(os.path.abspath(
                (p or "").replace("/", os.sep))).rstrip("\\/")
        return bool(a) and bool(b) and n(a) == n(b)

    check("premise: the app was started from the phase's own folder",
          _same(zc.ZXNU_START_DIR, START17), repr(zc.ZXNU_START_DIR))
    cfgd = win._wizard._cfg          # MainWindow's configuration_dictionary
    got = cfgd.get(zc.SETTING_NEXTSYNC_EXPLORERPATH) or ""
    check("a run with no sync root saved gets the start folder",
          _same(got, START17), repr(got))
    check("...stored the way every sync-root writer stores it",
          got.endswith("/") and "\\" not in got, repr(got))
    check("the Classic sync-root box shows it",
          win.nextsync_file_explorer_path.text() == got,
          repr(win.nextsync_file_explorer_path.text()))
    # THE EMPTY-CONFIGURATION START ASKS NOTHING AND SAYS NOTHING. Julien:
    # "I don't want to annoy the user with that sync root folder the first
    # time he uses the app since he likely doesn't know what that is (and
    # the button is now gone)". The console used to announce the default
    # and name the 'Set current folder as new sync root folder' button.
    _boxes = []
    _box_sweep = _arm_msgbox_autoclose(_boxes)
    _log = [win.nextsync_log.item(i).text()
            for i in range(win.nextsync_log.count())]
    check("the NextSync console does not speak of the sync root on a first run",
          not any("sync root" in ln.lower() for ln in _log),
          repr([ln for ln in _log if "sync root" in ln.lower()]))
    # The SD Card pane's "Start NextSync Remote Explorer" from a session
    # that has not opened the Remote Explorer view yet - the first-run
    # state. It used to test host._re_sync_root BEFORE opening the view,
    # which is what fills it, and refused with "select a sync root first".
    # The server toggle itself is replaced by a recorder: no listener
    # binds port 2048 in a test.
    toasts = []
    real_toast = win._show_toast
    win._show_toast = lambda title, message="", **kw: toasts.append(
        (title, message, kw.get("variant")))
    started = []
    real_toggle = win._nextsync_re_toggle_server
    win._nextsync_re_toggle_server = lambda: started.append(True)
    try:
        check("premise: the Remote Explorer view was never opened",
              getattr(win, "_re_widget", None) is None)
        win._local_start_re_server()
        QCoreApplication.processEvents()
        check("the SD Card pane's Start Remote Explorer starts the server",
              started == [True], repr(started))
        check("...without telling the user to select a sync root first",
              not any("sync root" in t[1] for t in toasts), repr(toasts))
    finally:
        win._show_toast = real_toast
        win._nextsync_re_toggle_server = real_toggle
    wait_until(lambda: getattr(win, "_re_widget", None) is not None, 15,
               "the Remote Explorer to be built")
    rew = getattr(win, "_re_widget", None)
    check("the Remote Explorer takes it as its sync root",
          rew is not None and _same(rew.sync_root(), START17),
          repr(rew.sync_root() if rew is not None else None))
    # No sync root in the configuration -> after the pane is built the sync
    # root IS the folder the pane shows, and nobody was asked anything.
    QCoreApplication.processEvents()
    check("...which is the folder its local pane opened on",
          rew is not None and _same(rew._browse_dir(), rew.sync_root())
          and _same(win._re_sync_root, rew._browse_dir()),
          repr((rew._browse_dir() if rew is not None else None,
                getattr(win, "_re_sync_root", None))))
    check("...with no 'Set current folder as new sync root folder' button",
          rew is not None and not hasattr(rew, "local_set_syncroot_button"))
    _box_sweep.stop()
    check("...no dialog asked for anything", _boxes == [], repr(_boxes))
    check("...no toast spoke of a sync root",
          not any("sync root" in (str(t[0]) + str(t[1])).lower()
                  for t in toasts), repr(toasts))
    _log = [win.nextsync_log.item(i).text()
            for i in range(win.nextsync_log.count())]
    check("...and the console still has not a line about it",
          not any("sync root" in ln.lower() for ln in _log),
          repr([ln for ln in _log if "sync root" in ln.lower()]))
    check("its Start button is enabled straight away (the point of 9.7.52)",
          win.nextsync_re_start_button.isEnabled(),
          repr(win.nextsync_re_start_button.text()))
    check("...and the default was persisted",
          any(ln.startswith("nextsync_explorerpath=")
              and _same(ln.split("=", 1)[1], START17) for ln in cfg_lines()),
          str([ln for ln in cfg_lines() if ln.startswith("nextsync_explorerpath")]))
    app.quit()


def inspect_phase18():
    """A first run hides the Legacy NextSync sub-tab (9.7.80)."""
    app = QApplication.instance()
    win = find_win()
    check("MainWindow found", win is not None)
    if win is None:
        app.quit()
        return
    zc = sys.modules["zxnu_config"]
    cfgd = win._wizard._cfg          # MainWindow's configuration_dictionary
    tabs = win.nextsync_mode_tabs
    check("premise: the first-run path - the restore body never ran",
          not any("Loaded configuration file" in win.listWidgetLog.item(i).text()
                  for i in range(win.listWidgetLog.count())))
    check("premise: no legacy_nextsync_tab choice was saved",
          not str(cfgd.get(zc.SETTING_LEGACY_NEXTSYNC_TAB) or "").strip(),
          repr(cfgd.get(zc.SETTING_LEGACY_NEXTSYNC_TAB)))
    check("the Legacy NextSync sub-tab is hidden on a first run",
          tabs.count() == 3 and not tabs.isTabVisible(zc.TRANSFER_SUBTAB_CLASSIC),
          str(tabs.count()))
    check("...SD Card Utility and Remote Explorer are the two that show",
          tabs.isTabVisible(zc.TRANSFER_SUBTAB_SDCARD)
          and tabs.isTabVisible(zc.TRANSFER_SUBTAB_REMOTE))
    check("...its Settings box is unticked",
          not win.settings_legacy_nextsync_tab_checkbox.isChecked())
    check("the NextSync page opened on the Remote Explorer",
          tabs.currentIndex() == zc.TRANSFER_SUBTAB_REMOTE
          and getattr(win, "_re_widget", None) is not None
          and win.nextsync_log_stack.currentWidget() is win._re_container,
          str(tabs.currentIndex()))
    check("...with the Remote Explorer's controls, not the legacy ones",
          not win.nextsync_re_start_button.isHidden()
          and win.nextsync_prepare_server.isHidden()
          and win.nextsync_fileexplorer_and_buttons_container.isHidden())
    check("...the stack page on screen matching the bar",
          win.transfer_stack.currentIndex() == 1)
    check("...on the default sync root (the Remote Explorer was built after it)",
          bool(win._re_widget.sync_root())
          and bool(cfgd.get(zc.SETTING_NEXTSYNC_EXPLORERPATH)),
          repr(win._re_widget.sync_root()))
    check("the listener may restart itself from the SD Card page",
          zc.transfer_relisten_allowed(
              zc.TRANSFER_SUBTAB_SDCARD,
              getattr(win, "_nextsync_last_experience", "remote")))
    # The user can still bring the tab back, and the choice is saved.
    win.settings_legacy_nextsync_tab_checkbox.click()
    QCoreApplication.processEvents()
    check("ticking the Settings box shows it and saves the choice",
          tabs.isTabVisible(zc.TRANSFER_SUBTAB_CLASSIC)
          and "legacy_nextsync_tab=true" in cfg_lines(),
          str([ln for ln in cfg_lines() if ln.startswith("legacy_")]))
    app.quit()


INSPECTORS = {1: inspect_phase1, 2: inspect_phase2, 3: inspect_phase3,
              4: inspect_phase4, 5: inspect_phase5, 6: inspect_phase6,
              7: inspect_phase7, 8: inspect_phase8, 9: inspect_phase9,
              10: inspect_phase10, 11: inspect_phase11, 12: inspect_phase12,
              13: inspect_phase13, 14: inspect_phase14, 15: inspect_phase15,
              16: inspect_phase16, 17: inspect_phase17, 18: inspect_phase18}

_orig_exec = QApplication.exec
def _run_inspector():
    """The phase's inspector, GUARDED. It runs inside a QTimer slot, where
    an exception is printed and swallowed by the app's excepthook: exec()
    never returns, and the runner's stdout loop keeps waiting on a process
    that will never end - one stray AttributeError used to cost the whole
    run_all budget with phases 5-16 never run. Now it is a FAILURE and the
    phase ends."""
    try:
        INSPECTORS[PHASE]()
    except BaseException:
        import traceback
        traceback.print_exc()
        check(f"phase {PHASE} inspector ran without raising", False)
        QApplication.instance().quit()

def _patched_exec(*_a):
    QTimer.singleShot(0, _run_inspector)
    return _orig_exec()
QApplication.exec = _patched_exec

try:
    runpy.run_path(os.path.join(SCRATCH, "zx-next-unite.py"), run_name="__main__")
except SystemExit:
    pass

print()
if FAILURES:
    print(f"PHASE {PHASE} RESULT: {len(FAILURES)} FAILURE(S): " + "; ".join(FAILURES))
    sys.exit(1)
print(f"PHASE {PHASE} RESULT: ALL CHECKS PASSED")
