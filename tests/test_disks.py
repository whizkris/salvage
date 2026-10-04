"""Disk imaging on simulated failing disks: every recovered byte is compared with the truth."""
import io
import os
import random
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from salvage import cli, diskinfo, drive as dv, fakedisk, report  # noqa: E402
from salvage.imager import Imager, Reader  # noqa: E402
from salvage.rangemap import RangeMap  # noqa: E402
from salvage.workspace import BAD, CHUNKFAIL, GOOD, UNTRIED, Workspace  # noqa: E402

DISK_PHASES = ("1", "2", "trim", "3", "retry")


def image(dev, folder, phases=DISK_PHASES):
    info = diskinfo.identify(dev, log=lambda *a: None)
    ws = Workspace(folder, info)
    r = Reader(dev, ws, report_every=0)
    r.retry_wait = 0
    try:
        with redirect_stdout(io.StringIO()):
            Imager(r).run(phases)
    except BaseException:
        ws.close()
        raise
    ws.save()
    return ws


def bad_set(ws):
    return {a + i for a, b in ws.runs(BAD) for i in range(b - a + 1)}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)      # cleanups run last-in first-out: after any ws.close below

    def folder(self, name):
        return os.path.join(self.tmp.name, name)

    def assertImageExact(self, ws, dev):
        bs = dev.sector_size
        img = ws.get_user(0, dev.sectors())
        dead = dev.expected["dead"]
        for i in range(dev.sectors()):
            want = bytes(bs) if i in dead else dev.truth[i * bs:(i + 1) * bs]
            self.assertEqual(img[i * bs:(i + 1) * bs], want, f"sector {i}")


class TestRangeMap(unittest.TestCase):
    def test_matches_a_bytearray(self):
        rng = random.Random(3)
        for _ in range(200):
            n = rng.randint(1, 50)
            m, ref = RangeMap(n), bytearray(n)
            for _ in range(60):
                a = rng.randint(0, n)
                b = rng.randint(a, n)
                st = rng.randint(0, 3)
                if rng.random() < 0.3:
                    only = rng.randint(0, 3)
                    m.set_range(a, b, st, only)
                    ref[a:b] = ref[a:b].replace(bytes([only]), bytes([st]))
                else:
                    m[a:b] = bytes([st]) * (b - a)
                    ref[a:b] = bytes([st]) * (b - a)
                self.assertEqual(m[0:n], bytes(ref))
                for s in range(4):
                    self.assertEqual(m.count(s), ref.count(s))
                    lo = rng.randint(0, n)
                    self.assertEqual(m.find(bytes([s]), lo), ref.find(bytes([s]), lo))
            self.assertTrue(all(x != y for x, y in zip(m.states, m.states[1:])), "neighbouring runs not merged")

    def test_two_terabyte_disk_stays_small(self):
        n = 2 * 10 ** 12 // 512
        m = RangeMap(n)
        m.set_range(0, n // 2, GOOD)
        for k in range(1000):
            m[k * 1_000_003] = BAD
        self.assertLess(len(m.starts), 2100)
        self.assertEqual(m.count(BAD), 1000)
        text = m.to_mapfile(512)
        back = RangeMap.from_mapfile(text, n, 512)
        self.assertEqual(back.starts, m.starts)
        self.assertEqual(back.states, m.states)

    def test_mapfile_is_ddrescue_format(self):
        m = RangeMap(8)
        m[2:4] = bytes([BAD, BAD])
        m[6] = CHUNKFAIL
        lines = [l for l in m.to_mapfile(512).splitlines() if not l.startswith("#")]
        self.assertEqual(lines[1:], ["0x00000000  0x00000400  ?", "0x00000400  0x00000400  -",
                                     "0x00000800  0x00000400  ?", "0x00000C00  0x00000200  *",
                                     "0x00000E00  0x00000200  ?"])


class TestIdentify(Base):
    def test_usb_stick(self):
        info = diskinfo.identify(fakedisk.usb_stick(), log=lambda *a: None)
        self.assertEqual(info.scheme, "MBR")
        (p,) = info.partitions
        self.assertEqual((p.fs, p.label, p.start), ("FAT32", "HOLIDAY", 2048 * 512))
        self.assertIn("USB", info.media_name)

    def test_ssd_gpt_4k(self):
        info = diskinfo.identify(fakedisk.ssd_gpt(), log=lambda *a: None)
        self.assertEqual(info.scheme, "GPT")
        self.assertEqual(info.block_size, 4096)
        self.assertEqual([p.fs for p in info.partitions], ["FAT32", None, "NTFS", "BitLocker"])
        self.assertEqual(info.partitions[2].start, 768 * 4096)
        notes = " ".join(info.notes)
        self.assertIn("recovery key", notes)
        self.assertIn("TRIM", notes)

    def test_card_without_partition_table(self):
        info = diskinfo.identify(fakedisk.sd_card(), log=lambda *a: None)
        self.assertEqual(info.scheme, "none")
        self.assertEqual(info.partitions[0].fs, "exFAT")
        self.assertEqual(info.media_name.split(",")[0], "memory card")

    def test_unreadable_start(self):
        d = fakedisk.usb_stick()
        d.dead |= set(range(0, 8))
        info = diskinfo.identify(d, log=lambda *a: None)
        self.assertTrue(any("unreadable" in n for n in info.notes))
        # the partition table is unreadable, but the partition is found again by its boot sector
        self.assertEqual(info.scheme, "found")
        self.assertEqual([(p.start, p.fs, p.label) for p in info.partitions], [(2048 * 512, "FAT32", "HOLIDAY")])


class TestImaging(Base):
    def test_every_sample_byte_exact(self):
        for name, make in fakedisk.DISK_SAMPLES.items():
            with self.subTest(name):
                d = make()
                ws = image(d, self.folder(name))
                self.assertEqual(bad_set(ws), d.expected["dead"])
                self.assertNotIn(UNTRIED, ws.map)
                self.assertNotIn(CHUNKFAIL, ws.map)
                self.assertImageExact(ws, d)
                self.assertEqual(os.path.getsize(ws.p("disk.img")), d.size)
                ws.close()

    def test_weak_sectors_need_the_retry(self):
        d = fakedisk.usb_stick()
        ws = image(d, self.folder("noretry"), phases=("1", "2", "trim", "3"))
        self.assertTrue(d.expected["weak"] & bad_set(ws), "weak sectors should fail the first passes")
        ws.close()
        ws = image(d, self.folder("noretry"), phases=("retry",))
        self.assertEqual(bad_set(ws), d.expected["dead"])
        ws.close()

    def test_trim_saves_reads(self):
        """A 300-sector bad patch inside a 1 MiB chunk: trimming reads the good edges a sector at a
        time, and only the bad middle is scraped."""
        d = fakedisk.usb_stick()
        ws = image(d, self.folder("trim"), phases=("1", "2", "trim"))
        self.addCleanup(ws.close)
        left = ws.map.count(CHUNKFAIL)
        self.assertLess(left, 300, "trim should leave only the inside of bad patches")
        self.assertEqual(ws.map[15999], GOOD)
        self.assertEqual(ws.map[16300], GOOD)


class TestRobustness(Base):
    def test_resume_after_the_disk_vanishes(self):
        folder = self.folder("resume")
        d = fakedisk.usb_stick()
        d.drop_after, d.drop_count = 5, 999
        with self.assertRaises(dv.DriveLost):
            image(d, folder)
        ws = Workspace(folder)
        self.assertGreater(ws.map.count(GOOD), 0)
        self.assertTrue(bad_set(ws) <= d.expected["dead"], "a vanished disk must never mark sectors bad")
        ws.close()
        d2 = fakedisk.usb_stick()
        ws = image(d2, folder)
        self.assertEqual(bad_set(ws), d2.expected["dead"])
        self.assertImageExact(ws, d2)
        ws.close()

    def test_refuses_another_disk(self):
        folder = self.folder("mix")
        image(fakedisk.usb_stick(), folder).close()
        with self.assertRaises(SystemExit):
            image(fakedisk.sd_card(), folder)

    def test_refuses_too_small_destination(self):
        info = diskinfo.identify(fakedisk.usb_stick(), log=lambda *a: None)
        info.size = 10 ** 18
        with self.assertRaises(SystemExit):
            cli.check_destination(info, self.folder("small"))

    def test_report_names_partition_and_ranges(self):
        d = fakedisk.usb_stick()
        ws = image(d, self.folder("rep"))
        text = report.build(ws, [])
        self.assertIn("305 sectors", text)
        self.assertIn("FAT32 'HOLIDAY'", text)
        self.assertIn("300 sectors", text)
        ws.close()


class TestCli(Base):
    def run_cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(list(args))
        return code, out.getvalue()

    def test_rescue_status_extract_on_a_sample(self):
        folder = self.folder("cli")
        code, out = self.run_cli("rescue", "sim:sd-card", folder, "--simulate-fast")
        self.assertEqual(code, 0)
        self.assertIn("DISK RECOVERY REPORT", out)
        self.assertTrue(os.path.exists(os.path.join(folder, "recovered", "REPORT.txt")))
        code, out = self.run_cli("status", folder)
        self.assertIn("exFAT", out)
        code, out = self.run_cli("extract", folder)
        self.assertIn("40 sectors", out)

    def test_disc_samples_still_route_to_the_disc_engine(self):
        code, out = self.run_cli("identify", "sim:audio-cd")
        self.assertIn("Audio CD", out)

    def test_image_file_as_source(self):
        path = self.folder("src.img")
        d = fakedisk.usb_stick()
        with open(path, "wb") as f:
            f.write(d.truth)
        code, out = self.run_cli("rescue", path, self.folder("fromfile"), "--simulate-fast")
        self.assertEqual(code, 0)
        self.assertIn("Every sector was read", out)
        with open(os.path.join(self.folder("fromfile"), "disk.img"), "rb") as f:
            self.assertEqual(f.read(), bytes(d.truth))


if __name__ == "__main__":
    unittest.main()


class TestBigImage(unittest.TestCase):
    """A copy file for a big disk must be created instantly and take no space until sectors are read
    (found on a real 123 GB USB stick: truncate() wrote zeros for minutes before copying anything)."""

    def test_100_gb_image_is_instant_and_sparse(self):
        import time
        from salvage.diskinfo import DiskInfo
        from salvage.disc import Track
        info = DiskInfo()
        info.block_size, info.sectors = 512, 100 * 10 ** 9 // 512
        info.size = info.sectors * 512
        info.tracks = [Track(1, 0, info.sectors, False, "cooked")]
        with tempfile.TemporaryDirectory() as d:
            ws = Workspace(os.path.join(d, "big"), info)
            t = time.time()
            ws.put_user(info.sectors - 1, b"z" * 512)          # the very last sector
            ws.put_user(0, b"a" * 512)
            ws.close()
            self.assertLess(time.time() - t, 5)
            path = os.path.join(d, "big", "disk.img")
            self.assertEqual(os.path.getsize(path), info.size)
            if os.name == "nt":
                import ctypes
                hi = ctypes.c_ulong(0)
                lo = ctypes.windll.kernel32.GetCompressedFileSizeW(path, ctypes.byref(hi))
                self.assertLess((hi.value << 32) | lo, 64 << 20, "the image should be sparse, not 100 GB of zeros")
