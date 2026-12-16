# NextSync HTTP bridge — drive a remote Next's file system over HTTP

The HTTP bridge is a small self-hosted web server — built on
[Flask](https://flask.palletsprojects.com/) by the Pallets team
(BSD-3-Clause) — that republishes a NextSync **`.sync5`** listener session
as plain HTTP routes:

```
caller (.http on a Next / curl / browser)
        │  HTTP (port 80, no TLS)
        ▼
  HTTP bridge  (inside ZX-Next-Unite, or nextsync5.py -http)
        │  NextSync -listen protocol (TCP 2048)
        ▼
  remote Next running  .sync5
```

Because the Spectrum Next has a built-in **`.http`** dot command
([remy/next-http](https://github.com/remy/next-http), HTTP only — no TLS, port
80 by default, GET **and** POST), one Next can browse, download from, upload
to, and reorganise the SD card of **another** Next over Wi-Fi — with the
bridge in the middle.

## Enabling the bridge

Flask is **optional**: install it with `python -m pip install flask` (it is
listed in `REQUIREMENTS.txt`). Neither host ever errors at startup without
it — the app greys the Settings toggle out (with an install hint in its
tooltip), and `nextsync5.py -w` prints *"please install flask first
(currently disabled)"*.

* **ZX-Next-Unite app** — Settings tab → *"Enable NextSync HTTP bridge (web
  server for the Next's .http command)"*. Off by default; the choice is saved
  in `hdfg.cfg` (`nextsync_http_bridge`) and the server then starts
  automatically with the app. The port defaults to **80** and is set in the
  **port box next to the toggle** (enabled while the bridge is on); the value
  is persisted to `hdfg.cfg` (`nextsync_http_port`, strict `key=value`, no
  spaces) and re-applied at every start — changing it while the bridge runs
  restarts the server on the new port. The bridge drives the Next connected
  to the **Remote Explorer**'s listen server; start that listen server
  automatically too by launching the app with the
  `-start-remote-explorer-listener` switch, so the whole chain comes up
  with no clicks.
* **Standalone server** — `python nextsync5.py -w` (port 80) or
  `-http=8080` for a custom port. `nextsync5.py` lives at the repo root,
  next to `zxnu_http_bridge.py`. Add `-v` to log every HTTP request, its
  payload and the response on the console for troubleshooting.

Both hosts also cap how many HTTP requests the bridge serves **concurrently**
— **1** by default, which is the recommended value to avoid concurrent
access: the `-listen` session behind the bridge runs one command at a time
anyway, so extra simultaneous requests are simply held until a slot frees
(never rejected). In the app the cap is the **"Max connections" box** next to
the port (persisted as `nextsync_http_connection_limit` in `hdfg.cfg`); for
`nextsync5.py` use `-flask-connection-limit:<n>` (`=` also accepted), e.g.
`-flask-connection-limit:5` to allow five at once.

If something already listens on the chosen port (IIS and Skype love port
80), nothing crashes: the app raises a red toast — *"You have specified to
start the flask integration server but port 80 is already in use, the web
server has not been started."* — and `nextsync5.py` prints the equivalent
console error. Stop the other program or pick another port.

Every route answers **plain text** (easy to show or parse on a Next); append
`&json=1` (or send `Accept: application/json`) for JSON. Failures use real
HTTP status codes: `400` bad arguments, `410` the selected session is gone
(see `/sessions`), `501` unsupported — *this host does not implement the
verb*, or on `/crc` *this listener's build does not implement the op* —
`502` the Next said no, `503` no Next connected, `504` timed out.

Remote paths accept an optional drive prefix (`m:/backup`) exactly like every
other NextSync command. URL-encode special characters (space = `%20`).

---

## Security — treat it as a LAN-only file server

Be clear-eyed about what this is: **both the NextSync `-listen` protocol and
the HTTP bridge on top of it are, by default, unauthenticated and
unencrypted.** This is a convenience tool for a trusted home network, not a
hardened service.

* **No transport encryption.** The Next's `.http` dot command speaks **plain
  HTTP only — the Next has no TLS** — so every request, every file and every
  path crosses the network in clear text. Anyone on the same Wi-Fi/LAN segment
  can read or tamper with the traffic.
* **No authentication by default.** Out of the box the bridge answers *anyone*
  who can reach the port: list, download, upload, rename, delete, `rmtree`,
  `forceexit`. The `-listen` protocol underneath has no login either.
* **Full file-system reach.** A caller can read and overwrite arbitrary paths
  on the connected Next's SD card, across every mounted partition (bounded only
  by what NextZXOS itself permits).

The trade-off is deliberate: a Spectrum Next's `.http` client cannot do TLS or
modern authentication, so the bridge stays simple enough to talk to it.
**Run it only on a network you trust — your own home LAN — and never expose the
port to the internet** (no router port-forwarding, no public/cloud host). If
you need to reach it from elsewhere, tunnel it through something that *does*
provide encryption and auth (a VPN, an SSH port-forward, or an authenticating
reverse proxy in front of it).

### Optional bearer token (`ZXNEXTUNITE-BRIDGE-TOKEN`)

As a basic gate against casual access on a shared LAN, the bridge can require a
**shared secret** on every request. This does **not** add encryption — the
token itself travels in clear text over plain HTTP — it only stops a caller
that does not know the token from driving your Next.

Enable it in the **ZX-Next-Unite app → Settings tab**, on the row directly
under the bridge toggle:

1. Tick **"Require bearer token"**. The first time you do, a random
   **64-character** alphanumeric token is generated and shown in the field
   beside it.
2. Copy that token (or type your own, or press **Generate** for a fresh one).
   It is saved to `hdfg.cfg` (`nextsync_http_token_enabled` /
   `nextsync_http_token`, strict `key=value`) and reloaded automatically at
   startup, so it survives restarts. **Off by default.** Changing it while the
   bridge runs restarts the server so the new token takes effect at once.

While it is on, the bridge answers a request **only** if it carries the header

```
ZXNEXTUNITE-BRIDGE-TOKEN: <your token>
```

equal to the saved value (compared in constant time). Every other request —
header missing, or the wrong token — gets **HTTP 401** and touches nothing on
the Next. The NextSync console then names the address that was refused (once
a minute for an address) and says whether it sent no token or a wrong one.
One request is the exception: `GET /asktoken`, below.

### `GET /asktoken` — a machine asks the person at this PC for the token

Since 9.7.83 a machine on the network can ask for the token instead of
having it typed in: ZX Next Remote and ZX Next Transfer 1.20.0 do it from
**Settings → Token → a**. This is the **only** route answered without the
token, and it gives the token to nobody by itself: the person at the PC
decides, on screen.

* If the protection is **off** (the box unticked, or no token yet), a first
  question offers to turn it on - generating a random token when none is
  stored. Turning it on means every client then needs the token; each can ask
  for it this same way. **No** ends there: the machine is refused.
* Then: *"Machine IP address x.y.z.w is asking for the bearer token, would
  you like to send it over the network UNENCRYPTED?"* **Yes** sends the token
  to that address, in clear text like everything else on this bridge.

Both questions are Yes / No toasts in the app's corner. A question nobody
answers within a minute is a **No**.

The request never waits for the person. The machine asks, and asks again
every couple of seconds:

| Status | Body | Meaning |
|---|---|---|
| `202` | `PENDING …` | the question is on screen: ask again |
| `200` | the token, one line | the person said Yes. Kept 30 seconds for that address, so an answer lost on the air is given again without a second question |
| `403` | `ERR refused at the PC` | No, or no answer in time. That address is then answered `403` for a minute without a new question |
| `409` | `ERR busy: …` | another address's question is on screen (one at a time) |
| `501` | `ERR this bridge has nobody to ask` | a bridge started without the app |

```
curl -i "http://localhost/asktoken"
```

An older ZX-Next-Unite has no such route: it answers `404`, or `401` with
the protection on.

Sending the header:

* **curl / a script / a browser extension** — add it directly:

  ```
  curl -H "ZXNEXTUNITE-BRIDGE-TOKEN: PASTE_YOUR_TOKEN" "http://localhost/status"
  ```

* **From a Next (`.http`)** — you need a `.http` build that can send a custom
  request header; set `ZXNEXTUNITE-BRIDGE-TOKEN` to your token (see the
  [next-http README](https://github.com/remy/next-http) for the header syntax
  your version uses). If your `.http` cannot send request headers, either leave
  token protection off for that Next or drive the bridge from a caller that can
  send the header.

> Scope: the token option is currently an **app-Settings** feature; the
> standalone `nextsync5.py` server does not expose it yet.

---

## Route reference & call samples

The `curl` lines below talk to a bridge running on the **same PC**
(`localhost`); the `.http` lines are what the **calling Next** would run,
using the bridge machine's LAN address instead — `192.168.1.10` in the
samples (`-f` saves the reply to a file, `-b`/`-l` use a memory bank — see
the next-http README).

### `GET /status` — is a Next connected, how many partitions?

```
curl "http://localhost/status"
.http -h 192.168.1.10 -u /status -f status.txt
```
```
listening: yes
connected: yes
current: C
drives: C M
partitions: 2
inflight: 0
sessions: 2
active: 1
```
`listening` = the -listen server is running; `connected` = a Next is actually
in `.sync5`; `partitions` = number of mounted drives. The trailing
`sessions:`/`active:` lines appear only on a multi-session host (the app) —
they are appended LAST so parsers of the original shape never notice them;
`current`/`drives` always describe the **active** session.

### `GET /sessions` — the seated Nexts, and driving a specific one

The app's Remote Explorer seats up to **four** `-listen` Nexts at once (its
combo box picks the one the UI drives). `/sessions` lists them:

```
curl "http://localhost/sessions"
.http -h 192.168.1.10 -u /sessions -f sessions.txt
```
```
OK active: 1 count: 2 max: 4
1	10.0.0.185 #1 - Next
2	10.0.0.42 #2 - N-Go
```
One line per seat: the **sid** (a number, never reused for the whole app
run — with the one exception *Sessions Off* makes, below), a TAB, then the exact label the app's combo shows. With `&json=1`
each entry is `{sid, addr, name, label, active}`.

**Every op route** (`/ls`, `/get`, `/put`, `/mkdir`, `/rmdir`, `/rmtree`,
`/rm`, `/ren`, `/rcpy`, `/rfsize`, `/free`, `/drives`, `/sum`) then accepts a
session selector — `&session=<sid>`, or the `ZXNEXTUNITE-BRIDGE-SESSION`
request header (the query param wins when both are present):

```
curl "http://localhost/ls?path=/games&session=2"
```

Targeted requests are delivered on that session's own queue: they **never
move the app's active selection**, so driving Next #2 over HTTP does not
yank the Remote Explorer pane away from Next #1. Without a selector the
request goes to the active session — exactly the pre-session behaviour.

A selector naming a seat that has left answers **HTTP 410** ("session N is
gone"): re-fetch `/sessions` and pick again. A stale sid can never silently
drive a different machine — sids are minted once per app run. `/forceexit`
takes no selector: it ends **every** seated session (the stop is a
broadcast). The standalone `nextsync5.py` host is single-session: its
`/sessions` reports one synthetic seat (sid 1) while a Next is connected.

**Settings → NextSync — Sessions** (9.7.20). Off turns the app's server
into a single-seat host: `max:` reads `1`, and a Next dialing in while one
is seated is taken for the **same** machine coming back over a dead link
(the rule ZX Next Remote 1.2.5's n2n *Sessions Off* row makes on the Next
side — the wire carries no machine identity, so this is the operator's
assertion that one Next targets this PC). The newcomer **takes the seat
over under the same sid** — the one exception to "never reused": that sid
still names the same seat, so a cached `&session=N` keeps driving the
machine that came back instead of answering 410. A targeted request that
was still queued on the replaced link answers 410 like any command the old
session could not finish — re-send it. On (the default) is the four-seat
table above. The standalone `nextsync5.py` host has no such setting: it is
single-session by design and serves one link at a time, so a Next that
re-dials it while its earlier link is still up waits in the backlog until
that session ends.

> Note: with token protection on, `/sessions` needs the token header too —
> the roster (LAN addresses + your machine names) is worth protecting.

### `GET /drives` — mounted drive letters

```
curl "http://localhost/drives"
.http -h 192.168.1.10 -u /drives -f drives.txt
```
```
OK
current: C
drives: C M
partitions: 2
```

### `GET /free?drive=C` — free space on a partition

```
curl "http://localhost/free?drive=m"
.http -h 192.168.1.10 -u /free?drive=m -f free.txt
```
```
OK
drive: m
free: 1048576 bytes (1.0 MB)
```
Omit `drive` for the dot's current drive. (Free space is the only storage
metric a dotN can report safely — there is no total-size call.)

### `GET /version-type` / `GET /version-number` — who answers, which build

```
curl "http://localhost/version-type"
curl "http://localhost/version-number"
```
```
OK
version-type: sync
```
```
OK
version-number: 5.8.0
```
One wire query (`Y`, dot v5.8+ / ZX Next Remote 1.0.2+) feeds both
routes; the answer is cached per seat. `version-type` names WHAT is
serving the session — `sync` (this dot), `httpbridge`, `n2n` or `zxnt`
(the three ZX Next Remote flavors, spelled like their `.nex` file names;
`zxnt` is ZX Next Transfer, from ZX Next Remote 1.6.0), or `qlnextremote`
or `qlnt` (the two Sinclair QL jobs; `qlnt` is QL Next Transfer, from
QLNextRemote 1.7.0, whose job file is `qlnexttransfer_exe` - unlike the
`.nex` names, a QL type is not its file's name) — and
`version-number` is that responder's own build. Built for update
automation: the type names the artifact to fetch, the number says
whether to. Against an older listener (which ignores the unknown opcode)
both routes answer **502** with `version not supported`.

> The update itself is **deliberately not a bridge route**. These two routes
> tell an automation *that* a new build is due; actually replacing the code
> running on the Next stays a `listen>` console / Remote Explorer affordance
> (the `update` verb — see
> [Updating and reverting over the wire](../z88dk/README.md#updating-and-reverting-over-the-wire)).
> Any LAN client of an unauthenticated bridge must not be able to swap the
> binary a Next runs; if that ever gets revisited, it will be strictly
> behind the bearer token.

### `GET /ls?path=/games` — directory listing

```
curl "http://localhost/ls?path=/games"
.http -h 192.168.1.10 -u /ls?path=/games -f list.txt
```
```
OK 2 entries
D	0	GAMES
F	1234	boot.bas
```
One entry per line: `D`irectory or `F`ile, size in bytes, name (tab-separated).

### `GET /get?path=/games/boot.bas` — download one file (raw bytes)

```
curl -o boot.bas "http://localhost/get?path=/games/boot.bas"
.http -h 192.168.1.10 -u /get?path=/games/boot.bas -f boot.bas
.http get -b 20 -h 192.168.1.10 -u /get?path=/games/scr.bin
```
The response body IS the file. Folders are refused with `400` — list them
with `/ls` and fetch file by file. Add `&b64=1` for a base64-encoded body
(7-bit safe — pair it with `.http`'s `-7` flag under CSpect's stock ESP
emulation, see the emulator note below).

### `POST /put?path=/games/new.tap` — upload (request body = the file)

```
curl --data-binary @new.tap "http://localhost/put?path=/games/new.tap"
.http post -b 22 -l 1024 -h 192.168.1.10 -u /put?path=/games/bank.bin
```
```
OK put /games/new.tap (13456 bytes)
```
A `path` ending in `/` needs `&name=<filename>` (the file's name inside that
folder). On the calling Next, the POST payload always comes from a memory
bank: **`-b 22`** names the bank — a **16K** BASIC bank number, e.g. the one
`BANK NEW b` reserved — and **`-l 1024`** says how many bytes to send from
the start of that bank (16384 at most, the bank's size). So
`post -b 22 -l 1024` means "POST the first 1024 bytes of bank 22". (The
[next-http README](https://github.com/remy/next-http)'s own example ends in
`-u /send` — that is the demo route of *its* test server; against this
bridge the route is `/put?path=…` as above.)

**Chunked upload** — add `&append=1&size=<total bytes>` and POST the file in
pieces: the bridge spools the chunks and, once exactly `size` bytes have
arrived, writes the whole file to the Next in one go. Intermediate chunks
answer `OK append <path> (<got>/<size> bytes)`, the final one
`OK put <path> (<size> bytes, <n> chunks)`. Re-declaring a different `size`
for the same path (or a plain `/put` to it) discards the half-done spool, so
a failed upload is retried simply by starting again. This exists because a
Next's `.http` can POST **at most one 16K bank per request** — see the
NextBASIC sample below.

```
curl --data-binary @part1 "http://localhost/put?path=/big.tap&append=1&size=51200"
OK append /big.tap (16384/51200 bytes)
```

### Uploading a file bigger than a bank (NextBASIC sample)

The bank limit is real: `.http post` takes its payload from **one memory
bank** (`-b`, counted in 16K blocks) with `-l` giving the byte count, and
`-f` (file) only works with `get` — next-http's rolling banks apply to
downloads, not POSTs. So a single POST can carry at most **16 KB**, and a
1 MB file must be sent as chunks. The `append=1` mode above reassembles them
bridge-side.

The ready-to-run sample lives in the repo's **`samples/`** folder:
`httpput.txt` (source), `httpput.bas` (converted with
[txt2bas](https://github.com/remy/txt2bas), autostarts on LOAD), plus two
all-ASCII test payloads with known checksums — `sample-4k.txt` (4096 bytes,
sum16 **20671**, fits one bank/one POST) and `sample-50k.txt` (50000 bytes,
sum16 **64392**, four chunks). Copy the `.bas` and a sample file to the
calling Next, edit lines 70–90 (bridge host, local file, remote path), RUN.

The program opens the file as a stream, reads its length with `DIM #`, then
loops — filling a bank with the next chunk and POSTing it with `.http`
(which substitutes single-letter string variables like `b$`/`l$`/`u$` on
its command line). It keeps a running 16-bit checksum while reading and,
after the upload, asks the bridge's `/sum` route (below) for the remote
file's checksum to verify the transfer end-to-end:

```
 10 REM upload a file to a remote Next through the ZX-Next-Unite
 20 REM HTTP bridge, in 16K bank chunks, then verify its checksum.
 60 RUN AT 3
 70 LET h$="192.168.1.10": REM PC running the bridge
 80 LET f$="sample-4k.txt": REM local file to upload
 90 LET r$="/incoming/sample-4k.txt": REM destination on the remote Next
100 BANK NEW b: LET b$=STR$ b
110 OPEN #4,f$
120 DIM #4 TO t: REM t = local file length in bytes
130 LET u$="/put?path="+r$+"&append=1&size="+STR$ t
140 LET c=0: LET o=0
150 REM ---- send loop: fill the bank, POST it, repeat ----
160 IF o=t THEN GO TO 250
170 LET l=t-o: IF l>16384 THEN LET l=16384
180 FOR i=0 TO l-1
190 LET d=CODE INKEY$#4
200 BANK b POKE i,d
210 LET c=c+d: IF c>=65536 THEN LET c=c-65536
220 NEXT i
230 LET l$=STR$ l
240 .http post -b b$ -l l$ -h h$ -u u$
245 LET o=o+l: GO TO 160
250 CLOSE #4
260 PRINT "sent ";t;" bytes, local checksum ";c
270 REM ---- fetch the remote file's checksum from the bridge ----
280 LET u$="/sum?path="+r$+"&bare=1"
290 .http -h h$ -u u$ -f sum.txt
300 LET s=0
310 OPEN #4,"sum.txt"
320 LET k$=INKEY$#4
330 IF k$>="0" AND k$<="9" THEN LET s=s*10+CODE k$-48: GO TO 320
340 CLOSE #4
350 BANK CLEAR
360 IF s=c THEN PRINT "checksum OK (";s;") - transfer verified"
370 IF s<>c THEN PRINT "checksum MISMATCH: local ";c;", remote ";s
```

Notes:

* `DIM #4 TO t` (stream length) and the byte-wise `INKEY$#4` reads come
  from the +3e/NextZXOS stream commands — see the *NextBASIC file-related
  commands* document on the Next's SD card (`docs/nextzxos`).
* The checksum is the 16-bit additive sum (all bytes mod 65536) — the same
  thing `/sum` computes, so line 360 comparing the two proves every byte
  arrived intact.
* The per-byte copy loop is the simple, portable way to fill the bank; it is
  not fast (a 1 MB file takes a few minutes even at the 28 MHz `RUN AT 3`
  sets). For fixed offsets known in advance, the NextZXOS `.extract` dot
  command (`.extract big.tap +49152 16384 -mb 40`) fills a bank much
  faster, but it does not substitute BASIC variables, so it cannot drive
  this loop.
* If the transfer dies midway, just RUN it again — the first chunk of the
  retry resets the bridge's spool for that path.
* The sample files are deliberately pure 7-bit ASCII, so the program runs
  unmodified on real hardware, CSpect and MAME+jesperl — see the emulator
  note below.

### `GET /sum?path=/games/a.tap` — verify a transfer (16-bit checksum)

```
curl "http://localhost/sum?path=/incoming/sample-4k.txt"
.http -h 192.168.1.10 -u "/sum?path=/incoming/sample-4k.txt&bare=1" -f sum.txt
```
```
OK
path: /incoming/sample-4k.txt
bytes: 4096
sum16: 20671
```
Fetches the file from the Next and answers its size plus the **16-bit
additive checksum** (sum of all bytes mod 65536) — cheap for a NextBASIC
caller to mirror while uploading. `&bare=1` answers just the checksum
digits (`20671`), trivial to parse on the Next.

### `GET /crc?path=/games/a.nex` — verify a transfer (CRC-32, computed on the Next)

```
curl "http://localhost/crc?path=/incoming/sample-4k.txt"
.http -h 192.168.1.10 -u "/crc?path=/incoming/sample-4k.txt&bare=1" -f crc.txt
```
```
OK
path: /incoming/sample-4k.txt
crc32: 1A2B3C4D
```
The Next streams the file through a small buffer - any size fits - and
answers its **CRC-32** (IEEE 802.3: the polynomial `zlib.crc32`, 7-Zip's
CRC32 column and PKZIP use) as 8 upper-case hex digits. Unlike `/sum`,
nothing is pulled back over the wire: 8 characters travel, not the file.
`&bare=1` answers just the digits (`1A2B3C4D`), trivial to parse on the
Next. To compare with the PC's copy:

```
python -c "import sys,zlib;print('%08X'%(zlib.crc32(open(sys.argv[1],'rb').read())&0xffffffff))" sample-4k.txt
```

Needs `.sync5` v5.9.2+ or ZX Next Remote 1.0.8+ on the Next.

**`501` and `502` mean different things here, and the difference matters
(9.7.17).** `501` is a property of the **peer**: its own version ident proves
its build has no `crc` op, so the route refuses up front — no `'K'` is sent
and no `rfsize` sizing is paid — and the body carries a `no-crc-op:` marker.
`502` is a property of the **file**: this one did not open, or did not
answer. A caller may therefore stop asking a `501` peer for the rest of a
session, and must **not** draw that conclusion from a `502`.
Before 9.7.17 both cases answered `502`, and a client that latched on the
first one disabled verification for every later file after a single
unreadable one. Only a *proof* refuses: an unknown flavour, an unparseable
build, or a version query that failed all stay on `502`, because "unknown"
is not "old" — claiming otherwise would switch off an integrity check
against a peer that can verify.

This is the check the `ZxNextRemote` PowerShell module's `Crc()`/`VerifyCrc()`
ride (a proven-old listener now surfaces as reason `Unsupported` rather than
`NextRefused`), the proof its `Verify()` and
`PS-Send-ToNext.ps1` try first (falling back to `/sum` on either), and the
same `'K'` op the remote self-update macro uses to prove its staged copy
before swapping it in (Unite 9.7.5 / `nextsync5.py`'s `update` verb). Both listeners
also print the digits on the Next's own screen as they answer - the dot on
its text console, ZX Next Remote on its Listener console - so a checksum
is readable at the Next itself, too. The dot computes it bit by bit (about
30 KB/s at 28 MHz - a 1 MB file in ~35 s); the ZX Next Remote listener is
table-driven and several times faster. The route sizes its wait from the
file (an `rfsize` first), so a large file does not hit the usual 270-second
limit; the PC side's own ceiling is one hour. A read that fails mid-file
answers 502, never the digest of a partial file.

### Emulator note — CSpect ESP, `-7`, MAME + jesperl

**CSpect**'s built-in ESP emulation is **7-bit**: a binary byte like `0xFF`
arrives corrupted to `0x7F`. Two escape hatches exist, and which one you
need depends on your CSpect setup — **try without `-7` first**:

* The **UART Replacement plugin** (Robin Verhagen-Guest,
  [CSpectPlugins](https://github.com/Threetwosevensixseven/CSpectPlugins/releases/latest);
  see [Remy's write-up](https://remysharp.com/2021/09/09/working-with-the-esp-in-cspect))
  replaces CSpect's ESP with 8-bit-clean comms "near identical to the
  Spectrum Next's own" — with it, no `-7` and no base64 should be needed
  at all.
* Without the plugin, next-http's **`-7`** flag makes `.http`
  **base64-decode responses** — which only helps when the server actually
  sends base64. For binary downloads through the bridge add `&b64=1` to
  `/get` (the body arrives base64-encoded, 7-bit safe) together with `-7`:
  `.http -7 -h <host> -u "/get?path=/games/scr.bin&b64=1" -f scr.bin`.

The `httpput` sample sidesteps the question entirely: its payloads and every
reply it reads are plain 7-bit ASCII, so it runs identically with or
without the plugin and never needs `-7`.

**MAME + jesperl** (the `jesperl_xtr.pl` ESP-AT-over-TCP emulator feeding
MAME's emulated UART): its data path is verified 8-bit clean in both
directions — raw bytes in, raw `+IPD` frames out — so **no `-7`** and no
base64 there either; binary transfers work as on real hardware. Details:
[next-http documentation](https://github.com/remy/next-http).

### `GET /mkdir?path=/backup` — create a directory

```
curl "http://localhost/mkdir?path=/backup"
.http -h 192.168.1.10 -u /mkdir?path=/backup -f ok.txt
```
```
OK mkdir /backup
```

### `GET /rmdir?path=/backup` — remove an EMPTY directory

```
curl "http://localhost/rmdir?path=/backup"
```
```
OK rmdir /backup
```

### `GET /rmtree?path=/backup` — remove a directory recursively

```
curl "http://localhost/rmtree?path=/backup"
```
```
OK rmtree /backup
```
Deletes the folder with everything inside it (the bridge walks the tree).
Available through the **app**'s bridge; `nextsync5.py` answers `501`.

### `GET /rm?path=/old.tap` — delete a file

```
curl "http://localhost/rm?path=/old.tap"
```
```
OK rm /old.tap
```

### `GET /ren?from=/a.tap&to=/b.tap` — rename / move

```
curl "http://localhost/ren?from=/games/a.tap&to=/games/b.tap"
.http -h 192.168.1.10 -u "/ren?from=/games/a.tap&to=/games/b.tap" -f ok.txt
```
```
OK ren /games/a.tap -> /games/b.tap
```
Same-drive moves too (`from=/x.tap&to=/backup/x.tap`).

### `GET /rcpy?src=/games&dst=m:/backup/games` — copy ON the Next

```
curl "http://localhost/rcpy?src=/games&dst=m:/backup/games"
```
```
OK rcpy /games -> m:/backup/games (42 file(s))
```
Copies a file or whole tree **entirely on the remote Next** (dot v5.2+),
across partitions too — no data crosses the network. A big tree takes a
while; the request waits for the Next to finish (up to 270 s, the
long-op timeout).
Copying a folder into itself is refused with `400`.

### `GET /rfsize?path=/games` — total size of a file / tree

```
curl "http://localhost/rfsize?path=/games"
.http -h 192.168.1.10 -u /rfsize?path=/games -f size.txt
```
```
OK
files: 42
folders: 7
bytes: 1234567 (1.2 MB)
```
The natural "will it fit" companion of `/rcpy` (check `/free` too).

### `GET /forceexit` — tell the Next to leave `-listen` and exit

```
curl "http://localhost/forceexit"
.http -h 192.168.1.10 -u /forceexit -f ok.txt
```
```
OK forceexit - the Next is disconnecting
```
The dot answers its next poll with the protocol's `Q` (quit) opcode: it
closes the connection and exits **gracefully** to BASIC (the same clean
path as `quit` in the `listen>` console or pressing BREAK on the Next —
UART speed, CPU speed and turbo/50-60 settings are all restored). The
`-listen` server keeps running, so a fresh `.sync5` reconnects at
any time. With no Next connected the route answers `503`.

Also callable straight from the command line, without writing a curl line —
`nextsync5.py -forceexit` calls the route on `127.0.0.1:80` (stdlib only, no
Flask needed on the calling side), `-forceexit=host[:port]` on any other
running bridge:

```
python nextsync5.py -forceexit=192.168.1.10
```

(The port defaults to **80**, like everything else here; append `:port` only
for a bridge started on a custom port. In PowerShell, quote the dotted form —
`"-forceexit=192.168.1.10"` — or PowerShell itself splits the argument at
the dots.)

### `GET /` or `GET /help` — the route list

```
curl "http://localhost/"
```
Prints the reference above in one screen — handy straight on a Next:
`.http -h 192.168.1.10 -u /help -f help.txt`

---

## The catalogue routes (`/u/...`)

These routes are for **ZX Next Remote's Unite! browser**: a Next asks this PC
what the app's Unite! tab lists (GetIt, ZXDB and zxArt, and for a search
your own itch.io library too, while the app is connected to itch.io) and
shows it on its own screen. They are of another kind than every route above:

* they act on **the PC's catalogues**, never on a Next's card, and they
  **need no Next connected** (a session selector's value is not looked at).
  They change nothing, with one exception: `/u/files` makes this PC
  download an entry into the app's own downloads folder, as the app's own
  download does;
* they are all `GET`, and the bearer token applies to them as to any route;
* they **do not queue behind the connection limit**: a search can hold its
  answer for seconds, and must not stall a `.http` user of the same bridge;
* they exist only inside ZX-Next-Unite. A bridge started without the
  catalogue service (`nextsync5.py -http`) answers each of them
  `501 ERR this bridge has no catalogue service`.

`/u/hello`, `/u/list`, `/u/sheet`, `/u/item`, `/u/pic`, `/u/files` and
`/u/file` are here since 9.7.81; `/u/item`'s `p=1` (an entry's property
lines), `/u/update` (a newer build of the ZX Next Remote that asks) and
`/u/list`'s `k` (zxArt's By letter and Pictures lists) since 9.7.85;
`/u/feedback` (an entry's reviews or comments) and the flag of `/u/item`'s
`p=1` that says an entry has some since 9.7.86. itch.io is among the sources **for a
search only**, as in the Unite! tab, and it is **your own library** (what
your account made, bought or put in a collection), never the whole of
itch.io: see **itch.io** under `/u/list`.

### `GET /u/hello` — is the catalogue service there?

```
curl "http://localhost/u/hello"
OK unite-browser 1 9.7.81
```
`unite-browser`, the protocol number (1), the app's version. With `&json=1`:
`{"ok": true, "service": "unite-browser", "protocol": 1, "version": "9.7.81"}`.
A `404` means a ZX-Next-Unite older than these routes; a `501`, a bridge with
no catalogue service.

### `GET /u/list?mode=latest` — a page of Latest, Random or Search

```
curl "http://localhost/u/list?mode=latest&json=1"
curl "http://localhost/u/list?mode=search&q=santa&page=2" --output page2.bin
```

| Parameter | Meaning |
|---|---|
| `mode` | `latest`, `random` or `search`. May be left out when `t` is given |
| `q` | the search text: 3 characters at least, 64 at most (`search` only) |
| `page` | from 1 (the default). A page past the end is not an error: it answers the header with a count of 0 |
| `n` | entries a page, 1 to 12 (the default) |
| `t` | a result token from an earlier answer: read THAT result again |
| `w` | the longest the request may wait for the sources, 0 to 6 seconds; left out, the limits under **Pending** |
| `src` | since 9.7.82: ONE source alone for a new question, `getit`, `zxdb`, `zxart` or `itchio`. Left out (or `all`, `unite`): every source, as before. Ignored when `t` is given: a result keeps the sources it was started with |
| `k` | since 9.7.85, with `src=zxart`: which of zxArt's three lists, `0` (or left out) its productions, `1` By letter, `2` Pictures. Since 9.7.94 with `src=itchio` too: `0` the purchases, `1` the collections, `2` the projects, and since 9.8.0 `3` to `6`, its public lists. Ignored with any other source. See **itch.io's three lists** and **zxArt's three lists** below |

**One source alone (`src`, 9.7.82).** The Next's browser walks the sources
with its **U** key: Unite! (every source), GetIt, ZXDB, zxArt, itch.io.

```
curl "http://localhost/u/list?mode=latest&src=getit&json=1"
curl "http://localhost/u/list?mode=latest&src=itchio&json=1"
```
* `getit`, `zxdb`, `zxart`: that catalogue's Latest, Random or Search, as
  its own tab shows them.
* `itchio`: your own library, and alone it answers Latest and Random too.
  **Latest is the whole library**, the games your account owns or made
  first (those whose download is offered), then the ones that are only in a
  collection; Random is the library shuffled; Search is its matches. While
  the app is not connected to itch.io the answer is
  `502 ERR itch.io: not connected in ZX-Next-Unite`.
* `src=fav` (9.7.96) is **the user's favourites**, the hearts of the app's
  own tabs: Latest is every one, the newest heart first; Random the same
  ones shuffled; Search those whose title or author holds the text. Not a
  catalogue: nothing is fetched to list them, and each entry is an entry of
  the source it was found in - its record says that source, and its
  `/u/item`, its pictures and its download are that source's. Byte 14 of
  the header is 5. See `/u/fav` below.
* An unknown name is a `400` (`bad src`) - which is also what a bridge older
  than 9.7.96 answers to `src=fav`.
* Byte 14 of the compact header says which source the result was asked of
  (below), and the JSON form has `"src"`. A bridge older than 9.7.82
  ignores the parameter, answers with every source and leaves that byte 0:
  that is how a Next tells.

**itch.io's three lists (`k`, 9.7.94).** The itch.io tab's Collection box
has what the account bought, its collections and what it made. Julien: "when
the user is on the itch.io tab I'd like that we can toggle between the
purchases (by default), the collections and the projects like in the ZX Next
Unite tab." ZX Next Remote 1.26.4 has zxArt's key for it, **T**, while
itch.io is its one source, and sends the same parameter with `src=itchio`:

| `k` | The list is |
|---|---|
| `0`, or left out | **the purchases**: the games the account holds a download key for. Until 9.7.94 `src=itchio` listed the whole library here - bought, made and collected together |
| `1` | **the collections**: the games of every collection of the account, a game in two of them once. Asked of itch.io at each new question, one request a collection |
| `2` | **the projects**: the games the account made, drafts included (their title ends with `[draft]`) |

`mode=latest` is the list, the games whose download is offered first;
`mode=random` the list shuffled; `mode=search&q=` the games of the list whose
title or author holds the text. Byte 15 of the compact header says the kind
back as it does for zxArt, and the JSON form says `"kind": "purchases"`,
`"collections"` or `"projects"`. A Search of every source (no `src`) still
looks in the whole library.

**itch.io's public lists (`k` = 3 to 6, 9.8.0).** What anybody sees of
itch.io, with no account and no API key. ZX Next Remote 1.30.4's **T** goes
on to them after the projects:

| `k` | JSON `kind` | The list is | Read from |
|---|---|---|---|
| `3` | `newest` | the free games tagged zx-spectrum-next, the newest first | `itch.io/games/newest/free/tag-zx-spectrum-next.xml` |
| `4` | `free` | the same games in itch.io's own order | `itch.io/games/free/tag-zx-spectrum-next.xml` |
| `5` | `next` | every game with that tag, the sold ones too | `itch.io/games/tag-zx-spectrum-next.xml` |
| `6` | `itchfree` | the free games of the whole of itch.io, for any machine: the first 144 | `itch.io/games/free.xml` (where `price-free.xml` is sent) |

* The feeds are read a page at a time, 36 games each, up to 12 pages (4 for
  the last), and kept ten minutes. No key is sent, whether or not there is
  one. `random` shuffles the list and `search` looks in its titles and
  authors: neither asks itch.io anything more.
* An entry's category is its price (`Free`, `$4.99`, `8.95 GBP`), its
  property line `Price`. Its `/u/item` has the page's author, tags and
  screenshots.
* **The download** is offered when the game is free, to anybody; and when
  it is sold, to the account that bought it. A free game is fetched through
  the API when the app has a key, else as a visitor of its page gets it. Of
  its files, those a Next can use come: a Spectrum's kinds (`.nex`, `.tap`,
  `.sna`...) and the archives nobody marked for Windows, macOS, Linux or
  Android; never an installer, a file over 64 MB, more than 256 MB in all, nor a
  file kept on another site. They land in
  `downloads/<title> (itch.io <author> <game>)`, emptied first.
* **With no account connected** `k=1` and `k=2` are the `502` as before,
  and `k=0` **given** is answered with list 3, whose number byte 15 says. A
  Next before 1.30.4 sends no `k` for the first list: it has the `502` it
  knows. A bridge before 9.8.0 answers `3` to `6` with a `400`.

**zxArt's three lists (`k`, 9.7.85).** The ZXArt.ee tab has three views of
zxArt: Productions, By letter and Pictures. Julien: "add support for being
able to switch between 'production, By letter, Pictures' in the light
Browser." ZX Next Remote 1.21.0 has a key for it, **T**, while zxArt is its
one source, and sends one more parameter with `src=zxart`:

```
curl "http://localhost/u/list?mode=search&q=b&src=zxart&k=1&json=1"
curl "http://localhost/u/list?mode=latest&src=zxart&k=2&json=1"
```

| `k` | The list is |
|---|---|
| `0`, or left out | zxArt's productions, exactly as before |
| `1` | **By letter**: the productions whose title starts with the search text, in the order of their titles. `mode=search&q=` takes ONE character or more here (the three-character minimum is the other searches'); `mode=latest` (no text yet) is the letter `a`; `mode=random` a letter drawn at random |
| `2` | **Pictures**: zxArt's pictures (its graphics). `mode=latest` the newest, `mode=random` a page drawn at random, `mode=search&q=` the pictures whose title starts with the text (three characters at least) |

* **Byte 15 of the compact header says the kind back** (0, 1 or 2) on every
  page of the result, including the pages asked again by their token `t`,
  whatever `k` those requests carry. A Next refuses a list whose byte 15 is
  not the kind it asked: that is how it tells a bridge older than 9.7.85,
  which ignores `k` and leaves the byte 0. The JSON form of a list asked of
  zxArt alone says it as a word, `"kind": "productions"`, `"letter"` or
  `"pictures"`.
* `k` with any other `src`, or with none, is ignored: the usual list, byte
  15 zero, no `kind` in the JSON. A `k` that is not 0, 1 or 2 is a `400`
  (`bad k`), whatever the source.
* **By letter is the tab's own list, and not by zxArt's title filter.**
  zxArt ignores `filter:title~<letter>` today (2026-12: every letter
  answers the whole catalogue, from `!` on), which is what the tab's By
  letter view and its picture search asked until 9.7.85: every letter
  listed the same productions. Both, in the tab and here, now find the
  first title that starts with the text by walking zxArt's title order, as
  the tab's SEARCH always has, and list the run of titles that follow: 200
  at the most. `#` is the titles that start with a digit. It takes some
  seventeen small requests, about ten seconds: the list is pending
  meanwhile, like any list (and the tab shows its busy state). The picture
  search walks the pictures' title order the same way.
* **A picture is an entry like any other**: zxArt's source byte, its
  thumbnail in `/u/sheet`, and in `/u/item` its own record (the names of
  its authors, its text) with the picture itself as its one picture for
  `/u/pic`. Its property lines (`p=1`) are `Author`, `Type` (its format:
  `standard`...), `Year`, `Views`, `Tags` and `Rating`; `Place` when it
  was placed at a party (zxArt writes `0` for a picture that was not: no
  line), and `Party` only when its record NAMES one - zxArt's records carry
  the party's number, which is never shown. zxArt counts no votes for a
  picture, so its rating has none. Its download follows the app's rule for
  zxArt, as a production's does: where the tab offers one, the manifest is
  ONE file, the original as its author made it (`.scr` and the like);
  otherwise `/u/files` is a `403` and the picture is to look at. **A
  picture with no original file is always to look at**: it never carries
  the download flag, in `/u/list` or in `/u/item`, and its `/u/files` is a
  `403` - with the flag up a Next would offer D and then be told there is
  nothing to download.

**Results and tokens.** The first request (no `t`) asks the catalogues and
makes a *result*; every answer carries its token `t`, a number from 1 to
65535. Ask for the other pages, or ask again while the result is pending,
with that `t`: the catalogues are not asked twice and the entries keep their
numbers. The bridge holds the 8 most recently used results and forgets one
600 seconds after its last use - and a result is in use for as long as a
file of it is being sent (`/u/file`, 9.7.92: until then it was marked
only when a request began, so a file that took the Next more than ten
minutes, 5.4 MB at its 9 KB a second, ended the download at the next
file). A result one of whose entries has its files ready (`/u/files`) is
kept longer (9.7.93): three times what all those files take at 9 KB a
second, when that is more than the 600 seconds - two and a half hours for
27.5 MB - counted, as ever, from its last use, so that a Next busy checking
a large file, or waiting before a retry, still finds it. A `t` the bridge
no longer knows answers
`410 ERR result expired`, and the caller starts again without `t`. Without
`t`, a `latest` or a `search` for the same words (whatever their case) made
less than 60 seconds ago is joined rather than asked again, unless one of
its sources had failed; a `random` is always new.

**Pending.** The sources are asked at the same time and do not answer at the
same speed (a zxArt search takes about ten seconds, the others well under
one). A request waits at most 6 seconds for a first source and at most 2
seconds once one has answered, then answers what it has with the state
*pending*; the sources go on, and the next request with the same `t` gets
more. A result is *complete* when every source has answered or failed. A
source that fails, or has not answered after 30 seconds, is **flagged as
failed, never shown as an empty answer**: the others are listed. `w` lowers
both waits, and `w=0` answers at once with what there is: the Next's browser
reads a pending result again that way, a second after the last answer,
because it hears no key while a request is on its way.

**Order.** GetIt first, then the account's own itch.io library (a Search
only), then ZXDB, then zxArt, and the entries known to have no picture last.
The library comes before the two archives because a Next shows twelve
entries a page and the library's matches are the few the user owns: behind
twenty of ZXDB's and twenty of zxArt's they were on the last page. An entry keeps the
number it was first given, so what arrives after an answer was given out is
listed after everything in that answer: a pending search can end with a late
source's entries behind those of a source that normally follows it, and that
late source's entries without a picture are the last of its own batch, not
of the whole list.

**itch.io.** A `search` also lists the games of your itch.io library whose
title or author's name holds the search text, whatever the case: the rule
of the app's itch.io tab, over the library that tab holds once it is
connected (Connect in the itch.io tab, with your API key). `latest` and
`random` never list itch.io, as in the Unite! tab. While the app is **not
connected** to itch.io (or has no itch.io tab) a search has **no itch.io at
all**: no entry, no failed bit, no pending bit, and no `itchio` among the
JSON form's `sources`; it is not an error. Connected, itch.io is a source
like the others: if the app has not loaded the library yet (it does so in
the background right after it connects) the bridge asks itch.io for it, and
if that fails itch.io is flagged as failed, never shown as an empty library.
A search made while the app was not connected is not joined by one made once
it is.

**Statuses.** `200`; `400` a bad `mode`, a search too short or too long, a
bad `n`, `page` or `t` (`ERR ...`, or the JSON error shape with `&json=1`);
`401` the bearer token; `410` the result is gone; `501` no catalogue
service; `502` the service itself failed.

**The compact form** is the default: `application/octet-stream`, always with
a `Content-Length`, a 16-byte header then one 96-byte record per entry (a
full page of 12 is 1168 bytes). Numbers of two bytes have the low byte first.

Header:

| Bytes | Content |
|---|---|
| 0..1 | `0x55 0x4C` ("UL") |
| 2 | format version: 1 |
| 3 | state: 0 complete, 1 pending |
| 4 | count: the records in this body |
| 5 | page (from 1, capped at 255) |
| 6 | pages (capped at 255; 1 for an empty result) |
| 7 | the sources that FAILED, a bit each: bit 0 GetIt, bit 1 ZXDB, bit 2 zxArt, bit 3 itch.io |
| 8..9 | the entries in the result so far |
| 10..11 | `t` |
| 12 | the sources still PENDING, the same bits |
| 13 | the length of a record: 96 |
| 14 | since 9.7.82: the one source the result was asked of (`src`), 1 GetIt, 2 ZXDB, 3 zxArt, 4 itch.io; 0 for every source (and always 0 before 9.7.82) |
| 15 | since 9.7.85: which of zxArt's lists the result is (`k`), 0 its productions, 1 By letter, 2 Pictures; 0 for any result not asked of zxArt alone (and always 0 before 9.7.85) |

Record:

| Bytes | Content |
|---|---|
| 0 | flags: bit 0 the entry has a picture; bit 1 a download is offered; bit 2 the entry is one of the user's favourites (9.7.96; always 0 before); bit 3 not known yet whether it has a picture (one more request tells) |
| 1 | source: 0 GetIt, 1 ZXDB, 2 zxArt, 3 itch.io |
| 2 | rating in tenths of a star, 0 to 50 (zxArt's votes); 255 = none |
| 3 | zero |
| 4..51 | title, 48 bytes |
| 52..75 | author, 24 bytes |
| 76..85 | category, 10 bytes (GetIt's category, ZXDB's and zxArt's genre, itch.io's kind: `game`, `tool`...) |
| 86..93 | size, 8 bytes, as the source writes it (`364KB`), else empty |
| 94..95 | year, 0 = none |

Each text field is cut to its length less one and filled with NUL bytes, so
it always ends with a NUL. The text is folded to what the Next's ROM font
draws: accents are dropped (`é` becomes `e`), typographic quotes and dashes
become `'`, `"` and `-`, the copyright sign becomes character 127 (where that
font has it), any other character outside 32..126 becomes `?`, and runs of
white space become one space. **Cyrillic is written in Latin letters**
(9.7.88; it was question marks, and much of zxArt's catalogue is Russian):
`Экстренная посадка` becomes `Ekstrennaya posadka`, a word in capitals stays
in capitals (`НАЖМИ` becomes `NAZHMI`), the hard and soft signs are dropped,
and the letters Ukrainian, Belarusian, Serbian and Macedonian add are
written too. So are the Latin letters that have no accent to drop: `ß` is
`ss`, `æ` `ae`, `œ` `oe`, `ø` `o`, `ł` `l`, `đ` `d`, `þ` `th`, `ð` `d`. A
field's length counts the letters written, so a Cyrillic title is cut
sooner than it used to be. The download flag follows what the app's own
tabs offer; for an itch.io entry, see `/u/files`. An itch.io entry's
picture is its cover. zxArt's list carries no author name, so that field is
empty for zxArt entries for now.

**The JSON form** (`&json=1`) says the same, with the sources' own text
(not folded, not cut):

```
{"ok": true, "state": "complete", "t": 4660, "page": 1, "pages": 5, "total": 58,
 "sources": {"getit": "ok", "zxdb": "ok", "zxart": "ok"},
 "entries": [
  {"i": 0, "source": "getit", "id": "022dd3", "title": "Santa & The Magic Wagon",
   "author": "Hi8Bytes - Julien Clauzel", "category": "Game", "size": "364KB",
   "year": 0, "rating": null, "picture": true, "download": true},
  ...]}
```
`i` is the entry's number in the result, from 0. `state` is `complete` or
`pending`; a source is `ok`, `failed` or `pending`; `picture` is `true`,
`false`, or `null` when one more request is needed to know. `sources` names
the sources this result was put to: `"itchio"` is among them, and `source`
is `"itchio"` for its entries, only for a search made while the app was
connected to itch.io.

### `GET /u/sheet?t=4660` — the pictures of a page, ready for the Next's screen

```
curl "http://localhost/u/sheet?t=4660&json=1"
curl "http://localhost/u/sheet?t=4660&page=2&w=0" --output sheet2.bin
```

The pictures of one page of a result, ready to store in the Next's
256-colour Layer 2 screen: **one palette for the whole page**, then a
thumbnail for each entry.

| Parameter | Meaning |
|---|---|
| `t` | the result token of `/u/list`. Required |
| `page`, `n` | the page, as `/u/list` numbers it: from 1 (the default), 1 to 12 entries a page (12 the default) |
| `pw`, `ph` | the size of a thumbnail in pixels: 16 to 96 by 16 to 72 (64 by 48 the default, what the Next's browser asks) |
| `from` | the first cell wanted, 0 to 11 (0 the default): a sheet cut short on its way is asked again from the first picture that did not arrive |
| `w` | the longest the request may wait for the sheet, 0 to 6 seconds; left out, 6. The Next's browser always sends `w=0` |

**The work is done in the background.** The bridge starts fetching and
converting a page's pictures when it serves that page of the list in its
compact form, so the sheet is usually ready when it is asked for, a moment
later; a sheet nobody started is started by its first request. Until it is
ready the answer is *pending*: a header alone, ask again. The pictures of a
page are fetched four at a time. A ZXDB entry costs one request more, which
tells where its picture is and whether it has one. A picture that the
source does not list, that could not be fetched, that is not a picture, or
that has not come after 10 seconds is **flagged in its record and holds up
no other**. The pictures that should have come and did not are named in one
line of the app's console the first time the sheet is handed out
(`/u/sheet: t=4660 page 1: no picture for cell 5 (getit 0a1b2c: ...)`); one
its source does not list is no failure and is not named.

**A finished sheet is kept for as long as its result lives**, so the
palette of a page does not change while its `t` lives, and the cells a Next
has already drawn stay right when it asks again with `from`. One case makes
a new sheet, with a palette of its own: a page of a *pending* result that
has more entries now than when its sheet was made (the pictures it already
had are not fetched again). The sheet is of the page as the lists handed
out so far show it, so its header's count of entries says which one it is.
(The bridge holds twelve sheets a result, far more than a Next asks for:
past that the least recently used is dropped, and made again if asked.)

**Statuses.** As `/u/list`: `200`; `400` a missing or bad `t`, a bad
`page`, `n`, `pw`, `ph`, `from` or `w`; `401` the bearer token; `410` the
result is gone; `501` no catalogue service; `502` the service itself
failed. A page past the end is not an error: it answers a header, a palette
and no record.

**The body** is `application/octet-stream`, always with a `Content-Length`.
Numbers of two bytes have the low byte first.

Header, 16 bytes:

| Bytes | Content |
|---|---|
| 0..1 | `0x55 0x53` ("US") |
| 2 | format version: 1 |
| 3 | state: 0 the sheet follows, 1 pending (the pictures are still being fetched: nothing follows, ask again) |
| 4 | the picture records that follow |
| 5 | page (capped at 255) |
| 6 | `pw` |
| 7 | `ph` |
| 8 | `from`: the cell of the first record |
| 9 | the entries on the page (the cells run from 0 to this, less one) |
| 10..11 | `t` |
| 12..13 | the bytes of palette that follow: 512, or 0 when pending |
| 14..15 | zero |

**The palette, 512 bytes:** the 256 entries of Layer 2's first palette in
order, two bytes each, exactly what the Next's register `0x44` takes:
`RRRGGGBB`, then the ninth bit (blue's lowest) in bit 0, the other seven
bits zero.

* Nineteen entries are the Next program's own and keep the value a power-on
  palette gives them, so its text and frames do not change colour when a
  palette loads: `0x00`, `0x01`, `0x02`, `0x03`, `0x0C`, `0x1C`, `0x1F`,
  `0x24`, `0x49`, `0x60`, `0x6C`, `0x6D`, `0x92`, `0xB6`, `0xC0`, `0xE0`,
  `0xF0`, `0xFC`, `0xFF` (entry `i` is `RRRGGGBB` = `i`, ninth bit = the OR
  of its two blue bits). A picture may use them as the colours they are.
  Sixteen until 9.7.82: `0x0C`, `0x60` and `0x6C`, a dark green, a dark red
  and a dark amber, are what ZX Next Remote 1.19.1 paints behind the titles
  of its grid. A sheet carries all 256 entries, so a Next of any version
  loads what it is given.
* The 237 others (240 until 9.7.82) hold the colours the page's pictures
  use most, among the Next's 512 (each pixel counted as its nearest one); a
  colour one of the nineteen already shows takes none of them, and entries
  left over are black.
* No entry's first byte is `0xE3`: that value is the screen's transparency
  key, and a pixel of it would show what is behind Layer 2. The pixels of
  the two colours it stands for count for their nearest neighbour instead
  (the Spectrum's BRIGHT magenta is shown as 219, 0, 255).

Then one record for each cell from `from` on, in order:

| Bytes | Content |
|---|---|
| 0 | the cell, 0 to 11 |
| 1 | flags: bit 0 the pixels are run-length coded (else raw); bit 7 no picture (the length is 0: the entry has none, or it could not be fetched) |
| 2..3 | the length of what follows |
| 4.. | the pixels |

The pixels are palette indices, **column by column from the left, each
column from its top**: `pw` x `ph` of them, the order the Next's 320x256
screen stores them in. Each is the index of the nearest palette entry;
nothing is dithered. Raw, that is `pw` x `ph` bytes. Coded, it is a string
of runs: a control byte `c`, then for `c` under 128, `c` + 1 pixels as they
are; for `c` of 128 or more, one byte to repeat `c` - 126 times (2 to 129).
A run may go on from the foot of a column into the top of the next. A
picture is sent raw when coding it would make it longer. A picture is
always the whole `pw` x `ph`: one of another shape is scaled to fit, its
shape kept, and centred on black (entry `0x00`). PNG, JPEG, GIF (its first
frame), WebP and BMP files are read, and the 6912 bytes of a ZX Spectrum
screen.

A full sheet of twelve at 64 by 48 is 20 to 30 KB for real pages
(16 + 512 + 12 x 4 bytes, and 36,864 of pixels before coding).

**The JSON form** (`&json=1`) says the same without the palette and the
pixels, for people and scripts:

```
{"ok": true, "state": "complete", "t": 4660, "page": 1, "pw": 64, "ph": 48,
 "from": 0, "cells": 12, "fetched": 12, "bytes": 24891,
 "records": [
  {"cell": 0, "flags": 1, "length": 2210, "picture": true, "coded": true, "why": ""},
  {"cell": 1, "flags": 128, "length": 0, "picture": false, "coded": false,
   "why": "the source lists no picture"},
  ...]}
```
`cells` is the entries on the page, `fetched` the pictures settled so far,
`bytes` the length of the compact body; `why` says why a cell has no
picture. Pending, `records` is empty. The list asked with `&json=1` starts
no picture: only its compact form does.

### `GET /u/item?t=4660&i=0` — one entry, as a detail view shows it

```
curl "http://localhost/u/item?t=4660&i=0&json=1"
curl "http://localhost/u/item?t=4660&i=13&w=0" --output item13.bin
```

What a detail view shows of one entry: its fields, how many pictures it
has, and its description as lines ready to print on the Next.

| Parameter | Meaning |
|---|---|
| `t` | the result token of `/u/list`. Required |
| `i` | the entry's number in the result, from 0 (record `k` of page `p` of 12 is entry `(p - 1) * 12 + k`; the JSON list gives it as `i`). Required |
| `w` | the longest the request may wait, 0 to 6 seconds; left out, 6. The Next's browser sends `w=0` |
| `p` | `1` (9.7.85): with the entry's **property lines** after its description, and since 9.7.86 the flag that says it has **feedback**, see below. Anything else, or left out: the answer described here, unchanged to the byte |

**Each source is asked for the entry alone**, the way the app's own tabs
ask when an entry is opened, and that takes a request or more, so the
answer can be *pending* like a sheet's: a header alone, ask again. The
bridge starts on it when the entry is first asked for and keeps the answer
for as long as the result lives.

| Source | Asked | Gives |
|---|---|---|
| GetIt | the entry's own record (`/nx/<id>/f/`), ONE request; with `p=1` one more, its details page, for its rating and its reviews: see **GetIt's rating and reviews** below | its description, version and date; one picture; for the property lines its file's name (the base name of its link) and its downloads |
| ZXDB | the entry (`/entries/<id>`; the request a sheet's thumbnail makes, made once for both) | its description or, without one, its remarks; the whole genre; every screen and inlay; for the property lines its publisher, machine and language |
| zxArt | the production, its releases, its authors; with `p=1` one more request, for its comments: see `/u/feedback` | its description; the names of its groups and authors, which the list has as numbers; its pictures and those its releases add; for the property lines the number of votes its rating is made of |
| itch.io | nothing: the library's record came whole with the list, so this is never pending for long and cannot fail | its short text as the description; one picture, its cover |

What a source says nothing about stays as the list has it. A source that
fails for the entry, or has not answered after 20 seconds, is a
`502 ERR ZXDB did not answer for this entry (...)`, **never an entry with
an empty description**; it is named once in the app's console, and asked
again by a request made 5 seconds later or more.

**Statuses.** As `/u/list`: `200`; `400` a missing or bad `t`, `i` or `w`,
and an `i` past the result's last entry; `401` the bearer token; `410` the
result is gone; `501` no catalogue service; `502` the source did not
answer for this entry, or the service itself failed.

**The body** is `application/octet-stream` with a `Content-Length`, 594
bytes at most. Numbers of two bytes have the low byte first.

Header, 16 bytes:

| Bytes | Content |
|---|---|
| 0..1 | `0x55 0x49` ("UI") |
| 2 | format version: 1 |
| 3 | state: 0 the entry follows, 1 pending (nothing follows, ask again) |
| 4 | flags: bit 0 it has a picture; bit 1 a download is offered (the list's rule); bit 2 it is one of the user's favourites (9.7.96; always 0 before); bit 3 the description was cut to fit; bit 4 (`0x10`, 9.7.86) it has feedback, at least one review or comment: with `p=1` only, see `/u/feedback`. Without `p=1` the bit is always 0, as before 9.7.86 |
| 5 | source: 0 GetIt, 1 ZXDB, 2 zxArt, 3 itch.io |
| 6 | rating, 0 to 50; 255 = none |
| 7 | the pictures the entry has, for `/u/pic`'s `k` (0 to 255) |
| 8 | the description lines that follow, 0 to 10 |
| 9 | the length of a description line's record: 45 |
| 10..11 | `t` |
| 12..13 | `i` |
| 14 | the property lines that follow the description, 0 to 8. Zero unless `p=1` was asked (it always was zero before 9.7.85) |
| 15 | the length of a property line's record: 23. Zero when byte 14 is zero |

Then 128 bytes of text fields, each folded to the ROM font, cut to its
length less one and NUL-filled like a list record's:

| Bytes | Content |
|---|---|
| 16..63 | title, 48 bytes |
| 64..87 | author, 24 bytes |
| 88..111 | category, 24 bytes: whole here (`Arcade Game: Maze`) |
| 112..119 | size, 8 bytes |
| 120..131 | date, 12 bytes: a year, or a date as the source writes it |
| 132..143 | version, 12 bytes |

Then the description, **as lines ready to print**: each a record of 45
bytes, 44 characters at most and NULs. The tags a source puts in its text
are dropped, the text is folded like every field and wrapped at a space (a
word longer than a line starts one and goes on across the next); ten lines
at most, and bit 3 of the flags says there was more. An entry with no
description has no line: 144 bytes.

**The JSON form** (`&json=1`) says the same, with the sources' own text:

```
{"ok": true, "t": 4660, "i": 0, "state": "complete", "source": "getit",
 "id": "022dd3", "title": "Santa & The Magic Wagon",
 "author": "Hi8Bytes - Julien Clauzel", "category": "Game", "size": "364KB",
 "date": "2026-11-30", "version": "1.2.0", "rating": null, "picture": true,
 "pictures": 1, "download": true, "description": "Help Santa ...",
 "lines": ["Help Santa deliver every present before the", "..."],
 "cut": false, "bytes": 279}
```
`description` is the whole text with its tags dropped; `lines` is what the
compact form carries. Pending, the fields are the list's own and `lines`
is empty.

#### `&p=1` — the property lines (9.7.85)

```
curl "http://localhost/u/item?t=4660&i=0&p=1&json=1"
curl "http://localhost/u/item?t=4660&i=0&p=1&w=0" --output item0.bin
```

Julien, with a picture of the GetIt-II client's detail screen (Author
em00k / File GetIt-II.zip / Size 37KB / Downloads 595 / GetIt id e1a936 /
Date 05-11-26 / Rating, five stars, 9.9 (10)): "On the GetIt-II app Getit
shows the right meta information including rating can you please add the
same?"

With `p=1` the answer is **the same record, then up to eight ready-made
lines** the Next prints as they come, one a row, right of the picture:
which facts an entry shows, in which order and under which words is this
PC's to decide, source by source, and a new fact costs the Next nothing.
ZX Next Remote 1.21.0 asks for them and prints them in place of the five
fixed fields; a build before it never sends `p` and is answered exactly as
before.

The body is then `144 + 45 x lines + 23 x props` bytes, 778 at most, with
the count in header byte 14 and the record length, 23, in byte 15. Pending,
it is the header alone, as without `p`. One property line, 23 bytes:

| Bytes | Content |
|---|---|
| 0 | the ink of the line, an RRRGGGBB colour: `0xFF` white for a fact, `0xFC` yellow for a rating |
| 1 | the length of the LABEL that starts the text, 0 to 20: the Next paints that many leading characters again in its label colour. It counts the label and the spaces after it; 0 is a line with no label (a value's second line) |
| 2..21 | the text: 20 bytes, characters 32 to 126 only, NUL-filled |
| 22 | zero |

**How a line is written.** The label is padded with spaces to ten
characters, so the values stand in a column (`Author    em00k`). A value
too long for that is pulled left to one space after its label
(`File GetIt-II.zip`); one too long even so goes on over a second line of
its own, indented two spaces and with no label, while the eight rows have
one to spare, and is otherwise cut by this PC and ends with `..`. A text
that is not ASCII is transliterated like every field (`José` is `Jose`),
and the copyright sign is spelled `(c)`.

**A fact the source does not give is a line left out, never a made-up
value.** What each source sends, the most useful first:

| Source | Lines |
|---|---|
| GetIt | `Author`, `File` (the download's file name alone, without the folders of its link), `Size`, `Downloads`, `GetIt id`, `Date`, as GetIt-II shows them; then `Category`, `Version`, and last `Rating` (one more request, with a switch: see **GetIt's rating and reviews** below). When all nine are known the version shares the size's line (`Size      37KB v1.2`), so none is dropped |
| ZXDB | `Author`, `Publisher` (when it is not the author), `Genre`, `Year`, `Machine`, `Language` |
| zxArt | `Author`, `Genre`, `Year`, `Rating`; a picture: `Author`, `Type`, `Year`, `Party` (by name only), `Place` (when it is one), `Views`, `Tags`, `Rating` |
| itch.io | `Author`, `Type` (the library's record gives no more) |
| the program's own update (`/u/update`) | `Version`, `For` (ZX Next Remote or ZX Next Transfer), `Size` once the file is on this PC |

Nothing the fixed fields show is lost: author, category, size, date,
version and rating each have their line when they are known.

**The rating line** is yellow: as many `*` as stars out of five (rounded
to the nearest: 9.9 out of 10 is five), then the score and, in brackets,
the number of votes. GetIt's is its own score out of ten with its votes,
`Rating ***** 9.9(10)`; zxArt's is the rating the list carries, out of
five, with the votes when zxArt gives them, `Rating **** 3.9/5(7)`. It is
written whole whenever twenty columns allow: it gives up the column of
values first, then the space after its stars, and its votes last. An entry
nobody rated has no rating line. The header's own rating byte (6) is what
it always was.

**GetIt's rating and reviews are one more request, and one switch.**
GetIt's list and its record of an entry carry no rating and no review.
Since 9.7.86 both come from the site's own public details view of the
entry, `GET https://zxnext.uk/details?item=<id>&modal=1` (what the page
`zxnext.uk/p` opens an entry with): the rating as `9.9/10 (10 votes)`,
then the reviews, the newest first. That ONE request replaces 9.7.85's
`GET /nx/<id>/r/`, which gave the rating alone and is no longer asked;
no other address of GetIt's is asked for the rating or the reviews, and
none under `/nx/<id>/`. The request is made
(`zxnu_browse.GETIT_DETAILS_REQUEST`, `True`); set it `False` and no such
request leaves the PC, a GetIt entry then having **no `Rating` line and
no feedback** (zxArt's rating is unchanged either way). The request is
held to this: **one attempt** (no retry), a 4-second wait, made by itself
at the same time as the entry's own record is asked (9.7.85 made its
rating request once the record had come, so the two waits added up), only
when the property lines (`p=1`) or the feedback (`/u/feedback`) are asked
for, **once per entry of a result**
whatever is asked afterwards - and a page that does not come, or cannot
be read (it is HTML written for people), is a line left out and no
feedback, never a failure and never a wait of more than six seconds.

**The flag that says an entry has feedback (9.7.86).** With `p=1`, bit 4
(`0x10`) of the header's flags byte (byte 4) is set when the entry has at
least one review (GetIt) or comment (zxArt): ZX Next Remote 1.22.0 then
offers its Feedback key beside Download, and asks `/u/feedback`. An entry
of ZXDB or of itch.io, or the program's own update, never has the bit.
The answer is *pending* until this PC knows; a source that fails or is
slow for the feedback leaves the bit 0 and the entry is served all the
same. Without `p=1` the byte is exactly what 9.7.85 sends.

The GetIt entry of the picture, as it is sent today:

```
Author    em00k
File GetIt-II.zip
Size      37KB
Downloads 595
GetIt id  e1a936
Date      05-11-26
Category  App
Rating ***** 9.9(10)
```

(With the switch off, the last line is not sent.)

**The JSON form** with `p=1` has one key more, `props`: the facts with
their values whole, `[{"label": "Author", "value": "em00k", "ink": 255},
... {"label": "Rating", "value": "***** 9.9(10)", "ink": 252}]` (and
`bytes` counts the lines), and since 9.7.86 another, `"feedback": 2`: how
many reviews or comments the entry has, 0 for none. Without `p=1` there
is neither.

### `GET /u/feedback?t=4660&i=0` — an entry's reviews or comments, as lines (9.7.86)

```
curl "http://localhost/u/feedback?t=4660&i=0&json=1"
curl "http://localhost/u/feedback?t=4660&i=0&from=24&n=24&w=0" --output feedback2.bin
```

Julien: "I have been told that games in GetIt now support 'Reviews' as
well and zxart.ee supports 'Comments'. In a nutshell both are similar. It
would be great that when there are some next to the Green 'Download'
button we can add a 'Feedback' (F inverted) and when pressed, we show the
different screen with the 'Reviews' and 'Comments' ordered by the latest
on top."

What people wrote about entry `i` of the result `t`, **as lines ready to
print**, the newest review or comment first. The Next pages through them,
24 at a time.

| Parameter | Meaning |
|---|---|
| `t`, `i` | the entry, as for `/u/item`. Required |
| `from` | the number of the first line wanted, 0 (the default) to 65535. Past the last line is not an error: the header, with a count of 0 |
| `n` | how many lines, 1 to 24 (the default) |
| `w` | the longest the request may wait, 0 to 6 seconds; left out, 6. As for `/u/item` |

| Source | Asked, ONE request an entry | Gives |
|---|---|---|
| GetIt | its details page, `GET https://zxnext.uk/details?item=<id>&modal=1`: see **GetIt's rating and reviews** under `/u/item` | the reviews: author, score out of ten, date, text |
| zxArt | `GET https://zxart.ee/comments-data/id:<id>/?lang=eng`, the read of an element's comments that zxArt's own API description documents (`api/comments.yaml` in its public repository, `github.com/moroz1999/zxart`), for a production as for a picture | the comments, replies included: author, date, text. A comment written in another language comes in the translation zxArt gives (English; Spanish when the app's ZXArt.ee tab is set to Spanish), else as it was written |
| ZXDB, itch.io, the program's own update | nothing | no feedback |

The request is the one `/u/item` with `p=1` makes for its flag: whichever
route asks first starts it, **one attempt** with a 4-second wait, and the
answer is kept while the result lives. While this PC is still asking, the
answer is *pending* (state 1): the header alone, ask again. **A source
that does not answer, or whose answer cannot be read, is no feedback**: a
`200` with a total of 0, never a refusal; the app's console names it once
(`/u/feedback: t=4660 entry 4: getit e1a936 gave no feedback (...)`).
zxArt's switch is `zxnu_browse.ZXART_COMMENTS_REQUEST` (`True`): set it
`False` and no such request leaves the PC.

**Statuses.** `200`, also for an entry with no feedback; `400` a missing
or bad `t`, `i`, `from`, `n` or `w`, and an `i` past the result's last
entry; `401` the bearer token; `410` the result is gone; `501` no
catalogue service.

**The body** is `application/octet-stream` with an exact `Content-Length`:
a 16-byte header, then `count` lines of 46 bytes (1120 bytes at most).
Numbers of two bytes have the low byte first.

| Bytes | Content |
|---|---|
| 0..1 | `0x55 0x42` ("UB") |
| 2 | format version: 1 |
| 3 | state: 0 the lines follow, 1 pending (the PC is still asking: no line follows, ask again) |
| 4 | `count`: the lines in this answer, 0 to 24 |
| 5 | the length of a line's record: 46 |
| 6..7 | `total`: the lines in all (2000 at most) |
| 8..9 | `from`: the number of this answer's first line |
| 10..11 | `t` |
| 12..13 | `i` |
| 14 | the reviews or comments in all, capped at 255 |
| 15 | zero |

One line, 46 bytes:

| Bytes | Content |
|---|---|
| 0 | the ink of the line, an RRRGGGBB colour: `0xFC` yellow for a review's head line, `0xFF` white for its text, `0x1F` cyan for a comment's head line |
| 1..44 | the text: 44 bytes, characters 32 to 126 only, folded as the description lines are (the copyright sign spelled `(c)`), NUL-filled |
| 45 | zero |

**How the lines are made**, for each review or comment, the newest first:

* a **head line**: the author, then for a review as many `*` as stars out
  of five (GetIt's score is out of ten: halved and rounded as the property
  lines' rating is), the score as GetIt writes it (`9/10`) and the date as
  the source writes it - `SpeccyRay  ***** 9/10  4 Dec 2026`. A comment's
  head line is the author and the date, `ref  07.12.2026 18:14`; a comment
  zxArt holds with no author is its date alone. A line that would pass 44
  characters gives up the end of the AUTHOR's name, which then ends with
  `..`; never the score, never the date;
* the **text**, wrapped at a space to 44 columns (a word longer than a
  line is split), its own line breaks kept and a run of blank lines kept
  as one empty line. A long text is not cut;
* one **empty line** (ink white, no text) after each review or comment but
  the last.

The whole is capped at 2000 lines. zxArt's comments are listed newest
first by their own numbers, which zxArt gives out as they are written; a
reply is a comment like any other, in its place by its date.

GetIT-II (GetIt id `e1a936`), with reviews of this kind:

```
SpeccyRay  ***** 9/10  4 Dec 2026
A big step up from the first GetIt, and that
one was good. It's part of my Next toolkit
now.

uniforix  ***** 10/10  19 Nov 2026
Day two with a Next and this was the first
thing I installed.
```

**The JSON form** (`&json=1`) has the reviews or comments whole, in the
same order, with the sources' own text, and not the lines (`from` and `n`
do not apply):

```
{"ok": true, "t": 4660, "i": 0, "state": "complete", "count": 2,
 "feedback": [
  {"author": "SpeccyRay", "date": "4 Dec 2026", "score": "9/10", "stars": 5,
   "text": "A big step up from the first GetIt, ..."},
  {"author": "uniforix", "date": "19 Nov 2026", "score": "10/10", "stars": 5,
   "text": "Day two with a Next ..."}]}
```
`count` is the number of reviews or comments. `state` is `pending` while
the source is asked (`count` 0, an empty list). A comment has `null` for
`score` and `stars`.

### `GET /u/fav?t=4660&i=0&on=1` — an entry's heart (9.7.96)

```bash
curl "http://localhost/u/fav?t=4660&i=0&on=1" --output fav.bin
curl "http://localhost/u/fav?t=4660&i=0&on=0&json=1"
```
Entry `i` of the result `t` becomes one of the user's favourites (`on=1`),
stops being one (`on=0`), or is turned over (no `on`). Julien, of ZX Next
Remote 1.29.0: "On a game he should be able to see and set the heart ...
This saves it in ZX Next Unite." The answer is four bytes, `U` `F` `1` and
`0` or `1`: what the entry is now. With `&json=1`:
`{"ok": true, "t": 4660, "i": 0, "favourite": true}`.

The heart is the app's own: the Favorites tab, its count and the hearts of
every gallery follow at once, and the record kept is the one that source's
tab would have made. From then on bit 2 of the entry's flags is set in every
list and in `/u/item` (whose JSON has `"favourite"`), and `/u/list?src=fav`
lists it. It is a `GET` that changes something, because the Next's client
has no other verb; the same request with the other value undoes it.

`400` for a bad `t`, `i` or `on`, for an entry the result does not have and
for the program's own update; `410` for a result that is gone; `501` from a
service that keeps no favourites.

### `GET /u/update?f=n2n&v=1.21.0` — a newer build of the program that asks (9.7.85)

```
curl -i "http://localhost/u/update?f=n2n&v=1.21.0"
curl "http://localhost/u/update?f=zxnt&v=1.21.0&json=1"
```

Julien: "when entering into the ZXNR Unite browser we could make a request
to unite, that would check if there is a app update on itch.io if the user
is connected in Unite with its itch.io account and then the user would be
presented with a Yes/No question to update now." ZX Next Remote 1.21.0
asks once a run, as its browser opens. **The question is asked on the
Next; nothing is asked on this PC.**

| Parameter | Meaning |
|---|---|
| `f` | the program's flavor, the `.nex` it is: `n2n`, `httpbridge` or `zxnt`. Required |
| `v` | the version it runs: numbers with ONE dot between them, 11 characters at most (`1.21.0`, `1.21`, `2`). Required |

| Status | When |
|---|---|
| `400` | `f` or `v` is missing or is not one. A `v` that is not a version is refused, never guessed at: `1.`, `.1`, `1..2`, `1.21a`, `...` are all `400`s |
| `401` | the bearer token, as for every route |
| `501` | this bridge has no catalogue service |
| `204`, `Content-Length: 0` | nothing newer to offer: the check is switched off (Settings, the ZX Next Remote update check), nothing newer is known, or the newest package has no `zxnextremote-<flavor>.nex` |
| `200` | a newer version can be had: the body below |

The `200` body, `application/octet-stream`, 6 to 16 bytes, nothing after
it:

| Bytes | Content |
|---|---|
| 0..1 | `0x55 0x50` ("UP") |
| 2 | format version: 1 |
| 3..4 | `t`: a result token, low byte first, 1 to 65535 |
| 5.. | the newer version as ASCII text, 1 to 11 characters (`1.22.0`): no NUL, no newline |

With `&json=1`: `{"ok": true, "update": true, "version": "1.22.0",
"t": 4661}`, and `{"ok": true, "update": false}` (a `200`) in place of the
`204`.

**`t` is a result that holds ONE entry, the update**, read like any
other:

* `/u/list` with that `t` answers its one page **whatever `mode` and `src`
  say**, and byte 14 of the header says back the `src` that was asked (a
  Next shows a list under the source it asked, and refuses one that names
  another). The entry is titled `ZX Next Remote <version>` (`ZX Next
  Transfer <version>` for `zxnt`), its author is `Julien Clauzel Hi8Bytes`,
  its category `Update`, its source itch.io (where the program comes
  from); a download is offered and it has no picture;
* `/u/item` gives a few lines that say what it is: the update of the
  program you are running; D downloads it over the program's own file if
  it was started from its own folder, otherwise into `c:/games`; then
  leave the program and start it again. With `p=1`: `Version`, `For`,
  `Size`;
* `/u/files` gives its manifest: **one file, `@zxnextremote-<flavor>.nex`**,
  with its real length and CRC-32. The leading `@` is the protocol's mark
  for "the program itself": the Next writes it beside the file it was
  started from and swaps it in once its CRC-32 is right. While the package
  is still being fetched from itch.io the manifest is being prepared
  (state 1), as for any entry;
* `/u/file` serves that `.nex`, whole and in slices, like any manifest
  file. Nothing else of its folder can be asked for.

**Where the newer version comes from**, in this order:

1. the newest ZX Next Remote package already on this PC: the newest
   extracted itch.io folder under the app's data folder
   (`downloads/itchio/jclauzel/zxnextremote/files/zxnextremote-<version>/`),
   when it holds `zxnextremote-<flavor>.nex` — the file the Remote
   Explorer's own "Update to ..." sends;
2. when an itch.io API key is set in the app (the user is connected with
   its itch.io account): what itch.io lists for the account, asked in the
   background at most once every ten minutes and never holding the Next's
   request more than about 4 seconds — if the answer is not there in time
   the request is answered from the package on the PC, and the itch.io
   answer serves the next ask. When itch.io has a version newer than both
   the Next's and the package's, THAT version is offered; it is downloaded
   and extracted (where the Settings tab's update check puts it) when the
   Next asks for the manifest, not during `/u/update`. That download and
   the Settings tab's own "update now" write the same zip into the same
   folder: they take one lock, so only one of them downloads at a time and
   the other then finds the package on the PC.

"Newer" compares the versions as their NUMBERS, the shorter one padded
with zeros: `1.22.0` is newer than `1.9.3`, and `1.21` and `1.21.0` are
the same version - a Next that says `1.21` is not offered `1.21.0`. An
equal or an older version is a `204`.

Each ask is one line of the app's NextSync console:
`HTTP bridge: 192.168.1.20 (ZX Next Remote n2n 1.21.0) asked for an
update: 1.22.0 offered`, or `...: up to date (this PC has 1.21.0)`, or the
reason nothing was offered (the check is switched off, no package is on
this PC, the newest package has no `.nex` of that flavor).

### `GET /u/pic?t=4660&i=0&k=0` — one picture of an entry, with its own palette

```
curl "http://localhost/u/pic?t=4660&i=0&k=0&pw=256&ph=192" --output pic.bin
curl "http://localhost/u/pic?t=4660&i=0&k=1&json=1"
```

Picture `k` of entry `i`, scaled to fit `pw` by `ph`, **in the sheet's
format**: the 16-byte "US" header, 512 bytes of palette under the same
rules (the nineteen reserved entries, no first byte `0xE3`; the 237 others
are this picture's own), and one record, cell 0.

| Parameter | Meaning |
|---|---|
| `t`, `i` | the entry, as for `/u/item`. Required |
| `k` | the picture, from 0 (the default) and under the count `/u/item` gave. Picture 0 is the one the sheet's thumbnail is made from |
| `pw`, `ph` | the size in pixels: 16 to 256 by 16 to 192 (160 by 120 the default, what the Next's detail view asks; 256 by 192 for the whole picture) |
| `w` | the longest wait, 0 to 6 seconds; left out, 6 |

In the header the page is 0, `from` is 0, the entries are 1, and **a `pw`
of 256 is written as 0** (the field is a byte). A whole screen sent raw is
49,152 bytes, which the record's two-byte length still holds. A ZX
Spectrum screen (a 6912-byte file) asked at 256 by 192 is not scaled: it
comes out pixel for pixel.

**Pending** as a sheet is: state 1, no palette, no record; ask again. The
entry's detail is needed first, since it lists the pictures; a `/u/pic`
asked before `/u/item` starts on it. A picture's file is fetched once: the
one a sheet already fetched for its thumbnail is not fetched again, nor is
a picture asked at a second size. A picture that could not be fetched is
a whole answer whose record is flagged (bit 7, length 0), and is named once
in the app's console.

**Statuses.** As `/u/item`, and `400` for a bad `k`, `pw` or `ph` and for
a `k` the entry does not have (`ERR bad k (the entry has 3 picture(s))`).

**The JSON form** (`&json=1`) gives the state, the record's flags and
length, the length of the compact body and, for a flagged record, why.

### `GET /u/files?t=4660&i=0` — download an entry to this PC, and list its files

```
curl "http://localhost/u/files?t=4660&i=0&json=1"
curl "http://localhost/u/files?t=4660&i=0&from=6&n=6&w=0" --output files.bin
```

The files a download of entry `i` is made of. **The first request starts
the work on this PC**: the app fetches the entry from its source into its
own downloads folder, as its own download does, unpacks a zip (the Next
cannot), and lists what there is. Until that is done the answer says
*preparing*; then it is the *manifest*, kept for as long as the result
lives.

| Parameter | Meaning |
|---|---|
| `t`, `i` | the entry, as for `/u/item`. Required |
| `from` | the first file wanted, 0 to 65535 (0 the default) |
| `n` | how many records at most, 1 to 12 (12 the default; the Next's browser asks 6) |
| `w` | the longest wait, 0 to 6 seconds; left out, 6 |

**Which entries can be downloaded is the app's decision**, the one its own
tabs follow and the one the download flag of `/u/list` and `/u/item` shows.
An entry whose download is not offered is a
`403 ERR no download is offered for this entry (...)`, here and on
`/u/file`, whatever else is asked; nothing is fetched for it.

An **itch.io** entry's download is offered when your account can download
the game through itch.io's API: it holds a download key for it (bought, or
claimed), or the game is one of your own projects. Two entries are never
offered, CSpect and ZX Next Remote: the app installs those from its itch.io
tab, which sets them up. And the offer lasts only while the app stays
connected to itch.io: disconnected, the flag is off and both routes answer
the `403`, even for a manifest already made.

**What is downloaded, and where.** Into a folder of the entry's own, named
after its title, under the app's downloads folder (`downloads` beside the
app's data): for a GetIt entry, its file, in `downloads/<title>`. Where a
source lists several files for an entry and the app offers its downloads,
each is fetched into the one folder, and a file that fails is left out. For
an itch.io entry it is the newest file your account can list for the game,
in `downloads/<title> (itch.io <the file's number>)/<author>/<game>/files`:
the layout of the itch.io tab's own folder, in a folder apart, so what the
tab installed (in `downloads/itchio`) is neither changed nor listed. A game
itch.io lists no file of for your account is a failed download, `Nothing to
download`.

A zip is unpacked beside itself and removed; one that is password
protected, or would unpack to more than 512 MB or 5000 files, is left as it
is and listed as a file. The download and its folder are named in the app's
console when it ends. A download that fails is tried again by a request
made 5 seconds later or more.

**Statuses.** As `/u/item`, and `403` as above.

**The body** is `application/octet-stream` with a `Content-Length`. Numbers
of more than one byte have the low byte first.

Header, 16 bytes:

| Bytes | Content |
|---|---|
| 0..1 | `0x55 0x46` ("UF") |
| 2 | format version: 1 |
| 3 | state: 0 ready (records follow), 1 preparing (nothing follows, ask again), 2 failed (a reason follows) |
| 4 | preparing: how far, 0 to 100, or 255 when not known (the source gave no length). 100 when ready |
| 5 | the records that follow |
| 6 | the length of a record: 136 |
| 7 | zero |
| 8..9 | the files in the whole manifest |
| 10..11 | `t` |
| 12..15 | the bytes in the whole manifest |

**Failed** is followed by 64 bytes: the reason as a line of text ready to
print, NUL-ended: `The source did not answer`, `Nothing to download`, `The
download failed`, `The download took too long` (ten minutes).

**Ready** is followed by one record of 136 bytes for each file from `from`
on, `n` at most, in the manifest's order, which never changes (the order
of the files' places in the download's folder). A `from` past the last
file answers the header alone.

| Bytes | Content |
|---|---|
| 0..3 | the file's length |
| 4..11 | its CRC-32 as eight hexadecimal digits, capitals, no NUL |
| 12..135 | its path, NUL-ended: 123 characters at most |

* **A path is relative, with `/` between its parts, and its first part is
  the entry's own folder**: its title, folded, 40 characters at most. So a
  Next writes each file at its games folder + the path, and makes the
  folders on the way.
* **Every part is folded to what FAT and the ROM font take**: the
  characters 32 to 126 (accents dropped, the copyright sign as `(c)`,
  Cyrillic in Latin letters since 9.7.88: a file that was `____.tap` on the
  card is `Igra.tap`), none of `\ / : * ? " < > |` (each becomes `_`, and
  so does a character the font does not have), no dot and no space at
  either end, never empty.
  `.` and `..` are never sent as a part.
* **Two paths that are the same after folding are made distinct**, with
  `~2`, `~3` before the extension. FAT takes `A` and `a` for one name, so
  two that differ by their case only are made distinct too, and so is a
  file named as a folder beside it.
* **A path longer than 123 characters has its file's name cut**, the
  extension kept. When its folders alone leave no room for a name, the
  file goes straight into the entry's own folder. No file is left out for
  its path.
* There is no record for a folder, and an empty folder is not made. A link
  found in a download is neither followed nor listed.
* A file longer than 32 MB is listed like any other (the Next's browser
  does not take it, and names it; 8 MB before ZX Next Remote 1.26.2). A file of 4 GB or more is not listed:
  the record has no length for it.

**The JSON form** (`&json=1`):

```
{"ok": true, "t": 4660, "i": 0, "state": "ready", "percent": 100,
 "files": 8, "bytes": 8391670, "from": 0, "reason": "",
 "records": [
  {"f": 0, "path": "Santa & The Magic Wagon/santa.nex", "length": 372736,
   "crc": "7ED5BB32"},
  ...]}
```
`state` is `preparing`, `ready` or `failed`; `f` is the file's number, for
`/u/file`.

### `GET /u/file?t=4660&i=0&f=0` — one file of a download

```
curl "http://localhost/u/file?t=4660&i=0&f=0" --output santa.nex
curl "http://localhost/u/file?t=4660&i=0&f=0&s=3" --output slice3.bin
```

The bytes of file `f` of that manifest (from 0), whole, as
`application/octet-stream` with its `Content-Length`; it is read from the
disk as it is sent, so its size does not matter. With `s`, slice `s` of the
file instead: the 1024 bytes from `s` x 1024, fewer in the last slice.

| Parameter | Meaning |
|---|---|
| `t`, `i` | the entry, as for `/u/files`. Required |
| `f` | the file's number in the manifest, 0 to 65535. Required |
| `s` | a slice, 0 to 65535; left out, the whole file |
| `pad` | filler after the answer, 0 to 8192 bytes (below) |

**No path ever travels in a request.** The route opens the file the
manifest holds under that number and nothing else, and only if, every link
followed, it is still inside the download's folder and still the length
that was listed; otherwise it answers `502` and the file is named in the
app's console.

**Statuses.** As `/u/files` (the `403` included), and: `409` when no
manifest is ready for the entry (ask `/u/files` first, until it says
ready); `400` for an `f` the manifest does not have and for a slice past
the file's end (an empty file has one slice, slice 0, of no byte).

A Next takes each file whole, compares the CRC-32 of what it wrote with the
manifest's, and on a mismatch takes the file again slice by slice, up to
three times. In the app's console only the first and the last slice of a
file have their line.

### `pad=N` — filler after a streamed answer

```bash
curl "http://localhost/u/pic?t=4660&i=0&pad=5840" --output pic-padded.bin
```

`/u/sheet`, `/u/pic` and `/u/file` take `pad`, 0 to 8192 (absent is 0;
anything else is a `400`): that many zero bytes are sent after the answer
and counted in its `Content-Length`. An error answer and the JSON form
carry none; the other routes ignore it.

It exists for the Next's network module. An ESP8266 that hardware flow
control is holding when this PC closes the connection drops what it had not
yet handed to the Next: the end of the answer, up to its TCP window of 2920
bytes. A picture or a file keeps the Next busy for seconds, so the module is
held, and a picture then stopped short of its box on such a board. With
filler past the window, what is dropped is filler. The Next asks for
`pad=5840` where flow control is armed, knows where its answer ends (a
sheet's last record, a file's length in the manifest) and closes there, so
it never reads the filler.

Covered by `tests/test_browse_routes.py` (fake catalogues, details,
pictures and downloads, no network; a download lands in a temporary
folder) and `tests/test_nextpic.py` (the palette, the fit and the
coding).

---

## JSON example

```
curl "http://localhost/rfsize?path=/games&json=1"
{"ok": true, "path": "/games", "files": 42, "dirs": 7, "bytes": 1234567, "human": "1.2 MB"}
```

## Notes & limits

* One command runs at a time (the -listen session is serial); concurrent
  HTTP requests queue up. `/status` never blocks behind a transfer.
  The catalogue routes (`/u/...`) are outside that queue: they never touch
  the -listen session.
* The bridge is **plain HTTP with no encryption**, and **unauthenticated
  unless you enable the bearer token** — run it on your own LAN only. See
  **[Security](#security--treat-it-as-a-lan-only-file-server)** above for the
  `ZXNEXTUNITE-BRIDGE-TOKEN` option and why the transport is still clear text.
* **`401` with an `os-protected` body** (distinct from the bearer-token
  `401`): the connected Next is **ZX Next Remote** acting as the listener
  with its *OS protection* setting on, and the verb targeted one of the
  folders it guards. Any write verb (`/put`, `/mkdir`, `/rmdir`, `/rm`,
  `/ren`, `/rcpy`) draws it whenever protection is on; and at the
  **Read+write** level (its default) the read verbs `/ls` and `/get` draw
  it too — a protected browse or download. **Before ZX-Next-Unite 9.7.4
  neither refusal said why**: a refused `/ls` came back as the generic
  "missing folder?" `502`, and a refused `/get` as an empty (0-file)
  "success" — the more dangerous silent-wrong-result case. Both are a
  proper `401` with the `os-protected` body now. The fix is on that machine — adjust
  its OS-protection setting or its protected-folder list. The bridge
  itself does not implement this guard, and the `.sync5` dotN never
  triggers it; it is purely a property of a ZX Next Remote listener.
* Long operations (`/get`, `/put`, `/rcpy`, `/rfsize`, `/rmtree`) wait up to
  270 s (`LONG_TIMEOUT` in zxnu_http_bridge.py, deliberately just under
  the strictest known client's patience); quick verbs time out after 45 s (`504`).
* Wire protocol: unchanged. The bridge simply queues the same commands the
  Remote Explorer / `listen>` console would.
* Troubleshooting: `nextsync5.py -w -v` logs every request and response
  (`HTTP > GET /ls?path=/ …` / `HTTP < 200 GET /ls OK 2 entries…`).
* Covered end-to-end by `tests/test_http_bridge.py` (repo root; mock Next, both hosts).
