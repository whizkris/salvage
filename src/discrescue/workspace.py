"""The work folder for one disc. Everything read from the disc lives here.

  meta.json   what the disc is (tracks, methods) + its fingerprint
  map.bin     one byte per sector, see the state constants below
  c2res.bin   uint16 per sector: UNSCANNED, UNREADABLE, or bytes still unreadable (0 = certain)
  user.img    2048 bytes per sector, indexed by LBA (cooked reads)
  raw.img     2352 bytes per sector, indexed by LBA (raw reads)
  log.txt     every pass and every read error, appended

A run can stop at any moment (time budget, unplugged drive, power cut) and the
next run continues from the last save. Image files are written at LBA offsets and
grow as needed; unread areas read back as zeros.
"""
import json
import os
import time
from array import array

from .disc import DiscInfo
from .drive import COOKED, RAW

UNTRIED, GOOD, BAD, CHUNKFAIL, SKIP, GOOD_RAW = 0, 1, 2, 3, 4, 5
STATE_NAMES = {UNTRIED: "untried", GOOD: "good", BAD: "bad", CHUNKFAIL: "chunk-failed",
               SKIP: "skipped", GOOD_RAW: "good (raw)"}
UNSCANNED, UNREADABLE = 0xFFFF, 0xFFFE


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
            stored = DiscInfo.from_json(self.meta["disc"])
            if info is not None and info.fingerprint() != stored.fingerprint():
                raise SystemExit(
                    f"{self.path} belongs to another disc (label '{stored.label}', {stored.sectors:,} "
                    f"sectors); this one is '{info.label}', {info.sectors:,} sectors. "
                    f"Use a new folder so two discs' reads are never mixed.")
            self.info = stored
        elif info is None:
            raise SystemExit(f"{self.path} is not a discrescue work folder (no meta.json)")
        else:
            self.info = info
            self.meta = {"tool": "discrescue", "created": time.strftime("%Y-%m-%d %H:%M:%S"),
                         "disc": info.to_json(), "check_method": None, "passes": []}
            self.save_meta()
        n = self.info.sectors
        self.map = self._load_bytes("map.bin", n, UNTRIED)
        self.c2 = array("H")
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
            self._user = self._store("user.img")
        return self._user

    @property
    def raw(self):
        if self._raw is None:
            self._raw = self._store("raw.img")
        return self._raw

    def put_user(self, lba, data):
        self.user.seek(lba * COOKED)
        self.user.write(data)

    def put_raw(self, lba, data):
        self.raw.seek(lba * RAW)
        self.raw.write(data)

    def get_user(self, lba, count=1):
        if not os.path.exists(self.p("user.img")) and self._user is None:
            return bytes(COOKED * count)
        self.user.seek(lba * COOKED)
        return self.user.read(COOKED * count).ljust(COOKED * count, b"\0")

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
    def counts(self, lo=0, hi=None):
        seg = self.map[lo:hi if hi is not None else len(self.map)]
        return {name: seg.count(state) for state, name in STATE_NAMES.items() if seg.count(state)}

    def runs(self, state, lo=0, hi=None):
        hi = len(self.map) if hi is None else hi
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
