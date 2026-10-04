"""Check carved PNG images, and put PNGs stored in pieces back together.

A PNG is a row of chunks: length, four-letter type, data, and a CRC-32 checksum of type + data. That
makes pieces easy to prove: a chunk whose checksum fails is where the image was cut, the cut is a
cluster boundary inside that chunk, and a candidate continuation only counts if the chunk, finished
with its bytes, has the right checksum (a wrong piece passes about once in four billion) and is
followed by another real chunk. Up to 4 pieces. A single chunk spread over more than two pieces (a
piece smaller than one chunk) cannot be proved this way, so such an image is reported incomplete.
"""
import struct
import zlib

from .jpeg import Result

SIG = b"\x89PNG\r\n\x1a\n"
MAX_PIECES = 4
SEARCH_BYTES = 16 << 20
MAX_CHUNK = 1 << 26
FOREIGN = (b"\xff\xd8\xff", SIG, b"%PDF-", b"PK\x03\x04", b"GIF8", b"RIFF")


def plausible_header(h):
    """Does an 8-byte chunk header look real: sensible length and a four-letter type?"""
    if len(h) < 8:
        return False
    ln, typ = struct.unpack(">I4s", h)
    return ln <= MAX_CHUNK and typ.isalpha()


class Pieces:
    def __init__(self, img, pieces):
        self.img, self.pieces = img, pieces

    def read(self, v, n):
        """n bytes at virtual position v of the chained pieces (the last piece runs on)."""
        out = bytearray()
        for a, b in self.pieces:
            span = (b - a) if b is not None else 1 << 62
            if v < span:
                take = min(n - len(out), span - v)
                out += self.img.read(a + v, take)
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


def walk(chain):
    """('ok', end) when every chunk checks out up to IEND, else ('break', chunk start, chunk end guess)."""
    v = 8
    for _ in range(1 << 20):
        h = chain.read(v, 8)
        if not plausible_header(h):
            return ("break", v, v + 8)
        ln, typ = struct.unpack(">I4s", h)
        body = chain.read(v + 8, ln + 4)
        if len(body) < ln + 4 or zlib.crc32(typ + body[:ln]) != struct.unpack(">I", body[ln:])[0]:
            return ("break", v, v + 12 + ln)
        v += 12 + ln
        if typ == b"IEND":
            return ("ok", v)
    return ("break", v, v)


def analyze(img, start, cluster=4096, skipped=lambda off: False):
    head = img.read(start, 33)
    if head[:8] != SIG or head[12:16] != b"IHDR" or struct.unpack(">I", head[8:12])[0] != 13:
        return None
    pieces = [(start, None)]
    keep_v = 8
    for _ in range(MAX_PIECES):
        chain = Pieces(img, pieces)
        res = walk(chain)
        if res[0] == "ok":
            ext = extents_upto(pieces, res[1])
            if len(ext) == 1:
                return Result("ok", ext, "checked: every chunk's checksum is right")
            return Result("repaired", ext, f"rebuilt from {len(ext)} pieces (each join proved by the PNG's checksums)")
        _, c_start, c_end = res
        keep_v = max(keep_v, c_start)
        if len(pieces) >= MAX_PIECES:
            break
        joined = _find_join(img, chain, pieces, c_start, cluster, skipped)
        if joined is None:
            break
        pieces = joined
    # keep everything up to the last chunk whose checksum was right (joins made so far were proved)
    return Result("broken", extents_upto(pieces, keep_v),
                  "stored in pieces that could not all be found: only the first part is here")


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


def _find_join(img, chain, pieces, c_start, c, skipped):
    """The chunk at virtual c_start fails its checksum: find the cut inside it and where it continues."""
    last_a, _ = pieces[-1]
    start_abs = chain.to_abs(c_start)
    if start_abs is None:
        return None
    head_known = chain.read(c_start, 8)
    if plausible_header(head_known):
        ln = struct.unpack(">I", head_known[:4])[0]
        c_end_abs = start_abs + 12 + ln
    else:
        ln = None
        c_end_abs = start_abs + 8
    origin = pieces[0][0]
    # cut points: cluster boundaries from the chunk's start to its (claimed) end, latest first
    lo_cut = start_abs - ((start_abs - origin) % c)
    hi_cut = min(c_end_abs, start_abs + MAX_CHUNK)
    cuts = [b for b in range(hi_cut - ((hi_cut - origin) % c), lo_cut - 1, -c) if b > last_a]
    for cut in cuts:
        before = img.read(start_abs, cut - start_abs) if cut > start_abs else b""
        region_lo = cut + c
        region = img.read(region_lo, min(SEARCH_BYTES, img.size - region_lo))
        for r in range(0, len(region), c):
            x = region_lo + r
            if skipped(x) or any(region[r:r + 8].startswith(s) for s in FOREIGN):
                continue
            h = (before + region[r:r + 8])[:8]
            if not plausible_header(h):
                continue
            n, typ = struct.unpack(">I4s", h)
            need = 12 + n
            if len(before) >= need:
                continue                                  # the cut would have to lie inside this chunk
            tail = region[r:r + (need - len(before)) + 8]
            body = (before + tail)[8:8 + n + 4]
            if len(body) < n + 4:
                continue
            if zlib.crc32(typ + body[:n]) != struct.unpack(">I", body[n:])[0]:
                continue
            nxt = (before + tail)[need:need + 8]
            if typ != b"IEND" and not plausible_header(nxt):
                continue
            return pieces[:-1] + [(last_a, cut), (x, None)]
    return None
