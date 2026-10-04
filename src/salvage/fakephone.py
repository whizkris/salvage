"""A pretend Android phone behind a fake adb, for tests and demos (`salvage phone --serial sim:phone`).

It answers the same shell commands salvage sends (getprop, df, find/stat, content query, md5sum)
and copies files like `adb pull -a`. It can drop off the bus mid-copy, refuse to hand over text
messages (as recent Android versions do), keep app folders unreadable, and hold file names that
Windows does not allow.
"""
import hashlib
import os
import random
import shlex

from .phone import ROOT, Adb, DeviceGone

CONTACTS = [("1", "Asha Rao", "vnd.android.cursor.item/name", "Asha Rao", ""),
            ("1", "Asha Rao", "vnd.android.cursor.item/phone_v2", "+91 98450 00001", "2"),
            ("2", "Dev, the plumber", "vnd.android.cursor.item/phone_v2", "+91 98450 00002", "2"),
            ("2", "Dev, the plumber", "vnd.android.cursor.item/email_v2", "dev@example.com", "1")]
CALLS = [("+91 98450 00001", "Asha Rao", "1790000000000", "65", "1"),
         ("+91 98450 00002", "Dev, the plumber", "1790000100000", "0", "3")]


class FakePhone(Adb):
    def __init__(self, files, serial="SIM0PHONE1", drop_after=None, back_after_wait=True, sms_allowed=False,
                 corrupt=(), flip=()):
        super().__init__("fake-adb", serial)
        self.files = dict(files)            # path below /sdcard/ -> (bytes, mtime)
        self.denied = ["Android/data/com.bank.app", "Android/obb/com.game"]
        self.pulls = 0
        self.drop_after = drop_after
        self.back_after_wait = back_after_wait
        self.online = True
        self.sms_allowed = sms_allowed
        self.corrupt = set(corrupt)        # copied one byte short (a flaky cable)
        self.flip = set(flip)              # copied with one byte changed, same size (only MD5 can tell)
        self.waits = 0
        self.props = {"ro.product.manufacturer": "Google", "ro.product.model": "Pixel Sim",
                      "ro.build.version.release": "15", "ro.build.version.sdk": "35",
                      "ro.build.version.security_patch": "2026-09-05"}

    def devices(self):
        return [(self.serial, "device" if self.online else "offline",
                 {"model": "Pixel_Sim", "device": "sim", "transport_id": "1"})]

    def _gate(self):
        if not self.online:
            raise DeviceGone("error: device offline")

    def wait(self, seconds):
        self.waits += 1
        if self.back_after_wait:
            self.online = True
        return self.online

    def shell(self, cmd, timeout=600):
        self._gate()
        if cmd.split()[0] == "getprop":
            if len(cmd.split()) > 1:
                return 0, self.props.get(cmd.split()[1], "") + "\n"
            return 0, "".join(f"[{k}]: [{v}]\n" for k, v in self.props.items())
        if cmd.startswith("df "):
            used = sum(len(d) for d, _ in self.files.values())
            return 0, f"/dev/fuse 120000000 {used // 1024} 100000000 1% /storage/emulated\n"
        if cmd.startswith("find ") and "-type f" in cmd:
            return 0, "".join(f"{len(d)} {m} {ROOT}{p}\n" for p, (d, m) in sorted(self.files.items()))
        if cmd.startswith("find ") and "-readable" in cmd:
            return 0, "".join(f"{ROOT}{d}\n" for d in self.denied)
        if cmd.startswith("content query"):
            uri = cmd.split("--uri ")[1].split()[0]
            keys = cmd.split("--projection ")[1].split(":")
            if uri == "content://sms" and not self.sms_allowed:
                return 1, "Error while accessing provider:sms\njava.lang.SecurityException: Permission Denial\n"
            rows = {"content://com.android.contacts/data": CONTACTS, "content://call_log/calls": CALLS,
                    "content://sms": [("+91 98450 00001", "1790000200000", "1", "1", "Running late, 10 min")]}[uri]
            return 0, "".join(f"Row: {i} " + ", ".join(f"{k}={v or 'NULL'}" for k, v in zip(keys, r)) + "\n"
                              for i, r in enumerate(rows))
        if cmd.startswith("md5sum "):
            out = []
            for path in shlex.split(cmd)[1:]:
                rel = path[len(ROOT):]
                if rel in self.files:
                    out.append(f"{hashlib.md5(self.files[rel][0]).hexdigest()}  {path}")
            return 0, "\n".join(out) + "\n"
        return 127, f"/system/bin/sh: {cmd.split()[0]}: not found\n"

    def pull(self, remotes, local):
        self._gate()
        msgs = []
        ok = True
        for remote in remotes:
            self.pulls += 1
            if self.drop_after is not None and self.pulls > self.drop_after:
                self.online = False
                self.drop_after = None
                raise DeviceGone("adb: error: failed to read copy response: device offline")
            rel = remote[len(ROOT):]
            data, mtime = self.files[rel]
            name = rel.rsplit("/", 1)[-1]
            dest = os.path.join(local, name) if len(remotes) > 1 or os.path.isdir(local) else local
            if any(c in os.path.basename(dest) for c in ':*?"<>|'):     # what Windows refuses
                msgs.append(f"adb: error: cannot create '{dest}': Invalid argument")
                ok = False
                continue
            if rel in self.corrupt:
                data = data[:-1]
            elif rel in self.flip:
                data = data[:100] + bytes([data[100] ^ 1]) + data[101:]
            with open(dest, "wb") as f:
                f.write(data)
            os.utime(dest, (mtime, mtime))
        return ok, "\n".join(msgs) or f"{len(remotes)} files pulled"


def sample_phone(**kw):
    rng = random.Random("phone")
    t = 1790000000
    files = {}
    for i in range(12):
        files[f"DCIM/Camera/IMG_202609{i + 1:02d}_101010.jpg"] = (b"\xff\xd8\xff\xe0" + rng.randbytes(20000 + i * 500),
                                                                   t + i * 3600)
    files["DCIM/Camera/.trashed-1792592000-IMG_20260815_090000.jpg"] = (b"\xff\xd8\xff\xe1" + rng.randbytes(18000), t - 99999)
    files["DCIM/.thumbnails/1717.jpg"] = (b"\xff\xd8\xff\xe0" + rng.randbytes(3000), t)
    files["Pictures/Screenshots/Screenshot_20260901-101500.png"] = (b"\x89PNG" + rng.randbytes(40000), t)
    for i in range(3):
        files[f"Android/media/com.whatsapp/WhatsApp/Media/WhatsApp Images/IMG-20260901-WA000{i}.jpg"] = (
            b"\xff\xd8\xff\xe0" + rng.randbytes(9000), t + i)
    files["Documents/Meeting 10:30.txt"] = (b"agenda\n" * 50, t)
    files["Download/ticket.pdf"] = (b"%PDF-1.4\n" + rng.randbytes(5000), t)
    files["Recordings/Call recording 1.m4a"] = (rng.randbytes(60000), t)
    files["Alarms/.nomedia"] = (b"", t)
    return FakePhone(files, **kw)
