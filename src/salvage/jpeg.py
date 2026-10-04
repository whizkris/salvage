"""Check carved photos, and put JPEGs stored in pieces back together.

A carved JPEG is only right if the photo was stored in one piece. When a card fills up and gets
cleared, photos end up split: the first part here, the rest a few clusters further on, with
other data in between. Carving straight through gives a photo that breaks off into grey.

How salvage finds the pieces:
  * Restart markers. Most camera photos insert a marker every few rows, numbered 0..7 and round
    again, and the photo's own header says how many there must be. A quick byte scan (no image
    decoding) checks they all run in order to the end: that alone catches a break, and where it is.
  * The real decoder. The compressed image data is a stream of Huffman codes; decoding it (without
    drawing anything) proves a stretch of bytes is genuinely this photo's data. Random bytes, zeros,
    text or another file fail within a few hundred bytes.
  * Pieces start on cluster boundaries. So the break is at a cluster boundary just before the first
    bad spot, and the continuation starts at some later cluster: each candidate is tried, and only
    one whose next restart marker has the right number and that decodes cleanly is accepted.
  * The whole result must add up: exactly the number of image blocks the header promises, ending in
    the end-of-image marker. A wrong guess (say, a stretch of a different photo with the same
    settings) fails that, and the search backs out and tries the next candidate.
Photos in up to 4 pieces are rebuilt. Progressive JPEGs (mostly web images) are not checked.
"""
import bisect
import re
import struct

MAX_PIECES = 4
SEARCH_BYTES = 16 << 20            # how far ahead to look for the next piece
SNAP_EVERY = 16                    # without restart markers: save decoder state every 16 blocks
MAX_CANDIDATES = 1024
PER_CUT = 256
ZERO_RUN = bytes(512)
SIGNATURES = (b"\xff\xd8\xff", b"\x89PNG", b"%PDF-", b"PK\x03\x04", b"GIF8", b"RIFF")
MARKER = re.compile(rb"\xff[^\x00\xff]")


class Bad(Exception):
    def __init__(self, pos, why):
        super().__init__(why)
        self.pos, self.why = pos, why


class Unsupported(Exception):
    pass


class Huffman:
    def __init__(self, counts, symbols):
        self.symbols = symbols
        self.maxcode, self.valptr, self.mincode = [-1] * 17, [0] * 17, [0] * 17
        self.fast = [None] * 512
        code = k = 0
        for length in range(1, 17):
            n = counts[length - 1]
            if n:
                self.valptr[length], self.mincode[length] = k, code
                for _ in range(n):
                    if length <= 9:
                        base = code << (9 - length)
                        for j in range(base, base + (1 << (9 - length))):
                            self.fast[j] = (length, symbols[k])
                    code += 1
                    k += 1
                self.maxcode[length] = code - 1
            code <<= 1


class Header:
    """What the decoder needs, read from the markers before the image data."""

    def __init__(self, get, off):
        self.dc, self.ac, self.ri = {}, {}, 0
        frame = scan = None
        pos = off + 2
        for _ in range(64):
            m = get(pos, 4)
            if len(m) < 4 or m[0] != 0xFF:
                raise Bad(pos, "not a marker")
            kind = m[1]
            if kind == 0xFF:
                pos += 1
                continue
            seg, = struct.unpack(">H", m[2:4])
            if seg < 2:
                raise Bad(pos, "bad segment length")
            body = get(pos + 4, seg - 2)
            if kind in (0xC0, 0xC1):
                _, y, x, nf = struct.unpack_from(">BHHB", body, 0)
                frame = [(body[6 + 3 * i], body[7 + 3 * i] >> 4, body[7 + 3 * i] & 15) for i in range(nf)]
                self.x, self.y = x, y
            elif kind in (0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                raise Unsupported("progressive or uncommon JPEG")
            elif kind == 0xC4:
                p = 0
                while p + 17 <= len(body):
                    tc, th = body[p] >> 4, body[p] & 15
                    counts = list(body[p + 1:p + 17])
                    syms = list(body[p + 17:p + 17 + sum(counts)])
                    (self.dc if tc == 0 else self.ac)[th] = Huffman(counts, syms)
                    p += 17 + sum(counts)
            elif kind == 0xDD:
                self.ri, = struct.unpack_from(">H", body, 0)
            elif kind == 0xDA:
                ns = body[0]
                scan = [(body[1 + 2 * i], body[2 + 2 * i] >> 4, body[2 + 2 * i] & 15) for i in range(ns)]
                self.data_start = pos + 2 + seg
                break
            elif kind in (0xD8, 0xD9) or 0xD0 <= kind <= 0xD7:
                raise Bad(pos, "image data missing")
            pos += 2 + seg
        if frame is None or scan is None:
            raise Bad(pos, "no frame or scan header")
        hmax = max(h for _, h, _ in frame)
        vmax = max(v for _, _, v in frame)
        comp = {cid: (h, v) for cid, h, v in frame}
        self.blocks = []                          # (dc table, ac table, predictor index) per block in an MCU
        try:
            if len(scan) == 1:
                cid, td, ta = scan[0]
                h, v = comp[cid]
                bx = -(-(-(-self.x * h // hmax)) // 8)
                by = -(-(-(-self.y * v // vmax)) // 8)
                self.mcus = bx * by
                self.mcux = bx
                self.blocks = [(self.dc[td], self.ac[ta], 0)]
            else:
                self.mcux = -(-self.x // (8 * hmax))
                self.mcus = self.mcux * -(-self.y // (8 * vmax))
                for i, (cid, td, ta) in enumerate(scan):
                    h, v = comp[cid]
                    self.blocks += [(self.dc[td], self.ac[ta], i)] * (h * v)
        except KeyError as e:
            raise Bad(pos, f"missing table or component {e}") from None
        self.ncomp = len(scan)
        self.intervals = -(-self.mcus // self.ri) if self.ri else 1


class Decoder:
    """Decodes the Huffman-coded image data only to prove it is valid; nothing is drawn."""

    def __init__(self, hdr, data, pos=0):
        self.h, self.data, self.pos = hdr, data, pos
        self.buf = self.nbits = 0
        self.marker = None
        self.preds = [0] * hdr.ncomp
        self.count = 0                       # image blocks (MCUs) decoded so far
        self.trace = None                    # list of (MCU number, where its data starts, brightness) if tracing

    def snapshot(self):
        return (self.count, self.pos, self.buf, self.nbits, self.marker, list(self.preds))

    def restore(self, snap):
        self.count, self.pos, self.buf, self.nbits, self.marker, preds = snap
        self.preds = list(preds)

    def _fill(self):
        d, n = self.data, len(self.data)
        while self.nbits <= 24 and self.marker is None:
            if self.pos >= n:
                return
            b = d[self.pos]
            if b == 0xFF:
                if self.pos + 1 >= n:
                    return
                nb = d[self.pos + 1]
                if nb == 0:
                    self.pos += 2
                elif nb == 0xFF:
                    self.pos += 1
                    continue
                else:
                    self.marker = nb
                    return
            else:
                self.pos += 1
            self.buf = (self.buf << 8) | b
            self.nbits += 8

    def where(self):
        return self.pos - self.nbits // 8

    def bits(self, s):
        if self.nbits < s:
            self._fill()
            if self.nbits < s:
                raise Bad(self.where(), "data ends inside an image block")
        self.nbits -= s
        v = (self.buf >> self.nbits) & ((1 << s) - 1)
        self.buf &= (1 << self.nbits) - 1
        return v

    def huff(self, t):
        if self.nbits < 16:
            self._fill()
        if self.nbits >= 9:
            e = t.fast[(self.buf >> (self.nbits - 9)) & 511]
            if e:
                self.nbits -= e[0]
                self.buf &= (1 << self.nbits) - 1
                return e[1]
        for length in range(1, 17):
            if self.nbits < length:
                break
            code = (self.buf >> (self.nbits - length)) & ((1 << length) - 1)
            if t.maxcode[length] >= 0 and t.mincode[length] <= code <= t.maxcode[length]:
                self.nbits -= length
                self.buf &= (1 << self.nbits) - 1
                return t.symbols[t.valptr[length] + code - t.mincode[length]]
        raise Bad(self.where(), "not a valid code for this photo")

    def mcu(self):
        start = self.where()
        self.count += 1
        first = True
        for dc, ac, ci in self.h.blocks:
            s = self.huff(dc)
            if s > 11:
                raise Bad(self.where(), "impossible brightness step")
            if s:
                v = self.bits(s)
                self.preds[ci] += v if v >= 1 << (s - 1) else v - (1 << s) + 1
            if first and self.trace is not None:
                self.trace.append((self.count - 1, start, self.preds[0]))
            first = False
            k = 1
            while k < 64:
                rs = self.huff(ac)
                r, s = rs >> 4, rs & 15
                if s == 0:
                    if r == 15:
                        k += 16
                        if k > 64:
                            raise Bad(self.where(), "block overflow")
                        continue
                    break
                k += r
                if k > 63 or s > 10:
                    raise Bad(self.where(), "block overflow")
                self.bits(s)
                k += 1

    def end_of_segment(self, want):
        """After an interval or the last block: padding, then the expected marker. Returns the position after it."""
        if self.nbits >= 8 or (self.nbits and self.buf != (1 << self.nbits) - 1):
            raise Bad(self.where(), "stray data before a marker")
        self.buf = self.nbits = 0
        self._fill()
        if self.marker != want:
            raise Bad(self.pos, "wrong or missing marker")
        self.marker = None
        self.pos += 2
        self.preds = [0] * self.h.ncomp
        return self.pos


# -- reading the carved candidate as a chain of pieces ---------------------------------------------------
class Chain:
    """The photo as pieces [(absolute start, absolute end or None for 'runs on')], read as one stream."""

    def __init__(self, img, pieces):
        self.img, self.pieces = img, pieces

    def bytes_until(self, limit):
        out = bytearray()
        for a, b in self.pieces:
            end = b if b is not None else a + max(0, limit - len(out))
            out += self.img.read(a, max(0, min(end - a, limit - len(out))))
            if len(out) >= limit:
                break
        return bytes(out)

    def to_abs(self, v):
        for a, b in self.pieces:
            span = (b - a) if b is not None else None
            if span is None or v < span:
                return a + v
            v -= span
        return None


class Result:
    def __init__(self, status, extents, note=""):
        self.status, self.extents, self.note = status, extents, note

    @property
    def length(self):
        return sum(n for _, n in self.extents)


def analyze(img, start, cluster=4096, skipped=lambda off: False):
    """Check a carved JPEG at `start`; rebuild it from pieces if it was split.

    Returns a Result (status ok / repaired / broken / unchecked) or None if it is not a JPEG at all."""
    def get(off, n):
        return img.read(off, n)
    try:
        hdr = Header(get, start)
    except Unsupported:
        return Result("unchecked", [], "progressive JPEG: not checked for pieces")
    except (Bad, struct.error, IndexError):
        return None
    est = max(1 << 20, hdr.x * hdr.y * 2)                      # generous size bound for one photo
    search = Search(img, hdr, start, cluster, skipped, est)
    found = search.run([(start, None)], 0)
    if found:
        pieces = found
        ext = [(a, b - a) for a, b in pieces]
        if len(pieces) == 1:
            return Result("ok", ext, "checked: the photo's data is complete")
        return Result("repaired", ext, f"rebuilt from {len(pieces)} pieces (each join checked by decoding)")
    cut = search.best_cut
    return Result("broken", [(start, max(cut - start, 0))],
                  "stored in pieces that could not all be found: only the first part is here")


class Search:
    def __init__(self, img, hdr, start, cluster, skipped, est):
        self.img, self.h, self.start, self.c = img, hdr, start, cluster
        self.skipped, self.est = skipped, est
        self.best_cut = start
        self.tries = 0

    # -- walking the data -----------------------------------------------------------------------------------
    def walk(self, chain):
        """Follow the restart markers (or decode, without them) along a chain.
        Returns ('ok', end virtual pos) or ('break', last good virtual pos, bad virtual pos, markers seen)."""
        data = chain.bytes_until(self.est)
        v0 = self.h.data_start - self.start
        if not self.h.ri:
            z = data.find(ZERO_RUN, v0)
            if z >= 0:
                data = data[:z]                      # zeros decode as valid codes: never read past a zero run
            dec = Decoder(self.h, data, v0)
            dec.trace = self.trace = []
            self.snaps = [dec.snapshot()]
            try:
                for i in range(self.h.mcus):
                    if i and i % SNAP_EVERY == 0:
                        self.snaps.append(dec.snapshot())
                    dec.mcu()
                return ("ok", dec.end_of_segment(0xD9), None, None)
            except Bad as e:
                return ("break", v0, e.pos, 0)
        need = self.h.intervals - 1
        seen, last_good, pos = 0, v0, v0
        while True:
            m = MARKER.search(data, pos)
            z = data.find(ZERO_RUN, pos, m.start() if m else len(data))
            if z >= 0:
                return ("break", last_good, z, seen)
            if not m:
                return ("break", last_good, len(data), seen)
            kind = data[m.start() + 1]
            want = 0xD0 + seen % 8 if seen < need else 0xD9
            if kind != want:
                return ("break", last_good, m.start(), seen)
            if kind == 0xD9:
                return ("ok", m.start() + 2, None, seen)
            seen += 1
            last_good = pos = m.start() + 2

    # -- the search -----------------------------------------------------------------------------------------
    def run(self, pieces, depth, anchor=None):
        """anchor: (virtual position, markers seen) where the last piece's checked data begins."""
        chain = Chain(self.img, pieces)
        res = self.walk(chain)
        if res[0] == "ok":
            end_v = res[1]
            if not self.h.ri:
                return self._close(pieces, end_v)
            if len(pieces) == 1:
                return self._close(pieces, end_v)      # one piece, every marker in order: fast path, no decoding
            # a rebuilt photo: prove every interval decodes and the blocks add up
            if self._decode_all(chain, end_v):
                return self._close(pieces, end_v)
            return None
        _, good_v, bad_v, seen = res
        if self.h.ri:
            # restart markers can line up by chance in another photo's data; decoding pins the real break
            good_v, bad_v, seen = self._refine(chain, anchor or (self.h.data_start - self.start, 0),
                                               good_v, bad_v, seen)
        if self.h.ri:
            keep_v = min(bad_v, good_v + 1)                  # up to the last restart marker that checked out
        else:
            keep_v = max(good_v, bad_v - (bad_v % self.c))   # no markers: up to the cluster boundary before the break
        self.best_cut = max(self.best_cut, chain.to_abs(keep_v) or self.start)
        if depth + 1 >= MAX_PIECES:
            return None
        last_a, _ = pieces[-1]
        bad_abs = chain.to_abs(bad_v)
        good_abs = chain.to_abs(good_v)
        if bad_abs is None or good_abs is None:
            return None
        # possible cut points: cluster boundaries between the last good spot and the bad one
        first = good_abs - ((good_abs - self.start) % self.c)
        # a break is noticed up to a few bytes before the real boundary (a marker's FF can be the last byte of a
        # piece; the decoder reads ahead), so round down from just past the bad spot
        top = bad_abs + 8
        cuts = [b for b in range(top - ((top - self.start) % self.c), first - 1, -self.c)
                if b > last_a and b > self.h.data_start]
        snaps = list(getattr(self, "snaps", []))
        trace = list(getattr(self, "trace", []))
        if not cuts:
            return None
        lo = cuts[-1]
        region = self.img.read(lo, min(cuts[0] + SEARCH_BYTES, self.img.size) - lo)
        marks = [m.start() for m in MARKER.finditer(region)] if self.h.ri else None
        for cut in cuts[:8]:
            scored = []
            for nxt in self._candidates(cut, seen, region, lo, marks):
                if len(scored) >= PER_CUT:
                    break
                trial = pieces[:-1] + [(last_a, cut), (nxt, None)]
                self.tries += 1
                if self.tries > MAX_CANDIDATES:
                    break
                score = self._join_ok(trial, good_v, seen, snaps, trace)
                if score is None:
                    continue
                if self.h.ri:
                    # with markers every fit is equally good: follow it straight away, back out if it fails later
                    done = self.run(trial, depth + 1, (good_v, seen))
                    if done:
                        return done
                    continue
                scored.append((score, nxt, trial))
            for score, nxt, trial in sorted(scored, key=lambda t: (t[0], t[1])):
                done = self.run(trial, depth + 1, (good_v, seen))
                if done:
                    return done
            if self.tries > MAX_CANDIDATES:
                return None
        return None

    def _refine(self, chain, anchor, good_v, bad_v, seen):
        """Decode interval by interval from the anchor to the break the marker scan found; the first interval
        that does not decode is where this piece really ends."""
        v, k = anchor
        data = chain.bytes_until(bad_v + 16)
        while k < seen and v < good_v:
            dec = Decoder(self.h, data, v)
            try:
                for _ in range(min(self.h.ri, self.h.mcus - k * self.h.ri)):
                    dec.mcu()
                v = dec.end_of_segment(0xD0 + k % 8)
                k += 1
            except Bad as e:
                return v, e.pos, k
        return good_v, bad_v, seen

    def _candidates(self, cut, seen, region, lo, marks):
        """Clusters after the cut whose data could be the continuation (region = image bytes from lo)."""
        hi = lo + len(region)
        want = (0xD0 + seen % 8) if seen < self.h.intervals - 1 else 0xD9
        # a marker can straddle the cut: its FF is the last byte of this piece, its number the next piece's first
        ends_ff = self.img.read(cut - 1, 1) == b"\xff"
        for x in range(cut + self.c, hi, self.c):          # x == cut would be no gap at all
            if self.skipped(x):
                continue
            r = x - lo
            head = region[r:r + 16]
            if not head or any(head.startswith(s) for s in SIGNATURES) or region[r:r + 512] == ZERO_RUN:
                continue
            if marks is not None and ends_ff and head[0] not in (0x00, 0xFF):
                if head[0] == want:
                    yield x
                continue
            if marks is not None:
                i = bisect.bisect_left(marks, r + (1 if ends_ff else 0))
                # only a marker inside this cluster can rule it out: a short piece may end before the next one
                if i < len(marks) and marks[i] < r + self.c and region[marks[i] + 1] != want:
                    continue
                if region.find(ZERO_RUN, r, min(marks[i] if i < len(marks) else len(region), r + self.c)) >= 0:
                    continue
            else:
                w = region[r:r + 2048]
                e = w.find(b"\xff\xd9")
                if e >= 0:
                    w = w[:e + 2]                          # a short last piece: ignore the slack after the photo's end
                if re.search(rb"\xff[^\x00\xff\xd0-\xd7\xd9]", w):
                    continue
            yield x

    def _join_ok(self, pieces, good_v, seen, snaps, trace=()):
        """Decode across the join: the interval it falls in (with markers) or a stretch past it."""
        chain = Chain(self.img, pieces)
        joined_v = sum(b - a for a, b in pieces[:-1])
        data = chain.bytes_until(joined_v + 4 * self.c + (64 << 10))
        z = data.find(ZERO_RUN, good_v)
        if z >= 0:
            data = data[:z]
        dec = Decoder(self.h, data, good_v)
        try:
            if self.h.ri:
                left = min(self.h.ri, self.h.mcus - seen * self.h.ri)
                for _ in range(left):
                    dec.mcu()
                dec.end_of_segment(0xD0 + seen % 8 if seen < self.h.intervals - 1 else 0xD9)
                return 0.0
            # resume from the last saved state before the join instead of decoding the first piece again
            usable = [sn for sn in snaps if sn[1] <= joined_v - 4]
            if usable:
                dec.restore(usable[-1])
            dec.trace = []
            # decode past the join far enough to see two full rows of the new piece (for the brightness check)
            row_target = None
            while dec.count < self.h.mcus:
                if dec.where() >= joined_v and row_target is None:
                    row_target = dec.count + 2 * self.h.mcux + 2
                if dec.where() >= joined_v + 2 * self.c and (row_target is None or dec.count >= row_target):
                    break
                if dec.where() >= joined_v + (256 << 10):
                    break
                dec.mcu()
            if dec.count >= self.h.mcus:
                dec.end_of_segment(0xD9)              # the photo ended inside the window: it must end properly
            return self._continuous(trace, dec.trace, joined_v)
        except Bad as e:
            # the continuation decoded cleanly for at least a cluster: accept it; a later break (a short piece
            # followed by another gap) is found by the next round, and the whole photo is verified at the end
            if e.pos < joined_v + max(self.c, 2048):
                return None
            return 0.0 if self.h.ri else self._continuous(trace, dec.trace or [], joined_v)

    def _continuous(self, before, after, joined_v):
        """Without restart markers, clean decoding is not enough: Huffman data resynchronises, so another
        photo's bytes (or this photo's own data from further on) can decode too. So look at the picture: each
        block's brightness against the block above it. Returns a roughness score for the row across the join
        (lower is smoother; candidates are tried smoothest first), or None when it is clearly not a fit:
        far rougher across the join than the new piece's own next row, the same patch of the photo."""
        w = self.h.mcux
        above = {m: dc for m, start, dc in before if start < joined_v - 16}
        new = {m: dc for m, start, dc in after if start >= joined_v}
        if not new:
            return 0.0
        first = min(new)
        cross = [min(abs(new[m] - above[m - w]), 64) for m in new if m < first + w and m - w in above]
        inner = [min(abs(new[m] - new[m - w]), 64) for m in new if first + w <= m < first + 2 * w and m - w in new]
        if len(cross) < 8:
            return 0.0                                   # a join in the photo's first row: nothing above to compare
        c = sum(cross) / len(cross)
        if len(inner) >= 8:
            i = sum(inner) / len(inner)
            return c if c <= max(2.5 * i, i + 20, 24) else None
        return c if c <= 24 else None                    # no second row to compare with: hold it to a strict bar

    def _decode_all(self, chain, end_v):
        data = chain.bytes_until(end_v)
        dec = Decoder(self.h, data, self.h.data_start - self.start)
        try:
            for i in range(self.h.intervals):
                for _ in range(min(self.h.ri, self.h.mcus - i * self.h.ri)):
                    dec.mcu()
                dec.end_of_segment(0xD0 + i % 8 if i < self.h.intervals - 1 else 0xD9)
            return True
        except Bad:
            return False

    def _close(self, pieces, end_v):
        out, left = [], end_v
        for a, b in pieces:
            span = (b - a) if b is not None else left
            take = min(span, left)
            out.append((a, a + take))
            left -= take
            if left <= 0:
                break
        return out
