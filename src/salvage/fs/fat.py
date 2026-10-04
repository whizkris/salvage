"""FAT12 / FAT16 / FAT32: memory cards, USB sticks, older disks.

Live files follow their cluster chain in the FAT. Deleted files keep their directory entry
(first byte set to 0xE5, so an 8.3 name loses its first letter) and their first cluster, but
the chain is zeroed: they are read as contiguous from the first cluster, which is right for
most files written in one go on a card, and flagged when those clusters now belong to
another file. If a sector of the first FAT copy is unreadable, the same sector of the second
copy is used.
"""
import struct
import time
from array import array

from . import Entry, coalesce, trim_extents

ATTR_DIR, ATTR_VOLUME, ATTR_LFN = 0x10, 0x08, 0x0F


def dos_time(t, d):
    if not d:
        return None
    try:
        return time.mktime(((d >> 9) + 1980, (d >> 5) & 15, d & 31, t >> 11, (t >> 5) & 63, (t & 31) * 2,
                            0, 0, -1))
    except (OverflowError, ValueError):
        return None


def lfn_checksum(short):
    s = 0
    for b in short:
        s = (((s & 1) << 7) + (s >> 1) + b) & 0xFF
    return s


def lfn_part(e):
    raw = e[1:11] + e[14:26] + e[28:32]
    return raw.decode("utf-16-le", "replace")


def short_name(e, deleted):
    base = e[0:8]
    if deleted:
        base = b"_" + base[1:]
    elif base[0] == 0x05:
        base = b"\xe5" + base[1:]
    name, ext = base.rstrip(b" "), e[8:11].rstrip(b" ")
    nt = e[12]                                  # Windows NT lower-case flags
    n = name.decode("cp437", "replace")
    x = ext.decode("cp437", "replace")
    if nt & 0x08:
        n = n.lower()
    if nt & 0x10:
        x = x.lower()
    return f"{n}.{x}" if x else n


class FatFS:
    name = "FAT"

    def __init__(self, vol, boot=None):
        """boot: the boot sector to use, when the one at the start is wiped and a backup was found."""
        self.vol = vol
        b = boot if boot is not None else vol.read(0, 512)
        bps, spc, reserved, nfats, root_entries, tot16 = struct.unpack_from("<HBHBHH", b, 11)
        fat16sz, = struct.unpack_from("<H", b, 22)
        tot32, = struct.unpack_from("<I", b, 32)
        if bps not in (512, 1024, 2048, 4096) or spc == 0 or spc & (spc - 1) or nfats not in (1, 2):
            raise ValueError("not a readable FAT boot sector")
        fatsz = fat16sz or struct.unpack_from("<I", b, 36)[0]
        total = tot16 or tot32
        self.bps, self.cs = bps, bps * spc
        self.fat_start = reserved * bps
        self.fat_bytes = fatsz * bps
        self.nfats = nfats
        root_bytes = ((root_entries * 32 + bps - 1) // bps) * bps
        self.root_start = self.fat_start + nfats * self.fat_bytes
        self.data_start = self.root_start + root_bytes
        self.clusters = (total * bps - self.data_start) // self.cs
        self.kind = "FAT12" if self.clusters < 4085 else "FAT16" if self.clusters < 65525 else "FAT32"
        self.root_cluster = struct.unpack_from("<I", b, 44)[0] if self.kind == "FAT32" else None
        self.root_bytes = root_bytes
        lab = b[71:82] if self.kind == "FAT32" else b[43:54]
        self.label = lab.decode("ascii", "replace").strip("\0 ")
        self.notes = []
        self._load_fat()

    # -- the allocation table ---------------------------------------------------------
    def _load_fat(self):
        fat = bytearray(self.vol.read(self.fat_start, self.fat_bytes))
        if self.vol.lost(self.fat_start, self.fat_bytes):
            patched = lost = 0
            for off in range(0, self.fat_bytes, self.bps):
                if not self.vol.lost(self.fat_start + off, self.bps):
                    continue
                alt = self.fat_start + self.fat_bytes + off
                if self.nfats > 1 and not self.vol.lost(alt, self.bps):
                    fat[off:off + self.bps] = self.vol.read(alt, self.bps)
                    patched += 1
                else:
                    lost += 1
            if patched:
                self.notes.append(f"{patched} damaged sector(s) of the FAT were replaced from its backup copy")
            if lost:
                self.notes.append(f"{lost} sector(s) of the FAT are unreadable in both copies; some files "
                                  f"are read as contiguous instead")
        if self.kind == "FAT32":
            usable = len(fat) // 4 * 4
            self.fat = array("I")
            self.fat.frombytes(bytes(fat[:usable]))
        else:
            self.fat = fat
        self.eoc = {"FAT12": 0xFF8, "FAT16": 0xFFF8, "FAT32": 0x0FFFFFF8}[self.kind]

    def next(self, c):
        if self.kind == "FAT32":
            return self.fat[c] & 0x0FFFFFFF if c < len(self.fat) else 0
        if self.kind == "FAT16":
            return struct.unpack_from("<H", self.fat, c * 2)[0] if c * 2 + 2 <= len(self.fat) else 0
        i = c + c // 2
        if i + 2 > len(self.fat):
            return 0
        v = struct.unpack_from("<H", self.fat, i)[0]
        return v >> 4 if c & 1 else v & 0xFFF

    def chain(self, start, limit=None):
        """Clusters of a live chain; (clusters, complete?)."""
        out, c = [], start
        limit = limit or self.clusters + 2
        seen = set()
        while 2 <= c < self.clusters + 2 and c not in seen and len(out) < limit:
            out.append(c)
            seen.add(c)
            n = self.next(c)
            if n >= self.eoc:
                return out, True
            c = n
        return out, False

    def offset(self, c):
        return self.vol.start + self.data_start + (c - 2) * self.cs

    def in_use(self, c):
        return 2 <= c < self.clusters + 2 and self.next(c) != 0

    # -- directories -----------------------------------------------------------------------
    def _dir_bytes(self, cluster, deleted):
        if cluster is None:                       # FAT12/16 fixed root directory
            return self.vol.read(self.root_start, self.root_bytes)
        if deleted:
            # a deleted folder's chain is gone: assume one cluster, extended while entries look valid
            out = bytearray()
            c = cluster
            for _ in range(64):
                if not 2 <= c < self.clusters + 2 or self.in_use(c) and out:
                    break
                block = self.vol.read(self.data_start + (c - 2) * self.cs, self.cs)
                if out and not _looks_like_dir(block):
                    break
                out += block
                c += 1
            return bytes(out)
        clusters, _ = self.chain(cluster)
        return b"".join(self.vol.read(self.data_start + (c - 2) * self.cs, self.cs) for c in clusters)

    def entries(self):
        root = self.root_cluster if self.kind == "FAT32" else None
        out = []
        seen = set()
        stack = [("", root, False)]
        while stack:
            path, cluster, deleted = stack.pop()
            if cluster in seen:
                continue
            seen.add(cluster)
            for e in self._parse_dir(self._dir_bytes(cluster, deleted), path, deleted):
                out.append(e)
                if e.is_dir and e.ref and e.ref not in seen:
                    stack.append((e.path, e.ref, e.deleted))
        return out

    def _parse_dir(self, data, parent, parent_deleted):
        lfn = []
        for i in range(0, len(data) - 31, 32):
            e = data[i:i + 32]
            first, attr = e[0], e[11]
            if first == 0x00:
                break
            deleted = first == 0xE5
            if attr == ATTR_LFN:
                lfn.append(e)
                continue
            parts, lfn = lfn, []
            if attr & ATTR_VOLUME or e[0:11] in (b".          ", b"..         "):
                continue
            if not _valid_short(e, deleted):
                continue
            name = None
            # long-name pieces belong to this entry only if deleted-ness and checksum agree
            parts = [p for p in parts if (p[0] == 0xE5) == deleted]
            if parts:
                want = parts[0][13]
                if all(p[13] == want for p in parts):
                    if not deleted and lfn_checksum(e[0:11]) == want:
                        name = "".join(lfn_part(p) for p in reversed(parts))
                    elif deleted:
                        # the short name's first byte is lost. Any byte satisfies the checksum for some
                        # value, so it only proves the match when that byte is the long name's first letter
                        # (short names are made from the long name)
                        long = "".join(lfn_part(p) for p in reversed(parts)).split("\0")[0]
                        first = long[:1].upper().encode("cp437", "replace")
                        if first and lfn_checksum(first + e[1:11]) == want:
                            name = long
            if name is not None:
                name = name.split("\0")[0].rstrip("￿")
            if not name:
                name = short_name(e, deleted)
            hi, = struct.unpack_from("<H", e, 20)
            lo, = struct.unpack_from("<H", e, 26)
            cluster = (hi << 16 | lo) if self.kind == "FAT32" else lo
            size, = struct.unpack_from("<I", e, 28)
            t, d = struct.unpack_from("<HH", e, 22)
            is_dir = bool(attr & ATTR_DIR)
            entry = Entry(f"{parent}/{name}", 0 if is_dir else size, is_dir, deleted or parent_deleted,
                          mtime=dos_time(t, d))
            entry.ref = cluster if cluster >= 2 else None
            if not is_dir:
                self._place(entry, cluster, size, deleted or parent_deleted)
            yield entry

    def _place(self, entry, cluster, size, deleted):
        if size == 0 or cluster < 2:
            return
        need = -(-size // self.cs)
        if not deleted:
            clusters, complete = self.chain(cluster, need)
            if len(clusters) < need:
                last = clusters[-1] if clusters else cluster - 1
                clusters += list(range(last + 1, last + 1 + need - len(clusters)))
                entry.notes.append("cluster chain broken; the rest was assumed to follow on directly")
        else:
            clusters = list(range(cluster, cluster + need))
            entry.notes.append("deleted: read as one contiguous piece from its first cluster")
            if any(self.in_use(c) for c in clusters):
                entry.overwritten = True
        clusters = [c for c in clusters if 2 <= c < self.clusters + 2]
        entry.extents, short = trim_extents(coalesce(clusters, self.offset, self.cs), size)
        if short:
            entry.notes.append(f"the last {short:,} bytes fall past the end of the volume")


def _valid_short(e, deleted):
    name = e[0:11] if not deleted else b"A" + e[1:11]
    if any(b < 0x20 and b != 0x05 for b in name[1:]) or name[0] < 0x20 and not deleted:
        return False
    return not any(c in b'"*+,/:;<=>?[\\]|' for c in name)


def _looks_like_dir(block):
    good = bad = 0
    for i in range(0, len(block), 32):
        e = block[i:i + 32]
        if e[0] == 0:
            break
        if e[11] == ATTR_LFN or _valid_short(e, e[0] == 0xE5):
            good += 1
        else:
            bad += 1
    return good > 0 and bad <= good // 4
