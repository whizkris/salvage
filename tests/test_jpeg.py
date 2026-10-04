"""Photos stored in pieces: real JPEGs (tools/fixtures/make_jpegs.py) cut on a cluster grid, laid out
with random data, zeros or another photo between the pieces, then checked and rebuilt."""
import csv
import io
import os
import random
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from salvage import carve, cli, jpeg  # noqa: E402
from salvage.fs import Image  # noqa: E402

FX = os.path.join(os.path.dirname(__file__), "fixtures", "jpeg")
C = 4096
START = 65536


def photo(name):
    with open(os.path.join(FX, name), "rb") as f:
        return f.read()


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="salvage-jpg-")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def disk(self, parts, size=2 << 20, seed=1):
        """parts: [(offset, bytes)] over random background data; returns an open Image."""
        data = bytearray(random.Random(seed).randbytes(size))
        for off, b in parts:
            data[off:off + len(b)] = b
        path = os.path.join(self.dir, f"disk{len(os.listdir(self.dir))}.img")
        with open(path, "wb") as f:
            f.write(data)
        img = Image(path)
        self.addCleanup(img.close)
        return img

    def split(self, data, cuts, gaps):
        """Cut `data` at cluster multiples `cuts`; put gap i (bytes) after piece i."""
        bounds = [0] + [c * C for c in cuts] + [len(data)]
        parts, pos = [], START
        for i, (a, b) in enumerate(zip(bounds, bounds[1:])):
            parts.append((pos, data[a:b]))
            pos += -(-(b - a) // C) * C
            if i < len(gaps):
                parts.append((pos, gaps[i]))
                pos += len(gaps[i])
        return parts

    def rebuilt(self, img):
        r = jpeg.analyze(img, START, C)
        return r, b"".join(img.read(a, n) for a, n in r.extents)


class TestWhole(Base):
    def test_every_photo_whole_is_ok(self):
        for name in ("dri-420.jpg", "dri-444-blocks.jpg", "gray-dri.jpg", "nodri-420.jpg"):
            with self.subTest(name):
                data = photo(name)
                r, got = self.rebuilt(self.disk([(START, data)]))
                self.assertEqual((r.status, got), ("ok", data))

    def test_progressive_is_left_unchecked(self):
        img = self.disk([(START, photo("progressive.jpg"))])
        self.assertEqual(jpeg.analyze(img, START, C).status, "unchecked")

    def test_not_a_jpeg(self):
        img = self.disk([(START, b"\xff\xd8\xff" + bytes(100))])
        self.assertIsNone(jpeg.analyze(img, START, C))


class TestPieces(Base):
    def check(self, name, cuts, gaps):
        data = photo(name)
        r, got = self.rebuilt(self.disk(self.split(data, cuts, gaps)))
        self.assertEqual(r.status, "repaired", r.note)
        self.assertEqual(got, data)
        self.assertEqual(len(r.extents), len(cuts) + 1)

    def test_two_pieces_random_gap_every_kind(self):
        rnd = random.Random(9).randbytes(5 * C)
        for name in ("dri-420.jpg", "dri-444-blocks.jpg", "gray-dri.jpg", "nodri-420.jpg"):
            with self.subTest(name):
                self.check(name, [6], [rnd])

    def test_zero_gap(self):
        self.check("dri-420.jpg", [5], [bytes(3 * C)])
        self.check("nodri-420.jpg", [5], [bytes(3 * C)])

    def test_decoy_photo_with_the_same_settings_in_the_gap(self):
        other = photo("other-dri-420.jpg")
        self.check("dri-420.jpg", [6], [other[2 * C:6 * C]])
        self.check("gray-dri.jpg", [1, 3], [bytes(3 * C), other[C:6 * C]])      # markers line up by chance here

    def test_three_and_four_pieces(self):
        rnd = random.Random(3).randbytes(4 * C)
        self.check("dri-420.jpg", [3, 9], [rnd[:2 * C], rnd[:C]])
        self.check("nodri-420.jpg", [2, 7, 11], [rnd[:3 * C], rnd[:2 * C], bytes(C)])

    def test_tiny_first_and_last_pieces(self):
        rnd = random.Random(4).randbytes(4 * C)
        self.check("gray-dri.jpg", [1], [rnd])                          # first piece: headers + 3.5 KB
        data = photo("nodri-420.jpg")
        self.check("nodri-420.jpg", [len(data) // C], [rnd])            # last piece: under one cluster

    def test_lost_second_half_is_reported_not_faked(self):
        data = photo("dri-420.jpg")
        img = self.disk([(START, data[:6 * C])])
        r, got = self.rebuilt(img)
        self.assertEqual(r.status, "broken")
        self.assertEqual(len(r.extents), 1)
        self.assertLessEqual(len(got), 6 * C)
        self.assertEqual(got, data[:len(got)], "the part that is saved must be the photo's own bytes")

    def test_never_wrong_on_random_layouts(self):
        """Seeded random layouts: each result is either the exact photo or honestly 'broken'."""
        other = photo("other-dri-420.jpg")
        rng = random.Random("never-wrong")
        for trial in range(12):
            name = rng.choice(["dri-420.jpg", "gray-dri.jpg", "dri-444-blocks.jpg", "nodri-420.jpg"])
            data = photo(name)
            k = rng.choice([2, 3])
            cuts = sorted(rng.sample(range(1, len(data) // C + 1), k - 1))
            gaps = [rng.choice([bytes(2 * C), other[C:4 * C], random.Random(trial).randbytes(3 * C)])
                    for _ in range(k - 1)]
            with self.subTest(trial=trial, name=name, cuts=cuts):
                r, got = self.rebuilt(self.disk(self.split(data, cuts, gaps), seed=trial))
                if r.status in ("ok", "repaired"):
                    self.assertEqual(got, data, "claimed good but wrong")
                else:
                    self.assertEqual(got, data[:len(got)])


class TestThroughCarving(Base):
    def test_files_command_saves_the_rebuilt_photo(self):
        data = photo("dri-420.jpg")
        img = self.disk(self.split(data, [5], [random.Random(2).randbytes(4 * C)]))
        found = carve.Carver(img).carve()
        jpgs = [f for f in found if f[2] == "jpg"]
        self.assertEqual(len(jpgs), 1)
        off, ln, ext, extents, note = jpgs[0]
        self.assertEqual((off, ln, len(extents)), (START, len(data), 2))
        self.assertIn("rebuilt from 2 pieces", note)
        out = os.path.join(self.dir, "out")
        with redirect_stdout(io.StringIO()) as text:
            cli.main(["files", img.path, "--out", out])
        with open(os.path.join(out, "files.csv"), encoding="utf-8-sig") as f:
            row = next(r for r in csv.DictReader(f) if r["saved_as"].endswith(".jpg"))
        with open(os.path.join(out, row["saved_as"]), "rb") as f:
            self.assertEqual(f.read(), data)
        self.assertIn("1 rebuilt from pieces", text.getvalue())


if __name__ == "__main__":
    unittest.main()
