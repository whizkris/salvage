"""Second look at every raw sector, because raw reads carry no error correction.

Mode 2 form 2 (Video CD) and audio sectors come back from the drive even when
they are wrong. With C2 the drive adds one flag per byte saying its own error
correction failed there. Measured on a real damaged disc (Oct 2026):
  * unflagged bytes never differed between reads,
  * every byte that did differ was flagged.
So a read with no flags is certainly correct, and a damaged sector can be rebuilt
byte by byte from reads where that byte was not flagged. Bytes flagged in every
read are physically gone; the most common value is kept as a best guess.

Drives without C2 get the weaker 're-read' check: read again, compare, vote.

c2res (per sector): UNSCANNED, UNREADABLE (would not read in this mode; the
imaging copy is kept), or the number of bytes still in doubt (0 = settled).
"""
from collections import Counter

from . import drive as dv
from . import winapi as w
from .disc import MODE_FOR
from .imager import Reader
from .workspace import GOOD, GOOD_RAW, UNREADABLE, UNSCANNED

READS = 3                 # reads per damaged sector; more did not help on the test disc
FAR = 20000               # how far to move the head between re-reads so the drive cannot use its cache


def flagged(flags):
    out = set()
    for i, b in enumerate(flags[:dv.C2_FLAGS]):
        if b:
            for bit in range(8):
                if b & (0x80 >> bit):
                    out.add(i * 8 + bit)
    return out


class Checker:
    def __init__(self, reader: Reader):
        self.r, self.ws, self.info = reader, reader.ws, reader.ws.info
        reader.progress = self.status
        self.tracks = self.info.raw_tracks()
        self.stats = Counter()
        self.chunk = dv.MAX_CHUNK[dv.C2]
        self._hop = 0

    def status(self):
        c = self.ws.c2
        todo = sum(1 for t in self.tracks for i in range(t.start, t.end)
                   if c[i] == UNSCANNED and self.ws.map[i] == GOOD)
        return f"to check {todo:,}  " + "  ".join(f"{k} {v:,}" for k, v in self.stats.items())

    def _good_raw(self):
        for t in self.tracks:
            for i in range(t.start, t.end):
                if self.ws.map[i] == GOOD:
                    yield i

    def probe(self):
        """Decide 'c2' or 'reread' (and the largest C2 chunk this drive accepts)."""
        if self.ws.meta.get("check_method"):
            self.chunk = self.ws.meta.get("c2_chunk", self.chunk)
            return self.ws.meta["check_method"]
        method = "reread"
        for lba in list(self._good_raw())[:200:20]:
            data, err, _ = self.r.raw(lba, 1, dv.C2)
            if data is not None:
                method = "c2"
                break
            if err in (w.ERROR_INVALID_FUNCTION, w.ERROR_INVALID_PARAMETER):
                break
        if method == "c2":
            n = self.chunk
            while n > 1:
                data, err, _ = self.r.raw(lba, n, dv.C2)
                if data is not None or err != w.ERROR_INVALID_PARAMETER:
                    break
                n //= 2
            self.chunk = n
        self.ws.meta["check_method"], self.ws.meta["c2_chunk"] = method, self.chunk
        self.ws.save_meta()
        self.ws.log("the drive reports C2 error flags: every raw sector will be checked byte by byte"
                    if method == "c2" else
                    "the drive gives no C2 error flags: falling back to re-reading and comparing "
                    "(weaker: it finds unstable sectors, not certain ones)")
        return method

    # -- head movement ------------------------------------------------------
    def move_away(self, lba):
        self._hop += 1
        far = lba + FAR if lba + FAR + 300 < self.info.sectors else lba - FAR
        far = max(0, min(self.info.sectors - 1, far + self._hop % 200))
        for j in range(far, min(far + 300, self.info.sectors)):
            if self.ws.map[j] in (GOOD, GOOD_RAW):
                t = self.info.track_of(j)
                if t and t.method == "cooked" and self.ws.map[j] == GOOD:
                    self.r.cooked(j, 1)
                else:
                    self.r.raw(j, 1, dv.XA if t is None or t.method != "cdda" else dv.CDDA)
                return

    def _store(self, lba, final):
        if self.ws.get_raw(lba) != final:
            self.ws.put_raw(lba, final)
            self.stats["image corrected"] += 1

    # -- C2 -----------------------------------------------------------------
    def _settle_c2(self, lba, first):
        reads = [first] if first else []
        tries = 0
        while len(reads) < READS and tries < READS + 1:
            if reads and not reads[-1][1]:
                break
            if reads or tries:
                self.move_away(lba)
            tries += 1
            data, err, _ = self.r.raw(lba, 1, dv.C2)
            if data is not None:
                reads.append((data[:dv.RAW], flagged(data[dv.RAW:])))
        if not reads:
            self.ws.c2[lba] = UNREADABLE
            self.stats["unreadable with C2"] += 1
            self.ws.log(f"  sector {lba}: will not read with C2; keeping the imaging copy")
            return
        clean = [d for d, f in reads if not f]
        if clean:
            final, residual = clean[0], 0
            self.stats["repaired"] += 1
        else:
            out = bytearray(reads[0][0])
            for i in set().union(*(f for _, f in reads)):
                ok = [d[i] for d, f in reads if i not in f]
                out[i] = ok[0] if ok else Counter(d[i] for d, _ in reads).most_common(1)[0][0]
            final = bytes(out)
            residual = len(set.intersection(*(f for _, f in reads)))
            self.stats["repaired" if residual == 0 else "damaged"] += 1
        self._store(lba, final)
        self.ws.c2[lba] = residual
        if residual:
            self.ws.log(f"  sector {lba}: {residual} bytes unreadable after {len(reads)} reads", quiet=True)

    def _run_c2(self):
        for t in self.tracks:
            lba = t.start
            while lba < t.end:
                self.r.tick(f"C2 check at sector {lba:,}")
                n = min(self.chunk, t.end - lba)
                todo = [i for i in range(lba, lba + n)
                        if self.ws.map[i] == GOOD and self.ws.c2[i] == UNSCANNED]
                if not todo:
                    lba += n
                    continue
                data, err, _ = self.r.raw(lba, n, dv.C2)
                size = dv.RAW + dv.C2_EXTRA
                for i in todo:
                    if data is None:
                        self._settle_c2(i, None)
                        continue
                    o = (i - lba) * size
                    sec, fl = data[o:o + dv.RAW], data[o + dv.RAW:o + size]
                    if not any(fl[:dv.C2_FLAGS]):
                        self._store(i, sec)
                        self.ws.c2[i] = 0
                        self.stats["certain"] += 1
                    else:
                        self._settle_c2(i, (sec, flagged(fl)))
                lba += n

    # -- re-read fallback ---------------------------------------------------
    def _run_reread(self):
        for t in self.tracks:
            mode = MODE_FOR[t.method]
            lba = t.start
            while lba < t.end:
                self.r.tick(f"re-read check at sector {lba:,}")
                n = min(dv.MAX_CHUNK[mode], t.end - lba)
                todo = [i for i in range(lba, lba + n)
                        if self.ws.map[i] == GOOD and self.ws.c2[i] == UNSCANNED]
                if not todo:
                    lba += n
                    continue
                data, err, _ = self.r.raw(lba, n, mode)
                for i in todo:
                    stored = self.ws.get_raw(i)
                    again = data[(i - lba) * dv.RAW:(i - lba + 1) * dv.RAW] if data else None
                    if again == stored:
                        self.ws.c2[i] = 0
                        self.stats["stable"] += 1
                        continue
                    reads = [stored] + ([again] if again else [])
                    for _ in range(READS):
                        self.move_away(i)
                        d, e, _ = self.r.raw(i, 1, mode)
                        if d is not None:
                            reads.append(d)
                    out = bytearray(dv.RAW)
                    unsure = 0
                    for b in range(dv.RAW):
                        votes = Counter(r[b] for r in reads)
                        out[b] = votes.most_common(1)[0][0]
                        unsure += len(votes) > 1
                    self._store(i, bytes(out))
                    self.ws.c2[i] = unsure
                    self.stats["unstable"] += 1
                lba += n

    def run(self):
        if not self.tracks:
            self.ws.log("no raw tracks on this disc: the drive's own error correction already "
                        "vouches for every sector, so there is nothing to C2-check")
            return
        method = self.probe()
        self.ws.log(f"checking {sum(t.length for t in self.tracks):,} raw sectors ({method})")
        try:
            (self._run_c2 if method == "c2" else self._run_reread)()
        finally:
            self.ws.save()
        self.ws.log(f"check finished: {dict(self.stats)}")
