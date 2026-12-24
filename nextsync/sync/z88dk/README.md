# NextSync `.sync` — z88dk **dotN** build (no 8 KB limit)

This directory builds the NextSync dot command as a z88dk **dotN** command so it
is no longer bound by the 8 KB ceiling of a classic dot command.

## Why

A classic esxDOS/NextZXOS dot command loads at `$2000` and must fit in
`$2000–$3FFF` (8 KB). The SDCC build one level up (`../build.ps1`,
`../nextsync.c` + `../*.s`) sits right against that wall (~8075 bytes). A **dotN**
command is loaded differently: appmake splits it into the 8 KB page at `$2000`
**plus** extra 8 KB pages that the dotN loader allocates from NextZXOS at run
time and maps into the MMU. That removes the size limit.

The SDCC build is left untouched as the known-good fallback. This is a parallel
build of the *same* `nextsync.c` / `gfx.c` logic, compiled by z88dk instead.

## Build

Requires z88dk (tested with the build at `C:\z88dk`: since 5.9.19 the nightly
v27374-a723696fbc-20261202, zsdcc = SDCC 4.6.0; 5.9.18 and before were built with
v25397 / SDCC 4.5.0, kept in `C:\z88dk_old` - `-Z88dkDir C:\z88dk_old` builds with it). PySide app / hdfmonkey are
not involved.

```
.\build_dotn.ps1                       # z88dk at C:\z88dk (or $env:Z88DK_DIR)
.\build_dotn.ps1 -Z88dkDir "D:\z88dk"
.\build_dotn.ps1 -Keep                 # keep .o / .map intermediates
```

Output: `syncdev` (the dotN), also copied to `..\server\dot\syncdev`.

The raw z88dk command (what the script runs) is:

```
zcc +zxn -startup=30 -clib=sdcc_iy -SO3 --max-allocs-per-node200000 \
    --opt-code-size @zproject.lst -o syncdev -pragma-include:zpragma.inc \
    -subtype=dotn -Cz"--clean" -create-app -m
```

## Files

| File | Role |
|---|---|
| `nextsync.c` | The port. Same protocol logic as `../nextsync.c`; the SDCC externs are replaced by `#include "syncsys.h"`, buffers moved to bss, `main()` takes the raw command line, `createfilewithpath` uses `esx_f_mkdir`. |
| `gfx.c` | Unchanged copy of `../gfx.c` (pure C helpers). |
| `free.c` | Head-page `-listen` helpers: the free-space query (`'Z'`, psize/pfull, v5.2+; `sync_getfree` = F_GETFREE with a temporary M_GETSETDRV drive switch) plus the print-free `listen_ls` replier, moved here from `nextsync.c` to reclaim main-bank stack headroom. |
| `rcpy.c` | The `-listen` local-copy command (`'C'`, rcpy, v5.2+): file & recursive directory copy entirely on the Next, across partitions too, with `'D'` progress/keepalive blocks. Head-page resident like `free.c`; its two growing path buffers live in the tail of `scratch` (+512/+768), so it adds zero main-bank bss. |
| `rfsize.c` | The `-listen` tree-size command (`'S'`, rfsize, v5.2+): total size + file/folder counts of a file or whole directory tree — rcpy's "will it fit" companion. Head-page resident; O(n) per-directory sweep with the handle open (the `listen_ls`-proven pattern), 48-bit byte total, depth-capped recursion. |
| `syncsys.h` | Shim the app compiles against: `fopen/fread/...` become macros onto `esx_f_*`; `readnextreg/writenextreg`, `conprint`, `receive`, `checksum`, `mulby10`. |
| `syncsys.c` | Shim implementations over z88dk's esxDOS/nextreg/stdout. `checksum` is now C (was asm). |
| `uart.asm` | z80asm port of the timing-critical `receive()` loop (the only piece kept in assembly). |
| `zproject.lst` | Source list for `zcc @`. |
| `zpragma.inc` | Memory model (see below) and crt options. |
| `build_dotn.ps1` | Build + deploy script. |

## Memory model (see `zpragma.inc`)

```
$2000–$3FFF   primary 8 KB dot page : crt + clib + esxDOS driver code
$8000–$BFFF   "main bank" (mmu4/5)  : our C code, rodata, data, bss buffers, stack
$C000–$FFFF   (mmu6/7)              : NextZXOS (saved/restored by the crt)
```

`CRT_ORG_MAIN=0x8000`, `REGISTER_SP=0xC000` (v5.3 — the stack starts at the
very top of mmu5; v5.2's `0xBF00` wasted the last 256 bytes, which nothing in
the dotn crt or clib touches). The large buffers (`inbuf`,
`scratch`, …) are file-scope statics so they land in the main bank and keep the
stack small. Current layout (v5.9.20): main-bank content ends at `0xBE36`
(`__BSS_END_head` in `syncdev.map`), leaving 458 bytes of stack below `0xC000`
(5.9.20 spent 25 on the answer to the put-block question, in `listen_ident`; 5.9.19 was
`0xBE1D` / 483 and spent 170 - the flock's 48 bytes of state, 10 for turbo, 30 for listen by
default, 72 for the classic fallback, 10 for listening after saving the address -
and the nightly compiler gave 1 back; 5.9.18 was
`0xBD74` / 652 and spent 46 on the server's cancel, the size in a get's `N` block and `run_cmd`; 5.9.17 was `0xBD46` / 698 and moved `scratch`, 1280 bytes, out of main-bank bss into the banked window at `0x7000` -
the page `inbuf` has lived in since 5.9.5 - and spent about 1580: `run.asm`, the transfer
display, is ~1330 of hand assembly, the CRC core came over from the head page (62) to make
room there for `esx_f_fstat`, and the rest is its call sites and the part-file cleanup in `transfer()`; 5.9.16 was `0xBC1B` / 997, having spent 450 on the `Drives` banner line and the invalid-drive gate, as four small functions - inline in `main()` the same code cost 652; 5.9.15 was `0xBA59` / 1447, having spent 48 on the probing `listen_drives`; 5.9.14 was `0xBA29` / 1495,
having spent 51 on the slicing loop in `crc_run` that keeps the flock flying
through a CRC pass — 256-byte slices with the frame-gated `anim_tick` after the
read and after every slice, so the longest gap between ticks is one read OR
one slice, never both; the head page did not move, `crc_update` and
`anim_tick` already lived there. 5.9.13 was `0xB9F6` / 1546, having *gained*
22 by moving the CPU bump to the top of `main()`, measured both ways against
5.9.12's 1524)
(`build_dotn.ps1` refuses a build under 150; 5.7.1's proven floor is 156);
the primary dot page ends at `0x3D0F` (`__CODE_END_tail`, unchanged at 5.9.20; v5.9.19: the flock's
`anim_tick` became Z80N assembly and the nightly compiler gave 61; 5.9.16 ended at
`0x3EF6`), 497 bytes below the
hard `0x3F00` line the build enforces (appmake's own fence; the guard said `0x3F0F` until 5.9.5 and was looser than the tool) — content past it triggers appmake's
"may overlap stack area" warning and sits where the dotn loader's own
startup/exit stack (SP = `0x4000`) and its 128-byte exit-message buffer
(`0x3F76+`) can scribble.
**Both pools are tight — check those two numbers after any change, and treat
that appmake warning as an error.**

The 1908 bytes are recent and were bought, not found: v5.9.2 ran on 160, v5.9.5 moved `inbuf` to a banked page for most of the rest, and
5.9.3's hang fixes cost 8 more (a `break_pressed()` poll and a length guard
inside `transfer()`), which put the build at 152 — under 5.7.1's proven floor
even though `build_dotn.ps1`'s hard guard at 150 let it through. The 192 bytes
came from trimming `prescalar_values[]` in `nextsync.c` from 15 baud rows to
the 3 that `setupuart()` can actually be called with; the mode number is a
private index (never persisted, never on the wire), so renumbering it cost
nothing. **Do not read the cushion as spare capacity** — it is what makes the
next fix affordable without a second round of archaeology.
To protect the stack headroom, the code and const data of `anim.c` (sprites +
the `-v` spinner), `free.c`, `rcpy.c` and `rfsize.c` live in the free space of
the primary 8 KB dot page instead:
`build_dotn.ps1` compiles each to asm, retargets their sections at
`code_dot`/`rodata_dot` — the dotn memory model's head-page sections reserved
for user dot content, placed *after* the crt+clib chains — and links the
patched `*_head.asm` (zsdcc itself has no per-file section control —
`#pragma codeseg` and `--codeseg` are silently ignored). Retargeting at `CODE`
itself must be avoided: that appends into the crt's startup fall-through chain
and crashes on launch. Only bss (sprite state, rcpy's 11-byte in-flight copy
state) stays in the main bank — bss is never retargeted. This mirrors z88dk's
own `ls`/`dzx7` dotN
examples (same `0xf0` allocation mask): the crt saves NextZXOS's bank/MMU state
on entry and restores it on exit, and esxDOS file/dir calls work through divMMC
regardless of what is paged at mmu6/7.

`CRT_ENABLE_COMMANDLINE=4` hands `main(len, cmdline)` the **unprocessed** command
tail, so the app's own parser still sees `:` in paths.

**Quote a drive-qualified path at the BASIC prompt:**

    .sync5 -send "c:/somedir/somefile.tap"

Unquoted it is rejected before the dot ever runs — `:` is BASIC's **statement
separator**, so the editor reads `c:/somedir/…` as the variable `c` followed by
a new statement and refuses the line. NextZXOS's rule is that a `:` inside
double quotes does not terminate the tail, and the quotes are stripped before
`main()` sees them, so the dot receives a clean path. (This example used to read
`c:/foo` unquoted, which cannot have worked from the prompt.)

`-send` is served by the **Legacy NextSync** server only (the "Classic sync"
tab before Unite 9.7.80; hidden until Settings → Advanced → "Enable legacy
NextSync tab" is ticked): `run_classic_sync_server`
answers the `Sync4` handshake and acks `Send`; the Remote Explorer's listener
does not. Commit a sync root first ("Set current folder as new sync root
folder") — the upload lands under it, falling back to Unite's working directory
if none is set. `-send` and `-listen` are mutually exclusive, and `-send` must
be the first thing on the line.

**Mode 4 rather than 2 since dot 5.9.7, and the reason is timing.** Mode 2
handed `main()` a raw pointer into live BASIC memory: for a typed command the
tail sits in the edit line at `(E_LINE) = PROG + program length + variables
length + 1`, so its address climbs with the size of the user's program. Once it
reached `$8000`, this dotN had mapped its own pages over that window and read
**its own code** as the command line — the `Bad server name` failure. A 16 KB
band, measured on hardware: under ~9005 bytes of program+vars works,
~9005–25397 is broken, above ~25397 works again because the tail climbs past
`$C000`. Mode 4 copies the tail while BASIC's bank is still mapped, about twenty
instructions before the crt's only mmu4/mmu5 writes. A local
`crt_cmdline_esxdos.inc` overrides the library's mode 4, whose length scan stops
at the first `:` and caps at 128 where `tail_copy`'s contract is 158.
`CRT_ENABLE_COMMANDLINE_EX=0` forces the tail to come from HL **without** the
`.sync` program name (the dotn default is `0x80` = from BC *with* the name, which
made a bare `.sync` behave as if given `sync` as a server argument).

Console output goes through z88dk's ROM-print driver, which **ignores `\r`** and
only newlines on `\n`; the app uses `\r` throughout, so `conprint()` translates
`\r`→`\n`.

## CPU speed: 28 MHz for the run, and put back on every exit (5.9.13)

The dot runs the Z80 at 28 MHz — the de-framer has to outrun the wire — and
since **5.9.13** that write is the **first statement of `main()`**. It used to
sit ~280 lines down, just above the UART bring-up, so the banner, the whole
argument parse, the `-help` screen and the config-file read all ran at whatever
speed BASIC was left at. A dot is not a `.nex`: NEXLOAD hands a `.nex` 28 MHz on
its way in, and nothing does that for a dot command.

**Moving it up was only half the change.** The restore sits between `bailout:`
and `terminate:`, and that was load-bearing: the five `goto terminate` in the
argument parser were all *above* the old bump, so they had nothing to put back
and deliberately skipped it. From the top of `main()` they would instead hand
BASIC a 28 MHz machine with a dead F8, so all five now go to a new
`restorecpu:` label placed just above `terminate:`. Every exit the dot can
reach passes through it — `bailout:` falls through, BREAK out of the `-listen`
loop and BREAK during the connect retries both land on `bailout:`, and `main()`
has exactly one `return`.

This matters **more here than in a `.nex`**. ZX Next Remote can skip its restore
entirely because it leaves by soft-resetting the machine and the core puts
nextreg `0x07` and `0x06` bit 7 back itself. A dot returns to the BASIC prompt:
nothing resets, so whatever it fails to put back stays wrong until a reboot.

Two register fixes came with it:

- **The 0x06 mask was `0x7d` and is now `0x7f`.** `0x7d` cleared bit 7 (the F8
  CPU-speed hotkey — correct, and the whole point) *and* bit 1, which is the
  **audio chip mode** MSB (`00` YM, `01` AY, `10` ZXN-8950, `11` hold every AY
  in reset) — not the 50/60 switch the comment beside it claimed. It never
  touched bit 5, the F3 50/60 key it named. No core revision ever put 50/60 at
  bit 1; the core-2.x doc already gave bits 1:0 to the audio chip, so this was a
  typo inherited from upstream NextSync, not a constant the core outgrew. The
  restore always wrote the whole saved byte back, so nothing escaped a completed
  run — but a user's audio chip mode was being changed under them for the length
  of every sync. F3 is deliberately left alone: the baud divisor comes off
  nextreg `0x11` video timing, not the CPU, so a 50/60 flip cannot move the wire.
- **The 0x07 save now masks `& 3`.** Reading `0x07` returns bits 5:4 = *actual*
  speed and bits 1:0 = *programmed* speed, while the write spec makes bits 7:2
  reserved and "must be 0" — so the old restore handed `0x33` straight back
  whenever the user was already at 28 MHz. The shipping core slices the low two
  bits on write, so this is robustness rather than a field bug.

Measured both ways with `build_dotn.ps1`: 5.9.12 = 1524 bytes of stack, 5.9.13 =
**1546**. The change *gained* 22 bytes.

### BREAK, and where it is honest

`-listen`'s first line reads **`Listening: BREAK exits`** from 5.9.13 (it was
`Listening for commands` — the same 22 characters, so the line costs nothing).
It went there and nowhere else on purpose, because BREAK is not universal:

| Mode | BREAK? | Where |
|---|---|---|
| `-listen` (idle) | yes, exits | top of the poll loop, *between* commands |
| `-listen` (a `put` in flight) | aborts that file, does **not** exit | per packet inside `transfer()` |
| connect retries (all modes) | yes | before and throughout each ~2 s pause |
| classic pull sync | yes, per packet | inside `transfer()` — but it reports as `Lost connection.` |
| `-send` upload | **no** | no `break_pressed()` in `send_file`/`send_dir`/`send_block_rt` |

That table is why there is no BREAK line on the startup banner: it would promise
`-send` something the code does not deliver. Three known gaps, all pre-dating
5.9.13 and none fixed by it: the classic-sync BREAK misreports as a lost link
(`transfer()` returns the same `1` for both), `-send` cannot be stopped from the
Next once the link is up, and the classic-sync retry loop has no failcount, no
budget and no BREAK check — so it can spin indefinitely, which is exactly where
a user most wants the key.

## UART hardware flow control (on by default since 5.9.12; `-fc` 5.9.9, `-nfc` 5.9.12)

**On by default where the board has the pins; `-nfc` turns it off.** The dot
asks the ESP for RTS/CTS flow control **only on the boards that have the
pins**; from 5.9.9 to 5.9.11 that was opt-in behind `-fc`, which is still
accepted and re-asserts the default (the last of `-fc`/`-nfc` on the line
wins, as `-a`/`-na` do). What the switch decides is the enabling half - the
`,3`, `FLOW_ON()` and the resets the fallback takes - so a `-nfc` run and an
issue 2 board get the bring-up 5.9.7 shipped (and so does MAME, by another
route: see *Which boards*). Put `-nfc` after `-listen`: a dot older than
5.9.12 shows its help screen when an unknown switch comes first, and after
`-send` it would swallow a trailing `-nfc` into the path - so `-send` with
`-nfc` needs the 5.9.12 dot. Either way it says what it did on the line under
`Brd`:

```
.sync5 -listen
Brd 4 t0 p14
Flow on
```

Four verdicts, and the differences between the last three are the ones that
matter when something is wrong:

| line | meaning |
|---|---|
| `Flow on` | armed - the module took `,3` and bit 5 is set |
| `Flow off` | turned off (`-nfc`), or this board has no pins, or the run is `-slow` (folded into the same decision so a slow run can never claim flow control) |
| `Flow off esp` | asked, board capable, but the module refused the armed `AT+UART_CUR` and the dot fell back to `,0`. The transfer is unprotected; the link is the one 5.9.7 would have built |
| `Flow off ate` | the module TOOK `,3` and the link then failed its first command (`ATE0`), so the Next stood its own half down. Not the module's fault, and not the same state as `esp`: that one is symmetric at `,0`, this one is the module still at `,3` with our bit clear |

`Flow on` means both halves are armed: the module was told `,3` in the fifth
field of `AT+UART_CUR`, and bit 5 of port `0x163B` (UART Frame) is set. It is
the same state ZX Next Remote reports as `f38`; `Flow off` is its `f18`.

**When the module refuses (5.9.10).** If the armed `AT+UART_CUR` does not
produce a reply at the new rate, the dot retries once at `,0` so an ESP-AT
build that will not do flow control does not lose fast mode entirely. Until
5.9.10 that retry went back to 115200 "to be heard", on the premise that a
failed probe proved the command had not been applied. **It does not.**
`atcmd` returns the same failure for a refusal and for silence, and hardware
showed the second case is the one `-fc` actually produces on a board without
the pins: an N-GO ACKED the armed command at 115200 and then went mute,
because `,3` made it honour a CTS line nothing there drives. It had applied
all five fields and was sitting at the *fast* rate, so the 115200 retry was
never heard and the run died with `No fast esp` instead of falling back.

So the retry now **forces** the module's state instead of guessing it: it
goes round through the hard reset 5.9.9 put before the armed command (since
5.9.12, the reset each rung takes), which returns the module to 115200 with
flow off whichever state it was in, and only then re-sends `,0`. The
cheaper idea was measured too and does not work -
re-sending `,0` at the rate we are already at, on the theory that a muted
module still *receives* (only its transmitter is CTS-gated), rescued nothing
on that machine. The cost is one extra module reset per rung on a run that
was already failing, and with it a Wi-Fi re-association, visible as a
`Retrying connection` or two before the session comes up.

**Ask first, reset on refusal (5.9.12).** From 5.9.9 to 5.9.11 every armed
run reset the module *before* the armed command, because every exit of that
era left it in the one state that refuses `,3`. Since 5.9.11 no exit of ours
does (`bailout:` pulses the reset line; ZX Next Remote 1.4.7 does the same),
so with flow control on by default a reset-first would have charged every
plain run on a capable board ~0.8 s of boot wait plus the Wi-Fi
re-association it restarts (1-6 s, a `Retrying connection` line) to reproduce
a state the module was already in. `gofast` now sends the armed command to
the module as found; if the probe at the new rate fails it resets and asks
`,3` once more (the 5.9.9 path, exactly); if that fails too it resets again
and falls back to `,0` (the 5.9.10 path). A fresh module pays nothing; a
stale one pays one failed probe more than 5.9.11's `-fc` did; a module whose
firmware refuses flow control pays two resets and two probes on every run,
and `-nfc` is its remedy. `reset_retry` (0, 1, 2) is the rung; the reset
block is gated on it alone.

**Which boards.** `nextreg 0x0F` bits 3:0 plus 2 is the board issue, and the
test is a *closed range* — issue 4 and issue 5 only. Issue 2 (KS1, and the
N-GO) has no `esp_cts_n_o` / `esp_rtr_n_i` in its top-level design at all, so
there flow control is not switched off, it is **absent**, and no software
change can add it. An unknown id reads as *not* capable on purpose: `0xFF &
0x0F` is 15, which is what an emulator with no `0x0F` model hands back, and
telling a module to honour a CTS line nobody drives is how you get a
transmitter that never sends. MAME *does* model it: `src/mame/sinclair/next/
specnext.cpp` answers `nextreg 0x0F` with the board of the machine you
picked - `tbblue` 0, `specnext_ks1` 1, `specnext_ks2` 2, `specnext_ks3` 3 - so
under `specnext_ks2`/`ks3` the gate would say yes. It changes nothing there:
MAME's emulated wire is pinned at 115200 by its null-modem defaults, so any
non-slow run fails its rate probe under MAME whatever the flow field (which
is why MAME runs are `-s`), and `-s` folds the gate to no. `tbblue` and `ks1`
never pass it at all. Its `specnext_uart.cpp` has no CTS/RTR model either.

**Which speed your board can hold.** On a machine that prints `Brd 2` with
`Flow off`, prefer `-default` to `-fast`: nothing can pause the module
mid-burst, so a long transfer relies on the Next draining the FIFO faster
than the ESP fills it, and the one moment it cannot is the SD write after
each block. On `Brd 4`/`Brd 5` with `Flow on`, `-fast` is protected.

**Order, and why it is not negotiable.** Going up, the module is told first,
the rate is *confirmed*, and only then is our bit set — arming our side
against a line the ESP is not yet driving parks the transmitter in the core's
`S_RTR` state, which has no timeout. Going down, ours is cleared **first**,
because the commands that follow have to get out through that same
transmitter. The dot has no UI and no watchdog, so a parked transmitter is a
frozen Next needing a reset.

The escape hatch is real and cheap: `S_RTR` is held only while `i_cts_n='1'`
*and* `i_frame(5)='1'`, evaluated combinationally, so clearing bit 5 releases
a parked transmitter on the next clock edge — and the clear is a single `OUT`
that needs no working transmitter. That is why the dot clears **unconditionally
at entry**, before it transmits a byte: `0x163B` outlives a program, so a dot
killed by NMI or reset, or an older ZX Next Remote, can leave bit 5 set, and a
run starting that way against a module at its `115200` default would park
before printing anything useful — reporting `No esp - reset, try again`, i.e.
the symptom is a dot claiming there is no ESP attached.

**If the module refuses `,3`** the whole `AT+UART_CUR` fails (ESP-AT applies
its five fields together or not at all), so the dot resets and asks `,3`
once more (5.9.12), then retries at `,0` (5.9.10) rather than losing fast
mode entirely on hardware that has always had it.

**Two things had to be right before any of this worked on real hardware, and
both were found on a KS2 rather than reasoned about.**

*The module must be reset before it will take `,3` again - and until 5.9.12
that meant before every armed command.* ESP-AT only applies `,3` cleanly from
its power-on state, so `-fc` armed on the first run after a cold boot and
never again. `gofast` pulses `nextreg 0x02` (since 5.9.12 only on the
ladder's rungs, see above), waits ~700 ms and then probes with
`AT` until the module answers, rather than guessing a delay - the first cut
waited 118 ms (measured from the generated code; the source comment claimed
frames and delivered milliseconds) and fired the armed command into a module
that was still booting.

*The already-fast path had to re-state the rate.* Before 5.9.11 the dot LEFT
the module at the fast rate on exit - its restore was a fire-and-forget
`AT+UART_CUR=115200` that cannot reach a wedged module and, on a KS2, is the
very `,3 -> ,0` step the module refuses the next `,3` after - so the NEXT
run's 115200 probe failed and `main` took its `fastuart` recovery, which used
to skip `gofast`, the only place the flow field is ever sent. That made the
recovery path the normal path and `-fc` a once-per-power-cycle feature.

Since 5.9.11 `bailout:` pulses the reset line instead (`FLOW_OFF()` first,
one bounded drain so the `CIPCLOSE` just sent actually leaves, then the
nextreg 0x02 hold/release and `setupuart(0)`) and hands the next program a
module at 115200, flow off, no links - the cold power-on state. The 115200
probe now succeeds and `fastuart` is back to being the exception: a module
some *other* program left fast. Two things to know. A relaunch inside the
module's boot and AP re-join (roughly the first 1-6 s after quitting) meets a
module that is not back yet and says `No esp - reset, try again` - wait a
moment. And under MAME the pulse is invisible: the emulator has no reset
line, so the emulated module keeps its links across a relaunch exactly as
before; hardware is the proof, a KS2 first and then a KS1 / N-GO, where the
relaunch pause vanishing is what shows it was the module's state and not
flow control.

The re-state itself was ZX Next Remote's 1.3.10 bug, and its own
note is the lesson: *when a variable acquires a new job, re-read its old edge
cases*.

This follows ZX Next Remote 1.3.7–1.3.11, which paid for the closed range,
the ordering, the single state variable and the already-fast path.

## `-listen` — remote file server

`.sync5 -listen` connects to the saved server and then acts as a small remote
file server the PC drives. Since 5.9.19 a bare `.sync5` does the same (`-l`, `-L`
and `-listen` still work), `.sync5 -legacy` is the one-way sync, and a bare
`.sync5` that meets the classic server falls back to that sync by itself. **Fully backward compatible:** it is only entered
after a *new* handshake keyword `"Listen"`; every Sync3/Sync4/`-send` path and
the block framing are untouched, and an un-upgraded dot never sends `"Listen"`
(an old server just replies `"Error"` and the dot exits).

The on-screen trace of each received command and action (`> P /ho/bj.txt`,
`open:`/`mkdir:`/`open ok`, `wrote N`, `put done`, `mkdir ok`, …) is ON by
default since v5.0 — handy for diagnosing a transfer on the hardware. Disable
it with `-nv` (likewise `-na` disables the sprite animation and `-nr` the
retro green-on-black look, both also on by default; the old opt-in flags
`-v`/`-anim`/`-a`/`-dark`/`-d` are still accepted as no-ops; `-fc`, since
flow control went default-on in 5.9.12, re-asserts the default - a no-op
unless `-nfc` came before it, as the last of the two on the line wins).
`-help`/`-h`
show the help screen. On the PC side, `nextsync5.py -v` logs every packet.

Long operations stay visibly alive: a `| / - \` **spinner** twirls at the end
of the open trace line while a file downloads (`put`, plain sync) or copies
(`rcpy`), and the sprite animation now also ticks *during* transfers — at
every **link-idle safe point** (between acked packets, between 2 KB copy
chunks, on every keepalive, and through the idle-poll throttle), self-limited
to one step per video frame via the ROM's 50 Hz `FRAMES` counter, so movement
is wall-clock smooth at the default/fast UART rates and never touches a byte
in flight. An interrupt-driven animation was considered and rejected: an IM2
vector table + ISR must live in memory that is mapped at *every* instant an
interrupt can fire, and neither dot home qualifies — the head page is paged
away by every esxDOS call and by the print driver, and the main bank would
have to donate its last few hundred bytes of stack headroom (and take ISR
pushes on whatever stack is live inside esxDOS). The frame-locked safe-point
ticks give the same visual result with none of that crash surface.

The Next keeps driving — it *polls* the server for the next command and runs it.
All frames use the existing `[2B total][payload][cs0][cs1][packetno]` framing:

```
Next  -> server : "Poll"
server-> Next   : one command frame, payload = opcode + optional path:
     'I'          idle, nothing queued -> the Next re-polls (throttled)
     'L' <path>   ls    : the Next pushes a directory listing back
     'G' <path>   get   : the Next pushes the file / whole dir back
     'P' <path>   put   : the Next pulls the file from the server
     'M' <path>   mkdir      'R' <path>  rmdir      'X' <path>  rm
     'V' <old>\0<new>  ren : rename/move a file or directory
     'U'          release : close the dot's OWN file handle (v5.9+)
     'W'          getdrives : the Next pushes the mounted drive letters
     'Z' [drive]  free  : free space on a partition (psize/pfull, v5.2+)
     'C' <src>\0<dst>  rcpy : copy a file/dir LOCALLY on the Next (v5.2+)
     'S' <path>   rfsize : total size of a file / directory tree (v5.2+)
     'Y'          ident : 'O' + "sync" + NUL + version (v5.8+)
     'Y' block<n> put block : 'O' + '2' (flow control live) or '1' (v5.9.20+)
     'K' <path>   crc : CRC-32 of a file, 'O' + 8 hex digits (v5.9.2+)
     'Q'          quit  -> leave listen mode
```

`ls`/`get`/`mkdir`/`rmdir`/`rm` answer by pushing blocks (each acked `"Ok"`, like
`-send`): `ls` sends `'D'` blocks of packed `[flags][size LE][namelen][name]`
entries then `'E'`; `get` reuses `send_file`/`send_dir` (`'N'`/`'D'`/`'E'` then a
final `'B'`); the status ops (`mkdir`/`rmdir`/`rm`/`ren`/`release`) send one
`'O'`/`'F'` block. `put` reuses `transfer()`
— the Next pulls with `"Get"` and the server serves the bytes, exactly like a
normal download. `getdrives` (v5.1+) sends one `'O'` block carrying the current
drive letter (M_GETDRV) then the letters `{C, M, current}` — C and M are
guaranteed by NextZXOS and the current drive is mounted by definition. Until
5.9.14 drives were **never probed**: any file call on an unmounted letter (and
any touch of the A:/B: floppy letters, and any M_P3DOS-routed call) crashed
the dotN — three separate real-hardware crashes confirmed this. **Since
5.9.15 the letters D..P are probed the way the NextZXOS Browser's D key does
it** (26.11a ROM 0 `$33DD`): each letter is made the default drive with
M_GETSETDRV (the divMMC hook `free.c` already uses — never M_P3DOS) and counts
only when reading the default back shows it took; the original drive is always
put back. NextZXOS answers from its drive-mapping table (divMMC `$2310`): an
unmapped letter is refused before any driver runs, and a FAT drive's select
opens no path and reads no card. M: and the current drive are listed without
a probe, A:/B: never touched. A card pulled after boot keeps its letter until
a remount (NextZXOS has no media-change detection), so the PC still never
opens a remembered folder on a drive other than C: by itself. Every `<path>` may
carry an optional drive prefix (`m:/games`), and one without lands on the
dot's current drive as before.

`release` (`'U'`, v5.9+) makes the dot close the OS's **own read handle on its
`/dot/sync5` file** — the dotN loader gets it via M_GETHANDLE to stream the
extra pages and never closes it, so the file is "in use" for the whole run
(hardware-measured: `ren` on it fails while open, succeeds once released; the
running code is all in RAM and never re-reads the file). This is the enabling
step of the remote self-update flow: stage the new build as `sync5.new` with
`put`, verify it with `get`, then `release` and swap with two `ren` ops — all
scripted by the server's `update` verb (see *Updating and reverting over the
wire* below). The flow is not dot-only: a ZX Next Remote `.nex` (1.0.3+)
serving the session answers the same `'U'` with an immediate OK — it holds no
handle on its own file.
**Contract: after `'U'` the server sends only path-based ops (`V`/`X`/`Q`)** —
anything that OPENS a file or directory could be handed the freed handle
number, which NextZXOS's exit tidy-up still closes.

`rcpy` (`'C'`, v5.2+) copies a file or a whole directory tree **entirely on
the Next** — no data crosses the wire, and because every esxDOS call takes
drive-prefixed paths it works across partitions (`c:/x` → `m:/y`) with no
drive switching. The paths travel NUL-separated like `ren`'s. The Next pushes
`'D'` progress blocks (one per file carrying the destination path, plus
empty keepalives every 64 KB inside big files **and every 256 entries inside
the directory skip-loops** — on a large directory the quadratic skip
otherwise left the link silent long enough for the PC to give up mid-copy,
the field-reported "hang") and ends with `'O'` (all copied) or `'F'`
(something failed). The walk is **skip-and-continue**: an item that cannot
be copied (strange name, unreadable, destination full, too deep) is counted
and skipped, the rest keeps copying — and with `-v` (on by default) the Next
traces every item on screen: `f-> <file>` printed **before** the bytes move
with a `| / - \` spinner twirling at the end of the line while they do (so a
multi-MB file no longer freezes the screen until done), `d-> <dir>`, and
`/!\ error -> <source item>` for the skipped ones, ending with `rcpy done`.
The walk itself is **iterative** (explicit level stack in the scratch tail,
one C-stack frame at any depth — the main bank is too tight for recursion)
and lives in the head page, print-free; the main-bank entry point drives it
one item per step, and each file copy is **chunk-stepped** too
(`rcpy_fbegin`/`rcpy_fchunk`, one 2 KB chunk per call), so every trace line
and spinner pose is drawn with no head-page frame on the stack. The spinner
itself never touches the print driver: it writes its 8 pixel bytes straight
into the display-file cell at the ROM print position (DF_CC), which is also
why it is safe. A mid-file read error can no
longer pass as success (the copy is checked against the source's stat size).
Same safe-walk core as `send_dir` (never file I/O with a readdir handle
open); the destination-inside-source infinite trap is guarded on the PC
side. In the app, Copy → Paste inside the Remote Explorer's Next pane rides
this command — and first runs an `rfsize` + fresh `free` **precheck**: a
copy that cannot fit is refused up front with the exact shortfall, and when
it fits the measured totals drive the progress dialog off the `'D'`
heartbeats (named = a file starting, empty = 64 KB copied). The dialog's
button doesn't cancel (a Next-side copy can't be interrupted): it closes
the window and the copy finishes in the background behind a "Remote copy in
progress" overlay on the Next pane, ending in a success/failure toast.

`rfsize` (`'S'`, v5.2+) measures a file or a whole directory tree on the Next
— the natural check before an `rcpy` ("will it fit?", together with `free`).
It pushes `'D'` progress blocks (one per directory entered, carrying its
path, plus empty keepalives every 256 enumerated entries) and ends with
`'O'` + `[4B files][4B dirs][4B size_lo][2B size_hi]` (all little-endian;
total bytes = `size_hi·2³² + size_lo` — a tree can exceed 32 bits) or `'F'`.
Counting needs **no file I/O** (sizes come from the dirents), so each
directory is swept in one O(n) pass with the handle held open — the exact
readdir+network-only pattern `listen_ls` proved on hardware; descending into
sub-directories uses the re-open/skip/close dance, and like `rcpy` the walk
is **iterative** (explicit level stack, no recursion) with a clean `'F'`
beyond the depth cap. In the app, right-click → "Get size" in the Remote
Explorer's Next pane rides this command.

`free` (`'Z'`, v5.2+) answers with one `'O'` block carrying 4 bytes
little-endian = the partition's free 512-byte blocks, or `'F'` on failure —
this backs the PC's `psize` (exact bytes) and `pfull` (human-readable)
commands. It uses `F_GETFREE` (`$b1`), the **only** storage metric NextZXOS
exposes through the dotN-safe divMMC API — total partition size would need
+3DOS/IDEDOS calls via M_P3DOS, which is fatal here (above), so free space is
deliberately all these commands report. `F_GETFREE` only accepts `'*'`
(default drive), so another partition is measured by temporarily re-pointing
the default drive with `M_GETSETDRV` and always switching back; `'A'`/`'B'`
are rejected outright (the floppy trap), and unmounted letters remain the
user's responsibility exactly as for every other drive-prefixed command.

Server side: `nextsync5.py` gains a `listen_session()` (triggered by `"Listen"`)
with a console CLI (`ls`/`get`/`put`/`mkdir`/`rmdir`/`rm`/`ren`/`release`/
`update`/`rcpy`/`rfsize`/`drives`/`version`/`psize`/`pfull`/`quit`/
`forceexit`). The whole wire
protocol is covered by `tests/test_listen.py` (repo root), which drives
`listen_session()` over a socketpair with a mock Next — run it with
`python tests/test_listen.py`.
(The app-side twin, `zxnu_workers.run_remote_listen_server`, is covered by
`tests/test_remote_listen.py`.)

### Updating and reverting over the wire

A running `.sync5` dot (v5.9+) — or a ZX Next Remote `.nex` (1.0.3+) serving
the session — can be replaced **over its own live `-listen` session**, no
card pulling: the server stages the new build as `<name>.new`, verifies it —
on a listener that answers the `'K'` crc op (dot 5.9.2+, ZX Next Remote
1.0.8+) by comparing the Next's own CRC-32 of the staged file with that of
the bytes sent, 8 hex digits instead of the file coming back; on an older
one by pulling it back and byte-comparing (the wire checksums are in-flight
only) — sends `'U'`
(release), deletes `<name>.bak` (NextZXOS refuses rename-onto-existing, so
that delete is load-bearing), renames `<name>` → `<name>.bak` and
`<name>.new` → `<name>`, then ends the session. The previous build ALWAYS
stays on the card as `<name>.bak` — that is the revert story. Version gating
rides the `'Y'` ident: an older build answers `'U'` with silence and is
never offered the automatic flow — a pre-5.9 dot (or pre-1.0.3 ZXNR) needs
ONE hand-copy (or wire-push + Browser rename), after which it self-updates
forever. A refusal before the renames changes nothing; a mid-swap failure
names the recovery (rename the `.bak` back in the NextZXOS Browser). In the
app, the Remote Explorer's top bar offers the same flow as an "Update to
x.y.z" link when the connected build is older (plus a session-tab
right-click menu with several Nexts seated); the update op is deliberately
NOT exposed over the HTTP bridge.

Update the dot (PC console = `python nextsync5.py -listen`, the Next runs
`.sync5 -listen`):

```
listen> version
listen> update nextsync/sync/server/dot/syncdev
... update COMPLETE: sync 5.9.0 is on the card ...
```

`version` first is required — the verb is gated on the cached ident. The
default target dir is `c:/dot`; add `force` to push a same-or-older build.
A dot just closes at the end — re-run `.sync5 -listen`.

Revert the dot (the previous build is `c:/dot/sync5.bak`; run from a live
session of the CURRENT dot):

```
listen> rm c:/dot/sync5.old
listen> release
listen> ren c:/dot/sync5 c:/dot/sync5.old
listen> ren c:/dot/sync5.bak c:/dot/sync5
listen> quit
```

The `rm` clears the parking name (a FAILED there just means it did not
exist), `release` frees the running dot's own file, and after it only
`ren`/`rm`/`quit` are legal. Then re-run `.sync5 -listen`. Alternative when
the older binary is still on the PC: `update <old-file> c:/dot force`.

The same verbs update a **ZX Next Remote** `.nex` in File server mode (its
own documentation covers that product's side of the story). The server
mechanics differ in three ways: the `[dir]` is REQUIRED — it names where the
running `.nex` lives (`c:/dot` is the dot's default only) — the staged
build's version is read from a containing `zxnextremote-X.Y.Z` folder name
(without one, plain `update` refuses and `force` pushes anyway), and the
flow ends with the marked quit — settings saved, soft reset into NextZXOS,
relaunch the `.nex` there. A package that ships a `deploypak.txt` beside the
`.nex` has its extra files sent first (see
[deploypak.txt](#deploypaktxt-a-packages-extra-files) below):

```
listen> version
listen> update zxnextremote-n2n.nex c:/mydir
```

Revert it with `update <older .nex> c:/mydir force`, or manually from a live
File-server session:

```
listen> rm c:/mydir/zxnextremote-n2n.nex.old
listen> release
listen> ren c:/mydir/zxnextremote-n2n.nex c:/mydir/zxnextremote-n2n.nex.old
listen> ren c:/mydir/zxnextremote-n2n.nex.bak c:/mydir/zxnextremote-n2n.nex
listen> forceexit
```

`release` is an immediate OK on ZXNR (nothing is held); `forceexit` is the
marked quit — settings saved, soft reset. If the `.nex` lives under a
protected root (`apps/`, `dot/`, `sys/`, …), the renames are refused by name
— ZXNR's default-on OS protection; move it or toggle Settings → OS
protection on the Next.

### deploypak.txt: a package's extra files

A ZX Next Remote build needs more than its `.nex` on the card — the `.nxi`
menu screens and `.spr` sprite banks that ship beside it. Since Unite 9.7.6
an itch.io package may carry a **`deploypak.txt`** next to the `.nex`, one
path per line, and the remote update (the Remote Explorer's "Update ZX Next
Remote" action and the console's `update` verb alike) sends every listed
item to the folder the `.nex` lives in on the Next, keeping the relative
path, **before** the build itself is staged and swapped — the swap ends the
session (the marked quit soft-resets the Next), so nothing could follow it.

```
# lines starting with # are comments; blank lines are ignored
zxnrmenu0b.nxi
zxnrmonkeys0.spr
gfx/
```

**The other flavours go first, always** (Unite 9.7.7; three flavours since
9.7.49). A ZX Next Remote package ships every transport — `httpbridge`,
`n2n` and, from ZX Next Remote 1.6.0, `zxnt` (ZX Next Transfer, the n2n
build with a landing screen that is already listening) — and a card whose
`zxnextremote-*.nex` files disagree on version is a support call — so
whichever flavour is being updated, the package's OTHER builds are sent into
the same folder before anything else, under their canonical names, in that
order, each checked against the Next's CRC-32 and re-sent up to 3 times like
every companion, and each held to its own title banner (`ZXNextTransfer`
for the zxnt build, `ZXNextRemote` for the other two). A package missing a
flavour its release ships is incomplete (a 1.5.x package is whole with two;
a 1.6.0 one without `zxnextremote-zxnt.nex` is a half extract): the Remote
Explorer refuses the update, and the console's `update` refuses too unless
you add `force` (which then pushes what is there and says what is not).
Listing a flavour's build in `deploypak.txt` sends nothing twice.

The rules: paths are relative to the folder holding the manifest; `/` and
`\` both separate; letter case does not matter (an entry is matched to the
package's files case-blind, as the Next's FAT would, and sent under its
on-disk spelling — so a manifest means the same on a Linux PC as on
Windows); a folder is sent recursively (sub-folders created with
`mkdir`, files sent top-down with names sorted); the `.nex` being swapped
and the manifest itself are skipped when listed; absolute paths,
drive-anchored paths, `..` and anything that resolves outside the package
(a symlink or junction) are refused, as is a missing entry — a broken
manifest refuses the whole update before a byte moves. Each file is checked
against the CRC-32 the Next computes of it (`K`; read back with `G` and
byte-compared on a listener that predates the crc op, or when `K` gives no
verdict) and sent again up to 3 times when it differs or the put is refused;
when the retries run out whatever the Next kept of it is deleted and the
update fails naming the file and how many of the manifest's files had
already landed. A `mkdir` the Next refuses is checked with a listing (esxDOS
answers the same error for "exists"); the marked OS-protection refusal fails
at once. The extras are written **in place** — there is no `.bak` for them,
so the one-step `.nex` revert restores the old build against the new data
files; every failure verdict after they landed says how many were replaced,
and running the update again sends them all. A remote path over 254 bytes
(the dot's command buffer truncates longer ones) is refused — and so is a
`.nex` path over 124 bytes, since the swap's rename command carries both
names. ZX Next Remote packages only: the dot is a single release asset by
contract and ignores a stray manifest beside it.

The console shows the flow line by line:

```
listen> update zxnextremote-n2n.nex c:/mydir
update: deploypak.txt lists 2 file(s) and 0 folder(s) to send to c:/mydir first
update: sending the other flavor's build c:/mydir/zxnextremote-httpbridge.nex (115200 bytes) alongside
update: c:/mydir/zxnextremote-httpbridge.nex verified by CRC-32 9F0E1D2C (115200 bytes)
update: sending deploypak.txt file 1 of 2: c:/mydir/zxnrmenu0b.nxi (49152 bytes)
update: c:/mydir/zxnrmenu0b.nxi verified by CRC-32 1A2B3C4D (49152 bytes)
update: sending deploypak.txt file 2 of 2: c:/mydir/zxnrmonkeys0.spr (8192 bytes)
update: c:/mydir/zxnrmonkeys0.spr verified by CRC-32 5E6F7081 (8192 bytes)
update: all 2 deploypak.txt file(s) are on the card - staging the build itself
update: staging c:/mydir/zxnextremote-n2n.nex.new (115200 bytes)
```

## Status / testing

- Builds clean as a valid dotN (~13 KB of code+data past the old 8 KB page;
  24 KB command file).
- **Server `-listen` protocol is validated on localhost** by `tests/test_listen.py`
  (ls/get/put/mkdir/rmdir/rm — and the whole update macro — pass against a
  mock Next), and the dot side is **hardware-confirmed release by release** on
  real Nexts and clones (most recently v5.9.0's release-and-swap flow, proven
  in both directions).
- **5.9.20 (24 Dec 2026), run on MAME, not yet on hardware:** bigger put blocks where flow
  control is live. ZX-Next-Unite 9.8.3 asks a dot from this build what it asks ZX Next Remote
  1.30.1 and later: `'Y'` + `block2` (`> ident block2` in the trace), "the largest block a put
  may send you, in units of 512 bytes". The dot answers `'O'` + `2` when its banner said
  `Flow on` (board issue 4 or 5, a fast rate, no `-nfc`, the arming not fallen back) and `1`
  otherwise, so an N-GO, a KS1 and a `-s` run keep the 512-byte blocks they always had; the
  app goes back to 512 for the session at the first block the dot asks for twice (`Retry`) or
  the first `Restart`. One exchange in two is saved on a put (a block costs one `Get` round
  trip whatever it carries). Nothing changed in `transfer()`: a frame may hold 2043 bytes and
  the classic server has always sent 1024. Gets are as before: `send_file` has sent 1 KB `D`
  blocks since the first `-listen`, so the digit behind the word, the PC's half, is not read.
  A dot before 5.9.20 is never asked, and a 5.9.20 dot on an app before 9.8.3 is never asked
  either. `listen_ident` moved below `fn`'s definition because it now reads it (a parameter
  would have cost `main()` a push); `g_flow` gained this second reader and its comment says
  which two paths were re-read for it. Measured cost: 25 bytes of main bank (458 of stack
  headroom left), the head page unchanged.
  **On MAME** (`extra/dot-mame/listen_server_v6.py`, this checkout's listener; `-s`, so the
  answer is `1`): asked once, answered `1`, a 20,000-byte put in 39 blocks of 512 and a tail,
  CRC-32 on the Next equal, the file read back equal. The same dot served 1 KB blocks whatever
  its answer (`--block 1024`): 19 blocks of 1024 and a tail, CRC and read-back equal. **Not
  yet seen:** the answer `2` on a KS2 / KS3 with `Flow on`, and an N-GO's `1`.
- **5.9.19 (3 Dec 2026), tested on hardware by Julien:** the z88dk nightly, the listener by
  default, a smoother flock, turbo on board issue 4 and later.
  **Built with the z88dk nightly** in `C:\z88dk` (v27374-a723696fbc-20261202, zsdcc = SDCC
  4.6.0 r16639; 5.9.18 and before used v25397 / SDCC 4.5.0, kept in `C:\z88dk_old`). The
  same sources built 1 byte smaller in the main bank and 61 in the head page, in 8 minutes
  instead of about 20. z88dk/z88dk#3348 (SDCC 4.6.0 drops the low byte of a sum like
  `0x1000 + (x << 7)` worked out ahead of two branches) was looked for with the scan
  Santa & the Magic Wagon used for it (`zsdccscan.py`) over the generated assembly of every
  C file, the four head-page files included: no place of that shape. The dot packs nothing,
  so the nightly's ZX0 v2 packer changes nothing here.
  **Listen is the default:** a bare `.sync5` (with or without `-f`/`-s`/`-default`/`-na`/
  `-nv`/`-nr`/`-nfc`) is the listener; `-listen`, `-l` and `-L` still say the same, so every
  existing command line works. `-legacy` is the old bare `.sync5`, the one-way sync from the
  classic server. A server name saves the config, the first time and for a new PC, and
  then listens straight away as a bare `.sync5` would (Julien: the first run is one
  command); before 5.9.19 it saved and exited. `-h`: `.SYNC5 <server> : save, listen`.
  A bare `.sync5` that meets the CLASSIC server (it answers `Listen` with a framed `Error`
  and keeps the connection) does the one-way sync on that connection - `Classic server:
  sync` on the Next, one `Unknown command` in the server's log - so every "run .sync5"
  prompt for the classic server, the app's and older apps', keeps working; an explicit
  `-listen`/`-l`/`-L` still answers `Server too old (-listen)`. The three listen spellings,
  `-send` and `-legacy` go through one `arg_is()` helper. `-h` gained the `-legacy` lines.
  Measured cost: 30 bytes for the flip and its help text, 72 for the fallback. The
  fallback falls OUT of the `Listen` block (`listenmode = 0`, the Sync3 handshake follows
  it): the first form, a `goto retryhandshake`, cost 189 - a new jump into `main()`'s far
  end ripples through zsdcc's register allocation, the 5.9.16 lesson again.
  **The flock flies Bezier curves** (`anim.c`): each sprite flies a chain of quadratic Bezier
  segments (C1 joins: the control point is on the current heading), walked by forward
  differencing - per frame per axis two 16-bit adds and a `bsra de,b`; per segment a new
  waypoint from a 16-bit xorshift and a constant acceleration. Gulls 128-frame segments,
  saucers 64, twice as quick; gulls face their heading and turn by slowing through vx = 0
  (banked, edge-on, banked mirrored: the old 4-pose turn, played by the flight), glide on
  level wings when descending, flap about 3 times a second otherwise. `anim_tick` is Z80N
  assembly now (`__naked`): the C form of the same flight cost 242 more head-page bytes.
  On MAME (shots every 2 frames, `extra/dot-mame/flock_track.py`) the old flock moved
  2.35 px a frame on average (gulls) and 2.57 (saucers), the first Bezier tuning 0.67 and
  0.72; that tuning kept the six in the middle third of the screen, so the segments were
  doubled: the shipped flight measured 0.66 (gulls) and 1.11 (saucers) on average, 1.53
  and 2.55 at the 95th percentile (old 3.69 and 4.12), over most of the screen. z88dk-ticks (`extra/dot-mame/tick_cost.py`): `anim_tick` 5,253 T a frame
  on average, 11,662 T at most (all six starting a segment), where the C flock took 10,265 T.
  Head page 1265 -> 888 bytes for `anim.c`; the main bank pays 48 bytes of flight state.
  **Turbo on board issue 4 and later:** the board block (board id 2 and up - open-ended
  so later board issues get it too, Julien; unlike flow control's closed {2,3}, so it
  includes 15, what an emulator with no 0x0F model reads) writes nextreg 0x07 = 7 -
  28 MHz with bit 2, Julien's "turbo bit enables the fastz80" - as one Z80N `nextreg`
  (10 bytes; the `writenextreg()` call was 17, the {2,3} test 12). The exit
  restores bits 1:0 as found, so turbo goes with the dot. NOT verified: MAME does not
  model the bit, and every UART `TIMEOUT` counts loop passes, so a faster CPU makes each
  one shorter in wall-clock terms.
  Layout: main bank ends `0xBE1D` (483 bytes of stack; 5.9.18 on the old compiler `0xBD74`
  / 652), head page `0x3D0F` (497 under the `0x3F00` line; was 59). Seen on MAME with the
  app's RS232 ESP emulation (`extra/dot-mame/`): connect, `ls`, a CRC-verified put; the help
  screen; a bare `.sync5 -s` against a classic server; `.sync5 127.0.0.1 -s` on a card
  with no server saved (the address saved, then seated on the listener).
- **5.9.18 (17 Nov 2026), NOT yet run on hardware:** four small things, all in the transfer
  paths. **The display goes when the next command comes:** the man stayed at the end of his
  line, arms up, under every listing that followed a transfer. `run_cmd(op)` (run.asm, called
  once from the `-listen` dispatch) hides it on any command but the idle poll and a `crc`
  (`K`) - clients ask for that one right after a put, and the put is still what the screen is
  about. **A put the server cancels ends at that frame:** a framed `Error` numbered
  `packetno ^ 0x80` is the server cancelling (ZX-Next-Unite 9.7.73's Cancel button; ZX Next
  Remote 1.14.0 sends the same on BREAK). Six rounds of it ended the put anyway; now the first
  one does - part-file deleted, the abduction, `F` to the server. **A get the server cancels
  ends at that block:** `send_block` answers 2 for a reply starting with `A` (the server's
  `Abort` in place of `Ok`) and `send_block_rt` stops instead of burning its twelve retries;
  the `B` still follows. Any other reply is "send it again", as before. **A get's `N` block
  carries the file's size:** its four length bytes were always zero ("length unknown"); they
  are the size now, little-endian like every other count a `-listen` reply carries, which is
  what gives the PC a per-file percentage for a download. Seen on MAME against the app's own
  worker: a put then an `ls` (display gone), a put and a get each cancelled part-way (ended
  within the abduction's second and a half, nothing left on either side, the session carried
  on with an `ls`).
- **5.9.17 (17 Nov 2026), NOT yet run on hardware:** the transfer paths, three things.
  **No half file:** a put that does not finish - BREAK, a link that died, a server that gave
  up - used to leave what it had written on the card under the file's own name. `transfer()`
  now deletes it and prints `Cleared partially transferred` / `file: <path>` (two rows: the ROM
  prints 32 columns), verbose or not. **The transfer display** (`run.asm`, part of the default
  eye-candy, so `-na` turns it off with the rest; ZX Next Remote 1.13.0's, brought over): while
  a file moves in either direction a little man runs along a line at the foot of the screen,
  the line fills green behind him, and under it stand the percentage and the rate
  (`45%  9.0K/s`). The size comes from the dot's own `fstat` for a file it serves, and for a
  put from eight hex digits after the path's NUL - what ZX Next Remote 1.13.0+ sends, and
  ZX-Next-Unite from 9.7.73 to a dot that says 5.9.17. Without a size (an older server, classic
  sync) he runs laps and the text counts kilobytes. A file that lands leaves the line full and
  him with his arms up until the next one. All of it is sprites - the line is two patterns
  stretched by the engine's X scale, the green part up to five more, the text seven whose
  patterns are redrawn from a 16-glyph font once a second - because the ROM's screen scrolls.
  **The abduction:** when the transfer is interrupted a saucer flies over him, sends down four
  rays one after the other (red, yellow, green, blue), he rises into it, and it leaves. About a
  second and a half, played to the end before the dot goes on; the server gets its `F` after it.
  Sprites 6-25 and patterns 6-22 (anim.c owns 0-5); the saucer is anim.c's. The frame waits
  give up by themselves, so a machine with interrupts off would play it too fast, not hang.
  **What moved to pay for it:** `scratch` (1280 bytes) is an absolute address in the banked
  window now, like `inbuf`, and the CRC core left the head page for the main bank. Seen on MAME
  against the app's listen worker: a put that finishes, a put with BREAK held mid-file (the
  card's folder listed afterwards: no part-file), a get the dot serves (byte-identical). The
  sprite X scale it relies on is emulated by MAME; it has not been seen on a real Next.
- **5.9.16 (14 Nov 2026), NOT yet run on hardware:** the banner gains a
  `Drives C D M` line right above the `Flow ...` line (every mode; the same
  probe `getdrives` answers with), and `-listen` refuses a command whose
  path names a drive letter that probe did not find. The refusal is one
  status block `'F'` + `DRV`, sent before any esxDOS call sees the path
  (opening a path on an unmapped letter is what crashes the dot). It covers
  `ls`, `get` (followed by its final `'B'`), `put`, `mkdir`, `rmdir`, `rm`,
  `ren` and `rcpy` (both paths), `rfsize` and `crc`; `free` takes a drive
  specifier and already fails cleanly. A path with no `X:` prefix is on the
  default drive and is never refused; A: and B: always are. The mark is
  distinct from ZX Next Remote's `OSP` (OS protection), and a server that
  knows neither reads the plain `'F'`. ZX-Next-Unite 9.7.68 names it
  ("Drive D: is not mounted on this Next"); `nextsync5.py`, the HTTP bridge
  and the .NET library report it as an ordinary failure. `-v` prints
  `bad drive` on the Next.
- **5.9.15 confirmed on a KS3 (13 Nov 2026):** `getdrives` probes D..P
  (see `-listen` above). Booted with ONE SD card, the dot answered
  `current C, drives C M` and carried on (`ls C:/DOT`, `free C` straight
  after): every unmapped letter D..P was refused cleanly by M_GETSETDRV, no
  hang. Booted with TWO cards, it answered `current C, drives C D M`. The
  default drive was C after both. Not yet seen on hardware: a `.P3D`/`.DSK`
  mounted on a letter D..P (selecting such a drive logs the disk in from
  the dotN's memory map; the stock CP/M image is `CPM-A.P3D` on A:, which
  is never probed).
- **5.9.14 confirmed on MAME (13 Oct 2026):** the flock keeps flying through a
  CRC pass (`crc_run` feeds the core in 256-byte slices with `anim_tick`
  between them). Measured through MAME's built-in `esp8266_at` card at
  `fast (2000000)`, `Flow on`: `/crc` of a 286,720-byte file answered
  `5557408B` - zlib's value - in 12.4 s (two runs, 12.5 and 12.4), a 115,200-byte
  file in 5.8 s; the user watched the birds the whole time. Note that is
  ~23 KB/s under MAME's SD emulation, below the ~30 KB/s nextsync.txt quotes
  for hardware; no 5.9.13 baseline was taken on the same setup. Those runs
  were on the first 5.9.14 build; the shipped one adds a tick right after
  each 2 KB read (one call, 5 bytes) so a slow card's read and the first
  slice can no longer add up past a frame - same bytes to the CRC core, same
  digest.
- **First-run smoke test on a fresh card:** copy `syncdev` to your card's `C:/DOT/` folder
  and run `.syncdev` from NextZXOS BASIC — it should print its
  `NextSync <version> Clauzel/Komppa` banner (the version is
  `ZX_NEXT_UNITE_DOTN_VERSION` in `zxnu_config.py`) and return cleanly. Then
  exercise a real sync against the ZX-Next-Unite server as usual.
- **`-listen` dead-link watchdog (v5.4):** if the server vanishes without its
  goodbye `Q` reaching the dot (app killed/crashed, PC asleep, wifi drop, or
  the clean-shutdown `Q` losing its race against a long transfer), the esp
  answers every send on the closed connection with `ERROR` and the dot used to
  re-poll forever — "listening" but ignoring all commands, with only BREAK as
  a way out. Since v5.4 the poll loop counts consecutive bad/empty polls and
  exits with `Connection lost - stopping` after 8 in a row (each one burns the
  full uart timeout, so that is many seconds of true silence); any good frame
  resets the count, so uart noise or a brief wifi hiccup still just re-polls.
- **Startup connect retries (also v5.4):** when the PC server isn't running
  yet, the dot retries the connection up to 3 times ~2 s apart — printing
  `Retrying connection (1/3)...` and so on — before the usual
  `Unable to connect` failure, giving the user a moment to start the classic
  sync server or the Remote Explorer. Applies to every mode (classic sync,
  `-send`, `-listen`); BREAK exits immediately, before or during the pauses.
- The UART `receive` timing was preserved but should be re-verified at 2 Mbaud
  on real hardware.
