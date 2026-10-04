"""PNG images stored in pieces: each join must make a chunk's CRC-32 come out right."""
import os
import random
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from salvage import carve, png  # noqa: E402
from salvage.fs import Image  # noqa: E402

FX = os.path.join(os.path.dirname(__file__), "fixtures", "jpeg")
START = 65536


def image(name):
    with open(os.path.join(FX, name), "rb") as f:
        return f.read()


class TestPngPieces(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="salvage-png-")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def layout(self, data, c, cuts, gaps, seed=1):
        disk = bytearray(random.Random(seed).randbytes(2 << 20))
        bounds = [0] + [k * c for k in cuts] + [len(data)]
        pos = START
        for i, (a, b) in enumerate(zip(bounds, bounds[1:])):
            disk[pos:pos + (b - a)] = data[a:b]
            pos += -(-(b - a) // c) * c
            if i < len(gaps):
                disk[pos:pos + len(gaps[i])] = gaps[i]
                pos += len(gaps[i])
        path = os.path.join(self.dir, f"d{len(os.listdir(self.dir))}.img")
        with open(path, "wb") as f:
            f.write(disk)
        img = Image(path)
        self.addCleanup(img.close)
        return img

    def result(self, img, c):
        r = png.analyze(img, START, c)
        return r, b"".join(img.read(a, n) for a, n in r.extents)

    def test_whole(self):
        for name in ("screenshot-8k.png", "photo-64k.png"):
            data = image(name)
            r, got = self.result(self.layout(data, 4096, [], []), 4096)
            self.assertEqual((r.status, got), ("ok", data))

    def test_two_and_three_pieces(self):
        data = image("screenshot-8k.png")
        rnd = random.Random(5).randbytes(3 * 4096)
        for cuts, gaps in (([5], [rnd]), ([3, 12], [bytes(2 * 4096), rnd])):
            with self.subTest(cuts=cuts):
                r, got = self.result(self.layout(data, 4096, cuts, gaps), 4096)
                self.assertEqual((r.status, got, len(r.extents)), ("repaired", data, len(cuts) + 1))

    def test_decoy_image_with_the_same_chunking_in_the_gap(self):
        data, other = image("screenshot-8k.png"), image("other-8k.png")
        r, got = self.result(self.layout(data, 4096, [6], [other[4096:20480]]), 4096)
        self.assertEqual((r.status, got), ("repaired", data))

    def test_big_chunks_with_big_clusters(self):
        data = image("photo-64k.png")
        r, got = self.result(self.layout(data, 32768, [1], [random.Random(6).randbytes(2 * 32768)]), 32768)
        self.assertEqual((r.status, got), ("repaired", data))

    def test_pieces_smaller_than_a_chunk(self):
        """64 KB data chunks cut into 4-8 KB pieces: no single join can finish a chunk, so each one is proved by
        decompressing across it (and the chunk's checksum once it does end)."""
        data = image("photo-64k.png")
        r, got = self.result(self.layout(data, 4096, [2, 3, 5], [bytes(4096), random.Random(7).randbytes(8192),
                                                                   image("other-8k.png")[4096:12288]]), 4096)
        self.assertEqual((r.status, got, len(r.extents)), ("repaired", data, 4))

    def test_missing_piece_is_reported_not_faked(self):
        data = image("photo-64k.png")
        img = self.layout(data[:5 * 4096], 4096, [], [])           # everything after 20 KB is gone
        r, got = self.result(img, 4096)
        self.assertEqual(r.status, "broken")
        self.assertEqual(got, data[:len(got)], "what is kept must be the image's own bytes")

    def test_never_wrong(self):
        other = image("other-8k.png")
        rng = random.Random("png-never-wrong")
        for trial in range(12):
            name = rng.choice(["screenshot-8k.png", "photo-64k.png"])
            data, c = image(name), rng.choice([4096, 32768])
            if len(data) // c < 3:
                continue
            cuts = sorted(rng.sample(range(1, len(data) // c + 1), rng.choice([1, 2])))
            gaps = [rng.choice([bytes(c), other[c:3 * c], random.Random(trial).randbytes(2 * c)]) for _ in cuts]
            with self.subTest(trial=trial):
                r, got = self.result(self.layout(data, c, cuts, gaps, seed=trial), c)
                if r.status in ("ok", "repaired"):
                    self.assertEqual(got, data, "claimed good but wrong")
                else:
                    self.assertEqual(got, data[:len(got)])

    def test_through_the_carver(self):
        data = image("screenshot-8k.png")
        img = self.layout(data, 4096, [7], [random.Random(8).randbytes(5 * 4096)])
        found = [f for f in carve.Carver(img).carve() if f[2] == "png"]
        self.assertEqual(len(found), 1)
        off, ln, ext, extents, note = found[0]
        self.assertEqual((off, ln, len(extents)), (START, len(data), 2))
        self.assertIn("checksums", note)


if __name__ == "__main__":
    unittest.main()
