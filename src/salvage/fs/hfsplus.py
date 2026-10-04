"""HFS+ / HFSX: Mac-formatted drives (Mac OS Extended), Time Machine disks from before APFS.

Every file and folder is a record in the catalog, a B-tree whose leaf nodes are chained in order.
A file record holds the first 8 extents of its data; a file in more pieces keeps the rest in the
extents-overflow B-tree. Everything is big-endian, dates count from 1904, and names are stored
in Unicode decomposed form (é as e + accent), which is turned back into the usual form here.

Deleted files leave the catalog entirely (the B-tree is rebalanced), so on HFS+ deleted files come
back only by carving. Not decoded (reported, not extracted): files macOS compressed (decmpfs).
"""
import struct
import unicodedata

from . import Entry, trim_extents

MAC_EPOCH = 2082844800                 # seconds from 1904-01-01 to 1970-01-01
FOLDER, FILE = 1, 2
ROOT_PARENT, ROOT_ID = 1, 2
CATALOG_ID, EXTENTS_ID = 4, 3
UF_COMPRESSED = 0x20
SKIP_NAMES = {"\0\0\0\0HFS+ Private Data", ".HFS+ Private Directory Data\r", ".journal", ".journal_info_block"}


def mac_time(t):
    return t - MAC_EPOCH if t > MAC_EPOCH else None


class HfsPlusFS:
    name = "HFS+"

    def __init__(self, vol, boot=None):
        self.vol = vol
        vh = vol.read(1024, 512)
        if vh[0:2] not in (b"H+", b"HX"):
            raise ValueError("not an HFS+ volume header")
        self.kind = "HFSX" if vh[0:2] == b"HX" else "HFS+"
        self.bs, self.total_blocks = struct.unpack_from(">II", vh, 40)
        self.notes = []
        self.label = ""
        self._overflow = None
        self.extents_fork = vh[192:272]
        self.catalog = self._read_fork(vh[272:352], CATALOG_ID)

    # -- forks ----------------------------------------------------------------------------------------
    def _fork_extents(self, fork, file_id, fork_type=0):
        """[(start block, block count)] for a fork, including any extents-overflow records."""
        size, _, total = struct.unpack_from(">QII", fork, 0)
        ext = [struct.unpack_from(">II", fork, 16 + 8 * k) for k in range(8)]
        ext = [(s, c) for s, c in ext if c]
        have = sum(c for _, c in ext)
        if have < total and file_id != EXTENTS_ID:
            for start, count in self._overflow_for(file_id, fork_type):
                if have >= total:
                    break
                ext.append((start, count))
                have += count
            if have < total:
                self.notes.append(f"file {file_id}: part of its block list is missing")
        return size, ext

    def _read_fork(self, fork, file_id):
        size, ext = self._fork_extents(fork, file_id)
        data = b"".join(self.vol.read(s * self.bs, c * self.bs) for s, c in ext)
        return data[:size]

    def _overflow_for(self, file_id, fork_type):
        if self._overflow is None:
            self._overflow = {}
            tree = self._read_fork(self.extents_fork, EXTENTS_ID)
            for key, rec in self._leaf_records(tree):
                if len(key) < 10:
                    continue
                ftype, _, fid, start = struct.unpack_from(">BBII", key, 0)
                exts = [struct.unpack_from(">II", rec, 8 * k) for k in range(8)]
                self._overflow.setdefault((fid, ftype), []).append((start, [(s, c) for s, c in exts if c]))
        out = []
        for _, exts in sorted(self._overflow.get((file_id, fork_type), [])):
            out += exts
        return out

    # -- B-trees ---------------------------------------------------------------------------------------
    def _leaf_records(self, tree):
        """(key bytes after the length field, record bytes) for every record in every leaf node."""
        if len(tree) < 512:
            return
        first_leaf, = struct.unpack_from(">I", tree, 14 + 10)
        node_size, = struct.unpack_from(">H", tree, 14 + 18)
        if node_size < 512 or node_size & (node_size - 1):
            self.notes.append("the B-tree header is damaged")
            return
        node, seen = first_leaf, set()
        while node and node not in seen and (node + 1) * node_size <= len(tree):
            seen.add(node)
            nd = tree[node * node_size:(node + 1) * node_size]
            flink, = struct.unpack_from(">I", nd, 0)
            kind = struct.unpack_from(">b", nd, 8)[0]
            count, = struct.unpack_from(">H", nd, 10)
            if kind != -1:                                 # not a leaf: the chain is broken
                self.notes.append("the catalog's leaf chain is broken; some files may be missing")
                return
            offs = [struct.unpack_from(">H", nd, node_size - 2 * (i + 1))[0] for i in range(count + 1)]
            for i in range(count):
                a, b = offs[i], offs[i + 1]
                if not 14 <= a < b <= node_size:
                    continue
                klen, = struct.unpack_from(">H", nd, a)
                key = nd[a + 2:a + 2 + klen]
                start = a + 2 + klen
                start += start & 1
                yield key, nd[start:b]
            node = flink

    # -- the walk -------------------------------------------------------------------------------------
    def entries(self):
        folders = {}          # folder id -> (parent id, name)
        files = []            # (parent id, name, record)
        private = {}          # hard-link targets: "iNode123" -> record
        private_dir = None
        for key, rec in self._leaf_records(self.catalog):
            if len(key) < 6 or len(rec) < 2:
                continue
            parent, nlen = struct.unpack_from(">IH", key, 0)
            name = key[6:6 + 2 * nlen].decode("utf-16-be", "replace")
            rtype, = struct.unpack_from(">h", rec, 0)
            if rtype == FOLDER and len(rec) >= 20:
                fid, = struct.unpack_from(">I", rec, 8)
                folders[fid] = (parent, name, struct.unpack_from(">I", rec, 16)[0])
                if parent == ROOT_PARENT:
                    self.label = unicodedata.normalize("NFC", name)
                if name == "\0\0\0\0HFS+ Private Data":
                    private_dir = fid
            elif rtype == FILE and len(rec) >= 248:
                files.append((parent, name, rec))
        for parent, name, rec in files:
            if parent == private_dir and name.startswith("iNode"):
                private[name] = rec

        paths = {ROOT_ID: ""}

        def path_of(fid, depth=0):
            if fid in paths:
                return paths[fid]
            if fid not in folders or depth > 512:
                return None
            parent, name, _ = folders[fid]
            pp = path_of(parent, depth + 1)
            if pp is None:
                pp = "/$orphans"
            paths[fid] = f"{pp}/{clean(name)}"
            return paths[fid]

        out = []
        for fid, (parent, name, mtime) in folders.items():
            if fid == ROOT_ID or name in SKIP_NAMES or parent != ROOT_ID and folders.get(parent, ("", "", 0))[1] in SKIP_NAMES:
                continue
            p = path_of(fid)
            if p:
                out.append(Entry(p, 0, True, False, mtime=mac_time(mtime)))
        for parent, name, rec in files:
            if parent == private_dir or (parent == ROOT_ID and name in SKIP_NAMES):
                continue
            pp = path_of(parent)
            if pp is None:
                pp = "/$orphans"
            file_id, = struct.unpack_from(">I", rec, 8)
            mtime, = struct.unpack_from(">I", rec, 16)
            fd_type, fd_creator = rec[48:52], rec[52:56]
            if fd_type == b"hlnk" and fd_creator == b"hfs+":           # a hard link: data lives elsewhere
                target = private.get(f"iNode{struct.unpack_from('>I', rec, 44)[0]}")
                if target is not None:
                    rec = target
                    file_id, = struct.unpack_from(">I", rec, 8)
            size, ext = self._fork_extents(rec[88:168], file_id)
            e = Entry(f"{pp}/{clean(name)}", size, False, False, mtime=mac_time(mtime))
            if rec[41] & UF_COMPRESSED:
                e.readable = False
                e.notes.append("compressed by macOS (decmpfs): salvage cannot decode these yet")
            else:
                raw = [(self.vol.start + s * self.bs, c * self.bs) for s, c in ext]
                e.extents, short = trim_extents(raw, size)
                if short:
                    e.notes.append("part of its block list is missing")
            out.append(e)
        return out


def clean(name):
    """Mac names: composed Unicode for Windows, and no path separator inside a name."""
    return unicodedata.normalize("NFC", name).replace("/", "_")
