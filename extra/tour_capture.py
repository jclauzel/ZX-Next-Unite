"""Drive the demo-environment app through a tour and grab the GIF frames.

Three recordings, for the GIFs, share this driver, and above all its host masking:

    python extra/tour_capture.py            the tabs tour    -> tour_frames/
    python extra/tour_capture.py --wizzy    Wizzy's tour     -> wizzy_frames/
    python extra/tour_capture.py --live     Remote Explorer  -> live_frames/

and one set of single pictures:

    python extra/tour_capture.py --stills   the wiki's tabs  -> stills_frames/

--live films a working session: its Next is tour_fake_next.py, which speaks
the .sync5 -listen protocol to the demo app on a free port of this PC - never
2048, where the maintainer's own app may be serving a real Next.

Runs the REAL Qt platform (retro pygame panes crash under offscreen), so a
window appears during capture. Host identity is masked: socket.gethostname /
gethostbyname_ex are patched before the app imports, and detect_local_ipv4 is
rebound at its source before the app imports anything (see below).
"""
import collections
import os
import re
import runpy
import socket
import sys
import tempfile
import traceback

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEMO = os.environ.get("ZXNU_TOUR_DEMO") or r"C:\Users\Public\ZX-Next-Unite-demo"
# Read here: sys.argv is handed over to the app further down.
WIZZY = "--wizzy" in sys.argv[1:]
LIVE = "--live" in sys.argv[1:]
STILLS = "--stills" in sys.argv[1:]
ONLY = [a for a in sys.argv[1:] if not a.startswith("--")]   # --stills help-tab ...
NAME = "wizzy" if WIZZY else "live" if LIVE else "stills" if STILLS else "tour"
WORK = os.environ.get("ZXNU_TOUR_WORK") or os.path.join(tempfile.gettempdir(), "zxnu-tour")
OUT = os.path.join(WORK, f"{NAME}_frames")
STATUS = os.path.join(WORK, "capture_status.txt" if NAME == "tour"
                      else f"capture_status_{NAME}.txt")
os.makedirs(OUT, exist_ok=True)
for f in os.listdir(OUT):
    os.remove(os.path.join(OUT, f))

MASK_HOST = "<your PC name>"
MASK_IPS = ["<your LAN address 1>", "<your LAN address 2>"]
MASK_PRIMARY = "<your primary IP>"

sys.path.insert(0, REPO)
import espemu                              # noqa: E402
# What must never be filmed, read before anything is masked: see leaks().
PRIVATE = {socket.gethostname(), *espemu.host_ipv4_addresses()}
LEAKED = set()
socket.gethostname = lambda: MASK_HOST
socket.gethostbyname_ex = lambda name=None: (MASK_HOST, [], list(MASK_IPS))

from PySide6.QtCore import QItemSelectionModel, QPoint, QTimer  # noqa: E402
from PySide6.QtGui import QPainter          # noqa: E402
from PySide6.QtWidgets import (QApplication, QDialog, QMainWindow,  # noqa: E402
                               QMessageBox, QWidget)

# The GIF plays at the capture rate (tour_assemble_gif.py matches it). Wizzy's
# tour runs slower and longer per stop: its bubbles are there to be READ.
FRAME_MS = 200 if WIZZY else 160 if LIVE else 140
FRAMES = 24 if WIZZY else 16
WINDOW = (1440, 974) if WIZZY else (1500, 950)

# The Wizzy tour steps that are recorded. The others are stepped through
# unrecorded, which keeps the GIF near the size of the one it replaces.
WIZZY_GRAB = ("tour.language", "tour.sdcard", "tour.nextsync", "tour.getit",
              "tour.zxdb", "tour.itchio")

def log(msg):
    with open(STATUS, "a", encoding="utf-8") as fh:
        fh.write(msg + "\n")

def fake_ipv4():
    return (MASK_HOST, [], list(MASK_IPS), MASK_PRIMARY)

# Patch it at the SOURCE, before the app imports anything.
#
# The socket patches above only cover the host name and the addresses
# gethostbyname_ex reports; detect_local_ipv4 works the PRIMARY address out
# by opening a UDP socket and reading getsockname(), which no socket patch
# here touches. The orchestrator's own patch_ip step (below) is too late for
# it: the NextSync tab prints its host/IP banner once at STARTUP, so the real
# address was already in the captured log — "Primary IP: 10.0.0.31" shipped
# in the frames (caught while regenerating the 9.6.0 GIF). Rebinding it on
# zxnu_network here means every `from zxnu_network import detect_local_ipv4`
# in the app binds the fake instead.
import zxnu_network                       # noqa: E402
zxnu_network.detect_local_ipv4 = fake_ipv4
# The Settings tab's "IP address shown to the emulated Next" asks espemu, not
# zxnu_network: "Automatic (<the real address>)" was in the first 9.8.0 Wizzy frames.
espemu.primary_ipv4 = lambda *a, **k: MASK_PRIMARY
espemu.host_ipv4_addresses = lambda *a, **k: list(MASK_IPS)

# A step that holds the tour until pred() is true, or timeout_ms has passed.
Wait = collections.namedtuple("Wait", "pred timeout_ms poll_ms")

_orig_exec = QApplication.exec

def orchestrate():
    app = QApplication.instance()
    win = next(w for w in app.topLevelWidgets() if isinstance(w, QMainWindow))
    tab = win._tab_widget

    def tab_index(fragment):
        for i in range(tab.count()):
            if fragment.lower() in tab.tabText(i).lower():
                return i
        return -1

    # Auto-accept any modal (the "Yes, start NextSync server" prompt etc.).
    def kill_modals():
        for w in app.topLevelWidgets():
            if isinstance(w, QMessageBox) and w.isVisible():
                btn = w.defaultButton() or (w.buttons()[0] if w.buttons() else None)
                log(f"modal: {w.windowTitle()!r} -> clicking {btn.text() if btn else 'accept'}")
                if btn is not None:
                    btn.click()
                else:
                    w.accept()
    killer = QTimer(win)
    killer.timeout.connect(kill_modals)
    killer.start(400)

    steps = []          # (delay_ms_after_previous, fn or Wait, name)
    def step(delay, fn, name=""):
        steps.append((delay, fn, name))

    def wait_until(pred, timeout_ms, name, poll_ms=250):
        steps.append((0, Wait(pred, timeout_ms, poll_ms), name))

    def leaks():
        """Look for this PC's name and addresses in every visible widget's
        text. The masks above cover the ways of asking known today; this
        catches the next one. (The Retro logs are drawn, not widgets: read
        their banner by eye.) A hit fails the run."""
        for w in win.findChildren(QWidget):
            if not w.isVisible():
                continue
            for name in ("text", "currentText", "toPlainText"):
                read = getattr(w, name, None)
                text = str(read()) if callable(read) else ""
                for secret in PRIVATE:
                    if re.search(rf"(?<![\w.]){re.escape(secret)}(?![\w.])", text):
                        LEAKED.add(secret)
                        log(f"PRIVATE DATA ON SCREEN: {type(w).__name__}: {text[:80]!r}")

    seg_counter = {"n": 0}
    def capture_segment(seg_name):
        """Queue FRAMES grabs, FRAME_MS apart, as one segment."""
        seg = seg_counter["n"]
        seg_counter["n"] += 1
        step(0, leaks, f"privacy check: {seg_name}")
        for i in range(FRAMES):
            def grab(seg=seg, i=i, seg_name=seg_name):
                pix = win.grab()
                pix.save(os.path.join(OUT, f"seg{seg}_{seg_name}_{i:02d}.png"))
            step(FRAME_MS, grab, f"grab {seg_name} {i}")

    # The SD Card Utility and the Remote Explorer are sub-tabs of the one
    # "Transfer tools" tab. The third, Legacy NextSync ("Classic sync" once),
    # is hidden by default since 9.7.80 and no recording shows it: only the
    # wiki page that documents it has a picture of it (--stills).
    from zxnu_config import (TRANSFER_SUBTAB_CLASSIC, TRANSFER_SUBTAB_REMOTE,
                             TRANSFER_SUBTAB_SDCARD,
                             ZX_NEXT_UNITE_TAB_TITLE_TRANSFER)

    def transfer_subtab(index):
        # Sub-tab FIRST: selecting the main tab runs the entry work of
        # whichever sub-tab happens to be current.
        win.nextsync_mode_tabs.setCurrentIndex(index)
        tab.setCurrentIndex(tab_index(ZX_NEXT_UNITE_TAB_TITLE_TRANSFER))

    def patch_ip():
        for mod in ("zxnu_network", "zxnu_nextsync_ops", "zxnu_nextsync_pane",
                    "zxnu_main"):
            m = sys.modules.get(mod)
            if m is not None and hasattr(m, "detect_local_ipv4"):
                m.detect_local_ipv4 = fake_ipv4

    # --- galleries -----------------------------------------------------------
    # How far a gallery page has loaded, over its first twelve entries - what
    # the window shows: three rows of four, the third cut by the viewport
    # edge. Two renderers can be on screen and only the live one loads, so
    # both are read and the better answer wins:
    #   Classic - the Qt GalleryView: a cell marks itself _loaded_ok once a
    #     real picture (or a playing gif) is on it, _placeholder_shown once it
    #     settled for a typed "FILE" / "TAP" tile (the entry has no picture).
    #   Retro - the pygame GalleryScene the demo cfg turns on: a delivered
    #     thumbnail lands in _surfs (a playing gif in _gif_players), and an
    #     entry that only had a typed tile is in _no_image_ids.
    # Reading the Classic cells alone - the first cut - saw nothing at all in
    # Retro mode: every wait ran to its timeout and ZXDB was re-rolled twice
    # while its pictures were on screen the whole time.
    def load_state(src):
        """(entries, pictures, settled) over the first twelve entries."""
        best = (0, 0, 0)
        view = getattr(win, "allinone_gallery_view" if src == "unite"
                       else f"{src}_gallery_view", None)
        cells = list(getattr(view, "_cells", []))[:12]
        if cells:
            pics = sum(1 for c in cells if getattr(c, "_loaded_ok", False))
            done = sum(1 for c in cells if getattr(c, "_loaded_ok", False)
                       or getattr(c, "_placeholder_shown", False))
            best = max(best, (len(cells), pics, done), key=lambda t: t[1:])
        if src == "unite":
            scene = getattr(win, "_allinone_pygame_gallery", None)
        else:
            built = (getattr(win, "_pane_retro_galleries", None) or {}).get(src)
            scene = built[2] if built else None
        entries = list(getattr(scene, "_entries", []))[:12]
        if entries:
            surfs = getattr(scene, "_surfs", {})
            gifs = getattr(scene, "_gif_players", {})
            no_image = getattr(scene, "_no_image_ids", set())
            done = [i for i in range(len(entries)) if i in surfs or i in gifs]
            pics = sum(1 for i in done if id(entries[i]) not in no_image)
            best = max(best, (len(entries), pics, len(done)), key=lambda t: t[1:])
        return best

    def pictures(src):
        return load_state(src)[1]

    def settled(src):
        n, _pics, done = load_state(src)
        return n > 0 and done >= n

    def gallery(fragment, label, loader, capture=True):
        step(300, lambda: tab.setCurrentIndex(tab_index(fragment)), f"{label} tab")
        step(1000, loader, f"{label} latest")
        step(9000, lambda: None, f"{label} thumbnails")
        # The fixed wait above is the one that always worked; this only
        # extends it when the thumbnails are slower than that today.
        wait_until(lambda: settled(label), 20000, f"{label} thumbnails settled")
        step(0, lambda: log(f"{label}: {pictures(label)}/12 pictures"), "")
        if capture:
            capture_segment(label)

    # ZXDB is the exception: its stop loads a RANDOM page, never Latest.
    # ZXDB's newest rows are entries created before anyone uploads media for
    # them, so a Latest page is twelve typed "FILE" tiles. Measured on
    # 2026-09-30: 0 of the 12 visible Latest entries had a screenshot, 12 of
    # 12 on each of three Random pages. Every tour GIF up to 9.7.40 showed
    # that FILE grid (zxnu_zxdb_pane.zxdb_startup_initial_load documents the
    # same trap for the app's own restart). Waiting longer cannot help, so
    # the wait below insists on pictures and re-rolls a page short of them.
    ZXDB_MIN_PICTURES = 10

    def zxdb_ready():
        return (not getattr(win, "_zxdb_search_loading", False)
                and pictures("zxdb") >= ZXDB_MIN_PICTURES)

    def zxdb(capture=True):
        step(300, lambda: tab.setCurrentIndex(tab_index("ZXDB")), "ZXDB tab")
        for attempt in range(3):
            if attempt == 0:
                roll = win.zxdb_on_random
            else:
                def roll():
                    if not zxdb_ready():
                        log(f"ZXDB: {pictures('zxdb')} pictures "
                            "- rolling another random page")
                        win.zxdb_on_random()
            step(1000, roll, f"ZXDB random ({attempt + 1})")
            wait_until(zxdb_ready, 25000, f"ZXDB pictures ({attempt + 1})")
        step(1500, lambda: log(f"zxdb: {pictures('zxdb')}/12 pictures"), "settle")
        if capture:
            capture_segment("zxdb")

    def unite(capture=True):
        # Unite!'s merge fans out to all three sources; its own wait is the
        # longest (it used to be a fixed 12 s). The fan-out drives the ZXDB
        # pane through zxdb_on_latest, so it puts the FILE grid back on ZXDB:
        # nothing may record ZXDB after this without re-rolling it first.
        step(300, lambda: tab.setCurrentIndex(tab_index("Unite")), "Unite tab")
        step(1000, lambda: win._allinone_on_latest(), "Unite latest")
        step(12000, lambda: None, "Unite merge")
        wait_until(lambda: settled("unite"), 20000, "Unite thumbnails settled")
        step(0, lambda: log(f"unite: {pictures('unite')}/12 pictures"), "")
        if capture:
            capture_segment("unite")

    def all_galleries(capture=True):
        if capture:
            # The tabs tour's order: ZXDB is recorded before Unite! resets it.
            gallery("GetIt", "getit", win.getit_on_latest)
            gallery("ZXArt", "zxart", win.zxart_on_latest)
            zxdb()
            unite()
        else:
            # Wizzy's unrecorded warm-up: Unite! first, ZXDB's Random page
            # last, so it is still on the pane when his tour gets there.
            unite(False)
            gallery("GetIt", "getit", win.getit_on_latest, False)
            gallery("ZXArt", "zxart", win.zxart_on_latest, False)
            zxdb(False)

    def force_english():
        # EVERY frame is English, whatever the cfg or the OS says - the first
        # step of both tours. The demo cfg seeds ui_language=en, but a blank
        # value adopts the OS language on a first run and a stale one would go
        # straight into the GIFs. The Settings combo is the user's own gesture
        # (it re-translates the whole window live and persists the choice);
        # when it already says English the walk is re-applied anyway, since
        # nothing guarantees the widgets were last translated to match it.
        combo = win.settings_ui_language_combo
        en = combo.findData("en")
        if combo.currentIndex() != en:
            combo.setCurrentIndex(en)
        else:
            win._i18n_apply("en")
        from zxnu_config import _zxart_set_language
        from zxnu_i18n import current_ui_language
        _zxart_set_language("eng")           # zxArt's own content language
        log(f"UI language: {current_ui_language()}")

    # --- the tabs tour -------------------------------------------------------
    def tabs_tour():
        step(400, force_english, "English")
        step(200, lambda: win.resize(*WINDOW), "resize")
        # Mask the local IP before ANY tab entry: the SD Card and NextSync views
        # share one tab now, so entering it can run NextSync's prepare scan.
        step(200, lambda: patch_ip(), "mask IPs (early)")
        step(9000, lambda: transfer_subtab(TRANSFER_SUBTAB_SDCARD), "SD tab")
        step(1200, lambda: None, "settle")
        capture_segment("sdcard")

        # Re-apply: modules imported since the early pass get masked too. The
        # Remote Explorer's idle overlay names this PC and its addresses.
        step(300, patch_ip, "mask IPs")
        step(300, lambda: transfer_subtab(TRANSFER_SUBTAB_REMOTE), "remote explorer")
        step(4000, lambda: None, "RE settles")
        capture_segment("nextsync_re")

        all_galleries()

        step(300, lambda: tab.setCurrentIndex(tab_index("Floyd")), "Alien Floyd's tab")
        step(2500, lambda: None, "attract mode")
        capture_segment("alienfloyds")

    # --- Wizzy's tour (docs/media/wizzy-tour.gif) ----------------------------
    # The wizard's OWN tour, driven through its own methods: start_tour() and
    # next_tour_step() are what his "Next" button calls. The demo cfg keeps him
    # off (the tabs tour must not show him), so he is switched on here for
    # this run only - set_enabled(persist=False) leaves the cfg alone.
    def wizzy_tour():
        from zxnu_wizard_content import GUIDES, TOUR_STEPS
        wiz = win._wizard

        def quiet():
            # No idle gestures, no once-a-session ZX Next Remote pitch and no
            # "want a guided tour of this tab?" offers: only what this script
            # asks for may appear in the frames.
            # An offer fires once per topic, and a topic is a guide id or a
            # tour key (_tab_topic): mark them all as spent. Not by walking
            # the tab titles - the Transfer tools tab answers with whichever
            # sub-tab is selected, which would leave the other one armed.
            wiz._idle_timer.stop()
            wiz._offered_tabs.update(GUIDES)
            wiz._offered_tabs.update(s[1] for s in TOUR_STEPS)
            # Fetch every step's "From the manual" teaser now, while no tour
            # is running (a landing then only fills the cache): each step
            # appends it at once instead of growing a page mid-recording.
            for s in TOUR_STEPS:
                wiz._request_teaser(s[2])

        def stroll():
            # Walk like an Egyptian, the full length of the promenade: the
            # idle timer that normally starts it (at random) is stopped.
            wiz._dismiss()
            home = wiz._stroll_home()
            wiz.sprite.move(home, wiz.sprite.y())
            wiz._stroll_target = max(0, home - int(win.width() * 0.45))
            wiz.sprite.set_gesture("walk_left")
            wiz._stroll_timer.start()

        step(400, force_english, "English")
        step(200, lambda: win.resize(*WINDOW), "resize")
        step(200, lambda: patch_ip(), "mask IPs (early)")
        # The wizard's own startup() runs 2.2 s in (and stays silent: he is
        # off). Visit the galleries unrecorded meanwhile, so each tour step
        # finds its pictures already in place.
        step(9000, patch_ip, "mask IPs")
        all_galleries(capture=False)
        step(300, lambda: transfer_subtab(TRANSFER_SUBTAB_SDCARD), "SD tab")
        step(300, quiet, "wizard: quiet + teasers")
        step(4000, lambda: wiz.set_enabled(True, persist=False), "wizard on")
        step(1500, wiz.start_tour, "tour start")
        step(2000, lambda: None, "bubble settles")
        plan = [s[1] for s in TOUR_STEPS if wiz._resolve_step(s) is not None]
        log(f"tour plan: {plan}")
        for key in plan:
            # English throughout (force_english above): the opening step
            # INVITES a language pick, and the GIF deliberately does not take
            # it up.
            if key in WIZZY_GRAB:
                capture_segment(key.split(".", 1)[1])
            step(300, wiz.next_tour_step, f"next after {key}")
            step(2500, lambda: None, "bubble settles")
        capture_segment("finale")        # the kudos + goodbye
        step(300, lambda: tab.setCurrentIndex(tab_index("GetIt")), "GetIt tab")
        step(1200, stroll, "stroll")
        capture_segment("stroll")

    # --- the live Remote Explorer (docs/media/remote-explorer-live.gif) ------
    # One continuous recording, not stops: a Next connects, its card is
    # browsed, a game goes to it and a music folder comes back. Everything goes
    # through what the user's own clicks call.
    def live_session():
        import functools
        import zxnu_nextsync_pane
        from tour_fake_next import FakeNext
        from zxnu_config import ZX_NEXT_UNITE_DOTN_VERSION
        from zxnu_remote_explorer import RE_PATH_ROLE

        class Port(int):
            """Binds as itself, prints as 2048: a reader of the GIF must not
            take this run's free port for the one to open in a firewall."""
            def __str__(self):
                return "2048"
            def __format__(self, spec):
                return format(2048, spec)

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = Port(probe.getsockname()[1])
        zxnu_nextsync_pane.run_remote_listen_server = functools.partial(
            zxnu_nextsync_pane.run_remote_listen_server, port=port)
        peer = FakeNext(int(port), ZX_NEXT_UNITE_DOTN_VERSION)
        sample = os.path.join(DEMO, "Spectrum Next")
        frames = []
        rec = QTimer(win)
        rec.setInterval(FRAME_MS)

        def grab():
            # The progress box is a window of its own, which win.grab() does
            # not see: paint it where it stands.
            pix = win.grab()
            painter = QPainter(pix)
            for w in app.topLevelWidgets():
                if isinstance(w, QDialog) and w.isVisible():
                    painter.drawPixmap(w.mapToGlobal(QPoint(0, 0))
                                       - win.mapToGlobal(QPoint(0, 0)), w.grab())
            painter.end()
            frames.append(pix.toImage())    # saved at the end: a PNG costs a frame
        rec.timeout.connect(grab)

        def save():
            rec.stop()
            leaks()
            for i, img in enumerate(frames):
                img.save(os.path.join(OUT, f"seg0_live_{i:03d}.png"))
            log(f"live: {len(frames)} frames, peer error: {peer.error}")

        def pane():
            return win._re_widget

        def pick(view, index):
            view.selectionModel().select(
                index, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
            view.scrollTo(index)

        def next_index(path):
            model = pane().next_model
            for row in range(model.rowCount()):
                found = str(model.item(row, 0).data(RE_PATH_ROLE) or "")
                if found.split(":")[-1] == path:
                    return model.index(row, 0)
            raise LookupError(f"{path} is not listed on the Next")

        def pick_local(*parts):
            pick(pane().local_view, pane()._view_ix(os.path.join(sample, *parts)))

        def shows(path):
            def pred():
                try:
                    return next_index(path).isValid() and not pane()._op_active
                except LookupError:
                    return False
            return pred

        step(400, force_english, "English")
        step(200, lambda: win.resize(*WINDOW), "resize")
        step(200, patch_ip, "mask IPs (early)")
        step(6000, patch_ip, "mask IPs")
        step(300, lambda: transfer_subtab(TRANSFER_SUBTAB_REMOTE), "remote explorer")
        step(2500, lambda: win.nextsync_re_start_button.click(), "server start")
        step(4500, leaks, "privacy check")
        step(0, rec.start, "recording")          # its own toast is gone by now
        step(1300, peer.start, "the Next connects")
        wait_until(shows("/games"), 8000, "card listed")
        step(1500, lambda: pick(pane().next_view, next_index("/games")), "pick /games")
        step(600, lambda: pane()._next_double_clicked(next_index("/games")), "open /games")
        wait_until(shows("/games/GALACTUS.nex"), 5000, "/games listed")
        step(700, lambda: pane()._set_local_dir(os.path.join(sample, "games")), "local games")
        step(1000, lambda: pick_local("games", "ALIEN-ANNIHILATION.nex"), "pick a game")
        step(700, lambda: pane().btn_to_next.click(), "send it")
        wait_until(shows("/games/ALIEN-ANNIHILATION.nex"), 15000, "sent", 100)
        step(1500, lambda: pane()._next_up(), "back to the root")
        step(100, lambda: pane()._set_local_dir(sample), "local root")
        wait_until(shows("/music"), 5000, "root listed")
        # A FOLDER comes back, then is opened: up to 9.8.0 a single file
        # downloaded into the folder shown stayed at 0 B in the local pane.
        step(900, lambda: pick(pane().next_view, next_index("/music")), "pick /music")
        step(700, lambda: pane().btn_to_local.click(), "get it")
        wait_until(lambda: os.path.isfile(os.path.join(sample, "music", "gameover.pt3"))
                   and not pane()._op_active, 15000, "received", 100)
        step(900, lambda: pane()._set_local_dir(os.path.join(sample, "music")), "open it here")
        step(1800, save, "save the frames")
        step(100, lambda: win.nextsync_re_start_button.click(), "server stop")
        step(500, peer.stop, "the Next leaves")

    # --- the wiki's tab screenshots ------------------------------------------
    # Several takes of each, named as the wiki names its picture: what drifts
    # over the panes is random, so the clearest take is picked by eye.
    def wiki_stills():
        def shot(name, *setup):
            """Four takes of *name* once the *setup* calls have run. With
            names on the command line, the others are set up but not taken."""
            for fn in setup:
                step(300, fn, f"{name}: set up")
            if ONLY and name not in ONLY:
                return
            step(3000, leaks, f"privacy check: {name}")
            for i in range(4):
                step(200 if i == 0 else 2500,
                     lambda i=i: win.grab().save(os.path.join(OUT, f"{name}_{i}.png")),
                     f"grab {name} {i}")

        def wanted(*names):
            return not ONLY or any(n in ONLY for n in names)

        def show(fragment):
            def fn():
                index = tab_index(fragment)
                if index < 0:
                    raise LookupError(f"no {fragment!r} tab")
                tab.setCurrentIndex(index)
            return fn

        def eight_favorites():
            for entry in win._pane_retro_galleries["getit"][2]._entries[:8]:
                win._fav_toggle(entry)

        def search_knight():
            win.zxdb_search_input.setText("knight")
            win.zxdb_search_button.click()

        def searches_done():
            # The search goes to every catalogue: their tabs spin meanwhile.
            return settled("zxdb") and all(
                re.search(r"\(\d+\)$", tab.tabText(tab_index(t)))
                for t in ("GetIt", "ZXArt", "ZXDB"))

        def default_boxes():
            # The demo cfg turns these off; the page says they start ticked.
            # Signals blocked: the picture changes, no setting does.
            for box in (win.settings_zxnu_update_check_checkbox,
                        win.settings_wizard_checkbox,
                        win.settings_mame_update_check_checkbox,
                        win.settings_cspect_update_check_checkbox):
                box.blockSignals(True)
                box.setChecked(True)
                box.blockSignals(False)
            # The masked address is longer than a real one: show its start.
            win.settings_rs232_esp_ip_combo.lineEdit().home(False)

        step(400, force_english, "English")
        step(200, lambda: win.resize(*WINDOW), "resize")
        step(200, patch_ip, "mask IPs (early)")
        step(9000, patch_ip, "mask IPs")
        # One calm background for them all: a random one can hide the text.
        bg = win.settings_bg_image_combo
        step(300, lambda: bg.setCurrentIndex(max(
            i for i in range(bg.count()) if "horizon" in str(bg.itemData(i)))),
            "background")
        shot("sdcard-tab", lambda: transfer_subtab(TRANSFER_SUBTAB_SDCARD),
             win.image_treeview.expandAll)
        shot("nextsync-tab-remote-explorer",
             lambda: transfer_subtab(TRANSFER_SUBTAB_REMOTE))
        if wanted("getit-tab", "favorites-tab", "unite-tab"):
            gallery("GetIt", "getit", win.getit_on_latest, False)
            shot("getit-tab")
            shot("favorites-tab", eight_favorites, show("Favorites"))
        if wanted("zxart-tab"):
            gallery("ZXArt", "zxart", win.zxart_on_latest, False)
            shot("zxart-tab")
        if wanted("unite-tab"):
            unite(False)
            shot("unite-tab")
        if wanted("zxdb-tab"):
            step(300, show("ZXDB"), "ZXDB tab")
            step(500, search_knight, "search")
            step(5000, lambda: None, "ZXDB thumbnails")
            wait_until(searches_done, 120000, "every search done")
            shot("zxdb-tab")
        shot("itchio-tab", show("itch.io"))
        shot("alien-floyds-tab", show("Floyd"))
        shot("settings-tab", show("Settings"), default_boxes)
        shot("help-tab", show("?"))
        # Legacy NextSync last: ticking its box adds a sub-tab that no other
        # picture may show. The recordings never film it. Entering it runs the
        # prepare scan by itself.
        shot("nextsync-tab-classic",
             win.settings_legacy_nextsync_tab_checkbox.click,
             lambda: transfer_subtab(TRANSFER_SUBTAB_CLASSIC))

    if WIZZY:
        wizzy_tour()
    elif STILLS:
        wiki_stills()
    elif LIVE:
        live_session()
    else:
        tabs_tour()
    step(500, app.quit, "quit")

    def poll(w, name, waited, then):
        try:
            ok = bool(w.pred())
        except Exception:
            log(f"WAIT FAILED: {name}\n" + traceback.format_exc())
            ok = True
        if ok or waited >= w.timeout_ms:
            log(f"wait: {name} -> {'ok' if ok else 'TIMED OUT'} after {waited} ms")
            then()
            return
        QTimer.singleShot(w.poll_ms, lambda: poll(w, name, waited + w.poll_ms, then))

    def run_next(idx=0):
        if idx >= len(steps):
            return
        delay, fn, name = steps[idx]
        if isinstance(fn, Wait):
            QTimer.singleShot(delay, lambda: poll(fn, name, 0,
                                                  lambda: run_next(idx + 1)))
            return
        def fire():
            try:
                if name and not name.startswith("grab"):
                    log(f"step: {name}")
                fn()
            except Exception:
                log(f"STEP FAILED: {name}\n" + traceback.format_exc())
            run_next(idx + 1)
        QTimer.singleShot(delay, fire)
    run_next()

def patched_exec(*args, **kwargs):
    # Called as app.exec() — PySide's exec takes no arguments, drop `self`.
    QTimer.singleShot(600, lambda: _try(orchestrate))
    return _orig_exec()

def _try(fn):
    try:
        fn()
    except Exception:
        log("ORCHESTRATE FAILED\n" + traceback.format_exc())
        QApplication.instance().quit()

QApplication.exec = patched_exec

open(STATUS, "w").write(f"capture starting ({NAME})\n")
script = os.path.join(DEMO, "zx-next-unite.py")
sys.argv = [script]
try:
    runpy.run_path(script, run_name="__main__")
except SystemExit:
    pass
log(f"done, frames: {len(os.listdir(OUT))}")
print("frames captured:", len(os.listdir(OUT)))
if LEAKED:
    sys.exit("PRIVATE DATA ON SCREEN - do not publish these frames: " + STATUS)
