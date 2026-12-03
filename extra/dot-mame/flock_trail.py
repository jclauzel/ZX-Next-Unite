#!/usr/bin/env python3
"""flock_trail.py - one picture of the flock's paths from MAME shots.

    python extra/dot-mame/flock_trail.py <snap folder> <out.png> [--from N] [--count N] [--step N]

Paints every gull (pink) and saucer (cyan dome, grey body) pixel of shots
--from .. --from + --count (every --step-th shot) onto the first of them,
so each sprite's path shows as a trail.
"""
import argparse
import glob
import os

from PIL import Image

SPRITE = {(255, 146, 255), (0, 255, 255), (182, 182, 182)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("snap")
    ap.add_argument("out")
    ap.add_argument("--from", dest="start", type=int, default=0)
    ap.add_argument("--count", type=int, default=200)
    ap.add_argument("--step", type=int, default=3)
    a = ap.parse_args()
    files = sorted(glob.glob(os.path.join(a.snap, "*.png")))[a.start:a.start + a.count:a.step]
    base = Image.open(files[0]).convert("RGB")
    bp = base.load()
    for f in files[1:]:
        im = Image.open(f).convert("RGB")
        px = im.load()
        for y in range(im.height):
            for x in range(im.width):
                if px[x, y] in SPRITE:
                    bp[x, y] = px[x, y]
    base.save(a.out)
    print("wrote", a.out, "from", len(files), "shots")


if __name__ == "__main__":
    main()
