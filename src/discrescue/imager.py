"""ddrescue-style imaging: get every readable sector off the disc, easy areas first.

  phase 1  forward in chunks; on a read error jump ahead (104 sectors, doubling to 4096)
           so a scratch does not eat the time budget before the rest of the disc is safe
  phase 2  go back and fill in what phase 1 jumped over, in chunks
  phase 3  sector by sector through every chunk that failed
  retry    (optional) one more try at sectors marked bad

"Wrong read mode" (Windows error 1) is not damage: inside a cooked track such a
sector is a mode 2 form 2 sector, retried raw and stored as GOOD_RAW.
"""
import time

from . import drive as dv
from . import winapi as w
from .disc import MODE_FOR
from .workspace import BAD, CHUNKFAIL, GOOD, GOOD_RAW, SKIP, UNTRIED


class OutOfTime(Exception):
    pass


class Reader:
    """Wraps a Drive: patience for drop-outs, a time budget, periodic saves and progress lines."""

    def __init__(self, drv, ws, max_minutes=None, save_every=15, report_every=10):
        self.drv, self.ws = drv, ws
        self.deadline = time.time() + max_minutes * 60 if max_minutes else None
        self.save_every, self.report_every = save_every, report_every
        self.last_save = self.last_report = time.time()
        self.sectors_read = 0
        self.progress = None          # callable returning a status string
        self.retry_wait = 5           # seconds between tries when the drive drops out

    def _patient(self, fn, lba):
        t0 = time.time()
        for attempt in range(6):
            data, err = fn()
            if data is not None or err not in w.DEVICE_ERRORS:
                return data, err, time.time() - t0
            self.ws.log(f"drive not answering (Windows error {err}) at sector {lba}; "
                        f"waiting {self.retry_wait} s (attempt {attempt + 1}/6)")
            time.sleep(self.retry_wait)
            try:
                self.drv.reopen()
            except dv.DriveLost as e:
                self.ws.log(str(e))
        raise dv.DriveLost(f"the drive stopped answering at sector {lba}")

    def cooked(self, lba, n):
        data, err, dt = self._patient(lambda: self.drv.read_cooked(lba, n), lba)
        self.sectors_read += n if data is not None else 0
        return data, err, dt

    def raw(self, lba, n, mode):
        data, err, dt = self._patient(lambda: self.drv.read_raw(lba, n, mode), lba)
        self.sectors_read += n if data is not None else 0
        return data, err, dt

    def tick(self, where):
        now = time.time()
        if now - self.last_save >= self.save_every:
            self.ws.save()
            self.last_save = now
        if self.report_every and now - self.last_report >= self.report_every:
            rate = self.sectors_read / max(now - self.last_report, 1e-6)
            extra = self.progress() if self.progress else ""
            self.ws.log(f"{where}  {extra}  {rate:.0f} sectors/s")
            self.last_report, self.sectors_read = now, 0
        if self.deadline and now > self.deadline:
            raise OutOfTime()


class Imager:
    def __init__(self, reader):
        self.r, self.ws, self.info = reader, reader.ws, reader.ws.info
        reader.progress = self.status
        self.segments = [(t.start, t.end, t.method) for t in self.info.tracks]

    def status(self):
        m = self.ws.map
        good = m.count(GOOD) + m.count(GOOD_RAW)
        return (f"good {good:,}/{len(m):,} ({100 * good / max(len(m), 1):.2f}%)  "
                f"untried {m.count(UNTRIED):,}  failed-chunks {m.count(CHUNKFAIL):,}  bad {m.count(BAD):,}")

    # -- one read of a run of sectors with the track's method ----------------
    def _read(self, lba, n, method):
        if method == "cooked":
            data, err, dt = self.r.cooked(lba, n)
            if data is not None:
                for i in range(n):
                    self.ws.put_user(lba + i, data[i * dv.COOKED:(i + 1) * dv.COOKED])
        else:
            data, err, dt = self.r.raw(lba, n, MODE_FOR[method])
            if data is not None:
                self.ws.put_raw(lba, data)
        if data is not None:
            self.ws.map[lba:lba + n] = bytes([GOOD]) * n
        return data is not None, err, dt

    def _single(self, lba, method):
        ok, err, dt = self._read(lba, 1, method)
        if ok:
            return True
        if method == "cooked" and err == w.ERROR_INVALID_FUNCTION and self.info.media == "CD":
            data, err2, dt2 = self.r.raw(lba, 1, dv.XA)
            if data is not None:
                self.ws.put_raw(lba, data)
                self.ws.map[lba] = GOOD_RAW
                return True
            err, dt = err2, dt + dt2
        self.ws.map[lba] = BAD
        self.ws.log(f"  bad sector {lba} (Windows error {err}, {dt:.1f} s)")
        return False

    # -- phases ---------------------------------------------------------------
    def phase1(self):
        self.ws.log("phase 1: fast forward pass, jumping past trouble")
        for start, end, method in self.segments:
            chunk = dv.MAX_CHUNK["cooked" if method == "cooked" else MODE_FOR[method]]
            lba, skip = start, 0
            while lba < end:
                self.r.tick(f"phase 1 at sector {lba:,}")
                n = min(chunk, end - lba)
                if UNTRIED not in self.ws.map[lba:lba + n]:
                    lba += n
                    continue
                ok, err, dt = self._read(lba, n, method)
                if ok:
                    skip = 0
                    lba += n
                    continue
                for i in range(lba, lba + n):
                    if self.ws.map[i] == UNTRIED:
                        self.ws.map[i] = CHUNKFAIL
                if err == w.ERROR_INVALID_FUNCTION:
                    lba += n                      # wrong mode for these sectors, not damage
                    continue
                skip = 104 if skip == 0 else min(skip * 2, 4096)
                self.ws.log(f"  read error {err} at {lba:,}-{lba + n - 1:,} after {dt:.1f} s; "
                            f"jumping ahead {skip} sectors")
                lba += n + skip

    def phase2(self):
        self.ws.log("phase 2: filling in what phase 1 jumped over")
        for start, end, method in self.segments:
            chunk = dv.MAX_CHUNK["cooked" if method == "cooked" else MODE_FOR[method]]
            pos = start
            while True:
                i = self.ws.map.find(bytes([UNTRIED]), pos, end)
                if i < 0:
                    break
                self.r.tick(f"phase 2 at sector {i:,}")
                n = 1
                while n < chunk and i + n < end and self.ws.map[i + n] == UNTRIED:
                    n += 1
                ok, err, dt = self._read(i, n, method)
                if not ok:
                    self.ws.map[i:i + n] = bytes([CHUNKFAIL]) * n
                    if err != w.ERROR_INVALID_FUNCTION:
                        self.ws.log(f"  read error {err} at {i:,}-{i + n - 1:,} after {dt:.1f} s")
                pos = i + n

    def phase3(self):
        self.ws.log("phase 3: sector by sector through the failed chunks")
        for start, end, method in self.segments:
            pos = start
            while True:
                i = self.ws.map.find(bytes([CHUNKFAIL]), pos, end)
                if i < 0:
                    break
                self.r.tick(f"phase 3 at sector {i:,}")
                self._single(i, method)
                pos = i + 1

    def retry_bad(self):
        bad = self.ws.map.count(BAD)
        if not bad:
            return
        self.ws.log(f"retry: one more try at {bad:,} bad sectors")
        for start, end, method in self.segments:
            pos = start
            while True:
                i = self.ws.map.find(bytes([BAD]), pos, end)
                if i < 0:
                    break
                self.r.tick(f"retry at sector {i:,}")
                self.ws.map[i] = CHUNKFAIL
                self._single(i, method)
                pos = i + 1

    def run(self, phases=("1", "2", "3")):
        steps = {"1": self.phase1, "2": self.phase2, "3": self.phase3, "retry": self.retry_bad}
        try:
            for ph in phases:
                steps[ph]()
        finally:
            self.ws.save()          # whatever stopped us (budget, lost drive, Ctrl+C), keep the reads

    def finished(self):
        m = self.ws.map
        return UNTRIED not in m and CHUNKFAIL not in m


def mark_skipped(ws, ranges):
    """Exclude sector ranges (e.g. the user asked for one track only)."""
    for lo, hi in ranges:
        for i in range(lo, hi):
            if ws.map[i] == UNTRIED:
                ws.map[i] = SKIP
