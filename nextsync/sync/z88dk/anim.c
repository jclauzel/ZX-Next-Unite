// anim.c - optional "-anim" / "-a" eye-candy for the .sync5 dotN.
//
// Hardware sprites (Pink Floyd's gulls + Clive's saucers) drift across the
// screen while syncing. This is DELIBERATELY register/port-only: the Next
// sprite engine has its own pattern + attribute RAM reached solely through the
// I/O ports (0x303B / 0x005B / 0x0057), completely independent of the CPU
// memory map - so nothing here can disturb the dot's own memory or corrupt the
// timing-critical UART transfer. It only ever runs when -anim/-a is passed, and
// nextsync.c only ticks it at *safe points* - between commands, between the
// acked packets of a transfer, between the 2 KB chunks of an rcpy - never
// mid-packet (the link is idle at every one of those moments, so a ~100 us
// sprite update cannot lose UART bytes). anim_tick self-limits to one step
// per video frame via the ROM's 50 Hz FRAMES counter, so the busiest loop
// pays a ~microsecond early-out and the flock still moves at wall-clock
// speed. (A real IM2 interrupt was considered and rejected: the vector table
// + ISR would have to live in memory that stays mapped at every instant an
// interrupt can fire, and both dot homes fail that - the head page is paged
// away by every esxDOS call and by the print driver, and the main bank has
// only a few hundred bytes of stack headroom to donate.)
//
// Layer 2 colour-scroll was deliberately left out of this first cut: writing
// Layer 2 pixels needs careful MMU bank juggling (the dot keeps live data in
// low RAM) and wants hardware testing, whereas sprites carry none of that risk.
//
// The art stays simple (8bpp 16x16, default sprite palette) and the colours
// easy to tweak once seen on real hardware.
//
// BYTE BUDGET: this file's code and const data are placed in the primary 8 KB
// dot page (~5 KB of which sits unused after the crt+clib) instead of the
// main bank, whose free space doubles as the C stack (only ~0.5 KB left
// between __BSS_END and REGISTER_SP). zsdcc has no per-file section control
// (#pragma codeseg and --codeseg are silently ignored), so build_dotn.ps1
// compiles this file to asm, retargets its sections at code_dot/rodata_dot —
// the dotn memory model's head-page sections reserved for user dot content,
// placed after the crt+clib chains — and links the patched anim_head.asm
// (see zproject.lst). Only the few bytes of sprite state below stay in
// main-bank bss. Everything here is callable from the main bank - both pages
// are always mapped while the dot runs.

#include <arch/zxn.h>

#define N_SPR   6           // 3 gulls (patterns 0-2, 4-5) + 3 saucers (pattern 3)
#define TRANSP  0xE3        // default sprite transparency index (nextreg 0x4B)
#define PINK    0xF3        // 3-3-2 default palette: R7 G4 B3  (Pink Floyd's bird)
#define GREY    0xB6        // R5 G5 B2  (saucer body)
#define CYAN    0x1F        // R0 G7 B3  (saucer dome)

// 16x16 1bpp masks, authored so the shape is visible right here in the source
// (bit15 = leftmost pixel). Expanded to 8bpp at upload time.
//
// The gull has THREE wing poses - up, level, down - uploaded to pattern slots
// 0/1/2. anim_tick() cycles each bird through up->level->down->level so the
// wings flap; a per-bird phase keeps them out of lockstep. The saucer sits in
// slot 3. Slots 4 (wings banked) and 5 (edge-on sliver) are the turn tween:
// birds fly either way and occasionally flip heading with a smooth 4-pose
// turn - banked, edge-on, banked again on the new heading (the hardware X
// mirror flips slot 4), then wings level (see turn_pat in anim_tick).
static const unsigned short gull_up[16] = {    // wings raised (tips high)
    0b0000000000000000,
    0b0000000000000000,
    0b0110000000000110,
    0b0011000000001100,
    0b0001100000011000,
    0b0000110000110000,
    0b0000011001100000,
    0b0000001111000000,
    0b0000000110000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000
};
static const unsigned short gull_level[16] = { // wings spread flat
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b1100000000000011,
    0b0111111111111110,
    0b0000011111100000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000
};
static const unsigned short gull_down[16] = {  // wings drooped (tips low)
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000110000000,
    0b0000011001100000,
    0b0000110000110000,
    0b0001100000011000,
    0b0011000000001100,
    0b0110000000000110,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000
};
static const unsigned short gull_bank[16] = {  // mid-turn: wings banked, tail
    0b0000000000000000,                        // trailing left of the heading
    0b0000000000000000,                        // (X-mirrored for the other way)
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0011000000000000,
    0b0001100000000000,
    0b0000110011100000,
    0b0000011111000000,
    0b0000001110000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000
};
static const unsigned short gull_edge[16] = {  // mid-turn: edge-on sliver
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000110000000,
    0b0000000110000000,
    0b0000001111000000,
    0b0000000110000000,
    0b0000000110000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000
};
static const unsigned short ufo_mask[16] = {
    0b0000000000000000,
    0b0000000000000000,
    0b0000001111000000,
    0b0000011111100000,
    0b0001111111111000,
    0b0111111111111110,
    0b1111111111111111,
    0b0111111111111110,
    0b0001100110011000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000,
    0b0000000000000000
};

// EVERY piece of state below carries an EXPLICIT initializer on purpose
// (5.7.3): initialized statics are DATA, and main-bank data sits LOW —
// thousands of bytes below the C stack — while uninitialized statics
// land in bss, whose TAIL is the run-stack's territory (REGISTER_SP is
// $C000 and the stack grows DOWN into it). The 5.7.2 hardware round
// proved how thin that territory is: ~60 bytes of new code shifted the
// whole bss block up until this state sat 98 bytes under SP, every real
// call chain — each esxDOS call of a transfer — stomped the sprite
// positions, and the -anim flock turned to incoherent static while
// everything else kept working (5.7.1 had the same state a
// hardware-proven-safe 208 bytes down). The head page is NOT an
// alternative home: its top is the crt's own load/exit-stack territory
// (DOTN_REGISTER_SP, $4000 down). build_dotn.ps1 now guards the map's
// __BSS_END against REGISTER_SP so a too-thin layout can never ship
// again.
//
// THE FLIGHT (5.9.19): each sprite flies a chain of quadratic Bezier
// segments. A segment starts where the sprite is (P0), with its control
// point on the current heading (P1 = P0 + v*N/2), so every join is smooth:
// speed and direction never change in one frame. At the start of a segment
// the sprite picks a waypoint, aims a target velocity vt at it, and blends
// its velocity to vt over the segment's N frames at a constant
// acceleration. That is exactly the Bezier from P0 through P1 to
// P0 + (v + vt)*N/2, walked by forward differencing: two adds per axis per
// frame, no multiply, no table. Gulls: N = 128 frames, vt = 1/128 of the
// way to the waypoint per frame in x and half that in y, so they climb
// and dive gently (0.6 pixel a frame on average, 2.5 at most, in the
// flight simulation). Saucers: N = 64 and twice as quick (1.2 on average,
// about 5 at most), so they dart off, slow and hang. A sprite covers
// about half the way to each waypoint before it picks the next: with
// 64/32-frame segments it covered a quarter and the six stayed bunched in
// the middle third of the screen (seen on MAME).
// (Until 5.9.18 every sprite slid at a fixed 1 to 4 pixels a frame, bobbed
// on a 32-frame triangle wave and turned on a timer.)
// Units: position 1/64 pixel (sprite coordinates, x 0..319, y 0..255),
// velocity and acceleration 1/1024 pixel per frame (per frame^2).
// The field order is anim_tick's: fly_step walks one axis as a, v, p.
typedef struct {
    int ax, vx, x;          // x axis: acceleration, velocity, position
    int ay, vy, y;          // y axis
    unsigned char seg;      // frames left in this segment
} fly_t;                    // 13 bytes: anim_tick steps by 13
// The start: spread across the screen, cruising both ways at half a pixel
// a frame, each choosing its first waypoint at a different frame (seg).
// Initialized DATA, so anim_begin needs no setup code.
static fly_t fly[N_SPR] = {
    { 0,  512,  40 << 6, 0, 0,  48 << 6,  1 },
    { 0, -512,  84 << 6, 0, 0,  74 << 6, 10 },
    { 0,  512, 128 << 6, 0, 0, 100 << 6, 19 },
    { 0, -512, 172 << 6, 0, 0, 126 << 6,  5 },
    { 0,  512, 216 << 6, 0, 0, 152 << 6, 14 },
    { 0, -512, 260 << 6, 0, 0, 178 << 6, 23 }
};
static unsigned char fly_i = 0;         // the sprite anim_tick is on
static unsigned char fly_sh = 0;        // its segment length, log2 N
static unsigned int  g_rnd = 1;         // xorshift state, never 0
static unsigned char last_frame = 0;    // FRAMES value of the last real tick
static unsigned char saved_r15 = 0;
static unsigned char g_anim_on = 0;

// FRAMES (sysvar 23672): incremented at 50 Hz by the ROM's IM1 interrupt
// handler, which keeps running the whole time the dot works - a plain RAM
// read at $5C78 (bank 5, always mapped), safe from anywhere.
#define FRAMES_LO  (*((unsigned char *)23672))

// Expand a 16x16 mask into the current sprite pattern slot (256 bytes). Rows
// 0-3 use colour2 (dome / wingtip), the rest colour1 (body).
static void upload_pattern(unsigned char slot, const unsigned short *mask,
                           unsigned char color1, unsigned char color2)
{
    unsigned char y, x;
    IO_SPRITE_SLOT = slot;
    for (y = 0; y < 16; y++)
    {
        unsigned short row = mask[y];
        unsigned char c = (y < 4) ? color2 : color1;
        for (x = 0; x < 16; x++)
        {
            IO_SPRITE_PATTERN = (row & 0x8000) ? c : TRANSP;
            row = (unsigned short)(row << 1);
        }
    }
}

static const unsigned short *const pat_mask[6] = {
    gull_up, gull_level, gull_down,   // gull wing poses -> slots 0/1/2
    ufo_mask,                         // saucer -> slot 3 (cyan dome, grey body)
    gull_bank, gull_edge              // turn poses -> slots 4/5
};

void anim_begin(void)
{
    unsigned char i;

    saved_r15 = ZXN_READ_REG(REG_SPRITE_LAYER_SYSTEM);
    ZXN_WRITE_REG(REG_SPRITE_LAYER_SYSTEM,
                  (unsigned char)(saved_r15 | RSLS_SPRITES_VISIBLE
                                            | RSLS_SPRITES_OVER_BORDER));

    for (i = 0; i < 6; i++)
        upload_pattern(i, pat_mask[i],
                       (unsigned char)(i == 3 ? GREY : PINK),
                       (unsigned char)(i == 3 ? CYAN : PINK));

    // The waypoints differ from run to run; xorshift must not start at 0.
    g_rnd = *((unsigned int *)23672) | 1;
    g_anim_on = 1;          // the first tick places the sprites
}

// One step of the flight for all six sprites, then their attributes.
// Z80N assembly: the C version of the same flight cost 242 more head-page
// bytes than the old straight-line flock, and the head page had 59 left.
// Rate limit: at most one step per video frame, however often the safe
// points come round. Call sites can therefore sit in per-chunk /
// per-packet loops for free - a repeat call inside the same frame is a
// ~microsecond early-out, and the flight keeps wall-clock speed whether
// ticks arrive at 60/s or 6000/s.
// Gull poses: facing follows the heading (X mirror when vx < 0). Turning
// round means slowing through vx = 0, where the bird shows its edge
// (|vx| under 1/8 px a frame) with banked wings either side of it (under
// 1/4), the hardware mirror flipping slot 4 - the old 4-pose turn, now
// played by the flight itself. Descending faster than 1/8 px a frame it
// glides on level wings; otherwise it flaps up, level, down, level about
// three times a second, each bird a quarter-beat apart.
void anim_tick(void) __naked
{
    __asm
    ld   a, (_g_anim_on)
    or   a
    ret  z
    ld   a, (23672)             ; FRAMES
    ld   hl, _last_frame
    cp   (hl)
    ret  z
    ld   (hl), a
    push ix
    ld   ix, _fly
    xor  a
fly_next:
    ld   (_fly_i), a
    dec  (ix+12)                ; seg
    call z, fly_aim
    push ix
    pop  hl
    call fly_step               ; x: v += a, p += v/16
    call fly_step               ; y
    ld   a, (_fly_i)
    ld   bc, 0x303B
    out  (c), a                 ; sprite slot i (resets the attribute index)
    ld   b, 6
    ld   e, (ix+4)
    ld   d, (ix+5)
    bsra de, b                  ; x in pixels
    ld   a, e
    out  (0x57), a              ; attr0: x lsb
    push de
    ld   e, (ix+10)
    ld   d, (ix+11)
    bsra de, b                  ; y in pixels
    ld   a, e
    out  (0x57), a              ; attr1: y
    pop  de                     ; d bit 0 = x msb
    ld   h, 0                   ; mirror bit
    ld   a, (_fly_i)
    cp   3
    ld   a, 3                   ; saucer pattern
    jr   nc, fly_put
    ld   a, (ix+2)
    rla
    ld   a, (ix+3)
    rla                         ; vx / 128
    or   a
    jp   p, fly_right
    ld   h, 8                   ; heading left: X mirror
    cpl
fly_right:
    ld   l, a
    or   a
    ld   a, 5                   ; edge-on
    jr   z, fly_put
    ld   a, l
    cp   2
    ld   a, 4                   ; banked
    jr   c, fly_put
    ld   a, (ix+8)
    rla
    ld   a, (ix+9)
    rla                         ; vy / 128
    dec  a
    cp   127
    ld   a, 1                   ; descending: glide, wings level
    jr   c, fly_put
    ld   a, (_fly_i)
    ld   l, a
    ld   a, (23672)
    rrca
    rrca
    add  a, l
    and  3
    cp   3                      ; up 0, level 1, down 2, level (3 -> 1)
    jr   nz, fly_put
    ld   a, 1
fly_put:
    or   0x80
    ld   l, a
    ld   a, d
    and  1
    or   h
    out  (0x57), a              ; attr2: x msb + mirror
    ld   a, l
    out  (0x57), a              ; attr3: visible + pattern
    ld   de, 13
    add  ix, de
    ld   a, (_fly_i)
    inc  a
    cp   6
    jp   c, fly_next
    pop  ix
    ret

; HL -> one axis (a, v, p). v += a; p += v >> 4. HL ends on the next axis.
fly_step:
    ld   e, (hl)
    inc  hl
    ld   d, (hl)
    inc  hl
    ld   a, (hl)
    add  a, e
    ld   (hl), a
    ld   e, a
    inc  hl
    ld   a, (hl)
    adc  a, d
    ld   (hl), a
    ld   d, a
    inc  hl
    ld   b, 4
    bsra de, b
    ld   a, (hl)
    add  a, e
    ld   (hl), a
    inc  hl
    ld   a, (hl)
    adc  a, d
    ld   (hl), a
    inc  hl
    ret

; A new segment for the sprite at IX: a waypoint, then each axis
; acceleration a = (vt - v) >> sh, and seg = 1 << sh frames.
fly_aim:
    ld   a, (_fly_i)
    cp   3
    ld   a, 6
    adc  a, 0                   ; sh: 7 for a gull, 6 for a saucer
    ld   (_fly_sh), a
    ld   b, a
    ld   de, 1
    bsla de, b
    ld   (ix+12), e
    call fly_rnd
    ld   e, a
    ld   d, 0
    add  de, 40                 ; waypoint x: 40..295
    ld   a, (_fly_sh)
    sub  4                      ; vt = distance >> 3 (gull) or >> 2
    call fly_axis
    call fly_rnd
    ld   e, a
    srl  a
    srl  a
    neg
    add  a, e
    add  a, 24                  ; waypoint y: 24..216
    ld   e, a
    ld   d, 0
    ld   a, (_fly_sh)
    sub  3                      ; y: half the x rate
    push ix
    ld   bc, 6
    add  ix, bc
    call fly_axis
    pop  ix
    ret

; IX -> one axis (a, v, p); DE = waypoint in pixels; A = the vt shift.
fly_axis:
    push af
    ld   b, 6
    bsla de, b                  ; waypoint, 1/64 px
    ld   l, (ix+4)
    ld   h, (ix+5)
    ex   de, hl
    or   a
    sbc  hl, de                 ; distance = waypoint - p
    ex   de, hl
    pop  af
    ld   b, a
    bsra de, b                  ; vt
    ex   de, hl
    ld   e, (ix+2)
    ld   d, (ix+3)
    or   a
    sbc  hl, de                 ; vt - v
    ex   de, hl
    ld   a, (_fly_sh)
    ld   b, a
    bsra de, b
    ld   (ix+0), e
    ld   (ix+1), d
    ret

; A random byte in A: the 16-bit xorshift (7,9,8) in John Metcalf form,
; period 65535. (An 8-bit LCG was tried first: in the flight simulation
; it gave only 44 different x waypoints.)
fly_rnd:
    ld   hl, (_g_rnd)
    ld   a, h
    rra
    ld   a, l
    rra
    xor  h
    ld   h, a
    ld   a, l
    rra
    ld   a, h
    rra
    xor  l
    ld   l, a
    xor  h
    ld   h, a
    ld   (_g_rnd), hl
    ret
    __endasm;
}

void anim_end(void)
{
    unsigned char i, j;
    if (!g_anim_on) return;

    // Hide our sprites (visible bit cleared) so nothing lingers, then restore
    // the original sprite/layers register.
    for (i = 0; i < N_SPR; i++)
    {
        IO_SPRITE_SLOT = i;
        for (j = 0; j < 4; j++)
            IO_SPRITE_ATTRIBUTE = 0;   // attr3 bit7 = 0 -> not visible
    }
    ZXN_WRITE_REG(REG_SPRITE_LAYER_SYSTEM, saved_r15);
    g_anim_on = 0;
}

// --- console spinner: the -v trace's busy cursor (v5.3) ---------------------
//
// While a long copy/transfer runs chunk by chunk, its trace line stays open
// ("f-> name") and the main bank calls spin(1) between chunks to twirl a
// | / - \ glyph in the character cell AT the ROM print position. This is the
// one kind of "output" the head page CAN host, because it never goes near the
// print driver (which pages the ROM over this very page): it writes the 8
// pixel bytes straight into the ULA display file at DF_CC (sysvar 23684, the
// print position's screen address, maintained by the driver), which lives at
// $4000-$57FF and is always mapped. The glyphs are private 8x8 art: the ROM
// font under CHARS (23606) is NOT readable from a dot - it points into
// $3C00-$3FFF, which is this dot page itself while we run. Attributes are
// left alone (the cell keeps the line's paper/ink). spin(0) blanks the
// cell; both ways are -v gated like the trace they decorate, re-read DF_CC
// every call (so they follow the cursor wherever the last print left it),
// and the twirl is frame-locked so a fast SD card doesn't blur it.

extern char g_verbose;   // the -v flag (nextsync.c); spinner is part of -v

// The pose art (6 rows per pose; the blank top/bottom rows are written by
// spin() itself) lives in nextsync.c so it lands in MAIN-BANK rodata: the
// head page is packed to the byte, and reading main-bank data from head-page
// code is always safe - both stay mapped while the dot runs.
extern const unsigned char spin_glyphs[30];

// Explicit initializers: same story as the flock state above — DATA sits
// low in the main bank, top-of-bss is run-stack territory.
static unsigned char spin_phase = 0; // BYTE OFFSET of the pose (0/6/12/18)
static unsigned char spin_frame = 0; // FRAMES value of the last pose change

// spin(1): advance one pose (frame-locked); spin(0): blank the cell.
// One function, not three - every head-page byte is precious here.
void spin(unsigned char go)
{
    unsigned char *cell = *(unsigned char **)23684;   // DF_CC
    const unsigned char *g;
    unsigned char i;

    if (!g_verbose) return;
    if (go)
    {
        unsigned char fr = FRAMES_LO;
        if (fr == spin_frame) return;              // one pose per frame
        spin_frame = fr;
        spin_phase += 6;                           // next pose (offsets 0/6/12/18)
        if (spin_phase >= 24) spin_phase = 0;
        g = spin_glyphs + spin_phase;
    }
    else
        g = spin_glyphs + 24;                      // the blank pose
    // Only draw when DF_CC really is the top row of a display-file cell
    // (bits 8-10 clear, below the attribute file at $5800). At the exact
    // moment a print ends on the screen's last cell the ROM can leave DF_CC
    // just past the display file, and +256 row strides from there would hit
    // the attribute file and then sysvars - skip the pose instead.
    if (((unsigned short)cell & 0x0700) || (unsigned short)cell >= 0x5800)
        return;
    *cell = 0;                                     // blank top row
    for (i = 0; i < 6; i++)
    {
        cell += 0x100;                             // rows sit 256 bytes apart
        *cell = g[i];
    }
    cell += 0x100;
    *cell = 0;                                     // blank bottom row
}
