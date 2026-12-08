"""Several Nexts updated at once (9.7.87).

The field report: three Nexts seated, an update (.sync5 or a ZX Next
Remote / ZX Next Transfer build) started on the first, then the second
one's update accepted while the first was still running - and nothing
happened, then or after the first finished.

What the NextSync console showed: the second update had been queued for
the FIRST Next. Its update macro rides the session's own local_cmds, and
the shared queue is served only once those are empty, so the "switch to
the other Next" waited behind the whole macro: the pane stayed on the
first machine, its top-bar link and dialogs named it, and the second
update went to that seat's own queue - where it died unreported when the
swap ended the session.

Pinned here, on the real worker with two mock Nexts:
  * a ("select_next", sid) queued while the baton holder runs an update
    is honoured at its next Poll - with only reply-less reads in front of
    it, which stay queued for the new holder - and the macro still runs
    to the end on the now-benched seat, byte for byte;
  * the other Next then serves the shared queue and runs an update of its
    own at the same time;
  * a move behind a WRITE still waits its turn (the write is never handed
    to another card);
  * an update queued for a seat that ends before running it gets ONE red
    dot_update verdict instead of vanishing.

Run with: python tests/test_concurrent_updates.py
"""
import os
import queue
import shutil
import socket
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import QCoreApplication, Qt                  # noqa: E402
from zxnu_workers import (RemoteExplorerSignals,                 # noqa: E402
                          _re_take_baton_move,
                          run_remote_listen_server)
import test_remote_listen as trl                                 # noqa: E402

ok = True

# The ops a whole, successful dot update puts on the wire (the default
# mock ident names a crc-capable dot, asked once by the verify step).
DOT_UPDATE_OPS = [("P", "c:/dot/sync5.new"), ("Y", ""),
                  ("K", "c:/dot/sync5.new"), ("U", ""),
                  ("X", "c:/dot/sync5.bak"),
                  ("V", "c:/dot/sync5\x00c:/dot/sync5.bak"),
                  ("V", "c:/dot/sync5.new\x00c:/dot/sync5"), ("Q", "")]


def check(name, cond, detail=""):
    global ok
    print(("PASS " if cond else "FAIL ") + name
          + ("  " + str(detail) if detail and not cond else ""))
    if not cond:
        ok = False


def wait_until(fn, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.02)
    return False


class Rig:
    """One worker, its signals recorded in arrival order."""

    def __init__(self):
        QCoreApplication.instance() or QCoreApplication(sys.argv)
        self.port = trl._free_port()
        self.sig = RemoteExplorerSignals()
        self.events = []                 # ('peers', active) / ('upd', ok, msg)
        self.sig.peers.connect(
            lambda p: self.events.append(("peers", p[0])), Qt.DirectConnection)
        self.sig.dot_update.connect(
            lambda o, m, b: self.events.append(("upd", o, m, b)),
            Qt.DirectConnection)
        self.q = queue.Queue()
        self.stop = threading.Event()
        self.control = {}
        self.th = threading.Thread(
            target=run_remote_listen_server,
            args=(self.sig, self.q, self.stop, self.port),
            kwargs={"control": self.control}, daemon=True)
        self.th.start()
        time.sleep(0.3)
        self.res = {}
        self.threads = []

    def next_(self, name, **kw):
        """Seat one mock Next running mock_update_next's script."""
        ops, staged = [], []
        self.res[name] = ops

        def run():
            s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            try:
                trl.mock_update_next(s, ops, staged, "", self.blob, **kw)
            except Exception as ex:                       # noqa: BLE001
                self.res[name + "_err"] = repr(ex)
            finally:
                try:
                    s.close()
                except OSError:
                    pass
        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.threads.append(t)
        return t

    def active(self):
        peers = [e[1] for e in self.events if e[0] == "peers"]
        return peers[-1] if peers else None

    def close(self):
        self.stop.set()
        for t in self.threads:
            t.join(timeout=10)
        self.th.join(timeout=10)


def _blob(tmp):
    blob = b"\x00\x01" * 50 + b"NextSync 5.9.0" + bytes(range(256)) * 20
    path = os.path.join(tmp, "sync5")
    with open(path, "wb") as fh:
        fh.write(blob)
    return blob, path


def test_take_baton_move():
    """The queue helper alone: past reads, never past anything else."""
    q = queue.Queue()
    for c in (("ls", "/a"), ("free", "C"), ("select_next", 2), ("ls", "/b")):
        q.put(c)
    check("a move behind reply-less reads is taken",
          _re_take_baton_move(q) == 2)
    check("...in place: the reads stay queued, in order",
          list(q.queue) == [("ls", "/a"), ("free", "C"), ("ls", "/b")],
          list(q.queue))
    check("no move queued: nothing taken", _re_take_baton_move(q) is None
          and q.qsize() == 3)
    q2 = queue.Queue()
    for c in (("mkdir", "/x"), ("select_next", 3)):
        q2.put(c)
    check("a move behind a write is left where it is",
          _re_take_baton_move(q2) is None and q2.qsize() == 2)
    check("anything that is not a queue fails safe",
          _re_take_baton_move([("select_next", 1)]) is None)


def test_two_updates_at_once():
    tmp = tempfile.mkdtemp(prefix="concupd_")
    rig = Rig()
    rig.blob, upd_file = _blob(tmp)
    cmd = ("update_dot", upd_file, "c:/dot", "5.9.0")
    moved = {}

    def on_k_a():
        # Next A is mid-update (its staged copy is being verified): the
        # user clicks Next B - a stale Refresh of A's pane is still queued
        # in front of the switch - and accepts A's offer a second time.
        if moved:
            return
        moved['t'] = time.time()
        rig.q.put(("ls", "/stale"))
        rig.q.put(("select_next", 2))
        moved['again'] = rig.control["enqueue_to"](1, cmd)

    try:
        rig.next_("A", on_k=on_k_a)
        check("Next A seated", wait_until(lambda: rig.active() == 1))
        rig.next_("B")
        check("Next B seated, A holds the baton",
              wait_until(lambda: any(e[0] == "peers" for e in rig.events[1:]))
              and rig.active() == 1)
        check("A's update is queued on A's own seat",
              rig.control["enqueue_to"](1, cmd))
        check("the baton moves to B while A's update runs",
              wait_until(lambda: rig.active() == 2), rig.events)
        # B now drives the pane: its update, asked from there, runs while A
        # may still be swapping.
        check("B's update is queued on B's own seat",
              rig.control["enqueue_to"](2, cmd))
        for t in rig.threads:
            t.join(timeout=30)
        ups = [e for e in rig.events if e[0] == "upd"]
        first_upd = next(i for i, e in enumerate(rig.events) if e[0] == "upd")
        move_at = next(i for i, e in enumerate(rig.events)
                       if e[0] == "peers" and e[1] == 2)
        check("...before A's update reported (it had not ended yet)",
              move_at < first_upd, rig.events)
        a_ops = [o for o in rig.res["A"] if o != ("L", "/stale")]
        check("A's update ran to the end on the benched seat, unchanged",
              a_ops == DOT_UPDATE_OPS, rig.res["A"])
        check("the stale read went to the new holder, B, not A",
              ("L", "/stale") in rig.res["B"]
              and ("L", "/stale") not in rig.res["A"], rig.res)
        check("B's update ran to the end too",
              [o for o in rig.res["B"] if o != ("L", "/stale")]
              == DOT_UPDATE_OPS, rig.res["B"])
        oks = [e for e in ups if e[1]]
        check("two update verdicts, both complete", len(oks) == 2, ups)
        notrun = [e for e in ups if not e[1]]
        check("the second update asked for A mid-update gets ONE red "
              "verdict saying it was not started",
              moved.get('again') is True and len(notrun) == 1
              and "was not started" in notrun[0][2]
              and ".sync5" in notrun[0][2]
              and notrun[0][3] == "NextSync", notrun)
        check("no mock Next failed", not [k for k in rig.res
                                          if k.endswith("_err")], rig.res)
    finally:
        rig.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_move_behind_a_write_waits():
    tmp = tempfile.mkdtemp(prefix="concupd_w_")
    rig = Rig()
    rig.blob, upd_file = _blob(tmp)

    def on_k_a():
        if rig.res.get("queued"):
            return
        rig.res["queued"] = True
        rig.q.put(("mkdir", "/meant-for-A"))
        rig.q.put(("select_next", 2))

    try:
        rig.next_("A", on_k=on_k_a)
        check("Next A seated", wait_until(lambda: rig.active() == 1))
        rig.next_("B")
        wait_until(lambda: len([e for e in rig.events
                                if e[0] == "peers"]) >= 2)
        rig.control["enqueue_to"](1, ("update_dot", upd_file, "c:/dot",
                                      "5.9.0"))
        check("A's update completes",
              wait_until(lambda: any(e[0] == "upd" for e in rig.events),
                         timeout=30))
        first_upd = next(i for i, e in enumerate(rig.events) if e[0] == "upd")
        check("a move queued behind a write did not jump it: no baton move "
              "before A's update ended",
              all(e[1] == 1 for e in rig.events[:first_upd]
                  if e[0] == "peers"), rig.events)
        check("the write never reached A's link mid-update",
              ("M", "/meant-for-A") not in rig.res["A"], rig.res["A"])
    finally:
        rig.close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    test_take_baton_move()
    test_two_updates_at_once()
    test_move_behind_a_write_waits()
    print("\nRESULT: " + ("ALL PASS" if ok else "FAILURES"))
    sys.exit(0 if ok else 1)
