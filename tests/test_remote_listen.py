"""Localhost test for zxnu_workers.run_remote_listen_server (the app-side
-listen server worker). A mock Next connects over a real socket and speaks the
dot's half of the protocol; we drive the worker via its command queue and check
the emitted signals."""
import os, sys, socket, threading, queue, tempfile, shutil, time
import zlib

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from PySide6.QtCore import QCoreApplication, Qt
from zxnu_http_bridge import BridgeReply
import zxnu_workers
from zxnu_workers import (RemoteExplorerSignals, run_remote_listen_server,
                          re_peer_answers_crc, re_verify_wait)
import zxnu_config                     # the flavor table + its helpers (9.7.49)
import nextsync5                       # the console twin, for the parity check
import zxnu_http_bridge                # the bridge's own copy (9.7.17)

PORT = 2049

def cs(p):
    c0 = c1 = 0
    for x in p:
        c0 = (c0 ^ x) & 0xff; c1 = (c1 + c0) & 0xff
    return c0, c1

def frame(payload, pkt=0):
    c0, c1 = cs(payload)
    return (len(payload)+5).to_bytes(2, "big") + bytes(payload) + bytes([c0, c1, pkt & 0xff])

def rx_exact(s, n):
    b = b''
    while len(b) < n:
        c = s.recv(n-len(b))
        if not c: return None
        b += c
    return b

def rx_payload(s):
    hdr = rx_exact(s, 2); total = (hdr[0] << 8) | hdr[1]
    return rx_exact(s, total-2)[:-3]

def settle():
    time.sleep(0.003)

# The REAL QLNextRemote 1.3.6 job (9.7.50): the package's qemulator form,
# 192,144 bytes with its 30-byte QDOS header in front, read from the
# QLNextRemote repo's dist when that repo sits beside this one (or from the
# file ZXNU_QLNR_EXE names). The qlnt wrong-file checks are then pinned
# against the bytes a release really carries: "QLNextRemote" ten times, ONE
# NUL-delimited _prog_name, "A QLNextRemote Listener" naming the PEER - the
# word the qlnt job keeps, the trap the per-file banner exists for. Anywhere
# else (CI has no QL repo) a stand-in with that same string census is used,
# and the suite says which. No QL Next Transfer build exists yet, so the
# qlnt blob is the real job with its brand bytes patched: the _prog_name
# "\0QLNextRemote\0\0\0" becomes "\0QLNextTransfer\0" (same length, the
# padding absorbs the two extra letters), and "1.3.6" becomes "1.7.0" for
# the 1.7.0 package.
QLNR_REAL_EXE = os.environ.get("ZXNU_QLNR_EXE") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "QLNextRemote", "dist", "qlnextremote-1.3.6", "qemulator",
    "qlnextremote_exe")
QL_PROG_NAME = b"\x00QLNextRemote\x00\x00\x00"
QLNT_PROG_NAME = b"\x00QLNextTransfer\x00"

def ql_job_blobs():
    """(qlnextremote 1.3.6, qlnextremote 1.7.0, qlnt 1.7.0, source) - the
    three QL job blobs the 9.7.50 scenarios send, see QLNR_REAL_EXE."""
    hdr = (b"]!QDOS File Header" + bytes([0, 15]) + bytes([0, 1])
           + (120 * 1024).to_bytes(4, "big") + bytes(4))
    real = b""
    try:
        with open(QLNR_REAL_EXE, "rb") as fh:
            real = fh.read()
    except OSError:
        pass
    if (real[:18] == b"]!QDOS File Header" and b"1.3.6" in real
            and real.count(QL_PROG_NAME) == 1
            and b"QLNextTransfer" not in real):
        r136, src = real, "the real QLNextRemote 1.3.6 job"
    else:
        r136 = (hdr + b"\x60\x00" + bytes(range(256)) * 8
                + b"QLNextRemote %s - %s\x00QLNextRemote %s\x00"
                + b"\x001.3.6\x00A QLNextRemote Listener\x00" + bytes(64)
                + QL_PROG_NAME + bytes(32) + b"\x001.3.6\x00")
        src = "a stand-in (no QLNextRemote 1.3.6 dist beside this repo)"
    r170 = r136.replace(b"1.3.6", b"1.7.0")
    t170 = r170.replace(QL_PROG_NAME, QLNT_PROG_NAME, 1)
    assert len(QL_PROG_NAME) == len(QLNT_PROG_NAME)
    assert len(t170) == len(r136) and b"QLNextTransfer" in t170
    return r136, r170, t170, src

def fs_node(fs, path):
    """Walk the mock filesystem dict to ``path``; None if missing. Dirs are
    dicts, files are bytes."""
    node = fs
    for part in [p for p in path.split("/") if p]:
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node

def fs_parent(fs, path):
    """(parent dict, leaf name) for ``path``, or (None, None) if unreachable."""
    parts = [p for p in path.split("/") if p]
    if not parts:
        return None, None
    node = fs
    for part in parts[:-1]:
        if not isinstance(node, dict) or part not in node:
            return None, None
        node = node[part]
    return (node, parts[-1]) if isinstance(node, dict) else (None, None)

def mock_next(sock, entries, filebytes, cap, fs, send_listen=True):
    # send_listen=False: play the dot for nextsync5's listen_session, which
    # is entered AFTER its main loop already consumed the "Listen" handshake
    # (used by test_http_bridge.py; the app worker consumes it itself).
    if send_listen:
        sock.sendall(b"Listen")
    assert rx_payload(sock) == b"Listening"
    def push(payload, pkt):
        settle(); sock.sendall(frame(payload, pkt))
        assert rx_payload(sock)[0:1] == b'O'
    def push_status(ok):
        push(b'O' if ok else b'F', 0)
    while True:
        settle(); sock.sendall(b"Poll")
        cmd = rx_payload(sock)
        op, arg = cmd[0:1], cmd[1:].decode()
        if op == b'P' and "\x00" in arg:
            # A put's size rides after a NUL for a listener known to read it
            # (ZXNR 1.13.0+, the dot 5.9.17+ - this mock's default ident is a
            # 9.9.9 dot); every listener reads the path as a C string.
            cap.setdefault('put_raw', []).append(arg)
            arg = arg.split("\x00", 1)[0]
        # esxDOS accepts an optional drive prefix ("m:/games") on every path;
        # the mock fs is drive-less, so strip it exactly like esxDOS resolves it.
        arg_np = arg[2:] if (len(arg) >= 2 and arg[1] == ":") else arg
        if op != b'I':
            cap.setdefault('ops', []).append((op.decode(), arg))
        if op == b'Q':
            # 'Q' alone = leave listen mode (a server shutting down);
            # 'Q'+'X' = leave AND end the application (/forceexit).
            cap['quit'] = arg or ""
            # A <= 5.7.4 dot answers the 'Q' with the classic raw "Bye" and
            # waits for "Later" before closing; the goodbye linger must
            # answer it or the dot burns its full cipxfer timeout staring
            # at silence - the long "Closing.." hang on quit/forceexit.
            settle()
            sock.sendall(b"Bye")
            sock.settimeout(5.0)
            try:
                cap['bye_answer'] = rx_payload(sock)
            except (socket.timeout, OSError):
                cap['bye_answer'] = None
            # Close OUR end at once: the linger's follow-up drain then hits
            # its EOF arm immediately (the tested path a 5.7.5 dot's clean
            # close also takes) instead of eating its full 2 s timeout.
            try:
                sock.close()
            except OSError:
                pass
            break
        if op == b'I': continue
        if op == b'L':
            if arg_np.rstrip("/") == "/gone":
                push(b'F', 0)            # opendir failed on the Next: folder is gone
                continue
            if arg_np.rstrip("/").startswith("/sys"):
                # Read+write OS protection refuses the LISTING with the MARKED
                # 'F'+"OSP" (fsrv.c) - distinct from a plain miss so the worker
                # raises os_protected / relays 401, not "folder gone" / 502.
                push(b'FOSP', 0)
                cap.setdefault('ls_osp', []).append(arg)
                continue
            if arg_np.rstrip("/").startswith("/del"):
                # rmtree playground: list from the mock fs, dirs first, with the
                # "." / ".." entries a real readdir yields (the walker must skip
                # them or it would recurse forever).
                node = fs_node(fs, arg_np)
                if not isinstance(node, dict):
                    push(b'F', 0)
                    continue
                pl = b'D'
                for name, child in [(".", {}), ("..", {})] + sorted(node.items()):
                    is_dir = isinstance(child, dict)
                    size = 0 if is_dir else len(child)
                    pl += bytes([1 if is_dir else 0]) + int(size).to_bytes(4, "little") + bytes([len(name)]) + name.encode()
                push(pl, 0); push(b'E', 1)
                continue
            pl = b'D'
            for is_dir, size, name in entries:
                pl += bytes([1 if is_dir else 0]) + int(size).to_bytes(4, "little") + bytes([len(name)]) + name.encode()
            push(pl, 0); push(b'E', 1)
        elif op == b'G':
            # A directory get streams every file with its FULL Next path, exactly
            # as the dot's send_dir does (e.g. get "/games/lev" -> "/games/lev/..").
            if arg.startswith("/sys"):
                # Read-protected source: a get has no failure frame, so a ZXNR
                # listener LEADS the empty walk with the marked 'F'+OSP purely so
                # the refusal is nameable, then the 'B' every peer expects.
                push(b'FOSP', 0); push(b'B', 1)
                cap.setdefault('get_osp', []).append(arg)
                continue
            if arg.rstrip("/").endswith("/lev"):
                pkt = 0
                for rel, data in (("/games/lev/a.bin", b"AAAA"),
                                  ("/games/lev/sub/b.bin", b"BBBBBB")):
                    push(b'N' + len(data).to_bytes(4, "big") + bytes([len(rel)]) + rel.encode(), pkt); pkt += 1
                    push(b'D' + data, pkt); pkt += 1
                    push(b'E', pkt); pkt += 1
                push(b'B', pkt)
            else:
                name = os.path.basename(arg) or "f.bin"
                push(b'N' + len(filebytes).to_bytes(4, "big") + bytes([len(name)]) + name.encode(), 0)
                push(b'D' + filebytes, 1); push(b'E', 2); push(b'B', 3)
        elif op == b'P':
            if arg.startswith("/sys"):
                # A protecting ZXNextRemote (put_plain=0) refuses the put with
                # the MARKED 'F'+"OSP" status block so the controller can say
                # WHY; it still expects the server's "Ok" ack like any 'F'.
                settle(); sock.sendall(frame(b'FOSP', 0))
                assert rx_payload(sock)[0:1] == b'O'
                cap.setdefault('put_osp', []).append(arg)
                continue
            if arg.startswith("/locked"):
                # Simulate a put the Next can't create: push an 'F' status block
                # (like the dotN's listen_status(0)) and expect the server's "Ok".
                settle(); sock.sendall(frame(b'F', 0))
                assert rx_payload(sock)[0:1] == b'O'   # server acks the 'F' block
                cap['put_fail'] = arg
                continue
            # 9.7.13: replay the packet-mismatch storm that hung the 5.9.2 dot
            # so the PC-side trace can be asserted. cap['storm'] is
            # (restarts, retries), consumed once.
            if cap.get('storm'):
                _rst, _rty = cap.pop('storm')
                for _ in range(_rst):
                    settle(); sock.sendall(b"Restart")
                    assert rx_payload(sock) == b"Back"
                for _ in range(_rty):
                    settle(); sock.sendall(b"Get")
                    rx_payload(sock)
                    settle(); sock.sendall(b"Retry")
                    rx_payload(sock)
                settle(); sock.sendall(b"Restart")
                assert rx_payload(sock) == b"Back"
            buf = b''
            while True:
                settle(); sock.sendall(b"Get")
                d = rx_payload(sock)
                if not d: break
                buf += d
            stored = buf
            if arg_np.startswith("/corrupt") and buf:
                stored = buf[:-1] + bytes([buf[-1] ^ 0xFF])   # a bad SD write
            cap.setdefault('files', {})[arg] = stored
            cap['put'] = (arg, buf)
        elif op == b'V':                     # ren: arg is "old\x00new"
            # A protecting ZXNextRemote listener refuses a write whose src OR
            # dst is under a protected root with 'F' + "OSP" (0.9.0).
            if arg.split("\x00", 1)[0].startswith("/sys") or \
               arg.split("\x00", 1)[-1].startswith("/sys"):
                push(b'FOSP', 0)
            else:
                cap['ren'] = arg
                push(b'O', 0)
        elif op == b'X':
            if arg_np.startswith("/sys"):
                push(b'FOSP', 0)             # OS-protected rm refusal
            elif arg_np.startswith("/del"):
                # rm against the mock fs; "locked.txt" simulates an esxDOS
                # delete failure (read-only/open file).
                parent, name = fs_parent(fs, arg_np)
                if (parent is not None and name != "locked.txt"
                        and not isinstance(parent.get(name), dict)
                        and name in parent):
                    del parent[name]
                    push_status(1)
                else:
                    push_status(0)
            elif arg_np.startswith("/corrupt/locked"):
                push_status(0)               # a delete the Next refuses
            elif arg_np.startswith("/corrupt/osp"):
                push(b'FOSP', 0)             # ZXNR OS protection refuses it
            else:
                push(b'O', 0)
        elif op == b'R':
            if arg_np.startswith("/sys"):
                push(b'FOSP', 0)             # OS-protected rmdir refusal
            elif arg_np.startswith("/del"):
                # esxDOS semantics: rmdir only removes an EMPTY directory.
                parent, name = fs_parent(fs, arg_np)
                node = parent.get(name) if parent is not None else None
                if isinstance(node, dict) and len(node) == 0:
                    del parent[name]
                    push_status(1)
                else:
                    push_status(0)
            else:
                push(b'O', 0)
        elif op == b'M':
            if arg_np.startswith("/sys"):
                push(b'FOSP', 0)             # OS-protected mkdir refusal
            elif arg_np.startswith("/repoll2"):
                # TWO raw Polls and never an 'O' (9.7.35): the second Poll
                # means the command was lost, so the worker must give the
                # OLD verdict at once - an error signal, not a wait - with
                # the second Poll's tail left for the session loop's
                # catch-all, whose framed 'I' this seat then reads as its
                # answer and polls on. Pins the swallow-once cap: without
                # it the worker waits for a reply that never comes and
                # this seat's read below times out.
                settle(); sock.sendall(b"Poll")
                settle(); sock.sendall(b"Poll")
                assert rx_payload(sock)[0:1] == b'I'
            elif arg_np.startswith("/repoll"):
                # THE SEAT RE-POLLS BEFORE IT ANSWERS (9.7.35): its 5 s
                # window missed the command, so a raw Poll goes out first
                # and the framed reply follows. The worker must swallow
                # the Poll and wait - and NOT answer it: push() below
                # asserts the next bytes it reads are the 'O' ack, so an
                # 'I' sent in reply to the Poll fails this test too.
                settle(); sock.sendall(b"Poll")
                push(b'O', 0)
            else:
                push(b'O', 0)
        elif op == b'W':
            # getdrives (dot v5.1+): 'O' + current drive letter + mounted letters.
            push(b'OC' + b"CM", 0)
        elif op == b'Y':
            # version query (ZXNR 1.0.2+ / dot v5.8+): one status block,
            # 'O' + type + NUL + build number.
            ident = cap.get('ident', b'Osync' + bytes([0]) + b'9.9.9')
            if ident is None:
                continue                     # a pre-5.8 listener ignores 'Y' and re-polls
            push(ident, 0)
        elif op == b'K':
            # crc (dot v5.9.2+ / ZXNR 1.0.8+): 'O' + 8 upper-case hex digits
            # of the file's CRC-32 (zlib.crc32's value), 'F' when it did not
            # open. The digits here are the CRC of the PATH, so a test can
            # predict them without a file table.
            if cap.get('k_silent'):
                continue                     # a listener that ignores 'K' re-polls
            if arg.rstrip("/") == "/gone" or arg_np.startswith("/unv"):
                push(b'F', 0)
            elif arg_np.startswith("/ospread"):
                push(b'FOSP', 0)             # ZXNR read-side OS protection
            elif arg_np.startswith("/malformed"):
                push(b'O1234', 0)            # well-framed, not 8 hex digits
            elif arg_np.startswith("/die"):
                sock.close(); break          # the link drops mid-check
            elif arg in cap.get('files', {}):
                push(b'O' + ("%08X" % (zlib.crc32(cap['files'][arg]) & 0xffffffff)).encode(), 0)
                if arg_np.startswith("/corrupt/hangup"):
                    sock.close(); break      # hangs up before the 'X' can be served
            else:
                push(b'O' + ("%08X" % (zlib.crc32(arg.encode()) & 0xffffffff)).encode(), 0)
        elif op == b'Z':
            # free space (dot v5.2+): 'O' + 4B little-endian free 512-byte
            # blocks, or 'F' when the drive can't be measured (like the dot's
            # sync_getfree failing). "E" plays the unmeasurable drive.
            if arg == "E":
                push(b'F', 0)
            else:
                push(b'O' + (2048).to_bytes(4, "little"), 0)   # 2048 blocks = 1 MB
        elif op == b'S':
            # rfsize (dot v5.2+): 'D' per directory + keepalive, then 'O' +
            # [4B files][4B dirs][4B size_lo][2B size_hi]; hi=1 exercises the
            # 48-bit reassembly (1*2^32 + lo). 'F' for the missing "/gone".
            if arg.rstrip("/") == "/gone":
                push(b'F', 0)
            else:
                push(b'D' + arg.encode(), 0)
                push(b'D', 1)
                push(b'O' + (7).to_bytes(4, "little") + (3).to_bytes(4, "little")
                     + (512).to_bytes(4, "little") + (1).to_bytes(2, "little"), 2)
        elif op == b'C':
            # rcpy (dot v5.2+): local copy on the Next. arg is "src\x00dst";
            # reply = named 'D' per file + empty keepalive + terminal 'O', or
            # 'F' for the unreadable "/locked" source.
            cap.setdefault('rcpy', []).append(arg)
            csrc, cdst = arg.split("\x00", 1)
            if csrc.startswith("/locked"):
                push(b'F', 0)
            else:
                push(b'D' + cdst.encode(), 0)
                push(b'D', 1)
                push(b'O', 2)

def mock_update_next(sock, ops, staged, scenario, verify_bytes,
                     ident=b'Osync' + bytes([0]) + b'9.9.9', k_mode="ok",
                     pak=None, ql_ls=None, k_delay=0.0, on_k=None):
    """Play the dot's half of an ("update_dot", ...) macro session. Records
    every command the wire carries into ``ops`` as (op, arg) — 'I' idle
    answers excluded, they are the worker saying "nothing queued" — and each
    staging put into ``staged`` as (path, bytes). ``verify_bytes`` is what
    the Next "holds" after the staging put: the 'K' crc verify answers its
    CRC-32 and the 'G' read-back verify serves it (the corrupt scenarios hand
    back something other than what was staged). ``ident`` is the 'Y' answer
    (None = a pre-5.8 listener that ignores the opcode and re-polls; the
    default names a crc-capable dot) and ``k_mode`` how a 'K' is met: "ok"
    (the digest), "F" (the file did not open), "osp" (the marked read
    refusal) or "silent" (ignored, re-poll — a listener that predates the
    op). ``scenario`` == "no_release" refuses the 'U' handle-release with
    'F' (a pre-5.9 dot), "ren1_refuse" answers the first rename's 'V' with
    'F', "ren1_osp" answers it with the marked 'F'+"OSP" (ZXNR's OS
    protection), and the two "kill_after_*" scenarios drop the link right
    after acking the 'U' / the first 'V' (a session dying mid-macro).

    ``pak`` scripts the deploypak.txt extras (9.7.6) — every path NOT ending
    in ".new" is an extra: {'mkdir': 'O'|'F'|'FOSP' (how 'M' is met),
    'ls': 'E'|'F'|'FOSP' (how the 'L' existence check after a plain mkdir
    'F' is met), 'k_bad': {remote: n} (the first n 'K' answers for that
    extra are WRONG — -1: always; the 'G' read-back serves the same
    corrupted bytes), 'k_silent': {remote,...} ('K' on those extras is
    ignored, re-poll), 'p_refuse': {remote: n} (the first n 'P' for that
    extra are refused with a plain 'F'), 'p_osp': {remote,...} ('P' refused
    with the marked 'F'+OSP), 'kill_at': remote (drop the link when that
    extra's 'P' arrives)}.

    ``ql_ls`` (9.7.46, the QL's fresh-install probe) scripts an 'L' of a
    given folder: {remote_dir: [names] (a complete listing: 'D' blocks of
    two rows each, then 'E') | 'F' (the folder did not open) | 'kill' (the
    link drops on the 'L')}; any other 'L' keeps ``pak``'s answer. Three
    more scenarios refuse the first rename like "ren1_refuse" and then meet
    the install rename (<base>.new -> <base>, the 'V' that is not the
    first one): "ren1_install_refuse" answers it 'F', "ren1_install_lost"
    drops the link without a reply, "ren1_install_ackkill" acks it 'O' and
    then drops the link; "ren1_refuse_kill" drops the link right after
    refusing the first rename.

    ``k_delay`` / ``on_k`` (9.7.47, tests/test_next_stale_seat.py): EVERY
    'K' (the staged build's and a scripted pak's extras' alike) is
    answered ``k_delay`` seconds late - a digest that outlasts the Next
    silence limit, read inside the reply call - and ``on_k()``, when given,
    runs as each 'K' arrives (a Disconnect pressed mid-update). Both
    default to the old behaviour."""
    ql_ls = ql_ls or {}
    ren1_refusers = ("ren1_refuse", "ren1_install_refuse",
                     "ren1_install_lost", "ren1_install_ackkill",
                     "ren1_refuse_kill")
    pak = pak or {}
    by_path = {}                 # remote -> bytes the Next holds for an EXTRA
    k_bad = dict(pak.get('k_bad', {}))
    p_refuse = dict(pak.get('p_refuse', {}))
    sock.sendall(b"Listen")
    assert rx_payload(sock) == b"Listening"
    def push(payload, pkt):
        settle(); sock.sendall(frame(payload, pkt))
        assert rx_payload(sock)[0:1] == b'O'
    def held(path):
        # What the Next holds for an extra, corrupted while its bad-count
        # lasts (the 'K' digest and the 'G' read-back agree, like a real
        # card would).
        body = by_path.get(path, b'')
        n = k_bad.get(path, 0)
        if n and body:
            if n > 0:
                k_bad[path] = n - 1
            return bytes([body[0] ^ 0xff]) + body[1:]
        return body
    while True:
        settle(); sock.sendall(b"Poll")
        cmd = rx_payload(sock)
        op, arg = cmd[0:1], cmd[1:].decode()
        if op == b'I':
            continue
        if op == b'P' and "\x00" in arg:
            # 9.7.72: a put's size rides after a NUL for a ZXNR 1.13.0+
            # listener, which reads the path as a C string.
            UPDATE_PUTS_RAW.append(arg)
            arg = arg.split("\x00", 1)[0]
        ops.append((op.decode(), arg))
        is_extra = not arg.endswith(".new") and op in (b'P', b'K', b'G', b'X')
        if op == b'Q':
            # Same goodbye dance as mock_next: answer with the <= 5.7.4
            # raw "Bye", swallow the "Later", close our end.
            settle(); sock.sendall(b"Bye")
            sock.settimeout(5.0)
            try:
                rx_payload(sock)
            except (socket.timeout, OSError):
                pass
            try:
                sock.close()
            except OSError:
                pass
            break
        if op == b'P':
            if arg == pak.get('kill_at'):
                sock.close()                 # the link drops on this put
                break
            if is_extra and arg in pak.get('p_osp', ()):
                push(b'FOSP', 0)             # the marked OS-protection refusal
                continue
            if is_extra and p_refuse.get(arg, 0) > 0:
                p_refuse[arg] -= 1
                push(b'F', 0)                # a plain refusal (transient)
                continue
            buf = b''
            while True:
                settle(); sock.sendall(b"Get")
                d = rx_payload(sock)
                if not d: break
                buf += d
            staged.append((arg, buf))
            if is_extra:
                by_path[arg] = buf
        elif op == b'M':
            push({'O': b'O', 'F': b'F', 'FOSP': b'FOSP'}[pak.get('mkdir', 'O')], 0)
        elif op == b'L' and arg in ql_ls:
            plan = ql_ls[arg]
            if plan == 'kill':
                sock.close()                 # the link drops on the listing
                break
            if plan == 'F':
                push(b'F', 0)                # the folder did not open
                continue
            pkt = 0
            for i in range(0, len(plan), 2):
                blk = b'D'
                for nm in plan[i:i + 2]:
                    raw = nm.encode()
                    blk += (bytes([0]) + (len(raw) * 7).to_bytes(4, "little")
                            + bytes([len(raw)]) + raw)
                push(blk, pkt); pkt += 1
            push(b'E', pkt)
        elif op == b'L':
            mode = pak.get('ls', 'E')
            if mode == 'DE':
                # A real listing of a non-empty folder: 'D' entry block(s)
                # first (the dot's format), then the 'E' end.
                push(b'D' + bytes([0]) + (12).to_bytes(4, "little")
                     + bytes([5]) + b"x.bin", 0)
                push(b'E', 1)
            else:
                push(b'E' if mode == 'E' else (b'FOSP' if mode == 'FOSP' else b'F'), 0)
        elif op == b'K' and is_extra:
            if arg in pak.get('k_silent', ()):
                continue                     # ignored: re-poll
            push(b'O' + ("%08X" % (zlib.crc32(held(arg)) & 0xffffffff)).encode(), 0)
            if arg == pak.get('kill_after_k'):
                sock.close()                 # the link drops right after the verdict
                break
        elif op == b'G' and is_extra:
            body = held(arg)
            pkt = 0
            for i in range(0, len(body), 500):
                push(b'D' + body[i:i + 500], pkt); pkt += 1
            push(b'B', pkt)
        elif op == b'Y':
            # The ident the verify step gates its 'K' on (asked once, since
            # nobody else did in these scenarios).
            if ident is None:
                continue                     # a pre-5.8 listener ignores 'Y' and re-polls
            push(ident, 0)
        elif op == b'K':
            # The crc verify (9.7.5): the CRC-32 of what the Next holds.
            if on_k is not None:
                on_k()
            if k_delay:
                time.sleep(k_delay)
            if k_mode == "silent":
                continue                     # a listener that ignores 'K' re-polls
            if k_mode == "F":
                push(b'F', 0)
            elif k_mode == "osp":
                push(b'FOSP', 0)
            elif k_mode == "malformed":
                push(b'O1234', 0)            # well-framed, but not 8 hex digits
            else:
                push(b'O' + ("%08X" % (zlib.crc32(verify_bytes) & 0xffffffff)).encode(), 0)
        elif op == b'G':
            # The read-back verify pull: 'D' data blocks then the 'B' end.
            pkt = 0
            for i in range(0, len(verify_bytes), 500):
                push(b'D' + verify_bytes[i:i + 500], pkt); pkt += 1
            push(b'B', pkt)
        elif op == b'X':
            # sync5.bak missing on a first-ever update answers 'F' — the
            # macro must shrug and carry on; the cleanup rm of the staged
            # sync5.new succeeds.
            push(b'F' if arg.endswith(".bak") else b'O', 0)
        elif op == b'U':
            push(b'F' if scenario == "no_release" else b'O', 0)
            if scenario == "kill_after_u":
                # Session dies right after the release is acked: the
                # worker's finally block owes the exactly-once verdict.
                sock.close()
                break
        elif op == b'V':
            ren1 = "\x00" in arg and arg.split("\x00", 1)[1].endswith(".bak")
            if ren1 and scenario == "ren1_osp":
                push(b'FOSP', 0)        # refused by the OS protection (marked)
            elif not ren1 and scenario == "ren1_install_refuse":
                push(b'F', 0)           # the QL install rename, refused
            elif not ren1 and scenario == "ren1_install_lost":
                sock.close()            # the install rename's reply never comes
                break
            else:
                push(b'F' if (scenario in ren1_refusers and ren1) else b'O', 0)
            if scenario == "kill_after_ren1" and ren1:
                sock.close()
                break
            if scenario == "ren1_install_ackkill" and not ren1:
                sock.close()            # acked, then the link drops
                break
            if scenario == "ren1_refuse_kill" and ren1:
                sock.close()            # refused, then the link drops
                break
        else:
            push(b'F', 0)                # unexpected op: refuse loudly

def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


UPDATE_PUTS_RAW = []      # every sized put command mock_update_next saw


def run_update_scenario(port, cmds, scenario, verify_bytes,
                        ident=b'Osync' + bytes([0]) + b'9.9.9', k_mode="ok",
                        pak=None, ql_ls=None):
    """Fresh worker + mock Next for one update_dot scenario. Returns
    (ops, staged, upd, puts, logs): the wire ops seen, the staged put(s),
    every dot_update emission, every (stray) put_done emission and the log
    lines. ``ident``/``k_mode``/``pak``/``ql_ls`` reach
    :func:`mock_update_next`."""
    sig = RemoteExplorerSignals()
    upd, puts, logs = [], [], []
    # (ok, message, brand) since 9.7.10: the brand picks the toast's title.
    sig.dot_update.connect(lambda okf, msg, brand: upd.append((okf, msg, brand)),
                           Qt.DirectConnection)
    sig.put_done.connect(lambda okf, r: puts.append((okf, r)), Qt.DirectConnection)
    sig.log.connect(lambda s: logs.append(s), Qt.DirectConnection)
    q = queue.Queue()
    for c in cmds:
        q.put(c)
    stop = threading.Event()
    t = threading.Thread(target=run_remote_listen_server,
                         args=(sig, q, stop, port),
                         # verify ON: the exact want_ops equality below pins
                         # that the staging put never draws a 'K' (9.7.3)
                         kwargs={"verify_crc": lambda: True}, daemon=True)
    t.start()
    time.sleep(0.3)                       # let it bind/accept
    ops, staged = [], []
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        mock_update_next(s, ops, staged, scenario, verify_bytes,
                         ident=ident, k_mode=k_mode, pak=pak, ql_ls=ql_ls)
    finally:
        stop.set(); t.join(timeout=5); s.close()
    return ops, staged, upd, puts, logs

def run_verify_scenario(port, cmds, cap=None, verify=lambda: True):
    """Fresh worker + mock_next for one verify-after-put scenario (9.7.3).
    Returns (cap, events): cap['ops'] is the wire ('I' excluded), events the
    ORDERED emissions - ('put', ok, remote), ('red', message), ('log', line)."""
    sig = RemoteExplorerSignals()
    events = []
    sig.put_done.connect(lambda okf, r: events.append(('put', okf, r)), Qt.DirectConnection)
    sig.put_verify_failed.connect(lambda m: events.append(('red', m)), Qt.DirectConnection)
    sig.log.connect(lambda s: events.append(('log', s)), Qt.DirectConnection)
    q = queue.Queue()
    for c in cmds:
        q.put(c)
    stop = threading.Event()
    t = threading.Thread(target=run_remote_listen_server, args=(sig, q, stop, port),
                         kwargs={"verify_crc": verify}, daemon=True)
    t.start()
    time.sleep(0.3)
    cap = {} if cap is None else cap
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        mock_next(s, [], b"", cap, {})
    finally:
        stop.set(); t.join(timeout=5); s.close()
    return cap, events

def main():
    app = QCoreApplication(sys.argv)
    tmp = tempfile.mkdtemp(prefix="re_test_")
    getdir = os.path.join(tmp, "dl")
    foldl = os.path.join(tmp, "foldl")   # destination for a folder get
    putfile = os.path.join(tmp, "up.bin"); put_bytes = bytes(range(256)) * 8
    open(putfile, "wb").write(put_bytes)

    entries = [(True, 0, "GAMES"), (False, 1234, "boot.bas")]
    filebytes = b"Hello Next!\r\n" * 5
    # Mock Next-side filesystem for the rmtree tests: /del is a healthy nested
    # tree (with an empty folder); /del2 holds a file the Next refuses to rm.
    fs = {"del": {"a.txt": b"AA", "sub": {"b.txt": b"BB", "empty": {}}},
          "del2": {"locked.txt": b"LL"},
          "del3": {"m1.txt": b"M1", "msub": {"m2.txt": b"M2"}}}
    cap = {}
    got = {'listing': None, 'gets': [], 'put': None, 'puts': [], 'ops': [],
           'ls_failed': [], 'drives': None, 'free': [], 'fsize': [], 'hb': [],
           'osp': [], 'errors': []}

    sig = RemoteExplorerSignals()
    sig.listing.connect(lambda p, e: got.update(listing=(p, e)), Qt.DirectConnection)
    sig.ls_failed.connect(lambda p: got['ls_failed'].append(p), Qt.DirectConnection)
    sig.got.connect(lambda r, l: got['gets'].append((r, l)), Qt.DirectConnection)
    sig.error.connect(lambda m: got['errors'].append(str(m)), Qt.DirectConnection)
    sig.put_done.connect(lambda ok, r: (got.update(put=(ok, r)), got['puts'].append((ok, r))), Qt.DirectConnection)
    sig.op_done.connect(lambda ok, o, p: got['ops'].append((ok, o, p)), Qt.DirectConnection)
    sig.os_protected.connect(lambda o, p: got['osp'].append((o, p)), Qt.DirectConnection)
    sig.drives.connect(lambda cur, ls: got.update(drives=(cur, list(ls))), Qt.DirectConnection)
    sig.free_space.connect(lambda d, n: got['free'].append((d, n)), Qt.DirectConnection)
    sig.fsize.connect(lambda p, d: got['fsize'].append((p, d)), Qt.DirectConnection)
    sig.op_progress.connect(lambda o, n: got['hb'].append((o, n)), Qt.DirectConnection)

    cmd_q = queue.Queue()
    stop = threading.Event()
    bp = BridgeReply()   # rides the second protected put below
    ls_osp_bp = BridgeReply()  # the bridge-flavour protected LISTING (9.7.4)
    get_osp_bp = BridgeReply()  # the bridge-flavour protected GET (9.7.4)
    crc_ok = BridgeReply()   # the crc answers ride reply sinks (bridge shape)
    crc_no = BridgeReply()
    # "ls /gone" sits between real commands on purpose: if the 'F' (opendir-fail)
    # reply were mishandled it would desync the stream and break everything after.
    for c in [("mkdir", "/ho"), ("mkdir", "/repoll"),   # re-polls mid-reply (9.7.35)
              ("mkdir", "/repoll2"),                     # re-polls TWICE: the cap
              ("ls", "/"), ("ls", "/gone"),
              ("get", "boot.bas", getdir),
              ("get", "/games/lev", foldl),
              ("put", putfile, "/ho/"),
              ("put", putfile, "/locked/up.bin"),   # put that fails with 'F'
              ("rm", "/x.tap"), ("rmdir", "/y"),
              ("rmtree", "/del"),                   # recursive delete, must empty the tree
              ("rmtree", "/del2"),                  # contains an undeletable file -> ok=False
              ("drives",),                          # getdrives: 'O' + current + letters
              ("free", "m:"),                       # free space: 'O' + 4B LE blocks
              ("free", "E"),                        # unmeasurable drive -> 'F' -> None
              ("rcpy", "/games/lev", "M:/bk/lev"),  # local Next-side copy -> ok
              ("rcpy", "/locked/t", "/t2"),         # unreadable source -> 'F'
              ("fsize", "/games/lev"),              # tree size incl. 48-bit hi
              ("fsize", "/gone"),                   # missing path -> 'F' -> None
              ("crc", "/games/a.tap", crc_ok),      # CRC-32 ON the Next: 'O' + 8 hex
              ("crc", "/gone", crc_no),             # missing file -> 'F' -> not ok
              ("rmtree", "M:/del3"),                # drive-prefixed recursive delete
              ("rename", "/ho/a.txt", "/ho/b.txt"),
              # OS protection (0.9.0): a protecting listener refuses these with
              # 'F' + "OSP"; the worker must raise os_protected, NOT a plain
              # op_done(False), and the stream must stay in sync afterwards.
              ("mkdir", "/sys/evil"),               # protected mkdir -> OSP
              ("rm", "/sys/config/boot"),           # protected rm    -> OSP
              ("rename", "/games/x", "/sys/x"),     # protected dst   -> OSP
              ("put", putfile, "/sys/up.bin"),      # protected put -> 'F'+OSP
              ("put", putfile, "/sys/up2.bin", bp), # same, bridge flavour -> 401
              # Read-side OS protection (9.7.4): a listing or a get refused by
              # the far side's Read+write protection answers the marked 'F'+OSP.
              # It must raise os_protected (UI) / relay 401 (bridge), NEVER the
              # "missing folder?" 502 that made a protected browse unreadable.
              ("ls", "/sys"),                       # protected listing -> OSP
              ("ls", "/sys", ls_osp_bp),            # same, bridge flavour -> 401
              ("get", "/sys/secret.bin", getdir),   # protected get -> OSP
              ("get", "/sys/secret.bin", getdir, get_osp_bp),  # bridge -> 401
              ("ls", "/"),                          # proves the stream survived
              ("quit_app",)]:
        cmd_q.put(c)

    t = threading.Thread(target=run_remote_listen_server, args=(sig, cmd_q, stop, PORT), daemon=True)
    t.start()
    time.sleep(0.3)  # let it bind/accept
    s = socket.create_connection(("127.0.0.1", PORT), timeout=5)
    try:
        mock_next(s, entries, filebytes, cap, fs)
    finally:
        stop.set(); t.join(timeout=5); s.close()

    ok = True
    # ── pure gates of the verify-after-put (9.7.3) ─────────────────────
    _yes = [('sync', '5.9.2'), ('sync', '5.10.0'), ('sync', '5.9.10'),
            ('httpbridge', '1.0.8'), ('n2n', '1.0.9'), (' SYNC ', '5.9.2'),
            ('qlnextremote', '0.1.0'), ('qlnextremote', '0.2.0'),
            ('zxnt', '1.6.0'), ('zxnt', '1.6.1'), (' ZXNT ', '2.0.0'),
            # 9.7.50: QL Next Transfer at QLNextRemote's floor - a pre-
            # release build (the QL keeps 1.3.6 until its version bump) and
            # the first release alike
            ('qlnt', '0.1.0'), ('qlnt', '1.3.6'), ('qlnt', '1.7.0'),
            (' QLNT ', '1.7.0')]
    _no = [('sync', '5.9.1'), ('n2n', '1.0.7'), ('', ''), ('sync', ''),
           ('sync', 'x.y'), ('other', '9.9.9'), (None, None),
           ('qlnextremote', '0.0.1'), ('zxnt', '1.5.9'), ('zxnt', ''),
           ('qlnt', '0.0.9'), ('qlnt', '')]
    if (all(re_peer_answers_crc(*p) for p in _yes)
            and not any(re_peer_answers_crc(*p) for p in _no)):
        print("PASS vcrc-gate: dot >= 5.9.2 / ZXNR >= 1.0.8 / zxnt >= 1.6.0 / "
              "QLNR and qlnt >= 0.1.0 answer 'K', nothing else")
    else:
        print("FAIL vcrc-gate:", [(p, re_peer_answers_crc(*p)) for p in _yes + _no]); ok = False
    if (re_verify_wait(0) == 60.0 and re_verify_wait(1_500_000) == 160.0
            and re_verify_wait(10**12) == 3600.0):
        print("PASS vcrc-wait: 60 s + size/15 KB/s, capped at an hour")
    else:
        print("FAIL vcrc-wait:", re_verify_wait(0), re_verify_wait(1_500_000),
              re_verify_wait(10**12)); ok = False
    if got['listing'] and got['listing'][0] == "/" and len(got['listing'][1]) == 2:
        print("PASS ls   :", got['listing'][1])
    else:
        print("FAIL ls   :", got['listing']); ok = False
    gp = next((g for g in got['gets'] if g[0] == "boot.bas"), None)
    if gp and os.path.isfile(gp[1]) and open(gp[1], "rb").read() == filebytes:
        print("PASS get  : wrote", gp[1])
    else:
        print("FAIL get  :", gp); ok = False
    # Folder get: files must be recreated under the fetched folder name only
    # (dest/lev/…), preserving sub-structure and NOT nesting the whole Next path
    # (no stray "games" parent).
    a = os.path.join(foldl, "lev", "a.bin")
    b = os.path.join(foldl, "lev", "sub", "b.bin")
    if (os.path.isfile(a) and open(a, "rb").read() == b"AAAA"
            and os.path.isfile(b) and open(b, "rb").read() == b"BBBBBB"
            and not os.path.exists(os.path.join(foldl, "games"))):
        print("PASS getdir: recreated lev/ tree under", foldl)
    else:
        print("FAIL getdir: a=", os.path.isfile(a), "b=", os.path.isfile(b),
              "stray games=", os.path.exists(os.path.join(foldl, "games"))); ok = False
    if cap.get('put') and cap['put'][1] == put_bytes and cap['put'][0] == "/ho/up.bin":
        print("PASS put  : delivered to", cap['put'][0])
    else:
        print("FAIL put  :", cap.get('put', None), "sig:", got['put']); ok = False
    if (True, "/ho/up.bin") in got['puts']:
        print("PASS put-sig: put_done(ok) for /ho/up.bin")
    else:
        print("FAIL put-sig:", got['puts']); ok = False
    # verify_crc left at its None default: the worker's behaviour is
    # byte-identical to 9.7.2 - no 'K' follows a put (9.7.3).
    if ('K', '/ho/up.bin') not in cap.get('ops', []):
        print("PASS put-noverify: no 'K' after the put with verify_crc=None")
    else:
        print("FAIL put-noverify:", cap.get('ops')); ok = False
    # A put the Next rejects ('F' status) must surface as put_done(ok=False) and
    # the server must have acked the block (so cap['put_fail'] was recorded).
    if (False, "/locked/up.bin") in got['puts'] and cap.get('put_fail') == "/locked/up.bin":
        print("PASS put-fail: put_done(False) + 'F' acked for /locked/up.bin")
    else:
        print("FAIL put-fail:", got['puts'], "cap:", cap.get('put_fail')); ok = False
    if any(o == (True, "mkdir", "/ho") for o in got['ops']) and any(o[1] == "rm" for o in got['ops']):
        print("PASS ops  :", got['ops'])
    else:
        print("FAIL ops  :", got['ops']); ok = False
    # A seat that re-polled while its mkdir reply was owed (9.7.35): the
    # raw Poll must be swallowed, not read as a frame header, and the
    # framed 'O' that follows must land as ok=True.
    if (True, "mkdir", "/repoll") in got['ops']:
        print("PASS repoll: a raw Poll mid-reply is swallowed, the reply lands")
    else:
        print("FAIL repoll:", [o for o in got['ops'] if o[1] == "mkdir"]); ok = False
    # Two raw Polls (9.7.35): the swallow-once cap. The second Poll means the
    # command was lost; the worker must give the old verdict - the error
    # signal, no op_done, no hang - and the seat must get the catch-all's
    # 'I' for the tail (the fake seat asserts that itself).
    if (any("mkdir /repoll2: connection dropped" in e for e in got['errors'])
            and not any(o[2] == "/repoll2" for o in got['ops'])):
        print("PASS repoll2: two Polls -> the old verdict at once, the seat polls on")
    else:
        print("FAIL repoll2:", got['errors'],
              [o for o in got['ops'] if o[2] == "/repoll2"]); ok = False
    if cap.get('ren') == "/ho/a.txt\x00/ho/b.txt" and any(o[1] == "rename" for o in got['ops']):
        print("PASS ren  :", cap['ren'].replace("\x00", " -> "))
    else:
        print("FAIL ren  :", cap.get('ren'), got['ops']); ok = False
    # rmtree must have deleted the whole /del tree (files first, folders
    # bottom-up: esxDOS rmdir only removes empty folders, and the mock enforces
    # that) and reported ONE op_done(True, "delete", "/del").
    if "del" not in fs and (True, "delete", "/del") in got['ops']:
        print("PASS rmtree: /del fully removed, one delete op reported")
    else:
        print("FAIL rmtree: fs=", fs, "ops:", got['ops']); ok = False
    # /del2 holds an undeletable file: the tree must survive and the job must
    # report ok=False (exactly once) without desyncing later commands (ren above).
    if (fs.get("del2") == {"locked.txt": b"LL"}
            and (False, "delete", "/del2") in got['ops']
            and sum(1 for o in got['ops'] if o[1] == "delete") == 3):
        print("PASS rmtree-fail: /del2 kept, delete reported failed")
    else:
        print("FAIL rmtree-fail: fs=", fs.get("del2"), "ops:", got['ops']); ok = False
    # getdrives: the mock reports current C with C and M mounted.
    if got['drives'] == ("C", ["C", "M"]):
        print("PASS drives: ", got['drives'])
    else:
        print("FAIL drives: ", got['drives']); ok = False
    # free space: "m:" must normalise to drive M and report 2048 blocks * 512 =
    # 1 MB; the unmeasurable "E" answers 'F' and must surface as None (and must
    # not desync the commands that follow - rmtree-drive below still passes).
    if got['free'] == [("M", 2048 * 512), ("E", None)]:
        print("PASS free : ", got['free'])
    else:
        print("FAIL free : ", got['free']); ok = False
    # rcpy: the worker frames src\0dst like rename, reads the 'D' progress +
    # terminal status, and reports op_done(ok, "copy", src) both ways; the 'F'
    # must not desync what follows (rmtree-drive below still passes).
    if (cap.get('rcpy') == ["/games/lev\x00M:/bk/lev", "/locked/t\x00/t2"]
            and (True, "copy", "/games/lev") in got['ops']
            and (False, "copy", "/locked/t") in got['ops']):
        print("PASS rcpy : ", cap['rcpy'])
    else:
        print("FAIL rcpy : ", cap.get('rcpy'), got['ops']); ok = False
    # crc ('K', dot v5.9.2+ / ZXNR 1.0.8+): 'O' + 8 upper-case hex digits to
    # the reply sink, 'F' reported as a failure, the stream intact after.
    _want_crc = "%08X" % (zlib.crc32(b"/games/a.tap") & 0xffffffff)
    _c_ok = crc_ok.wait(5)
    _c_no = crc_no.wait(5)
    if (_c_ok and _c_ok.get('ok') and _c_ok.get('crc32') == _want_crc
            and _c_no and not _c_no.get('ok')):
        print("PASS crc  : ", _c_ok.get('crc32'))
    else:
        print("FAIL crc  : ", _c_ok, _c_no); ok = False
    # rfsize ('S'): the totals must decode - bytes = size_hi*2^32 + size_lo =
    # 1*4294967296 + 512 (the 48-bit path) - and both signals must fire:
    # op_done(ok, "size", path) then fsize(path, data|None). The 'F' must
    # not desync what follows.
    want = {'files': 7, 'dirs': 3, 'bytes': (1 << 32) + 512}
    if (got['fsize'] == [("/games/lev", want), ("/gone", None)]
            and (True, "size", "/games/lev") in got['ops']
            and (False, "size", "/gone") in got['ops']):
        print("PASS fsize: ", got['fsize'])
    else:
        print("FAIL fsize: ", got['fsize'], got['ops']); ok = False
    # op_progress heartbeats: every 'D' block of the successful rcpy and
    # rfsize must surface as (op, name) - the NAMED one carries the item the
    # Next reported, the EMPTY one is the keepalive that pulses the UI's byte
    # estimate. The failed rcpy/rfsize send no 'D' at all.
    if got['hb'] == [("copy", "M:/bk/lev"), ("copy", ""),
                     ("size", "/games/lev"), ("size", "")]:
        print("PASS hb   : ", got['hb'])
    else:
        print("FAIL hb   : ", got['hb']); ok = False
    # A drive-prefixed rmtree must walk and delete exactly like a bare one
    # (the worker builds every child path off the "M:/del3" base).
    if "del3" not in fs and (True, "delete", "M:/del3") in got['ops']:
        print("PASS rmtree-drive: M:/del3 fully removed")
    else:
        print("FAIL rmtree-drive: fs=", fs.get("del3"), "ops:", got['ops']); ok = False
    # A missing folder must raise ls_failed (never a phantom empty listing) and
    # leave the stream in sync so the later commands above still passed.
    if got['ls_failed'] == ["/gone"]:
        print("PASS lsfail:", got['ls_failed'])
    else:
        print("FAIL lsfail:", got['ls_failed']); ok = False
    # OS protection: each protected write raised os_protected(op, path) and NOT
    # a plain op_done(False) — and, since 9.7.4, the READ verbs (ls of a
    # protected folder, get of a protected source) do the same instead of
    # reading as "folder gone" / an empty pull. The trailing ls "/" still
    # succeeded, proving the OSP 'F' blocks did not desync the stream.
    if (got['osp'] == [("mkdir", "/sys/evil"), ("rm", "/sys/config/boot"),
                       ("rename", "/games/x"), ("put", "/sys/up.bin"),
                       ("ls", "/sys"), ("get", "/sys/secret.bin")]
            and not any(o[2] and str(o[2]).startswith("/sys") for o in got['ops'])
            and "/sys" not in [p for p in got['ls_failed']]):
        print("PASS osprot:", got['osp'])
    else:
        print("FAIL osprot:", got['osp'], "ops:", got['ops']); ok = False
    # Read-side OS protection over the BRIDGE (9.7.4): a protected listing and
    # a protected get each relay the same 401 + os-protected body a blocked
    # write does — the "missing folder?" 502 (or a phantom empty listing) is
    # exactly the mislabelling this fixes. The mock saw both the UI and the
    # bridge attempt of each (cap), proving the marked block was acked and the
    # stream stayed in sync for the trailing ls "/".
    ls_bres = ls_osp_bp.wait(5)
    get_bres = get_osp_bp.wait(5)
    if (ls_bres and ls_bres.get('http') == 401
            and "os-protected" in str(ls_bres.get('error', ''))
            and get_bres and get_bres.get('http') == 401
            and cap.get('ls_osp') == ["/sys", "/sys"]
            and cap.get('get_osp') == ["/sys/secret.bin", "/sys/secret.bin"]):
        print("PASS osprot-read-bridge: ls & get -> 401 os-protected")
    else:
        print("FAIL osprot-read-bridge:", ls_bres, get_bres,
              cap.get('ls_osp'), cap.get('get_osp')); ok = False
    # A protected PUT: ZXNextRemote (put_plain=0) refuses with the MARKED
    # 'F'+OSP block. UI path: os_protected("put", path) and never a plain
    # put_done(False); bridge path: the same 401 + explanation every other
    # blocked write gets. Both blocks were acked (cap) so the far side
    # stops retrying, and the trailing ls proves the stream stayed in sync.
    if (cap.get('put_osp') == ["/sys/up.bin", "/sys/up2.bin"]
            and not any(p.startswith("/sys") for _okf, p in got['puts'])):
        print("PASS osprot-put: os_protected('put'), marked blocks acked")
    else:
        print("FAIL osprot-put:", got['osp'], got['puts'], cap.get('put_osp'))
        ok = False
    br_res = bp.wait(5)
    if (br_res and br_res.get('http') == 401
            and "os-protected" in str(br_res.get('error', ''))):
        print("PASS osprot-put-bridge: 401 os-protected reply")
    else:
        print("FAIL osprot-put-bridge:", br_res); ok = False
    if got['listing'] and got['listing'][0] == "/":
        print("PASS osprot-sync: stream survived the OSP refusals")
    else:
        print("FAIL osprot-sync:", got['listing']); ok = False
    # /forceexit sends the MARKED quit: the far side is asked to end its
    # application, not merely leave the session. Stopping the server keeps
    # sending the bare 'Q' (covered by the other tests, which all end that
    # way), because a shutdown must never take the operator's app with it.
    if cap.get('quit') == "X":
        print("PASS quitmark: /forceexit sent the marked quit ('Q'+'X')")
    else:
        print("FAIL quitmark:", repr(cap.get('quit'))); ok = False
    # The goodbye linger must answer a <= 5.7.4 dot's post-quit "Bye" with
    # the framed "Later" (unanswered, the dot stared at silence for its
    # full cipxfer timeout before closing - the "Closing.." hang on quit).
    if cap.get('bye_answer') == b"Later":
        print("PASS byeAns : post-quit Bye answered with Later")
    else:
        print("FAIL byeAns :", repr(cap.get('bye_answer'))); ok = False

    # ── unconnected listener must stop promptly on the stop event ──────
    # The pane's stop path skips the 10 s "Q" goodbye grace when no Next
    # is connected (there is nobody to say goodbye to and the command
    # queue is never polled while accepting) and relies on the worker's
    # accept() noticing the stop event within its 1 s poll — the Ctrl-C
    # exit time on an idle listener depends on this staying fast.
    sig2 = RemoteExplorerSignals()
    stop2 = threading.Event()
    t2 = threading.Thread(target=run_remote_listen_server,
                          args=(sig2, queue.Queue(), stop2, PORT + 1),
                          daemon=True)
    t2.start()
    time.sleep(0.3)                       # let it bind and start accepting
    t0 = time.time()
    stop2.set()
    t2.join(timeout=5)
    dt = time.time() - t0
    if not t2.is_alive() and dt < 2.5:
        print(f"PASS idle-stop: unconnected listener exited in {dt:.2f}s")
    else:
        print(f"FAIL idle-stop: alive={t2.is_alive()} after {dt:.2f}s")
        ok = False

    # ── a peer that hangs up must be NAMED, not a silent break ─────────
    # The empty-recv and OSError exits used to break without a word: the
    # session just "blinked reconnecting" and nobody knew who hung up
    # (the N-Go tree-copy report). Close the socket right after the
    # handshake and require the reason line + the disconnected signal.
    sig3 = RemoteExplorerSignals()
    logs3, disc3 = [], []
    sig3.log.connect(logs3.append, Qt.DirectConnection)
    sig3.disconnected.connect(lambda: disc3.append(1), Qt.DirectConnection)
    stop3 = threading.Event()
    t3 = threading.Thread(target=run_remote_listen_server,
                          args=(sig3, queue.Queue(), stop3, PORT + 2),
                          daemon=True)
    t3.start()
    time.sleep(0.3)
    s3 = socket.create_connection(("127.0.0.1", PORT + 2), timeout=5)
    s3.sendall(b"Listen")
    assert rx_payload(s3) == b"Listening"
    s3.close()                            # FIN with no Bye, mid-session
    t3.join(timeout=5)
    stop3.set()
    if (not t3.is_alive() and disc3
            and any("closed the connection" in ln for ln in logs3)):
        print("PASS hangup: peer FIN is named in the log + disconnected")
    else:
        print("FAIL hangup: alive=", t3.is_alive(), "disc=", disc3,
              "logs=", logs3)
        ok = False

    # ── remote .sync5 self-update macro ("update_dot") ─────────────────
    # The blob embeds the version banner the macro insists on, and is big
    # enough (~1.4 KB) that the staging put and the verify pull both span
    # several 512-byte frames.
    upd_blob = b"\x00\x01" * 50 + b"NextSync 5.9.0" + bytes(range(256)) * 5
    upd_file = os.path.join(tmp, "sync5.bin")
    open(upd_file, "wb").write(upd_blob)

    # Happy path (9.7.5: the crc verify): stage put -> 'Y' ident (nobody
    # asked yet) -> 'K' crc of the staged file, compared with zlib.crc32 of
    # the bytes served -> 'U' release -> rm sync5.bak ('F' = missing, must
    # NOT abort) -> the two renames -> the macro's own TARGETED quit — in
    # that exact order, every path fully qualified under the given remote
    # dir, and NO 'G': the file never comes back over the wire. The 'U'
    # comes BEFORE the .bak delete on purpose: a pre-5.9 dot refuses it,
    # and failing there must leave nothing of the user's deleted.
    # dot_update fires once with ok=True; the staging put must never leak
    # a put_done.
    upd_crc = "%08X" % (zlib.crc32(upd_blob) & 0xffffffff)
    upd_bad_blob = upd_blob[:-1] + bytes([upd_blob[-1] ^ 0xFF])
    upd_bad_crc = "%08X" % (zlib.crc32(upd_bad_blob) & 0xffffffff)
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 3, [("update_dot", upd_file, "c:/dot", "5.9.0")],
        "ok", upd_blob)
    want_ops = [('P', "c:/dot/sync5.new"),
                ('Y', ""),
                ('K', "c:/dot/sync5.new"),
                ('U', ""),
                ('X', "c:/dot/sync5.bak"),
                ('V', "c:/dot/sync5\x00c:/dot/sync5.bak"),
                ('V', "c:/dot/sync5.new\x00c:/dot/sync5"),
                ('Q', "")]
    if (ops == want_ops and staged == [("c:/dot/sync5.new", upd_blob)]
            and len(upd) == 1 and upd[0][0] and not puts
            and upd[0][2] == "NextSync"          # the dot's brand titles the toast
            and any(f"verified by CRC-32 {upd_crc} ({len(upd_blob)} bytes)" in ln
                    for ln in logs)):
        print("PASS updot: staged, crc-verified (Y, K, no G), swapped in order, "
              "dot_update(True) once")
    else:
        print("FAIL updot: ops=", ops, "staged=",
              [(p, len(b)) for p, b in staged], "upd=", upd, "puts=", puts,
              "logs=", logs)
        ok = False

    # Verify mismatch: the Next's CRC-32 of the staged copy differs from the
    # digest of what was sent. The macro must clean up the stage (rm
    # sync5.new), never send the 'U' release — the dot's file handle stays
    # untouched — never fall back to a read-back (a DIFFERENT digest is a
    # verdict, not a doubt), and report dot_update(ok=False) naming both
    # digests. The trailing 'Q' is the follow-up ("quit",), not the macro's.
    # 9.8.3: the mock is a 9.9.9 dot, and a dot from 5.9.20 is asked its put
    # block ('Y' + "block2") once the ident probe has named it - at the first
    # Poll the macro leaves free, so here after its cleanup. (A macro that
    # swaps ends the session first: no happy path below shows the question.)
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 4, [("update_dot", upd_file, "c:/dot", "5.9.0"), ("quit",)],
        "ok", upd_bad_blob)
    if (ops == [('P', "c:/dot/sync5.new"), ('Y', ""), ('K', "c:/dot/sync5.new"),
                ('X', "c:/dot/sync5.new"), ('Y', "block2"), ('Q', "")]
            and not any(o in ('U', 'G') for o, _a in ops)
            and len(upd) == 1 and not upd[0][0] and not puts
            and "CRC-32" in upd[0][1] and upd_crc in upd[0][1]
            and upd_bad_crc in upd[0][1]):
        print("PASS updot-corrupt: crc mismatch -> cleanup rm, no 'U', no 'G', "
              "dot_update(False) names both digests")
    else:
        print("FAIL updot-corrupt: ops=", ops, "upd=", upd, "puts=", puts)
        ok = False

    # The read-back path, still the ONLY one for a listener that predates
    # the crc op (a pre-5.9.2 dot: the common case when the dot being
    # updated is old). The 'Y' answer gates it: 'G' pulls the staged copy
    # back and byte-compares, the wire never carries a 'K'.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 30, [("update_dot", upd_file, "c:/dot", "5.9.0")],
        "ok", upd_blob, ident=b'Osync' + bytes([0]) + b'5.8.0')
    if (ops == [('P', "c:/dot/sync5.new"), ('Y', ""), ('G', "c:/dot/sync5.new"),
                ('U', ""), ('X', "c:/dot/sync5.bak"),
                ('V', "c:/dot/sync5\x00c:/dot/sync5.bak"),
                ('V', "c:/dot/sync5.new\x00c:/dot/sync5"), ('Q', "")]
            and len(upd) == 1 and upd[0][0] and not puts
            and any(f"staged copy verified ({len(upd_blob)} bytes)" in ln
                    for ln in logs)
            and not any("CRC-32" in ln for ln in logs)):
        print("PASS updot-old: dot 5.8.0 -> no 'K', 'G' read-back, swapped, "
              "dot_update(True)")
    else:
        print("FAIL updot-old: ops=", ops, "upd=", upd, "puts=", puts,
              "logs=", logs)
        ok = False

    # ...and its mismatch: the read-back differs -> cleanup rm, no 'U', the
    # historical "read back different" wording.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 31, [("update_dot", upd_file, "c:/dot", "5.9.0"), ("quit",)],
        "ok", upd_bad_blob, ident=b'Osync' + bytes([0]) + b'5.8.0')
    if (ops == [('P', "c:/dot/sync5.new"), ('Y', ""), ('G', "c:/dot/sync5.new"),
                ('X', "c:/dot/sync5.new"), ('Q', "")]
            and len(upd) == 1 and not upd[0][0] and not puts
            and "read back different" in upd[0][1]):
        print("PASS updot-oldcorrupt: read-back mismatch -> cleanup rm, no 'U', "
              "dot_update(False)")
    else:
        print("FAIL updot-oldcorrupt: ops=", ops, "upd=", upd, "puts=", puts)
        ok = False

    # A listener that ignores 'Y' altogether (pre-5.8): the ident probe
    # comes back empty, so the gate says "no crc" and the read-back runs.
    # The stray raw Poll the ignored 'Y' leaves behind must not derail the
    # macro (the loop's catch-all idle answer eats it).
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 32, [("update_dot", upd_file, "c:/dot", "5.9.0")],
        "ok", upd_blob, ident=None)
    if (ops == [('P', "c:/dot/sync5.new"), ('Y', ""), ('G', "c:/dot/sync5.new"),
                ('U', ""), ('X', "c:/dot/sync5.bak"),
                ('V', "c:/dot/sync5\x00c:/dot/sync5.bak"),
                ('V', "c:/dot/sync5.new\x00c:/dot/sync5"), ('Q', "")]
            and len(upd) == 1 and upd[0][0] and not puts):
        print("PASS updot-noY: silent 'Y' -> read-back path, swapped, "
              "dot_update(True)")
    else:
        print("FAIL updot-noY: ops=", ops, "upd=", upd, "puts=", puts)
        ok = False

    # 'K' met with a plain 'F' (the staged file did not open for the crc
    # op): no verdict either way, so the macro drops to the read-back —
    # which here serves the right bytes, and the update completes.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 33, [("update_dot", upd_file, "c:/dot", "5.9.0")],
        "ok", upd_blob, k_mode="F")
    if (ops == [('P', "c:/dot/sync5.new"), ('Y', ""), ('K', "c:/dot/sync5.new"),
                ('G', "c:/dot/sync5.new"), ('U', ""), ('X', "c:/dot/sync5.bak"),
                ('V', "c:/dot/sync5\x00c:/dot/sync5.bak"),
                ('V', "c:/dot/sync5.new\x00c:/dot/sync5"), ('Q', "")]
            and len(upd) == 1 and upd[0][0] and not puts
            and any("did not open for the crc op" in ln
                    and "reading the staged copy back instead" in ln
                    for ln in logs)):
        print("PASS updot-kF: 'F' on K -> read-back fallback, swapped, "
              "dot_update(True)")
    else:
        print("FAIL updot-kF: ops=", ops, "upd=", upd, "puts=", puts,
              "logs=", logs)
        ok = False

    # 'K' ignored by a listener whose ident CLAIMED the op (its raw re-poll
    # fails the block parse at once — no wait paid): same fallback.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 34, [("update_dot", upd_file, "c:/dot", "5.9.0")],
        "ok", upd_blob, k_mode="silent")
    if (ops == [('P', "c:/dot/sync5.new"), ('Y', ""), ('K', "c:/dot/sync5.new"),
                ('G', "c:/dot/sync5.new"), ('U', ""), ('X', "c:/dot/sync5.bak"),
                ('V', "c:/dot/sync5\x00c:/dot/sync5.bak"),
                ('V', "c:/dot/sync5.new\x00c:/dot/sync5"), ('Q', "")]
            and len(upd) == 1 and upd[0][0] and not puts
            and any("no answer to the crc op" in ln for ln in logs)):
        print("PASS updot-ksilent: ignored K -> read-back fallback, swapped, "
              "dot_update(True)")
    else:
        print("FAIL updot-ksilent: ops=", ops, "upd=", upd, "puts=", puts,
              "logs=", logs)
        ok = False

    # 'K' refused by the far side's OS protection (the marked 'F'+"OSP"):
    # a definite refusal, not a doubt — cleanup rm (which the same
    # protection may refuse; the macro reports regardless), no 'U', no
    # read-back, and the verdict NAMES the protection.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 35, [("update_dot", upd_file, "c:/dot", "5.9.0"), ("quit",)],
        "ok", upd_blob, k_mode="osp")
    if (ops == [('P', "c:/dot/sync5.new"), ('Y', ""), ('K', "c:/dot/sync5.new"),
                ('X', "c:/dot/sync5.new"), ('Y', "block2"), ('Q', "")]
            and len(upd) == 1 and not upd[0][0] and not puts
            and "OS protection" in upd[0][1]):
        print("PASS updot-kosp: 'F'+OSP on K -> cleanup, no 'U'/'G', verdict "
              "names the OS protection")
    else:
        print("FAIL updot-kosp: ops=", ops, "upd=", upd, "puts=", puts)
        ok = False

    # A well-framed 'O' whose digest is not 8 hex digits proves nothing
    # either way: the read-back fallback, "malformed" named in the log.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 37, [("update_dot", upd_file, "c:/dot", "5.9.0")],
        "ok", upd_blob, k_mode="malformed")
    if (ops == [('P', "c:/dot/sync5.new"), ('Y', ""), ('K', "c:/dot/sync5.new"),
                ('G', "c:/dot/sync5.new"), ('U', ""), ('X', "c:/dot/sync5.bak"),
                ('V', "c:/dot/sync5\x00c:/dot/sync5.bak"),
                ('V', "c:/dot/sync5.new\x00c:/dot/sync5"), ('Q', "")]
            and len(upd) == 1 and upd[0][0] and not puts
            and any("malformed digest from the Next" in ln
                    and "reading the staged copy back instead" in ln
                    for ln in logs)):
        print("PASS updot-kmalformed: malformed digest -> read-back fallback, "
              "swapped, dot_update(True)")
    else:
        print("FAIL updot-kmalformed: ops=", ops, "upd=", upd, "puts=", puts,
              "logs=", logs)
        ok = False

    # Release refused: a pre-5.9 dot answers the 'U' with 'F'. Because the
    # 'U' now runs BEFORE the rm of sync5.bak, failing here must have
    # deleted NOTHING of the user's — no 'X' of sync5.bak may ever have
    # gone out. The macro still cleans up its own stage (rm sync5.new),
    # never attempts a rename, and the session SURVIVES (release failure
    # means not released): the trailing 'Q' is the follow-up ("quit",),
    # served after the macro reported dot_update(ok=False).
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 5, [("update_dot", upd_file, "c:/dot", "5.9.0"), ("quit",)],
        "no_release", upd_blob)
    if (ops == [('P', "c:/dot/sync5.new"), ('Y', ""), ('K', "c:/dot/sync5.new"),
                ('U', ""), ('X', "c:/dot/sync5.new"), ('Y', "block2"), ('Q', "")]
            and ('X', "c:/dot/sync5.bak") not in ops
            and not any(o == 'V' for o, _a in ops)
            and len(upd) == 1 and not upd[0][0] and not puts):
        print("PASS updot-norel: 'U' refused -> cleanup only, no .bak rm, "
              "no 'V', session survives, dot_update(False)")
    else:
        print("FAIL updot-norel: ops=", ops, "upd=", upd, "puts=", puts)
        ok = False

    # Post-'U' discipline: the release succeeded but the FIRST rename was
    # refused ('V' answered 'F'). Nothing moved — sync5 is untouched — but
    # the dot's file handle is gone, so the macro must report ONE
    # dot_update(ok=False) (the "nothing swapped" wording, no mid-swap
    # scare) and end the session itself with a targeted 'Q': the queued
    # follow-up rm must never be served.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 7, [("update_dot", upd_file, "c:/dot", "5.9.0"),
                   ("rm", "/never.txt")],
        "ren1_refuse", upd_blob)
    if (ops == [('P', "c:/dot/sync5.new"), ('Y', ""), ('K', "c:/dot/sync5.new"),
                ('U', ""), ('X', "c:/dot/sync5.bak"),
                ('V', "c:/dot/sync5\x00c:/dot/sync5.bak"), ('Q', "")]
            and ('X', "/never.txt") not in ops
            and len(upd) == 1 and not upd[0][0]
            and "could not rename" in upd[0][1]
            and "may be missing" not in upd[0][1] and not puts):
        print("PASS updot-ren1F: refused ren1 -> dot_update(False) once, "
              "targeted 'Q', no further ops served")
    else:
        print("FAIL updot-ren1F: ops=", ops, "upd=", upd, "puts=", puts)
        ok = False
    if upd and upd[0][2] == "NextSync":
        print("PASS updot-ren1F-brand: the verdict carries the NextSync brand for its toast title")
    else:
        print("FAIL updot-ren1F-brand: upd=", upd); ok = False

    # Session killed mid-macro BEFORE any rename: the mock acks the 'U'
    # then drops the link. The loop never reaches a terminal arm, so the
    # finally block must emit the exactly-once dot_update(False) — with
    # the "nothing swapped" wording, since no 'V' ever went out.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 8, [("update_dot", upd_file, "c:/dot", "5.9.0")],
        "kill_after_u", upd_blob)
    if (ops == [('P', "c:/dot/sync5.new"), ('Y', ""), ('K', "c:/dot/sync5.new"),
                ('U', "")]
            and len(upd) == 1 and not upd[0][0]
            and "may be missing" not in upd[0][1] and not puts):
        print("PASS updot-killU: mid-macro death -> one dot_update(False), "
              "no mid-swap scare")
    else:
        print("FAIL updot-killU: ops=", ops, "upd=", upd, "puts=", puts)
        ok = False
    if upd and upd[0][2] == "NextSync":
        print("PASS updot-killU-brand: the verdict carries the NextSync brand for its toast title")
    else:
        print("FAIL updot-killU-brand: upd=", upd); ok = False

    # Session killed mid-SWAP: the mock acks the first rename then drops
    # the link. The finally block owes the one dot_update(False) and it
    # must carry the mid-swap recovery wording (a 'V' HAD been sent, so
    # the card's state is unknown and .bak is the way back).
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 9, [("update_dot", upd_file, "c:/dot", "5.9.0")],
        "kill_after_ren1", upd_blob)
    if (ops == [('P', "c:/dot/sync5.new"), ('Y', ""), ('K', "c:/dot/sync5.new"),
                ('U', ""), ('X', "c:/dot/sync5.bak"),
                ('V', "c:/dot/sync5\x00c:/dot/sync5.bak")]
            and len(upd) == 1 and not upd[0][0]
            and "may be missing" in upd[0][1] and not puts):
        print("PASS updot-killV: mid-swap death -> one dot_update(False) "
              "with the recovery wording")
    else:
        print("FAIL updot-killV: ops=", ops, "upd=", upd, "puts=", puts)
        ok = False

    # Banner refusal: a local file without the expected "NextSync <ver>"
    # banner is the wrong (or stale) build — refuse before a single byte
    # moves. The only wire op is the follow-up quit's 'Q'.
    nb_file = os.path.join(tmp, "not-sync5.bin")
    open(nb_file, "wb").write(b"something else entirely")
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 6, [("update_dot", nb_file, "c:/dot", "5.9.0"), ("quit",)],
        "ok", upd_blob)
    if (ops == [('Q', "")] and not staged
            and len(upd) == 1 and not upd[0][0] and not puts):
        print("PASS updot-banner: refused locally, nothing sent for the job")
    else:
        print("FAIL updot-banner: ops=", ops, "staged=",
              [(p, len(b)) for p, b in staged], "upd=", upd, "puts=", puts)
        ok = False

    # ZXNR flavor: the generalized macro updates a ZX Next Remote .nex.
    # cmd = ("update_dot", local, dir, ver, base_file, brand, marked_exit):
    # every step path derives from the BASE file name, the brand + version
    # are verified as SEPARATE substrings (ZXNR's title and version
    # literals sit apart in the binary), the 'U' release is answered 'O',
    # and the macro's final quit is the MARKED one ('Q'+'X') — the .nex
    # saves its settings and soft-resets the Next into NextZXOS, where the
    # swapped build relaunches. A ZXNR 1.0.8 listener answers 'K', so the
    # verify is the crc one.
    zx_blob = (b"Next\x00" + bytes(range(256)) * 5
               + b"ZXNextRemote\x00" + b"9.9.9\x00tail")
    zx_file = os.path.join(tmp, "zxnextremote-n2n.nex")
    open(zx_file, "wb").write(zx_blob)
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 10, [("update_dot", zx_file, "c:/apps", "9.9.9",
                     "zxnextremote-n2n.nex", "ZXNextRemote", True)],
        "ok", zx_blob, ident=b'On2n' + bytes([0]) + b'1.0.8')
    zb = "c:/apps/zxnextremote-n2n.nex"
    if (ops == [('P', zb + ".new"), ('Y', ""), ('K', zb + ".new"), ('U', ""),
                ('X', zb + ".bak"), ('V', zb + "\x00" + zb + ".bak"),
                ('V', zb + ".new\x00" + zb), ('Q', "X")]
            and staged == [(zb + ".new", zx_blob)]
            and len(upd) == 1 and upd[0][0]
            and "soft-reset" in upd[0][1] and not puts
            and upd[0][2] == "ZXNextRemote"):    # its own brand, its own toast title
        print("PASS updot-zxnr: .nex-base paths, crc verify, 'U' ok, marked "
              "quit ('Q'+'X'), dot_update(True) once")
    else:
        print("FAIL updot-zxnr: ops=", ops, "upd=", upd, "puts=", puts)
        ok = False

    # 9.7.72: the staging put tells a 1.13.0+ Listener the build's size,
    # from the ident the session already holds (asked here by 'version';
    # the widget asks it on every connect). Everything else is unchanged.
    del UPDATE_PUTS_RAW[:]
    ops, staged, upd, puts, logs = run_update_scenario(
        _free_port(), [("version",),
            ("update_dot", zx_file, "c:/apps", "9.9.9",
             "zxnextremote-n2n.nex", "ZXNextRemote", True)],
        "ok", zx_blob, ident=b'On2n' + bytes([0]) + b'1.13.0')
    if (ops == [('Y', ""), ('P', zb + ".new"), ('K', zb + ".new"), ('U', ""),
                ('X', zb + ".bak"), ('V', zb + "\x00" + zb + ".bak"),
                ('V', zb + ".new\x00" + zb), ('Q', "X")]
            and UPDATE_PUTS_RAW == [zb + ".new\x00%08X" % len(zx_blob)]
            and staged == [(zb + ".new", zx_blob)]
            and len(upd) == 1 and upd[0][0] and not puts):
        print("PASS updot-zxnr-size: a 1.13.0 Listener's staging put "
              "carries the build's size")
    else:
        print("FAIL updot-zxnr-size: ops=", ops, "raw=", UPDATE_PUTS_RAW,
              "upd=", upd)
        ok = False

    # ...a ZXNR 1.0.7 listener predates the crc op: the read-back path,
    # everything else identical (marked quit included).
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 36, [("update_dot", zx_file, "c:/apps", "9.9.9",
                     "zxnextremote-n2n.nex", "ZXNextRemote", True)],
        "ok", zx_blob, ident=b'Ohttpbridge' + bytes([0]) + b'1.0.7')
    if (ops == [('P', zb + ".new"), ('Y', ""), ('G', zb + ".new"), ('U', ""),
                ('X', zb + ".bak"), ('V', zb + "\x00" + zb + ".bak"),
                ('V', zb + ".new\x00" + zb), ('Q', "X")]
            and len(upd) == 1 and upd[0][0] and not puts):
        print("PASS updot-zxnrold: ZXNR 1.0.7 -> read-back verify, marked quit, "
              "dot_update(True)")
    else:
        print("FAIL updot-zxnrold: ops=", ops, "upd=", upd, "puts=", puts)
        ok = False

    # ...and a first rename the far side's OS PROTECTION refuses (the
    # marked 'F'+"OSP" — ZXNR protects apps/, dot/, sys/ by default):
    # nothing moved, but the verdict must NAME the protection, or the user
    # hunts a phantom SD error. Post-'U' discipline still ends the session
    # with a targeted quit — PLAIN 'Q', failure quits are never marked.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 11, [("update_dot", zx_file, "c:/apps", "9.9.9",
                     "zxnextremote-n2n.nex", "ZXNextRemote", True)],
        "ren1_osp", zx_blob, ident=b'On2n' + bytes([0]) + b'1.0.8')
    if (ops[-2:] == [('V', zb + "\x00" + zb + ".bak"), ('Q', "")]
            and len(upd) == 1 and not upd[0][0]
            and "OS protection" in upd[0][1]
            and "may be missing" not in upd[0][1] and not puts):
        print("PASS updot-osp: ren1 'F'+OSP -> dot_update(False) names the "
              "OS protection, plain targeted 'Q'")
    else:
        print("FAIL updot-osp: ops=", ops, "upd=", upd, "puts=", puts)
        ok = False
    if upd and upd[0][2] == "ZXNextRemote":
        print("PASS updot-osp-brand: the verdict carries the ZXNextRemote brand for its toast title")
    else:
        print("FAIL updot-osp-brand: upd=", upd); ok = False

    # ── deploypak.txt extras of a ZXNR package update (9.7.6) ─────────
    # cmd[7] carries the read_deploypak plan: the extras go FIRST (the swap
    # ends the session), each put is 'K'-checked against the bytes served
    # (a listener predating the op, or a 'K' with no verdict, gets the 'G'
    # read-back), a different digest re-sends the file up to
    # RE_UPD_EXTRA_RETRIES times, then the corrupted copy is deleted and
    # the update fails naming the file - with nothing staged and the
    # session still up. The mock refuses any unexpected op ('F'), so the
    # exact wire order below is the contract.
    pak_dir = os.path.join(tmp, "pak")
    os.makedirs(os.path.join(pak_dir, "data", "sub"), exist_ok=True)
    menu_b = bytes(range(256)) * 3 + b"MENU"          # multi-packet (> 512)
    a_b = b"A" * 300
    b_b = b"B" * 40
    menu_f = os.path.join(pak_dir, "menu.nxi"); open(menu_f, "wb").write(menu_b)
    a_f = os.path.join(pak_dir, "data", "a.bin"); open(a_f, "wb").write(a_b)
    b_f = os.path.join(pak_dir, "data", "sub", "b.bin"); open(b_f, "wb").write(b_b)
    plan = [("put", menu_f, "menu.nxi"), ("mkdir", "data"),
            ("put", a_f, "data/a.bin"), ("mkdir", "data/sub"),
            ("put", b_f, "data/sub/b.bin")]
    pak_cmd = ("update_dot", zx_file, "c:/apps", "9.9.9",
               "zxnextremote-n2n.nex", "ZXNextRemote", True, plan)
    zxnr108 = b'On2n' + bytes([0]) + b'1.0.8'
    zxnr107 = b'Ohttpbridge' + bytes([0]) + b'1.0.7'
    ext = {"menu": "c:/apps/menu.nxi", "a": "c:/apps/data/a.bin",
           "b": "c:/apps/data/sub/b.bin"}
    swap_tail = [('P', zb + ".new"), ('K', zb + ".new"), ('U', ""),
                 ('X', zb + ".bak"), ('V', zb + "\x00" + zb + ".bak"),
                 ('V', zb + ".new\x00" + zb), ('Q', "X")]

    # Happy path: put+K per file (the 'Y' ident probe rides the FIRST
    # verify), mkdir per folder, then the unchanged staging/swap tail. The
    # extras' bytes land verbatim, dot_update(True) exactly once, no stray
    # put_done, and the log tells the story (manifest line, per-file
    # progress, the "all on the card" hand-over).
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 40, [pak_cmd], "ok", zx_blob, ident=zxnr108)
    want_ops = [('P', ext["menu"]), ('Y', ""), ('K', ext["menu"]),
                ('M', "c:/apps/data"), ('P', ext["a"]), ('K', ext["a"]),
                ('M', "c:/apps/data/sub"), ('P', ext["b"]), ('K', ext["b"])
                ] + swap_tail
    if (ops == want_ops
            and staged == [(ext["menu"], menu_b), (ext["a"], a_b),
                           (ext["b"], b_b), (zb + ".new", zx_blob)]
            and len(upd) == 1 and upd[0][0] and not puts
            and any("deploypak.txt lists 3 file(s) and 2 folder(s)" in l for l in logs)
            and any("file 1 of 3: " + ext["menu"] in l for l in logs)
            and any("file 3 of 3: " + ext["b"] in l for l in logs)
            and any("all 3 deploypak.txt file(s) are on the card" in l for l in logs)):
        print("PASS pak-ok: extras first (P+K each, M per folder), then the swap; "
              "bytes verbatim, dot_update(True) once, no put_done")
    else:
        print("FAIL pak-ok: ops=", ops, "staged=", [(p, len(b)) for p, b in staged],
              "upd=", upd, "puts=", puts, "logs=", logs); ok = False

    # A 'K' that disagrees ONCE: the file goes again (P, K), then on; the
    # retry is logged, the outcome is the happy one.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 41, [pak_cmd], "ok", zx_blob, ident=zxnr108,
        pak={'k_bad': {ext["a"]: 1}})
    if (ops == [('P', ext["menu"]), ('Y', ""), ('K', ext["menu"]),
                ('M', "c:/apps/data"), ('P', ext["a"]), ('K', ext["a"]),
                ('P', ext["a"]), ('K', ext["a"]),
                ('M', "c:/apps/data/sub"), ('P', ext["b"]), ('K', ext["b"])
                ] + swap_tail
            and len(upd) == 1 and upd[0][0] and not puts
            and any("did not arrive intact" in l and "retry 1 of 3" in l for l in logs)
            and not any("retry 2 of 3" in l for l in logs)):
        print("PASS pak-retry: one bad digest -> the file is sent again, then the update goes on")
    else:
        print("FAIL pak-retry: ops=", ops, "upd=", upd, "logs=", logs); ok = False

    # A 'K' that ALWAYS disagrees: 1 + RE_UPD_EXTRA_RETRIES sends, then the
    # corrupted copy is deleted ('X') and the update fails NAMING the file,
    # the attempts, and how many manifest files already landed. Nothing was
    # staged (no .new on the wire), the handle was never released, so the
    # session stays up: the queued "quit" is served next (plain 'Q').
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 42, [pak_cmd, ("quit",)], "ok", zx_blob, ident=zxnr108,
        pak={'k_bad': {ext["a"]: -1}})
    n_try = zxnu_workers.RE_UPD_EXTRA_RETRIES + 1
    if (ops == [('P', ext["menu"]), ('Y', ""), ('K', ext["menu"]),
                ('M', "c:/apps/data")]
                + [('P', ext["a"]), ('K', ext["a"])] * n_try
                + [('X', ext["a"]), ('Q', "")]
            and all(p != zb + ".new" for p, _ in staged)
            and len(upd) == 1 and not upd[0][0]
            and ext["a"] in upd[0][1] and "deploypak.txt" in upd[0][1]
            and f"{n_try} attempts" in upd[0][1]
            and "copy left on the Next was deleted" in upd[0][1]
            and "1 of the 3 file(s)" in upd[0][1]
            and "Nothing was swapped" in upd[0][1] and not puts):
        print(f"PASS pak-giveup: {n_try} bad digests -> X the extra, dot_update(False) "
              "names file/attempts/landed count, session stays up")
    else:
        print("FAIL pak-giveup: ops=", ops, "upd=", upd, "puts=", puts); ok = False

    # A plain mkdir 'F' cannot be told from "exists": the worker lists the
    # folder - a listing (even empty) means it is there and the update goes
    # on; a plain 'F' on the listing too fails the update naming the
    # folder; the marked 'F'+OSP on the mkdir itself is fatal at once.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 43, [pak_cmd], "ok", zx_blob, ident=zxnr108,
        pak={'mkdir': 'F', 'ls': 'DE'})
    if (ops == [('P', ext["menu"]), ('Y', ""), ('K', ext["menu"]),
                ('M', "c:/apps/data"), ('L', "c:/apps/data"),
                ('P', ext["a"]), ('K', ext["a"]),
                ('M', "c:/apps/data/sub"), ('L', "c:/apps/data/sub"),
                ('P', ext["b"]), ('K', ext["b"])] + swap_tail
            and len(upd) == 1 and upd[0][0] and not puts):
        print("PASS pak-mkdir-exists: mkdir 'F' + a listing -> the folder exists, carry on")
    else:
        print("FAIL pak-mkdir-exists: ops=", ops, "upd=", upd); ok = False
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 44, [pak_cmd, ("quit",)], "ok", zx_blob, ident=zxnr108,
        pak={'mkdir': 'F', 'ls': 'F'})
    if (ops == [('P', ext["menu"]), ('Y', ""), ('K', ext["menu"]),
                ('M', "c:/apps/data"), ('L', "c:/apps/data"), ('Q', "")]
            and len(upd) == 1 and not upd[0][0]
            and "could not create c:/apps/data" in upd[0][1]
            and "1 of the 3 file(s)" in upd[0][1] and not puts):
        print("PASS pak-mkdir-fail: mkdir 'F' + listing 'F' -> the update fails naming the folder")
    else:
        print("FAIL pak-mkdir-fail: ops=", ops, "upd=", upd); ok = False
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 45, [pak_cmd, ("quit",)], "ok", zx_blob, ident=zxnr108,
        pak={'mkdir': 'FOSP'})
    if (ops == [('P', ext["menu"]), ('Y', ""), ('K', ext["menu"]),
                ('M', "c:/apps/data"), ('Q', "")]
            and len(upd) == 1 and not upd[0][0]
            and "OS protection" in upd[0][1] and "c:/apps/data" in upd[0][1]
            and not puts):
        print("PASS pak-mkdir-osp: the marked mkdir refusal fails at once, naming the protection")
    else:
        print("FAIL pak-mkdir-osp: ops=", ops, "upd=", upd); ok = False

    # A put the Next refuses with a plain 'F' is sent again (transient);
    # refused every time it fails after the retries; the marked 'F'+OSP
    # refusal never retries.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 46, [pak_cmd], "ok", zx_blob, ident=zxnr108,
        pak={'p_refuse': {ext["menu"]: 1}})
    if (ops == [('P', ext["menu"]), ('P', ext["menu"]), ('Y', ""),
                ('K', ext["menu"]), ('M', "c:/apps/data"), ('P', ext["a"]),
                ('K', ext["a"]), ('M', "c:/apps/data/sub"), ('P', ext["b"]),
                ('K', ext["b"])] + swap_tail
            and len(upd) == 1 and upd[0][0] and not puts
            and any("the Next refused " + ext["menu"] in l and "retry 1 of 3" in l
                    for l in logs)
            and not any("did not arrive intact" in l for l in logs)):
        print("PASS pak-put-retry: a refused put is sent again (said so), then the update goes on")
    else:
        print("FAIL pak-put-retry: ops=", ops, "upd=", upd, "logs=", logs); ok = False
    # ...refused every time: after the retries whatever the Next kept of it
    # is deleted (the dot creates the target before pulling), then failure.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 47, [pak_cmd, ("quit",)], "ok", zx_blob, ident=zxnr108,
        pak={'p_refuse': {ext["menu"]: 99}})
    if (ops == [('P', ext["menu"])] * n_try + [('X', ext["menu"]), ('Q', "")]
            and staged == [] and len(upd) == 1 and not upd[0][0]
            and f"refused it {n_try} times" in upd[0][1]
            and "copy left on the Next was deleted" in upd[0][1]
            and "0 of the 3 file(s)" in upd[0][1] and not puts):
        print("PASS pak-put-fail: a put refused every time -> X, failure after the retries, nothing staged")
    else:
        print("FAIL pak-put-fail: ops=", ops, "upd=", upd); ok = False
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 48, [pak_cmd, ("quit",)], "ok", zx_blob, ident=zxnr108,
        pak={'p_osp': {ext["a"]}})
    if (ops == [('P', ext["menu"]), ('Y', ""), ('K', ext["menu"]),
                ('M', "c:/apps/data"), ('P', ext["a"]), ('Q', "")]
            and len(upd) == 1 and not upd[0][0]
            and "OS protection refused writing" in upd[0][1]
            and ext["a"] in upd[0][1] and "1 of the 3 file(s)" in upd[0][1]
            and not puts):
        print("PASS pak-put-osp: the marked put refusal fails at once, no retry")
    else:
        print("FAIL pak-put-osp: ops=", ops, "upd=", upd); ok = False
    if upd and upd[0][2] == "ZXNextRemote":
        print("PASS pak-put-osp-brand: the verdict carries the ZXNextRemote brand for its toast title")
    else:
        print("FAIL pak-put-osp-brand: upd=", upd); ok = False

    # A ZXNR 1.0.7 listener predates the crc op: every extra is READ BACK
    # ('G') and byte-compared instead - never shipped unverified - and the
    # build's own verify is the read-back too.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 49, [pak_cmd], "ok", zx_blob, ident=zxnr107)
    if (ops == [('P', ext["menu"]), ('Y', ""), ('G', ext["menu"]),
                ('M', "c:/apps/data"), ('P', ext["a"]), ('G', ext["a"]),
                ('M', "c:/apps/data/sub"), ('P', ext["b"]), ('G', ext["b"]),
                ('P', zb + ".new"), ('G', zb + ".new"), ('U', ""),
                ('X', zb + ".bak"), ('V', zb + "\x00" + zb + ".bak"),
                ('V', zb + ".new\x00" + zb), ('Q', "X")]
            and len(upd) == 1 and upd[0][0] and not puts):
        print("PASS pak-readback: a pre-crc listener -> every extra read back and compared")
    else:
        print("FAIL pak-readback: ops=", ops, "upd=", upd); ok = False
    # ...and a corrupted read-back is retried like a bad digest.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 50, [pak_cmd], "ok", zx_blob, ident=zxnr107,
        pak={'k_bad': {ext["b"]: 1}})
    if (ops[6:12] == [('M', "c:/apps/data/sub"), ('P', ext["b"]), ('G', ext["b"]),
                      ('P', ext["b"]), ('G', ext["b"]), ('P', zb + ".new")]
            and len(upd) == 1 and upd[0][0] and not puts
            and any("retry 1 of 3" in l for l in logs)):
        print("PASS pak-readback-retry: a read-back that differs re-sends the file")
    else:
        print("FAIL pak-readback-retry: ops=", ops, "upd=", upd, "logs=", logs); ok = False

    # A crc-capable listener that stays SILENT on one extra's 'K' (no
    # verdict): the read-back decides, the update goes on.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 51, [pak_cmd], "ok", zx_blob, ident=zxnr108,
        pak={'k_silent': {ext["menu"]}})
    if (ops[:4] == [('P', ext["menu"]), ('Y', ""), ('K', ext["menu"]),
                    ('G', ext["menu"])]
            and ops[4:] == [('M', "c:/apps/data"), ('P', ext["a"]), ('K', ext["a"]),
                            ('M', "c:/apps/data/sub"), ('P', ext["b"]),
                            ('K', ext["b"])] + swap_tail
            and len(upd) == 1 and upd[0][0] and not puts):
        print("PASS pak-k-silent: no crc verdict -> the read-back decides")
    else:
        print("FAIL pak-k-silent: ops=", ops, "upd=", upd); ok = False

    # A plan naming a local file that is not there refuses BEFORE a byte
    # moves - nothing on the wire but the queued quit.
    bad_plan = [("put", os.path.join(pak_dir, "gone.nxi"), "gone.nxi")]
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 52, [pak_cmd[:7] + (bad_plan,), ("quit",)], "ok", zx_blob,
        ident=zxnr108)
    if (ops == [('Q', "")] and staged == [] and len(upd) == 1 and not upd[0][0]
            and "gone.nxi" in upd[0][1] and "nothing was sent" in upd[0][1]
            and not puts):
        print("PASS pak-missing: a missing extra refuses with nothing sent")
    else:
        print("FAIL pak-missing: ops=", ops, "upd=", upd); ok = False

    # A composed remote path over RE_MAX_REMOTE_PATH bytes (the dot's
    # command buffer truncates longer ones) refuses with nothing sent.
    long_plan = [("put", menu_f, "d/" * 130 + "menu.nxi")]
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 53, [pak_cmd[:7] + (long_plan,), ("quit",)], "ok", zx_blob,
        ident=zxnr108)
    if (ops == [('Q', "")] and staged == [] and len(upd) == 1 and not upd[0][0]
            and "longer than the 254 bytes" in upd[0][1]
            and "nothing was sent" in upd[0][1] and not puts):
        print("PASS pak-longpath: a remote path over 254 bytes refuses with nothing sent")
    else:
        print("FAIL pak-longpath: ops=", ops, "upd=", upd); ok = False

    # The link drops while an extra is in flight: the finally block owes the
    # exactly-once verdict, in the extras wording (the file may be cut
    # short, N already replaced, nothing swapped) - never the mid-swap one.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 54, [pak_cmd], "ok", zx_blob, ident=zxnr108,
        pak={'kill_at': ext["a"]})
    if (ops == [('P', ext["menu"]), ('Y', ""), ('K', ext["menu"]),
                ('M', "c:/apps/data"), ('P', ext["a"])]
            and len(upd) == 1 and not upd[0][0]
            and "session ended while sending " + ext["a"] in upd[0][1]
            and "1 of the 3 file(s)" in upd[0][1]
            and "Nothing was swapped" in upd[0][1]
            and "mid-swap" not in upd[0][1] and ".bak" not in upd[0][1]
            and not puts):
        print("PASS pak-death: link lost mid-extras -> one verdict in the extras wording")
    else:
        print("FAIL pak-death: ops=", ops, "upd=", upd, "puts=", puts); ok = False
    if upd and upd[0][2] == "ZXNextRemote":
        print("PASS pak-death-brand: the verdict carries the ZXNextRemote brand for its toast title")
    else:
        print("FAIL pak-death-brand: upd=", upd); ok = False

    # A dot-flavor job without cmd[7] (every pre-9.7.6 caller) is untouched:
    # the exact sequences above already pin it; here the 7-tuple ZXNR shape
    # with an EMPTY plan behaves like no plan at all.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 55, [pak_cmd[:7] + ([],)], "ok", zx_blob, ident=zxnr108)
    if (ops == [('P', zb + ".new"), ('Y', "")] + swap_tail[1:]
            and len(upd) == 1 and upd[0][0] and not puts):
        print("PASS pak-empty: an empty plan is the plain update")
    else:
        print("FAIL pak-empty: ops=", ops, "upd=", upd); ok = False

    # ── the other flavor's build alongside (9.7.7) ──────────────────────
    # A ("sibling", local, rel) step: the OTHER flavor's .nex, sent FIRST
    # under its canonical name so both builds on the card stay in step —
    # a put like any companion (crc-checked, retried, deleted when the
    # retries run out), but held to the staged build's brand + version
    # check before a byte moves, counted apart from the manifest's files,
    # and named apart in every verdict.
    sib_blob = (b"Next\x00" + bytes(range(256)) * 4
                + b"ZXNextRemote\x00" + b"9.9.9\x00sib")
    sib_file = os.path.join(pak_dir, "zxnextremote-httpbridge.nex")
    open(sib_file, "wb").write(sib_blob)
    sib = "c:/apps/zxnextremote-httpbridge.nex"
    sib_step = ("sibling", sib_file, "zxnextremote-httpbridge.nex")
    sib_cmd = pak_cmd[:7] + ([sib_step] + plan,)
    sib_head = [('P', sib), ('Y', ""), ('K', sib)]
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 60, [sib_cmd], "ok", zx_blob, ident=zxnr108)
    if (ops == sib_head + [('P', ext["menu"]), ('K', ext["menu"]),
                           ('M', "c:/apps/data"), ('P', ext["a"]), ('K', ext["a"]),
                           ('M', "c:/apps/data/sub"), ('P', ext["b"]), ('K', ext["b"])
                           ] + swap_tail
            and staged[0] == (sib, sib_blob) and staged[-1] == (zb + ".new", zx_blob)
            and len(upd) == 1 and upd[0][0] and not puts
            and any("sending the other flavor's build " + sib in l for l in logs)
            and any("deploypak.txt lists 3 file(s) and 2 folder(s)" in l for l in logs)
            and any("file 1 of 3: " + ext["menu"] in l for l in logs)):
        print("PASS sib-ok: the other flavor's build goes first (P+K), then the manifest, then the swap")
    else:
        print("FAIL sib-ok: ops=", ops, "upd=", upd, "logs=", logs); ok = False

    # A sibling alone (no manifest): no deploypak.txt lines in the log at
    # all — not "lists 0 file(s)", not "all 0 ... are on the card".
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 61, [pak_cmd[:7] + ([sib_step],)], "ok", zx_blob, ident=zxnr108)
    if (ops == sib_head + swap_tail and len(upd) == 1 and upd[0][0] and not puts
            and not any("deploypak.txt" in l for l in logs)):
        print("PASS sib-only: a sibling without a manifest — no deploypak.txt lines")
    else:
        print("FAIL sib-only: ops=", ops, "upd=", upd, "logs=", logs); ok = False

    # A stale / wrong sibling (no brand+version in the blob) and a missing
    # one both refuse before a byte moves.
    stale_file = os.path.join(pak_dir, "stale.nex")
    open(stale_file, "wb").write(b"not a zxnr build at all " * 20)
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 62, [pak_cmd[:7] + ([("sibling", stale_file, "zxnextremote-httpbridge.nex")],),
                    ("quit",)], "ok", zx_blob, ident=zxnr108)
    if (ops == [('Q', "")] and staged == [] and len(upd) == 1 and not upd[0][0]
            and stale_file in upd[0][1] and "does not look like a ZXNextRemote 9.9.9 build" in upd[0][1]
            and not puts):
        print("PASS sib-stale: a sibling without the brand+version refuses, nothing sent")
    else:
        print("FAIL sib-stale: ops=", ops, "upd=", upd); ok = False
    if upd and upd[0][2] == "ZXNextRemote":
        print("PASS sib-stale-brand: the verdict carries the ZXNextRemote brand for its toast title")
    else:
        print("FAIL sib-stale-brand: upd=", upd); ok = False
    gone = os.path.join(pak_dir, "zxnextremote-gone.nex")
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 63, [pak_cmd[:7] + ([("sibling", gone, "zxnextremote-httpbridge.nex")],),
                    ("quit",)], "ok", zx_blob, ident=zxnr108)
    if (ops == [('Q', "")] and staged == [] and len(upd) == 1 and not upd[0][0]
            and gone in upd[0][1] and "other flavor's build is not there" in upd[0][1]
            and "nothing was sent" in upd[0][1] and not puts):
        print("PASS sib-missing: a missing sibling refuses, nothing sent")
    else:
        print("FAIL sib-missing: ops=", ops, "upd=", upd); ok = False

    # The sibling is crc-checked and re-sent like any companion...
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 64, [sib_cmd], "ok", zx_blob, ident=zxnr108,
        pak={'k_bad': {sib: 1}})
    if (ops[:5] == [('P', sib), ('Y', ""), ('K', sib), ('P', sib), ('K', sib)]
            and ops[5:7] == [('P', ext["menu"]), ('K', ext["menu"])]
            and len(upd) == 1 and upd[0][0] and not puts
            and any(sib + " did not arrive intact" in l and "retry 1 of 3" in l for l in logs)):
        print("PASS sib-retry: a bad digest on the sibling re-sends it")
    else:
        print("FAIL sib-retry: ops=", ops, "upd=", upd, "logs=", logs); ok = False
    # ...a pre-crc listener reads it back...
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 65, [sib_cmd], "ok", zx_blob, ident=zxnr107)
    if (ops[:3] == [('P', sib), ('Y', ""), ('G', sib)]
            and ops[-7:] == [('P', zb + ".new"), ('G', zb + ".new"), ('U', ""),
                             ('X', zb + ".bak"), ('V', zb + "\x00" + zb + ".bak"),
                             ('V', zb + ".new\x00" + zb), ('Q', "X")]
            and len(upd) == 1 and upd[0][0] and not puts):
        print("PASS sib-readback: a pre-crc listener reads the sibling back")
    else:
        print("FAIL sib-readback: ops=", ops, "upd=", upd); ok = False
    # ...and a refusal names it as the other flavor's build, not a manifest
    # file, with nothing swapped and nothing else touched.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 66, [sib_cmd, ("quit",)], "ok", zx_blob, ident=zxnr108,
        pak={'p_osp': {sib}})
    if (ops == [('P', sib), ('Q', "")] and staged == []
            and len(upd) == 1 and not upd[0][0]
            and "other flavor's build " + sib in upd[0][1]
            and "OS protection refused writing" in upd[0][1]
            and "Nothing was swapped" in upd[0][1]
            and "deploypak.txt" not in upd[0][1] and not puts):
        print("PASS sib-fail: a refused sibling fails naming the other flavor's build")
    else:
        print("FAIL sib-fail: ops=", ops, "upd=", upd); ok = False

    # Every verdict after the sibling landed says so: a refused swap...
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 67, [sib_cmd], "ren1_refuse", zx_blob, ident=zxnr108)
    if (len(upd) == 1 and not upd[0][0]
            and "3 of the 3 deploypak.txt file(s) had already been replaced" in upd[0][1]
            and "The other flavor's build " + sib + " had already been replaced on the card too" in upd[0][1]
            and not puts):
        print("PASS sib-note: a refused swap after the sibling landed names it too")
    else:
        print("FAIL sib-note: upd=", upd); ok = False
    # ...a manifest file refused after it...
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 68, [sib_cmd, ("quit",)], "ok", zx_blob, ident=zxnr108,
        pak={'p_osp': {ext["menu"]}})
    if (ops == sib_head + [('P', ext["menu"]), ('Q', "")]
            and len(upd) == 1 and not upd[0][0]
            and "0 of the 3 file(s)" in upd[0][1]
            and "The other flavor's build " + sib + " had already been replaced on the card too" in upd[0][1]
            and not puts):
        print("PASS sib-note-pak: a refused manifest file after the sibling landed names it too")
    else:
        print("FAIL sib-note-pak: ops=", ops, "upd=", upd); ok = False
    # ...and a link lost while the sibling itself is in flight.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 69, [sib_cmd], "ok", zx_blob, ident=zxnr108,
        pak={'kill_at': sib})
    if (ops == [('P', sib)] and len(upd) == 1 and not upd[0][0]
            and "session ended while sending the other flavor's build " + sib in upd[0][1]
            and "Nothing was swapped" in upd[0][1] and not puts):
        print("PASS sib-death: link lost on the sibling -> its own verdict")
    else:
        print("FAIL sib-death: ops=", ops, "upd=", upd); ok = False

    # A sibling-only package (no manifest) dying after the sibling landed,
    # before the staging Poll: the verdict names the sibling, never "all 0
    # deploypak.txt file(s)".
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 70, [pak_cmd[:7] + ([sib_step],)], "ok", zx_blob, ident=zxnr108,
        pak={'kill_after_k': sib})
    if (ops == sib_head and len(upd) == 1 and not upd[0][0]
            and "after the other flavor's build " + sib + " had been replaced" in upd[0][1]
            and "deploypak.txt" not in upd[0][1]
            and "Nothing was swapped" in upd[0][1] and not puts):
        print("PASS sib-death-all: link lost after the lone sibling landed -> its own verdict")
    else:
        print("FAIL sib-death-all: ops=", ops, "upd=", upd); ok = False

    # A companion whose name IS the build being swapped (the other flavor's
    # canonical name typed as the target): refused before a byte moves —
    # the sibling would otherwise be put, renamed aside and overwritten by
    # itself, and reported as a success. Since 9.7.49 the typed-vs-local
    # rule meets the TYPED-other-flavor form first (see zxnt-typed-other
    # below), so this pins the clash check on the plan it alone still
    # covers: one that lists the staged build itself as a companion (the
    # local file IS the httpbridge build here, so the banner and the
    # typed-vs-local rule both pass).
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 71, [("update_dot", sib_file, "c:/apps", "9.9.9",
                     "zxnextremote-httpbridge.nex", "ZXNextRemote", True,
                     [("sibling", sib_file, "zxnextremote-httpbridge.nex")]),
                    ("quit",)], "ok", sib_blob, ident=zxnr108)
    if (ops == [('Q', "")] and staged == [] and len(upd) == 1 and not upd[0][0]
            and "both a file sent alongside and the build being swapped" in upd[0][1]
            and "c:/apps/zxnextremote-httpbridge.nex" in upd[0][1] and not puts):
        print("PASS sib-clash: a companion named like the swap target refuses, nothing sent")
    else:
        print("FAIL sib-clash: ops=", ops, "upd=", upd); ok = False

    # The existence check after a mkdir 'F' met with the marked 'F'+OSP on
    # the listing: the update fails naming the protection.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 56, [pak_cmd, ("quit",)], "ok", zx_blob, ident=zxnr108,
        pak={'mkdir': 'F', 'ls': 'FOSP'})
    if (ops == [('P', ext["menu"]), ('Y', ""), ('K', ext["menu"]),
                ('M', "c:/apps/data"), ('L', "c:/apps/data"), ('Q', "")]
            and len(upd) == 1 and not upd[0][0]
            and "OS protection refused creating c:/apps/data" in upd[0][1]
            and not puts):
        print("PASS pak-lscheck-osp: mkdir 'F' + listing 'F'+OSP -> fails naming the protection")
    else:
        print("FAIL pak-lscheck-osp: ops=", ops, "upd=", upd); ok = False

    # ── the third flavor: ZX Next Transfer, "zxnt" (9.7.49) ─────────────
    # ZXNR 1.6.0 adds zxnextremote-zxnt.nex: the n2n binary with a landing
    # screen, ident "zxnt", title banner "ZXNextTransfer" where the other
    # two read "ZXNextRemote". The worker's banner check is PER FILE, by
    # the .nex's canonical name - for the staged blob and for every
    # ("sibling", …) step - never the job's brand (still "ZXNextRemote",
    # the toast's title). The trap: the real zxnt binary still carries the
    # word "ZXNextRemote" in a message, so a brand-wide grep would pass an
    # n2n build misnamed as the zxnt one. A three-flavor package sends TWO
    # siblings, in the order the widget lists them (ZXNR_NEX_FLAVORS).
    zt_blob = (b"Next\x00" + bytes(range(256)) * 5
               + b"ZXNextTransfer\x00" + b"9.9.9\x00"
               + b"ZXNextRemote listener with OS protect on")   # the trap
    zt_file = os.path.join(pak_dir, "zxnextremote-zxnt.nex")
    open(zt_file, "wb").write(zt_blob)
    zt = "c:/apps/zxnextremote-zxnt.nex"
    zt_sib_blob = (b"Next\x00" + bytes(range(256)) * 3
                   + b"ZXNextTransfer\x00" + b"9.9.9\x00sib")  # no trap word
    zt_sib_file = os.path.join(pak_dir, "zxnt-sib", "zxnextremote-zxnt.nex")
    os.makedirs(os.path.dirname(zt_sib_file), exist_ok=True)
    open(zt_sib_file, "wb").write(zt_sib_blob)
    zxnt160 = b'Ozxnt' + bytes([0]) + b'1.6.0'
    # A zxnt 1.6.0 listener updates its own .nex: the ident draws 'K' (the
    # floor is its first build), the staged blob passes on its own
    # ZXNextTransfer banner, the quit is the marked one and the verdict
    # carries the ZXNextRemote brand (one toast title for the product).
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 100, [("update_dot", zt_file, "c:/apps", "9.9.9",
                      "zxnextremote-zxnt.nex", "ZXNextRemote", True)],
        "ok", zt_blob, ident=zxnt160)
    if (ops == [('P', zt + ".new"), ('Y', ""), ('K', zt + ".new"), ('U', ""),
                ('X', zt + ".bak"), ('V', zt + "\x00" + zt + ".bak"),
                ('V', zt + ".new\x00" + zt), ('Q', "X")]
            and staged == [(zt + ".new", zt_blob)]
            and len(upd) == 1 and upd[0][0] and "soft-reset" in upd[0][1]
            and upd[0][2] == "ZXNextRemote" and not puts):
        print("PASS zxnt-update: a zxnt 1.6.0 listener updates its own .nex (crc verify, marked quit)")
    else:
        print("FAIL zxnt-update: ops=", ops, "upd=", upd, "puts=", puts); ok = False
    # A zxnt-NAMED file holding only the ZXNextRemote word (an n2n build
    # misnamed): refused by the per-file banner, nothing sent - the
    # message names the banner the FILE should carry.
    mis_file = os.path.join(pak_dir, "misnamed", "zxnextremote-zxnt.nex")
    os.makedirs(os.path.dirname(mis_file), exist_ok=True)
    open(mis_file, "wb").write(zx_blob)          # "ZXNextRemote" + 9.9.9 only
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 101, [("update_dot", mis_file, "c:/apps", "9.9.9",
                      "zxnextremote-zxnt.nex", "ZXNextRemote", True),
                     ("quit",)], "ok", zt_blob, ident=zxnt160)
    if (ops == [('Q', "")] and staged == [] and len(upd) == 1 and not upd[0][0]
            and "does not look like a ZXNextTransfer 9.9.9 build" in upd[0][1]
            and mis_file in upd[0][1] and not puts):
        print("PASS zxnt-banner: a zxnt-named file without the ZXNextTransfer banner refuses")
    else:
        print("FAIL zxnt-banner: ops=", ops, "upd=", upd); ok = False
    # ...and the n2n and httpbridge builds keep THEIR banner: an n2n-named
    # file holding only ZXNextTransfer is just as wrong. The banner follows
    # the LOCAL file's name (the bytes being read), never the typed target:
    # the local file is the n2n-named one here, the target the same name.
    mis_n2n_file = os.path.join(pak_dir, "misnamed", "zxnextremote-n2n.nex")
    open(mis_n2n_file, "wb").write(zt_sib_blob)  # "ZXNextTransfer" + 9.9.9 only
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 102, [("update_dot", mis_n2n_file, "c:/apps", "9.9.9",
                      "zxnextremote-n2n.nex", "ZXNextRemote", True),
                     ("quit",)], "ok", zt_blob, ident=zxnr108)
    if (ops == [('Q', "")] and staged == [] and len(upd) == 1 and not upd[0][0]
            and "does not look like a ZXNextRemote 9.9.9 build" in upd[0][1]
            and mis_n2n_file in upd[0][1] and not puts):
        print("PASS zxnt-banner-n2n: an n2n-named file with only the ZXNextTransfer banner refuses")
    else:
        print("FAIL zxnt-banner-n2n: ops=", ops, "upd=", upd); ok = False
    # The typed target may not be ANOTHER flavor's canonical name: the
    # banner follows the local file, so an n2n build typed as the zxnt
    # name passes the blob check — and a 1.5.x package (httpbridge + n2n,
    # no zxnt build) sends no sibling of that name for the clash check
    # (the widget's or the worker's) to catch. The worker's typed-vs-local
    # rule refuses, naming the TYPED path and the file that was going to
    # be sent, under the product brand; nothing moves.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 107, [("update_dot", zx_file, "c:/apps", "9.9.9",
                      "zxnextremote-zxnt.nex", "ZXNextRemote", True,
                      [sib_step]),
                     ("quit",)], "ok", zx_blob, ident=zxnr108)
    if (ops == [('Q', "")] and staged == [] and len(upd) == 1 and not upd[0][0]
            and "is the zxnt build's file name" in upd[0][1]
            and "c:/apps/zxnextremote-zxnt.nex" in upd[0][1]
            and zx_file in upd[0][1] and upd[0][2] == "ZXNextRemote"
            and not puts):
        print("PASS zxnt-typed-other: another flavor's name typed as the target with a 1.5.x package (no such sibling) refuses, nothing sent")
    else:
        print("FAIL zxnt-typed-other: ops=", ops, "upd=", upd); ok = False
    # A three-flavor package updating the n2n build: TWO siblings ride
    # first, in the order given (httpbridge, then zxnt), each P+K, each
    # counted in sib_sent, then the manifest, then the swap.
    zt_step = ("sibling", zt_sib_file, "zxnextremote-zxnt.nex")
    sib2_cmd = pak_cmd[:7] + ([sib_step, zt_step] + plan,)
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 103, [sib2_cmd], "ok", zx_blob, ident=zxnr108)
    if (ops == sib_head + [('P', zt), ('K', zt),
                           ('P', ext["menu"]), ('K', ext["menu"]),
                           ('M', "c:/apps/data"), ('P', ext["a"]), ('K', ext["a"]),
                           ('M', "c:/apps/data/sub"), ('P', ext["b"]), ('K', ext["b"])
                           ] + swap_tail
            and staged[:2] == [(sib, sib_blob), (zt, zt_sib_blob)]
            and staged[-1] == (zb + ".new", zx_blob)
            and len(upd) == 1 and upd[0][0] and not puts
            and any("sending the other flavor's build " + sib in l for l in logs)
            and any("sending the other flavor's build " + zt in l for l in logs)):
        print("PASS zxnt-sibs: two siblings go first, in order (httpbridge, zxnt), then the manifest, then the swap")
    else:
        print("FAIL zxnt-sibs: ops=", ops, "upd=", upd, "logs=", logs); ok = False
    # A refused swap after both landed names BOTH in the verdict.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 104, [pak_cmd[:7] + ([sib_step, zt_step],)], "ren1_refuse",
        zx_blob, ident=zxnr108)
    if (len(upd) == 1 and not upd[0][0]
            and "The other flavor's build " + sib + " had already been replaced on the card too" in upd[0][1]
            and "The other flavor's build " + zt + " had already been replaced on the card too" in upd[0][1]
            and not puts):
        print("PASS zxnt-sibs-note: a refused swap after both siblings landed names both")
    else:
        print("FAIL zxnt-sibs-note: upd=", upd); ok = False
    # The sibling check follows the SIBLING's name, never the staged file's
    # brand: a zxnt sibling holding only ZXNextRemote refuses (naming
    # ZXNextTransfer), and an httpbridge sibling holding only
    # ZXNextTransfer refuses (naming ZXNextRemote) - before a byte moves.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 105, [pak_cmd[:7] + ([("sibling", sib_file, "zxnextremote-zxnt.nex")],),
                     ("quit",)], "ok", zx_blob, ident=zxnr108)
    if (ops == [('Q', "")] and staged == [] and len(upd) == 1 and not upd[0][0]
            and sib_file in upd[0][1]
            and "does not look like a ZXNextTransfer 9.9.9 build" in upd[0][1]
            and not puts):
        print("PASS zxnt-sib-banner: a zxnt sibling without the ZXNextTransfer banner refuses, nothing sent")
    else:
        print("FAIL zxnt-sib-banner: ops=", ops, "upd=", upd); ok = False
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 106, [pak_cmd[:7] + ([("sibling", zt_sib_file, "zxnextremote-httpbridge.nex")],),
                     ("quit",)], "ok", zx_blob, ident=zxnr108)
    if (ops == [('Q', "")] and staged == [] and len(upd) == 1 and not upd[0][0]
            and zt_sib_file in upd[0][1]
            and "does not look like a ZXNextRemote 9.9.9 build" in upd[0][1]
            and not puts):
        print("PASS zxnt-sib-banner-hb: an httpbridge sibling with only the ZXNextTransfer banner refuses")
    else:
        print("FAIL zxnt-sib-banner-hb: ops=", ops, "upd=", upd); ok = False
    # The pure twins agree: the flavor list, the first-release table and
    # the banner / due-flavor helpers answer identically in zxnu_config
    # (the app) and nextsync5 (the console, which imports no app module).
    _names = ["zxnextremote-zxnt.nex", "ZXNEXTREMOTE-ZXNT.NEX",
              "c:/x/zxnextremote-zxnt.nex", "C:\\x\\zxnextremote-zxnt.nex",
              "zxnextremote-n2n.nex", "zxnextremote-httpbridge.nex",
              "zxnextremote-zxnt.nex.bak", "mybuild.nex", "", None]
    _vers = ["1.5.9", "1.6.0", "1.6.1", "0.9.0", "", "beta", "1.6", None]
    if (zxnu_config.ZXNR_NEX_FLAVORS == ("httpbridge", "n2n", "zxnt")
            and nextsync5.ZXNR_FLAVORS == zxnu_config.ZXNR_NEX_FLAVORS
            and nextsync5.ZXNR_FLAVOR_SINCE == zxnu_config.ZXNR_FLAVOR_SINCE
            and zxnu_config.ZXNR_FLAVOR_SINCE["zxnt"] == (1, 6, 0)
            and all(zxnu_config.zxnextremote_nex_banner(n)
                    == nextsync5._zxnr_nex_banner(n) for n in _names)
            and zxnu_config.zxnextremote_nex_banner("zxnextremote-zxnt.nex") == "ZXNextTransfer"
            and zxnu_config.zxnextremote_nex_banner("zxnextremote-zxnt.nex.bak") == "ZXNextRemote"
            and all(zxnu_config.zxnextremote_flavors_due(v)
                    == nextsync5._zxnr_flavors_due(v) for v in _vers)
            and zxnu_config.zxnextremote_flavors_due("1.5.9") == ("httpbridge", "n2n")
            and zxnu_config.zxnextremote_flavors_due("1.6.0") == ("httpbridge", "n2n", "zxnt")
            and zxnu_config.zxnextremote_flavors_due("") == ("httpbridge", "n2n", "zxnt")):
        print("PASS zxnt-twins: flavors, first releases, banner and due-flavor helpers agree across the app and the console")
    else:
        print("FAIL zxnt-twins:", zxnu_config.ZXNR_NEX_FLAVORS, nextsync5.ZXNR_FLAVORS,
              [(n, zxnu_config.zxnextremote_nex_banner(n), nextsync5._zxnr_nex_banner(n)) for n in _names],
              [(v, zxnu_config.zxnextremote_flavors_due(v), nextsync5._zxnr_flavors_due(v)) for v in _vers])
        ok = False

    # A failure AFTER the manifest landed must say so: the extras overwrite
    # in place, so "nothing was swapped" is only true of the build. Here
    # the first rename is refused after every extra and the staged build
    # are on the card.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 57, [pak_cmd], "ren1_refuse", zx_blob, ident=zxnr108)
    if (ops[-2:] == [('V', zb + "\x00" + zb + ".bak"), ('Q', "")]
            and len(upd) == 1 and not upd[0][0]
            and "could not rename" in upd[0][1]
            and "3 of the 3 deploypak.txt file(s) had already been replaced on the card" in upd[0][1]
            and "in HOME" not in upd[0][1]
            and not puts):
        print("PASS pak-ren1-note: a refused swap after the extras landed names the replaced files (on the card)")
    else:
        print("FAIL pak-ren1-note: ops=", ops, "upd=", upd); ok = False

    # The swap's renames carry BOTH names in one 254-byte command: a .nex
    # path that fits alone (134 bytes with .new) but not doubled (2*130+5)
    # is refused before a byte moves.
    long_dir = "c:/apps/" + "d" * 100
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 58, [("update_dot", zx_file, long_dir, "9.9.9",
                     "zxnextremote-n2n.nex", "ZXNextRemote", True, plan),
                    ("quit",)], "ok", zx_blob, ident=zxnr108)
    if (ops == [('Q', "")] and staged == [] and len(upd) == 1 and not upd[0][0]
            and "rename command longer than the 254 bytes" in upd[0][1]
            and long_dir + "/zxnextremote-n2n.nex" in upd[0][1] and not puts):
        print("PASS pak-rename-bound: a .nex path whose two-name rename would not fit refuses")
    else:
        print("FAIL pak-rename-bound: ops=", ops, "upd=", upd); ok = False

    # The link drops right after the LAST extra's verdict, before the Poll
    # that would stage the build: every manifest file is on the card,
    # nothing was in flight — the verdict says exactly that.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 59, [pak_cmd], "ok", zx_blob, ident=zxnr108,
        pak={'kill_after_k': ext["b"]})
    if (ops == [('P', ext["menu"]), ('Y', ""), ('K', ext["menu"]),
                ('M', "c:/apps/data"), ('P', ext["a"]), ('K', ext["a"]),
                ('M', "c:/apps/data/sub"), ('P', ext["b"]), ('K', ext["b"])]
            and len(upd) == 1 and not upd[0][0]
            and "after all 3 deploypak.txt file(s) had been replaced" in upd[0][1]
            and "cut short" not in upd[0][1] and not puts):
        print("PASS pak-death-all: link lost after the last extra -> 'all replaced, build not staged'")
    else:
        print("FAIL pak-death-all: ops=", ops, "upd=", upd); ok = False

    # ── QLNextRemote (the Sinclair QL port): the third brand ───────────
    # cmd = ("update_dot", <pkg>/qemulator/qlnextremote_exe, "W:/HOME", ver,
    #        "qlnextremote_exe", "QLNextRemote", True, extras). The wire is
    # the ZXNR macro byte for byte - only the brand's step-0 check and its
    # verdict wordings differ: the blob must start with the 30-byte
    # Q-emuLator header of a type-1 file (the QL job turns it into the real
    # file header on the put), the companions are the package's
    # deploypak.txt (README.md alone), and the marked quit has the job
    # start the new build and exit. A 0.5.0 seat answers 'K'.
    ql_hdr = (b"]!QDOS File Header" + bytes([0, 15]) + bytes([0, 1])
              + (140 * 1024).to_bytes(4, "big") + bytes(4))
    ql_body = (b"\x60\x00" + bytes(range(256)) * 3
               + b"QLNextRemote\x00" + b"0.5.1\x00tail")
    ql_blob = ql_hdr + ql_body
    ql_pkg = os.path.join(tmp, "qlnextremote-0.5.1")
    os.makedirs(os.path.join(ql_pkg, "qemulator"))
    ql_file = os.path.join(ql_pkg, "qemulator", "qlnextremote_exe")
    open(ql_file, "wb").write(ql_blob)
    ql_readme = os.path.join(ql_pkg, "README.md")
    ql_readme_b = b"# QLNextRemote 0.5.1\r\nThe manual holds the documentation.\r\n"
    open(ql_readme, "wb").write(ql_readme_b)
    ql_plan = [("put", ql_readme, "README.md")]
    ql_cmd = ("update_dot", ql_file, "W:/HOME", "0.5.1", "qlnextremote_exe",
              "QLNextRemote", True, ql_plan)
    ql050 = b'Oqlnextremote' + bytes([0]) + b'0.5.0'
    qb = "W:/HOME/qlnextremote_exe"
    ql_readme_r = "W:/HOME/README.md"
    ql_head = [('P', ql_readme_r), ('Y', ""), ('K', ql_readme_r)]
    ql_tail = [('P', qb + ".new"), ('K', qb + ".new"), ('U', ""),
               ('X', qb + ".bak"), ('V', qb + "\x00" + qb + ".bak"),
               ('V', qb + ".new\x00" + qb), ('Q', "X")]

    # Happy path: README first (P+K, the 'Y' probe riding its verify), then
    # the unchanged stage/verify/swap tail ending in the MARKED quit; the
    # header travels in the staged bytes verbatim; the verdict carries the
    # QLNextRemote brand and the QL's own wording.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 80, [ql_cmd], "ok", ql_blob, ident=ql050)
    if (ops == ql_head + ql_tail
            and staged == [(ql_readme_r, ql_readme_b), (qb + ".new", ql_blob)]
            and len(upd) == 1 and upd[0][0] and not puts
            and upd[0][2] == "QLNextRemote"
            and "restart into the new build and seat itself again" in upd[0][1]
            and "soft-reset" not in upd[0][1]
            # the progress log speaks of HOME and the QL, never of a card
            and any("all 1 deploypak.txt file(s) are in HOME" in l for l in logs)
            and any("crc32 " + ql_readme_r + ": verifying" in l
                    and "bytes on the QL" in l for l in logs)
            and not any("on the card" in l or "bytes on the Next" in l for l in logs)):
        print("PASS updot-qlnr: README then P/K/U/X/V/V/'Q'+'X' under W:/HOME, "
              "header in the bytes, QLNextRemote brand, the QL's done wording, "
              "'in HOME' / 'on the QL' in the progress log")
    else:
        print("FAIL updot-qlnr: ops=", ops, "staged=",
              [(p, len(b)) for p, b in staged], "upd=", upd, "puts=", puts,
              "logs=", logs)
        ok = False

    # Step 0, QL only: a blob without the Q-emuLator header (the sqlux or
    # qdos form - the bare body) is refused before a byte moves, with a
    # verdict that names the header; the generic brand/version check still
    # runs first, so a stale file keeps its own wording.
    ql_nohdr = os.path.join(ql_pkg, "qemulator", "qlnextremote_bin")
    open(ql_nohdr, "wb").write(ql_body)
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 81, [ql_cmd[:1] + (ql_nohdr,) + ql_cmd[2:], ("quit",)],
        "ok", ql_blob, ident=ql050)
    if (ops == [('Q', "")] and staged == [] and len(upd) == 1 and not upd[0][0]
            and "QDOS executable header" in upd[0][1]
            and "qemulator/qlnextremote_exe" in upd[0][1]
            and upd[0][2] == "QLNextRemote" and not puts):
        print("PASS updot-qlnr-nohdr: a headerless blob is refused at step 0, naming the header")
    else:
        print("FAIL updot-qlnr-nohdr: ops=", ops, "upd=", upd); ok = False
    ql_type0 = os.path.join(ql_pkg, "qemulator", "qlnextremote_type0")
    open(ql_type0, "wb").write(ql_hdr[:21] + b"\x00" + ql_hdr[22:] + ql_body)
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 82, [ql_cmd[:1] + (ql_type0,) + ql_cmd[2:], ("quit",)],
        "ok", ql_blob, ident=ql050)
    if (ops == [('Q', "")] and staged == [] and len(upd) == 1 and not upd[0][0]
            and "QDOS executable header" in upd[0][1] and not puts):
        print("PASS updot-qlnr-type0: a header of type 0 (a data file) is refused at step 0")
    else:
        print("FAIL updot-qlnr-type0: ops=", ops, "upd=", upd); ok = False
    ql_stale = os.path.join(ql_pkg, "qemulator", "qlnextremote_stale")
    open(ql_stale, "wb").write(ql_hdr + b"\x60\x00" + b"QLNextRemote\x000.4.0\x00")
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 83, [ql_cmd[:1] + (ql_stale,) + ql_cmd[2:], ("quit",)],
        "ok", ql_blob, ident=ql050)
    if (ops == [('Q', "")] and staged == [] and len(upd) == 1 and not upd[0][0]
            and "does not look like a QLNextRemote 0.5.1 build" in upd[0][1]
            and not puts):
        print("PASS updot-qlnr-stale: a stale build keeps the generic brand/version refusal")
    else:
        print("FAIL updot-qlnr-stale: ops=", ops, "upd=", upd); ok = False

    # CRC mismatch on the staged job: cleanup rm, no 'U', both digests
    # named - the old job is intact (the README had already landed).
    ql_bad = ql_blob[:-1] + bytes([ql_blob[-1] ^ 0xFF])
    ql_crc = "%08X" % (zlib.crc32(ql_blob) & 0xffffffff)
    ql_bad_crc = "%08X" % (zlib.crc32(ql_bad) & 0xffffffff)
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 84, [ql_cmd, ("quit",)], "ok", ql_bad, ident=ql050)
    if (ops == ql_head + [('P', qb + ".new"), ('K', qb + ".new"),
                          ('X', qb + ".new"), ('Q', "")]
            and not any(o in ('U', 'G') for o, _a in ops)
            and len(upd) == 1 and not upd[0][0] and not puts
            and ql_crc in upd[0][1] and ql_bad_crc in upd[0][1]):
        print("PASS updot-qlnr-corrupt: crc mismatch -> cleanup rm, no 'U', both digests named")
    else:
        print("FAIL updot-qlnr-corrupt: ops=", ops, "upd=", upd); ok = False

    # 'U' refused: cleanup only, no .bak rm, no 'V', the old job untouched.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 85, [ql_cmd, ("quit",)], "no_release", ql_blob, ident=ql050)
    if (ops == ql_head + [('P', qb + ".new"), ('K', qb + ".new"), ('U', ""),
                          ('X', qb + ".new"), ('Q', "")]
            and not any(o == 'V' for o, _a in ops)
            and len(upd) == 1 and not upd[0][0] and not puts
            and upd[0][2] == "QLNextRemote"):
        print("PASS updot-qlnr-norel: 'U' refused -> cleanup only, nothing swapped")
    else:
        print("FAIL updot-qlnr-norel: ops=", ops, "upd=", upd); ok = False

    # The first rename refused with a plain 'F' (9.7.46): the QL seat's
    # folder is listed on the next Poll. Here the listing is complete but
    # EMPTY - no staged .new in it, so it proves nothing about the job:
    # the failure path, the wording naming both likely causes and the
    # guide, no mid-swap scare, plain targeted 'Q', the queued rm never
    # served.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 86, [ql_cmd, ("rm", "W:/HOME/x")], "ren1_refuse", ql_blob,
        ident=ql050)
    if (ops == ql_head + ql_tail[:5] + [('L', "W:/HOME"), ('Q', "")]
            and len(upd) == 1 and not upd[0][0] and not puts
            and "the QL could not rename " + qb + " aside" in upd[0][1]
            and "could not be checked" in upd[0][1]
            and "dos1_" in upd[0][1] and "locked" in upd[0][1]
            and "Updating the job from ZX-Next-Unite" in upd[0][1]
            and "the QL still runs its current build" in upd[0][1]
            and "may be missing" not in upd[0][1]
            # The README had landed: the QL's own extras note, in HOME.
            and "1 of the 1 deploypak.txt file(s) had already been replaced in HOME" in upd[0][1]
            and "on the card" not in upd[0][1]
            and upd[0][2] == "QLNextRemote"):
        print("PASS updot-qlnr-ren1: a refused first rename -> one 'L' of HOME, "
              "an inconclusive listing keeps the failure (both causes + the "
              "guide named, the README noted as replaced in HOME), plain 'Q'")
    else:
        print("FAIL updot-qlnr-ren1: ops=", ops, "upd=", upd); ok = False
    # ...and the marked refusal ('F'+OSP): the job was installed under a
    # protected root instead of HOME - the verdict says where it must live.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 87, [ql_cmd], "ren1_osp", ql_blob, ident=ql050)
    if (ops[-2:] == [('V', qb + "\x00" + qb + ".bak"), ('Q', "")]
            and len(upd) == 1 and not upd[0][0] and not puts
            and "the QL's OS protection refused renaming qlnextremote_exe aside" in upd[0][1]
            and "must live in HOME" in upd[0][1]
            and upd[0][2] == "QLNextRemote"):
        print("PASS updot-qlnr-osp: ren1 'F'+OSP -> the QL's OS-protection wording, naming HOME")
    else:
        print("FAIL updot-qlnr-osp: ops=", ops, "upd=", upd); ok = False

    # Killed mid-swap: the recovery wording names qlnextremote_exe.bak
    # and SuperBASIC, never the NextZXOS Browser.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 88, [ql_cmd], "kill_after_ren1", ql_blob, ident=ql050)
    if (ops == ql_head + ql_tail[:5]
            and len(upd) == 1 and not upd[0][0] and not puts
            and "the QL may be missing " + qb in upd[0][1]
            and qb + ".bak" in upd[0][1]
            and "from SuperBASIC" in upd[0][1]
            and "NextZXOS" not in upd[0][1]
            and upd[0][2] == "QLNextRemote"):
        print("PASS updot-qlnr-killV: mid-swap death -> the QL's recovery wording names qlnextremote_exe.bak")
    else:
        print("FAIL updot-qlnr-killV: ops=", ops, "upd=", upd); ok = False

    # A 0.5.0 seat below the crc floor does not exist (0.1.0 answers 'K'),
    # and a seat is never gated here - the widget's floor is the gate; the
    # macro itself takes whatever ident answers. The 7-tuple (no extras)
    # shape stages the job alone.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 89, [ql_cmd[:7]], "ok", ql_blob, ident=ql050)
    if (ops == [('P', qb + ".new"), ('Y', "")] + ql_tail[1:]
            and staged == [(qb + ".new", ql_blob)]
            and len(upd) == 1 and upd[0][0] and not puts):
        print("PASS updot-qlnr-noextras: the 7-tuple stages the job alone, marked quit")
    else:
        print("FAIL updot-qlnr-noextras: ops=", ops, "upd=", upd); ok = False

    # ── QLNextRemote run from out of reach (9.7.46) ───────────────────
    # Julien's QPC2: the job runs from dos1_ (a Windows folder the Listener
    # cannot serve), so W:/HOME holds no qlnextremote_exe and the first
    # rename meets QDOS -7 - a plain 'F'. The seat's own 'Y' says
    # qlnextremote, so the macro lists W:/HOME on the next Poll: a complete
    # listing that shows the staged .new and NOT the job proves there is
    # nothing to swap, and the new build is renamed INTO place - the same
    # '<base>.new -> <base>' as the swap's second rename, which is what the
    # QL records as the file to start on Q+X.
    ql_probe = ql_head + ql_tail[:5] + [('L', "W:/HOME")]
    ql_install_v = ('V', qb + ".new\x00" + qb)
    ql_fresh_ls = {"W:/HOME": ["README.md", "qlnextremote_exe.new", "sub"]}
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 90, [ql_cmd, ("rm", "W:/HOME/x")], "ren1_refuse", ql_blob,
        ident=ql050, ql_ls=ql_fresh_ls)
    if (ops == ql_probe + [ql_install_v, ('Q', "X")]
            and ('X', "W:/HOME/x") not in ops
            and staged == [(ql_readme_r, ql_readme_b), (qb + ".new", ql_blob)]
            and len(upd) == 1 and upd[0][0] and not puts
            and upd[0][2] == "QLNextRemote"
            and "installed as " + qb in upd[0][1]
            and "EXEC_W win1_HOME_qlnextremote_exe" in upd[0][1]
            and "dos1_" in upd[0][1]
            and "will now start the new build" in upd[0][1]
            and "restart into" not in upd[0][1]):
        print("PASS updot-qlnr-fresh: no job in HOME -> 'L', install rename "
              ".new -> job, marked 'Q'+'X', dot_update(True) naming the path "
              "and EXEC_W win1_HOME_qlnextremote_exe")
    else:
        print("FAIL updot-qlnr-fresh: ops=", ops, "upd=", upd, "puts=", puts)
        ok = False
    if any("listing W:/HOME" in l for l in logs) and any(
            "installing the new build as " + qb in l for l in logs):
        print("PASS updot-qlnr-fresh-log: the console says why it lists and what it installs")
    else:
        print("FAIL updot-qlnr-fresh-log: logs=", logs); ok = False

    # QDOS names are case-blind: a listing in capitals is the same proof.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 91, [ql_cmd], "ren1_refuse", ql_blob, ident=ql050,
        ql_ls={"W:/HOME": ["QLNEXTREMOTE_EXE.NEW", "readme.md"]})
    if (ops == ql_probe + [ql_install_v, ('Q', "X")]
            and len(upd) == 1 and upd[0][0]):
        print("PASS updot-qlnr-fresh-case: the .new found case-insensitively -> installed")
    else:
        print("FAIL updot-qlnr-fresh-case: ops=", ops, "upd=", upd); ok = False

    # The job IS there (a locked file, a write-protected drive): never a
    # second rename - one onto an existing file would go through the QL's
    # copy-then-delete and overwrite it - the failure wording that says the
    # file is listed, plain 'Q'.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 92, [ql_cmd], "ren1_refuse", ql_blob, ident=ql050,
        ql_ls={"W:/HOME": ["qlnextremote_exe", "qlnextremote_exe.new",
                           "README.md"]})
    if (ops == ql_probe + [('Q', "")]
            and sum(1 for o, _a in ops if o == 'V') == 1
            and len(upd) == 1 and not upd[0][0] and not puts
            and "refused to rename " + qb + " aside although its folder lists a file of that name" in upd[0][1]
            and "locked" in upd[0][1]
            and "without real folders" in upd[0][1]
            and "the job at the drive's root" in upd[0][1]
            and "Updating the job from ZX-Next-Unite" in upd[0][1]
            and "installed as" not in upd[0][1]
            and "may be missing" not in upd[0][1]
            and upd[0][2] == "QLNextRemote"):
        print("PASS updot-qlnr-present: the job listed -> no install rename, "
              "the 'although its folder lists a file of that name' failure "
              "(locked / write-protected / a drive's root copy), plain 'Q'")
    else:
        print("FAIL updot-qlnr-present: ops=", ops, "upd=", upd); ok = False
    # ...matched case-insensitively too: the dangerous direction.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 93, [ql_cmd], "ren1_refuse", ql_blob, ident=ql050,
        ql_ls={"W:/HOME": ["QLNextRemote_EXE", "qlnextremote_exe.new"]})
    if (ops == ql_probe + [('Q', "")] and len(upd) == 1 and not upd[0][0]
            and "although its folder lists a file of that name" in upd[0][1]):
        print("PASS updot-qlnr-present-case: the job found case-insensitively -> no install")
    else:
        print("FAIL updot-qlnr-present-case: ops=", ops, "upd=", upd); ok = False

    # sQLux on a qdos-like mount (the documented sQLux recipe) lists a host
    # '.' as '_': a real QLNextRemote 1.1.4 lists W:/HOME as
    # qlnextremote_exe_new and README_md for the files the put wrote as
    # qlnextremote_exe.new and README.md. That '_' twin is the staged .new's
    # proof too: the install rename still names the real '.new' file.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 76, [ql_cmd], "ren1_refuse", ql_blob, ident=ql050,
        ql_ls={"W:/HOME": ["qlnextremote_exe_new", "README_md"]})
    if (ops == ql_probe + [ql_install_v, ('Q', "X")]
            and len(upd) == 1 and upd[0][0] and not puts
            and "installed as " + qb in upd[0][1]
            and "EXEC_W win1_HOME_qlnextremote_exe" in upd[0][1]
            and upd[0][2] == "QLNextRemote"):
        print("PASS updot-qlnr-fresh-twin: a qdos-like listing (qlnextremote_exe_new, "
              "README_md) -> the '_' twin proves the .new, installed, 'Q'+'X'")
    else:
        print("FAIL updot-qlnr-fresh-twin: ops=", ops, "upd=", upd); ok = False

    # ...and the twin counts on the job's side as well, so it only ever
    # widens "present": the job listed beside the '_' twin of its .new is
    # never installed over (qlnextremote_exe has no '.', so it is its own
    # twin - the realistic qdos-like case)...
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 77, [ql_cmd], "ren1_refuse", ql_blob, ident=ql050,
        ql_ls={"W:/HOME": ["qlnextremote_exe_new", "QLNEXTREMOTE_EXE",
                           "README_md"]})
    if (ops == ql_probe + [('Q', "")]
            and sum(1 for o, _a in ops if o == 'V') == 1
            and len(upd) == 1 and not upd[0][0] and not puts
            and "although its folder lists a file of that name" in upd[0][1]
            and "installed as" not in upd[0][1]):
        print("PASS updot-qlnr-present-twin: the job beside a '_'-twin .new -> no install, plain 'Q'")
    else:
        print("FAIL updot-qlnr-present-twin: ops=", ops, "upd=", upd); ok = False
    # ...and for a job name WITH a dot (still ending in qlnextremote_exe,
    # so the probe runs), the '_' twin of the job itself is "present": no
    # install, whichever form the .new is listed in.
    qd = "W:/HOME/v2.qlnextremote_exe"
    for _port, _new, _label in ((PORT + 78, "v2_qlnextremote_exe_new", "twin-new"),
                                (PORT + 29, "v2.qlnextremote_exe.new", "dot-new")):
        ops, staged, upd, puts, logs = run_update_scenario(
            _port, [ql_cmd[:4] + ("v2.qlnextremote_exe",) + ql_cmd[5:]],
            "ren1_refuse", ql_blob, ident=ql050,
            ql_ls={"W:/HOME": [_new, "v2_qlnextremote_exe", "README_md"]})
        if (ops == ql_head + [('P', qd + ".new"), ('K', qd + ".new"), ('U', ""),
                              ('X', qd + ".bak"), ('V', qd + "\x00" + qd + ".bak"),
                              ('L', "W:/HOME"), ('Q', "")]
                and len(upd) == 1 and not upd[0][0] and not puts
                and "refused to rename " + qd + " aside although its folder lists a file of that name" in upd[0][1]
                and "installed as" not in upd[0][1]):
            print(f"PASS updot-qlnr-present-jobtwin-{_label}: the '_' twin of a dotted job "
                  "name counts as the job -> no install, plain 'Q'")
        else:
            print(f"FAIL updot-qlnr-present-jobtwin-{_label}: ops=", ops, "upd=", upd)
            ok = False

    # THE NAME GATE: the QL Listener starts the installed build on Q+'X'
    # only when the target ends in "qlnextremote_exe" (listener.c
    # do_rename). Any other name - a typo, a custom name - would be
    # installed and never started, so the probe is never run for it: the
    # refused first rename keeps the inconclusive failure, no 'L', no
    # second 'V', a plain 'Q' - even with a listing scripted that would
    # prove a fresh install.
    qt = "W:/HOME/qlnextremot_exe"
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 79, [ql_cmd[:4] + ("qlnextremot_exe",) + ql_cmd[5:]],
        "ren1_refuse", ql_blob, ident=ql050,
        ql_ls={"W:/HOME": ["qlnextremot_exe.new", "README.md"]})
    if (ops == ql_head + [('P', qt + ".new"), ('K', qt + ".new"), ('U', ""),
                          ('X', qt + ".bak"), ('V', qt + "\x00" + qt + ".bak"),
                          ('Q', "")]
            and not any(o == 'L' for o, _a in ops)
            and len(upd) == 1 and not upd[0][0] and not puts
            and "the QL could not rename " + qt + " aside" in upd[0][1]
            and "could not be checked" in upd[0][1]
            and "installed as" not in upd[0][1]
            and "will now start the new build" not in upd[0][1]
            and upd[0][2] == "QLNextRemote"):
        print("PASS updot-qlnr-gate-name: a job not named ...qlnextremote_exe -> no 'L', "
              "no install, the inconclusive failure, plain 'Q'")
    else:
        print("FAIL updot-qlnr-gate-name: ops=", ops, "upd=", upd); ok = False

    # The listing itself fails ('F': the folder did not open) -> nothing
    # proven, the failure naming both causes, no install rename.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 94, [ql_cmd], "ren1_refuse", ql_blob, ident=ql050,
        ql_ls={"W:/HOME": 'F'})
    if (ops == ql_probe + [('Q', "")]
            and len(upd) == 1 and not upd[0][0] and not puts
            and "could not be checked" in upd[0][1]
            and "dos1_" in upd[0][1] and "locked" in upd[0][1]
            and "installed as" not in upd[0][1]):
        print("PASS updot-qlnr-probeF: the listing refused -> failure, both causes, no install")
    else:
        print("FAIL updot-qlnr-probeF: ops=", ops, "upd=", upd); ok = False

    # A complete listing WITHOUT the staged .new does not cover the folder
    # the staging put wrote to (a prefix quirk): nothing proven either.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 95, [ql_cmd], "ren1_refuse", ql_blob, ident=ql050,
        ql_ls={"W:/HOME": ["README.md", "other_exe"]})
    if (ops == ql_probe + [('Q', "")]
            and len(upd) == 1 and not upd[0][0]
            and "could not be checked" in upd[0][1]):
        print("PASS updot-qlnr-nonew: a listing without the staged .new -> failure, no install")
    else:
        print("FAIL updot-qlnr-nonew: ops=", ops, "upd=", upd); ok = False

    # The install rename refused: nothing replaced, the staged build named,
    # a PLAIN 'Q' (failure quits are never marked).
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 96, [ql_cmd], "ren1_install_refuse", ql_blob, ident=ql050,
        ql_ls=ql_fresh_ls)
    if (ops == ql_probe + [ql_install_v, ('Q', "")]
            and len(upd) == 1 and not upd[0][0] and not puts
            and "no job at " + qb + " to replace" in upd[0][1]
            and "refused to install the new build there" in upd[0][1]
            and qb + ".new" in upd[0][1]
            and upd[0][2] == "QLNextRemote"):
        print("PASS updot-qlnr-installF: the install rename refused -> failure naming the staged build, plain 'Q'")
    else:
        print("FAIL updot-qlnr-installF: ops=", ops, "upd=", upd); ok = False

    # The link drops on the 'L': ONE verdict (the arm's or the finally's),
    # the inconclusive wording - never the mid-swap / .bak scare, since the
    # refused first rename moved nothing.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 97, [ql_cmd], "ren1_refuse", ql_blob, ident=ql050,
        ql_ls={"W:/HOME": 'kill'})
    if (ops == ql_probe
            and len(upd) == 1 and not upd[0][0] and not puts
            and "could not be checked" in upd[0][1]
            and "mid-swap" not in upd[0][1] and ".bak" not in upd[0][1]
            and upd[0][2] == "QLNextRemote"):
        print("PASS updot-qlnr-killL: link lost on the listing -> one inconclusive verdict, no mid-swap scare")
    else:
        print("FAIL updot-qlnr-killL: ops=", ops, "upd=", upd); ok = False
    # ...and the link lost right after the refusal, before the Poll that
    # would carry the 'L': the session's finally owes the one verdict, with
    # the same words (never the mid-swap scare its swap_started mark would
    # otherwise draw).
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 75, [ql_cmd], "ren1_refuse_kill", ql_blob, ident=ql050,
        ql_ls=ql_fresh_ls)
    if (ops == ql_head + ql_tail[:5]
            and len(upd) == 1 and not upd[0][0] and not puts
            and "could not be checked" in upd[0][1]
            and "mid-swap" not in upd[0][1] and ".bak" not in upd[0][1]
            and upd[0][2] == "QLNextRemote"):
        print("PASS updot-qlnr-killprobe: link lost before the listing -> the finally's "
              "inconclusive verdict, no mid-swap scare")
    else:
        print("FAIL updot-qlnr-killprobe: ops=", ops, "upd=", upd); ok = False

    # The link drops right after the install rename was acked (the finally
    # reports), and before its reply (the arm reports): either way ONE
    # verdict, "interrupted", with the QDOS start command and the staged
    # name to rename from SuperBASIC.
    for _port, _scen, _label in ((PORT + 98, "ren1_install_ackkill", "acked"),
                                 (PORT + 99, "ren1_install_lost", "lost")):
        ops, staged, upd, puts, logs = run_update_scenario(
            _port, [ql_cmd], _scen, ql_blob, ident=ql050, ql_ls=ql_fresh_ls)
        if (ops == ql_probe + [ql_install_v]
                and len(upd) == 1 and not upd[0][0] and not puts
                and "interrupted while installing the new build as " + qb in upd[0][1]
                and "EXEC_W win1_HOME_qlnextremote_exe" in upd[0][1]
                and "win1_HOME_qlnextremote_exe.new" in upd[0][1]
                and "mid-swap" not in upd[0][1]
                and upd[0][2] == "QLNextRemote"):
            print(f"PASS updot-qlnr-killinstall-{_label}: link lost at the install "
                  "rename -> one 'interrupted' verdict with EXEC_W and the staged name")
        else:
            print(f"FAIL updot-qlnr-killinstall-{_label}: ops=", ops, "upd=", upd)
            ok = False

    # THE GATE, part 1: a QLNextRemote job on a session whose own 'Y'
    # answer is NOT qlnextremote (a Next) never lists after 'U' - the
    # post-'U' contract binds a Next - so the refused first rename ends the
    # session at once with the inconclusive QL wording.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 72, [ql_cmd], "ren1_refuse", ql_blob,
        ident=b'On2n' + bytes([0]) + b'1.0.8', ql_ls=ql_fresh_ls)
    if (ops == ql_head + ql_tail[:5] + [('Q', "")]
            and not any(o == 'L' for o, _a in ops)
            and len(upd) == 1 and not upd[0][0]
            and "the QL could not rename " + qb + " aside" in upd[0][1]
            and "could not be checked" in upd[0][1]):
        print("PASS updot-qlnr-gate-ident: a QL job on a non-QL seat -> no 'L' after 'U', plain 'Q'")
    else:
        print("FAIL updot-qlnr-gate-ident: ops=", ops, "upd=", upd); ok = False

    # THE GATE, part 2: every Next brand keeps today's refusal byte for
    # byte - the exact wire and the exact verdict - even with a listing
    # scripted that WOULD prove a fresh install: the ZXNR .nex on its n2n
    # seat...
    zx_fresh = {"c:/apps": ["zxnextremote-n2n.nex.new"]}
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 73, [("update_dot", zx_file, "c:/apps", "9.9.9",
                     "zxnextremote-n2n.nex", "ZXNextRemote", True)],
        "ren1_refuse", zx_blob, ident=b'On2n' + bytes([0]) + b'1.0.8',
        ql_ls=zx_fresh)
    if (ops == [('P', zb + ".new"), ('Y', ""), ('K', zb + ".new"), ('U', ""),
                ('X', zb + ".bak"), ('V', zb + "\x00" + zb + ".bak"),
                ('Q', "")]
            and upd == [(False, "Remote zxnextremote-n2n.nex update failed: "
                         "could not rename zxnextremote-n2n.nex aside. "
                         "Nothing was swapped — the Next still runs its "
                         "current build.", "ZXNextRemote")]
            and not puts):
        print("PASS updot-zxnr-ren1-unchanged: ZXNR refused ren1 -> today's exact wire "
              "and verdict, no 'L'")
    else:
        print("FAIL updot-zxnr-ren1-unchanged: ops=", ops, "upd=", upd); ok = False
    # ...and the .sync5 dot, even on a seat whose 'Y' says qlnextremote:
    # the brand gate alone keeps the probe off it.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 74, [("update_dot", upd_file, "c:/dot", "5.9.0")],
        "ren1_refuse", upd_blob, ident=ql050,
        ql_ls={"c:/dot": ["sync5.new"]})
    if (ops[-2:] == [('V', "c:/dot/sync5\x00c:/dot/sync5.bak"), ('Q', "")]
            and not any(o == 'L' for o, _a in ops)
            and upd == [(False, "Remote .sync5 update failed: could not "
                         "rename sync5 aside. Nothing was swapped — the "
                         "Next still runs its current build.", "NextSync")]
            and not puts):
        print("PASS updot-dot-ren1-unchanged: the .sync5 dot's refused ren1 -> today's "
              "exact verdict, no 'L', whatever the seat's ident")
    else:
        print("FAIL updot-dot-ren1-unchanged: ops=", ops, "upd=", upd); ok = False

    # ── the second QL job: QL Next Transfer, "qlnt" (9.7.50) ────────────
    # QLNextRemote 1.7.0 ships TWO jobs in one package: qlnextremote_exe and
    # QL Next Transfer's qlnexttransfer_exe, whose Listener answers 'Y' with
    # "qlnt". The job BRAND stays "QLNextRemote" for both (the nine QL gates
    # of the worker and the toast title are untouched); only the per-file
    # BANNER differs, by the JOB name (qlnextremote_exe_banner): the qlnt
    # job's is QLNextTransfer, and it still names its peer "A QLNextRemote
    # Listener" - so the brand alone would pass a misnamed build. The other
    # job rides first as a ("sibling", …) step, held to its own banner AND
    # to the QDOS header (a headerless sibling would land a data file over
    # the user's working job and still pass the CRC).
    qr136, qr170, qt170, ql_src = ql_job_blobs()
    print(f"NOTE qlnt: the QL blobs are {ql_src} ({len(qr136)} bytes)")
    qt_pkg = os.path.join(tmp, "qlnextremote-1.7.0")
    os.makedirs(os.path.join(qt_pkg, "qemulator"))
    qt_file = os.path.join(qt_pkg, "qemulator", "qlnexttransfer_exe")
    qr_file = os.path.join(qt_pkg, "qemulator", "qlnextremote_exe")
    open(qt_file, "wb").write(qt170)
    open(qr_file, "wb").write(qr170)
    qt_readme = os.path.join(qt_pkg, "README.md")
    qt_readme_b = b"# QLNextRemote 1.7.0\r\nTwo jobs: QLNextRemote and QL Next Transfer.\r\n"
    open(qt_readme, "wb").write(qt_readme_b)
    qo_pkg = os.path.join(tmp, "qlnextremote-1.3.6")
    os.makedirs(os.path.join(qo_pkg, "qemulator"))
    qo_file = os.path.join(qo_pkg, "qemulator", "qlnextremote_exe")
    open(qo_file, "wb").write(qr136)
    qo_readme = os.path.join(qo_pkg, "README.md")
    open(qo_readme, "wb").write(b"# QLNextRemote 1.3.6\r\n")
    qlnt170 = b'Oqlnt' + bytes([0]) + b'1.7.0'
    qlnr136 = b'Oqlnextremote' + bytes([0]) + b'1.3.6'
    qlnr135 = b'Oqlnextremote' + bytes([0]) + b'1.3.5'
    qtb, qrb = "W:/HOME/qlnexttransfer_exe", "W:/HOME/qlnextremote_exe"
    qt_readme_r = "W:/HOME/README.md"

    def _ql_tail(b):
        return [('P', b + ".new"), ('K', b + ".new"), ('U', ""),
                ('X', b + ".bak"), ('V', b + "\x00" + b + ".bak"),
                ('V', b + ".new\x00" + b), ('Q', "X")]

    # The ident: either QL job takes the QL rules (the short silence limit,
    # Disconnect's drop, the exit purge), never the Next's; the tuple is
    # DERIVED from zxnu_config, pinned literally here.
    _qi = [("qlnt", "1.7.0"), (" QLNT ", ""), ("qlnextremote", "1.3.6")]
    if (zxnu_workers.RE_QLNR_IDENT_TYPES == ("qlnextremote", "qlnt")
            == tuple(zxnu_config.QLNR_FLAVORS)
            and zxnu_workers.RE_QLNR_IDENT_TYPE == "qlnextremote"
            and all(zxnu_workers.re_ident_is_qlnr(i) for i in _qi)
            and not any(zxnu_workers.re_ident_is_next(i) for i in _qi)
            and not zxnu_workers.re_ident_is_qlnr(("qlnt2", "1.7.0"))
            and not zxnu_workers.re_ident_is_qlnr(("zxnt", "1.6.1"))
            and not zxnu_http_bridge.peer_lacks_crc(
                {"ok": True, "type": "qlnt", "number": "1.3.6"})):
        print("PASS qlnt-ident: a 'qlnt' seat is a QL (both QL types, derived "
              "from zxnu_config), never a Next, and never provably crc-less")
    else:
        print("FAIL qlnt-ident:", zxnu_workers.RE_QLNR_IDENT_TYPES,
              [(i, zxnu_workers.re_ident_is_qlnr(i)) for i in _qi]); ok = False

    # A qlnt 1.7.0 seat updates ITS job: the qlnextremote job goes first
    # (P + the 'Y' probe + K, its header in the bytes), then the README,
    # then the stage/verify/swap of qlnexttransfer_exe and the marked quit
    # the QL's own success wording describes.
    qt_cmd = ("update_dot", qt_file, "W:/HOME", "1.7.0", "qlnexttransfer_exe",
              "QLNextRemote", True,
              [("sibling", qr_file, "qlnextremote_exe"),
               ("put", qt_readme, "README.md")])
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 110, [qt_cmd], "ok", qt170, ident=qlnt170)
    if (ops == [('P', qrb), ('Y', ""), ('K', qrb),
                ('P', qt_readme_r), ('K', qt_readme_r)] + _ql_tail(qtb)
            and staged == [(qrb, qr170), (qt_readme_r, qt_readme_b),
                           (qtb + ".new", qt170)]
            and staged[0][1][:18] == b"]!QDOS File Header"
            and len(upd) == 1 and upd[0][0] and not puts
            and upd[0][2] == "QLNextRemote"
            and "restart into the new build and seat itself again" in upd[0][1]
            and any("sending the other QL job " + qrb in l for l in logs)
            and not any("other flavor's build" in l or "on the card" in l
                        for l in logs)):
        print("PASS qlnt-update: a qlnt seat stages qlnexttransfer_exe, the "
              "qlnextremote job (header and all) riding first, the README, "
              "the swap, the QL's restart wording")
    else:
        print("FAIL qlnt-update: ops=", ops, "staged=",
              [(p, len(b)) for p, b in staged], "upd=", upd, "logs=", logs)
        ok = False
    # ...and the reverse: a QLNextRemote seat of the same 1.7.0 package
    # sends the qlnt job first, header and all.
    qr_cmd = ("update_dot", qr_file, "W:/HOME", "1.7.0", "qlnextremote_exe",
              "QLNextRemote", True, [("sibling", qt_file, "qlnexttransfer_exe")])
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 111, [qr_cmd], "ok", qr170, ident=qlnr136)
    if (ops == [('P', qtb), ('Y', ""), ('K', qtb)] + _ql_tail(qrb)
            and staged == [(qtb, qt170), (qrb + ".new", qr170)]
            and staged[0][1][:18] == b"]!QDOS File Header"
            and len(upd) == 1 and upd[0][0] and upd[0][2] == "QLNextRemote"):
        print("PASS qlnt-sibling: a QLNextRemote seat sends the qlnt job "
              "first, with its header, then swaps its own")
    else:
        print("FAIL qlnt-sibling: ops=", ops, "upd=", upd); ok = False
    # A package from before QL Next Transfer (1.3.6) is whole with one job:
    # the QLNextRemote update runs exactly as before, the real job's own
    # bytes passing its banner check.
    qo_cmd = ("update_dot", qo_file, "W:/HOME", "1.3.6", "qlnextremote_exe",
              "QLNextRemote", True, [("put", qo_readme, "README.md")])
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 112, [qo_cmd], "ok", qr136, ident=qlnr135)
    if (ops == [('P', qt_readme_r), ('Y', ""), ('K', qt_readme_r)]
            + _ql_tail(qrb)
            and staged[-1] == (qrb + ".new", qr136)
            and len(upd) == 1 and upd[0][0]):
        print("PASS qlnt-pre170: a 1.3.6 package without the qlnt job still "
              "updates QLNextRemote, no sibling")
    else:
        print("FAIL qlnt-pre170: ops=", ops, "upd=", upd); ok = False

    # Small stand-ins for the refusals and failures below (no bytes move,
    # or they move several times): the same banner shapes.
    ql_h = ql_hdr
    sq_dir = os.path.join(tmp, "qlnt-small", "qlnextremote-1.7.0", "qemulator")
    os.makedirs(sq_dir)
    sq_r = os.path.join(sq_dir, "qlnextremote_exe")
    sq_t = os.path.join(sq_dir, "qlnexttransfer_exe")
    sq_r_b = ql_h + b"\x60\x00" + b"QLNextRemote\x00" + b"1.7.0\x00r"
    sq_t_b = (ql_h + b"\x60\x00" + b"QLNextTransfer\x00" + b"1.7.0\x00"
              + b"A QLNextRemote Listener\x00t")
    open(sq_r, "wb").write(sq_r_b)
    open(sq_t, "wb").write(sq_t_b)
    mis_dir = os.path.join(tmp, "qlnt-mis", "qlnextremote-1.7.0", "qemulator")
    os.makedirs(mis_dir)
    mis_t = os.path.join(mis_dir, "qlnexttransfer_exe")   # QLNextRemote bytes
    mis_r = os.path.join(mis_dir, "qlnextremote_exe")     # QLNextTransfer bytes
    mis_nohdr = os.path.join(mis_dir, "nohdr_qlnexttransfer_exe")
    open(mis_t, "wb").write(sq_r_b)
    open(mis_r, "wb").write(sq_t_b)
    open(mis_nohdr, "wb").write(sq_t_b[30:])

    def _refused(port, cmd, ident, *needles):
        o, s, u, p, l = run_update_scenario(
            port, [cmd, ("quit",)], "ok", sq_t_b, ident=ident)
        good = (o == [('Q', "")] and s == [] and len(u) == 1 and not u[0][0]
                and u[0][2] == "QLNextRemote" and not p
                and all(n in u[0][1] for n in needles))
        return good, o, u

    # The per-file banner, both ways: a qlnexttransfer_exe holding only the
    # QLNextRemote banner, and a qlnextremote_exe carrying QLNextTransfer
    # (the negative check - it contains "QLNextRemote" too, so the banner
    # alone would pass it).
    good, o, u = _refused(
        PORT + 113, ("update_dot", mis_t, "W:/HOME", "1.7.0",
                     "qlnexttransfer_exe", "QLNextRemote", True, []),
        qlnt170, "does not look like a QLNextTransfer 1.7.0 build", mis_t)
    print(("PASS" if good else "FAIL") + " qlnt-banner: a qlnexttransfer_exe "
          "without the QLNextTransfer banner refuses, nothing sent"
          + ("" if good else f" ops={o} upd={u}"))
    ok = ok and good
    good, o, u = _refused(
        PORT + 114, ("update_dot", mis_r, "W:/HOME", "1.7.0",
                     "qlnextremote_exe", "QLNextRemote", True, []),
        qlnr136, "does not look like a QLNextRemote 1.7.0 build", mis_r)
    print(("PASS" if good else "FAIL") + " qlnt-banner-neg: a qlnextremote_exe "
          "that carries QLNextTransfer refuses, though it says QLNextRemote too"
          + ("" if good else f" ops={o} upd={u}"))
    ok = ok and good
    # The sibling's own banner and its QDOS header, before a byte moves.
    good, o, u = _refused(
        PORT + 115, ("update_dot", sq_r, "W:/HOME", "1.7.0",
                     "qlnextremote_exe", "QLNextRemote", True,
                     [("sibling", mis_t, "qlnexttransfer_exe")]),
        qlnr136, "does not look like a QLNextTransfer 1.7.0 build", mis_t)
    print(("PASS" if good else "FAIL") + " qlnt-sib-banner: a qlnt sibling "
          "without its banner refuses, nothing sent"
          + ("" if good else f" ops={o} upd={u}"))
    ok = ok and good
    good, o, u = _refused(
        PORT + 116, ("update_dot", sq_r, "W:/HOME", "1.7.0",
                     "qlnextremote_exe", "QLNextRemote", True,
                     [("sibling", mis_nohdr, "qlnexttransfer_exe")]),
        qlnr136, "does not start with the QDOS executable header",
        "qemulator/qlnexttransfer_exe", mis_nohdr)
    print(("PASS" if good else "FAIL") + " qlnt-sib-header: a headerless "
          "sibling refuses before a byte moves, naming the file to send"
          + ("" if good else f" ops={o} upd={u}"))
    ok = ok and good
    # A sibling the plan names but the disk lacks: refused, QL words.
    good, o, u = _refused(
        PORT + 117, ("update_dot", sq_r, "W:/HOME", "1.7.0",
                     "qlnextremote_exe", "QLNextRemote", True,
                     [("sibling", os.path.join(sq_dir, "gone_exe"),
                       "qlnexttransfer_exe")]),
        qlnr136, "the other QL job is not there", "nothing was sent")
    print(("PASS" if good else "FAIL") + " qlnt-sib-missing: a sibling not on "
          "disk refuses, nothing sent"
          + ("" if good else f" ops={o} upd={u}"))
    ok = ok and good
    # The typed-other rule, both ways: a target named for the OTHER job
    # would be swapped in over it and never started (each job's relaunch
    # rule knows only its own name).
    good, o, u = _refused(
        PORT + 118, ("update_dot", sq_r, "W:/HOME", "1.7.0",
                     "qlnexttransfer_exe", "QLNextRemote", True, []),
        qlnr136, "is the qlnt job's file name", qtb, sq_r)
    print(("PASS" if good else "FAIL") + " qlnt-typed-other: a QLNextRemote "
          "build typed as qlnexttransfer_exe refuses, nothing sent"
          + ("" if good else f" ops={o} upd={u}"))
    ok = ok and good
    good, o, u = _refused(
        PORT + 119, ("update_dot", sq_t, "W:/HOME", "1.7.0",
                     "qlnextremote_exe", "QLNextRemote", True, []),
        qlnt170, "is the qlnextremote job's file name", qrb, sq_t)
    print(("PASS" if good else "FAIL") + " qlnt-typed-other-rev: the qlnt "
          "build typed as qlnextremote_exe refuses, nothing sent"
          + ("" if good else f" ops={o} upd={u}"))
    ok = ok and good

    # QL words for a sibling that fails: the QL deletes the old copy before
    # the put (and a copy that failed its retries too), so HOME may hold NO
    # copy of the other app - name it, and the way back.
    sq_cmd = ("update_dot", sq_t, "W:/HOME", "1.7.0", "qlnexttransfer_exe",
              "QLNextRemote", True, [("sibling", sq_r, "qlnextremote_exe")])
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 120, [sq_cmd, ("quit",)], "ok", sq_t_b, ident=qlnt170,
        pak={'k_bad': {qrb: -1}})
    if (len(upd) == 1 and not upd[0][0] and upd[0][2] == "QLNextRemote"
            and "failed while sending the other QL job " + qrb in upd[0][1]
            and qrb + " may be missing from HOME now" in upd[0][1]
            and "INSTALL_bas" in upd[0][1]
            and "the QL still runs its current build" in upd[0][1]
            and not any(o in ('U', 'V') for o, _a in ops)):
        print("PASS qlnt-sib-fail: a sibling that never verifies -> the QL's "
              "words: the other job may be missing from HOME, INSTALL_bas")
    else:
        print("FAIL qlnt-sib-fail: ops=", ops, "upd=", upd); ok = False
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 121, [sq_cmd], "ok", sq_t_b, ident=qlnt170,
        pak={'kill_at': qrb})
    if (len(upd) == 1 and not upd[0][0] and upd[0][2] == "QLNextRemote"
            and "the session ended while sending the other QL job " + qrb
            in upd[0][1]
            and "in HOME" in upd[0][1] and "INSTALL_bas" in upd[0][1]
            and "on the card" not in upd[0][1]):
        print("PASS qlnt-sib-death: link lost during the sibling -> the QL's "
              "words, in HOME, INSTALL_bas")
    else:
        print("FAIL qlnt-sib-death: ops=", ops, "upd=", upd); ok = False
    # A sibling that LANDED, then the swap refused: the note says HOME.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 122, [sq_cmd], "ren1_osp", sq_t_b, ident=qlnt170)
    if (len(upd) == 1 and not upd[0][0]
            and ("The other QL job " + qrb
                 + " had already been replaced in HOME too.") in upd[0][1]
            and "on the card" not in upd[0][1]):
        print("PASS qlnt-sib-note: a refused swap after the sibling landed "
              "says the other QL job was replaced in HOME")
    else:
        print("FAIL qlnt-sib-note: upd=", upd); ok = False
    # The out-of-reach probe follows the SEAT's own job (9.7.50): a qlnt
    # seat lists HOME for qlnexttransfer_exe and installs it...
    sqt_alone = sq_cmd[:7] + ([],)
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 123, [sqt_alone], "ren1_refuse", sq_t_b, ident=qlnt170,
        ql_ls={"W:/HOME": ["qlnexttransfer_exe.new", "README.md"]})
    if (ops[-3:] == [('L', "W:/HOME"), ('V', qtb + ".new\x00" + qtb),
                     ('Q', "X")]
            and len(upd) == 1 and upd[0][0]
            and "installed as " + qtb in upd[0][1]
            and "EXEC_W win1_HOME_qlnexttransfer_exe" in upd[0][1]):
        print("PASS qlnt-probe: a qlnt seat probes and installs "
              "qlnexttransfer_exe, EXEC_W win1_HOME_qlnexttransfer_exe")
    else:
        print("FAIL qlnt-probe: ops=", ops, "upd=", upd); ok = False
    # ...but never for the OTHER job's name: a qlnt seat's relaunch rule
    # would not start qlnextremote_exe, so no 'L' and the plain failure.
    ops, staged, upd, puts, logs = run_update_scenario(
        PORT + 124, [("update_dot", sq_r, "W:/HOME", "1.7.0",
                      "qlnextremote_exe", "QLNextRemote", True, [])],
        "ren1_refuse", sq_r_b, ident=qlnt170,
        ql_ls={"W:/HOME": ["qlnextremote_exe.new", "README.md"]})
    if (ops[-2:] == [('V', qrb + "\x00" + qrb + ".bak"), ('Q', "")]
            and not any(o == 'L' for o, _a in ops)
            and len(upd) == 1 and not upd[0][0]
            and "installed as" not in upd[0][1]):
        print("PASS qlnt-probe-gate: a qlnt seat never probes for "
              "qlnextremote_exe - no 'L', plain 'Q'")
    else:
        print("FAIL qlnt-probe-gate: ops=", ops, "upd=", upd); ok = False

    # The pure twins agree: the QL flavor table, the first-release table and
    # the job / banner / foreign-banner / due-job helpers answer identically
    # in zxnu_config (the app) and nextsync5 (the console, which imports no
    # app module) - and the values are the ones the QL repo ships.
    _qn = ["qlnexttransfer_exe", "QLNEXTTRANSFER_EXE", "W:/HOME/qlnexttransfer_exe",
           "win1_HOME_qlnexttransfer_exe", "C:\\pkg\\qemulator\\qlnexttransfer_exe",
           "qlnextremote_exe", "W:/HOME/qlnextremote_exe", "qlnexttransfer_exe.bak",
           "qlnexttransfer_exe.new", "myjob_exe", "", None]
    _qv = ["1.3.6", "1.6.9", "1.7.0", "1.7.1", "0.5.0", "", "beta", "1.7", None]
    _qb = [b"", b"QLNextRemote", b"QLNextTransfer", b"QLNextRemote QLNextTransfer"]
    C = zxnu_config
    if (C.QLNR_FLAVORS == ("qlnextremote", "qlnt") == nextsync5.QLNR_FLAVORS
            and C.QLNR_FLAVOR_JOBS == nextsync5.QLNR_FLAVOR_JOBS
            == {"qlnextremote": "qlnextremote_exe", "qlnt": "qlnexttransfer_exe"}
            and C.QLNR_FLAVOR_SINCE == nextsync5.QLNR_FLAVOR_SINCE
            and C.QLNR_FLAVOR_SINCE["qlnt"] == (1, 7, 0)
            and all(C.qlnr_job_flavor(n) == nextsync5._qlnr_job_flavor(n)
                    for n in _qn)
            and all(C.qlnextremote_exe_banner(n) == nextsync5._qlnr_exe_banner(n)
                    for n in _qn)
            and all(C.qlnextremote_exe_foreign_banner(n, b)
                    == nextsync5._qlnr_exe_foreign_banner(n, b)
                    for n in _qn for b in _qb)
            and all(C.qlnextremote_flavors_due(v) == nextsync5._qlnr_flavors_due(v)
                    for v in _qv)
            and C.qlnr_job_flavor("W:/HOME/qlnexttransfer_exe") == "qlnt"
            and C.qlnr_job_flavor("qlnexttransfer_exe.bak") == ""
            and C.qlnextremote_exe_banner("qlnexttransfer_exe") == "QLNextTransfer"
            and C.qlnextremote_exe_banner("myjob_exe") == "QLNextRemote"
            and C.qlnextremote_exe_foreign_banner(
                "qlnextremote_exe", b"QLNextTransfer") == "QLNextTransfer"
            and C.qlnextremote_exe_foreign_banner(
                "qlnexttransfer_exe", b"A QLNextRemote Listener") == ""
            and C.qlnextremote_flavors_due("1.6.9") == ("qlnextremote",)
            and C.qlnextremote_flavors_due("1.7.0") == ("qlnextremote", "qlnt")
            and C.qlnextremote_flavors_due("") == ("qlnextremote", "qlnt")):
        print("PASS qlnt-twins: QL flavors, jobs, first releases, and the job, "
              "banner, foreign-banner and due-job helpers agree across the app "
              "and the console")
    else:
        print("FAIL qlnt-twins:", C.QLNR_FLAVORS, nextsync5.QLNR_FLAVORS,
              [(n, C.qlnr_job_flavor(n), nextsync5._qlnr_job_flavor(n)) for n in _qn],
              [(v, C.qlnextremote_flavors_due(v), nextsync5._qlnr_flavors_due(v))
               for v in _qv])
        ok = False
    # The real (or stand-in) jobs pass their own banner and fail the other's.
    if (C.qlnextremote_exe_banner("qlnexttransfer_exe").encode() in qt170
            and not C.qlnextremote_exe_foreign_banner("qlnexttransfer_exe", qt170)
            and C.qlnextremote_exe_banner("qlnextremote_exe").encode() in qr170
            and not C.qlnextremote_exe_foreign_banner("qlnextremote_exe", qr170)
            and C.qlnextremote_exe_foreign_banner("qlnextremote_exe", qt170)
            and b"QLNextTransfer" not in qr170
            and b"A QLNextRemote Listener" in qt170):
        print("PASS qlnt-blobs: each job carries its own banner; the qlnt one "
              "still names its peer 'A QLNextRemote Listener' (the trap)")
    else:
        print("FAIL qlnt-blobs"); ok = False

    # ── verify-after-put (Settings → Verify CRC, 9.7.3) ────────────────
    # A UI put is followed by the worker's own 'K' exchange as a local_cmds
    # continuation, gated on the session's 'Y' ident (self-probed when nobody
    # asked); a DIFFERENT digest deletes the corrupted copy ('X') and reports
    # the red verdict THEN put_done(False); every doubt ('F', 'F'+OSP,
    # silence, an old listener) keeps the file and reports put_done(True).
    # One put_done per put, in every path - session death included.
    want = "%08X" % (zlib.crc32(put_bytes) & 0xffffffff)
    bad = "%08X" % (zlib.crc32(put_bytes[:-1] + bytes([put_bytes[-1] ^ 0xFF])) & 0xffffffff)
    zxnu_workers.RE_VERIFY_WAIT_FLOOR = 2.0   # read at call time; nothing here waits it out

    def _split(events):
        return ([(e[1], e[2]) for e in events if e[0] == 'put'],
                [e[1] for e in events if e[0] == 'red'],
                [e[1] for e in events if e[0] == 'log'])

    def _order(events):
        # index of the first 'red' and the first 'put' emission
        r = next((i for i, e in enumerate(events) if e[0] == 'red'), None)
        p = next((i for i, e in enumerate(events) if e[0] == 'put'), None)
        return r, p

    # A: verified - the worker self-probes 'Y' (nobody asked), then 'K'.
    vcap, ev = run_verify_scenario(PORT + 12, [("put", putfile, "/ho/"), ("quit",)])
    puts, reds, logs = _split(ev)
    # (9.8.3: the probe names a 9.9.9 dot, so the block question follows.)
    if (vcap.get('ops') == [('P', '/ho/up.bin'), ('Y', ''), ('K', '/ho/up.bin'),
                            ('Y', 'block2'), ('Q', '')]
            and puts == [(True, '/ho/up.bin')] and reds == []
            and "crc32 /ho/up.bin: verifying 2048 bytes on the Next…" in logs
            and f"crc32 /ho/up.bin: {want} — verified" in logs):
        print("PASS vcrc-ok: P, self-probed Y, K, verified, one put_done(True)")
    else:
        print("FAIL vcrc-ok: ops=", vcap.get('ops'), "puts=", puts, "reds=", reds,
              "logs=", logs); ok = False

    # B: the copy on the Next differs -> 'X', red verdict, put_done(False).
    vcap, ev = run_verify_scenario(PORT + 13, [("put", putfile, "/corrupt/"), ("quit",)])
    puts, reds, logs = _split(ev)
    ri, pi = _order(ev)
    if (vcap.get('ops') == [('P', '/corrupt/up.bin'), ('Y', ''), ('K', '/corrupt/up.bin'),
                            ('X', '/corrupt/up.bin'), ('Y', 'block2'), ('Q', '')]
            and puts == [(False, '/corrupt/up.bin')]
            and len(reds) == 1 and "/corrupt/up.bin" in reds[0] and want in reds[0]
            and bad in reds[0] and "has been deleted" in reds[0]
            and ri is not None and pi is not None and ri < pi
            and any("MISMATCH" in ln for ln in logs)):
        print("PASS vcrc-bad: mismatch -> X, red verdict, then put_done(False)")
    else:
        print("FAIL vcrc-bad: ops=", vcap.get('ops'), "puts=", puts, "reds=", reds,
              "order=", (ri, pi), "logs=", logs); ok = False

    # C: mismatch, but the Next refuses the delete ('F' on 'X').
    vcap, ev = run_verify_scenario(PORT + 14, [("put", putfile, "/corrupt/locked.bin"), ("quit",)])
    puts, reds, logs = _split(ev)
    if (vcap.get('ops') == [('P', '/corrupt/locked.bin'), ('Y', ''),
                            ('K', '/corrupt/locked.bin'), ('X', '/corrupt/locked.bin'),
                            ('Y', 'block2'), ('Q', '')]
            and puts == [(False, '/corrupt/locked.bin')]
            and len(reds) == 1 and "could NOT be deleted" in reds[0]
            and "the Next refused the delete" in reds[0]):
        print("PASS vcrc-badlock: refused delete -> red 'could NOT be deleted', put_done(False)")
    else:
        print("FAIL vcrc-badlock: ops=", vcap.get('ops'), "puts=", puts, "reds=", reds); ok = False

    # D: mismatch, the delete refused by ZXNR's OS protection ('F'+OSP on 'X').
    vcap, ev = run_verify_scenario(PORT + 15, [("put", putfile, "/corrupt/osp.bin"), ("quit",)])
    puts, reds, logs = _split(ev)
    if (puts == [(False, '/corrupt/osp.bin')] and len(reds) == 1
            and "OS protection refused the delete" in reds[0]):
        print("PASS vcrc-badosp: OSP-refused delete named in the red verdict")
    else:
        print("FAIL vcrc-badosp: ops=", vcap.get('ops'), "puts=", puts, "reds=", reds); ok = False

    # E: 'F' on 'K' (the file did not open) is doubt, not corruption.
    vcap, ev = run_verify_scenario(PORT + 16, [("put", putfile, "/unv/up.bin"), ("quit",)])
    puts, reds, logs = _split(ev)
    if (vcap.get('ops') == [('P', '/unv/up.bin'), ('Y', ''), ('K', '/unv/up.bin'),
                            ('Y', 'block2'), ('Q', '')]
            and puts == [(True, '/unv/up.bin')] and reds == []
            and any("not verified" in ln and "did not open" in ln for ln in logs)):
        print("PASS vcrc-F: 'F' on K -> not verified, file kept, put_done(True), no X")
    else:
        print("FAIL vcrc-F: ops=", vcap.get('ops'), "puts=", puts, "reds=", reds,
              "logs=", logs); ok = False

    # E2: a well-framed 'O' whose digest is not 8 hex digits is doubt too -
    # the digest-shape guard, never exercised before 9.7.5.
    vcap, ev = run_verify_scenario(PORT + 38, [("put", putfile, "/malformed/up.bin"), ("quit",)])
    puts, reds, logs = _split(ev)
    if (vcap.get('ops') == [('P', '/malformed/up.bin'), ('Y', ''),
                            ('K', '/malformed/up.bin'), ('Y', 'block2'), ('Q', '')]
            and puts == [(True, '/malformed/up.bin')] and reds == []
            and any("not verified" in ln and "malformed digest" in ln for ln in logs)):
        print("PASS vcrc-malformed: short digest on K -> not verified, file kept, "
              "put_done(True), no X")
    else:
        print("FAIL vcrc-malformed: ops=", vcap.get('ops'), "puts=", puts,
              "reds=", reds, "logs=", logs); ok = False

    # 9.7.13: the PC-side protocol trace. The Next's packet-mismatch storm -
    # what hung the 5.9.2 dot - reaches the server as "Restart"/"Retry", so it
    # is diagnosable from here with no bytes spent in the dot. Always on, so a
    # bug nobody can predict is already being recorded when it strikes.
    vcap, ev = run_verify_scenario(PORT + 39, [("put", putfile, "/storm/up.bin"), ("quit",)],
                                   cap={'storm': (2, 3)})
    puts, reds, logs = _split(ev)
    _rst = [ln for ln in logs if "restarted the transfer" in ln]
    _rty = [ln for ln in logs if "asked to retry packet" in ln]
    _sum = [ln for ln in logs if "the link is corrupting data" in ln]
    if (puts == [(True, '/storm/up.bin')]
            and len(_rst) == 3          # 2 up front + 1 after the retries
            and len(_rty) == 3
            and any("3 of the 6 it allows" in ln for ln in _rst)
            and len(_sum) == 1
            and "3 retry/retries and 3 restart(s)" in _sum[0]):
        print("PASS trace-storm: Retry/Restart traced with counts, one summary, "
              "put still completes")
    else:
        print("FAIL trace-storm: puts=", puts, "restarts=", _rst, "retries=", _rty,
              "summary=", _sum); ok = False

    # ...and a CLEAN put says nothing at all - the trace has to be silent in
    # normal use or it is just noise that hides the one time it matters.
    vcap, ev = run_verify_scenario(PORT + 40, [("put", putfile, "/quiet/up.bin"), ("quit",)])
    puts, reds, logs = _split(ev)
    if (puts == [(True, '/quiet/up.bin')]
            and not [ln for ln in logs
                     if "restarted the transfer" in ln or "asked to retry" in ln
                     or "the link is corrupting data" in ln]):
        print("PASS trace-quiet: a healthy put emits no protocol-health lines")
    else:
        print("FAIL trace-quiet: logs=", logs); ok = False

    # F: 'F'+OSP on 'K' (read-side OS protection) - same shape, named.
    vcap, ev = run_verify_scenario(PORT + 17, [("put", putfile, "/ospread/up.bin"), ("quit",)])
    puts, reds, logs = _split(ev)
    if (vcap.get('ops') == [('P', '/ospread/up.bin'), ('Y', ''), ('K', '/ospread/up.bin'),
                            ('Y', 'block2'), ('Q', '')]
            and puts == [(True, '/ospread/up.bin')] and reds == []
            and any("OS protection refused the read" in ln for ln in logs)):
        print("PASS vcrc-Fosp: 'F'+OSP on K -> not verified, OS protection named")
    else:
        print("FAIL vcrc-Fosp: ops=", vcap.get('ops'), "puts=", puts, "reds=", reds,
              "logs=", logs); ok = False

    # G: an old dot (5.9.1) cached by the version arm: no 'K' ever, ONE
    # advisory for the session, every put reported done.
    vcap, ev = run_verify_scenario(
        PORT + 18, [("version",), ("put", putfile, "/ho/"), ("put", putfile, "/ho2/"), ("quit",)],
        cap={'ident': b'Osync' + bytes([0]) + b'5.9.1'})
    puts, reds, logs = _split(ev)
    if (vcap.get('ops') == [('Y', ''), ('P', '/ho/up.bin'), ('P', '/ho2/up.bin'), ('Q', '')]
            and puts == [(True, '/ho/up.bin'), (True, '/ho2/up.bin')] and reds == []
            and sum(1 for ln in logs if "verification skipped" in ln) == 1):
        print("PASS vcrc-old: dot 5.9.1 -> one Y, zero K/X, one advisory, puts done")
    else:
        print("FAIL vcrc-old: ops=", vcap.get('ops'), "puts=", puts, "reds=", reds,
              "logs=", logs); ok = False

    # H: a pre-5.8 listener ignores 'Y' (re-polls): unsupported, unverified.
    vcap, ev = run_verify_scenario(PORT + 19, [("put", putfile, "/ho/"), ("quit",)],
                                   cap={'ident': None})
    puts, reds, logs = _split(ev)
    if (vcap.get('ops') == [('P', '/ho/up.bin'), ('Y', ''), ('Q', '')]
            and puts == [(True, '/ho/up.bin')] and reds == []
            and any("verification skipped" in ln for ln in logs)):
        print("PASS vcrc-noY: silent 'Y' -> no K, advisory, put_done(True)")
    else:
        print("FAIL vcrc-noY: ops=", vcap.get('ops'), "puts=", puts, "reds=", reds,
              "logs=", logs); ok = False

    # I / J: the ZXNR floor - 1.0.8 is asked, 1.0.7 is not.
    vcap, ev = run_verify_scenario(PORT + 20, [("put", putfile, "/ho/"), ("quit",)],
                                   cap={'ident': b'On2n' + bytes([0]) + b'1.0.8'})
    puts, reds, logs = _split(ev)
    if (vcap.get('ops') == [('P', '/ho/up.bin'), ('Y', ''), ('K', '/ho/up.bin'), ('Q', '')]
            and puts == [(True, '/ho/up.bin')] and reds == []
            and f"crc32 /ho/up.bin: {want} — verified" in logs):
        print("PASS vcrc-zxnr: n2n 1.0.8 -> K asked, verified")
    else:
        print("FAIL vcrc-zxnr: ops=", vcap.get('ops'), "puts=", puts, "logs=", logs); ok = False
    vcap, ev = run_verify_scenario(PORT + 21, [("put", putfile, "/ho/"), ("quit",)],
                                   cap={'ident': b'Ohttpbridge' + bytes([0]) + b'1.0.7'})
    puts, reds, logs = _split(ev)
    if (vcap.get('ops') == [('P', '/ho/up.bin'), ('Y', ''), ('Q', '')]
            and puts == [(True, '/ho/up.bin')] and reds == []
            and any("verification skipped" in ln for ln in logs)):
        print("PASS vcrc-zxnrold: httpbridge 1.0.7 -> no K, advisory")
    else:
        print("FAIL vcrc-zxnrold: ops=", vcap.get('ops'), "puts=", puts, "logs=", logs); ok = False

    # K: the toggle off -> the 9.7.2 behaviour, not even a 'Y'.
    vcap, ev = run_verify_scenario(PORT + 22, [("put", putfile, "/ho/"), ("quit",)],
                                   verify=lambda: False)
    puts, reds, logs = _split(ev)
    if (vcap.get('ops') == [('P', '/ho/up.bin'), ('Q', '')]
            and puts == [(True, '/ho/up.bin')] and reds == []):
        print("PASS vcrc-off: verify off -> P, Q only, put_done(True)")
    else:
        print("FAIL vcrc-off: ops=", vcap.get('ops'), "puts=", puts, "reds=", reds); ok = False

    # L: the toggle is read PER PUT (a flip applies to the next file, no restart).
    flag = [True, False]
    vcap, ev = run_verify_scenario(
        PORT + 23, [("put", putfile, "/ho/"), ("put", putfile, "/ho2/"), ("quit",)],
        verify=lambda: flag.pop(0))
    puts, reds, logs = _split(ev)
    if (vcap.get('ops') == [('P', '/ho/up.bin'), ('Y', ''), ('K', '/ho/up.bin'),
                            ('Y', 'block2'), ('P', '/ho2/up.bin'), ('Q', '')]
            and puts == [(True, '/ho/up.bin'), (True, '/ho2/up.bin')] and reds == []):
        print("PASS vcrc-flip: toggle read per put - second put unverified, no restart")
    else:
        print("FAIL vcrc-flip: ops=", vcap.get('ops'), "puts=", puts, "reds=", reds); ok = False

    # M: a bridge put (BridgeReply sink) is exempt - /put + /crc stay the
    # caller's own two-step; no UI put_done either.
    bpv = BridgeReply()
    vcap, ev = run_verify_scenario(PORT + 24, [("put", putfile, "/ho/", bpv), ("quit",)])
    puts, reds, logs = _split(ev)
    bres = bpv.wait(5)
    if (vcap.get('ops') == [('P', '/ho/up.bin'), ('Q', '')]
            and bres == {'ok': True} and puts == [] and reds == []):
        print("PASS vcrc-bridge: bridge put exempt - no Y/K, reply {'ok': True}, no put_done")
    else:
        print("FAIL vcrc-bridge: ops=", vcap.get('ops'), "bres=", bres, "puts=", puts); ok = False

    # N: a listener that answers 'Y' but ignores 'K' (re-polls): no answer,
    # file kept, no X.
    vcap, ev = run_verify_scenario(PORT + 25, [("put", putfile, "/ho/"), ("quit",)],
                                   cap={'k_silent': True})
    puts, reds, logs = _split(ev)
    if (vcap.get('ops') == [('P', '/ho/up.bin'), ('Y', ''), ('K', '/ho/up.bin'),
                            ('Y', 'block2'), ('Q', '')]
            and puts == [(True, '/ho/up.bin')] and reds == []
            and any("no answer" in ln for ln in logs)):
        print("PASS vcrc-Ksilent: ignored K -> no answer, file kept, put_done(True)")
    else:
        print("FAIL vcrc-Ksilent: ops=", vcap.get('ops'), "puts=", puts, "reds=", reds,
              "logs=", logs); ok = False

    # O: the link drops while the 'K' is out: unverified, ONE put_done(True).
    vcap, ev = run_verify_scenario(PORT + 26, [("put", putfile, "/die/up.bin")])
    puts, reds, logs = _split(ev)
    if (vcap.get('ops') == [('P', '/die/up.bin'), ('Y', ''), ('K', '/die/up.bin')]
            and puts == [(True, '/die/up.bin')] and reds == []
            and any("no answer" in ln for ln in logs)):
        print("PASS vcrc-drop: link drop on K -> exactly one put_done(True), no red")
    else:
        print("FAIL vcrc-drop: ops=", vcap.get('ops'), "puts=", puts, "reds=", reds,
              "logs=", logs); ok = False

    # P: the Next hangs up AFTER answering a bad digest, before the 'X' can be
    # served: the finally backstop owes the red verdict + ONE put_done(False).
    vcap, ev = run_verify_scenario(PORT + 27, [("put", putfile, "/corrupt/hangup.bin")])
    puts, reds, logs = _split(ev)
    ri, pi = _order(ev)
    if (vcap.get('ops') == [('P', '/corrupt/hangup.bin'), ('Y', ''), ('K', '/corrupt/hangup.bin')]
            and puts == [(False, '/corrupt/hangup.bin')]
            and len(reds) == 1 and "could NOT be deleted" in reds[0]
            and "session ended" in reds[0]
            and ri is not None and pi is not None and ri < pi):
        print("PASS vcrc-hangup: death before X -> finally reports red, one put_done(False)")
    else:
        print("FAIL vcrc-hangup: ops=", vcap.get('ops'), "puts=", puts, "reds=", reds,
              "order=", (ri, pi), "logs=", logs); ok = False

    # The new signal's shape: put_verify_failed(str).
    seen_v = []
    sv = RemoteExplorerSignals()
    sv.put_verify_failed.connect(seen_v.append, Qt.DirectConnection)
    sv.put_verify_failed.emit("m")
    if seen_v == ["m"]:
        print("PASS vcrc-signal: put_verify_failed(str)")
    else:
        print("FAIL vcrc-signal:", seen_v); ok = False

    # ── the crc-floor twins agree (9.7.17) ───────────────────────────────
    # THREE hand-kept copies of one table now: this worker's, the console
    # server's (nextsync5.py imports no app module on purpose) and the HTTP
    # bridge's (it must host under BOTH, so it imports neither). Discipline
    # has not been enough - the predicates around these constants already
    # diverged in shape - and drift here is not cosmetic: the bridge would
    # tell a far client "this peer cannot verify" about a peer the worker
    # is happily verifying against, which silently disables an integrity
    # check. A tripwire costs one comparison. Precedent: test_deploypak's
    # _twin_agrees.
    _floors = (("zxnu_workers.RE_CRC_FLOORS", zxnu_workers.RE_CRC_FLOORS),
               ("nextsync5.CRC_FLOORS", nextsync5.CRC_FLOORS),
               ("zxnu_http_bridge.BR_CRC_FLOORS",
                zxnu_http_bridge.BR_CRC_FLOORS))
    if all(t[1] == _floors[0][1] for t in _floors):
        print("PASS twin: all three crc-floor tables agree")
    else:
        print("FAIL twin: crc-floor tables have DRIFTED:",
              [(n, t) for n, t in _floors]); ok = False
    # ...and every ZXNR flavor has a floor in them (9.7.49: zxnt from its
    # first build, 1.6.0) - a flavor the tuple knows but the table does
    # not would never be asked 'K' and silently lose the integrity check.
    if (all(f in t[1] for t in _floors for f in zxnu_config.ZXNR_NEX_FLAVORS)
            and all(t[1]["zxnt"] == (1, 6, 0) for t in _floors)):
        print("PASS twin: every ZXNR flavor has a crc floor, zxnt's is 1.6.0")
    else:
        print("FAIL twin: a ZXNR flavor lacks a crc floor:",
              [(n, t) for n, t in _floors]); ok = False
    # ...and every QL flavor too (9.7.50), qlnt at QLNextRemote's OWN floor:
    # the same listener.c answers 'K' in both jobs, and a floor at qlnt's
    # first release would make every pre-release build skip the verify here
    # and the bridge answer 501 "peer has no crc op" - provably old, falsely.
    if (all(f in t[1] for t in _floors for f in zxnu_config.QLNR_FLAVORS)
            and all(t[1]["qlnt"] == t[1]["qlnextremote"] == (0, 1, 0)
                    for t in _floors)):
        print("PASS twin: every QL flavor has a crc floor, qlnt's is "
              "QLNextRemote's 0.1.0")
    else:
        print("FAIL twin: a QL flavor lacks a crc floor:",
              [(n, t) for n, t in _floors]); ok = False

    # And the bridge's strict verdict must never contradict the worker's
    # gate: anything the bridge is willing to call PROVABLY old, the worker
    # must also decline to ask. (The reverse is allowed and expected - the
    # worker is conservative about four kinds of "unknown"; the bridge is
    # only ever sure about one kind of "old".)
    _idents = [("sync", "5.9.1"), ("sync", "5.9.2"), ("sync", "5.10.0"),
               ("n2n", "1.0.7"), ("n2n", "1.0.8"), ("httpbridge", "1.1.9"),
               ("httpbridge", "1.0.7"), ("weird", "9.9.9"),
               ("zxnt", "1.5.9"), ("zxnt", "1.6.0"), ("zxnt", "1.6.1"),
               ("qlnt", "0.0.9"), ("qlnt", "1.3.6"), ("qlnt", "1.7.0"),
               ("sync", "banana"), ("sync", ""), ("", "1.0.8")]
    _bad = [i for i in _idents
            if zxnu_http_bridge.peer_lacks_crc(
                {"ok": True, "type": i[0], "number": i[1]})
            and re_peer_answers_crc(*i)]
    if not _bad:
        print("PASS twin: the bridge never calls a verifiable peer too old")
    else:
        print("FAIL twin: bridge/worker disagree on", _bad); ok = False

    # ── a benched seat stays warm through its neighbour's long put (9.7.18) ──
    # The 2026-09-10 field case: a controller pasted a folder from one seat
    # to another over the HTTP bridge and the idle SOURCE seat died of
    # unanswered polls during the upload leg. Measured here before anything
    # was changed: this server answers a benched seat's EVERY Poll with 'I'
    # while a session-TARGETED put to its neighbour runs (one thread per
    # seat; enqueue_to never moves the baton) — so the polls that stopped
    # arriving were lost on the wire, and the fix was patience on BOTH sides
    # (PEER_SILENCE_LIMIT 45 -> 400 s here, the Next's guard ~35 -> ~300 s).
    # This pins the half that lives here: seat B keeps its seat and never
    # waits more than a beat for an answer while seat A pulls a put slowly.
    _wsig = RemoteExplorerSignals()
    _wq, _wstop, _wctl = queue.Queue(), threading.Event(), {}
    _wt = threading.Thread(target=run_remote_listen_server,
                           args=(_wsig, _wq, _wstop, PORT + 28),
                           kwargs={"control": _wctl}, daemon=True)
    _wt.start()
    time.sleep(0.3)
    _wbig = os.path.join(tmp, "warm.bin")
    open(_wbig, "wb").write(bytes(range(256)) * 256)     # 64 KB = 128 x 512
    _wstats, _wgaps, _wbad = {}, [], []
    _wput, _wres, _wafter = BridgeReply(), None, []
    _sa = _sb = None
    try:
        _sa = socket.create_connection(("127.0.0.1", PORT + 28), timeout=5)
        _sa.sendall(b"Listen")
        assert rx_payload(_sa) == b"Listening"
        time.sleep(0.1)
        _sb = socket.create_connection(("127.0.0.1", PORT + 28), timeout=5)
        _sb.sendall(b"Listen")
        assert rx_payload(_sb) == b"Listening"
        time.sleep(0.3)
        _sida = min(s for s, _ in _wctl['roster']()[1])   # A joined first
        _wputdone = threading.Event()

        def _drive_a():
            # Seat A pulls the put by hand, one packet per "Get" with a pause
            # between pulls so the file takes seconds: the controller's
            # ~10 KB/s relay in miniature, and the window B must survive.
            pkts = 0
            while True:
                _sa.sendall(b"Poll")
                rep = rx_payload(_sa)
                if rep is None:
                    _wstats['err'] = "A closed"
                    break
                if rep[:1] == b'P':
                    t0 = time.monotonic()
                    while not _wput.resolved:
                        time.sleep(0.02)
                        _sa.sendall(b"Get")
                        if rx_payload(_sa) is None:
                            _wstats['err'] = "A closed mid-put"
                            break
                        pkts += 1
                    _wstats['pkts'] = pkts
                    _wstats['secs'] = time.monotonic() - t0
                    break
                time.sleep(0.05)
            _wputdone.set()

        threading.Thread(target=_drive_a, daemon=True).start()
        time.sleep(0.2)
        _wctl['enqueue_to'](_sida, ("put", _wbig, "/x/warm.bin", _wput))
        _last = _t0 = time.monotonic()
        while not _wputdone.is_set() and time.monotonic() - _t0 < 60:
            _sb.sendall(b"Poll")
            rep = rx_payload(_sb)
            now = time.monotonic()
            _wgaps.append(now - _last)
            _last = now
            if rep != b'I':
                _wbad.append(rep)
                break
            time.sleep(0.1)
        _wres = _wput.wait(10)
        _wafter = _wctl['roster']()[1]
    finally:
        _wstop.set()
        for _s in (_sa, _sb):
            if _s is not None:
                try:
                    _s.close()
                except OSError:
                    pass
        _wt.join(timeout=10)
    _wmax = max(_wgaps) if _wgaps else 99.0
    if (_wres and _wres.get('ok') and not _wbad and _wgaps
            and _wmax < 2.5 and (_wstats.get('secs') or 0) >= 1.0
            and len(_wafter) == 2):
        print("PASS warm: benched seat answered on every poll (max gap %.3fs) "
              "through a %.1fs targeted put to its neighbour, and kept its seat"
              % (_wmax, _wstats['secs']))
    else:
        print("FAIL warm: res=", _wres, "bad=", _wbad, "maxgap=", _wmax,
              "stats=", _wstats, "roster_after=", _wafter); ok = False

    shutil.rmtree(tmp, ignore_errors=True)
    print("\nRESULT:", "ALL PASS" if ok else "FAILURES")
    sys.exit(0 if ok else 1)

if __name__ == "__main__":
    main()
