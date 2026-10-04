"""Phone pulls against a simulated phone: every copied byte is compared with the phone's."""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from salvage import cli, fakephone, phone  # noqa: E402


def quiet(fn, *a, **k):
    with redirect_stdout(io.StringIO()):
        return fn(*a, **k)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="salvage-ph-")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def pull(self, ph, only=None, verify=False, extras=True):
        p = phone.PhonePull(ph, self.dir, log=lambda *a: None, patience=1, verify=verify)
        p.load(phone.device_info(ph))
        result = p.run(only)
        if extras:
            p.extras()
        return p, result

    def local(self, p, rel):
        return os.path.join(self.dir, p.local_rel(rel))

    def assertAllCopied(self, p, ph, skip=()):
        for rel, (data, mtime) in ph.files.items():
            if rel in skip:
                continue
            path = self.local(p, rel)
            with open(path, "rb") as f:
                self.assertEqual(f.read(), data, rel)
            self.assertEqual(int(os.path.getmtime(path)), mtime, f"{rel}: modified time not kept")
            self.assertEqual(p.state["files"][rel]["status"], "ok")


class TestPull(Base):
    def test_everything_comes_back_exact(self):
        ph = fakephone.sample_phone()
        p, result = self.pull(ph)
        self.assertEqual(result, "done")
        self.assertAllCopied(p, ph)

    def test_recently_deleted_photo_gets_its_name_back(self):
        ph = fakephone.sample_phone()
        p, _ = self.pull(ph)
        self.assertTrue(os.path.exists(os.path.join(self.dir, "recently-deleted", "DCIM", "Camera",
                                                    "IMG_20260815_090000.jpg")))
        self.assertEqual(p.state["files"]["DCIM/Camera/.trashed-1792592000-IMG_20260815_090000.jpg"]["category"],
                         "deleted")

    def test_names_windows_refuses_are_made_safe(self):
        ph = fakephone.sample_phone()
        p, _ = self.pull(ph)
        self.assertTrue(os.path.exists(os.path.join(self.dir, "storage", "Documents", "Meeting 10_30.txt")))

    def test_order_is_most_precious_first(self):
        order = [phone.category(r) for r in ("DCIM/Camera/.trashed-1-a.jpg", "DCIM/Camera/a.jpg",
                                             "Pictures/x.png", "Android/media/com.whatsapp/WhatsApp/Media/a.jpg",
                                             "Download/a.pdf", "Recordings/a.m4a", "Movies/a.mp4", "foo/bar")]
        self.assertEqual(order, phone.CATEGORY_NAMES)

    def test_second_run_copies_only_whats_new(self):
        ph = fakephone.sample_phone()
        self.pull(ph, extras=False)
        before = ph.pulls
        ph.files["DCIM/Camera/IMG_new.jpg"] = (b"\xff\xd8new", 1790009999)
        p, _ = self.pull(ph, extras=False)
        self.assertEqual(ph.pulls - before, 1)
        self.assertAllCopied(p, ph)

    def test_only_one_category(self):
        ph = fakephone.sample_phone()
        p, _ = self.pull(ph, only={"camera"}, extras=False)
        cats = {v["category"] for v in p.state["files"].values()}
        self.assertEqual(cats, {"camera"})
        self.assertFalse(os.path.exists(os.path.join(self.dir, "storage", "Download")))


class TestRobustness(Base):
    def test_phone_drops_off_and_comes_back(self):
        ph = fakephone.sample_phone(drop_after=5)
        p, result = self.pull(ph)
        self.assertEqual(result, "done")
        self.assertGreaterEqual(ph.waits, 1)
        self.assertAllCopied(p, ph)

    def test_phone_gone_for_good_then_resumed(self):
        ph = fakephone.sample_phone(drop_after=5, back_after_wait=False)
        with self.assertRaises(phone.DeviceGone):
            self.pull(ph)
        with open(os.path.join(self.dir, "phone.json"), encoding="utf-8") as f:
            state = json.load(f)
        for rel, v in state["files"].items():                     # nothing claimed that is not on disk
            if v["status"] == "ok":
                with open(os.path.join(self.dir, v["local"]), "rb") as f:
                    self.assertEqual(f.read(), ph.files[rel][0])
        ph2 = fakephone.sample_phone()
        p, result = self.pull(ph2)
        self.assertEqual(result, "done")
        self.assertAllCopied(p, ph2)

    def test_short_copy_is_caught(self):
        bad = "Download/ticket.pdf"
        ph = fakephone.sample_phone(corrupt={bad})
        p, _ = self.pull(ph, extras=False)
        self.assertEqual(p.state["files"][bad]["status"], "failed")
        self.assertIn("ticket.pdf", phone.report(p.state))
        self.assertAllCopied(p, ph, skip={bad})

    def test_verify_catches_same_size_corruption(self):
        bad = "Recordings/Call recording 1.m4a"
        ph = fakephone.sample_phone(flip={bad})
        p, _ = self.pull(ph, extras=False)
        self.assertEqual(p.state["files"][bad]["status"], "ok", "a size check alone cannot see this")
        shutil.rmtree(self.dir)
        os.makedirs(self.dir)
        ph = fakephone.sample_phone(flip={bad})
        p, _ = self.pull(ph, verify=True, extras=False)
        self.assertEqual(p.state["files"][bad]["status"], "failed")
        self.assertIn("MD5", p.state["files"][bad]["note"])
        self.assertAllCopied(p, ph, skip={bad})

    def test_refuses_another_phone_in_the_same_folder(self):
        self.pull(fakephone.sample_phone(), extras=False)
        with self.assertRaises(SystemExit):
            self.pull(fakephone.sample_phone(serial="OTHERPHONE"), extras=False)


class TestPhoneData(Base):
    def test_contacts_calls_and_refused_messages(self):
        ph = fakephone.sample_phone()
        p, _ = self.pull(ph)
        ex = p.state["extras"]
        self.assertEqual(ex["contacts"], {"status": "ok", "count": 2})
        self.assertEqual(ex["messages"], {"status": "denied"})
        self.assertEqual(ex["calls"]["count"], 2)
        with open(os.path.join(self.dir, "phone-data", "contacts.vcf"), encoding="utf-8") as f:
            vcf = f.read()
        self.assertIn("FN:Dev, the plumber", vcf)
        self.assertIn("EMAIL:dev@example.com", vcf)
        self.assertIn("does not let adb read them", phone.report(p.state))

    def test_messages_when_allowed(self):
        ph = fakephone.sample_phone(sms_allowed=True)
        p, _ = self.pull(ph)
        with open(os.path.join(self.dir, "phone-data", "messages.csv"), encoding="utf-8-sig") as f:
            text = f.read()
        self.assertIn("Running late, 10 min", text)
        self.assertIn("received", text)

    def test_values_with_commas_parse(self):
        rows = phone.parse_rows("Row: 0 name=Dev, the plumber, number=+91 1, date=5\nRow: 1 name=NULL, number=2, "
                                "date=6", ["name", "number", "date"])
        self.assertEqual(rows, [{"name": "Dev, the plumber", "number": "+91 1", "date": "5"},
                                {"name": "", "number": "2", "date": "6"}])


class TestCli(Base):
    def test_cli_on_the_simulated_phone(self):
        code = quiet(cli.main, ["phone", self.dir, "--serial", "sim:phone"])
        self.assertEqual(code, 0)
        with open(os.path.join(self.dir, "REPORT.txt"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn("PHONE RECOVERY REPORT", text)
        self.assertIn("22 files", text)


if __name__ == "__main__":
    unittest.main()


class TestCustomRomName(unittest.TestCase):
    def test_vendor_name_is_used_when_the_rom_hides_it(self):
        """Found on a real Lenovo K9 running a Treble GSI: the standard fields are empty, the system ones name
        the ROM, the vendor partition has the real phone."""
        ph = fakephone.sample_phone()
        ph.props = {"ro.product.system.manufacturer": "unknown", "ro.product.system.model": "Phh-Treble with GApps",
                    "ro.vendor.product.manufacturer": "Lenovo", "ro.vendor.product.model": "Lenovo L38043",
                    "ro.build.version.release": "10"}
        info = phone.device_info(ph)
        self.assertEqual((info["manufacturer"], info["model"]), ("Lenovo", "L38043"))
        self.assertEqual(phone.phone_name(ph), "Lenovo L38043")
