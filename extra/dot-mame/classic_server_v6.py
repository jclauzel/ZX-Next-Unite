#!/usr/bin/env python3
"""classic_server_v6.py - the app's classic NextSync server on [::1]:2048.

    python extra/dot-mame/classic_server_v6.py <sync root> [--seconds N]

Runs ZX-Next-Unite's own run_classic_sync_server (zxnu_workers) serving
<sync root>, but bound to the IPv6 loopback [::1] instead of every IPv4
address. The point: the app's Remote Explorer listener can keep running on
IPv4 port 2048 (it binds with SO_EXCLUSIVEADDRUSE, so no other IPv4
address can share the port), while an emulated Next whose card says
"localhost" reaches THIS server - the app's ESP emulation connects with
socket.create_connection, which tries ::1 first. So a .sync5 run on MAME
can be checked against the classic server without stopping anything in
the app. "Always sync" mode: it serves every connection until --seconds.
Every console line is printed with a "classic:" prefix.
"""
import argparse
import os
import socket as _socket
import sys
import threading
import time

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root")
    ap.add_argument("--seconds", type=int, default=300)
    a = ap.parse_args()
    root = os.path.abspath(a.root).replace("\\", "/").rstrip("/") + "/"
    zxnu_workers.socket = _SocketShim()
    stop = threading.Event()
    threading.Timer(a.seconds, stop.set).start()
    print("classic: serving", root, "on [::1]:2048 for", a.seconds, "s", flush=True)
    zxnu_workers.run_classic_sync_server(
        root, lambda line: print("classic:", line, flush=True),
        cancel_flag=stop, always_sync=lambda: True, sync_once=lambda: False,
        force_sync_once=False)
    print("classic: stopped", flush=True)


if __name__ == "__main__":
    time.sleep(0)
    main()
