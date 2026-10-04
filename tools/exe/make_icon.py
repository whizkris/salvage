"""Draw salvage's lifebuoy as a Windows icon (16-256 px). Needs Pillow (build environment only)."""
import math
import sys

from PIL import Image, ImageDraw

ORANGE, LIGHT, INK = (224, 86, 27, 255), (255, 253, 248, 255), (31, 37, 51, 255)


def lifebuoy(size):
    s = 8                                    # draw large, shrink: smooth edges
    n = size * s
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    c = n / 2
    outer, inner = n * 0.47, n * 0.25
    d.ellipse([c - outer, c - outer, c + outer, c + outer], fill=ORANGE, outline=INK, width=max(s, n // 40))
    for k in range(4):                       # four light bands, like the page's logo
        mid = 45 + 90 * k
        pts = []
        for a in range(mid - 22, mid + 23):
            r = math.radians(a)
            pts.append((c + outer * 0.98 * math.cos(r), c + outer * 0.98 * math.sin(r)))
        for a in range(mid + 22, mid - 23, -1):
            r = math.radians(a)
            pts.append((c + inner * math.cos(r), c + inner * math.sin(r)))
        d.polygon(pts, fill=LIGHT)
    d.ellipse([c - outer, c - outer, c + outer, c + outer], outline=INK, width=max(s, n // 40))
    d.ellipse([c - inner, c - inner, c + inner, c + inner], fill=(0, 0, 0, 0), outline=INK, width=max(s, n // 40))
    return img.resize((size, size), Image.LANCZOS)


if __name__ == "__main__":
    out = sys.argv[1]
    big = lifebuoy(256)
    big.save(out, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    big.save(out.rsplit(".", 1)[0] + ".png")
    print("icon written:", out)
