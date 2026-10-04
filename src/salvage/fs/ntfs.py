"""NTFS: Windows disks and most external hard disks.

Every file and folder is a record in the Master File Table ($MFT). Deleting a file only clears
the record's in-use flag: its name, parent folder and the list of clusters holding its data stay
until the record is reused. So salvage walks the whole MFT rather than the folder indexes,
which finds live and deleted files alike, and checks a deleted file's clusters against the
volume bitmap ($Bitmap) to say whether something else has been written over them since.

NTFS-compressed files are decompressed (LZNT1, see lznt1.py). Not decoded (reported, not
extracted): EFS-encrypted files, which need the owner's Windows certificate.
"""
import struct

from . import Entry, lznt1, trim_extents

FILETIME_EPOCH = 116444736000000000
ATTR_SI, ATTR_LIST, ATTR_FN, ATTR_VOLNAME, ATTR_DATA, ATTR_END = 0x10, 0x20, 0x30, 0x60, 0x80, 0xFFFFFFFF
ROOT = 5
REF_MASK = (1 << 48) - 1


def filetime(v):
    if not v:
        return None
    t = (v - FILETIME_EPOCH) / 1e7
    return t if 0 < t < 4e9 else None


def fixup(rec, stride=512):
    """Apply the update-sequence array; returns (record, intact?)."""
    usa_off, usa_n = struct.unpack_from("<HH", rec, 4)
    if usa_n < 2 or usa_off + usa_n * 2 > len(rec):
        return rec, False
    rec = bytearray(rec)
    usn = rec[usa_off:usa_off + 2]
    ok = True
    for i in range(1, usa_n):
        end = i * stride - 2
        if end + 2 > len(rec):
            break
        if rec[end:end + 2] != usn:
            ok = False
        rec[end:end + 2] = rec[usa_off + 2 * i:usa_off + 2 * i + 2]
    return bytes(rec), ok


def runlist(data):
    """Data runs -> [(lcn or None for sparse, cluster count)]."""
    out, pos, lcn = [], 0, 0
    while pos < len(data) and data[pos]:
        h = data[pos]
        ln, of = h & 0x0F, h >> 4
        if ln == 0 or pos + 1 + ln + of > len(data):
            break
        count = int.from_bytes(data[pos + 1:pos + 1 + ln], "little")
        if of:
            lcn += int.from_bytes(data[pos + 1 + ln:pos + 1 + ln + of], "little", signed=True)
            out.append((lcn, count))
        else:
            out.append((None, count))
        pos += 1 + ln + of
    return out


class Record:
    __slots__ = ("num", "seq", "in_use", "is_dir", "base", "names", "si_mtime", "data_runs", "data_res",
                 "data_size", "data_flags", "intact", "has_data", "comp_unit")

    def __init__(self, num):
        self.num = num
        self.names = []           # (parent record, parent seq, namespace, name)
        self.data_runs = []       # (start vcn, [(lcn, count)])
        self.data_res = None
        self.data_size = 0
        self.data_flags = 0
        self.si_mtime = None
        self.intact = True
        self.has_data = False
        self.comp_unit = 4                # log2 clusters per compression unit (16 = 64 KB at 4 KB)

    def best_name(self):
        if not self.names:
            return None
        # Win32 (1) or Win32+DOS (3) over POSIX (0) over the 8.3 DOS alias (2)
        return sorted(self.names, key=lambda n: {1: 0, 3: 0, 0: 1, 2: 2}.get(n[2], 3))[0]


class NtfsFS:
    name = "NTFS"

    def __init__(self, vol, boot=None):
        """boot: the boot sector to use, when the one at the start is wiped and a backup was found."""
        self.vol = vol
        b = boot if boot is not None else vol.read(0, 512)
        if b[3:11] != b"NTFS    ":
            raise ValueError("not an NTFS boot sector")
        bps, spc = struct.unpack_from("<HB", b, 11)
        if spc > 0x80:
            spc = 1 << (256 - spc)
        self.cs = bps * spc
        mft_lcn, mirr_lcn = struct.unpack_from("<QQ", b, 48)
        cpr = struct.unpack_from("<b", b, 64)[0]
        self.rec_size = cpr * self.cs if cpr > 0 else 1 << -cpr
        self.notes = []
        self.label = ""
        rec0 = self._raw_record_at(mft_lcn * self.cs)
        if rec0 is None or vol.lost(mft_lcn * self.cs, self.rec_size):
            alt = self._raw_record_at(mirr_lcn * self.cs)
            if alt is not None:
                self.notes.append("the first MFT record is damaged; used the mirror copy")
                rec0 = alt
        if rec0 is None:
            raise ValueError("the MFT cannot be located (record 0 and its mirror are unreadable)")
        r0 = self._parse(0, rec0)
        self.mft_extents = self._extents(r0.data_runs, r0.data_size)
        self.mft_records = r0.data_size // self.rec_size
        self.bitmap = None
        off3 = self._record_offset(3)                       # $Volume: holds the volume name
        if off3 is not None:
            raw3 = self.vol.img.read(off3, self.rec_size)
            if raw3[:4] == b"FILE":
                self._parse(3, raw3)

    # -- low level ------------------------------------------------------------------------
    def _raw_record_at(self, off):
        raw = self.vol.read(off, self.rec_size)
        if raw[:4] != b"FILE":
            return None
        return raw

    def _extents(self, data_runs, size):
        ext = []
        for _, runs in sorted(data_runs, key=lambda x: x[0]):
            for lcn, count in runs:
                if lcn is None:
                    ext.append((None, count * self.cs))
                elif ext and ext[-1][0] is not None and ext[-1][0] + ext[-1][1] == self.vol.start + lcn * self.cs:
                    ext[-1] = (ext[-1][0], ext[-1][1] + count * self.cs)
                else:
                    ext.append((self.vol.start + lcn * self.cs, count * self.cs))
        out, _ = trim_extents(ext, size)
        return out

    def _record_offset(self, n):
        pos = n * self.rec_size
        for off, ln in self.mft_extents:
            if pos < ln:
                return None if off is None else off + pos
            pos -= ln
        return None

    def _parse(self, num, raw):
        r = Record(num)
        raw, r.intact = fixup(raw)
        r.seq, = struct.unpack_from("<H", raw, 16)
        flags, = struct.unpack_from("<H", raw, 22)
        r.in_use, r.is_dir = bool(flags & 1), bool(flags & 2)
        r.base = struct.unpack_from("<Q", raw, 32)[0] & REF_MASK
        pos, = struct.unpack_from("<H", raw, 20)
        while pos + 16 <= len(raw):
            atype, alen = struct.unpack_from("<II", raw, pos)
            if atype == ATTR_END or alen < 16 or pos + alen > len(raw):
                break
            a = raw[pos:pos + alen]
            nonres, name_len = a[8], a[9]
            aflags, = struct.unpack_from("<H", a, 12)
            if not nonres:
                vlen, voff = struct.unpack_from("<IH", a, 16)
                value = a[voff:voff + vlen]
                if atype == ATTR_SI and len(value) >= 16:
                    r.si_mtime = filetime(struct.unpack_from("<Q", value, 8)[0])
                elif atype == ATTR_FN and len(value) >= 66:
                    pref, = struct.unpack_from("<Q", value, 0)
                    nlen, ns = value[64], value[65]
                    name = value[66:66 + 2 * nlen].decode("utf-16-le", "replace")
                    r.names.append((pref & REF_MASK, pref >> 48, ns, name))
                elif atype == ATTR_DATA and name_len == 0:
                    r.data_res, r.data_size, r.has_data = bytes(value), len(value), True
                elif atype == ATTR_VOLNAME and num == 3:
                    self.label = value.decode("utf-16-le", "replace")
            elif atype == ATTR_DATA and name_len == 0:
                start_vcn, = struct.unpack_from("<Q", a, 16)
                roff, = struct.unpack_from("<H", a, 32)
                r.data_runs.append((start_vcn, runlist(a[roff:])))
                r.data_flags = aflags
                r.has_data = True
                if start_vcn == 0:
                    r.data_size, = struct.unpack_from("<Q", a, 48)
                    r.comp_unit = struct.unpack_from("<H", a, 34)[0] or 4
            pos += alen
        return r

    def _load_bitmap(self, records):
        bm = records.get(6)
        if bm and bm.data_runs:
            ext = self._extents(bm.data_runs, bm.data_size)
            self.bitmap = b"".join(self.vol.img.read(o, l) if o is not None else bytes(l) for o, l in ext)
        else:
            self.notes.append("$Bitmap unreadable: deleted files cannot be checked for overwriting")

    def allocated(self, lcn):
        if self.bitmap is None:
            return False
        i = lcn // 8
        return i < len(self.bitmap) and bool(self.bitmap[i] >> (lcn % 8) & 1)

    def _decompressor(self, r, entry):
        """A function(img) yielding a compressed file's bytes, one compression unit at a time."""
        cs, per = self.cs, 1 << r.comp_unit
        unit = per * cs
        base = self.vol.start
        size = r.data_size

        def clusters():
            for _, runs in sorted(r.data_runs, key=lambda x: x[0]):
                for lcn, count in runs:
                    for k in range(count):
                        yield None if lcn is None else lcn + k

        def read(lcns, img):
            out, run = bytearray(), []
            for c in lcns + [None]:
                if c is not None and (not run or c == run[-1] + 1):
                    run.append(c)
                    continue
                if run:
                    out += img.read(base + run[0] * cs, len(run) * cs)
                run = [c] if c is not None else []
            return bytes(out)

        def decode(img):
            left = size
            ul = []
            it = clusters()
            while left > 0:
                ul = [c for _, c in zip(range(per), it)]
                want = min(unit, left)
                real = [c for c in ul if c is not None]
                if not ul:
                    yield bytes(left)                     # cluster list shorter than the file
                    return
                if not real:
                    yield bytes(want)                     # all hole: zeros
                elif None not in ul:
                    yield read(real, img)[:want]          # stored as is
                else:
                    try:
                        data = lznt1.decompress(read(real, img), unit)
                    except lznt1.CorruptData:
                        data = b""
                        if "damaged compressed data" not in entry.notes:
                            entry.notes.append("damaged compressed data: unreadable parts saved as zeros")
                    yield data.ljust(want, b"\0")[:want]
                left -= want
        return decode

    # -- the walk ---------------------------------------------------------------------------
    def records(self):
        recs = {}
        damaged = 0
        for n in range(self.mft_records):
            off = self._record_offset(n)
            if off is None:
                continue
            raw = self.vol.img.read(off, self.rec_size)
            if raw[:4] != b"FILE":
                if self.vol.img.lost(off, self.rec_size):
                    damaged += 1
                continue
            r = self._parse(n, raw)
            if not r.intact or self.vol.img.lost(off, self.rec_size):
                r.intact = False
                damaged += 1
            if r.base and r.base != n:
                base = recs.get(r.base)            # extension record: its attributes belong to the base
                if base is not None:
                    base.data_runs += r.data_runs
                    base.names += r.names
                    if r.has_data and not base.has_data:
                        base.has_data = True
                continue
            recs[n] = r
        if damaged:
            self.notes.append(f"{damaged:,} MFT record(s) sit in damaged sectors; those files may be missing "
                              f"or incomplete")
        return recs

    def entries(self):
        recs = self.records()
        self._load_bitmap(recs)
        paths = {ROOT: ""}

        def path_of(num, depth=0):
            if num in paths:
                return paths[num]
            r = recs.get(num)
            if r is None or depth > 256:
                return None
            nm = r.best_name()
            if nm is None:
                return None
            parent, pseq, _, name = nm
            p = recs.get(parent)
            if parent != ROOT and (p is None or p.seq != pseq and p.seq != (pseq + 1) & 0xFFFF):
                base = f"/$orphans/{name}"         # the folder it was in is gone or reused
            else:
                pp = path_of(parent, depth + 1)
                base = f"{pp}/{name}" if pp is not None else f"/$orphans/{name}"
            paths[num] = base
            return base

        out = []
        for num, r in recs.items():
            if num < 24 or num == ROOT:
                continue                                  # $MFT, $Bitmap and the other system files
            nm = r.best_name()
            if nm is None:
                continue
            path = path_of(num)
            if path is None or path.startswith("/$Extend"):
                continue
            deleted = not r.in_use
            parent = recs.get(nm[0])
            if not deleted and parent is not None and not parent.in_use and nm[0] != ROOT:
                deleted = True
            e = Entry(path, 0 if r.is_dir else r.data_size, r.is_dir, deleted, mtime=r.si_mtime)
            if not r.intact:
                e.notes.append("its file record is damaged; name or contents may be wrong")
            if not r.is_dir:
                if r.data_res is not None:
                    e.resident = r.data_res
                elif r.data_runs:
                    e.extents = self._extents(r.data_runs, r.data_size)
                    if r.data_flags & 0x0001:
                        e.decode = self._decompressor(r, e)
                        e.notes.append("NTFS-compressed; decompressed by salvage")
                    elif r.data_flags & 0x4000:
                        e.readable = False
                        e.notes.append("EFS-encrypted: needs the owner's Windows certificate")
                    covered = sum(l for _, l in e.extents)
                    if covered < r.data_size:
                        e.notes.append("part of its cluster list is missing")
                    if deleted:
                        for off, ln in e.extents:
                            if off is None:
                                continue
                            lcn0 = (off - self.vol.start) // self.cs
                            if any(self.allocated(l) for l in range(lcn0, lcn0 + -(-ln // self.cs))):
                                e.overwritten = True
                                break
            out.append(e)
        return out
