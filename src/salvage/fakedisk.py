"""Pretend failing disks for tests and demos (`salvage rescue sim:usb-stick ...`).

Behaviour imitated (what failing hard disks, USB sticks and cards actually do):
  * a dead sector fails with error 23 (CRC) or 1117 (I/O device error), and so does
    any multi-sector read that touches it
  * a weak sector fails a few times, then reads correctly
  * the device can vanish mid-run (USB cable, card reader) with "not ready" errors
Every sample is generated from a seed: no real data, known damage, exact truth.
"""
import random
import struct
import uuid

from . import winapi as w
from .drive import Drive


class FakeDisk(Drive):
    def __init__(self, truth, sector_size=512, model="Salvage FakeDisk", serial="FAKE0001", bus="USB",
                 removable=True, ssd=None, trim=None, dead=(), weak=None, drop_after=None, drop_count=0,
                 dead_error=w.ERROR_CRC):
        assert len(truth) % sector_size == 0
        self.truth = truth
        self.sector_size = sector_size
        self.size = len(truth)
        self.model = model
        self.name = "sim"
        self.props = {"model": model, "serial": serial, "bus": bus, "removable": removable,
                      "ssd": ssd, "trim": trim}
        self.dead = set(dead)
        self.weak = dict(weak or {})          # lba -> failures left before it reads
        self.drop_after, self.drop_count = drop_after, drop_count
        self.dead_error = dead_error
        self.reads = 0
        self.reopened = 0

    def sectors(self):
        return self.size // self.sector_size

    def reopen(self):
        self.reopened += 1

    def read_cooked(self, lba, count):
        self.reads += 1
        if self.drop_after is not None and self.reads > self.drop_after and self.drop_count > 0:
            self.drop_count -= 1
            return None, 21                                   # ERROR_NOT_READY
        if lba < 0 or count <= 0 or lba + count > self.sectors():
            return None, w.ERROR_INVALID_PARAMETER
        span = range(lba, lba + count)
        if any(i in self.dead for i in span):
            return None, self.dead_error
        weak_hit = [i for i in span if self.weak.get(i, 0) > 0]
        if weak_hit:
            for i in weak_hit:
                self.weak[i] -= 1
            return None, w.ERROR_CRC
        bs = self.sector_size
        return bytes(self.truth[lba * bs:(lba + count) * bs]), 0

    def read_raw(self, lba, count, mode):
        return None, w.ERROR_INVALID_FUNCTION


# -- building blocks ---------------------------------------------------------------
def _fat32_vbr(label, total_sectors):
    v = bytearray(512)
    v[0:3] = b"\xeb\x58\x90"
    v[3:11] = b"MSDOS5.0"
    struct.pack_into("<HBH", v, 11, 512, 8, 32)
    struct.pack_into("<I", v, 32, total_sectors)
    v[71:82] = label.encode().ljust(11)[:11]
    v[82:90] = b"FAT32   "
    v[510:512] = b"\x55\xaa"
    return v


def _boot(oem):
    v = bytearray(512)
    v[0:3] = b"\xeb\x52\x90"
    v[3:11] = oem
    v[510:512] = b"\x55\xaa"
    return v


def _mbr(entries):
    """entries: [(type, start_lba, count)]"""
    m = bytearray(512)
    for i, (t, start, count) in enumerate(entries):
        e = bytearray(16)
        e[4] = t
        struct.pack_into("<II", e, 8, start, count)
        m[446 + 16 * i: 462 + 16 * i] = e
    m[510:512] = b"\x55\xaa"
    return m


def _gpt(truth, bs, parts):
    """parts: [(type_guid, first_lba, last_lba, name)]; writes protective MBR, header, entries."""
    total = len(truth) // bs
    truth[0:512] = _mbr([(0xEE, 1, min(total - 1, 0xFFFFFFFF))])
    h = bytearray(92)
    h[0:8] = b"EFI PART"
    struct.pack_into("<QII", h, 72, 2, 128, 128)
    truth[bs:bs + 92] = h
    table = bytearray(128 * 128)
    for i, (t, first, last, name) in enumerate(parts):
        e = bytearray(128)
        e[0:16] = uuid.UUID(t).bytes_le
        e[16:32] = uuid.UUID(int=i + 1).bytes_le
        struct.pack_into("<QQ", e, 32, first, last)
        nm = name.encode("utf-16-le")[:72]
        e[56:56 + len(nm)] = nm
        table[i * 128:(i + 1) * 128] = e
    truth[2 * bs:2 * bs + len(table)] = table


def _random(size, seed):
    return bytearray(random.Random(seed).randbytes(size))


# -- samples -------------------------------------------------------------------------
def usb_stick():
    """16 MiB USB stick, MBR + one FAT32 partition 'HOLIDAY', a bad patch and weak sectors."""
    bs, total = 512, 32768
    truth = _random(bs * total, "usb")
    truth[0:512] = _mbr([(0x0C, 2048, total - 2048)])
    truth[2048 * bs:2049 * bs] = _fat32_vbr("HOLIDAY", total - 2048)
    dead = set(range(16000, 16300)) | {5000, 9001, 20000, 27777, 31000}
    weak = {7000: 2, 7001: 1, 25000: 2}
    d = FakeDisk(truth, bs, model="SanDisk Cruzer Blade (simulated)", serial="SIMUSB01", bus="USB",
                 removable=True, dead=dead, weak=weak, dead_error=1117)
    d.expected = {"dead": dead, "weak": set(weak), "fs": "FAT32", "label": "HOLIDAY"}
    return d


def ssd_gpt():
    """32 MiB NVMe SSD with 4096-byte sectors, GPT, NTFS + BitLocker partitions, TRIM on."""
    bs, total = 4096, 8192
    truth = _random(bs * total, "ssd")
    parts = [("c12a7328-f81f-11d2-ba4b-00a0c93ec93b", 256, 511, "EFI system partition"),
             ("e3c9e316-0b5c-4db8-817d-f92df00215ae", 512, 767, "Microsoft reserved partition"),
             ("ebd0a0a2-b9e5-4433-87c0-68b6b72699c7", 768, 4863, "Basic data partition"),
             ("ebd0a0a2-b9e5-4433-87c0-68b6b72699c7", 4864, 8150, "Basic data partition")]
    _gpt(truth, bs, parts)
    truth[256 * bs:257 * bs] = _boot(b"MSDOS5.0") + bytes(bs - 512)
    truth[256 * bs + 82:256 * bs + 90] = b"FAT32   "
    truth[768 * bs:768 * bs + 512] = _boot(b"NTFS    ")
    truth[4864 * bs:4864 * bs + 512] = _boot(b"-FVE-FS-")
    dead = {3000, 3001, 6000}
    d = FakeDisk(truth, bs, model="Samsung SSD 980 (simulated)", serial="SIMSSD01", bus="NVMe",
                 removable=False, ssd=True, trim=True, dead=dead)
    d.expected = {"dead": dead, "weak": set()}
    return d


def sd_card():
    """8 MiB SD card formatted without a partition table (exFAT on the whole card)."""
    bs, total = 512, 16384
    truth = _random(bs * total, "sd")
    truth[0:512] = _boot(b"EXFAT   ")
    dead = set(range(9000, 9040))
    d = FakeDisk(truth, bs, model="SD card reader (simulated)", serial="SIMSD001", bus="SD card",
                 removable=True, dead=dead)
    d.expected = {"dead": dead, "weak": set(), "fs": "exFAT"}
    return d


DISK_SAMPLES = {"usb-stick": usb_stick, "ssd": ssd_gpt, "sd-card": sd_card}


def camera_card():
    """A real FAT32 card (made by mkfs.vfat, filled and partly deleted by Linux) with two bad spots:
    one inside a photo, one in empty space. Practising on it shows live and deleted files coming back."""
    import gzip
    import os
    from .fs import Volume
    from .fs.fat import FatFS
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "camera-card.img.gz")
    with open(path, "rb") as f:
        truth = bytearray(gzip.decompress(f.read()))

    class Mem:
        def read(self, off, n):
            return bytes(truth[off:off + n]).ljust(n, b"\0")

        def lost(self, off, n):
            return 0
    mem = Mem()
    fs = FatFS(Volume(mem, 0, len(truth)))
    photo = next(e for e in fs.entries() if e.path.endswith("IMG_0005.JPG"))
    hit = photo.extents[0][0] // 512 + 4
    dead = {hit} | set(range(60000, 60040))
    d = FakeDisk(truth, 512, model="Camera SD card (simulated)", serial="SIMCAM01", bus="SD card",
                 removable=True, dead=dead)
    d.expected = {"dead": dead, "weak": set(), "damaged_photo": photo.path}
    return d


DISK_SAMPLES["camera-card"] = camera_card
