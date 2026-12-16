# The MCP server — driving ZX Next Unite from an AI agent

ZX Next Unite 9.7.57 can host a [Model Context Protocol](https://modelcontextprotocol.io)
server. An MCP client — Claude Code, Claude Desktop, Cursor, any agent that
speaks MCP — then gets **tools** for what the app does, and can chain them
into a workflow: *build the game, put it on the card, boot MAME on it*, or
*push the build to the Next on the desk, verify it, run it*.

Every tool is the same operation a button performs, through the same code,
so an agent can do what you can and nothing more. The server is **off by
default**, binds **127.0.0.1 only**, and can require a bearer token.

## Enabling it

Settings → **Enable MCP server**. The row carries:

* the **port** (2050 by default; 2048 is NextSync's, 2222 the RS232 ESP
  emulation's). A running server is restarted on a new port a moment after
  you stop typing;
* **Require bearer token** + the token field + *Generate* — the HTTP bridge's
  rule: every request must carry `Authorization: Bearer <token>` (or the
  `ZXNEXTUNITE-MCP-TOKEN` header), others get HTTP 401;
* a selectable **hint line** with the one-line Claude Code setup for the
  current settings, and a **Copy to clipboard** button beside it that copies
  the command alone (port and token included), ready to paste in a terminal.

Everything persists in `hdfg.cfg` (`mcp_server`, `mcp_port`,
`mcp_token_enabled`, `mcp_token`); when enabled, the server starts with the
app and the NextSync console says so.

## Connecting a client

**Claude Code** (Streamable HTTP, no shim):

```bash
claude mcp add --transport http zx-next-unite http://127.0.0.1:2050/mcp
```

With a token: append `--header "Authorization: Bearer <token>"` (the hint
line in Settings already includes it).

**Claude Desktop** and other stdio-only clients spawn a small shim that
relays every JSON-RPC line to the running app:

```json
{
  "mcpServers": {
    "zx-next-unite": {
      "command": "zx-next-unite-mcp",
      "args": ["--port", "2050"]
    }
  }
}
```

`zx-next-unite-mcp` is the console script of a pipx / pip install; a source
checkout or the portable build uses `python zx-next-unite.py --mcp-stdio`
/ `zx-next-unite.exe --mcp-stdio`. The shim takes `--url`, `--port`,
`--token`, `--timeout`, or the environment variables `ZX_NEXT_UNITE_MCP_URL`,
`ZX_NEXT_UNITE_MCP_PORT`, `ZX_NEXT_UNITE_MCP_TOKEN`. When the app is not
running (or its server is off) every request is answered with a JSON-RPC
error saying so, rather than a dead pipe.

Any other client: `POST` JSON-RPC 2.0 to `/mcp`; `GET /` prints a help line
with the tool names.

## The tools

| Family | Tools |
|---|---|
| App | `app_status` (everything at a glance), `app_log_tail` (the SD Card console, the NextSync console or the file log) |
| Disk image | `image_status`, `image_load`, `image_unload`, `image_recent`, `image_download_nextzxos` (the stock 2/4/8 GB zxnext.uk image; never replaces a zip or an image already in the folder unless `overwrite` is true), `image_ls`, `image_get`, `image_put` (a file or a whole folder), `image_mkdir`, `image_rm` (`recursive` for folders), `image_rename`, and since 9.7.65 `image_create_nextzxos` (a fresh 2/4/8 GB FAT32 image holding the latest System/Next distribution from specnext.com; needs hdfmonkey; never replaces an existing path unless `overwrite` is true), `image_mame_check` (will MAME boot this image? its FAT type and cluster count) and `image_make_mame_bootable` (rebuild an image as a fresh FAT32 one MAME boots) |
| Emulators | `emulator_list`, `emulator_start` (MAME / CSpect on the loaded image, optionally starting a program file; CSpect optionally with its own MCP server), `emulator_processes`, `emulator_stop` |
| RS232 ESP emulation | `esp_emulation_status`, `esp_emulation_start` (optionally on another port), `esp_emulation_stop` |
| NextSync servers | `nextsync_status`, `nextsync_listener_start` / `_stop` (the Remote Explorer's `-listen` server), `nextsync_set_sync_root` (the Remote Explorer's left pane goes there and the sync root follows; since 9.7.85 a drive root, the home folder or a folder above it, a system folder or one that cannot be written to is refused with the reason), `nextsync_classic_start` / `_stop` (Jari Komppa's one-shot or continuous sync), `nextsync_http_bridge_start` / `_stop` |
| The Unite! browser on a Next *(9.7.83)* | `nextsync_browser_info` (is this PC ready for it, what the Next must be set to, the routes, how the bearer token is asked for), `nextsync_browser_list` (the page of twelve a Next would be shown: Latest, Random or a search, every source or one; since 9.7.85 `kind` picks zxArt's productions, its By letter list or its pictures, or itch.io's purchases, collections or projects, and since 9.8.0 its public lists, which need no account: `newest`, `free`, `next`, `itchfree`), `nextsync_browser_item` (one entry of that page in detail), `nextsync_browser_files` (download it to this PC and list its files), `nextsync_browser_update` (is there a newer ZX Next Remote?), and since 9.7.86 `nextsync_browser_feedback` (what people wrote about one entry of that page: GetIt's reviews, zxArt's comments, the newest first) |
| The app in Docker | `docker_status` (is Docker here, the app's images and containers), `docker_build_image` (build the image from this PC's source checkout), `docker_start` (a container with the HTTP bridge, the NextSync listener and the MCP server, or some of them), `docker_stop`, `docker_logs` |
| Online catalogues *(9.7.58)* | `catalog_sources`, `catalog_search`, `catalog_latest`, `catalog_random` (GetIt, ZXDB, zxArt, your itch.io library, or `unite` = the Unite! global search), `catalog_detail`, `catalog_download`, `catalog_send_to_image`, `catalog_send_to_next` (download, unpack, then the same verified put as `image_put` / `next_put`) |
| The seated Nexts | `next_sessions`, `next_select`, `next_version`, `next_drives`, `next_free`, `next_ls`, `next_get`, `next_put` (verified by the CRC-32 the Next computes, or a read-back on an older listener), `next_mkdir`, `next_rmdir`, `next_rm`, `next_rmtree`, `next_rename`, `next_copy`, `next_size`, `next_crc`, `next_exit`, **`next_deploy`** |

**The Unite! browser on a Next, and the bridge's token (9.7.83).** ZX Next
Remote and ZX Next Transfer (1.19.0 or later, key **U**) list the catalogues
on the Next's own screen and download to its own SD card by asking this PC's
HTTP bridge: no listener, no seated Next. `nextsync_browser_info` tells an
agent whether the bridge and its catalogue routes are up and what the Next's
Settings must hold (this PC's address, the bridge's port), and
`nextsync_browser_list` returns the very page the Next gets (`GET /u/list`
with `&json=1`, from the same service; a `pending` result is asked again with
its `t`). Since 9.7.85 it takes `kind`, for `source: "zxart"` alone (ignored
with any other): which of zxArt's three lists, as the route's `k=` says —
`"productions"` (the default, `k=0`), `"letter"` (By letter, `k=1`: `mode:
"search"` with a `query` of ONE character or more lists the titles that
start with it, `#` those that start with a digit; `latest` is the letter a,
`random` a letter drawn at random) or `"pictures"` (`k=2`: zxArt's pictures,
latest, random, or a search of their titles). The answer's own `kind` says
the word back. `nextsync_status` now also says whether the bridge asks for its
bearer token (`token_required`), whether one is stored, whether the catalogue
routes answer, and under `token_ask` which machine is asking for the token
right now and which were answered lately. Since 9.7.85 the route list of
`nextsync_browser_info` also names `/u/item`'s `p=1` (an entry's property
lines: Author, File, Downloads, Rating...) and `/u/update` (a ZX Next Remote
asking this PC for a newer build of itself). `nextsync_browser_item`
(`t`, `i`), `nextsync_browser_files` (`t`, `i`, `first`) and
`nextsync_browser_update` (`flavor`, `version`) return what `/u/item` (with
`&p=1&x=1`), `/u/files` and `/u/update` answer with `&json=1`: the files are
downloaded to this PC, and the question "update now?" is still asked on the
Next, of its user. Every route of the bridge is then within an agent's reach,
but `/asktoken` (below), on purpose, and `/sum`, `/u/sheet`, `/u/pic` and
`/u/file`: a checksum `next_crc` gives better, pictures made for the Next's
screen, and the bytes of a file that is on this PC already. Since 9.7.86
`nextsync_browser_feedback` (`t`, `i`: an entry of a
`nextsync_browser_list` result) returns what the Next's Feedback screen
shows of it - the answer of `GET /u/feedback` with `&json=1`, from the same
service: `count`, and `feedback`, the reviews (GetIt: author, score out of
ten, stars out of five, date, text) or the comments (zxArt: author, date,
text; replies included), the newest first - plus `text`, the lines the Next
prints, 44 columns wide. `count` 0 means nobody wrote about the entry (ZXDB
and itch.io entries have no feedback), `state: "pending"` that its source is
still being asked: ask again. The source is asked one read-only request,
once for a result. The token is asked by a Next from
its Settings → Token → **a** (1.20.0) and given by the **person at the PC**,
on screen: no tool answers that question, and no tool returns the token.

**The app in Docker.** `docker_build_image` builds the app's own image
(`docker/README.md`: the app with no window, above all for its HTTP bridge as
a proxy for a Next) and `docker_start` starts a container of it, with the same
choices as the `docker run` line: which servers, which ports, the bridge's
bearer token, your itch.io library (the key saved in the app is handed to the
container; no tool shows it), and whether the app in it updates itself from
GitHub each time it starts (`auto_update`, on unless it is false). Its answer says whether the bridge is reached
from this PC. The image is built from source code, so this needs a git
checkout of the app, and Docker. The tools stop and read only the containers
made from that image, delete none of their data, and neither fetch nor publish
an image. **The container's ports are open to your network, and its bridge
asks for a token only when one is given.**

A refused operation (no image loaded, no Next seated, hdfmonkey said no, the
bytes on the Next differ) comes back as an `isError` result carrying the
reason, so the agent reads it and tries something else. Every `next_*` tool
takes an optional `session` (a sid from `next_sessions`) to target one seated
Next; without it the active one answers.

`image_download_nextzxos` always saves under the archive's own name
(`cspect-next-2gb.zip`, the image beside it as `cspect-next-2gb.img`). Since
9.7.60 it refuses when the folder already holds either file, before
downloading anything, and its error lists what is there: load that image with
`image_load`, pass another `dest_dir`, or pass `overwrite: true` to replace
both. An image an emulator started by the app is running on is never replaced,
whatever `overwrite` says.

`image_create_nextzxos` (9.7.65) builds a card from scratch instead: it reads
<https://www.specnext.com/latestdistro/>, downloads the distribution zip the
page names (verified against the SHA-1 the page prints and cached under
`downloads/nextzxos/`), creates the image with hdfmonkey as **FAT32 whatever
the size** and copies the distribution in. FAT32 matters: the official 26.11a
"image for emulators" is FAT32 with only 32,758 clusters, below the 65,525 the
format requires, and the Next firmware's card driver reads such a volume as
FAT16 under MAME and stops at `Error opening 'menu.ini/.def'` (CSpect never
runs that firmware and boots it fine). `image_mame_check` tells the two apart
before you boot, and `image_make_mame_bootable` copies every file of such an
image into a fresh FAT32 one. All three need hdfmonkey, take minutes, and
never replace an existing file unless `overwrite` is true.

## Getting started: your first session

Five minutes from a cold start to an agent driving the app.

### 1. Start the app from this checkout and switch the server on

```bash
python zx-next-unite.py
```

(or the portable `zx-next-unite.exe`, or the `zx-next-unite` command of a pipx
install). On the **Settings** tab tick **Enable MCP server**. The NextSync
console answers:

```
MCP server listening on http://127.0.0.1:2050/mcp
```

The setting persists, so from now on the server starts with the app.

### 2. Register the server with Claude Code

Press **Copy to clipboard** beside the hint line in Settings and paste it in a
terminal — or type it:

```bash
claude mcp add --transport http zx-next-unite http://127.0.0.1:2050/mcp
```

```
Added HTTP MCP server zx-next-unite with URL: http://127.0.0.1:2050/mcp to local config
```

Check it:

```bash
claude mcp list
```

`zx-next-unite: http://127.0.0.1:2050/mcp (HTTP) - ✓ Connected` is what you
want. `✘ Failed to connect` means the app is not running, the toggle is off, or
the port in the command differs from the one in Settings — re-copy the command.

### 3. Open a fresh Claude Code session in this folder

Claude Code discovers a server's tools when a session **starts** (in a session
that is already open, `/mcp` reconnects). The 68 tools appear as
`mcp__zx-next-unite__<name>`, and Claude picks them from plain requests — you
never type a tool name unless you want to.

### 4. Try these prompts

| You type | What runs |
|---|---|
| *What is ZX Next Unite doing right now?* | `app_status` |
| *Load C:\temp\cspect-next-2gb.img and list /games* | `image_load`, `image_ls` |
| *Put C:\projects\mygame\mygame.nex into /games on the image and start MAME with it* | `image_put`, then `emulator_start` with `file` and `image_dir` |
| *Start CSpect on the image with its own MCP server on port 2051* | `emulator_start emulator=CSpect cspect_mcp=true` |
| *Start the NextSync listener with sync root C:\temp\sync and tell me when a Next connects* | `nextsync_listener_start`, then `next_sessions` |
| *Deploy C:\projects\mygame\mygame.nex to the Next and run it* | `next_deploy` — upload, CRC-32 verify on the Next, leave listen mode; with `autoexec.bas` on the card the Next runs it |
| *Show the last 20 lines of the NextSync console* | `app_log_tail console=nextsync lines=20` |
| *What are the latest ZX Spectrum Next games?* | `catalog_latest source=getit category=game` |
| *Search every catalogue for "knight"* | `catalog_search query=knight` — the Unite! global search |
| *Put the three newest Next games on the card, in /games* | `catalog_latest`, then `catalog_send_to_image` for each |
| *Send the newest Next game to the Next that is connected* | `catalog_latest`, then `catalog_send_to_next` (CRC-verified) |
| *Stop the emulator you started* | `emulator_processes`, `emulator_stop` |

To name a tool directly: *call the app_status tool of zx-next-unite*.

### 5. A build-and-run loop, as one prompt

> Build my game with its build.ps1, then put the .nex on the loaded image under
> /games and start MAME with it; if MAME refuses, tell me why.

Claude runs the build, then `image_put`, then `emulator_start`; on a refusal it
reads the reason from the result (no image loaded, the image held by a running
emulator, the file missing) and tells you. Swap the last step for *deploy it to
the Next and run it* and the same loop lands the build on real hardware through
`next_deploy`.

### 6. What you see in the app meanwhile

Every call is a line on the NextSync console — `MCP: image_put -> ok (0.1s)`,
`MCP: next_ls -> refused (0.0s): no Next is seated on the listener…` — and in
the file log. A refusal always comes back to the agent as readable text, so you
can simply ask Claude what went wrong.

## Two workflows

**Deploy to the Next on the desk** — the `extra/Send-ToNext.ps1` loop in one
call. Install `extra/autoexec.bas` in `/nextzxos` on the card once (it boots
the Next into `.sync5` or ZX Next Remote's Listener and runs whatever lands
at `/home/incoming.nex`). Then:

1. `nextsync_listener_start` (optionally `sync_root=…`) — the Next dials in;
   `next_sessions` shows it;
2. `next_deploy local_path=build/game.nex` — upload, CRC-32 verify **on the
   Next**, then leave listen mode; the loop soft-resets and `.nexload`s it.
   A build that does not verify is never run.

**Deploy to an emulator** — `image_load` (or `image_download_nextzxos`), then
`emulator_start emulator=MAME file=build/game.nex image_dir=/home`: the file
is put into the image, MAME boots the card and NextZXOS is typed the
`.nexload` command (9.7.55). For CSpect: `emulator_start emulator=CSpect
file=build/game.nex`.

**Find software and put it on a Next** *(9.7.58)* — the `catalog_*` tools are the
app's own catalogue tabs: `catalog_latest`, `catalog_search` and
`catalog_random` run the tab's Latest / Search / Random (source `getit` =
software written for the Next, `zxdb`, `zxart`, `itchio` = your own library,
`unite` = the Unite! global search, all of them at once), and the result also
appears in the app. Each entry carries a `source` and an `id`:

1. `catalog_latest source=getit category=game limit=10` — the newest Next games;
2. `catalog_send_to_image source=getit id=… image_dir=/games` — download,
   unpack the zip, put the game's folder on the loaded card; or
   `catalog_send_to_next source=getit id=… remote_dir=/games` — the same to a
   Next seated on the listener, every file verified by the Next's CRC-32.

`catalog_download` only fetches to this PC. GetIt entries always download;
itch.io entries your account owns do too; ZXDB and zxArt can be searched but
not downloaded — the app does not offer their downloads, so neither does an
agent. Only download what you have the right to use.

## CSpect's own MCP server

CSpect 4.2.0 and later carries an MCP server behind `-mcp[=port]`
(see its `ReadMe.txt`; in 4.5.0 it is a Patreon-build feature). Settings →
**Start CSpect with its MCP server** makes every CSpect launch add
`-mcp=<port>` (2051 by default, next to this app's 2050), and `emulator_start`
accepts `cspect_mcp` / `cspect_mcp_port` to override it for one launch. The
answer and `emulator_processes` name the port, so an agent can register
CSpect's server as a second MCP server and drive the emulator itself
(breakpoints, memory, keys) while driving the app through this one — two
servers, two ports, at the same time.

## Security

* Loopback only; never reachable from another machine.
* An `Origin` header that is not loopback is refused (403): a web page in your
  browser cannot reach the server.
* The optional bearer token is compared in constant time; the token is stored
  in `hdfg.cfg` in plain text like the HTTP bridge's.
* What an agent can do is what *you* can do from the app on this PC: it reads
  and writes local files you name, writes into the loaded image, and moves
  files to and from the Nexts seated on the listener. `image_rm`, `next_rm`
  and `next_rmtree` ask no confirmation.

## Under the hood

`zxnu_mcp.py` is stdlib-only (no `mcp` package, no Qt): the JSON-RPC
dispatcher, the Streamable HTTP transport (`POST /mcp`, JSON answers, 202 for
notifications, 405 on `GET`), the stdio shim and the tool definitions over a
documented host protocol. `zxnu_mcp_ops.py` is the app side: the server
lifecycle, and the host adapter that marshals every Qt touch onto the UI
thread, runs hdfmonkey on the server's own thread, and drives the seated
Nexts through the same silent `BridgeReply` commands the HTTP bridge uses.
`tests/test_mcp_server.py` covers all of it headlessly.
