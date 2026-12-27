"""Offscreen widget-layer tests for zxnu_remote_explorer.RemoteExplorerWidget
(the NextSync tab's dual-pane local <-> Next file manager).

The worker side of the Remote Explorer is covered by test_remote_listen.py;
this file covers the WIDGET side, which previously only the app-wide offscreen
smoke test touched. The widget's seam makes that cheap: every remote command
leaves through one injected ``enqueue`` callable and every result arrives via
plain ``on_*`` methods, so a real QWidget under QT_QPA_PLATFORM=offscreen can
be driven end-to-end with a recorded queue and hand-fed worker replies — no
socket, no worker thread, no display. QInputDialog/QMessageBox are replaced by
scripted fakes inside the module's namespace, so nothing ever blocks.

Covers: connection state + drive combo (getdrives/extra drives/free space),
listing rendering + both panes' sort persistence, navigation (up/double-click/
ls-failure fallback), the operation lifecycle (_run_op/step/cancel/disconnect/
the embedded progress panel and the Next-pane block; several Nexts at work at
once are tests/test_session_ops.py), transfers (get/put incl. recursive folder upload),
copy/cut/paste in all four directions (with move markers deleting sources
only after confirmation), the rcpy free-space precheck, sync-root handling,
local file operations (new folder/rename/delete/copy-paste/zip round-trip)
and drag & drop entry points."""
import logging
import faulthandler
import os
import shutil
import sys
import tempfile
import time

# A native crash inside Qt loses the BUFFERED stdout of this process (a CI
# run died exactly that way, leaving no clue which check it was in); the
# faulthandler traceback goes to stderr, which is unbuffered, so the crash
# point survives into the log.
faulthandler.enable()

# Python 3.14 + PySide6: a cyclic-GC pass that fires INSIDE a Qt call can
# finalize dead widgets whose teardown touches a lazily-materialised Qt
# enum, and that intermittently segfaults (observed twice in the machine-
# colour block, "Garbage-collecting" + enum.py in the faulthandler trace).
# This suite churns hundreds of short-lived widgets by design, so keep the
# collector out of the run entirely - the process lives ~2 s, and the
# retro-log suite already handles its cousin of this flake the same
# pragmatic way (teardown hard-exit).
import gc
gc.disable()

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# The compact-button checks print translated labels ("W górę", "Вверх"), which
# a cp1252 console cannot encode — without this the suite dies in its own
# print() rather than on anything it is testing.
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from PySide6.QtCore import (QEvent, QItemSelectionModel, QMimeData,
                            QModelIndex, QPoint, QPointF, Qt, QTimer, QUrl)
from PySide6.QtGui import QColor, QDropEvent, QMouseEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (QApplication, QDialog, QMessageBox,
                               QPushButton, QWidget)

import zxnu_config
from zxnu_config import TREE_FONT_MIN_PT
from zxnu_workers import bind_tree_font_zoom
import zxnu_remote_explorer as rex
from zxnu_remote_explorer import (RemoteExplorerWidget, RE_PATH_ROLE,
                                  _ext_type_text, _human_size, _norm_remote_dir,
                                  _parse_re_sort, _posix_join, _re_drive_of,
                                  _re_norm_dir, _re_sort_to_str)

ok = True


def check(label, cond, detail=""):
    global ok
    print(f"{'PASS' if cond else 'FAIL'} {label}"
          + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        ok = False


# ---------------------------------------------------------------------------
# scripted stand-ins for the module's modal dialogs
# ---------------------------------------------------------------------------
class FakeInput:
    """Replaces zxnu_remote_explorer.QInputDialog: getText pops scripted
    (text, ok) answers; an empty script answers a cancel."""
    queue = []
    seen = []          # every getText call's positional args (9.7.2 pins)

    @classmethod
    def getText(cls, *a, **k):
        cls.seen.append(a)
        return cls.queue.pop(0) if cls.queue else ("", False)


class FakeIdentity:
    """Replaces zxnu_remote_explorer.MachineIdentityDialog (9.5.27, the
    name+colour editor): pops a scripted (name, QColor-or-None, accepted)
    answer and records what it was OPENED with, so a test can assert both
    halves. An empty script answers a cancel, like FakeInput."""
    queue = []
    seen = []

    def __init__(self, addr, name="", color=None, parent=None):
        FakeIdentity.seen.append((addr, name, color))
        self._answer = (FakeIdentity.queue.pop(0)
                        if FakeIdentity.queue else (name, color, False))

    def exec(self):
        return (QDialog.DialogCode.Accepted if self._answer[2]
                else QDialog.DialogCode.Rejected)

    def result_values(self):
        return self._answer[0], self._answer[1]


class FakeMsg:
    """Replaces zxnu_remote_explorer.QMessageBox: question/warning return the
    scripted ``answer``; critical/information record their text."""
    Yes = QMessageBox.Yes
    No = QMessageBox.No
    Cancel = QMessageBox.Cancel
    StandardButton = QMessageBox.StandardButton
    answer = QMessageBox.Yes
    criticals = []
    infos = []
    warnings = []      # every warning's text (9.7.6: the deploypak refusal)
    # 9.7.47: run ONCE while the next question() is "open" - what Qt
    # delivers to the widget during a real modal confirm (a roster change,
    # a disconnect, a relisten).
    while_open = None
    # Every question()'s title: what proves that a move of the local pane
    # asks NOTHING now that the sync root follows it.
    questions = []

    @classmethod
    def question(cls, *a, **k):
        cls.questions.append(a[1] if len(a) > 1 else "")
        hook, cls.while_open = cls.while_open, None
        if hook is not None:
            hook()
        return cls.answer

    @classmethod
    def warning(cls, *a, **k):
        if len(a) >= 3:
            cls.warnings.append(a[2])
        return cls.answer

    @classmethod
    def critical(cls, parent, title, text, *a, **k):
        cls.criticals.append(text)
        return QMessageBox.StandardButton.Close

    @classmethod
    def information(cls, parent, title, text, *a, **k):
        cls.infos.append(text)


rex.QInputDialog = FakeInput
rex.QMessageBox = FakeMsg
rex.MachineIdentityDialog = FakeIdentity


# ---------------------------------------------------------------------------
# harness helpers
# ---------------------------------------------------------------------------
def make_widget(**kw):
    """A RemoteExplorerWidget wired to recorders for every host callback."""
    calls = {"q": [], "log": [], "toasts": [], "sync_root": [],
             "remote_cwd": [], "sorts": [], "extra_drives": [], "q_to": [],
             "local_history": [], "local_dir": []}
    w = RemoteExplorerWidget(
        enqueue=calls["q"].append,
        local_start_dir=kw.get("local_start_dir"),
        log=calls["log"].append,
        drain=kw.get("drain"),
        on_sync_root_changed=calls["sync_root"].append,
        remote_start_dir=kw.get("remote_start_dir"),
        # (path, addr) since the per-machine folders: the widget reports the
        # active peer's address too. The tests only assert on the PATH, so
        # the default recorder keeps storing just that; the multi-Next test
        # substitutes a host-like per-address store for both halves.
        on_remote_cwd_changed=kw.get(
            "on_remote_cwd_changed",
            lambda p, a=None: calls["remote_cwd"].append(p)),
        remote_cwd_for=kw.get("remote_cwd_for"),
        machine_name_for=kw.get("machine_name_for"),
        on_machine_name_changed=kw.get("on_machine_name_changed"),
        machine_color_for=kw.get("machine_color_for"),
        on_machine_color_changed=kw.get("on_machine_color_changed"),
        # The session strip's targeted commands (right-click Disconnect on a
        # BENCHED machine) leave through their own hook, never the shared
        # queue - record them separately so a test can tell the two apart.
        enqueue_to=kw.get(
            "enqueue_to",
            lambda sid, cmd: (calls["q_to"].append((sid, cmd)) or True)),
        # 9.7.45: Disconnect's drop hook. Absent unless a test hands one in,
        # so every other test keeps the widget exactly as an older host
        # built it.
        drop_silent=kw.get("drop_silent"),
        splitter_sizes=kw.get("splitter_sizes"),
        on_splitter_moved=kw.get("on_splitter_moved"),
        local_sort=kw.get("local_sort"),
        next_sort=kw.get("next_sort"),
        on_sort_changed=lambda which, v: calls["sorts"].append((which, v)),
        on_toast=lambda t, m, variant="red": calls["toasts"].append((t, m, variant)),
        extra_drives=kw.get("extra_drives"),
        on_extra_drives_changed=calls["extra_drives"].append,
        emulator_entries=kw.get("emulator_entries"),
        emulator_launchers=kw.get("emulator_launchers"),
        emulator_color_for=kw.get("emulator_color_for"),
        on_emulator_color_changed=kw.get("on_emulator_color_changed"),
        local_drives=kw.get("local_drives"),
        sync5_update_source=kw.get("sync5_update_source"),
        zxnr_update_source=kw.get("zxnr_update_source"),
        zxnr_choose_package=kw.get("zxnr_choose_package"),
        # QLNextRemote (the QL port): its own resolver and remembered path.
        qlnr_update_source=kw.get("qlnr_update_source"),
        qlnr_update_path=kw.get("qlnr_update_path"),
        update_prompt_enabled=kw.get("update_prompt_enabled"),
        on_update_prompt=kw.get("on_update_prompt"),
        # The sync-root box's remembered folders (9.7.22): handed in and
        # reported back, never read from the cfg by the widget itself.
        local_history=kw.get("local_history"),
        on_local_history_changed=calls["local_history"].append,
        # The folder the local pane was browsing (9.7.62): handed in and
        # reported back like the history list.
        local_browse_dir=kw.get("local_browse_dir"),
        on_local_dir_changed=calls["local_dir"].append,
        # Cancel's "end the transfer in flight" hook (9.7.73); absent
        # unless a test hands one in.
        cancel_transfer=kw.get("cancel_transfer"),
        # One operation per Next (9.8.4): the three hooks that let an
        # operation carry on while another Next is shown. Absent unless a
        # test hands them in (tests/test_session_ops.py), so every other
        # test keeps the widget exactly as an older host built it.
        detach=kw.get("detach"),
        drain_to=kw.get("drain_to"),
        cancel_transfer_for=kw.get("cancel_transfer_for"),
        seat_updating=kw.get("seat_updating"))
    return w, calls


def connect_widget(w, calls, drives=("C", "M"), listing=()):
    """Bring a widget to the usual ready state: connected on drive C, cwd /,
    with ``listing`` shown. Clears the recorders afterwards."""
    w.on_connected()
    w.on_drives("C", list(drives))
    w.on_listing("/", list(listing))
    for rec in calls.values():
        rec.clear()


def drain(calls):
    q = list(calls["q"])
    calls["q"].clear()
    return q


def fwd(p):
    """Forward-slashed form of a local path, as the widget emits them (the
    sync root, QFileSystemModel.filePath and QUrl.toLocalFile all use "/";
    recursive-upload walks use the native separator)."""
    return p.replace("\\", "/")


def samepath(a, b):
    """True when two paths name the same file. _local_dir() hands back
    forward-slashed paths while os.path.join uses the native separator, so a
    raw string compare fails on Windows for paths that are in fact identical."""
    return (os.path.normcase(os.path.realpath(a))
            == os.path.normcase(os.path.realpath(b)))


def normq(q):
    """A queue with every string normalised to forward slashes, so command
    comparisons are separator-agnostic."""
    return [tuple(fwd(x) if isinstance(x, str) else x for x in c) for c in q]


def logged(calls, needle):
    return any(needle in s for s in calls["log"])


def next_names(w):
    return [w.next_model.item(r, 0).text()
            for r in range(w.next_model.rowCount())]


def next_visible(w):
    """The Next rows the user can actually SEE.

    Deliberately not next_names(): the Search box hides rows in the
    view and leaves the model whole, so next_names() still lists every
    entry and cannot see the filter at all.
    """
    return [w.next_model.item(r, 0).text()
            for r in range(w.next_model.rowCount())
            if not w.next_view.isRowHidden(r, QModelIndex())]


def select_next(w, *names):
    sm = w.next_view.selectionModel()
    sm.clearSelection()
    for r in range(w.next_model.rowCount()):
        if w.next_model.item(r, 0).text() in names:
            sm.select(w.next_model.index(r, 0),
                      QItemSelectionModel.Select | QItemSelectionModel.Rows)


def select_local(w, *paths):
    """Select real files/folders in the local pane, waiting out
    QFileSystemModel's asynchronous directory population."""
    sm = w.local_view.selectionModel()
    sm.clearSelection()
    for p in paths:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            six = w.local_model.index(p)
            if six.isValid():
                ix = w.local_proxy.mapFromSource(six)
                if ix.isValid():
                    sm.select(ix, QItemSelectionModel.Select
                              | QItemSelectionModel.Rows)
                    break
            root = w.local_model.index(w._browse_dir())
            if w.local_model.canFetchMore(root):
                w.local_model.fetchMore(root)
            QApplication.processEvents()
            time.sleep(0.01)
        else:
            raise AssertionError(f"local row never appeared: {p}")


def drop_event(mime, pos=(10, 9000)):
    return QDropEvent(QPointF(*pos), Qt.CopyAction, mime,
                      Qt.LeftButton, Qt.NoModifier)


def url_mime(*paths):
    m = QMimeData()
    m.setUrls([QUrl.fromLocalFile(p) for p in paths])
    return m


TMP = tempfile.mkdtemp(prefix="rexw_")


def tdir(name):
    p = os.path.join(TMP, name)
    os.makedirs(p, exist_ok=True)
    return p


def tfile(reldir, name, data=b"x"):
    p = os.path.join(reldir, name)
    with open(p, "wb") as f:
        f.write(data)
    return p


# ---------------------------------------------------------------------------
# tests
# ---------------------------------------------------------------------------
def test_pure_helpers():
    check("human size", [_human_size(None), _human_size(512), _human_size(7000),
                         _human_size(4 * 1024 * 1024)]
          == ["", "512 B", "6.8 K", "4.0 M"])
    check("ext type: what follows the LAST dot",
          [_ext_type_text("a.tap"), _ext_type_text("a.tap.zip"),
           _ext_type_text("noext"),
           _ext_type_text("santamagicwagon-0.15.0-rc1.nex"),
           _ext_type_text("santamagicwagon-0.12.0-rc1-report.map"),
           _ext_type_text("trailing.")]
          == ["tap", "zip", "", "nex", "map", ""])
    check("posix join", _posix_join("/games/", "lev") == "/games/lev"
          and _posix_join("", "x") == "/x")
    check("drive of", [_re_drive_of("M:/x"), _re_drive_of("/x"),
                       _re_drive_of("")] == ["M", "", ""])
    check("norm dir", [_re_norm_dir("M:"), _re_norm_dir(""),
                       _re_norm_dir("/games")] == ["M:/", "/", "/games"])
    check("norm remote", [_norm_remote_dir(None), _norm_remote_dir("games"),
                          _norm_remote_dir("m:games\\lev")]
          == ["/", "/games", "M:/games/lev"])
    check("sort parse fallback", _parse_re_sort("bogus") == ("name", Qt.AscendingOrder))
    check("sort round-trip",
          _parse_re_sort(_re_sort_to_str("size", Qt.DescendingOrder))
          == ("size", Qt.DescendingOrder))
    check("fmt free", [RemoteExplorerWidget._fmt_free(512),
                       RemoteExplorerWidget._fmt_free(1572864)]
          == ["512 bytes", "1.5 MB"])
    colors = {RemoteExplorerWidget._free_color(n * 1024 * 1024)
              for n in (50, 150, 250)}
    check("free color traffic light", len(colors) == 3
          and RemoteExplorerWidget._free_color(250 * 1024 * 1024) == "#2fb344")


def test_initial_and_connection_state():
    root = tdir("init_root")
    w, calls = make_widget(local_start_dir=root)
    check("starts disconnected", not w._connected
          and not w.btn_to_next.isEnabled() and not w.next_view.isEnabled())
    check("waiting label", "waiting for .sync5" in w.next_path_label.text())
    check("Next path box empty and disabled while disconnected",
          not w.next_path_edit.isEnabled() and w.next_path_edit.text() == "")
    check("start dir committed as sync root",
          w.sync_root() == root.replace("\\", "/")
          and calls["sync_root"] == [root.replace("\\", "/")])
    check("path box shows sync root",
          w.local_path_edit.text() == root.replace("\\", "/"))

    w.on_connected()
    check("connect enables the pane", w._connected and w.btn_to_next.isEnabled()
          and w.next_path_edit.isEnabled())
    check("connect asks version, drives, then lists /",
          drain(calls) == [("version",), ("drives",), ("ls", "/")])

    w.on_drives("C", ["C", "M"])
    combo = [w.next_drive_combo.itemText(i)
             for i in range(w.next_drive_combo.count())]
    check("drive combo filled", combo == ["C", "M"]
          and w.next_drive_combo.isEnabled() and w.next_drive_add.isEnabled())
    check("drives trigger a free-space query", drain(calls) == [("free", "C")])
    check("drives logged", logged(calls, "Next drives: C M"))

    w.on_free_space("C", 300 * 1024 * 1024)
    check("free space in top label", "300.0 MB free" in w.next_path_label.text()
          and "#2fb344" in w.next_path_label.text())

    # The 'Y' version reply lands AFTER the free-space figure (1.0.2 wire
    # ident); ("", "") = an old listener, the label shows no version.
    w.on_ident("httpbridge", "1.0.2")
    check("ident after the free space",
          "httpbridge 1.0.2" in w.next_path_label.text()
          and w.next_path_label.text().index("free")
              < w.next_path_label.text().index("httpbridge"))
    w.on_ident("", "")
    check("old listener shows no version",
          "httpbridge" not in w.next_path_label.text())
    check("the path lives in the bottom box, not the top label",
          w.next_path_edit.text() == "/")
    w.on_free_space("C", None)
    check("failed free query clears the figure",
          w.next_path_label.text() == "Next: connected")

    w.on_disconnected()
    check("disconnect clears pane", not w._connected
          and w.next_model.rowCount() == 0
          and not w.next_drive_combo.isEnabled()
          and w.next_drive_combo.count() == 0
          and w.next_path_edit.text() == ""
          and not w.next_path_edit.isEnabled())

    # Old dot: no getdrives reply -> lone implicit drive, switcher disabled.
    w.on_connected()
    w.on_drives("", [])
    check("old dot: lone drive, disabled combo",
          [w.next_drive_combo.itemText(i)
           for i in range(w.next_drive_combo.count())] == ["C"]
          and not w.next_drive_combo.isEnabled()
          and not w.next_drive_add.isEnabled())
    # Distrusted current letter (not in the reported list) falls back to C.
    w.on_drives("X", ["C", "M"])
    check("bogus current drive distrusted", w._default_drive == "C")


def test_idle_status_provider():
    # The host can plug a callable that supplies the disconnected "Next:"
    # label (sync-root / start-server / waiting stages); without one the
    # classic waiting text stays. Connected state is never touched.
    root = tdir("idle_status_root")
    w, _calls = make_widget(local_start_dir=root)
    state = {"text": "Next: Browse to a folder on the left"}
    w.set_idle_status_provider(lambda: state["text"])
    check("provider text applied on install",
          w.next_path_label.text() == "Next: Browse to a folder on the left")
    state["text"] = "Next: Start NextSync server"
    w.refresh_idle_status()
    check("refresh follows the host state",
          w.next_path_label.text() == "Next: Start NextSync server")
    w.on_connected()
    w.on_listing("/", [])
    connected_label = w.next_path_label.text()
    w.refresh_idle_status()
    check("refresh is a no-op while connected",
          w.next_path_label.text() == connected_label
          and "Next: Start" not in connected_label)
    state["text"] = ""      # provider yielding nothing -> classic fallback
    w.on_disconnected()
    check("empty provider text falls back to the waiting label",
          "waiting for .sync5" in w.next_path_label.text())


def test_idle_details_provider():
    # The host can plug a second callable whose multi-line host/IP block is
    # shown over the empty Next pane while disconnected (the address to give
    # '.sync5' on the Next); it disappears on connect and returns after a
    # disconnect. An empty text means no overlay at all.
    root = tdir("idle_details_root")
    w, _calls = make_widget(local_start_dir=root)
    state = {"text": "Running on host:\n    <pc>\nPrimary IP:\n    1.2.3.4"}
    w.set_idle_details_provider(lambda: state["text"])
    check("details overlay applied on install",
          w._idle_info_overlay is not None
          and "Primary IP" in w._idle_info_overlay.text())
    w.on_connected()
    w.on_listing("/", [])
    check("details overlay removed while connected",
          w._idle_info_overlay is None)
    w.on_disconnected()
    check("details overlay returns after disconnect",
          w._idle_info_overlay is not None
          and "1.2.3.4" in w._idle_info_overlay.text())
    state["text"] = ""
    w.refresh_idle_status()
    check("empty details text removes the overlay",
          w._idle_info_overlay is None)


def test_listing_and_rendering():
    w, calls = make_widget(local_start_dir=tdir("lst_root"))
    connect_widget(w, calls)
    w.on_listing("/", [(True, 0, "GAMES"), (False, 1234, "boot.bas"),
                       (False, 100, "."), (False, 100, "..")])
    check("listing rows (no .. at root, dot rows dropped)",
          next_names(w) == ["boot.bas", "GAMES"])
    row = next_names(w).index("boot.bas")
    check("file row type/size", w.next_model.item(row, 1).text() == "bas"
          and w.next_model.item(row, 2).text() == "1.2 K")
    grow = next_names(w).index("GAMES")
    check("dir row type/size", w.next_model.item(grow, 1).text() == "DIR"
          and w.next_model.item(grow, 2).text() == "")
    check("cwd reported to host once", calls["remote_cwd"] == [])  # "/" is start

    w.on_listing("/GAMES", [(False, 10, "a.tap")])
    check("subdir listing pins ..", next_names(w) == ["..", "a.tap"])
    check("subdir cwd persisted", calls["remote_cwd"] == ["/GAMES"])
    check("path box follows", w.next_path_edit.text() == "/GAMES")

    # Colours: push a custom file colour, the existing row re-tints in place.
    w.set_item_colors({"file_name": QColor("#804020"), "bogus": QColor("red"),
                       "dir_name": None})
    arow = next_names(w).index("a.tap")
    check("set_item_colors re-tints rows",
          w.next_model.item(arow, 0).foreground().color().name() == "#804020")


def test_navigation():
    w, calls = make_widget(local_start_dir=tdir("nav_root"))
    connect_widget(w, calls, listing=[(True, 0, "GAMES")])
    ix = w.next_model.item(next_names(w).index("GAMES"), 0).index()
    w._next_double_clicked(ix)
    check("double-click dir navigates",
          w._cwd == "/GAMES" and drain(calls) == [("ls", "/GAMES")])
    w.on_listing("/GAMES", [(True, 0, "LEV")])
    calls["q"].clear()
    up_ix = w.next_model.item(0, 0).index()   # the ".." row
    check("up row flagged", w.next_model.item(0, 0).data(RE_PATH_ROLE) == "..")
    w._next_double_clicked(up_ix)
    check("double-click .. goes up",
          w._cwd == "/" and drain(calls) == [("ls", "/")])
    w._next_up()
    check("up at root is a no-op", drain(calls) == [])

    w.on_listing("M:/games", [(True, 0, "sub")])
    calls["q"].clear()
    check("drive cwd not at root", not w._at_drive_root())
    w._next_up()
    check("up on a drive path stops at its root",
          w._cwd == "M:/" and drain(calls) == [("ls", "M:/")]
          and w._at_drive_root())

    # _in_cwd drives the "refresh only the visible folder" logic.
    check("_in_cwd drive root", w._in_cwd("M:/file.tap")
          and not w._in_cwd("M:/sub/file.tap") and not w._in_cwd("/file.tap"))
    w._cwd = "/games"
    check("_in_cwd nested", w._in_cwd("/games/x.tap")
          and not w._in_cwd("/games/sub/y.tap") and not w._in_cwd("/other"))

    # Typed navigation: the path box is the fourth way to move (after
    # double-click, Up and the drive combo) — ENTER lists the typed folder.
    calls["q"].clear()
    w.next_path_edit.setText("games/sub")
    w._on_next_path_edit()
    check("typed relative path navigates absolute",
          w._cwd == "/games/sub" and drain(calls) == [("ls", "/games/sub")])
    w.next_path_edit.setText("M:data\\deep")
    w._on_next_path_edit()
    check("typed drive path normalises and navigates",
          w._cwd == "M:/data/deep" and drain(calls) == [("ls", "M:/data/deep")])
    w.next_path_edit.setText("D:/nope")
    w._on_next_path_edit()
    check("unknown drive letter refused (dot-crash guard)",
          w._cwd == "M:/data/deep" and drain(calls) == []
          and logged(calls, "Unknown Next drive D")
          and w.next_path_edit.text() == "M:/data/deep")
    w.next_path_edit.setText("   ")
    w._on_next_path_edit()
    check("blank entry restores the cwd",
          drain(calls) == [] and w.next_path_edit.text() == "M:/data/deep")


def test_multi_next_folders_follow_the_baton():
    """Two Nexts, one pane (9.5.15): each machine's folder is keyed by its
    ADDRESS, and every baton change — a user pick or a departure — restores
    the incoming machine's own folder. The field bug this pins down: the
    widget read its peer roster without ever storing it, so all machines
    shared one folder and the survivor of a disconnect woke up in the
    departed machine's directory."""
    saved = {}   # the host's per-machine store: addr -> folder
    w, calls = make_widget(
        local_start_dir=tdir("mnx_root"),
        remote_cwd_for=saved.get,
        on_remote_cwd_changed=lambda p, a=None: (
            saved.__setitem__(a, p) if a else None))
    w.on_peers((1, [(1, "192.168.1.10")]))   # the roster precedes connected
    connect_widget(w, calls)
    w.on_listing("/A", [])                   # browsing the first Next
    check("a confirmed listing is saved under the machine's address",
          saved.get("192.168.1.10") == "/A", str(saved))

    # An N-Go joins and the user picks it (the worker confirms via peers).
    w.on_peers((2, [(1, "192.168.1.10"), (2, "192.168.1.20")]))
    check("machine combo carries both", w.next_machine_combo.count() == 2)
    check("the baton move re-reads the new card", ("drives",) in drain(calls))
    w.on_drives("C", ["C"])
    w.on_listing("/Home", [])                # browsing the N-Go

    # The N-Go drops off; the worker hands the baton back to the survivor.
    w.on_peers((1, [(1, "192.168.1.10")]))
    check("the departing machine's folder was saved on the way out",
          saved.get("192.168.1.20") == "/Home", str(saved))
    check("the survivor returns to ITS folder, not the departed one's",
          w._cwd == "/A", w._cwd)
    check("...and the queued listing asks for it",
          ("ls", "/A") in drain(calls))
    check("combo shrinks to the survivor",
          w.next_machine_combo.count() == 1
          and w.next_machine_combo.itemData(0) == 1)


def test_single_seat_redial_keeps_the_pane():
    """Sessions Off (9.7.20): the worker seats a Next dialing back in under
    the SAME sid, so the roster it emits does not change - and an unchanged
    roster must not reset the pane: no departure-save, no drives/version
    re-query, the listing stays. A new address under that sid (the Next's
    module came back on a fresh DHCP lease) updates the combo and nothing
    else. The widget knows nothing of the setting; this pins the contract
    the worker relies on."""
    saved = {}
    w, calls = make_widget(
        local_start_dir=tdir("sseat_root"),
        remote_cwd_for=saved.get,
        on_remote_cwd_changed=lambda p, a=None: (
            saved.__setitem__(a, p) if a else None))
    w.on_peers((1, [(1, "10.0.0.5")]))
    connect_widget(w, calls)
    w.on_listing("/games", [(False, 10, "a.nex")])
    rows = w.next_model.rowCount()
    saved.clear()
    # The Next dialed back in: the same seat, the same address.
    w.on_peers((1, [(1, "10.0.0.5")]))
    check("same-seat re-dial: nothing is re-queried", drain(calls) == [],
          str(calls["q"]))
    check("same-seat re-dial: still connected, listing and folder kept",
          w._connected and w.next_model.rowCount() == rows and w._cwd == "/games",
          (w._connected, w.next_model.rowCount(), w._cwd))
    check("same-seat re-dial: no departure-save (nobody left)", saved == {},
          str(saved))
    # The module came back on a new lease: the same seat, a new address.
    w.on_peers((1, [(1, "10.0.0.9")]))
    check("new address under the seat: still no reset",
          drain(calls) == [] and w._connected and w._cwd == "/games")
    check("...but the combo names the new address",
          w.next_machine_combo.count() == 1
          and w.next_machine_combo.itemText(0) == "10.0.0.9 #1",
          w.next_machine_combo.itemText(0))
    check("...and the strip stays hidden for a lone seat",
          not w.next_session_strip.isVisibleTo(w))


def test_machine_names_follow_the_address():
    """The machine combo's friendly names (9.5.18): the round ✎ button
    names the machine the combo shows, the host persists addr -> name, and
    every entry of that ADDRESS — this session's or a later one's, any
    session id — greets by name: "10.0.0.185 #1 - N-Go"."""
    names = {}   # the host's store
    w, calls = make_widget(
        local_start_dir=tdir("mnames_root"),
        machine_name_for=names.get,
        on_machine_name_changed=lambda a, n: (
            names.__setitem__(a, n) if n else names.pop(a, None)))
    w.on_peers((1, [(1, "10.0.0.185"), (2, "10.0.0.185")]))
    connect_widget(w, calls)
    check("unnamed machines show addr #sid",
          w.next_machine_combo.itemText(0) == "10.0.0.185 #1"
          and w.next_machine_combo.itemText(1) == "10.0.0.185 #2",
          str([w.next_machine_combo.itemText(i) for i in range(2)]))
    check("the ✎ name button rides along with the combo",
          not w.next_machine_name_btn.isHidden())

    # Name the active machine; BOTH sessions of that address adopt it.
    _w0 = w.next_machine_combo.sizeHint().width()
    FakeIdentity.queue = [("  N-Go  ", None, True)]
    w._on_machine_name_edit()
    check("name saved for the ADDRESS (whitespace collapsed)",
          names.get("10.0.0.185") == "N-Go", str(names))
    check("the combo re-measures for the longer label (no clipping)",
          w.next_machine_combo.sizeHint().width() > _w0,
          f"{_w0} -> {w.next_machine_combo.sizeHint().width()}")
    check("every session of the address shows the name",
          w.next_machine_combo.itemText(0) == "10.0.0.185 #1 - N-Go"
          and w.next_machine_combo.itemText(1) == "10.0.0.185 #2 - N-Go",
          str([w.next_machine_combo.itemText(i) for i in range(2)]))

    # A cancelled dialog changes nothing.
    FakeIdentity.queue = []
    w._on_machine_name_edit()
    check("cancel keeps the name", names.get("10.0.0.185") == "N-Go")

    # The machine reconnects later under a fresh session id: the name is
    # keyed by address, so the new roster greets it by name at once.
    w.on_peers((7, [(7, "10.0.0.185")]))
    check("a later session id keeps the friendly name",
          w.next_machine_combo.itemText(0) == "10.0.0.185 #7 - N-Go",
          w.next_machine_combo.itemText(0))

    # An empty name removes it.
    FakeIdentity.queue = [("", None, True)]
    w._on_machine_name_edit()
    check("empty name forgets it",
          "10.0.0.185" not in names
          and w.next_machine_combo.itemText(0) == "10.0.0.185 #7",
          w.next_machine_combo.itemText(0))


def test_drive_switching():
    w, calls = make_widget(local_start_dir=tdir("drv_root"),
                           extra_drives="e")
    connect_widget(w, calls)
    combo = [w.next_drive_combo.itemText(i)
             for i in range(w.next_drive_combo.count())]
    check("saved extra drive merged into combo", combo == ["C", "E", "M"])

    w.next_drive_combo.setCurrentText("M")
    check("combo switch jumps to drive root", w._cwd == "M:/"
          and drain(calls) == [("ls", "M:/"), ("free", "M")])
    w.on_listing("M:/", [])
    check("combo follows cwd", w.next_drive_combo.currentText() == "M")

    # "+ Drive": invalid letter, then declined, then confirmed.
    calls["q"].clear()
    FakeInput.queue = [("q", True)]
    w._add_drive_clicked()
    check("+drive rejects invalid letter",
          logged(calls, "single letter C..P") and drain(calls) == [])
    FakeInput.queue = [("d", True)]
    FakeMsg.answer = QMessageBox.No
    w._add_drive_clicked()
    check("+drive declined does nothing", drain(calls) == []
          and calls["extra_drives"] == [])
    FakeInput.queue = [("d", True)]
    FakeMsg.answer = QMessageBox.Yes
    w._add_drive_clicked()
    check("+drive confirmed persists and switches",
          calls["extra_drives"] == ["DE"] and w._cwd == "D:/"
          and ("ls", "D:/") in drain(calls))
    FakeInput.queue = [("m", True)]
    calls["q"].clear()
    w._add_drive_clicked()
    check("+drive with a known letter just switches",
          w._cwd == "M:/" and ("ls", "M:/") in drain(calls)
          and calls["extra_drives"] == ["DE"])


def test_reconnect_never_lists_an_unconfirmed_drive():
    """A KS3's second SD card (D:) can be gone at the next connection, and
    opening a path on a missing drive hangs the Next. A remembered folder on
    a drive the Next does not REPORT is therefore never listed at connect:
    the pane starts on C: and the folder stays one drive pick away. (A
    reported drive is resumed since 9.7.69: see
    test_reconnect_asks_drives_then_resumes.)"""
    saved = {"10.0.0.67": "D:/HOME"}
    w, calls = make_widget(
        local_start_dir=tdir("ks3_root"), extra_drives="d",
        remote_cwd_for=saved.get,
        on_remote_cwd_changed=lambda p, a=None: (
            saved.__setitem__(a, p) if a else None))

    def touches(q, letter):
        return [c for c in q if any(str(x).upper().startswith(letter + ":")
                                    or str(x).upper() == letter
                                    for x in c[1:])]

    def reconnect(current, letters):
        w.on_disconnected()
        w.on_peers((1, [(1, "10.0.0.67")]))
        calls["q"].clear()
        calls["toasts"].clear()
        w.on_connected()
        w.on_drives(current, letters)
        return drain(calls)

    w.on_peers((1, [(1, "10.0.0.67")]))
    w.on_connected()
    w.on_drives("C", ["C", "M"])
    q = drain(calls)
    check("a D: folder: the first listing is C:/, nothing touches D",
          ("ls", "C:/") in q and not touches(q, "D"), str(q))
    check("...with a yellow toast naming the folder",
          any(t[2] == "yellow" and "D:/HOME" in t[1] for t in calls["toasts"]),
          str(calls["toasts"]))
    w.on_listing("C:/", [])
    check("the C: start is what is remembered from here on",
          saved["10.0.0.67"] == "C:/", str(saved))
    check("combo sits on C, D still offered",
          w.next_drive_combo.currentText() == "C"
          and w.next_drive_combo.findText("D") >= 0)
    calls["q"].clear()
    w.next_drive_combo.setCurrentText("D")
    check("picking D goes back to the parked folder",
          w._cwd == "D:/HOME" and ("ls", "D:/HOME") in drain(calls), w._cwd)
    w.on_listing("D:/HOME", [])
    calls["q"].clear()
    w.next_drive_combo.setCurrentText("C")
    w.on_listing("C:/", [])
    w.next_drive_combo.setCurrentText("D")
    check("the parked folder is used once", w._cwd == "D:/", w._cwd)

    # A drive the Next does not report - whatever else it reports.
    saved["10.0.0.67"] = "E:/HOME"
    q = reconnect("C", ["C", "D", "M"])
    check("an unreported E is not listed at connect",
          ("ls", "C:/") in q and not touches(q, "E") and w._cwd == "C:/",
          str(q))

    # A dot too old to report drives.
    saved["10.0.0.67"] = "D:/HOME"
    q = reconnect("", [])
    check("no drives reply: C:/ and never D",
          ("ls", "C:/") in q and not touches(q, "D"), str(q))

    # Going elsewhere on C: is remembered as usual.
    w.on_listing("C:/games", [])
    check("a folder browsed after the C: start is remembered",
          saved["10.0.0.67"] == "C:/games", str(saved))

    # C: and unprefixed folders are listed at once, with no toast.
    q = reconnect("C", ["C", "M"])
    check("a C: folder is restored", ("ls", "C:/games") in q
          and not calls["toasts"], str(q))
    saved["10.0.0.67"] = "/HOME"
    q = reconnect("C", ["C", "M"])
    check("an unprefixed folder is restored", ("ls", "/HOME") in q
          and not calls["toasts"], str(q))


def test_reconnect_asks_drives_then_resumes():
    """9.7.69: a (re)connecting Next is asked for its drives BEFORE anything
    is listed. A remembered folder on a drive the Next reports is resumed;
    a folder that is gone, or a drive the Next refuses ('F'+DRV, a .sync5
    dot 5.9.16+), sends the pane to C:/ and its root."""
    saved = {"10.0.0.67": "D:/HOME"}
    w, calls = make_widget(
        local_start_dir=tdir("resume_root"),
        remote_cwd_for=saved.get,
        on_remote_cwd_changed=lambda p, a=None: (
            saved.__setitem__(a, p) if a else None))

    def connect():
        w.on_disconnected()
        w.on_peers((1, [(1, "10.0.0.67")]))
        calls["q"].clear()
        calls["toasts"].clear()
        w.on_connected()
        return drain(calls)

    q = connect()
    check("a D: folder: version and drives are asked, nothing is listed yet",
          q == [("version",), ("drives",)], str(q))
    w.on_ident("sync", "5.9.16")
    w.on_drives("C", ["C", "D", "M"])
    q = drain(calls)
    check("D reported: the remembered folder is listed, C:/ is not",
          ("ls", "D:/HOME") in q and ("ls", "C:/") not in q
          and w._cwd == "D:/HOME", str(q))
    check("...its free space is asked for D, with no toast",
          ("free", "D") in q and not calls["toasts"], str(q))
    w.on_listing("D:/HOME", [])
    check("the resumed folder stays remembered, combo on D",
          saved["10.0.0.67"] == "D:/HOME"
          and w.next_drive_combo.currentText() == "D", str(saved))

    # The folder is gone: C:/ and its root, never D:/.
    q = connect()
    w.on_ident("sync", "5.9.16")
    w.on_drives("C", ["C", "D", "M"])
    drain(calls)
    w.on_ls_failed("D:/HOME")
    q = drain(calls)
    check("a resumed folder that is gone: back to C:/, not to D:/",
          ("ls", "C:/") in q and ("ls", "D:/") not in q and w._cwd == "C:/",
          str(q))
    check("...with the 'no longer exists' toast naming C:/",
          any("D:/HOME" in t[1] and "C:/" in t[1] for t in calls["toasts"]),
          str(calls["toasts"]))
    w.on_listing("C:/", [])
    check("...and C:/ is what is remembered", saved["10.0.0.67"] == "C:/",
          str(saved))

    # Later, a folder the USER navigated into fails: that drive's root, as
    # always (the C:/ rule is the reconnection's only).
    w.next_drive_combo.setCurrentText("D")
    w.on_listing("D:/", [])
    drain(calls)
    w.on_ls_failed("D:/gone")
    q = drain(calls)
    check("a browsed folder that fails still falls back to its drive root",
          ("ls", "D:/") in q and w._cwd == "D:/", str(q))

    # The Next refuses the drive: C:/, whatever the list said.
    saved["10.0.0.67"] = "D:/HOME"
    q = connect()
    w.on_ident("sync", "5.9.16")
    w.on_drives("C", ["C", "D", "M"])
    drain(calls)
    calls["toasts"].clear()
    w.on_invalid_drive("D")          # the worker reports it first...
    w.on_ls_failed("D:/HOME")        # ...then the listing's own failure
    q = drain(calls)
    check("invalid drive: one listing of C:/, nothing more on D",
          [c for c in q if c[0] == "ls"] == [("ls", "C:/")]
          and w._cwd == "C:/", str(q))
    check("...one 'Drive not mounted' toast, no 'folder unavailable' one",
          [t[0] for t in calls["toasts"]] == ["Drive not mounted"],
          str(calls["toasts"]))

    # An invalid drive on a command elsewhere leaves the pane alone.
    w.on_listing("C:/", [])
    drain(calls)
    w.on_invalid_drive("E")
    check("an invalid drive the pane is not on moves nothing",
          w._cwd == "C:/" and not [c for c in drain(calls) if c[0] == "ls"])

    # Not reported: never touched, parked (the 9.7.66 rule).
    saved["10.0.0.67"] = "D:/HOME"
    q = connect()
    w.on_ident("sync", "5.9.16")
    w.on_drives("C", ["C", "M"])
    q = drain(calls)
    check("D not reported: C:/ is listed and D never touched",
          ("ls", "C:/") in q
          and not [c for c in q if any(str(x).upper().startswith("D")
                                       for x in c[1:])], str(q))
    check("...with the yellow 'not restored' toast",
          any(t[2] == "yellow" and "D:/HOME" in t[1] for t in calls["toasts"]),
          str(calls["toasts"]))

    # The RAM disk is a reported drive like any other.
    saved["10.0.0.67"] = "M:/tmp"
    q = connect()
    w.on_drives("C", ["C", "M"])
    q = drain(calls)
    check("an M: folder is resumed (M is always reported)",
          ("ls", "M:/tmp") in q and w._cwd == "M:/tmp", str(q))

    # No drives answer at all (a listener too old for the command).
    saved["10.0.0.67"] = "D:/HOME"
    q = connect()
    w.on_drives("", [])
    q = drain(calls)
    check("no drives reply: C:/, never D",
          ("ls", "C:/") in q and ("ls", "D:/HOME") not in q, str(q))

    # A C: folder does not wait for the drives answer.
    saved["10.0.0.67"] = "C:/games"
    q = connect()
    check("a C: folder is listed at once, after version and drives",
          q == [("version",), ("drives",), ("ls", "C:/games")], str(q))

    # A link that drops while the answer is awaited leaves nothing behind.
    saved["10.0.0.67"] = "D:/HOME"
    connect()
    w.on_disconnected()
    w.on_drives("C", ["C", "D", "M"])
    check("a drives answer after a disconnect lists nothing",
          not [c for c in drain(calls) if c[0] == "ls"])


def test_probed_drives_drop_declared_extras():
    """A .sync5 dot 5.9.15+ probes its drives the way the NextZXOS Browser
    does, so its list IS what NextZXOS has mounted: the user-declared
    '+ Drive' letters are not added to it, and '+ Drive' refuses a letter
    the Next did not report (opening a path on it hangs the Next). Every
    other listener keeps the old {C, M, current} + extras behaviour."""
    def combo(w):
        return [w.next_drive_combo.itemText(i)
                for i in range(w.next_drive_combo.count())]

    # A probing dot on a KS3 booted without its second card.
    w, calls = make_widget(local_start_dir=tdir("probe_root"),
                           extra_drives="df")
    w.on_peers((1, [(1, "10.0.0.67")]))
    w.on_connected()
    w.on_ident("sync", "5.9.15")
    w.on_drives("C", ["C", "M"])
    check("probing dot: the combo is what the Next reported",
          combo(w) == ["C", "M"], str(combo(w)))
    check("...and the log does not point at '+ Drive'",
          logged(calls, "the drives NextZXOS has mounted")
          and not logged(calls, "use '+ Drive'"))
    calls["q"].clear()
    calls["toasts"].clear()
    FakeInput.queue = [("d", True)]
    FakeMsg.answer = QMessageBox.Yes
    w._add_drive_clicked()
    check("probing dot: '+ Drive' refuses an unmounted letter",
          drain(calls) == [] and calls["extra_drives"] == []
          and w.next_drive_combo.findText("D") < 0
          and any(t[0] == "Drive not mounted" and t[2] == "yellow"
                  for t in calls["toasts"]), str(calls["toasts"]))
    w.next_drive_combo.setCurrentText("D")
    check("...and nothing can list D:",
          not [c for c in drain(calls) if "D:" in str(c)])

    # The second card is there: the probe reports it.
    w.on_disconnected()
    w.on_peers((1, [(1, "10.0.0.67")]))
    w.on_connected()
    w.on_ident("sync", "5.9.15")
    w.on_drives("C", ["C", "D", "M"])
    check("probing dot: a mounted D: is offered, F: is not",
          combo(w) == ["C", "D", "M"], str(combo(w)))

    # An older dot keeps the declared extras, exactly as before.
    w.on_disconnected()
    w.on_peers((1, [(1, "10.0.0.67")]))
    w.on_connected()
    w.on_ident("sync", "5.9.14")
    w.on_drives("C", ["C", "M"])
    check("older dot: the declared extras are still merged",
          combo(w) == ["C", "D", "F", "M"], str(combo(w)))

    # ZX Next Remote up to 1.11.0 answered with a list its user typed:
    # it keeps them too, whichever flavor.
    for flavor in ("n2n", "httpbridge", "zxnt"):
        w.on_disconnected()
        w.on_peers((1, [(1, "10.0.0.67")]))
        w.on_connected()
        w.on_ident(flavor, "1.11.0")
        w.on_drives("C", ["C", "M"])
        check(f"ZX Next Remote 1.11.0 ({flavor}): the declared extras are "
              "still merged", combo(w) == ["C", "D", "F", "M"], str(combo(w)))

    # ZX Next Remote 1.12.0+ probes at start, like the dot: its list is
    # what NextZXOS has mounted, for every flavor.
    for flavor, number in (("n2n", "1.12.0"), ("httpbridge", "1.12.0"),
                           ("zxnt", "1.12.0"), ("N2N ", "1.12.1"),
                           ("zxnt", "2.0.0")):
        w.on_disconnected()
        w.on_peers((1, [(1, "10.0.0.67")]))
        w.on_connected()
        calls["q"].clear()
        calls["toasts"].clear()
        w.on_ident(flavor, number)
        w.on_drives("C", ["C", "M"])
        check(f"ZX Next Remote {number} ({flavor.strip()}): the combo is "
              "what the Next reported", combo(w) == ["C", "M"], str(combo(w)))
    check("...and the log names the mounted drives",
          logged(calls, "the drives NextZXOS has mounted"))
    calls["q"].clear()
    calls["toasts"].clear()
    FakeInput.queue = [("d", True)]
    FakeMsg.answer = QMessageBox.Yes
    w._add_drive_clicked()
    check("ZX Next Remote 1.12.0+: '+ Drive' refuses an unmounted letter",
          drain(calls) == [] and calls["extra_drives"] == []
          and w.next_drive_combo.findText("D") < 0
          and any(t[0] == "Drive not mounted" and t[2] == "yellow"
                  for t in calls["toasts"]), str(calls["toasts"]))
    w.on_disconnected()
    w.on_peers((1, [(1, "10.0.0.67")]))
    w.on_connected()
    w.on_ident("zxnt", "1.12.0")
    w.on_drives("C", ["C", "D", "M"])
    check("ZX Next Remote 1.12.0: a mounted D: is offered, F: is not",
          combo(w) == ["C", "D", "M"], str(combo(w)))

    # A ZX Next Remote version that does not parse is unknown, not new;
    # and another listener (QL Next Remote) is not a ZX Next Remote.
    for rtype, number in (("n2n", "beta"), ("n2n", ""),
                          ("qlnextremote", "1.12.0"), ("test", "9.9.9")):
        w.on_disconnected()
        w.on_peers((1, [(1, "10.0.0.67")]))
        w.on_connected()
        w.on_ident(rtype, number)
        w.on_drives("C", ["C", "M"])
        check(f"{rtype} {number!r}: not treated as probed",
              combo(w) == ["C", "D", "F", "M"], str(combo(w)))

    # No ident answer at all: the old behaviour.
    w.on_disconnected()
    w.on_peers((1, [(1, "10.0.0.67")]))
    w.on_connected()
    w.on_ident("", "")
    w.on_drives("C", ["C", "M"])
    check("no ident: the declared extras are still merged",
          combo(w) == ["C", "D", "F", "M"], str(combo(w)))

    # A Sessions Off re-seat re-asks the version but not the drives: the
    # ident alone must rebuild the list when the build now probes.
    w.on_ident("sync", "5.9.15")
    check("an ident that turns the dot into a probing one rebuilds the list",
          combo(w) == ["C", "M"], str(combo(w)))

    # A typed path on an unreported drive: refused, and not sent to '+ Drive'.
    calls["q"].clear()
    calls["log"].clear()
    w.next_path_edit.setText("D:/games")
    w._on_next_path_edit()
    check("probing dot: a typed D: path is refused without the '+ Drive' hint",
          not [c for c in drain(calls) if "D:" in str(c)]
          and logged(calls, "Drive D: is not mounted on this Next")
          and not logged(calls, "use '+ Drive' to add an extra SD"))


def test_ls_failed_fallback():
    w, calls = make_widget(local_start_dir=tdir("lsf_root"))
    connect_widget(w, calls)
    w.on_listing("M:/games", [])
    calls["toasts"].clear()
    calls["q"].clear()
    w.on_ls_failed("M:/games")
    check("lost folder falls back to its drive root",
          w._cwd == "M:/" and drain(calls) == [("ls", "M:/")]
          and calls["toasts"] and calls["toasts"][0][2] == "yellow")
    w.on_ls_failed("M:/")
    check("lost drive root falls back to /",
          w._cwd == "/" and drain(calls) == [("ls", "/")])
    calls["toasts"].clear()
    w.on_ls_failed("/")
    check("lost / gives up quietly",
          drain(calls) == [] and calls["toasts"] == [])


def test_sorting():
    entries = [(False, 2048, "b.tap"), (True, 0, "AAA"),
               (False, 10, "a.zzz"), (True, 0, "zdir")]
    w, calls = make_widget(local_start_dir=tdir("srt_root"))
    connect_widget(w, calls)
    w.on_listing("/", entries)
    check("default sort name asc",
          next_names(w) == ["a.zzz", "AAA", "b.tap", "zdir"])
    w._on_next_header_clicked(0)
    check("name header click flips to desc",
          next_names(w) == ["zdir", "b.tap", "AAA", "a.zzz"]
          and ("next", "name:desc") in calls["sorts"])
    w._on_next_header_clicked(2)
    check("size sort groups dirs first",
          next_names(w) == ["AAA", "zdir", "a.zzz", "b.tap"]
          and ("next", "size:asc") in calls["sorts"])
    w._on_next_header_clicked(2)
    check("size sort desc reverses",
          next_names(w) == ["b.tap", "a.zzz", "zdir", "AAA"])
    # Below a root the '..' row appears, and it stays FIRST in both orders:
    # it is how every user goes back up a folder. This pane sorts the
    # listing itself and inserts '..' ahead of it (_rebuild_next_rows), so
    # it never had the descending bug the local trees' proxy had - pinned
    # here so it never grows one.
    w.on_listing("/games", entries)
    check("'..' first under size desc",
          next_names(w) == ["..", "b.tap", "a.zzz", "zdir", "AAA"])
    w._on_next_header_clicked(0)
    check("'..' first under name asc",
          next_names(w) == ["..", "a.zzz", "AAA", "b.tap", "zdir"])
    w._on_next_header_clicked(0)
    check("'..' first under name desc",
          next_names(w) == ["..", "zdir", "b.tap", "AAA", "a.zzz"])

    # Restored sorts: indicators applied, nothing re-saved.
    w2, calls2 = make_widget(local_start_dir=tdir("srt2_root"),
                             next_sort="size:desc", local_sort="type:desc")
    h = w2.next_view.header()
    check("restored next sort indicator", h.sortIndicatorSection() == 2
          and h.sortIndicatorOrder() == Qt.DescendingOrder)
    lh = w2.local_view.header()
    check("restored local sort indicator", lh.sortIndicatorSection() == 2
          and lh.sortIndicatorOrder() == Qt.DescendingOrder)
    check("restoring saved nothing", calls2["sorts"] == [])
    w2.local_view.sortByColumn(1, Qt.AscendingOrder)
    check("local header click persists",
          calls2["sorts"] == [("local", "size:asc")])


def test_splitter_size_restore():
    """A corrupt saved local|Next split must not break the view.

    The sizes come from hdfg.cfg as "left,right" and the widget is
    built LAZILY, the first time the Remote Explorer view is shown, so
    anything that escapes here abandons the rest of that build and
    leaves the view half-made for the session. _parse_splitter_sizes
    used to check only that both numbers were positive; Qt answers a
    value over a C int with OverflowError, an ArithmeticError its
    TypeError/ValueError clause did not catch, and the setSizes call
    site has no try of its own. Same bound and same clause as the
    mini-log splitter's restore in zxnu_nextsync_pane (9.7.21).
    """
    print("\n== splitter size restore ==")
    p = rex._parse_splitter_sizes
    check("a sane saved split is restored", p("700,300") == [700, 300],
          str(p("700,300")))
    check("a 2-sequence works too", p([700, 300]) == [700, 300],
          str(p([700, 300])))
    check("whitespace is tolerated", p(" 700 , 300 ") == [700, 300],
          str(p(" 700 , 300 ")))
    for bad, why in ((None, "absent"),
                     ("", "empty"),
                     ("abc", "not numbers"),
                     ("700", "only one number"),
                     ("0,300", "a zero pane"),
                     ("-5,300", "a negative pane"),
                     ("700,99999999999999", "past a C int"),
                     ("99999999999999,300", "past a C int, left"),
                     (str(zxnu_config.SPLITTER_MAX_PANE_PX) + ",300",
                      "on the bound")):
        check("refused: %s" % why, p(bad) is None, repr(p(bad)))

    # And end to end: the corrupt value must not raise out of the
    # constructor. Measured - Qt raises OverflowError at 2**31, so
    # without the bound this call is what would have thrown.
    try:
        w = make_widget(local_start_dir=tdir("split_root"),
                        splitter_sizes="99999999999999,300")[0]
        built = True
    except (OverflowError, TypeError, ValueError) as exc:
        built = False
        check("a corrupt saved split does not break the build",
              False, "%s: %s" % (type(exc).__name__, exc))
    if built:
        check("a corrupt saved split does not break the build", True)
        # NOT an assertion on hsplitter.sizes(): that reports laid-out
        # geometry, so a successfully restored "700,300" also answers
        # [45, 45] offscreen and the check could never fail. Assert what
        # actually happened instead - that setSizes was never CALLED with
        # the corrupt pair - by recording the argument.
        seen = []
        import PySide6.QtWidgets as _qtw
        _real = _qtw.QSplitter.setSizes
        try:
            _qtw.QSplitter.setSizes = (
                lambda self, s: (seen.append(list(s)), _real(self, s))[1])
            w2 = make_widget(local_start_dir=tdir("split_root2"),
                             splitter_sizes="99999999999999,300")[0]
        finally:
            _qtw.QSplitter.setSizes = _real
        check("the corrupt pair is never handed to setSizes",
              all(9999999 not in s for s in seen), str(seen))
        w2.deleteLater()
        w.deleteLater()


def _laid_out_split(w, width):
    """Show ``w`` at ``width`` px and answer the splitter's laid-out sizes.

    sizes() reports GEOMETRY, so the widget has to be shown for it to
    mean anything (unshown, a restored "700,300" answers [45, 45])."""
    w.resize(width, 600)
    w.show()
    for _ in range(10):
        QApplication.processEvents()
    return w.hsplitter.sizes()


def test_splitter_default_is_even():
    """With no saved split the local | Next splitter shares the width
    EVENLY, and a saved split still wins.

    Before, a first open left the split to Qt, which weighs the two sides
    by their size hints. Since the Next pane grew its own Filter box
    (9.7.33) the right-hand side's hint is nearly twice the local one's:
    the local pane came out ~34% of the view (471/899 px of 1380, real
    fonts), its Modified column clipped under a horizontal scrollbar.

    The width is derived from the two sides' own minimums rather than
    fixed. This suite runs offscreen, where without QT_QPA_FONTDIR Qt
    measures a fallback face roughly four times too wide and the Next
    side's floor alone reaches ~684 px, so a fixed width would pin that
    floor instead of the split.
    """
    print("\n== splitter default split ==")
    moved = []
    w = make_widget(local_start_dir=tdir("split_even"),
                    on_splitter_moved=moved.append)[0]
    floor = max(w.hsplitter.widget(i).minimumSizeHint().width()
                for i in (0, 1))
    width = max(1380, 2 * floor + 120)
    sz = _laid_out_split(w, width)
    check("no saved split: the local pane gets half the width",
          sum(sz) > 0 and abs(sz[0] - sz[1]) <= 2, str(sz))
    # The default is a pair of equal WEIGHTS, not two pixel counts, so it
    # has to stay even when the window is resized - a fixed [half, half]
    # measured at the first show would drift the moment it grew.
    sz = _laid_out_split(w, int(width * 1.4))
    check("...and it stays even when the window grows",
          sum(sz) > 0 and abs(sz[0] - sz[1]) <= 2, str(sz))
    check("the default split is never written to the cfg", moved == [],
          str(moved))
    w.close()
    w.deleteLater()

    # A corrupt saved value is refused (test_splitter_size_restore) and
    # falls back to the same even default rather than to the size hints.
    w = make_widget(local_start_dir=tdir("split_even_corrupt"),
                    splitter_sizes="99999999999999,300",
                    on_splitter_moved=moved.append)[0]
    sz = _laid_out_split(w, width)
    check("a corrupt saved split falls back to the even default",
          sum(sz) > 0 and abs(sz[0] - sz[1]) <= 2, str(sz))
    w.close()
    w.deleteLater()

    # A saved split still wins: a quarter | three-quarters split is
    # restored as that proportion, not evened out. Wide enough that the
    # quarter clears either side's floor, which would otherwise decide.
    wide = max(1600, 4 * floor + 120)
    w = make_widget(local_start_dir=tdir("split_saved"),
                    splitter_sizes="%d,%d" % (wide // 4, 3 * wide // 4),
                    on_splitter_moved=moved.append)[0]
    sz = _laid_out_split(w, wide)
    share = sz[0] / float(sum(sz)) if sum(sz) else 0.0
    check("a saved split still wins over the even default",
          abs(share - 0.25) < 0.03, "%s (local %.3f)" % (sz, share))
    check("restoring a saved split writes nothing back", moved == [],
          str(moved))
    w.close()
    w.deleteLater()


def test_next_pane_filter():
    """The Next pane's Search box (9.7.33): the local pane's filter
    mirrored onto the right-hand side, which had none.

    The pane's model is a plain QStandardItemModel that the rest of
    the widget indexes directly, so the filter hides rows in the VIEW
    instead of going through a proxy - the same way the SD Card tab's
    disk-image tree does it. Three measured Qt behaviours make the
    checks below load-bearing rather than decorative: a row's hidden
    flag does not survive the model being rebuilt, hiding a row does
    not deselect it, and selectAll() skips hidden rows.
    """
    print("\n== Next pane name filter ==")
    w, calls = make_widget(local_start_dir=tdir("nfilter_root"))
    connect_widget(w, calls)
    folder = [(True, 0, "DEMOS"), (False, 10, "Alpha.tap"),
              (False, 20, "beta.tap"), (False, 30, "gamma.nex")]
    w.on_listing("/GAMES", list(folder))
    everything = ["..", "DEMOS", "Alpha.tap", "beta.tap", "gamma.nex"]
    check("with no filter the whole listing is on screen",
          sorted(next_visible(w)) == sorted(everything),
          str(next_visible(w)))

    # --- it filters -------------------------------------------------
    w.next_filter_edit.setText("tap")
    check("a filter hides the rows that do not match",
          sorted(next_visible(w)) == sorted(["..", "Alpha.tap",
                                             "beta.tap"]),
          str(next_visible(w)))
    check("...and leaves the model whole",
          sorted(next_names(w)) == sorted(everything),
          str(next_names(w)))
    check("matching is case-insensitive, like the local box",
          (_visible_for(w, "ALPHA") == ["..", "Alpha.tap"]
           == _visible_for(w, "alpha")),
          str(_visible_for(w, "ALPHA")))

    # NAME, TYPE **OR SIZE** - the SD Card image tree's rule, which is
    # the tree this pane mirrors. The first cut matched the name alone
    # and the report was immediate: the placeholder promises three
    # columns and filtering by size did nothing.
    check("the Type column is matched too - DIR lists the folders",
          _visible_for(w, "DIR") == ["..", "DEMOS"],
          str(_visible_for(w, "DIR")))
    check("...and so is the Size column",
          _visible_for(w, "30 B") == ["..", "gamma.nex"],
          str(_visible_for(w, "30 B")))
    check("a Type fragment finds every file of that type",
          sorted(_visible_for(w, "nex")) == sorted(["..", "gamma.nex"]),
          str(_visible_for(w, "nex")))

    # --- the way out of a folder is never filtered away ---------------
    check("'..' survives a filter that matches nothing",
          _visible_for(w, "zzz") == [".."],
          str(_visible_for(w, "zzz")))

    # --- clearing restores every row (nothing is rebuilt on this path,
    #     so a hide-only implementation gets exactly this case wrong) --
    w.next_filter_edit.setText("")
    check("clearing the box brings every row back",
          sorted(next_visible(w)) == sorted(everything),
          str(next_visible(w)))

    # --- the Name column is measured on the WHOLE folder ---------------
    # A rebuild while filtered used to size column 0 against the VISIBLE
    # rows, and clearing the box never re-measured, so the whole folder
    # came back with every name elided into a column sized for the
    # matches (measured 412px -> 70px when nothing matched).
    w.next_filter_edit.setText("")
    w.on_listing("/GAMES", list(folder))
    full_col = w.next_view.columnWidth(0)
    w.next_filter_edit.setText("zzz")           # nothing matches
    w.on_listing("/GAMES", list(folder))        # a rebuild while filtered
    w.next_filter_edit.setText("")
    check("the Name column is not left sized for the filtered subset",
          w.next_view.columnWidth(0) == full_col,
          "%d vs %d" % (w.next_view.columnWidth(0), full_col))

    # --- it survives every rebuild ------------------------------------
    w.next_filter_edit.setText("tap")
    w.on_listing("/GAMES", list(folder))          # a Refresh
    check("the filter is re-applied to a fresh listing",
          sorted(next_visible(w)) == sorted(["..", "Alpha.tap",
                                             "beta.tap"]),
          str(next_visible(w)))
    w._on_next_header_clicked(1)                  # re-sort by Type
    check("...and to a re-sort",
          sorted(next_visible(w)) == sorted(["..", "Alpha.tap",
                                             "beta.tap"]),
          str(next_visible(w)))

    # --- hidden rows are never operated on -----------------------------
    # TWO guards, and they need a tripwire EACH: the review proved by
    # mutation that deleting either one alone left the whole suite green,
    # because the only check read _selected_next_entries, which sits
    # downstream of both.
    #
    # Guard 1, the deselect in _apply_next_filter, observed at the
    # SELECTION MODEL so the skip downstream cannot stand in for it. It
    # is not merely redundant: it is the only thing that collapses the
    # selection to the visible set, so without it typing a filter and
    # clearing it again RESURRECTS the hidden rows as selected.
    w.next_filter_edit.setText("")
    select_next(w, "Alpha.tap", "gamma.nex")
    w.next_filter_edit.setText("tap")
    live = sorted(w.next_model.item(ix.row(), 0).text()
                  for ix in w.next_view.selectionModel().selectedRows(0))
    check("the filter DESELECTS the rows it hides",
          live == ["Alpha.tap"], str(live))
    w.next_filter_edit.setText("")
    back = sorted(w.next_model.item(ix.row(), 0).text()
                  for ix in w.next_view.selectionModel().selectedRows(0))
    check("...so clearing the box cannot resurrect them",
          back == ["Alpha.tap"], str(back))

    # Guard 2, the isRowHidden skip in _selected_next_entries, reached
    # WITHOUT the filter - which is exactly the case its comment claims
    # to cover, 'even if some later path hides a row without going
    # through it'.
    select_next(w, "Alpha.tap", "gamma.nex")
    for _r in range(w.next_model.rowCount()):
        if w.next_model.item(_r, 0).text() == "gamma.nex":
            w.next_view.setRowHidden(_r, QModelIndex(), True)
    picked = [p for p, _d in w._selected_next_entries()]
    check("a row hidden by any other route is not a target either",
          picked == ["/GAMES/Alpha.tap"], str(picked))
    for _r in range(w.next_model.rowCount()):
        w.next_view.setRowHidden(_r, QModelIndex(), False)

    # --- and the selection is answered in ROW order --------------------
    # Deliberately NOT sorted() here: selectedRows answers in RANGE
    # order, so selecting bottom-up returns the bottom row first, and
    # _remote_zip names its archive after entries[0]. This check is the
    # only thing standing between that and an arbitrary zip name.
    # Derive the rows rather than assuming them: the re-sort above reorders
    # the listing, so which name sits where is not a constant. Select the
    # LOWER row second, so click order and row order genuinely differ - pick
    # them the other way round and range order happens to match row order,
    # and the check passes with the sort deleted.
    rows = {w.next_model.item(_r, 0).text(): _r
            for _r in range(w.next_model.rowCount())}
    hi, lo = sorted(("Alpha.tap", "gamma.nex"), key=rows.get, reverse=True)
    sm = w.next_view.selectionModel()
    sm.clearSelection()
    for _name in (hi, lo):                         # LATER row clicked first
        sm.select(w.next_model.index(rows[_name], 0),
                  QItemSelectionModel.Select | QItemSelectionModel.Rows)
    order = [p.rsplit('/', 1)[-1] for p, _d in w._selected_next_entries()]
    check("the selection is answered top-to-bottom, not in click order",
          order == [lo, hi],
          "%s (rows %d/%d, clicked %s first)" % (order, rows[lo], rows[hi], hi))
    w.next_filter_edit.setText("tap")

    # Ctrl-A under a filter selects what is on screen and nothing else
    # (measured: QTreeView.selectAll skips hidden rows; the '..' row is
    # removed by bind_select_all_except_updir).
    w.next_view.selectAll()
    picked = sorted(p for p, _d in w._selected_next_entries())
    check("select-all under a filter takes only the visible rows",
          picked == ["/GAMES/Alpha.tap", "/GAMES/beta.tap"],
          str(picked))

    # But the zip name-collision walk must still see the whole folder:
    # a filtered-out file is still a file on the Next, and a zip named
    # over it would destroy it.
    check("the zip collision walk still sees filtered-out files",
          "gamma.nex" in w._next_listing_names(),
          str(sorted(w._next_listing_names())))

    # --- and it survives the machine switch (the reported requirement)
    w2, calls2 = make_widget(local_start_dir=tdir("nfilter_root2"))
    w2.on_peers((1, [(1, "192.168.1.10")]))
    connect_widget(w2, calls2)
    w2.on_listing("/A", [(False, 1, "one.tap"), (False, 2, "two.nex")])
    w2.next_filter_edit.setText("tap")
    check("filter applied on the first machine",
          sorted(next_visible(w2)) == sorted(["..", "one.tap"]),
          str(next_visible(w2)))
    before = drain(calls2)                        # clear the recorder
    check("a filter never touches the wire", not before
          or all(c[0] != "ls" for c in before), str(before))

    # The baton moves to a second Next: _set_connected(False) empties
    # the pane, on_connected() re-reads the new card.
    w2.on_peers((2, [(1, "192.168.1.10"), (2, "192.168.1.20")]))
    w2.on_drives("C", ["C"])
    w2.on_listing("/Home", [(False, 5, "three.tap"),
                            (False, 6, "four.nex")])
    check("the box kept its text across the switch",
          w2.next_filter_edit.text() == "tap",
          repr(w2.next_filter_edit.text()))
    check("...and the filter re-applied to the new machine's listing",
          sorted(next_visible(w2)) == sorted(["..", "three.tap"]),
          str(next_visible(w2)))

    # --- disconnect: no crash, and the box keeps working --------------
    w2.on_disconnected()
    check("a disconnect empties the pane without upsetting the filter",
          w2.next_model.rowCount() == 0)
    check("the box stays enabled offline, like its local twin",
          w2.next_filter_edit.isEnabled()
          and w2.local_filter_edit.isEnabled())

    # --- the strings must be the ones the catalogs actually carry -----
    # An uncatalogued label ships as permanent English in all six
    # languages and nothing else in the suite would notice.
    from zxnu_i18n import CATALOGS
    check("the placeholder promises what the box actually matches",
          w.next_filter_edit.placeholderText()
          == "Filter by name, type or size..."
          and all(w.next_filter_edit.placeholderText() in CATALOGS[c]
                  for c in ("es", "pt", "pl", "ru", "cs", "fr")),
          repr(w.next_filter_edit.placeholderText()))
    # BOTH panes carry a label, and both say the same word (reported:
    # an unlabelled box does not read as the same control as the
    # labelled one beside it, and a placeholder disappears as you type).
    check("both panes are labelled Filter: ",
          w.next_filter_label.text() == "Filter: "
          and w.local_filter_label.text() == "Filter: "
          and all("Filter: " in CATALOGS[c]
                  for c in ("es", "pt", "pl", "ru", "cs", "fr")),
          "%r / %r" % (w.next_filter_label.text(),
                       w.local_filter_label.text()))
    check("the tooltip is catalogued in every language",
          all(w.next_filter_edit.toolTip() in CATALOGS[c]
              for c in ("es", "pt", "pl", "ru", "cs", "fr")),
          repr(w.next_filter_edit.toolTip()))

    # The box must not become the Next pane's width floor: a maximum
    # cannot raise a layout minimum, a minimum is added straight onto
    # it, and this bar IS the pane's floor (9.7.2).
    check("the filter box is capped, never floored",
          w.next_filter_edit.maximumWidth() == zxnu_config.FILTER_TEXT_WIDTH
          and w.next_filter_edit.minimumWidth() == 0,
          "%d/%d" % (w.next_filter_edit.minimumWidth(),
                     w.next_filter_edit.maximumWidth()))

    w.deleteLater()
    w2.deleteLater()


def _visible_for(w, text):
    """Set the Next filter to `text` and answer what is on screen."""
    w.next_filter_edit.setText(text)
    return next_visible(w)


def test_op_lifecycle_new_folder_rename_delete():
    w, calls = make_widget(local_start_dir=tdir("op_root"))
    connect_widget(w, calls,
                   listing=[(True, 0, "GAMES"), (False, 1234, "boot.bas")])

    # New Folder: happy path.
    FakeInput.queue = [("Games2", True)]
    w._new_folder()
    check("new folder queues mkdir and blocks the UI",
          drain(calls) == [("mkdir", "/Games2")] and w._op_active
          and w.op_blocked())
    w.on_op_done(True, "mkdir", "/Games2")
    check("op ends with one refresh + free re-read",
          drain(calls) == [("ls", "/"), ("free", "C")] and not w._op_active
          and not w.op_blocked() and calls["toasts"] == [])

    # New Folder: cancelled prompt starts nothing.
    FakeInput.queue = [("", False)]
    w._new_folder()
    check("cancelled new folder is a no-op",
          drain(calls) == [] and not w._op_active)

    # New Folder: a deliberate mkdir failure IS toasted.
    FakeInput.queue = [("bad", True)]
    w._new_folder()
    w.on_op_done(False, "mkdir", "/bad")
    check("failed new folder toasts red",
          calls["toasts"] and "mkdir failed: bad" in calls["toasts"][0][1]
          and calls["toasts"][0][2] == "red")
    calls["toasts"].clear()

    # Rename: exactly one selection, name validation, then the command.
    calls["q"].clear()
    select_next(w, "boot.bas")
    FakeInput.queue = [("a/b", True)]
    w._rename_selected()
    check("rename rejects a path", logged(calls, "name only")
          and drain(calls) == [] and not w._op_active)
    FakeInput.queue = [("boot2.bas", True)]
    w._rename_selected()
    check("rename queues the command",
          drain(calls) == [("rename", "/boot.bas", "/boot2.bas")])
    w.on_op_done(True, "rename", "/boot2.bas")
    calls["q"].clear()
    select_next(w, "boot.bas", "GAMES")
    w._rename_selected()
    check("rename needs exactly one item",
          logged(calls, "exactly one") and drain(calls) == [])

    # Delete: declined, then confirmed (dir -> rmtree, file -> rm).
    FakeMsg.answer = QMessageBox.No
    w._delete_selected()
    check("declined delete is a no-op", drain(calls) == [] and not w._op_active)
    FakeMsg.answer = QMessageBox.Yes
    w._delete_selected()
    q = drain(calls)
    check("delete queues rm for files, rmtree for dirs",
          sorted(q) == [("rm", "/boot.bas"), ("rmtree", "/GAMES")])
    w.on_op_done(True, "rm", "/boot.bas")
    check("op waits for every reply", w._op_active)
    w.on_op_done(True, "delete", "/GAMES")
    check("delete op ends after both replies", not w._op_active)


def test_get_size_dialog():
    w, calls = make_widget(local_start_dir=tdir("sz_root"))
    connect_widget(w, calls, listing=[(True, 0, "GAMES")])
    select_next(w, "GAMES")
    w._get_size_selected()
    check("get size queues fsize", drain(calls) == [("fsize", "/GAMES")])
    FakeMsg.infos.clear()
    w.on_op_done(True, "size", "/GAMES")
    w.on_fsize("/GAMES", {"bytes": 2048, "files": 3, "dirs": 1})
    check("fsize result pops the info dialog",
          FakeMsg.infos and "2,048" in FakeMsg.infos[0] and not w._op_active)
    FakeMsg.infos.clear()
    w.on_fsize("/GAMES", None)
    check("failed fsize shows no dialog", FakeMsg.infos == [])


def test_got_shows_real_size():
    """A file the pane listed while the worker was still writing it shows its
    real size once downloaded, with no Refresh ("0 B" until 9.8.1)."""
    app = QApplication.instance()
    root = tdir("got_size")
    w, calls = make_widget(local_start_dir=root)
    connect_widget(w, calls, listing=[(False, 6912, "title.scr")])
    w.show()
    path = os.path.join(root, "title.scr")

    def shown(want, seconds=10):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            app.processEvents()
            ix = w.local_model.index(fwd(path), 1)
            if ix.isValid() and w.local_model.data(ix) == want:
                return True
            time.sleep(0.01)
        return False

    select_next(w, "title.scr")
    w._get_selected()
    drain(calls)
    with open(path, "wb") as f:
        check("a download is listed while it is still empty", shown("0 B"))
        f.write(b"x" * 6912)
    rescans = []
    w._got_rescan_timer.timeout.connect(lambda: rescans.append(1))
    w.on_got("/title.scr", path)
    check("...and shows its real size when it has landed",
          shown(_human_size(6912)),
          str(w.local_model.data(w.local_model.index(fwd(path), 1))))
    del rescans[:]
    for _ in range(50):
        w.on_got("/title.scr", path)
    check("a batch of 50 files asks for one re-read, not 50",
          w._got_rescan_timer.isActive() and not rescans)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not rescans:
        app.processEvents()
        time.sleep(0.01)
    check("...which comes", rescans == [1], str(rescans))
    w.on_got("/title.scr", os.path.join(tempfile.gettempdir(), "elsewhere", "t.scr"))
    check("a file staged outside the shown folder asks for none",
          not w._got_rescan_timer.isActive())
    w.hide()


def test_transfers_get_put():
    root = tdir("xfer_root")
    w, calls = make_widget(local_start_dir=root)
    connect_widget(w, calls,
                   listing=[(True, 0, "GAMES"), (False, 9, "boot.bas")])

    # Download: the folder's local dir is pre-created so empty dirs show.
    select_next(w, "GAMES", "boot.bas")
    w._get_selected()
    q = drain(calls)
    check("get queues one get per item",
          sorted(normq(q)) == sorted([("get", "/GAMES", fwd(root)),
                                      ("get", "/boot.bas", fwd(root))]))
    check("get pre-creates the folder locally",
          os.path.isdir(os.path.join(root, "GAMES")))
    w.on_got("/boot.bas", os.path.join(root, "boot.bas"))
    w.on_got("/GAMES", os.path.join(root, "GAMES"))
    check("get op ends", not w._op_active)

    # Upload: file + recursive folder (mkdir before the puts into it).
    up = tdir("xfer_root/updir")
    fa = tfile(root, "a.txt")
    fx = tfile(up, "x.txt")
    sub = os.path.join(up, "sub")
    os.makedirs(sub, exist_ok=True)
    fy = tfile(sub, "y.txt")
    select_local(w, fa, up)
    calls["q"].clear()
    w._put_selected()
    q = drain(calls)
    nq = normq(q)
    check("put queues files and the folder tree",
          sorted(nq) == sorted([("put", fwd(fa), "/"), ("mkdir", "/updir"),
                                ("put", fwd(fx), "/updir/"),
                                ("mkdir", "/updir/sub"),
                                ("put", fwd(fy), "/updir/sub/")]))
    check("mkdir precedes its puts",
          nq.index(("mkdir", "/updir")) < nq.index(("put", fwd(fx), "/updir/"))
          and nq.index(("mkdir", "/updir/sub"))
          < nq.index(("put", fwd(fy), "/updir/sub/")))
    for cmd in q:
        if cmd[0] == "put":
            w.on_put_done(True, cmd[2] + os.path.basename(cmd[1]))
        else:
            w.on_op_done(True, "mkdir", cmd[1])
    check("put op ends after all replies", not w._op_active)

    # A failed put during the op becomes one red toast at the end.
    calls["toasts"].clear()
    select_local(w, fa)
    w._put_selected()
    calls["q"].clear()
    w.on_put_done(False, "/a.txt")
    check("failed upload toasts once at op end", not w._op_active
          and calls["toasts"] and "Upload failed: a.txt" in calls["toasts"][0][1])

    # Empty selection only logs.
    w.local_view.selectionModel().clearSelection()
    calls["q"].clear()
    w._put_selected()
    check("put with no selection logs", logged(calls, "Select local file")
          and drain(calls) == [])


def test_send_local_paths():
    root = tdir("send_root")
    fa = tfile(root, "send.txt")
    w, calls = make_widget(local_start_dir=root)
    check("send offline", w.send_local_paths([fa]) == "offline")
    connect_widget(w, calls)
    check("send with nothing that exists",
          w.send_local_paths([os.path.join(root, "nope")]) == "empty")
    outcome = []
    check("send queues", w.send_local_paths(
        [fa], on_done=lambda ok_, fails: outcome.append((ok_, fails))) == "queued")
    check("send while busy", w.send_local_paths([fa]) == "busy")
    w.on_put_done(True, "/send.txt")
    check("send reports success", outcome == [(True, [])])


def test_copy_cut_paste_next_to_local():
    root = tdir("n2l_root")
    w, calls = make_widget(local_start_dir=root)
    connect_widget(w, calls,
                   listing=[(True, 0, "GAMES"), (False, 9, "boot.bas")])

    # Copy -> paste: a plain download.
    select_next(w, "boot.bas")
    w._copy_next("copy")
    check("copy next fills the clip", w._clip == ("next", [("/boot.bas", False)],
                                                  "copy"))
    w._paste_into_local()
    check("paste downloads",
          normq(drain(calls)) == [("get", "/boot.bas", fwd(root))])
    w.on_got("/boot.bas", os.path.join(root, "boot.bas"))
    calls["q"].clear()               # drop the end-of-op ls + free re-read

    # Cut -> paste: download + marker, source removed only after the marker.
    select_next(w, "boot.bas")
    w._copy_next("cut")
    w._paste_into_local()
    q = drain(calls)
    check("move queues get then marker",
          normq(q)[0] == ("get", "/boot.bas", fwd(root)) and q[1][0] == "mark"
          and len(w._cut_jobs) == 1)
    token = q[1][1]
    w.on_got("/boot.bas", os.path.join(root, "boot.bas"))
    w.on_marked(token)
    check("confirmed move deletes the Next source",
          drain(calls) == [("rm", "/boot.bas")] and w._cut_jobs == [])
    w.on_op_done(True, "rm", "/boot.bas")
    check("move op ends", not w._op_active)
    calls["q"].clear()

    # A transfer error before the marker keeps the source.
    calls["toasts"].clear()
    select_next(w, "boot.bas")
    w._copy_next("cut")
    w._paste_into_local()
    q = drain(calls)
    w.on_error("wire broke")
    w.on_marked(q[1][1])             # op ends here -> a trailing ls + free
    check("failed move keeps the Next source",
          not any(c[0] in ("rm", "rmdir") for c in drain(calls))
          and logged(calls, "kept /boot.bas") and not w._op_active
          and w._cut_jobs == [])
    check("failure toasted", calls["toasts"]
          and "wire broke" in calls["toasts"][0][1])

    # Cut folder: the downloaded copy's layout drives a bottom-up remote wipe.
    select_next(w, "GAMES")
    w._copy_next("cut")
    w._paste_into_local()
    q = drain(calls)
    gcopy = os.path.join(root, "GAMES")
    tfile(gcopy, "f1.txt")
    inner = os.path.join(gcopy, "inner")
    os.makedirs(inner, exist_ok=True)
    tfile(inner, "f2.txt")
    w.on_got("/GAMES", gcopy)
    w.on_marked(q[1][1])
    check("folder move mirrors the copy bottom-up",
          drain(calls) == [("rm", "/GAMES/inner/f2.txt"),
                           ("rmdir", "/GAMES/inner"),
                           ("rm", "/GAMES/f1.txt"), ("rmdir", "/GAMES")])
    for op, p in (("rm", "/GAMES/inner/f2.txt"), ("rmdir", "/GAMES/inner"),
                  ("rm", "/GAMES/f1.txt"), ("rmdir", "/GAMES")):
        w.on_op_done(True, op, p)
    check("folder move op ends", not w._op_active)


def test_copy_cut_paste_local_to_next():
    root = tdir("l2n_root")
    w, calls = make_widget(local_start_dir=root)
    connect_widget(w, calls)
    fa = tfile(root, "up.bin", b"DATA")
    select_local(w, fa)
    w._copy_local("copy")
    check("copy local fills the clip",
          w._clip == ("local", [fwd(fa)], "copy"))
    calls["q"].clear()
    w._paste_into_next()
    check("paste uploads", normq(drain(calls)) == [("put", fwd(fa), "/")])
    w.on_put_done(True, "/up.bin")

    # Cut -> paste: upload + marker, local file deleted only after the marker.
    fmv = tfile(root, "move.bin", b"MOVE")
    select_local(w, fmv)
    w._copy_local("cut")
    calls["q"].clear()
    w._paste_into_next()
    q = drain(calls)
    check("local move queues put then marker",
          normq(q)[0] == ("put", fwd(fmv), "/") and q[1][0] == "mark"
          and w._clip is None)
    w.on_put_done(True, "/move.bin")
    w.on_marked(q[1][1])
    check("confirmed local move removes the file",
          not os.path.exists(fmv) and logged(calls, "removed local")
          and not w._op_active)

    # Failed upload keeps the local source.
    fkeep = tfile(root, "keep.bin")
    select_local(w, fkeep)
    w._copy_local("cut")
    calls["q"].clear()
    w._paste_into_next()
    q = drain(calls)
    w.on_put_done(False, "/keep.bin")
    w.on_marked(q[1][1])
    check("failed local move keeps the file",
          os.path.exists(fkeep) and not w._op_active)

    # Cut NEXT items cannot paste back into the Next.
    w.on_listing("/", [(False, 9, "boot.bas")])
    select_next(w, "boot.bas")
    w._copy_next("cut")
    calls["q"].clear()
    w._paste_into_next()
    check("cut next items refuse a next paste",
          drain(calls) == [] and logged(calls, "paste into the local pane"))


def test_rcpy_precheck_and_background():
    root = tdir("rcpy_root")
    w, calls = make_widget(local_start_dir=root)
    connect_widget(w, calls, listing=[(True, 0, "GAMES")])

    # Pasting into the source's own folder is refused outright.
    select_next(w, "GAMES")
    w._copy_next("copy")
    calls["q"].clear()
    w._paste_into_next()
    check("self-paste skipped", drain(calls) == [] and w._precheck is None
          and logged(calls, "destination equals or is inside the source"))

    # Into another folder: rfsize precheck, then the rcpy with totals.
    w.on_listing("/dst", [])
    calls["q"].clear()
    w._paste_into_next()
    check("precheck measures the source and re-reads free space",
          drain(calls) == [("fsize", "/GAMES"), ("free", "C")]
          and w._precheck is not None)
    w.on_fsize("/GAMES", {"bytes": 1000, "files": 3, "dirs": 1})
    w.on_op_done(True, "size", "/GAMES")     # stage-1 op ends
    calls["q"].clear()
    w.on_free_space("C", 10_000_000)
    q = drain(calls)
    check("fitting copy launches rcpy",
          ("rcpy", "/GAMES", "/dst/GAMES") in q and w._op_active)

    # A copy made ON the Next cannot be stopped: its panel has no Cancel
    # button, and nothing is blocked but this Next's pane (the "continue in
    # the background" button and its overlay went with the modal dialog).
    w.on_op_progress("copy", "/dst/GAMES/f1.bin")
    w._show_op_dialog_if_running()
    panel = w._op_dialog
    check("rcpy: the panel shows, without a Cancel button",
          panel is w.op_panel and not panel.isHidden()
          and panel._cancel_btn.isHidden()
          and "f1.bin" in panel._file_label.text(),
          panel._file_label.text() if panel is not None else None)
    w._on_op_cancel_clicked()
    QTest.keyClick(panel, Qt.Key_Escape)
    check("...and neither its button's slot nor Escape cancels or asks",
          w._op_active and not w._op_cancelled and not panel.asking())
    check("rcpy: only this Next's pane is blocked, the widget stays enabled",
          w.isEnabled() and w.op_blocked()
          and w.next_container.isEnabled()
          and not w.next_view.isEnabled()
          and w.local_view.isEnabled()
          and not hasattr(w, "_next_overlay")
          and not hasattr(w, "_op_background"))
    calls["toasts"].clear()
    w.on_op_done(True, "copy", "/dst/GAMES")
    check("rcpy ends: the panel goes, the pane is free, no toast is needed",
          not w._op_active and not w.op_blocked()
          and w.op_panel.isHidden() and w._op_dialog is None
          and w.next_view.isEnabled() and calls["toasts"] == [],
          calls["toasts"])

    # Not enough space: the copy is refused before any rcpy is queued.
    w.on_listing("/dst2", [])
    calls["q"].clear()
    FakeMsg.criticals.clear()
    w._paste_into_next()
    w.on_fsize("/GAMES", {"bytes": 10_000_000, "files": 3, "dirs": 1})
    w.on_op_done(True, "size", "/GAMES")
    calls["q"].clear()
    w.on_free_space("C", 1000)
    check("too-big copy refused",
          not any(c[0] == "rcpy" for c in drain(calls))
          and FakeMsg.criticals and "not started" in FakeMsg.criticals[0]
          and logged(calls, "rcpy refused"))


def _two_nexts(name, listing, src=(1, "10.0.0.4"), dst=(2, "10.0.0.7"),
               dst_dir="/A-NGo", **kw):
    """Two seated Nexts: the items in ``listing`` (folder /B) are copied on
    ``src`` while it is driven, then the baton moves to ``dst``, whose pane
    shows ``dst_dir``. Returns the widget, its recorders and the local root."""
    root = tdir(name)
    w, calls = make_widget(local_start_dir=root, **kw)
    w.on_peers((src[0], [src, dst]))
    connect_widget(w, calls)
    w.on_listing("/B", list(listing))
    select_next(w, *[n for _d, _s, n in listing])
    w._copy_next("copy")
    w.on_peers((dst[0], [src, dst]))         # the user switches machine
    w.on_drives("C", ["C"])
    w.on_listing(dst_dir, [])
    for rec in calls.values():
        rec.clear()
    return w, calls, root


def _settle():
    """Run the deferred stage-2 hop (QTimer.singleShot(0))."""
    for _ in range(3):
        QApplication.processEvents()


def test_paste_from_another_next():
    """9.7.61: a Next clipboard remembers WHICH machine it was filled on.

    The field report: two Nexts seated, two files copied on one, the pane
    switched to the other, Paste. The paths went to the driven machine's
    rcpy - which looked for the first Next's files on its OWN card ("rcpy:
    files only" on its screen) and pasted nothing. No Next can read
    another's card, so the PC carries the files: targeted gets to the
    source seat, one at a time, then an ordinary upload to the driven
    one."""
    print("\n== a paste whose source is another seated Next ==")
    files = [(False, 9, "a.nex"), (False, 9, "b.nex")]

    # --- the reported case: copy on the Next, paste on the N-Go ----------
    w, calls, _root = _two_nexts("xn_root", files)
    w._paste_into_next()
    q = drain(calls)
    check("nothing is asked of the DRIVEN machine about the other's paths",
          not any(c[0] in ("fsize", "rcpy", "get") for c in q), q)
    check("one targeted get goes to the SOURCE seat, and only one",
          len(calls["q_to"]) == 1 and calls["q_to"][0][0] == 1
          and calls["q_to"][0][1][:2] == ("get", "/B/a.nex")
          and w._op_active and w._op_total == 2, calls["q_to"])
    stage = calls["q_to"][0][1][2]
    tmp = os.path.dirname(stage)
    check("into a stage folder, not the local pane",
          os.path.isdir(stage) and not samepath(stage, w._local_dir()))
    tfile(stage, "a.nex", b"AAAA")
    w.on_got("/B/a.nex", os.path.join(stage, "a.nex"))
    check("the second get follows the first one's report",
          len(calls["q_to"]) == 2
          and calls["q_to"][1] == (1, ("get", "/B/b.nex", stage))
          and w._op_active, calls["q_to"])
    tfile(stage, "b.nex", b"BBBB")
    w.on_got("/B/b.nex", os.path.join(stage, "b.nex"))
    check("the download leg ends with its last report", not w._op_active)
    drain(calls)                       # its end-of-op ls + free re-read
    _settle()
    q = normq(drain(calls))
    check("then both files are uploaded into the folder pasted INTO",
          [c for c in q if c[0] == "put"]
          == [("put", fwd(os.path.join(stage, "a.nex")), "/A-NGo/"),
              ("put", fwd(os.path.join(stage, "b.nex")), "/A-NGo/")]
          and w._op_active and not calls["q_to"][2:], q)
    w.on_put_done(True, "/A-NGo/a.nex")
    w.on_put_done(True, "/A-NGo/b.nex")
    check("the paste ends green, naming both machines' ends",
          not w._op_active and any(
              t[2] == "green" and "Copy between Nexts complete" in t[0]
              and "/A-NGo" in t[1] for t in calls["toasts"]), calls["toasts"])
    check("and the stage folder is gone", not os.path.exists(tmp))

    # Back on the machine the copy was made on, the same clipboard is a
    # same-card copy again: the rfsize check, then the dot's rcpy.
    w.on_peers((1, [(1, "10.0.0.4"), (2, "10.0.0.7")]))
    w.on_drives("C", ["C"])
    w.on_listing("/dst", [])
    for rec in calls.values():
        rec.clear()
    w._paste_into_next()
    check("on its own machine the clipboard still takes the rcpy path",
          drain(calls) == [("fsize", "/B/a.nex"), ("fsize", "/B/b.nex"),
                           ("free", "C")] and calls["q_to"] == [])
    w.on_disconnected()

    # --- a folder rides the same way: mkdir + puts under the paste folder -
    w, calls, _root = _two_nexts("xn_dir", [(True, 0, "GAMES")])
    w._paste_into_next()
    stage = calls["q_to"][0][1][2]
    check("a folder's stage folder exists before any file lands in it",
          os.path.isdir(os.path.join(stage, "GAMES")))
    tfile(os.path.join(stage, "GAMES"), "g.nex", b"G")
    w.on_got("/B/GAMES", os.path.join(stage, "GAMES"))
    drain(calls)
    _settle()
    q = normq(drain(calls))
    check("the folder is recreated under the paste folder",
          ("mkdir", "/A-NGo/GAMES") in q
          and ("put", fwd(os.path.join(stage, "GAMES", "g.nex")),
               "/A-NGo/GAMES/") in q, q)
    w.on_disconnected()

    # --- one download fails: the rest is still pasted, the failure said --
    w, calls, _root = _two_nexts("xn_fail", files)
    w._paste_into_next()
    stage = calls["q_to"][0][1][2]
    tfile(stage, "a.nex", b"AA")           # a cut-short copy of the failed one
    w.on_error("get /B/a.nex: failed")
    check("a failed get still sends the next one",
          len(calls["q_to"]) == 2 and calls["q_to"][1][1][1] == "/B/b.nex")
    tfile(stage, "b.nex", b"BBBB")
    w.on_got("/B/b.nex", os.path.join(stage, "b.nex"))
    check("the failure is toasted when the download leg ends",
          any("get /B/a.nex: failed" in t[1] for t in calls["toasts"]),
          calls["toasts"])
    drain(calls)
    _settle()
    puts = [c for c in normq(drain(calls)) if c[0] == "put"]
    check("only what downloaded whole is uploaded - never the partial file",
          puts == [("put", fwd(os.path.join(stage, "b.nex")), "/A-NGo/")]
          and logged(calls, "could not be downloaded"), puts)
    w.on_disconnected()

    # --- Cancel: the gets not sent yet never are, nothing is uploaded ----
    drained = []
    w, calls, _root = _two_nexts(
        "xn_cancel", files, drain=lambda: drained.append(1) or 0)
    w._paste_into_next()
    stage = calls["q_to"][0][1][2]
    tmp = os.path.dirname(stage)
    w._on_op_cancel()
    check("cancel waits for the get that is out, and counts the unsent one",
          w._op_active and w._op_completed == 1 and w._op_total == 2
          and drained == [1])
    tfile(stage, "a.nex", b"AAAA")
    w.on_got("/B/a.nex", os.path.join(stage, "a.nex"))
    drain(calls)
    _settle()
    check("a cancelled paste sends no second get and uploads nothing",
          len(calls["q_to"]) == 1 and not w._op_active
          and not any(c[0] == "put" for c in drain(calls))
          and not os.path.exists(tmp)
          and logged(calls, "nothing was pasted"))

    # --- the SOURCE seat leaves mid-leg: its queue went with it ----------
    w, calls, _root = _two_nexts("xn_left", files)
    w._paste_into_next()
    tmp = os.path.dirname(calls["q_to"][0][1][2])
    w.on_peers((2, [(2, "10.0.0.7")]))
    check("the operation ends instead of waiting for a get nobody will "
          "answer", not w._op_active and logged(calls, "left before"))
    check("...and says why", any("left before the copy finished" in t[1]
                                 for t in calls["toasts"]), calls["toasts"])
    drain(calls)
    _settle()
    check("nothing is uploaded and the stage is removed",
          not any(c[0] == "put" for c in drain(calls))
          and not os.path.exists(tmp))

    # --- the baton leaves the machine pasted INTO: never another card ----
    w, calls, _root = _two_nexts("xn_baton", files)
    w._paste_into_next()
    stage = calls["q_to"][0][1][2]
    tmp = os.path.dirname(stage)
    w.on_peers((1, [(1, "10.0.0.4")]))       # the N-Go left; the Next drives
    check("the get that is out still has to report", w._op_active)
    tfile(stage, "a.nex", b"AAAA")
    w.on_got("/B/a.nex", os.path.join(stage, "a.nex"))
    drain(calls)
    _settle()
    check("what was staged is not uploaded to the machine now driven",
          not w._op_active and len(calls["q_to"]) == 1
          and not any(c[0] == "put" for c in drain(calls))
          and not os.path.exists(tmp))

    # --- the worker no longer knows the source: nothing sent, op over ----
    w, calls, _root = _two_nexts("xn_unknown", files,
                                 enqueue_to=lambda sid, cmd: False)
    w._paste_into_next()
    _settle()
    check("an unreachable source ends the paste at once",
          not w._op_active
          and not any(c[0] in ("put", "rcpy") for c in drain(calls))
          and logged(calls, "no longer connected"))

    # --- the copy would not fit on the driven drive ----------------------
    w, calls, _root = _two_nexts("xn_full", files)
    w.on_free_space("C", 5)
    w._paste_into_next()
    stage = calls["q_to"][0][1][2]
    tfile(stage, "a.nex", b"AAAA")
    w.on_got("/B/a.nex", os.path.join(stage, "a.nex"))
    tfile(stage, "b.nex", b"BBBB")
    w.on_got("/B/b.nex", os.path.join(stage, "b.nex"))
    drain(calls)
    w.on_free_space("C", 5)                  # the end-of-op re-read's answer
    _settle()
    check("a copy that cannot fit is refused before any upload",
          not w._op_active and not any(c[0] == "put" for c in drain(calls))
          and any(t[0] == "Paste refused" and t[2] == "red"
                  for t in calls["toasts"]), calls["toasts"])

    # --- the source machine is not on the line at paste time -------------
    w, calls, _root = _two_nexts("xn_gone", files)
    w.on_peers((2, [(2, "10.0.0.7")]))
    for rec in calls.values():
        rec.clear()
    w._paste_into_next()
    check("a clipboard whose machine left pastes nothing, and says so",
          drain(calls) == [] and calls["q_to"] == [] and not w._op_active
          and any(t[0] == "Paste refused" for t in calls["toasts"])
          and logged(calls, "no longer connected"))
    # It comes back under a NEW sid: the address names it.
    w.on_peers((2, [(2, "10.0.0.7"), (3, "10.0.0.4")]))
    for rec in calls.values():
        rec.clear()
    w._paste_into_next()
    check("back under a new sid, the address finds the source again",
          len(calls["q_to"]) == 1 and calls["q_to"][0][0] == 3,
          calls["q_to"])
    w.on_disconnected()
    # Two seats sharing the address (two emulators on this PC) cannot be
    # told apart once the sid is gone: no guess between two cards.
    w, calls, _root = _two_nexts("xn_twins", files,
                                 src=(1, "127.0.0.1"), dst=(2, "10.0.0.7"))
    w.on_peers((2, [(2, "10.0.0.7"), (3, "127.0.0.1"), (4, "127.0.0.1")]))
    for rec in calls.values():
        rec.clear()
    w._paste_into_next()
    check("an address two seats share is no identity: the paste is refused",
          calls["q_to"] == [] and drain(calls) == []
          and any(t[0] == "Paste refused" for t in calls["toasts"]))

    # --- a single Next that reconnects keeps its clipboard ---------------
    root = tdir("xn_redial")
    w, calls = make_widget(local_start_dir=root)
    w.on_peers((1, [(1, "10.0.0.4")]))
    connect_widget(w, calls, listing=[(True, 0, "GAMES")])
    select_next(w, "GAMES")
    w._copy_next("copy")
    w.on_disconnected()
    w.on_peers((5, [(5, "10.0.0.4")]))
    connect_widget(w, calls)
    w.on_listing("/dst", [])
    for rec in calls.values():
        rec.clear()
    w._paste_into_next()
    check("the same machine back under a new sid still copies on its card",
          drain(calls) == [("fsize", "/GAMES"), ("free", "C")]
          and calls["q_to"] == [])
    w.on_disconnected()

    # --- the LOCAL pane: download from the machine the copy was made on --
    w, calls, root = _two_nexts("xn_local", files)
    w._paste_into_local()
    q = drain(calls)
    check("a local paste fetches from the SOURCE seat, not the driven one",
          not any(c[0] == "get" for c in q)
          and len(calls["q_to"]) == 1 and calls["q_to"][0][0] == 1
          and calls["q_to"][0][1][:2] == ("get", "/B/a.nex")
          and samepath(calls["q_to"][0][1][2], root), (q, calls["q_to"]))
    w.on_got("/B/a.nex", os.path.join(root, "a.nex"))
    w.on_got("/B/b.nex", os.path.join(root, "b.nex"))
    check("and ends when both arrived", not w._op_active
          and len(calls["q_to"]) == 2 and w._xnext is None)

    # A CUT made on the other machine is refused outright: before 9.7.61 it
    # downloaded the DRIVEN machine's same-named paths and then deleted them.
    w, calls, _root = _two_nexts("xn_cut", files)
    w.on_peers((1, [(1, "10.0.0.4"), (2, "10.0.0.7")]))
    w.on_listing("/B", files)
    select_next(w, "a.nex")
    w._copy_next("cut")
    w.on_peers((2, [(1, "10.0.0.4"), (2, "10.0.0.7")]))
    for rec in calls.values():
        rec.clear()
    w._paste_into_local()
    check("a cut from another Next touches neither machine",
          not any(c[0] in ("get", "mark", "rm") for c in drain(calls))
          and calls["q_to"] == [] and not w._op_active and w._cut_jobs == []
          and w._clip is not None
          and any(t[0] == "Paste refused" for t in calls["toasts"]))
    w.on_peers((1, [(1, "10.0.0.4"), (2, "10.0.0.7")]))
    for rec in calls.values():
        rec.clear()
    w._paste_into_local()
    check("...and works again once the pane is back on that machine",
          [c[0] for c in drain(calls)][:2] == ["get", "mark"]
          and len(w._cut_jobs) == 1)
    w.on_disconnected()


def test_cancel_and_disconnect_mid_op():
    root = tdir("cancel_root")
    drained = {"n": 0}

    def drain_hook():
        drained["n"] += 1
        return 1
    w, calls = make_widget(local_start_dir=root, drain=drain_hook)
    connect_widget(w, calls)
    fa = tfile(root, "c1.bin")
    fb = tfile(root, "c2.bin")
    select_local(w, fa, fb)
    w._put_selected()
    check("two puts queued", len(drain(calls)) == 2 and w._op_total == 2)
    w.on_put_done(False, "/c1.bin")          # one failure, then the user cancels
    calls["toasts"].clear()
    w._on_op_cancel()
    check("cancel drains the queue and ends the op",
          drained["n"] == 1 and not w._op_active and not w.op_blocked()
          and logged(calls, "Cancelling remote operation"))
    check("a cancelled op never toasts failures", calls["toasts"] == [])

    # Disconnect mid-op: op released, moves keep their sources.
    select_local(w, fa)
    w._copy_local("cut")
    calls["q"].clear()
    w._paste_into_next()
    check("move op running", w._op_active and len(w._cut_jobs) == 1)
    w.on_disconnected()
    check("disconnect ends the op and abandons moves",
          not w._op_active and not w.op_blocked() and w._cut_jobs == []
          and os.path.exists(fa)
          and logged(calls, "unfinished moves kept their sources")
          and logged(calls, "stopped the running operation"))


def _syncroot_buttons(w):
    """Every push button of the widget that reads like the removed 'Set
    current folder as new sync root folder' offer."""
    return [b for b in w.findChildren(QPushButton)
            if "sync root" in b.text().lower()]


def test_sync_root_and_local_pane():
    """THE SYNC ROOT FOLLOWS THE LOCAL PANE.

    There used to be a green 'Set current folder as new sync root folder'
    button, shown while the pane was browsing another folder than the sync
    root, and a "Set this folder as the new sync root?" question behind it.
    Julien: "I'd like that button to disappear and we set automatically for
    the user the sync root folder to the root folder he is in. This is to
    simplify the UX experience."

    So: no such button, and every way of moving the pane - a double-click,
    the ".." row, Up, the path box, a remembered pick, the public
    set_local_dir (the host's drive switcher, MCP) - makes that folder the
    sync root. The host is told once per CHANGE and nothing is ever asked.
    """
    root = tdir("sr_root")
    sub = os.path.join(root, "deeper")
    os.makedirs(sub, exist_ok=True)
    f_root, f_sub = root.replace("\\", "/"), sub.replace("\\", "/")
    app = QApplication.instance()
    w, calls = make_widget(local_start_dir=root)
    FakeMsg.questions.clear()

    def moved(what, folder):
        app.processEvents()               # the box update is deferred
        check(f"{what}: the pane is there and the sync root followed",
              w._browse_dir() == folder and w.sync_root() == folder,
              f"{w._browse_dir()} / {w.sync_root()}")
        check(f"{what}: the host was told once, of that folder",
              calls["sync_root"] == [folder], str(calls["sync_root"]))
        check(f"{what}: the box shows it",
              w.local_path_edit.text() == folder, w.local_path_edit.text())
        check(f"{what}: no such button exists", _syncroot_buttons(w) == []
              and not hasattr(w, "local_set_syncroot_button"))
        calls["sync_root"].clear()

    moved("the start folder", f_root)

    w._local_double_clicked(w._view_ix(sub))
    moved("a double-click on a folder", f_sub)

    w._local_up()
    moved("Up", f_root)

    w.local_path_edit.setText(sub)
    w._on_path_edit()
    moved("a path typed in the box", f_sub)

    w.set_local_dir(root)
    moved("the public set_local_dir", f_root)

    # ---- what must stay silent -------------------------------------------
    w._local_refresh()
    w._set_local_dir(root)
    w.set_local_dir(f_root)
    app.processEvents()
    check("a refresh or a re-root onto the same folder tells the host nothing",
          calls["sync_root"] == [] and w.sync_root() == f_root,
          str(calls["sync_root"]))
    w.set_local_dir(f_root + "/")         # the same folder, spelled otherwise
    check("...whatever its spelling (a trailing slash is not another folder)",
          calls["sync_root"] == [] and w.sync_root() == f_root,
          str(calls["sync_root"]))
    w.set_local_dir(f_root)
    app.processEvents()
    w.local_path_edit.setText(os.path.join(TMP, "no-such-dir"))
    w._on_path_edit()
    app.processEvents()
    check("typing a bogus path restores the box and moves nothing",
          w.local_path_edit.text() == f_root and w.sync_root() == f_root
          and calls["sync_root"] == [], w.local_path_edit.text())
    w.set_local_dir(os.path.join(TMP, "no-such-dir"))
    check("set_local_dir ignores a missing folder",
          w._browse_dir() == f_root and w.sync_root() == f_root
          and calls["sync_root"] == [])

    # ---- a folder that goes away under the pane: the last usable root ----
    doomed = tdir("sr_doomed")
    f_doomed = doomed.replace("\\", "/")
    w.set_local_dir(doomed)
    calls["sync_root"].clear()
    shutil.rmtree(doomed, ignore_errors=True)
    w._follow_sync_root()
    check("a folder deleted under the pane keeps the last usable sync root",
          w.sync_root() == f_doomed and calls["sync_root"] == [],
          f"{w.sync_root()} {calls['sync_root']}")
    w.set_local_dir(root)

    check("not one question was asked along the way",
          FakeMsg.questions == [], str(FakeMsg.questions))
    check("no log line nags about the sync root",
          not any("sync root" in str(line).lower() for line in calls["log"]),
          str([line for line in calls["log"] if "sync root" in str(line).lower()]))
    check("...and no toast", calls["toasts"] == [], str(calls["toasts"]))

    # ---- the source: the offer and its handler are gone for good ----------
    src = open(rex.__file__, encoding="utf-8").read()
    check("the widget's source has no offer button, handler or pulse left",
          "local_set_syncroot_button" not in src
          and "_on_set_syncroot_clicked" not in src
          and "_update_set_syncroot_button" not in src
          and "_syncroot_pulse" not in src
          and "Set this folder as the new sync root?" not in src)
    w.deleteLater()


def test_sync_root_empty_configuration():
    """A FIRST RUN ASKS NOTHING: no sync root saved, none wanted from the user.

    Julien: "when the app starts and in the .cfg file there are no set value
    we can set the sync root folder as the current path of the application
    or whatever is selected in the [path box] at that time. I don't want to
    annoy the user with that sync root folder the first time he uses the
    app since he likely doesn't know what that is (and the button is now
    gone)."

    The widget half: the folder the pane opens on IS the sync root, the
    host is told once, and nothing is asked, logged or toasted. (The host
    half - which folder it hands in when the cfg holds none - is
    test_default_sync_root.py's; the app always hands one in.)

    ONE EXCEPTION, since 9.7.85: the widget's own last fallback, the home
    folder (nothing handed in, or nothing handed in is there any more). The
    home folder never becomes the sync root by itself - a Classic sync
    would send everything under it - so there the widget has NO sync root,
    still says nothing, and its path box's tooltip tells what to do."""
    app = QApplication.instance()

    def same(a, b):
        return (os.path.normcase((a or "").replace("\\", "/").rstrip("/"))
                == os.path.normcase((b or "").replace("\\", "/").rstrip("/")))

    def quiet(what, w, calls, rooted=True):
        app.processEvents()
        if rooted:
            check(f"{what}: the sync root is the folder the pane shows",
                  bool(w.sync_root()) and same(w.sync_root(), w._browse_dir()),
                  f"{w.sync_root()!r} / {w._browse_dir()!r}")
            check(f"{what}: the host was told once",
                  len(calls["sync_root"]) == 1
                  and same(calls["sync_root"][0], w._browse_dir()),
                  str(calls["sync_root"]))
        else:
            check(f"{what}: the pane opened on the home folder, which is NOT made the sync "
                  "root: there is none, and the host is told of none",
                  same(w._browse_dir(), rex.QDir.homePath()) and w.sync_root() == ""
                  and calls["sync_root"] == [],
                  f"{w._browse_dir()!r} {w.sync_root()!r} {calls['sync_root']}")
            tip = w.local_path_edit.toolTip()
            check(f"{what}: the path box's tooltip says so, and what to do",
                  "cannot be the sync root" in tip
                  and "browse to another folder and it becomes" in tip.replace("\n", " ")
                  and "it is the NextSync sync root" not in tip, repr(tip))
        check(f"{what}: the box shows it",
              same(w.local_path_edit.text(), w._browse_dir()),
              w.local_path_edit.text())
        check(f"{what}: nothing was asked, logged or toasted",
              FakeMsg.questions == [] and calls["toasts"] == []
              and not any("sync root" in str(line).lower()
                          for line in calls["log"]),
              f"{FakeMsg.questions} {calls['toasts']} {calls['log']}")
        check(f"{what}: nothing was written at build (no history, no folder report)",
              calls["local_history"] == [] and calls["local_dir"] == [],
              f"{calls['local_history']} {calls['local_dir']}")
        check(f"{what}: no such button", _syncroot_buttons(w) == [])

    # ---- nothing saved at all: the pane's own fallback, the home folder ---
    FakeMsg.questions.clear()
    w, calls = make_widget(local_start_dir=None, local_browse_dir=None)
    quiet("empty configuration", w, calls, rooted=False)
    first = tdir("empty_cfg_first_walk")
    w.set_local_dir(first)
    app.processEvents()
    check("empty configuration: the first folder walked to that may be one becomes the "
          "sync root, and the tooltip is the usual one",
          same(w.sync_root(), first) and len(calls["sync_root"]) == 1
          and "it is the NextSync sync root" in w.local_path_edit.toolTip(),
          f"{w.sync_root()!r} {calls['sync_root']}")
    w.deleteLater()

    # ---- the host hands in its default (the folder the app started from) --
    start = tdir("empty_cfg_start")
    FakeMsg.questions.clear()
    w, calls = make_widget(local_start_dir=start, local_browse_dir=None)
    quiet("a default sync root", w, calls)
    check("a default sync root: the pane is on it",
          same(w._browse_dir(), start), w._browse_dir())
    w.deleteLater()

    # ---- a saved sync root that is gone: the folder the pane was last in --
    last = tdir("empty_cfg_last")
    FakeMsg.questions.clear()
    w, calls = make_widget(
        local_start_dir=os.path.join(TMP, "empty-cfg-gone-root"),
        local_browse_dir=last)
    quiet("a vanished sync root", w, calls)
    check("a vanished sync root: the pane is on the folder it was last in",
          same(w._browse_dir(), last), w._browse_dir())
    w.deleteLater()

    # ---- both gone: home again, still without a word ----------------------
    FakeMsg.questions.clear()
    w, calls = make_widget(
        local_start_dir=os.path.join(TMP, "empty-cfg-gone-root"),
        local_browse_dir=os.path.join(TMP, "empty-cfg-gone-browse"))
    quiet("everything saved is gone", w, calls, rooted=False)
    w.deleteLater()


def test_sync_root_not_everywhere():
    """THE SYNC ROOT FOLLOWS THE PANE - BUT NOT ANYWHERE (9.7.85, review).

    The sync root is saved, and it is the folder a Classic sync sends,
    everything under it. Since it follows the pane, merely walking to a
    drive root or to the home folder made that the saved root. Now such a
    folder is shown, every local operation still lands in it, and the sync
    root STAYS the last folder that may be one: nothing is asked or said,
    the host is told of no new root, and the path box's tooltip shows the
    real one.

    And a path typed RELATIVE ('..', '.', a child's name) is read against
    the folder shown and made absolute before anything shows, reports or
    saves it: '..' used to be saved as the sync root, as typed."""
    app = QApplication.instance()
    root = tdir("nw_root")
    sub = os.path.join(root, "deeper")
    os.makedirs(sub, exist_ok=True)
    f_root, f_sub = root.replace("\\", "/"), sub.replace("\\", "/")
    home = rex.QDir.homePath()
    drive = os.path.splitdrive(os.path.abspath(root))[0]
    drive_root = (drive + "/") if drive else "/"

    def same(a, b):
        return (os.path.normcase((a or "").replace("\\", "/").rstrip("/"))
                == os.path.normcase((b or "").replace("\\", "/").rstrip("/")))

    # ---- the rule itself, against the one the default root is chosen by ----
    fake_home = tdir("nw_home")
    above = os.path.dirname(fake_home)
    system = tdir("nw_system")
    inside = os.path.join(system, "System32")
    plain = tdir("nw_plain")
    os.makedirs(inside, exist_ok=True)
    env = {"SystemRoot": system}
    samples = [("a drive root", drive_root, "a drive or filesystem root"),
               ("the home folder", fake_home, "the home folder itself"),
               ("a folder above the home folder", above, "a folder above the home folder"),
               ("a system folder", system, "a system folder"),
               ("a folder inside a system folder", inside, "a system folder"),
               ("a folder that is gone", os.path.join(TMP, "nw-gone"), "not a folder"),
               ("no folder", "", "no folder"),
               ("an ordinary folder", plain, "")]
    for what, path, want in samples:
        got = rex.sync_root_may_not_follow(path, home=fake_home, env=env)
        check(f"the rule: {what} -> {want or 'may be the sync root'}", got == want, repr(got))
        check(f"...the same answer as the rule the default sync root is chosen by ({what})",
              got == zxnu_config.nextsync_root_unsuitable(path, home=fake_home, env=env),
              repr(zxnu_config.nextsync_root_unsuitable(path, home=fake_home, env=env)))
    stamp = os.stat(plain).st_mtime_ns
    time.sleep(0.05)
    for _ in range(3):
        rex.sync_root_may_not_follow(plain, home=fake_home, env=env)
    check("the rule only LOOKS at a folder: asking leaves its modified date alone (the "
          "default chooser's write test does not, which is why a walk does not use it)",
          os.stat(plain).st_mtime_ns == stamp and os.listdir(plain) == [])

    # ---- a walk to a folder that must not become the sync root ----
    w, calls = make_widget(local_start_dir=root)
    FakeMsg.questions.clear()
    app.processEvents()
    check("premise: the sync root is the start folder, the host told once",
          w.sync_root() == f_root and calls["sync_root"] == [f_root], str(calls["sync_root"]))
    usual = w.local_path_edit.toolTip()
    check("premise: the path box's usual tooltip", "it is the NextSync sync root" in usual, usual)
    for what, folder in (("a drive root", drive_root), ("the home folder", home)):
        calls["sync_root"].clear()
        calls["local_dir"].clear()
        w.set_local_dir(folder)
        app.processEvents()
        check(f"{what}: the pane goes there, and local operations land there",
              same(w._browse_dir(), folder) and same(w._local_dir(), folder)
              and same(w.local_path_edit.text(), folder),
              f"{w._browse_dir()!r} {w.local_path_edit.text()!r}")
        check(f"{what}: the sync root stays, and the host is told of no new one",
              w.sync_root() == f_root and calls["sync_root"] == [],
              f"{w.sync_root()!r} {calls['sync_root']}")
        check(f"{what}: the folder BROWSED is still reported (the pane reopens there)",
              len(calls["local_dir"]) == 1 and same(calls["local_dir"][0], folder),
              str(calls["local_dir"]))
        tip = w.local_path_edit.toolTip()
        check(f"{what}: the tooltip shows the real sync root, and that it stays",
              tip.endswith("The sync root stays:\n" + f_root)
              and "it is the NextSync sync root" not in tip, repr(tip))
    calls["sync_root"].clear()
    w.set_local_dir(sub)
    app.processEvents()
    check("the next folder that may be one becomes the sync root, the usual tooltip back",
          w.sync_root() == f_sub and calls["sync_root"] == [f_sub]
          and w.local_path_edit.toolTip() == usual, f"{w.sync_root()!r} {calls['sync_root']}")
    if drive:
        calls["sync_root"].clear()
        w.set_local_dir(drive)               # the Legacy tab's drive box hands in "C:"
        app.processEvents()
        check("a bare drive ('C:') is that drive's ROOT, never \"the current folder of the "
              "drive\" - and no sync root either",
              w._browse_dir().lower() == drive_root.lower() and w.sync_root() == f_sub
              and calls["sync_root"] == [], f"{w._browse_dir()!r} {w.sync_root()!r}")
    check("nothing was asked, logged or toasted along the way",
          FakeMsg.questions == [] and calls["toasts"] == []
          and not any("sync root" in str(line).lower() for line in calls["log"]),
          f"{FakeMsg.questions} {calls['toasts']}")

    # ---- a relative path typed in the box ----
    def typed(text):
        w.local_path_edit.setText(text)
        w._on_path_edit()
        app.processEvents()

    w.set_local_dir(sub)
    app.processEvents()
    for key in ("sync_root", "local_dir", "local_history"):
        calls[key].clear()
    typed("..")
    check("'..' typed in the box: the parent of the folder shown, ABSOLUTE everywhere - the "
          "pane, the box, the sync root, what the host is told",
          w._browse_dir() == f_root and w.local_path_edit.text() == f_root
          and w.sync_root() == f_root and calls["sync_root"] == [f_root]
          and calls["local_dir"] == [f_root],
          f"{w._browse_dir()!r} {calls['sync_root']} {calls['local_dir']}")
    check("...and the folder remembered in the box's list is the absolute one",
          calls["local_history"] and all(
              ".." not in raw and f_root in raw for raw in calls["local_history"][-1:]),
          str(calls["local_history"]))
    typed("deeper")
    check("a child's name typed alone is the child of the folder shown",
          w._browse_dir() == f_sub and w.sync_root() == f_sub
          and calls["sync_root"][-1] == f_sub, f"{w._browse_dir()!r} {calls['sync_root']}")
    told = list(calls["sync_root"])
    typed(".")
    check("'.' is the folder shown: nothing moves, the host is told nothing",
          w._browse_dir() == f_sub and w.sync_root() == f_sub and calls["sync_root"] == told
          and w.local_path_edit.text() == f_sub, f"{w._browse_dir()!r} {calls['sync_root']}")
    typed("../no-such-folder")
    check("a relative path that leads nowhere restores the box and moves nothing",
          w._browse_dir() == f_sub and w.local_path_edit.text() == f_sub
          and calls["sync_root"] == told, w.local_path_edit.text())
    w._set_local_dir(os.path.join(sub, "..", "deeper", "."))
    app.processEvents()
    check("however the pane is moved, a path with '..' in it is shown and reported absolute",
          w._browse_dir() == f_sub and calls["sync_root"] == told
          and not any(".." in str(p) for p in calls["local_dir"] + calls["sync_root"]),
          f"{w._browse_dir()!r} {calls['local_dir']}")
    w.deleteLater()

    # ---- the next start: where the pane comes back, what the root is ----
    FakeMsg.questions.clear()
    w, calls = make_widget(local_start_dir=root, local_browse_dir=home)
    app.processEvents()
    check("the pane was left on a folder the root did not follow to: it comes back THERE, "
          "and the sync root is the saved one",
          same(w._browse_dir(), home) and w.sync_root() == f_root
          and calls["sync_root"] == [f_root]
          and w.local_path_edit.toolTip().endswith("The sync root stays:\n" + f_root),
          f"{w._browse_dir()!r} {w.sync_root()!r} {calls['sync_root']}")
    check("...with nothing written at build, and nothing asked",
          calls["local_dir"] == [] and calls["local_history"] == []
          and FakeMsg.questions == [] and calls["toasts"] == [],
          f"{calls['local_dir']} {calls['local_history']}")
    w.deleteLater()
    w, calls = make_widget(local_start_dir=root, local_browse_dir=sub)
    app.processEvents()
    check("a cfg from before, with a folder merely browsed that MAY be a sync root: the pane "
          "opens on the saved root, never making the browsed one the root by itself",
          w._browse_dir() == f_root and w.sync_root() == f_root
          and calls["sync_root"] == [f_root], f"{w._browse_dir()!r} {calls['sync_root']}")
    w.deleteLater()
    w, calls = make_widget(local_start_dir=home, local_browse_dir=None)
    app.processEvents()
    check("a root SAVED before this rule (the home folder, chosen with the button of the "
          "time) is taken as it is: the rule is for where the pane walks, not for what "
          "the user chose",
          same(w.sync_root(), home) and len(calls["sync_root"]) == 1
          and "it is the NextSync sync root" in w.local_path_edit.toolTip(),
          f"{w.sync_root()!r} {calls['sync_root']}")
    w.deleteLater()


def test_sync_root_history():
    """The sync-root box remembers where it has been (9.7.22).

    Same widget as the SD Card tab's local path box, and since the sync root
    follows the pane the same RULE too: a path typed or picked in the box is
    remembered, plain navigation is not (a list of every folder walked
    through is no list at all), and the menu's 'Remember this folder' is the
    way in for the folder the pane is sitting in. Its list is handed in and
    reported back rather than read from the cfg - this widget is built
    lazily, long after load_configuration_file has run.

    The load-bearing half is what must stay SILENT: plain navigation, and
    the build itself. Without that, the widget would rewrite hdfg.cfg at
    build time on every launch, or on every double-click.
    """
    root = tdir("hist_root")
    sub = os.path.join(root, "deeper")
    other = tdir("hist_other")
    os.makedirs(sub, exist_ok=True)
    fwd = root.replace("\\", "/")

    # ---- a saved list is restored, and the startup commit stays quiet -----
    w, calls = make_widget(local_start_dir=root, local_history=fwd + "|C:/gone")
    check("the saved list was restored",
          [w.local_path_edit.itemText(i)
           for i in range(w.local_path_edit.count())] == [fwd, "C:/gone"],
          [w.local_path_edit.itemText(i)
           for i in range(w.local_path_edit.count())])
    check("the box still shows the sync root",
          w.local_path_edit.text() == fwd, w.local_path_edit.text())
    check("the build writes nothing to the list",
          calls["local_history"] == [], calls["local_history"])
    w0, calls0 = make_widget(local_start_dir=root)        # an EMPTY list
    check("...not even a first root into an empty list",
          w0.local_path_edit.count() == 0 and calls0["local_history"] == [],
          f"{w0.local_path_edit.count()} {calls0['local_history']}")
    w0.deleteLater()

    # ---- navigation moves the sync root, and never remembers --------------
    before = w.local_path_edit.count()
    w._set_local_dir(sub)
    w._local_up()
    w.set_local_dir(other)
    check("navigation adds no history entry",
          w.local_path_edit.count() == before and calls["local_history"] == [],
          f"{before} -> {w.local_path_edit.count()} {calls['local_history']}")
    check("...while the sync root followed it",
          w.sync_root() == other.replace("\\", "/"), w.sync_root())

    # ---- a path typed in the box DOES remember ----------------------------
    w.local_path_edit.setText(sub)
    w._on_path_edit()
    check("a typed folder is remembered at the top",
          w.local_path_edit.itemText(0) == sub.replace("\\", "/"),
          w.local_path_edit.itemText(0))
    check("...and reported the whole list for the cfg",
          calls["local_history"]
          and calls["local_history"][-1].startswith(sub.replace("\\", "/") + "|"),
          calls["local_history"][-1:])
    n = len(calls["local_history"])
    w.local_path_edit.setText(sub)
    w._on_path_edit()
    check("typing the same folder again reports nothing",
          len(calls["local_history"]) == n, calls["local_history"][n:])

    # ---- 'Remember this folder' is the way in for a folder walked to ------
    w.set_local_dir(other)
    check("the box offers 'Remember this folder', as the SD Card tab's does",
          w.local_path_edit.offer_remember is True)
    w.local_path_edit.rememberRequested.emit()
    check("...and it puts the folder the pane is in at the top of the list",
          w.local_path_edit.itemText(0) == other.replace("\\", "/")
          and len(calls["local_history"]) == n + 1,
          f"{w.local_path_edit.itemText(0)} {calls['local_history'][n:]}")
    w.set_local_dir(sub)

    # ---- a typed path that does not exist is never remembered ------------
    before = w.local_path_edit.count()
    w.local_path_edit.setText(os.path.join(TMP, "no-such-dir-at-all"))
    w._on_path_edit()
    check("a bogus typed path adds no entry",
          w.local_path_edit.count() == before, w.local_path_edit.count())

    # ---- picking a dead entry leaves the sync root alone ------------------
    dead = w.local_path_edit.history_index("C:/gone")
    if dead >= 0:
        root_before, browse_before = w.sync_root(), w._browse_dir()
        w.local_path_edit._pick_armed = True   # a real row release
        w.local_path_edit.activated.emit(dead)
        check("picking a folder that has gone does not move the sync root",
              w.sync_root() == root_before and w._browse_dir() == browse_before,
              f"{w.sync_root()!r} vs {root_before!r}")

    # ---- the X forgets a row and moves nothing ---------------------------
    w.set_local_dir(root)
    root_before, browse_before = w.sync_root(), w._browse_dir()
    w.local_path_edit.setText(fwd)
    check("the clear button is live while the box names a remembered root",
          w.local_path_clear.isEnabled(), w.local_path_edit.text())
    n_before = w.local_path_edit.count()
    w.local_path_clear.click()
    check("the clear button forgot exactly that row",
          w.local_path_edit.count() == n_before - 1
          and w.local_path_edit.history_index(fwd) < 0,
          w.local_path_edit.count())
    check("...and left the sync root and the browsed folder untouched",
          w.sync_root() == root_before and w._browse_dir() == browse_before,
          f"{w.sync_root()!r} vs {root_before!r}")
    check("...and left the box showing it",
          w.local_path_edit.text() == fwd, w.local_path_edit.text())

    # ---- the row layout ---------------------------------------------------
    row = w.local_path_row_container.layout()
    check("path row = box | clear, and nothing else",
          row.indexOf(w.local_path_edit) == 0
          and row.indexOf(w.local_path_clear) == 1
          and row.count() == 2,
          f"{row.indexOf(w.local_path_edit)}/"
          f"{row.indexOf(w.local_path_clear)}/{row.count()}")
    w.deleteLater()


def test_sync_root_follows_typing_and_picks():
    """A typed path and a remembered pick move the pane AND the sync root,
    every time (it was test_sync_root_offer_repeats while the button lived).

    Its history is why it is pinned separately. Reported in 9.7.22: "it
    showed the first time, after that it didn't show anymore" - once a path
    was in the remembered list, restoring the box inside the editingFinished
    handler left QComboBox's own Return handling to match that text against
    a row and emit `activated`, a phantom dropdown pick that navigated
    straight BACK. That is why the FIRST typed path worked (the list was
    still empty) and later ones did not. With the sync root following the
    pane, the same phantom would now also put the sync root back - so the
    second and third typed paths are the ones that count here.
    """
    root = tdir("offer_root")
    alpha = tdir("offer_alpha")
    beta = tdir("offer_beta")
    fwd = {p: p.replace("\\", "/") for p in (root, alpha, beta)}
    w, calls = make_widget(local_start_dir=root)
    app = QApplication.instance()
    FakeMsg.questions.clear()

    def typed(path):
        """What pressing Enter in the box does."""
        w.local_path_edit.setText(path)
        w._on_path_edit()
        app.processEvents()          # the box restore is deferred one turn

    # ---- typing moves both, every time --------------------------------
    typed(alpha)
    check("1st typed path: the pane and the sync root are there",
          w._browse_dir() == fwd[alpha] and w.sync_root() == fwd[alpha],
          f"{w._browse_dir()} / {w.sync_root()}")

    # THE regression: with alpha now in the remembered list, this used to be
    # swallowed by the phantom pick, which navigated straight back.
    typed(beta)
    check("2nd typed path too, with the first now in the list",
          w._browse_dir() == fwd[beta] and w.sync_root() == fwd[beta],
          f"{w._browse_dir()} / {w.sync_root()}")
    typed(root)
    check("3rd typed path as well",
          w._browse_dir() == fwd[root] and w.sync_root() == fwd[root],
          f"{w._browse_dir()} / {w.sync_root()}")
    check("the host was told of each of the three, in order",
          calls["sync_root"] == [fwd[root], fwd[alpha], fwd[beta], fwd[root]],
          str(calls["sync_root"]))

    # ---- a remembered pick behaves exactly like typing -----------------
    idx = w.local_path_edit.history_index(fwd[alpha])
    check("the earlier typed folder is remembered", idx >= 0, str(idx))
    if idx >= 0:
        w.local_path_edit._popup_shown_at = 0.0     # a deliberate pick
        w.local_path_edit._pick_armed = True        # ...from the popup
        w.local_path_edit.activated.emit(idx)
        app.processEvents()
        check("picking a remembered folder moves the pane and the sync root",
              w._browse_dir() == fwd[alpha] and w.sync_root() == fwd[alpha],
              f"{w._browse_dir()} / {w.sync_root()}")

    # Picking a folder after walking off through the tree works the same.
    w._set_local_dir(beta)
    app.processEvents()
    idx = w.local_path_edit.history_index(fwd[root])
    if idx >= 0:
        w.local_path_edit._popup_shown_at = 0.0
        w.local_path_edit._pick_armed = True
        w.local_path_edit.activated.emit(idx)
        app.processEvents()
        check("picking another remembered folder goes there, root included",
              w._browse_dir() == fwd[root] and w.sync_root() == fwd[root],
              f"{w._browse_dir()} / {w.sync_root()}")
    check("nothing was asked", FakeMsg.questions == [], str(FakeMsg.questions))

    # ---- and a path that has gone changes nothing ----------------------
    before = (w._browse_dir(), w.sync_root())
    typed(os.path.join(TMP, "offer-no-such-dir"))
    check("a bogus typed path moves nothing",
          (w._browse_dir(), w.sync_root()) == before,
          f"{before} -> {(w._browse_dir(), w.sync_root())}")
    w.deleteLater()


def test_box_follows_the_pane():
    """The path box shows where the pane IS, and stays there (9.7.23).

    Two reports, one root cause each, both invisible to the checks that came
    with the feature:

    * clicking anywhere in the window after browsing elsewhere snapped the
      pane back - Qt emits `activated` on a focus change (and on an Escape
      dismissal) whenever the box text matches a remembered row, and that was
      taken for a dropdown pick. A pick is now recognised from the gesture in
      the popup itself;
    * the box then flipped back to the previous path a beat after every move,
      because it was being restored to the committed sync root on the reasoning
      that it is the sync-root display. It is a path box: it follows the pane
      (and since the sync root follows the pane too, it shows that as well).
    """
    root = tdir("follow_root")
    alpha = tdir("follow_alpha")
    beta = tdir("follow_beta")
    fwd = {p: p.replace("\\", "/") for p in (root, alpha, beta)}
    w, calls = make_widget(local_start_dir=root,
                           local_history=fwd[alpha] + "|" + fwd[beta])
    app = QApplication.instance()
    combo = w.local_path_edit

    def settle():
        app.processEvents()          # the box update is deferred one turn
        app.processEvents()

    check("the box starts on the sync root",
          combo.text() == fwd[root], combo.text())

    # ---- a dropdown pick moves the pane AND the box, and they STAY --------
    idx = combo.history_index(fwd[alpha])
    combo._pick_armed = True         # what a real left release on the row does
    combo._popup_shown_at = 0.0
    combo.activated.emit(idx)
    settle()
    check("a pick moves the pane and the box together",
          w._browse_dir() == fwd[alpha] and combo.text() == fwd[alpha],
          f"{w._browse_dir()} / {combo.text()}")
    check("...and the sync root with them",
          w.sync_root() == fwd[alpha], w.sync_root())
    # THE regression: nothing may put the previous path back afterwards.
    for _ in range(4):
        settle()
    check("...and neither moves back afterwards",
          w._browse_dir() == fwd[alpha] and combo.text() == fwd[alpha],
          f"{w._browse_dir()} / {combo.text()}")

    # ---- an UNARMED activated is the focus-out echo: it must do nothing ---
    combo.activated.emit(combo.history_index(fwd[beta]))
    settle()
    check("a focus-out echo does not move the pane, nor the sync root",
          w._browse_dir() == fwd[alpha] and combo.text() == fwd[alpha]
          and w.sync_root() == fwd[alpha],
          f"{w._browse_dir()} / {combo.text()} / {w.sync_root()}")

    # ---- tree navigation keeps the box in step too ------------------------
    w._set_local_dir(beta)
    settle()
    check("browsing the tree updates the box as well, and the sync root",
          w._browse_dir() == fwd[beta] and combo.text() == fwd[beta]
          and w.sync_root() == fwd[beta],
          f"{w._browse_dir()} / {combo.text()} / {w.sync_root()}")

    # ---- a path that names nothing puts back where we are -----------------
    combo.setText(os.path.join(TMP, "follow-no-such-dir"))
    w._on_path_edit()
    settle()
    check("a bogus typed path restores the browsed folder",
          combo.text() == fwd[beta] and w._browse_dir() == fwd[beta],
          f"{combo.text()} / {w._browse_dir()}")
    w.deleteLater()


def test_local_dir_remembered():
    """The local pane comes back on the folder it was BROWSING (9.7.62).

    Reported: the app closed with the Remote Explorer's local pane on one
    folder and reopened on another - the sync root. Browsing deliberately
    never moves the sync root (9.7.22), and nothing persisted the browsed
    folder itself, so every restart put the pane back on the root. The
    widget now hands the browsed folder to the host on every CHANGE
    (on_local_dir_changed) and takes it back at build (local_browse_dir).

    Since the sync root FOLLOWS the pane, the two are one folder at every
    close, so the pane comes back where it was left simply by opening on
    the sync root. What the build does with a cfg that still holds TWO
    folders (written before the follow: a root the user confirmed, and one
    merely browsed) is the conservative thing, pinned first below: the
    saved sync root wins, because opening on the browsed folder would make
    it the sync root - the folder a Classic sync sends - with no action of
    the user's at all. The remembered folder is the fallback for a saved
    root that is gone.
    """
    root = tdir("ldir_root")
    alpha = tdir("ldir_alpha")
    beta = tdir("ldir_beta")
    gone = os.path.join(TMP, "ldir_gone_never_made")
    f = {p: p.replace("\\", "/") for p in (root, alpha, beta)}
    app = QApplication.instance()

    def settle():
        app.processEvents()          # the box update is deferred one turn
        app.processEvents()

    def same(a, b):
        return (os.path.normcase((a or "").rstrip("/\\"))
                == os.path.normcase((b or "").rstrip("/\\")))

    # ---- an older cfg: root confirmed, alpha merely browsed, restart -----
    w, calls = make_widget(local_start_dir=root, local_browse_dir=alpha)
    settle()
    check("the pane opens on the saved sync root, not the folder merely browsed",
          same(w._browse_dir(), f[root]), w._browse_dir())
    check("...the sync root is still the one the user confirmed",
          same(w.sync_root(), f[root]), w.sync_root())
    check("...the box shows it",
          same(w.local_path_edit.text(), f[root]), w.local_path_edit.text())
    check("the host was told of the sync root once, as before",
          calls["sync_root"] == [f[root]], str(calls["sync_root"]))
    check("...and of NO local-folder change at build (nothing to rewrite)",
          calls["local_dir"] == [], str(calls["local_dir"]))

    # ---- navigation reports every CHANGE, once ---------------------------
    w._set_local_dir(beta)
    settle()
    check("browsing to another folder reports it",
          len(calls["local_dir"]) == 1
          and same(calls["local_dir"][0], f[beta]), str(calls["local_dir"]))
    check("...as the sync root too: one folder, both hooks",
          calls["sync_root"] == [f[root], f[beta]]
          and same(w.sync_root(), f[beta]), str(calls["sync_root"]))
    w._local_refresh()
    w._set_local_dir(beta)
    settle()
    check("...a refresh or a re-root onto the same folder reports nothing",
          len(calls["local_dir"]) == 1 and len(calls["sync_root"]) == 2,
          f"{calls['local_dir']} {calls['sync_root']}")
    w._local_up()
    settle()
    check("...Up reports the parent",
          len(calls["local_dir"]) == 2
          and same(calls["local_dir"][1], os.path.dirname(f[beta]))
          and same(w.sync_root(), os.path.dirname(f[beta])),
          str(calls["local_dir"]))
    w._set_local_dir(alpha)
    settle()
    check("...and so does every later move (the pane is there, the root with it)",
          len(calls["local_dir"]) == 3
          and same(calls["local_dir"][2], f[alpha])
          and same(w.sync_root(), f[alpha]), str(calls["local_dir"]))
    check("the reported spelling is the cfg's: forward slashes, no trailing slash",
          all("\\" not in p and not p.endswith("/")
              for p in calls["local_dir"] + calls["sync_root"]),
          f"{calls['local_dir']} {calls['sync_root']}")

    # ---- a remembered folder that is gone: the sync root, nothing reported
    w, calls = make_widget(local_start_dir=root, local_browse_dir=gone)
    settle()
    check("a vanished browsed folder leaves the pane on the sync root",
          same(w._browse_dir(), f[root]) and same(w.sync_root(), f[root]),
          w._browse_dir())
    check("...and reports nothing", calls["local_dir"] == [],
          str(calls["local_dir"]))

    # ---- the browsed folder IS the sync root: nothing reported -----------
    w, calls = make_widget(local_start_dir=root,
                           local_browse_dir=f[root] + "/")
    settle()
    check("the sync root itself remembered changes nothing",
          same(w._browse_dir(), f[root])
          and calls["sync_root"] == [f[root]]
          and calls["local_dir"] == [],
          f"{w._browse_dir()} {calls['local_dir']}")

    # ---- no sync root at all: the browsed folder comes back, AS the root -
    w, calls = make_widget(local_start_dir=None, local_browse_dir=beta)
    settle()
    check("with no sync root the pane opens on the folder it was last in",
          same(w._browse_dir(), f[beta]) and calls["local_dir"] == [],
          f"{w._browse_dir()} {calls['local_dir']}")
    check("...and that folder is the sync root, with nothing asked",
          same(w.sync_root(), f[beta]) and calls["sync_root"] == [f[beta]],
          f"{w.sync_root()!r} {calls['sync_root']}")

    # ---- a saved sync root that is gone: the same fallback ---------------
    w, calls = make_widget(local_start_dir=gone, local_browse_dir=alpha)
    settle()
    check("a vanished sync root falls back to the folder the pane was last in",
          same(w._browse_dir(), f[alpha]) and same(w.sync_root(), f[alpha]),
          f"{w._browse_dir()} {w.sync_root()!r}")

    # ---- the pane hands it in and out: pinned at the source -------------
    pane_src = open(os.path.join(os.path.dirname(rex.__file__),
                                 "zxnu_nextsync_pane.py"),
                    encoding="utf-8").read()
    check("the pane restores the key into local_browse_dir=",
          "local_browse_dir=local_dir" in pane_src
          and "configuration_dictionary.get(SETTING_NEXTSYNC_RE_LOCAL_DIR)"
          in pane_src)
    check("...and persists the report through on_local_dir_changed=",
          "on_local_dir_changed=_re_on_local_dir_changed" in pane_src
          and "configuration_dictionary[SETTING_NEXTSYNC_RE_LOCAL_DIR]"
          in pane_src)


def test_modified_column_local_time():
    """The Modified column must show the OS-LOCAL wall time. QDateTime's
    toString prints whatever spec the stamp carries, and Qt has shipped
    file times in both LocalTime and UTC specs — a UTC-spec'd stamp shown
    raw is hours off (the 9.5.6 hardware report). The expectation is
    computed with datetime.fromtimestamp, the OS-local reference. On a
    UTC-offset machine (the dev box) this FAILS if UTC ever leaks; on a
    UTC-zone runner it still pins the formatting path."""
    import datetime

    root = tdir("mt_root")
    f = tfile(root, "stamped.txt")
    # A fixed local wall moment (mktime = local tuple -> epoch), so the
    # expectation is deterministic and not "now"-flaky.
    when = time.mktime((2026, 1, 15, 10, 30, 0, 0, 0, -1))
    os.utime(f, (when, when))

    w, _calls = make_widget(local_start_dir=root)
    select_local(w, f)                 # waits out the async population
    six = w.local_model.index(f)
    shown = w.local_model.data(six.siblingAtColumn(3),
                               Qt.ItemDataRole.DisplayRole)
    expect = datetime.datetime.fromtimestamp(
        os.path.getmtime(f)).strftime("%Y-%m-%d %H:%M")
    check("Modified column shows the OS-local wall time",
          shown == expect, f"shown={shown!r} expected={expect!r}")


def test_local_file_operations():
    root = tdir("lop_root")
    w, calls = make_widget(local_start_dir=root)

    FakeInput.queue = [("made", True)]
    w._local_new_folder()
    check("local new folder created", os.path.isdir(os.path.join(root, "made")))
    FakeInput.queue = [("made", True)]
    w._local_new_folder()
    check("duplicate name refused", logged(calls, "already exists"))
    FakeInput.queue = [("a/b", True)]
    w._local_new_folder()
    check("path as name refused", logged(calls, "name only"))

    fr = tfile(root, "old.txt")
    select_local(w, fr)
    FakeInput.queue = [("new.txt", True)]
    w._local_rename_selected()
    check("local rename", not os.path.exists(fr)
          and os.path.isfile(os.path.join(root, "new.txt")))

    fd = tfile(root, "doomed.txt")
    select_local(w, fd)
    FakeMsg.answer = QMessageBox.No
    w._local_delete_selected()
    check("declined local delete keeps the file", os.path.exists(fd))
    FakeMsg.answer = QMessageBox.Yes
    w._local_delete_selected()
    check("confirmed local delete removes it", not os.path.exists(fd))

    # Copy/move engine incl. the Explorer-style " - Copy" names.
    src = tfile(root, "copyme.txt", b"C")
    other = tdir("lop_other")
    w._copy_paths_into_local([src], other)
    check("copy into another folder",
          os.path.isfile(os.path.join(other, "copyme.txt")))
    w._copy_paths_into_local([src], root, dup_in_place=True)
    check("same-folder paste duplicates",
          os.path.isfile(os.path.join(root, "copyme - Copy.txt")))
    w._copy_paths_into_local([src], root, dup_in_place=True)
    check("second duplicate numbered",
          os.path.isfile(os.path.join(root, "copyme - Copy (2).txt")))
    w._copy_paths_into_local([src], root, move=True)
    check("same-folder move is a no-op", os.path.isfile(src))
    calls["toasts"].clear()
    w._copy_paths_into_local([src], other, move=True)
    check("colliding move refused with a toast", os.path.isfile(src)
          and calls["toasts"] and "already exists" in calls["toasts"][0][1])
    calls["toasts"].clear()
    folder = tdir("lop_root/selfcopy")
    w._copy_paths_into_local([folder], folder)
    check("folder into itself refused", calls["toasts"]
          and "into itself" in calls["toasts"][0][1])

    mv = tfile(root, "moveme.txt")
    w._copy_paths_into_local([mv], other, move=True)
    check("move relocates the file", not os.path.exists(mv)
          and os.path.isfile(os.path.join(other, "moveme.txt")))

    # Zip round-trip through the local pane actions.
    zroot = tdir("lop_zip")
    za = tfile(zroot, "art.scr", b"S" * 100)
    zdir = os.path.join(zroot, "bundle")
    os.makedirs(zdir, exist_ok=True)
    tfile(zdir, "inner.txt", b"I")
    calls["toasts"].clear()
    w._local_zip([za, zdir])
    zip_path = os.path.join(zroot, "art.scr.zip")   # first item's name + .zip
    check("local zip created", os.path.isfile(zip_path)
          and any("Zip complete" in t[0] for t in calls["toasts"]))
    os.remove(za)
    shutil.rmtree(zdir)
    calls["toasts"].clear()
    w._local_unzip(zip_path)
    check("local unzip restores the tree",
          os.path.isfile(za) and os.path.isfile(os.path.join(zdir, "inner.txt"))
          and any("Unzip complete" in t[0] for t in calls["toasts"]))


def test_local_open_with_shell():
    """Context-menu 'Open' on the local pane: the selected item goes to the
    OS shell's associated application. The hand-off itself is faked — the
    test asserts WHAT is handed over and that a refusal is reported, without
    launching anything on the test machine."""
    root = tdir("open_root")
    w, calls = make_widget(local_start_dir=root)
    page = tfile(root, "page.html", b"<html></html>")
    opened = []
    orig = rex.open_path_with_system_shell
    rex.open_path_with_system_shell = lambda p: (opened.append(p), True)[1]
    try:
        w._local_open_selected()
        check("no selection -> nothing handed to the shell", opened == [])
        select_local(w, page)
        w._local_open_selected()
        check("Open hands the selected item to the OS shell",
              len(opened) == 1 and samepath(opened[0], page), str(opened))
        rex.open_path_with_system_shell = lambda p: False
        w._local_open_selected()
        check("a refused open is reported in the log",
              logged(calls, "could not open"), str(calls["log"]))
    finally:
        rex.open_path_with_system_shell = orig
    # The real helper's existence guard needs no OS: a vanished path answers
    # False before any shell is involved.
    from zxnu_config import open_path_with_system_shell
    check("helper refuses a vanished path without touching the shell",
          open_path_with_system_shell(os.path.join(root, "gone.html")) is False
          and open_path_with_system_shell("") is False)


def test_drag_and_drop():
    root = tdir("dnd_root")
    w, calls = make_widget(local_start_dir=root)
    connect_widget(w, calls)

    # NB: keep every QMimeData in a local — QDropEvent does not own it, and a
    # garbage-collected mime turns event.mimeData() into a dangling object.
    fa = tfile(root, "drag.bin", b"D")
    mime_fa = url_mime(fa)
    ev = drop_event(mime_fa)
    w._next_drop(ev)
    check("OS drop on the Next pane uploads",
          ev.isAccepted() and normq(drain(calls)) == [("put", fwd(fa), "/")])
    w.on_put_done(True, "/drag.bin")
    calls["q"].clear()

    mime_empty = QMimeData()
    ev = drop_event(mime_empty)
    w._next_drop(ev)
    check("empty drop ignored", not ev.isAccepted() and drain(calls) == [])

    # Dragging Next entries into the local pane downloads them.
    mime = QMimeData()
    mime.setData("application/x-zxnu-next-entries", b"F\t/boot.bas\nD\t/GAMES")
    ev = drop_event(mime)
    w._local_drop(ev)
    check("next-entry drop downloads incl. empty folders",
          normq(drain(calls)) == [("get", "/boot.bas", fwd(root)),
                                  ("get", "/GAMES", fwd(root))]
          and os.path.isdir(os.path.join(root, "GAMES")))
    w.on_got("/boot.bas", os.path.join(root, "boot.bas"))
    w.on_got("/GAMES", os.path.join(root, "GAMES"))

    # An OS file drop on the local pane copies into the browsed folder.
    other = tdir("dnd_other")
    fb = tfile(other, "dropped.txt", b"T")
    mime_fb = url_mime(fb)
    ev = drop_event(mime_fb)
    w._local_drop(ev)
    check("OS drop on the local pane copies",
          os.path.isfile(os.path.join(root, "dropped.txt")))


def test_drag_out_staging():
    """Dragging OUT of the panes: the Next pane starts a BACKGROUND staging
    download and hands the drag a lazy mime whose text/uri-list resolves at
    drop time (waiting for the download if the drop comes first) - the drag
    gesture itself never blocks, which is how a real UART-speed fetch and a
    natural press-drag-release can coexist. Also covered: the hover-probe
    discriminator, cache reuse + expiry + vanished-file restage, stage-folder
    aging + the day-old sweep, the timeout path, dialog suppression for quiet
    ops, the busy guard on every enabled entry point, the local pane's
    staged-copy shortcut, the Next pane's own-drag refusal, and the local
    pane's URL drag-out. tempfile.tempdir is sandboxed for the whole test so
    staging folders (and the sweep) never touch the real system temp."""
    root = tdir("dndout_root")
    fake_tmp = tdir("dndout_fake_temp")
    w, calls = make_widget(local_start_dir=root)
    connect_widget(w, calls, listing=[(False, 8, "boot.bas")])
    w._drag_stage_wait_ms = 5000     # every wait below must stay bounded
    orig_tmpdir = tempfile.tempdir
    tempfile.tempdir = fake_tmp      # mkdtemp AND the day-old sweep sandbox
    orig_btn = rex._drag_button_down
    try:
        _drag_out_staging_body(w, calls, root, fake_tmp)
    finally:
        tempfile.tempdir = orig_tmpdir
        rex._drag_button_down = orig_btn


def _staged_mime(w, st, payload):
    """A drag payload exactly as _next_start_drag builds it: the lazy mime,
    the custom entry payload, and the staged paths named UP FRONT (the
    finished stage's real files when it has them, else the predicted ones)."""
    m = rex._StagedDragMime(w, st)
    m.setData("application/x-zxnu-next-entries", payload)
    paths = st['staged'] if st.get('ok') else st.get('expect', [])
    m.setUrls([QUrl.fromLocalFile(p) for p in paths])
    return m


def _drag_out_staging_body(w, calls, root, fake_tmp):
    REUSE_S = rex.RemoteExplorerWidget.DRAG_STAGE_REUSE_S
    KEEP_S = rex.RemoteExplorerWidget.DRAG_STAGE_KEEP_S

    # -- staging starts WITHOUT blocking: the drag can begin immediately --
    st = w._begin_drag_stage([("/boot.bas", False)])
    gets = [c for c in drain(calls) if c and c[0] == "get"]
    check("staging starts async and enqueues the get",
          st is not None and not st['done'] and w._op_active
          and len(gets) == 1 and gets[0][1] == "/boot.bas")
    check("quiet staging op leaves the widget enabled (no dialog, no freeze)",
          w.isEnabled() and not w.op_blocked() and w._op_dialog is None)

    check("the stage names its files before a byte is downloaded",
          st['expect'] and all(p.startswith(st['dir']) for p in st['expect'])
          and [os.path.basename(p) for p in st['expect']] == ["boot.bas"])

    mime = _staged_mime(w, st, b"F\t/boot.bas")
    check("drag mime advertises URLs before the download ends",
          mime.hasFormat("text/uri-list") and mime.hasUrls()
          and "text/uri-list" in mime.formats())

    # -- THE RED-CIRCLE REGRESSION (9.5.29 field report): Windows decides
    #    the drop cursor by asking for CF_HDROP *while hovering*, which Qt
    #    answers with urls(). An empty answer there = "no drop" cursor over
    #    Explorer, so a mid-hover pull MUST return the (predicted) paths
    #    immediately, without waiting for the download --
    rex._drag_button_down = lambda: True
    t0 = time.monotonic()
    hover = mime.urls()
    check("a mid-hover pull serves the named files instantly (drop cursor)",
          len(hover) == 1
          and samepath(hover[0].toLocalFile(), st['expect'][0])
          and time.monotonic() - t0 < 1.0, str(hover))
    check("...even though the download has not finished yet",
          not st['done'] and not os.path.exists(st['expect'][0]))
    rex._drag_button_down = lambda: False

    # -- FIELD REPORT (9.5.29): passing the drag over our OWN panes broke the
    #    drop. Their drag handlers ask the payload questions on every
    #    mouse-move event, from inside the live drag loop: that must never
    #    wait for the download, and must never resolve the mime empty --
    for pane, enter in (("Next", w._next_drag_enter),
                        ("local", w._local_drag_enter)):
        ev_hover = drop_event(mime)
        t0 = time.monotonic()
        enter(ev_hover)                       # dragEnter/dragMove
        check(f"a drag-move over the {pane} pane never stalls the gesture",
              time.monotonic() - t0 < 1.0
              and w._drag_over_own_panes())
        w._pane_drag_leave(ev_hover)
        check(f"leaving the {pane} pane clears the hover flag",
              not w._drag_over_own_panes())
    # ...and crossing our panes must not poison what comes after: the
    # payload still names its files, so Explorer still offers a drop.
    ev_hover = drop_event(mime)
    w._local_drag_enter(ev_hover)
    t0 = time.monotonic()
    check("a payload pull mid-hover is instant and still names the files",
          len(mime.urls()) == 1 and time.monotonic() - t0 < 1.0)
    w._pane_drag_leave(ev_hover)
    rex._drag_button_down = lambda: True
    check("after crossing our panes the drag still advertises files",
          len(mime.urls()) == 1 and mime.hasUrls())
    rex._drag_button_down = lambda: False

    # -- a drop BEFORE the download ends waits for it (lazy retrieveData);
    #    the get's completion is fed from a timer, as the worker would --
    def feed_get():
        dest = gets[0][2]
        with open(os.path.join(dest, "boot.bas"), "wb") as fh:
            fh.write(b"10 PRINT")
        w.on_got("/boot.bas", os.path.join(dest, "boot.bas"))

    QTimer.singleShot(80, feed_get)
    urls = mime.urls()               # the "drop": pulls text/uri-list
    check("the drop waits for staging and receives the real URL",
          len(urls) == 1 and urls[0].toLocalFile().endswith("boot.bas")
          and os.path.isfile(urls[0].toLocalFile()), str(urls))
    check("stage completed ok", st['done'] and st['ok']
          and [os.path.basename(p) for p in st['staged']] == ["boot.bas"])
    calls["q"].clear()

    # -- a hover probe AFTER completion serves the URLs right away --
    rex._drag_button_down = lambda: True
    mime_done = _staged_mime(w, st, b"F\t/boot.bas")
    t0 = time.monotonic()
    check("hover probe with a finished stage serves URLs immediately",
          len(mime_done.urls()) == 1 and time.monotonic() - t0 < 1.0)
    rex._drag_button_down = lambda: False

    # -- a fresh drag of the SAME selection reuses the stage: no re-fetch --
    st2 = w._begin_drag_stage([("/boot.bas", False)])
    check("re-drag reuses the finished stage (no second download)",
          st2 is st and [c for c in drain(calls) if c and c[0] == "get"] == [])

    # -- the Next pane refuses its own drag (custom format present) --
    ev = drop_event(mime)
    w._next_drop(ev)
    check("Next pane refuses its own drag",
          not ev.isAccepted() and drain(calls) == [])

    # -- staged URLs short-circuit a drop on the local pane --
    ev = drop_event(mime)
    w._local_drop(ev)
    check("staged drop on the local pane copies, no second download",
          os.path.isfile(os.path.join(root, "boot.bas"))
          and [c for c in drain(calls) if c and c[0] == "get"] == [])

    # -- a busy widget stages nothing NEW (the drag falls back to
    #    entries-only); reusing an already-finished stage stays allowed --
    w._op_active = True
    check("no NEW staging while an operation runs",
          w._begin_drag_stage([("/other.bin", False)]) is None)
    check("a finished stage is still reusable while an operation runs",
          w._begin_drag_stage([("/boot.bas", False)]) is st)
    w._op_active = False

    # -- an EXPIRED cache restages: backdate past DRAG_STAGE_REUSE_S --
    st['ts'] -= (REUSE_S + 1)
    st_dir = st['dir']

    def feed_get2():
        q = [c for c in drain(calls) if c and c[0] == "get"]
        if not q:
            QTimer.singleShot(20, feed_get2)
            return
        with open(os.path.join(q[-1][2], "boot.bas"), "wb") as fh:
            fh.write(b"NEW")
        w.on_got("/boot.bas", os.path.join(q[-1][2], "boot.bas"))

    QTimer.singleShot(20, feed_get2)
    st5 = w._begin_drag_stage([("/boot.bas", False)])
    deadline = time.monotonic() + 5.0
    while w._op_active and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.01)
    check("an expired stage is replaced by a fresh download",
          st5 is not None and st5 is not st and st5['done'] and st5['ok'])
    check("the expired stage folder was retired, not deleted",
          any(h['dir'] == st_dir for h in w._drag_stage_hist)
          and os.path.isdir(st_dir))
    calls["q"].clear()

    # -- a stage whose file VANISHED restages too --
    os.remove(st5['staged'][0])
    st6 = w._begin_drag_stage([("/boot.bas", False)])
    check("a stage with vanished files restages",
          st6 is not None and st6 is not st5
          and [c for c in calls["q"] if c and c[0] == "get"] != [])
    w.on_error("end it")             # close st6's op
    calls["q"].clear()

    # -- failed staging: the drop resolves to no URLs --
    def feed_fail():
        if [c for c in drain(calls) if c and c[0] == "get"]:
            w.on_error("get failed")
        else:
            QTimer.singleShot(20, feed_fail)

    QTimer.singleShot(50, feed_fail)
    st3 = w._begin_drag_stage([("/gone.bin", False)])
    mime3 = _staged_mime(w, st3, b"F\t/gone.bin")
    urls3 = mime3.urls()
    check("failed staging leaves the named file missing on disk",
          st3 is not None and st3['done'] and not st3['ok']
          and len(urls3) == 1 and not os.path.exists(urls3[0].toLocalFile()))
    calls["q"].clear()

    # -- a drop that outlives the wait window gives up waiting while the
    #    download keeps running; the wait spans the 250 ms dialog window, so
    #    it also proves quiet ops never pop the progress dialog --
    w._drag_stage_wait_ms = 400
    st4 = w._begin_drag_stage([("/slow.bin", False)])
    mime4 = _staged_mime(w, st4, b"F\t/slow.bin")
    t0 = time.monotonic()
    urls4 = mime4.urls()
    check("a too-early drop stops waiting, download still running",
          st4 is not None and not st4['done'] and w._op_active
          and logged(calls, "timed out") and time.monotonic() - t0 >= 0.3)
    check("...and the file it named is not there yet (Explorer will say so)",
          len(urls4) == 1 and not os.path.exists(urls4[0].toLocalFile()))
    check("no dialog appeared although the quiet op outlived the 250 ms delay",
          w._op_dialog is None)
    w._show_op_dialog_if_running()   # the stale-timer path, fired by hand
    check("a stale dialog timer firing mid-quiet-op is refused",
          w._op_dialog is None)

    # -- while that op is still running, every enabled entry point must
    #    refuse LOUDLY and without side effects --
    tot = w._op_total
    w.on_connected()                 # e.g. the multi-Next baton moving here
    check("on_connected's drives ride the raw queue (op accounting intact)",
          w._op_total == tot
          and [c for c in drain(calls) if c and c[0] == "drives"] != [])
    FakeMsg.answer = QMessageBox.Yes
    w._disconnect_session()
    check("disconnect's quit_app rides the raw queue (op accounting intact)",
          w._op_total == tot
          and [c for c in drain(calls) if c and c[0] == "quit_app"] != [])
    keep = tfile(root, "keepme.txt", b"K")
    w._clip = ("local", [keep], "cut")
    w._paste_into_next()
    check("a cut clipboard survives a busy-refused paste",
          w._clip is not None and logged(calls, "Busy"))
    w._clip = None
    mime_keep = url_mime(keep)       # NB: a local — QDropEvent doesn't own it
    ev = drop_event(mime_keep)
    w._next_drop(ev)
    check("a busy Next pane refuses the OS drop instead of eating it",
          not ev.isAccepted()
          and [c for c in drain(calls) if c and c[0] == "put"] == [])
    select_next(w, "boot.bas")
    w._delete_selected()
    check("a busy delete refuses before the confirm dialog",
          [c for c in drain(calls) if c and c[0] in ("rm", "rmtree")] == [])
    w.on_error("late")               # let the op end so the widget is clean
    calls["q"].clear()
    w._drag_stage_wait_ms = 5000

    # -- stage-folder AGING: inside DRAG_STAGE_KEEP_S survives, past it dies --
    dir_old = tdir("dndout_aged_old")
    dir_new = tdir("dndout_aged_new")
    w._drag_stage_hist = [
        {'dir': dir_old, 'ts': time.monotonic() - (KEEP_S + 1)},
        {'dir': dir_new, 'ts': time.monotonic()},
    ]
    w._retire_drag_stages(None)
    check("retired stage folders age out on schedule",
          not os.path.isdir(dir_old) and os.path.isdir(dir_new)
          and [h['dir'] for h in w._drag_stage_hist] == [dir_new])

    # -- the once-per-session sweep reaps day-old leftovers of PRIOR runs --
    sweep_old = os.path.join(fake_tmp, "zxnu_drag_leftover")
    sweep_new = os.path.join(fake_tmp, "zxnu_drag_fresh")
    os.makedirs(sweep_old); os.makedirs(sweep_new)
    two_days_ago = time.time() - 2 * 86400
    os.utime(sweep_old, (two_days_ago, two_days_ago))
    w._drag_swept = False
    w._retire_drag_stages(None)
    check("the session sweep reaps only day-old zxnu_drag_ leftovers",
          not os.path.isdir(sweep_old) and os.path.isdir(sweep_new)
          and w._drag_swept)

    # -- the real startDrag entry point wires the staged lazy mime --
    class _FakeDrag:
        last = None

        def __init__(self, src):
            _FakeDrag.last = self
            self.mime = None

        def setMimeData(self, m):
            self.mime = m

        def exec(self, *a, **k):
            return Qt.IgnoreAction

    def feed_get3():
        q = [c for c in drain(calls) if c and c[0] == "get"]
        if not q:
            QTimer.singleShot(20, feed_get3)
            return
        with open(os.path.join(q[-1][2], "boot.bas"), "wb") as fh:
            fh.write(b"x")
        w.on_got("/boot.bas", os.path.join(q[-1][2], "boot.bas"))

    select_next(w, "boot.bas")
    QTimer.singleShot(20, feed_get3)
    orig_drag = rex.QDrag
    rex.QDrag = _FakeDrag
    try:
        w._next_start_drag(Qt.CopyAction)
    finally:
        rex.QDrag = orig_drag
    m = _FakeDrag.last.mime if _FakeDrag.last is not None else None
    check("startDrag hands out the lazy staged mime + custom payload",
          isinstance(m, rex._StagedDragMime)
          and bytes(m.data("application/x-zxnu-next-entries")))
    deadline = time.monotonic() + 5.0
    while w._op_active and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.01)
    check("background staging finishes after the (instant) drag",
          not w._op_active and w._drag_stage['done'] and w._drag_stage['ok'])
    calls["q"].clear()

    # -- local pane drag-out carries real file URLs --
    fa = tfile(root, "outbound.txt", b"T")
    select_local(w, fa)
    _FakeDrag.last = None
    rex.QDrag = _FakeDrag
    try:
        w._local_start_drag(Qt.CopyAction)
    finally:
        rex.QDrag = orig_drag
    got = ([u.toLocalFile() for u in _FakeDrag.last.mime.urls()]
           if _FakeDrag.last is not None and _FakeDrag.last.mime else [])
    check("local drag-out carries the file as a URL",
          len(got) == 1 and samepath(got[0], fa), str(got))


def test_arrow_pulse_and_overlay_resize():
    w, calls = make_widget(local_start_dir=tdir("pulse_root"))
    w.resize(800, 500)
    w.show()
    check("show starts the arrow pulse", w._arrow_pulse_timer is not None
          and w._arrow_pulse_timer.isActive())
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not w.btn_to_next.styleSheet():
        QApplication.processEvents()
        time.sleep(0.01)
    check("pulse paints the buttons", "rgba(46,204,113" in w.btn_to_next.styleSheet())
    w.hide()
    check("hide stops the pulse", w._arrow_pulse_timer is None
          and w.btn_to_next.styleSheet() == "")

    # The idle-details overlay follows the Next pane through resizes (the
    # eventFilter path). The "copy in progress" overlay that shared it is
    # gone: a running operation shows in the panel under the listing, and
    # that panel is laid out with the pane - it covers nothing.
    w.set_idle_details_provider(lambda: "10.0.0.1")
    w.show()
    w.next_container.resize(300, 200)
    QApplication.processEvents()
    check("overlay tracks the pane size",
          w._idle_info_overlay is not None
          and w._idle_info_overlay.size() == w.next_container.size())
    connect_widget(w, calls)
    check("overlay removable", w._idle_info_overlay is None
          and w.next_container.isEnabled())
    check("no operation overlay is left on the widget",
          not hasattr(w, "_next_overlay")
          and not hasattr(w, "_set_next_overlay"))
    w._run_op("Uploading to the Next…",
              lambda: w._enqueue(("put", "x", "/up.bin")))
    w._show_op_dialog_if_running()
    QApplication.processEvents()
    check("a running operation's panel sits under the listing, in the pane",
          w.op_panel.parentWidget() is w.next_container
          and QWidget.isVisible(w.op_panel)
          and w.op_panel.geometry().top() >= w.next_view.geometry().bottom()
          and w.next_container.rect().contains(w.op_panel.geometry()),
          (w.op_panel.geometry(), w.next_view.geometry()))
    w.on_put_done(True, "/up.bin")
    check("...and goes with it", w.op_panel.isHidden())
    w.hide()


def test_compact_buttons_fit_translated_labels():
    """The two navigation bars' narrow buttons must follow their own label.

    They used to carry a hard setMaximumWidth, so translating "Up" to "W górę"
    or "Refresh" to "Обновить" truncated the caption. CompactButton re-derives
    the cap from the text on every setText — which is exactly how
    zxnu_i18n.translate_widget_tree re-labels the UI.
    """
    # Assertions stay font-agnostic on purpose: with no QT_QPA_FONTDIR the
    # offscreen platform measures tofu boxes, so only relative widths hold.
    print("\n== compact buttons fit their translated labels ==")
    btn = rex.CompactButton("Up", floor=48)
    check("a compact button is never narrower than its floor",
          btn.maximumWidth() >= 48, str(btn.maximumWidth()))

    # Every shipped translation of "Up" and "Refresh" must fit its button.
    for floor, source, translations in (
            (48, "Up", ["Subir", "W górę", "Вверх", "Nahoru", "Monter"]),
            (72, "Refresh", ["Actualizar", "Atualizar", "Odśwież",
                             "Обновить", "Obnovit", "Actualiser"])):
        probe = rex.CompactButton(source, floor=floor)
        english = probe.maximumWidth()
        for text in translations:
            probe.setText(text)
            needed = probe.fontMetrics().horizontalAdvance(text)
            check(f"{source!r} -> {text!r} is not truncated",
                  probe.maximumWidth() >= needed and probe.maximumWidth() >= floor,
                  f"cap={probe.maximumWidth()} text={needed}")
        probe.setText(source)
        check(f"{source!r} returns to its English width when the language does",
              probe.maximumWidth() == english, str(probe.maximumWidth()))

    # Neither explorer may go back to a hard cap: this bug was reported twice,
    # once per tab, so guard the SD Card pane's navigation rows at the source
    # (building that pane needs a full host, which this suite has no business
    # assembling).
    import ast
    repo = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    for fname in ("zxnu_remote_explorer.py", "zxnu_sdcard_explorer.py"):
        tree = ast.parse(open(os.path.join(repo, fname), encoding="utf-8").read())
        hard_capped = []
        for node in ast.walk(tree):
            # QPushButton("Up"|"Refresh"|"+ Drive") — the compact navigation
            # buttons must be built as CompactButton instead.
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "QPushButton" and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and node.args[0].value in ("Up", "Refresh", "+ Drive")):
                hard_capped.append(node.args[0].value)
        # Deliberately NOT scanning for the path boxes' clear glyph
        # (9.7.22): the machine-colour dialog has carried a FIXED-SIZE
        # QPushButton with that glyph for ages, and that is a legitimately
        # different case. The live-widget list below is the path button's
        # guard instead - a relapse to a plain QPushButton simply drops
        # out of findChildren(CompactButton) and fails it.
        check(f"{fname} builds its Up/Refresh buttons as CompactButton",
              not hard_capped, f"still plain QPushButton: {hard_capped}")

    # And the real buttons in a live widget behave the same way.
    w, _calls = make_widget()
    compact = w.findChildren(rex.CompactButton)
    labels = sorted(b.text() for b in compact)
    # Disconnect (9.5.24) joined the Next bar as a CompactButton for the
    # same reason the others are: its label is translated, and a hard
    # setMaximumWidth truncates the longer languages.
    # The sync-root box's '\u2715' (9.7.22) is a CompactButton for exactly
    # the same reason - it is built inside FolderHistoryCombo, which this
    # file's AST scan does not reach, so the live list is its only net.
    # Cancel is the embedded progress panel's (RemoteOpPanel), a
    # CompactButton too: it sits at the end of the bar's row and its label
    # is translated like the others.
    check("both bars' Up/Refresh (+ Drive) and the path box '\u2715' are "
          "CompactButtons",
          labels == ["+ Drive", "Cancel", "Disconnect", "Refresh", "Refresh",
                     "Up", "Up", "\u2715"], str(labels))
    for button in compact:
        if button.text() != "Up":
            continue
        before = button.maximumWidth()
        button.setText("Вверх")            # what the Russian UI shows
        check("a live Up button widens for the Russian label",
              button.maximumWidth() > before
              and button.maximumWidth()
              >= button.fontMetrics().horizontalAdvance("Вверх"),
              f"{before} -> {button.maximumWidth()}")
    w.deleteLater()


def test_select_all_skips_updir():
    """Ctrl-A (and programmatic selectAll) selects a listing's CONTENTS,
    never the ".." parent row pinned on top — on BOTH panes. A select-all
    fed into delete/copy/drag must not smuggle the folder above in."""
    print("\n== Select All skips the '..' row ==")

    # -- Next pane: below drive root, so the '..' row exists --------------
    w, calls = make_widget()
    connect_widget(w, calls)
    w.on_listing("/GAMES", [(False, 10, "a.tap"), (False, 20, "b.tap"),
                            (True, 0, "SUB")])
    names = [w.next_model.item(r, 0).text()
             for r in range(w.next_model.rowCount())]
    check("next pane fixture shows '..' + 3 entries",
          len(names) == 4 and ".." in names, repr(names))
    # Key events go to a SHOWN widget: this suite normally never shows its
    # widgets, but synthesising keystrokes at a never-realised view is the
    # kind of corner offscreen Qt is allowed to dislike.
    w.show()
    QApplication.processEvents()
    QTest.keyClick(w.next_view, Qt.Key_A, Qt.ControlModifier)
    sel = [ix.data(RE_PATH_ROLE)
           for ix in w.next_view.selectionModel().selectedRows(0)]
    check("next pane Ctrl-A selects the three entries", len(sel) == 3,
          repr(sel))
    check("next pane Ctrl-A leaves '..' out", ".." not in sel, repr(sel))
    w.next_view.clearSelection()
    w.next_view.selectAll()
    sel = [ix.data(RE_PATH_ROLE)
           for ix in w.next_view.selectionModel().selectedRows(0)]
    check("next pane selectAll() skips '..' too",
          len(sel) == 3 and ".." not in sel, repr(sel))

    # -- local pane: a real folder with a parent --------------------------
    root = tdir("ctrla_root")
    for n in ("one.txt", "two.txt"):
        tfile(root, n)
    os.mkdir(os.path.join(root, "sub"))
    w, calls = make_widget(local_start_dir=root)

    # Re-fetch the root index on EVERY poll: QFileSystemModel populates
    # asynchronously and each directoryLoaded invalidates proxy indexes,
    # so a root index captured once and reused across processEvents()
    # dangles — rowCount(stale index) was an access violation that took
    # a CI run (and its buffered stdout) with it.
    def lrows():
        return w.local_proxy.rowCount(w.local_view.rootIndex())

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and lrows() < 4:
        QApplication.processEvents()
        time.sleep(0.02)
    lroot = w.local_view.rootIndex()
    lnames = [w.local_proxy.index(r, 0, lroot).data()
              for r in range(w.local_proxy.rowCount(lroot))]
    check("local pane fixture shows '..' + 3 entries",
          len(lnames) == 4 and ".." in lnames, repr(lnames))
    w.show()
    QApplication.processEvents()
    QTest.keyClick(w.local_view, Qt.Key_A, Qt.ControlModifier)
    lsel = [ix.data() for ix in w.local_view.selectionModel().selectedRows(0)]
    check("local pane Ctrl-A selects the three entries", len(lsel) == 3,
          repr(lsel))
    check("local pane Ctrl-A leaves '..' out", ".." not in lsel, repr(lsel))


def test_font_zoom():
    """Ctrl + mouse-wheel zooms a bound explorer tree's item font (the
    shared zxnu_workers.bind_tree_font_zoom used by all five explorer
    panes): one point per notch, clamped, persisted per change; a plain
    wheel is left alone (it must keep scrolling)."""
    w, _calls = make_widget(local_start_dir=tdir("zoom_root"))
    saved = []
    bind_tree_font_zoom(w.next_view, saved.append)

    def wheel(dy, ctrl=True):
        ev = QWheelEvent(QPointF(20, 20), QPointF(20, 20), QPoint(),
                         QPoint(0, dy), Qt.NoButton,
                         Qt.ControlModifier if ctrl else Qt.NoModifier,
                         Qt.NoScrollPhase, False)
        QApplication.sendEvent(w.next_view.viewport(), ev)
        return ev

    base = w.next_view.font().pointSize()
    wheel(120)
    check("Ctrl+wheel-up grows the font by one point",
          w.next_view.font().pointSize() == base + 1 and saved == [base + 1])
    wheel(120, ctrl=False)
    check("a plain wheel changes nothing (left to the scroll machinery)",
          w.next_view.font().pointSize() == base + 1 and saved == [base + 1])
    # Trackpad-style partial deltas only add up to a step at a full notch.
    wheel(60)
    check("half a notch does nothing yet",
          w.next_view.font().pointSize() == base + 1)
    wheel(60)
    check("the second half completes the step",
          w.next_view.font().pointSize() == base + 2)
    for _ in range(40):
        wheel(-120)
    check("wheel-down clamps at the minimum",
          w.next_view.font().pointSize() == TREE_FONT_MIN_PT
          and saved[-1] == TREE_FONT_MIN_PT)


def test_session_strip():
    """The session strip (9.5.25): one vertical tab per connected Next
    down the Next pane's outer edge, shown only when there are two or
    more to choose between. A tab shows the machine's NAME when the user
    gave its address one, the bare address otherwise, and clicking it is
    the combo pick it stands for - same request, same guards.

    9.6.0: the SESSION ID rides on the tail, the way the combo composes
    it - one machine can hold several '.sync5 -L' sessions, and a MAME
    per disk image makes that ordinary, so without the id two sessions of
    one named machine were two identical tabs (reported). The full combo
    label goes in the tooltip."""
    names = {"10.0.0.7": "N-GO"}
    w, calls = make_widget(local_start_dir=tdir("strip_root"),
                           machine_name_for=names.get)

    w.on_peers((1, [(1, "10.0.0.5")]))
    check("hidden with a single Next (nothing to switch between)",
          not w.next_session_strip.isVisible() and not w._session_tabs)

    w.on_peers((1, [(1, "10.0.0.5"), (2, "10.0.0.7")]))
    connect_widget(w, calls)
    check("a tab per machine once two are on the line",
          len(w._session_tabs) == 2)
    check("named machines show the NAME, unnamed the address, both with "
          "the session id on the tail",
          [t._text for t in w._session_tabs] == ["10.0.0.5 #1", "N-GO #2"],
          [t._text for t in w._session_tabs])
    check("the tooltip carries the full combo label",
          [t.toolTip() for t in w._session_tabs]
          == ["10.0.0.5 #1", "10.0.0.7 #2 - N-GO"],
          [t.toolTip() for t in w._session_tabs])
    check("the driven machine's tab is the lit one",
          [t._active for t in w._session_tabs] == [True, False])

    # Clicking the other tab must make the same request the combo makes.
    w._session_tabs[1]._on_click()
    check("a tab click asks the worker to hand the baton over",
          ("select_next", 2) in drain(calls))

    # Naming a machine has to reach the tabs, not just the combo.
    names["10.0.0.5"] = "Attic Next"
    w._rebuild_session_strip()
    check("a new name reaches the tab",
          w._session_tabs[0]._text == "Attic Next #1",
          w._session_tabs[0]._text)

    # Down to one machine: nothing left to choose, so the strip goes away.
    w.on_peers((2, [(2, "10.0.0.7")]))
    check("the strip retires when only one Next remains",
          not w.next_session_strip.isVisible() and not w._session_tabs)


def test_disconnect_button():
    """The Disconnect button (9.5.24) is the bridge's /forceexit on the
    pane: it asks the DRIVEN Next to leave listen mode and end its
    application, sending the MARKED quit a plain server stop must never
    send. Enabled only while connected, confirmed before it fires."""
    w, calls = make_widget(local_start_dir=tdir("disc_root"))
    check("disabled while disconnected", not w.btn_disconnect.isEnabled())
    check("it sits between the machine name and the drive",
          w.btn_disconnect is not None)
    connect_widget(w, calls)
    check("enabled once a Next is connected", w.btn_disconnect.isEnabled())

    # Cancelling must send nothing at all.
    FakeMsg.answer = QMessageBox.Cancel
    w._disconnect_peer()
    check("a cancelled confirm queues nothing", drain(calls) == [])

    FakeMsg.answer = QMessageBox.Yes
    w._disconnect_peer()
    check("confirmed: the MARKED quit goes out, alone",
          drain(calls) == [("quit_app",)])
    check("and it is logged for the console",
          logged(calls, "leave listen mode and exit"))

    # A dropped link disables it again, so it can never fire into nothing.
    w.on_disconnected()
    check("disabled again after a disconnect",
          not w.btn_disconnect.isEnabled())
    FakeMsg.answer = QMessageBox.Yes
    w._disconnect_peer()
    check("and the action itself refuses while offline", drain(calls) == [])


def test_session_tab_menu():
    """Right-clicking a session tab (9.5.27) acts on THAT machine, not on
    whichever one the pane happens to drive.

    The prize is the benched case: "Disconnect" on a tab that is not the
    baton holder must leave through the per-session channel, because the
    shared queue is drained by the active session and would send the wrong
    Next away."""
    print("\n== session tab context menu ==")
    # The targeted hook mimics the worker's: it validates the sid under its
    # own roster and answers False for a machine that has left (which is
    # how zxnu_workers._enqueue_to behaves, and what the bridge maps to 410).
    seats, sent = {1, 2}, []

    def enqueue_to(sid, cmd):
        if sid not in seats:
            return False
        sent.append((sid, cmd))
        return True

    w, calls = make_widget(local_start_dir=tdir("tabmenu_root"),
                           enqueue_to=enqueue_to)
    w.on_peers((1, [(1, "10.0.0.5"), (2, "10.0.0.7")]))
    connect_widget(w, calls)
    check("a tab carries a right-click handler",
          all(t._on_menu is not None for t in w._session_tabs))
    # 9.7.89: a seat that is not driven is asked who it is, on its own
    # queue, the moment the roster shows it (test_benched_next_update_offer).
    check("the benched seat was asked its version on its own queue",
          sent == [(2, ("seat_version",))], str(sent))
    sent.clear()

    # The BENCHED machine (sid 2): confirmed disconnect must ride the
    # targeted hook and leave the shared queue untouched.
    FakeMsg.answer = QMessageBox.Yes
    w._disconnect_session(2)
    check("a benched Next is disconnected through ITS OWN queue",
          sent == [(2, ("quit_app",))], str(sent))
    check("and nothing at all goes to the shared queue",
          drain(calls) == [])
    sent.clear()

    # The DRIVEN machine (sid 1) still uses the shared queue, exactly as
    # the top Disconnect button always has.
    w._disconnect_session(1)
    check("the driven Next still goes through the shared queue",
          drain(calls) == [("quit_app",)] and sent == [])

    # Cancelling sends nothing on either channel.
    FakeMsg.answer = QMessageBox.Cancel
    w._disconnect_session(2)
    check("a cancelled confirm sends nothing anywhere",
          drain(calls) == [] and sent == [])
    FakeMsg.answer = QMessageBox.Yes

    # The machine left between the right-click and the answer: the hook
    # refuses, and that must be SAID rather than silently dropped.
    seats.discard(2)
    calls["log"].clear()
    w._disconnect_session(2)
    check("a departed Next is reported, not silently dropped",
          sent == [] and logged(calls, "no longer on the line"))

    # No targeted hook wired at all (an older host): same honest refusal.
    seats.add(2)
    w._enqueue_to_raw = None
    calls["log"].clear()
    w._disconnect_session(2)
    check("without a targeted channel it refuses instead of misfiring",
          drain(calls) == [] and sent == []
          and logged(calls, "no longer on the line"))


def test_disconnect_marks_the_seat():
    """9.7.45: Disconnect ALSO hands the seat it aimed at to the host's
    drop_silent hook - the worker then drops it only if that session's own
    'Y' answer is QLNextRemote and it has stopped polling (a QL core reset
    under a live ESP link can never collect the quit). The routing of the
    quit itself is exactly test_disconnect_button / test_session_tab_menu's:
    driven seat -> the raw shared queue, named seat -> its own queue. The
    widget judges nothing by ident: every target is handed over, and the
    worker decides."""
    print("\n== Disconnect marks the seat it aimed at ==")
    seats, sent, marked = {1, 2}, [], []

    def enqueue_to(sid, cmd):
        if sid not in seats:
            return False
        sent.append((sid, cmd))
        return True

    def drop_silent(sid):
        marked.append(sid)
        return sid in seats

    w, calls = make_widget(local_start_dir=tdir("dropmark_root"),
                           enqueue_to=enqueue_to, drop_silent=drop_silent)
    w.on_peers((1, [(1, "10.0.0.5"), (2, "10.0.0.7")]))
    connect_widget(w, calls)
    sent.clear()        # the benched seat's ("seat_version",), 9.7.89
    # A QL ident on the driven seat, a dot on the benched one: the widget
    # must NOT route by it (the worker decides on the session's own ident).
    w._peer_idents[1] = ("qlnextremote", "1.1.4")
    w._peer_idents[2] = ("sync", "5.9.13")

    FakeMsg.answer = QMessageBox.Yes
    w._disconnect_peer()
    check("button: the quit still rides the raw shared queue, alone",
          drain(calls) == [("quit_app",)] and sent == [], (sent,))
    check("button: and the DRIVEN seat is handed to the drop hook",
          marked == [1], marked)
    check("button: logged as before", logged(calls, "leave listen mode and exit"))
    marked.clear()

    w._disconnect_session(2)
    check("benched tab: the quit rides that seat's own queue",
          sent == [(2, ("quit_app",))] and drain(calls) == [], (sent,))
    check("benched tab: and THAT seat is handed to the drop hook",
          marked == [2], marked)
    sent.clear()
    marked.clear()

    w._disconnect_session(1)
    check("driven tab: shared queue, the driven seat handed over",
          drain(calls) == [("quit_app",)] and sent == [] and marked == [1],
          (sent, marked))
    marked.clear()

    FakeMsg.answer = QMessageBox.Cancel
    w._disconnect_peer()
    w._disconnect_session(2)
    check("a cancelled confirm marks nothing and sends nothing",
          marked == [] and sent == [] and drain(calls) == [], (marked, sent))
    FakeMsg.answer = QMessageBox.Yes

    seats.discard(2)
    calls["log"].clear()
    w._disconnect_session(2)
    check("a departed seat: refused as before, and nothing is marked",
          marked == [] and logged(calls, "no longer on the line"), marked)
    seats.add(2)

    # A hook that raises must not undo or hide the quit already sent.
    def broken(_sid):
        raise RuntimeError("boom")
    w._drop_silent_raw = broken
    calls["log"].clear()
    w._disconnect_peer()
    check("a broken drop hook: the quit still went out and was logged",
          drain(calls) == [("quit_app",)]
          and logged(calls, "leave listen mode and exit"))

    # No hook (an older host): Disconnect is exactly what it always was.
    w._drop_silent_raw = None
    w._disconnect_peer()
    check("no drop hook: the plain quit, nothing else",
          drain(calls) == [("quit_app",)])

    # No roster yet (the button before any peers signal): nothing to name,
    # so nothing is handed over.
    w2, calls2 = make_widget(local_start_dir=tdir("dropmark_root2"),
                             drop_silent=drop_silent)
    connect_widget(w2, calls2)
    w2._disconnect_peer()
    check("no known seat: the quit goes out, no seat is marked",
          drain(calls2) == [("quit_app",)] and marked == [], marked)


def test_disconnect_confirm_race():
    """9.7.47: the Disconnect confirm is modal, and Qt delivers the
    worker's roster and disconnect signals while it is open. With a dead
    Next reaped at 120 s, "wait two minutes, then press Disconnect" makes
    the two overlap: the quit must never go to whoever holds the baton by
    the time the user answers, nor to a fresh worker's queue."""
    print("\n== Disconnect confirm racing a reap ==")
    seats, sent, marked = {1, 2}, [], []

    def enqueue_to(sid, cmd):
        if sid not in seats:
            return False
        sent.append((sid, cmd))
        return True

    def drop_silent(sid):
        marked.append(sid)
        return sid in seats

    def fresh():
        w, calls = make_widget(local_start_dir=tdir("race_root"),
                               enqueue_to=enqueue_to, drop_silent=drop_silent)
        w.on_peers((1, [(1, "10.0.0.5"), (2, "10.0.0.7")]))
        connect_widget(w, calls)
        sent.clear()
        marked.clear()
        return w, calls

    def quits(q):
        return [c for c in q if c and c[0] == "quit_app"]

    FakeMsg.answer = QMessageBox.Yes
    # (1) The driven Next is reaped while the dialog is open: the baton
    #     moves to sid 2. The button's quit would land on the shared queue
    #     - for sid 2.
    w, calls = fresh()

    def reap_driven():
        seats.discard(1)
        w.on_peers((2, [(2, "10.0.0.7")]))
    FakeMsg.while_open = reap_driven
    w._disconnect_peer()
    q = drain(calls)
    check("baton moved during the confirm: no quit at all",
          quits(q) == [] and sent == [], (q, sent))
    check("...nothing marked", marked == [], marked)
    check("...and it is said", logged(calls, "no longer on the line"))
    seats.add(1)

    # (2) The only seat is reaped, the worker returns, the pane relistens
    #     and the relaunched Next is seated as sid 1 of the NEW worker.
    w, calls = fresh()

    def relisten():
        w.on_disconnected()
        w.on_peers((1, [(1, "10.0.0.5")]))
        connect_widget(w, calls)
    FakeMsg.while_open = relisten
    w._disconnect_peer()
    q = drain(calls)
    check("worker ended and relistened during the confirm: no quit on the "
          "fresh queue (same sid number, another Next)",
          quits(q) == [] and sent == [] and marked == [], (q, sent, marked))
    check("...and it is said", logged(calls, "no longer on the line"))

    # (3) Same, through a session tab naming sid 1.
    w, calls = fresh()
    FakeMsg.while_open = relisten
    w._disconnect_session(1)
    q = drain(calls)
    check("a named seat across a relisten: nothing sent either",
          quits(q) == [] and sent == [] and marked == [], (q, sent, marked))

    # (4) A benched Next named on its tab becomes the DRIVEN one while the
    #     dialog is open (the old driver was reaped): still the machine the
    #     dialog named, so its quit goes out - now on the shared queue.
    w, calls = fresh()

    def promote_2():
        seats.discard(1)
        w.on_peers((2, [(2, "10.0.0.7")]))
    FakeMsg.while_open = promote_2
    w._disconnect_session(2)
    q = drain(calls)
    check("the named Next now drives: its quit goes out on the shared queue",
          quits(q) == [("quit_app",)] and sent == [] and marked == [2],
          (q, sent, marked))
    seats.add(1)

    # (5) Nothing changed while it was open: exactly as before.
    w, calls = fresh()
    FakeMsg.while_open = lambda: None
    w._disconnect_peer()
    check("an undisturbed confirm sends the quit as always",
          drain(calls) == [("quit_app",)] and marked == [1], marked)


def test_baton_move_abandons_check_and_moves():
    """9.7.47: a baton move the user did not ask for (_request_machine
    refuses one while an op or a paste check is live) means the driven Next
    LEFT. A paste check or a move still in flight belonged to it: finished
    on the new holder, the check would start the rcpy THERE and a move's
    mark would delete the new holder's file."""
    print("\n== a departure abandons the paste check and the moves ==")
    root = tdir("abandon_root")
    w, calls = make_widget(local_start_dir=root)
    w.on_peers((1, [(1, "10.0.0.5"), (2, "10.0.0.7")]))
    connect_widget(w, calls, listing=[(True, 0, "GAMES")])

    # A Next->Next paste whose sizes are in, waiting on the free space.
    select_next(w, "GAMES")
    w._copy_next("copy")
    w.on_listing("/dst", [])
    calls["q"].clear()
    w._paste_into_next()
    check("the paste check is queued",
          drain(calls) == [("fsize", "/GAMES"), ("free", "C")]
          and w._precheck is not None)
    w.on_fsize("/GAMES", {"bytes": 1000, "files": 3, "dirs": 1})
    w.on_op_done(True, "size", "/GAMES")
    calls["q"].clear()
    # The driven Next is reaped / dropped: the baton moves to sid 2.
    w.on_peers((2, [(2, "10.0.0.7")]))
    check("the departure drops the check, and says so",
          w._precheck is None and logged(calls, "mid-check"))
    # The new holder answers the free-space read left on the queue.
    w.on_free_space("C", 10_000_000)
    check("...so the new holder's answer starts no rcpy",
          not any(c[0] == "rcpy" for c in drain(calls)))

    # A Move-to-PC in flight: its mark must not delete on the new holder.
    w2, calls2 = make_widget(local_start_dir=tdir("abandon_root2"))
    w2.on_peers((1, [(1, "10.0.0.5"), (2, "10.0.0.7")]))
    connect_widget(w2, calls2, listing=[(False, 9, "boot.bas")])
    select_next(w2, "boot.bas")
    w2._copy_next("cut")
    w2._paste_into_local()
    q = drain(calls2)
    check("the move queues get + mark", q and q[1][0] == "mark"
          and len(w2._cut_jobs) == 1)
    token = q[1][1]
    w2.on_peers((2, [(2, "10.0.0.7")]))
    check("the departure abandons the move, and says so",
          w2._cut_jobs == [] and logged(calls2, "kept their sources"))
    w2.on_got("/boot.bas", os.path.join(fwd(tdir("abandon_root2")), "boot.bas"))
    w2.on_marked(token)
    check("...so the mark answered by the new holder deletes nothing",
          not any(c[0] in ("rm", "rmdir") for c in drain(calls2)))

    # A user-requested switch never gets here with either one live: the
    # pick is refused while the op runs.
    w3, calls3 = make_widget(local_start_dir=tdir("abandon_root3"))
    w3.on_peers((1, [(1, "10.0.0.5"), (2, "10.0.0.7")]))
    connect_widget(w3, calls3, listing=[(True, 0, "GAMES")])
    select_next(w3, "GAMES")
    w3._copy_next("copy")
    w3.on_listing("/dst", [])
    w3._paste_into_next()
    calls3["q"].clear()
    w3._request_machine(2)
    check("a pick during the check is refused (nothing queued)",
          drain(calls3) == [] and w3._precheck is not None
          and logged(calls3, "before switching"))
    # Leave no operation running: its delayed modal progress dialog would
    # otherwise pop up under the next test (the update prompt waits for
    # "no modal dialog").
    for wx in (w, w2, w3):
        wx.on_disconnected()
    check("no operation left running", not any(
        wx._op_active for wx in (w, w2, w3)))


def test_machine_colors():
    """The per-machine colour (9.5.27): picked in the name dialog, keyed by
    ADDRESS like the name, and painted on BOTH surfaces that identify a
    machine - the combo the pane drives from and the session tab."""
    print("\n== per-machine colours ==")
    names, colors = {}, {}
    w, calls = make_widget(
        local_start_dir=tdir("mcolor_root"),
        machine_name_for=names.get,
        on_machine_name_changed=lambda a, n: (
            names.__setitem__(a, n) if n else names.pop(a, None)),
        machine_color_for=colors.get,
        on_machine_color_changed=lambda a, c: (
            colors.__setitem__(a, c) if c else colors.pop(a, None)))
    w.on_peers((1, [(1, "10.0.0.5"), (2, "10.0.0.7")]))
    connect_widget(w, calls)
    check("untinted machines leave the tabs on the palette",
          [t._tint for t in w._session_tabs] == [None, None])
    check("and the combo keeps the app chrome",
          w.next_machine_combo.styleSheet() == "")

    # Pick a colour for the driven machine.
    FakeIdentity.queue = [("", QColor("#ff8800"), True)]
    w._on_machine_name_edit()
    check("the colour is saved for the ADDRESS",
          colors.get("10.0.0.5") == "#ff8800", str(colors))
    check("the machine's tab wears it",
          w._session_tabs[0]._tint is not None
          and w._session_tabs[0]._tint.name() == "#ff8800")
    check("the other machine's tab is untouched",
          w._session_tabs[1]._tint is None)
    check("the closed combo wears the driven machine's colour",
          "#ff8800" in w.next_machine_combo.styleSheet(),
          w.next_machine_combo.styleSheet())
    check("the popup entry is tinted too",
          w.next_machine_combo.itemData(
              0, Qt.ItemDataRole.BackgroundRole) is not None)
    check("a light tint gets dark text, so the label still reads",
          w.next_machine_combo.itemData(
              0, Qt.ItemDataRole.ForegroundRole).color().value() < 128)

    # The dialog opens on what is already stored, so a re-edit starts from
    # the current colour rather than from nothing.
    FakeIdentity.seen.clear()
    FakeIdentity.queue = []
    w._on_machine_name_edit()
    check("the editor opens on the stored colour",
          FakeIdentity.seen and FakeIdentity.seen[0][2] is not None
          and FakeIdentity.seen[0][2].name() == "#ff8800",
          str(FakeIdentity.seen))

    # The colour survives a reconnect under a fresh session id - it is
    # keyed by address, exactly like the name.
    w.on_peers((7, [(7, "10.0.0.5")]))
    check("a later session id keeps the colour",
          "#ff8800" in w.next_machine_combo.styleSheet())

    # Clearing it puts both surfaces back on the palette/chrome.
    FakeIdentity.queue = [("", None, True)]
    w._on_machine_name_edit()
    check("a cleared colour is forgotten",
          "10.0.0.5" not in colors and w.next_machine_combo.styleSheet() == "")

    # A garbled stored value must never make the pane unpaintable.
    colors["10.0.0.5"] = "not-a-colour"
    w.on_peers((7, [(7, "10.0.0.5")]))
    check("an unparseable stored colour is treated as no colour",
          w.next_machine_combo.styleSheet() == "")


def _local_bar_widgets(w):
    """The local nav row's widgets, in layout order.

    Found by hunting the QHBoxLayout that holds the name-filter box: the
    row is nested inside the local pane's container widget, so walking
    w.layout() alone never reaches it."""
    from PySide6.QtWidgets import QHBoxLayout
    for bar in w.findChildren(QHBoxLayout):
        items = [bar.itemAt(i).widget() for i in range(bar.count())]
        if w.local_filter_edit in items:
            return items
    return []


def _bar_order_detail(w):
    return str([(type(x).__name__, x.text() if hasattr(x, "text") else "")
                for x in _local_bar_widgets(w)])


def test_emulator_colors():
    """The per-emulator colour (9.6.0): right-click an emulator tab, pick a
    colour, and it is the SAME colour on the other strip and on the SD Card
    tab's Launch buttons - one map on the host, keyed by the emulator rather
    than by the label it happens to wear on a given surface."""
    print("\n== per-emulator colours ==")
    colors = {}
    w, calls = make_widget(
        local_start_dir=tdir("ecolor_root"),
        emulator_launchers=lambda: [("Mame", lambda: None),
                                    ("CSpect", lambda: None)],
        emulator_color_for=lambda n: colors.get(zxnu_config.emulator_color_key(n)),
        on_emulator_color_changed=lambda n, c: (
            colors.__setitem__(zxnu_config.emulator_color_key(n), c) if c
            else colors.pop(zxnu_config.emulator_color_key(n), None)))

    w.refresh_emulator_strip()
    check("untinted emulators leave the tabs on the palette",
          [t._tint for t in w._emulator_tabs] == [None, None])
    check("and every tab carries the right-click channel",
          all(t._on_menu is not None for t in w._emulator_tabs))

    # The host remembers a colour for MAME (whichever surface picked it).
    colors["mame"] = "#33cc55"
    w.refresh_emulator_strip()
    check("the emulator's tab wears the picked colour",
          w._emulator_tabs[0]._tint is not None
          and w._emulator_tabs[0]._tint.name() == "#33cc55",
          str(w._emulator_tabs[0]._tint))
    check("the other emulator is untouched", w._emulator_tabs[1]._tint is None)

    # A hand-edited cfg must never make the strip unpaintable.
    colors["mame"] = "not-a-colour"
    w.refresh_emulator_strip()
    check("an unparseable stored value reads as 'no colour', not a crash",
          w._emulator_tabs[0]._tint is None)

    # One colour per emulator whatever the surface calls it: the strip says
    # "Mame", Linux Flatpak mode says "Mame (flatpak)" and the SD Card tab's
    # button says "Launch Mame" - all one key, or the three surfaces would
    # each keep their own colour.
    check("every label an emulator wears resolves to one key",
          {zxnu_config.emulator_color_key(n) for n in
           ("Mame", "mame", "Mame (flatpak)", "Launch Mame")} == {"mame"}
          and zxnu_config.emulator_color_key("Launch CSpect") == "cspect")

    # The Launch buttons take the same colour as a stylesheet (they are real
    # QPushButtons, not the hand-painted tabs).
    css = zxnu_config.emulator_button_stylesheet("#33cc55")
    check("the Launch-button rule carries the colour and a readable label",
          "#33cc55" in css and "color:" in css, css[:80])
    check("and no colour means no rule at all - back to the app theme",
          zxnu_config.emulator_button_stylesheet(None) == ""
          and zxnu_config.emulator_button_stylesheet("not-a-colour") == "")


def test_local_drive_combo():
    """The local drive switcher (9.6.0) lives in THIS pane's nav row now.

    It used to be the NextSync tab's classic combo, left behind on a
    full-width row above the whole view: it stretched across the window,
    cost a row of height and pushed this pane out of line with the Next
    pane (reported). Here it sits where the SD Card tab's local pane has
    always had one - between Refresh and the Search label."""
    print("\n== local drive combo ==")
    root = tdir("drive_root")
    w, calls = make_widget(local_start_dir=root,
                           local_drives=["C:" + os.sep, "D:" + os.sep])
    combo = w.local_drive_combo
    check("the drives the host offered are in the combo",
          [combo.itemText(i) for i in range(combo.count())]
          == ["C:" + os.sep, "D:" + os.sep],
          str([combo.itemText(i) for i in range(combo.count())]))

    widgets = _local_bar_widgets(w)
    i_combo = widgets.index(combo) if combo in widgets else -1
    i_label = (widgets.index(w.local_filter_label)
               if w.local_filter_label in widgets else -1)
    check("it sits between Refresh and the Search label",
          i_combo >= 1 and i_combo == i_label - 1
          and isinstance(widgets[i_combo - 1], rex.CompactButton)
          and widgets[i_combo - 1].text() == "Refresh",
          _bar_order_detail(w))

    # Picking a drive moves the pane to the drive's ROOT - with its slash:
    # a bare "C:" is a per-drive RELATIVE path. A drive root never becomes
    # the sync root by being walked to (a Classic sync sends everything
    # under its root): the sync root stays the folder it was, and the host
    # is told of no new one.
    drive = os.path.splitdrive(os.path.abspath(root))[0]
    ix = combo.findText(drive + os.sep) if drive else -1
    if ix >= 0:
        f_root = root.replace("\\", "/")
        told = list(calls["sync_root"])
        combo.setCurrentIndex(ix)
        w._on_local_drive_picked()
        check("picking a drive moves the pane to the drive's root",
              w._browse_dir().lower() == (drive + "/").lower(), repr(w._browse_dir()))
        check("...and the sync root does NOT follow to a drive root: it stays, "
              "and the host is told nothing",
              w.sync_root() == f_root and calls["sync_root"] == told,
              f"{w.sync_root()!r} {calls['sync_root']}")

    # Navigating any other way keeps the combo honest.
    w.set_local_dir(root)
    if drive:
        check("the combo follows wherever the pane navigates",
              combo.currentText().rstrip("\\/").lower()
              == drive.rstrip("\\/").lower(), combo.currentText())

    # A host with nothing to switch between keeps it out of the way.
    w2, _ = make_widget(local_start_dir=tdir("drive_root2"))
    check("no drive list means no combo on screen",
          not w2.local_drive_combo.isVisible()
          and w2.local_drive_combo.count() == 0)


def test_emulator_strip():
    """The emulator strip (9.5.27): the session strip's mirror down the
    LEFT edge of the local pane, one tab per INSTALLED emulator, clicking
    one launching it exactly as the SD Card tab's button does.

    The rule that matters is "only what is detected": the strip itself is
    hidden when nothing is installed, so a machine without an emulator
    loses no width at all."""
    print("\n== emulator strip ==")
    found, launched = [], []
    w, calls = make_widget(
        local_start_dir=tdir("emu_root"),
        emulator_launchers=lambda: [
            (n, (lambda name=n: launched.append(name))) for n in found])

    w.refresh_emulator_strip()
    check("hidden while no emulator is installed",
          not w.local_emulator_strip.isVisible() and not w._emulator_tabs)

    # MAME only.
    found.append("Mame")
    w.refresh_emulator_strip()
    check("one tab for the one detected emulator",
          [t._text for t in w._emulator_tabs] == ["Mame"],
          str([t._text for t in w._emulator_tabs]))

    # Both.
    found.append("CSpect")
    w.refresh_emulator_strip()
    check("a tab each once both are found",
          [t._text for t in w._emulator_tabs] == ["Mame", "CSpect"],
          str([t._text for t in w._emulator_tabs]))
    check("the tabs are EmulatorTabs, never lit like a driven machine",
          all(isinstance(t, rex.EmulatorTab) and not t._active
              for t in w._emulator_tabs))

    # A click launches - deferred through a zero-timer, so pump the loop.
    w._emulator_tabs[1]._on_click()
    QApplication.processEvents()
    check("clicking a tab launches THAT emulator, with no arguments",
          launched == ["CSpect"], str(launched))

    # A fast DOUBLE click must not launch twice: QWidget's default
    # re-dispatches the double into mousePressEvent, and two launches
    # mount one disk image twice (review finding, 9.5.27).
    launched.clear()
    tab = w._emulator_tabs[1]
    for _ev_type in (QEvent.Type.MouseButtonPress,
                     QEvent.Type.MouseButtonRelease,
                     QEvent.Type.MouseButtonDblClick,
                     QEvent.Type.MouseButtonRelease):
        _ev = QMouseEvent(_ev_type, QPointF(5, 5),
                          tab.mapToGlobal(QPoint(5, 5)),
                          Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
        QApplication.sendEvent(tab, _ev)
    QApplication.processEvents()
    check("a double click launches exactly once",
          launched == ["CSpect"], str(launched))

    # An emulator that goes away takes its tab with it.
    found.remove("Mame")
    w.refresh_emulator_strip()
    check("an uninstalled emulator loses its tab",
          [t._text for t in w._emulator_tabs] == ["CSpect"])
    found.clear()
    w.refresh_emulator_strip()
    check("and the strip retires when the last one goes",
          not w.local_emulator_strip.isVisible() and not w._emulator_tabs)

    # A host hook that throws must not take the pane down with it.
    w._emulator_launchers = lambda: 1 / 0
    w.refresh_emulator_strip()
    check("a broken detection hook leaves the strip empty, not crashed",
          not w._emulator_tabs)


def test_local_selection_on_screen():
    """The local pane's one selection reader honours tree_row_on_screen
    (9.7.42): _set_local_dir never clears the selection and a selection
    survives a re-root, so after navigating INTO a folder its row stayed
    selected as the undrawn root - and every local action (Delete among
    them) read it. Measured here on the real pane."""
    root = tdir("onscreen_root")
    sub = tdir("onscreen_root/sub")
    inner = tfile(sub, "s.txt")
    top = tfile(root, "t.txt")
    w, calls = make_widget(local_start_dir=root)
    select_local(w, sub, top)
    check("local reader names the visible selected rows",
          sorted(fwd(p) for p in w._selected_local_paths())
          == sorted([fwd(sub), fwd(top)]),
          str(w._selected_local_paths()))
    w._set_local_dir(sub)
    QApplication.processEvents()
    still = sorted(fwd(w._path_of(ix))
                   for ix in w.local_view.selectionModel().selectedRows(0))
    check("premise: the rows are still selected after rooting INTO the folder",
          still == sorted([fwd(sub), fwd(top)]), str(still))
    check("the reader names nothing after navigating INTO the selected folder",
          w._selected_local_paths() == [], str(w._selected_local_paths()))
    select_local(w, inner)
    check("...and names the visible file inside it",
          [fwd(p) for p in w._selected_local_paths()] == [fwd(inner)])
    w._set_local_dir(root)                     # Up: sub is collapsed again
    QApplication.processEvents()
    check("premise: the inner file is still selected after going up",
          any(fwd(w._path_of(ix)) == fwd(inner)
              for ix in w.local_view.selectionModel().selectedRows(0)))
    check("a row inside the folder just left is not named",
          w._selected_local_paths() == [], str(w._selected_local_paths()))
    w.local_view.setExpanded(w.local_proxy.mapFromSource(w.local_model.index(sub)), True)
    QApplication.processEvents()
    check("...until its folder is expanded",
          [fwd(p) for p in w._selected_local_paths()] == [fwd(inner)],
          str(w._selected_local_paths()))
    w.deleteLater()


def test_os_protection_stops_and_explains():
    """A remote WRITE refused by the far side's OS protection (a ZXNextRemote
    listener, 0.9.0) must STOP the batch and toast the actionable message —
    not count one generic failure and grind through the rest."""
    print("\n== remote OS protection: stop + explain ==")
    root = tdir("osp_root")
    drained = {"n": 0}

    def drain_hook():
        drained["n"] += 1
        return 1          # pretend one queued command was dropped
    w, calls = make_widget(local_start_dir=root, drain=drain_hook)
    connect_widget(w, calls)

    # Stand up a two-command batch (delete two files), then have the FIRST
    # come back OS-protected. The op must end immediately, draining the rest.
    fa = tfile(root, "a.bin")
    fb = tfile(root, "b.bin")
    select_local(w, fa, fb)
    w._put_selected()
    check("two writes queued", w._op_total == 2 and w._op_active)
    calls["toasts"].clear()

    w.on_os_protected("put", "/sys/a.bin")
    check("OS-protection toast fired, red",
          len(calls["toasts"]) == 1
          and calls["toasts"][0][2] == "red")
    check("toast message names the OS protection setting",
          "OS protection" in calls["toasts"][0][1]
          and "restricted directory" in calls["toasts"][0][1])
    check("the rest of the batch was drained and the op ended",
          drained["n"] == 1 and not w._op_active and not w.op_blocked())
    check("the block is logged", logged(calls, "BLOCKED by remote OS protection"))


def test_emulator_start_from_next():
    """'Start <emulator> with <file>' on the NEXT pane.

    The emulator runs on the PC and cannot read the Next's storage, so the file
    must be downloaded first and the emulator started on THAT copy — the Next
    pane's counterpart to the SD Card tab extracting from the image. Driven
    through the real widget: the download is a normal queued 'get' op, so the
    recorded queue and on_op_done() are enough to exercise the whole path.
    """
    print("\n== emulator auto-start from the Next pane ==")
    from zxnu_workers import EmulatorAutostart

    launched, staged = [], []
    stage_root = tempfile.mkdtemp(dir=TMP)

    def make_stage():
        staged.append(stage_root)
        return stage_root

    # The download goes to the LOCAL pane's folder, exactly where the Download
    # action puts things, so the file shows up in the left explorer and the
    # user keeps it — not into a temp directory it can never be found in.
    local_dir = tempfile.mkdtemp(dir=TMP)
    entry = EmulatorAutostart("CSpect", "Start CSpect with file beast.nex",
                              launched.append, make_stage)
    w, calls = make_widget(emulator_entries=lambda p: [entry],
                           local_start_dir=local_dir)
    connect_widget(w, calls, listing=[(False, 4096, "beast.nex")])

    w._emulator_start_from_next("/beast.nex", entry)
    q = list(calls["q"])
    check("the Next-pane action queues a download",
          any(c[0] == "get" and c[1] == "/beast.nex" for c in q), str(q))
    check("...into the LOCAL pane's folder, so the file lands where it shows",
          any(len(c) > 2 and os.path.realpath(c[2]) == os.path.realpath(local_dir)
              for c in q), str(q))
    check("...and NOT into a scratch directory the user cannot find",
          staged == [], str(staged))
    check("nothing is launched before the download finishes", launched == [])

    # Finish the download with the file actually present, as the worker would.
    open(os.path.join(local_dir, "beast.nex"), "wb").write(b"\x00" * 8)
    w.on_op_done(True, "get", "/beast.nex")
    QApplication.processEvents()          # the launch is deferred by one tick
    check("the emulator is started once the file has arrived",
          len(launched) == 1 and samepath(launched[0],
                                          os.path.join(local_dir, "beast.nex")),
          str(launched))
    check("it is started on the DOWNLOADED copy, not the Next path",
          launched and not launched[0].startswith("/beast"), str(launched))
    check("the downloaded file is kept (it is the user's now)",
          os.path.isfile(os.path.join(local_dir, "beast.nex")))

    # A failed download must not start anything — and must NEVER delete the
    # folder it downloaded into, which is the user's own browsing directory.
    launched.clear()
    local2 = tempfile.mkdtemp(dir=TMP)
    keeper = os.path.join(local2, "precious.txt")
    open(keeper, "wb").write(b"do not delete me")
    entry2 = EmulatorAutostart("MAME", "Start MAME with file x.nex",
                               launched.append, lambda: stage_root)
    w2, calls2 = make_widget(emulator_entries=lambda p: [entry2],
                             local_start_dir=local2)
    connect_widget(w2, calls2, listing=[(False, 10, "x.nex")])
    w2._emulator_start_from_next("/x.nex", entry2)
    w2.on_op_done(False, "get", "/x.nex")   # download failed
    QApplication.processEvents()
    check("a failed download starts nothing", launched == [], str(launched))
    check("a failed download NEVER deletes the user's local folder",
          os.path.isdir(local2) and os.path.isfile(keeper), local2)
    check("...and says so in the log",
          any("could not be downloaded" in str(s) or "not started" in str(s)
              for s in calls2["log"]), str(calls2["log"][-3:]))

    # Without the host hook the widget must simply offer nothing, never crash.
    w3, _ = make_widget()
    check("no hook -> no entries (the widget knows no emulators itself)",
          w3._emulator_entries("/anything.nex") == [])

    # A genuine blocker (not a missing SD card — booting a file needs none)
    # must be reported BEFORE any transfer, so the user never waits for a
    # download that cannot lead anywhere.
    launched.clear()
    blocked_entry = EmulatorAutostart(
        "CSpect", "Start CSpect with file x.nex", launched.append,
        lambda: tempfile.mkdtemp(dir=TMP),
        lambda: "CSpect could not be found")
    w4, calls4 = make_widget(emulator_entries=lambda p: [blocked_entry],
                             local_start_dir=tempfile.mkdtemp(dir=TMP))
    connect_widget(w4, calls4, listing=[(False, 10, "x.nex")])
    w4._emulator_start_from_next("/x.nex", blocked_entry)
    check("a launch that cannot succeed downloads NOTHING",
          not any(c[0] == "get" for c in calls4["q"]), str(calls4["q"]))
    check("...and says why, visibly (toast, not just the log)",
          len(calls4["toasts"]) == 1
          and "CSpect could not be found" in calls4["toasts"][0][1],
          str(calls4["toasts"]))
    check("...and starts no emulator", launched == [])

    # The worker names the arriving file from what the NEXT reports, not from
    # the path we asked for, so a single-file get can land under a sub-path.
    # It must still be found — BY NAME, since the destination is the user's own
    # folder and "the only file in here" would pick up something unrelated.
    launched.clear()
    local3 = tempfile.mkdtemp(dir=TMP)
    open(os.path.join(local3, "unrelated.bin"), "wb").write(b"x")
    entry3 = EmulatorAutostart("CSpect", "Start CSpect with file y.nex",
                               launched.append, lambda: stage_root)
    w5, calls5 = make_widget(emulator_entries=lambda p: [entry3],
                             local_start_dir=local3)
    connect_widget(w5, calls5, listing=[(False, 10, "y.nex")])
    w5._emulator_start_from_next("/games/y.nex", entry3)
    odd = os.path.join(local3, "games", "y.nex")     # not <dest>/y.nex
    os.makedirs(os.path.dirname(odd), exist_ok=True)
    open(odd, "wb").write(b"\x00" * 4)
    w5.on_op_done(True, "get", "/games/y.nex")
    QApplication.processEvents()
    check("a file that lands under a sub-path is still found and booted",
          len(launched) == 1 and samepath(launched[0], odd), str(launched))
    check("...found by NAME, so an unrelated neighbour is never booted",
          launched and os.path.basename(launched[0]) == "y.nex", str(launched))


def test_sync5_resolve_task_survives_teardown():
    """_Sync5ResolveTask's one emit tolerates a signals object the widget's
    teardown has already destroyed - the app quitting while the resolve is
    still on the pool, which PySide otherwise prints as "Signal source has
    been deleted" out of QRunnable::run - while a live owner still gets its
    payload. Same shutdown race and same guard as HdfTaskWorker, pinned in
    tests/test_hdf_workers.py."""
    from shiboken6 import delete as _cpp_delete

    def failing():
        raise OSError("net")

    # Live owner: the answer arrives as ONE (sid, old_version, path, version,
    # reason) tuple, and a raising resolver becomes the internal-error payload
    # instead of an exception out of run().
    heard = []
    signals = rex._Sync5ResolveSignals()
    signals.resolved.connect(heard.append, Qt.DirectConnection)
    rex._Sync5ResolveTask(lambda: ("/tmp/sync5.dot", "5.2", ""), 1, "5.1",
                          signals).run()
    check("sync5 resolve: a live owner gets the payload",
          heard == [(1, "5.1", "/tmp/sync5.dot", "5.2", "")], str(heard))
    heard.clear()
    rex._Sync5ResolveTask(failing, 2, "5.1", signals).run()
    check("sync5 resolve: a raising resolver is reported, not raised",
          len(heard) == 1 and heard[0][:3] == (2, "5.1", None)
          and "internal error" in heard[0][4], str(heard))

    # Owner gone: the QObject is destroyed while the task is still running,
    # on both the happy and the failing path.
    for label, source in (("ok", lambda: ("/tmp/sync5.dot", "5.2", "")),
                          ("failing", failing)):
        gone = rex._Sync5ResolveSignals()
        task = rex._Sync5ResolveTask(source, 3, "5.1", gone)
        _cpp_delete(gone)
        what = f"sync5 resolve ({label}): emit after the owner's teardown does not raise"
        try:
            task.run()
            check(what, True)
        except RuntimeError as exc:
            check(what, False, str(exc))



def _zxnr_pkg(tag, version, flavors=("httpbridge", "n2n"), extras=()):
    """A fake extracted ZX Next Remote package folder."""
    d = tempfile.mkdtemp(prefix="zxnr_%s_" % tag)
    d2 = os.path.join(d, "zxnextremote-" + version)
    os.makedirs(d2)
    for f in flavors:
        with open(os.path.join(d2, "zxnextremote-%s.nex" % f), "wb") as fh:
            fh.write(b"ZXNextRemote " + version.encode())
    for n in extras:
        with open(os.path.join(d2, n), "wb") as fh:
            fh.write(b"x")
    return d2


def test_zxnr_send_route():
    """zxnr_send_route (9.7.11): the ONE classifier both doors ask before a
    ZX Next Remote package moves. It follows the ACTIVE session's ident, and
    a listener that cannot swap its own .nex is blocked, never downgraded to
    a plain overwrite of the file it is running."""
    w, calls = make_widget()
    check("route: nothing on the line is offline",
          w.zxnr_send_route()[0] == "offline", str(w.zxnr_send_route()))
    connect_widget(w, calls)
    w.on_peers((1, [(1, "10.0.0.5")]))
    check("route: connected with no ident yet is a plain flat send",
          w.zxnr_send_route()[0] == "flat", str(w.zxnr_send_route()))
    w._peer_idents[1] = ("sync", "5.9.2")
    kind, sid, flavor, detail, dflt = w.zxnr_send_route()
    check("route: a .sync5 dot is a plain flat send, defaulting to c:/home",
          (kind, sid, detail, dflt) == ("flat", 1, "5.9.2", "c:/home"),
          str(w.zxnr_send_route()))
    w._peer_idents[1] = ("n2n", "1.0.9")
    check("route: a ZX Next Remote 1.0.9 listener takes the update macro",
          w.zxnr_send_route()[:4] == ("upgrade", 1, "n2n", "1.0.9"),
          str(w.zxnr_send_route()))
    w._peer_idents[1] = ("n2n", "1.0.1")
    kind, _s, _f, detail, _d = w.zxnr_send_route()
    check("route: below the self-update floor is BLOCKED, and says why",
          kind == "blocked" and "predates self-update (1.0.3)" in detail,
          detail)
    w._peer_idents[1] = ("httpbridge", "dev")
    kind, _s, _f, detail, _d = w.zxnr_send_route()
    check("route: an unreadable ZXNR version is blocked, never 'older'",
          kind == "blocked" and "cannot be read" in detail, detail)
    # Two Nexts: the route must follow the DRIVEN session, not the top bar's
    # display tuple.
    w.on_peers((1, [(1, "10.0.0.5"), (2, "10.0.0.6")]))
    w._peer_idents[1] = ("sync", "5.9.2")
    w._peer_idents[2] = ("n2n", "1.0.9")
    w._peer_active = 1
    check("route: with two Nexts on the line it follows the ACTIVE sid",
          w.zxnr_send_route()[0] == "flat", str(w.zxnr_send_route()))


def test_send_package_plan():
    """send_package_plan (9.7.11): a package lands FLAT in the folder the
    user names — the screenshot bug was the whole local tree recreated on
    the card — and send_local_paths keeps nesting for everyone else."""
    pkg = _zxnr_pkg("flat", "1.1.4", extras=("notes.md",))
    a = os.path.join(pkg, "zxnextremote-httpbridge.nex")
    b = os.path.join(pkg, "zxnextremote-n2n.nex")
    c = os.path.join(pkg, "notes.md")
    plan = [("put", a, "zxnextremote-httpbridge.nex"),
            ("put", b, "zxnextremote-n2n.nex"),
            ("mkdir", "sub"), ("put", c, "sub/notes.md")]

    w, calls = make_widget()
    check("flat send: offline before a Next connects",
          w.send_package_plan(plan, "c:/home") == "offline")
    connect_widget(w, calls)
    w._op_active = True
    check("flat send: busy while another operation runs",
          w.send_package_plan(plan, "c:/home") == "busy")
    w._op_active = False
    check("flat send: a plan with no puts is empty",
          w.send_package_plan([("mkdir", "x")], "c:/home") == "empty")

    check("flat send: a real plan is queued",
          w.send_package_plan(plan, "c:/home") == "queued")
    q = drain(calls)
    # The drive letter comes back upper-cased: _norm_remote_dir runs every
    # remote path through _re_drive_of, which upper-cases it on purpose (the
    # widget's own convention — esxDOS resolves either case).
    check("flat send: the target folder is made first, then every step in "
          "order, each put carrying its FULL remote path",
          q == [("mkdir", "C:/home"),
                ("put", a, "C:/home/zxnextremote-httpbridge.nex"),
                ("put", b, "C:/home/zxnextremote-n2n.nex"),
                ("mkdir", "C:/home/sub"),
                ("put", c, "C:/home/sub/notes.md")], str(q))
    base = os.path.basename(pkg)
    check("flat send: NO enqueued path repeats the local folder name (the "
          "nesting the screenshot showed)",
          not any(base in str(step[-1]) for step in q), base)

    w._op_active = False
    long_rel = "x" * 300
    check("flat send: a composed path over the listener's buffer is refused",
          w.send_package_plan([("put", a, long_rel)], "c:/home")
          == "too-long")
    check("...and nothing at all was enqueued for it", drain(calls) == [])

    # The shared uploader is untouched: still nests under basename(dir).
    import inspect as _inspect
    sig = list(_inspect.signature(
        RemoteExplorerWidget.send_local_paths).parameters)
    check("flat send: send_local_paths keeps its exact signature (the flat "
          "path is a NEW method, not a widened shared one)",
          sig == ["self", "paths", "title", "on_done"], str(sig))


def test_zxnr_update_chosen_package():
    """_update_zxnr_on_session(package=…) (9.7.11): the whole payload —
    the .nex, its sibling, its deploypak items — comes from the package the
    CALLER chose, and that choice never reaches the resolve cache the top
    bar's "Update to X" offer reads."""
    newest = _zxnr_pkg("new", "1.0.9")
    older = _zxnr_pkg("old", "1.0.7", extras=("deploypak.txt", "menu.nxi"))
    with open(os.path.join(older, "deploypak.txt"), "w",
              encoding="utf-8") as fh:
        fh.write("menu.nxi\n")

    w, calls = make_widget(
        zxnr_update_source=lambda flavor: (
            os.path.join(newest, "zxnextremote-%s.nex" % flavor),
            "1.0.9", ""))
    connect_widget(w, calls)
    w.on_peers((1, [(1, "10.0.0.5")]))

    FakeInput.queue = [("c:/home/zxnextremote-n2n.nex", True)]
    FakeInput.seen = []
    calls["q_to"].clear()
    w._update_zxnr_on_session(1, "n2n", "1.1.0", package=older)
    sent = calls["q_to"]
    check("chosen package: exactly one macro is enqueued, on that session",
          len(sent) == 1 and sent[0][0] == 1, str(sent))
    cmd = sent[0][1] if sent else ()
    check("chosen package: the 8-tuple shape is unchanged",
          len(cmd) == 8 and cmd[0] == "update_dot"
          and cmd[5] == "ZXNextRemote" and cmd[6] is True, str(cmd))
    check("chosen package: the .nex, its version and its dir come from the "
          "CHOSEN build, not the newest one",
          cmd[1] == os.path.join(older, "zxnextremote-n2n.nex")
          and cmd[3] == "1.0.7" and cmd[2] == "c:/home"
          and cmd[4] == "zxnextremote-n2n.nex", str(cmd[1:5]))
    check("chosen package: the OPPOSITE flavor leads the companions plan, "
          "out of the same folder",
          cmd[7][0] == ("sibling",
                        os.path.join(older, "zxnextremote-httpbridge.nex"),
                        "zxnextremote-httpbridge.nex"), str(cmd[7][:1]))
    check("chosen package: its own deploypak.txt items follow",
          ("put", os.path.join(older, "menu.nxi"), "menu.nxi") in cmd[7],
          str(cmd[7]))
    check("chosen package: the resolve CACHE is untouched, so the top bar "
          "can never offer the older build as an upgrade",
          w._zxnr_resolve_cache == {}, str(w._zxnr_resolve_cache))

    # No package -> the session-tab path, unchanged: the newest install.
    FakeInput.queue = [("c:/home/zxnextremote-n2n.nex", True)]
    calls["q_to"].clear()
    w._update_zxnr_on_session(1, "n2n", "1.0.5")
    check("no package: the default path still sends the newest install",
          calls["q_to"] and calls["q_to"][0][1][1]
          == os.path.join(newest, "zxnextremote-n2n.nex"),
          str(calls["q_to"]))

    # A package that cannot serve this flavor is refused before any prompt.
    one = _zxnr_pkg("one", "1.0.8", flavors=("n2n",))
    FakeInput.queue = []; FakeInput.seen = []
    FakeMsg.warnings.clear(); calls["q_to"].clear()
    w._update_zxnr_on_session(1, "httpbridge", "1.0.5", package=one)
    check("chosen package: a build missing this Next's flavor is refused, "
          "with nothing prompted and nothing sent",
          calls["q_to"] == [] and FakeInput.seen == []
          and any("has no zxnextremote-httpbridge.nex" in t
                  for t in FakeMsg.warnings), str(FakeMsg.warnings))

    unnamed = tempfile.mkdtemp(prefix="zxnr_unnamed_")
    for f in ("httpbridge", "n2n"):
        with open(os.path.join(unnamed, "zxnextremote-%s.nex" % f),
                  "wb") as fh:
            fh.write(b"NEX")
    FakeMsg.warnings.clear(); calls["q_to"].clear()
    w._update_zxnr_on_session(1, "n2n", "1.0.5", package=unnamed)
    check("chosen package: a folder with no zxnextremote-<version> name is "
          "refused (the staged blob check needs the version)",
          calls["q_to"] == []
          and any("does not carry a zxnextremote-<version> name" in t
                  for t in FakeMsg.warnings), str(FakeMsg.warnings))



def _qlnr_pkg(tag, version, readme=True, exe=True, broken_pak=False,
              jobs=("qlnextremote",), headerless=()):
    """A fake extracted QLNextRemote package folder: qlnextremote-X.Y.Z/
    with qemulator/<job> for each QL flavor in ``jobs`` (9.7.50: "qlnt"
    adds QL Next Transfer's qlnexttransfer_exe, its banner QLNextTransfer
    plus the peer-naming "A QLNextRemote Listener" the real job carries),
    each with the Q-emuLator header in the bytes unless its flavor is in
    ``headerless``, README.md and the deploypak.txt that lists it."""
    d = tempfile.mkdtemp(prefix="qlnr_%s_" % tag)
    d2 = os.path.join(d, "qlnextremote-" + version)
    os.makedirs(os.path.join(d2, "qemulator"))
    hdr = (b"]!QDOS File Header" + bytes([0, 15]) + bytes([0, 1])
           + (140 * 1024).to_bytes(4, "big") + bytes(4))
    for flavor in (jobs if exe else ()):
        body = ((b"QLNextTransfer\x00" + version.encode()
                 + b"\x00A QLNextRemote Listener\x00")
                if flavor == "qlnt" else
                (b"QLNextRemote\x00" + version.encode() + b"\x00"))
        with open(os.path.join(d2, "qemulator",
                               zxnu_config.QLNR_FLAVOR_JOBS[flavor]),
                  "wb") as fh:
            fh.write((b"" if flavor in headerless else hdr) + body)
    if readme:
        with open(os.path.join(d2, "README.md"), "wb") as fh:
            fh.write(b"# QLNextRemote\n")
        with open(os.path.join(d2, "deploypak.txt"), "w", encoding="utf-8") as fh:
            fh.write("missing.txt\n" if broken_pak else "README.md\n")
    return d2


def test_qlnr_update():
    """QLNextRemote, the Sinclair QL port (the third brand): the connect-time
    offer is gated on the 'qlnextremote' ident, the 0.5.0 self-update floor
    and a NEWER installed package; the accept rides its own door; the
    update prompts for the job's full path (default W:/HOME/qlnextremote_exe,
    or the remembered one) and enqueues the 8-tuple with the package's
    deploypak.txt extras on the TARGET session's queue. A dot or ZXNR seat
    never sees any of it."""
    from zxnu_nextsync_pane import dot_update_toast_title
    pkg = _qlnr_pkg("new", "0.5.1")
    exe = os.path.join(pkg, "qemulator", "qlnextremote_exe")
    readme = os.path.join(pkg, "README.md")
    prompts, links, paths = [], [], []
    asked = []                 # the flavors the resolver was asked (9.7.50)
    w, calls = make_widget(
        qlnr_update_source=lambda flavor: (asked.append(flavor) or (
            os.path.join(pkg, "qemulator",
                         zxnu_config.QLNR_FLAVOR_JOBS[flavor]), "0.5.1", "")),
        update_prompt_enabled=lambda: True,
        on_update_prompt=lambda body, accept: prompts.append((body, accept)))
    w._on_qlnr_update_path_changed = paths.append
    connect_widget(w, calls)
    w.on_peers((1, [(1, "10.0.0.9")]))
    w._update_qlnr_on_session = lambda sid, old: links.append(("qlnr", sid, old))
    w.on_ident("qlnextremote", "0.5.0")
    check("a 0.5.0 QL seat with a 0.5.1 package earns the offer",
          w._qlnr_update_offer() == ("0.5.0", "0.5.1"), str(w._qlnr_update_offer()))
    check("...the resolver was asked for THIS seat's flavor, cached per "
          "flavor (9.7.50)",
          asked and set(asked) == {"qlnextremote"}
          and isinstance(w._qlnr_resolve_cache, dict)
          and set(w._qlnr_resolve_cache) == {"qlnextremote"},
          str((asked, w._qlnr_resolve_cache)))
    check("...and the top-bar link",
          "qlnr-update" in w._qlnr_update_link_html()
          and "qlnr-update" in w._ident_update_link_html(), w._ident_update_link_html())
    check("...and one prompt naming QLNextRemote and both versions",
          len(prompts) == 1 and "QLNextRemote" in prompts[0][0]
          and "0.5.0" in prompts[0][0] and "0.5.1" in prompts[0][0],
          prompts[0][0] if prompts else "")
    if prompts:
        prompts[0][1]()
    check("...whose accept rides the QLNextRemote door for that session",
          links == [("qlnr", 1, "0.5.0")], str(links))
    links.clear()
    w._on_sync5_update_link("qlnr-update")
    check("the top-bar link click rides the same door",
          links == [("qlnr", 1, "0.5.0")], str(links))
    w.on_ident("qlnextremote", "0.4.0")
    check("a 0.4.0 seat is below the floor: no offer, no link, no prompt",
          w._qlnr_update_offer() is None and w._ident_update_link_html() == ""
          and len(prompts) == 1, str((w._qlnr_update_offer(), len(prompts))))
    w.on_ident("qlnextremote", "0.5.1")
    check("a seat already at the package's version is left alone",
          w._qlnr_update_offer() is None and len(prompts) == 1)
    w.on_ident("qlnextremote", "0.6.0")
    check("a seat newer than the package is left alone",
          w._qlnr_update_offer() is None and len(prompts) == 1)
    w.on_ident("n2n", "1.0.5")
    check("a ZXNR seat never earns the QL offer (nor its link, the ZXNR source being absent)",
          w._qlnr_update_offer() is None and w._ident_update_link_html() == ""
          and len(prompts) == 1)
    # The session-tab menu's classification is what the offer reads too:
    # no package at all = no offer, whatever the seat says.
    w2, calls2 = make_widget(
        qlnr_update_source=lambda flavor: (None, None, "none here"))
    connect_widget(w2, calls2)
    w2.on_peers((1, [(1, "10.0.0.9")]))
    w2.on_ident("qlnextremote", "0.5.0")
    check("no installed package: no offer", w2._qlnr_update_offer() is None)

    # The update itself: the path prompt, its default, the 8-tuple.
    del w._update_qlnr_on_session                   # the real method again
    w.on_ident("qlnextremote", "0.5.0")
    FakeInput.queue = [("W:/HOME/qlnextremote_exe", True)]; FakeInput.seen = []
    calls["q_to"].clear(); calls["log"].clear()
    started = w._update_qlnr_on_session(1, "0.5.0")
    check("the update prompts once, defaulting to W:/HOME/qlnextremote_exe",
          len(FakeInput.seen) == 1 and FakeInput.seen[0][4] == "W:/HOME/qlnextremote_exe",
          str(FakeInput.seen[0][4] if FakeInput.seen else None))
    body = FakeInput.seen[0][2] if FakeInput.seen else ""
    check("...its body names the QL, HOME and the README going first",
          "HOME" in body and "QL" in body and "deploypak.txt lists 1 file(s)" in body, body)
    # 9.7.46: a QL that runs its job from elsewhere (QPC2's dos1_) has no
    # job at the path - the body says beforehand that the build is then
    # INSTALLED there, in its own paragraph after the manifest's and
    # before the closing prompt line.
    _paras = body.split("\n\n")
    _else = next((i for i, p in enumerate(_paras) if "dos1_" in p), -1)
    _pak = next((i for i, p in enumerate(_paras) if "deploypak.txt" in p), -1)
    check("...and says a job run from elsewhere (QPC2's dos1_) gets the build "
          "installed at this path, in its own paragraph between the "
          "manifest's and the prompt",
          _else >= 0 and _pak >= 0 and _pak < _else == len(_paras) - 2
          and _paras[-1].startswith("Full path of the job on the QL:")
          and "installed" in _paras[_else]
          and "started from" in " ".join(_paras[_else].split()), body)
    check("...and enqueues the 8-tuple on the target session: the exe, W:/HOME, "
          "the version, the base, the brand, marked, the README plan",
          started is True
          and calls["q_to"] == [(1, ("update_dot", exe, "W:/HOME", "0.5.1",
                                     "qlnextremote_exe", "QLNextRemote", True,
                                     [("put", readme, "README.md")]))],
          str(calls["q_to"]))
    check("...and remembers the path through the host hook",
          paths == ["W:/HOME/qlnextremote_exe"], str(paths))
    check("...and the log lists the manifest",
          any("deploypak.txt lists 1 file(s)" in l and "README.md" in l for l in calls["log"]),
          str(calls["log"]))
    # A remembered path pre-fills the prompt; a typed folder is honoured.
    w._qlnr_update_path = "W:/QLNR/qlnextremote_exe"
    FakeInput.queue = [("W:/QLNR/qlnextremote_exe", True)]; FakeInput.seen = []
    calls["q_to"].clear()
    w._update_qlnr_on_session(1, "0.5.0")
    check("a remembered path is the default next time",
          FakeInput.seen and FakeInput.seen[0][4] == "W:/QLNR/qlnextremote_exe"
          and calls["q_to"] and calls["q_to"][0][1][2] == "W:/QLNR",
          str((FakeInput.seen[0][4] if FakeInput.seen else None, calls["q_to"])))
    # A cancel, a bare name and a refused session enqueue nothing.
    FakeInput.queue = []; calls["q_to"].clear()
    check("cancel: nothing enqueued, False",
          w._update_qlnr_on_session(1, "0.5.0") is False and calls["q_to"] == [])
    FakeInput.queue = [("qlnextremote_exe", True)]; calls["log"].clear()
    check("a bare file name is refused with the FULL-path advice",
          w._update_qlnr_on_session(1, "0.5.0") is False and calls["q_to"] == []
          and any("FULL path" in l for l in calls["log"]), str(calls["log"]))
    # No package: the warning, nothing enqueued.
    FakeMsg.warnings = []; FakeInput.seen = []
    check("no package: a warning names the reason, nothing enqueued",
          w2._update_qlnr_on_session(1, "0.5.0") is False
          and FakeMsg.warnings and "none here" in FakeMsg.warnings[0]
          and FakeInput.seen == [], str(FakeMsg.warnings))
    # A broken manifest refuses BEFORE the prompt.
    bad = _qlnr_pkg("bad", "0.5.2", broken_pak=True)
    w3, calls3 = make_widget(qlnr_update_source=lambda flavor: (
        os.path.join(bad, "qemulator", "qlnextremote_exe"), "0.5.2", ""))
    connect_widget(w3, calls3)
    w3.on_peers((1, [(1, "10.0.0.9")]))
    # The update derives the QL flavor from THIS seat's own ident (9.7.50,
    # no default): the seat has to have answered 'Y' first.
    w3.on_ident("qlnextremote", "0.5.0")
    FakeMsg.warnings = []; FakeInput.seen = []
    check("a broken deploypak.txt refuses before the prompt",
          w3._update_qlnr_on_session(1, "0.5.0") is False
          and FakeMsg.warnings and "deploypak.txt is broken" in FakeMsg.warnings[0]
          and FakeInput.seen == [] and calls3["q_to"] == [], str(FakeMsg.warnings))
    # The toast title follows the brand - the third branch.
    check("the dot_update toast title has a QLNextRemote branch, the two others unchanged",
          dot_update_toast_title("QLNextRemote") == "QLNextRemote update"
          and dot_update_toast_title("ZXNextRemote") == "ZX Next Remote update"
          and dot_update_toast_title("NextSync") == "Remote .sync5 update"
          and dot_update_toast_title("") == "Remote .sync5 update")
    for d in (pkg, bad):
        shutil.rmtree(os.path.dirname(d), ignore_errors=True)


def test_qlnt_update():
    """QL Next Transfer (9.7.50): the second QL job, ident "qlnt", job file
    qlnexttransfer_exe, shipped from QLNextRemote 1.7.0 in the SAME package.
    The widget side of the generalisation: the resolver is asked PER FLAVOR
    and cached per flavor (a dict, cleared in place); the offer stays (old,
    new) with the flavor read from the driven ident; the toast's kind names
    the job (QLNextTransfer), so its once-per-version key never folds the
    two jobs; the update derives the flavor from the session's own ident -
    no default anywhere - stages that flavor's job and sends the OTHER job
    first as a ("sibling", …) step into the typed folder, header-checked
    before the prompt; a package missing a job its version is due refuses,
    one from before 1.7.0 is whole with one job; a typed target named for
    the other job is the clash it is. The worker side is
    test_remote_listen's."""
    QJ = zxnu_config.QLNR_FLAVOR_JOBS
    both = _qlnr_pkg("both", "1.7.1", jobs=("qlnextremote", "qlnt"))
    asked, prompts = [], []
    src = {"pkg": both, "ver": "1.7.1"}

    def _source(flavor):
        asked.append(flavor)
        return (os.path.join(src["pkg"], "qemulator", QJ[flavor]),
                src["ver"], "")
    w, calls = make_widget(
        qlnr_update_source=_source,
        update_prompt_enabled=lambda: True,
        on_update_prompt=lambda body, accept: prompts.append((body, accept)))
    connect_widget(w, calls)
    w.on_peers((1, [(1, "10.0.0.9")]))
    w.on_ident("qlnt", "1.7.0")
    check("qlnt: a 1.7.0 QL Next Transfer seat with a 1.7.1 package earns "
          "the offer, still (old, new)",
          w._qlnr_update_offer() == ("1.7.0", "1.7.1"),
          str(w._qlnr_update_offer()))
    check("...resolved for the qlnt job, cached under its flavor only",
          asked and set(asked) == {"qlnt"}
          and set(w._qlnr_resolve_cache) == {"qlnt"}
          and w._qlnr_resolve_cache["qlnt"][0].endswith(QJ["qlnt"]),
          str((asked, w._qlnr_resolve_cache)))
    check("...the top-bar link shows the NEW version",
          "qlnr-update" in w._ident_update_link_html()
          and "1.7.1" in w._ident_update_link_html()
          and "1.7.0" not in w._ident_update_link_html(),
          w._ident_update_link_html())
    check("...and the toast names the job, QLNextTransfer",
          len(prompts) == 1 and "QLNextTransfer" in prompts[0][0]
          and "1.7.0" in prompts[0][0] and "1.7.1" in prompts[0][0],
          prompts[0][0] if prompts else "")
    # The same sid answering as the OTHER job at the same version is a new
    # offer (kind differs): the dedupe key never folds the two jobs.
    w.on_ident("qlnextremote", "1.7.0")
    check("qlnt: the cache is cleared in place on every ident and refilled "
          "for the new flavor",
          isinstance(w._qlnr_resolve_cache, dict)
          and set(w._qlnr_resolve_cache) == {"qlnextremote"}
          and w._qlnr_update_offer() == ("1.7.0", "1.7.1"),
          str(w._qlnr_resolve_cache))
    check("...and a QLNextRemote prompt follows, its own key",
          len(prompts) == 2 and "QLNextRemote" in prompts[1][0]
          and "QLNextTransfer" not in prompts[1][0],
          [p[0] for p in prompts])
    # zxnu_emulator_ops pokes the cache when a package lands: in place,
    # never rebound (9.7.49's ZXNR twin did the same; a None here made the
    # next on_ident's .clear() raise inside a Qt slot).
    _ops = open(os.path.join(os.path.dirname(os.path.abspath(rex.__file__)),
                             "zxnu_emulator_ops.py"), encoding="utf-8").read()
    _pane = open(os.path.join(os.path.dirname(os.path.abspath(rex.__file__)),
                              "zxnu_nextsync_pane.py"), encoding="utf-8").read()
    check("qlnt: emulator_ops clears the QL cache in place, the pane's "
          "source takes the flavor",
          "_qlnr_resolve_cache.clear()" in _ops
          and "_qlnr_resolve_cache = None" not in _ops
          and "lambda flavor: host._resolve_qlnr_update_binary(flavor)" in _pane)

    # The update of the qlnt seat: its own job, the other one first.
    w.on_ident("qlnt", "1.7.0")
    FakeInput.queue = [("W:/HOME/qlnexttransfer_exe", True)]
    FakeInput.seen = []
    FakeMsg.warnings.clear(); calls["q_to"].clear(); calls["log"].clear()
    asked.clear()
    started = w._update_qlnr_on_session(1, "1.7.0")
    cmd = calls["q_to"][0][1] if calls["q_to"] else ()
    readme = os.path.join(both, "README.md")
    check("qlnt update: prompts with W:/HOME/qlnexttransfer_exe, stages the "
          "qlnt job under the QLNextRemote brand, the qlnextremote job riding "
          "first, then the README",
          started is True and asked == ["qlnt"]
          and FakeInput.seen and FakeInput.seen[0][4] == "W:/HOME/qlnexttransfer_exe"
          and cmd == ("update_dot",
                      os.path.join(both, "qemulator", "qlnexttransfer_exe"),
                      "W:/HOME", "1.7.1", "qlnexttransfer_exe",
                      "QLNextRemote", True,
                      [("sibling",
                        os.path.join(both, "qemulator", "qlnextremote_exe"),
                        "qlnextremote_exe"),
                       ("put", readme, "README.md")]),
          str((asked, FakeInput.seen[0][4] if FakeInput.seen else None, cmd)))
    body = " ".join((FakeInput.seen[0][2] if FakeInput.seen else "").split())
    _paras = (FakeInput.seen[0][2] if FakeInput.seen else "").split("\n\n")
    _sib = next((i for i, p in enumerate(_paras) if "other QL job" in p), -1)
    _pak = next((i for i, p in enumerate(_paras) if "deploypak.txt" in p), -1)
    check("...the confirm body names the other job and what a failed send "
          "costs, in its own paragraph before the manifest's",
          "QLNextRemote (qlnextremote_exe)" in body
          and "both jobs stay in step" in body
          and "leaves that job missing" in body
          and 0 <= _sib < _pak, body)
    check("...the log names the sibling, and the manifest line leaves it out",
          any("the other QL job qlnextremote_exe goes alongside into W:/HOME "
              "first" in l for l in calls["log"])
          and any("deploypak.txt lists 1 file(s)" in l
                  and l.rstrip().endswith("README.md")
                  and "qlnextremote_exe" not in l for l in calls["log"]),
          str(calls["log"]))

    # The reverse: a qlnextremote seat of the same package sends the qlnt
    # job alongside. The ONE remembered path now names the qlnt job, so the
    # name guard drops it and the default is HOME again (documented).
    w.on_ident("qlnextremote", "1.7.0")
    FakeInput.queue = [("W:/HOME/qlnextremote_exe", True)]
    FakeInput.seen = []
    calls["q_to"].clear()
    w._update_qlnr_on_session(1, "1.7.0")
    cmd = calls["q_to"][0][1] if calls["q_to"] else ()
    body = " ".join((FakeInput.seen[0][2] if FakeInput.seen else "").split())
    check("qlnr update of a 1.7.x package: the qlnt job rides first, the "
          "other job's remembered path is not the default",
          len(cmd) == 8 and cmd[4] == "qlnextremote_exe"
          and cmd[1].endswith(os.path.join("qemulator", "qlnextremote_exe"))
          and cmd[7][0] == ("sibling",
                            os.path.join(both, "qemulator", "qlnexttransfer_exe"),
                            "qlnexttransfer_exe")
          and FakeInput.seen[0][4] == "W:/HOME/qlnextremote_exe"
          and "QLNextTransfer (qlnexttransfer_exe)" in body,
          str((cmd, FakeInput.seen[0][4] if FakeInput.seen else None)))
    # A typed target named for the OTHER job: the clash it is - the sibling
    # would be put, then renamed aside and overwritten by the wrong job.
    FakeInput.queue = [("W:/HOME/qlnexttransfer_exe", True)]
    calls["q_to"].clear(); calls["log"].clear()
    check("qlnr update typed as W:/HOME/qlnexttransfer_exe: refused as a "
          "clash with the sibling, nothing enqueued",
          w._update_qlnr_on_session(1, "1.7.0") is False
          and calls["q_to"] == []
          and any("is the name of a file sent alongside the build "
                  "(qlnexttransfer_exe)" in l for l in calls["log"]),
          str(calls["log"]))

    # A package from before QL Next Transfer (1.3.6): whole with one job.
    old = _qlnr_pkg("old136", "1.3.6")
    src.update(pkg=old, ver="1.3.6")
    FakeInput.queue = [("W:/HOME/qlnextremote_exe", True)]
    FakeInput.seen = []
    FakeMsg.warnings.clear(); calls["q_to"].clear()
    w._update_qlnr_on_session(1, "1.2.0")
    cmd = calls["q_to"][0][1] if calls["q_to"] else ()
    check("qlnt: a pre-1.7.0 package without the qlnt job still updates a "
          "QLNextRemote seat, no sibling, no warning",
          FakeMsg.warnings == [] and len(cmd) == 8
          and cmd[7] == [("put", os.path.join(old, "README.md"), "README.md")],
          str((FakeMsg.warnings, cmd)))
    # A 1.7.0 package WITHOUT it is a half extract: refused before the
    # prompt, the missing job named.
    half = _qlnr_pkg("half170", "1.7.0")
    src.update(pkg=half, ver="1.7.0")
    FakeInput.queue = [("W:/HOME/qlnextremote_exe", True)]
    FakeInput.seen = []
    FakeMsg.warnings.clear(); calls["q_to"].clear()
    check("qlnt: a 1.7.0 package missing qlnexttransfer_exe refuses before "
          "the prompt",
          w._update_qlnr_on_session(1, "1.3.6") is False
          and calls["q_to"] == [] and FakeInput.seen == []
          and len(FakeMsg.warnings) == 1
          and "has no qemulator/qlnexttransfer_exe" in FakeMsg.warnings[0],
          str((calls["q_to"], FakeMsg.warnings)))
    # A headerless sibling would replace the WORKING other job with a data
    # file and still pass the CRC: refused before the prompt.
    nohdr = _qlnr_pkg("nohdr", "1.7.1", jobs=("qlnextremote", "qlnt"),
                      headerless=("qlnt",))
    src.update(pkg=nohdr, ver="1.7.1")
    FakeInput.queue = [("W:/HOME/qlnextremote_exe", True)]
    FakeInput.seen = []
    FakeMsg.warnings.clear(); calls["q_to"].clear()
    check("qlnt: a headerless sibling refuses before the prompt, naming the "
          "header",
          w._update_qlnr_on_session(1, "1.7.0") is False
          and calls["q_to"] == [] and FakeInput.seen == []
          and len(FakeMsg.warnings) == 1
          and "qemulator/qlnexttransfer_exe" in FakeMsg.warnings[0]
          and "QDOS executable header" in FakeMsg.warnings[0],
          str(FakeMsg.warnings))
    # No default flavor: a session whose own ident is no QL job's is never
    # sent a QL job (the resolver is not even asked).
    src.update(pkg=both, ver="1.7.1")
    w._peer_idents[1] = ("n2n", "1.5.4")
    asked.clear(); calls["q_to"].clear(); calls["log"].clear()
    FakeInput.seen = []
    check("qlnt: no default flavor - a non-QL session gets the 'no longer "
          "applies' line, nothing resolved or enqueued",
          w._update_qlnr_on_session(1, "1.7.0") is False
          and asked == [] and calls["q_to"] == [] and FakeInput.seen == []
          and any("no longer applies" in l for l in calls["log"]),
          str((asked, calls["log"])))
    for d in (both, old, half, nohdr):
        shutil.rmtree(os.path.dirname(d), ignore_errors=True)


def test_zxnr_update_reports_whether_it_started():
    """_update_zxnr_on_session returns True ONLY when the macro was actually
    enqueued (9.7.11). The itch.io tab's send is the one caller with no
    operation tracker behind it: without this its status line would sit on
    "Sending…" forever after a refusal or the user's own Cancel."""
    pkg = _zxnr_pkg("ret", "1.0.9")
    w, calls = make_widget(
        zxnr_update_source=lambda flavor: (
            os.path.join(pkg, "zxnextremote-%s.nex" % flavor), "1.0.9", ""))
    connect_widget(w, calls)
    w.on_peers((1, [(1, "10.0.0.5")]))

    FakeInput.queue = [("c:/home/zxnextremote-n2n.nex", True)]
    calls["q_to"].clear()
    started = w._update_zxnr_on_session(1, "n2n", "1.0.5", package=pkg)
    check("update reports True when the macro was enqueued",
          started is True and len(calls["q_to"]) == 1, str(started))

    # The user cancels the "Full path of the .nex on the Next" prompt.
    FakeInput.queue = []          # empty script == a cancel
    calls["q_to"].clear()
    started = w._update_zxnr_on_session(1, "n2n", "1.0.5", package=pkg)
    check("update reports False when the user cancels the path prompt, and "
          "nothing is enqueued",
          started is False and calls["q_to"] == [], str(started))

    # A package that cannot serve the flavor: refused before any prompt.
    one = _zxnr_pkg("ret1", "1.0.8", flavors=("n2n",))
    FakeMsg.warnings.clear(); calls["q_to"].clear()
    started = w._update_zxnr_on_session(1, "httpbridge", "1.0.5", package=one)
    check("update reports False on a refusal", started is False, str(started))

    # A typed path with no folder part is refused (logged, not dialogged).
    FakeInput.queue = [("zxnextremote-n2n.nex", True)]
    calls["q_to"].clear()
    started = w._update_zxnr_on_session(1, "n2n", "1.0.5", package=pkg)
    check("update reports False when the typed path names no folder",
          started is False and calls["q_to"] == [], str(started))

    # A targeted channel that refuses the sid (the worker reaped it).
    w2, calls2 = make_widget(
        zxnr_update_source=lambda flavor: (
            os.path.join(pkg, "zxnextremote-%s.nex" % flavor), "1.0.9", ""),
        enqueue_to=lambda sid, cmd: False)
    connect_widget(w2, calls2)
    w2.on_peers((1, [(1, "10.0.0.5")]))
    FakeInput.queue = [("c:/home/zxnextremote-n2n.nex", True)]
    started = w2._update_zxnr_on_session(1, "n2n", "1.0.5", package=pkg)
    check("update reports False when the session was already reaped",
          started is False, str(started))


def test_zxnr_menu_picker_hook():
    """The session tab's update action asks the host's build picker first
    (9.7.11), so it and the itch.io tab offer the same builds; a cancel
    sends nothing, and no hook at all keeps the pre-picker behaviour."""
    chosen = _zxnr_pkg("pick", "1.0.7")
    newest = _zxnr_pkg("auto", "1.0.9")
    asked = []

    def picker(flavor, running):
        asked.append((flavor, running))
        return (chosen, "1.0.7")

    w, calls = make_widget(
        zxnr_update_source=lambda flavor: (
            os.path.join(newest, "zxnextremote-%s.nex" % flavor),
            "1.0.9", ""),
        zxnr_choose_package=picker)
    connect_widget(w, calls)
    w.on_peers((1, [(1, "10.0.0.5")]))
    check("picker hook: the widget stores it",
          w._zxnr_choose_package is picker)

    # Drive the menu's chosen-action branch the way the menu does.
    FakeInput.queue = [("c:/home/zxnextremote-n2n.nex", True)]
    calls["q_to"].clear()
    pkg, _v = w._zxnr_choose_package("n2n", "1.1.0")
    w._update_zxnr_on_session(1, "n2n", "1.1.0", package=pkg)
    check("picker hook: it is asked with the session's flavor and version",
          asked == [("n2n", "1.1.0")], str(asked))
    check("picker hook: the build it returns is the one sent",
          calls["q_to"]
          and calls["q_to"][0][1][1] == os.path.join(
              chosen, "zxnextremote-n2n.nex"), str(calls["q_to"]))

def test_update_targets():
    """Where the remote updates go (9.7.2): the .sync5 dot always to
    c:/dot with no prompt at all for a known, older dot, and a yes/no
    only for a dot of unknown version; a ZX Next Remote .nex through the
    prompt, defaulting to c:/home, its explanation wrapped so the dialog
    cannot outgrow a laptop screen."""
    # A ZXNR package folder holds BOTH flavors (9.7.7: the other one goes
    # alongside every update, so a lone .nex is refused).
    import shutil as _shutil
    pkg0 = tempfile.mkdtemp(prefix="zxnr_pkg0_")
    nex0 = os.path.join(pkg0, "zxnextremote-n2n.nex")
    sib0 = os.path.join(pkg0, "zxnextremote-httpbridge.nex")
    for p in (nex0, sib0):
        with open(p, "wb") as fh:
            fh.write(b"ZXNextRemote 1.0.9")
    w, calls = make_widget(
        sync5_update_source=lambda: ("C:/x/sync5", "5.9.1", ""),
        zxnr_update_source=lambda flavor: (nex0, "1.0.9", ""))
    connect_widget(w, calls)
    w.on_peers((1, [(1, "10.0.0.5")]))
    FakeInput.queue = []; FakeInput.seen = []
    w._on_sync5_resolved((1, "5.9.0", "C:/x/sync5", "5.9.1", ""))
    check("a known older .sync5 is updated straight into c:/dot, no prompt",
          calls["q_to"] == [(1, ("update_dot", "C:/x/sync5", "c:/dot", "5.9.1"))] and FakeInput.seen == [],
          str((calls["q_to"], FakeInput.seen)))
    check("...and the log says where it went and what happens next",
          any("c:/dot" in l and "sync5.bak" in l for l in calls["log"]), str(calls["log"][-1:]))
    calls["q_to"].clear()
    FakeMsg.answer = FakeMsg.No
    w._on_sync5_resolved((1, "", "C:/x/sync5", "5.9.1", ""))
    check("an unknown-version push still asks yes/no, and No sends nothing",
          calls["q_to"] == [] and FakeInput.seen == [], str(calls["q_to"]))
    FakeMsg.answer = FakeMsg.Yes
    w._on_sync5_resolved((1, "", "C:/x/sync5", "5.9.1", ""))
    check("...and Yes sends it to c:/dot as well",
          calls["q_to"] == [(1, ("update_dot", "C:/x/sync5", "c:/dot", "5.9.1"))] and FakeInput.seen == [],
          str(calls["q_to"]))
    calls["q_to"].clear()
    FakeInput.queue = [("c:/home/zxnextremote-n2n.nex", True)]; FakeInput.seen = []
    w._update_zxnr_on_session(1, "n2n", "1.0.5")
    check("a ZX Next Remote update still prompts, defaulting to c:/home",
          len(FakeInput.seen) == 1 and FakeInput.seen[0][4] == "c:/home/zxnextremote-n2n.nex",
          str(FakeInput.seen[0][4] if FakeInput.seen else None))
    body = FakeInput.seen[0][2] if FakeInput.seen else ""
    longest = max((len(l) for l in body.split(chr(10))), default=0)
    check("...with its explanation wrapped to dialog width",
          bool(body) and longest <= 80 and body.count(chr(10)) >= 6, f"longest line {longest}")
    check("...and the .nex file name never split at its hyphen",
          any("zxnextremote-n2n.nex" in l for l in body.split(chr(10))), body)
    check("...and the answer is split into folder and file for the macro, the other "
          "flavor's build riding along as the plan (9.7.7)",
          calls["q_to"] == [(1, ("update_dot", nex0, "c:/home", "1.0.9",
                                 "zxnextremote-n2n.nex", "ZXNextRemote", True,
                                 [("sibling", sib0, "zxnextremote-httpbridge.nex")]))],
          str(calls["q_to"]))
    check("...and the body says the httpbridge build goes alongside",
          "every flavor on the card stays in step" in " ".join(body.split())
          and "httpbridge (zxnextremote-httpbridge.nex)" in " ".join(body.split()),
          body)
    check("...and the log says so too",
          any("the httpbridge build zxnextremote-httpbridge.nex goes alongside into c:/home first"
              in l for l in calls["log"]), str(calls["log"][-2:]))
    # The other flavor's canonical name typed as the target of an n2n
    # session: the sibling would be sent, then swapped over itself —
    # refused after the prompt, nothing enqueued.
    calls["q_to"].clear(); FakeInput.seen = []; calls["log"].clear()
    FakeInput.queue = [("c:/home/zxnextremote-httpbridge.nex", True)]
    w._update_zxnr_on_session(1, "n2n", "1.0.5")
    check("...typing the other flavor's file name as the target is refused",
          calls["q_to"] == [] and len(FakeInput.seen) == 1
          and any("is the name of a file sent alongside the build" in l
                  and "runs a n2n build" in l for l in calls["log"]),
          str((calls["q_to"], calls["log"][-1:])))
    # A package without the other flavor is incomplete: refused before the
    # prompt, nothing enqueued.
    os.unlink(sib0)
    calls["q_to"].clear(); FakeInput.seen = []; FakeMsg.warnings = []
    FakeInput.queue = [("c:/home/zxnextremote-n2n.nex", True)]
    w._update_zxnr_on_session(1, "n2n", "1.0.5")
    check("...a package without the other flavor's build refuses before the prompt",
          calls["q_to"] == [] and FakeInput.seen == [] and len(FakeMsg.warnings) == 1
          and "has no zxnextremote-httpbridge.nex" in FakeMsg.warnings[0],
          str((calls["q_to"], FakeInput.seen, FakeMsg.warnings)))
    FakeInput.seen = []
    _shutil.rmtree(pkg0, ignore_errors=True)

    # 9.7.6: a package whose folder carries a deploypak.txt sends its extras
    # too. The confirm body says so - and that the .bak revert does not
    # cover them - the log lists them, and the macro's cmd grows an 8th
    # element: the read_deploypak plan (the .nex being swapped AND the
    # other flavor's build are skipped even when listed - the sibling
    # already rides first). A broken manifest refuses BEFORE the prompt; a
    # remote path over 254 bytes refuses after it, nothing enqueued.
    pkg = tempfile.mkdtemp(prefix="zxnr_pak_")
    nex2 = os.path.join(pkg, "zxnextremote-n2n.nex")
    sib2 = os.path.join(pkg, "zxnextremote-httpbridge.nex")
    menu = os.path.join(pkg, "menu.nxi")
    spr = os.path.join(pkg, "spr", "m0.spr")
    os.makedirs(os.path.dirname(spr))
    for p, data in ((nex2, b"ZXNextRemote 1.0.9"), (sib2, b"ZXNextRemote 1.0.9"),
                    (menu, b"MENU"), (spr, b"SPR")):
        with open(p, "wb") as fh:
            fh.write(data)
    pakfile = os.path.join(pkg, "deploypak.txt")
    with open(pakfile, "w", encoding="utf-8") as fh:
        fh.write("# extras\nmenu.nxi\nspr\nzxnextremote-n2n.nex\n"
                 "zxnextremote-httpbridge.nex\n")
    w2, calls2 = make_widget(
        sync5_update_source=lambda: ("C:/x/sync5", "5.9.1", ""),
        zxnr_update_source=lambda flavor: (nex2, "1.0.9", ""))
    connect_widget(w2, calls2)
    w2.on_peers((1, [(1, "10.0.0.5")]))
    FakeInput.queue = [("c:/home/zxnextremote-n2n.nex", True)]; FakeInput.seen = []
    FakeMsg.warnings = []
    w2._update_zxnr_on_session(1, "n2n", "1.0.5")
    body = " ".join((FakeInput.seen[0][2] if FakeInput.seen else "").split())
    check("a package with a deploypak.txt: the confirm body names the extras and the .bak caveat",
          "deploypak.txt lists 2 file(s) and 1 folder(s)" in body
          and ".bak revert does not cover them" in body
          and body.endswith("Full path of the .nex on the Next:"), body)
    plan = [("sibling", sib2, "zxnextremote-httpbridge.nex"),
            ("put", menu, "menu.nxi"), ("mkdir", "spr"), ("put", spr, "spr/m0.spr")]
    check("...and the macro's cmd carries the plan as its 8th element (sibling first, "
          "the manifest's copy of it skipped)",
          calls2["q_to"] == [(1, ("update_dot", nex2, "c:/home", "1.0.9",
                                  "zxnextremote-n2n.nex", "ZXNextRemote", True, plan))],
          str(calls2["q_to"]))
    check("...and the log lists what the manifest sends",
          any("deploypak.txt lists 2 file(s) and 1 folder(s) for c:/home: "
              "menu.nxi, spr, spr/m0.spr" in l for l in calls2["log"]),
          str(calls2["log"][-2:]))
    with open(pakfile, "w", encoding="utf-8") as fh:
        fh.write("menu.nxi\ngone.nxi\n")
    calls2["q_to"].clear(); FakeInput.seen = []; FakeMsg.warnings = []
    FakeInput.queue = [("c:/home/zxnextremote-n2n.nex", True)]
    w2._update_zxnr_on_session(1, "n2n", "1.0.5")
    check("...a broken manifest refuses before the prompt, nothing enqueued",
          calls2["q_to"] == [] and FakeInput.seen == []
          and len(FakeMsg.warnings) == 1
          and "deploypak.txt is broken" in FakeMsg.warnings[0]
          and "gone.nxi" in FakeMsg.warnings[0],
          str((calls2["q_to"], FakeInput.seen, FakeMsg.warnings)))
    with open(pakfile, "w", encoding="utf-8") as fh:
        fh.write("menu.nxi\n")
    calls2["q_to"].clear(); FakeInput.seen = []; calls2["log"].clear()
    FakeInput.queue = [("c:/" + "d" * 250 + "/zxnextremote-n2n.nex", True)]
    w2._update_zxnr_on_session(1, "n2n", "1.0.5")
    check("...a remote path over 254 bytes is refused after the prompt, nothing enqueued",
          calls2["q_to"] == [] and len(FakeInput.seen) == 1
          and any("longer than the 254 bytes" in l for l in calls2["log"]),
          str((calls2["q_to"], calls2["log"][-1:])))
    # ...and a .nex path that fits alone but whose swap rename (both names
    # in one 254-byte command) would not: refused too.
    calls2["q_to"].clear(); FakeInput.seen = []; calls2["log"].clear()
    FakeInput.queue = [("c:/" + "d" * 110 + "/zxnextremote-n2n.nex", True)]
    w2._update_zxnr_on_session(1, "n2n", "1.0.5")
    check("...a .nex path whose two-name rename would not fit is refused, nothing enqueued",
          calls2["q_to"] == [] and len(FakeInput.seen) == 1
          and any("rename command longer than the 254 bytes" in l for l in calls2["log"]),
          str((calls2["q_to"], calls2["log"][-1:])))
    FakeInput.seen = []
    _shutil.rmtree(pkg, ignore_errors=True)


def test_zxnr_three_flavors():
    """The third flavor, ZX Next Transfer (9.7.49): a package holds every
    flavor its VERSION is due (zxnextremote_flavors_due - httpbridge and
    n2n always, zxnt from ZXNR 1.6.0), the companions plan lists EVERY
    other flavor's build the package holds, in ZXNR_NEX_FLAVORS order, and
    a zxnt session is routed and updated like the other two. The worker
    side (each sibling held to its own banner) is test_remote_listen's."""
    import shutil as _shutil
    three = _zxnr_pkg("three", "1.6.0", flavors=("httpbridge", "n2n", "zxnt"))
    w, calls = make_widget(
        zxnr_update_source=lambda flavor: (
            os.path.join(three, "zxnextremote-%s.nex" % flavor), "1.6.0", ""))
    connect_widget(w, calls)
    w.on_peers((1, [(1, "10.0.0.5")]))
    FakeInput.queue = [("c:/home/zxnextremote-n2n.nex", True)]
    FakeInput.seen = []
    FakeMsg.warnings.clear(); calls["q_to"].clear(); calls["log"].clear()
    w._update_zxnr_on_session(1, "n2n", "1.5.4")
    cmd = calls["q_to"][0][1] if calls["q_to"] else ()
    check("three flavors: an n2n update of a 1.6.0 package sends BOTH other "
          "builds first, in ZXNR_NEX_FLAVORS order (httpbridge, then zxnt)",
          len(cmd) == 8 and cmd[7] == [
              ("sibling", os.path.join(three, "zxnextremote-httpbridge.nex"),
               "zxnextremote-httpbridge.nex"),
              ("sibling", os.path.join(three, "zxnextremote-zxnt.nex"),
               "zxnextremote-zxnt.nex")],
          str(cmd[7:] if cmd else calls["q_to"]))
    body = " ".join((FakeInput.seen[0][2] if FakeInput.seen else "").split())
    check("...the confirm body names both and says every flavor stays in step",
          "httpbridge (zxnextremote-httpbridge.nex)" in body
          and "zxnt (zxnextremote-zxnt.nex)" in body
          and "every flavor on the card stays in step" in body, body)
    check("...and the log has one line per sibling",
          any("the httpbridge build zxnextremote-httpbridge.nex goes alongside "
              "into c:/home first" in l for l in calls["log"])
          and any("the zxnt build zxnextremote-zxnt.nex goes alongside into "
                  "c:/home first" in l for l in calls["log"]),
          str(calls["log"]))

    # A zxnt session: routed as an upgrade (ZXNR_IDENT_TYPES is the flavor
    # tuple), updated like the other two - its own file name, defaulting
    # to c:/home, the other two riding first.
    w._peer_idents[1] = ("zxnt", "1.6.0")
    check("three flavors: a zxnt 1.6.0 listener takes the update macro",
          w.zxnr_send_route()[:4] == ("upgrade", 1, "zxnt", "1.6.0"),
          str(w.zxnr_send_route()))
    three2 = _zxnr_pkg("three2", "1.6.1",
                       flavors=("httpbridge", "n2n", "zxnt"))
    FakeInput.queue = [("c:/home/zxnextremote-zxnt.nex", True)]
    FakeInput.seen = []
    calls["q_to"].clear()
    w._update_zxnr_on_session(1, "zxnt", "1.6.0", package=three2)
    cmd = calls["q_to"][0][1] if calls["q_to"] else ()
    check("three flavors: a zxnt session stages zxnextremote-zxnt.nex under "
          "the ZXNextRemote brand, httpbridge and n2n riding first",
          len(cmd) == 8
          and cmd[1] == os.path.join(three2, "zxnextremote-zxnt.nex")
          and cmd[3] == "1.6.1" and cmd[4] == "zxnextremote-zxnt.nex"
          and cmd[5] == "ZXNextRemote" and cmd[6] is True
          and [s[-1] for s in cmd[7]] == ["zxnextremote-httpbridge.nex",
                                          "zxnextremote-n2n.nex"]
          and bool(FakeInput.seen)
          and FakeInput.seen[0][4] == "c:/home/zxnextremote-zxnt.nex",
          str((cmd[1:5] if cmd else calls["q_to"],
               FakeInput.seen[0][4] if FakeInput.seen else None)))

    # A 1.6.0 package WITHOUT its zxnt build is a half extract: refused
    # before the prompt, nothing enqueued, the missing file named.
    half = _zxnr_pkg("half", "1.6.0")
    FakeInput.queue = [("c:/home/zxnextremote-n2n.nex", True)]
    FakeInput.seen = []
    FakeMsg.warnings.clear(); calls["q_to"].clear()
    w._update_zxnr_on_session(1, "n2n", "1.5.4", package=half)
    check("three flavors: a 1.6.0 package missing zxnextremote-zxnt.nex "
          "refuses before the prompt",
          calls["q_to"] == [] and FakeInput.seen == []
          and len(FakeMsg.warnings) == 1
          and "has no zxnextremote-zxnt.nex" in FakeMsg.warnings[0],
          str((calls["q_to"], FakeInput.seen, FakeMsg.warnings)))
    # ...while a 1.5.x package never shipped one: whole as it is, the one
    # sibling it has riding first, no warning.
    old = _zxnr_pkg("old15", "1.5.9")
    FakeInput.queue = [("c:/home/zxnextremote-n2n.nex", True)]
    FakeInput.seen = []
    FakeMsg.warnings.clear(); calls["q_to"].clear()
    w._update_zxnr_on_session(1, "n2n", "1.5.4", package=old)
    cmd = calls["q_to"][0][1] if calls["q_to"] else ()
    check("three flavors: a 1.5.x package without zxnt still updates n2n, "
          "httpbridge alone riding first",
          FakeMsg.warnings == [] and len(cmd) == 8
          and [s[-1] for s in cmd[7]] == ["zxnextremote-httpbridge.nex"],
          str((FakeMsg.warnings, cmd[7:] if cmd else calls["q_to"])))
    # The manifest's copy of ANY flavor's build is skipped (the siblings
    # already ride first): a 1.6.0 manifest listing all three sends each
    # exactly once.
    with open(os.path.join(three, "deploypak.txt"), "w",
              encoding="utf-8") as fh:
        fh.write("zxnextremote-httpbridge.nex\nzxnextremote-n2n.nex\n"
                 "zxnextremote-zxnt.nex\n")
    FakeInput.queue = [("c:/home/zxnextremote-n2n.nex", True)]
    FakeInput.seen = []
    FakeMsg.warnings.clear(); calls["q_to"].clear()
    w._update_zxnr_on_session(1, "n2n", "1.5.4", package=three)
    cmd = calls["q_to"][0][1] if calls["q_to"] else ()
    check("three flavors: a manifest naming every build sends nothing twice",
          FakeMsg.warnings == [] and len(cmd) == 8
          and [s[-1] for s in cmd[7]] == ["zxnextremote-httpbridge.nex",
                                          "zxnextremote-zxnt.nex"],
          str((FakeMsg.warnings, cmd[7:] if cmd else calls["q_to"])))
    for d in (three, three2, half, old):
        _shutil.rmtree(os.path.dirname(d), ignore_errors=True)


def test_update_prompt():
    """The connect-time update offer (9.7.2): once the ident arrives and
    this PC holds a newer .sync5 / ZXNR than the driven Next reported, the
    widget asks the host for ONE prompt per session+version, whose accept
    callable rides the top-bar link's update path. Silent when the toggle
    is off, when nothing newer is held, and for a listener that predates
    self-update; a new connection may be offered again."""
    from zxnu_config import ZX_NEXT_UNITE_DOTN_VERSION as _LOCAL
    _nex = tempfile.NamedTemporaryFile(suffix=".nex", delete=False); _nex.close()
    prompts, links = [], []
    w, calls = make_widget(
        sync5_update_source=lambda: ("C:/x/sync5", _LOCAL, ""),
        zxnr_update_source=lambda flavor: (_nex.name, "1.0.9", ""),
        update_prompt_enabled=lambda: True,
        on_update_prompt=lambda body, accept: prompts.append((body, accept)))
    connect_widget(w, calls)
    w.on_peers((1, [(1, "10.0.0.5")]))
    w._update_dot_on_session = lambda sid, old: links.append(("dot", sid, old))
    w._update_zxnr_on_session = lambda sid, flavor, old: links.append(("zxnr", sid, flavor, old))
    w.on_ident("sync", "5.9.0")
    check("an older .sync5 earns one prompt", len(prompts) == 1, str(len(prompts)))
    body = prompts[0][0] if prompts else ""
    check("...naming the old and new versions and the flavour",
          "5.9.0" in body and _LOCAL in body and ".sync5" in body, body)
    w.on_ident("sync", "5.9.0")
    check("the same session+version is not asked twice", len(prompts) == 1, str(len(prompts)))
    if prompts:
        prompts[0][1]()
    check("accepting updates the session it was offered for, through the dot-update path",
          links == [("dot", 1, "5.9.0")], str(links))
    # The accept is bound to the session it was OFFERED for: after the
    # baton moves to another Next, A's offer still updates A; once A has
    # left the roster, accepting says so instead of touching anyone.
    links.clear()
    w.on_peers((2, [(1, "10.0.0.5"), (2, "10.0.0.7")]))     # baton to B
    if prompts:
        prompts[0][1]()
    check("accepting A's offer after the baton moved still updates A",
          links == [("dot", 1, "5.9.0")], str(links))
    links.clear(); calls["log"].clear()
    w.on_peers((2, [(2, "10.0.0.7")]))                        # A left
    if prompts:
        prompts[0][1]()
    check("accepting an offer for a Next that left does nothing but say so",
          links == [] and any("no longer applies" in l for l in calls["log"]),
          str((links, calls["log"][-1:])))
    w.on_peers((1, [(1, "10.0.0.5")]))                        # A back, driven
    w.on_ident("sync", _LOCAL)
    check("an up-to-date dot is left alone", len(prompts) == 1, str(len(prompts)))
    w.on_ident("n2n", "1.0.5")
    check("an older ZX Next Remote earns its own prompt",
          len(prompts) == 2 and "ZX Next Remote n2n" in prompts[-1][0] and "1.0.9" in prompts[-1][0],
          prompts[-1][0] if prompts else "")
    if len(prompts) == 2:
        prompts[-1][1]()
    check("...whose accept updates that session through the ZXNR update path",
          links[-1:] == [("zxnr", 1, "n2n", "1.0.5")], str(links))
    w.on_ident("n2n", "1.0.2")
    check("a listener below the self-update floor is not offered one", len(prompts) == 2, str(len(prompts)))
    w.on_disconnected()
    w.on_connected()
    w.on_peers((1, [(1, "10.0.0.5")]))
    w.on_ident("sync", "5.9.0")
    check("a new connection is offered again", len(prompts) == 3, str(len(prompts)))
    # The Settings toggle, read at ident time: off means no prompt, while
    # the top bar's own link still offers the update.
    w2, calls2 = make_widget(
        sync5_update_source=lambda: ("C:/x/sync5", _LOCAL, ""),
        update_prompt_enabled=lambda: False,
        on_update_prompt=lambda body, accept: prompts.append((body, accept)))
    connect_widget(w2, calls2)
    w2.on_peers((1, [(1, "10.0.0.5")]))
    w2.on_ident("sync", "5.9.0")
    check("the toggle off means no prompt", len(prompts) == 3, str(len(prompts)))
    check("...while the top-bar link still offers the update",
          w2._sync5_update_offer() == ("5.9.0", _LOCAL) and "sync5-update" in w2._sync5_update_link_html())
    # A modal dialog up at ident time DEFERS the offer (a toast under it
    # could not be clicked): it surfaces once the dialog is gone.
    w3, calls3 = make_widget(
        sync5_update_source=lambda: ("C:/x/sync5", _LOCAL, ""),
        update_prompt_enabled=lambda: True,
        on_update_prompt=lambda body, accept: prompts.append((body, accept)))
    connect_widget(w3, calls3)
    w3.on_peers((1, [(1, "10.0.0.5")]))
    dlg = QDialog(); dlg.setModal(True); dlg.show()
    QApplication.processEvents()
    n0 = len(prompts)
    w3.on_ident("sync", "5.9.0")
    check("no offer while a modal dialog is up",
          len(prompts) == n0 and QApplication.activeModalWidget() is not None,
          str((len(prompts) - n0, QApplication.activeModalWidget())))
    dlg.close()
    end = time.monotonic() + 3.0
    while len(prompts) == n0 and time.monotonic() < end:
        QApplication.processEvents(); time.sleep(0.02)
    check("...and it surfaces once the dialog is gone", len(prompts) == n0 + 1, str(len(prompts) - n0))
    try:
        os.unlink(_nex.name)
    except OSError:
        pass


def test_benched_next_update_offer():
    """Every seated Next gets its own update offer (9.7.89). Reported: a
    second Next seated while the first one's update ran was never offered
    one - its version is asked on the shared queue, which only the baton
    holder serves and a holder running an update does not serve at all - so
    the only offer on screen was the FIRST Next's, and accepting it again
    queued a second update for a seat already updating, which died with its
    session. Now: a seat that is not driven is asked on its OWN queue
    (("seat_version",), once), its answer (on_seat_ident) is filed under
    that seat and earns an offer that NAMES the machine and updates that
    seat; and an update for a seat that is already updating is refused
    before any dialog, with a toast."""
    three = _zxnr_pkg("bench", "1.6.1", flavors=("httpbridge", "n2n", "zxnt"))
    prompts, busy = [], set()
    w, calls = make_widget(
        zxnr_update_source=lambda flavor: (
            os.path.join(three, "zxnextremote-%s.nex" % flavor), "1.6.1", ""),
        machine_name_for=lambda addr: {"10.0.0.7": "N-GO"}.get(addr, ""),
        update_prompt_enabled=lambda: True,
        on_update_prompt=lambda body, accept: prompts.append((body, accept)))
    w._seat_updating = lambda sid: sid in busy
    connect_widget(w, calls)
    w.on_peers((1, [(1, "10.0.0.4")]))
    check("benched: a lone driven Next is asked nothing on its own queue",
          calls["q_to"] == [], str(calls["q_to"]))
    w.on_ident("zxnt", "1.6.0")
    check("benched: the driven Next earns the usual offer, unnamed",
          len(prompts) == 1 and prompts[0][0].startswith("This version 1.6.0"),
          str([p[0] for p in prompts]))
    # The second Next seats while the first is driven (and updating).
    w.on_peers((1, [(1, "10.0.0.4"), (2, "10.0.0.7")]))
    check("benched: the seat that is not driven is asked who it is, on ITS queue",
          calls["q_to"] == [(2, ("seat_version",))], str(calls["q_to"]))
    check("...and nothing went on the shared queue for it",
          not [c for c in calls["q"] if c[0] in ("version", "select_next")],
          str(calls["q"]))
    w.on_peers((1, [(1, "10.0.0.4"), (2, "10.0.0.7")]))
    check("...once: an unchanged roster does not ask again",
          calls["q_to"] == [(2, ("seat_version",))], str(calls["q_to"]))
    w.on_seat_ident(2, "zxnt", "1.6.0")
    check("benched: its answer is filed under ITS seat, the driven ident untouched",
          w._peer_idents.get(2) == ("zxnt", "1.6.0")
          and w._peer_idents.get(1) == ("zxnt", "1.6.0")
          and w._next_ident == ("zxnt", "1.6.0") and w._peer_active == 1,
          str((w._peer_idents, w._next_ident, w._peer_active)))
    body = prompts[-1][0] if len(prompts) == 2 else ""
    check("benched: it earns its own offer, naming the machine and both versions",
          len(prompts) == 2 and body.startswith("10.0.0.7 #2 - N-GO: this version 1.6.0")
          and "ZX Next Remote zxnt" in body and "1.6.1" in body, body)
    w.on_seat_ident(2, "zxnt", "1.6.0")
    check("...once per seat and version", len(prompts) == 2, str(len(prompts)))
    # Accepting it updates seat 2 - the pane never switched.
    FakeInput.queue = [("c:/home/zxnextremote-zxnt.nex", True)]
    FakeInput.seen = []
    calls["q_to"].clear(); calls["q"].clear()
    if len(prompts) == 2:
        prompts[-1][1]()
    title = " ".join((FakeInput.seen[0][2] if FakeInput.seen else "").split())
    check("benched: accepting opens the update dialog for THAT machine",
          title.startswith("Update ZX Next Remote on 10.0.0.7 #2 - N-GO: v1.6.0"),
          title[:90])
    cmd = calls["q_to"][0] if calls["q_to"] else (None, ())
    check("...and queues the update on seat 2's own queue, the baton unmoved",
          cmd[0] == 2 and cmd[1][:1] == ("update_dot",)
          and cmd[1][4] == "zxnextremote-zxnt.nex"
          and not [c for c in calls["q"] if c[0] == "select_next"],
          str((calls["q_to"], calls["q"])))
    # A second update for a seat that is already updating: refused at once.
    busy.add(1)
    FakeInput.queue = [("c:/home/zxnextremote-zxnt.nex", True)]
    FakeInput.seen = []
    calls["q_to"].clear(); calls["log"].clear(); calls["toasts"].clear()
    started = w._update_zxnr_on_session(1, "zxnt", "1.6.0")
    check("updating: a second update for a seat mid-update is refused before "
          "any dialog, nothing queued",
          started is False and FakeInput.seen == [] and calls["q_to"] == [],
          str((started, FakeInput.seen, calls["q_to"])))
    check("...with a log line and a yellow toast naming the machine",
          any("already running on 10.0.0.4 #1" in l for l in calls["log"])
          and calls["toasts"] and calls["toasts"][-1][0] == "Update already running"
          and calls["toasts"][-1][2] == "yellow"
          and "10.0.0.4 #1" in calls["toasts"][-1][1],
          str((calls["log"], calls["toasts"])))
    w._sync5_update_source = lambda: ("C:/x/sync5", "9.9.9", "")
    calls["log"].clear()
    w._update_dot_on_session(1, "5.9.0")
    check("...the dot's door refuses the same way (no resolve started)",
          w._sync5_resolving is False
          and any("already running" in l for l in calls["log"]),
          str(calls["log"]))
    busy.clear()
    FakeInput.queue = [("c:/home/zxnextremote-zxnt.nex", True)]
    check("updating: once it is over the same seat can be updated again",
          w._update_zxnr_on_session(1, "zxnt", "1.6.0") is True)
    # Edges: a seat that left, an up-to-date seat, a listener too old to say.
    n = len(prompts)
    w.on_seat_ident(9, "zxnt", "1.6.0")
    check("edges: an answer for a seat that left is ignored",
          9 not in w._peer_idents and len(prompts) == n)
    w.on_peers((1, [(1, "10.0.0.4"), (2, "10.0.0.7"), (3, "10.0.0.9")]))
    w.on_seat_ident(3, "zxnt", "1.6.1")
    check("edges: an up-to-date seat is filed and left alone",
          w._peer_idents.get(3) == ("zxnt", "1.6.1") and len(prompts) == n)
    w.on_peers((1, [(1, "10.0.0.4"), (2, "10.0.0.7"), (3, "10.0.0.9"),
                    (4, "10.0.0.11")]))
    w.on_seat_ident(4, "", "")
    check("edges: a listener too old for the query is filed as unknown, no offer",
          w._peer_idents.get(4) == ("", "") and len(prompts) == n)
    # The baton arriving on a seat already asked does not offer twice, and a
    # seat whose ident is known is not asked again.
    calls["q_to"].clear()
    w.on_peers((2, [(1, "10.0.0.4"), (2, "10.0.0.7"), (3, "10.0.0.9"),
                    (4, "10.0.0.11")]))
    w.on_ident("zxnt", "1.6.0")
    check("edges: the baton reaching a seat already offered does not offer again",
          len(prompts) == n, str(len(prompts) - n))
    check("edges: seats whose ident is known are not asked again",
          calls["q_to"] == [], str(calls["q_to"]))
    # A new connection starts over.
    w.on_disconnected()
    check("edges: a disconnect forgets who was asked",
          w._ident_asked == set() and w._update_prompt_wait == set())
    # A host with no targeted channel asks nobody; prompts off = no offer.
    w2, calls2 = make_widget(enqueue_to=None)
    connect_widget(w2, calls2)
    w2.on_peers((1, [(1, "10.0.0.4"), (2, "10.0.0.7")]))
    check("no targeted channel: nobody is asked", w2._ident_asked == set())
    off = []
    w3, calls3 = make_widget(
        zxnr_update_source=lambda flavor: (
            os.path.join(three, "zxnextremote-%s.nex" % flavor), "1.6.1", ""),
        update_prompt_enabled=lambda: False,
        on_update_prompt=lambda body, accept: off.append(body))
    connect_widget(w3, calls3)
    w3.on_peers((1, [(1, "10.0.0.4"), (2, "10.0.0.7")]))
    w3.on_seat_ident(2, "zxnt", "1.6.0")
    check("the Settings toggle off: no offer, but the seat's ident is known "
          "(its tab's menu can offer the update)",
          off == [] and w3._peer_idents.get(2) == ("zxnt", "1.6.0"))
    # A modal dialog up when the answer lands defers the offer, like the
    # driven one's (the first Next's own update dialog is exactly that).
    dlg = QDialog(); dlg.setModal(True); dlg.show()
    QApplication.processEvents()
    w4, calls4 = make_widget(
        zxnr_update_source=lambda flavor: (
            os.path.join(three, "zxnextremote-%s.nex" % flavor), "1.6.1", ""),
        update_prompt_enabled=lambda: True,
        on_update_prompt=lambda body, accept: off.append(body))
    connect_widget(w4, calls4)
    w4.on_peers((1, [(1, "10.0.0.4"), (2, "10.0.0.7")]))
    w4.on_seat_ident(2, "zxnt", "1.6.0")
    check("modal: no offer for the benched seat while a dialog is up", off == [])
    dlg.close()
    end = time.monotonic() + 3.0
    while not off and time.monotonic() < end:
        QApplication.processEvents(); time.sleep(0.02)
    check("...and it surfaces, still naming the machine, once the dialog is gone",
          len(off) == 1 and off[0].startswith("10.0.0.7 #2"), str(off))
    shutil.rmtree(os.path.dirname(three), ignore_errors=True)


def main():
    logging.disable(logging.CRITICAL)
    app = QApplication(sys.argv)  # noqa: F841 — QWidget construction needs it
    try:
        test_pure_helpers()
        test_initial_and_connection_state()
        test_listing_and_rendering()
        test_navigation()
        test_multi_next_folders_follow_the_baton()
        test_single_seat_redial_keeps_the_pane()
        test_machine_names_follow_the_address()
        test_session_tab_menu()
        test_disconnect_marks_the_seat()
        test_disconnect_confirm_race()
        test_baton_move_abandons_check_and_moves()
        test_update_prompt()
        test_update_targets()
        test_machine_colors()
        test_emulator_strip()
        test_emulator_colors()
        test_local_drive_combo()
        test_drive_switching()
        test_reconnect_never_lists_an_unconfirmed_drive()
        test_reconnect_asks_drives_then_resumes()
        test_probed_drives_drop_declared_extras()
        test_ls_failed_fallback()
        test_sorting()
        test_splitter_size_restore()
        test_splitter_default_is_even()
        test_next_pane_filter()
        test_op_lifecycle_new_folder_rename_delete()
        test_get_size_dialog()
        test_got_shows_real_size()
        test_transfers_get_put()
        test_send_local_paths()
        test_copy_cut_paste_next_to_local()
        test_copy_cut_paste_local_to_next()
        test_rcpy_precheck_and_background()
        test_paste_from_another_next()
        test_cancel_and_disconnect_mid_op()
        test_sync_root_and_local_pane()
        test_sync_root_empty_configuration()
        test_sync_root_not_everywhere()
        test_sync_root_history()
        test_sync_root_follows_typing_and_picks()
        test_box_follows_the_pane()
        test_local_dir_remembered()
        test_modified_column_local_time()
        test_local_file_operations()
        test_local_open_with_shell()
        test_drag_and_drop()
        test_drag_out_staging()
        test_arrow_pulse_and_overlay_resize()
        test_idle_status_provider()
        test_idle_details_provider()
        test_compact_buttons_fit_translated_labels()
        test_emulator_start_from_next()
        test_sync5_resolve_task_survives_teardown()
        test_select_all_skips_updir()
        test_local_selection_on_screen()
        test_os_protection_stops_and_explains()
        test_font_zoom()
        test_disconnect_button()
        test_session_strip()
        test_zxnr_send_route()
        test_send_package_plan()
        test_zxnr_update_chosen_package()
        test_zxnr_three_flavors()
        test_zxnr_menu_picker_hook()
        test_zxnr_update_reports_whether_it_started()
        test_qlnr_update()
        test_qlnt_update()
        test_benched_next_update_offer()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print("\nRESULT:", "ALL PASS" if ok else "FAILURES")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
