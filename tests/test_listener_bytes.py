"""Every byte ZX-Next-Unite sends to a Listener that is not asked for bigger
blocks, compared with a recording made BEFORE the question had a digit
(listener_bytes.json, beside this file).

One whole session a peer, driven through the real listen worker: the ident,
the drives, the free room, listings, a mkdir, puts and gets (their CRC check
on), a CRC, a file size, a copy, a rename, deletes, a folder's delete, a
self-update and the quit it ends with. The fake Listener has a small file
system and speaks fsrv.c's side of docs/PROTOCOL.md; for each peer its ident,
and what it does not know, are that peer's.

The peers: the .sync5 dot (its two generations of put), both QL jobs, ZX Next
Remote and ZX Next Transfer before 1.30.1, a seat that never answers 'Y' and
one whose ident is garbage: the very same bytes. And a ZX Next Remote 1.30.1
or later, which is asked: one frame differs, "Yblock" that is now "Yblock2",
and nothing else (its answers are an old build's, "O1" and "O2").

9.8.3: the .sync5 dot is asked from its 5.9.20. Nothing was recorded for it:
it is held to the 5.9.19 dot's recording. Without flow control (an N-GO, "O1")
its frames are that recording's with the question (and the "Ok" given to its
answer) added; with it ("O2") the
same holds for every frame but the puts' data, which comes in 1 KB blocks.

The idle 'I' frames are left out of the comparison - how many there are is a
matter of milliseconds - and each is checked to be the one it always was.

    python tests/test_listener_bytes.py            compare (runs in CI)
    python tests/test_listener_bytes.py --record   write the recording: only
                                                   from a build whose bytes
                                                   are the ones to keep
"""
import binascii
import json
import os
import queue
import socket
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.environ.get("UNITE_UNDER_TEST") or os.path.join(HERE, ".."))
from PySide6.QtCore import QCoreApplication, Qt
from zxnu_workers import RemoteExplorerSignals, run_remote_listen_server

GOLDEN = os.environ.get("UNITE_GOLDEN") or os.path.join(HERE, "listener_bytes.json")
FAILS = []
DOT_DATA = set()        # where the puts' data sits in the 5.9.19 dot's recording
BLOB = bytes((i * 7 + i // 256) & 0xff for i in range(5000))
IDLE = None                                     # frame(b"I"), below


def check(name, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "  " + repr(detail)))
    if not cond:
        FAILS.append(name)


def cs(p):
    c0 = c1 = 0
    for x in p:
        c0 = (c0 ^ x) & 0xff
        c1 = (c1 + c0) & 0xff
    return c0, c1


def frame(payload, pkt=0):
    c0, c1 = cs(payload)
    return (len(payload) + 5).to_bytes(2, "big") + bytes(payload) + bytes([c0, c1, pkt & 0xff])


IDLE = frame(b"I")

#: name: (the 'Y' answer or None, what it says to "block", unknown opcodes)
PEERS = {
    ".sync5 5.9.19": (b"Osync\x005.9.19", None, b""),
    ".sync5 5.9.16": (b"Osync\x005.9.16", None, b""),
    ".sync5 5.7, no ident": (None, None, b"YKU"),
    "QLNextRemote 1.7.0": (b"Oqlnextremote\x001.7.0", None, b""),
    "QL Next Transfer 1.7.0": (b"Oqlnt\x001.7.0", None, b""),
    "ZX Next Remote n2n 1.30.0": (b"On2n\x001.30.0", None, b""),
    "ZX Next Transfer 1.29.1": (b"Ozxnt\x001.29.1", None, b""),
    "the bridge flavor 1.12.3": (b"Ohttpbridge\x001.12.3", None, b""),
    "an ident that is no ident": (b"F", None, b""),
    "asked: 1.30.1, no flow control": (b"On2n\x001.30.1", b"O1", b""),
    "asked: 1.31.1, flow control": (b"Ozxnt\x001.31.1", b"O2", b""),
    ".sync5 5.9.20, no flow control": (b"Osync\x005.9.20", b"O1", b""),
    ".sync5 5.9.20, flow control": (b"Osync\x005.9.20", b"O2", b""),
}
#: the recording the 5.9.20 dot is held to
DOT_BEFORE = ".sync5 5.9.19"


class Listener:
    def __init__(self, sock, ident, block, unknown):
        self.s, self.ident, self.block, self.unknown = sock, ident, block, unknown
        self.sent, self.idles_ok = [], True     # the frames Unite sent, whole
        self.data_at = set()                    # which of them are a put's data
        self.files = {"c:/a/one.bin": BLOB, "c:/a/two.txt": b"two"}
        self.dirs = {"c:/a", "c:/a/b", "c:/dot"}

    def rx_exact(self, n):
        b = b""
        while len(b) < n:
            c = self.s.recv(n - len(b))
            if not c:
                raise EOFError("closed")
            b += c
        return b

    def rx(self):
        hdr = self.rx_exact(2)
        raw = hdr + self.rx_exact(int.from_bytes(hdr, "big") - 2)
        assert tuple(raw[-3:-1]) == cs(raw[2:-3]), raw[:20]
        payload = raw[2:-3]
        if payload == b"I":
            self.idles_ok = self.idles_ok and raw == IDLE
        else:
            self.sent.append(raw)
        return payload, raw[-1]

    def reply(self, *blocks):
        for i, b in enumerate(blocks):
            self.s.sendall(frame(b, i))
            assert self.rx() == (b"Ok", i & 0xff)

    def run(self):
        self.s.sendall(b"Listen")
        self.rx()
        while True:
            time.sleep(0.002)
            self.s.sendall(b"Poll")
            cmd, _ = self.rx()
            op, arg = cmd[:1], cmd[1:]
            if op == b"I" or op in self.unknown:
                continue
            if op == b"Q":
                return
            getattr(self, "do_" + op.decode())(arg.decode("latin-1"))

    def do_Y(self, a):
        ans = self.block if a else self.ident
        if ans is not None:                     # (None: asked what it never is)
            self.reply(ans)

    def do_W(self, _a):
        self.reply(b"OCCD")

    def do_Z(self, _a):
        self.reply(b"O" + (123456).to_bytes(4, "little"))

    def do_S(self, _a):
        self.reply(b"O" + (1).to_bytes(4, "little") + bytes(4) + (5000).to_bytes(4, "little") + bytes(2))

    def do_L(self, a):
        a = a.rstrip("/")
        rows = b""
        for d in sorted(self.dirs):
            if d.rpartition("/")[0] == a:
                n = d.rpartition("/")[2].encode()
                rows += b"\x01" + bytes(4) + bytes([len(n)]) + n
        for f in sorted(self.files):
            if f.rpartition("/")[0] == a:
                n = f.rpartition("/")[2].encode()
                rows += b"\0" + len(self.files[f]).to_bytes(4, "little") + bytes([len(n)]) + n
        self.reply(*([b"D" + rows] if rows else []), b"E") if a in self.dirs else self.reply(b"F")

    def do_G(self, a):
        blocks = []
        for f in sorted(self.files):
            if f == a or f.startswith(a.rstrip("/") + "/"):
                d, n = self.files[f], f.encode()
                blocks.append(b"N" + len(d).to_bytes(4, "little") + bytes([len(n)]) + n)
                blocks += [b"D" + d[i:i + 512] for i in range(0, len(d), 512)] + [b"E"]
        self.reply(*blocks, b"B")

    def do_P(self, a):
        data, want = b"", 0
        while True:
            self.s.sendall(b"Get")
            payload, pkt = self.rx()
            self.data_at.add(len(self.sent) - 1)
            assert pkt == want & 0xff
            if not payload:
                break
            data, want = data + payload, want + 1
        self.files[a.split("\0")[0]] = data

    def do_K(self, a):
        self.reply(b"O%08X" % binascii.crc32(self.files[a]) if a in self.files else b"F")

    def do_M(self, a):
        self.dirs.add(a)
        self.reply(b"O")

    def do_R(self, a):
        self.dirs.discard(a)
        self.reply(b"O")

    def do_X(self, a):
        self.reply(b"O" if self.files.pop(a, None) is not None else b"F")

    def do_V(self, a):
        old, new = a.split("\0")[:2]
        ok = old in self.files
        if ok:
            self.files[new] = self.files.pop(old)
        self.reply(b"O" if ok else b"F")

    def do_C(self, a):
        src, dst = a.split("\0")[:2]
        self.files[dst] = self.files[src]
        self.reply(b"D" + dst.encode(), b"O")

    def do_U(self, _a):
        self.reply(b"O")


def session(peer):
    """One session with `peer`: the frames Unite sent it, and the file a get
    brought back."""
    tmp = tempfile.mkdtemp(prefix="lbytes_")
    up = os.path.join(tmp, "up.bin")
    dot = os.path.join(tmp, "sync5")
    for name, data in ((up, BLOB), (dot, BLOB[:3000][::-1])):
        with open(name, "wb") as f:
            f.write(data)
    down = os.path.join(tmp, "down")
    q = queue.Queue()
    for cmd in (("version",), ("drives",), ("free", "C"), ("ls", "c:/a"), ("mkdir", "c:/a/new"),
                ("put", up, "c:/a/new/up.bin"), ("get", "c:/a/one.bin", down), ("crc", "c:/a/one.bin"),
                ("put", up, "c:/a/up2.bin"), ("get", "c:/a", down), ("fsize", "c:/a"),
                ("rcpy", "c:/a/two.txt", "c:/a/three.txt"), ("rename", "c:/a/three.txt", "c:/a/four.txt"),
                ("rm", "c:/a/four.txt"), ("rmdir", "c:/a/b"), ("rmtree", "c:/a/new"),
                ("update_dot", dot, "c:/dot", "5.9.99"), ("quit",)):
        q.put(cmd)
    sig = RemoteExplorerSignals()
    puts = []
    sig.put_done.connect(lambda ok, r: puts.append((ok, r)), Qt.DirectConnection)
    stop = threading.Event()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    t = threading.Thread(target=run_remote_listen_server, args=(sig, q, stop, port),
                         kwargs={"verify_crc": lambda: True}, daemon=True)
    t.start()
    time.sleep(0.3)
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.settimeout(20)
    fake = Listener(sock, *PEERS[peer])
    try:
        fake.run()
    finally:
        stop.set()
        sock.close()
        t.join(timeout=8)
    with open(os.path.join(down, "one.bin"), "rb") as f:
        whole = f.read() == BLOB
    return fake, whole, puts


def lines(frames):
    """A frame a line: its length, its CRC-32 whole, and its first bytes to read."""
    return ["%d %08X %s" % (len(f), binascii.crc32(f), f[2:-3][:40].decode("latin-1").encode("unicode_escape").decode())
            for f in frames]


def main():
    QCoreApplication.instance() or QCoreApplication(sys.argv)
    record = "--record" in sys.argv
    golden = {}
    if not record:
        with open(GOLDEN, encoding="ascii") as f:
            golden = json.load(f)
    for peer in PEERS:
        fake, whole, puts = session(peer)
        got = lines(fake.sent)
        check("%s: the session ran whole" % peer,
              whole and fake.idles_ok and puts == [(True, "c:/a/new/up.bin"), (True, "c:/a/up2.bin")]
              and fake.sent[-1][2:3] == b"Q" and fake.files.get("c:/a/up2.bin") == BLOB, (whole, fake.idles_ok, puts))
        if record:
            golden[peer] = got
            continue
        if peer.startswith(".sync5 5.9.20"):
            was = golden[DOT_BEFORE]
            at = [i for i, f in enumerate(fake.sent) if f[2:-3] == b"Yblock2"]
            check("%s: asked once, with the digit" % peer, len(at) == 1, at)
            at = at[:1] + [i + 1 for i in at[:1]]       # ...and the "Ok" its answer is given
            check("%s: its answer taken" % peer, [fake.sent[i][2:-3] for i in at[1:]] == [b"Ok"])
            rest = [x for i, x in enumerate(got) if i not in at]
            if fake.block == b"O1":
                check("%s: the %d frames a 5.9.19 gets, and the question" % (peer, len(was)),
                      rest == was, [d for d in zip(was, rest) if d[0] != d[1]][:3])
                DOT_DATA.update(i - 2 * (i > at[0]) for i in fake.data_at)
            else:
                data = [fake.sent[i][2:-3] for i in sorted(fake.data_at)]
                check("%s: outside the puts' data, the frames a 5.9.19 gets" % peer,
                      bool(DOT_DATA) and [x for i, x in enumerate(got) if i not in at and i not in fake.data_at]
                      == [x for i, x in enumerate(was) if i not in DOT_DATA])
                check("%s: the data in 1 KB blocks" % peer,
                      max(map(len, data)) == 1024 and len(data) < len(DOT_DATA), sorted(set(map(len, data))))
            continue
        was = golden[peer]
        if peer.startswith("asked"):
            at = [i for i, f in enumerate(fake.sent) if f[2:-3] == b"Yblock2"]
            check("%s: asked once, with the digit" % peer, len(at) == 1, at)
            old = lines([frame(b"Yblock")])
            check("%s: ...and that frame is the only one that differs" % peer,
                  got[:at[0]] + old + got[at[0] + 1:] == was if at else False,
                  [d for d in zip(was, got) if d[0] != d[1]][:3])
        else:
            check("%s: the %d frames it always got, byte for byte" % (peer, len(was)), got == was,
                  [d for d in zip(was, got) if d[0] != d[1]][:3])
            check("%s: never asked" % peer, not any(f[2:].startswith(b"Yblock") for f in fake.sent))
    if record and not FAILS:
        with open(GOLDEN, "w", encoding="ascii", newline="\n") as f:
            f.write(json.dumps(golden, indent=1) + "\n")
        print("recorded:", {k: len(v) for k, v in golden.items()})
    print("RESULT:", "ALL CHECKS PASSED" if not FAILS else "FAILED: %s" % FAILS)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
