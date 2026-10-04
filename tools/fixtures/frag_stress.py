"""Randomised fragmentation test for photo rebuilding (not part of the unit tests: it takes about a minute).

Real test photos cut on a cluster grid into 2-4 pieces with random, zero or decoy-photo gaps, for 4 cluster
sizes. Counts exact rebuilds, honest 'broken' results, and WRONG ones (claimed good but not the photo),
which must always be 0.   python tools/fixtures/frag_stress.py
"""
import os
import random
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))
from salvage import jpeg  # noqa: E402
from salvage.fs import Image  # noqa: E402

FX = os.path.join(ROOT, "tests", "fixtures", "jpeg")
tmp = os.path.join(tempfile.gettempdir(), "salvage-jpgstress.img")
other = open(os.path.join(FX, "other-dri-420.jpg"), "rb").read()
ok = bad = wrong = 0
slow = []
t0 = time.time()
for C in (4096, 32768, 512, 16384):
    for name in ("dri-420.jpg", "dri-444-blocks.jpg", "gray-dri.jpg", "nodri-420.jpg"):
        data = open(os.path.join(FX, name), "rb").read()
        rng = random.Random(name + str(C) + "v2")
        for trial in range(10):
            k = rng.choice([2, 2, 3, 4])
            if len(data) // C < k:
                continue
            cuts = sorted(rng.sample(range(1, len(data) // C + 1), k - 1))
            bounds = [0] + [c * C for c in cuts] + [len(data)]
            disk = bytearray(random.Random(trial).randbytes(4 << 20))
            pos = 65536
            for a, b in zip(bounds, bounds[1:]):
                disk[pos:pos + (b - a)] = data[a:b]
                pos += -(-(b - a) // C) * C
                gap = rng.choice(["random", "zeros", "other"])
                g = rng.randrange(1, 6) * C
                if gap == "zeros":
                    disk[pos:pos + g] = bytes(g)
                elif gap == "other":
                    disk[pos:pos + g] = (other * 8)[C:C + g]
                pos += g
            with open(tmp, "wb") as f:
                f.write(disk)
            img = Image(tmp)
            t = time.time()
            r = jpeg.analyze(img, 65536, C)
            dt = time.time() - t
            if dt > 5:
                slow.append((C, name, k, round(dt, 1)))
            got = b"".join(img.read(a, n) for a, n in r.extents)
            if r.status in ("ok", "repaired"):
                if got == data:
                    ok += 1
                else:
                    wrong += 1
                    print("WRONG (claimed good)", C, name, k, flush=True)
            else:
                bad += 1
                print("broken", C, name, k, "pieces", round(dt, 1), "s", flush=True)
            img.close()
os.remove(tmp)
print(f"{ok} rebuilt exactly, {bad} reported broken, {wrong} WRONG  ({time.time() - t0:.1f}s)")
print("slow (>5 s):", slow)
sys.exit(1 if wrong else 0)
