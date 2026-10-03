"""Optical drive access: one interface, a real Windows drive behind it.

Read modes follow IOCTL_CDROM_RAW_READ's TRACK_MODE_TYPE:
  XA    mode 2 form 2 sectors (Video CD video), 2352 bytes each, no ECC
  CDDA  audio sectors, 2352 bytes each
  C2    raw 2352 bytes + 296 bytes of per-byte error flags (294 flag bytes,
        one bit per data byte, MSB first, then the block-error byte and a pad)
"Cooked" reads go through ReadFile and return the 2048 user bytes of a form 1 /
mode 1 / DVD sector, already corrected by the drive (or an error, never silent
garbage).
"""
import struct

from . import winapi as w

COOKED = 2048
RAW = 2352
C2_EXTRA = 296
C2_FLAGS = 294

YELLOW2, XA, CDDA, C2 = 0, 1, 2, 4

# One IOCTL may move at most 64 KB; these were measured on a TSSTcorp SN-S083F.
MAX_CHUNK = {"cooked": 32, XA: 26, CDDA: 26, C2: 24}

PROFILES = {
    0x08: ("CD", "CD-ROM (pressed)"), 0x09: ("CD", "CD-R"), 0x0A: ("CD", "CD-RW"),
    0x10: ("DVD", "DVD-ROM (pressed)"), 0x11: ("DVD", "DVD-R"), 0x12: ("DVD", "DVD-RAM"),
    0x13: ("DVD", "DVD-RW"), 0x14: ("DVD", "DVD-RW (sequential)"), 0x15: ("DVD", "DVD-R DL"),
    0x16: ("DVD", "DVD-R DL (jump)"), 0x1A: ("DVD", "DVD+RW"), 0x1B: ("DVD", "DVD+R"),
    0x2A: ("DVD", "DVD+RW DL"), 0x2B: ("DVD", "DVD+R DL"),
    0x40: ("BD", "BD-ROM"), 0x41: ("BD", "BD-R"), 0x42: ("BD", "BD-R (random)"),
    0x43: ("BD", "BD-RE"),
}


class DriveLost(Exception):
    """The drive stopped answering (unplugged, tray opened, disc changed)."""


class TocEntry:
    __slots__ = ("number", "start", "data", "session")

    def __init__(self, number, start, data, session=1):
        self.number, self.start, self.data, self.session = number, start, data, session

    def __repr__(self):
        return f"TocEntry({self.number}, {self.start}, {'data' if self.data else 'audio'})"


def parse_toc(buf):
    """CDROM_TOC from READ_TOC_EX format 0 with LBA addresses -> entries incl. lead-out (0xAA)."""
    if not buf or len(buf) < 4:
        return []
    length = struct.unpack(">H", buf[0:2])[0]
    n = max(0, min((length - 2) // 8, (len(buf) - 4) // 8))
    out = []
    for i in range(n):
        e = buf[4 + i * 8: 12 + i * 8]
        control = e[1] & 0x0F
        out.append(TocEntry(e[2], struct.unpack(">I", e[4:8])[0], bool(control & 4)))
    return out


class Drive:
    """What the rest of the tool needs from a drive. Reads return (data, 0) or (None, err)."""
    name = "drive"
    model = ""

    def sectors(self):
        raise NotImplementedError

    def profile(self):
        """MMC current profile number, or None if the drive will not say."""
        return None

    def toc(self):
        """List of TocEntry including the lead-out (number 0xAA); [] if none."""
        return []

    def last_session_start(self):
        return 0

    def read_cooked(self, lba, count):
        raise NotImplementedError

    def read_raw(self, lba, count, mode):
        raise NotImplementedError

    def reopen(self):
        pass

    def close(self):
        pass


class WinDrive(Drive):
    def __init__(self, letter, lock=True):
        letter = letter.strip().rstrip(":\\/").upper()
        if len(letter) != 1 or not letter.isalpha():
            raise ValueError(f"not a drive letter: {letter!r}")
        self.name = f"{letter}:"
        self.path = rf"\\.\{letter}:"
        self.want_lock = lock
        self.locked = False
        self.h = None
        self.reopen()
        self.model = self._model()

    def reopen(self):
        w.close(self.h)
        self.h, err = w.open_read(self.path)
        if not self.h:
            raise DriveLost(f"cannot open {self.name} (Windows error {err})")
        w.ioctl(self.h, w.FSCTL_ALLOW_EXTENDED_DASD_IO)
        if self.want_lock:
            # keeps Explorer and antivirus from reading the disc while we work; harmless if refused
            self.locked = w.ioctl(self.h, w.FSCTL_LOCK_VOLUME)[0] is not None

    def close(self):
        if self.h and self.locked:
            w.ioctl(self.h, w.FSCTL_UNLOCK_VOLUME)
        w.close(self.h)
        self.h = None

    def _model(self):
        # STORAGE_PROPERTY_QUERY{StorageDeviceProperty, PropertyStandardQuery}
        buf, err = w.ioctl(self.h, w.IOCTL_STORAGE_QUERY_PROPERTY, struct.pack("<II4x", 0, 0), 1024)
        if not buf or len(buf) < 24:
            return ""

        def s(off):
            if not off or off >= len(buf):
                return ""
            return buf[off:buf.index(b"\0", off)].decode("ascii", "replace").strip()
        vendor, product, rev = (s(struct.unpack_from("<I", buf, o)[0]) for o in (12, 16, 20))
        return " ".join(x for x in (vendor, product, rev) if x)

    def sectors(self):
        toc = self.toc()
        lead = [e for e in toc if e.number == 0xAA]
        if lead and lead[0].start:
            return lead[0].start
        buf, err = w.ioctl(self.h, w.IOCTL_DISK_GET_LENGTH_INFO, None, 8)
        if buf is None:
            raise DriveLost(f"cannot read the disc size (Windows error {err}); is a disc inserted?")
        return struct.unpack("<q", buf)[0] // COOKED

    def profile(self):
        # GET_CONFIGURATION_IOCTL_INPUT{Feature 0, RequestType ALL}, header only
        buf, err = w.ioctl(self.h, w.IOCTL_CDROM_GET_CONFIGURATION,
                           struct.pack("<HHIQQ", 0, 0, 0, 0, 0), 8)
        if buf and len(buf) >= 8:
            return struct.unpack(">H", buf[6:8])[0]
        return None

    def toc(self):
        buf, err = w.ioctl(self.h, w.IOCTL_CDROM_READ_TOC_EX, bytes([0, 0, 0, 0]), 804)
        return parse_toc(buf)

    def last_session_start(self):
        buf, err = w.ioctl(self.h, w.IOCTL_CDROM_READ_TOC_EX, bytes([1, 0, 0, 0]), 12)
        if buf and len(buf) >= 12:
            return struct.unpack(">I", buf[8:12])[0]
        return 0

    def read_cooked(self, lba, count):
        return w.read_at(self.h, lba * COOKED, count * COOKED)

    def read_raw(self, lba, count, mode):
        size = (RAW + C2_EXTRA if mode == C2 else RAW) * count
        buf, err = w.ioctl(self.h, w.IOCTL_CDROM_RAW_READ,
                           struct.pack("<qII", lba * COOKED, count, mode), size)
        if buf is None:
            return None, err
        if len(buf) != size:
            return None, -1
        return buf, 0
