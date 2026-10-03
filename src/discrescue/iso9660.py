"""Minimal ISO9660 + Joliet reader that tolerates unreadable sectors.

`read(lba)` returns the 2048 user bytes of a sector or None. Nothing here talks to
a drive, so the same code walks a live disc or a half-recovered image.
"""
import struct

SECTOR = 2048
JOLIET_ESCAPES = (b"%/@", b"%/C", b"%/E")


class Entry:
    __slots__ = ("path", "lba", "size", "is_dir", "xa_form2")

    def __init__(self, path, lba, size, is_dir, xa_form2=False):
        self.path, self.lba, self.size, self.is_dir = path, lba, size, is_dir
        self.xa_form2 = xa_form2         # file stored in mode 2 form 2 sectors (2324 bytes each)

    @property
    def sectors(self):
        if self.xa_form2:
            return max(1, -(-self.size // 2324)) if self.size else 0
        return -(-self.size // SECTOR)

    def __repr__(self):
        return f"Entry({self.path!r}, lba={self.lba}, size={self.size}, dir={self.is_dir})"


class Volume:
    def __init__(self, label, joliet, root_lba, root_size, block_count):
        self.label, self.joliet = label, joliet
        self.root_lba, self.root_size, self.block_count = root_lba, root_size, block_count


def find_volume(read, base=0):
    """Look at the volume descriptors from base+16; prefers Joliet. None if no ISO9660."""
    pvd = svd = None
    for i in range(16, 32):
        d = read(base + i)
        if d is None:
            continue
        if d[1:6] != b"CD001":
            break
        if d[0] == 1 and pvd is None:
            pvd = d
        elif d[0] == 2 and d[88:91] in JOLIET_ESCAPES and svd is None:
            svd = d
        elif d[0] == 255:
            break
    desc = svd or pvd
    if desc is None:
        return None
    label_raw = (pvd or svd)[40:72]
    try:
        label = label_raw.decode("ascii").strip() if pvd else label_raw.decode("utf-16-be").strip()
    except UnicodeDecodeError:
        label = label_raw.decode("latin-1").strip()
    root_lba = struct.unpack_from("<I", desc, 156 + 2)[0]
    root_size = struct.unpack_from("<I", desc, 156 + 10)[0]
    blocks = struct.unpack_from("<I", desc, 80)[0]
    return Volume(label, svd is not None, root_lba, root_size, blocks)


def walk(read, vol, max_depth=16, problems=None):
    """All files and folders as Entry objects. Unreadable directory sectors go into `problems`."""
    out = []
    seen = set()

    def visit(lba, size, path, depth):
        if depth > max_depth or lba in seen:
            return
        seen.add(lba)
        for s in range(-(-size // SECTOR)):
            data = read(lba + s)
            if data is None:
                if problems is not None:
                    problems.append(f"folder '{path or '/'}' sector {lba + s} unreadable; "
                                    f"some entries in it may be missing")
                continue
            pos = 0
            while pos < SECTOR - 33 and data[pos]:
                rl = data[pos]
                if pos + rl > SECTOR or rl < 34:
                    break
                ext = struct.unpack_from("<I", data, pos + 2)[0]
                sz = struct.unpack_from("<I", data, pos + 10)[0]
                flags = data[pos + 25]
                nl = data[pos + 32]
                raw = data[pos + 33:pos + 33 + nl]
                su = data[pos + 33 + nl + (1 - nl % 2):pos + rl]   # system use (XA lives here)
                pos += rl
                if raw in (b"\x00", b"\x01"):
                    continue
                if vol.joliet:
                    name = raw.decode("utf-16-be", "replace")
                else:
                    name = raw.decode("ascii", "replace")
                name = name.split(";")[0].rstrip(".") if not flags & 2 else name
                full = f"{path}/{name}"
                xa2 = len(su) >= 14 and su[6:8] == b"XA" and bool(su[4] & 0x10)
                if flags & 2:
                    out.append(Entry(full + "/", ext, sz, True))
                    visit(ext, sz, full, depth + 1)
                else:
                    out.append(Entry(full, ext, sz, False, xa2))
    visit(vol.root_lba, vol.root_size, "", 0)
    return out


def has(entries, *paths):
    names = {e.path.upper().rstrip("/") for e in entries}
    return all(p.upper() in names for p in paths)
