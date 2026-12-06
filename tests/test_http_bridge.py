"""End-to-end test of the NextSync HTTP bridge (zxnu_http_bridge) over BOTH
hosts, against the mock Next of test_remote_listen:

  phase A: real HTTP -> bridge -> app worker (run_remote_listen_server) -> mock dot
  phase B: real HTTP -> bridge -> nextsync5.listen_session               -> mock dot

Run with: python test_http_bridge.py
"""
import json
import zlib
import os
import queue
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import QCoreApplication, Qt          # noqa: E402
from zxnu_workers import RemoteExplorerSignals, run_remote_listen_server  # noqa: E402
from zxnu_http_bridge import NextSyncHttpBridge, QueueBridgeHost          # noqa: E402
from test_remote_listen import mock_next                 # noqa: E402

WORKER_PORT = 2070      # off 2050/2051: the MCP servers' defaults (9.7.57)
HTTP_A = 18080
HTTP_B = 18081
HTTP_TOK1 = 18082
HTTP_TOK2 = 18083
HTTP_OSP = 18084
HTTP_NOCRC = 18087

ok = True


def check(name, cond, detail=""):
    global ok
    print(("PASS " if cond else "FAIL ") + name + ("  " + str(detail) if detail else ""))
    if not cond:
        ok = False


def http(port, path, body=None, method=None):
    """(status, bytes) for one request against 127.0.0.1:port."""
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=body,
        method=method or ("POST" if body is not None else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def wait_until(fn, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.05)
    return False


# =====================================================================
#  Phase A: bridge over the app's -listen worker
# =====================================================================
def phase_a():
    app = QCoreApplication.instance() or QCoreApplication(sys.argv)  # noqa: F841
    entries = [(True, 0, "GAMES"), (False, 1234, "boot.bas")]
    filebytes = b"Hello Next!\r\n" * 5
    fs = {"del": {"a.txt": b"AA", "sub": {"b.txt": b"BB"}}}
    cap = {}

    sig = RemoteExplorerSignals()
    state = {"connected": False, "current": "", "drives": None}
    sig.connected.connect(lambda: state.update(connected=True), Qt.DirectConnection)
    sig.disconnected.connect(
        lambda: state.update(connected=False, current="", drives=None),
        Qt.DirectConnection)
    sig.drives.connect(
        lambda cur, ls: state.update(current=cur or "",
                                     drives=list(ls) if ls else None),
        Qt.DirectConnection)

    cmd_q = queue.Queue()
    stop = threading.Event()
    running = {"on": True}

    # The same command-tuple dialect the app's adapter builds (zx-next-unite).
    def make_cmd(op, a1, a2, reply):
        if op == "ls":
            return ("ls", a1, reply)
        if op == "get":
            return ("get", a1, a2, reply)
        if op == "put":
            return ("put", a2, a1, reply)
        if op in ("mkdir", "rmdir", "rm", "rmtree"):
            return (op, a1, reply)
        if op == "ren":
            return ("rename", a1, a2, reply)
        if op == "rcpy":
            return ("rcpy", a1, a2, reply)
        if op == "rfsize":
            return ("fsize", a1, reply)
        if op == "free":
            return ("free", a1, reply)
        if op == "drives":
            return ("drives", reply)
        if op == "version":
            return ("version", reply)
        if op == "crc":
            return ("crc", a1, reply)
        if op == "forceexit":
            return ("quit", reply)
        return None

    def enqueue(cmd):
        if not running["on"]:
            return False
        cmd_q.put(cmd)
        return True

    def state_fn():
        return {"listening": running["on"], "connected": state["connected"],
                "current": state["current"], "drives": state["drives"]}

    bridge = NextSyncHttpBridge(
        QueueBridgeHost(enqueue, make_cmd, state_fn), port=HTTP_A)
    okd, err = bridge.start()
    check("A bridge started", okd, err)

    t = threading.Thread(target=run_remote_listen_server,
                         args=(sig, cmd_q, stop, WORKER_PORT), daemon=True)
    t.start()
    time.sleep(0.3)
    s = socket.create_connection(("127.0.0.1", WORKER_PORT), timeout=10)
    mt = threading.Thread(target=mock_next,
                          args=(s, entries, filebytes, cap, fs), daemon=True)
    mt.start()
    check("A connected", wait_until(lambda: state["connected"]))

    # status (json): triggers an on-demand drives query -> partitions
    st, body = http(HTTP_A, "/status?json=1")
    j = json.loads(body)
    check("A /status", st == 200 and j["connected"] and j["listening"]
          and j["partitions"] == 2 and j["drives"] == ["C", "M"], j)

    st, body = http(HTTP_A, "/ls?path=/")
    lines = body.decode().splitlines()
    check("A /ls", st == 200 and lines[0] == "OK 2 entries"
          and "D\t0\tGAMES" in lines and "F\t1234\tboot.bas" in lines, lines)

    st, body = http(HTTP_A, "/get?path=boot.bas")
    check("A /get file", st == 200 and body == filebytes, len(body))

    st, body = http(HTTP_A, "/get?path=/games/lev")
    check("A /get folder -> 400", st == 400 and b"folder" in body, body)

    # Ranged slices (ZXNextRemote 0.7.10's overrun-proof retry): &off=&len=
    # windows of one cached relay; EOF = a short slice; the cache drops
    # once the end is served and a mid-file cache miss recovers by
    # re-relaying.
    got = b""
    ok_slices = True
    while True:
        st, part = http(HTTP_A, f"/get?path=boot.bas&off={len(got)}&len=16")
        ok_slices = ok_slices and st == 200
        got += part
        if len(part) < 16:
            break
    check("A /get ranged reassembles", ok_slices and got == filebytes,
          (ok_slices, len(got)))
    st, part = http(HTTP_A, "/get?path=boot.bas&off=13&len=16")
    check("A /get ranged cache-miss recovers",
          st == 200 and part == filebytes[13:29], part)
    st, part = http(HTTP_A, "/get?path=boot.bas&off=999&len=16")
    check("A /get ranged past EOF -> empty", st == 200 and part == b"", part)
    st, part = http(HTTP_A, "/get?path=boot.bas&off=-1&len=16")
    check("A /get ranged bad off -> 400", st == 400, (st, part))

    st, body = http(HTTP_A, "/put?path=/ho/up2.bin", body=b"\x01\x02" * 100)
    check("A /put", st == 200 and b"OK put /ho/up2.bin (200 bytes)" in body, body)

    st, body = http(HTTP_A, "/put?path=/locked/up.bin", body=b"x")
    check("A /put fail -> 502", st == 502, (st, body))

    for verb in ("mkdir", "rmdir", "rm"):
        st, body = http(HTTP_A, f"/{verb}?path=/zz")
        check(f"A /{verb}", st == 200 and body.decode().startswith(f"OK {verb}"), body)

    st, body = http(HTTP_A, "/rmtree?path=/del")
    check("A /rmtree", st == 200 and "del" not in fs, (body, list(fs)))

    st, body = http(HTTP_A, "/ren?from=/ho/a.txt&to=/ho/b.txt")
    check("A /ren", st == 200 and b"OK ren" in body, body)

    st, body = http(HTTP_A, "/rcpy?src=/games/lev&dst=M:/bk/lev&json=1")
    j = json.loads(body)
    check("A /rcpy", st == 200 and j["ok"] and j["files"] == 1, j)

    st, body = http(HTTP_A, "/rcpy?src=/games/lev&dst=/games/lev/x")
    check("A /rcpy self-trap -> 400", st == 400, body)

    st, body = http(HTTP_A, "/rcpy?src=/locked/t&dst=/t2")
    check("A /rcpy fail -> 502", st == 502 and b"copied files stay" in body, body)

    st, body = http(HTTP_A, "/rfsize?path=/games/lev&json=1")
    j = json.loads(body)
    check("A /rfsize", st == 200 and j["files"] == 7 and j["dirs"] == 3
          and j["bytes"] == (1 << 32) + 512, j)

    st, body = http(HTTP_A, "/rfsize?path=/gone")
    check("A /rfsize fail -> 502", st == 502, body)

    # /crc: the CRC-32 computed ON the Next ('K'), 8 upper-case hex digits;
    # &bare=1 is just the digits; a file that does not open is 502; no path
    # is 400.
    _want_crc = "%08X" % (zlib.crc32(b"/games/a.tap") & 0xffffffff)
    st, body = http(HTTP_A, "/crc?path=/games/a.tap&json=1")
    j = json.loads(body)
    check("A /crc (computed on the Next)", st == 200 and j["crc32"] == _want_crc, j)
    st, body = http(HTTP_A, "/crc?path=/games/a.tap&bare=1")
    check("A /crc bare", st == 200 and body.strip() == _want_crc.encode(), body)
    st, body = http(HTTP_A, "/crc?path=/gone")
    check("A /crc fail -> 502", st == 502, body)
    st, body = http(HTTP_A, "/crc")
    check("A /crc without a path -> 400", st == 400, body)

    st, body = http(HTTP_A, "/free?drive=m:&json=1")
    j = json.loads(body)
    check("A /free", st == 200 and j["free_bytes"] == 2048 * 512, j)

    st, body = http(HTTP_A, "/free?drive=E")
    check("A /free fail -> 502", st == 502, body)

    st, body = http(HTTP_A, "/drives")
    check("A /drives", st == 200 and b"partitions: 2" in body, body)

    st, body = http(HTTP_A, "/help")
    check("A /help lists routes", st == 200 and b"/rcpy" in body
          and b"/status" in body and b"/forceexit" in body)

    st, body = http(HTTP_A, "/ls")   # defaults to "/"
    check("A /ls default path", st == 200, body)

    # End the session over HTTP: /forceexit sends 'Q', the mock leaves, the
    # worker fills the bridge reply and disconnects.
    st, body = http(HTTP_A, "/forceexit?json=1")
    j = json.loads(body)
    check("A /forceexit", st == 200 and j["ok"], j)
    check("A disconnected", wait_until(lambda: not state["connected"]))
    st, body = http(HTTP_A, "/status?json=1")
    j = json.loads(body)
    check("A /status after quit", st == 200 and not j["connected"]
          and j["partitions"] == 0, j)
    st, body = http(HTTP_A, "/ls?path=/")
    check("A /ls after quit -> 503", st == 503, body)

    stop.set()
    bridge.stop()
    t.join(timeout=5)


# =====================================================================
#  Phase B: bridge over nextsync5's listen_session
# =====================================================================
def phase_b():
    _argv, sys.argv = sys.argv, ["nextsync5.py"]   # its module-level arg loop
    import nextsync5
    sys.argv = _argv

    # No console reader in a test: stdin may be closed, and input() hitting
    # EOF would push a "quit" that kills the session instantly.
    nextsync5._ensure_listen_console = nextsync5._listen_queue

    bridge = nextsync5._start_http_bridge(HTTP_B)
    check("B bridge started (-http)", bridge is not None)

    st, body = http(HTTP_B, "/status?json=1")
    j = json.loads(body)
    check("B /status before session", st == 200 and not j["connected"], j)
    st, body = http(HTTP_B, "/mkdir?path=/x")
    check("B command without session -> 503", st == 503, body)
    st, body = http(HTTP_B, "/forceexit")
    check("B /forceexit without session -> 503", st == 503, body)

    entries = [(True, 0, "GAMES"), (False, 1234, "boot.bas")]
    filebytes = b"Hi from nextsync5\r\n" * 3
    srv, cli = socket.socketpair()
    stats = {'packets': 0}
    sess = threading.Thread(target=nextsync5.listen_session,
                            args=(srv, stats), daemon=True)
    sess.start()
    cap = {}
    mt = threading.Thread(
        target=mock_next, args=(cli, entries, filebytes, cap, {}),
        kwargs={"send_listen": False}, daemon=True)
    mt.start()
    check("B session active",
          wait_until(lambda: nextsync5._listen_state['active']))

    # POLLED, NOT SAMPLED ONCE. "session active" and "the drives have been
    # enumerated" are two different milestones, and the drives query is the
    # later one - so a single /status here races it. On a slow CI runner the
    # sample lands in the gap and returns connected=True with partitions=0,
    # which failed the RELEASE workflow on 2026-09-17 while the same commit
    # passed on the PR, on main and twice locally. The assertion below is
    # unchanged; it is just given the 5 s wait_until() the rest of this file
    # already uses, so a value that never arrives still fails honestly.
    jbox = {}

    def _status_ready(_box=jbox):
        st_, body_ = http(HTTP_B, "/status?json=1")
        if st_ != 200:
            return False
        _box.update(json.loads(body_))
        return bool(_box.get("connected")) and _box.get("partitions") == 2

    check("B /status connected + partitions", wait_until(_status_ready), jbox)
    j = jbox

    st, body = http(HTTP_B, "/ls?path=/&json=1")
    j = json.loads(body)
    check("B /ls", st == 200 and len(j["entries"]) == 2, j)

    # No roster on this host: /sessions synthesizes the one seat (sid 1),
    # session=1 is accepted, anything else can only be stale -> 410.
    st, body = http(HTTP_B, "/sessions?json=1")
    j = json.loads(body)
    check("B /sessions synthetic seat", st == 200 and j["count"] == 1
          and j["max"] == 1 and j["active"] == 1
          and j["sessions"][0]["sid"] == 1, j)
    st, body = http(HTTP_B, "/ls?path=/&session=1&json=1")
    j = json.loads(body)
    check("B /ls session=1", st == 200 and len(j["entries"]) == 2, j)
    st, body = http(HTTP_B, "/ls?path=/&session=2")
    check("B stale sid -> 410", st == 410, (st, body))

    st, body = http(HTTP_B, "/get?path=boot.bas")
    check("B /get", st == 200 and body == filebytes, len(body))

    st, body = http(HTTP_B, "/put?path=/ho/up3.bin", body=b"np5" * 50)
    check("B /put", st == 200 and b"150 bytes" in body, body)

    st, body = http(HTTP_B, "/mkdir?path=/newdir")
    check("B /mkdir", st == 200, body)

    st, body = http(HTTP_B, "/ren?from=/a&to=/b")
    check("B /ren", st == 200, body)

    st, body = http(HTTP_B, "/version-type?json=1")
    j = json.loads(body)
    check("B /version-type", st == 200 and j["version-type"] == "sync", j)
    st, body = http(HTTP_B, "/version-number")
    check("B /version-number (text)", st == 200
          and b"version-number: 9.9.9" in body, body)

    st, body = http(HTTP_B, "/free?drive=m:&json=1")
    j = json.loads(body)
    check("B /free", st == 200 and j["free_bytes"] == 2048 * 512, j)

    st, body = http(HTTP_B, "/rfsize?path=/games/lev&json=1")
    j = json.loads(body)
    check("B /rfsize", st == 200 and j["bytes"] == (1 << 32) + 512, j)

    st, body = http(HTTP_B, "/crc?path=/games/a.tap&json=1")
    j = json.loads(body)
    check("B /crc (console server)", st == 200
          and j["crc32"] == "%08X" % (zlib.crc32(b"/games/a.tap") & 0xffffffff), j)

    st, body = http(HTTP_B, "/rmtree?path=/del")
    check("B /rmtree unsupported -> 501", st == 501, body)

    # End the session through the CLI client (-forceexit): same /forceexit
    # route, driven by nextsync5's own stdlib HTTP caller.
    rc = nextsync5._cli_forceexit(f"127.0.0.1:{HTTP_B}")
    check("B -forceexit CLI", rc == 0, rc)
    check("B session ended",
          wait_until(lambda: not nextsync5._listen_state['active']))
    rc = nextsync5._cli_forceexit("127.0.0.1:1")   # nothing listens there
    check("B -forceexit unreachable -> 1", rc == 1, rc)
    st, body = http(HTTP_B, "/status?json=1")
    j = json.loads(body)
    check("B /status after quit", st == 200 and not j["connected"], j)
    st, body = http(HTTP_B, "/sessions?json=1")
    j = json.loads(body)
    check("B /sessions after quit empty", st == 200 and j["count"] == 0
          and j["active"] is None, j)

    bridge.stop()
    srv.close()
    cli.close()


def http_h(port, path, headers=None):
    """(status, bytes) for one GET against 127.0.0.1:port with optional headers."""
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


# =====================================================================
#  Phase SESSIONS: /sessions + session-targeted ops over the app worker
# =====================================================================
WORKER_S = 2071
HTTP_S = 18086


def phase_sessions():
    """Multi-session bridge: GET /sessions lists the seated Nexts with the
    combo's exact labels, ?session=N (or the header; the param wins)
    targets one seat WITHOUT moving the baton, a malformed selector is
    400, a departed sid is 410, and the sid counter survives the routine
    worker restart — so a stale id can only ever mean "gone", never
    "another machine"."""
    print("=== phase SESSIONS: /sessions + session-targeted ops ===")
    from zxnu_http_bridge import BRIDGE_SESSION_HEADER

    app = QCoreApplication.instance() or QCoreApplication(sys.argv)  # noqa: F841
    sig = RemoteExplorerSignals()
    state = {"connected": False}
    roster_seen = {"last": (None, [])}
    sig.connected.connect(lambda: state.update(connected=True),
                          Qt.DirectConnection)
    sig.disconnected.connect(lambda: state.update(connected=False),
                             Qt.DirectConnection)
    sig.peers.connect(lambda p: roster_seen.update(last=p),
                      Qt.DirectConnection)

    cmd_q = queue.Queue()
    stop = threading.Event()
    control = {"seq": 0}                     # ONE dict across both workers
    names = {"127.0.0.1": "Next"}            # the pane's address-keyed names

    def make_cmd(op, a1, a2, reply):
        if op == "ls":
            return ("ls", a1, reply)
        if op == "drives":
            return ("drives", reply)
        if op == "version":
            return ("version", reply)
        if op == "crc":
            return ("crc", a1, reply)
        if op == "forceexit":
            return ("quit", reply)
        return None

    def enqueue(cmd):
        cmd_q.put(cmd)
        return True

    def state_fn():
        return {"listening": True, "connected": state["connected"],
                "current": "", "drives": None}

    # Mirrors zxnu_nextsync_pane's wiring over the worker's control surface.
    def sessions_fn():
        r = control.get("roster")
        active, plist = r() if r is not None else (None, [])
        return (active, [(s, a, names.get(a, "")) for s, a in plist],
                control.get("max_peers", 4))

    def enqueue_to(sid, cmd):
        fn = control.get("enqueue_to")
        return bool(fn is not None and fn(sid, cmd))

    bridge = NextSyncHttpBridge(
        QueueBridgeHost(enqueue, make_cmd, state_fn,
                        sessions=sessions_fn, enqueue_to=enqueue_to),
        port=HTTP_S)
    okd, err = bridge.start()
    check("S bridge started", okd, err)

    t = threading.Thread(target=run_remote_listen_server,
                         args=(sig, cmd_q, stop, WORKER_S),
                         kwargs={"control": control}, daemon=True)
    t.start()
    time.sleep(0.3)

    def seat(entries, filebytes=b"x"):
        s = socket.create_connection(("127.0.0.1", WORKER_S), timeout=10)
        threading.Thread(target=mock_next,
                         args=(s, entries, filebytes, {}, {}),
                         daemon=True).start()
        return s

    def roster_size():
        return len(roster_seen["last"][1])

    s1 = seat([(False, 111, "one.txt")])
    check("S first Next seated", wait_until(lambda: roster_size() == 1))
    s2 = seat([(False, 222, "two.txt")])
    check("S second Next seated", wait_until(lambda: roster_size() == 2))

    st, body = http(HTTP_S, "/sessions?json=1")
    j = json.loads(body)
    check("S /sessions json", st == 200 and j["ok"] and j["count"] == 2
          and j["active"] == 1 and j["max"] == 4
          and [x["sid"] for x in j["sessions"]] == [1, 2], j)
    check("S /sessions labels", j["sessions"][0]["label"]
          == "127.0.0.1 #1 - Next"
          and j["sessions"][0]["active"] is True
          and j["sessions"][1]["active"] is False, j["sessions"])

    st, body = http(HTTP_S, "/sessions")
    lines = body.decode().splitlines()
    check("S /sessions text", st == 200
          and lines[0] == "OK active: 1 count: 2 max: 4"
          and lines[1] == "1\t127.0.0.1 #1 - Next"
          and lines[2] == "2\t127.0.0.1 #2 - Next", lines)

    # Targeting: the benched session answers, the baton never moves.
    st, body = http(HTTP_S, "/ls?path=/&session=2")
    check("S /ls session=2 -> the benched Next", st == 200
          and b"two.txt" in body and b"one.txt" not in body, body)
    st, body = http(HTTP_S, "/ls?path=/")
    check("S /ls unselected -> still the active Next", st == 200
          and b"one.txt" in body, body)
    check("S baton untouched", roster_seen["last"][0] == 1,
          roster_seen["last"])

    st, body = http_h(HTTP_S, "/ls?path=/",
                      {BRIDGE_SESSION_HEADER: "2"})
    check("S header selector", st == 200 and b"two.txt" in body, body)
    st, body = http_h(HTTP_S, "/ls?path=/&session=1",
                      {BRIDGE_SESSION_HEADER: "2"})
    check("S param beats header", st == 200 and b"one.txt" in body, body)

    st, body = http(HTTP_S, "/ls?path=/&session=abc")
    check("S malformed selector -> 400", st == 400
          and b"bad session selector" in body, (st, body))
    st, body = http(HTTP_S, "/ls?path=/&session=99")
    check("S unknown sid -> 410", st == 410 and b"gone" in body, (st, body))

    st, body = http(HTTP_S, "/status?json=1")
    j = json.loads(body)
    check("S /status json roster fields", st == 200
          and j["sessions"] == 2 and j["active"] == 1, j)
    st, body = http(HTTP_S, "/status")
    text = body.decode()
    check("S /status text additive", "connected: yes" in text
          and "sessions: 2" in text and "active: 1" in text, text)

    # Departure: the reaper prunes the seat, its sid answers 410 forever.
    s2.close()
    check("S departed Next reaped", wait_until(lambda: roster_size() == 1))
    st, body = http(HTTP_S, "/ls?path=/&session=2")
    check("S departed sid -> 410", st == 410, (st, body))

    # Restart: the last Next leaves, the worker returns (the pane would
    # auto-relisten); a new worker over the SAME control dict must keep
    # counting — the next seat is #3, and the old sids stay 410.
    s1.close()
    check("S last-leave ends the worker",
          wait_until(lambda: not state["connected"]))
    t.join(timeout=5)
    check("S worker returned", not t.is_alive())
    t2 = threading.Thread(target=run_remote_listen_server,
                          args=(sig, cmd_q, stop, WORKER_S),
                          kwargs={"control": control}, daemon=True)
    t2.start()
    time.sleep(0.3)
    s3 = seat([(False, 333, "three.txt")])
    check("S reseated", wait_until(lambda: roster_size() == 1
                                   and state["connected"]))
    st, body = http(HTTP_S, "/sessions?json=1")
    j = json.loads(body)
    check("S sid continuity across restart", st == 200 and j["count"] == 1
          and j["sessions"][0]["sid"] == 3 and j["active"] == 3, j)
    st, body = http(HTTP_S, "/ls?path=/&session=3")
    check("S /ls new sid", st == 200 and b"three.txt" in body, body)
    st, body = http(HTTP_S, "/ls?path=/&session=1")
    check("S pre-restart sid stays 410", st == 410, (st, body))

    stop.set()
    s3.close()
    bridge.stop()
    t2.join(timeout=5)


def phase_token():
    """Bearer-token guard: with auth_token set, only requests carrying the
    correct ZXNEXTUNITE-BRIDGE-TOKEN header are answered; everything else gets
    HTTP 401. The guard runs in before_request ahead of any adapter call, so a
    trivial fake adapter is enough."""
    print("=== phase TOKEN: bearer-token 401 guard ===")
    from zxnu_http_bridge import BRIDGE_TOKEN_HEADER

    class _FakeAdapter:
        def state(self):
            return {"listening": True, "connected": False,
                    "current": "", "drives": []}

        def run(self, op, a1="", a2="", body=None, timeout=None):
            return {"ok": False, "http": 503, "error": "no next"}

    TOKEN = "Tk" + "A1b2C3d4E5" * 6        # 62 chars, alphanumeric
    bridge = NextSyncHttpBridge(_FakeAdapter(), port=HTTP_TOK1, auth_token=TOKEN)
    okd, err = bridge.start()
    check("TOKEN bridge started", okd, err)
    try:
        st, body = http_h(HTTP_TOK1, "/help")
        check("no header -> 401", st == 401, (st, body[:40]))
        st, body = http_h(HTTP_TOK1, "/help", {BRIDGE_TOKEN_HEADER: "wrong"})
        check("wrong token -> 401", st == 401, (st, body[:40]))
        st, body = http_h(HTTP_TOK1, "/help", {BRIDGE_TOKEN_HEADER: TOKEN})
        check("correct token -> 200 help",
              st == 200 and b"NextSync HTTP bridge" in body, (st, body[:40]))
        st, body = http_h(HTTP_TOK1, "/status?json=1", {BRIDGE_TOKEN_HEADER: TOKEN})
        check("correct token -> 200 status",
              st == 200 and b'"ok": true' in body, (st, body[:60]))
        st, body = http_h(HTTP_TOK1, "/status")
        check("protected /status no header -> 401", st == 401, (st, body[:40]))
    finally:
        bridge.stop()

    # With NO auth_token the bridge stays open (the historical behaviour).
    bridge2 = NextSyncHttpBridge(_FakeAdapter(), port=HTTP_TOK2)
    okd, err = bridge2.start()
    check("open bridge started", okd, err)
    try:
        st, body = http_h(HTTP_TOK2, "/help")
        check("no token configured -> open 200", st == 200, (st, body[:40]))
    finally:
        bridge2.stop()


HTTP_ASK = 18088


def phase_asktoken():
    """GET /asktoken (9.7.83): a machine asks the person at the PC for the
    bearer token. The one route answered without the token; 202 while the
    question is up, then 200 + the token or 403; one question at a time, a
    No keeps that address quiet, a Yes is kept for a lost answer; nobody to
    ask = 501. Also set_auth_token on a running bridge, and the console
    line that names an address whose token is wrong (once a minute)."""
    print("=== phase ASKTOKEN: the token asked of the person at the PC ===")
    from zxnu_http_bridge import (BRIDGE_TOKEN_HEADER, TOKEN_ASK_PATH,
                                  TokenAsk)

    class _FakeAdapter:
        def state(self):
            return {"listening": True, "connected": False,
                    "current": "", "drives": []}

        def run(self, op, a1="", a2="", body=None, timeout=None):
            return {"ok": False, "http": 503, "error": "no next"}

    TOKEN = "Zq" + "9x8Y7w6V5u" * 6        # 62 chars, alphanumeric
    now = [1000.0]
    asked = []                             # (addr, reply) per question shown

    ask = TokenAsk(lambda addr, reply: asked.append((addr, reply)),
                   clock=lambda: now[0])
    lines = []
    bridge = NextSyncHttpBridge(_FakeAdapter(), port=HTTP_ASK,
                                auth_token=TOKEN, token_ask=ask,
                                log=lines.append)
    okd, err = bridge.start()
    check("ASKTOKEN bridge started", okd, err)
    try:
        st, body = http_h(HTTP_ASK, TOKEN_ASK_PATH)
        check("first ask, no token header -> 202 and the question is shown",
              st == 202 and len(asked) == 1 and asked[0][0] == "127.0.0.1",
              (st, body[:40], [a for a, _r in asked]))
        st, body = http_h(HTTP_ASK, TOKEN_ASK_PATH)
        check("asked again -> 202, no second question",
              st == 202 and len(asked) == 1, (st, len(asked)))
        st, body = http_h(HTTP_ASK, "/help")
        check("every other route still wants the token -> 401", st == 401, st)
        check("another address meanwhile -> 409 busy",
              ask.ask("10.0.0.9")[0] == 409, ask.ask("10.0.0.9"))
        check("a 202 is not a console line a poll",
              not any(TOKEN_ASK_PATH in s for s in lines), lines[-3:])

        asked[0][1](TOKEN)                 # the person says Yes
        st, body = http_h(HTTP_ASK, TOKEN_ASK_PATH)
        check("Yes -> 200 and the token as the body's one line",
              st == 200 and body == (TOKEN + "\n").encode(), (st, body[:70]))
        check("the token is never on the console",
              not any(TOKEN in s for s in lines))
        st, body = http_h(HTTP_ASK, TOKEN_ASK_PATH)
        check("a lost answer is asked again -> 200, no new question",
              st == 200 and len(asked) == 1, (st, len(asked)))
        check("the other address is not given it",
              ask.ask("10.0.0.9")[0] == 202 and len(asked) == 2
              and asked[1][0] == "10.0.0.9", len(asked))
        asked[1][1](None)                  # No to that one
        check("No -> 403", ask.ask("10.0.0.9")[0] == 403)

        now[0] += TokenAsk.GRANT_FOR + 1
        st, body = http_h(HTTP_ASK, TOKEN_ASK_PATH)
        check("after the grant has run out -> a new question (202)",
              st == 202 and len(asked) == 3, (st, len(asked)))
        asked[2][1](None)                  # the person says No
        st, body = http_h(HTTP_ASK, TOKEN_ASK_PATH)
        check("No -> 403", st == 403, (st, body[:40]))
        st, body = http_h(HTTP_ASK, TOKEN_ASK_PATH)
        check("a No keeps the address quiet -> 403, no question",
              st == 403 and len(asked) == 3, (st, len(asked)))

        now[0] += TokenAsk.QUIET_FOR + 1
        st, body = http_h(HTTP_ASK, TOKEN_ASK_PATH)
        check("after the quiet minute -> a new question (202)",
              st == 202 and len(asked) == 4, (st, len(asked)))
        now[0] += TokenAsk.ANSWER_WITHIN + 1
        st, body = http_h(HTTP_ASK, TOKEN_ASK_PATH)
        check("no answer in time -> 403", st == 403, (st, body[:40]))
        asked[3][1](TOKEN)                 # a Yes that comes too late
        st, body = http_h(HTTP_ASK, TOKEN_ASK_PATH)
        check("a late Yes is ignored -> still 403", st == 403, (st, body[:40]))

        # The console names an address whose token is wrong, once a minute.
        del lines[:]
        for _ in range(3):
            http_h(HTTP_ASK, "/help", {BRIDGE_TOKEN_HEADER: "wrong"})
        said = [s for s in lines if "wrong bearer token" in s]
        check("a wrong token is said on the console once, with the address",
              len(said) == 1 and "127.0.0.1" in said[0], said)

        # set_auth_token: the running bridge, held to it at the next request.
        bridge.set_auth_token(None)
        st, body = http_h(HTTP_ASK, "/help")
        check("set_auth_token(None) -> open at once", st == 200, st)
        bridge.set_auth_token("Other" + TOKEN)
        st, body = http_h(HTTP_ASK, "/help", {BRIDGE_TOKEN_HEADER: TOKEN})
        check("set_auth_token(new) -> the old token is refused", st == 401, st)
        st, body = http_h(HTTP_ASK, "/help",
                          {BRIDGE_TOKEN_HEADER: "Other" + TOKEN})
        check("set_auth_token(new) -> the new one is taken", st == 200, st)
    finally:
        bridge.stop()

    # A question that cannot be shown is a No, not a hang.
    def _broken(addr, reply):
        raise RuntimeError("no screen")
    check("a question that raises -> 403",
          TokenAsk(_broken).ask("10.0.0.7")[0] == 403)

    # Nobody to ask (no token_ask): 501, and still no 401 on that route.
    bridge3 = NextSyncHttpBridge(_FakeAdapter(), port=HTTP_ASK,
                                 auth_token=TOKEN)
    okd, err = bridge3.start()
    check("ASKTOKEN bridge with nobody to ask started", okd, err)
    try:
        st, body = http_h(HTTP_ASK, TOKEN_ASK_PATH)
        check("nobody to ask -> 501", st == 501, (st, body[:40]))
    finally:
        bridge3.stop()


def phase_osprot():
    """OS protection: an operation refused by the far side's OS protection
    reaches the adapter as {'ok': False, 'http': 401, 'error': 'os-protected: …'}
    (the worker maps ZXNextRemote's 'F'+OSP marker to that). The bridge must
    relay it as HTTP 401 with the 'os-protected' body — distinct from the
    bearer-token 401 — so the ZXNextRemote HTTP client can name it. Since 9.7.4
    that covers the READ verbs too (ls/get into a Read+write-protected root):
    those used to reach the bridge as a plain failure and relay as the "missing
    folder?" 502, which read as an unexplained error on a protected browse. The
    dotN is never involved; a plain Next simply never produces this."""
    print("=== phase OSPROT: refusal -> 401 os-protected (writes + reads) ===")
    from zxnu_workers import RE_OSP_ERROR

    class _OspAdapter:
        def state(self):
            return {"listening": True, "connected": True,
                    "current": "C", "drives": ["C"]}

        def run(self, op, a1="", a2="", body=None, timeout=None):
            # A path under the protected root is 401 whether the verb reads or
            # writes (Read+write protection); free/drives touch no path and are
            # unaffected, proving the guard is the path, not a blanket block.
            if op in ("mkdir", "rmdir", "rm", "ren", "rcpy", "put",
                      "ls", "get"):
                return {"ok": False, "http": 401, "error": RE_OSP_ERROR}
            return {"ok": True}

    bridge = NextSyncHttpBridge(_OspAdapter(), port=HTTP_OSP)
    okd, err = bridge.start()
    check("OSPROT bridge started", okd, err)
    try:
        for path, verb in (("/mkdir?path=/sys/x", "mkdir"),
                           ("/rm?path=/sys/x", "rm"),
                           ("/rmdir?path=/sys/x", "rmdir"),
                           ("/ls?path=/sys", "ls"),
                           ("/get?path=/sys/x", "get")):
            st, body = http(HTTP_OSP, path)
            check(f"{verb} in a protected root -> 401", st == 401, (st, body[:40]))
            check(f"{verb} 401 body says os-protected",
                  b"os-protected" in body, body[:60])
        # A verb that touches no path still succeeds -> the guard is the
        # protected path, not a blanket block.
        st, body = http(HTTP_OSP, "/free?drive=C&json=1")
        check("a pathless verb is unaffected", st == 200, (st, body[:40]))
    finally:
        bridge.stop()


def phase_crc_no_op():
    """/crc says WHICH failure it is (9.7.17). One 502 used to cover both
    "this listener's build has no 'K' op" - a permanent property of the peer -
    and "that one file would not open". ZX Next Remote latched the first
    meaning on the first 502, so a single unreadable file early in a folder
    paste turned CRC verification off for every file after it while the paste
    kept reporting green.

    Now a PROVEN-old listener is refused with 501 + a "no-crc-op" body, decided
    from its own version ident and WITHOUT sending 'K' at all, and 502 keeps
    every other failure. The asymmetry is the point and is asserted here: only
    proof refuses. An unknown flavor, an unparseable build and a version query
    that failed are UNKNOWN, not old, and must all stay on 502 - a wrong 501
    would tell a client to stop verifying against a peer that can."""
    print("=== phase CRCNOOP: /crc 501 vs 502 (9.7.17) ===")
    from zxnu_http_bridge import peer_lacks_crc

    # The predicate first, in isolation: it is the whole safety argument.
    check("proof refuses: an old dot",
          peer_lacks_crc({"ok": True, "type": "sync", "number": "5.9.1"}))
    check("proof refuses: an old ZX Next Remote",
          peer_lacks_crc({"ok": True, "type": "n2n", "number": "1.0.7"}))
    check("a peer AT the floor is not old",
          not peer_lacks_crc({"ok": True, "type": "sync", "number": "5.9.2"}))
    check("proof refuses: a QLNextRemote below its floor",
          peer_lacks_crc({"ok": True, "type": "qlnextremote",
                          "number": "0.0.1"}))
    check("a QLNextRemote AT its floor is not old",
          not peer_lacks_crc({"ok": True, "type": "qlnextremote",
                              "number": "0.1.0"}))
    check("a newer peer is not old",
          not peer_lacks_crc({"ok": True, "type": "httpbridge",
                              "number": "1.1.9"}))
    for label, res in (
            ("a failed version query", {"ok": False, "error": "no answer"}),
            ("no answer at all", None),
            ("an unknown flavor", {"ok": True, "type": "beige",
                                   "number": "0.1"}),
            ("an unparseable build", {"ok": True, "type": "sync",
                                      "number": "banana"}),
            ("an empty build", {"ok": True, "type": "sync", "number": ""})):
        check(f"UNKNOWN is not old: {label}", not peer_lacks_crc(res))

    # Then end to end, and prove no 'K' is sent to a peer that cannot answer.
    class _IdentAdapter:
        def __init__(self, vtype, vnum, crc_ok=True):
            self.vtype, self.vnum, self.crc_ok = vtype, vnum, crc_ok
            self.asked = []

        def state(self):
            return {"listening": True, "connected": True,
                    "current": "C", "drives": ["C"]}

        def run(self, op, a1="", a2="", body=None, timeout=None):
            self.asked.append(op)
            if op == "version":
                return {"ok": True, "type": self.vtype, "number": self.vnum}
            if op == "rfsize":
                return {"ok": True, "bytes": 1024}
            if op == "crc":
                if self.crc_ok:
                    return {"ok": True, "path": a1, "crc32": "DEADBEEF"}
                return {"ok": False, "error": "crc failed: "
                                              "the file did not open"}
            return {"ok": True}

    # (a) a proven-old listener: 501, the marker, and 'K' never sent.
    old = _IdentAdapter("sync", "5.9.1")
    bridge = NextSyncHttpBridge(old, port=HTTP_NOCRC)
    okd, err = bridge.start()
    check("CRCNOOP bridge started", okd, err)
    try:
        st, body = http(HTTP_NOCRC, "/crc?path=/games/a.tap&bare=1")
        check("a proven-old listener -> 501", st == 501, (st, body[:60]))
        check("501 body carries the no-crc-op marker",
              b"no-crc-op" in body, body[:80])
        check("no 'K' was sent to a peer that cannot answer it",
              "crc" not in old.asked, old.asked)
        check("and no rfsize sizing was paid either",
              "rfsize" not in old.asked, old.asked)
    finally:
        bridge.stop()

    # (b) a capable listener is untouched - the gate must not cost a digest.
    new = _IdentAdapter("sync", "5.9.2")
    bridge = NextSyncHttpBridge(new, port=HTTP_NOCRC + 1)
    okd, err = bridge.start()
    check("CRCNOOP capable bridge started", okd, err)
    try:
        st, body = http(HTTP_NOCRC + 1, "/crc?path=/games/a.tap&bare=1")
        check("a capable listener still answers 200", st == 200,
              (st, body[:60]))
        check("with its digest", b"DEADBEEF" in body, body[:40])
    finally:
        bridge.stop()

    # (c) a capable listener whose FILE fails keeps 502 - the case that must
    # never be read as a property of the peer.
    badfile = _IdentAdapter("sync", "5.9.2", crc_ok=False)
    bridge = NextSyncHttpBridge(badfile, port=HTTP_NOCRC + 2)
    okd, err = bridge.start()
    check("CRCNOOP per-file bridge started", okd, err)
    try:
        st, body = http(HTTP_NOCRC + 2, "/crc?path=/gone&bare=1")
        check("one unreadable file is still 502, not 501", st == 502,
              (st, body[:60]))
        check("and it does NOT claim the peer lacks the op",
              b"no-crc-op" not in body, body[:80])
    finally:
        bridge.stop()

    # (d) an unidentifiable listener stays on 502: unknown is not old.
    unknown = _IdentAdapter("beige", "0.1", crc_ok=False)
    bridge = NextSyncHttpBridge(unknown, port=HTTP_NOCRC + 3)
    okd, err = bridge.start()
    check("CRCNOOP unknown-flavor bridge started", okd, err)
    try:
        st, body = http(HTTP_NOCRC + 3, "/crc?path=/x&bare=1")
        check("an unknown flavor is never refused as old", st == 502,
              (st, body[:60]))
    finally:
        bridge.stop()


def main():
    phase_a()
    print()
    phase_b()
    print()
    phase_sessions()
    print()
    phase_token()
    print()
    phase_asktoken()
    print()
    phase_osprot()
    print()
    phase_crc_no_op()
    print()
    phase_body_clock()
    print()
    phase_trace()
    print("\nRESULT:", "ALL PASS" if ok else "FAILURES")
    sys.exit(0 if ok else 1)


def _free_port():
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]
    finally:
        probe.close()


def _raw_request(port, head, body=b""):
    """A raw HTTP/1.1 request on a fresh socket (Connection: close) with a
    small receive buffer, so a client that stops reading really does hold
    the server's write; the caller reads the answer at its own pace."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8192)
    s.settimeout(10)
    s.connect(("127.0.0.1", port))
    s.sendall(head.encode("latin-1") + body)
    return s


def _read_all(s, timeout=20.0):
    s.settimeout(timeout)
    out = bytearray()
    while True:
        chunk = s.recv(65536)
        if not chunk:
            return bytes(out)
        out += chunk


def phase_body_clock():
    """9.7.47: NextSyncHttpBridge.body_moving_at() - the app worker's
    bridge_xfer_at hook. "Now" while a /put body is being READ or a /get
    body is being WRITTEN to a client that is not on this PC, else the
    monotonic end of the last such body (None if none ever moved). A relay
    waiting on a Next is never a body in motion, and a loopback client
    never moves one (no Wi-Fi crossed)."""
    import zxnu_http_bridge as zhb
    big = bytes(range(256)) * (32 * 1024)          # 8 MiB: outlasts the buffers
    seen = {}

    class _BodyAdapter:
        def state(self):
            return {"listening": True, "connected": True,
                    "current": "C", "drives": ["C"]}

        def run(self, op, a1="", a2="", body=None, timeout=None, **_kw):
            if op == "get":
                # The relay leg: sampled while the "Next" is being asked.
                seen.setdefault("get_relay", []).append(bridge.body_moving_at())
                time.sleep(0.3)
                seen["get_relay"].append(bridge.body_moving_at())
                return {"ok": True, "data": big, "count": 1}
            if op == "put":
                seen.setdefault("put_relay", []).append(bridge.body_moving_at())
                time.sleep(0.6)
                seen["put_relay"].append(bridge.body_moving_at())
                seen["put_len"] = len(body or b"")
                return {"ok": True}
            return {"ok": False, "http": 501, "error": "n/a"}

    def moving(at, slack=0.4):
        return at is not None and time.monotonic() - at < slack

    port = _free_port()
    bridge = NextSyncHttpBridge(_BodyAdapter(), port=port)
    okd, err = bridge.start()
    check("BODY bridge started", okd, err)
    real = zhb._client_on_this_pc
    try:
        check("body clock: None before any body moved",
              bridge.body_moving_at() is None)
        # Loopback: a script on this PC crosses no Wi-Fi.
        st, body = http(port, "/get?path=/a.bin")
        check("body clock: a loopback /get is served", st == 200
              and len(body) == len(big), (st, len(body)))
        st, _ = http(port, "/put?path=/b.bin", body=b"x" * 5000)
        check("body clock: a loopback /put is served", st == 200, st)
        check("body clock: ...and neither moved a body over the air",
              bridge.body_moving_at() is None, bridge.body_moving_at())

        # From here on the client counts as on the air (another machine).
        zhb._client_on_this_pc = lambda addr: False
        check("body clock: the on-the-air rate is a 115200 client's (~10 KB/s)",
              0 < NextSyncHttpBridge.AIR_BYTES_PER_S <= 11520,
              NextSyncHttpBridge.AIR_BYTES_PER_S)
        # 8 MiB "on the air" for 2 s here (the real rate would be 14 min).
        bridge.AIR_BYTES_PER_S = len(big) / 2.0
        seen.clear()
        s = _raw_request(port, "GET /get?path=/a.bin HTTP/1.1\r\nHost: x\r\n"
                               "Connection: close\r\n\r\n")
        try:
            s.settimeout(10)
            first = s.recv(1024)            # the headers and a little body
            t_body = time.monotonic()
            check("body clock: the relay leg was NOT a body in motion",
                  len(seen.get("get_relay", [])) == 2
                  and all(not moving(a) for a in seen["get_relay"]),
                  seen.get("get_relay"))
            time.sleep(0.8)                 # the client stalls; the OS may
            at = bridge.body_moving_at()    # well have taken it all already
            check("body clock: a /get body being written is moving NOW",
                  moving(at), at)
            rest = _read_all(s)
        finally:
            s.close()
        check("body clock: the whole file arrived",
              len(first) + len(rest) > len(big), len(first) + len(rest))
        check("body clock: once written, the END time (no longer moving)",
              wait_until(lambda: not moving(bridge.body_moving_at(), 0.3),
                         timeout=5.0)
              and bridge.body_moving_at() is not None,
              bridge.body_moving_at())
        end_get = bridge.body_moving_at()
        check("body clock: a /get counts as moving for at least its length at "
              "AIR_BYTES_PER_S (the app cannot see the OS send it)",
              end_get is not None and end_get >= t_body + 2.0 - 0.3,
              (end_get, t_body))

        # A ranged slice is a body too.
        st, chunk = http(port, "/get?path=/a.bin&off=0&len=1280")
        check("body clock: a ranged slice is served", st == 200
              and len(chunk) == 1280, (st, len(chunk)))
        check("body clock: ...and stamps a later end",
              bridge.body_moving_at() is not None
              and bridge.body_moving_at() > end_get)

        # A /put body trickling in: moving while it is READ; the relay
        # after it (the adapter's run) is not.
        payload = b"P" * 200000
        s = _raw_request(port, "POST /put?path=/c.bin HTTP/1.1\r\nHost: x\r\n"
                               "Content-Type: application/octet-stream\r\n"
                               f"Content-Length: {len(payload)}\r\n"
                               "Connection: close\r\n\r\n",
                         payload[:1000])
        try:
            time.sleep(0.6)
            at = bridge.body_moving_at()
            check("body clock: a /put body being read is moving NOW",
                  moving(at), at)
            s.sendall(payload[1000:])
            reply = _read_all(s)
        finally:
            s.close()
        check("body clock: the put was relayed whole",
              b" 200 " in reply.split(b"\r\n", 1)[0]
              and seen.get("put_len") == len(payload),
              (reply[:40], seen.get("put_len")))
        pr = seen.get("put_relay", [])
        check("body clock: during the relay to the Next it is the body's END, "
              "frozen - not now", len(pr) == 2 and pr[0] is not None
              and pr[0] == pr[1] and not moving(pr[1], 0.5), pr)

        # An early answer (no ?path=) never leaves a token behind.
        st, _ = http(port, "/put", body=b"zz")
        check("body clock: a refused /put answers 400", st == 400, st)
        time.sleep(0.5)
        check("body clock: ...and leaves nothing moving",
              not moving(bridge.body_moving_at(), 0.3), bridge.body_moving_at())
    finally:
        zhb._client_on_this_pc = real
        bridge.stop()
    check("body clock: loopback addresses are this PC, others are not",
          real("127.0.0.1") and real("::1") and real("::ffff:127.0.0.1")
          and not real("192.168.1.20") and not real(None))


def phase_trace():
    """-v request tracing + the in-flight gauge.

    These are the "who is stuck?" diagnostics: with tracing on, every
    request and its answer is logged with the live in-flight count, the
    body size and the elapsed time; the gauge itself is tracked whether
    or not tracing is on, so /status can always report it."""
    lines = []

    class _SlowAdapter:
        def state(self):
            return {"listening": True, "connected": False,
                    "current": "", "drives": []}

        def run(self, op, a1="", a2="", body=None, timeout=None):
            return {"ok": False, "http": 503, "error": "no next"}

    port = 18084
    bridge = NextSyncHttpBridge(_SlowAdapter(), port=port, verbose=True,
                                log=lines.append)
    okd, err = bridge.start()
    check("TRACE bridge started", okd, err)
    try:
        check("trace: idle gauge reads zero", bridge.inflight == 0,
              bridge.inflight)
        st, _ = http(port, "/help")
        check("trace: request served", st == 200, st)

        req = [ln for ln in lines if ln.startswith("HTTP -> ")]
        resp = [ln for ln in lines if ln.startswith("HTTP bridge: 200")]
        check("trace: the request was logged", len(req) == 1, req)
        check("trace: with the in-flight count and the path",
              bool(req) and req[0].startswith("HTTP -> [1] GET /help"), req)
        check("trace: the response was logged", len(resp) == 1, resp)
        check("trace: with status, size and elapsed time",
              bool(resp) and "200 GET /help (" in resp[0]
              and " bytes, " in resp[0] and resp[0].rstrip().endswith("s)"),
              resp)
        check("trace: the gauge came back to zero", bridge.inflight == 0,
              bridge.inflight)

        # /status reports the gauge (excluding itself) for a UI to show.
        st, body = http(port, "/status?json=1")
        payload = json.loads(body)
        check("trace: /status carries the in-flight count",
              payload.get("inflight") == 0, payload.get("inflight"))
        check("trace: /status carries the busy list", payload.get("busy") == [],
              payload.get("busy"))
    finally:
        bridge.stop()

    # The stall watchdog names a request that outlives its threshold, and
    # it does so with tracing OFF — that is the point of it.
    quiet = []
    hold = threading.Event()

    class _HangAdapter:
        def state(self):
            return {"listening": True, "connected": True,
                    "current": "C", "drives": ["C"]}

        def run(self, op, a1="", a2="", body=None, timeout=None):
            hold.wait(6.0)
            return {"ok": False, "http": 504, "error": "timed out"}

    port2 = 18085
    b2 = NextSyncHttpBridge(_HangAdapter(), port=port2, log=quiet.append)
    b2.SLOW_AFTER = 0.5
    b2.SLOW_EVERY = 0.5
    b2._WATCH_TICK = 0.2
    okd, err = b2.start()
    check("WATCH bridge started", okd, err)
    try:
        th = threading.Thread(
            target=lambda: http(port2, "/ls?path=/"), daemon=True)
        th.start()
        seen = wait_until(
            lambda: any("still waiting" in ln for ln in quiet), timeout=5.0)
        check("watchdog: a stuck request is named while it hangs", seen,
              [ln for ln in quiet][-3:])
        check("watchdog: the gauge shows it in flight", b2.inflight >= 1,
              b2.inflight)
        busy = b2.inflight_detail()
        check("watchdog: inflight_detail names the request",
              bool(busy) and "/ls" in busy[0][1], busy)
        hold.set()
        th.join(timeout=10)
        check("watchdog: gauge empties once it finishes",
              wait_until(lambda: b2.inflight == 0, timeout=5.0), b2.inflight)
        # The OUTCOME line is unconditional: "was it answered, and with
        # what?" is the first question a stalled transfer raises, and the
        # user should not need to have enabled tracing beforehand.
        done = [ln for ln in quiet if ln.startswith("HTTP bridge: ")
                and " GET /ls" in ln]
        check("outcome line is logged with tracing OFF", bool(done), quiet[-3:])
        check("outcome line carries the status code and timing",
              bool(done) and "504 GET /ls" in done[-1] and "s)" in done[-1],
              done)
    finally:
        hold.set()
        b2.stop()


if __name__ == "__main__":
    main()
