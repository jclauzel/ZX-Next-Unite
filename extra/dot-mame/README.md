# Running a .sync5 build on MAME

`run_dot_mame.py` puts a dot build on a COPY of the SD image and runs it on
MAME's `specnext_ks3`, headless, typing the NextZXOS lines for you and taking
snapshots. It never writes to the original image or to `roms\tbblue.zip`.

Before a run, in ZX-Next-Unite (by hand or through its MCP server):

- start the RS232 ESP emulation (`esp_emulation_start`) and note its port;
- start the NextSync listener (`nextsync_listener_start`) if the dot should
  connect.

Then:

```
python extra/dot-mame/run_dot_mame.py nextsync/sync/z88dk/syncdev <work folder> --esp-port 2213
```

By default it types `.sync5 127.0.0.1` (saves the server in the copy's
`c:/sys/config/nextsync.cfg`) and `.sync5 -l` (listen), then takes one shot
every 5 frames for 1500 frames, starting 100 frames after the typing ends.
`--line` replaces the lines (repeat it), `--shots-from` / `--shots` /
`--every` move the shots, `--seconds` is MAME's time limit.
While it runs, the seated Next can be driven from the app (for example the
MCP `next_put`) so the shots show the flock flying during a transfer.

Output stays in the work folder: `snap/specnext_ks3/NNNN.png`, `mame.log`
(the Lua prints `shot N at frame F`) and `run.lua`. The 2 GB `card.img` copy
is deleted at the end unless `--keep-image` is given.

The keys are typed by the app's own `mame_nextzxos_autostart_lua`
(`zxnu_config.py`), the script behind "Start MAME with file".

## The other tools here

- `flock_track.py <snap folder> [--gif out.gif]` - finds the gulls (pink) and
  the saucers (cyan dome) in each shot, follows them and prints how far they
  move per frame and how abruptly that changes (mean, 95th percentile, max;
  the max includes tracking mistakes where two sprites cross or the pink
  `BREAK` underline is mistaken for a gull).
- `flock_trail.py <snap folder> <out.png>` - paints the sprites of many shots
  onto one, so each path shows as a trail.
- `tick_cost.py [anim.c]` - the T-states of `anim_tick` under z88dk-ticks
  (Z80N timings): a plain frame, the worst frame, the average of 1024.
- `classic_server_v6.py <sync root>` - the app's own classic (Sync3/Sync4)
  server on `[::1]:2048`, so a run can meet the classic server while the
  app's listener keeps IPv4 port 2048 (it binds it exclusively). Point the
  card at `localhost` (`--line ".sync5 localhost"`): the app's ESP
  emulation connects with `create_connection`, which tries `::1` first.
  Known quirk: the files it sends arrive under their full PC path (the
  harness hands the server the root the way the app does, but the names it
  sends are not cut back to the root as they are in the app's runs) - fine
  for proving the handshake, not for checking where files land.
- `listen_server_v6.py <work folder>` - the listener of THIS checkout
  (`zxnu_workers.run_remote_listen_server`, not the running app's) on
  `[::1]:2048`, with its own ESP emulation on `--esp-port` (default 2223), so
  nothing in the app has to be started or stopped. Once a Next is seated it
  asks its version (and so, of a .sync5 5.9.20+, its put block), puts a test
  file, has the Next CRC it, gets it back and compares; the report says what
  was answered and the sizes the put's blocks had. `--block 1024` serves 1 KB
  blocks whatever the Next answers: MAME's ESP is pinned at 115200, the dot
  runs `-s` there and answers `1`, and this is how its `transfer()` is seen
  taking the blocks a board with flow control is sent. Start it, then:
  `run_dot_mame.py <dot> <work> --esp-port 2223 --line ".sync5 localhost -s"
  --line-wait 600 --seconds 150`.
