"""File recovery on REAL filesystem images (made by mkfs.vfat, mkfs.exfat and mkntfs; see
tools/fixtures), compared byte for byte with the manifest written when they were made."""
import csv
import gzip
import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from salvage import blockdev, cli, diskinfo, fakedisk, files  # noqa: E402
from salvage.carve import Carver  # noqa: E402
from salvage.fs import Image, open_fs  # noqa: E402

FX = os.path.join(os.path.dirname(__file__), "fixtures")
SEVEN_ZIP = r"C:\Program Files\7-Zip\7z.exe"
TMP = None


def setUpModule():
    global TMP
    TMP = tempfile.mkdtemp(prefix="salvage-fx-")
    for name in ("card-fat32", "card-exfat", "disk-mbr", "ntfs-compressed", "card-ext4", "old-ext2",
                 "mac-hfsplus", "mac-apfs"):
        with gzip.open(os.path.join(FX, name + ".img.gz"), "rb") as src, \
                open(os.path.join(TMP, name + ".img"), "wb") as dst:
            shutil.copyfileobj(src, dst)


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


def manifest(name):
    with open(os.path.join(FX, name + ".json"), encoding="utf-8") as f:
        return json.load(f)["files"]


def sha(b):
    return hashlib.sha256(b).hexdigest()


def content(img, e):
    if e.resident is not None:
        return e.resident[:e.size]
    return b"".join(img.read(o, l) if o is not None else bytes(l) for o, l in e.extents)[:e.size]


def quiet(fn, *a, **k):
    with redirect_stdout(io.StringIO()):
        return fn(*a, **k)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="salvage-t-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def info(self, path):
        dev = blockdev.FileDevice(path)
        try:
            return diskinfo.identify(dev, log=lambda *a: None)
        finally:
            dev.close()

    def report(self, folder):
        with open(os.path.join(folder, "recovered", "REPORT.txt"), encoding="utf-8") as f:
            return f.read()


class TestReaders(Base):
    """Every live file comes back exact; every deleted file comes back exact unless flagged."""

    def check(self, image, part_index, man_name, fs_name):
        path = os.path.join(TMP, image + ".img")
        info = self.info(path)
        p = next(p for p in info.partitions if p.index == part_index)
        self.assertEqual(p.fs, fs_name)
        img = Image(path)
        self.addCleanup(img.close)
        entries = [e for e in open_fs(img, p).entries() if not e.is_dir]
        truth = manifest(man_name)
        got = {}
        for e in entries:
            data = content(img, e)
            got.setdefault(sha(data), []).append(e)
            if e.deleted:
                match = [t for t in truth if t["sha256"] == sha(data)]
                if not match:
                    self.assertTrue(e.overwritten, f"{e.path} came back wrong but was not flagged overwritten")
        for t in truth:
            if t["deleted"] and t["overwritten"]:
                continue                        # allowed to be lost
            with self.subTest(t["path"]):
                self.assertIn(t["sha256"], got, f"{t['path']} not recovered exactly")
                e = got[t["sha256"]][0]
                self.assertEqual(e.deleted, t["deleted"])
                if not (fs_name == "FAT32" and t["deleted"] and "/IMG_" in t["path"]):
                    self.assertEqual(e.path, t["path"])       # FAT 8.3 deleted names lose their first letter
                else:
                    self.assertEqual(e.path[1:].replace("_MG_", "IMG_"), t["path"][1:])
        live_paths = {e.path for e in entries if not e.deleted}
        self.assertEqual(live_paths, {t["path"] for t in truth if not t["deleted"]})

    def test_fat32_card(self):
        self.check("card-fat32", 1, "card-fat32", "FAT32")

    def test_exfat_card(self):
        self.check("card-exfat", 1, "card-exfat", "exFAT")

    def test_mbr_disk_fat32_partition(self):
        self.check("disk-mbr", 1, "disk-mbr-p1", "FAT32")

    def test_mbr_disk_ntfs_partition(self):
        self.check("disk-mbr", 2, "disk-mbr-p2", "NTFS")

    def test_volume_names(self):
        img = Image(os.path.join(TMP, "disk-mbr.img"))
        self.addCleanup(img.close)
        info = self.info(img.path)
        self.assertEqual(open_fs(img, info.partitions[1]).label, "DATA")
        self.assertEqual(open_fs(img, info.partitions[0]).label, "PHOTOS")

    @unittest.skipUnless(os.path.exists(SEVEN_ZIP), "7-Zip not installed")
    def test_live_files_agree_with_7zip(self):
        path = os.path.join(TMP, "card-fat32.img")
        out = subprocess.run([SEVEN_ZIP, "l", "-slt", "-sccUTF-8", path], capture_output=True, text=True,
                             encoding="utf-8").stdout
        listed, cur = set(), {}
        for line in out.splitlines() + [""]:
            if not line.strip():
                if cur.get("Folder") == "-" and "Path" in cur and cur["Path"] != path:
                    listed.add("/" + cur["Path"].replace("\\", "/"))
                cur = {}
            elif " = " in line:
                k, v = line.split(" = ", 1)
                cur[k] = v
        img = Image(path)
        self.addCleanup(img.close)
        ours = {e.path for e in open_fs(img, self.info(path).partitions[0]).entries()
                if not e.is_dir and not e.deleted}
        self.assertEqual(ours, listed)


class TestDamage(Base):
    def rescue_with_damage(self, image, dead):
        with open(os.path.join(TMP, image + ".img"), "rb") as f:
            truth = bytearray(f.read())
        dev = fakedisk.FakeDisk(truth, 512, model="damaged copy", serial=image, bus="USB", dead=dead)
        dev.expected = {"dead": set(dead)}
        folder = os.path.join(self.tmp, "work")
        cli_open = cli.open_source
        cli.open_source = lambda spec, lock=True, say=print: ("disk", dev)
        try:
            quiet(cli.main, ["rescue", "sim:x", folder, "--simulate-fast"])
        finally:
            cli.open_source = cli_open
        return folder

    def test_file_in_bad_sectors_is_saved_with_the_loss_counted(self):
        path = os.path.join(TMP, "card-fat32.img")
        img = Image(path)
        e = next(e for e in open_fs(img, self.info(path).partitions[0]).entries() if e.path.endswith("IMG_0005.JPG"))
        img.close()
        bad_off = e.extents[0][0] + 1024
        folder = self.rescue_with_damage("card-fat32", {bad_off // 512})
        quiet(cli.main, ["files", folder])
        with open(os.path.join(folder, "recovered", "files.csv"), encoding="utf-8-sig") as f:
            rows = {r["path"]: r for r in csv.DictReader(f)}
        self.assertEqual(rows["/DCIM/100CAMERA/IMG_0005.JPG"]["lost_bytes"], "512")
        self.assertEqual(sum(int(r["lost_bytes"]) for r in rows.values()), 512)
        saved = os.path.join(folder, "recovered", rows["/DCIM/100CAMERA/IMG_0005.JPG"]["saved_as"])
        with open(saved, "rb") as f:
            data = f.read()
        self.assertEqual(data[1024:1536], bytes(512))
        report = self.report(folder)
        self.assertIn("IMG_0005.JPG  (512 of", report)

    def test_unreadable_fat_sector_falls_back_to_the_backup_fat(self):
        path = os.path.join(TMP, "card-fat32.img")
        img = Image(path)
        fs = open_fs(img, self.info(path).partitions[0])
        fat_sector = fs.fat_start // 512
        img.close()
        folder = self.rescue_with_damage("card-fat32", set(range(fat_sector, fat_sector + 4)))
        quiet(cli.main, ["files", folder])
        with open(os.path.join(folder, "recovered", "files.csv"), encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        truth = {t["path"]: t for t in manifest("card-fat32")}
        for r in rows:
            if r["source"] == "live":
                saved = os.path.join(folder, "recovered", r["saved_as"])
                with open(saved, "rb") as f:
                    self.assertEqual(sha(f.read()), truth[r["path"]]["sha256"], r["path"])
        report = self.report(folder)
        self.assertIn("replaced from its backup copy", report)


class TestCarving(Base):
    def test_wiped_filesystem_is_carved(self):
        """Boot sector and FATs zeroed (a 'quick format' gone wrong): carving still finds every photo,
        PDF and ZIP, byte-exact, with no false finds."""
        src = os.path.join(TMP, "card-fat32.img")
        path = os.path.join(self.tmp, "wiped.img")
        with open(src, "rb") as f:
            data = bytearray(f.read())
        img = Image(src)
        fs = open_fs(img, self.info(src).partitions[0])
        wipe_to = fs.data_start
        img.close()
        data[0:wipe_to] = bytes(wipe_to)
        with open(path, "wb") as f:
            f.write(data)
        info = self.info(path)
        self.assertIsNone(info.partitions[0].fs if info.partitions else None)
        img = Image(path)
        self.addCleanup(img.close)
        found = Carver(img).carve()
        want = {t["sha256"]: t["path"] for t in manifest("card-fat32")
                if t["path"].rsplit(".", 1)[-1].lower() in ("jpg", "png", "pdf", "zip")}
        got = {sha(img.read(o, l)): ext for o, l, ext, *_ in found}
        self.assertEqual(set(got), set(want), "carving missed files or found false ones")
        self.assertEqual(sorted(got.values()).count("jpg"), 10)

    def test_carving_skips_space_owned_by_files(self):
        path = os.path.join(TMP, "card-exfat.img")
        out = os.path.join(self.tmp, "out")
        img = Image(path)
        self.addCleanup(img.close)
        rec = quiet(files.run, img, self.info(path), out)
        self.assertEqual(rec.carved, [], "everything was already recovered by the filesystem")


class TestCliFiles(Base):
    def test_files_from_an_image(self):
        out = os.path.join(self.tmp, "out")
        code = quiet(cli.main, ["files", os.path.join(TMP, "disk-mbr.img"), "--out", out])
        self.assertEqual(code, 0)
        with open(os.path.join(out, "files.csv"), encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 40)
        truth = {t["sha256"] for n in ("disk-mbr-p1", "disk-mbr-p2") for t in manifest(n)}
        for r in rows:
            with open(os.path.join(out, r["saved_as"]), "rb") as f:
                self.assertIn(sha(f.read()), truth, r["saved_as"])
        self.assertTrue(os.path.isdir(os.path.join(out, "files", "P2-DATA")))
        self.assertTrue(os.path.isdir(os.path.join(out, "deleted", "P1-PHOTOS", "Trip")))

    def test_list_only_saves_nothing(self):
        out = os.path.join(self.tmp, "list")
        quiet(cli.main, ["files", os.path.join(TMP, "card-exfat.img"), "--out", out, "--list"])
        self.assertEqual(sorted(os.listdir(out)), ["FILES.txt", "files.csv"])

    def test_deleted_only(self):
        out = os.path.join(self.tmp, "del")
        quiet(cli.main, ["files", os.path.join(TMP, "card-exfat.img"), "--out", out, "--deleted-only"])
        self.assertFalse(os.path.exists(os.path.join(out, "files")))
        self.assertEqual(len(os.listdir(os.path.join(out, "deleted", "CAMERA", "DCIM", "100CAMERA"))), 2)

    def test_modified_times_are_kept(self):
        out = os.path.join(self.tmp, "mt")
        quiet(cli.main, ["files", os.path.join(TMP, "disk-mbr.img"), "--out", out, "--no-deleted",
                         "--no-carve", "--partition", "2"])
        p = os.path.join(out, "files", "P2-DATA", "Documents", "notes.txt")
        self.assertLess(abs(os.path.getmtime(p) - os.path.getmtime(os.path.join(FX, "disk-mbr-p2.json"))),
                        400 * 86400)


def wiped_copy(tmp, name, ranges):
    """A copy of a fixture image with byte ranges zeroed (a failed format, a virus, a bad write)."""
    with open(os.path.join(TMP, name + ".img"), "rb") as f:
        data = bytearray(f.read())
    for lo, hi in ranges:
        data[lo:hi] = bytes(hi - lo)
    path = os.path.join(tmp, f"{name}-wiped.img")
    with open(path, "wb") as f:
        f.write(data)
    return path


class TestCompressedNtfs(Base):
    def test_every_compressed_file_comes_back_exact(self):
        out = os.path.join(self.tmp, "out")
        quiet(cli.main, ["files", os.path.join(TMP, "ntfs-compressed.img"), "--out", out, "--no-carve"])
        with open(os.path.join(out, "files.csv"), encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        truth = {t["path"]: t for t in manifest("ntfs-compressed")}
        self.assertEqual({r["path"] for r in rows}, set(truth))
        for r in rows:
            with open(os.path.join(out, r["saved_as"]), "rb") as f:
                self.assertEqual(sha(f.read()), truth[r["path"]]["sha256"], r["path"])
        notes = {r["path"]: r["notes"] for r in rows}
        self.assertIn("decompressed", notes["/Compressed/report.txt"])
        self.assertEqual(notes["/Plain/uncompressed.txt"], "")

    def test_damaged_compressed_block_is_zeros_not_garbage(self):
        path = os.path.join(TMP, "ntfs-compressed.img")
        img = Image(path)
        fs = open_fs(img, self.info(path).partitions[0])
        e = next(e for e in fs.entries() if e.path == "/Compressed/report.txt")
        first = e.extents[0][0]
        img.close()
        damaged = wiped_copy(self.tmp, "ntfs-compressed", [(first, first + 4096)])
        img = Image(damaged)
        self.addCleanup(img.close)
        e = next(e for e in open_fs(img, self.info(damaged).partitions[0]).entries()
                 if e.path == "/Compressed/report.txt")
        data = b"".join(e.decode(img))
        self.assertEqual(len(data), e.size)
        self.assertEqual(data[65536:], content_of_truth("/Compressed/report.txt", self)[65536:],
                         "only the damaged unit may differ")


def content_of_truth(path, test):
    img = Image(os.path.join(TMP, "ntfs-compressed.img"))
    try:
        e = next(e for e in open_fs(img, test.info(img.path).partitions[0]).entries() if e.path == path)
        return b"".join(e.decode(img))
    finally:
        img.close()


class TestBackupBootSectors(Base):
    def recover(self, path, fs_name, truth_names):
        info = self.info(path)
        self.assertTrue(info.partitions, info.notes)
        out = os.path.join(self.tmp, "out-" + os.path.basename(path))
        img = Image(path)
        self.addCleanup(img.close)
        rec = quiet(files.run, img, info, out, do_carve=False)
        got = {r["path"] for r in rec.rows if r["source"] == "live"}
        want = {t["path"] for n in truth_names for t in manifest(n) if not t["deleted"]}
        self.assertEqual(got, want)
        self.assertTrue(any(p.fs == fs_name for p in info.partitions))
        self.assertTrue(any("backup" in n or "search" in n or "GPT" in n for n in info.notes), info.notes)
        return info, rec

    def test_fat32_card_with_wiped_boot_sector(self):
        info, rec = self.recover(wiped_copy(self.tmp, "card-fat32", [(0, 512)]), "FAT32", ["card-fat32"])
        self.assertEqual(info.partitions[0].boot_at, 6 * 512)
        self.assertEqual(info.label, "HOLIDAY")

    def test_exfat_card_with_wiped_boot_region(self):
        info, rec = self.recover(wiped_copy(self.tmp, "card-exfat", [(0, 12 * 512)]), "exFAT", ["card-exfat"])
        self.assertEqual(info.partitions[0].boot_at, 12 * 512)

    def test_ntfs_partition_with_wiped_boot_sector(self):
        start = 86016 * 512
        info, rec = self.recover(wiped_copy(self.tmp, "disk-mbr", [(start, start + 512)]), "NTFS",
                                 ["disk-mbr-p1", "disk-mbr-p2"])
        self.assertGreater(info.partitions[1].boot_at, 0)

    def test_lost_partition_table_is_found_again(self):
        info, rec = self.recover(wiped_copy(self.tmp, "disk-mbr", [(0, 512)]), "NTFS", ["disk-mbr-p1", "disk-mbr-p2"])
        self.assertEqual(info.scheme, "found")
        self.assertEqual([(p.start, p.fs) for p in info.partitions], [(2048 * 512, "FAT32"), (86016 * 512, "NTFS")])

    def test_gpt_disk_with_wiped_sector_zero(self):
        d = fakedisk.ssd_gpt()
        d.truth[0:512] = bytes(512)
        info = diskinfo.identify(d, log=lambda *a: None)
        self.assertEqual(info.scheme, "GPT")
        self.assertEqual([p.fs for p in info.partitions], ["FAT32", None, "NTFS", "BitLocker"])


class TestExt(Base):
    """Linux filesystems: live files exact; deleted contents only by carving (ext wipes the block list)."""

    def live_exact(self, name, fs_name, label):
        path = os.path.join(TMP, name + ".img")
        info = self.info(path)
        p = info.partitions[0]
        self.assertEqual((p.fs, p.label), (fs_name, label))
        img = Image(path)
        self.addCleanup(img.close)
        entries = [e for e in open_fs(img, p).entries() if not e.is_dir]
        truth = manifest(name)
        live = {e.path: e for e in entries if not e.deleted}
        self.assertEqual(set(live), {t["path"] for t in truth if not t["deleted"]})
        for t in truth:
            if not t["deleted"]:
                self.assertEqual(sha(content(img, live[t["path"]])), t["sha256"], t["path"])
        return img, info

    def test_ext4_live_files_exact(self):
        self.live_exact("card-ext4", "ext4", "PI-DATA")

    def test_ext2_block_maps_including_double_indirect(self):
        img, info = self.live_exact("old-ext2", "ext2/3", "OLDDISK")
        clip = next(e for e in open_fs(img, info.partitions[0]).entries() if e.path == "/Video/clip.bin")
        self.assertGreater(clip.size, (12 + 256) * 1024, "this file needs a double-indirect block")

    def test_ext4_deleted_photos_come_back_by_carving(self):
        path = os.path.join(TMP, "card-ext4.img")
        img = Image(path)
        self.addCleanup(img.close)
        rec = quiet(files.run, img, self.info(path), os.path.join(self.tmp, "o"), list_only=True)
        carved = {sha(img.read(*r["_extents"][0])) for r in rec.rows if r["source"] == "carved"}
        want = {t["sha256"] for t in manifest("card-ext4") if t["deleted"]
                and t["path"].rsplit(".", 1)[-1].lower() in ("jpg", "png", "pdf", "zip")}
        self.assertEqual(carved & want, want)

    def test_ext2_long_carved_files_are_flagged(self):
        path = os.path.join(TMP, "old-ext2.img")
        img = Image(path)
        self.addCleanup(img.close)
        rec = quiet(files.run, img, self.info(path), os.path.join(self.tmp, "o"), list_only=True)
        truth = {t["sha256"] for t in manifest("old-ext2")}
        for r in rec.rows:
            if r["source"] != "carved":
                continue
            if sha(img.read(*r["_extents"][0])) not in truth:
                self.assertIn("probably damaged", r["notes"], "a wrong carved file must carry a warning")


class TestHfsPlus(Base):
    """A Mac drive written by Linux's hfsplus driver (booted in QEMU, see tools/fixtures/make_hfs.sh)."""

    def setUp(self):
        super().setUp()
        self.path = os.path.join(TMP, "mac-hfsplus.img")
        self.img = Image(self.path)
        self.addCleanup(self.img.close)
        self.part = self.info(self.path).partitions[0]
        self.fs = open_fs(self.img, self.part)
        self.entries = [e for e in self.fs.entries() if not e.is_dir]

    def test_every_file_exact_with_mac_names(self):
        truth = {t["path"]: t for t in manifest("mac-hfsplus") if not t["deleted"]}
        got = {e.path: e for e in self.entries}
        self.assertEqual(set(got), set(truth))            # incl. the decomposed 'café' turned back into one letter
        for p, t in truth.items():
            self.assertEqual(sha(content(self.img, got[p])), t["sha256"], p)
        self.assertEqual((self.part.fs, self.fs.label), ("HFS+", "Mac Drive"))

    def test_files_in_more_than_eight_pieces_use_the_overflow_tree(self):
        for e in self.entries:
            if e.path.startswith("/Pieces/"):
                self.assertGreater(len(e.extents), 8, e.path)

    @unittest.skipUnless(os.path.exists(SEVEN_ZIP), "7-Zip not installed")
    def test_agrees_with_7zip(self):
        out = subprocess.run([SEVEN_ZIP, "l", "-slt", "-sccUTF-8", self.path], capture_output=True, text=True,
                             encoding="utf-8").stdout
        listed, cur = set(), {}
        for line in out.splitlines() + [""]:
            if not line.strip():
                if cur.get("Folder") == "-" and "Path" in cur:
                    p = cur["Path"].replace("\\", "/").split("/", 1)[1]
                    if not p.startswith("[HFS+ Private Data]"):
                        listed.add("/" + unicodedata.normalize("NFC", p))   # 7-Zip keeps Mac's decomposed form
                cur = {}
            elif " = " in line:
                k, v = line.split(" = ", 1)
                cur[k] = v
        self.assertEqual({e.path for e in self.entries}, listed)

    def test_window_folder_named_after_the_mac_volume(self):
        out = os.path.join(self.tmp, "o")
        quiet(cli.main, ["files", self.path, "--out", out, "--no-carve"])
        self.assertTrue(os.path.isdir(os.path.join(out, "files", "Mac Drive", "Pieces")))


class TestApfs(Base):
    """A modern Mac drive written by the linux-apfs-rw driver in a QEMU guest, checked clean by apfsck."""

    def open(self, path):
        img = Image(path)
        self.addCleanup(img.close)
        part = self.info(path).partitions[0]
        return img, part, open_fs(img, part)

    def test_every_file_exact(self):
        img, part, fs = self.open(os.path.join(TMP, "mac-apfs.img"))
        self.assertEqual((part.fs, fs.label), ("APFS", "Mac SSD"))
        truth = {t["path"]: t for t in manifest("mac-apfs") if not t["deleted"]}
        got = {e.path: e for e in fs.entries() if not e.is_dir}
        self.assertEqual(set(got), set(truth))
        for p, t in truth.items():
            self.assertEqual(sha(content(img, got[p])), t["sha256"], p)
        self.assertEqual(fs.notes, [])

    @unittest.skipUnless(os.path.exists(SEVEN_ZIP), "7-Zip not installed")
    def test_agrees_with_7zip(self):
        path = os.path.join(TMP, "mac-apfs.img")
        out = subprocess.run([SEVEN_ZIP, "l", "-slt", "-sccUTF-8", path], capture_output=True, text=True, encoding="utf-8").stdout
        listed, cur = set(), {}
        for line in out.splitlines() + [""]:
            if not line.strip():
                # for APFS, 7-Zip gives a Unix Mode instead of a Folder field: regular files start with '-'
                if cur.get("Mode", "").startswith("-") and "Path" in cur and cur["Path"] != path:
                    listed.add("/" + unicodedata.normalize("NFC", cur["Path"].replace("\\", "/")))
                cur = {}
            elif " = " in line:
                k, v = line.split(" = ", 1)
                cur[k] = v
        img, part, fs = self.open(path)
        self.assertEqual({e.path for e in fs.entries() if not e.is_dir}, listed)

    def test_damaged_tree_node_is_reported_not_trusted(self):
        path = os.path.join(TMP, "mac-apfs.img")
        img, part, fs = self.open(path)
        apsb = fs.volumes[0]
        vomap = fs._load_omap(struct.unpack_from("<Q", apsb, 128)[0])
        root = fs._resolve(vomap, struct.unpack_from("<Q", apsb, 136)[0], fs.xid)
        off = root * fs.bs + 200
        damaged = wiped_copy(self.tmp, "mac-apfs", [(off, off + 64)])
        img2, part2, fs2 = self.open(damaged)
        entries = fs2.entries()
        self.assertTrue(any("checksum" in n for n in fs2.notes), fs2.notes)
        truth = {t["sha256"] for t in manifest("mac-apfs")}
        for e in entries:
            if not e.is_dir:
                self.assertIn(sha(content(img2, e)), truth, f"{e.path} came back wrong instead of missing")

    def test_wiped_block_zero(self):
        path = wiped_copy(self.tmp, "mac-apfs", [(0, 4096)])
        img, part, fs = self.open(path)
        self.assertEqual(part.fs, "APFS")
        self.assertTrue(any("checkpoint" in n for n in fs.notes), fs.notes)
        self.assertEqual(len([e for e in fs.entries() if not e.is_dir]), 15)

    def test_encrypted_volume_is_explained(self):
        from salvage.fs import apfs
        path = os.path.join(TMP, "mac-apfs.img")
        img, part, fs = self.open(path)
        apsb = bytearray(fs.volumes[0])
        flags, = struct.unpack_from("<Q", apsb, 264)
        struct.pack_into("<Q", apsb, 264, flags & ~apfs.FS_UNENCRYPTED)
        struct.pack_into("<Q", apsb, 0, apfs.fletcher64(apsb))          # a valid block, not a damaged one
        oid = struct.unpack_from("<Q", fs.nx, 184)[0]
        at = fs._resolve(fs.omap, oid) * fs.bs
        with open(path, "rb") as f:
            data = bytearray(f.read())
        data[at:at + len(apsb)] = apsb
        enc = os.path.join(self.tmp, "encrypted.img")
        with open(enc, "wb") as f:
            f.write(data)
        img2, part2, fs2 = self.open(enc)
        self.assertEqual(fs2.entries(), [])
        self.assertTrue(any("encrypted" in n for n in fs2.notes), fs2.notes)


class TestNames(unittest.TestCase):
    def test_unsafe_names_are_made_safe(self):
        self.assertEqual(files.safe_part("a:b*c?.txt"), "a_b_c_.txt")
        self.assertEqual(files.safe_part(".."), "_")
        self.assertEqual(files.safe_part("CON.txt"), "_CON.txt")
        self.assertEqual(files.safe_part("trailing. "), "trailing")


if __name__ == "__main__":
    unittest.main()


class TestRenames(unittest.TestCase):
    def test_a_rename_is_not_called_overwritten(self):
        from salvage.fs import Entry
        live = Entry("/openwrt.bin", 7596969, extents=[(1048576 + 4096, 7596969)])
        old = Entry("/openwrt-old-name.bin", 7596969, deleted=True, extents=[(1048576 + 4096, 7596969)])
        old.overwritten = True
        old.notes.append("deleted: read as one contiguous piece from its first cluster")
        other = Entry("/gone.jpg", 5000, deleted=True, extents=[(1048576 + 4096, 5000)])
        other.overwritten = True                       # same clusters, different size: really overwritten
        files.mark_renames([live, old, other])
        self.assertFalse(old.overwritten)
        self.assertIn("renamed or moved: the same data is still there as /openwrt.bin", old.notes)
        self.assertTrue(other.overwritten)
