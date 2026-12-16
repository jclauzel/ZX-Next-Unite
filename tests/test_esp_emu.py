"""Unit tests for espemu.py — the RS232 ESP-AT emulator behind MAME's
``-bitb socket`` bitbanger.

Two layers, mirroring the module's own split:

* ENGINE tests drive :class:`espemu.EspAtEngine` with a fake gateway — no
  sockets, no threads — and pin the exact reply shapes the Next-side
  consumers key on (the ``.sync5`` dot's bare-CRLF liveness probe wants
  ``ERROR``; ``CIPCLOSE`` with no link must answer ``ERROR`` fast; client
  data is ``+IPD,<len>:`` with NO link id; ``SEND OK`` on its own short
  line; a success reply never contains "busy"/"ERROR").
* SERVER tests run :class:`espemu.EspAtServer` on an ephemeral port with a
  scripted fake MAME (a plain TCP client) and a fake upstream TCP server,
  covering the whole relay end to end plus lifecycle: synchronous bind,
  stop() joining the thread, and the MULTI-EMULATOR rules - several
  MAMEs served side by side from one listener, each with its own
  engine, links and CIPSERVER port, capped and cleanly reaped.

Run: python tests/test_esp_emu.py  (no pytest, matching the suite).
"""
import os
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import espemu
from espemu import EspAtEngine, EspAtServer, _TraceGate

ok = True


def check(label, cond, detail=""):
    global ok
    print(f"{'PASS' if cond else 'FAIL'} {label}"
          + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        ok = False


# ---------------------------------------------------------------------------
# engine harness
# ---------------------------------------------------------------------------
class FakeGateway:
    """Records every network request; scripted results."""

    def __init__(self):
        self.connects = []          # (link, host, port)
        self.sends = []             # (link, bytes)
        self.closes = []            # link
        self.servers = []           # (enable, port)
        self.connect_ok = True
        self.send_ok = True
        self.server_ok = True
        self.peers = {}             # link -> (ip, port)
        self.peer_asks = 0

    def net_connect(self, link, host, port):
        self.connects.append((link, host, port))
        return self.connect_ok

    def net_send(self, link, data):
        self.sends.append((link, bytes(data)))
        return self.send_ok

    def net_close(self, link):
        self.closes.append(link)

    def net_server(self, enable, port):
        self.servers.append((enable, port))
        return self.server_ok

    def net_peer(self, link):
        self.peer_asks += 1
        return self.peers[link]


def make_engine(verbose=False, log=None):
    gw = FakeGateway()
    eng = EspAtEngine(gw, log=log, verbose=verbose)
    eng.take_output()               # discard the boot banner
    return eng, gw


def ask(eng, command):
    """One command line in, the reply bytes out."""
    eng.feed_serial(command)
    return eng.take_output()


# ---------------------------------------------------------------------------
# engine: the load-bearing reply shapes
# ---------------------------------------------------------------------------
def test_engine_basics():
    print("== engine: basic replies ==")
    eng, _gw = make_engine()
    ask(eng, b"ATE0\r\n")           # echo off for byte-exact asserts

    check("bare CRLF answers ERROR (the dot's liveness probe)",
          b"ERROR" in ask(eng, b"\r\n"))
    check("AT answers OK", ask(eng, b"AT\r\n") == b"\r\nOK\r\n")
    r = ask(eng, b"AT+GMR\r\n")
    check("AT+GMR names the emulator and ends OK",
          b"espemu" in r and r.endswith(b"\r\nOK\r\n"), r)
    r = ask(eng, b"AT+CIFSR\r\n")
    check("CIFSR: STAIP line strictly before the OK",
          b'+CIFSR:STAIP,"' in r and r.index(b"STAIP") < r.index(b"OK"), r)
    check("CIFSR carries a dotted quad the parser accepts",
          espemu.STA_IP.encode() in r)
    r = ask(eng, b"AT+CIPSTA?\r\n")
    check("CIPSTA? answers the station IP + OK",
          espemu.STA_IP.encode() in r and b"OK" in r)
    check("UART set form accepted (no-op on a socket)",
          ask(eng, b"AT+UART_CUR=1152000,8,1,0,0\r\n") == b"\r\nOK\r\n")
    check("UART query form answers ERROR (minimal-firmware shape)",
          b"ERROR" in ask(eng, b"AT+UART_CUR?\r\n"))
    check("transparent mode refused", b"ERROR" in ask(eng, b"AT+CIPMODE=1\r\n"))
    check("normal mode accepted", ask(eng, b"AT+CIPMODE=0\r\n") == b"\r\nOK\r\n")
    check("unknown AT command agreed to (generic OK)",
          ask(eng, b"AT+CWMODE=1\r\n") == b"\r\nOK\r\n")
    check("non-AT garbage answers ERROR",
          b"ERROR" in ask(eng, b"hello world\r\n"))
    check("undecodable bytes answer ERROR",
          b"ERROR" in ask(eng, b"\xff\xfe\x01\r\n"))


def test_engine_echo():
    print("\n== engine: echo discipline ==")
    eng, _gw = make_engine()
    r = ask(eng, b"AT\r\n")
    check("echo is ON at boot (spec-faithful)", r.startswith(b"AT\r\n"), r)
    r = ask(eng, b"ATE0\r\n")
    check("ATE0 still echoes itself, then OK",
          r.startswith(b"ATE0") and r.endswith(b"\r\nOK\r\n"), r)
    check("after ATE0 nothing echoes", ask(eng, b"AT\r\n") == b"\r\nOK\r\n")
    ask(eng, b"ATE1\r\n")
    check("ATE1 turns the echo back on",
          ask(eng, b"AT\r\n").startswith(b"AT\r\n"))


def test_engine_overlong_line():
    print("\n== engine: runaway line guard ==")
    eng, _gw = make_engine()
    ask(eng, b"ATE0\r\n")
    eng.feed_serial(b"A" * (espemu.MAX_COMMAND_LEN + 50) + b"\r\n")
    check("an over-long line is discarded silently",
          eng.take_output() == b"")
    check("and the engine still answers afterwards",
          ask(eng, b"AT\r\n") == b"\r\nOK\r\n")
    # Junk whose terminator only arrives later: the discard mode must
    # swallow all of it without corrupting the NEXT real command.
    eng.feed_serial(b"B" * (espemu.MAX_COMMAND_LEN + 9))
    eng.feed_serial(b"still the same junk line\n")
    eng.take_output()
    check("a terminator arriving later ends the discard cleanly",
          ask(eng, b"AT\r\n") == b"\r\nOK\r\n")


def test_engine_connect_and_send():
    print("\n== engine: CIPSTART / CIPSEND / CIPCLOSE, single link ==")
    eng, gw = make_engine()
    ask(eng, b"ATE0\r\n")

    # The dot's pre-connect discipline: CIPCLOSE with nothing open must
    # say ERROR immediately or it burns ten timeouts.
    check("CIPCLOSE with no link answers ERROR",
          b"ERROR" in ask(eng, b"AT+CIPCLOSE\r\n"))
    r = ask(eng, b"AT+CIPSEND=5\r\n")
    check("CIPSEND with no link answers ERROR",
          b"ERROR" in r)
    check("and speaks 'link is not valid' first - ZXNR's fast link-death"
          " verdict, on its own sub-24-char line",
          b"link is not valid\r\n" in r, r)

    r = ask(eng, b'AT+CIPSTART="TCP","10.0.0.9",2048\r\n')
    check("CIPSTART connects and says CONNECT + OK",
          gw.connects == [(0, "10.0.0.9", 2048)]
          and b"CONNECT" in r and b"OK" in r and b"ERROR" not in r, r)
    check("a second CIPSTART on a live link says ALREADY CONNECTED + ERROR",
          b"ALREADY CONNECTED" in ask(eng, b'AT+CIPSTART="TCP","10.0.0.9",2048\r\n'))

    r = ask(eng, b"AT+CIPSENDEX=5\r\n")
    check("CIPSENDEX answers the prompt with a '>'",
          b">" in r and b"ERROR" not in r, r)
    r = ask(eng, b"Sync5")
    check("the payload reaches the gateway exactly",
          gw.sends == [(0, b"Sync5")])
    check("Recv line + SEND OK on its own line, and short enough for the"
          " 23-char line window",
          b"\r\nRecv 5 bytes\r\n" in r and b"\r\nSEND OK\r\n" in r
          and b"busy" not in r and b"ERROR" not in r, r)

    # A payload split across serial reads must still count correctly.
    ask(eng, b"AT+CIPSEND=8\r\n")
    eng.feed_serial(b"abc")
    check("partial payload: no reply yet", eng.take_output() == b"")
    r = ask(eng, b"de fgh")
    check("split payload completes at the announced length",
          gw.sends[-1] == (0, b"abcde fg")
          and b"Recv 8 bytes" in r, r)
    check("payload bytes are NEVER parsed as commands: the leftover 'h' is",
          ask(eng, b"\r\n") != b"" )

    r = ask(eng, b"AT+CIPCLOSE\r\n")
    check("CIPCLOSE closes: CLOSED + OK",
          gw.closes == [0] and b"CLOSED" in r and b"OK" in r, r)
    check("closed means closed: CIPSEND refused again",
          b"ERROR" in ask(eng, b"AT+CIPSEND=3\r\n"))
    # The firmware's own payload cap: the guest names the size, the host
    # must never grow an unbounded buffer on a guest's say-so.
    ask(eng, b'AT+CIPSTART="TCP","10.0.0.9",2048\r\n')
    check("a CIPSEND above the 2048 firmware cap is refused",
          b"ERROR" in ask(
              eng, f"AT+CIPSEND={espemu.MAX_SEND_LEN + 1}\r\n".encode()))
    check("the cap itself is accepted",
          b">" in ask(eng, f"AT+CIPSEND={espemu.MAX_SEND_LEN}\r\n".encode()))
    ask(eng, b"x" * espemu.MAX_SEND_LEN)      # complete it, leave clean
    ask(eng, b"AT+CIPCLOSE\r\n")


def test_engine_send_failure():
    print("\n== engine: SEND FAIL path ==")
    eng, gw = make_engine()
    ask(eng, b"ATE0\r\n")
    ask(eng, b'AT+CIPSTART="TCP","10.0.0.9",80\r\n')
    gw.send_ok = False
    ask(eng, b"AT+CIPSEND=2\r\n")
    r = ask(eng, b"hi")
    check("a dead upstream answers SEND FAIL, not SEND OK",
          b"SEND FAIL" in r and b"SEND OK" not in r, r)


def test_engine_connect_refused():
    print("\n== engine: refused CIPSTART ==")
    eng, gw = make_engine()
    ask(eng, b"ATE0\r\n")
    gw.connect_ok = False
    r = ask(eng, b'AT+CIPSTART="TCP","10.0.0.9",2048\r\n')
    check("a refused connect answers ERROR without CONNECT",
          b"ERROR" in r and b"CONNECT" not in r, r)
    check("and no link came up", b"ERROR" in ask(eng, b"AT+CIPSEND=1\r\n"))
    check("UDP is declined (nothing this project ships uses it)",
          b"ERROR" in ask(eng, b'AT+CIPSTART="UDP","10.0.0.9",2048\r\n'))


def test_engine_ipd_framing():
    print("\n== engine: +IPD framing ==")
    eng, _gw = make_engine()
    ask(eng, b"ATE0\r\n")
    ask(eng, b'AT+CIPSTART="TCP","10.0.0.9",2048\r\n')

    eng.net_data(0, b"Poll")
    r = eng.take_output()
    check("client-mode +IPD carries NO link id (the dot cannot parse one)",
          b"+IPD,4:Poll" in r and b"+IPD,0,4:" not in r, r)

    big = bytes(range(256)) * 5          # 1280 bytes, binary
    eng.net_data(0, big)
    r = eng.take_output()
    check("payloads above the chunk cap are split, nothing lost",
          f"+IPD,{espemu.IPD_CHUNK}:".encode() in r
          and f"+IPD,{1280 - espemu.IPD_CHUNK}:".encode() in r
          and r.count(b"+IPD,") == 2)

    eng.net_closed(0)
    check("a remote close speaks the CLOSED chatter line",
          b"CLOSED\r\n" in eng.take_output())
    check("and the link is gone", b"ERROR" in ask(eng, b"AT+CIPSEND=1\r\n"))


def test_engine_mux_and_server():
    print("\n== engine: CIPMUX=1 + CIPSERVER ==")
    eng, gw = make_engine()
    ask(eng, b"ATE0\r\n")
    check("CIPMUX=1 accepted", ask(eng, b"AT+CIPMUX=1\r\n") == b"\r\nOK\r\n")
    r = ask(eng, b"AT+CIPSERVER=1,2048\r\n")
    check("CIPSERVER=1 starts the listener",
          gw.servers == [(True, 2048)] and b"OK" in r, r)

    eng.net_accepted(1)
    check("an inbound client is announced as '<n>,CONNECT'",
          b"1,CONNECT\r\n" in eng.take_output())
    eng.net_data(1, b"Ok")
    check("mux data is framed with the link id",
          b"+IPD,1,2:Ok" in eng.take_output())

    ask(eng, b"AT+CIPSEND=1,4\r\n")
    r = ask(eng, b"Sync")
    check("a link-addressed send reaches the right link",
          gw.sends == [(1, b"Sync")] and b"SEND OK" in r)

    r = ask(eng, b"AT+CIPCLOSE=1\r\n")
    check("a link-addressed close speaks '<n>,CLOSED'",
          b"1,CLOSED\r\n" in r and b"OK" in r, r)
    check("CIPSERVER=0 stops the listener",
          b"OK" in ask(eng, b"AT+CIPSERVER=0\r\n")
          and gw.servers[-1] == (False, 0))


def test_engine_rst():
    print("\n== engine: AT+RST resets to defaults ==")
    eng, gw = make_engine()
    ask(eng, b"ATE0\r\n")
    ask(eng, b"AT+CIPMUX=1\r\n")
    ask(eng, b'AT+CIPSTART=1,"TCP","10.0.0.9",80\r\n')
    r = ask(eng, b"AT+RST\r\n")
    check("RST answers OK then the boot banner",
          b"OK" in r and b"ready" in r, r)
    check("RST closed the open links", 1 in gw.closes)
    check("RST turned the echo back on",
          ask(eng, b"AT\r\n").startswith(b"AT"))
    ask(eng, b"ATE0\r\n")
    eng.net_data(0, b"x")
    check("RST fell back to single-link framing",
          b"+IPD,1:x" in eng.take_output())


def test_engine_cipdinfo():
    print("\n== engine: AT+CIPDINFO names a frame's sender ==")
    eng, gw = make_engine()
    gw.peers = {0: ("10.0.0.9", 2048), 1: ("192.168.1.20", 50123)}
    ask(eng, b"ATE0\r\n")
    ask(eng, b"AT+CIPMUX=1\r\n")
    eng.net_accepted(0)
    eng.net_accepted(1)
    eng.take_output()
    eng.net_data(1, b"Ok")
    check("off until it is asked for, and nobody is looked up",
          eng.take_output() == b"\r\n+IPD,1,2:Ok" and gw.peer_asks == 0)
    check("CIPDINFO=1 accepted",
          ask(eng, b"AT+CIPDINFO=1\r\n") == b"\r\nOK\r\n")
    eng.net_data(1, b"Ok")
    check("a mux frame names its sender behind the length, unquoted",
          eng.take_output() == b"\r\n+IPD,1,2,192.168.1.20,50123:Ok")
    eng.net_data(0, b"Poll")
    check("and each link its own",
          eng.take_output() == b"\r\n+IPD,0,4,10.0.0.9,2048:Poll")
    eng.net_data(1, bytes(espemu.IPD_CHUNK + 1))
    check("every frame of a long run names it",
          eng.take_output().count(b",192.168.1.20,50123:") == 2)
    check("a value that is neither 0 nor 1 is an ERROR and changes nothing",
          b"ERROR" in ask(eng, b"AT+CIPDINFO=2\r\n"))
    ask(eng, b"AT+CIPMUX=0\r\n")
    eng.net_data(0, b"Poll")
    check("a single-link frame names it too, still with no link id",
          eng.take_output() == b"\r\n+IPD,4,10.0.0.9,2048:Poll")
    ask(eng, b"AT+CIPDINFO=0\r\n")
    eng.net_data(0, b"Poll")
    check("CIPDINFO=0: byte for byte what the dot reads",
          eng.take_output() == b"\r\n+IPD,4:Poll")
    ask(eng, b"AT+CIPDINFO=1\r\n")
    ask(eng, b"AT+RST\r\n")
    ask(eng, b"ATE0\r\n")
    eng.net_data(0, b"x")
    check("RST turns it off", eng.take_output() == b"\r\n+IPD,1:x")


def test_server_cipdinfo():
    print("\n== server: the sender's real address, both ways in ==")
    upstream = FakeUpstream()
    server = EspAtServer(port=0)
    server.start()
    mame = FakeMame(server._listen.getsockname()[1])
    mame.collect(b"ready")
    mame.say(b"ATE0\r\n")
    mame.collect(b"OK")
    mame.say(b"AT+CIPMUX=1\r\n")
    mame.collect(b"OK")
    mame.say(b"AT+CIPDINFO=1\r\n")
    mame.collect(b"OK")
    mame.say(f'AT+CIPSTART=4,"TCP","127.0.0.1",{upstream.port}\r\n'.encode())
    mame.collect(b"OK")
    deadline = time.monotonic() + 3
    while upstream.conn is None and time.monotonic() < deadline:
        time.sleep(0.02)
    upstream.send(b"hello")
    want = f"+IPD,4,5,127.0.0.1,{upstream.port}:hello".encode()
    got = mame.collect(want)
    check("a server the guest dialled", want in got, got)

    with socket.socket() as s:                  # a port nobody holds
        s.bind(("127.0.0.1", 0))
        free = s.getsockname()[1]
    mame.say(f"AT+CIPSERVER=1,{free}\r\n".encode())
    mame.collect(b"OK")
    listen = server._session_snapshot()[0].net_listen_port
    clients = [socket.create_connection(("127.0.0.1", listen), timeout=5)
               for _ in range(2)]
    for n, c in enumerate(clients):
        c.sendall(b"hi%d" % n)
        want = f",3,127.0.0.1,{c.getsockname()[1]}:hi{n}".encode()
        got = mame.collect(want)
        check(f"client {n + 1} that dialled the guest, by its own port",
              want in got, got)
    session = server._session_snapshot()[0]
    for c in clients:
        c.close()
    deadline = time.monotonic() + 3
    while len(session.peers) > 1 and time.monotonic() < deadline:
        time.sleep(0.02)
    check("a link that closed is forgotten, and only it",
          list(session.peers) == [4], session.peers)
    session.peers[3] = ("::1", 80)
    check("an address that is not IPv4 is nobody's",
          session.net_peer(3) == ("0.0.0.0", 80)
          and session.net_peer(2) == ("0.0.0.0", 0))
    mame.close()
    server.stop()
    upstream.close()


def test_trace_gate():
    print("\n== verbose trace stays bounded ==")
    # A 60 s window makes the burst check immune to CI stalls: no pause
    # between iterations can cross it.
    gate = _TraceGate(interval=60.0)
    said = [gate.say("k", 10) for _ in range(50)]
    spoken = [s for s in said if s is not None]
    check("a burst of 50 events logs exactly once", len(spoken) == 1)
    gate = _TraceGate(interval=0.15)
    for _ in range(50):
        gate.say("k", 10)
    time.sleep(0.2)
    s = gate.say("k", 10)
    check("the next line reports what was suppressed",
          s is not None and "more" in s and "bytes" in s, s)

    lines = []
    eng, _gw = make_engine(verbose=True, log=lines.append)
    ask(eng, b"ATE0\r\n")
    ask(eng, b'AT+CIPSTART="TCP","10.0.0.9",2048\r\n')
    for _ in range(200):
        eng.net_data(0, b"x" * 64)
    check("200 +IPD frames produce at most a couple of trace lines",
          sum(1 for ln in lines if "+IPD" in ln) <= 2,
          f"{sum(1 for ln in lines if '+IPD' in ln)} lines")
    check("every trace line is prefixed for the log console",
          all(ln.startswith("RS232 ESP") for ln in lines), lines[:3])


# ---------------------------------------------------------------------------
# server: sockets end to end
# ---------------------------------------------------------------------------
class FakeUpstream:
    """A one-client TCP server standing in for a NextSync/HTTP server."""

    def __init__(self):
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        self.conn = None
        self.received = b""
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        try:
            self.conn, _ = self.srv.accept()
            while True:
                data = self.conn.recv(4096)
                if not data:
                    return
                self.received += data
        except OSError:
            pass

    def send(self, data):
        self.conn.sendall(data)

    def close_client(self):
        """Hang up so the PEER actually sees it.

        shutdown() before close(), and it matters: close() alone races the
        reader thread blocked in recv() on the same socket. On Windows
        closesocket() aborts that recv and the peer gets a reset, but on
        Linux the blocked recv keeps the socket alive, NO FIN is sent, and
        the peer never learns we hung up - which is exactly how the
        "remote close is announced as CLOSED" check passed locally and
        failed on CI. shutdown() sends the FIN immediately and wakes the
        reader on both platforms.
        """
        if self.conn is not None:
            try:
                self.conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass                      # already gone: close() still runs
            self.conn.close()
            self._thread.join(timeout=2)

    def close(self):
        try:
            self.srv.close()
        except OSError:
            pass
        self.close_client()


class FakeMame:
    """The bitbanger side: a plain TCP client speaking AT."""

    def __init__(self, port):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.sock.settimeout(0.05)

    def say(self, data):
        self.sock.sendall(data)

    def collect(self, want=b"", timeout=3.0):
        """Read until ``want`` appears (or the timeout runs out)."""
        got = b""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                chunk = self.sock.recv(65536)
                if not chunk:
                    break
                got += chunk
            except socket.timeout:
                pass
            if want and want in got:
                break
        return got

    def close(self):
        self.sock.close()


def test_server_end_to_end():
    print("\n== server: the whole relay over real sockets ==")
    logs = []
    upstream = FakeUpstream()
    server = EspAtServer(port=0, log=logs.append)   # port 0: ephemeral
    server.start()
    port = server._listen.getsockname()[1]
    check("start() binds synchronously and the thread runs",
          server.running and port > 0)
    check("the start banner names the MAME arguments",
          any("-rs232_esp null_modem" in ln for ln in logs), logs[:2])
    check("the slow-UART requirement is announced up front",
          any("Slow" in ln for ln in logs))

    mame = FakeMame(port)
    got = mame.collect(b"ready")
    check("a connecting emulator is greeted with the boot banner",
          b"ready" in got, got)

    mame.say(b"ATE0\r\n")
    mame.collect(b"OK")
    mame.say(b"\r\n")
    check("liveness probe over the wire: ERROR",
          b"ERROR" in mame.collect(b"ERROR"))

    mame.say(f'AT+CIPSTART="TCP","127.0.0.1",{upstream.port}\r\n'.encode())
    got = mame.collect(b"OK")
    check("CIPSTART reaches the real upstream: CONNECT + OK",
          b"CONNECT" in got and b"OK" in got, got)

    mame.say(b"AT+CIPSENDEX=5\r\n")
    check("the prompt arrives", b">" in mame.collect(b">"))
    mame.say(b"Sync5")
    got = mame.collect(b"SEND OK")
    check("payload relayed and acknowledged",
          b"Recv 5 bytes" in got and b"SEND OK" in got, got)
    deadline = time.monotonic() + 3
    while upstream.received != b"Sync5" and time.monotonic() < deadline:
        time.sleep(0.02)
    check("the upstream really received the bytes",
          upstream.received == b"Sync5", upstream.received)

    upstream.send(b"\x00\x0e" + b"H" * 12)          # binary downstream
    got = mame.collect(b"+IPD,14:")
    check("downstream bytes come back as one +IPD frame",
          b"+IPD,14:" in got, got)

    upstream.close_client()
    check("the remote close is announced as CLOSED",
          b"CLOSED" in mame.collect(b"CLOSED"))

    # A SECOND MAME joins ALONGSIDE the first, with its own fresh session.
    mame2 = FakeMame(port)
    check("a new emulator connection is greeted afresh",
          b"ready" in mame2.collect(b"ready"))
    mame2.say(b"ATE0\r\nAT+CIPCLOSE\r\n")
    check("the fresh session has no leftover links",
          b"ERROR" in mame2.collect(b"ERROR"))
    check("both emulators are counted as live sessions",
          server.session_count == 2, server.session_count)
    mame.say(b"AT\r\n")
    check("the FIRST emulator is still served after the second connects",
          b"OK" in mame.collect(b"OK"))
    mame2.close()
    mame.close()
    server.stop()
    check("stop() joins the loop thread", not server.running)
    upstream.close()


def test_server_lifecycle():
    print("\n== server: lifecycle rules ==")
    logs = []
    a = EspAtServer(port=0, log=logs.append)
    a.start()
    port = a._listen.getsockname()[1]

    # The app reuses a running worker across launches, but the LAST MAME
    # out stops it, so the port must be reusable right after stop().
    a.stop()
    b = EspAtServer(port=port, log=logs.append)
    try:
        b.start()
        check("the port is free again right after stop()", b.running)
    except OSError as ex:
        check("the port is free again right after stop()", False, str(ex))
    finally:
        b.stop()

    # SINGLE-USE is a real contract now: a second start() raises whether
    # the server is still running OR was already stopped - a restarted
    # object would carry a dead selector and stale sockets.
    srv = EspAtServer(port=port)
    srv.start()
    running_raises = False
    try:
        srv.start()
    except RuntimeError:
        running_raises = True
    srv.stop()
    stopped_raises = False
    try:
        srv.start()
    except RuntimeError:
        stopped_raises = True
    check("start() on a running server raises instead of double-binding",
          running_raises)
    check("start() after stop() raises too (single-use, fresh state rule)",
          stopped_raises)

    # A taken port must fail LOUDLY at start() so the app can toast it.
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    taken = blocker.getsockname()[1]
    # SO_REUSEADDR lets two sockets share a port on some platforms; on
    # Windows a second bind of a LISTENING port still fails, which is the
    # case the toast is for.
    failed = False
    c = EspAtServer(port=taken)
    try:
        c.start()
        c.stop()
    except OSError:
        failed = True
    if os.name == "nt":
        check("a taken port raises OSError at start()", failed)
    else:
        print("SKIP taken-port check (SO_REUSEADDR semantics differ off Windows)")
    blocker.close()


def test_server_cipserver_relisten():
    """CIPSERVER=1 twice (the emulated Next reset and asked again) must
    REPLACE the listener: without the close-first, Linux refuses the
    second bind and Windows silently double-binds and leaks."""
    print("\n== server: CIPSERVER re-listen ==")
    server = EspAtServer(port=0)
    server.start()
    port = server._listen.getsockname()[1]
    mame = FakeMame(port)
    mame.collect(b"ready")
    mame.say(b"ATE0\r\n")
    mame.collect(b"OK")

    net_probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    net_probe.bind(("127.0.0.1", 0))
    net_port = net_probe.getsockname()[1]
    net_probe.close()

    mame.say(b"AT+CIPMUX=1\r\n")
    mame.collect(b"OK")
    mame.say(f"AT+CIPSERVER=1,{net_port}\r\n".encode())
    check("first CIPSERVER=1 answers OK", b"OK" in mame.collect(b"OK"))
    mame.say(f"AT+CIPSERVER=1,{net_port}\r\n".encode())
    got = mame.collect(b"OK")
    check("a SECOND CIPSERVER=1 on the same port replaces and answers OK",
          b"OK" in got and b"ERROR" not in got, got)
    # ... and the replacement listener actually accepts.
    client = socket.create_connection(("127.0.0.1", net_port), timeout=3)
    check("the replacement listener accepts a client",
          b",CONNECT" in mame.collect(b",CONNECT"))
    client.close()
    mame.close()
    server.stop()


def test_server_reconnect_race():
    """A relaunched MAME arriving while its predecessor is still there.

    Historically the new connection REPLACED the old one and raced it:
    unread bytes on the old serial socket put a stale read event in the
    same select() batch as the new accept, and acting on it read EOF and
    tore the FRESH connection down (reproduced 5/6 in review). Sessions
    now coexist, each on its own thread, so the two cannot collide by
    construction - the check stays because the SHAPE it exercises (a
    lingering, still-unread predecessor next to a brand-new arrival) is
    exactly what an emulator restart does, and it must keep working."""
    print("\n== server: reconnect race ==")
    server = EspAtServer(port=0)
    server.start()
    port = server._listen.getsockname()[1]
    for attempt in range(6):
        m1 = FakeMame(port)
        m1.collect(b"ready")
        # Unread data on the old socket + an immediate replacement: both
        # events can land in one select() batch.
        m1.say(b"AT\r\n")
        m2 = FakeMame(port)
        got = m2.collect(b"ready")
        ok_ready = b"ready" in got
        m2.say(b"ATE0\r\n")
        ok_alive = b"OK" in m2.collect(b"OK")
        check(f"attempt {attempt}: the fresh connection survives its "
              f"predecessor's stale event",
              ok_ready and ok_alive)
        m1.close()
        m2.close()
    server.stop()


def test_server_backpressure():
    """A multi-hundred-KB downstream body (an HTTP-bridge-sized response)
    must FLOW, not kill the session: MAME drains at UART pace while the
    LAN fills at LAN pace, so output queues and the upstream reads pause
    at the high-water mark (reproduced in review: 500 KB used to tear the
    session down at ~137 KB with 'connection lost mid-write')."""
    print("\n== server: serial backpressure ==")
    logs = []
    upstream = FakeUpstream()
    server = EspAtServer(port=0, log=logs.append)
    server.start()
    port = server._listen.getsockname()[1]
    mame = FakeMame(port)
    mame.collect(b"ready")
    mame.say(b"ATE0\r\n")
    mame.collect(b"OK")
    mame.say(f'AT+CIPSTART="TCP","127.0.0.1",{upstream.port}\r\n'.encode())
    mame.collect(b"OK")

    TOTAL = 200 * 1024
    payload = b"A" * TOTAL               # no '+' bytes: +IPD regex-safe

    def push():
        # sendall blocks as TCP pushes the pressure back - exactly the
        # point; it completes as the reader drains. Guarded: the teardown
        # at the end of the test can close this socket while it is still
        # blocked, and an unhandled raise in a daemon thread only sprays
        # stderr.
        try:
            upstream.send(payload)
        except OSError:
            pass
    pusher = threading.Thread(target=push, daemon=True)
    pusher.start()

    # Let the queue build WITHOUT reading: the pause must engage instead
    # of the session dying.
    time.sleep(1.0)
    check("the un-drained flood does not kill the session",
          not any("lost mid-write" in ln for ln in logs), logs[-3:])

    # Now drain everything and account for every byte.
    import re
    got = b""
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        chunk = mame.collect(timeout=0.5)
        got += chunk
        seen = sum(int(m) for m in re.findall(rb"\+IPD,(\d+):", got))
        if seen >= TOTAL:
            break
    seen = sum(int(m) for m in re.findall(rb"\+IPD,(\d+):", got))
    check("every byte of the 200 KB body arrives, none lost",
          seen == TOTAL, f"{seen}/{TOTAL}")
    check("and the session is still alive afterwards",
          (mame.say(b"AT\r\n") or b"OK" in mame.collect(b"OK")))
    check("still no mid-write teardown in the log",
          not any("lost mid-write" in ln for ln in logs))
    pusher.join(timeout=5)
    mame.close()
    server.stop()
    upstream.close()


def test_server_relaunch_hammer():
    """The field-reported pattern: launch MAME, close it, relaunch - the
    SECOND session found a dead wire (a zombie listener sharing the port
    swallowed the connect). Five stop/start cycles on ONE fixed port, each
    cycle proving its client is actually SERVED, pin the fix."""
    print("\n== server: relaunch hammer (one port, five sessions) ==")
    probe = EspAtServer(port=0)
    probe.start()
    port = probe._listen.getsockname()[1]
    probe.stop()

    served = 0
    for cycle in range(5):
        s = EspAtServer(port=port)
        try:
            s.start()
        except OSError as ex:
            check(f"cycle {cycle}: port bound again after the last stop()",
                  False, str(ex))
            break
        client = FakeMame(port)
        client.say(b"ATE0\r\n")
        got = client.collect(b"OK")
        if b"OK" in got:
            served += 1
        client.close()
        s.stop()
    check("every relaunch cycle was actually SERVED (no zombie steals)",
          served == 5, f"{served}/5")

    # No port sharing, ever: while one server runs, a second on the same
    # port must fail loudly at start() - silently splitting the port is
    # exactly the every-other-launch field failure. This holds on both
    # platforms after the fix (Windows: SO_EXCLUSIVEADDRUSE; POSIX:
    # SO_REUSEADDR never allowed a second listener).
    a = EspAtServer(port=port)
    a.start()
    b = EspAtServer(port=port)
    shared = True
    t0 = time.monotonic()
    try:
        b.start()
        b.stop()
    except OSError:
        shared = False
    check("a second server on a live port fails loudly instead of sharing",
          not shared, f"bind unexpectedly succeeded after {time.monotonic() - t0:.1f}s")
    a.stop()


def test_server_two_emulators():
    """TWO MAMEs, one proxy: the whole point of the session split.

    Both emulators connect to the same listener, each gets its own engine
    and its own links, and neither can see the other's traffic - the
    failure that would matter is a byte from emulator A surfacing in
    emulator B's +IPD stream, or A's CIPCLOSE dropping B's link.
    """
    print("\n== server: two emulators at once ==")
    logs = []
    up_a = FakeUpstream()
    up_b = FakeUpstream()
    server = EspAtServer(port=0, log=logs.append)
    server.start()
    port = server._listen.getsockname()[1]

    a = FakeMame(port)
    a.collect(b"ready")
    a.say(b"ATE0\r\n")
    a.collect(b"OK")
    b = FakeMame(port)
    b.collect(b"ready")
    b.say(b"ATE0\r\n")
    b.collect(b"OK")
    check("both emulators hold a live session at once",
          server.session_count == 2, server.session_count)
    check("the log labels the emulators once they share the server",
          any("[emulator 2]" in ln for ln in logs), logs[-3:])

    a.say(f'AT+CIPSTART="TCP","127.0.0.1",{up_a.port}\r\n'.encode())
    check("emulator A connects to its own upstream",
          b"CONNECT" in a.collect(b"OK"))
    b.say(f'AT+CIPSTART="TCP","127.0.0.1",{up_b.port}\r\n'.encode())
    check("emulator B connects to its own upstream",
          b"CONNECT" in b.collect(b"OK"))

    a.say(b"AT+CIPSEND=6\r\n")
    a.collect(b">")
    a.say(b"AAAAAA")
    check("emulator A's payload is acknowledged",
          b"SEND OK" in a.collect(b"SEND OK"))
    b.say(b"AT+CIPSEND=6\r\n")
    b.collect(b">")
    b.say(b"BBBBBB")
    check("emulator B's payload is acknowledged",
          b"SEND OK" in b.collect(b"SEND OK"))

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and (
            up_a.received != b"AAAAAA" or up_b.received != b"BBBBBB"):
        time.sleep(0.02)
    check("each upstream received ONLY its own emulator's bytes",
          up_a.received == b"AAAAAA" and up_b.received == b"BBBBBB",
          f"A={up_a.received!r} B={up_b.received!r}")

    up_a.send(b"a" * 10)
    up_b.send(b"b" * 20)
    got_a = a.collect(b"+IPD,10:")
    got_b = b.collect(b"+IPD,20:")
    check("emulator A receives its own downstream frame only",
          b"+IPD,10:" + b"a" * 10 in got_a and b"+IPD,20" not in got_a,
          got_a)
    check("emulator B receives its own downstream frame only",
          b"+IPD,20:" + b"b" * 20 in got_b and b"+IPD,10" not in got_b,
          got_b)

    # A's CIPCLOSE must not touch B's link: same link id (0), different
    # session - the exact confusion a shared link table would produce.
    a.say(b"AT+CIPCLOSE\r\n")
    check("emulator A closes its own link", b"OK" in a.collect(b"OK"))
    up_b.send(b"still here")
    check("emulator B's link survived its neighbour's CIPCLOSE",
          b"+IPD,10:still here" in b.collect(b"+IPD,10:"))

    # One emulator quitting leaves the other, and the server, untouched.
    a.close()
    deadline = time.monotonic() + 3
    while server.session_count != 1 and time.monotonic() < deadline:
        time.sleep(0.02)
    check("a quitting emulator drops only its own session",
          server.session_count == 1, server.session_count)
    check("the server is still running for the survivor", server.running)
    b.say(b"AT\r\n")
    check("the surviving emulator is still served",
          b"OK" in b.collect(b"OK"))

    b.close()
    server.stop()
    up_a.close()
    up_b.close()


def test_server_cipserver_port_share():
    """Two guests running the same Next software both ask CIPSERVER for
    the SAME port; only one can own it on this PC, so the second is
    remapped upwards and told which port it actually got."""
    print("\n== server: two emulators asking for the same CIPSERVER port ==")
    logs = []
    server = EspAtServer(port=0, log=logs.append)
    server.start()
    port = server._listen.getsockname()[1]

    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    want = probe.getsockname()[1]
    probe.close()

    emus = []
    for _ in range(2):
        m = FakeMame(port)
        m.collect(b"ready")
        m.say(b"ATE0\r\n")
        m.collect(b"OK")
        m.say(b"AT+CIPMUX=1\r\n")
        m.collect(b"OK")
        m.say(f"AT+CIPSERVER=1,{want}\r\n".encode())
        check("CIPSERVER answers OK", b"OK" in m.collect(b"OK"))
        emus.append(m)

    ports = [s.net_listen_port for s in server._sessions]
    check("the first emulator got the port it asked for",
          ports[0] == want, ports)
    check("the second emulator was remapped to a free port instead",
          ports[1] is not None and ports[1] != want, ports)
    check("and the remap is announced with the port to connect to",
          any(f"listens on {ports[1]}" in ln for ln in logs), logs[-2:])

    client = socket.create_connection(("127.0.0.1", ports[1]), timeout=3)
    check("the remapped listener belongs to the SECOND emulator",
          b",CONNECT" in emus[1].collect(b",CONNECT"))
    check("and the first emulator saw nothing of that connection",
          b",CONNECT" not in emus[0].collect(timeout=0.3))
    client.close()

    for m in emus:
        m.close()
    server.stop()


def test_server_session_cap():
    """Several emulators are the point; an unbounded pile is not. The
    cap refuses the surplus connection loudly instead of growing the
    process."""
    print("\n== server: the concurrent-emulator cap ==")
    logs = []
    server = EspAtServer(port=0, log=logs.append)
    server.start()
    port = server._listen.getsockname()[1]

    emus = []
    for _ in range(espemu.MAX_SESSIONS):
        m = FakeMame(port)
        m.collect(b"ready")
        emus.append(m)
    check(f"all {espemu.MAX_SESSIONS} allowed emulators are connected",
          server.session_count == espemu.MAX_SESSIONS, server.session_count)

    surplus = FakeMame(port)
    got = surplus.collect(timeout=1.5)
    check("the surplus emulator is refused, not queued",
          got == b"" and server.session_count == espemu.MAX_SESSIONS,
          f"{got!r} sessions={server.session_count}")
    check("and the refusal is logged",
          any("refusing another emulator" in ln for ln in logs), logs[-2:])
    surplus.close()

    # A slot freed by a quitting emulator is reusable straight away.
    emus.pop().close()
    deadline = time.monotonic() + 3
    while server.session_count == espemu.MAX_SESSIONS and \
            time.monotonic() < deadline:
        time.sleep(0.02)
    late = FakeMame(port)
    check("a freed slot takes a new emulator", b"ready" in late.collect(b"ready"))
    late.close()
    for m in emus:
        m.close()
    server.stop()


def test_server_live_verbose():
    """The Settings toggle can change while an earlier MAME still holds
    the shared worker: set_verbose applies without a restart, because
    restarting would cut that emulator's wire."""
    print("\n== server: verbose toggled on a live server ==")
    logs = []
    server = EspAtServer(port=0, log=logs.append)
    server.start()
    port = server._listen.getsockname()[1]
    m = FakeMame(port)
    m.collect(b"ready")
    m.say(b"ATE0\r\n")
    m.collect(b"OK")
    quiet = len(logs)
    server.set_verbose(True)
    check("the live session's engine adopted the new setting",
          all(s.engine._verbose for s in server._sessions))
    m.say(b'AT+CIPSTART="TCP","127.0.0.1",1\r\n')      # refused: traced
    m.collect(b"ERROR")
    deadline = time.monotonic() + 2
    while len(logs) == quiet and time.monotonic() < deadline:
        time.sleep(0.02)
    check("and it traces without the server being restarted",
          len(logs) > quiet and server.running, logs[quiet:])
    m.close()
    server.stop()


def test_server_session_threads():
    """Each emulator gets its OWN loop thread.

    A structural tripwire, because the two failures below are both
    consequences of sharing one: a relapse to a single loop would still
    pass every functional test here while quietly restoring them.
    """
    print("\n== server: a loop thread per emulator ==")
    server = EspAtServer(port=0)
    server.start()
    port = server._listen.getsockname()[1]
    a = FakeMame(port)
    a.collect(b"ready")
    b = FakeMame(port)
    b.collect(b"ready")
    names = {t.name for t in threading.enumerate()}
    check("emulator 1 runs on its own thread", "espemu-emu1" in names, names)
    check("emulator 2 runs on its own thread", "espemu-emu2" in names, names)
    a.close()
    b.close()
    server.stop()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and any(
            t.name.startswith("espemu") for t in threading.enumerate()):
        time.sleep(0.05)
    left = [t.name for t in threading.enumerate() if t.name.startswith("espemu")]
    check("and every one of them is joined by stop()", not left, left)


def test_server_bad_command_isolation():
    """A guest command that makes the HOST's socket layer raise must cost
    that guest an ERROR - nothing more.

    'a..b' and a 70-character label are not OSErrors: create_connection
    resolves the name and the IDNA codec raises UnicodeEncodeError (a
    ValueError). Caught in review, where it escaped the loop thread and
    tore down EVERY session - the neighbour's emulator saw its wire
    aborted mid-transfer.
    """
    print("\n== server: a malformed command stays inside its own session ==")
    logs = []
    server = EspAtServer(port=0, log=logs.append)
    server.start()
    port = server._listen.getsockname()[1]
    a = FakeMame(port)
    a.collect(b"ready")
    a.say(b"ATE0\r\n")
    a.collect(b"OK")
    b = FakeMame(port)
    b.collect(b"ready")
    b.say(b"ATE0\r\n")
    b.collect(b"OK")

    for host in (b"a..b", b"a" * 70 + b".example.com", b"\xff\xfe"):
        a.say(b'AT+CIPSTART="TCP","' + host + b'",80\r\n')
        check(f"a malformed host ({host[:12]!r}...) answers ERROR",
              b"ERROR" in a.collect(b"ERROR", timeout=8))
    # ... and a nonsense CIPSERVER port, which reaches bind() as an
    # OverflowError rather than an OSError.
    a.say(b"AT+CIPMUX=1\r\nAT+CIPSERVER=1,-5\r\n")
    check("a nonsense CIPSERVER port answers ERROR",
          b"ERROR" in a.collect(b"ERROR"))

    check("the neighbour emulator is untouched",
          (b.say(b"AT\r\n") or b"OK" in b.collect(b"OK")))
    check("both sessions and the server are still alive",
          server.running and server.session_count == 2,
          f"running={server.running} sessions={server.session_count}")
    a.say(b"AT\r\n")
    check("and the offending session itself survives",
          b"OK" in a.collect(b"OK"))
    a.close()
    b.close()
    server.stop()


def test_server_cross_session_stall():
    """One emulator's BLOCKING gateway call must not freeze another's UART.

    net_connect waits up to CONNECT_TIMEOUT_S and net_send up to
    SEND_TIMEOUT_S. On a shared loop thread that stall was measured at
    1.96 s and 9.73 s for a bystander emulator that had done nothing
    wrong - well past the ~3 s at which the Next side gives up on its
    module and resets it. With a thread each it is self-inflicted only.

    The block is SIMULATED (the session's own net_connect is swapped for a
    sleeping one) rather than aimed at a blackhole address: whether an
    unrouted address stalls or is rejected instantly depends on the
    network the tests happen to run on - measured at 0.05 s here - and a
    check that only sometimes exercises its subject is not a check.
    """
    print("\n== server: a stalled emulator does not stall its neighbour ==")
    server = EspAtServer(port=0)
    server.start()
    port = server._listen.getsockname()[1]
    a = FakeMame(port)
    a.collect(b"ready")
    a.say(b"ATE0\r\n")
    a.collect(b"OK")
    b = FakeMame(port)
    b.collect(b"ready")
    b.say(b"ATE0\r\n")
    b.collect(b"OK")
    check("both emulators are connected", server.session_count == 2)

    STALL = 1.5
    session_a = server._sessions[0]

    def slow_connect(_link, _host, _port):
        time.sleep(STALL)
        return False
    session_a.net_connect = slow_connect        # the engine calls it by name

    t0 = time.monotonic()
    a.say(b'AT+CIPSTART="TCP","10.0.0.1",80\r\n')
    time.sleep(0.1)                             # let it get into the connect
    t1 = time.monotonic()
    b.say(b"AT\r\n")
    served = b"OK" in b.collect(b"OK", timeout=5)
    neighbour = time.monotonic() - t1
    check("the neighbour is served while the other emulator blocks",
          served and neighbour < 1.0, f"{neighbour:.2f}s (served={served})")
    check("and the neighbour answered BEFORE the block ended (else this "
          "check proves nothing)", neighbour < STALL,
          f"neighbour {neighbour:.2f}s vs stall {STALL}s")
    check("the blocked emulator gets its ERROR once the call returns",
          b"ERROR" in a.collect(b"ERROR", timeout=5)
          and time.monotonic() - t0 >= STALL)
    a.close()
    b.close()
    server.stop()


# ---------------------------------------------------------------------------
# engine: the station address and the Wi-Fi fiction (9.7.54)
# ---------------------------------------------------------------------------
def test_engine_station_identity():
    """What AT+CIFSR / AT+CIPSTA? report, where it comes from (the server's
    value, a live rewrite, the guest's own AT+CIPSTA=), and the joined-AP
    fiction the NextZXOS WiFi wizard needs (see test_wifi_wizard_dialogue)."""
    print("\n== engine: the station address, CIPSTA / CWJAP / CWLAP shapes ==")
    eng, _gw = make_engine()
    check("a bare engine keeps the deterministic default address",
          eng.reported_ip == espemu.STA_IP, eng.reported_ip)
    eng = EspAtEngine(FakeGateway(), station_ip="10.9.8.7")
    eng.take_output()
    ask(eng, b"ATE0\r\n")                 # exact-shape checks below: no echo
    r = ask(eng, b"AT+CIFSR\r\n")
    check("CIFSR reports the address the engine was built with",
          b'+CIFSR:STAIP,"10.9.8.7"' in r and b"OK" in r, r)
    r = ask(eng, b"AT+CIPSTA?\r\n")
    check("CIPSTA? answers the AT 1.x three-line shape, ip first",
          r == (b'\r\n+CIPSTA:ip:"10.9.8.7"\r\n+CIPSTA:gateway:"10.9.8.1"\r\n'
                b'+CIPSTA:netmask:"255.255.255.0"\r\n\r\nOK\r\n'), r)
    r = ask(eng, b"AT+CIPSTA_CUR?\r\n")
    check("the _CUR spelling answers under its own name",
          b'+CIPSTA_CUR:ip:"10.9.8.7"' in r and b"OK" in r, r)
    eng.station_ip = "10.9.8.8"            # the server's live rewrite
    check("a live rewrite is reported at the next query",
          b'STAIP,"10.9.8.8"' in ask(eng, b"AT+CIFSR\r\n"))
    check("a garbage construction value falls back to the default",
          EspAtEngine(FakeGateway(), station_ip="ten.nine").reported_ip
          == espemu.STA_IP)
    # The guest's own static address (the wizard's "Set Manual IP").
    check("CIPSTA= with a dotted quad is OK",
          ask(eng, b'AT+CIPSTA="192.168.7.7"\r\n') == b"\r\nOK\r\n")
    check("...and overrides what CIFSR reports",
          b'STAIP,"192.168.7.7"' in ask(eng, b"AT+CIFSR\r\n"))
    check("...and what CIPSTA? reports",
          b'+CIPSTA:ip:"192.168.7.7"' in ask(eng, b"AT+CIPSTA?\r\n"))
    eng.station_ip = "10.9.8.9"
    check("the guest's override outranks a live rewrite",
          b'STAIP,"192.168.7.7"' in ask(eng, b"AT+CIFSR\r\n"))
    check("CIPSTA= with a gateway and netmask too is OK",
          ask(eng, b'AT+CIPSTA_CUR="10.1.1.1","10.1.1.254","255.255.0.0"\r\n')
          == b"\r\nOK\r\n")
    check("CIPSTA= with a non-address is ERROR and changes nothing",
          ask(eng, b'AT+CIPSTA="router.local"\r\n') == b"\r\nERROR\r\n"
          and b'STAIP,"10.1.1.1"' in ask(eng, b"AT+CIFSR\r\n"))
    check("CWDHCP (DHCP back on) hands the configured address back",
          ask(eng, b"AT+CWDHCP=1,1\r\n") == b"\r\nOK\r\n"
          and b'STAIP,"10.9.8.9"' in ask(eng, b"AT+CIFSR\r\n"))
    ask(eng, b'AT+CIPSTA="192.168.7.7"\r\n')
    ask(eng, b"AT+RST\r\n")
    check("RST hands it back too",
          b'STAIP,"10.9.8.9"' in ask(eng, b"ATE0\r\nAT+CIFSR\r\n"))
    check("CIPSTAMAC? answers the station MAC",
          b'+CIPSTAMAC:"' + espemu.STA_MAC.encode() + b'"'
          in ask(eng, b"AT+CIPSTAMAC?\r\n"))
    check("CIPSTATUS is still politely agreed to",
          ask(eng, b"AT+CIPSTATUS\r\n") == b"\r\nOK\r\n")
    check("CIPSTART still reaches its own handler, not CIPSTA's",
          b"CONNECT" in ask(eng, b'AT+CIPSTART="TCP","10.0.0.9",2048\r\n'))
    # The Wi-Fi fiction.
    r = ask(eng, b"AT+CWJAP?\r\n")
    check("CWJAP? names the joined access point, AT 1.x shape",
          r == (f'\r\n+CWJAP:"{espemu.STA_SSID}","{espemu.AP_MAC}",1,-40'
                f'\r\n\r\nOK\r\n').encode(), r)
    check("CWJAP_CUR? answers under its own name",
          b'+CWJAP_CUR:"' in ask(eng, b"AT+CWJAP_CUR?\r\n"))
    r = ask(eng, b'AT+CWJAP="Home Wi-Fi","secret"\r\n')
    check("a join is accepted with the firmware's chatter",
          r == b"\r\nWIFI CONNECTED\r\nWIFI GOT IP\r\n\r\nOK\r\n", r)
    check("...and remembered as the joined name",
          b'+CWJAP:"Home Wi-Fi"' in ask(eng, b"AT+CWJAP?\r\n"))
    check("a join with an empty SSID is ERROR",
          ask(eng, b'AT+CWJAP="",""\r\n') == b"\r\nERROR\r\n")
    check("a bare CWJAP is ERROR",
          ask(eng, b"AT+CWJAP\r\n") == b"\r\nERROR\r\n")
    check("the test form CWJAP=? is OK and joins nothing",
          ask(eng, b"AT+CWJAP=?\r\n") == b"\r\nOK\r\n"
          and b'+CWJAP:"Home Wi-Fi"' in ask(eng, b"AT+CWJAP?\r\n"))
    ask(eng, b"AT+RST\r\n")
    ask(eng, b"ATE0\r\n")
    check("RST forgets the joined name",
          b'+CWJAP:"' + espemu.STA_SSID.encode() in ask(eng, b"AT+CWJAP?\r\n"))
    r = ask(eng, b"AT+CWLAP\r\n")
    check("CWLAP lists the fiction's one access point",
          r == (f'\r\n+CWLAP:(0,"{espemu.STA_SSID}",-40,"{espemu.AP_MAC}",1,0)'
                f'\r\n\r\nOK\r\n').encode(), r)
    check("CWMODE? says station",
          ask(eng, b"AT+CWMODE?\r\n") == b"\r\n+CWMODE:1\r\n\r\nOK\r\n")
    check("CWMODE=? lists 1-3",
          ask(eng, b"AT+CWMODE=?\r\n") == b"\r\n+CWMODE:(1-3)\r\n\r\nOK\r\n")
    check("CWMODE=1 is OK, CWMODE=9 is ERROR",
          ask(eng, b"AT+CWMODE=1\r\n") == b"\r\nOK\r\n"
          and ask(eng, b"AT+CWMODE=9\r\n") == b"\r\nERROR\r\n")
    check("CWDHCP? reports DHCP on",
          ask(eng, b"AT+CWDHCP_CUR?\r\n") == b"\r\n+CWDHCP_CUR:3\r\n\r\nOK\r\n")
    for cmd in (b"AT+CIPDNS?\r\n", b"AT+CIPDNS_CUR?\r\n",
                b"AT+CIPDNS=1,8.8.8.8,1.1.1.1\r\n", b"AT+CIPDNS_DEF=0\r\n",
                b"AT+CIUPDATE\r\n"):
        check(f"{cmd.strip().decode()} is refused like a real AT 1.x module",
              ask(eng, cmd) == b"\r\nERROR\r\n")
    check("an unknown AT command is still politely agreed to",
          ask(eng, b"AT+CIPSTO=0\r\n") == b"\r\nOK\r\n")

    # Review round (9.7.54): every one of these was a reproduced defect.
    ask(eng, b'AT+CIPSTA="10.0.0.200"\r\n')
    check("CWDHCP=0,1 (the wizard's 'Set Manual DNS' first step) KEEPS a "
          "manual IP",
          ask(eng, b"AT+CWDHCP=0,1\r\n") == b"\r\nOK\r\n"
          and b'STAIP,"10.0.0.200"' in ask(eng, b"AT+CIFSR\r\n"))
    check("CWDHCP=1,0 (station DHCP off, AT 1.x) keeps it too",
          ask(eng, b"AT+CWDHCP_CUR=1,0\r\n") == b"\r\nOK\r\n"
          and b'STAIP,"10.0.0.200"' in ask(eng, b"AT+CIFSR\r\n"))
    check("CWDHCP with one or no number is ERROR and keeps it",
          ask(eng, b"AT+CWDHCP=1\r\n") == b"\r\nERROR\r\n"
          and ask(eng, b"AT+CWDHCP=x,1\r\n") == b"\r\nERROR\r\n"
          and b'STAIP,"10.0.0.200"' in ask(eng, b"AT+CIFSR\r\n"))
    check("CWDHCPS (the softAP's DHCP range) is another command: polite OK, "
          "the manual IP kept",
          ask(eng, b'AT+CWDHCPS_CUR=1,3,"1.2.3.4","1.2.3.5"\r\n') == b"\r\nOK\r\n"
          and b'STAIP,"10.0.0.200"' in ask(eng, b"AT+CIFSR\r\n"))
    check("CWDHCP=17,1 (the wizard's 'Set automatic IP/DNS') hands it back",
          ask(eng, b"AT+CWDHCP=17,1\r\n") == b"\r\nOK\r\n"
          and b'STAIP,"10.9.8.9"' in ask(eng, b"AT+CIFSR\r\n"))
    check("CWLAPOPT (the scan options) is another command: polite OK",
          ask(eng, b"AT+CWLAPOPT=1,31\r\n") == b"\r\nOK\r\n")
    check("the filtered CWLAP lists the AP when it is the one asked for",
          b"+CWLAP:" in ask(eng, f'AT+CWLAP="{espemu.STA_SSID}"\r\n'.encode()))
    check("...and nothing (just OK) for another name",
          ask(eng, b'AT+CWLAP="nope"\r\n') == b"\r\nOK\r\n")
    check("CIPSTA=\"0.0.0.0\" is ERROR (the consumers read it as unjoined)",
          ask(eng, b'AT+CIPSTA="0.0.0.0"\r\n') == b"\r\nERROR\r\n")
    check("CIPSTA= with a broadcast or a multicast address is ERROR",
          ask(eng, b'AT+CIPSTA="255.255.255.255"\r\n') == b"\r\nERROR\r\n"
          and ask(eng, b'AT+CIPSTA="224.0.0.1"\r\n') == b"\r\nERROR\r\n")
    check("CIPSTA= with an UNQUOTED address is ERROR, as on the firmware",
          ask(eng, b"AT+CIPSTA=10.0.0.7\r\n") == b"\r\nERROR\r\n")
    check("an SSID with a comma inside its quotes is kept whole",
          ask(eng, b'AT+CWJAP="My,Net","pw"\r\n').endswith(b"OK\r\n")
          and b'+CWJAP:"My,Net"' in ask(eng, b"AT+CWJAP?\r\n"))
    check("an escaped quote round-trips, re-escaped in the reply",
          ask(eng, b'AT+CWJAP="a\\"b","pw"\r\n').endswith(b"OK\r\n")
          and b'+CWJAP:"a\\"b"' in ask(eng, b"AT+CWJAP?\r\n"))
    check("an UNQUOTED SSID is ERROR",
          ask(eng, b"AT+CWJAP=Home,pw\r\n") == b"\r\nERROR\r\n")
    check("the test form CWJAP=? joins nothing",
          ask(eng, b"AT+CWJAP=?\r\n") == b"\r\nOK\r\n"
          and b'+CWJAP:"a\\"b"' in ask(eng, b"AT+CWJAP?\r\n"))
    r = ask(eng, b"AT+GMR\r\n")
    check("GMR answers the AT 1.x three-line shape, the emulator's name first",
          r.startswith(b"\r\nAT version:espemu-") and b"\r\nSDK version:" in r
          and b"\r\ncompile time:" in r and r.endswith(b"\r\nOK\r\n"), r)


def test_wifi_wizard_dialogue():
    """NextZXOS's WiFi wizard (apps/wifi/setup/WIFI2.BAS on the distribution
    card: "WIFI wizard v2p3" by Tony Hoyle and Tim Gilberts) replayed against
    the engine with the wizard's OWN string routines modelled exactly as the
    BASIC does them: readln() drops every byte <= 32 and ends a line on CR;
    cmd() collects lines until OK/ERROR; pos() answers LEN(s$) when the
    needle is absent; between() slices a$(start+1 TO end-1), and a NEGATIVE
    slice bound is "B Integer out of range". That last rule is the field
    failure: a bare OK to AT+CWJAP? gave between() an empty string, pos()
    answered 0 twice, and the wizard died at line 180 before showing its
    menu. The engine now keeps the module joined to an access point."""
    print("\n== engine: the NextZXOS WiFi wizard's dialogue ==")
    eng = EspAtEngine(FakeGateway(), station_ip="10.0.0.31")
    eng.take_output()

    class BasicError(Exception):
        pass

    def cmd(n):                            # WIFI2.BAS lines 1220-1340
        raw = ask(eng, ("AT" + n + "\r\n").encode())
        lines, cur = [], ""
        for b in raw:                      # readln(), lines 1580-1660
            if b > 32:
                cur += chr(b)
            elif b == 13 and cur:
                lines.append(cur)
                cur = ""
        r = []
        for ln in lines:
            if ln == "AT" + n:             # line 1270: the echo, if any
                continue
            if ln in ("OK", "ERROR"):
                break
            r.append(ln)
        return "\r".join(r)

    def pos(s, start, c):                  # lines 1840-1880, 1-based
        for n in range(start, len(s) - len(c) + 1):
            if s[n - 1:n - 1 + len(c)] == c:
                return n
        return len(s)

    def slice_(a, x, y):                   # a$(x TO y)
        if x < 0 or y < 0:
            raise BasicError("B Integer out of range")
        return a[x - 1:y] if y >= x else ""

    def between(a, s, e):                  # lines 1890-1930
        start = pos(a, 1, s) if s else 0
        end = pos(a, start + 1, e) if e else len(a) + 1
        return slice_(a, start + 1, end - 1)

    def splitdns(a):                       # lines 1940-1990
        s1 = pos(a, 1, ":")
        e1 = pos(a, s1, "\r")
        s2 = pos(a, e1, ":")
        e2 = pos(a, s2, "\r")
        return slice_(a, s1 + 1, e1 - 1) + ", " + slice_(a, s2 + 1, e2 - 1)

    try:                                   # lines 100-190
        cmd("E0")
        cmd("+CWMODE=1")
        v = cmd("+GMR")
        fw1 = between(v, ":", "\r")
        fw2 = between(v, "\r", "\r")
        s = cmd("+CWJAP?")
        i = cmd("+CIPSTA?")
        d = cmd("+CIPDNS?")
        i = between(i, '"', '"')
        s = between(s, '"', '"')
        if d != "":
            d = splitdns(d)
    except BasicError as ex:
        check("the wizard's query sequence runs without a BASIC error",
              False, str(ex))
        return
    check("the wizard's query sequence runs without a BASIC error", True)
    check("'IP Address:' shows the station address", i == "10.0.0.31", i)
    check("'Firmware:' shows the emulator, both lines whole",
          fw1.startswith("espemu-") and fw2 == "SDKversion:RS232-ESP-emulation",
          (fw1, fw2))
    check("'Connected to:' shows the access point", s == espemu.STA_SSID, s)
    check("'DNS:' stays blank (CIPDNS? is refused, as on a real module)",
          d == "", d)
    try:
        between("", '"', '"')
        reproduced = False
    except BasicError:
        reproduced = True
    check("an EMPTY CWJAP? reply is exactly the wizard's 'B Integer out of "
          "range' (the pre-9.7.54 failure, on the wizard's own model)",
          reproduced)
    check("the v1 wizard's +CIPDNS_CUR? is refused the same way",
          cmd("+CIPDNS_CUR?") == "")
    # Menu 5, "Scan Networks", then the join (lines 790-930, 470-620).
    a = cmd("+CWLAP")
    names = []
    while a:
        p = pos(a, 1, "\r")
        ln = between(a[:p - 1], '"', '"')
        if ln:
            names.append(ln)
        a = a[p:]
    check("'Scan Networks' finds the fiction's access point",
          names == [espemu.STA_SSID], names)
    cmd('+CWJAP="' + names[0] + '",""')
    check("...and joining it keeps the name",
          between(cmd("+CWJAP?"), '"', '"') == espemu.STA_SSID)
    # Menu 2, "Set Manual IP", then 9, "Refresh" (lines 630-670).
    cmd("+CWDHCP=0,1")
    cmd('+CIPSTA="10.0.0.200"')
    check("'Set Manual IP' is reflected by 'Refresh'",
          between(cmd("+CIPSTA?"), '"', '"') == "10.0.0.200")
    cmd("+CWDHCP=0,1")                     # menu 3, lines 680-740
    cmd("+CIPDNS=1,8.8.8.8,1.1.1.1")
    check("...and survives 'Set Manual DNS' (which sends CWDHCP=0,1 first)",
          between(cmd("+CIPSTA?"), '"', '"') == "10.0.0.200")
    cmd('+CWJAP="Cafe, upstairs","pw"')    # menu 1, a comma in the name
    check("'Set Manual SSID' with a comma shows the whole name (spaces "
          "dropped by the wizard's own readln)",
          between(cmd("+CWJAP?"), '"', '"') == "Cafe,upstairs")
    cmd("+CWDHCP=17,1")                    # menu 4, lines 750-780
    cmd("+CIPDNS=0")
    check("'Set automatic IP/DNS' hands the address back",
          between(cmd("+CIPSTA?"), '"', '"') == "10.0.0.31")


def test_host_addresses():
    """is_ipv4 / primary_ipv4 / host_ipv4_addresses: what the Settings
    picker and the automatic address are built on. Never raising and
    bounded is the contract; the values depend on the box."""
    print("\n== host addresses: is_ipv4 / primary_ipv4 / host_ipv4_addresses ==")
    for good in ("10.0.0.5", "192.168.4.2", "0.0.0.0", "255.255.255.255",
                 "1.2.3.4", " 10.0.0.5 "):
        check(f"{good!r} is an IPv4 address", espemu.is_ipv4(good))
    for bad in ("", None, "10.0.0", "10.0.0.5.6", "10.0.0.256", "10.0.0.05",
                "ten.0.0.5", "10.0.0.5:2048", "::1", "１.2.3.4", "1.2.3.²",
                "10.0.0.-1", "10..0.5"):
        check(f"{bad!a} is not", not espemu.is_ipv4(bad))   # !a: cp1252 consoles
    for good in ("10.0.0.5", "127.0.0.1", "169.254.1.1", "223.255.255.254",
                 "1.0.0.1"):
        check(f"{good!a} can be a station address", espemu.is_station_ipv4(good))
    for bad in ("0.0.0.0", "0.1.2.3", "255.255.255.255", "224.0.0.1",
                "239.255.255.250", "240.0.0.1", "", "lan", "10.0.0.05"):
        check(f"{bad!a} cannot", not espemu.is_station_ipv4(bad))
    p = espemu.primary_ipv4()
    check("primary_ipv4 is None or a real, non-loopback dotted quad",
          p is None or (espemu.is_ipv4(p) and not p.startswith("127.")), p)
    check("an unresolvable probe host answers None, never raises",
          espemu.primary_ipv4("no.such.host.invalid") is None)
    addrs = espemu.host_ipv4_addresses()
    check("host_ipv4_addresses answers a list of dotted quads",
          isinstance(addrs, list) and all(espemu.is_ipv4(a) for a in addrs),
          addrs)
    check("...without loopback, 0.0.0.0 or duplicates",
          len(set(addrs)) == len(addrs)
          and not any(a.startswith(("127.", "0.")) for a in addrs), addrs)
    check("...the primary first when there is one",
          p is None or (bool(addrs) and addrs[0] == p), (p, addrs[:2]))
    check("...bounded: a near-zero timeout still answers a list",
          isinstance(espemu.host_ipv4_addresses(timeout=0.01), list))


def test_server_station_ip():
    """The server's half: a configured address, the automatic one, a LIVE
    change reaching sessions already connected, refusal of garbage, and
    the standalone CLI's --ip."""
    print("\n== server: the station address, configured, automatic and live ==")
    import contextlib
    import io
    for bad in ("10.0.0", "lan", "10.0.0.5:1", "0.0.0.0", "255.255.255.255",
                "224.0.0.1"):
        try:
            EspAtServer(port=0, station_ip=bad)
            check(f"EspAtServer refuses station_ip={bad!r}", False)
        except ValueError:
            check(f"EspAtServer refuses station_ip={bad!r}", True)
    logs = []
    server = EspAtServer(port=0, log=logs.append, station_ip="10.9.8.7")
    server.start()
    port = server._listen.getsockname()[1]
    check("the configured address is what resolve answers",
          server.station_ip == "10.9.8.7"
          and server.resolve_station_ip() == "10.9.8.7")
    mame = FakeMame(port)
    mame.collect(b"ready")
    mame.say(b"ATE0\r\n")
    mame.collect(b"OK")
    mame.say(b"AT+CIFSR\r\n")
    check("a session reports the configured address",
          b'STAIP,"10.9.8.7"' in mame.collect(b"OK"))
    server.set_station_ip("10.9.8.8")
    mame.say(b"AT+CIFSR\r\n")
    check("set_station_ip moves a LIVE session at its next query",
          b'STAIP,"10.9.8.8"' in mame.collect(b"OK"))
    check("...and says so in the log",
          any("now reports the IP address 10.9.8.8" in ln for ln in logs),
          logs[-1:])
    mame2 = FakeMame(port)
    mame2.collect(b"ready")
    mame2.say(b"ATE0\r\nAT+CIFSR\r\n")
    check("a session built after the change gets the new address",
          b'STAIP,"10.9.8.8"' in mame2.collect(b"OK"))
    try:
        server.set_station_ip("nope")
        check("set_station_ip refuses garbage", False)
    except ValueError:
        check("set_station_ip refuses garbage", True)
    check("...and keeps the previous address", server.station_ip == "10.9.8.8")
    before = len(logs)
    check("set_station_ip returns the resolved address",
          server.set_station_ip("10.9.8.6", quiet=True) == "10.9.8.6")
    check("...and quiet=True logs nothing (the app announces it itself)",
          len(logs) == before, logs[before:])
    server.set_station_ip("")
    auto = server.resolve_station_ip()
    check("'' is automatic: this host's primary address, else loopback",
          auto == (espemu.primary_ipv4() or espemu.LOOPBACK_IP), auto)
    mame.say(b"AT+CIFSR\r\n")
    check("the live session follows to the automatic address",
          f'STAIP,"{auto}"'.encode() in mame.collect(b"OK"))
    check("...logged as this PC's primary address (or as loopback)",
          any(("primary address" in ln or "loopback" in ln) for ln in logs),
          logs[-1:])
    mame.close()
    mame2.close()
    server.stop()
    srv2 = EspAtServer(port=0, station_ip="")
    srv2.start()
    m = FakeMame(srv2._listen.getsockname()[1])
    m.collect(b"ready")
    m.say(b"ATE0\r\nAT+CIPSTA?\r\n")
    check("an automatic server's session reports the resolved address",
          f'+CIPSTA:ip:"{srv2.resolve_station_ip()}"'.encode()
          in m.collect(b"OK"))
    m.close()
    srv2.stop()
    args = espemu.build_arg_parser().parse_args(["--ip", "10.1.2.3", "--port", "2300"])
    check("the CLI takes --ip", args.ip == "10.1.2.3" and args.port == 2300)
    check("the CLI's default is automatic",
          espemu.build_arg_parser().parse_args([]).ip == "")
    for bad in ("lan", "0.0.0.0"):
        with contextlib.redirect_stderr(io.StringIO()):
            try:
                espemu.build_arg_parser().parse_args(["--ip", bad])
                check(f"the CLI refuses --ip {bad}", False)
            except SystemExit:
                check(f"the CLI refuses --ip {bad}", True)


def test_server_station_ip_race():
    """A session being built while set_station_ip runs is caught up (review
    round, 9.7.54). The engine resolves its address in _EspSession's
    constructor, BEFORE the session joins the server's list; the live
    rewrite walks that list. A rewrite landing in between missed the
    session, which kept the old address for its whole life. Reproduced
    deterministically: the automatic resolve is held on a gate while the
    rewrite runs."""
    print("\n== server: a station-address change racing a connecting emulator ==")
    gate = threading.Event()
    calls = []
    orig = espemu.primary_ipv4

    def slow_primary(*_a, **_k):
        calls.append(1)
        if len(calls) == 1:
            gate.wait(5)
        return "10.0.0.31"

    espemu.primary_ipv4 = slow_primary
    server = EspAtServer(port=0, station_ip="")
    mame = None
    try:
        server.start()
        mame = FakeMame(server._listen.getsockname()[1])
        deadline = time.monotonic() + 3
        while not calls and time.monotonic() < deadline:
            time.sleep(0.01)
        check("the connecting session is held in its address resolve",
              len(calls) == 1 and server.session_count == 0,
              (len(calls), server.session_count))
        server.set_station_ip("10.9.9.9", quiet=True)
        gate.set()
        mame.collect(b"ready")
        mame.say(b"ATE0\r\nAT+CIFSR\r\n")
        got = mame.collect(b"STAMAC")
        check("the session joins with the address set while it was built",
              b'STAIP,"10.9.9.9"' in got, got)
    finally:
        gate.set()
        espemu.primary_ipv4 = orig
        if mame is not None:
            mame.close()
        server.stop()


def test_app_launch_wiring():
    """Source-level tripwires on the MAME launch flow.

    Those closures need a whole MainWindow to run, so - as elsewhere for
    zxnu_emulator_ops - the seams are checked at source level. What must
    not silently regress: the app SHARES one worker between emulators and
    reference counts it. A relapse to stop-then-start would look fine with
    one MAME and cut the wire of the first one the moment a second launched.
    """
    print("\n== app: the shared-worker launch wiring ==")
    import ast

    repo = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    src = open(os.path.join(repo, "zxnu_emulator_ops.py"), encoding="utf-8").read()
    check("a worker that is already running is REUSED, not restarted",
          "if server is not None and server.running:" in src
          and "return server" in src)

    # ... and the relapse that matters is an UNCONDITIONAL stop at the top
    # of _start_esp_emulation, which every substring above would survive.
    # Ask the AST instead: no bare _stop_esp_emulation() statement may sit
    # at the function's own level - inside an if, guarded, is the point.
    start_fn = next(
        (n for n in ast.walk(ast.parse(src))
         if isinstance(n, ast.FunctionDef) and n.name == "_start_esp_emulation"),
        None)
    check("_start_esp_emulation exists to inspect", start_fn is not None)
    bare_stop = [
        n for n in (start_fn.body if start_fn else [])
        if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call)
        and getattr(n.value.func, "id", "") == "_stop_esp_emulation"
    ]
    check("no UNCONDITIONAL stop-then-start survives in _start_esp_emulation",
          not bare_stop,
          f"line {bare_stop[0].lineno}" if bare_stop else "")
    check("every wired-up launch takes a reference",
          "host._esp_emu_users += 1" in src)
    check("and every emulator exit releases it",
          "_release_esp_emulation(_srv)" in src)
    check("only the LAST emulator out stops the worker",
          "if host._esp_emu_users == 0:" in src
          and "_stop_esp_emulation()" in src)
    check("MAME is told the port the server ACTUALLY listens on",
          "MAME_ESP_CARD_PROXY, _esp_server.port)" in src)
    check("a verbose change applies live instead of restarting a shared worker",
          "server.set_verbose(verbose)" in src)
    check("the missing-ROM verdict is per launch, not per app",
          "_launch_state" in src)
    check("every launch's signals object is kept alive independently",
          "_mame_signals_live" in src)
    # The station address (9.7.54): read from its setting, handed to a new
    # worker, applied LIVE to a shared one, and announced at every launch.
    check("the station address is read from its setting",
          "SETTING_MAME_RS232_ESP_IP" in src and "esp_station_ip_setting(" in src)
    check("a new worker is built with the station address",
          "station_ip=station_ip)" in src)
    check("a station-address change applies live to a shared worker",
          "server.set_station_ip(station_ip, quiet=True)" in src)
    check("the Settings live apply is quiet too, and announced once",
          "server.set_station_ip(_esp_emulation_ip(), quiet=True)" in src)
    check("Settings can move a running worker's address",
          "host._esp_emulation_apply_ip = _esp_emulation_apply_ip" in src)
    check("the address is announced on a new worker, a shared one and a "
          "live Settings change - one line each",
          src.count("_esp_announce_station_ip(server)")
          - src.count("def _esp_announce_station_ip(server)") == 3)


def main():
    test_engine_basics()
    test_engine_echo()
    test_engine_overlong_line()
    test_engine_connect_and_send()
    test_engine_send_failure()
    test_engine_connect_refused()
    test_engine_ipd_framing()
    test_engine_mux_and_server()
    test_engine_rst()
    test_engine_cipdinfo()
    test_server_cipdinfo()
    test_trace_gate()
    test_server_end_to_end()
    test_server_lifecycle()
    test_server_cipserver_relisten()
    test_server_reconnect_race()
    test_server_backpressure()
    test_server_relaunch_hammer()
    test_server_two_emulators()
    test_server_cipserver_port_share()
    test_server_session_cap()
    test_server_live_verbose()
    test_server_session_threads()
    test_server_bad_command_isolation()
    test_server_cross_session_stall()
    test_engine_station_identity()
    test_wifi_wizard_dialogue()
    test_host_addresses()
    test_server_station_ip()
    test_server_station_ip_race()
    test_app_launch_wiring()
    print("\nRESULT:", "ALL PASS" if ok else "FAILURES")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
