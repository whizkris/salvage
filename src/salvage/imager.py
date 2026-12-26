"""ddrescue-style imaging: get every readable sector off the disc, easy areas first.

  phase 1  forward in chunks; on a read error jump ahead (discs: 104 sectors doubling to
           4096; disks: 1 MiB doubling to 1% of the disk, at most 1 GiB) so a scratch or
           a bad patch does not eat the time before the rest is safe
  phase 2  go back and fill in what phase 1 jumped over, in chunks
  trim     (disks) sector by sector inwards from both edges of every failed chunk until
           the first error, so good sectors next to a bad patch are saved early
  phase 3  sector by sector through what is left of the failed chunks; a sector that
           takes too long to fail (bad_sector_seconds) makes phase 3 probe ahead over
           the bad patch instead of paying that cost for every sector in it
  retry    (optional) one more try at sectors marked bad, one by one, however long
           each takes: this is also how sectors skipped in phase 3 get their try

The overall time limit is 0 (unlimited) by default, so a run attempts the
whole disc or disk; set max_minutes only to take the easy data first and stop.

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
    """Wraps a Drive: patience for drop-outs, periodic saves and progress lines.

    bad_sector_seconds is the most time worth wasting on one unreadable sector.
    A single drive read cannot be cut short from here (the drive does its own
    retries, measured at 6.4 s for a dead sector), so this is not a timeout on
    that read: it is the threshold at which phase 3 stops trying every sector
    in a bad patch and probes ahead over it instead. 0 means try every sector,
    however long each one takes.

    max_minutes is the overall time limit for the run; 0 (the default) means
    unlimited, so the whole disc or disk is attempted.
    """

    def __init__(self, drv, ws, bad_sector_seconds=2.0, max_minutes=0,
                 save_every=15, report_every=10):
        self.drv, self.ws = drv, ws
        self.bad_sector_seconds = bad_sector_seconds or 0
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
            speed = f"{rate * self.ws.bs / 1e6:.1f} MB/s" if self.ws.disk else f"{rate:.0f} sectors/s"
            self.ws.log(f"{where}  {extra}  {speed}")
            self.last_report, self.sectors_read = now, 0
        if self.deadline and now > self.deadline:
            raise OutOfTime()


class Imager:
    def __init__(self, reader):
        self.r, self.ws, self.info = reader, reader.ws, reader.ws.info
        reader.progress = self.status
        self.retry_skipped = False   # set when the user explicitly asks for --retry-bad
        self.segments = [(t.start, t.end, t.method) for t in self.info.tracks]
        if self.ws.disk:
            self.disk_chunk = max(1, (1 << 20) // self.ws.bs)                     # 1 MiB
            self.skip_first = self.disk_chunk
            self.skip_max = max(self.disk_chunk, min(self.info.sectors // 100, (1 << 30) // self.ws.bs))
        else:
            self.skip_first, self.skip_max = 104, 4096

    def chunk(self, method):
        if self.ws.disk:
            return self.disk_chunk
        return dv.MAX_CHUNK["cooked" if method == "cooked" else MODE_FOR[method]]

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
                self.ws.put_user(lba, data)
        else:
            data, err, dt = self.r.raw(lba, n, MODE_FOR[method])
            if data is not None:
                self.ws.put_raw(lba, data)
        if data is not None:
            self.ws.mark(lba, lba + n, GOOD)
        return data is not None, err, dt

    def _single(self, lba, method):
        """Try one sector; returns (read_ok, seconds_it_took)."""
        ok, err, dt = self._read(lba, 1, method)
        if ok:
            return True, dt
        if method == "cooked" and err == w.ERROR_INVALID_FUNCTION and self.info.media == "CD" \
                and not self.ws.disk:
            data, err2, dt2 = self.r.raw(lba, 1, dv.XA)
            if data is not None:
                self.ws.put_raw(lba, data)
                self.ws.map[lba] = GOOD_RAW
                return True, dt + dt2
            err, dt = err2, dt + dt2
        self.ws.map[lba] = BAD
        # a dying disk can have thousands: keep them in log.txt, progress lines show the totals
        self.ws.log(f"  bad sector {lba} (Windows error {err}, {dt:.1f} s)", quiet=self.ws.disk)
        return False, dt

    # -- phases ---------------------------------------------------------------
    def phase1(self):
        self.ws.log("phase 1: fast forward pass, jumping past trouble")
        for start, end, method in self.segments:
            chunk = self.chunk(method)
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
                self.ws.mark(lba, lba + n, CHUNKFAIL, only=UNTRIED)
                if err == w.ERROR_INVALID_FUNCTION and not self.ws.disk:
                    lba += n                      # wrong mode for these sectors, not damage
                    continue
                skip = self.skip_first if skip == 0 else min(skip * 2, self.skip_max)
                self.ws.log(f"  read error {err} at {lba:,}-{lba + n - 1:,} after {dt:.1f} s; "
                            f"jumping ahead {skip} sectors")
                lba += n + skip

    def phase2(self):
        self.ws.log("phase 2: filling in what phase 1 jumped over")
        for start, end, method in self.segments:
            chunk = self.chunk(method)
            pos = start
            while True:
                i = self.ws.map.find(bytes([UNTRIED]), pos, end)
                if i < 0:
                    break
                self.r.tick(f"phase 2 at sector {i:,}")
                n = min(chunk, self.ws.run_end(i, end) - i)
                ok, err, dt = self._read(i, n, method)
                if not ok:
                    self.ws.mark(i, i + n, CHUNKFAIL)
                    if err != w.ERROR_INVALID_FUNCTION:
                        self.ws.log(f"  read error {err} at {i:,}-{i + n - 1:,} after {dt:.1f} s")
                pos = i + n

    def trim(self):
        self.ws.log("trim: reading inwards from the edges of every failed chunk")
        for start, end, method in self.segments:
            runs = []
            pos = start
            while True:
                i = self.ws.map.find(bytes([CHUNKFAIL]), pos, end)
                if i < 0:
                    break
                j = self.ws.run_end(i, end)
                runs.append((i, j))
                pos = j
            chunk = self.chunk(method)
            pieces = []
            for a, b in runs:
                # neighbouring failed chunks merge into one run; trim each chunk on its own
                k = a
                while k < b:
                    e = min(b, start + ((k - start) // chunk + 1) * chunk)
                    pieces.append((k, e))
                    k = e
            for a, b in pieces:
                lo = a
                while lo < b:
                    self.r.tick(f"trim at sector {lo:,}")
                    if not self._single(lo, method)[0]:
                        break
                    lo += 1
                hi = b - 1
                while hi > lo:
                    self.r.tick(f"trim at sector {hi:,}")
                    if not self._single(hi, method)[0]:
                        break
                    hi -= 1

    def _skip_patch(self, i, end, method, limit):
        """Sector i just failed slowly. Probe ahead over the bad patch instead of
        paying that cost for every sector in it.

        Probes land 1, 2, 4, 8, ... sectors ahead, so a patch of any size costs
        a handful of slow failures, not one per sector. An isolated bad sector
        costs nothing extra: the very next sector is the first probe, and if it
        reads, nothing was skipped. If a probe reads further ahead, the good
        sectors at that end of the patch are read back inwards until one fails
        slowly; only what is left between two slow failures is given up on.
        Those sectors are marked BAD without being tried, counted in
        meta["skipped_sectors"], and get their individual try from retry_bad.
        Returns where phase 3 should carry on from.
        """
        if i + 1 >= end or self.ws.map[i + 1] != CHUNKFAIL:
            return i + 1
        run_end = self.ws.run_end(i + 1, end)
        step, good_at = 1, None
        while True:
            j = min(i + step, run_end - 1)
            self.r.tick(f"phase 3 probing at sector {j:,}")
            ok, dt = self._single(j, method)
            if ok:
                good_at = j
                break
            if dt < limit:
                return i + 1        # failures are cheap here: try every sector
            if j >= run_end - 1:
                break               # the whole rest of the run is a bad patch
            step *= 2
        hi = good_at if good_at is not None else run_end
        if good_at is not None:
            k = good_at - 1
            while k > i and self.ws.map[k] == CHUNKFAIL:
                self.r.tick(f"phase 3 at sector {k:,}")
                ok, dt = self._single(k, method)
                if not ok and dt >= limit:
                    break
                k -= 1
        skipped = self.ws.map.count(CHUNKFAIL, i, hi)
        if skipped:
            self.ws.mark(i, hi, BAD, only=CHUNKFAIL)
            self.ws.meta["skipped_sectors"] = self.ws.meta.get("skipped_sectors", 0) + skipped
            self.ws.meta.setdefault("skipped_ranges", []).append([i, hi])
            self.ws.save_meta()
            self.ws.log(f"  skipped {skipped:,} sectors after {i:,} without trying each one "
                        f"(one sector took over {limit:g} s to fail); "
                        f"run again with --retry-bad to try them one by one")
        return hi if good_at is None else good_at + 1

    def phase3(self):
        limit = self.r.bad_sector_seconds
        self.ws.log("phase 3: sector by sector through the failed chunks"
                    + (f", skipping ahead over a bad patch when one sector takes "
                       f"over {limit:g} s to fail" if limit else
                       ", trying every sector however long it takes"))
        for start, end, method in self.segments:
            pos = start
            while True:
                i = self.ws.map.find(bytes([CHUNKFAIL]), pos, end)
                if i < 0:
                    break
                self.r.tick(f"phase 3 at sector {i:,}")
                ok, dt = self._single(i, method)
                pos = i + 1
                if not ok and limit and dt >= limit:
                    pos = self._skip_patch(i, end, method, limit)

    def retry_bad(self):
        bad = self.ws.map.count(BAD)
        if not bad:
            return
        self.ws.log(f"retry: one more try at {bad:,} bad sectors")
        ranges = [] if self.retry_skipped else self.ws.meta.get("skipped_ranges", [])
        if ranges:
            self.ws.log(f"  (not the {self.ws.meta.get('skipped_sectors', 0):,} sectors skipped "
                        f"to save time; --retry-bad tries those one by one)")
        for start, end, method in self.segments:
            pos = start
            while True:
                i = self.ws.map.find(bytes([BAD]), pos, end)
                if i < 0:
                    break
                if any(lo <= i < hi for lo, hi in ranges):
                    pos = i + 1
                    continue
                self.r.tick(f"retry at sector {i:,}")
                self.ws.map[i] = CHUNKFAIL
                self._single(i, method)
                pos = i + 1
        if self.retry_skipped and self.ws.meta.pop("skipped_sectors", None):
            self.ws.meta.pop("skipped_ranges", None)
            self.ws.save_meta()     # every skipped sector has now had its try

    def run(self, phases=("1", "2", "3")):
        steps = {"1": self.phase1, "2": self.phase2, "trim": self.trim, "3": self.phase3,
                 "retry": self.retry_bad}
        try:
            for ph in phases:
                steps[ph]()
        finally:
            self.ws.save()          # whatever stopped us (time limit, lost drive, Ctrl+C), keep the reads

    def finished(self):
        m = self.ws.map
        return UNTRIED not in m and CHUNKFAIL not in m


def mark_skipped(ws, ranges):
    """Exclude sector ranges (e.g. the user asked for one track only)."""
    for lo, hi in ranges:
        ws.mark(lo, hi, SKIP, only=UNTRIED)
