#!/usr/bin/env python3
"""tick_cost.py - T-states of the .sync5 flock's anim_tick, measured.

    python extra/dot-mame/tick_cost.py [anim.c]

Takes anim_tick's assembly out of anim.c (the __naked function), wraps it
in a harness with the flock's state at fixed addresses, assembles it for
the Z80N with z88dk's z80asm and runs it under z88dk-ticks -mz80n. Reports:
  plain frame    - one tick with no sprite starting a new segment;
  all retarget   - one tick with all six starting one (the worst frame);
  average        - mean over 1024 ticks from the real start state.
The harness's own instructions are measured alone and subtracted. The
counts are the Z80N's instruction timings (no memory contention, no MAME
wait states): the cost on the frame, not lines measured on a machine.
"""
import os
import re
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
Z88 = os.environ.get("Z88DK_DIR", r"C:\z88dk")
Z80ASM = os.path.join(Z88, "bin", "z88dk-z80asm.exe")
TICKS = os.path.join(Z88, "bin", "z88dk-ticks.exe")

START = [(512, 40, 48, 1), (-512, 84, 74, 10), (512, 128, 100, 19),
         (-512, 172, 126, 5), (512, 216, 152, 14), (-512, 260, 178, 23)]

HARNESS = """
    org 0
    ld   sp, 0xFF00
begin:
    ld   bc, {count}
next:
    push bc
    ld   hl, 23672          ; FRAMES: a new frame every tick
    inc  (hl)
mark:
{call}
    pop  bc
    dec  bc
    ld   a, b
    or   c
    jr   nz, next
done:
    halt

{tick}

_fly:
{fly}
_fly_i:      defb 0
_fly_sh:     defb 0
_g_rnd:      defw 0x5A3D
_last_frame: defb 0
_g_anim_on:  defb 1
"""


def tick_asm(src):
    body = re.search(r"void anim_tick\(void\) __naked\s*\{\s*__asm(.*?)__endasm;", src, re.S)
    if not body:
        sys.exit("anim_tick's __asm block not found")
    return "_anim_tick:\n" + body.group(1)


def fly_data(seg_override=None):
    rows = []
    for vx, x, y, seg in START:
        s = seg if seg_override is None else seg_override
        rows.append(f"    defw 0, {vx & 0xFFFF}, {x << 6}, 0, 0, {y << 6}\n    defb {s}")
    return "\n".join(rows)


def run(tick, count, seg_override=None, call=True):
    with tempfile.TemporaryDirectory() as d:
        asm = os.path.join(d, "h.asm")
        with open(asm, "w") as f:
            f.write(HARNESS.format(count=count, tick=tick,
                                   call="    call _anim_tick" if call else "    nop",
                                   fly=fly_data(seg_override)))
        subprocess.run([Z80ASM, "-mz80n", "-b", "-m", asm], check=True, cwd=d)
        binf = os.path.join(d, "h.bin")
        sym = open(os.path.join(d, "h.map")).read()
        start = re.search(r"^begin\s*=\s*\$([0-9A-F]+)", sym, re.M).group(1)
        end = re.search(r"^done\s*=\s*\$([0-9A-F]+)", sym, re.M).group(1)
        out = subprocess.run([TICKS, "-mz80n", "-start", start, "-end", end, binf],
                             capture_output=True, text=True).stdout
        return int(re.search(r"(\d+)", out).group(1))


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        REPO, "nextsync", "sync", "z88dk", "anim.c")
    tick = tick_asm(open(path, encoding="utf-8").read())
    base1 = run(tick, 1, call=False)
    plain = run(tick, 1, seg_override=100) - base1
    worst = run(tick, 1, seg_override=1) - base1
    avg = (run(tick, 1024) - run(tick, 1024, call=False)) / 1024
    print(f"plain frame  : {plain} T")
    print(f"all retarget : {worst} T")
    print(f"average      : {avg:.0f} T over 1024 ticks")
    print("a 28 MHz frame (50 Hz) is about 560,000 T")


if __name__ == "__main__":
    main()
