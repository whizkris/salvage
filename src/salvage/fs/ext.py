"""ext2 / ext3 / ext4: Linux disks, Raspberry Pi and NAS drives, some external disks.

Files are inodes; folders are lists of (inode, name). An inode finds its data through an extent
tree (ext4) or the old direct/indirect block map (ext2/3). Deleting a file removes its folder entry
by stretching the entry before it over it, and wipes the inode's block list, so on ext the
*name* of a deleted file can often be read from the folder's slack space but its *contents*
cannot be followed: those are listed as not recoverable here, and carving is what can still find
photos and documents among the free blocks.
"""
import struct

from . import Entry, trim_extents

S_IFMT, S_IFREG, S_IFDIR = 0xF000, 0x8000, 0x4000
EXTENTS_FL, INLINE_FL, ENCRYPT_FL = 0x80000, 0x10000000, 0x800
INCOMPAT_64BIT, INCOMPAT_META_BG = 0x80, 0x10
ROOT_INODE = 2


class ExtFS:
    name = "ext"

    def __init__(self, vol, boot=None):
        self.vol = vol
        sb = vol.read(1024, 1024)
        if sb[56:58] != b"\x53\xef":
            raise ValueError("not an ext2/3/4 superblock")
        (self.inodes_count, blocks_lo, _, _, _, first_data, log_bs, _, self.blocks_per_group, _,
         self.inodes_per_group) = struct.unpack_from("<IIIIIIIIIII", sb, 0)
        self.bs = 1024 << log_bs
        self.first_data = first_data
        rev, = struct.unpack_from("<I", sb, 76)
        self.inode_size = struct.unpack_from("<H", sb, 88)[0] if rev >= 1 else 128
        self.incompat, = struct.unpack_from("<I", sb, 96)
        self.desc_size = struct.unpack_from("<H", sb, 254)[0] if self.incompat & INCOMPAT_64BIT else 32
        self.desc_size = self.desc_size or 32
        blocks_hi = struct.unpack_from("<I", sb, 0x150)[0] if self.incompat & INCOMPAT_64BIT else 0
        self.blocks = blocks_lo | blocks_hi << 32
        self.label = sb[120:136].split(b"\0")[0].decode("utf-8", "replace")
        self.kind = "ext4" if self.incompat & 0x40 else "ext2/3"
        self.groups = -(-(self.blocks - first_data) // self.blocks_per_group)
        self.notes = []
        if self.incompat & INCOMPAT_META_BG:
            self.notes.append("this volume uses meta_bg group descriptors; only the first part is readable")
        gdt = vol.read((first_data + 1) * self.bs, self.groups * self.desc_size)
        self.inode_tables = []
        for g in range(self.groups):
            d = gdt[g * self.desc_size:(g + 1) * self.desc_size]
            lo = struct.unpack_from("<I", d, 8)[0]
            hi = struct.unpack_from("<I", d, 0x28)[0] if self.desc_size >= 64 else 0
            self.inode_tables.append(lo | hi << 32)

    # -- inodes --------------------------------------------------------------------------------------
    def inode(self, n):
        g, i = divmod(n - 1, self.inodes_per_group)
        if not 0 <= g < self.groups:
            return None
        raw = self.vol.read(self.inode_tables[g] * self.bs + i * self.inode_size, self.inode_size)
        mode, = struct.unpack_from("<H", raw, 0)
        size = struct.unpack_from("<I", raw, 4)[0] | struct.unpack_from("<I", raw, 108)[0] << 32
        mtime, dtime = struct.unpack_from("<I", raw, 16)[0], struct.unpack_from("<I", raw, 20)[0]
        links, = struct.unpack_from("<H", raw, 26)
        flags, = struct.unpack_from("<I", raw, 32)
        return {"mode": mode, "size": size, "mtime": mtime, "dtime": dtime, "links": links, "flags": flags,
                "block": raw[40:100]}

    def blocks_of(self, ino):
        """[(file block, disk block or None, count)] for an inode's data."""
        if ino["flags"] & EXTENTS_FL:
            return self._extent_tree(ino["block"], 0)
        return self._block_map(ino["block"], -(-ino["size"] // self.bs))

    def _extent_tree(self, node, depth_guard):
        magic, entries, _, depth = struct.unpack_from("<HHHH", node, 0)
        if magic != 0xF30A or depth_guard > 8:
            return []
        out = []
        for k in range(entries):
            e = node[12 + 12 * k: 24 + 12 * k]
            if len(e) < 12:
                break
            if depth == 0:
                lblock, length, hi, lo = struct.unpack_from("<IHHI", e, 0)
                uninit = length > 32768
                if uninit:
                    length -= 32768
                out.append((lblock, None if uninit else (hi << 32 | lo), length))
            else:
                lblock, lo, hi = struct.unpack_from("<IIH", e, 0)
                child = self.vol.read((hi << 32 | lo) * self.bs, self.bs)
                out += self._extent_tree(child, depth_guard + 1)
        return out

    def _block_map(self, iblock, nblocks):
        ptrs = struct.unpack_from("<15I", iblock, 0)
        per = self.bs // 4
        out = []
        lb = 0

        def add(b):
            nonlocal lb
            out.append((lb, b or None, 1))
            lb += 1

        def indirect(block, level):
            if lb >= nblocks:
                return
            if block == 0:
                skip = per ** level
                for _ in range(min(skip, nblocks - lb)):
                    add(0)
                return
            ptr = struct.unpack_from(f"<{per}I", self.vol.read(block * self.bs, self.bs), 0)
            for p in ptr:
                if lb >= nblocks:
                    return
                if level == 1:
                    add(p)
                else:
                    indirect(p, level - 1)
        for p in ptrs[:12]:
            if lb >= nblocks:
                break
            add(p)
        for level, p in ((1, ptrs[12]), (2, ptrs[13]), (3, ptrs[14])):
            indirect(p, level)
        return out

    def extents_of(self, ino):
        ext = []
        expect = 0
        for lb, pb, count in sorted(self.blocks_of(ino)):
            if lb > expect:
                ext.append((None, (lb - expect) * self.bs))       # a hole in a sparse file: zeros
            off = None if pb is None else self.vol.start + pb * self.bs
            if ext and off is not None and ext[-1][0] is not None and ext[-1][0] + ext[-1][1] == off:
                ext[-1] = (ext[-1][0], ext[-1][1] + count * self.bs)
            else:
                ext.append((off, count * self.bs))
            expect = lb + count
        out, short = trim_extents(ext, ino["size"])
        if short:
            out.append((None, short))                               # sparse tail
        return out

    def read_inode_data(self, ino):
        return b"".join(self.vol.img.read(o, l) if o is not None else bytes(l)
                        for o, l in self.extents_of(ino))[:ino["size"]]

    # -- folders -------------------------------------------------------------------------------------
    def entries(self):
        out, seen = [], {ROOT_INODE}
        stack = [("", ROOT_INODE)]
        while stack:
            path, n = stack.pop()
            ino = self.inode(n)
            if ino is None or ino["mode"] & S_IFMT != S_IFDIR:
                continue
            for child, name, deleted in self._dir_entries(self.read_inode_data(ino)):
                if name in (".", ".."):
                    continue
                p = f"{path}/{name.replace('/', '_')}"
                ci = self.inode(child) if child else None
                if deleted:
                    e = Entry(p, 0, False, True)
                    if ci and ci["mode"] & S_IFMT == S_IFDIR:
                        e.is_dir = True
                    else:
                        e.size = ci["size"] if ci else 0
                        e.readable = False
                        e.notes.append("deleted on ext: the filesystem erased where its contents were; "
                                       "carving may still find it")
                    out.append(e)
                    continue
                if ci is None:
                    continue
                kind = ci["mode"] & S_IFMT
                if kind == S_IFDIR:
                    out.append(Entry(p, 0, True, False, mtime=ci["mtime"] or None))
                    if child not in seen:
                        seen.add(child)
                        stack.append((p, child))
                elif kind == S_IFREG:
                    e = Entry(p, ci["size"], False, False, mtime=ci["mtime"] or None)
                    if ci["flags"] & ENCRYPT_FL:
                        e.readable = False
                        e.notes.append("encrypted by Linux (fscrypt): needs the owner's key")
                    elif ci["flags"] & INLINE_FL:
                        e.resident = ci["block"][:min(ci["size"], 60)]
                        if ci["size"] > 60:
                            e.notes.append("inline data larger than the inode: only the first 60 bytes")
                    else:
                        e.extents = self.extents_of(ci)
                    out.append(e)
        return out

    def _dir_entries(self, data):
        """(inode, name, deleted?) for live entries, then names found in the slack after each one."""
        pos = 0
        while pos + 8 <= len(data):
            inode, rec_len, name_len, ftype = struct.unpack_from("<IHBB", data, pos)
            if rec_len < 8 or pos + rec_len > len(data):
                break
            if inode and name_len:
                yield inode, data[pos + 8:pos + 8 + name_len].decode("utf-8", "replace"), False
            used = (8 + name_len + 3) & ~3 if inode else 0
            # slack: deleted entries swallowed by this one's rec_len
            spos = pos + max(used, 8 if inode else 0)
            while spos + 8 <= pos + rec_len:
                d_ino, d_rec, d_len, d_type = struct.unpack_from("<IHBB", data, spos)
                need = (8 + d_len + 3) & ~3
                if d_ino and 0 < d_len and spos + 8 + d_len <= pos + rec_len and d_rec >= need and d_type in range(1, 8):
                    try:
                        name = data[spos + 8:spos + 8 + d_len].decode("utf-8")
                    except UnicodeDecodeError:
                        name = ""
                    if name and all(ch >= " " and ch != "/" for ch in name) and name not in (".", ".."):
                        yield d_ino, name, True
                    spos += need
                else:
                    spos += 4
            pos += rec_len
