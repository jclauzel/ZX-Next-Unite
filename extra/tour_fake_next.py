"""A stand-in for a Next running `.sync5 -listen`, for tour_capture.py --live.

It dials the app's Remote Explorer server and serves a small in-memory SD
card over the real wire protocol, so the live showcase GIF can be recorded
with no Next, no emulator and nothing personal on screen. Only what the
Remote Explorer asks while it is filmed is answered: who are you (Y), drives
(W), free space (Z), list (L), get (G), put (P), CRC (K), make folder (M),
delete (X / R) and rename (V). A test tool: the app never imports it.
"""
import socket
import threading
import time
import zlib

BLOCK = 512
FILLER = b"ZX Next Unite demo file - not a real program.   "


def demo_file(size):
    return (FILLER * (size // len(FILLER) + 1))[:size]


def demo_card():
    """The card shown on the Next's side: folders are dicts, files bytes."""
    return {
        "apps": {"tools": {}, "wifi": {}},
        "demos": {"PowerRun.nex": demo_file(65536)},
        "docs": {"readme.txt": demo_file(1024)},
        "dot": {"sync5": demo_file(35000)},
        "games": {"GALACTUS.nex": demo_file(98304),
                  "WarOfTheRing.nex": demo_file(131072)},
        "music": {"title.pt3": demo_file(9216), "ingame.pt3": demo_file(12288),
                  "gameover.pt3": demo_file(5120)},
        "nextzxos": {"autoexec.bas": demo_file(512)},
        "readme.txt": demo_file(1024),
    }


def _checksums(payload):
    c0 = c1 = 0
    for b in payload:
        c0 = (c0 ^ b) & 0xFF
        c1 = (c1 + c0) & 0xFF
    return bytes((c0, c1))


class FakeNext(threading.Thread):
    """Connects to 127.0.0.1:*port* and serves *card* until stop() or a 'Q'.

    block_s is the pause per 512-byte block: a loopback transfer would be
    over before a single frame showed its progress bar.
    """

    def __init__(self, port, version, card=None, block_s=0.02):
        super().__init__(daemon=True)
        self.port, self.version, self.block_s = port, version, block_s
        self.card = demo_card() if card is None else card
        self.error = None
        self._stopping = threading.Event()
        self._sock = None

    def stop(self):
        self._stopping.set()
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def run(self):
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=10) as s:
                self._sock = s
                s.sendall(b"Listen")
                if self._rx() != b"Listening":
                    raise ConnectionError("no Listening answer")
                while not self._stopping.is_set():
                    time.sleep(0.02)
                    s.sendall(b"Poll")
                    if self._serve(self._rx()) is False:
                        return
        except Exception as ex:
            if not self._stopping.is_set():
                self.error = ex

    # --- framing -------------------------------------------------------------
    def _exact(self, n):
        out = b""
        while len(out) < n:
            part = self._sock.recv(n - len(out))
            if not part:
                raise ConnectionError("the app closed the link")
            out += part
        return out

    def _rx(self):
        total = int.from_bytes(self._exact(2), "big")
        return self._exact(total - 2)[:-3]          # 2 checksums, packet number

    def _push(self, payload, pkt=0):
        self._sock.sendall((len(payload) + 5).to_bytes(2, "big") + payload
                           + _checksums(payload) + bytes((pkt & 0xFF,)))
        if self._rx()[:1] != b"O":
            raise ConnectionError("block refused")

    # --- the card ------------------------------------------------------------
    @staticmethod
    def _parts(path):
        if path[1:2] == ":":
            path = path[2:]
        return [p for p in path.split("/") if p and p != "."]

    def _node(self, path):
        node = self.card
        for part in self._parts(path):
            node = node.get(part) if isinstance(node, dict) else None
        return node

    def _parent(self, path):
        parts = self._parts(path)
        node = self._node("/".join(parts[:-1]))
        return (node, parts[-1]) if parts and isinstance(node, dict) else (None, "")

    def _status(self, ok):
        self._push(b"O" if ok else b"F")

    # --- commands ------------------------------------------------------------
    def _serve(self, cmd):
        op = cmd[:1]
        args = cmd[1:].decode(errors="replace").split("\0")
        path = args[0]
        if op == b"Q":
            return False
        if op == b"Y" and not path:
            self._push(b"Osync\0" + self.version.encode())
        elif op == b"Y":
            self._push(b"O1")       # the put-block question (.sync5 5.9.20): 512
        elif op == b"W":
            self._push(b"OCCM")                     # on C:, with C: and M:
        elif op == b"Z":
            self._push(b"O" + (3_100_000).to_bytes(4, "little"))
        elif op == b"L":
            self._list(path)
        elif op == b"G":
            self._send(path)
        elif op == b"P":
            self._receive(path)
        elif op == b"K":
            data = self._node(path)
            self._push(b"O%08X" % zlib.crc32(data) if isinstance(data, bytes) else b"F")
        elif op == b"M":
            parent, name = self._parent(path)
            if parent is not None:
                parent.setdefault(name, {})
            self._status(parent is not None)
        elif op in (b"X", b"R"):
            parent, name = self._parent(path)
            self._status(parent is not None and parent.pop(name, None) is not None)
        elif op == b"V":
            parent, name = self._parent(path)
            dest, new = self._parent(args[-1])
            ok = parent is not None and dest is not None and name in parent
            if ok:
                dest[new] = parent.pop(name)
            self._status(ok)
        return True                                 # 'I' and the rest: poll on

    def _list(self, path):
        node = self._node(path)
        if not isinstance(node, dict):
            self._push(b"F")
            return
        block = b"D"
        for name, child in node.items():
            is_dir = isinstance(child, dict)
            block += (bytes((is_dir,)) + (0 if is_dir else len(child)).to_bytes(4, "little")
                      + bytes((len(name),)) + name.encode())
        self._push(block, 0)
        self._push(b"E", 1)

    def _send(self, path):
        """One file, or every file under a folder, then the closing 'B'."""
        pkt = 0
        for name, data in self._files(path.rstrip("/"), self._node(path)):
            name = name.encode()
            self._push(b"N" + len(data).to_bytes(4, "little")
                       + bytes((len(name),)) + name, pkt)
            for off in range(0, len(data), BLOCK):
                time.sleep(self.block_s)
                pkt += 1
                self._push(b"D" + data[off:off + BLOCK], pkt)
            self._push(b"E", pkt + 1)
            pkt += 2
        self._push(b"B", pkt)

    def _files(self, path, node):
        if isinstance(node, bytes):
            yield path, node
        elif isinstance(node, dict):
            for name, child in node.items():
                yield from self._files(f"{path}/{name}", child)

    def _receive(self, path):
        parent, name = self._parent(path)
        if parent is None:
            self._push(b"F")
            return
        data = b""
        while True:
            time.sleep(self.block_s)
            self._sock.sendall(b"Get")
            block = self._rx()
            if not block:
                break
            data += block
        parent[name] = data
