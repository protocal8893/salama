"""Generate placeholder manga pages: black-and-white panels, speech bubbles, screentone and hatching.
Deterministic (seeded), so every machine gets the same files. Usage: python gen_pages.py OUT_DIR COUNT"""
import random, sys
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter

W, H = 1080, 1560

def tone(draw, box, step, rng):
    x0, y0, x1, y1 = box
    for y in range(int(y0), int(y1), step):
        off = (y // step) % 2 * (step // 2)
        for x in range(int(x0) + off, int(x1), step):
            r = rng.choice((1, 2))
            draw.ellipse((x - r, y - r, x + r, y + r), fill=0)

def hatch(draw, box, rng):
    x0, y0, x1, y1 = box
    gap = rng.randint(6, 14)
    for i in range(int(x0 - (y1 - y0)), int(x1), gap):
        draw.line((i, y1, i + (y1 - y0), y0), fill=0, width=1)

def figure(draw, box, rng):
    x0, y0, x1, y1 = box
    cx = rng.uniform(x0 + 0.3 * (x1 - x0), x0 + 0.7 * (x1 - x0))
    s = min(x1 - x0, y1 - y0) * rng.uniform(0.25, 0.45)
    hy = y1 - s * 2.2
    draw.ellipse((cx - s * .45, hy - s * .55, cx + s * .45, hy + s * .55), outline=0, width=4, fill=255)
    draw.polygon([(cx - s * .7, y1), (cx - s * .5, hy + s * .6), (cx + s * .5, hy + s * .6), (cx + s * .7, y1)], outline=0, fill=255, width=4)
    for k in range(rng.randint(5, 12)):  # hair strokes
        a = rng.uniform(-1, 1)
        draw.line((cx + a * s * .5, hy - s * .5, cx + a * s * .9, hy - s * rng.uniform(.6, 1.1)), fill=0, width=3)

def bubble(draw, box, rng, n):
    x0, y0, x1, y1 = box
    bw, bh = (x1 - x0) * rng.uniform(.3, .5), (y1 - y0) * rng.uniform(.18, .3)
    bx, by = rng.uniform(x0 + 10, x1 - bw - 10), rng.uniform(y0 + 10, y0 + (y1 - y0) * .4)
    draw.ellipse((bx, by, bx + bw, by + bh), fill=255, outline=0, width=3)
    for i in range(rng.randint(2, 4)):  # "text" lines
        ly = by + bh * (.3 + i * .15)
        if ly > by + bh * .8: break
        draw.line((bx + bw * .25, ly, bx + bw * rng.uniform(.55, .75), ly), fill=90, width=5)

def page(i: int) -> Image.Image:
    rng = random.Random(i)
    img = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(img)
    m = 50
    rows = rng.choice((3, 3, 4, 2))
    ys = sorted([m] + [m + (H - 2 * m) * (k / rows + rng.uniform(-.04, .04)) for k in range(1, rows)] + [H - m])
    for r in range(rows):
        cols = rng.choice((1, 2, 2, 3))
        xs = sorted([m] + [m + (W - 2 * m) * (k / cols + rng.uniform(-.06, .06)) for k in range(1, cols)] + [W - m])
        for c in range(cols):
            box = (int(xs[c]) + 8, int(ys[r]) + 8, int(xs[c + 1]) - 8, int(ys[r + 1]) - 8)
            sub = Image.new("L", (box[2] - box[0], box[3] - box[1]), 255)
            sd = ImageDraw.Draw(sub)
            local = (0, 0, sub.width, sub.height)
            kind = rng.random()
            if kind < .35: tone(sd, local, rng.choice((8, 10, 12)), rng)
            elif kind < .6: hatch(sd, local, rng)
            figure(sd, local, rng)
            if rng.random() < .7: bubble(sd, local, rng, i)
            img.paste(sub, box[:2])
            d.rectangle(box, outline=0, width=5)
    img = img.filter(ImageFilter.GaussianBlur(0.6))
    noise = Image.effect_noise((W, H), 18)
    return Image.blend(img, noise, 0.08)

if __name__ == "__main__":
    out = Path(sys.argv[1]); out.mkdir(parents=True, exist_ok=True)
    n = int(sys.argv[2])
    for i in range(n):
        p = out / f"p{i:04d}.jpg"
        if not p.exists():
            page(i).save(p, quality=88)
