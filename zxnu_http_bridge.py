"""zxnu_http_bridge.py — a self-hosted HTTP (Flask) man-in-the-middle that
exposes a NextSync ``-listen`` session as plain web routes.

The point: the Spectrum Next has a built-in ``.http`` dot command
(https://github.com/remy/next-http) that can perform HTTP GET/POST calls
(no TLS, so port 80 by default). By publishing every ``-listen`` verb as an
HTTP route, ANY http client — another Next running ``.http``, curl, a
browser, a script — can drive the file system of the Next currently
connected to this server in ``.sync5 -listen`` mode:

    caller (.http / curl)  --HTTP-->  this bridge  --NextSync-->  remote Next

The module is host-agnostic and reusable: it is wired into both the
ZX-Next-Unite app (over the Remote Explorer's listen worker) and the
standalone ``nextsync5.py`` server (over its -listen console session). Only
the standard library is imported at module load; Flask/werkzeug are imported
lazily in :meth:`NextSyncHttpBridge.start`, so hosts can import this module
unconditionally and report a friendly "pip install flask" message when the
server is actually asked to run.

Wire-up contract (all a host must provide — see :class:`QueueBridgeHost`):

* ``enqueue(cmd) -> bool``   put one command tuple on the live -listen
  session's queue (False when no session is running);
* ``make_cmd(op, a1, a2, reply) -> tuple | None``   translate a canonical
  bridge op (ls/get/put/mkdir/rmdir/rmtree/rm/ren/rcpy/rfsize/free/drives/version/
  forceexit) into the host's own command-tuple dialect, with ``reply`` (a
  :class:`BridgeReply`) riding along as the LAST element (None = the host
  doesn't support that op → HTTP 501);
* ``state() -> dict``   {'listening': bool, 'connected': bool,
  'current': str, 'drives': list|None}.

Multi-session hosts (the app seats up to four ``-listen`` Nexts) may also
provide two OPTIONAL callables:

* ``sessions() -> (active_sid, [(sid, addr, name), …], max_peers)``   the
  live roster snapshot (names may be "");
* ``enqueue_to(sid, cmd) -> bool``   put one command tuple on THAT
  session's own queue (False when the sid is gone) — delivery must not
  move the host's notion of the active session.

With those provided, every op route accepts a session selector
(``?session=N`` or the ``ZXNEXTUNITE-BRIDGE-SESSION`` header; the query
param wins) and ``GET /sessions`` lists the roster. No selector = the
active session, exactly the pre-session behaviour. A selector naming a
session that is gone answers HTTP 410 — never a silent retarget: sids are
minted once per app run and never reused, so a stale id can only mean
"that Next left". Hosts without the callables stay single-session:
/sessions synthesizes one entry (sid 1) from ``state()`` (plus its
``addr`` key when provided), and only ``session=1`` is accepted.

The host's command executor must then fill ``reply`` with a result dict —
and, by convention, a command carrying a reply is SILENT: it reports only
through the reply, never through the host's usual UI signals/prints, so
bridge traffic cannot hijack an open Remote Explorer pane.

Executor reply shapes (both hosts emit these):
    ls      {'ok': True, 'entries': [(is_dir, size, name), …]} | {'ok': False, 'error': str}
    get     {'ok': True, 'count': n, 'last': local_path} | error
    put     {'ok': bool, 'error'?}
    mkdir/rmdir/rm/ren/rmtree   {'ok': bool}
    drives  {'ok': True, 'current': 'C', 'letters': ['C','M']} | error
    free    {'ok': True, 'free': bytes} | error
    rcpy    {'ok': bool, 'files': n, 'error'?}
    rfsize  {'ok': True, 'files': n, 'dirs': n, 'bytes': n} | error
    forceexit   {'ok': True}   (the Next then closes the link and exits)
"""

import base64
import hmac
import importlib.util
import itertools
import json
import os
import queue
import shutil
import socket
import tempfile
import threading
import time

DEFAULT_PORT = 80          # .http's default; HTTP only (no TLS on the Next)

# HTTP header carrying the optional shared secret. Kept in sync with
# zxnu_config.NEXTSYNC_BRIDGE_TOKEN_HEADER (this module stays stdlib-only so it
# does not import the app's config).
BRIDGE_TOKEN_HEADER = "ZXNEXTUNITE-BRIDGE-TOKEN"

# The one route answered WITHOUT that header (9.7.83): a machine asks the
# person at this PC for the token (TokenAsk below).
TOKEN_ASK_PATH = "/asktoken"

# HTTP header carrying the optional session selector (ZXNextRemote sends the
# header rather than &session= so deep paths keep their whole 250-char query
# budget). The query param, when both are present, wins: explicit beats
# ambient.
BRIDGE_SESSION_HEADER = "ZXNEXTUNITE-BRIDGE-SESSION"


def session_label(sid, addr, name=""):
    """THE session label, one composer for every surface: the Remote
    Explorer's machine dropdown, /sessions, and ZXNextRemote's title line
    all show exactly this string — "10.0.0.185 #1 - Next" (the " - name"
    tail only when the machine has a friendly name)."""
    base = f"{addr} #{sid}"
    return f"{base} - {name}" if name else base


def flask_available():
    """True when the optional Flask package is installed. Cheap (no import
    happens), so hosts can gate their UI / -w flag on it without ever
    triggering an ImportError at startup."""
    try:
        return importlib.util.find_spec("flask") is not None
    except (ImportError, ValueError):
        return False
DEFAULT_TIMEOUT = 45.0     # quick verbs: one poll round-trip + margin
# get/put/rcpy/rfsize/rmtree can move real data. Deliberately just UNDER
# the patience of the strictest known client: whoever gives up first
# decides what the user sees, and a 504 naming the stalled op beats
# silence. It costs nothing real — a relay that needs longer than the
# client will wait has already failed from the client's seat. Raise BOTH
# together if the bridge ever streams instead of collect-then-respond.
#
# 270 -> 570 AT 9.7.24, because that client moved: ZXNextRemote 1.3.4
# raised its first-byte patience 300 -> 600 s (HTTP_FIRSTBYTE_TICKS) so a
# multi-megabyte file can cross the bridge at all — at the 115200 its
# transport is pinned to, 5 MB is nine minutes of download, and the old
# ceiling cut it off mid-body. This 270 was the OTHER half of that wall:
# it is this side's budget for pulling the file off the far Next, so a far
# seat that is itself slow could not hand over much more than 2.5 MB
# before this 504'd. 570 keeps the "just under" rule against the new 600.
#
# IT DRAGS THE REAPER WITH IT. PEER_SILENCE_LIMIT must stay ABOVE this
# (tests/test_bridge_stall.py pins it), or a long relayed op reads as a
# dead peer — hence 400 -> 620 in zxnu_workers.py. The price is on that
# constant's own note: a Next that vanishes without a FIN holds its seat
# for ~10 min rather than ~7. Since 9.7.47 a Next dialing from another
# machine leaves after NEXT_PEER_SILENCE_LIMIT (120 s) instead - unless
# held, and NextSyncHttpBridge.body_moving_at() is one of the things that
# hold it (a relayed op's own seat is read inside its reply call, so a
# long relay never counts as silence either way).
LONG_TIMEOUT = 570.0
_LONG_OPS = ("get", "put", "rcpy", "rfsize", "rmtree", "crc")

# ---- "that listener has no crc op" as a STATUS, not as prose (9.7.17) ----
# /crc used to answer 502 for two unrelated things: a listener whose build
# predates the 'K' op - a permanent property of the peer - and one far file
# that would not open. A caller cannot tell them apart, and ZX Next Remote
# latched the first meaning on the first 502: one unreadable file early in a
# folder paste turned CRC verification off for every file after it, silently,
# while the paste kept reporting green.
#
# 501 now carries the peer-wide case ALONE, and only when the far side's own
# version ident PROVES it. Why 501 and not a new code: this bridge already
# says 501 for "this host does not implement that verb" (_run below), the two
# demand the identical client action - stop asking - and both shipped
# PowerShell consumers already route it (ZxNextRemote.psm1 -> Unsupported,
# which PS-Send-ToNext.ps1 tolerates and falls back to /sum on). 404 and 401
# were both rejected: 404 already means "a bridge older than /crc itself" and
# 401 already means the far OS-protection refusal.
#
# The STATUS is the contract - ZX Next Remote reads only that, and a status
# cannot be truncated the way a body can. The marker is for humans, curl and
# the .http dot.
CRC_NO_OP_HTTP = 501
CRC_NO_OP_ERROR = (
    "no-crc-op: this listener predates the crc op (.sync v5.9.2 / "
    "ZX Next Remote 1.0.8 / QLNextRemote 0.1.0) - its own version ident "
    "says so, so no 'K' "
    "was sent")

# Listener builds that answer 'K', by ident type. A THIRD hand-kept twin of
# nextsync5.CRC_FLOORS and zxnu_workers.RE_CRC_FLOORS: this module imports NO
# app module on purpose, because nextsync5.py hosts the bridge standalone.
# tests/test_remote_listen.py asserts all three agree - discipline alone has
# not kept this repo's twins honest.
# zxnt (ZX Next Transfer, the third ZXNR flavor) answers 'K' from its first
# build, 1.6.0 (9.7.49). qlnt (QL Next Transfer, QLNextRemote 1.7.0's second
# job, 9.7.50) shares QLNextRemote's floor: it is the same listener.c, and a
# floor at its first release would make this bridge answer 501 "peer has no
# crc op" for every pre-release build - a provably-old verdict that is false.
BR_CRC_FLOORS = {"sync": (5, 9, 2), "httpbridge": (1, 0, 8), "n2n": (1, 0, 8),
                 "zxnt": (1, 6, 0), "qlnextremote": (0, 1, 0),
                 "qlnt": (0, 1, 0)}


def peer_lacks_crc(res):
    """True ONLY when a /version answer PROVES the far listener has no 'K'
    op: a flavor BR_CRC_FLOORS knows, a build number that parses, and it is
    below that flavor's floor.

    EVERYTHING ELSE IS FALSE, and that asymmetry is the whole design. Never
    asked, could not ask, an unknown flavor, an unparseable number - those
    are UNKNOWN, not old, and they keep the old 502. This answer is relayed
    to a far client as "stop verifying against this peer", so a wrong YES
    silently disables an integrity check while the paste still reports green
    - which is the exact bug being fixed here, one layer up. A wrong NO only
    costs one pointless question.

    Deliberately NOT the negation of the listeners' own _peer_answers_crc /
    re_peer_answers_crc: those are False for four different reasons and three
    of them are "unknown". They gate whether WE ask blind, where being
    conservative is free; this gates what we TELL somebody else."""
    if not res or not res.get("ok"):
        return False                   # never asked, or could not ask
    floor = BR_CRC_FLOORS.get(str(res.get("type") or "").strip().lower())
    if floor is None:
        return False                   # a flavor we do not know
    try:
        v = tuple(int(p) for p in str(res.get("number") or "").strip().split("."))
    except ValueError:
        return False                   # a number we cannot read
    return v < floor


def fmt_size(nbytes):
    """Human-readable size: 512 -> '512 bytes', 1536000 -> '1.5 MB'."""
    if nbytes < 1024:
        return f"{nbytes} bytes"
    v = float(nbytes)
    for unit in ("KB", "MB", "GB", "TB"):
        v /= 1024.0
        if v < 1024.0 or unit == "TB":
            return f"{v:.1f} {unit}"


class BridgeReply:
    """The result sink a bridge command carries through a host's command
    queue. The executor calls :meth:`put` with the result dict; the HTTP
    thread blocks in :meth:`wait`. Hosts detect a bridge command by
    ``isinstance(cmd[-1], BridgeReply)``.

    :meth:`put` is IDEMPOTENT — the first result wins and later ones are
    dropped. That is what lets an executor blanket-resolve every reply it
    might still owe when a session dies (see ``_fail_inflight`` in
    zxnu_workers.py) without any risk of overwriting a real answer that
    the HTTP thread has not collected yet. Before that guarantee existed,
    an exception raised mid-command left the reply unresolved forever and
    the HTTP caller blocked for the whole bridge timeout, receiving no
    bytes and no status — the "transfer wedges on the Nth file" bug."""

    def __init__(self):
        self._q = queue.Queue()
        self._lock = threading.Lock()
        self._done = False

    def put(self, result):
        with self._lock:
            if self._done:
                return False
            self._done = True
        self._q.put(dict(result))
        return True

    @property
    def resolved(self):
        return self._done

    def wait(self, timeout):
        try:
            return self._q.get(timeout=timeout)
        except queue.Empty:
            return None


class QueueBridgeHost:
    """Generic adapter over a queue-drained -listen executor (both the app's
    worker and nextsync5's session are exactly that). Serialises bridge
    commands (one at a time — the underlying session is serial anyway) and
    owns the temp-file plumbing for get (download to a temp dir, hand back
    bytes) and put (write the request body to a temp file the executor can
    stream)."""

    def __init__(self, enqueue, make_cmd, state, sessions=None,
                 enqueue_to=None):
        self._enqueue = enqueue
        self._make_cmd = make_cmd
        self._state = state
        self._sessions = sessions
        self._enqueue_to = enqueue_to
        self._lock = threading.Lock()

    def state(self):
        try:
            return dict(self._state())
        except Exception as ex:                      # noqa: BLE001
            return {"listening": False, "connected": False,
                    "current": "", "drives": None, "error": str(ex)}

    def roster(self):
        """(active_sid, [(sid, addr, name), …], max_peers) or None when this
        host has no session roster (nextsync5's single-session console)."""
        if self._sessions is None:
            return None
        try:
            active, rows, maxp = self._sessions()
            return (active,
                    [(int(s), str(a), str(n or "")) for s, a, n in rows],
                    int(maxp))
        except Exception:                            # noqa: BLE001
            return None

    @staticmethod
    def _gone(session):
        return {"ok": False, "http": 410,
                "error": f"session {session} is gone - "
                         "GET /sessions for the live list"}

    def run(self, op, a1="", a2="", body=None, timeout=None, session=None):
        """Run one canonical bridge op against the connected Next — the
        active session by default, ``session=<sid>`` to target a seated one
        (delivered on that session's own queue; the active/baton state is
        never touched). Returns the executor's result dict; on bridge-level
        failures the dict carries ``ok: False`` plus an ``http`` status
        suggestion (410/501/503/504)."""
        st = self.state()
        if session is not None and self._enqueue_to is None:
            # Single-session host: sid 1 IS the one session; anything else
            # can only be stale. (Validated before the connected gate so a
            # stale id answers 410, not 503, when nothing is connected.)
            if session != 1:
                return self._gone(session)
            session = None
        if not st.get("connected"):
            return {"ok": False, "http": 503,
                    "error": "no Next is connected with '.sync5'"}
        if timeout is None:
            timeout = LONG_TIMEOUT if op in _LONG_OPS else DEFAULT_TIMEOUT
        with self._lock:
            tmp = None
            try:
                if op == "get":
                    tmp = tempfile.mkdtemp(prefix="zxnu_http_get_")
                    a2 = tmp
                elif op == "put":
                    tmp = tempfile.mkdtemp(prefix="zxnu_http_put_")
                    local = os.path.join(
                        tmp, os.path.basename(a1.rstrip("/").rsplit("/", 1)[-1])
                        or "upload.bin")
                    with open(local, "wb") as fh:
                        fh.write(body or b"")
                    a2 = local
                reply = BridgeReply()
                cmd = self._make_cmd(op, a1, a2, reply)
                if cmd is None:
                    return {"ok": False, "http": 501,
                            "error": f"'{op}' is not supported by this server"}
                if session is not None:
                    # Targeted delivery. No roster pre-check: enqueue_to
                    # validates the sid under the worker's own lock, so the
                    # check and the put cannot straddle a departure.
                    if not self._enqueue_to(session, cmd):
                        return self._gone(session)
                elif not self._enqueue(cmd):
                    return {"ok": False, "http": 503,
                            "error": "the -listen session is not running"}
                res = reply.wait(timeout)
                if res is None:
                    return {"ok": False, "http": 504,
                            "error": "timed out waiting for the Next"}
                if op == "get" and res.get("ok"):
                    # Exactly one file downloaded -> hand its bytes back. More
                    # (or none) means the path was a folder: that tree is not
                    # something a single HTTP body can carry.
                    if res.get("count") == 1 and res.get("last"):
                        with open(res["last"], "rb") as fh:
                            res["data"] = fh.read()
                    else:
                        res = {"ok": False, "http": 400,
                               "error": "not a single file (a folder?) — "
                                        "list it with /ls instead"}
                return res
            finally:
                if tmp is not None:
                    shutil.rmtree(tmp, ignore_errors=True)


class _ConnectionLimitMiddleware:
    """WSGI wrapper bounding how many HTTP requests are processed at once.

    Excess requests are not rejected — they block until a slot frees. With
    the default limit of 1 the bridge is strictly serial, which matches the
    '.sync5 -listen' session it drives (one command at a time) and avoids
    concurrent access altogether.

    The slot is held while the wrapped app produces the response and the
    body is fully materialised, then released in this frame's ``finally`` —
    deliberately NOT via a close() callback on the returned iterable:
    werkzeug's serving handler drains the socket before calling close(),
    and a client connection reset during that drain (routine on Windows)
    skips the close() entirely, which would leak the slot forever.
    Buffering is free here — every bridge response is small text or file
    bytes already fully in memory."""

    #: Paths under this prefix take no slot: the catalogue routes answer from
    #: the PC and never touch the '-listen' session the limit protects. A
    #: search that holds its answer for seconds must not stall a '.http'
    #: user of the same bridge, least of all at the default limit of 1.
    #: With no slot to give back there is nothing to buffer either: their
    #: response goes to the server as it is, so that a downloaded file of
    #: any size (/u/file) is read from the disk as it is written out.
    UNLIMITED_PREFIX = "/u/"

    def __init__(self, wsgi_app, limit):
        self._wsgi_app = wsgi_app
        self._sem = threading.BoundedSemaphore(max(1, int(limit)))

    def _serve(self, environ, start_response):
        rv = self._wsgi_app(environ, start_response)
        try:
            return list(rv)
        finally:
            close = getattr(rv, "close", None)
            if close is not None:
                close()

    def __call__(self, environ, start_response):
        path = str(environ.get("PATH_INFO") or "")
        # TOKEN_ASK_PATH (9.7.83) the same: it is answered from this PC at
        # once, and a machine asking for the token must not wait behind
        # another one's long /get.
        if path.startswith(self.UNLIMITED_PREFIX) or path == TOKEN_ASK_PATH:
            return self._wsgi_app(environ, start_response)
        self._sem.acquire()
        try:
            return self._serve(environ, start_response)
        finally:
            self._sem.release()


def _client_on_this_pc(addr):
    """True for a loopback client address (9.7.47): its HTTP bodies cross
    no Wi-Fi, so they never feed body_moving_at - a PowerShell script or an
    emulated Controller on this PC starves no Next's polls. Anything else,
    an unknown address included, counts as on the air."""
    a = str(addr or "").strip().lower()
    return (a.startswith("127.") or a == "::1"
            or a.startswith("::ffff:127."))


class _BodyWatch:
    """Outermost WSGI wrapper (9.7.47) that ends a /get response's
    body-in-motion token when the SERVER has finished writing it - the
    connection limiter below it materialises the body and closes the
    app's iterable before a byte goes out, so Flask's call_on_close would
    fire too early. The view marks such a response by putting its token in
    ``environ["zxnu.body_out"]``; this wrapper hands the server a generator
    that ends the token once the last chunk was written - or when the
    generator is closed or collected, as on a client reset mid-write - and
    ends it at once if the app raises. Every other response passes through
    untouched."""

    def __init__(self, wsgi_app, done):
        self._wsgi_app = wsgi_app
        self._done = done

    def __call__(self, environ, start_response):
        try:
            rv = self._wsgi_app(environ, start_response)
        except BaseException:
            tok = environ.pop("zxnu.body_out", None)
            if tok is not None:
                self._done(tok)
            raise
        tok = environ.pop("zxnu.body_out", None)
        if tok is None:
            return rv
        return self._watch(rv, tok)

    def _watch(self, rv, tok):
        try:
            for chunk in rv:
                yield chunk
        finally:
            try:
                close = getattr(rv, "close", None)
                if close is not None:
                    close()
            finally:
                self._done(tok)


class TokenAsk:
    """A machine asks the person at this PC for the bridge's bearer token
    (9.7.83, GET TOKEN_ASK_PATH): the one request answered without it.

    The answer needs a person, so nothing waits on the wire. The first
    request from an address puts the question on screen (``question``) and
    is answered 202; the machine asks again every couple of seconds and
    gets 202 until the person has answered, then:

      200  the token, as the body's one line        the person said Yes
      403  refused                                  No, or no answer in time
      409  busy                                     another address's question
                                                    is on screen

    A Yes is kept GRANT_FOR seconds for that address (an answer lost on the
    air is asked again without a second question) and a No QUIET_FOR
    seconds (a machine cannot nag). One question at a time.

    ``question(addr, reply)`` is called from the bridge's thread, outside
    the lock, and must not block: it shows the question and later calls
    ``reply(token)`` once from any thread, with the token for Yes and None
    for No. It decides everything about the token (turning the protection
    on first, which may restart the bridge): this object is the app's, one
    for its run, so a question outlives a bridge restart. A reply that
    comes after ANSWER_WITHIN is ignored: the machine was told No.

    Standard library only, like the rest of this module."""

    ANSWER_WITHIN = 150.0     # two questions of a minute each, and a margin
    GRANT_FOR = 30.0
    QUIET_FOR = 60.0

    def __init__(self, question, clock=time.monotonic):
        self._question = question
        self._clock = clock
        self._lock = threading.Lock()
        self._asking = None           # (addr, until, serial)
        self._done = {}               # addr -> (token or None, until)
        self._serial = 0

    def ask(self, addr):
        """(HTTP status, body text) for a request from *addr*."""
        addr = str(addr or "?")
        start = None
        with self._lock:
            now = self._clock()
            for a in [a for a, (_t, until) in self._done.items()
                      if now >= until]:
                del self._done[a]
            if self._asking is not None and now >= self._asking[1]:
                # Nobody answered: a No, and the late answer is ignored.
                self._done[self._asking[0]] = (None, now + self.QUIET_FOR)
                self._asking = None
            if addr in self._done:
                token = self._done[addr][0]
                if token:
                    return 200, token
                return 403, "ERR refused at the PC"
            if self._asking is not None:
                if self._asking[0] == addr:
                    return 202, "PENDING answer the question on the PC"
                return 409, "ERR busy: another machine is asking"
            self._serial += 1
            start = self._serial
            self._asking = (addr, now + self.ANSWER_WITHIN, start)
        try:
            self._question(addr, lambda token, _s=start: self._reply(_s, token))
        except Exception:                                  # noqa: BLE001
            self._reply(start, None)
            return 403, "ERR the question could not be shown"
        return 202, "PENDING answer the question on the PC"

    def status(self):
        """Who is asking now and who was answered lately, never the token:
        {'asking': address or None, 'granted': [...], 'refused': [...]} (the
        MCP server's nextsync_status shows it)."""
        with self._lock:
            now = self._clock()
            live = {a: t for a, (t, until) in self._done.items() if now < until}
            return {
                "asking": (self._asking[0] if self._asking is not None
                           and now < self._asking[1] else None),
                "granted": sorted(a for a, t in live.items() if t),
                "refused": sorted(a for a, t in live.items() if not t)}

    def _reply(self, serial, token):
        token = (token or "").strip() or None
        with self._lock:
            if self._asking is None or self._asking[2] != serial:
                return                # answered already, or too late
            addr = self._asking[0]
            self._asking = None
            self._done[addr] = (token, self._clock() + (
                self.GRANT_FOR if token else self.QUIET_FOR))


class NextSyncHttpBridge:
    """The Flask web server. Construct with a :class:`QueueBridgeHost` (or
    anything exposing ``state()`` and ``run()``), then :meth:`start` /
    :meth:`stop`. Every route answers plain text by default (friendly to a
    Next parsing with ``.http``); append ``&json=1`` for JSON."""

    ROUTES_HELP = (
        "NextSync HTTP bridge - drive the Next connected with '.sync5'\n"
        "Routes (text by default; append &json=1 for JSON):\n"
        "  GET  /status                     server + Next state, partitions\n"
        "  GET  /sessions                   list the seated -listen Nexts\n"
        "       (every op route below also takes &session=<sid> — or the\n"
        "       ZXNEXTUNITE-BRIDGE-SESSION header — to target one seated\n"
        "       Next; no selector = the active one; a departed sid = 410)\n"
        "  GET  /drives                     mounted drive letters\n"
        "  GET  /free?drive=C               free space on a partition\n"
        "  GET  /version-type               what answers this session: httpbridge |\n"
        "       n2n | zxnt (the three ZX Next Remote flavors) | sync (the\n"
        "       .sync5 dot) | qlnextremote | qlnt (the two QL jobs)\n"
        "  GET  /version-number             that responder's own build number\n"
        "  GET  /ls?path=/games             directory listing\n"
        "  GET  /get?path=/games/a.tap      download one file (raw bytes)\n"
        "  POST /put?path=/games/a.tap      upload (request body = the file)\n"
        "  POST /put?path=/f&append=1&size=N  chunked upload: POST pieces\n"
        "       until N bytes arrived, then the file is written in one go\n"
        "  GET  /mkdir?path=/newdir         create a directory\n"
        "  GET  /rmdir?path=/olddir         remove an EMPTY directory\n"
        "  GET  /rmtree?path=/olddir        remove a directory recursively\n"
        "  GET  /rm?path=/old.tap           delete a file\n"
        "  GET  /ren?from=/a&to=/b          rename / move\n"
        "  GET  /rcpy?src=/a&dst=m:/b       copy ON the Next (across drives)\n"
        "  GET  /rfsize?path=/games         total size of a file / tree\n"
        "  GET  /sum?path=/f                16-bit additive checksum + size\n"
        "       of one file (&bare=1: just the checksum digits)\n"
        "  GET  /crc?path=/f                CRC-32 of one file, computed ON the\n"
        "       Next (8 hex digits; &bare=1: just the digits).\n"
        "       501 = this listener has no crc op; 502 = this file failed\n"
        "  GET  /forceexit                  make the Next leave -listen and exit\n"
        "  GET  /asktoken                   ask the person at this PC for the\n"
        "       bearer token: the one route answered without it. 202 = the\n"
        "       question is on screen, ask again; 200 = the token; 403 =\n"
        "       refused; 409 = another machine is asking; 501 = nobody to ask\n"
        "Catalogue routes (ZX Next Remote's Unite! browser; read-only, they\n"
        "answer from this PC and need no Next connected):\n"
        "  GET  /u/hello                    OK unite-browser <protocol> <version>\n"
        "  GET  /u/list?mode=latest         a page of Latest | random | search\n"
        "       (&q=<text> for search, &page=1, &n=12, &t=<result token>):\n"
        "       compact records by default, &json=1 for JSON.\n"
        "       &src=getit|zxdb|zxart|itchio asks one source alone; with\n"
        "       &src=zxart, &k=1 is its By letter list and &k=2 its Pictures;\n"
        "       with &src=itchio, &k=3 to 6 are public lists, with no account\n"
        "       410 = that result is gone, ask again without &t;\n"
        "       501 = this bridge has no catalogue service\n"
        "  GET  /u/sheet?t=<result token>   the pictures of a page of that\n"
        "       result (&page=1, &n=12), ready for the Next's screen: one\n"
        "       palette, then a thumbnail an entry (&pw=64, &ph=48), from\n"
        "       cell &from=0 on. Pending while they are fetched: ask again.\n"
        "       &json=1 says the same without the pixels\n"
        "  GET  /u/item?t=<token>&i=<n>     entry n of that result (from 0):\n"
        "       its fields and its description as lines for the Next;\n"
        "       &json=1 for JSON. Pending while its source is asked.\n"
        "       &p=1 adds its property lines (Author, File, Downloads,\n"
        "       Rating...: up to 8 of 23 bytes after the description)\n"
        "       and bit 4 of its flags: the entry has feedback\n"
        "  GET  /u/feedback?t=<token>&i=<n> that entry's feedback, GetIt's\n"
        "       reviews or zxArt's comments, the newest first, as lines\n"
        "       ready to print (46 bytes each: an ink, 44 characters),\n"
        "       from line &from=0 on, &n=24 at the most; &json=1 for JSON.\n"
        "       Pending while its source is asked; none is a total of 0\n"
        "  GET  /u/fav?t=<token>&i=<n>&on=<0|1>  that entry's heart: one of\n"
        "       the user's favourites (1) or not (0); no on turns it over.\n"
        "       200 = 'UF' 1 and what it is now (0 or 1). /u/list?src=fav\n"
        "       lists the favourites; bit 2 of an entry's flags says it is one\n"
        "  GET  /u/update?f=<flavor>&v=<version>  a ZX Next Remote asks for\n"
        "       a newer build of itself (f = n2n | httpbridge | zxnt).\n"
        "       204 = nothing newer; 200 = 'UP', the token of a result\n"
        "       whose one entry is the update, and the newer version\n"
        "  GET  /u/pic?t=<token>&i=<n>&k=0  picture k of that entry, with a\n"
        "       palette of its own (&pw=160, &ph=120, up to 256 by 192),\n"
        "       in the sheet's format\n"
        "  GET  /u/files?t=<token>&i=<n>    download entry n to this PC, as\n"
        "       the app does, then list its files (&from=0, &n=12): where\n"
        "       the Next writes each, its length, its CRC-32; &json=1 for\n"
        "       JSON. 403 = the app offers no download for this entry\n"
        "  GET  /u/file?t=<token>&i=<n>&f=0 file f of that list, whole;\n"
        "       &s=<k> for its 1024-byte slice k. 409 = ask /u/files first\n"
        "       (sheet, pic and file take &pad=<n>: n zero bytes after the\n"
        "       answer, for a Next whose ESP drops an answer's end)\n")

    def __init__(self, host_adapter, listen_host="0.0.0.0", port=DEFAULT_PORT,
                 log=None, verbose=False, connection_limit=1, auth_token=None,
                 browse_service=None, token_ask=None):
        self._adapter = host_adapter
        # Who answers TOKEN_ASK_PATH (a TokenAsk, or anything with its
        # ask(addr)). None = the route answers 501: a bridge with no person
        # to ask (the tests' fakes, a script) hands its token to nobody.
        self._token_ask = token_ask
        # When each address was last told its token is wrong, on the
        # console: once a minute at most (see the guard).
        self._bad_token_at = {}
        # The catalogue service behind the /u/ routes (zxnu_browse's
        # BrowseService, or anything with its hello / query / page_json /
        # page_bytes; sheet / sheet_json / prefetch for the pictures; item
        # / item_json / picture / picture_json for one entry; feedback /
        # feedback_json for its reviews or comments; files / files_json /
        # file for its download).
        # Handed in, never imported: this module stays stdlib-only.
        # None = every /u/ route answers 501.
        self._browse = browse_service
        self._listen_host = listen_host
        self._port = int(port)
        # Optional shared secret. When set, every request must carry the
        # BRIDGE_TOKEN_HEADER header equal to this value or it is answered with
        # HTTP 401 (see the auth guard installed in _install_routes). None or ""
        # = no authentication (the historical, open behaviour).
        self._auth_token = (auth_token or "").strip() or None
        # How many HTTP requests may be served concurrently. 1 (the default
        # and the recommended value) fully serialises the bridge, matching
        # the serial -listen session behind it.
        self._connection_limit = max(1, int(connection_limit or 1))
        self._log = log or (lambda s: None)
        # verbose: log every HTTP request (method, path, query, payload) and
        # its response (status, body) through self._log — the troubleshooting
        # view behind nextsync5.py's -v.
        self._verbose = bool(verbose)
        self._server = None
        self._thread = None
        # Set by a failed start() when the OS refused the port because
        # something else already holds it (WinError 10048 / EADDRINUSE — and
        # WinError 10013, which Windows raises when http.sys/IIS owns port
        # 80). Hosts use it to show a targeted "port already in use" error.
        self.port_in_use = False
        # Drive letters cached per connection (invalidated when the Next
        # disconnects), so /status can report partition counts without a
        # round-trip on every poll.
        self._drives_cache = None
        # /version-type + /version-number answers, keyed by skey("version").
        # Positive AND negative results are kept: the wire probe against an
        # old listener costs a false-disconnect log and a brief self-healing
        # desync, a toll worth paying once per seat, never per route. Only
        # sid-keyed entries are cached - sids are never reused within a run,
        # while the None (active-session) bucket can move between machines
        # mid-flight and must be re-asked every time.
        self._ident_cache = {}
        # /put?append=1 chunked uploads: per-remote-path spool of the chunks
        # received so far (the Next's .http can POST at most one 16K bank per
        # request, so big files arrive in pieces). Guarded by its own lock —
        # connection_limit may be >1.
        self._put_spool = {}
        self._spool_lock = threading.Lock()
        # Ranged /get relay cache: the last file pulled from the Next, kept
        # for slice serving (ZXNextRemote's overrun-proof retry pulls ~90
        # slices per 115KB — one dot-speed relay, then RAM). One entry:
        # any off=0 request refreshes it, serving the final slice drops it.
        self._get_cache = {"path": None, "data": b""}
        self._get_cache_lock = threading.Lock()
        # Ranged /ls relay cache, the same shape and for the same reason
        # (9.7.25): a client whose de-framer ring is smaller than one
        # listing pulls it in slices, and the far Next must still be asked
        # only once. One entry; any off=0 refreshes it, the final slice
        # drops it.
        self._ls_cache = {"path": None, "text": b""}
        self._ls_cache_lock = threading.Lock()
        # In-flight request registry: rid -> [method, path, start, last_note].
        # Every request is tracked whether or not -v is on, because the two
        # things it powers are worth having always: the live count (exposed
        # on /status and to the UI) and the stall watchdog below. Guarded by
        # its own lock — connection_limit may be >1.
        self._inflight = {}
        self._inflight_lock = threading.Lock()
        self._req_seq = 0
        self._watch_stop = None
        self._watch_thread = None
        # HTTP bodies in motion (9.7.47), behind body_moving_at(): tokens of
        # the /put bodies being read and the /get bodies being written to a
        # client NOT on this PC (token -> its on-the-air estimate's end, or
        # None), and the monotonic time the last one ended (possibly still
        # ahead: a /get's estimate). Never the wait on a seat - a relay in
        # flight moves no HTTP body.
        self._body_lock = threading.Lock()
        self._bodies = {}
        self._body_seq = 0
        self._body_end = None

    # A request still unanswered after SLOW_AFTER seconds is announced, then
    # re-announced every SLOW_EVERY, until it finishes. This is the "who is
    # stuck?" answer: a relay that is merely slow keeps ticking (the client
    # shows its own wait badge meanwhile), while one that is truly wedged
    # says so in the console instead of failing silently minutes later.
    SLOW_AFTER = 15.0
    SLOW_EVERY = 15.0
    _WATCH_TICK = 5.0

    # Hard cap on a single chunked upload's declared size: everything is
    # assembled in memory before the one-shot push to the Next (just like a
    # plain /put buffers its whole body), so refuse absurd declarations.
    MAX_SPOOL = 256 * 1024 * 1024

    # ------------------------------------------------------------------
    @property
    def inflight(self):
        """How many HTTP requests are being served right now. A UI can poll
        this for a live gauge; /status reports it too."""
        with self._inflight_lock:
            return len(self._inflight)

    def inflight_detail(self):
        """[(seconds_running, "GET /get?path=…"), …], longest-waiting first —
        what a gauge shows when the user asks "stuck on WHAT?"."""
        now = time.monotonic()
        with self._inflight_lock:
            rows = [(now - v[2], f"{v[0]} {v[1]}") for v in self._inflight.values()]
        rows.sort(key=lambda r: -r[0])
        return rows

    def _watch_inflight(self):
        """Announce requests that outlive SLOW_AFTER (see the constants)."""
        while not self._watch_stop.is_set():
            self._watch_stop.wait(self._WATCH_TICK)
            if self._watch_stop.is_set():
                break
            now = time.monotonic()
            with self._inflight_lock:
                snapshot = [(rid, list(v)) for rid, v in self._inflight.items()]
            for rid, (method, path, start, noted) in snapshot:
                elapsed = now - start
                if elapsed < self.SLOW_AFTER or elapsed - noted < self.SLOW_EVERY:
                    continue
                with self._inflight_lock:
                    if rid not in self._inflight:
                        continue          # finished while we were looking
                    self._inflight[rid][3] = elapsed
                self._log(f"HTTP .. still waiting {elapsed:.0f}s: {method} {path}")

    #: The slowest over-the-air bridge client's throughput (9.7.47): ZX Next
    #: Remote's Controller behind its ESP at 115200, ~10 KB/s. A /get body
    #: counts as moving until its length at this rate has passed since the
    #: server began writing it - not merely until the write returned: the
    #: application cannot see the bytes leave (measured on Windows 11: a
    #: blocking send of 8 or 64 MiB to a peer reading nothing returns in
    #: milliseconds, the OS holding the rest), and a ZXNR Controller pulls a
    #: multi-megabyte file for minutes. A faster client (a PC) only keeps
    #: the Next seats on their pre-9.7.47 620 s path a little longer.
    AIR_BYTES_PER_S = 10000.0

    def body_moving_at(self):
        """When the bridge last moved a client's HTTP body over the air
        (9.7.47): time.monotonic() while a /put body is being read or a
        /get body (whole or a ranged slice) is being written to a client
        that is not on this PC (a /get for at least len / AIR_BYTES_PER_S
        from the start of its write), else the monotonic time the last such
        body ended, or None if none ever moved. The app's '-listen' worker
        reads it as its ``bridge_xfer_at`` hook: a ZX Next Remote
        Controller's paste starves an idle Wi-Fi seat's polls during its
        HTTP legs as much as during the relay to the other seat (ZX Next
        Remote 1.2.0's field case), so such a seat is held on the long
        silence limit meanwhile. A request waiting on a Next is NOT a body
        in motion: a relay stuck on a dead seat never holds it."""
        with self._body_lock:
            now = time.monotonic()
            if self._bodies:
                return now
            if self._body_end is not None and self._body_end > now:
                return now                 # a /get still on the air
            return self._body_end

    def _body_begin(self, nbytes=None):
        # ``nbytes`` (a /get body's length): the token's end is never
        # stamped before nbytes / AIR_BYTES_PER_S from now.
        with self._body_lock:
            self._body_seq += 1
            tok = self._body_seq
            self._bodies[tok] = (None if nbytes is None else
                                 time.monotonic()
                                 + max(0, int(nbytes))
                                 / float(self.AIR_BYTES_PER_S))
        return tok

    def _body_done(self, tok):
        # Idempotent: a token is ended once, whichever path gets there
        # first (the view, the teardown, the _BodyWatch generator). The end
        # is the later of now and the token's on-the-air estimate, and the
        # clock only ever moves forward.
        with self._body_lock:
            if tok not in self._bodies:
                return
            until = self._bodies.pop(tok)
            end = time.monotonic()
            if until is not None and until > end:
                end = until
            if self._body_end is None or end > self._body_end:
                self._body_end = end

    def forget_idents(self):
        """Drop the per-seat cache behind ``/version-type`` and
        ``/version-number`` (9.7.20). The app calls it on every roster
        event: with Settings → NextSync — Sessions Off a Next dialing back
        in keeps its sid, so the cache key alone cannot tell the build that
        came back from the one that left (a hand-copied newer dot, ZX Next
        Remote in place of the dot). One 'Y' round trip per roster change
        is the whole price."""
        self._ident_cache.clear()

    @property
    def running(self):
        return self._server is not None

    def set_auth_token(self, token):
        """Change the shared secret of a RUNNING bridge (9.7.83): the guard
        reads it at each request, so the very next one is held to it. None
        or "" = the protection off. For the answer to a machine's ask
        (TokenAsk), which must not bounce the server that machine is asking
        again every two seconds."""
        self._auth_token = (token or "").strip() or None

    @property
    def port(self):
        return self._port

    def start(self):
        """Build the Flask app and serve it on a daemon thread. Returns
        (True, "") or (False, "human-readable error") — a missing Flask or an
        occupied port must be a friendly message, not a crash."""
        if self._server is not None:
            return True, ""
        self.port_in_use = False
        if not flask_available():
            return False, ("Flask is not installed - install it with: "
                           "pip install flask")
        from flask import Flask
        from werkzeug.serving import make_server
        # Detach werkzeug's per-request logging (and Flask's error logger)
        # from the host's root logging handlers. Besides being console noise,
        # this is a DEADLOCK guard: those log calls run on the serving
        # threads, and a host whose root handler marshals into a UI thread
        # (the Qt app) would deadlock the moment that UI thread is itself
        # waiting on an HTTP response. The bridge reports through self._log
        # instead.
        import logging
        for name in ("werkzeug", "zxnu_http_bridge"):
            lg = logging.getLogger(name)
            lg.handlers = [logging.NullHandler()]
            lg.propagate = False
        app = Flask("zxnu_http_bridge")
        self._install_routes(app)
        app.wsgi_app = _ConnectionLimitMiddleware(app.wsgi_app,
                                                  self._connection_limit)
        # OUTSIDE the limiter (9.7.47): only out here does the server's own
        # write of a /get body happen inside the wrapper's iteration.
        app.wsgi_app = _BodyWatch(app.wsgi_app, self._body_done)
        # Pre-flight probe: werkzeug binds with SO_REUSEADDR, which on
        # Windows silently SUCCEEDS even when another program already owns
        # the port (the classic WinError 10048 only surfaces for exclusive
        # listeners such as IIS). Probing with SO_EXCLUSIVEADDRUSE first
        # turns "port already in use" into a reliable, friendly error on
        # every platform instead of a half-working server.
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):       # Windows
                probe.setsockopt(socket.SOL_SOCKET,
                                 socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind((self._listen_host, self._port))
        except OSError as ex:
            # WinError 10048 (WSAEADDRINUSE) / errno 98 (Linux) / 48 (macOS):
            # something already listens on the port. WinError 10013
            # (WSAEACCES) usually means the same on Windows when http.sys
            # (IIS/W3SVC) owns port 80; errno 13 (EACCES) on Linux is a
            # privileged-port refusal and gets the generic message instead.
            if getattr(ex, "winerror", None) in (10048, 10013) or \
                    getattr(ex, "errno", None) in (98, 48):
                self.port_in_use = True
                return False, (f"port {self._port} is already in use by "
                               "another program (a web server such as IIS, "
                               "or another bridge?) - the web server has "
                               "not been started")
            return False, (f"could not bind {self._listen_host}:{self._port} "
                           f"({ex}) - the web server has not been started")
        finally:
            try:
                probe.close()
            except OSError:
                pass
        try:
            server = make_server(self._listen_host, self._port, app,
                                 threaded=True)
        except OSError as ex:
            if getattr(ex, "winerror", None) in (10048, 10013) or \
                    getattr(ex, "errno", None) in (98, 48):
                self.port_in_use = True
                return False, (f"port {self._port} is already in use by "
                               "another program - the web server has not "
                               "been started")
            return False, (f"could not bind {self._listen_host}:{self._port} "
                           f"({ex}) - the web server has not been started")
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever,
                                        daemon=True, name="zxnu-http-bridge")
        self._thread.start()
        # Stall watchdog: names any request still unanswered after
        # SLOW_AFTER seconds, so a wedge is visible while it happens.
        self._watch_stop = threading.Event()
        self._watch_thread = threading.Thread(
            target=self._watch_inflight, daemon=True, name="zxnu-http-watch")
        self._watch_thread.start()
        self._log(f"HTTP bridge: serving on port {self._port} "
                  f"(max {self._connection_limit} concurrent "
                  f"connection{'s' if self._connection_limit != 1 else ''})")
        return True, ""

    def stop(self):
        server, self._server = self._server, None
        if server is not None:
            try:
                server.shutdown()
            except Exception:                        # noqa: BLE001
                pass
            self._log("HTTP bridge: stopped")
        self._thread = None
        if self._watch_stop is not None:
            self._watch_stop.set()
        self._watch_thread = None
        with self._inflight_lock:
            self._inflight.clear()
        with self._body_lock:
            if self._bodies:
                # Nothing new moves once the server is down; a /get already
                # handed to the OS keeps its estimate.
                self._bodies.clear()
                now = time.monotonic()
                if self._body_end is None or self._body_end < now:
                    self._body_end = now
        with self._spool_lock:
            self._put_spool.clear()   # drop any unfinished chunked uploads
        with self._get_cache_lock:
            self._get_cache = {"path": None, "data": b""}
        with self._ls_cache_lock:
            self._ls_cache = {"path": None, "text": b""}

    # ------------------------------------------------------------------
    @staticmethod
    def _peek(data, limit=256):
        """Loggable preview of a request/response body: printable text is
        shown as-is (truncated), binary as a hex prefix + size."""
        if not data:
            return "(empty)"
        try:
            text = data.decode("utf-8")
            if all(32 <= ord(c) or c in "\r\n\t" for c in text):
                text = text.replace("\r", "\\r").replace("\n", "\\n")
                return (text[:limit] + f"… ({len(data)} bytes)"
                        if len(text) > limit else text)
        except UnicodeDecodeError:
            pass
        return f"<binary {len(data)} bytes: {data[:24].hex()}…>"

    def _install_routes(self, app):
        from flask import request, Response

        # ---- bearer-token guard (registered FIRST so an unauthorised request
        # is rejected before the verbose tracer below could log its payload) --
        @app.before_request
        def _require_token():          # noqa: ANN202
            if self._auth_token is None:
                return None            # authentication disabled
            if request.path == TOKEN_ASK_PATH:
                return None            # the one request with no token: it
                                       # asks the person at this PC for it
            supplied = request.headers.get(BRIDGE_TOKEN_HEADER, "")
            # Constant-time compare so a wrong token can't be timed byte by byte.
            if supplied and hmac.compare_digest(supplied, self._auth_token):
                return None            # authorised
            # Said on the console (9.7.83), once a minute for an address:
            # the person at this PC sees WHO is refused and how that
            # machine gets the token. The answer's words do not change:
            # ZX Next Remote tells this 401 from the write guard's by them.
            addr = str(request.remote_addr or "?")
            now = time.monotonic()
            # "none" and "a wrong one" are two facts: each has its minute.
            said = (addr, bool(supplied))
            if now - self._bad_token_at.get(said, -1e9) >= 60.0:
                if len(self._bad_token_at) > 256:
                    self._bad_token_at.clear()
                self._bad_token_at[said] = now
                self._log(
                    f"HTTP bridge: {addr} sent "
                    + ("a wrong bearer token" if supplied
                       else "no bearer token")
                    + " (401). On that machine, set this app's token, or "
                      "let it ask for it (ZX Next Remote: Settings, Token).")
            msg = f"missing or invalid {BRIDGE_TOKEN_HEADER}"
            if (request.args.get("json") in ("1", "true", "yes")
                    or "application/json" in (request.headers.get("Accept") or "")):
                return Response(
                    json.dumps({"ok": False, "error": msg, "status": 401}) + "\n",
                    status=401, mimetype="application/json")
            return Response(f"ERR {msg}\n", status=401, mimetype="text/plain")

        # ---- session selector (after the token guard: an unauthorised
        # request never learns whether its sid parses) ---------------------
        @app.before_request
        def _resolve_session():        # noqa: ANN202
            v = ((request.args.get("session") or "").strip()
                 or (request.headers.get(BRIDGE_SESSION_HEADER) or "").strip())
            if not v:
                request.environ["zxnu.session"] = None
                return None
            try:
                n = int(v, 10)
                if n <= 0:
                    raise ValueError
            except ValueError:
                msg = f"bad session selector '{v}' (want a positive integer)"
                if (request.args.get("json") in ("1", "true", "yes")
                        or "application/json"
                        in (request.headers.get("Accept") or "")):
                    return Response(
                        json.dumps({"ok": False, "error": msg,
                                    "status": 400}) + "\n",
                        status=400, mimetype="application/json")
                return Response(f"ERR {msg}\n", status=400,
                                mimetype="text/plain")
            request.environ["zxnu.session"] = n
            return None

        # ---- HTTP bodies in motion (9.7.47, body_moving_at) -------------
        def _over_the_air():
            return not _client_on_this_pc(request.remote_addr)

        def _body_in_done():
            # A /put body is in: whatever follows (the relay to the Next)
            # is the worker's to stamp. Idempotent.
            tok = request.environ.pop("zxnu.body_in", None)
            if tok is not None:
                self._body_done(tok)

        def _body_out(body):
            # Called right before a /get view returns ``body``: the server's
            # write of it is the body in motion, ended by _BodyWatch once
            # written - and never before len(body) / AIR_BYTES_PER_S. Never
            # before the relay's answer is in hand: waiting on a seat moves
            # no HTTP body. Returns ``body`` for the Response.
            if _over_the_air() and "zxnu.body_out" not in request.environ:
                request.environ["zxnu.body_out"] = self._body_begin(len(body))
            return body

        # ---- in-flight tracking (always) + -v tracing --------------------
        # Registered unconditionally: the live count and the stall watchdog
        # are diagnostics you want available the moment something wedges,
        # not after reproducing it with a flag flipped. Only the per-request
        # log lines are gated on -v.
        @app.before_request
        def _track_request():              # noqa: ANN202
            path = request.full_path.rstrip("?")
            with self._inflight_lock:
                self._req_seq += 1
                rid = self._req_seq
                self._inflight[rid] = [request.method, path, time.monotonic(), 0.0]
                n = len(self._inflight)
            request.environ["zxnu.rid"] = rid
            if request.path == "/put" and _over_the_air():
                # Begun HERE, before anything reads the body (the -v trace
                # below may): ended once the view has it, or by the
                # teardown whatever happens.
                request.environ["zxnu.body_in"] = self._body_begin()
            if self._verbose:
                line = f"HTTP -> [{n}] {request.method} {path}"
                body = request.get_data(cache=True)
                if body:
                    line += f" payload: {self._peek(body)}"
                self._log(line)

        @app.after_request
        def _trace_response(resp):         # noqa: ANN202
            rid = request.environ.get("zxnu.rid")
            with self._inflight_lock:
                entry = self._inflight.pop(rid, None)
                n = len(self._inflight)
            if request.environ.get("zxnu.trace_quiet"):
                return resp        # mid-file ranged slice: tracked, unlogged
            elapsed = time.monotonic() - entry[2] if entry else 0.0
            # A streamed body has no length to report yet; everything the
            # bridge serves today is a complete in-memory response.
            if resp.direct_passthrough:
                size = "streamed"
            else:
                size = f"{len(resp.get_data()):,} bytes"
            # ALWAYS logged, not just under -v: the request line alone says
            # what was ASKED, never whether it was answered, and "did the
            # bridge reply?" is the first question every stalled transfer
            # raises. One line per request, carrying the status, the body
            # size, how long it took and how many requests are still in
            # flight — the last of which is the live gauge, visible without
            # having to know where to look for it.
            self._log(f"HTTP bridge: {resp.status_code} {request.method} "
                      f"{request.path} ({size}, {elapsed:.1f}s"
                      + (f", {n} still in flight)" if n else ")"))
            return resp

        @app.teardown_request
        def _untrack_request(_exc=None):   # noqa: ANN202
            # after_request is skipped when the view raises, so the registry
            # is swept here too — a leaked entry would haunt the gauge and
            # the watchdog forever.
            rid = request.environ.get("zxnu.rid") if request else None
            if rid is not None:
                with self._inflight_lock:
                    self._inflight.pop(rid, None)
            if request:
                # 9.7.47: a /put body token the view never ended (an early
                # answer, an exception) ends here; a /get body token only on
                # an exception - otherwise _BodyWatch ends it once written.
                _body_in_done()
                if _exc is not None:
                    tok = request.environ.pop("zxnu.body_out", None)
                    if tok is not None:
                        self._body_done(tok)

        def wants_json():
            return (request.args.get("json") in ("1", "true", "yes")
                    or "application/json" in (request.headers.get("Accept") or ""))

        def answer(payload, text_lines, status=200):
            """One reply, both shapes: `payload` is the JSON dict, `text_lines`
            the plain-text lines (.http-friendly)."""
            if wants_json():
                return Response(json.dumps(payload) + "\n", status=status,
                                mimetype="application/json")
            return Response("\n".join(text_lines) + "\n", status=status,
                            mimetype="text/plain")

        def fail(res, what):
            status = int(res.get("http", 502))
            err = res.get("error") or f"{what} FAILED on the Next"
            return answer({"ok": False, "error": err, "status": status},
                          [f"ERR {err}"], status)

        def sid_now():
            """This request's session selector (already validated by the
            before_request guard), or None for the active session."""
            return request.environ.get("zxnu.session")

        def skey(path):
            """Cache key for per-session state: sids are never reused within
            an app run, so (sid, path) can't alias across machines. None
            (the active session) is its own bucket — it may move between
            machines mid-flight, which is exactly the pre-session behaviour
            those callers opted into."""
            return (sid_now(), path)

        def run(op, a1="", a2="", body=None, timeout=None):
            sid = sid_now()
            self._log(f"HTTP bridge: {op} {a1} {a2}".rstrip()
                      + (f" [session {sid}]" if sid is not None else ""))
            # Each kwarg only when asked for: adapters (and test fakes)
            # that never learned `session` or `timeout` still work.
            kw = {"body": body}
            if timeout is not None:
                kw["timeout"] = timeout
            if sid is None:
                return self._adapter.run(op, a1, a2, **kw)
            return self._adapter.run(op, a1, a2, session=sid, **kw)

        def need(*names):
            """Fetch required query args (supporting aliases per name tuple);
            returns list of values or None when one is missing."""
            vals = []
            for aliases in names:
                v = ""
                for n in aliases:
                    v = (request.args.get(n) or "").strip()
                    if v:
                        break
                if not v:
                    return None
                vals.append(v)
            return vals

        def bad(msg):
            return answer({"ok": False, "error": msg, "status": 400},
                          [f"ERR {msg}"], 400)

        # ---- help -----------------------------------------------------
        @app.route("/")
        @app.route("/help")
        def _help():
            return Response(self.ROUTES_HELP, mimetype="text/plain")

        # ---- the token, asked of the person at this PC (9.7.83) -------
        @app.route(TOKEN_ASK_PATH)
        def _asktoken():
            if self._token_ask is None:
                status, text = 501, "ERR this bridge has nobody to ask"
            else:
                status, text = self._token_ask.ask(request.remote_addr)
            if status == 202:
                # Asked again every two seconds while the question is up:
                # one console line for the question, not one a poll.
                request.environ["zxnu.trace_quiet"] = True
            resp = Response(text + "\n", status=status, mimetype="text/plain")
            resp.headers["Cache-Control"] = "no-store"
            return resp

        def adapter_roster():
            # getattr, not a straight call: adapters predating (or ignoring)
            # the session surface — tests ship minimal fakes — stay valid.
            fn = getattr(self._adapter, "roster", None)
            return fn() if fn is not None else None

        # ---- sessions -------------------------------------------------
        @app.route("/sessions")
        def _sessions():
            r = adapter_roster()
            if r is None:
                # Single-session host (nextsync5's console): synthesize the
                # one seat from state() so every client sees the same shape.
                st = self._adapter.state()
                if st.get("connected"):
                    rows = [(1, str(st.get("addr") or ""), "")]
                    active = 1
                else:
                    rows, active = [], None
                maxp = 1
            else:
                active, rows, maxp = r
            return answer(
                {"ok": True, "active": active, "count": len(rows),
                 "max": maxp,
                 "sessions": [{"sid": s, "addr": a, "name": n,
                               "label": session_label(s, a, n),
                               "active": s == active}
                              for s, a, n in rows]},
                [f"OK active: {active if active is not None else '-'} "
                 f"count: {len(rows)} max: {maxp}"]
                + [f"{s}\t{session_label(s, a, n)}" for s, a, n in rows])

        # ---- status ---------------------------------------------------
        @app.route("/status")
        def _status():
            st = self._adapter.state()
            roster = adapter_roster()
            # The drives/current pair below describes the ACTIVE session;
            # when the baton moves the cached answer is another machine's.
            active_now = roster[0] if roster else None
            if (self._drives_cache is not None
                    and self._drives_cache.get("sid") != active_now):
                self._drives_cache = None
            drives = st.get("drives")
            if not st.get("connected"):
                self._drives_cache = None
            elif drives is None:
                # The host doesn't track drives itself: query the Next once
                # per connection and cache.
                if self._drives_cache is None:
                    res = self._adapter.run("drives", timeout=15.0)
                    if res and res.get("ok"):
                        self._drives_cache = {
                            "sid": active_now,
                            "current": res.get("current", ""),
                            "drives": list(res.get("letters") or [])}
                if self._drives_cache is not None:
                    st = dict(st, current=self._drives_cache["current"],
                              drives=self._drives_cache["drives"])
                    drives = st["drives"]
            listening = bool(st.get("listening"))
            connected = bool(st.get("connected"))
            parts = len(drives) if drives else 0
            # /status is itself in flight while it answers; report the OTHER
            # requests, which is what "is something stuck?" actually asks.
            busy = self.inflight_detail()[1:]
            payload = {"ok": True, "listening": listening,
                       "connected": connected,
                       "current": st.get("current") or "",
                       "drives": list(drives or []), "partitions": parts,
                       "inflight": len(busy),
                       "busy": [{"seconds": round(s, 1), "request": r}
                                for s, r in busy]}
            # Additive multi-session lines (roster hosts only): appended
            # LAST so strict line-order parsers of the original shape —
            # ZXNextRemote strstr's "connected: yes" — never notice them.
            extra = []
            if roster is not None:
                payload["sessions"] = len(roster[1])
                payload["active"] = active_now
                extra = [f"sessions: {len(roster[1])}",
                         f"active: {active_now if active_now is not None else '-'}"]
            return answer(payload, [
                f"listening: {'yes' if listening else 'no'}",
                f"connected: {'yes' if connected else 'no'}",
                f"current: {st.get('current') or '-'}",
                f"drives: {' '.join(drives) if drives else '-'}",
                f"partitions: {parts}",
                f"inflight: {len(busy)}",
            ] + [f"busy: {s:.0f}s {r}" for s, r in busy] + extra)

        # ---- drives / free -------------------------------------------
        @app.route("/drives")
        def _drives():
            res = run("drives")
            if not res.get("ok"):
                return fail(res, "drives")
            letters = list(res.get("letters") or [])
            return answer(
                {"ok": True, "current": res.get("current", ""),
                 "drives": letters, "partitions": len(letters)},
                ["OK",
                 f"current: {res.get('current', '')}",
                 f"drives: {' '.join(letters)}",
                 f"partitions: {len(letters)}"])

        @app.route("/free")
        def _free():
            drive = (request.args.get("drive") or "").strip()
            res = run("free", drive)
            if not res.get("ok"):
                return fail(res, f"free {drive}")
            n = int(res.get("free") or 0)
            return answer(
                {"ok": True, "drive": drive or res.get("drive", ""),
                 "free_bytes": n, "free_human": fmt_size(n)},
                ["OK", f"drive: {drive or '(current)'}",
                 f"free: {n} bytes ({fmt_size(n)})"])

        # ---- identity (ZX Next Remote 1.0.2+ / .sync5 5.8+) -----------
        # Both routes ride the ONE wire ident query ('Y'): the responder
        # answers its flavor and its build in a single block, and the
        # session layer caches it, so asking for both costs one exchange
        # -- and against an OLD listener (which answers an unknown opcode
        # with silence and a brief self-healing desync) the toll is paid
        # once, then remembered. Built for update automation: the type
        # names the artifact to fetch, the number says whether to.
        def _ident_run():
            k = skey("version")
            if k[0] is not None and k in self._ident_cache:
                return self._ident_cache[k]
            res = run("version")
            if k[0] is not None:
                self._ident_cache[k] = res
            return res

        @app.route("/version-type")
        def _version_type():
            res = _ident_run()
            if not res.get("ok"):
                return fail(res, "version-type")
            v = res.get("type", "")
            return answer({"ok": True, "version-type": v},
                          ["OK", f"version-type: {v}"])

        @app.route("/version-number")
        def _version_number():
            res = _ident_run()
            if not res.get("ok"):
                return fail(res, "version-number")
            v = res.get("number", "")
            return answer({"ok": True, "version-number": v},
                          ["OK", f"version-number: {v}"])

        # ---- listing --------------------------------------------------
        def _ls_relay(path):
            """One listing relay, rendered both ways. Returns
            (payload, lines, None) or (None, None, error response)."""
            res = run("ls", path)
            if not res.get("ok"):
                return None, None, fail(res, f"ls {path}")
            entries = res.get("entries") or []
            lines = [f"OK {len(entries)} entries"]
            for is_dir, size, name in entries:
                lines.append(f"{'D' if is_dir else 'F'}\t{size}\t{name}")
            payload = {"ok": True, "path": path,
                       "entries": [{"dir": bool(d), "size": s, "name": n}
                                   for d, s, n in entries]}
            return payload, lines, None

        @app.route("/ls")
        def _ls():
            v = need(("path", "dir"))
            path = v[0] if v else "/"
            off_arg = request.args.get("off")
            if off_arg is None:
                payload, lines, err = _ls_relay(path)
                if err is not None:
                    return err
                return answer(payload, lines)
            # ---- ranged slices (9.7.25, ZXNextRemote 1.3.4) -------------
            # The SAME contract /get's slices use: &off=&len= serve windows
            # of one relay, a SHORT slice is EOF, X-Total-Size rides along.
            # It exists because a listing is one continuous response and
            # the Next's de-framer ring holds 1023 payload bytes: above
            # 115200 the excess waits in a 512-byte hardware FIFO with
            # 4.4 ms of grace, and a 940-byte listing loses its tail
            # repeatably. Slices keep every response under that.
            #
            # ALWAYS the plain-text body, never JSON: a slice of one half
            # of a JSON document is not JSON, and the only client that
            # slices is the Next, which reads the text form. The unsliced
            # route above still answers either shape.
            try:
                off = int(off_arg)
                ln = int(request.args.get("len") or "512")
            except ValueError:
                return bad("off/len must be integers")
            if off < 0 or not (1 <= ln <= 16384):
                return bad("off/len out of range")
            with self._ls_cache_lock:
                c = self._ls_cache
                text = c["text"] if (off and c["path"] == skey(path)) else None
            if text is None:
                _payload, lines, err = _ls_relay(path)
                if err is not None:
                    return err
                text = ("\n".join(lines) + "\n").encode("utf-8")
                with self._ls_cache_lock:
                    self._ls_cache = {"path": skey(path), "text": text}
            chunk = bytes(text[off:off + ln])
            if off + ln >= len(text):
                with self._ls_cache_lock:
                    if self._ls_cache["path"] == skey(path):
                        self._ls_cache = {"path": None, "text": b""}
            elif off and not self._verbose:
                request.environ["zxnu.trace_quiet"] = True
            return Response(chunk, mimetype="text/plain",
                            headers={"X-Total-Size": str(len(text))})

        # ---- file transfer -------------------------------------------
        @app.route("/get")
        def _get():
            v = need(("path", "file"))
            if not v:
                return bad("missing ?path=")
            path = v[0]
            name = os.path.basename(path.rstrip("/"))
            b64 = request.args.get("b64") in ("1", "true", "yes")
            off_arg = request.args.get("off")
            if off_arg is None:
                res = run("get", path)
                if not res.get("ok"):
                    return fail(res, f"get {path}")
                data = res.get("data") or b""
                # _body_out (9.7.47): the body's write is the HTTP leg.
                if b64:
                    # Base64 body: 7-bit-safe for CSpect's emulated ESP, where
                    # the caller adds .http's -7 flag to decode it back.
                    return Response(_body_out(base64.b64encode(data) + b"\n"),
                                    mimetype="text/plain")
                return Response(
                    _body_out(data), mimetype="application/octet-stream",
                    headers={"Content-Disposition":
                             f'attachment; filename="{name}"'})
            # ---- ranged slices (ZXNextRemote 0.7.10's overrun-proof retry).
            # &off=&len= serve windows of ONE relay, cached bridge-side: a
            # client whose UART cannot survive a streamed body (FIFO overrun
            # during its SD writes) pulls the file in verified bites while
            # the far Next still streams it only once. EOF for the client is
            # a short slice; X-Total-Size rides along for the curious.
            try:
                off = int(off_arg)
                ln = int(request.args.get("len") or "1280")
            except ValueError:
                return bad("off/len must be integers")
            if off < 0 or not (1 <= ln <= 16384):
                return bad("off/len out of range")
            with self._get_cache_lock:
                c = self._get_cache
                data = c["data"] if (off and c["path"] == skey(path)) else None
            if data is None:
                # A fresh file (off=0) — or an evicted cache: relay anew.
                res = run("get", path)
                if not res.get("ok"):
                    return fail(res, f"get {path}")
                data = res.get("data") or b""
                with self._get_cache_lock:
                    self._get_cache = {"path": skey(path), "data": data}
            chunk = bytes(data[off:off + ln])
            done = off + ln >= len(data)
            if done:
                with self._get_cache_lock:
                    if self._get_cache["path"] == skey(path):
                        self._get_cache = {"path": None, "data": b""}
            elif off and not self._verbose:
                # ~90 mid-file slices would bury the console: only the
                # relay (off=0) and the final slice keep their trace line.
                request.environ["zxnu.trace_quiet"] = True
            headers = {"X-Total-Size": str(len(data))}
            # _body_out (9.7.47): each slice's write is an HTTP leg too.
            if b64:
                return Response(_body_out(base64.b64encode(chunk) + b"\n"),
                                mimetype="text/plain", headers=headers)
            headers["Content-Disposition"] = f'attachment; filename="{name}"'
            return Response(_body_out(chunk),
                            mimetype="application/octet-stream",
                            headers=headers)

        def _put_append(path, body):
            """Chunked upload for callers that cannot send a whole file in
            one request — the Next's .http POSTs at most one 16K bank.
            Chunks accumulate in a bridge-side spool; when the declared
            total (&size=) has arrived, the assembled file is pushed to the
            Next in a single put (the -listen transfer handles any size).
            Re-declaring a different size for the same path restarts the
            upload, so a failed transfer can simply be sent again."""
            try:
                total = int(request.args.get("size") or "")
            except ValueError:
                total = -1
            if total < 0:
                return bad("append=1 needs &size=<total file bytes> "
                           "(read the file's length first)")
            if total > self.MAX_SPOOL:
                return bad(f"size {total} exceeds the chunked-upload cap "
                           f"of {self.MAX_SPOOL} bytes")
            with self._spool_lock:
                sp = self._put_spool.get(skey(path))
                if sp is None or sp["size"] != total:
                    sp = {"size": total, "data": bytearray(), "chunks": 0}
                    self._put_spool[skey(path)] = sp
                sp["data"] += body
                sp["chunks"] += 1
                got, chunks = len(sp["data"]), sp["chunks"]
                if got > total:
                    del self._put_spool[skey(path)]
                    return bad(f"append overflow: got {got} of {total} "
                               "declared bytes - upload dropped, send it "
                               "again from the first chunk")
                if got < total:
                    return answer(
                        {"ok": True, "path": path, "done": False,
                         "bytes": got, "size": total, "chunks": chunks},
                        [f"OK append {path} ({got}/{total} bytes)"])
                data = bytes(sp["data"])
                del self._put_spool[skey(path)]
            res = run("put", path, body=data)
            if not res.get("ok"):
                return fail(res, f"put {path}")
            return answer({"ok": True, "path": path, "done": True,
                           "bytes": total, "chunks": chunks},
                          [f"OK put {path} ({total} bytes, "
                           f"{chunks} chunks)"])

        @app.route("/put", methods=["POST", "PUT"])
        def _put():
            v = need(("path", "file"))
            if not v:
                return bad("missing ?path=")
            path = v[0]
            if path.endswith("/") or path.endswith("\\"):
                name = (request.args.get("name") or "").strip()
                if not name:
                    return bad("path ends with '/': add &name=<filename> "
                               "or give the full file path")
                path = path + name
            body = request.get_data() or b""
            _body_in_done()            # 9.7.47: the HTTP leg is over
            if request.args.get("append") in ("1", "true", "yes"):
                return _put_append(path, body)
            with self._spool_lock:
                # A plain put overwrites: also discard any half-done chunked
                # upload spooled for the same path.
                self._put_spool.pop(skey(path), None)
            res = run("put", path, body=body)
            if not res.get("ok"):
                return fail(res, f"put {path}")
            return answer({"ok": True, "path": path, "bytes": len(body)},
                          [f"OK put {path} ({len(body)} bytes)"])

        def _sum16(data):
            return sum(data) & 0xFFFF

        @app.route("/sum")
        def _sum():
            """16-bit additive checksum (sum of all bytes mod 65536) + size
            of one remote file. Cheap for a NextBASIC caller to mirror while
            it uploads, so a transfer can be verified end-to-end; &bare=1
            answers just the checksum digits for trivial parsing."""
            v = need(("path", "file"))
            if not v:
                return bad("missing ?path=")
            res = run("get", v[0])
            if not res.get("ok"):
                return fail(res, f"sum {v[0]}")
            data = res.get("data") or b""
            csum = _sum16(data)
            if request.args.get("bare") in ("1", "true", "yes"):
                return Response(f"{csum}\n", mimetype="text/plain")
            return answer(
                {"ok": True, "path": v[0], "bytes": len(data), "sum16": csum},
                ["OK", f"path: {v[0]}", f"bytes: {len(data)}",
                 f"sum16: {csum}"])

        @app.route("/crc")
        def _crc():
            """CRC-32 of one remote file, computed ON the Next (dot v5.9.2+
            / ZX Next Remote 1.0.8+): 8 upper-case hex digits of the IEEE
            polynomial - zlib.crc32's value - so a caller checks a transfer
            against its own copy from 8 characters instead of pulling the
            file back (which /sum does). &bare=1 answers just the digits. A
            listener that predates the op is refused up front: 501 with a
            "no-crc-op" body, decided from its own version ident and
            without sending 'K' (9.7.17). 502 now means only that THIS
            attempt failed - a file that would not open, or one that did
            not answer - so a caller may treat 501 as a property of the
            peer and 502 as a property of the file."""
            v = need(("path", "file"))
            if not v:
                return bad("missing ?path=")
            # SAY WHICH IT IS (9.7.17). Ahead of the rfsize sizing below, so
            # a listener that provably has no 'K' costs ZERO relay round
            # trips instead of one sizing plus a wait for an answer that can
            # never come. _ident_run is the same cached 'Y' exchange
            # /version-type and /version-number ride: cached per seat, and
            # the listeners serve it from their own session cache without
            # putting anything on the wire, so this is an in-process hop.
            # Only a PROOF refuses - see peer_lacks_crc; anything short of
            # one falls through to the 502 path exactly as before.
            if peer_lacks_crc(_ident_run()):
                return fail({"ok": False, "http": CRC_NO_OP_HTTP,
                             "error": CRC_NO_OP_ERROR}, f"crc {v[0]}")
            # The Next answers nothing while it streams the file, and the
            # dot manages ~30 KB/s, so the flat LONG_TIMEOUT (270 s) would
            # 504 a big file with the Next still busy. Size the wait from
            # the file instead (rfsize, dot v5.2+; 15 KB/s worst case plus
            # a minute), falling back to a flat 15 minutes when the size is
            # not known. The worker's own ceiling is an hour.
            wait = 900.0
            sz = run("rfsize", v[0])
            if sz.get("ok") and isinstance(sz.get("bytes"), int):
                wait = 60.0 + sz["bytes"] / 15000.0
            res = run("crc", v[0], timeout=wait)
            if not res.get("ok"):
                return fail(res, f"crc {v[0]}")
            digest = str(res.get("crc32") or "").upper()
            if request.args.get("bare") in ("1", "true", "yes"):
                return Response(f"{digest}\n", mimetype="text/plain")
            return answer({"ok": True, "path": v[0], "crc32": digest},
                          ["OK", f"path: {v[0]}", f"crc32: {digest}"])

        # ---- single-path verbs ---------------------------------------
        def _path_verb(op, what):
            v = need(("path",))
            if not v:
                return bad("missing ?path=")
            res = run(op, v[0])
            if not res.get("ok"):
                return fail(res, f"{what} {v[0]}")
            return answer({"ok": True, "path": v[0]}, [f"OK {what} {v[0]}"])

        @app.route("/mkdir")
        def _mkdir():
            return _path_verb("mkdir", "mkdir")

        @app.route("/rmdir")
        def _rmdir():
            return _path_verb("rmdir", "rmdir")

        @app.route("/rmtree")
        def _rmtree():
            return _path_verb("rmtree", "rmtree")

        @app.route("/rm")
        def _rm():
            return _path_verb("rm", "rm")

        # ---- two-path verbs ------------------------------------------
        @app.route("/ren")
        def _ren():
            v = need(("from", "old"), ("to", "new"))
            if not v:
                return bad("missing ?from=&to=")
            res = run("ren", v[0], v[1])
            if not res.get("ok"):
                return fail(res, f"ren {v[0]}")
            return answer({"ok": True, "from": v[0], "to": v[1]},
                          [f"OK ren {v[0]} -> {v[1]}"])

        @app.route("/rcpy")
        def _rcpy():
            v = need(("src", "from"), ("dst", "to"))
            if not v:
                return bad("missing ?src=&dst=")
            src, dst = v
            # Same infinite-trap guard as every other rcpy front-end: a
            # folder copied into itself makes the Next-side walk re-read its
            # own growing output forever.
            s = src.rstrip("/").lower()
            d = dst.rstrip("/").lower()
            if d == s or d.startswith(s + "/"):
                return bad("destination equals or is inside the source")
            res = run("rcpy", src, dst)
            if not res.get("ok"):
                return fail(res, f"rcpy {src}")
            n = int(res.get("files") or 0)
            return answer({"ok": True, "src": src, "dst": dst, "files": n},
                          [f"OK rcpy {src} -> {dst} ({n} file(s))"])

        @app.route("/rfsize")
        def _rfsize():
            v = need(("path",))
            if not v:
                return bad("missing ?path=")
            res = run("rfsize", v[0])
            if not res.get("ok"):
                return fail(res, f"rfsize {v[0]}")
            files = int(res.get("files") or 0)
            dirs = int(res.get("dirs") or 0)
            nbytes = int(res.get("bytes") or 0)
            return answer(
                {"ok": True, "path": v[0], "files": files, "dirs": dirs,
                 "bytes": nbytes, "human": fmt_size(nbytes)},
                ["OK", f"files: {files}", f"folders: {dirs}",
                 f"bytes: {nbytes} ({fmt_size(nbytes)})"])

        # ---- session control -----------------------------------------
        @app.route("/forceexit")
        def _forceexit():
            # Tell the connected Next to leave -listen mode: the dot's next
            # poll is answered with the protocol's 'Q', on which it closes
            # the connection and exits cleanly to BASIC. The -listen server
            # keeps running, so a fresh '.sync5 -listen' can reconnect.
            res = run("forceexit")
            if not res.get("ok"):
                return fail(res, "forceexit")
            return answer({"ok": True},
                          ["OK forceexit - the Next is disconnecting"])

        # ---- /u/: the catalogue routes --------------------------------
        # For ZX Next Remote's Unite! browser. They answer from this PC's
        # catalogue service, need no seated Next and take no slot of the
        # connection limit (_ConnectionLimitMiddleware.UNLIMITED_PREFIX).
        # The token guard and the session hook above apply as to any route.
        def u_fail(msg, status):
            return answer({"ok": False, "error": msg, "status": status},
                          [f"ERR {msg}"], status)

        def u_number(name, default, low, high):
            """An optional whole number of the query, or None when it is
            not one or is out of range."""
            v = (request.args.get(name) or "").strip()
            if not v:
                return default
            if (not (v.isascii() and v.isdigit()) or len(v) > 6
                    or not low <= int(v) <= high):
                return None
            return int(v)

        def u_refused(ex):
            """The service names its refusals: 400 (a bad mode, a search
            too short), 403 (an entry whose download the app does not
            offer), 409 (a file asked before its manifest is ready), 410 (a
            result that is gone), 501 (it keeps no favourites) and 502 (a
            source that did not answer for
            an entry: the service's own line, logged the first time it is
            said). Anything else is the service failing, not the caller."""
            status = getattr(ex, "http_status", None)
            if status is not None and getattr(ex, "log", ""):
                self._log(f"HTTP bridge: {request.path}: {ex.log}")
            if status in (400, 403, 409, 410, 501, 502):
                return u_fail(str(ex), status)
            return u_fail(f"the catalogue service failed "
                          f"({type(ex).__name__}: {ex})", 502)

        def u_told(got):
            """Log what the service says for the first time with this
            answer: a picture that could not be fetched, a download that
            ended (and where it was put), once."""
            for line in list(got.get("new_errors") or ()) + list(
                    got.get("news") or ()):
                self._log(f"HTTP bridge: {request.path}: {line}")

        def u_entry():
            """(t, i, w) of a route that names one entry of a result, or
            the refusal as a response in place of t."""
            t = u_number("t", 0, 1, 65535)
            if t is None:
                return u_fail("bad t (want 1..65535)", 400), 0, 0
            if not t:
                return u_fail("missing ?t= (the result token of /u/list)",
                              400), 0, 0
            i = u_number("i", -1, 0, 65535)
            if i is None:
                return u_fail("bad i (want 0..65535)", 400), 0, 0
            if i < 0:
                return u_fail("missing ?i= (the entry's number in the "
                              "result, from 0)", 400), 0, 0
            w = u_number("w", -1, 0, 6)
            if w is None:
                return u_fail("bad w (want 0..6)", 400), 0, 0
            return t, i, None if w < 0 else w

        def u_pad():
            """pad: bytes of filler (zeros) sent after the answer and
            counted in its Content-Length; 0 when absent, None when it is
            not a number of 0 to 8192. For a caller whose network module
            drops the END of an answer it was slow to take: an ESP8266 held
            by flow control when the close arrives loses up to its TCP
            window, 2920 bytes. With filler past that, what is lost is
            filler. The caller knows where its answer ends and stops
            there."""
            return u_number("pad", 0, 0, 8192)

        @app.route("/u/hello")
        def _u_hello():
            svc = self._browse
            if svc is None:
                return u_fail("this bridge has no catalogue service", 501)
            h = svc.hello()
            return answer(
                {"ok": True, "service": h["service"],
                 "protocol": h["protocol"], "version": h["version"]},
                [f"OK {h['service']} {h['protocol']} {h['version']}"])

        @app.route("/u/list")
        def _u_list():
            svc = self._browse
            if svc is None:
                return u_fail("this bridge has no catalogue service", 501)
            n = u_number("n", 12, 1, 12)
            if n is None:
                return u_fail("bad n (want 1..12)", 400)
            page = u_number("page", 1, 1, 999999)
            if page is None:
                return u_fail("bad page (want 1 or more)", 400)
            t = u_number("t", 0, 1, 65535)
            if t is None:
                return u_fail("bad t (want 1..65535)", 400)
            # w: the longest this request may wait for the sources, in
            # seconds; absent, the service's own limits. A caller that
            # must stay awake between asks (the Next polls its keys
            # there) reads a pending result again with w=0.
            w = u_number("w", -1, 0, 6)
            if w is None:
                return u_fail("bad w (want 0..6)", 400)
            mode = (request.args.get("mode") or "").strip()
            if not mode and not t:
                return u_fail("missing ?mode= (latest, random or search)",
                              400)
            # src (9.7.82): one source alone - getit, zxdb, zxart, itchio -
            # for a new question; absent, every source. Handed to the
            # service only when it is there, so a stand-in service with the
            # older signature still answers the plain question.
            src = (request.args.get("src") or "").strip()
            # k (9.7.85): which of zxArt's three lists, with src=zxart
            # alone - 0 or absent its productions, as ever; 1 By letter;
            # 2 Pictures. The list's header says it back in byte 15. With
            # any other src, or none, it is ignored; a k that is none of
            # the three is a 400 whatever the src. Handed to the service
            # only when it asks for another list than the usual one.
            # itch.io has seven (9.8.0: four public ones after its first
            # three), and a k=0 that is THERE is handed on too: it says the
            # Next knows them, and may be answered with another.
            most = 6 if src == "itchio" else 2
            k = u_number("k", 0, 0, most)
            if k is None:
                return u_fail("bad k (want 0..6)" if most == 6 else
                              "bad k (want 0, 1 or 2)", 400)
            try:
                if src and (k or (most == 6 and "k" in request.args)):
                    snap = svc.query(mode, request.args.get("q") or "",
                                     t=t or None, hold=None if w < 0 else w,
                                     src=src, kind=k)
                elif src:
                    snap = svc.query(mode, request.args.get("q") or "",
                                     t=t or None, hold=None if w < 0 else w,
                                     src=src)
                else:
                    snap = svc.query(mode, request.args.get("q") or "",
                                     t=t or None, hold=None if w < 0 else w)
                for name, why in sorted(snap.get("new_errors", {}).items()):
                    self._log(f"HTTP bridge: /u/list: {name} did not "
                              f"answer ({why})")
                if wants_json():
                    return Response(
                        json.dumps(svc.page_json(snap, page, n)) + "\n",
                        mimetype="application/json")
                body = svc.page_bytes(snap, page, n)
            except Exception as ex:                  # noqa: BLE001
                return u_refused(ex)
            # The compact form is the Next's, and the Next asks for this
            # page's pictures next (/u/sheet): start on them now. A hint,
            # no more: the list is answered whatever becomes of it.
            prefetch = getattr(svc, "prefetch", None)
            if prefetch is not None:
                try:
                    prefetch(snap["t"], page, n)
                except Exception:                    # noqa: BLE001
                    pass
            return Response(body, mimetype="application/octet-stream")

        @app.route("/u/sheet")
        def _u_sheet():
            svc = self._browse
            if svc is None or getattr(svc, "sheet", None) is None:
                return u_fail("this bridge has no catalogue service", 501)
            t = u_number("t", 0, 1, 65535)
            if t is None:
                return u_fail("bad t (want 1..65535)", 400)
            if not t:
                return u_fail("missing ?t= (the result token of /u/list)",
                              400)
            page = u_number("page", 1, 1, 999999)
            if page is None:
                return u_fail("bad page (want 1 or more)", 400)
            n = u_number("n", 12, 1, 12)
            if n is None:
                return u_fail("bad n (want 1..12)", 400)
            pw = u_number("pw", 64, 16, 96)
            if pw is None:
                return u_fail("bad pw (want 16..96)", 400)
            ph = u_number("ph", 48, 16, 72)
            if ph is None:
                return u_fail("bad ph (want 16..72)", 400)
            first = u_number("from", 0, 0, 11)
            if first is None:
                return u_fail("bad from (want 0..11)", 400)
            # w: as for /u/list. The sheet is made in the background, so
            # w=0 answers at once, pending or whole.
            w = u_number("w", -1, 0, 6)
            if w is None:
                return u_fail("bad w (want 0..6)", 400)
            pad = u_pad()
            if pad is None:
                return u_fail("bad pad (want 0..8192)", 400)
            try:
                got = svc.sheet(t, page, n, pw, ph, first=first,
                                hold=None if w < 0 else w)
                u_told(got)
                if wants_json():
                    return Response(json.dumps(svc.sheet_json(got)) + "\n",
                                    mimetype="application/json")
                return Response(got["body"] + bytes(pad),
                                mimetype="application/octet-stream")
            except Exception as ex:                  # noqa: BLE001
                return u_refused(ex)

        @app.route("/u/item")
        def _u_item():
            svc = self._browse
            if svc is None or getattr(svc, "item", None) is None:
                return u_fail("this bridge has no catalogue service", 501)
            t, i, hold = u_entry()
            if not isinstance(t, int):
                return t
            # p=1 (9.7.85): with the entry's property lines after its
            # description ("Author    em00k", up to eight of 23 bytes,
            # counted in header bytes 14 and 15; a `props` list in the
            # JSON form). Anything else, or absent: the answer is what it
            # always was, to the byte - a Next before 1.21.0 checks its
            # length. Handed to the service only when it is asked, so a
            # stand-in service with the older signature still answers.
            # Since 9.7.86 p=1 also sets bit 4 of the flags byte when the
            # entry has feedback (`feedback`, a count, in the JSON form):
            # see /u/feedback.
            want_props = (request.args.get("p") or "").strip() == "1"
            # x=1, with p=1 (9.7.91; a Next from 1.26.1 on): the entry's
            # source and the address of its page on the web, up to three
            # lines after the eight. Handed on only when asked, as p is.
            want_web = (request.args.get("x") or "").strip() == "1"
            try:
                if want_props and want_web:
                    got = svc.item(t, i, hold=hold, props=True, web=True)
                elif want_props:
                    got = svc.item(t, i, hold=hold, props=True)
                else:
                    got = svc.item(t, i, hold=hold)
                if wants_json():
                    return Response(json.dumps(svc.item_json(got)) + "\n",
                                    mimetype="application/json")
                return Response(got["body"],
                                mimetype="application/octet-stream")
            except Exception as ex:                  # noqa: BLE001
                return u_refused(ex)

        # An entry's feedback (9.7.86): GetIt's reviews, zxArt's comments,
        # the newest first, as lines ready to print - a 16-byte header
        # ('U' 'B' 1) then 46 bytes a line, from line `from` on, `n` at the
        # most (1..24). 200 also for an entry with none (a total of 0) and
        # for a `from` past the last line (no line); state 1 while this PC
        # still asks the source: the header alone, ask again. A source
        # that does not answer is no feedback, never a refusal.
        @app.route("/u/feedback")
        def _u_feedback():
            svc = self._browse
            if svc is None or getattr(svc, "feedback", None) is None:
                return u_fail("this bridge has no catalogue service", 501)
            t, i, hold = u_entry()
            if not isinstance(t, int):
                return t
            first = u_number("from", 0, 0, 65535)
            if first is None:
                return u_fail("bad from (want 0..65535)", 400)
            n = u_number("n", 24, 1, 24)
            if n is None:
                return u_fail("bad n (want 1..24)", 400)
            try:
                got = svc.feedback(t, i, first, n, hold=hold)
                u_told(got)
                if wants_json():
                    return Response(json.dumps(svc.feedback_json(got)) + "\n",
                                    mimetype="application/json")
                return Response(got["body"],
                                mimetype="application/octet-stream")
            except Exception as ex:                  # noqa: BLE001
                return u_refused(ex)

        # The heart (9.7.96): entry `i` of the result `t` becomes one of
        # the user's favourites (&on=1), stops being one (&on=0), or is
        # turned over (no on). 200 = 'U' 'F' 1 and 0 or 1, what it is now;
        # &json=1 says the same. The Favorites tab, its count and every
        # gallery's hearts follow at once. A GET that changes something:
        # the Next's client has no other verb, and the change is one the
        # same request with the other value undoes.
        @app.route("/u/fav")
        def _u_fav():
            svc = self._browse
            if svc is None or getattr(svc, "favourite", None) is None:
                return u_fail("this bridge has no catalogue service", 501)
            t, i, _hold = u_entry()
            if not isinstance(t, int):
                return t
            on = u_number("on", -1, 0, 1)
            if on is None:
                return u_fail("bad on (want 0 or 1)", 400)
            try:
                got = svc.favourite(t, i, None if on < 0 else bool(on))
                if wants_json():
                    return Response(json.dumps(
                        {"ok": True, "t": got["t"], "i": got["i"],
                         "favourite": got["favourite"]}) + "\n",
                        mimetype="application/json")
                return Response(got["body"],
                                mimetype="application/octet-stream")
            except Exception as ex:                  # noqa: BLE001
                return u_refused(ex)

        # The program's own update (9.7.85): a ZX Next Remote asks, once a
        # run, whether a newer build of itself can be had. 204 = nothing
        # newer; 200 = 'U' 'P' 1, the token of a result that holds ONE
        # entry, the update, and the newer version's text. The Next then
        # reads that result like any other (/u/list with its t, /u/item,
        # /u/files, /u/file), and the question "update now?" is asked ON
        # THE NEXT: nothing is asked on this PC.
        class _NoContent(Response):
            """A 204 that still says 'Content-Length: 0'. Werkzeug drops
            the header from a 204, and the Next's client ends an answer
            at its declared length: without one it waits for the
            connection to close before it reads "nothing newer"."""

            def get_wsgi_headers(self, environ):
                headers = super().get_wsgi_headers(environ)
                headers["Content-Length"] = "0"
                return headers

        @app.route("/u/update")
        def _u_update():
            svc = self._browse
            if svc is None or getattr(svc, "update", None) is None:
                return u_fail("this bridge has no catalogue service", 501)
            flavor = (request.args.get("f") or "").strip().lower()
            have = (request.args.get("v") or "").strip()
            if not flavor:
                return u_fail("missing ?f= (the program's flavor: n2n, "
                              "httpbridge or zxnt)", 400)
            if not have:
                return u_fail("missing ?v= (the program's own version, "
                              "such as 1.21.0)", 400)
            try:
                got = svc.update(flavor, have)
            except Exception as ex:                  # noqa: BLE001
                return u_refused(ex)
            who = (f"{request.remote_addr or '?'} ("
                   f"{'ZX Next Transfer' if flavor == 'zxnt' else 'ZX Next Remote'}"
                   f" {flavor} {have})")
            if not got.get("update"):
                self._log(f"HTTP bridge: {who} asked for an update: "
                          f"{got.get('why') or 'up to date'}")
                if wants_json():
                    return Response(
                        json.dumps({"ok": True, "update": False}) + "\n",
                        mimetype="application/json")
                return _NoContent(status=204,
                                  mimetype="application/octet-stream")
            self._log(f"HTTP bridge: {who} asked for an update: "
                      f"{got['version']} offered")
            if wants_json():
                return Response(
                    json.dumps({"ok": True, "update": True,
                                "version": got["version"],
                                "t": got["t"]}) + "\n",
                    mimetype="application/json")
            return Response(got["body"],
                            mimetype="application/octet-stream")

        @app.route("/u/pic")
        def _u_pic():
            svc = self._browse
            if svc is None or getattr(svc, "picture", None) is None:
                return u_fail("this bridge has no catalogue service", 501)
            t, i, hold = u_entry()
            if not isinstance(t, int):
                return t
            k = u_number("k", 0, 0, 255)
            if k is None:
                return u_fail("bad k (want 0..255)", 400)
            pw = u_number("pw", 160, 16, 256)
            if pw is None:
                return u_fail("bad pw (want 16..256)", 400)
            ph = u_number("ph", 120, 16, 192)
            if ph is None:
                return u_fail("bad ph (want 16..192)", 400)
            pad = u_pad()
            if pad is None:
                return u_fail("bad pad (want 0..8192)", 400)
            try:
                got = svc.picture(t, i, k, pw, ph, hold=hold)
                u_told(got)
                if wants_json():
                    return Response(json.dumps(svc.picture_json(got)) + "\n",
                                    mimetype="application/json")
                return Response(got["body"] + bytes(pad),
                                mimetype="application/octet-stream")
            except Exception as ex:                  # noqa: BLE001
                return u_refused(ex)

        # The two download routes. WHICH entries may be downloaded is the
        # service's to say (the rule the app's own tabs follow): it answers
        # 403 for the others, here and for each file, whatever is asked.
        @app.route("/u/files")
        def _u_files():
            svc = self._browse
            if svc is None or getattr(svc, "files", None) is None:
                return u_fail("this bridge has no catalogue service", 501)
            t, i, hold = u_entry()
            if not isinstance(t, int):
                return t
            first = u_number("from", 0, 0, 65535)
            if first is None:
                return u_fail("bad from (want 0..65535)", 400)
            n = u_number("n", 12, 1, 12)
            if n is None:
                return u_fail("bad n (want 1..12)", 400)
            try:
                got = svc.files(t, i, first, n, hold=hold)
                u_told(got)
                if wants_json():
                    return Response(json.dumps(svc.files_json(got)) + "\n",
                                    mimetype="application/json")
                return Response(got["body"],
                                mimetype="application/octet-stream")
            except Exception as ex:                  # noqa: BLE001
                return u_refused(ex)

        @app.route("/u/file")
        def _u_file():
            svc = self._browse
            if svc is None or getattr(svc, "file", None) is None:
                return u_fail("this bridge has no catalogue service", 501)
            t, i, _hold = u_entry()
            if not isinstance(t, int):
                return t
            f = u_number("f", -1, 0, 65535)
            if f is None:
                return u_fail("bad f (want 0..65535)", 400)
            if f < 0:
                return u_fail("missing ?f= (the file's number in the "
                              "manifest, from 0)", 400)
            s = u_number("s", -1, 0, 65535)
            if s is None:
                return u_fail("bad s (want 0..65535)", 400)
            pad = u_pad()
            if pad is None:
                return u_fail("bad pad (want 0..8192)", 400)
            try:
                # No path is taken from the request: the service opens the
                # file its manifest holds under that number, and nothing
                # else. The body is read from the disk as it goes out.
                got = svc.file(t, i, f, None if s < 0 else s)
            except Exception as ex:                  # noqa: BLE001
                return u_refused(ex)
            if s > 0 and not got["last"] and not self._verbose:
                # A file taken slice by slice would bury the console: the
                # first and the last slice keep their line, as /get's do.
                request.environ["zxnu.trace_quiet"] = True
            chunks, length = got["chunks"], got["length"]
            if pad:
                chunks = itertools.chain(chunks, (bytes(pad),))
                length += pad
            return Response(chunks, mimetype="application/octet-stream",
                            headers={"Content-Length": str(length)},
                            direct_passthrough=True)
