"""9.7.98: a put to a ZX Next Remote 1.30.1+ whose Wi-Fi flow control is live
goes in 1 KB blocks, and to one whose link the Pi of its accelerator carries
in 1.5 KB blocks; that one, told by the digit of the same question what this
side takes, sends a get in 1 KB blocks. 9.8.3: a .sync5 dot 5.9.20+ is asked
too and answers as ZX Next Remote does on its Wi-Fi module. Every other
listener gets the 512-byte blocks, and the very frames, it always got.

Drives the real listen worker against a fake Next whose answers are scripted,
and records every frame the worker sends it. Headless; runs in CI."""
import os
import queue
import socket
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from PySide6.QtCore import QCoreApplication, Qt
from zxnu_config import ZXNR_NEX_FLAVORS
from zxnu_workers import (RE_PUT_BLOCK_ASK, RemoteExplorerSignals, re_peer_tells_put_block,
                          re_put_block, run_remote_listen_server)

FAILS = []
SIZE = 2500          # two 1 KB blocks and a piece; four 512-byte ones and a piece
BLOB = bytes((i * 7 + i // 256) & 0xff for i in range(SIZE))
REMOTE = "c:/tmp/up.bin"
SMALL = [512, 512, 512, 512, 452, 0]
BIG = [1024, 1024, 452, 0]
PI = [1536, 964, 0]                             # the Pi carries the link: "O3"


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


def rx_exact(s, n):
    b = b""
    while len(b) < n:
        c = s.recv(n - len(b))
        if not c:
            raise EOFError("the server closed the link")
        b += c
    return b


def rx_frame(s):
    """(payload, packet number, the raw bytes)."""
    hdr = rx_exact(s, 2)
    body = rx_exact(s, ((hdr[0] << 8) | hdr[1]) - 2)
    assert tuple(body[-3:-1]) == cs(body[:-3])
    return body[:-3], body[-1], hdr + body


class FakeNext:
    """A Listener: its 'Y' answer (None: too old for the op, it just polls
    on), its answer to 'Y' + "block2" (None: likewise), and what it does to
    the blocks of its first put: ``bad`` = {how many-th block received: what
    it says instead of taking it}. The pull loop is fsrv.c fs_put's."""

    def __init__(self, ident, block=None, bad=None, puts=1):
        self.ident, self.block, self.bad = ident, block, dict(bad or {})
        self.puts = puts
        self.cmds, self.raw = [], []          # commands (idles left out); the put's frames
        self.sizes, self.files = [], []
        self.gets = []                        # the 'D' blocks' sizes, a list a get

    def run(self, s):
        s.sendall(b"Listen")
        assert rx_frame(s)[0] == b"Listening"
        while len(self.files) < self.puts:
            time.sleep(0.003)
            s.sendall(b"Poll")
            cmd, _pkt, raw = rx_frame(s)
            if cmd == b"I":
                continue
            self.cmds.append(cmd)
            self.raw.append(raw)
            if cmd[0:1] == b"Y":
                ans = self.ident if cmd == b"Y" else self.block
                if ans is None:
                    continue
                s.sendall(frame(ans, 0))
                assert rx_frame(s)[0] == b"Ok"
            elif cmd[0:1] == b"P":
                self.pull(s)
            elif cmd[0:1] == b"G":
                self.send_file(s, cmd[1:])
            else:
                raise AssertionError("unscripted command %r" % cmd)

    def send_file(self, s, name):
        """fsrv.c fs_send_file, its 'D' blocks of the size a Listener on the
        Pi's link takes from the question's digit; 512 for any other."""
        big = self.block == b"O3" and b"Yblock2" in self.cmds
        step = 1024 if big else 512
        blocks = [b"N" + SIZE.to_bytes(4, "little") + bytes([len(name)]) + name]
        blocks += [b"D" + BLOB[i:i + step] for i in range(0, SIZE, step)] + [b"E", b"B"]
        self.gets.append([len(b) - 1 for b in blocks if b[0:1] == b"D"])
        for i, b in enumerate(blocks):
            s.sendall(frame(b, i))
            assert rx_frame(s)[:2] == (b"Ok", i)

    def pull(self, s):
        sizes, data, want, word = [], b"", 0, b"Get"
        seen = 0
        while True:
            time.sleep(0.002)
            s.sendall(word)
            payload, pkt, raw = rx_frame(s)
            self.raw.append(raw)
            seen += 1
            sizes.append(len(payload))
            say = self.bad.pop(seen, None)
            if say == "Restart":
                s.sendall(b"Restart")
                assert rx_frame(s)[0] == b"Back"
                data, want, word = b"", 0, b"Get"
                continue
            if say:                             # a damaged block: not taken
                word = say
                continue
            assert pkt == want & 0xff, "packet %d, wanted %d" % (pkt, want)
            if not payload:
                break
            data += payload
            want += 1
            word = b"Get"
        self.sizes.append(sizes)
        self.files.append(data)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def run(fake, ask_version=True, get=None):
    """One session: (optionally) the version query, (optionally) a get into the
    folder ``get``, then ``fake.puts`` puts of BLOB. Returns the put_done
    reports."""
    local = os.path.join(tempfile.mkdtemp(prefix="putblock_"), "up.bin")
    with open(local, "wb") as f:
        f.write(BLOB)
    sig = RemoteExplorerSignals()
    done = []
    sig.put_done.connect(lambda ok, r: done.append((ok, r)), Qt.DirectConnection)
    q = queue.Queue()
    if ask_version:
        q.put(("version",))
    if get:
        q.put(("get", REMOTE, get))
    for _ in range(fake.puts):
        q.put(("put", local, REMOTE))
    stop = threading.Event()
    port = free_port()
    t = threading.Thread(target=run_remote_listen_server, args=(sig, q, stop, port),
                         kwargs={"verify_crc": lambda: False}, daemon=True)
    t.start()
    time.sleep(0.3)
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    s.settimeout(10)
    try:
        fake.run(s)
        time.sleep(0.2)
    finally:
        stop.set()
        s.close()
        t.join(timeout=5)
    return done


def test_helpers():
    tells = re_peer_tells_put_block
    for flavor in ZXNR_NEX_FLAVORS:
        check("%s 1.30.1 knows the question, 1.30.0 does not" % flavor,
              tells((flavor, "1.30.1")) and not tells((flavor, "1.30.0")))
    check("a later build knows it", tells(("n2n", "2.0.0")))
    check(".sync5 5.9.20 knows the question, 5.9.19 does not",
          tells(("sync", "5.9.20")) and tells(("Sync ", "5.10.0")) and tells(("sync", "6.0.0"))
          and not tells(("sync", "5.9.19")) and not tells(("sync", "1.30.1")))
    check("nor a QL", not tells(("qlnextremote", "9.9.9")) and not tells(("qlnt", "9.9.9")))
    check("nor an ident never asked, refused or malformed",
          not any(tells(i) for i in (None, ("", ""), ("n2n", ""), ("n2n", "beta"),
                                     ("n2n", "1.31"), ("n2n", "1.30.1 x"))))
    check("the answer: 512-byte units, between the base and 1.5 KB",
          [re_put_block(b"O" + d, 512) for d in (b"0", b"1", b"2", b"3", b"4", b"9")]
          == [512, 512, 1024, 1536, 1536, 1536])
    check("the question: the old word, and one digit behind it", RE_PUT_BLOCK_ASK == b"block2")
    check("anything else leaves the base",
          [re_put_block(a, 512) for a in (b"", b"O", b"F", b"F2", b"Ox", b"O22", b"On2n\x001.30.1")]
          == [512] * 7)


def test_old_peers():
    """What an older listener receives, whole: the version question it has
    always had, the put, and 512-byte blocks."""
    size = b"\x00" + (b"%08X" % SIZE)
    bare = b"P" + REMOTE.encode()
    blocks = [frame(BLOB[o:o + 512], i) for i, o in enumerate(range(0, SIZE, 512))] + [frame(b"", 5)]
    for name, ident, put in (
            ("ZX Next Remote 1.30.0", b"On2n\x001.30.0", bare + size),
            ("ZX Next Transfer 1.29.1", b"Ozxnt\x001.29.1", bare + size),
            ("the bridge flavor 1.12.3", b"Ohttpbridge\x001.12.3", bare),
            (".sync5 5.9.19", b"Osync\x005.9.19", bare + size),
            (".sync5 5.9.16", b"Osync\x005.9.16", bare),
            ("QLNextRemote", b"Oqlnextremote\x001.7.0", bare),
            ("a listener too old for 'Y'", None, bare)):
        f = FakeNext(ident, block=b"O2")      # (it would say yes, were it asked)
        done = run(f)
        check("%s: the very frames it always got" % name,
              f.raw == [frame(b"Y"), frame(put)] + blocks, (f.cmds, f.sizes))
        check("%s: the file is whole, reported once" % name,
              f.files == [BLOB] and done == [(True, REMOTE)], done)
    f = FakeNext(b"On2n\x001.30.1", block=b"O2")
    run(f, ask_version=False)
    check("a seat nobody asked: no question sent for it, 512-byte blocks",
          f.raw == [frame(bare)] + blocks and f.files == [BLOB], f.cmds)


def test_new_peer():
    f = FakeNext(b"Ozxnt\x001.30.1", block=b"O2", puts=2)
    done = run(f)
    check("1.30.1 with flow control: asked once, before the put",
          [c[:6] for c in f.cmds] == [b"Y", b"Yblock", b"Pc:/tm", b"Pc:/tm"]
          and f.cmds[1] == b"Yblock2", f.cmds)
    check("and both files go in 1 KB blocks", f.sizes == [BIG, BIG], f.sizes)
    check("whole, and reported", f.files == [BLOB, BLOB] and done == [(True, REMOTE)] * 2, done)
    f = FakeNext(b"On2n\x001.30.1", block=b"O1")
    run(f)
    check("1.30.1 without flow control: 512-byte blocks",
          f.sizes == [SMALL] and f.files == [BLOB], f.sizes)
    f = FakeNext(b"On2n\x001.30.1", block=None)
    run(f)
    check("a question that is not answered costs nothing but the size",
          f.sizes == [SMALL] and f.files == [BLOB], f.sizes)


def test_the_dot():
    """9.8.3: the .sync5 dot from 5.9.20. Its put command carries the size
    (5.9.17), the question comes once, before it."""
    put = b"P" + REMOTE.encode() + b"\x00" + (b"%08X" % SIZE)
    f = FakeNext(b"Osync\x005.9.20", block=b"O2", puts=2)
    done = run(f)
    check(".sync5 5.9.20 with flow control: asked once, before the put",
          f.cmds == [b"Y", b"Yblock2", put, put], f.cmds)
    check("and both files go in 1 KB blocks", f.sizes == [BIG, BIG], f.sizes)
    check("whole, and reported", f.files == [BLOB, BLOB] and done == [(True, REMOTE)] * 2, done)
    f = FakeNext(b"Osync\x005.9.20", block=b"O1")
    run(f)
    blocks = [frame(BLOB[o:o + 512], i) for i, o in enumerate(range(0, SIZE, 512))] + [frame(b"", 5)]
    check(".sync5 5.9.20 without flow control (an N-GO): asked, and 512-byte blocks",
          f.sizes == [SMALL] and f.files == [BLOB], f.sizes)
    check("...the frames a 5.9.19 gets, and the question",
          f.raw == [frame(b"Y"), frame(b"Yblock2"), frame(put)] + blocks, f.cmds)
    f = FakeNext(b"Osync\x005.9.20", block=b"O3")
    run(f)
    check("a dot that said 3 would be served 1.5 KB (its frames hold 2043 bytes)",
          f.sizes == [PI] and f.files == [BLOB], f.sizes)
    f = FakeNext(b"Osync\x005.9.20", block=b"O2", bad={1: b"Retry"}, puts=2)
    done = run(f)
    check("its first 1 KB block damaged: the same packet again at 512, and the session stays there",
          f.sizes == [[1024] + SMALL, SMALL] and f.files == [BLOB, BLOB]
          and done == [(True, REMOTE)] * 2, f.sizes)
    f = FakeNext(b"Osync\x005.9.20", block=b"O2", bad={2: "Restart"})
    run(f)
    check("its restart (a packet number that does not match): from the top, at 512",
          f.sizes == [[1024, 1024] + SMALL] and f.files == [BLOB], f.sizes)
    f = FakeNext(b"Osync\x005.9.20", block=b"O2")
    run(f, ask_version=False)
    check("a dot nobody asked the version of: no question, 512-byte blocks",
          f.cmds == [b"P" + REMOTE.encode()] and f.sizes == [SMALL] and f.files == [BLOB], f.cmds)


def test_the_pi():
    """The Listener's link is the Pi's: '3', and a get in 1 KB blocks."""
    for block, sizes, got in ((b"O3", PI, [1024, 1024, 452]), (b"O2", BIG, [512] * 4 + [452]),
                              (b"O1", SMALL, [512] * 4 + [452])):
        f = FakeNext(b"Ozxnt\x001.32.2", block=block, puts=1)
        down = tempfile.mkdtemp(prefix="getblock_")
        done = run(f, get=down)
        with open(os.path.join(down, "up.bin"), "rb") as fh:
            whole = fh.read() == BLOB
        check("%s: the get's blocks as they come, the file whole" % block.decode(),
              f.gets == [got] and whole, f.gets)
        check("%s: the put's blocks" % block.decode(), f.sizes == [sizes] and f.files == [BLOB]
              and done == [(True, REMOTE)], f.sizes)
    f = FakeNext(b"Ozxnt\x001.32.2", block=b"O3", bad={1: b"Retry"}, puts=2)
    done = run(f)
    check("a 1.5 KB block damaged: the same packet again at 512, and the session stays there",
          f.sizes == [[1536] + SMALL, SMALL] and f.files == [BLOB, BLOB]
          and done == [(True, REMOTE)] * 2, f.sizes)
    f = FakeNext(b"Ozxnt\x001.32.2", block=b"O3", bad={2: b"Retry"})
    run(f)
    check("the last block, of 964 bytes, damaged: sent again as it was",
          f.sizes == [[1536, 964, 964, 0]] and f.files == [BLOB], f.sizes)


def test_fall_back():
    f = FakeNext(b"On2n\x001.30.1", block=b"O2", bad={1: b"Retry"}, puts=2)
    done = run(f)
    check("the first block damaged: the same packet again, at 512",
          f.sizes[0] == [1024, 512, 512, 512, 512, 452, 0], f.sizes)
    check("the next file stays at 512", f.sizes[1] == SMALL, f.sizes)
    check("both whole", f.files == [BLOB, BLOB] and done == [(True, REMOTE)] * 2, done)
    f = FakeNext(b"On2n\x001.30.1", block=b"O2", bad={2: b"Retry", 3: b"Retry"})
    run(f)
    check("a block damaged in the middle, and its resend too",
          f.sizes == [[1024, 1024, 512, 512, 512, 452, 0]] and f.files == [BLOB], f.sizes)
    f = FakeNext(b"On2n\x001.30.1", block=b"O2", bad={3: b"Retry"})
    done = run(f)
    check("the file's last block damaged: sent again as it was",
          f.sizes == [[1024, 1024, 452, 452, 0]] and f.files == [BLOB]
          and done == [(True, REMOTE)], f.sizes)
    f = FakeNext(b"On2n\x001.30.1", block=b"O2", bad={2: "Restart"})
    run(f)
    check("a restart: from the top, at 512",
          f.sizes == [[1024, 1024] + SMALL] and f.files == [BLOB], f.sizes)


def main():
    QCoreApplication.instance() or QCoreApplication(sys.argv)
    test_helpers()
    test_old_peers()
    test_new_peer()
    test_the_dot()
    test_the_pi()
    test_fall_back()
    print("RESULT:", "ALL CHECKS PASSED" if not FAILS else "FAILED: %s" % FAILS)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
