"""A sector-state map stored as runs, for devices too big for one byte per sector.

A 2 TB disk has about 4 billion 512-byte sectors; a bytearray map would need 4 GB of
memory and a 4 GB save every 15 seconds. A damaged disk is mostly long runs of the
same state, so runs stay small however big the disk is.

It behaves like the bytearray the optical-disc code uses (indexing, slices, find,
count, `in`), so the imager works on either. On disk it is a GNU ddrescue mapfile,
so ddrescueview and ddrescue itself can open a salvage work folder.
"""
import bisect

from .states import BAD, CHUNKFAIL, GOOD, UNTRIED

TO_DDRESCUE = {UNTRIED: "?", CHUNKFAIL: "*", BAD: "-", GOOD: "+"}
FROM_DDRESCUE = {"?": UNTRIED, "*": CHUNKFAIL, "/": CHUNKFAIL, "-": BAD, "+": GOOD}


class RangeMap:
    def __init__(self, n, fill=UNTRIED):
        self.n = n
        self.starts = [0] if n else []
        self.states = [fill] if n else []

    def __len__(self):
        return self.n

    # -- runs -----------------------------------------------------------------
    def _run(self, i):
        """Index of the run holding sector i."""
        return bisect.bisect_right(self.starts, i) - 1

    def _end(self, r):
        return self.starts[r + 1] if r + 1 < len(self.starts) else self.n

    def iter_runs(self, lo=0, hi=None):
        """(start, end_exclusive, state) clipped to [lo, hi)."""
        hi = self.n if hi is None else min(hi, self.n)
        if lo >= hi:
            return
        r = self._run(lo)
        while r < len(self.starts) and self.starts[r] < hi:
            yield max(self.starts[r], lo), min(self._end(r), hi), self.states[r]
            r += 1

    def _split(self, i):
        """Make sure a run starts at sector i (0 < i < n)."""
        if 0 < i < self.n:
            r = self._run(i)
            if self.starts[r] != i:
                self.starts.insert(r + 1, i)
                self.states.insert(r + 1, self.states[r])

    def set_range(self, lo, hi, state, only=None):
        """Set [lo, hi) to state; with `only`, change only sectors currently in that state."""
        lo, hi = max(lo, 0), min(hi, self.n)
        if lo >= hi:
            return
        if only is not None:
            for a, b, st in list(self.iter_runs(lo, hi)):
                if st == only:
                    self.set_range(a, b, state)
            return
        self._split(lo)
        self._split(hi)
        r_lo = self._run(lo)
        r_hi = self._run(hi) if hi < self.n else len(self.starts)
        self.starts[r_lo:r_hi] = [lo]
        self.states[r_lo:r_hi] = [state]
        k = r_lo
        if k > 0 and self.states[k - 1] == state:
            del self.starts[k], self.states[k]
            k -= 1
        if k + 1 < len(self.starts) and self.states[k + 1] == state:
            del self.starts[k + 1], self.states[k + 1]

    # -- bytearray-like interface used by the imager and reports --------------
    def __getitem__(self, key):
        if isinstance(key, slice):
            lo, hi, step = key.indices(self.n)
            if step != 1:
                raise ValueError("RangeMap slices must be contiguous")
            return b"".join(bytes([st]) * (b - a) for a, b, st in self.iter_runs(lo, hi))
        if key < 0:
            key += self.n
        if not 0 <= key < self.n:
            raise IndexError(key)
        return self.states[self._run(key)]

    def __setitem__(self, key, value):
        if isinstance(key, slice):
            lo, hi, step = key.indices(self.n)
            if step != 1 or len(value) != hi - lo:
                raise ValueError("RangeMap slice assignment must be contiguous and the same length")
            if not value:
                return
            if value.count(value[0]) == len(value):
                self.set_range(lo, hi, value[0])
            else:
                for i, v in enumerate(value):
                    self.set_range(lo + i, lo + i + 1, v)
            return
        if key < 0:
            key += self.n
        self.set_range(key, key + 1, value)

    def find(self, sub, lo=0, hi=None):
        state = sub[0] if isinstance(sub, (bytes, bytearray)) else sub
        for a, b, st in self.iter_runs(lo, hi):
            if st == state:
                return a
        return -1

    def count(self, state, lo=0, hi=None):
        if isinstance(state, (bytes, bytearray)):
            state = state[0]
        return sum(b - a for a, b, st in self.iter_runs(lo, hi) if st == state)

    def counts(self, lo=0, hi=None):
        out = {}
        for a, b, st in self.iter_runs(lo, hi):
            out[st] = out.get(st, 0) + b - a
        return out

    def __contains__(self, state):
        return state in self.states

    def __iter__(self):
        for a, b, st in self.iter_runs():
            for _ in range(b - a):
                yield st

    # -- ddrescue mapfile -------------------------------------------------------
    def to_mapfile(self, block_size, comment=""):
        lines = [f"# Mapfile. Created by salvage{(' ' + comment) if comment else ''}",
                 "# current_pos  current_status  current_pass",
                 "0x00000000     +               1",
                 "#      pos        size  status"]
        for a, b, st in self.iter_runs():
            if st not in TO_DDRESCUE:
                raise ValueError(f"state {st} has no ddrescue equivalent")
            lines.append(f"0x{a * block_size:08X}  0x{(b - a) * block_size:08X}  {TO_DDRESCUE[st]}")
        return "\n".join(lines) + "\n"

    @classmethod
    def from_mapfile(cls, text, n, block_size):
        m = cls(n)
        status_line_seen = False
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if not status_line_seen:          # first data line is current_pos / status / pass
                status_line_seen = True
                continue
            pos, size, st = int(parts[0], 0), int(parts[1], 0), parts[2]
            if pos % block_size or size % block_size:
                raise ValueError(f"mapfile range {pos:#x}+{size:#x} is not whole {block_size}-byte sectors")
            m.set_range(pos // block_size, (pos + size) // block_size, FROM_DDRESCUE[st])
        return m
