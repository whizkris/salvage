"""What is on a disk: partition table, partitions, filesystems, encryption. Read-only.

Only the first sectors of the disk and of each partition are read, so identifying
a failing disk costs a handful of reads. Everything is described in bytes, so 512-
and 4096-byte-sector disks look the same to the rest of the tool.
"""
import hashlib
import json
import struct
import uuid

from . import blockdev
from .disc import DiscInfo, Track

GPT_TYPES = {
    "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7": "Windows data",
    "c12a7328-f81f-11d2-ba4b-00a0c93ec93b": "EFI system",
    "e3c9e316-0b5c-4db8-817d-f92df00215ae": "Microsoft reserved",
    "de94bba4-06d1-4d40-a16a-bfd50179d6ac": "Windows recovery",
    "5808c8aa-7e8f-42e0-85d2-e1e90434cfb3": "Windows LDM metadata",
    "af9b60a0-1431-4f62-bc68-3311714a69ad": "Windows LDM data",
    "0fc63daf-8483-4772-8e79-3d69d8477de4": "Linux data",
    "0657fd6d-a4ab-43c4-84e5-0933c84b4f4f": "Linux swap",
    "e6d6d379-f507-44c2-a23c-238f2a3df928": "Linux LVM",
    "48465300-0000-11aa-aa11-00306543ecac": "Apple HFS+",
    "7c3457ef-0000-11aa-aa11-00306543ecac": "Apple APFS",
    "426f6f74-0000-11aa-aa11-00306543ecac": "Apple boot",
}
MBR_TYPES = {0x01: "FAT12", 0x04: "FAT16", 0x06: "FAT16", 0x07: "NTFS/exFAT", 0x0B: "FAT32",
             0x0C: "FAT32", 0x0E: "FAT16", 0x11: "hidden FAT12", 0x17: "hidden NTFS",
             0x1B: "hidden FAT32", 0x1C: "hidden FAT32", 0x27: "Windows recovery",
             0x82: "Linux swap", 0x83: "Linux", 0x8E: "Linux LVM", 0xAF: "Apple HFS+",
             0xEE: "GPT protective", 0xEF: "EFI system"}
EXTENDED = {0x05, 0x0F, 0x85}

ENCRYPTED = {"BitLocker", "LUKS"}
SECTOR0_FS = {"BitLocker", "NTFS", "exFAT", "ReFS", "LUKS", "FAT32", "FAT16", "FAT12", "FAT"}


def detect_fs(head):
    """Filesystem from the first 4 KiB of a partition (or of the whole disk); None if unknown."""
    if len(head) < 1536:
        return None
    if head[3:11] == b"-FVE-FS-":
        return "BitLocker"
    if head[3:11] == b"NTFS    ":
        return "NTFS"
    if head[3:11] == b"EXFAT   ":
        return "exFAT"
    if head[3:7] == b"ReFS":
        return "ReFS"
    if head[0:6] == b"LUKS\xba\xbe":
        return "LUKS"
    if head[510:512] == b"\x55\xaa" and head[82:90] == b"FAT32   ":
        return "FAT32"
    if head[510:512] == b"\x55\xaa" and head[54:59] in (b"FAT12", b"FAT16", b"FAT  "):
        return "FAT16" if head[54:59] == b"FAT16" else "FAT12" if head[54:59] == b"FAT12" else "FAT"
    if head[1080:1082] == b"\x53\xef":
        return "ext4" if struct.unpack_from("<I", head, 1024 + 0x60)[0] & 0x40 else "ext2/3"
    if head[1024:1026] in (b"H+", b"HX"):
        return "HFS+"
    if head[32:36] == b"NXSB":
        return "APFS"
    return None


def fs_label(fs, head):
    if fs == "FAT32":
        lab = head[71:82]
    elif fs and fs.startswith("FAT"):
        lab = head[43:54]
    elif fs and fs.startswith("ext") and len(head) >= 1160:
        return head[1144:1160].split(b"\0")[0].decode("utf-8", "replace")      # superblock volume name
    else:
        return ""
    lab = lab.decode("ascii", "replace").strip("\0 ")
    return "" if lab == "NO NAME" else lab


class Partition:
    def __init__(self, index, start, end, type_name, scheme, name=""):
        self.index, self.start, self.end = index, start, end        # byte offsets, end exclusive
        self.type_name, self.scheme, self.name = type_name, scheme, name
        self.fs = None
        self.label = ""
        self.boot_at = 0         # where the usable boot sector is, from the start (0, or a backup copy)

    def to_json(self):
        return dict(self.__dict__)

    @classmethod
    def from_json(cls, d):
        p = cls(d["index"], d["start"], d["end"], d["type_name"], d["scheme"], d.get("name", ""))
        p.fs, p.label, p.boot_at = d.get("fs"), d.get("label", ""), d.get("boot_at", 0)
        return p


def volume_length(fs, b):
    """Size in bytes a boot sector claims for its volume, or 0."""
    bps = struct.unpack_from("<H", b, 11)[0]
    if fs == "exFAT":
        return struct.unpack_from("<Q", b, 72)[0] << b[108]
    if bps not in (512, 1024, 2048, 4096):
        return 0
    if fs == "NTFS":
        return (struct.unpack_from("<Q", b, 40)[0] + 1) * bps      # + the backup boot sector
    tot16, tot32 = struct.unpack_from("<H", b, 19)[0], struct.unpack_from("<I", b, 32)[0]
    return (tot16 or tot32) * bps


def probe_backup(read_bytes, start, length):
    """A filesystem's spare boot sector when the first one is gone: (fs, offset from start, sector) or None.

    FAT32 keeps a copy at the sector its BPB names (normally 6), exFAT a whole backup boot region
    from sector 12, NTFS a copy in the volume's last sector. A candidate only counts if its own
    fields agree with where it was found."""
    for rel in (6 * 512, 12 * 512, 12 * 4096, length - 512, length - 4096):
        if not 0 < rel < length:
            continue
        b = read_bytes(start + rel, 512)
        if not b:
            continue
        fs = detect_fs(b + bytes(1536))
        if fs == "FAT32" and struct.unpack_from("<H", b, 50)[0] * struct.unpack_from("<H", b, 11)[0] == rel:
            return fs, rel, b
        if fs == "exFAT" and rel == 12 << b[108]:
            return fs, rel, b
        if fs == "NTFS" and volume_length(fs, b) - struct.unpack_from("<H", b, 11)[0] == rel:
            return fs, rel, b
    from .fs.apfs import find_container_superblock          # APFS: copies in the checkpoint area
    found = find_container_superblock(lambda off, n: read_bytes(start + off, n) or bytes(n), limit=64)
    if found:
        return "APFS", found[0], found[1]
    return None


def scan_partitions(read_bytes, size, notes, step=1 << 20, max_probes=1 << 18):
    """No partition table: look for volumes by their boot sectors (sector 63, then every 1 MiB)."""
    parts, probes = [], 0
    off = 63 * 512
    while off < size and probes < max_probes:
        probes += 1
        b = read_bytes(off, 512)
        fs = detect_fs(b + bytes(1536)) if b else None
        length = volume_length(fs, b) if fs in ("FAT32", "FAT16", "FAT12", "exFAT", "NTFS") else 0
        if length and off + length <= size + 4096:
            p = Partition(len(parts) + 1, off, min(off + length, size), "found by its boot sector", "found")
            p.fs, p.label = fs, fs_label(fs, b + bytes(1536))
            parts.append(p)
            off = -(-(off + length) // step) * step
            continue
        off = step if off < step else off + step
    if probes >= max_probes and off < size:
        notes.append(f"searched the first {off >> 30} GiB for lost partitions; run on a copy of the rest "
                     f"separately if more are expected")
    return parts


def _rebuild_layout(info, read_bytes, bs):
    """Sector 0 holds no partition table: try the GPT, a whole-disk backup boot sector, then a search."""
    gpt = parse_gpt(read_bytes, bs, info.size, [])
    if gpt:
        info.scheme = "GPT"
        info.notes.append("sector 0 (the protective MBR) is wiped or unreadable, but the GPT survived")
        return gpt
    found = probe_backup(read_bytes, 0, info.size)
    if found:
        info.scheme = "none"
        p = Partition(1, 0, info.size, "whole disk", "none")
        p.fs, p.boot_at, boot = found
        p.label = fs_label(p.fs, boot)
        info.notes.append("the boot sector at the start is wiped or damaged; salvage uses the filesystem's "
                          "backup copy")
        return [p]
    parts = scan_partitions(read_bytes, info.size, info.notes)
    if parts:
        info.scheme = "found"
        info.notes.append(f"the partition table is gone; found {len(parts)} partition(s) by searching for "
                          f"their boot sectors")
    else:
        info.notes.append("no partition table found (blank, wiped, or damaged at the start)")
    return parts


def parse_mbr(sec0, read_bytes, bs):
    if sec0[510:512] != b"\x55\xaa":
        return None
    parts = []
    for i in range(4):
        e = sec0[446 + 16 * i: 462 + 16 * i]
        ptype = e[4]
        start, count = struct.unpack_from("<II", e, 8)
        if ptype == 0 or count == 0:
            continue
        if ptype == 0xEE:
            return "gpt"
        if ptype in EXTENDED:
            parts.extend(_walk_ebr(start, read_bytes, bs, len(parts)))
            continue
        parts.append(Partition(len(parts) + 1, start * bs, (start + count) * bs,
                               MBR_TYPES.get(ptype, f"type 0x{ptype:02X}"), "MBR"))
    return parts


def _walk_ebr(ext_start, read_bytes, bs, numbered, limit=128):
    out, ebr = [], ext_start
    for _ in range(limit):
        sec = read_bytes(ebr * bs, 512)
        if not sec or sec[510:512] != b"\x55\xaa":
            break
        ptype = sec[446 + 4]
        start, count = struct.unpack_from("<II", sec, 446 + 8)
        if ptype and count:
            out.append(Partition(numbered + len(out) + 1, (ebr + start) * bs, (ebr + start + count) * bs,
                                 MBR_TYPES.get(ptype, f"type 0x{ptype:02X}"), "MBR (logical)"))
        nxt = struct.unpack_from("<I", sec, 462 + 8)[0]
        if not sec[462 + 4] or not nxt:
            break
        ebr = ext_start + nxt
    return out


def parse_gpt(read_bytes, bs, total_bytes, notes):
    hdr = read_bytes(bs, 512)
    if not hdr or hdr[0:8] != b"EFI PART":
        notes.append("the GPT header (sector 1) is unreadable or missing; trying the backup copy")
        hdr = read_bytes(total_bytes - bs, 512)
        if not hdr or hdr[0:8] != b"EFI PART":
            notes.append("the backup GPT header is unreadable too; partitions unknown")
            return []
    entries_lba, n, size = struct.unpack_from("<QII", hdr, 72)
    n, size = min(n, 512), size or 128
    table = read_bytes(entries_lba * bs, n * size)
    if not table:
        notes.append("the GPT partition list is unreadable; partitions unknown")
        return []
    parts = []
    for i in range(n):
        e = table[i * size:(i + 1) * size]
        if len(e) < 128 or e[0:16] == bytes(16):
            continue
        t = str(uuid.UUID(bytes_le=e[0:16]))
        first, last = struct.unpack_from("<QQ", e, 32)
        name = e[56:128].decode("utf-16-le", "replace").split("\0")[0]
        parts.append(Partition(len(parts) + 1, first * bs, (last + 1) * bs, GPT_TYPES.get(t, f"type {t}"),
                               "GPT", name))
    return parts


class DiskInfo(DiscInfo):
    """Same shape as DiscInfo (one cooked 'track' spanning the disk) plus disk details."""
    source = "disk"

    def __init__(self):
        super().__init__()
        self.media = "disk"
        self.kind = "disk"
        self.block_size = 512
        self.size = 0
        self.serial = ""
        self.bus = "unknown"
        self.ssd = None
        self.trim = None
        self.disk_number = None
        self.scheme = None          # "MBR", "GPT", "none" (filesystem on the whole disk), None (unknown)
        self.partitions = []

    def fingerprint(self):
        key = json.dumps([self.drive_model, self.serial, self.size, self.block_size])
        return hashlib.sha256(key.encode()).hexdigest()[:16]

    def partition_at(self, byte_offset):
        for p in self.partitions:
            if p.start <= byte_offset < p.end:
                return p
        return None

    def to_json(self):
        d = super().to_json()
        d.update(source="disk", block_size=self.block_size, size=self.size, serial=self.serial, bus=self.bus,
                 ssd=self.ssd, trim=self.trim, disk_number=self.disk_number, scheme=self.scheme,
                 partitions=[p.to_json() for p in self.partitions], fingerprint=self.fingerprint())
        return d

    @classmethod
    def from_json(cls, d):
        i = super().from_json(d)
        for k in ("block_size", "size", "serial", "bus", "ssd", "trim", "disk_number", "scheme"):
            setattr(i, k, d.get(k, getattr(i, k)))
        i.partitions = [Partition.from_json(p) for p in d.get("partitions", [])]
        return i


def identify(dev, log=print):
    """dev: a WinDisk / FileDevice / FakeDisk (read_cooked in its own sector size)."""
    info = DiskInfo()
    props = getattr(dev, "props", {})
    info.drive_model = dev.model
    info.serial = props.get("serial", "")
    info.bus = props.get("bus", "unknown")
    info.ssd, info.trim = props.get("ssd"), props.get("trim")
    info.disk_number = getattr(dev, "number", None)
    info.block_size = bs = dev.sector_size
    info.sectors = dev.sectors()
    info.size = getattr(dev, "size", info.sectors * bs)
    info.tracks = [Track(1, 0, info.sectors, False, "cooked")]
    kind = blockdev.kind_of({"bus": info.bus, "ssd": info.ssd, "removable": props.get("removable")})
    info.media_name = (f"{kind}, {blockdev.human_size(info.size)}"
                       + (f" ({info.bus})" if info.bus not in ("unknown", "file") else ""))
    if info.bus == "file":
        info.media_name = f"image file, {blockdev.human_size(info.size)}"

    def read_bytes(off, n):
        """Bytes at a byte offset, or None if any sector in the way is unreadable."""
        if off < 0 or off >= info.size:
            return None
        first, last = off // bs, (off + n - 1) // bs
        last = min(last, info.sectors - 1)
        data, err = dev.read_cooked(first, last - first + 1)
        if data is None:
            return None
        return data[off - first * bs: off - first * bs + n]

    head = read_bytes(0, 4096)
    if head is None:
        info.notes.append("the first sectors of the disk are unreadable")
    fs0 = detect_fs(head) if head else None
    # a boot-sector signature in sector 0 means no partition table; ext/HFS+/APFS magics sit past
    # sector 0, so only trust them there if sector 0 is not an MBR
    if fs0 and (fs0 in SECTOR0_FS or head[510:512] != b"\x55\xaa"):
        info.scheme = "none"
        p = Partition(1, 0, info.size, "whole disk", "none")
        p.fs, p.label = fs0, fs_label(fs0, head)
        info.partitions = [p]
    else:
        parts = parse_mbr(head[:512], read_bytes, bs) if head else None
        if parts == "gpt":
            info.scheme = "GPT"
            parts = parse_gpt(read_bytes, bs, info.size, info.notes)
        elif parts is not None:
            info.scheme = "MBR"
        else:
            parts = _rebuild_layout(info, read_bytes, bs)
        info.partitions = parts or []
    for p in info.partitions:
        if p.scheme == "none" or p.fs:
            continue
        ph = read_bytes(p.start, 4096)
        p.fs = detect_fs(ph) if ph else None
        if p.fs:
            p.label = fs_label(p.fs, ph)
            continue
        found = probe_backup(read_bytes, p.start, p.end - p.start)
        if found:
            p.fs, p.boot_at, boot = found
            p.label = fs_label(p.fs, boot)
            info.notes.append(f"partition {p.index}: its boot sector is wiped or damaged; salvage uses the "
                              f"filesystem's backup copy")
        elif ph is None:
            p.fs = "unreadable"
    info.label = next((p.label for p in info.partitions if p.label), "")
    info.filesystem = ", ".join(sorted({p.fs for p in info.partitions if p.fs})) or None

    if any(p.fs in ENCRYPTED for p in info.partitions):
        info.notes.append("encrypted (BitLocker / LUKS) partitions are copied as they are: you will need the "
                          "recovery key or password to open them from the image")
    if info.ssd and info.trim:
        info.notes.append("this is an SSD with TRIM: files deleted a while ago are usually erased by the drive "
                          "itself and cannot come back. Damaged or failing areas can still be copied")
    return info


LAYOUT_WORDS = {"none": "one filesystem on the whole disk",
                "found": "partition table lost; partitions found by searching"}


def describe(info):
    lines = [f"Device:     {info.drive_model or 'unknown model'}"
             + (f"  (disk {info.disk_number})" if info.disk_number is not None else ""),
             f"Kind:       {info.media_name}",
             f"Size:       {info.size:,} bytes = {info.sectors:,} sectors of {info.block_size} bytes"]
    if info.serial:
        lines.append(f"Serial:     {info.serial}")
    layout = LAYOUT_WORDS.get(info.scheme, info.scheme or "unknown")
    lines.append(f"Layout:     {layout}")
    for p in info.partitions:
        what = p.fs or "unknown filesystem"
        lab = f" '{p.label}'" if p.label else ""
        nm = f" [{p.name}]" if p.name and p.name != p.type_name else ""
        lines.append(f"  {p.index:>2}  {blockdev.human_size(p.end - p.start):>9}  {what}{lab}  "
                     f"({p.type_name}{nm})")
    for n in info.notes:
        lines.append(f"Note:       {n}")
    return "\n".join(lines)
