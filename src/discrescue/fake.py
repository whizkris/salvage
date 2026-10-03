"""A pretend optical drive for tests and demos, modelled on a real damaged disc.

What it imitates (all observed on a TSSTcorp SN-S083F in Oct 2026):
  * a dead sector fails with Windows error 23, and so does any chunk containing it
  * reading a sector with the wrong mode fails with error 1 (cooked on form 2,
    raw XA on form 1)
  * raw reads of a damaged sector return wrong bytes WITHOUT an error; only the C2
    flags tell: 'flaky' bytes are wrong (and flagged) on some reads and right (and
    unflagged) on others, 'gone' bytes are wrong and flagged on every read
  * cooked sectors are protected by the drive's ECC: damage means an error, never garbage
"""
import hashlib
import random
import struct

from . import drive as dv
from . import winapi as w

SYNC = b"\x00" + b"\xff" * 10 + b"\x00"


def bcd(n):
    return ((n // 10) << 4) | (n % 10)


def msf_header(lba, mode):
    a = lba + 150
    return bytes([bcd(a // 4500), bcd(a // 75 % 60), bcd(a % 75), mode])


def scr_bytes(seconds):
    """MPEG-1 pack header (12 bytes) with the given system clock."""
    scr = int(seconds * 90000)
    b = bytearray(12)
    b[0:4] = b"\x00\x00\x01\xba"
    b[4] = 0x21 | ((scr >> 29) & 0x0E)
    b[5] = (scr >> 22) & 0xFF
    b[6] = 0x01 | ((scr >> 14) & 0xFE)
    b[7] = (scr >> 7) & 0xFF
    b[8] = 0x01 | ((scr << 1) & 0xFE)
    b[9], b[10], b[11] = 0x80, 0x1B, 0x83        # mux rate field
    return bytes(b)


def noise(seed, n):
    out = bytearray()
    i = 0
    while len(out) < n:
        out += hashlib.sha256(f"{seed}:{i}".encode()).digest()
        i += 1
    return bytes(out[:n])


def xa_form2_sector(lba, payload):
    sub = bytes([1, 1, 0x62, 0x0F]) * 2          # submode: form 2 + realtime + video
    return SYNC + msf_header(lba, 2) + sub + payload.ljust(2324, b"\0")[:2324] + b"\0" * 4


def xa_form1_sector(lba, user):
    sub = bytes([0, 0, 0x08, 0]) * 2              # submode: data, form 1
    return SYNC + msf_header(lba, 2) + sub + user.ljust(2048, b"\0") + b"\0" * 280


class FakeDisc:
    """sectors[lba] = ('cooked', 2048 bytes) | ('xa', 2352 bytes) | ('cdda', 2352 bytes) | ('form1', 2352)."""

    def __init__(self, profile, total, tracks, label="FAKE"):
        self.profile, self.total, self.label = profile, total, label
        self.tracks = tracks              # [(number, start, audio)]
        self.content = {}
        self.dead = set()
        self.flaky = {}                   # lba -> set of byte positions
        self.gone = {}                    # lba -> set of byte positions
        self.c2 = True                    # drive reports C2 flags

    def sector(self, lba):
        return self.content.get(lba, ("cooked", bytes(2048)))


class FakeDrive(dv.Drive):
    name = "FAKE:"
    model = "Discrescue FakeDrive 1.0"

    def __init__(self, disc, seed=7, drop_after=None, drop_count=0):
        self.disc = disc
        self.rng = random.Random(seed)
        self.reads = 0
        self.drop_after, self.drop_count = drop_after, drop_count
        self.reopened = 0

    def sectors(self):
        return self.disc.total

    def profile(self):
        return self.disc.profile

    def toc(self):
        if self.disc.profile not in (0x08, 0x09, 0x0A):
            return [dv.TocEntry(1, 0, True), dv.TocEntry(0xAA, self.disc.total, True)]
        out = [dv.TocEntry(n, s, not a) for n, s, a in self.disc.tracks]
        return out + [dv.TocEntry(0xAA, self.disc.total, True)]

    def reopen(self):
        self.reopened += 1

    def _gate(self, lba, count):
        self.reads += 1
        if self.drop_after is not None and self.reads > self.drop_after and self.drop_count > 0:
            self.drop_count -= 1
            return 21                                     # ERROR_NOT_READY
        if lba < 0 or lba + count > self.disc.total:
            return w.ERROR_INVALID_PARAMETER
        if any(lba + i in self.disc.dead for i in range(count)):
            return w.ERROR_CRC
        return 0

    def read_cooked(self, lba, count):
        err = self._gate(lba, count)
        if err:
            return None, err
        out = bytearray()
        for i in range(lba, lba + count):
            kind, data = self.disc.sector(i)
            if kind == "cooked":
                out += data
            elif kind == "form1":
                out += data[24:24 + 2048]
            else:
                return None, w.ERROR_INVALID_FUNCTION
        return bytes(out), 0

    def _damaged(self, lba, data):
        """One raw read of a sector: (bytes, set of flagged positions)."""
        data = bytearray(data)
        flags = set()
        for pos in self.disc.gone.get(lba, ()):
            data[pos] ^= 0x5A
            flags.add(pos)
        for pos in self.disc.flaky.get(lba, ()):
            if self.rng.random() < 0.5:
                data[pos] ^= 0xA5
                flags.add(pos)
        return bytes(data), flags

    def read_raw(self, lba, count, mode):
        if count > dv.MAX_CHUNK.get(mode, 26):
            return None, w.ERROR_INVALID_PARAMETER
        if mode == dv.C2 and not self.disc.c2:
            return None, w.ERROR_INVALID_FUNCTION
        err = self._gate(lba, count)
        if err:
            return None, err
        out = bytearray()
        for i in range(lba, lba + count):
            kind, data = self.disc.sector(i)
            if kind in ("cooked", "form1"):
                return None, w.ERROR_INVALID_FUNCTION      # raw reads fail on form 1 here
            if mode == dv.XA and kind != "xa" or mode == dv.CDDA and kind != "cdda":
                return None, w.ERROR_INVALID_FUNCTION
            sec, flags = self._damaged(i, data)
            out += sec
            if mode == dv.C2:
                fl = bytearray(dv.C2_EXTRA)
                for pos in flags:
                    fl[pos // 8] |= 0x80 >> (pos % 8)
                out += fl
        return bytes(out), 0
