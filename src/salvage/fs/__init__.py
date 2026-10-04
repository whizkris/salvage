"""Read filesystems out of a disk copy: live files, deleted files, and how much of each is intact.

Every reader works on an Image (the copy plus the map of what could not be read), never on
the original device, and describes each file as extents: where its bytes sit in the copy. The
extractor then knows exactly which bytes of a file fell in unreadable sectors.
"""
import os

from ..states import GOOD


class Image:
    """A disk copy: disk.img + its sector map from a work folder, or any plain image file."""

    def __init__(self, path, size=None, block_size=512, sector_map=None):
        self.path = path
        self.size = os.path.getsize(path) if size is None else size
        self.bs = block_size
        self.map = sector_map          # RangeMap / bytearray of states, or None = everything was read
        self.f = open(path, "rb")

    @classmethod
    def from_workspace(cls, ws):
        if not ws.disk:
            raise SystemExit("file recovery works on disk copies; for CDs and DVDs 'extract' already "
                             "saves every file")
        return cls(ws.p(ws.user_name), ws.info.size, ws.bs, ws.map)

    def close(self):
        self.f.close()

    def read(self, off, n):
        """n bytes at a byte offset; past the end (or a negative offset) reads as zeros."""
        if n <= 0:
            return b""
        if off < 0:
            return bytes(min(n, -off)) + self.read(0, n + off) if n + off > 0 else bytes(n)
        self.f.seek(off)
        data = self.f.read(max(0, min(n, self.size - off)))
        return data.ljust(n, b"\0")

    def lost(self, off, n):
        """How many of the bytes [off, off+n) sit in sectors that were never read."""
        if self.map is None or n <= 0:
            return 0
        bs = self.bs
        lo, hi = off // bs, min(-(-(off + n) // bs), len(self.map))
        total = 0
        if hasattr(self.map, "iter_runs"):
            runs = ((a, b, st) for a, b, st in self.map.iter_runs(lo, hi) if st != GOOD)
        else:
            runs = ((i, i + 1, self.map[i]) for i in range(lo, hi) if self.map[i] != GOOD)
        for a, b, _ in runs:
            s, e = max(a * bs, off), min(b * bs, off + n)
            if e > s:
                total += e - s
        return total


class Volume:
    """A window onto one partition of an Image (offsets relative to the partition start)."""

    def __init__(self, img, start, length):
        self.img, self.start, self.length = img, start, length

    def read(self, off, n):
        return self.img.read(self.start + off, n)

    def lost(self, off, n):
        return self.img.lost(self.start + off, n)


class Entry:
    """One file or folder found in a filesystem.

    extents: [(absolute byte offset in the image or None for a sparse hole, length)], summing to
    at least `size`; resident: the bytes themselves when the filesystem stores them inline.
    """
    __slots__ = ("path", "size", "is_dir", "deleted", "extents", "resident", "mtime", "notes",
                 "overwritten", "readable", "ref", "decode")

    def __init__(self, path, size, is_dir=False, deleted=False, extents=None, resident=None, mtime=None):
        self.path, self.size, self.is_dir, self.deleted = path, size, is_dir, deleted
        self.extents = extents or []
        self.resident = resident
        self.mtime = mtime
        self.notes = []
        self.overwritten = False        # deleted, and its space now belongs to another file
        self.readable = True            # False: stored in a form salvage cannot decode (yet)
        self.ref = None                 # reader-internal: where a folder's own entries are
        self.decode = None              # function(img) -> byte chunks, for data stored transformed

    def __repr__(self):
        return f"Entry({self.path!r}, {self.size}, {'deleted' if self.deleted else 'live'})"


def coalesce(clusters, offset_of, cluster_size):
    """Cluster numbers -> merged extents [(abs offset, length)]."""
    out = []
    for c in clusters:
        off = offset_of(c)
        if out and out[-1][0] is not None and out[-1][0] + out[-1][1] == off:
            out[-1] = (out[-1][0], out[-1][1] + cluster_size)
        else:
            out.append((off, cluster_size))
    return out


def trim_extents(extents, size):
    out, left = [], size
    for off, ln in extents:
        if left <= 0:
            break
        take = min(ln, left)
        out.append((off, take))
        left -= take
    return out, left            # left > 0: the extents were shorter than the file


def open_fs(img, partition):
    """A reader for a partition (diskinfo.Partition), or None if salvage cannot read that filesystem."""
    vol = Volume(img, partition.start, partition.end - partition.start)
    fs = partition.fs or ""
    at = getattr(partition, "boot_at", 0)
    boot = vol.read(at, 512) if at else None
    if fs.startswith("FAT"):
        from .fat import FatFS as reader
    elif fs == "exFAT":
        from .exfat import ExFatFS as reader
    elif fs == "NTFS":
        from .ntfs import NtfsFS as reader
    elif fs.startswith("ext"):
        from .ext import ExtFS as reader
    elif fs == "HFS+":
        from .hfsplus import HfsPlusFS as reader
    elif fs == "APFS":
        from .apfs import ApfsFS as reader
    else:
        return None
    r = reader(vol, boot)
    if at:
        r.notes.insert(0, "the boot sector was wiped or damaged; read using the filesystem's backup copy")
    return r
