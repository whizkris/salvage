"""APFS: every Mac since 2017, and Mac-formatted external SSDs.

An APFS container holds one or more volumes. Nothing is overwritten in place: each change writes
new blocks and a new checkpoint, so the newest valid container superblock is found by scanning
the checkpoint area, not by trusting block 0. Objects are found through object maps (a B-tree
from object id and transaction id to block), first the container's, then each volume's. A
volume's files live in its filesystem tree as separate records: an inode (with the file's size
and name), a directory record per name, and file-extent records for where the data is.

Every node checked here carries a Fletcher-64 checksum; damaged metadata is reported, not trusted.
Deleted files leave the tree, so they come back only by carving. Encrypted volumes (FileVault or
an encrypted external drive) need the password: their file tree itself is encrypted.
"""
import struct
from array import array

from . import Entry, trim_extents

OBJ_NX, OBJ_BTREE, OBJ_BTREE_NODE, OBJ_OMAP, OBJ_FS = 0x01, 0x02, 0x03, 0x0B, 0x0D
BTNODE_ROOT, BTNODE_LEAF, BTNODE_FIXED = 1, 2, 4
J_INODE, J_XATTR, J_EXTENT, J_DREC = 3, 4, 8, 9
ROOT_DIR = 2
INO_EXT_NAME, INO_EXT_DSTREAM = 4, 8
S_IFMT, S_IFREG, S_IFDIR = 0xF000, 0x8000, 0x4000
UF_COMPRESSED = 0x20
FS_UNENCRYPTED = 0x1
OID_MASK = (1 << 60) - 1


def fletcher64(block):
    """APFS object checksum: Fletcher-64 over everything after the first 8 bytes."""
    words = array("I")
    words.frombytes(block[8:])
    s1 = s2 = 0
    m = 0xFFFFFFFF
    for w in words:
        s1 = (s1 + w) % m
        s2 = (s2 + s1) % m
    c1 = m - ((s1 + s2) % m)
    c2 = m - ((s1 + c1) % m)
    return c2 << 32 | c1


def fletcher64_ok(block):
    return fletcher64(block) == struct.unpack_from("<Q", block, 0)[0]


def find_container_superblock(read, limit=2048, bs=4096):
    """Block 0 wiped: look through the first blocks (the checkpoint area) for a container superblock."""
    for i in range(1, limit):
        blk = read(i * bs, bs)
        if blk[32:36] == b"NXSB" and obj_type(blk) == OBJ_NX and fletcher64_ok(blk):
            return i * bs, blk
    return None


def obj_type(block):
    return struct.unpack_from("<I", block, 24)[0] & 0xFFFF


class ApfsFS:
    name = "APFS"

    def __init__(self, vol, boot=None):
        self.vol = vol
        self.notes = []
        b0 = vol.read(0, 4096)
        if b0[32:36] != b"NXSB" or not fletcher64_ok(b0):
            found = find_container_superblock(vol.read)
            if found is None:
                raise ValueError("not an APFS container (no container superblock with a good checksum)")
            b0 = found[1]
            self.notes.append("block 0 is wiped or damaged; started from a checkpoint copy of the superblock")
        self.bs = struct.unpack_from("<I", b0, 36)[0]
        if self.bs not in (4096, 8192, 16384, 32768, 65536):
            raise ValueError("APFS block size makes no sense")
        self.nx = self._latest_superblock(b0)
        self.xid = struct.unpack_from("<Q", self.nx, 16)[0]
        self.omap = self._load_omap(struct.unpack_from("<Q", self.nx, 160)[0])
        self.volumes = []
        for k in range(100):
            oid = struct.unpack_from("<Q", self.nx, 184 + 8 * k)[0]
            if not oid:
                continue
            paddr = self._resolve(self.omap, oid)
            blk = self.block(paddr) if paddr else None
            if blk is None or blk[32:36] != b"APSB" or not fletcher64_ok(blk):
                self.notes.append(f"volume {k + 1}: its superblock is missing or damaged")
                continue
            self.volumes.append(blk)
        names = [self._volname(v) for v in self.volumes]
        self.label = names[0] if len(names) == 1 else ", ".join(n for n in names if n)

    # -- blocks and objects ------------------------------------------------------------------------------
    def block(self, n):
        return self.vol.read(n * self.bs, self.bs)

    def _latest_superblock(self, b0):
        """The newest container superblock with a good checksum in the checkpoint descriptor area."""
        best = b0 if fletcher64_ok(b0) else None
        base, count = struct.unpack_from("<Q", b0, 112)[0], struct.unpack_from("<I", b0, 104)[0] & 0x7FFFFFFF
        for i in range(min(count, 4096)):
            blk = self.block(base + i)
            if obj_type(blk) == OBJ_NX and blk[32:36] == b"NXSB" and fletcher64_ok(blk):
                if best is None or struct.unpack_from("<Q", blk, 16)[0] > struct.unpack_from("<Q", best, 16)[0]:
                    best = blk
        if best is None:
            raise ValueError("no APFS container superblock with a good checksum")
        if best is not b0:
            self.notes.append("used the newest checkpoint copy of the container superblock")
        return best

    def _btree(self, root_paddr, resolve=None):
        """All (key, value) pairs of a B-tree, in order. resolve maps child ids to blocks (virtual trees)."""
        out, stack, seen = [], [root_paddr], set()
        bad = 0
        while stack:
            paddr = stack.pop()
            if paddr in seen or not paddr:
                continue
            seen.add(paddr)
            nd = self.block(paddr)
            if obj_type(nd) not in (OBJ_BTREE, OBJ_BTREE_NODE) or not fletcher64_ok(nd):
                bad += 1
                continue
            flags, level, nkeys = struct.unpack_from("<HHI", nd, 32)
            toff, tlen = struct.unpack_from("<HH", nd, 40)
            key_start = 56 + toff + tlen
            val_end = self.bs - (40 if flags & BTNODE_ROOT else 0)
            fixed = flags & BTNODE_FIXED
            ksize, vsize = (16, 16) if fixed else (0, 0)
            children = []
            for i in range(nkeys):
                if fixed:
                    k_off, v_off = struct.unpack_from("<HH", nd, 56 + toff + 4 * i)
                    k_len, v_len = ksize, (8 if level else vsize)
                else:
                    k_off, k_len, v_off, v_len = struct.unpack_from("<HHHH", nd, 56 + toff + 8 * i)
                key = nd[key_start + k_off:key_start + k_off + k_len]
                val = nd[val_end - v_off:val_end - v_off + v_len]
                if level:
                    child = struct.unpack_from("<Q", val, 0)[0]
                    children.append(resolve(child) if resolve else child)
                else:
                    out.append((key, val))
            stack.extend(reversed(children))
        if bad:
            self.notes.append(f"{bad} B-tree node(s) are damaged (checksum); some files may be missing")
        return out

    def _load_omap(self, omap_paddr):
        """{oid: [(xid, paddr, flags)]} from an object map."""
        om = self.block(omap_paddr)
        if obj_type(om) != OBJ_OMAP or not fletcher64_ok(om):
            raise ValueError("the APFS object map is damaged")
        tree = struct.unpack_from("<Q", om, 48)[0]
        out = {}
        for key, val in self._btree(tree):
            oid, xid = struct.unpack_from("<QQ", key, 0)
            flags, _, paddr = struct.unpack_from("<IIQ", val, 0)
            out.setdefault(oid, []).append((xid, paddr, flags))
        return out

    def _resolve(self, omap, oid, max_xid=None):
        best = None
        for xid, paddr, flags in omap.get(oid, ()):
            if (max_xid is None or xid <= max_xid) and (best is None or xid > best[0]):
                best = (xid, paddr, flags)
        if best is None or best[2] & 1:                      # missing, or OMAP_VAL_DELETED
            return None
        return best[1]

    @staticmethod
    def _volname(apsb):
        return apsb[704:960].split(b"\0")[0].decode("utf-8", "replace")

    # -- files ---------------------------------------------------------------------------------------------
    def entries(self):
        out = []
        many = len(self.volumes) > 1
        for apsb in self.volumes:
            name = self._volname(apsb)
            prefix = f"/{name or 'volume'}" if many else ""
            fs_flags, = struct.unpack_from("<Q", apsb, 264)
            if not fs_flags & FS_UNENCRYPTED:
                self.notes.append(f"volume '{name}' is encrypted (FileVault or an encrypted drive): its files "
                                  f"cannot be listed without the password")
                continue
            vomap = self._load_omap(struct.unpack_from("<Q", apsb, 128)[0])
            root = self._resolve(vomap, struct.unpack_from("<Q", apsb, 136)[0], self.xid)
            if root is None:
                self.notes.append(f"volume '{name}': its file tree cannot be found")
                continue
            records = self._btree(root, resolve=lambda oid: self._resolve(vomap, oid, self.xid))
            out += self._files(records, prefix)
        return out

    def _files(self, records, prefix):
        inodes, children, extents, compressed = {}, {}, {}, set()
        for key, val in records:
            hdr, = struct.unpack_from("<Q", key, 0)
            oid, kind = hdr & OID_MASK, hdr >> 60
            if kind == J_INODE and len(val) >= 92:
                inodes[oid] = self._inode(val)
            elif kind == J_DREC:
                nm = self._drec_name(key)
                if nm is not None and len(val) >= 18:
                    child, = struct.unpack_from("<Q", val, 0)
                    children.setdefault(oid, []).append((nm, child))
            elif kind == J_EXTENT and len(key) >= 16 and len(val) >= 16:
                logical, = struct.unpack_from("<Q", key, 8)
                lf, phys = struct.unpack_from("<QQ", val, 0)
                extents.setdefault(oid, []).append((logical, lf & ((1 << 56) - 1), phys))
            elif kind == J_XATTR and b"com.apple.decmpfs" in key:
                compressed.add(oid)
        out = []
        stack, seen = [(ROOT_DIR, prefix)], {ROOT_DIR}
        while stack:
            d, path = stack.pop()
            for nm, child in sorted(children.get(d, [])):
                ino = inodes.get(child)
                if ino is None:
                    continue
                p = f"{path}/{nm.replace('/', '_')}"
                kind = ino["mode"] & S_IFMT
                if kind == S_IFDIR:
                    out.append(Entry(p, 0, True, False, mtime=ino["mtime"]))
                    if child not in seen:
                        seen.add(child)
                        stack.append((child, p))
                elif kind == S_IFREG:
                    e = Entry(p, ino["size"], False, False, mtime=ino["mtime"])
                    if ino["bsd_flags"] & UF_COMPRESSED or child in compressed:
                        e.readable = False
                        e.notes.append("compressed by macOS (decmpfs): salvage cannot decode these yet")
                    else:
                        e.extents = self._extents(extents.get(ino["private_id"], []), ino["size"])
                    out.append(e)
        return out

    def _inode(self, val):
        private_id, = struct.unpack_from("<Q", val, 8)
        mtime_ns, = struct.unpack_from("<Q", val, 24)
        bsd_flags, = struct.unpack_from("<I", val, 68)
        mode, = struct.unpack_from("<H", val, 80)
        size = 0
        nx, used = struct.unpack_from("<HH", val, 92) if len(val) >= 96 else (0, 0)
        pos = 96 + 4 * nx
        for k in range(nx):
            xtype, _, xsize = struct.unpack_from("<BBH", val, 96 + 4 * k)
            if xtype == INO_EXT_DSTREAM and pos + 8 <= len(val):
                size, = struct.unpack_from("<Q", val, pos)
            pos += (xsize + 7) & ~7
        return {"private_id": private_id, "mtime": mtime_ns / 1e9 if mtime_ns else None, "bsd_flags": bsd_flags,
                "mode": mode, "size": size}

    @staticmethod
    def _drec_name(key):
        if len(key) >= 12:
            ln = struct.unpack_from("<I", key, 8)[0] & 0x3FF          # hashed key: length + hash
            if len(key) == 12 + ln:
                return key[12:12 + ln].rstrip(b"\0").decode("utf-8", "replace")
        if len(key) >= 10:
            ln, = struct.unpack_from("<H", key, 8)                     # older plain key: length only
            if len(key) == 10 + ln:
                return key[10:10 + ln].rstrip(b"\0").decode("utf-8", "replace")
        return None

    def _extents(self, exts, size):
        out, expect = [], 0
        for logical, length, phys in sorted(exts):
            if logical > expect:
                out.append((None, logical - expect))
            out.append((None if phys == 0 else self.vol.start + phys * self.bs, length))
            expect = logical + length
        res, short = trim_extents(out, size)
        if short:
            res.append((None, short))
        return res
