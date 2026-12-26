"""The work folder for one disc or disk. Everything read from the source lives here.

Optical discs:
  meta.json   what the disc is (tracks, methods) + its fingerprint
  map.bin     one byte per sector, see the state constants in states.py
  c2res.bin   uint16 per sector: UNSCANNED, UNREADABLE, or bytes still unreadable (0 = certain)
  disc.iso    2048 bytes per sector, indexed by LBA (cooked reads): for a data
              CD/DVD this store is the mountable .iso itself, kept only here,
              never copied into recovered/ as a second image
  user.img    the same store for discs that are not plain cooked data
  raw.img     2352 bytes per sector, indexed by LBA (raw reads)
Disks (hard disks, SSDs, USB sticks, memory cards, image files):
  meta.json   what the disk is (model, serial, partitions) + its fingerprint
  disk.map    sector states as runs, in GNU ddrescue mapfile format
  disk.img    the copy itself: a plain sector-for-sector image (sparse until read)
Both:
  log.txt     every pass and every read error, appended

A run can stop at any moment (stopped by hand, unplugged drive, power cut) and the
next run continues from the last save. Image files are written at LBA offsets and
grow as needed; unread areas read back as zeros.
"""
import json
import os
import time
from array import array

from . import winapi as w
from .disc import DiscInfo
from .diskinfo import DiskInfo
from .drive import COOKED, RAW
from .rangemap import RangeMap

from .states import (BAD, CHUNKFAIL, GOOD, GOOD_RAW, SKIP, STATE_NAMES,  # noqa: F401
                     UNREADABLE, UNSCANNED, UNTRIED)


def atomic_write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class Workspace:
    def __init__(self, path, info=None):
        """Open an existing folder, or create one for `info`. Refuses a different disc."""
        self.path = os.path.abspath(path)
        os.makedirs(self.path, exist_ok=True)
        meta_path = self.p("meta.json")
        if os.path.exists(meta_path):
            with open(meta_path, encoding="utf-8") as f:
                self.meta = json.load(f)
            stored = (DiskInfo.from_json(self.meta["disk"]) if "disk" in self.meta
                      else DiscInfo.from_json(self.meta["disc"]))
            if info is not None and info.fingerprint() != stored.fingerprint():
                raise SystemExit(
                    f"{self.path} belongs to another {stored.source} ({stored.drive_model or 'unknown'}, "
                    f"label '{stored.label}', {stored.sectors:,} sectors); this one is "
                    f"{info.drive_model or 'unknown'}, label '{info.label}', {info.sectors:,} sectors. "
                    f"Use a new folder so two sources' reads are never mixed.")
            self.info = stored
        elif info is None:
            raise SystemExit(f"{self.path} is not a salvage work folder (no meta.json)")
        else:
            self.info = info
            self.meta = {"tool": "salvage", "created": time.strftime("%Y-%m-%d %H:%M:%S"),
                         info.source: info.to_json(), "check_method": None, "passes": []}
            self.save_meta()
        n = self.info.sectors
        self.disk = self.info.source == "disk"
        self.bs = self.info.block_size
        # A plain data CD/DVD is stored once, as disc.iso in this folder: the
        # sector store and the mountable image are the same file.
        self.iso_name = ("disc.iso" if not self.disk and self.info.tracks and
                         all(not t.audio and t.method == "cooked" for t in self.info.tracks)
                         else None)
        self.user_name = "disk.img" if self.disk else (self.iso_name or "user.img")
        if self.iso_name and os.path.exists(self.p("user.img")):
            if not os.path.exists(self.p(self.iso_name)):
                os.replace(self.p("user.img"), self.p(self.iso_name))   # older work folder
            else:
                self.user_name = "user.img"   # both present: the store stays authoritative
        self.c2 = array("H")
        if self.disk:
            self.map = RangeMap(n)
            if os.path.exists(self.p("disk.map")):
                with open(self.p("disk.map"), encoding="ascii") as f:
                    self.map = RangeMap.from_mapfile(f.read(), n, self.bs)
        else:
            self.map = self._load_bytes("map.bin", n, UNTRIED)
            if os.path.exists(self.p("c2res.bin")):
                with open(self.p("c2res.bin"), "rb") as f:
                    self.c2.frombytes(f.read())
            if len(self.c2) != n:
                self.c2 = array("H", [UNSCANNED]) * n
        self._user = self._raw = None

    def p(self, name):
        return os.path.join(self.path, name)

    def _load_bytes(self, name, n, fill):
        path = self.p(name)
        if os.path.exists(path):
            with open(path, "rb") as f:
                b = bytearray(f.read())
            if len(b) != n:
                raise SystemExit(f"{name} has {len(b)} entries but the disc has {n} sectors")
            return b
        return bytearray([fill]) * n

    # -- logging ------------------------------------------------------------
    def log(self, msg, quiet=False):
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
        if not quiet:
            print(line[11:], flush=True)
        with open(self.p("log.txt"), "a", encoding="utf-8") as f:     # never left open
            f.write(line + "\n")

    # -- image stores -------------------------------------------------------
    def _store(self, name):
        path = self.p(name)
        return open(path, "r+b" if os.path.exists(path) else "w+b")

    @property
    def user(self):
        if self._user is None:
            new = not os.path.exists(self.p(self.user_name))
            self._user = self._store(self.user_name)
            if new and self.disk:
                # full size from the start, but sparse: unread areas take no space and read as zeros
                w.set_sparse(self._user)
                w.set_size(self._user, self.info.sectors * self.bs)      # not truncate(): that writes zeros
        return self._user

    @property
    def raw(self):
        if self._raw is None:
            self._raw = self._store("raw.img")
        return self._raw

    def put_user(self, lba, data):
        self.user.seek(lba * self.bs)
        self.user.write(data)

    def put_raw(self, lba, data):
        self.raw.seek(lba * RAW)
        self.raw.write(data)

    def get_user(self, lba, count=1):
        size = self.bs * count
        if not os.path.exists(self.p(self.user_name)) and self._user is None:
            return bytes(size)
        self.user.seek(lba * self.bs)
        return self.user.read(size).ljust(size, b"\0")

    def get_raw(self, lba, count=1):
        if not os.path.exists(self.p("raw.img")) and self._raw is None:
            return bytes(RAW * count)
        self.raw.seek(lba * RAW)
        return self.raw.read(RAW * count).ljust(RAW * count, b"\0")

    def user_data(self, lba):
        """The 2048 user bytes of a recovered data sector, wherever it was stored; None if not read."""
        st = self.map[lba]
        if st == GOOD:
            t = self.info.track_of(lba)
            if t is None or t.method == "cooked":
                return self.get_user(lba)
            sec = self.get_raw(lba)
            return sec[24:24 + COOKED]
        if st == GOOD_RAW:
            return self.get_raw(lba)[24:24 + COOKED]
        return None

    def xa_payload(self, lba):
        """(payload bytes, is_form2) of a raw mode 2 sector; form 2 = 2324 bytes, form 1 = 2048."""
        sec = self.get_raw(lba)
        form2 = bool(sec[18] & 0x20)
        return (sec[24:24 + 2324], True) if form2 else (sec[24:24 + COOKED], False)

    # -- persistence --------------------------------------------------------
    def save_meta(self):
        atomic_write(self.p("meta.json"), json.dumps(self.meta, indent=2).encode("utf-8"))

    def save(self):
        for f in (self._user, self._raw):
            if f is not None:
                f.flush()
                os.fsync(f.fileno())
        if self.disk:
            atomic_write(self.p("disk.map"),
                         self.map.to_mapfile(self.bs, f"for {self.info.drive_model}").encode("ascii", "replace"))
            return
        atomic_write(self.p("map.bin"), bytes(self.map))
        atomic_write(self.p("c2res.bin"), self.c2.tobytes())

    def record_pass(self, name, result):
        self.meta["passes"].append({"pass": name, "finished": time.strftime("%Y-%m-%d %H:%M:%S"),
                                    "result": result})
        self.save_meta()

    def close(self):
        self.save()
        for f in (self._user, self._raw):
            if f is not None:
                f.close()
        self._user = self._raw = None

    # -- summaries ----------------------------------------------------------
    def mark(self, lo, hi, state, only=None):
        """Set sectors [lo, hi) to state; with `only`, just those currently in that state."""
        if self.disk:
            self.map.set_range(lo, hi, state, only)
        elif only is None:
            self.map[lo:hi] = bytes([state]) * (hi - lo)
        else:
            self.map[lo:hi] = self.map[lo:hi].replace(bytes([only]), bytes([state]))

    def run_end(self, i, hi):
        """First sector at or after i (below hi) whose state differs from sector i's; hi if none."""
        if self.disk:
            for a, b, st in self.map.iter_runs(i, hi):
                return b
            return hi
        st = self.map[i]
        j = i
        while j < hi and self.map[j] == st:
            j += 1
        return j

    def counts(self, lo=0, hi=None):
        if self.disk:
            return {STATE_NAMES[st]: c for st, c in self.map.counts(lo, hi).items() if c}
        seg = self.map[lo:hi if hi is not None else len(self.map)]
        return {name: seg.count(state) for state, name in STATE_NAMES.items() if seg.count(state)}

    def runs(self, state, lo=0, hi=None):
        """[(first, last)] inclusive sector ranges in `state`."""
        hi = len(self.map) if hi is None else hi
        if self.disk:
            return [(a, b - 1) for a, b, st in self.map.iter_runs(lo, hi) if st == state]
        out, i, b = [], lo, bytes([state])
        while True:
            i = self.map.find(b, i, hi)
            if i < 0:
                return out
            j = i
            while j < hi and self.map[j] == state:
                j += 1
            out.append((i, j - 1))
            i = j
