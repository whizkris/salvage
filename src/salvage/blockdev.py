"""Whole disks: hard disks, SSDs, USB sticks, memory cards, anything Windows shows as a disk.

Reads go through `\\\\.\\PhysicalDriveN` opened GENERIC_READ only, so the source is
never written. Listing disks and working out which disk a drive letter lives on use
handles opened with no access rights at all, which works without administrator
rights; actually reading a whole disk needs them.
"""
import struct

from . import winapi as w
from .drive import Drive, DriveLost

BUS = {1: "SCSI", 2: "ATAPI", 3: "ATA", 4: "FireWire", 6: "Fibre Channel", 7: "USB", 8: "RAID",
       9: "iSCSI", 10: "SAS", 11: "SATA", 12: "SD card", 13: "MMC card", 14: "virtual",
       15: "virtual (file)", 16: "Storage Spaces", 17: "NVMe", 19: "UFS"}
NO_MEDIA_ERRORS = {21, 1112}          # card reader / USB enclosure with nothing in it


class AdminNeeded(Exception):
    pass


def _storage_query(h, prop_id, outsize):
    # STORAGE_PROPERTY_QUERY{PropertyId, PropertyStandardQuery}
    return w.ioctl(h, w.IOCTL_STORAGE_QUERY_PROPERTY, struct.pack("<II4x", prop_id, 0), outsize)[0]


def describe_handle(h):
    """Model, serial, bus, removable, ssd (True/False/None), trim (True/False/None)."""
    out = {"model": "", "serial": "", "bus": "unknown", "removable": False, "ssd": None, "trim": None}
    buf = _storage_query(h, 0, 1024)
    if buf and len(buf) >= 32:
        def s(off):
            if not off or off >= len(buf):
                return ""
            end = buf.find(b"\0", off)
            return buf[off:end if end >= 0 else None].decode("ascii", "replace").strip()
        vendor, product, rev, serial = (s(struct.unpack_from("<I", buf, o)[0]) for o in (12, 16, 20, 24))
        out["model"] = " ".join(x for x in (vendor, product) if x)
        out["serial"] = serial
        out["removable"] = bool(buf[10])
        out["bus"] = BUS.get(struct.unpack_from("<I", buf, 28)[0], "unknown")
    seek = _storage_query(h, 7, 12)          # StorageDeviceSeekPenaltyProperty
    if seek and len(seek) >= 9:
        out["ssd"] = not seek[8]
    trim = _storage_query(h, 8, 12)          # StorageDeviceTrimProperty
    if trim and len(trim) >= 9:
        out["trim"] = bool(trim[8])
    return out


def geometry(h):
    """(bytes per sector, size in bytes) or (None, winerror)."""
    buf, err = w.ioctl(h, w.IOCTL_DISK_GET_DRIVE_GEOMETRY_EX, None, 256)
    if not buf or len(buf) < 32:
        return None, err
    return struct.unpack_from("<I", buf, 20)[0], struct.unpack_from("<q", buf, 24)[0]


def disks_of_letter(letter):
    """Disk numbers a volume lives on (one, unless it spans disks); [] if unknown."""
    h, err = w.open_read(rf"\\.\{letter}:", access=0)
    if not h:
        return []
    try:
        buf, err = w.ioctl(h, w.IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS, None, 8 + 24 * 16)
    finally:
        w.close(h)
    if not buf or len(buf) < 8:
        return []
    n = struct.unpack_from("<I", buf, 0)[0]
    return sorted({struct.unpack_from("<I", buf, 8 + 24 * i)[0] for i in range(min(n, (len(buf) - 8) // 24))})


def letters_by_disk():
    """{disk number: [letters]} for every non-CD, non-network drive letter."""
    out = {}
    for letter, kind in w.drive_letters():
        if kind in (2, 3):
            for d in disks_of_letter(letter):
                out.setdefault(d, []).append(letter)
    return out


def list_disks(max_disks=64):
    """Every disk Windows knows, as dicts; no administrator rights needed."""
    if not w.AVAILABLE:
        return []
    import os
    letters = letters_by_disk()
    system = (os.environ.get("SystemDrive", "C:")[:1] or "C").upper()
    out = []
    misses = 0
    for n in range(max_disks):
        h, err = w.open_read(rf"\\.\PhysicalDrive{n}", access=0)
        if not h:
            misses += 1
            if misses > 8:
                break
            continue
        misses = 0
        try:
            d = describe_handle(h)
            bs, size = geometry(h)
        finally:
            w.close(h)
        d.update(number=n, sector_size=bs, size=size if bs else None,
                 no_media=bs is None and size in NO_MEDIA_ERRORS,
                 letters=letters.get(n, []))
        d["system"] = system in d["letters"]
        out.append(d)
    return out


def human_size(n):
    if n is None:
        return "?"
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:,.0f} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


def kind_of(d):
    """Plain-language device kind from bus, removable flag and seek penalty."""
    if d["bus"] in ("SD card", "MMC card"):
        return "memory card"
    if d["bus"] == "USB":
        if d.get("ssd") is False:
            return "external hard disk"
        return "USB stick or card reader" if d.get("removable") else "external drive (USB)"
    if d.get("ssd"):
        return "NVMe SSD" if d["bus"] == "NVMe" else "SSD"
    if d.get("ssd") is False:
        return "hard disk"
    return "disk"


class WinDisk(Drive):
    """A whole physical disk, read-only. Sectors are the disk's own (512 or 4096 bytes)."""

    def __init__(self, number):
        self.number = number
        self.name = f"disk{number}"
        self.path = rf"\\.\PhysicalDrive{number}"
        self.h = None
        q, err = w.open_read(self.path, access=0)
        if not q:
            raise DriveLost(f"there is no disk {number} (Windows error {err})")
        try:
            self.props = describe_handle(q)
            self.sector_size, size = geometry(q)
        finally:
            w.close(q)
        if self.sector_size is None:
            raise DriveLost(f"disk {number} reports no media (Windows error {size}); "
                            f"is the card inserted?")
        self.size = size
        self.model = self.props["model"]
        self.reopen()

    def reopen(self):
        w.close(self.h)
        self.h, err = w.open_read(self.path)
        if not self.h:
            if err == w.ERROR_ACCESS_DENIED:
                raise AdminNeeded("reading a whole disk needs administrator rights: open Terminal as "
                                  "administrator and run the same command again")
            raise DriveLost(f"cannot open {self.name} (Windows error {err})")

    def close(self):
        w.close(self.h)
        self.h = None

    def sectors(self):
        return self.size // self.sector_size

    def profile(self):
        return None

    def read_cooked(self, lba, count):
        return w.read_at(self.h, lba * self.sector_size, count * self.sector_size)

    def read_raw(self, lba, count, mode):
        return None, w.ERROR_INVALID_FUNCTION


class FileDevice(Drive):
    """An existing image file (or any big file on flaky storage) read like a disk."""

    def __init__(self, path, sector_size=512):
        import os
        self.path = path
        self.name = os.path.basename(path)
        self.model = "image file"
        self.sector_size = sector_size
        self.size = os.path.getsize(path)
        self.props = {"model": "image file", "serial": "", "bus": "file", "removable": False,
                      "ssd": None, "trim": None}
        self.f = None
        self.reopen()

    def reopen(self):
        if self.f:
            self.f.close()
        try:
            self.f = open(self.path, "rb")
        except OSError as e:
            raise DriveLost(f"cannot open {self.path}: {e}") from e

    def close(self):
        if self.f:
            self.f.close()
            self.f = None

    def sectors(self):
        return -(-self.size // self.sector_size)

    def read_cooked(self, lba, count):
        try:
            self.f.seek(lba * self.sector_size)
            data = self.f.read(count * self.sector_size)
        except OSError as e:
            return None, getattr(e, "winerror", None) or 23
        return data.ljust(count * self.sector_size, b"\0"), 0

    def read_raw(self, lba, count, mode):
        return None, w.ERROR_INVALID_FUNCTION
