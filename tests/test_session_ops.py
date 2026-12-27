"""One operation per Next (9.8.4): the Remote Explorer widget's half.

The progress of a transfer used to be a MODAL dialog over a widget disabled
whole, with ONE operation state: with two Nexts on the line, the copy on
the first had to finish before anything could be done with the second.

Now the operation state is kept per seat, its progress is a panel embedded
under the Next listing (RemoteOpPanel), and only the Next pane of the seat
at work is blocked. The user can show another Next: the running operation
carries on on its own Next (its queued work moved to that seat's own queue
by the host's detach hook), a second, independent one can be started, and
every report of the worker says which seat it is about (on_seat_event).

A real widget, offscreen, on the harness of test_remote_explorer_widget.py;
the three worker hooks are fakes that record their calls:

    detach(sid, to_sid) -> int | None
    drain_to(sid) -> int
    cancel_transfer_for(sid) -> bool

The review round's fixes are pinned here too: an empty roster that no
`disconnected` comes with (the operation waits for its Next to dial back
in), a detach hook that delivers the new roster inside its own call, the
pane put back as it was left on a Next still at work, a local folder's
move deleting only what was sent, the cancel grace bound to its operation,
the source seat of another Next's paste counted as busy, the session tab
menu's refusals (a scripted QMenu) and Return on the panel's question.

The worker's half (the seat envelope, bench_work, drain_seat, the per-seat
cancel) is tests/test_seat_work.py; the pane's wiring tests/test_seat_wiring.py.
The last test here joins the halves: the real widget wired to the real
-listen worker the way the pane wires them, with two mock Nexts.
"""
import os
import queue
import shutil
import sys
import tempfile
import threading
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

import test_remote_explorer_widget as tw  # noqa: E402
import zxnu_remote_explorer as rex  # noqa: E402
from zxnu_remote_explorer import RemoteOpPanel, SessionTab  # noqa: E402

FAILS = []
PEERS = [(1, "10.0.0.5"), (2, "10.0.0.7")]
BUSY_LINE = "Busy - another operation is still running"


def check(name, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + name
          + ("" if cond or detail == "" else "  " + repr(detail)))
    if not cond:
        FAILS.append(name)


def settle(n=4):
    for _ in range(n):
        QApplication.processEvents()


def rig(name, hooks=True, detach_answer=3, **kw):
    """A widget with two Nexts seated, seat 1 driven and listed, and the
    three hooks recording: -> (widget, recorders, local root, hook log)."""
    root = tw.tdir(name)
    rec = {"detach": [], "drain_to": [], "cancel_for": [], "drain": [],
           "cancel": []}

    def detach(sid, to_sid):
        rec["detach"].append((sid, to_sid))
        return detach_answer

    def drain_to(sid):
        rec["drain_to"].append(sid)
        return 1

    def cancel_for(sid):
        rec["cancel_for"].append(sid)
        return True

    def drain():
        rec["drain"].append(1)
        return 1

    extra = dict(kw)
    if hooks:
        extra.update(detach=detach, drain_to=drain_to,
                     cancel_transfer_for=cancel_for)
    w, calls = tw.make_widget(
        local_start_dir=root, drain=drain,
        cancel_transfer=lambda: rec["cancel"].append(1) or True, **extra)
    w.on_peers((1, PEERS))
    tw.connect_widget(w, calls,
                      listing=[(False, 9, "boot.bas"), (True, 0, "GAMES")])
    return w, calls, root, rec


def files(root, *names):
    return [tw.tfile(root, n, b"0123456789") for n in names]


def switch(w, calls, to_sid, listing=()):
    """The roster the worker sends once the baton is on *to_sid*, then that
    Next's first answers."""
    w.on_peers((to_sid, PEERS))
    w.on_seat_event(to_sid, "drives", ("C", ["C", "M"]))
    w.on_seat_event(to_sid, "listing", ("/", list(listing)))


def targeted(calls):
    """What was sent to a seat's OWN queue - minus the ident question a
    benched seat is asked once (9.7.89), which is not this suite's."""
    return [c for c in calls["q_to"] if c[1][0] != "seat_version"]


def toasts(calls, title_part):
    return [t for t in calls["toasts"] if title_part in t[0]]


def next_working_widgets(w):
    return [w.next_view, w.next_path_edit, w.btn_new_folder, w.btn_rename,
            w.btn_delete, w._next_up_btn, w._next_refresh_btn,
            w.next_drive_combo, w.next_drive_add, w.btn_disconnect,
            w.btn_to_next, w.btn_to_local]


# ---------------------------------------------------------------------------
def test_panel_widget():
    """RemoteOpPanel on its own: the dialog's surface, embedded."""
    print("\n== the embedded panel ==")
    host = QWidget()
    panel = RemoteOpPanel(host)
    hits = []
    panel.cancel_requested.connect(lambda: hits.append(1))
    try:
        check("it has the dialog's surface",
              all(hasattr(panel, a) for a in (
                  "_spinner_label", "_action_label", "_file_label",
                  "_file_bar", "_bar", "_ask_row", "_ask_label", "_ask_yes",
                  "_ask_no", "_cancel_btn", "set_status", "set_progress",
                  "set_bar_text", "set_file_progress", "file_progress",
                  "set_cancel_note", "asking", "_ask_abort", "_ask_answer",
                  "_on_cancel_clicked", "reset", "set_cancelled")))
        check("hidden until its owner shows it, and no taller than it needs",
              panel.isHidden() and not panel.isVisible()
              and panel.sizePolicy().verticalPolicy()
              == panel.sizePolicy().Policy.Maximum)
        check("the spinner does not run while it is hidden",
              not panel._anim_timer.isActive())
        panel.reset("Uploading to the Next…", cancellable=True)
        panel.show()
        check("reset: the title, bars at zero, Cancel there",
              panel.title() == "Uploading to the Next…"
              and panel._bar.value() == 0 and panel.file_progress()[0] is False
              and not panel._cancel_btn.isHidden()
              and panel._cancel_btn.isEnabled() and not panel.asking())
        panel.set_status("Uploading\nfile.bin")
        panel.set_progress(40)
        panel.set_file_progress(70, "%p%   7 K / 10 K")
        check("status splits at the first newline; both bars are driven",
              panel._action_label.text() == "Uploading"
              and panel._file_label.text() == "file.bin"
              and panel._bar.value() == 40
              and panel.file_progress() == (True, 70, False))
        panel.set_progress(-1)
        check("a negative value is the busy bar", panel._bar.maximum() == 0)
        QTest.keyClick(panel, Qt.Key_Escape)
        check("Escape asks, in the Cancel button's place, and cancels nothing",
              panel.asking() and panel._cancel_btn.isHidden() and hits == []
              and "Abort" in panel._ask_label.text()
              and panel._ask_yes.text() == "Yes" and panel._ask_no.text() == "No")
        QTest.keyClick(panel, Qt.Key_N)
        check("N answers No", not panel.asking() and hits == []
              and not panel._cancel_btn.isHidden())
        QTest.keyClick(panel, Qt.Key_Escape)
        QTest.keyClick(panel, Qt.Key_Escape)
        check("Escape again answers No", not panel.asking() and hits == [])
        # Enter answers with the button that holds the focus: No, where the
        # question put it. (A QPushButton outside a dialog ignores Enter,
        # so the key arrives at the panel.)
        for key, name in ((Qt.Key_Return, "Return"), (Qt.Key_Enter, "Enter")):
            QTest.keyClick(panel, Qt.Key_Escape)
            asked = panel.asking()
            QTest.keyClick(panel, key)
            check(f"{name} on the question answers No: gone, nothing "
                  f"cancelled",
                  asked and not panel.asking() and hits == []
                  and not panel._cancel_btn.isHidden()
                  and panel._cancel_btn.isEnabled())
        QTest.keyClick(panel, Qt.Key_Return)
        check("Return with no question on screen asks nothing and cancels "
              "nothing", not panel.asking() and hits == [])
        QTest.keyClick(panel, Qt.Key_Escape)
        QTest.keyClick(panel, Qt.Key_Y)
        check("Y is the Cancel button: one request, the panel stays",
              hits == [1] and not panel.asking() and not panel.isHidden()
              and not panel._cancel_btn.isEnabled()
              and panel._action_label.text().startswith("Cancelling"))
        panel.set_status("Uploading\nother.bin")
        check("the status is muted once cancelled",
              panel._action_label.text().startswith("Cancelling"))
        panel.set_cancel_note("Cancelling — stopping\ndetail")
        check("...and the cancel note still writes",
              panel._action_label.text() == "Cancelling — stopping"
              and panel._file_label.text() == "detail")
        QTest.keyClick(panel, Qt.Key_Escape)
        check("once cancelling, Escape asks nothing more", not panel.asking())
        # an operation that cannot be cancelled: no button, Escape is inert
        panel.reset("Copying on the Next…", cancellable=False,
                    esc_asks=False)
        QTest.keyClick(panel, Qt.Key_Escape)
        panel._on_cancel_clicked()
        check("not cancellable: no Cancel button, Escape and the slot do "
              "nothing",
              panel._cancel_btn.isHidden() and not panel.asking()
              and hits == [1])
        # the look of an operation ALREADY being cancelled, rendered again
        panel.reset("Uploading to the Next…", cancellable=True)
        panel.set_status("Uploading\nfile.bin")
        panel.set_cancelled("Cancelling — will stop\nafter this file")
        check("set_cancelled: Cancel greyed, the note shown, the status muted",
              not panel._cancel_btn.isEnabled()
              and panel._action_label.text() == "Cancelling — will stop"
              and panel._file_label.text() == "after this file")
        panel.set_status("Uploading\nnext.bin")
        check("...and it stays muted",
              panel._file_label.text() == "after this file")
        # the spinner runs only while the panel is really on screen
        host.resize(400, 200)
        host.show()
        settle()
        check("on screen: the spinner runs", panel._anim_timer.isActive())
        panel.hide()
        settle()
        check("hidden again: it stops", not panel._anim_timer.isActive())
    finally:
        host.deleteLater()


def test_session_tab_busy():
    print("\n== a session tab shows a busy Next ==")
    tab = SessionTab("10.0.0.5 #1", False, None)
    try:
        check("idle by default", tab.busy() is None)
        for given, want in ((-1, -1), (0, 0), (42, 42), (250, 100),
                            (-7, -1), ("x", -1), (None, None)):
            tab.set_busy(given)
            check(f"set_busy({given!r}) -> {want!r}", tab.busy() == want,
                  tab.busy())
        tab.set_busy(60)
        img = tab.grab().toImage()
        check("a busy tab paints (the line sits on its inner edge)",
              not img.isNull()
              and img.pixelColor(2, tab.height() - 8)
              != img.pixelColor(tab.width() // 2, 3))
    finally:
        tab.deleteLater()


def test_two_nexts_two_operations():
    """Cases 1 to 4: an upload on seat 1, another Next shown, a second
    upload there, the reports told apart, seat 1 finishing unseen."""
    print("\n== two Nexts, two operations ==")
    w, calls, root, rec = rig("ops_two")
    fa, fb, fc, fd, fe = files(root, "a.bin", "b.bin", "c.bin", "d.bin",
                               "e.bin")
    done1, done2 = [], []

    # ---- 1. an upload of three files starts on seat 1
    check("premise: two session tabs, seat 1 lit",
          len(w._session_tabs) == 2 and isinstance(w._session_tabs, list)
          and w._session_tab_by_sid[1]._active
          and not w._session_tab_by_sid[2]._active)
    check("idle: the pane may show another Next", w.can_show_another() is True)
    r = w.send_local_paths([fa, fb, fc], on_done=lambda ok, f: done1.append(ok))
    q = tw.drain(calls)
    check("the upload is queued on the SHARED queue, as with one Next",
          r == "queued" and [c[0] for c in q] == ["put", "put", "put"]
          and calls["q_to"] == [], (q, calls["q_to"]))
    check("the pane of seat 1 is blocked - the widget is not",
          w.op_blocked() and w.isEnabled() and w._op_active
          and w.seat_busy() and w.seat_busy(1) and w.any_op_active())
    check("a plain upload and a detach hook: it may still show another one",
          w.can_show_another() is True)
    check("the session tabs and the machine list stay usable",
          w.next_session_strip.isEnabled() and w.next_machine_combo.isEnabled()
          and w.next_machine_name_btn.isEnabled())
    check("the local pane and both filter boxes stay usable",
          w.local_view.isEnabled() and w.local_path_edit.isEnabled()
          and w.local_filter_edit.isEnabled()
          and w.next_filter_edit.isEnabled())
    check("the panel is not up before its delay",
          w.op_panel.isHidden() and w._op_dialog is None)
    w._show_op_dialog_if_running()
    check("...and shows under the listing after it",
          not w.op_panel.isHidden() and w._op_dialog is w.op_panel
          and w.op_panel.title() == "Sending to the Next…"
          and w.next_container.layout().indexOf(w.op_panel)
          == w.next_container.layout().count() - 1,
          w.op_panel.title())
    off = [x for x in next_working_widgets(w) if x.isEnabled()]
    check("every working widget of the Next pane is disabled", off == [],
          [type(x).__name__ for x in off])
    w._next_up_clicked()
    w._next_refresh_clicked()
    w.refresh()
    w._on_drive_changed("M")
    w.next_path_edit.setText("/GAMES")
    w._on_next_path_edit()
    w._next_double_clicked(w.next_model.index(1, 0))
    w._disconnect_peer()
    w._add_drive_clicked()
    check("the pane's navigation entry points queue nothing meanwhile",
          tw.drain(calls) == [] and w._cwd == "/", w._cwd)
    check("seat 1's tab shows it is busy, seat 2's does not",
          w._session_tab_by_sid[1].busy() == 0
          and w._session_tab_by_sid[2].busy() is None,
          w._session_tab_by_sid[1].busy())

    # ---- 2. the user shows the other Next
    w._request_machine(2)
    check("the pick detaches the operation and hands the baton in ONE call",
          rec["detach"] == [(1, 2)] and tw.drain(calls) == []
          and calls["q_to"] == [] and tw.logged(calls, "carries on"),
          (rec["detach"], calls["q"]))
    check("...and nothing changed on screen until the roster says so",
          w.op_blocked() and not w.op_panel.isHidden())
    w.on_peers((2, PEERS))
    q = tw.drain(calls)
    check("seat 2 on show: its pane is free, the panel is gone",
          not w.op_blocked() and w.op_panel.isHidden()
          and w._op_dialog is None and not w._op_active
          and w.btn_to_next.isEnabled() and w.next_view.isEnabled())
    check("...and it is asked for its version, drives and listing",
          q == [("version",), ("drives",), ("ls", "/")], q)
    w.on_seat_event(2, "drives", ("C", ["C", "M"]))
    w.on_seat_event(2, "listing", ("/", [(False, 5, "two.txt")]))
    tw.drain(calls)
    w.refresh()
    check("refresh() lists seat 2 although seat 1 is still at work",
          tw.drain(calls) == [("ls", "/")] and tw.next_names(w) == ["two.txt"])
    check("seat 1's operation is still running, benched",
          w.any_op_active() and w.seat_busy(1) and not w.seat_busy()
          and not w.seat_busy(2) and w._seat_bags[1]._op_active
          and w._seat_bags[1]._op_detached and w._seat_bags[1]._op_total == 3)
    check("the rebuilt tabs still say which Next is busy",
          w._session_tab_by_sid[1].busy() == 0
          and w._session_tab_by_sid[2].busy() is None
          and w._session_tab_by_sid[2]._active)

    # ---- 3. a second, independent upload on seat 2
    r = w.send_local_paths([fd, fe], on_done=lambda ok, f: done2.append(ok))
    q = tw.drain(calls)
    check("the second upload goes to the SHARED queue (seat 2 serves it)",
          r == "queued" and [c[0] for c in q] == ["put", "put"]
          and targeted(calls) == [], (q, calls["q_to"]))
    w._show_op_dialog_if_running()
    check("the panel is seat 2's now", not w.op_panel.isHidden()
          and w._op_dialog is w.op_panel and w.op_blocked()
          and w._op_total == 2)
    w.on_seat_event(1, "put_done", (True, "/a.bin"))
    w.on_seat_event(2, "put_done", (True, "/d.bin"))
    check("interleaved reports: each operation counts only its own",
          w._seat_bags[1]._op_completed == 1
          and w._seat_bags[2]._op_completed == 1
          and w._seat_bags[1]._op_total == 3
          and w._seat_bags[2]._op_total == 2,
          (w._seat_bags[1]._op_completed, w._seat_bags[2]._op_completed))
    check("a report of the benched seat asks for no listing of the pane",
          tw.drain(calls) == [], calls["q"])
    before = (w.op_panel._bar.value(), w.op_panel._file_label.text(),
              w.op_panel.file_progress())
    w.on_seat_event(1, "xfer_progress", ("put", "/b.bin", 5000, 10000))
    after = (w.op_panel._bar.value(), w.op_panel._file_label.text(),
             w.op_panel.file_progress())
    check("seat 1's progress does not touch the panel showing seat 2",
          before == after and "b.bin" not in w.op_panel._file_label.text(),
          (before, after))
    check("...it is kept for seat 1, and its tab moves",
          w._seat_bags[1]._op_file == ("b.bin", 5000, 10000)
          and "b.bin" in w._seat_bags[1]._op_status
          and w._session_tab_by_sid[1].busy() == 33,
          (w._seat_bags[1]._op_status, w._session_tab_by_sid[1].busy()))
    w.on_seat_event(2, "xfer_progress", ("put", "/e.bin", 2500, 10000))
    check("seat 2's progress drives the panel",
          w.op_panel.file_progress() == (True, 25, False)
          and "e.bin" in w.op_panel._file_label.text()
          and w.op_panel._bar.value() == 50,
          (w.op_panel.file_progress(), w.op_panel._bar.value()))
    w.on_seat_event(1, "listing", ("/OTHER", [(False, 1, "late.txt")]))
    w.on_seat_event(1, "drives", ("D", ["D"]))
    w.on_seat_event(1, "free_space", ("C", 12345))
    w.on_seat_event(1, "ident", ("sync", "1.0.0"))
    w.on_seat_event(1, "ls_failed", ("/",))
    check("a view-level report from the benched seat is dropped",
          w._cwd == "/" and tw.next_names(w) == ["two.txt"]
          and w._drives == ["C", "M"] and w._free_space.get("C") != 12345
          and w._peer_idents.get(2) is None and tw.drain(calls) == [],
          (w._cwd, tw.next_names(w), w._drives))
    # "Drive not mounted" explains a failure of that seat's OWN command:
    # it is said (the toast), and the pane on show is left alone.
    calls["toasts"].clear()
    w.on_seat_event(1, "invalid_drive", ("C",))
    check("a benched seat's invalid drive is said, and moves no pane",
          len(toasts(calls, "Drive not mounted")) == 1
          and w._cwd == "/" and tw.next_names(w) == ["two.txt"]
          and w._invalid_drives == set() and tw.drain(calls) == [],
          (w._cwd, w._invalid_drives, calls["toasts"]))

    # ---- 4. seat 1's operation finishes while benched
    calls["toasts"].clear()
    w.on_seat_event(1, "put_done", (True, "/b.bin"))
    check("not finished yet: nobody was told", done1 == [] and calls["toasts"] == [])
    w.on_seat_event(1, "put_done", (True, "/c.bin"))
    check("seat 1 finished unseen: its on_done fired once, ok",
          done1 == [True] and not w.seat_busy(1)
          and not w._seat_bags[1]._op_active, done1)
    green = toasts(calls, "Operation finished on another Next")
    check("the green toast names the machine and the operation",
          len(green) == 1 and green[0][2] == "green"
          and "10.0.0.5 #1" in green[0][1]
          and "Sending to the Next" in green[0][1], calls["toasts"])
    check("no listing and no free-space read was queued for it",
          tw.drain(calls) == [] and targeted(calls) == [], calls["q"])
    check("seat 2's operation is untouched, its panel still up",
          w._op_active and w._op_completed == 1 and w.op_blocked()
          and not w.op_panel.isHidden() and done2 == []
          and w._session_tab_by_sid[1].busy() is None
          and w._session_tab_by_sid[2].busy() is not None)
    w.on_seat_event(2, "put_done", (True, "/e.bin"))
    q = tw.drain(calls)
    check("seat 2's ends on show: unblocked, panel gone, one ls + free",
          done2 == [True] and not w.op_blocked() and w.op_panel.isHidden()
          and q == [("ls", "/"), ("free", "C")] and not w.any_op_active()
          and len(toasts(calls, "finished on another Next")) == 1, q)
    w.on_disconnected()
    w.deleteLater()


def test_benched_move_queues_on_its_own_seat():
    """Case 3's other half: what a benched operation queues LATER (a move's
    delete, after its mark) goes to its own seat's queue."""
    print("\n== a benched move deletes on its own Next ==")
    w, calls, root, rec = rig("ops_move")
    tw.select_next(w, "boot.bas")
    w._copy_next("cut")
    w._paste_into_local()
    q = tw.drain(calls)
    check("the move queues get + mark on the shared queue",
          [c[0] for c in q] == ["get", "mark"] and len(w._cut_jobs) == 1, q)
    token = q[1][1]
    w._request_machine(2)
    switch(w, calls, 2)
    tw.drain(calls)
    check("the benched move keeps its job (the mark will come from seat 1)",
          rec["detach"] == [(1, 2)] and len(w._seat_bags[1]._cut_jobs) == 1
          and w._cut_jobs == [] and not tw.logged(calls, "kept their sources"))
    local = tw.tfile(root, "boot.bas", b"123456789")
    w.on_seat_event(1, "got", ("/boot.bas", local))
    w.on_seat_event(1, "marked", (token,))
    check("the delete of its source goes to seat 1's OWN queue",
          targeted(calls) == [(1, ("rm", "/boot.bas"))]
          and tw.drain(calls) == [] and w._seat_bags[1]._op_total == 3,
          (calls["q_to"], calls["q"]))
    calls["toasts"].clear()
    w.on_seat_event(1, "op_done", (True, "rm", "/boot.bas"))
    check("...and the move ends there, announced by a toast",
          not w.seat_busy(1) and len(toasts(calls, "finished on another Next")) == 1
          and tw.drain(calls) == [], calls["toasts"])
    # a mark answered by the Next on show finds no job of its own
    w.on_seat_event(2, "marked", (token,))
    check("a stray mark on the other seat deletes nothing",
          targeted(calls) == [(1, ("rm", "/boot.bas"))]
          and tw.drain(calls) == [])
    w.on_disconnected()
    w.deleteLater()


def test_switch_back_and_cancel():
    """Case 5: back on a Next still at work - the block and the panel come
    back as they were; Cancel there is that seat's alone."""
    print("\n== back on a busy Next ==")
    w, calls, root, rec = rig("ops_back")
    fa, fb, fc = files(root, "a.bin", "b.bin", "c.bin")
    done = []
    w.send_local_paths([fa, fb, fc], on_done=lambda ok, f: done.append(ok))
    w._show_op_dialog_if_running()
    w.on_seat_event(1, "put_done", (True, "/a.bin"))
    w.on_seat_event(1, "xfer_progress", ("put", "/b.bin", 5000, 10000))
    check("premise: the panel shows the file moving",
          w.op_panel.file_progress() == (True, 50, False)
          and w.op_panel._bar.value() == 33
          and "b.bin" in w.op_panel._file_label.text())
    w._request_machine(2)
    switch(w, calls, 2)
    tw.drain(calls)
    w.on_seat_event(1, "xfer_progress", ("put", "/b.bin", 8000, 10000))
    check("away: nothing of it on screen", not w.op_blocked()
          and w.op_panel.isHidden())
    w._request_machine(1)
    check("seat 2 is idle: a plain switch request, nothing to detach",
          tw.drain(calls) == [("select_next", 1)] and rec["detach"] == [(1, 2)])
    w.on_peers((1, PEERS))
    q = tw.drain(calls)
    check("back on seat 1: blocked again, no listing asked mid-operation",
          w.op_blocked() and w._op_active and not w.next_view.isEnabled()
          and q == [("version",), ("drives",)], q)
    check("the panel is back with the stored title, status and progress",
          not w.op_panel.isHidden() and w._op_dialog is w.op_panel
          and w.op_panel.title() == "Sending to the Next…"
          and "b.bin" in w.op_panel._file_label.text()
          and w.op_panel.file_progress() == (True, 80, False)
          and w.op_panel._bar.value() == 33,
          (w.op_panel.title(), w.op_panel._file_label.text(),
           w.op_panel.file_progress(), w.op_panel._bar.value()))
    w.on_seat_event(1, "drives", ("C", ["C", "M"]))
    check("the drives answer landing mid-operation does not unblock the pane",
          w.op_blocked() and not w.next_drive_combo.isEnabled()
          and not w.next_drive_add.isEnabled()
          and w.next_drive_combo.count() == 2)
    QTest.mouseClick(w.op_panel._cancel_btn, Qt.LeftButton)
    check("Cancel drains seat 1's own queue and ends ITS transfer",
          rec["drain_to"] == [1] and rec["cancel_for"] == [1]
          and rec["drain"] == [] and rec["cancel"] == []
          and w._op_cancelled, rec)
    check("...the panel says so, and waits for the file in flight",
          w._op_active and w._op_completed == 2
          and "stopping the transfer in flight" in w.op_panel._action_label.text()
          and not w.op_panel._cancel_btn.isEnabled(),
          w.op_panel._action_label.text())
    # away and back mid-cancel: the panel is rendered as cancelling again
    w._request_machine(2)
    switch(w, calls, 2)
    w._request_machine(1)
    w.on_peers((1, PEERS))
    check("mid-cancel, back again: still shown as being cancelled",
          not w.op_panel.isHidden()
          and "stopping the transfer in flight" in w.op_panel._action_label.text()
          and not w.op_panel._cancel_btn.isEnabled(),
          w.op_panel._action_label.text())
    tw.drain(calls)
    calls["toasts"].clear()
    w.on_seat_event(1, "put_done", (False, "/b.bin"))
    q = tw.drain(calls)
    check("the put's own report ends it: on show, so one ls + free, no toast",
          not w._op_active and not w.op_blocked() and w.op_panel.isHidden()
          and done == [False] and q == [("ls", "/"), ("free", "C")]
          and calls["toasts"] == [], (q, calls["toasts"], done))
    w.on_disconnected()
    w.deleteLater()


def test_timers_belong_to_their_seat():
    """The panel's delay acts on the Next on show; the cancel grace on the
    seat whose operation was cancelled, whichever Next is shown by then."""
    print("\n== timers ==")
    w, calls, root, rec = rig("ops_timers")
    fa, fb, fd = files(root, "a.bin", "b.bin", "d.bin")
    w.send_local_paths([fa, fb])
    check("no panel at once", w.op_panel.isHidden())
    end = time.monotonic() + 3.0
    while w.op_panel.isHidden() and time.monotonic() < end:
        QApplication.processEvents()
        time.sleep(0.01)
    check("the panel appears by itself after its delay",
          not w.op_panel.isHidden() and w._op_dialog is w.op_panel)
    grace = rex.RE_CANCEL_GRACE_MS
    rex.RE_CANCEL_GRACE_MS = 80
    try:
        tw.drain(calls)
        w._on_op_cancel()              # one put dropped, one in flight
        check("premise: the cancel waits for the put in flight",
              w._op_active and w._op_cancelled and rec["drain"] == [1])
        w._request_machine(2)          # ...and the user shows the other Next
        switch(w, calls, 2)
        done2 = []
        w.send_local_paths([fd], on_done=lambda ok, f: done2.append(ok))
        calls["toasts"].clear()
        end = time.monotonic() + 3.0
        while w.seat_busy(1) and time.monotonic() < end:
            QApplication.processEvents()
            time.sleep(0.01)
    finally:
        rex.RE_CANCEL_GRACE_MS = grace
    check("the grace ran out for SEAT 1's operation, benched as it is",
          not w.seat_busy(1) and tw.logged(calls, "stopped waiting"))
    check("...and left the operation of the Next on show alone",
          w._op_active and not w._op_cancelled and w._op_total == 1
          and w.op_blocked() and done2 == [])
    check("a cancelled operation ends without a toast, seen or not",
          calls["toasts"] == [], calls["toasts"])
    w.on_disconnected()
    w.deleteLater()


def test_seat_leaves_mid_operation():
    """Case 6."""
    print("\n== a Next leaves mid-operation ==")
    # (a) the Next on show, its operation NOT detached
    w, calls, root, rec = rig("ops_left_a")
    fa, fb = files(root, "a.bin", "b.bin")
    done = []
    w.send_local_paths([fa, fb], on_done=lambda ok, f: done.append(ok))
    w._show_op_dialog_if_running()
    tw.drain(calls)
    calls["toasts"].clear()
    w.on_peers((2, [(2, "10.0.0.7")]))
    red = toasts(calls, "Operation interrupted")
    check("its operation ends: on_done once, not ok", done == [False], done)
    check("...with the red toast naming the machine and the operation",
          len(red) == 1 and red[0][2] == "red" and "10.0.0.5 #1" in red[0][1]
          and "Sending to the Next" in red[0][1], calls["toasts"])
    check("...and the rest of its batch is dropped from the SHARED queue",
          rec["drain"] == [1] and rec["drain_to"] == [])
    check("the pane, now on seat 2, is free and no bag is kept for seat 1",
          not w.op_blocked() and w.op_panel.isHidden() and not w.any_op_active()
          and 1 not in w._seat_bags and not w._op_active)
    tw.drain(calls)
    w.on_seat_event(1, "put_done", (False, "/a.bin"))
    check("a last word from the seat that left changes nothing",
          1 not in w._seat_bags and not w.any_op_active()
          and tw.drain(calls) == [] and done == [False])
    w.on_disconnected()
    w.deleteLater()

    # (b) a benched Next whose operation is detached, another one at work
    w, calls, root, rec = rig("ops_left_b")
    fa, fb, fd, fe = files(root, "a.bin", "b.bin", "d.bin", "e.bin")
    done1, done2 = [], []
    w.send_local_paths([fa, fb], on_done=lambda ok, f: done1.append(ok))
    w._request_machine(2)
    switch(w, calls, 2)
    w.send_local_paths([fd, fe], on_done=lambda ok, f: done2.append(ok))
    w._show_op_dialog_if_running()
    w.on_seat_event(2, "put_done", (True, "/d.bin"))
    tw.drain(calls)
    calls["toasts"].clear()
    w.on_peers((2, [(2, "10.0.0.7")]))
    check("the benched seat's operation ends: on_done not ok, red toast",
          done1 == [False] and len(toasts(calls, "Operation interrupted")) == 1
          and "10.0.0.5 #1" in toasts(calls, "Operation interrupted")[0][1],
          (done1, calls["toasts"]))
    check("its work was on its own queue: the shared queue is NOT drained",
          rec["drain"] == [] and rec["drain_to"] == [])
    check("the other seat's operation goes on, panel and all",
          w._op_active and w._op_completed == 1 and w._op_total == 2
          and w.op_blocked() and not w.op_panel.isHidden() and done2 == []
          and tw.drain(calls) == [], calls["q"])
    w.on_seat_event(2, "put_done", (True, "/e.bin"))
    check("...to its own end", done2 == [True] and not w.any_op_active())
    w.on_disconnected()
    w.deleteLater()


def test_baton_moved_by_somebody_else():
    """on_peers' rule (b): the baton left a busy seat that is still seated
    (the MCP server's next_select) - the widget catches up."""
    print("\n== the baton is moved by somebody else ==")
    w, calls, root, rec = rig("ops_stolen")
    tw.select_next(w, "boot.bas")
    w._copy_next("cut")
    w._paste_into_local()
    tw.drain(calls)
    w.on_peers((2, PEERS))
    check("the work is moved to its seat's queue, with no baton change",
          rec["detach"] == [(1, None)] and w._seat_bags[1]._op_detached
          and w._seat_bags[1]._op_active)
    check("...and the move keeps its job",
          len(w._seat_bags[1]._cut_jobs) == 1
          and not tw.logged(calls, "kept their sources"))
    w.on_disconnected()
    w.deleteLater()

    # no hook to move the work: it must not be served to the other Next
    w, calls, root, rec = rig("ops_stolen_nohook", hooks=False)
    done = []
    fa, fb = files(root, "a.bin", "b.bin")
    w.send_local_paths([fa, fb], on_done=lambda ok, f: done.append(ok))
    tw.select_next(w, "boot.bas")
    tw.drain(calls)
    w.on_peers((2, PEERS))
    check("without the hook the operation is stopped and its batch dropped",
          done == [False] and rec["drain"] == [1] and not w.any_op_active()
          and tw.logged(calls, "it was stopped"), (done, rec))
    w.on_disconnected()
    w.deleteLater()

    # a chain that reads the pane at a later stage never goes on unseen
    w, calls, root, rec = rig("ops_stolen_chain")
    w.on_listing("/", [(False, 9, "pack.zip")])
    w._remote_unzip("/pack.zip")
    q = tw.drain(calls)
    tmp = q[0][2]
    check("premise: the remote unzip's download is queued",
          q[0][:2] == ("get", "/pack.zip") and os.path.isdir(tmp), q)
    w.on_peers((2, PEERS))
    switch(w, calls, 2)
    tw.drain(calls)
    tw.tfile(tmp, "pack.zip", b"PK")
    w.on_seat_event(1, "got", ("/pack.zip", os.path.join(tmp, "pack.zip")))
    settle()
    check("its next stage does not run against the other Next's pane",
          not w.any_op_active() and not os.path.exists(tmp)
          and not any(c[0] in ("put", "mkdir") for c in tw.drain(calls))
          and targeted(calls) == []
          and tw.logged(calls, "nothing changed on the Next"), calls["log"][-3:])
    w.on_disconnected()
    w.deleteLater()


def test_refusals():
    """Case 7."""
    print("\n== refusals ==")
    # a pick while a paste check is pending
    w, calls, root, rec = rig("ops_ref_check")
    tw.select_next(w, "GAMES")
    w._copy_next("copy")
    w.on_listing("/dst", [])
    w._paste_into_next()
    tw.drain(calls)
    w._request_machine(2)
    check("a pick during the paste check is refused, nothing queued",
          rec["detach"] == [] and tw.drain(calls) == []
          and w._precheck is not None and tw.logged(calls, "before switching")
          and w.next_machine_combo.currentData() == 1)
    check("...and can_show_another() says so beforehand",
          w.can_show_another() is False)
    w.on_disconnected()
    w.deleteLater()

    # a pick while an operation that cannot carry on unseen runs
    w, calls, root, rec = rig("ops_ref_chain")
    tw.select_next(w, "GAMES")
    w._get_size_selected()
    check("premise: a size measure is running",
          tw.drain(calls) == [("fsize", "/GAMES")] and w._op_active
          and not w._op_detachable)
    w._request_machine(2)
    check("a pick during a non-detachable operation is refused",
          rec["detach"] == [] and tw.drain(calls) == [] and w.op_blocked()
          and tw.logged(calls, "before switching"))
    check("...and can_show_another() says so beforehand",
          w.can_show_another() is False)
    w.on_disconnected()
    w.deleteLater()

    # a drag's staging download
    w, calls, root, rec = rig("ops_ref_stage")
    st = w._begin_drag_stage([("/boot.bas", False)])
    tw.drain(calls)
    w._request_machine(2)
    check("a pick during a drag's staging download is refused",
          st is not None and rec["detach"] == [] and tw.drain(calls) == []
          and not w.op_blocked() and not w.any_op_active() and w._op_active
          and tw.logged(calls, "before switching"))
    w.on_disconnected()
    w.deleteLater()

    # no detach hook at all (an older host)
    w, calls, root, rec = rig("ops_ref_nohook", hooks=False)
    idle = w.can_show_another()
    w.send_local_paths(files(root, "a.bin"))
    tw.drain(calls)
    check("no detach hook: another Next may be shown while idle, not "
          "mid-operation", idle is True and w.can_show_another() is False)
    w._request_machine(2)
    check("with no detach hook a pick mid-operation is refused, as before",
          tw.drain(calls) == [] and w.op_blocked()
          and tw.logged(calls, "before switching")
          and not w._seat_bags[1]._op_detached)
    w._on_op_cancel()
    check("...and Cancel is the shared drain and the hook that names no seat",
          rec["drain"] == [1] and rec["cancel"] == [1])
    w.on_disconnected()
    w.deleteLater()

    # a detach hook that could not (the server is gone, the seat left)
    w, calls, root, rec = rig("ops_ref_none", detach_answer=None)
    w.send_local_paths(files(root, "a.bin"))
    tw.drain(calls)
    w._request_machine(2)
    check("a detach that answers None is a refusal too",
          rec["detach"] == [(1, 2)] and tw.drain(calls) == []
          and not w._seat_bags[1]._op_detached
          and tw.logged(calls, "before switching"))
    w.on_disconnected()
    w.deleteLater()

    # the update doors, and the update offer, while the seat is at work
    prompts = []
    w, calls, root, rec = rig(
        "ops_ref_update",
        sync5_update_source=lambda: ("C:/x/sync5", "99.0.0", ""),
        zxnr_update_source=lambda flavor: ("C:/x/zxnextremote-n2n.nex",
                                           "99.0.0", ""),
        qlnr_update_source=lambda flavor: ("C:/x/qlnextremote_exe",
                                           "99.0.0", ""),
        update_prompt_enabled=lambda: True,
        on_update_prompt=lambda body, accept: prompts.append(body))
    w.send_local_paths(files(root, "a.bin"))
    tw.drain(calls)
    calls["log"].clear()
    calls["toasts"].clear()
    w._update_dot_on_session(1, "5.9.0")
    r_zx = w._update_zxnr_on_session(1, "n2n", "1.0.3")
    r_ql = w._update_qlnr_on_session(1, "1.0.0")
    check("the three update doors refuse while that Next is at work",
          not w._sync5_resolving and r_zx is False and r_ql is False
          and sum(BUSY_LINE in s for s in calls["log"]) == 3
          and targeted(calls) == [] and tw.drain(calls) == [], calls["log"])
    # These doors are reached from a toast, a tab's menu and the itch.io
    # tab, none of which shows the NextSync console: said on screen too.
    busy = toasts(calls, "Remote Explorer is busy")
    check("...each with the yellow 'Remote Explorer is busy' toast",
          len(busy) == 3 and all(t[2] == "yellow" and t[1] for t in busy)
          and len(calls["toasts"]) == 3, calls["toasts"])
    w.on_ident("sync", "5.9.0")
    check("the update offer waits while its Next is at work",
          prompts == [] and w._update_prompt_retry)
    w._request_machine(2)
    switch(w, calls, 2)
    calls["log"].clear()
    w._update_dot_on_session(1, "5.9.0")
    n_toasts = len(toasts(calls, "Remote Explorer is busy"))
    check("...benched or not",
          not w._sync5_resolving and any(BUSY_LINE in s for s in calls["log"])
          and w._refuse_if_seat_busy(2) is False)
    check("an idle seat's door refuses nothing and toasts nothing",
          len(toasts(calls, "Remote Explorer is busy")) == n_toasts)
    w.on_seat_event(1, "put_done", (True, "/a.bin"))
    end = time.monotonic() + 4.0
    while not prompts and time.monotonic() < end:
        QApplication.processEvents()
        time.sleep(0.02)
    check("...and is made once the operation is over, naming the machine",
          len(prompts) == 1 and prompts[0].startswith("10.0.0.5 #1"), prompts)
    w.on_disconnected()
    w.deleteLater()


def test_paste_between_nexts_routing():
    """A paste between Nexts is an operation of the Next pasted INTO, with
    its gets on the source seat: that seat's reports are the paste's."""
    print("\n== a paste between Nexts, by seat ==")
    w, calls, root, rec = rig("ops_xnext")
    tw.select_next(w, "boot.bas")
    w._copy_next("copy")
    w._request_machine(2)
    switch(w, calls, 2)
    for r_ in calls.values():
        r_.clear()
    w._paste_into_next()
    check("the get goes to the source seat's own queue",
          len(calls["q_to"]) == 1 and calls["q_to"][0][0] == 1
          and calls["q_to"][0][1][:2] == ("get", "/boot.bas")
          and w._op_active and w._xnext is not None, calls["q_to"])
    w._request_machine(1)
    check("...and the paste cannot be left behind (it reads the pane later)",
          tw.drain(calls) == [] and rec["detach"] == []
          and tw.logged(calls, "before switching"))
    stage = calls["q_to"][0][1][2]
    w.on_seat_event(1, "xfer_progress", ("get", "/boot.bas", 4, 9))
    check("the source seat's progress is the paste's",
          w._op_file == ("boot.bas", 4, 9), w._op_file)
    # The source seat is at work too: nothing else may start on it, its
    # update door and its tab's Disconnect are refused, its tab says so.
    calls["toasts"].clear()
    check("the source seat counts as busy while the paste fetches from it",
          w._seat_op_running(1) and w.seat_busy(1) and w._seat_claimed(1)
          and not w._seat_claimed(2)
          and w._refuse_if_seat_busy(1)
          and len(toasts(calls, "Remote Explorer is busy")) == 1
          and w._session_tab_by_sid[1].busy() == -1,
          (w._session_tab_by_sid[1].busy(), calls["toasts"]))
    tw.tfile(stage, "boot.bas", b"123456789")
    w.on_seat_event(1, "got", ("/boot.bas", os.path.join(stage, "boot.bas")))
    check("the source seat's report ends the download leg of seat 2's paste",
          not w._op_active and w._xnext is None
          and len(targeted(calls)) == 1, (w._op_title, calls["q_to"]))
    tw.drain(calls)
    settle()
    q = tw.drain(calls)
    check("...and the upload leg follows, on the Next on show",
          any(c[0] == "put" for c in q) and w._op_active
          and w._bag_key() == 2, q)
    w.on_seat_event(2, "put_done", (True, "/boot.bas"))
    check("the paste is over", not w.any_op_active())
    shutil.rmtree(os.path.dirname(stage), ignore_errors=True)
    w.on_disconnected()
    w.deleteLater()

    # refused while the source Next has an operation of its own
    w, calls, root, rec = rig("ops_xnext_busy")
    tw.select_next(w, "boot.bas")
    w._copy_next("copy")
    w.send_local_paths(files(root, "a.bin"))
    w._request_machine(2)
    switch(w, calls, 2)
    for r_ in calls.values():
        r_.clear()
    w._paste_into_next()
    check("no paste from a Next that is at work itself",
          calls["q_to"] == [] and tw.drain(calls) == [] and not w._op_active
          and tw.logged(calls, BUSY_LINE), (calls["q_to"], calls["log"]))
    w._paste_into_local()
    check("...into the local pane either",
          calls["q_to"] == [] and tw.drain(calls) == [] and not w._op_active)
    w.on_disconnected()
    w.deleteLater()

    # The SOURCE seat becomes the Next on show while the paste still
    # fetches from it (somebody else moved the baton): it has no operation
    # of its own, and still nothing may be started on it.
    w, calls, root, rec = rig("ops_xnext_claimed")
    tw.select_next(w, "boot.bas")
    w._copy_next("copy")
    w._request_machine(2)
    switch(w, calls, 2)
    for r_ in calls.values():
        r_.clear()
    w._paste_into_next()
    stage = calls["q_to"][0][1][2]
    w.on_peers((1, PEERS))
    bag1, bag2 = w._seat_bags.get(1), w._seat_bags.get(2)
    check("premise: seat 1 on show with no operation of its own, the "
          "paste still out on it",
          w._peer_active == 1 and not w._op_active
          and (bag1 is None or not bag1._op_active)
          and bag2 is not None and bag2._op_active
          and bag2._xnext is not None and bag2._xnext.get("src_sid") == 1,
          (w._peer_active, w._op_active))
    check("the seat on show counts as busy: it is the paste's source",
          w._seat_claimed(1) and w._seat_op_running(1) and w.seat_busy()
          and w.seat_busy(1) and w.any_op_active())
    for r_ in calls.values():
        r_.clear()
    check("_busy_refused() refuses there, and says so",
          w._busy_refused() is True and tw.logged(calls, BUSY_LINE))
    ran, done = [], []
    w._run_op("Probe…", lambda: ran.append(1) or w._enqueue(("mkdir", "/x")),
              on_done=lambda ok, f: done.append(ok))
    check("_run_op starts nothing on it: its function is not even called",
          ran == [] and done == [] and tw.drain(calls) == []
          and targeted(calls) == [] and not w._op_active
          and (w._seat_bags.get(1) is None
               or not w._seat_bags[1]._op_active), (ran, calls["q"]))
    tw.FakeInput.queue.append(("NEW", True))     # the name it would ask
    asked = len(tw.FakeInput.seen)
    w._new_folder()
    check("New Folder is refused before it asks for a name",
          len(tw.FakeInput.seen) == asked and tw.drain(calls) == []
          and targeted(calls) == [] and not w._op_active, calls["q"])
    del tw.FakeInput.queue[:]
    tw.tfile(stage, "boot.bas", b"123456789")
    w.on_seat_event(1, "got", ("/boot.bas", os.path.join(stage, "boot.bas")))
    settle()
    check("the paste's last get reports: the claim on its source is lifted",
          not w.any_op_active() and not w._seat_claimed(1)
          and not w.seat_busy(1) and w._busy_refused() is False
          and not any(c[0] == "put" for c in tw.drain(calls))
          and not any(c[1][0] == "put" for c in targeted(calls)),
          (calls["q"], calls["q_to"]))
    shutil.rmtree(os.path.dirname(stage), ignore_errors=True)
    w.on_disconnected()
    w.deleteLater()


def test_disconnect_ends_every_seat():
    """Case 8."""
    print("\n== the server stops: every seat's operation ends ==")
    w, calls, root, rec = rig("ops_disc")
    fa, fb, fd = files(root, "a.bin", "b.bin", "d.bin")
    done1, done2 = [], []
    w.send_local_paths([fa, fb], on_done=lambda ok, f: done1.append(ok))
    w._request_machine(2)
    switch(w, calls, 2)
    w.send_local_paths([fd], on_done=lambda ok, f: done2.append(ok))
    w._show_op_dialog_if_running()
    calls["toasts"].clear()
    calls["log"].clear()
    w.on_disconnected()
    check("each on_done fired once, not ok",
          done1 == [False] and done2 == [False], (done1, done2))
    check("nothing is left running, blocked or shown",
          not w.any_op_active() and not w.op_blocked()
          and w.op_panel.isHidden() and w._seat_bags == {}
          and not w._op_active and w._peer_active is None)
    check("the seat that was not on show is named in a toast; the other "
          "one's end was on screen",
          len(toasts(calls, "Operation interrupted")) == 1
          and "10.0.0.5 #1" in toasts(calls, "Operation interrupted")[0][1],
          calls["toasts"])
    check("both ends are logged",
          sum("stopped the running operation" in s for s in calls["log"]) == 2)
    w.on_disconnected()
    check("a second disconnect changes nothing", done1 == [False]
          and done2 == [False])
    w.deleteLater()


def test_one_next_no_roster():
    """Case 9: the regression guard for a widget no roster ever reached
    (the bag under the key None), and the first roster re-keying it."""
    print("\n== one Next, no roster ==")
    root = tw.tdir("ops_none")
    rec = {"drain": [], "cancel": [], "cancel_for": [], "drain_to": []}
    w, calls = tw.make_widget(
        local_start_dir=root,
        drain=lambda: rec["drain"].append(1) or 1,
        cancel_transfer=lambda: rec["cancel"].append(1) or True,
        cancel_transfer_for=lambda sid: rec["cancel_for"].append(sid) or True,
        drain_to=lambda sid: rec["drain_to"].append(sid) or 1,
        detach=lambda sid, to: 0)
    tw.connect_widget(w, calls)
    fa, fb, fc = files(root, "a.bin", "b.bin", "c.bin")
    done = []
    w.send_local_paths([fa, fb], on_done=lambda ok, f: done.append(ok))
    check("the operation runs under the key None",
          w._op_active and w._bag_key() is None and list(w._seat_bags) == [None]
          and w.op_blocked() and len(tw.drain(calls)) == 2)
    w._show_op_dialog_if_running()
    w.on_xfer_progress("put", "/a.bin", 2500, 10000)
    check("the legacy slots drive it, panel included",
          w._op_dialog is w.op_panel
          and w.op_panel.file_progress() == (True, 25, False))
    w.on_put_done(True, "/a.bin")
    w.on_seat_event(None, "put_done", (True, "/b.bin"))
    check("...to its end: one ls + free, no toast",
          done == [True] and not w._op_active and not w.op_blocked()
          and tw.drain(calls) == [("ls", "/"), ("free", "C")]
          and calls["toasts"] == [], calls["toasts"])
    # Cancel with no sid to name: the old hooks
    w.send_local_paths([fa, fb])
    tw.drain(calls)
    w._on_op_cancel()
    check("Cancel with no seat to name uses the hooks that name none",
          rec["drain"] == [1] and rec["cancel"] == [1]
          and rec["cancel_for"] == [] and rec["drain_to"] == [])
    w.on_put_done(False, "/a.bin")
    check("...and the operation ends with the put's report", not w._op_active)
    tw.drain(calls)
    # a first roster mid-operation re-keys the bag
    done = []
    w.send_local_paths([fa, fb, fc], on_done=lambda ok, f: done.append(ok))
    tw.drain(calls)
    w.on_put_done(True, "/a.bin")
    w.on_peers((1, [(1, "10.0.0.5")]))
    check("the first roster names the seat: the bag moves, the pane stays",
          w._op_active and w._op_completed == 1 and w._op_total == 3
          and list(w._seat_bags) == [1] and w._seat_bags[1]._op_sid == 1
          and w.op_blocked() and tw.drain(calls) == [], calls["q"])
    w.on_seat_event(1, "put_done", (True, "/b.bin"))
    w.on_put_done(True, "/c.bin")
    check("...and both ways of reporting count toward it",
          done == [True] and not w._op_active
          and tw.drain(calls) == [("ls", "/"), ("free", "C")])
    # the names other modules read stay readable and writable
    w._cut_jobs.append({"token": "x"})
    w._precheck = {"paths": set()}
    check("the per-seat names read and write the seat on show",
          w._seat_bags[1]._cut_jobs == [{"token": "x"}]
          and w._seat_bags[1]._precheck == {"paths": set()}
          and w.seat_busy() and not w.any_op_active())
    w._precheck = None
    w.on_disconnected()
    w.deleteLater()


def test_empty_roster_keeps_the_operation():
    """Fix A. An EMPTY roster that no `disconnected` comes with is not the
    end of anything: with Sessions Off the worker holds the command the
    link died under and keeps listening for that Next, which dials back in
    under a NEW sid. The operation waits under the roster-less key."""
    print("\n== an empty roster, no disconnect: the operation waits ==")
    addr = "10.0.0.5"

    def solo(name):
        root = tw.tdir(name)
        rec = {"drain": [], "detach": [], "drain_to": []}
        w, calls = tw.make_widget(
            local_start_dir=root,
            drain=lambda: rec["drain"].append(1) or 1,
            detach=lambda sid, to: rec["detach"].append((sid, to)) or 0,
            drain_to=lambda sid: rec["drain_to"].append(sid) or 0,
            cancel_transfer_for=lambda sid: True)
        w.on_peers((1, [(1, addr)]))
        tw.connect_widget(w, calls)
        done = []
        fa, fb = files(root, "a.bin", "b.bin")
        r = w.send_local_paths([fa, fb],
                               on_done=lambda ok, f: done.append(ok))
        check(name + ": premise - two puts queued for seat 1",
              r == "queued" and len(tw.drain(calls)) == 2
              and list(w._seat_bags) == [1] and w._seat_bags[1]._op_sid == 1)
        w._show_op_dialog_if_running()
        calls["toasts"].clear()
        return w, calls, rec, done

    # (1) the Next dials back in, under a new sid
    w, calls, rec, done = solo("ops_empty_back")
    w.on_peers((None, []))
    check("the operation is still running, and nobody was told it ended",
          w._op_active and done == [] and w.any_op_active()
          and calls["toasts"] == [], (done, calls["toasts"]))
    check("the pane stays blocked, its panel up",
          w.op_blocked() and not w.op_panel.isHidden()
          and w._op_dialog is w.op_panel)
    check("the shared queue is NOT drained (the drain would drop the held "
          "retry)", rec["drain"] == [] and rec["drain_to"] == []
          and rec["detach"] == [] and tw.drain(calls) == [], rec)
    check("its bag waits under the roster-less key",
          list(w._seat_bags) == [None] and w._seat_bags[None]._op_sid is None
          and w._seat_bags[None]._op_total == 2)
    w.on_seat_event(None, "xfer_progress", ("put", "/a.bin", 2500, 10000))
    check("a report that names no seat counts toward it",
          w._op_file == ("a.bin", 2500, 10000), w._op_file)
    w.on_seat_event(1, "xfer_progress", ("put", "/a.bin", 5000, 10000))
    check("...and so does one under the sid it had",
          w._op_file == ("a.bin", 5000, 10000) and list(w._seat_bags) == [None],
          (w._op_file, list(w._seat_bags)))
    w.on_peers((2, [(2, addr)]))
    w.on_connected()
    check("the returning Next names it again: the bag and its sid follow",
          list(w._seat_bags) == [2] and w._seat_bags[2]._op_sid == 2
          and w._op_active and w._op_total == 2 and w._op_completed == 0
          and w.op_blocked() and done == [] and rec["drain"] == [],
          (list(w._seat_bags), done))
    check("no listing is asked of it mid-operation",
          tw.drain(calls) == [("version",), ("drives",)], calls["q"])
    w.on_seat_event(2, "put_done", (True, "/a.bin"))
    check("a put under the new sid counts", w._op_completed == 1
          and done == [])
    w.on_seat_event(2, "put_done", (True, "/b.bin"))
    check("...to the operation's end: on_done once, ok",
          done == [True] and not w.any_op_active() and not w.op_blocked()
          and w.op_panel.isHidden(), done)
    check("...on show, so one ls + free and no toast",
          tw.drain(calls) == [("ls", "/"), ("free", "C")]
          and calls["toasts"] == [], (calls["q"], calls["toasts"]))
    w.on_disconnected()
    w.deleteLater()

    # (2) the reports alone finish it while no roster names a seat
    w, calls, rec, done = solo("ops_empty_reports")
    w.on_peers((None, []))
    w.on_seat_event(None, "put_done", (True, "/a.bin"))
    w.on_seat_event(1, "put_done", (True, "/b.bin"))
    check("roster-less, a report with no seat and one under the old sid "
          "finish it", done == [True] and not w.any_op_active()
          and rec["drain"] == [] and w._seat_bags.get(1) is None, done)
    w.on_disconnected()
    w.deleteLater()

    # (3) nobody comes back: `disconnected` ends it
    w, calls, rec, done = solo("ops_empty_gone")
    w.on_peers((None, []))
    check("premise: still running after the empty roster",
          w._op_active and done == [] and w.op_blocked())
    calls["log"].clear()
    w.on_disconnected()
    check("the disconnect ends it: on_done once, not ok", done == [False],
          done)
    check("nothing is left running, blocked or shown",
          not w.any_op_active() and not w.op_blocked()
          and w.op_panel.isHidden() and w._seat_bags == {}
          and not w._op_active)
    check("...and it is logged",
          tw.logged(calls, "stopped the running operation"))
    w.on_disconnected()
    check("a second disconnect changes nothing", done == [False])
    w.deleteLater()


def test_detach_hook_delivers_the_roster():
    """Fix B. The real detach hook emits the new roster from the UI thread:
    on_peers runs to its end INSIDE the call. The bag is therefore marked
    detached before the hook is called."""
    print("\n== the detach hook delivers the roster itself ==")
    box, hook = {}, []

    def detach(sid, to_sid):
        hook.append((sid, to_sid))
        if to_sid is not None:
            box["w"].on_peers((to_sid, PEERS))    # as the worker's does
        return 2

    w, calls, root, rec = rig("ops_sync_detach", hooks=False, detach=detach,
                              drain_to=lambda sid: 0,
                              cancel_transfer_for=lambda sid: True)
    box["w"] = w
    done = []
    w.send_local_paths(files(root, "a.bin", "b.bin", "c.bin"),
                       on_done=lambda ok, f: done.append(ok))
    w._show_op_dialog_if_running()
    tw.drain(calls)
    calls["log"].clear()
    w._request_machine(2)
    check("the hook was called once, for the switch - no second detach "
          "from the roster it delivered", hook == [(1, 2)], hook)
    check("the pane shows the other Next when the call returns",
          w._peer_active == 2 and not w.op_blocked()
          and w.op_panel.isHidden()
          and w.next_machine_combo.currentData() == 2)
    bag1 = w._seat_bags.get(1)
    check("seat 1's operation is the one marked detached, still running",
          bag1 is not None and bag1._op_detached and bag1._op_active
          and bag1._op_total == 3 and w.seat_busy(1) and done == [],
          (bag1 is not None and (bag1._op_detached, bag1._op_active), done))
    bag2 = w._seat_bags.get(2)
    check("the flag did not land on the Next now on show",
          (bag2 is None or not (bag2._op_detached or bag2._op_active))
          and not w.seat_busy(2) and not w._op_active)
    lines = [s for s in calls["log"] if "carries on" in s]
    check("one 'carries on' line, naming seat 1's machine",
          len(lines) == 1 and "10.0.0.5 #1" in lines[0]
          and "Sending to the Next" in lines[0]
          and not tw.logged(calls, "before switching"), calls["log"])
    check("nothing was queued for the switch (the hook moved the baton)",
          not any(c[0] == "select_next" for c in tw.drain(calls)))
    # ...and what it queues later goes to its own seat.
    w.on_seat_event(1, "put_done", (True, "/a.bin"))
    w.on_seat_event(1, "put_done", (True, "/b.bin"))
    w.on_seat_event(1, "put_done", (True, "/c.bin"))
    check("its reports still end it, unseen", done == [True]
          and not w.any_op_active()
          and len(toasts(calls, "finished on another Next")) == 1, done)
    w.on_disconnected()
    w.deleteLater()


def test_back_on_a_busy_next_shows_it_as_left():
    """Fix C. Back on a Next whose operation still runs, nothing can be
    listed (refresh() is held, and the Next serves its batch first): the
    pane shows that Next as it was left."""
    print("\n== back on a busy Next: the pane as it was left ==")
    w, calls, root, rec = rig("ops_view")
    w.on_seat_event(1, "free_space", ("C", 300 * 1024 * 1024))
    before = tw.next_names(w)
    check("premise: seat 1 lists boot.bas and GAMES at /",
          sorted(before) == ["GAMES", "boot.bas"] and w._cwd == "/"
          and w._drives == ["C", "M"], (before, w._cwd, w._drives))
    w.send_local_paths(files(root, "a.bin", "b.bin"))
    w._show_op_dialog_if_running()
    w._request_machine(2)
    switch(w, calls, 2, listing=[(False, 1, "two.txt")])
    check("premise: the pane shows seat 2's listing",
          tw.next_names(w) == ["two.txt"] and not w.op_blocked()
          and w._seat_bags[1]._view is not None)
    tw.drain(calls)
    w.on_peers((1, PEERS))                 # back; no listing is fed
    q = tw.drain(calls)
    check("back on seat 1: its listing is on screen again, unasked",
          tw.next_names(w) == before and q == [("version",), ("drives",)],
          (tw.next_names(w), q))
    check("...its folder and its drives too",
          w._cwd == "/" and w._drives == ["C", "M"]
          and w.next_drive_combo.count() == 2
          and w.next_path_edit.text() == "/",
          (w._cwd, w._drives, w.next_path_edit.text()))
    label = w.next_path_label.text()
    check("the top line is this Next's, not the idle 'waiting for .sync5'",
          "waiting for" not in label and label != w._idle_status_text()
          and "free" in label, label)
    check("the pane is blocked and the panel rendered for seat 1",
          w.op_blocked() and w._op_active and not w.op_panel.isHidden()
          and w._op_dialog is w.op_panel
          and w._panel_bag is w._seat_bags[1]
          and w.op_panel.title() == "Sending to the Next…"
          and not w.next_view.isEnabled())
    check("the kept view is used once", w._seat_bags[1]._view is None)
    w.on_seat_event(1, "put_done", (True, "/a.bin"))
    w.on_seat_event(1, "put_done", (True, "/b.bin"))
    check("the listing is read again when the operation ends",
          not w.op_blocked() and tw.drain(calls) == [("ls", "/"),
                                                     ("free", "C")])
    w.on_disconnected()
    w.deleteLater()

    # A Next left on ANOTHER drive: its remembered folder is on D:, which a
    # plain (re)connection resumes only after the drives answer - and that
    # answer waits behind the batch.
    saved = {}
    root = tw.tdir("ops_view_d")
    w, calls = tw.make_widget(
        local_start_dir=root, drain=lambda: 1,
        remote_cwd_for=saved.get,
        on_remote_cwd_changed=lambda p, a=None: (
            saved.__setitem__(a, p) if a else None),
        detach=lambda sid, to: 2, drain_to=lambda sid: 0,
        cancel_transfer_for=lambda sid: True)
    w.on_peers((1, PEERS))
    w.on_connected()
    w.on_seat_event(1, "drives", ("C", ["C", "D", "M"]))
    w.on_seat_event(1, "listing", ("D:/GAMES", [(False, 7, "elite.nex"),
                                                 (True, 0, "SAVES")]))
    for r_ in calls.values():
        r_.clear()
    there = tw.next_names(w)
    check("premise: seat 1 is on D:/GAMES, and that is what is remembered",
          w._cwd == "D:/GAMES" and saved.get("10.0.0.5") == "D:/GAMES"
          and "elite.nex" in there and w._drives == ["C", "D", "M"],
          (w._cwd, saved, there))
    w.send_local_paths(files(root, "a.bin", "b.bin"))
    w._show_op_dialog_if_running()
    w._request_machine(2)
    switch(w, calls, 2, listing=[(False, 1, "two.txt")])
    check("premise: seat 2 on show, at its own root",
          w._cwd == "/" and tw.next_names(w) == ["two.txt"])
    # (Seat 2, never seen before, was itself started on the last folder
    # browsed - D:/GAMES - and has no D: its toast is not this test's.)
    tw.drain(calls)
    calls["toasts"].clear()
    w.on_peers((1, PEERS))
    check("back on seat 1: still D:/GAMES, not C:/",
          w._cwd == "D:/GAMES" and w.next_path_edit.text() == "D:/GAMES",
          (w._cwd, w.next_path_edit.text()))
    check("...with nothing left waiting for a drives answer, nothing parked",
          w._resume_pending is None and w._resume_try is None
          and w._parked_dir is None,
          (w._resume_pending, w._resume_try, w._parked_dir))
    check("...its listing and its three drives on screen, D selected",
          tw.next_names(w) == there and w._drives == ["C", "D", "M"]
          and w.next_drive_combo.currentText().startswith("D")
          and w.op_blocked(),
          (tw.next_names(w), w._drives, w.next_drive_combo.currentText()))
    check("no listing was asked, and no 'Folder not restored' toast shown",
          not any(c[0] == "ls" for c in tw.drain(calls))
          and toasts(calls, "Folder not restored") == [], calls["toasts"])
    w.on_seat_event(1, "drives", ("C", ["C", "D", "M"]))
    check("the drives answer landing after the batch moves nothing",
          w._cwd == "D:/GAMES" and w._parked_dir is None
          and toasts(calls, "Folder not restored") == []
          and not any(c[0] == "ls" for c in tw.drain(calls)),
          (w._cwd, calls["toasts"]))
    w.on_disconnected()
    w.deleteLater()


def _feed_move_reports(w, sid, q):
    """Answer every command of a queued local move, in order, as its Next
    would: each mkdir and put done, each mark reached."""
    for cmd in q:
        if cmd[0] == "mkdir":
            w.on_seat_event(sid, "op_done", (True, "mkdir", cmd[1]))
        elif cmd[0] == "put":
            w.on_seat_event(sid, "put_done",
                            (True, cmd[2] + os.path.basename(cmd[1])))
        elif cmd[0] == "mark":
            w.on_seat_event(sid, "marked", (cmd[1],))


def test_local_folder_move_deletes_only_what_was_sent():
    """Fix D. The local pane stays in use while a move runs: the source
    folder is deleted from the note of what was queued, never as a whole."""
    print("\n== a local folder moved to the Next: only what was sent goes ==")
    # the manifest, on its own
    top = tw.tdir("ops_manifest")
    deep = os.path.join(top, "a", "b", "c")
    os.makedirs(deep)
    os.makedirs(os.path.join(top, "z"))
    f_top = tw.tfile(top, "top.txt", b"12345")
    f_deep = tw.tfile(deep, "deep.bin", b"1234567")
    man = rex._local_move_manifest(top)
    check("a folder's manifest lists every file with its size and date",
          man is not None and sorted(man["files"]) == sorted(
              (p, os.stat(p).st_size, os.stat(p).st_mtime_ns)
              for p in (f_top, f_deep)), man)
    dirs = man["dirs"]
    check("...and every folder, the top one included",
          sorted(dirs) == sorted([os.path.normpath(top),
                                  os.path.join(top, "a"),
                                  os.path.join(top, "a", "b"), deep,
                                  os.path.join(top, "z")]), dirs)
    check("...deepest first: a folder comes after everything inside it",
          all(dirs.index(d) < dirs.index(os.path.dirname(d))
              for d in dirs if os.path.dirname(d) in dirs)
          and dirs[-1] == os.path.normpath(top), dirs)
    st = os.stat(f_top)
    check("a file's manifest is the file alone",
          rex._local_move_manifest(f_top)
          == {"files": [(f_top, st.st_size, st.st_mtime_ns)], "dirs": []})
    check("a path that is not there: None",
          rex._local_move_manifest(os.path.join(top, "nope")) is None)

    # the real flow: three folders moved in one operation
    w, calls, root, rec = rig("ops_move_local")
    added = os.path.join(root, "added")       # a file is added meanwhile
    changed = os.path.join(root, "changed")   # two files change meanwhile
    plain = os.path.join(root, "plain")       # nothing touches it
    for d in (added, changed, os.path.join(plain, "sub", "deeper")):
        os.makedirs(d)
    a1 = tw.tfile(added, "one.bin", b"0123456789")
    a2 = tw.tfile(added, "two.bin", b"0123456789")
    c_same = tw.tfile(changed, "same.bin", b"0123456789")
    c_size = tw.tfile(changed, "grown.bin", b"0123456789")
    c_date = tw.tfile(changed, "touched.bin", b"0123456789")
    tw.tfile(plain, "p.bin", b"0123456789")
    tw.tfile(os.path.join(plain, "sub", "deeper"), "q.bin", b"0123456789")
    done = []
    w._run_op("Moving to the Next…",
              lambda: w._move_local_paths_to_next([added, changed, plain]),
              determinate=False, detachable=True,
              on_done=lambda ok, f: done.append(ok))
    q = tw.drain(calls)
    kinds = [c[0] for c in q]
    check("the move queues mkdir, the puts and one mark per folder",
          kinds == ["mkdir", "put", "put", "mark",
                    "mkdir", "put", "put", "put", "mark",
                    "mkdir", "put", "mkdir", "mkdir", "put", "mark"]
          and len(w._cut_jobs) == 3 and w._op_total == len(q)
          and all(j.get("manifest") for j in w._cut_jobs), kinds)
    # ...and the user keeps working in the local pane while it runs.
    new = tw.tfile(added, "new.txt", b"written while the move ran")
    with open(c_size, "ab") as fh:
        fh.write(b"more")
    st = os.stat(c_date)
    os.utime(c_date, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    calls["log"].clear()
    _feed_move_reports(w, 1, q)
    check("the operation ended, ok", done == [True] and not w._op_active
          and w._cut_jobs == [], done)
    check("a file added to the folder meanwhile survives, and so the folder",
          os.path.isfile(new) and os.path.isdir(added)
          and open(new, "rb").read() == b"written while the move ran")
    check("...while what was uploaded from it is gone",
          not os.path.exists(a1) and not os.path.exists(a2),
          os.listdir(added))
    check("a file that grew since it was queued survives (the Next holds "
          "the older content)",
          os.path.isfile(c_size) and os.path.getsize(c_size) == 14)
    check("...and one whose date changed, size the same",
          os.path.isfile(c_date) and os.path.getsize(c_date) == 10)
    check("...their folder stays, without the file that did not change",
          os.path.isdir(changed) and not os.path.exists(c_same),
          os.listdir(changed))
    check("an untouched folder is removed whole, sub-folders included",
          not os.path.lexists(plain))
    kept = [s for s in calls["log"] if "kept what changed or was added" in s]
    gone = [s for s in calls["log"] if s.startswith("Moved (removed local")]
    check("the log says which was which",
          len(kept) == 2 and len(gone) == 1 and plain in gone[0]
          and any(added in s for s in kept)
          and any(changed in s for s in kept), calls["log"])
    w.on_disconnected()
    w.deleteLater()


def test_cancel_grace_belongs_to_its_operation():
    """Fix E. The cancel grace timer carries the number of the operation it
    was armed for (_op_seq): one left over from an EARLIER cancelled
    operation of the same seat does nothing to the one running now."""
    print("\n== the cancel grace belongs to its operation ==")
    w, calls, root, rec = rig("ops_grace")     # its drain hook answers 1
    fa, fb, fc = files(root, "a.bin", "b.bin", "c.bin")
    done = []
    w.send_local_paths([fa, fb], on_done=lambda ok, f: done.append("A"))
    tw.drain(calls)
    w._on_op_cancel()
    stale = w._op_seq
    check("premise: the first cancel waits for the put in flight",
          w._op_active and w._op_cancelled and w._op_completed == 1)
    w.on_seat_event(1, "put_done", (False, "/a.bin"))
    check("premise: its put reports in time, the operation is over",
          done == ["A"] and not w._op_active)
    w.send_local_paths([fa, fb, fc], on_done=lambda ok, f: done.append("B"))
    tw.drain(calls)
    w._on_op_cancel()
    check("premise: a second operation of the same seat, cancelled, waiting",
          w._op_active and w._op_cancelled and w._op_seq == stale + 1
          and w._op_completed == 1 and w._op_total == 3)
    calls["log"].clear()
    w._op_cancel_timeout(stale)
    check("the first operation's timer does nothing to the second",
          w._op_active and w.op_blocked() and done == ["A"]
          and not tw.logged(calls, "stopped waiting"), calls["log"])
    w.on_seat_event(1, "put_done", (False, "/a.bin"))
    w._op_cancel_timeout(w._op_seq)
    check("its own timer, with a step finished since the cancel, waits on",
          w._op_active and w._op_completed == 2 and done == ["A"]
          and not tw.logged(calls, "stopped waiting"))
    w._op_cancel_timeout(w._op_seq)
    check("...and with nothing moved since, it lets go",
          not w._op_active and not w.op_blocked() and done == ["A", "B"]
          and tw.logged(calls, "stopped waiting"), (done, calls["log"]))
    w._op_cancel_timeout(w._op_seq)
    check("fired again after the end, it does nothing", done == ["A", "B"])
    # no argument: the call older code makes
    w.send_local_paths([fa, fb], on_done=lambda ok, f: done.append("C"))
    tw.drain(calls)
    w._op_cancel_timeout()
    check("an operation that was not cancelled is never let go",
          w._op_active and done == ["A", "B"])
    w._on_op_cancel()
    calls["log"].clear()
    w._op_cancel_timeout()
    check("with no number it acts on the running operation, as before",
          not w._op_active and done == ["A", "B", "C"]
          and tw.logged(calls, "stopped waiting"))
    w.on_disconnected()
    w.deleteLater()


class FakeAction:
    def __init__(self, text):
        self.text = text
        self.enabled = True

    def setEnabled(self, on):
        self.enabled = bool(on)


class FakeMenu:
    """zxnu_remote_explorer.QMenu, scripted: exec() answers the entry whose
    text starts with ``pick``."""
    pick = None
    last = None

    def __init__(self, *_a):
        self.actions = []
        FakeMenu.last = self

    def addAction(self, text, *_a):
        act = FakeAction(text)
        self.actions.append(act)
        return act

    def addSeparator(self):
        return None

    def exec(self, *_a):
        for act in self.actions:
            if FakeMenu.pick and act.text.startswith(FakeMenu.pick):
                return act
        return None


def test_tab_menu_refuses_a_busy_seat():
    """Fix F. A session tab's Disconnect and its ZX Next Remote update are
    refused BEFORE any dialog while that seat works: the quit would wait
    behind the batch, the update's swap would end the transfer."""
    print("\n== a session tab's menu on a busy Next ==")
    picks = []
    w, calls, root, rec = rig(
        "ops_tabmenu",
        zxnr_update_source=lambda flavor: ("C:/x/zxnextremote-n2n.nex",
                                           "99.0.0", ""),
        zxnr_choose_package=lambda flavor, old: picks.append((flavor, old))
        or ("", ""))
    w._peer_idents[1] = ("n2n", "1.0.3")
    real_menu = rex.QMenu
    rex.QMenu = FakeMenu
    answer = tw.FakeMsg.answer
    try:
        tw.FakeMsg.answer = tw.FakeMsg.Cancel
        w.send_local_paths(files(root, "a.bin", "b.bin"))
        tw.drain(calls)
        for r_ in (calls["toasts"], calls["log"], calls["q_to"]):
            r_.clear()
        del tw.FakeMsg.questions[:]
        FakeMenu.pick = "Update ZX Next Remote"
        w._session_tab_menu(1, None)
        texts = [a.text for a in FakeMenu.last.actions]
        check("premise: the menu offers the ZX Next Remote update and "
              "Disconnect",
              any(t.startswith("Update ZX Next Remote") for t in texts)
              and "Disconnect" in texts, texts)
        check("the update is refused before the build is asked for",
              picks == [] and tw.FakeMsg.questions == []
              and len(toasts(calls, "Remote Explorer is busy")) == 1
              and tw.logged(calls, BUSY_LINE), (picks, calls["toasts"]))
        FakeMenu.pick = "Disconnect"
        w._session_tab_menu(1, None)
        check("Disconnect is refused before its question",
              tw.FakeMsg.questions == []
              and len(toasts(calls, "Remote Explorer is busy")) == 2
              and tw.drain(calls) == [] and targeted(calls) == [],
              (tw.FakeMsg.questions, calls["q"], calls["q_to"]))
        check("the running operation is untouched",
              w._op_active and w._op_total == 2 and w.op_blocked())
        # the other Next's tab, idle: both doors open
        w._peer_idents[2] = ("n2n", "1.0.3")
        calls["toasts"].clear()
        FakeMenu.pick = "Update ZX Next Remote"
        w._session_tab_menu(2, None)
        check("an idle Next's update goes on to the build picker",
              picks == [("n2n", "1.0.3")] and calls["toasts"] == [],
              (picks, calls["toasts"]))
        FakeMenu.pick = "Disconnect"
        w._session_tab_menu(2, None)
        check("...and its Disconnect to its question",
              len(tw.FakeMsg.questions) == 1 and calls["toasts"] == []
              and targeted(calls) == [], tw.FakeMsg.questions)
        # once seat 1's operation is over its doors open again
        w.on_seat_event(1, "put_done", (True, "/a.bin"))
        w.on_seat_event(1, "put_done", (True, "/b.bin"))
        del picks[:]
        del tw.FakeMsg.questions[:]
        calls["toasts"].clear()
        FakeMenu.pick = "Update ZX Next Remote"
        w._session_tab_menu(1, None)
        FakeMenu.pick = "Disconnect"
        w._session_tab_menu(1, None)
        check("the operation over, seat 1's own doors open again",
              picks == [("n2n", "1.0.3")] and len(tw.FakeMsg.questions) == 1
              and toasts(calls, "Remote Explorer is busy") == [],
              (picks, tw.FakeMsg.questions, calls["toasts"]))
    finally:
        rex.QMenu = real_menu
        tw.FakeMsg.answer = answer
        FakeMenu.pick = None
    w.on_disconnected()
    w.deleteLater()


def test_send_says_busy_by_the_operations_rule():
    """send_local_paths / send_package_plan answer "busy" whenever _run_op
    would refuse - an operation on the Next on show, its paste check still
    pending - and never "queued" for a batch that was not (review: the
    caller then waited for an on_done that never came)."""
    print("\n== the sends say busy by the operation's own rule ==")
    w, calls, root, rec = rig("ops_send_busy")
    fa, = files(root, "a.bin")
    done = []
    check("idle: queued",
          w.send_local_paths([fa], on_done=lambda ok, f: done.append(ok))
          == "queued" and [c[0] for c in tw.drain(calls)] == ["put"])
    check("an operation runs: busy, nothing queued",
          w.send_local_paths([fa]) == "busy"
          and w.send_package_plan([("put", fa, "/a.bin")], "/") == "busy"
          and tw.drain(calls) == [])
    w.on_seat_event(1, "put_done", (True, "/a.bin"))
    tw.drain(calls)
    check("premise: that operation is over", done == [True]
          and not w._op_active)
    # A paste check whose stage-1 operation has ended and whose free-space
    # answer is still out: no operation runs, yet _run_op refuses.
    w._precheck = {"paths": [], "jobs": []}
    check("a paste check is pending: busy, nothing queued",
          not w._op_active and w.seat_busy()
          and w.send_local_paths([fa]) == "busy"
          and w.send_package_plan([("put", fa, "/a.bin")], "/") == "busy"
          and tw.drain(calls) == [])
    w._precheck = None
    w.on_disconnected()


def test_end_to_end():
    """The real widget wired to the REAL -listen worker, as the pane wires
    them, and two mock Nexts (the worker suite's): a batch on A, the pane
    moved to B mid-batch, a second batch there; then a cancel on a seat
    that was benched and shown again; then a busy benched seat dying."""
    print("\n== end to end: the real worker, two Nexts ==")
    try:
        import test_seat_work as sw
        from zxnu_workers import (RemoteExplorerSignals,
                                  run_remote_listen_server)
    except Exception as ex:                               # noqa: BLE001
        print("SKIP  the worker's half is not importable here: %r" % (ex,))
        return
    app = QApplication.instance()

    def pump(cond, timeout=20.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            app.processEvents()
            if cond():
                return True
            time.sleep(0.005)
        return False

    tmp = tempfile.mkdtemp(prefix="sessops_")
    port = sw.free_port()
    sig = RemoteExplorerSignals()
    q = queue.Queue()
    stop = threading.Event()
    control = {}

    def drain():                       # the pane's _re_drain
        n = 1 if control.pop("retry", None) is not None else 0
        while True:
            try:
                q.get_nowait()
                n += 1
            except queue.Empty:
                return n

    w, calls = tw.make_widget(
        local_start_dir=tmp, drain=drain,
        enqueue_to=lambda sid, cmd: bool(control["enqueue_to"](sid, cmd)),
        cancel_transfer=lambda: bool(control["cancel_xfer"]()),
        detach=lambda sid, to=None: control["bench_work"](sid, to),
        drain_to=lambda sid: int(control["drain_seat"](sid) or 0),
        cancel_transfer_for=lambda sid: bool(control["cancel_xfer"](sid)))
    w._enqueue_raw = q.put             # the harness records; this one sends
    sig.connected.connect(w.on_connected)
    sig.disconnected.connect(w.on_disconnected)
    sig.peers.connect(w.on_peers)
    sig.seat_event.connect(w.on_seat_event)
    th = threading.Thread(
        target=run_remote_listen_server, args=(sig, q, stop, port),
        kwargs={"control": control, "verify_crc": lambda: False}, daemon=True)
    th.start()
    a = b = None
    try:
        sw.wait_until(lambda: "drain_seat" in control, 5)
        a = sw.MockNext("A", port)
        check("e2e: A is seated and listed",
              pump(lambda: w._connected and w._peer_active is not None
                   and w._listing_seq >= 1))
        b = sw.MockNext("B", port)
        check("e2e: B joins the roster", pump(lambda: len(w._peer_map) == 2))
        sid_a, sid_b = w._peer_map[0][0], w._peer_map[1][0]
        check("e2e: A is the Next on show", w._peer_active == sid_a,
              w._peer_map)

        def mk(name, size):
            return sw.make_file(tmp, name, size)[0]
        fa = [mk("a%d.bin" % i, 40000) for i in range(6)]
        fb = [mk("b%d.bin" % i, 20000) for i in range(2)]
        done_a, done_b = [], []
        r = w.send_local_paths(fa, on_done=lambda ok, f: done_a.append(ok))
        check("e2e: six files queued for A", r == "queued" and w.op_blocked())
        check("e2e: the first one lands",
              pump(lambda: w._seat_bags[sid_a]._op_completed >= 1))
        w._request_machine(sid_b)
        check("e2e: the pane moves to B while A works",
              pump(lambda: w._peer_active == sid_b and w._listing_seq >= 2
                   and not w.op_blocked()),
              (w._peer_active, calls["log"][-5:]))
        check("e2e: A's batch carries on, on its own queue",
              w._seat_bags[sid_a]._op_active
              and w._seat_bags[sid_a]._op_detached)
        check("e2e: the listing on show is B's", tw.next_names(w) == ["B"],
              tw.next_names(w))
        r = w.send_local_paths(fb, on_done=lambda ok, f: done_b.append(ok))
        check("e2e: a second batch starts on B meanwhile",
              r == "queued" and w.op_blocked()
              and w._seat_bags[sid_a]._op_active)
        check("e2e: both finish", pump(lambda: done_a and done_b, 60),
              (done_a, done_b, calls["log"][-8:]))
        check("e2e: both ok", done_a == [True] and done_b == [True],
              (done_a, done_b))
        # The worker reports a put when it has served its last frame; the
        # mock files it a moment later, on its own thread.
        pump(lambda: len(a.files) == 6 and len(b.files) == 2, 10)
        check("e2e: A holds its six files and none of B's",
              sorted(a.files) == ["/a%d.bin" % i for i in range(6)],
              sorted(a.files))
        check("e2e: B holds its two files and none of A's",
              sorted(b.files) == ["/b0.bin", "/b1.bin"], sorted(b.files))
        check("e2e: every file is whole",
              all(a.files.get("/a%d.bin" % i) == open(fa[i], "rb").read()
                  for i in range(6))
              and all(b.files.get("/b%d.bin" % i) == open(fb[i], "rb").read()
                      for i in range(2)))
        check("e2e: A's end, unseen, was announced",
              len(toasts(calls, "finished on another Next")) == 1,
              calls["toasts"])
        check("e2e: nothing is left running",
              not w.any_op_active() and not w.op_blocked())

        # ---- Cancel on a seat that was benched and is shown again
        a.pause_put_at = 5
        big = [mk("big%d.bin" % i, 60000) for i in range(4)]
        done_c = []
        w._request_machine(sid_a)
        check("e2e: back on A",
              pump(lambda: w._peer_active == sid_a
                   and tw.next_names(w) == ["A"]), tw.next_names(w))
        w.send_local_paths(big, on_done=lambda ok, f: done_c.append(ok))
        check("e2e: a put is in flight on A", a.held.wait(10))
        w._request_machine(sid_b)
        check("e2e: away to B mid-put",
              pump(lambda: w._peer_active == sid_b and not w.op_blocked()))
        w._request_machine(sid_a)
        check("e2e: back on A, blocked by its operation",
              pump(lambda: w._peer_active == sid_a and w.op_blocked()))
        w._show_op_dialog_if_running()
        QTest.mouseClick(w.op_panel._cancel_btn, Qt.LeftButton)
        a.thaw()
        check("e2e: Cancel ends A's operation", pump(lambda: done_c, 20),
              (done_c, calls["log"][-6:]))
        check("e2e: the put in flight was stopped on the Next",
              done_c == [False] and a.cancelled == ["/big0.bin"],
              (done_c, a.cancelled))
        pump(lambda: False, 0.4)
        check("e2e: nothing more of the cancelled batch reached A, or B",
              not any(k.startswith("/big") for k in a.files)
              and sorted(b.files) == ["/b0.bin", "/b1.bin"],
              (sorted(a.files), sorted(b.files)))
        check("e2e: the pane is free again",
              pump(lambda: not w.op_blocked() and not w.any_op_active()))

        # ---- a busy benched Next dies
        a.pause_put_at = 3
        done_d = []
        w.send_local_paths(big, on_done=lambda ok, f: done_d.append(ok))
        check("e2e: a put is in flight on A again", a.held.wait(10))
        w._request_machine(sid_b)
        check("e2e: B on show", pump(lambda: w._peer_active == sid_b))
        calls["toasts"].clear()
        a.kill()
        check("e2e: A's operation ends when A dies",
              pump(lambda: done_d, 20), (done_d, calls["log"][-6:]))
        check("e2e: ...not ok, and announced as interrupted",
              done_d == [False]
              and len(toasts(calls, "Operation interrupted")) == 1,
              calls["toasts"])
        check("e2e: B's pane is untouched and usable",
              w._connected and not w.op_blocked() and len(w._peer_map) == 1
              and not any(k.startswith("/big") for k in b.files))
    finally:
        for m in (a, b):
            if m is not None:
                m.thaw()
        q.put(("quit",))
        if b is not None:
            b.done.wait(5)
        stop.set()
        th.join(timeout=5)
        pump(lambda: not w._connected, 3)
        w.deleteLater()
        shutil.rmtree(tmp, ignore_errors=True)


def test_source():
    print("\n== source ==")
    src = open(os.path.join(ROOT, "zxnu_remote_explorer.py"),
               encoding="utf-8").read()
    check("the modal dialog and the background mode are gone",
          "HdfProgressDialog(" not in src and "_op_background" not in src
          and "_set_next_overlay" not in src
          and "self._next_overlay" not in src
          and "background_label" not in src
          and "self.setEnabled(" not in src)
    check("the idle-details overlay keeps its eventFilter branch",
          "self._idle_info_overlay.setGeometry(self.next_container.rect())"
          in src)
    check("the report table names its slots literally",
          '"xfer_progress": self.on_xfer_progress' in src
          and '"next_aborted": self.on_next_aborted' in src)
    body = src.split("def on_next_aborted", 1)[1].split("\n    def ", 1)[0]
    check("a BREAK on the Next still takes the Cancel path",
          "self._on_op_cancel()" in body)
    # Focus (offscreen Qt has no focus widget, so the rule is read): one of
    # the panel's own buttons hidden or disabled while it holds the focus
    # would hand it to the machine list - where an arrow key shows another
    # Next - so the panel takes it first, at each of the three places.
    check("the panel has _keep_focus", callable(getattr(RemoteOpPanel,
                                                        "_keep_focus", None)))
    panel_src = src.split("class RemoteOpPanel", 1)[1].split("\nclass ", 1)[0]
    for name in ("_ask_answer", "_on_cancel_clicked", "set_cancelled"):
        body = panel_src.split("def %s(" % name, 1)[1].split("\n    def ", 1)[0]
        check("%s keeps the focus on the panel, before it hides or greys "
              "a button" % name,
              "self._keep_focus()" in body
              and body.index("self._keep_focus()")
              < min(body.index(n) for n in (".hide()", ".setEnabled(False)")
                    if n in body), body[:200])
    body = src.split("def _apply_next_enabled(self", 1)[1].split(
        "\n    def ", 1)[0]
    check("the block takes the focus off a working widget before it "
          "disables it, and gives it back when the block lifts",
          "_block_focus_back" in body and "clearFocus(" in body
          and body.index("clearFocus(") < body.index(".setEnabled(")
          < body.rindex("_block_focus_back") and ".setFocus(" in body,
          body.count("_block_focus_back"))
    check("the panel is the Next pane's last row, built after its rows",
          src.index("next_box.insertLayout(0, next_tools)")
          < src.index("next_box.addWidget(self.op_panel)")
          < src.index("next_container.setLayout(next_box)"))
    check("every per-seat name is a property of the widget",
          all(isinstance(getattr(rex.RemoteExplorerWidget, n, None), property)
              for n in rex._SEAT_BAG_FIELDS)
          and isinstance(rex.RemoteExplorerWidget._op_dialog, property))
    from zxnu_i18n import CATALOGS
    keys = ("✅  Operation finished on another Next",
            "{machine}: {operation} - finished.",
            "⚠  Operation interrupted",
            "{machine}: the connection ended before {operation} finished.")
    check("the four toast strings are the widget's, verbatim",
          all(k in src.replace('"\n                    ui_tr_now("', "")
              or k.split("{operation}")[0] in src for k in keys))
    missing = [(lang, k) for lang in ("es", "pt", "pl", "ru", "cs", "fr")
               for k in keys if k not in CATALOGS[lang]]
    check("...and in all six catalogs (the pane engineer's half)",
          missing == [], missing)


def main():
    app = QApplication.instance() or QApplication(sys.argv)  # noqa: F841
    try:
        test_panel_widget()
        test_session_tab_busy()
        test_two_nexts_two_operations()
        test_benched_move_queues_on_its_own_seat()
        test_switch_back_and_cancel()
        test_timers_belong_to_their_seat()
        test_seat_leaves_mid_operation()
        test_baton_moved_by_somebody_else()
        test_refusals()
        test_paste_between_nexts_routing()
        test_disconnect_ends_every_seat()
        test_one_next_no_roster()
        test_empty_roster_keeps_the_operation()
        test_detach_hook_delivers_the_roster()
        test_back_on_a_busy_next_shows_it_as_left()
        test_local_folder_move_deletes_only_what_was_sent()
        test_cancel_grace_belongs_to_its_operation()
        test_tab_menu_refuses_a_busy_seat()
        test_send_says_busy_by_the_operations_rule()
        test_end_to_end()
        test_source()
    finally:
        shutil.rmtree(tw.TMP, ignore_errors=True)
    print("\nRESULT:", "ALL CHECKS PASSED" if not FAILS
          else "FAILED: %s" % FAILS)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
