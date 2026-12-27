"""An operation stays with ITS Next while the pane drives another one
(9.8.4; the worker's half).

The Remote Explorer used to keep one operation for the whole pane, behind
a modal progress dialog: with two Nexts seated, the second could not be
touched until the first one's copy had ended. The worker's part of the cure,
pinned here on the real `-listen` worker with mock Nexts over real sockets:

  * every report names its seat: RemoteExplorerSignals.seat_event(sid, name,
    args) follows each legacy signal named in RE_SEAT_EVENT_NAMES (the legacy
    ones are emitted exactly as before; a signals object with no seat_event
    is used as it is);
  * control['bench_work'](sid, to_sid): what is left of the pane's operation
    on the SHARED queue moves to seat sid's OWN queue, which its session
    serves whether it holds the baton or not, and the baton goes to to_sid
    at once - the put in flight carries on, the pane's reads and a bridge
    command stay for the new holder, and a second transfer runs on the other
    Next meanwhile;
  * control['drain_seat'](sid): Cancel for such an operation - its reply-less
    steps leave the seat's own queue, nothing else does;
  * control['cancel_xfer'](sid): ends that seat's transfer in flight and no
    other's; with no argument, every pane transfer in flight, as before;
  * each seat has a WORK queue beside its own (peers[sid]['work']), served
    after its own and before the shared one: control['enqueue_to'] routes a
    reply-less RE_SEAT_WORK_OPS step there and everything else (a bridge
    client's command, the ident question, a quit, an update) to the seat's
    own queue, so a targeted command is never parked behind a benched
    batch; bench_work fills it and drain_seat empties it;
  * Sessions switched Off while a batch is benched: the Next that dials in
    takes the DRIVEN seat's sid and that seat's work - never the queued
    steps of another seat, which were built for another card.

Run with: python tests/test_seat_work.py
"""
import os
import queue
import shutil
import socket
import sys
import tempfile
import threading
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, Qt                  # noqa: E402

from zxnu_http_bridge import BridgeReply                         # noqa: E402
import zxnu_workers                                              # noqa: E402
from zxnu_workers import (RE_DROP_SKIP_OPS, RE_PUT_ABORT_FRAME,  # noqa: E402
                          RE_SEAT_EVENT_NAMES, RE_SEAT_WORK_OPS,
                          RemoteExplorerSignals, _re_queue_take,
                          _re_seat_sig, run_remote_listen_server)

FAILS = []
T0 = time.time()


def check(name, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + name
          + ("" if cond else "  " + repr(detail)))
    if not cond:
        FAILS.append(name)


def wait_until(fn, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.01)
    return False


# ---------------------------------------------------------------------------
# the wire, the dot's half
# ---------------------------------------------------------------------------
def cs(p):
    c0 = c1 = 0
    for x in p:
        c0 = (c0 ^ x) & 0xff
        c1 = (c1 + c0) & 0xff
    return c0, c1


def frame(payload, pkt=0):
    c0, c1 = cs(payload)
    return ((len(payload) + 5).to_bytes(2, "big") + bytes(payload)
            + bytes([c0, c1, pkt & 0xff]))


def rx_exact(s, n):
    b = b""
    while len(b) < n:
        c = s.recv(n - len(b))
        if not c:
            raise EOFError("the server closed the link")
        b += c
    return b


def rx_frame(s):
    """(payload, packet byte) of the server's next framed reply."""
    hdr = rx_exact(s, 2)
    body = rx_exact(s, ((hdr[0] << 8) | hdr[1]) - 2)
    return body[:-3], body[-1]


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class MockNext:
    """A Next in -listen mode: polls, takes puts (pulling with "Get"),
    answers ls / mkdir / rmdir / rm / the version query, leaves on 'Q'.

    ``hold`` freezes it - before its next Poll, or before the next pull of
    a put - until the test clears it; ``held`` says it is frozen now.
    ``pause_put_at`` freezes it by itself once that many data frames of a
    put have arrived (a transfer in flight, for as long as the test needs).
    A put the server cancels (the framed Error numbered expected XOR 0x80)
    is given up at that frame, as a .sync5 5.9.18+ does."""

    def __init__(self, name, port, pause_put_at=None):
        self.name = name
        self.port = port
        self.pause_put_at = pause_put_at
        self.hold = threading.Event()
        self.held = threading.Event()
        self.ops = []            # (opcode letter, argument) in arrival order
        self.files = {}          # remote path -> bytes of a put that LANDED
        self.part = {}           # remote path -> bytes of the put in flight
        self.cancelled = []      # puts the server cancelled
        self.err = None
        self.sock = None
        self.done = threading.Event()
        self.th = threading.Thread(target=self._run, daemon=True)
        self.th.start()

    # -- helpers ------------------------------------------------------------
    def _gate(self):
        if self.hold.is_set():
            self.held.set()
            while self.hold.is_set():
                time.sleep(0.003)
            self.held.clear()

    def freeze(self):
        """Stop talking at the next Poll or pull; returns once frozen."""
        self.hold.set()
        return self.held.wait(5)

    def thaw(self):
        self.hold.clear()

    def kill(self):
        """The link goes, with no goodbye (the Next was switched off)."""
        try:
            self.sock.close()
        except OSError:
            pass
        self.thaw()

    def seen(self, letter):
        return [a for o, a in list(self.ops) if o == letter]

    def _push(self, sock, payload, pkt=0):
        time.sleep(0.001)
        sock.sendall(frame(payload, pkt))
        ack, _ = rx_frame(sock)
        assert ack[0:1] == b"O", ack

    # -- the session --------------------------------------------------------
    def _run(self):
        sock = None
        try:
            sock = self.sock = socket.create_connection(
                ("127.0.0.1", self.port), timeout=5)
            sock.settimeout(15)
            sock.sendall(b"Listen")
            assert rx_frame(sock)[0] == b"Listening"
            while True:
                self._gate()
                time.sleep(0.004)
                sock.sendall(b"Poll")
                cmd, _ = rx_frame(sock)
                op, arg = cmd[0:1], cmd[1:].decode(errors="replace")
                if op == b"I":
                    continue
                self.ops.append((op.decode(), arg))
                if op == b"Q":
                    break
                if op == b"P":
                    self._put(sock, arg.split("\x00", 1)[0])
                elif op == b"L":
                    pl = b"D" + bytes([0]) + (3).to_bytes(4, "little") \
                        + bytes([len(self.name)]) + self.name.encode()
                    self._push(sock, pl, 0)
                    self._push(sock, b"E", 1)
                elif op in (b"M", b"R", b"X"):
                    self._push(sock, b"O")
                elif op == b"Y":
                    self._push(sock, b"Otest\x001.0")
                else:
                    self._push(sock, b"F")
        except Exception as ex:                           # noqa: BLE001
            self.err = repr(ex)
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            self.done.set()

    def _put(self, sock, path):
        pkt = 0
        got = b""
        frames = 0
        self.part[path] = got
        while True:
            if self.pause_put_at is not None and frames == self.pause_put_at:
                self.pause_put_at = None
                self.hold.set()
            self._gate()
            time.sleep(0.001)
            sock.sendall(b"Get")
            payload, num = rx_frame(sock)
            if num != pkt:
                assert payload == RE_PUT_ABORT_FRAME and num == (pkt ^ 0x80), \
                    (payload, num, pkt)
                self.cancelled.append(path)
                self.part.pop(path, None)
                time.sleep(0.002)
                sock.sendall(frame(b"F", 0))     # the put failed
                assert rx_frame(sock)[0] == b"Ok"
                return
            if not payload:
                self.part.pop(path, None)
                self.files[path] = got           # the end-of-file frame
                return
            got += payload
            self.part[path] = got
            frames += 1
            pkt = (pkt + 1) & 0xff


class Rig:
    """One real worker on an OS-chosen port; every signal recorded, in
    arrival order, with the thread that emitted it."""

    def __init__(self, sig=None):
        QCoreApplication.instance() or QCoreApplication(sys.argv)
        self.port = free_port()
        self.sig = sig if sig is not None else RemoteExplorerSignals()
        self.rec = []            # ("legacy" | "seat", name, args..., thread)
        self.rosters = []        # (active, [sid, ...]) per peers emission
        self.logs = []
        if sig is None:
            for name in sorted(RE_SEAT_EVENT_NAMES):
                getattr(self.sig, name).connect(self._legacy(name),
                                                Qt.DirectConnection)
            self.sig.seat_event.connect(
                lambda sid, name, args: self.rec.append(
                    ("seat", name, tuple(args), sid, threading.get_ident())),
                Qt.DirectConnection)
            self.sig.peers.connect(
                lambda p: self.rosters.append((p[0], [s for s, _ in p[1]])),
                Qt.DirectConnection)
            self.sig.log.connect(self.logs.append, Qt.DirectConnection)
        self.q = queue.Queue()
        self.stop = threading.Event()
        self.control = {}
        self.th = threading.Thread(
            target=run_remote_listen_server,
            args=(self.sig, self.q, self.stop, self.port),
            kwargs={"control": self.control, "verify_crc": lambda: False},
            daemon=True)
        self.th.start()
        wait_until(lambda: "drain_seat" in self.control, 5)
        self.nexts = []

    def _legacy(self, name):
        def slot(*args):
            self.rec.append(("legacy", name, tuple(args), None,
                             threading.get_ident()))
        return slot

    def seat(self, name, **kw):
        """Seat one mock Next and wait until the roster holds it."""
        n = len(self.control["roster"]()[1])
        m = MockNext(name, self.port, **kw)
        self.nexts.append(m)
        wait_until(lambda: len(self.control["roster"]()[1]) == n + 1, 5)
        return m

    def active(self):
        return self.control["roster"]()[0]

    def seat_events(self, name):
        """[(sid, args)] of every seat_event called *name*."""
        return [(e[3], e[2]) for e in list(self.rec)
                if e[0] == "seat" and e[1] == name]

    def legacy(self, name):
        return [e[2] for e in list(self.rec)
                if e[0] == "legacy" and e[1] == name]

    def close(self):
        for m in self.nexts:
            m.thaw()
        self.q.put(("quit",))            # every Next is told to leave
        for m in self.nexts:
            m.done.wait(5)
        self.stop.set()
        self.th.join(timeout=5)


def make_file(tmp, name, size):
    path = os.path.join(tmp, name)
    body = bytes((i * 7 + len(name)) & 0xff for i in range(size))
    with open(path, "wb") as fh:
        fh.write(body)
    return path, body


# ---------------------------------------------------------------------------
# (a) every report names its seat
# ---------------------------------------------------------------------------
class _FakeSignal:
    def __init__(self, sink, name):
        self._sink = sink
        self._name = name

    def emit(self, *args):
        self._sink.append((self._name, args))


class _FakeSignals:
    """A duck-typed signals object from before seat_event: the names the
    worker emits, and nothing else."""

    def __init__(self):
        self.out = []
        for name in ("connected", "disconnected", "peers", "listing",
                     "ls_failed", "got", "put_done", "dot_update",
                     "put_verify_failed", "op_done", "os_protected",
                     "invalid_drive", "next_aborted", "xfer_progress",
                     "drives", "ident", "seat_ident", "free_space", "fsize",
                     "op_progress", "marked", "log", "error", "port_in_use"):
            setattr(self, name, _FakeSignal(self.out, name))


def test_proxy():
    print("\n== the seat's view of the signals (_re_seat_sig) ==")
    fake = _FakeSignals()
    check("a signals object with no seat_event is returned unchanged",
          _re_seat_sig(fake, 3) is fake)
    QCoreApplication.instance() or QCoreApplication(sys.argv)
    real = RemoteExplorerSignals()
    got = []
    real.put_done.connect(lambda ok, r: got.append(("put_done", ok, r)),
                          Qt.DirectConnection)
    real.log.connect(lambda m: got.append(("log", m)), Qt.DirectConnection)
    real.seat_event.connect(
        lambda sid, name, args: got.append(("seat", sid, name, args)),
        Qt.DirectConnection)
    p = _re_seat_sig(real, 4)
    p.put_done.emit(True, "/a")
    check("an enveloped signal emits the real one, then seat_event",
          got == [("put_done", True, "/a"),
                  ("seat", 4, "put_done", (True, "/a"))], got)
    del got[:]
    p.log.emit("hello")
    check("a signal outside the set is the real signal, with no envelope",
          got == [("log", "hello")] and p.log is real.log
          and p.peers is real.peers and p.dot_update is real.dot_update, got)
    pp = _re_seat_sig(p, 9)
    del got[:]
    pp.error.emit("x")
    check("wrapping a proxy re-wraps its base: one envelope, the new sid",
          got == [("seat", 9, "error", ("x",))] and pp._re_base is real, got)
    none = _re_seat_sig(real, None)
    del got[:]
    none.put_done.emit(False, "/b")
    check("sid None is 'no particular seat'",
          got == [("put_done", False, "/b"),
                  ("seat", None, "put_done", (False, "/b"))], got)
    check("the set is the design's seventeen reports",
          RE_SEAT_EVENT_NAMES == frozenset({
              "listing", "ls_failed", "got", "put_done", "op_done",
              "os_protected", "invalid_drive", "next_aborted",
              "xfer_progress", "drives", "free_space", "ident", "seat_ident",
              "fsize", "op_progress", "marked", "error"})
          and all(hasattr(real, n) for n in RE_SEAT_EVENT_NAMES))
    check("a name the signals object does not have is still an error",
          not hasattr(p, "no_such_signal") and not hasattr(p, "_re_nothing"))
    helper_out = []
    real.error.connect(lambda m: helper_out.append(m), Qt.DirectConnection)
    del got[:]
    zxnu_workers._re_retry_give_up(
        p, {'cmd': ("put", "C:/x/up.bin", "/d/"), 'attempt': 2,
            'label': "put /d/"}, "test")
    zxnu_workers._re_retry_give_up(
        p, {'cmd': ("ls", "/d"), 'attempt': 1, 'label': "ls /d"}, "test")
    check("a helper handed the seat's view reports under that seat",
          [g for g in got if g[0] == "seat"]
          == [("seat", 4, "put_done", (False, "/d/up.bin")),
              ("seat", 4, "error", ("ls /d: test",))]
          and helper_out == ["ls /d: test"], got)


def test_fake_signals(tmp):
    print("\n== a signals object without seat_event: the worker as before ==")
    fake = _FakeSignals()
    rig = Rig(sig=fake)
    try:
        m = rig.seat("old")
        local, body = make_file(tmp, "old.bin", 1500)
        rig.q.put(("ls", "/x"))
        rig.q.put(("put", local, "/x/old.bin"))
        rig.q.put(("mark", "t1"))
        ok = wait_until(lambda: any(n == "marked" for n, _ in fake.out), 8)
        names = [n for n, _ in fake.out]
        check("the listing, the put and the mark are all reported",
              ok and ("listing", ("/x", [(False, 3, "old")])) in fake.out
              and ("put_done", (True, "/x/old.bin")) in fake.out
              and ("marked", ("t1",)) in fake.out, fake.out)
        check("...in the order they were queued",
              names.index("listing") < names.index("put_done")
              < names.index("marked"), names)
        check("the file landed whole", m.files.get("/x/old.bin") == body)
        check("no report was lost or doubled",
              names.count("put_done") == 1 and names.count("listing") == 1
              and names.count("connected") == 1, names)
    finally:
        rig.close()
    check("the worker ended with one disconnected",
          [n for n, _ in fake.out].count("disconnected") == 1)


def test_envelope(tmp):
    print("\n== every enveloped report: the legacy signal AND seat_event ==")
    rig = Rig()
    try:
        a = rig.seat("alpha")
        b = rig.seat("beta")
        check("two Nexts seated, the first one driven",
              rig.control["roster"]()[0] == 1
              and [s for s, _ in rig.control["roster"]()[1]] == [1, 2],
              rig.control["roster"]())
        fa, body_a = make_file(tmp, "a.bin", 2600)
        fb, body_b = make_file(tmp, "b.bin", 2100)
        check("a targeted put is accepted for the benched seat",
              rig.control["enqueue_to"](2, ("put", fb, "/t/b.bin")) is True)
        rig.q.put(("put", fa, "/s/a.bin"))
        rig.q.put(("ls", "/s"))
        rig.q.put(("mkdir", "/s/new"))
        rig.q.put(("mark", "end"))
        rig.control["enqueue_to"](2, ("seat_version",))
        ok = wait_until(lambda: rig.seat_events("marked")
                        and rig.seat_events("seat_ident")
                        and len(rig.seat_events("put_done")) == 2, 10)
        check("both puts, the listing, the mkdir and the mark came back", ok,
              [e[:4] for e in rig.rec])
        check("the shared put is reported by the driven seat (sid 1)",
              (1, (True, "/s/a.bin")) in rig.seat_events("put_done")
              and a.files.get("/s/a.bin") == body_a,
              rig.seat_events("put_done"))
        check("the targeted put by the benched one (sid 2), baton unmoved",
              (2, (True, "/t/b.bin")) in rig.seat_events("put_done")
              and b.files.get("/t/b.bin") == body_b and rig.active() == 1,
              rig.seat_events("put_done"))
        check("the legacy put_done fired once per put, as before",
              sorted(rig.legacy("put_done"))
              == [(True, "/s/a.bin"), (True, "/t/b.bin")],
              rig.legacy("put_done"))
        check("listing, op_done and marked carry sid 1",
              rig.seat_events("listing") == [(1, ("/s", [(False, 3, "alpha")]))]
              and rig.seat_events("op_done") == [(1, (True, "mkdir", "/s/new"))]
              and rig.seat_events("marked") == [(1, ("end",))],
              (rig.seat_events("listing"), rig.seat_events("op_done"),
               rig.seat_events("marked")))
        check("seat_ident is enveloped under its own seat",
              rig.seat_events("seat_ident") == [(2, (2, "test", "1.0"))]
              and rig.legacy("seat_ident") == [(2, "test", "1.0")],
              rig.seat_events("seat_ident"))
        prog = rig.seat_events("xfer_progress")
        check("each put's progress names the seat moving it",
              {(s, a_[1]) for s, a_ in prog}
              == {(1, "/s/a.bin"), (2, "/t/b.bin")}
              and (1, ("put", "/s/a.bin", 2600, 2600)) in prog
              and (2, ("put", "/t/b.bin", 2100, 2100)) in prog, prog)
        # A client that does not ask for -listen: the accept loop's own
        # error, i.e. no particular seat.
        s = socket.create_connection(("127.0.0.1", rig.port), timeout=5)
        s.sendall(b"Hello!")
        ok = wait_until(lambda: rig.seat_events("error"), 5)
        s.close()
        check("the accept loop's report carries sid None",
              ok and rig.seat_events("error")
              == [(None, ("Connected client did not request -listen mode.",))]
              and rig.legacy("error")
              == [("Connected client did not request -listen mode.",)],
              rig.seat_events("error"))
        # Every seat_event is the report its thread emitted just before,
        # and every enveloped legacy report has its seat_event.
        by_thread = {}
        for e in list(rig.rec):
            by_thread.setdefault(e[4], []).append(e)
        paired = True
        for seq in by_thread.values():
            if len(seq) % 2:
                paired = False
            for i in range(0, len(seq) - 1, 2):
                lg, st = seq[i], seq[i + 1]
                if not (lg[0] == "legacy" and st[0] == "seat"
                        and lg[1] == st[1] and lg[2] == st[2]):
                    paired = False
        check("each seat_event directly follows its legacy signal, same "
              "name, same arguments", paired and len(rig.rec) >= 12,
              [e[:4] for e in rig.rec])
        check("nothing outside the set is enveloped",
              {e[1] for e in rig.rec if e[0] == "seat"}
              <= RE_SEAT_EVENT_NAMES and rig.logs and rig.rosters)
    finally:
        rig.close()


# ---------------------------------------------------------------------------
# (b) bench_work
# ---------------------------------------------------------------------------
def test_queue_helpers():
    print("\n== the queue helpers ==")
    reply = BridgeReply()
    q = queue.Queue()
    items = [("put", "l1", "/r1"), ("ls", "/a"), ("mkdir", "/b", reply),
             ("select_next", 2), ("get", "/g", "d"), ("free", "C"),
             ("drives",), ("version",), ("mark", "t"), ("quit_app",),
             ("fsize", "/s")]
    for c in items:
        q.put(c)
    took = _re_queue_take(q, zxnu_workers._re_benchable)
    check("bench takes the reply-less commands that are not reads or moves",
          took == [("put", "l1", "/r1"), ("get", "/g", "d"), ("mark", "t"),
                   ("quit_app",), ("fsize", "/s")], took)
    check("...in place: the reads, the move and the bridge command stay, "
          "in order",
          list(q.queue) == [("ls", "/a"), ("mkdir", "/b", reply),
                            ("select_next", 2), ("free", "C"), ("drives",),
                            ("version",)], list(q.queue))
    check("...and the queue still works (a put lands behind them)",
          q.qsize() == 6 and q.get_nowait() == ("ls", "/a"))
    check("anything that is not a queue fails safe",
          _re_queue_take([("put", "a", "b")], zxnu_workers._re_benchable)
          == [])
    check("the reads bench_work leaves are RE_DROP_SKIP_OPS",
          {"ls", "drives", "free", "version", "select_next"}
          <= RE_DROP_SKIP_OPS)
    check("the drain's ops are the design's ten",
          tuple(RE_SEAT_WORK_OPS) == ("put", "get", "mkdir", "rmdir", "rm",
                                      "rmtree", "rename", "rcpy", "mark",
                                      "fsize"))


def test_bench_work(tmp):
    print("\n== bench_work: the operation stays with its Next ==")
    rig = Rig()
    try:
        a = rig.seat("alpha", pause_put_at=2)    # its first put stops mid-way
        b = rig.seat("beta")
        f1, body1 = make_file(tmp, "one.bin", 4000)
        f2, body2 = make_file(tmp, "two.bin", 1800)
        f3, body3 = make_file(tmp, "three.bin", 2300)
        f4, body4 = make_file(tmp, "four.bin", 3100)
        reply = BridgeReply()
        # The pane's operation on the Next it drives (seat 1): three puts.
        # A Refresh and a bridge client's command are queued among them.
        rig.q.put(("put", f1, "/op/one.bin"))
        rig.q.put(("put", f2, "/op/two.bin"))
        rig.q.put(("ls", "/shown"))
        rig.q.put(("mkdir", "/bridge", reply))
        rig.q.put(("put", f3, "/op/three.bin"))
        check("the first put is in flight on Next 1", a.held.wait(5)
              and len(a.part.get("/op/one.bin", b"")) == 2 * 512,
              (a.ops, a.err))
        check("an unknown seat: None, and nothing moves",
              rig.control["bench_work"](99) is None
              and rig.control["bench_work"](1, 99) is None
              and rig.control["bench_work"](99, 2) is None
              and rig.q.qsize() == 4 and rig.active() == 1,
              (rig.q.qsize(), rig.active()))
        n_rosters = len(rig.rosters)
        moved = rig.control["bench_work"](1, 2)
        check("bench_work(1, 2) moves the two puts still queued", moved == 2,
              moved)
        check("the roster reports Next 2 driven at once",
              len(rig.rosters) == n_rosters + 1
              and rig.rosters[-1] == (2, [1, 2]) and rig.active() == 2,
              rig.rosters[-3:])
        # Next 2 serves what stayed on the shared queue...
        res = reply.wait(5)
        check("the bridge command left on the shared queue is served by "
              "Next 2", bool(res and res.get("ok"))
              and b.seen("M") == ["/bridge"] and not a.seen("M"),
              (res, b.ops, a.ops))
        check("...and so is the pane's read, reported under sid 2",
              wait_until(lambda: rig.seat_events("listing"), 5)
              and rig.seat_events("listing")
              == [(2, ("/shown", [(False, 3, "beta")]))]
              and b.seen("L") == ["/shown"] and not a.seen("L"),
              rig.seat_events("listing"))
        # ...and a second transfer, started on the Next now on show, runs
        # to its end while the first one is still in flight on Next 1.
        rig.q.put(("put", f4, "/second/four.bin"))
        check("a put queued after the move lands on Next 2",
              wait_until(lambda: b.files.get("/second/four.bin") == body4, 8)
              and wait_until(lambda: (2, (True, "/second/four.bin"))
                             in rig.seat_events("put_done"), 5),
              (b.ops, rig.seat_events("put_done")))
        check("...while Next 1's put is still in flight (two at once)",
              a.held.is_set() and "/op/one.bin" in a.part
              and not a.files and rig.active() == 2, (a.files.keys(), a.ops))
        a.thaw()
        # put_done goes out with the last data frame; the Next still pulls
        # the empty end-of-file frame after it, so wait for the file too.
        ok = (wait_until(lambda: len(rig.seat_events("put_done")) == 4, 10)
              and wait_until(lambda: "/op/three.bin" in a.files, 5))
        check("Next 1, benched, finishes its three puts", ok
              and a.files.get("/op/one.bin") == body1
              and a.files.get("/op/two.bin") == body2
              and a.files.get("/op/three.bin") == body3,
              (sorted(a.files), rig.seat_events("put_done"), a.err))
        check("...in the order they were queued",
              a.seen("P") == ["/op/one.bin", "/op/two.bin", "/op/three.bin"],
              a.seen("P"))
        check("none of them went to Next 2's card",
              sorted(b.files) == ["/second/four.bin"]
              and b.seen("P") == ["/second/four.bin"], b.ops)
        check("every put_done of the operation carries sid 1",
              sorted(rig.seat_events("put_done"))
              == [(1, (True, "/op/one.bin")), (1, (True, "/op/three.bin")),
                  (1, (True, "/op/two.bin")), (2, (True, "/second/four.bin"))],
              rig.seat_events("put_done"))
        check("the legacy signal still fires once per put",
              len(rig.legacy("put_done")) == 4, rig.legacy("put_done"))
        check("the baton stayed where the pane put it", rig.active() == 2)
        # No baton change asked: the work moves, the roster says nothing.
        f5, body5 = make_file(tmp, "five.bin", 900)
        b.freeze()
        rig.q.put(("put", f5, "/late/five.bin"))
        rig.q.put(("ls", "/again"))
        n_rosters = len(rig.rosters)
        check("bench_work(2) with no target moves the work and no baton",
              rig.control["bench_work"](2) == 1 and rig.active() == 2
              and len(rig.rosters) == n_rosters and rig.q.qsize() == 1,
              (rig.active(), rig.q.qsize()))
        check("bench_work to the seat already driven is no roster event",
              rig.control["bench_work"](2, 2) == 0
              and len(rig.rosters) == n_rosters)
        b.thaw()
        check("the moved put is served from the seat's own queue",
              wait_until(lambda: b.files.get("/late/five.bin") == body5, 8)
              and wait_until(lambda: (2, (True, "/late/five.bin"))
                             in rig.seat_events("put_done"), 5), b.ops)
        check("neither mock Next met anything unexpected",
              a.err is None and b.err is None, (a.err, b.err))
    finally:
        rig.close()


def test_benched_seat_dies(tmp):
    print("\n== a benched Next that goes takes its batch with it ==")
    rig = Rig()
    try:
        a = rig.seat("alpha", pause_put_at=2)
        b = rig.seat("beta")
        f1, _ = make_file(tmp, "k1.bin", 4000)
        f2, _ = make_file(tmp, "k2.bin", 1000)
        rig.q.put(("put", f1, "/k/one.bin"))
        rig.q.put(("put", f2, "/k/two.bin"))
        rig.q.put(("mkdir", "/k/dir"))
        check("the first put is in flight on Next 1", a.held.wait(5), a.ops)
        check("the rest of the batch moves to seat 1",
              rig.control["bench_work"](1, 2) == 2 and rig.active() == 2)
        a.kill()
        check("the roster drops seat 1, Next 2 stays driven",
              wait_until(lambda: rig.control["roster"]()
                         == (2, [(2, "127.0.0.1")]), 6),
              rig.control["roster"]())
        check("the put in flight gets its one failed put_done, under sid 1",
              rig.seat_events("put_done") == [(1, (False, "/k/one.bin"))]
              and rig.legacy("put_done") == [(False, "/k/one.bin")],
              rig.seat_events("put_done"))
        time.sleep(0.4)
        check("nothing of the batch reaches Next 2's card, or is reported",
              not b.seen("P") and not b.seen("M") and rig.q.qsize() == 0
              and len(rig.seat_events("put_done")) == 1
              and not rig.seat_events("op_done")
              and not rig.seat_events("error"),
              (b.ops, rig.q.qsize(), [e[:4] for e in rig.rec]))
        check("the benched seat's work is gone with it",
              rig.control["drain_seat"](1) == 0
              and rig.control["drain_seat"](None) == 0)
    finally:
        rig.close()


def test_bench_work_refusals(tmp):
    print("\n== bench_work: Sessions Off and a held retry move nothing ==")
    sessions = {"on": False}
    QCoreApplication.instance() or QCoreApplication(sys.argv)
    sig = RemoteExplorerSignals()
    q = queue.Queue()
    stop = threading.Event()
    control = {}
    port = free_port()
    th = threading.Thread(
        target=run_remote_listen_server, args=(sig, q, stop, port),
        kwargs={"control": control, "verify_crc": lambda: False,
                "sessions": lambda: sessions["on"]}, daemon=True)
    th.start()
    wait_until(lambda: "bench_work" in control, 5)
    m = MockNext("solo", port)
    try:
        wait_until(lambda: control["roster"]()[1], 5)
        sid = control["roster"]()[0]
        m.freeze()
        f, _ = make_file(tmp, "solo.bin", 600)
        q.put(("put", f, "/solo.bin"))
        check("Sessions Off: bench_work answers None and moves nothing",
              control["bench_work"](sid) is None and q.qsize() == 1,
              q.qsize())
        sessions["on"] = True
        control["retry"] = {"cmd": ("ls", "/held"), "attempt": 1,
                            "due": time.monotonic() + 60,
                            "deadline": time.monotonic() + 60,
                            "label": "ls /held", "gen": -1}
        held = control["retry"]
        check("a link-loss retry held: None, nothing moves, the retry stays",
              control["bench_work"](sid) is None and q.qsize() == 1
              and control.get("retry") is held, q.qsize())
        control.pop("retry", None)
        check("with neither, the work moves",
              control["bench_work"](sid) == 1 and q.qsize() == 0)
    finally:
        m.thaw()
        q.put(("quit",))
        m.done.wait(5)
        stop.set()
        th.join(timeout=5)


# ---------------------------------------------------------------------------
# (b2) the seat's WORK queue
# ---------------------------------------------------------------------------
def test_work_routing_rule():
    print("\n== what goes on a seat's WORK queue ==")
    reply = BridgeReply()
    seat_work = zxnu_workers._re_seat_work
    check("every reply-less step of the pane's operation is seat work",
          all(seat_work((op, "/a", "/b")) for op in RE_SEAT_WORK_OPS))
    check("...and nothing else: a bridge client's command, the ident "
          "question, a quit, an update, the pane's reads",
          not any(seat_work(c) for c in (
              ("mkdir", "/a", reply), ("put", "l", "/r", reply),
              ("ls", "/a", reply), ("seat_version",), ("version",),
              ("quit",), ("quit_app",), ("quit_app", reply),
              ("update_dot", "l", "c:/dot", "5.9.20"), ("ls", "/a"),
              ("drives",), ("free", "C"), ("select_next", 2), (), None)))
    with open(os.path.join(ROOT, "zxnu_workers.py"), encoding="utf-8") as fh:
        wk = fh.read()
    serve = wk[wk.find("def run_remote_listen_server("):]

    def body(name):
        part = serve[serve.find("        def %s(" % name):]
        ends = [i for i in (part.find("\n        def ", 1),
                            part.find("\n        control[")) if i > 0]
        return part[:min(ends)]

    put = body("_seat_put")
    check("_seat_put is the one router: seat work to 'work', the rest to 'q'",
          "if _re_seat_work(cmd) and p.get('work') is not None:" in put
          and put.find("p['work'].put(cmd)") < put.find("p['q'].put(cmd)")
          and put.count(".put(cmd)") == 2, put)
    check("enqueue_to and bench_work both go through it",
          "_seat_put(p, cmd)" in body("_enqueue_to")
          and "_seat_put(p, c)" in body("_bench_work"))
    check("drain_seat empties the work queue as well as the seat's own",
          "for q_ in (p.get('work'), p['q']):" in body("_drain_seat"))
    sess = wk[wk.find("def _re_session("):
              wk.find("def run_remote_listen_server(")]
    poll = sess[sess.find("cmd = my_q.get_nowait()"):]
    check("a Poll takes the seat's own queue, then its work, then the "
          "shared queue",
          0 <= poll.find("cmd = _pop_work()") < poll.find("cmd = _pop_shared()")
          and poll.find("cmd = _pop_shared()") < 400, poll[:400])
    check("each seat is made with a work queue of its own",
          "'q': my_q, 'work': my_work," in serve
          and "my_work = queue.Queue()" in serve)


def test_work_queue_order(tmp):
    print("\n== the work queue is served after the seat's own, before the "
          "shared one ==")
    rig = Rig()
    try:
        a = rig.seat("alpha", pause_put_at=2)    # its first put stops mid-way
        b = rig.seat("beta")
        to = rig.control["enqueue_to"]
        f1, body1 = make_file(tmp, "wq1.bin", 4000)
        f2, body2 = make_file(tmp, "wq2.bin", 1800)
        f3, body3 = make_file(tmp, "wq3.bin", 2300)
        for f, name in ((f1, "one"), (f2, "two"), (f3, "three")):
            rig.q.put(("put", f, "/wq/%s.bin" % name))
        check("the first put is in flight on Next 1", a.held.wait(5), a.ops)
        check("the two puts still queued are benched onto seat 1",
              rig.control["bench_work"](1, 2) == 2 and rig.active() == 2)
        # A bridge client's command for that seat (?session=1) arrives
        # while its batch waits: it is not parked behind the batch.
        reply = BridgeReply()
        check("a bridge command for the benched seat is accepted",
              to(1, ("mkdir", "/wq/bridge", reply)) is True)
        a.pause_put_at = 1              # ...and stop again inside put two
        a.thaw()
        res = reply.wait(8)
        ok = wait_until(lambda: a.held.is_set() and "/wq/two.bin" in a.part, 8)
        check("it is answered once the put in flight has ended", bool(
            res and res.get("ok")), res)
        check("...BEFORE the batch's remaining puts: one is only starting, "
              "the other has not been served", ok
              and a.ops == [("P", "/wq/one.bin"), ("M", "/wq/bridge"),
                            ("P", "/wq/two.bin")]
              and "/wq/three.bin" not in a.files
              and "/wq/two.bin" not in a.files, (a.ops, sorted(a.files)))
        a.thaw()
        ok = (wait_until(lambda: len(rig.seat_events("put_done")) == 3, 10)
              and wait_until(lambda: "/wq/three.bin" in a.files, 5))
        check("the batch then lands whole, in its order", ok
              and a.ops == [("P", "/wq/one.bin"), ("M", "/wq/bridge"),
                            ("P", "/wq/two.bin"), ("P", "/wq/three.bin")]
              and a.files.get("/wq/one.bin") == body1
              and a.files.get("/wq/two.bin") == body2
              and a.files.get("/wq/three.bin") == body3, (a.ops, a.err))
        check("...reported under sid 1; nothing of it reached Next 2",
              sorted(rig.seat_events("put_done"))
              == [(1, (True, "/wq/one.bin")), (1, (True, "/wq/three.bin")),
                  (1, (True, "/wq/two.bin"))] and not b.ops,
              (rig.seat_events("put_done"), b.ops))
        # The routing, by the order a seat serves what it was handed: Next
        # 2 is driven now, and frozen while four commands are queued.
        check("Next 2 stops polling", b.freeze())
        reply2 = BridgeReply()
        rig.q.put(("mkdir", "/order/shared"))            # the shared queue
        to(2, ("mkdir", "/order/work"))                  # -> its work
        to(2, ("rm", "/order/work.x"))                   # -> its work
        to(2, ("seat_version",))                         # -> its own queue
        to(2, ("mkdir", "/order/bridge", reply2))        # -> its own queue
        b.thaw()
        res = reply2.wait(8)
        ok = wait_until(lambda: len(b.ops) == 5, 8)
        check("enqueue_to: the ident question and a command with a reply "
              "sink go to the seat's own queue, a reply-less step to its "
              "work - served in that order, the shared queue last",
              ok and bool(res and res.get("ok"))
              and b.ops == [("Y", ""), ("M", "/order/bridge"),
                            ("M", "/order/work"), ("X", "/order/work.x"),
                            ("M", "/order/shared")], (b.ops, res))
        # bench_work fills the work queue, drain_seat empties it.
        check("Next 2 stops polling again", b.freeze())
        n_b = len(b.ops)
        rig.q.put(("put", f2, "/drained/two.bin"))
        rig.q.put(("mkdir", "/drained/dir"))
        rig.q.put(("ls", "/drained"))
        check("bench_work(2) moves the batch off the shared queue",
              rig.control["bench_work"](2) == 2
              and list(rig.q.queue) == [("ls", "/drained")], list(rig.q.queue))
        to(2, ("seat_version",))
        check("drain_seat(2) takes it off the seat's work queue",
              rig.control["drain_seat"](2) == 2
              and rig.control["drain_seat"](2) == 0)
        b.thaw()
        ok = wait_until(lambda: len(b.ops) == n_b + 2, 8)
        time.sleep(0.1)
        check("what was drained is never served; the rest is",
              ok and b.ops[n_b:] == [("Y", ""), ("L", "/drained")]
              and "/drained/two.bin" not in b.files, b.ops[n_b:])
        check("neither mock Next met anything unexpected",
              a.err is None and b.err is None, (a.err, b.err))
    finally:
        rig.close()


def test_sessions_off_eviction_drops_another_seats_work(tmp):
    print("\n== Sessions switched Off: a benched seat's batch is not handed "
          "to the newcomer ==")
    sessions = {"on": True}
    QCoreApplication.instance() or QCoreApplication(sys.argv)
    sig = RemoteExplorerSignals()
    events = []
    sig.seat_event.connect(
        lambda sid, name, args: events.append((sid, name, tuple(args))),
        Qt.DirectConnection)
    q = queue.Queue()
    stop = threading.Event()
    control = {}
    port = free_port()
    th = threading.Thread(
        target=run_remote_listen_server, args=(sig, q, stop, port),
        kwargs={"control": control, "verify_crc": lambda: False,
                "sessions": lambda: sessions["on"]}, daemon=True)
    th.start()
    wait_until(lambda: "bench_work" in control, 5)
    m1 = m2 = m3 = None
    try:
        m1 = MockNext("one", port, pause_put_at=2)
        wait_until(lambda: len(control["roster"]()[1]) == 1, 5)
        m2 = MockNext("two", port)
        wait_until(lambda: len(control["roster"]()[1]) == 2, 5)
        check("Sessions On: two Nexts seated, the first one driven",
              control["roster"]() == (1, [(1, "127.0.0.1"), (2, "127.0.0.1")]),
              control["roster"]())
        f1, _ = make_file(tmp, "ev1.bin", 4000)
        f2, _ = make_file(tmp, "ev2.bin", 900)
        f3, _ = make_file(tmp, "ev3.bin", 1100)
        q.put(("put", f1, "/ev/one.bin"))
        q.put(("put", f2, "/ev/two.bin"))
        q.put(("put", f3, "/ev/three.bin"))
        q.put(("rm", "/ev/old.bin"))
        check("the first put is in flight on Next 1 (it stays there)",
              m1.held.wait(5), m1.ops)
        check("the rest of its batch is benched onto seat 1, Next 2 driven",
              control["bench_work"](1, 2) == 3 and control["roster"]()[0] == 2
              and q.qsize() == 0)
        # The driven seat has work of its own queued too: THAT one follows
        # the sid to the newcomer.
        check("Next 2 stops polling", m2.freeze())
        check("a step is queued on the driven seat's own work queue",
              control["enqueue_to"](2, ("mkdir", "/ev/mine")) is True)
        sessions["on"] = False          # Settings -> Sessions, switched Off
        m3 = MockNext("three", port)
        check("the Next dialing in takes the DRIVEN seat's sid, alone",
              wait_until(lambda: control["roster"]()
                         == (2, [(2, "127.0.0.1")]), 6), control["roster"]())
        q.put(("mkdir", "/ev/after"))   # served last: the shared queue
        ok = wait_until(lambda: m3.seen("M") == ["/ev/mine", "/ev/after"], 8)
        check("it is asked its version, then serves the driven seat's work, "
              "then the shared queue", ok
              and m3.ops == [("Y", ""), ("M", "/ev/mine"), ("M", "/ev/after")],
              (m3.ops, m3.err))
        time.sleep(0.2)
        check("none of seat 1's queued steps is ever served to it",
              not m3.seen("P") and not m3.seen("X") and not m3.files
              and len(m3.ops) == 3, m3.ops)
        check("...and none is left queued anywhere",
              q.qsize() == 0 and control["drain_seat"](None) == 0)
        done = [e for e in events if e[1] in ("put_done", "op_done")]
        check("seat 1's put in flight got its one failed report, under sid "
              "1; its queued steps none",
              wait_until(lambda: (1, "put_done", (False, "/ev/one.bin"))
                         in events, 5)
              and [e for e in events if e[1] == "put_done"]
              == [(1, "put_done", (False, "/ev/one.bin"))], done)
        check("the newcomer's own steps are reported under sid 2",
              [e for e in events if e[1] == "op_done"]
              == [(2, "op_done", (True, "mkdir", "/ev/mine")),
                  (2, "op_done", (True, "mkdir", "/ev/after"))], done)
        check("the newcomer met nothing unexpected", m3.err is None, m3.err)
    finally:
        for m in (m1, m2, m3):
            if m is not None:
                m.thaw()
        q.put(("quit",))
        if m3 is not None:
            m3.done.wait(5)
        stop.set()
        th.join(timeout=5)


# ---------------------------------------------------------------------------
# (c) drain_seat
# ---------------------------------------------------------------------------
def test_drain_seat(tmp):
    print("\n== drain_seat: Cancel for an operation on a seat's own queue ==")
    rig = Rig()
    try:
        a = rig.seat("alpha")
        b = rig.seat("beta")
        f, _ = make_file(tmp, "d.bin", 700)
        check("both Nexts stop polling for the test", a.freeze() and b.freeze())
        reply = BridgeReply()
        work = [("put", f, "/w/d.bin"), ("get", "/w/g", tmp),
                ("mkdir", "/w/m"), ("rmdir", "/w/r"), ("rm", "/w/x"),
                ("rmtree", "/w/t"), ("rename", "/w/a", "/w/b"),
                ("rcpy", "/w/a", "/w/c"), ("mark", "tok"), ("fsize", "/w/a")]
        stay = [("seat_version",), ("mkdir", "/kept", reply), ("ls", "/kept")]
        to = rig.control["enqueue_to"]
        for c in (work[:4] + stay[:1] + work[4:8] + stay[1:2] + work[8:]
                  + stay[2:]):
            to(2, c)
        to(1, ("rm", "/one/x"))
        check("a seat that is not seated: 0",
              rig.control["drain_seat"](99) == 0)
        check("drain_seat(2) takes the ten reply-less steps and counts them",
              rig.control["drain_seat"](2) == 10)
        check("...a second call finds nothing", rig.control["drain_seat"](2) == 0)
        b.thaw()
        res = reply.wait(5)
        ok = wait_until(lambda: rig.seat_events("listing"), 5)
        check("what stayed is served: the version query, the bridge "
              "command, the read", ok and bool(res and res.get("ok"))
              and b.ops == [("Y", ""), ("M", "/kept"), ("L", "/kept")]
              and rig.seat_events("seat_ident") == [(2, (2, "test", "1.0"))],
              (b.ops, res))
        check("none of the drained steps reported anything",
              not rig.seat_events("put_done") and not rig.seat_events("op_done")
              and not rig.seat_events("marked") and not rig.seat_events("got")
              and not rig.seat_events("fsize") and not rig.seat_events("error"),
              [e[:4] for e in rig.rec])
        check("the other seat's queue was not touched", not a.ops)
        a.thaw()
        check("...its own step is served",
              wait_until(lambda: a.seen("X") == ["/one/x"], 5), a.ops)
        # every seat's, as the server's stop asks
        check("both freeze again", a.freeze() and b.freeze())
        to(1, ("rm", "/all/1"))
        to(1, ("put", f, "/all/1.bin"))
        to(2, ("mkdir", "/all/2"))
        to(2, ("quit_app",))
        rig.q.put(("rm", "/shared/stays"))
        check("drain_seat(None) covers every seat",
              rig.control["drain_seat"](None) == 3)
        check("the shared queue is not a seat's own: untouched",
              list(rig.q.queue) == [("rm", "/shared/stays")], list(rig.q.queue))
        n_a = len(a.ops)
        a.thaw()
        b.thaw()
        check("a quit_app stays and is served (the marked goodbye)",
              b.done.wait(5) and b.ops[-1] == ("Q", "X"), b.ops)
        check("the driven seat goes on with the shared queue",
              wait_until(lambda: a.ops[n_a:] == [("X", "/shared/stays")], 5),
              a.ops[n_a:])
        check("neither mock Next met anything unexpected",
              a.err is None and b.err is None, (a.err, b.err))
    finally:
        rig.close()


# ---------------------------------------------------------------------------
# (d) cancel_xfer
# ---------------------------------------------------------------------------
def _two_mid_put(rig, tmp, tag):
    """Both seats mid-put, frozen at three data frames. Returns the two
    mock Nexts and the two file bodies."""
    a = rig.seat("alpha", pause_put_at=3)
    b = rig.seat("beta", pause_put_at=3)
    fa, body_a = make_file(tmp, tag + "a.bin", 5000)
    fb, body_b = make_file(tmp, tag + "b.bin", 5200)
    rig.q.put(("put", fa, "/c/a.bin"))                       # the driven seat
    rig.control["enqueue_to"](2, ("put", fb, "/c/b.bin"))    # the benched one
    both = a.held.wait(5) and b.held.wait(5)
    check("both Nexts are mid-put", both
          and len(a.part.get("/c/a.bin", b"")) == 3 * 512
          and len(b.part.get("/c/b.bin", b"")) == 3 * 512, (a.ops, b.ops))
    return a, b, body_a, body_b


def test_cancel_one_seat(tmp):
    print("\n== cancel_xfer(sid): one seat's transfer, nobody else's ==")
    rig = Rig()
    try:
        check("a press for seat 2 before anything began",
              rig.control["cancel_xfer"](2) is False)   # nobody seated yet
        a, b, body_a, body_b = _two_mid_put(rig, tmp, "one")
        check("a seat that is not seated: False",
              rig.control["cancel_xfer"](77) is False)
        check("cancel_xfer(1) is taken", rig.control["cancel_xfer"](1) is True)
        a.thaw()
        b.thaw()
        ok = (wait_until(lambda: len(rig.seat_events("put_done")) == 2, 10)
              and wait_until(lambda: "/c/b.bin" in b.files, 5))
        check("seat 1's put is ended: one failed put_done, sid 1", ok
              and (1, (False, "/c/a.bin")) in rig.seat_events("put_done")
              and a.cancelled == ["/c/a.bin"] and "/c/a.bin" not in a.files,
              (rig.seat_events("put_done"), a.cancelled, a.err))
        check("seat 2's put completes, whole, sid 2",
              (2, (True, "/c/b.bin")) in rig.seat_events("put_done")
              and b.files.get("/c/b.bin") == body_b and not b.cancelled,
              (rig.seat_events("put_done"), b.cancelled, b.err))
        check("the part-file is cleared on Next 1 only",
              wait_until(lambda: a.seen("X") == ["/c/a.bin"], 5)
              and not b.seen("X"), (a.ops, b.ops))
        # A press older than the transfer leaves it alone, per seat too.
        f2, body2 = make_file(tmp, "after.bin", 1300)
        rig.q.put(("put", f2, "/c/after.bin"))
        check("seat 1's next put is not touched by the old press",
              wait_until(lambda: a.files.get("/c/after.bin") == body2, 8)
              and wait_until(lambda: (1, (True, "/c/after.bin"))
                             in rig.seat_events("put_done"), 5),
              rig.seat_events("put_done"))
        check("neither mock Next met anything unexpected",
              a.err is None and b.err is None, (a.err, b.err))
    finally:
        rig.close()


def test_cancel_every_seat(tmp):
    print("\n== cancel_xfer(): every pane transfer in flight, as before ==")
    rig = Rig()
    try:
        a, b, _, _ = _two_mid_put(rig, tmp, "all")
        check("cancel_xfer() is taken", rig.control["cancel_xfer"]() is True)
        a.thaw()
        b.thaw()
        ok = wait_until(lambda: len(rig.seat_events("put_done")) == 2, 10)
        check("both puts end, each failed once, each under its own seat", ok
              and sorted(rig.seat_events("put_done"))
              == [(1, (False, "/c/a.bin")), (2, (False, "/c/b.bin"))]
              and a.cancelled == ["/c/a.bin"] and b.cancelled == ["/c/b.bin"],
              (rig.seat_events("put_done"), a.err, b.err))
        check("no file landed", not a.files and not b.files)
    finally:
        rig.close()


def test_source():
    print("\n== source tripwires ==")
    with open(os.path.join(ROOT, "zxnu_workers.py"), encoding="utf-8") as fh:
        wk = fh.read()
    sess = wk[wk.find("def _re_session("):wk.find("def run_remote_listen_server(")]
    serve = wk[wk.find("def run_remote_listen_server("):]
    check("the session reports through its own seat's view",
          "    sig = _re_seat_sig(sig, sid)\n" in sess)
    check("the accept loop as no particular seat",
          "    sig = _re_seat_sig(sig, None)\n" in serve)
    check("the session reads only its own seat's cancel entry",
          "(shared.get('abort_sid') or {}).get(sid, -1.0) >= xfer_t0" in sess)
    check("the control surface has the three entries",
          "control['bench_work'] = _bench_work" in serve
          and "control['drain_seat'] = _drain_seat" in serve
          and "control['cancel_xfer'] = _cancel_xfer" in serve)
    check("the roster's own signals are not enveloped",
          not ({"connected", "disconnected", "peers", "log", "dot_update",
                "put_verify_failed", "port_in_use"} & RE_SEAT_EVENT_NAMES))


def main():
    tmp = tempfile.mkdtemp(prefix="seatwork_")
    try:
        test_proxy()
        test_queue_helpers()
        test_work_routing_rule()
        test_source()
        test_fake_signals(tmp)
        test_envelope(tmp)
        test_bench_work(tmp)
        test_benched_seat_dies(tmp)
        test_bench_work_refusals(tmp)
        test_work_queue_order(tmp)
        test_sessions_off_eviction_drops_another_seats_work(tmp)
        test_drain_seat(tmp)
        test_cancel_one_seat(tmp)
        test_cancel_every_seat(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n%d s" % int(time.time() - T0))
    if FAILS:
        print("\nFAILED: %d check(s)" % len(FAILS))
        for n in FAILS:
            print("  - " + n)
        sys.exit(1)
    print("\nALL PASSED")


if __name__ == "__main__":
    main()
