"""Check carved PNG images, and put PNGs stored in pieces back together.

A PNG is a row of chunks: length, four-letter type, data, and a CRC-32 checksum of type + data. That
makes pieces provable:
  * the first chunk whose checksum fails is where the image was cut; the cut is a cluster boundary
    inside that chunk;
  * a continuation that finishes the chunk counts only if the chunk then has the right checksum (a wrong
    piece passes about once in four billion) and a real chunk follows;
  * a piece too short to finish its chunk (the image's data chunks are bigger than the pieces) is checked
    by decompressing the image data across the join: the compressed stream must stay valid and every
    row of pixels must start with one of the five filter bytes PNG allows. Random data or another
    image's data breaks both within a row or two; and when the chunk does end, its checksum still has
    to match, so a wrong guess is backed out.
Up to 4 pieces. An image whose pieces cannot all be found is saved only as far as it is its own.
"""
import struct
import zlib

from .jpeg import Result

SIG = b"\x89PNG\r\n\x1a\n"
MAX_PIECES = 4
SEARCH_BYTES = 16 << 20
MAX_CHUNK = 1 << 26
MAX_TRIES = 4096
FOREIGN = (b"\xff\xd8\xff", SIG, b"%PDF-", b"PK\x03\x04", b"GIF8", b"RIFF")
CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}


def plausible_header(h):
    """Does an 8-byte chunk header look real: sensible length and a four-letter type?"""
    if len(h) < 8:
        return False
    ln, typ = struct.unpack(">I4s", h)
    return ln <= MAX_CHUNK and typ.isalpha()


class Pieces:
    """The image as pieces [(start, end or None for 'runs on')], read by virtual position."""

    def __init__(self, img, pieces):
        self.img, self.pieces = img, pieces

    def read(self, v, n):
        out = bytearray()
        for a, b in self.pieces:
            span = (b - a) if b is not None else 1 << 62
            if v < span:
                out += self.img.read(a + v, min(n - len(out), span - v))
                v = 0
                if len(out) >= n:
                    break
            else:
                v -= span
        return bytes(out)

    def to_abs(self, v):
        for a, b in self.pieces:
            span = (b - a) if b is not None else 1 << 62
            if v < span:
                return a + v
            v -= span
        return None

    def to_virtual(self, a_abs):
        """Virtual position of an absolute offset inside the last piece."""
        return sum(b - a for a, b in self.pieces[:-1]) + (a_abs - self.pieces[-1][0])


class Rows:
    """Inflates the image data and checks every row's filter byte (0-4). Raises ValueError when invalid."""

    def __init__(self, rowlen):
        self.z = zlib.decompressobj()
        self.rowlen = rowlen               # None: interlaced, row lengths vary, only the stream is checked
        self.pos = 0
        self.done = False

    def copy(self):
        c = Rows.__new__(Rows)
        c.z, c.rowlen, c.pos, c.done = self.z.copy(), self.rowlen, self.pos, self.done
        return c

    def feed(self, data):
        if self.done:
            return 0
        out = self.z.decompress(data)              # raises zlib.error on invalid data
        if self.rowlen:
            first = (-self.pos) % self.rowlen
            for i in range(first, len(out), self.rowlen):
                if out[i] > 4:
                    raise ValueError("a row of pixels with an impossible filter byte")
        self.pos += len(out)
        self.done = self.z.eof
        return len(out)


def walk(chain):
    """('ok', end) when every chunk checks out up to IEND; else ('break', start of the failing chunk)."""
    v = 8
    for _ in range(1 << 20):
        h = chain.read(v, 8)
        if not plausible_header(h):
            return ("break", v)
        ln, typ = struct.unpack(">I4s", h)
        body = chain.read(v + 8, ln + 4)
        if len(body) < ln + 4 or zlib.crc32(typ + body[:ln]) != struct.unpack(">I", body[ln:])[0]:
            return ("break", v)
        v += 12 + ln
        if typ == b"IEND":
            return ("ok", v)
    return ("break", v)


def extents_upto(pieces, v):
    out, left = [], v
    for a, b in pieces:
        span = (b - a) if b is not None else left
        take = min(span, left)
        if take > 0:
            out.append((a, take))
        left -= take
        if left <= 0:
            break
    return out


def analyze(img, start, cluster=4096, skipped=lambda off: False):
    head = img.read(start, 33)
    if head[:8] != SIG or head[12:16] != b"IHDR" or struct.unpack(">I", head[8:12])[0] != 13:
        return None
    width, height, depth, ctype, _, _, interlace = struct.unpack(">IIBBBBB", head[16:29])
    bits = depth * CHANNELS.get(ctype, 4)
    rowlen = None if interlace else (width * bits + 7) // 8 + 1
    s = Search(img, start, cluster, skipped, rowlen)
    found = s.run([(start, None)], 0)
    if found:
        pieces, end_v = found
        ext = extents_upto(pieces, end_v)
        if len(ext) == 1:
            return Result("ok", ext, "checked: every chunk's checksum is right")
        return Result("repaired", ext, f"rebuilt from {len(ext)} pieces (each join proved by the PNG's checksums)")
    return Result("broken", extents_upto(s.best_pieces, s.best_v),
                  "stored in pieces that could not all be found: only the first part is here")


class Search:
    def __init__(self, img, start, c, skipped, rowlen):
        self.img, self.start, self.c, self.skipped, self.rowlen = img, start, c, skipped, rowlen
        self.tries = 0
        self.best_pieces, self.best_v = [(start, None)], 8

    def run(self, pieces, depth):
        chain = Pieces(self.img, pieces)
        res = walk(chain)
        if res[0] == "ok":
            return pieces, res[1]
        c_start = res[1]
        if c_start > self.best_v:
            self.best_pieces, self.best_v = pieces, c_start
        if depth + 1 >= MAX_PIECES:
            return None
        for trial in self._joins(chain, pieces, c_start):
            done = self.run(trial, depth + 1)
            if done:
                return done
            if self.tries > MAX_TRIES:
                return None
        return None

    def _joins(self, chain, pieces, c_start):
        """Candidate piece lists: first joins that finish the failing chunk with the right checksum, then joins
        that keep the image data decompressing cleanly (for pieces too short to finish the chunk)."""
        last_a, _ = pieces[-1]
        start_abs = chain.to_abs(c_start)
        if start_abs is None:
            return
        h = chain.read(c_start, 8)
        n = struct.unpack(">I", h[:4])[0] if plausible_header(h) else 0
        # the chunk can already span earlier pieces: work in chained (virtual) positions, then map the
        # possible cuts into the last piece, where the next cut has to be
        base_v = chain.to_virtual(last_a)
        end_v = c_start + min(12 + n if n else 8, MAX_CHUNK)
        if end_v <= base_v:
            return
        lo = max(last_a + self.c, last_a + max(c_start - base_v, 0))
        lo -= (lo - self.start) % self.c
        hi = last_a + (end_v - base_v)
        cuts = [b for b in range(hi - ((hi - self.start) % self.c), lo - 1, -self.c) if b >= last_a + self.c]
        if not cuts:
            return
        region_lo = cuts[-1] + self.c
        region = self.img.read(region_lo, min(SEARCH_BYTES, self.img.size - region_lo))
        for cut in cuts:                                   # 1) finish the chunk: exact proof by checksum
            before = chain.read(c_start, chain.to_virtual(cut) - c_start)
            for r in range(cut + self.c - region_lo, len(region), self.c):
                x = region_lo + r
                if self.skipped(x) or any(region[r:r + 8].startswith(s) for s in FOREIGN):
                    continue
                if self._completes(before, region, r):
                    self.tries += 1
                    yield pieces[:-1] + [(last_a, cut), (x, None)]
        if h[4:8] != b"IDAT" or not n:
            return
        # 2) a piece too short to finish an image-data chunk: find where decompressing breaks, try the cluster
        #    boundaries just before it, and test each continuation from a decompressor saved at the cut
        bad_v = self._first_bad(chain)
        if bad_v is None:
            return
        data_hi_v = c_start + 8 + n
        near = [b for b in cuts if bad_v - 2 * self.c <= chain.to_virtual(b) <= bad_v + 16]
        for cut in near:
            cut_v = chain.to_virtual(cut)
            rows = self._rows_upto(chain, cut_v)
            if rows is None:
                continue
            take = min(self.c, data_hi_v - cut_v)
            if take <= 0:
                continue
            for r in range(cut + self.c - region_lo, len(region), self.c):
                x = region_lo + r
                if self.skipped(x) or any(region[r:r + 8].startswith(s) for s in FOREIGN):
                    continue
                if region[r:r + 512] == bytes(512):
                    continue
                self.tries += 1
                if self.tries > MAX_TRIES:
                    return
                test = rows.copy()
                try:
                    test.feed(region[r:r + take])
                except (zlib.error, ValueError):
                    continue
                yield pieces[:-1] + [(last_a, cut), (x, None)]

    def _completes(self, before, region, r):
        """Does before + region[r:] finish the chunk with the right checksum, followed by a real chunk?"""
        h = (before + region[r:r + 8])[:8]
        if not plausible_header(h):
            return False
        n, typ = struct.unpack(">I4s", h)
        need = 12 + n
        if len(before) >= need:
            return False
        end = r + need - len(before)                       # where the chunk would end in this continuation
        if typ != b"IEND" and not plausible_header(region[end:end + 8]):
            return False                                   # cheap test first: no checksum without a next chunk
        whole = before + region[r:end]
        if len(whole) < need:
            return False
        return zlib.crc32(typ + whole[8:8 + n]) == struct.unpack(">I", whole[8 + n:need])[0]

    def _idat_spans(self, chain, limit):
        """(virtual start, virtual end) of the image data inside each IDAT chunk, up to `limit`."""
        v = 8
        while v < limit:
            h = chain.read(v, 8)
            if not plausible_header(h):
                return
            n, typ = struct.unpack(">I4s", h)
            if typ == b"IDAT":
                yield v + 8, min(v + 8 + n, limit)
            elif typ == b"IEND":
                return
            v += 12 + n

    def _rows_upto(self, chain, cut_v):
        rows = Rows(self.rowlen)
        try:
            for a, b in self._idat_spans(chain, cut_v):
                if b > a:
                    rows.feed(chain.read(a, b - a))
            return rows
        except (zlib.error, ValueError):
            return None

    def _first_bad(self, chain, step=256):
        """Virtual position where decompressing the image data (as currently chained) first goes wrong."""
        rows = Rows(self.rowlen)
        for a, b in self._idat_spans(chain, 1 << 40):
            for p in range(a, b, step):
                try:
                    rows.feed(chain.read(p, min(step, b - p)))
                except (zlib.error, ValueError):
                    return p + step
            if rows.done:
                return None
        return None
