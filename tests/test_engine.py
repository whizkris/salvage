"""End-to-end tests on the FakeDrive: the recovered bytes are compared with the truth."""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from salvage import disc, drive as dv, extract, fake, samples  # noqa: E402
from salvage.c2 import Checker  # noqa: E402
from salvage.imager import Imager, OutOfTime, Reader  # noqa: E402
from salvage.workspace import BAD, GOOD, GOOD_RAW, UNTRIED, CHUNKFAIL, Workspace  # noqa: E402


def rescue(d, folder, drv=None, check=True, bad_sector_seconds=2.0):
    drv = drv or fake.FakeDrive(d)
    info = disc.identify(drv, log=lambda *a: None)
    ws = Workspace(folder, info)
    r = Reader(drv, ws, bad_sector_seconds=bad_sector_seconds, report_every=0)
    r.retry_wait = 0
    try:
        Imager(r).run(("1", "2", "3"))
        if check:
            Checker(r).run()
    except BaseException:
        ws.close()
        raise
    ws.save()
    return ws


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def folder(self, name):
        return os.path.join(self.dir, name)


class TestIdentify(Base):
    def test_kinds(self):
        want = {"vcd": "video-cd", "data-cd": "data-cd", "audio-cd": "audio-cd", "dvd": "video-dvd"}
        for name, kind in want.items():
            info = disc.identify(fake.FakeDrive(samples.SAMPLES[name]()), log=lambda *a: None)
            self.assertEqual(info.kind, kind, name)

    def test_vcd_methods(self):
        info = disc.identify(fake.FakeDrive(samples.video_cd()), log=lambda *a: None)
        self.assertEqual([t.method for t in info.tracks], ["cooked", "xa", "xa"])
        self.assertEqual(info.label, "NEW")


class TestVideoCD(Base):
    def setUp(self):
        super().setUp()
        self.d = samples.video_cd()
        self.ws = rescue(self.d, self.folder("vcd"))

    def tearDown(self):
        self.ws.close()
        super().tearDown()

    def test_dead_sectors_are_exactly_the_bad_ones(self):
        bad = {i for i in range(self.d.total) if self.ws.map[i] == BAD}
        self.assertEqual(bad, self.d.dead)

    def test_form2_sectors_in_filesystem_track_read_raw(self):
        for lba in range(250, 258):
            self.assertEqual(self.ws.map[lba], GOOD_RAW)

    def test_c2_settled_sectors_are_exactly_right(self):
        for lba in range(self.d.total):
            kind, truth = self.d.sector(lba)
            if kind != "xa" or self.ws.map[lba] not in (GOOD, GOOD_RAW):
                continue
            got = self.ws.get_raw(lba)
            res = self.ws.c2[lba]
            if self.ws.map[lba] == GOOD_RAW:
                continue                      # only read once, not part of the C2 tracks
            if res == 0:
                self.assertEqual(got, truth, f"sector {lba} claimed certain but differs")
            else:
                wrong = {i for i in range(dv.RAW) if got[i] != truth[i]}
                possible = self.d.gone.get(lba, set()) | self.d.flaky.get(lba, set())
                self.assertTrue(wrong <= possible, f"sector {lba}: wrong bytes outside the damage")
                self.assertGreaterEqual(res, len(self.d.gone.get(lba, ())))
                self.assertGreaterEqual(res, len(wrong))

    def test_extract(self):
        results = extract.extract_all(self.ws)
        video = results[0]["videos"]
        self.assertEqual([v["name"] for v in video], ["AVSEQ01", "AVSEQ02"])
        self.assertEqual(video[0]["stretches"], [])
        self.assertEqual(video[1]["counts"]["missing"], 6)
        s = video[1]["stretches"][0]
        self.assertTrue(7.5 < s["from"] < 8.5, s)
        files = {f["path"]: f for f in results[1]["files"]}
        self.assertIn("/CDI/CDI_VCD.APP", files)
        cdi = open(files["/CDI/CDI_VCD.APP"]["saved_as"], "rb").read()
        self.assertEqual(cdi, b"".join(fake.noise(f"cdi{l}", 2324) for l in range(250, 258)))


class TestDataCD(Base):
    def test_files_and_iso(self):
        d = samples.data_cd()
        ws = rescue(d, self.folder("data"))
        results = extract.extract_all(ws)
        files = {f["path"]: f for f in results[0]["files"]}
        for i in range(6):
            path = f"/PHOTOS/IMG_{i:04d}.JPG"
            got = open(files[path]["saved_as"], "rb").read()
            truth = fake.noise(f"img{i}", 30000 + i * 1000)
            if path == d.expected["damaged_file"]:
                (a, b), = files[path]["bad_bytes"]
                self.assertEqual(b - a, 4096)
                self.assertEqual(got[:a] + got[b:], truth[:a] + truth[b:])
                self.assertEqual(got[a:b], bytes(b - a))
            else:
                self.assertEqual(got, truth, path)
        iso = results[1]["saved_as"]
        self.assertEqual(os.path.getsize(iso), d.total * 2048)
        ws.close()


class TestAudio(Base):
    def test_wav(self):
        d = samples.audio_cd()
        ws = rescue(d, self.folder("audio"))
        res = extract.extract_audio(ws)
        t1 = res["tracks"][0]
        wav = open(t1["saved_as"], "rb").read()
        self.assertEqual(wav[44:44 + 2352], fake.noise("pcm0", 2352))
        self.assertEqual(len(wav), 44 + 600 * 2352)
        self.assertEqual(len(res["tracks"][1]["stretches"]), 1)
        ws.close()


class SlowDeadDrive(fake.FakeDrive):
    """A drive whose dead sectors take real time to fail, like a real one (6.4 s
    measured); here 5 ms, so a test can set the limit below it. Records every
    single-sector read, which is where phase 3 spends its time."""

    def __init__(self, disc):
        super().__init__(disc)
        self.singles = []

    def read_cooked(self, lba, count):
        if count == 1:
            self.singles.append(lba)
            if lba in self.disc.dead:
                time.sleep(0.005)
        return super().read_cooked(lba, count)


class TestSingleIso(Base):
    def test_iso_stored_once_in_the_work_folder(self):
        d = samples.data_cd()
        ws = rescue(d, self.folder("once"))
        # an old duplicate in recovered/ is removed, not kept
        os.makedirs(os.path.join(ws.path, "recovered"), exist_ok=True)
        with open(os.path.join(ws.path, "recovered", "disc.iso"), "wb") as f:
            f.write(b"old duplicate")
        results = extract.extract_all(ws)
        iso = [r for r in results if r["kind"] == "image"][0]["saved_as"]
        self.assertEqual(iso, os.path.join(ws.path, "disc.iso"))
        self.assertFalse(os.path.exists(os.path.join(ws.path, "recovered", "disc.iso")))
        self.assertFalse(os.path.exists(os.path.join(ws.path, "user.img")))
        self.assertEqual(os.path.getsize(iso), ws.info.sectors * 2048)
        with open(iso, "rb") as f:
            self.assertEqual(f.read(2048 * 20)[16 * 2048:17 * 2048],
                             ws.get_user(16))          # volume descriptor, in place
        ws.close()
        # reopening (resume) keeps using the same single file
        ws = Workspace(self.folder("once"))
        self.assertEqual(ws.user_name, "disc.iso")
        ws.close()

    def test_old_work_folder_user_img_becomes_disc_iso(self):
        d = samples.data_cd()
        ws = rescue(d, self.folder("old"))
        ws.close()
        os.replace(os.path.join(ws.path, "disc.iso"), os.path.join(ws.path, "user.img"))
        ws = Workspace(self.folder("old"))
        self.assertEqual(ws.user_name, "disc.iso")
        self.assertTrue(os.path.exists(os.path.join(ws.path, "disc.iso")))
        self.assertFalse(os.path.exists(os.path.join(ws.path, "user.img")))
        ws.close()


class TestBadSectorSeconds(Base):
    def test_a_slow_bad_patch_is_skipped_not_ground_through(self):
        d = samples.data_cd()
        patch = range(100, 260)                       # 160 dead sectors in a row
        d.dead.update(patch)
        drv = SlowDeadDrive(d)
        ws = rescue(d, self.folder("skip"), drv=drv, check=False, bad_sector_seconds=0.001)
        tried_in_patch = [l for l in drv.singles if l in patch]
        self.assertLess(len(tried_in_patch), 20,
                        f"phase 3 tried {len(tried_in_patch)} of the 160 dead sectors one by one")
        self.assertGreater(ws.meta.get("skipped_sectors", 0), 130)
        self.assertNotIn(CHUNKFAIL, ws.map)
        self.assertNotIn(UNTRIED, ws.map)
        # the good sectors either side of the patch still came back
        for lba in (99, 260, 261):
            self.assertEqual(ws.map[lba], GOOD, lba)
        # and --retry-bad gives every skipped sector its individual try
        drv.singles.clear()
        r = Reader(drv, ws, bad_sector_seconds=0.001, report_every=0)
        r.retry_wait = 0
        im = Imager(r)
        im.retry_skipped = True
        im.retry_bad()
        self.assertGreater(len([l for l in drv.singles if l in patch]), 130)
        self.assertNotIn("skipped_sectors", ws.meta)
        ws.close()

    def test_zero_tries_every_sector(self):
        d = samples.data_cd()
        d.dead.update(range(200, 232))
        drv = SlowDeadDrive(d)
        ws = rescue(d, self.folder("every"), drv=drv, check=False, bad_sector_seconds=0)
        self.assertEqual({i for i in range(d.total) if ws.map[i] == BAD}, d.dead)
        self.assertNotIn("skipped_sectors", ws.meta)
        ws.close()

    def test_overall_time_limit_zero_is_unlimited(self):
        d = samples.data_cd()
        drv = fake.FakeDrive(d)
        info = disc.identify(drv, log=lambda *a: None)
        ws = Workspace(self.folder("unlimited"), info)
        self.assertIsNone(Reader(drv, ws, max_minutes=0).deadline)
        self.assertIsNotNone(Reader(drv, ws, max_minutes=60).deadline)
        r = Reader(drv, ws, max_minutes=60, report_every=0)
        r.retry_wait = 0
        r.deadline = time.time() - 1       # the limit has already passed
        with self.assertRaises(OutOfTime):
            Imager(r).run(("1", "2", "3"))
        ws.close()

    def test_an_isolated_bad_sector_skips_nothing(self):
        d = samples.data_cd()                         # two dead sectors in a photo
        drv = SlowDeadDrive(d)
        ws = rescue(d, self.folder("isolated"), drv=drv, check=False, bad_sector_seconds=0.001)
        self.assertEqual({i for i in range(d.total) if ws.map[i] == BAD}, d.dead)
        self.assertNotIn("skipped_sectors", ws.meta)
        ws.close()


class TestRobustness(Base):
    def test_resume_after_drive_vanishes(self):
        d = samples.video_cd()
        folder = self.folder("resume")
        drv = fake.FakeDrive(d, drop_after=200, drop_count=999)   # dies for good after 200 reads
        with self.assertRaises(dv.DriveLost):
            rescue(d, folder, drv=drv)
        ws = Workspace(folder)
        done_before = ws.map.count(GOOD)
        self.assertGreater(done_before, 0)
        bad = {i for i in range(d.total) if ws.map[i] == BAD}
        self.assertTrue(bad <= d.dead, "a vanished drive must never mark good sectors bad")
        ws.close()
        ws = rescue(d, folder)                                     # new drive, same disc
        self.assertEqual({i for i in range(d.total) if ws.map[i] == BAD}, d.dead)
        self.assertNotIn(UNTRIED, ws.map)
        self.assertNotIn(CHUNKFAIL, ws.map)
        ws.close()

    def test_short_dropouts_are_waited_out(self):
        d = samples.data_cd()
        drv = fake.FakeDrive(d, drop_after=10, drop_count=3)
        ws = rescue(d, self.folder("drop"), drv=drv)
        self.assertEqual({i for i in range(d.total) if ws.map[i] == BAD}, d.dead)
        self.assertGreaterEqual(drv.reopened, 3)
        ws.close()

    def test_refuses_another_disc(self):
        folder = self.folder("mix")
        rescue(samples.data_cd(), folder).close()
        with self.assertRaises(SystemExit):
            rescue(samples.audio_cd(), folder)

    def test_drive_without_c2_falls_back_to_reread(self):
        d = samples.audio_cd()
        d.c2 = False
        ws = rescue(d, self.folder("noc2"))
        self.assertEqual(ws.meta["check_method"], "reread")
        flaky_seen = [l for l in d.flaky if ws.c2[l] > 0]
        self.assertTrue(flaky_seen, "re-read should notice unstable sectors")
        ws.close()


if __name__ == "__main__":
    unittest.main()
