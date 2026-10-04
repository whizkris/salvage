"""Randomised test for PNG pieces: 8 KB and 64 KB data chunks, 2-4 pieces, random / zero / decoy-PNG gaps,
4 KB and 32 KB clusters. WRONG (claimed good but not the image) must always be 0.   python tools/fixtures/png_stress.py
"""
import os
import random
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))
from salvage import png  # noqa: E402
from salvage.fs import Image  # noqa: E402

FX = os.path.join(ROOT, "tests", "fixtures", "jpeg")
other = open(os.path.join(FX, "other-8k.png"), "rb").read()
tmp = os.path.join(tempfile.gettempdir(), "salvage-pngstress.img")
tally = {}
t0 = time.time()
for C in (4096, 32768):
    for name in ("screenshot-8k.png", "photo-64k.png"):
        data = open(os.path.join(FX, name), "rb").read()
        rng = random.Random(name + str(C))
        for trial in range(12):
            k = rng.choice([1, 2, 2, 3, 4])
            if len(data) // C < k:
                continue
            cuts = sorted(rng.sample(range(1, len(data) // C + 1), k - 1)) if k > 1 else []
            bounds = [0] + [c * C for c in cuts] + [len(data)]
            disk = bytearray(random.Random(trial).randbytes(2 << 20))
            pos = 65536
            for a, b in zip(bounds, bounds[1:]):
                disk[pos:pos + (b - a)] = data[a:b]
                pos += -(-(b - a) // C) * C
                g = rng.randrange(1, 5) * C
                kind = rng.choice(["random", "zeros", "other"])
                if kind == "zeros":
                    disk[pos:pos + g] = bytes(g)
                elif kind == "other":
                    disk[pos:pos + g] = other[C:C + g].ljust(g, b"\0")
                pos += g
            with open(tmp, "wb") as f:
                f.write(disk)
            img = Image(tmp)
            r = png.analyze(img, 65536, C)
            got = b"".join(img.read(a, n) for a, n in r.extents)
            claimed = r.status in ("ok", "repaired")
            verdict = ("exact" if got == data else "WRONG") if claimed else "incomplete"
            tally[verdict] = tally.get(verdict, 0) + 1
            if verdict != "exact":
                smallest = min(b - a for a, b in zip(bounds, bounds[1:]))
                print(verdict, C, name, k, "pieces, smallest piece", smallest, flush=True)
            img.close()
os.remove(tmp)
print(tally, f"{time.time() - t0:.1f}s")
sys.exit(1 if tally.get("WRONG") else 0)
