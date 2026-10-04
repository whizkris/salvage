"""exFAT: SDXC cards, camera cards, most large USB sticks.

A file is a set of directory entries: a File entry (0x85), a Stream Extension (0xC0) with the
first cluster and length, and File Name entries (0xC1). Deleting a file clears the top bit of
each entry type (0x05 / 0x40 / 0x41) and frees its clusters in the allocation bitmap; the
entries themselves, the first cluster and the length stay. Files written in one piece carry the
NoFatChain flag, which makes their deleted copies exactly recoverable.
"""
import struct
import time

from . import Entry, coalesce, trim_extents

FILE, STREAM, NAME, BITMAP, LABEL = 0x85, 0xC0, 0xC1, 0x81, 0x83
IN_USE = 0x80


def ex_time(ts, inc10ms=0):
    if not ts:
        return None
    d, t = ts >> 16, ts & 0xFFFF
    try:
        return time.mktime(((d >> 9) + 1980, (d >> 5) & 15, d & 31, t >> 11, (t >> 5) & 63, (t & 31) * 2,
                            0, 0, -1)) + inc10ms / 100
    except (OverflowError, ValueError):
        return None


def set_checksum(entries):
    s = 0
    for i, b in enumerate(entries):
        if i in (2, 3):
            continue
        s = (((s & 1) << 15) | (s >> 1)) + b & 0xFFFF
    return s


class ExFatFS:
    name = "exFAT"

    def __init__(self, vol, boot=None):
        """boot: the boot sector to use, when the one at the start is wiped and a backup was found."""
        self.vol = vol
        b = boot if boot is not None else vol.read(0, 512)
        if b[3:11] != b"EXFAT   ":
            raise ValueError("not an exFAT boot sector")
        fat_off, fat_len, heap, count, root = struct.unpack_from("<IIIII", b, 80)
        self.bps = 1 << b[108]
        self.cs = self.bps << b[109]
        self.fat_start, self.fat_bytes = fat_off * self.bps, fat_len * self.bps
        self.heap = heap * self.bps
        self.clusters = count
        self.root = root
        self.notes = []
        self.label = ""
        fat = vol.read(self.fat_start, min(self.fat_bytes, (count + 2) * 4))
        self.fat = memoryview(fat).cast("I")
        if vol.lost(self.fat_start, len(fat)):
            self.notes.append("parts of the FAT are unreadable; files that depend on them are read as contiguous")
        self.bitmap = None
        root_data = self._chain_bytes(root)
        for i in range(0, len(root_data) - 31, 32):
            e = root_data[i:i + 32]
            if e[0] == BITMAP and not (e[1] & 1):
                first, length = struct.unpack_from("<IQ", e, 20)
                clusters, _ = self.clusters_of(first, length, nofat=False, deleted=False)
                self.bitmap = b"".join(self.vol.read(self.heap + (c - 2) * self.cs, self.cs)
                                       for c in clusters)[:length]
            elif e[0] == LABEL:
                n = e[1]
                self.label = e[2:2 + 2 * n].decode("utf-16-le", "replace")
            elif e[0] == 0:
                break
        if self.bitmap is None:
            self.notes.append("allocation bitmap not found: deleted files cannot be checked for overwriting")

    def offset(self, c):
        return self.vol.start + self.heap + (c - 2) * self.cs

    def next(self, c):
        return self.fat[c] if c < len(self.fat) else 0

    def chain(self, start, need=None):
        out, c, seen = [], start, set()
        while 2 <= c < self.clusters + 2 and c not in seen:
            out.append(c)
            seen.add(c)
            if need and len(out) >= need:
                return out, True
            n = self.next(c)
            if n == 0xFFFFFFFF:
                return out, need is None or len(out) >= need
            c = n
        return out, False

    def _chain_bytes(self, start):
        clusters, _ = self.chain(start)
        return b"".join(self.vol.read(self.heap + (c - 2) * self.cs, self.cs) for c in clusters)

    def allocated(self, c):
        if self.bitmap is None or not 2 <= c < self.clusters + 2:
            return False
        i = c - 2
        return bool(self.bitmap[i // 8] >> (i % 8) & 1) if i // 8 < len(self.bitmap) else False

    def clusters_of(self, first, length, nofat, deleted):
        """(clusters, note) for a file's data."""
        need = -(-length // self.cs)
        if need == 0 or first < 2:
            return [], None
        if nofat:
            return list(range(first, first + need)), None
        clusters, ok = self.chain(first, need)
        if ok and len(clusters) >= need:
            return clusters[:need], None
        note = ("deleted and fragmented: its cluster chain is gone, read as contiguous instead" if deleted
                else "cluster chain broken; the rest was assumed to follow on directly")
        last = clusters[-1] if clusters else first - 1
        return clusters + list(range(last + 1, last + 1 + need - len(clusters))), note

    # -- directories ------------------------------------------------------------------------
    def entries(self):
        out = []
        seen = set()
        stack = [("", self._chain_bytes(self.root), False)]
        while stack:
            path, data, deleted = stack.pop()
            for e, sub in self._parse_dir(data, path, deleted):
                out.append(e)
                if e.is_dir and sub is not None and sub[0] not in seen:
                    seen.add(sub[0])
                    stack.append((e.path, self._dir_data(*sub, e.deleted), e.deleted))
        return out

    def _dir_data(self, first, length, nofat, deleted):
        clusters, _ = self.clusters_of(first, length, nofat, deleted)
        return b"".join(self.vol.read(self.heap + (c - 2) * self.cs, self.cs) for c in clusters)[:length]

    def _parse_dir(self, data, parent, parent_deleted):
        n = len(data) // 32
        i = 0
        while i < n:
            e = data[i * 32:(i + 1) * 32]
            t = e[0]
            if t == 0:
                break
            if t & 0x7F != FILE & 0x7F or i + 2 >= n + 1:
                i += 1
                continue
            live = bool(t & IN_USE)
            sec = e[1]
            raw = data[i * 32:(i + 1 + sec) * 32]
            if sec < 2 or len(raw) < (1 + sec) * 32:
                i += 1
                continue
            stream = raw[32:64]
            if stream[0] & 0x7F != STREAM & 0x7F or bool(stream[0] & IN_USE) != live:
                i += 1
                continue
            if live and struct.unpack_from("<H", raw, 2)[0] != set_checksum(raw):
                i += 1                     # a torn set: skip the primary, keep scanning
                continue
            name_len = stream[3]
            chars = b"".join(raw[k * 32 + 2:k * 32 + 32] for k in range(2, 1 + sec)
                             if raw[k * 32] & 0x7F == NAME & 0x7F)
            name = chars[:name_len * 2].decode("utf-16-le", "replace") or f"unnamed-{i}"
            attrs, = struct.unpack_from("<H", e, 4)
            mtime = ex_time(struct.unpack_from("<I", e, 12)[0], e[21])
            nofat = bool(stream[1] & 2)
            first, length = struct.unpack_from("<IQ", stream, 20)
            deleted = not live or parent_deleted
            is_dir = bool(attrs & 0x10)
            entry = Entry(f"{parent}/{name.replace('/', '_')}", 0 if is_dir else length, is_dir, deleted,
                          mtime=mtime)
            sub = None
            if is_dir:
                sub = (first, length, nofat) if first >= 2 and length else None
            else:
                clusters, note = self.clusters_of(first, length, nofat, deleted)
                if note:
                    entry.notes.append(note)
                if deleted and any(self.allocated(c) for c in clusters):
                    entry.overwritten = True
                entry.extents, _ = trim_extents(coalesce(clusters, self.offset, self.cs), length)
            yield entry, sub
            i += 1 + sec
