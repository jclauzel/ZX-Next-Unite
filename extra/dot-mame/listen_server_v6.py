#!/usr/bin/env python3
"""listen_server_v6.py - this checkout's NextSync listener on [::1]:2048, with
its own RS232 ESP emulation, for a .sync5 run on MAME.

    python extra/dot-mame/listen_server_v6.py <work folder> [options]

Runs ZX-Next-Unite's own run_remote_listen_server (zxnu_workers, the code in
THIS checkout - not the running app's, which may be an older build) bound to
the IPv6 loopback, and its own espemu.EspAtServer on --esp-port. The app's
listener can keep IPv4 port 2048 meanwhile (it binds it exclusively): an
emulated Next whose card says "localhost" reaches this one, because the ESP
emulation connects with socket.create_connection, which tries ::1 first.

Once a Next is seated it is asked its version (which is what makes the worker
ask a .sync5 5.9.20+ or a ZX Next Remote 1.30.1+ for its put block), then:
put a test file of --size bytes, CRC it on the Next, get it back, compare.
Every frame the worker sends is counted; the report at the end says what the
Next answered to the block question and the sizes the put's blocks had.

Options:
  --esp-port N   port of the ESP emulation MAME's null_modem dials (default 2223)
  --block N      the worker's max_payload (default 512, the app's; 1024 serves
                 1 KB blocks to ANY listener - to see a dot take them on a
                 link where it would answer 1, such as MAME's)
  --size N       bytes of the test file (default 20000)
  --remote PATH  where it goes on the Next (default c:/tmp/blk5920.bin)
  --seconds N    give up after N seconds (default 240)

Start this first, then (the ESP on MAME's null_modem is pinned at 115200, so -s):

    python extra/dot-mame/run_dot_mame.py nextsync/sync/z88dk/syncdev <work> ^
        --esp-port 2223 --line ".sync5 localhost -s" --line-wait 600 --seconds 150

Exit code 0 when the file went and came back whole. Lines are prefixed
"listen:"; the worker's own console lines follow "listen: log:".
"""
import argparse
import os
import queue
import socket as _socket
import sys
import threading
import time
import zlib

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)
from PySide6.QtCore import QCoreApplication, Qt  # noqa: E402
import espemu  # noqa: E402
import zxnu_workers  # noqa: E402


class _V6Socket(_socket.socket):
    def __init__(self, family=_socket.AF_INET, type=_socket.SOCK_STREAM, *a, **k):
        if family == _socket.AF_INET and type == _socket.SOCK_STREAM:
            family = _socket.AF_INET6
        super().__init__(family, type, *a, **k)

    def bind(self, address):
        if self.family == _socket.AF_INET6 and address[0] in ("", "0.0.0.0"):
            address = ("::1", address[1])
        return super().bind(address)


class _SocketShim:
    """zxnu_workers' view of the socket module: every name is the real
    module's, except socket(), which makes the IPv6 loopback socket."""
    socket = _V6Socket

    def __getattr__(self, name):
        return getattr(_socket, name)


def say(*a):
    print("listen:", *a, flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("work")
    ap.add_argument("--esp-port", type=int, default=2223)
    ap.add_argument("--block", type=int, default=512)
    ap.add_argument("--size", type=int, default=20000)
    ap.add_argument("--remote", default="c:/tmp/blk5920.bin")
    ap.add_argument("--seconds", type=int, default=240)
    a = ap.parse_args()

    QCoreApplication.instance() or QCoreApplication(sys.argv)
    os.makedirs(a.work, exist_ok=True)
    blob = bytes((i * 7 + i // 256) & 0xff for i in range(a.size))
    up = os.path.join(a.work, "up.bin")
    with open(up, "wb") as f:
        f.write(blob)
    down = os.path.join(a.work, "down")
    os.makedirs(down, exist_ok=True)

    esp = espemu.EspAtServer(port=a.esp_port, log=lambda s: None)
    esp.start()
    say("ESP emulation on 127.0.0.1:%d" % a.esp_port)

    # What crosses the wire, seen from the worker: the answer to the block
    # question (re_put_block is called with it), and every frame sent.
    seen = {"answers": [], "frames": []}
    real_block, real_send = zxnu_workers.re_put_block, zxnu_workers._re_sendpacket

    def put_block(payload, base):
        n = real_block(payload, base)
        seen["answers"].append((bytes(payload), n))
        return n

    def sendpacket(conn, payload, pkt):
        seen["frames"].append(bytes(payload))
        return real_send(conn, payload, pkt)
    zxnu_workers.re_put_block = put_block
    zxnu_workers._re_sendpacket = sendpacket
    zxnu_workers.socket = _SocketShim()

    sig = zxnu_workers.RemoteExplorerSignals()
    res = {"ident": None, "put": None, "crc": None, "got": None, "errors": []}
    direct = Qt.DirectConnection

    def on_log(line):
        say("log:", line)
        mark = "crc32 %s: " % a.remote          # the crc command's answer
        if line.startswith(mark):
            res["crc"] = line[len(mark):].strip()
    sig.log.connect(on_log, direct)
    sig.error.connect(lambda s: (res["errors"].append(s), say("error:", s)), direct)
    sig.ident.connect(lambda t, n: res.__setitem__("ident", (t, n)), direct)
    sig.put_done.connect(lambda ok, r: res.__setitem__("put", ok), direct)
    sig.got.connect(lambda *x: res.__setitem__("got", x), direct)
    q = queue.Queue()
    for cmd in (("version",), ("put", up, a.remote), ("crc", a.remote),
                ("get", a.remote, down)):
        q.put(cmd)
    stop = threading.Event()
    t = threading.Thread(target=zxnu_workers.run_remote_listen_server,
                         args=(sig, q, stop, 2048),
                         kwargs={"max_payload": a.block, "verify_crc": lambda: False},
                         daemon=True)
    t.start()
    say("listener on [::1]:2048, blocks of %d unless the Next says more; waiting for a Next" % a.block)

    name = os.path.basename(a.remote)
    back = os.path.join(down, name)
    end = time.time() + a.seconds
    whole = False
    while time.time() < end and t.is_alive():
        time.sleep(0.5)
        if res["got"] is not None or (res["put"] is False):
            time.sleep(1.0)
            break
    if os.path.isfile(back):
        with open(back, "rb") as f:
            whole = f.read() == blob
    q.put(("quit",))
    time.sleep(3.0)
    stop.set()
    t.join(timeout=10)
    esp.stop()

    asked = [f for f in seen["frames"] if f[:1] == b"Y"]
    data = [len(f) for f in seen["frames"] if f and blob.find(f) >= 0 and len(f) > 64]
    sizes = {}
    for n in data:
        sizes[n] = sizes.get(n, 0) + 1
    want = "%08X" % zlib.crc32(blob)
    say("ident:", res["ident"])
    say("'Y' frames sent:", asked)
    say("answer to the block question -> block:", seen["answers"] or "never asked")
    say("put:", res["put"], " data frames by size:", sizes)
    say("crc on the Next:", res["crc"], " this PC's:", want)
    say("get: file back and equal:", whole)
    ok = bool(res["put"]) and whole and str(res["crc"] or "").upper() == want
    say("RESULT:", "PASS" if ok else "FAIL", res["errors"] or "")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
