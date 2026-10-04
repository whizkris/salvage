"""Test photos for fragmented-JPEG carving (run with Pillow: the build venv has it).

Photo-like content (gradients, shapes, grain) so they compress like real pictures, in the variants
that matter: restart markers or not, 4:2:0 or 4:4:4 colour, greyscale, progressive, and a second
photo with identical settings, used as the most deceptive filler between pieces of the first.
"""
import os
import random
import sys

from PIL import Image, ImageDraw, ImageFilter

out = sys.argv[1]
os.makedirs(out, exist_ok=True)


def scene(seed, size=(800, 600), mode="RGB"):
    rng = random.Random(seed)
    w, h = size
    img = Image.new("RGB", size)
    d = ImageDraw.Draw(img)
    for y in range(h):                                   # sky-to-ground gradient
        t = y / h
        d.line([(0, y), (w, y)], fill=(int(90 + 120 * t), int(140 + 60 * (1 - t)), int(220 - 150 * t)))
    for _ in range(40):                                  # shapes: hills, sun, objects
        x0, y0 = rng.randrange(w), rng.randrange(h)
        r = rng.randrange(10, 120)
        col = tuple(rng.randrange(256) for _ in range(3))
        (d.ellipse if rng.random() < 0.6 else d.rectangle)([x0 - r, y0 - r, x0 + r, y0 + r // 2], fill=col)
    img = img.filter(ImageFilter.GaussianBlur(1.2))
    grain = Image.effect_noise(size, 18).convert("RGB")
    img = Image.blend(img, grain, 0.08)
    return img.convert(mode)


def save(img, name, **kw):
    path = os.path.join(out, name)
    img.save(path, "JPEG", **kw)
    print(f"{name:24} {os.path.getsize(path):>8} bytes")


save(scene("a"), "dri-420.jpg", quality=90, subsampling=2, restart_marker_rows=1)
save(scene("b"), "other-dri-420.jpg", quality=90, subsampling=2, restart_marker_rows=1)
save(scene("c"), "dri-444-blocks.jpg", quality=88, subsampling=0, restart_marker_blocks=6)
save(scene("d"), "nodri-420.jpg", quality=90, subsampling=2)
save(scene("e", mode="L"), "gray-dri.jpg", quality=90, restart_marker_rows=2)
save(scene("f"), "progressive.jpg", quality=85, progressive=True)
