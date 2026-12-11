# ZX Next Unite in Docker

ZX Next Unite's servers, with no window and nothing to install but Docker.
Its main use is the **NextSync HTTP bridge**, as a proxy for your Spectrum
Next:

- **to the internet**: the *Unite!* browser of ZX Next Remote lists GetIt,
  ZXDB and zxArt, and downloads from them, through the bridge;
- **to another Next**: a Next (its `.http` command), or anything that speaks
  HTTP, reads and writes the SD card of a Next that runs `.sync5`.

The image is for 64-bit Intel/AMD Linux containers, which Docker Desktop runs
on Windows and macOS too.

## Run it

```
docker run -d --name zxnu --restart unless-stopped -p 80:80 -p 2048:2048 -v zxnu-data:/data jclauzel/zx-next-unite
```

Then open `http://localhost/u/hello` on this computer: `OK unite-browser 1 ...`
says the bridge is up. `docker logs -f zxnu` shows what it is doing.

On the Next, use the address **of your computer** (such as `192.168.1.20`):
the addresses the container shows (`172.17.x.x`) are its own, and the Next
cannot reach them.

| Part | What it is for |
|---|---|
| `-p 80:80` | the HTTP bridge |
| `-p 2048:2048` | the NextSync listener, for a Next that runs `.sync5`. The *Unite!* browser does not need it |
| `-v zxnu-data:/data` | settings and downloads; they survive updates |
| `--restart unless-stopped` | start again with Docker |

Every route of the bridge:
[HTTP_BRIDGE.md](../nextsync/sync/server/HTTP_BRIDGE.md).

**Anyone on your network can use the bridge**, which reads, writes and deletes
files on a connected Next, unless you set a token (below). It is for a home
network: never open its port to the internet.

## Switches

They go at the end of the `docker run` line. With none of them, all three
servers run.

| Switch | Effect |
|---|---|
| `-httpserver` | start the HTTP bridge |
| `-nserver` | start the NextSync listener |
| `-mcpserver` | start the MCP server |
| `-allservers` | start all three |
| `-httpserverbearertoken <token>` | the bridge refuses a request without this token. Without this switch it requires none |
| `-itchioapikey <key>` | connect to itch.io with your API key: your own library is then in the searches too |
| `-noautoupdate` | do not update the app at start (see below) |

They override the saved settings for that run, and are not saved. As soon as
one server is named, only the named ones start. For example, the bridge alone,
with a token:

```
docker run -d --name zxnu -p 80:80 -v zxnu-data:/data jclauzel/zx-next-unite -httpserver -httpserverbearertoken mysecret
```

A token or a key given this way can be read by whoever may run `docker
inspect` on your computer.

All but `-noautoupdate` are the app's own switches, and work without Docker
too. There, `-headless` is what starts the app with no window:
`python zx-next-unite.py -headless -httpserver`.

## It updates itself

Each time the container starts, it looks on GitHub for a newer release of the
app. When there is one, it downloads it first and starts that. So to update:

```
docker restart zxnu
```

`docker logs zxnu` says what it found:

```
update: ZX Next Unite 10.0.1 is out, this is 10.0.0: updating
update: updated to 10.0.1
```

- It looks only when it starts: a container left running stays as it is.
- It never keeps the container from starting. With no network, or with a
  release that does not load, it says so and starts the app it already has.
- The new version goes to `/data/app`, in the `zxnu-data` volume. Your settings
  are not touched.
- **To opt out**, add `-noautoupdate`: the app then runs as it is in the
  image. That is also the way back from a release that gives you trouble.

```
docker run -d --name zxnu -p 80:80 -p 2048:2048 -v zxnu-data:/data jclauzel/zx-next-unite -noautoupdate
```

Only the app updates itself. Now and then, get the rest of the image (Linux,
Python) as well:

```
docker pull jclauzel/zx-next-unite
docker rm -f zxnu
```

then the `docker run` line again.

## What happens at start

The image's startup script, [entrypoint.sh](entrypoint.sh), reads what comes
after the image's name:

| After the image's name | What starts |
|---|---|
| nothing, or switches | the app with no window (`-headless` is added for you), with the servers named, or all three |
| `app`, then switches | the app with its window, in your browser |
| anything else | that command: `nextsync5` (the command-line NextSync server), `bash`... |

In the first two cases it runs [update.py](update.py) first, the update above,
unless `-noautoupdate` is there. It then starts the newest copy of the app:
the image's own, in `/opt/zx-next-unite`, or one in `/data/app`. The container
stops when the app does.

## An AI agent (MCP)

The MCP server answers inside the container only. A client reaches it through
Docker, for Claude Code:

```
claude mcp add zx-next-unite -- docker exec -i zxnu zx-next-unite-mcp
```

The other way round, the MCP server of the app on your computer can build this
image and start, watch and stop its containers: its `docker_*` tools
([MCP_SERVER.md](../docs/MCP_SERVER.md)).

## The app itself, in your browser

```
docker run -d --name zxnu-app -p 127.0.0.1:6080:6080 -v zxnu-data:/data -v "/path/to/your/files:/sync" jclauzel/zx-next-unite app
docker logs zxnu-app
```

The log shows the link to open, with its password. Your folder is `/sync` in
the app. Closing the app's window stops the container. Add `-p 80:80` and
`-p 2048:2048` to use its servers, after stopping a container that has those
ports, and the switches above after `app`.

| Option | Effect |
|---|---|
| `-e VNC_PASSWORD=...` | your own password (8 characters at most) instead of a random one |
| `-e VNC_PASSWORD=none` | no password. Keep `127.0.0.1` in the `-p` option: whoever reaches the page can read, change and delete the mounted files |
| `-e GEOMETRY=1440x900` | the size of the screen before a browser connects; it then follows the browser's window |
| `--user "$(id -u):$(id -g)"` | Linux: your own user, so that the files in your folder stay yours. Use a folder of yours for `/data` too |

Disk images need **hdfmonkey**, which the image does not carry: click
*Download and install HDF Monkey*. When specnext.com answers with its robot
check, download the zip in your own browser, hand it over, and click *I've
dropped the zip - try again*:

```
docker cp hdfmonkey.zip zxnu-app:/data/downloads/
```

Not in the container: CSpect and MAME (run them on your computer, and not on
an image the app is using: it cannot see that they hold it), sound, and a web
browser for the app's links.

## Build it

From the repository's root:

```
docker build -f docker/Dockerfile -t jclauzel/zx-next-unite .
```

The build sees only the files listed in [.dockerignore](../.dockerignore), so
that nothing private in a checkout (`hdfg.cfg`, logs, `downloads/`) can end up
in the image. A new kind of file the app needs at run time must be added there,
in the [Dockerfile](Dockerfile), and in `WANTED` of [update.py](update.py).

The image has no version number: it holds the app as it is in the checkout,
and updates itself from there.
