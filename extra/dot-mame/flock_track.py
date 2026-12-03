#!/usr/bin/env python3
"""flock_track.py - measure the .sync5 flock's motion from MAME shots.

    python extra/dot-mame/flock_track.py <snap folder> [--gif out.gif] [--frames-per-shot N]

Finds the gulls (pink, 255/146/255) and the saucers (their cyan dome,
0/255/255) in each shot of run_dot_mame.py, follows each one from shot to
shot by nearest centre, and reports per sprite kind:
  step   - how far a sprite moves between two shots, in Next pixels
           (the shots are 720 wide for 360 pixels, so x is halved);
  change - how much that step changes from one shot pair to the next,
           i.e. how abruptly the speed or heading changes (the old flock
           reversed a saucer in one frame; a smooth flight keeps this small).
--gif writes the shots as an animated GIF (2x smaller, one frame per shot).
"""
import argparse
import glob
import math
import os

from PIL import Image

PINK = (255, 146, 255)
CYAN = (0, 255, 255)


def blobs(im, colour):
    w, h = im.size
    px = im.load()
    seen = set()
    out = []
    for y in range(h):
        for x in range(w):
            if (x, y) in seen or px[x, y] != colour:
                continue
            stack, pts = [(x, y)], []
            seen.add((x, y))
            while stack:
                cx, cy = stack.pop()
                pts.append((cx, cy))
                for nx in range(cx - 3, cx + 4):        # sprites have gaps
                    for ny in range(cy - 3, cy + 4):
                        if 0 <= nx < w and 0 <= ny < h and (nx, ny) not in seen \
                                and px[nx, ny] == colour:
                            seen.add((nx, ny))
                            stack.append((nx, ny))
            if len(pts) >= 4:
                out.append((sum(p[0] for p in pts) / len(pts) / 2.0,
                            sum(p[1] for p in pts) / len(pts)))
    return out


def track(frames):
    """frames: list of centre lists. Returns per-shot steps of followed objects."""
    steps, changes = [], []
    prev, prev_step = frames[0], {}
    for cur in frames[1:]:
        step_now = {}
        for i, p in enumerate(prev):
            if not cur:
                break
            j = min(range(len(cur)), key=lambda k: math.dist(p, cur[k]))
            d = (cur[j][0] - p[0], cur[j][1] - p[1])
            if math.hypot(*d) > 40:          # lost it (left the screen, overlap)
                continue
            step_now[j] = d
            steps.append(math.hypot(*d))
            if i in prev_step:
                o = prev_step[i]
                changes.append(math.hypot(d[0] - o[0], d[1] - o[1]))
        prev, prev_step = cur, step_now
    return steps, changes


def summary(name, values):
    if not values:
        return f"{name}: none"
    v = sorted(values)
    return (f"{name}: mean {sum(v) / len(v):.2f}  95% {v[int(len(v) * .95)]:.2f}"
            f"  max {v[-1]:.2f}  ({len(v)} samples)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("snap")
    ap.add_argument("--gif")
    ap.add_argument("--frames-per-shot", type=int, default=2)
    a = ap.parse_args()
    files = sorted(glob.glob(os.path.join(a.snap, "*.png")))
    ims = [Image.open(f).convert("RGB") for f in files]
    for colour, kind in ((PINK, "gulls"), (CYAN, "saucers")):
        frames = [blobs(im, colour) for im in ims]
        steps, changes = track(frames)
        n = a.frames_per_shot
        print(f"{kind}: {len(files)} shots, {n} frames apart")
        print("  " + summary("step per frame  ", [s / n for s in steps]))
        print("  " + summary("change per shot ", changes))
    if a.gif:
        small = [im.resize((im.width // 2, im.height)) for im in ims]
        small[0].save(a.gif, save_all=True, append_images=small[1:],
                      duration=20 * a.frames_per_shot, loop=0)
        print("wrote", a.gif)


if __name__ == "__main__":
    main()
