"""Find files by their contents when the filesystem that listed them is gone or damaged.

Files start on a cluster boundary, so only sector-aligned hits count. Each type has a parser
that walks the file's own structure to find where it ends (JPEG markers, PNG chunks, MP4
boxes, a ZIP's end record...), so a carved file is the real file, not a guess of fixed size.
A carved file is only right if the original was stored in one piece: fragmented files come out
cut off or mixed with other data, and the report says carving cannot tell the difference.
Space already covered by files the filesystem knows about is skipped.
"""
import bisect
import os
import struct
import time

BLOCK = 32 << 20
MAX = {"jpg": 64 << 20, "png": 64 << 20, "gif": 32 << 20, "pdf": 256 << 20, "zip": 1 << 30,
       "riff": 2 << 30, "mp4": 8 << 30}


class Reader:
    """Sequential reads from the image with a small cache, for the end-of-file parsers."""

    def __init__(self, img):
        self.img = img
        self.base = -1
        self.buf = b""

    def get(self, off, n):
        if self.base <= off and off + n <= self.base + len(self.buf):
            return self.buf[off - self.base:off - self.base + n]
        self.base = off
        self.buf = self.img.read(off, max(n, 1 << 20))
        return self.buf[:n]

    def find(self, needle, start, limit):
        """First offset >= start of needle, searching at most `limit` bytes."""
        pos, end = start, start + limit
        while pos < end:
            chunk = self.img.read(pos, min(4 << 20, end - pos) + len(needle) - 1)
            i = chunk.find(needle)
            if i >= 0:
                return pos + i
            pos += 4 << 20
            if pos >= self.img.size:
                return -1
        return -1


# -- end-of-file parsers: return the file's length, or None if it is not really this type -------
def end_jpeg(r, off):
    pos = off + 2
    limit = off + MAX["jpg"]
    while pos < limit:
        h = r.get(pos, 4)
        if len(h) < 2 or h[0] != 0xFF:
            return None
        m = h[1]
        if m == 0xFF:
            pos += 1
            continue
        if m == 0xD9:
            return pos + 2 - off
        if m in (0x01, *range(0xD0, 0xD8)):
            pos += 2
            continue
        seg, = struct.unpack(">H", h[2:4])
        if seg < 2:
            return None
        pos += 2 + seg
        if m == 0xDA:                                   # entropy-coded data: find the next real marker
            while pos < limit:
                chunk = r.get(pos, 1 << 16)
                if not chunk.strip(b"\0") and len(chunk) == 1 << 16:
                    return None                         # ran into empty space: cut off
                i = chunk.find(b"\xff")
                while i >= 0 and i + 1 < len(chunk) and (chunk[i + 1] == 0 or 0xD0 <= chunk[i + 1] <= 0xD7):
                    i = chunk.find(b"\xff", i + 2)
                if i >= 0 and i + 1 < len(chunk):
                    pos += i
                    break
                pos += max(len(chunk) - 1, 1)
    return None


def end_png(r, off):
    pos = off + 8
    while pos < off + MAX["png"]:
        h = r.get(pos, 8)
        if len(h) < 8:
            return None
        ln, typ = struct.unpack(">I4s", h)
        if not typ.isalpha() or ln > MAX["png"]:
            return None
        pos += 12 + ln
        if typ == b"IEND":
            return pos - off
    return None


def end_gif(r, off):
    h = r.get(off, 13)
    pos = off + 13
    if h[10] & 0x80:
        pos += 3 << ((h[10] & 7) + 1)

    def sub_blocks(p):
        while True:
            n = r.get(p, 1)
            if not n:
                return None
            p += 1
            if n[0] == 0:
                return p
            p += n[0]
    while pos < off + MAX["gif"]:
        b = r.get(pos, 1)
        if not b:
            return None
        if b[0] == 0x3B:
            return pos + 1 - off
        if b[0] == 0x21:
            pos = sub_blocks(pos + 2)
        elif b[0] == 0x2C:
            d = r.get(pos, 10)
            pos += 10
            if d[9] & 0x80:
                pos += 3 << ((d[9] & 7) + 1)
            pos = sub_blocks(pos + 1)
        else:
            return None
        if pos is None:
            return None
    return None


def end_pdf(r, off, next_hit):
    """The last %%EOF before the next file's start (a PDF updated in place has several)."""
    limit = min(MAX["pdf"], (next_hit - off) if next_hit else MAX["pdf"])
    end, pos = None, off
    while True:
        i = r.find(b"%%EOF", pos, off + limit - pos)
        if i < 0:
            break
        end = i + 5
        tail = r.get(end, 2)
        end += 2 if tail == b"\r\n" else 1 if tail[:1] in (b"\n", b"\r") else 0
        pos = i + 5
    return None if end is None else end - off


def end_zip(r, off):
    pos = off
    while True:
        i = r.find(b"PK\x05\x06", pos, off + MAX["zip"] - pos)
        if i < 0:
            return None
        rec = r.get(i, 22)
        cd_size, cd_off, clen = struct.unpack_from("<IIH", rec, 12)
        if r.get(off + cd_off, 4) == b"PK\x01\x02" and off + cd_off + cd_size == i:
            return i + 22 + clen - off
        pos = i + 4


def end_riff(r, off):
    size, kind = struct.unpack("<I4s", r.get(off + 4, 8))
    if kind not in (b"WAVE", b"AVI ", b"WEBP") or size < 4:
        return None
    return size + 8


MP4_BOXES = {b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"uuid", b"meta", b"pdin", b"moof",
             b"mfra", b"sidx", b"styp", b"prft", b"emsg", b"jumb", b"pnot", b"junk", b"idat", b"iinf"}


def end_mp4(r, off):
    pos, seen = off, set()
    while pos < off + MAX["mp4"]:
        h = r.get(pos, 16)
        if len(h) < 8:
            break
        size, typ = struct.unpack(">I4s", h[:8])
        if typ not in MP4_BOXES:
            break
        if size == 1:
            size, = struct.unpack(">Q", h[8:16])
        elif size == 0:
            return None                                  # "runs to end of file": no way to know
        if size < 8:
            break
        seen.add(typ)
        pos += size
    if b"mdat" in seen and (b"moov" in seen or b"meta" in seen):
        return pos - off
    return None


def mp4_ext(r, off):
    brand = r.get(off + 8, 4)
    if brand == b"qt  ":
        return "mov"
    if brand in (b"heic", b"heix", b"mif1", b"msf1", b"hevc"):
        return "heic"
    if brand.startswith(b"3g"):
        return "3gp"
    if brand in (b"M4A ", b"M4B "):
        return "m4a"
    return "mp4"


def zip_ext(r, off, length):
    head = r.get(off, min(length, 1 << 16))
    if b"[Content_Types].xml" in head or b"_rels/" in head:
        for key, ext in ((b"word/", "docx"), (b"xl/", "xlsx"), (b"ppt/", "pptx")):
            if key in head:
                return ext
    if b"mimetypeapplication/vnd.oasis.opendocument.text" in head:
        return "odt"
    if b"AndroidManifest.xml" in head:
        return "apk"
    return "zip"


# signature, type, offset of the signature from the file start
SIGNATURES = [(b"\xff\xd8\xff", "jpg", 0), (b"\x89PNG\r\n\x1a\n", "png", 0), (b"GIF87a", "gif", 0),
              (b"GIF89a", "gif", 0), (b"%PDF-", "pdf", 0), (b"PK\x03\x04", "zip", 0),
              (b"RIFF", "riff", 0), (b"ftyp", "mp4", 4)]


class Carver:
    def __init__(self, img, skip=(), align=512, log=print, cluster_of=None):
        """cluster_of(offset) -> the filesystem's cluster size there (pieces of a file start on clusters)."""
        self.img, self.align, self.log = img, align, log
        self.cluster_of = cluster_of or (lambda off: 4096)
        self.reader = Reader(img)
        merged = []
        for a, b in sorted(skip):
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        self.skip_lo = [a for a, _ in merged]
        self.skip_hi = [b for _, b in merged]

    def _skipped(self, off):
        i = bisect.bisect_right(self.skip_lo, off) - 1
        return i >= 0 and off < self.skip_hi[i]

    def hits(self, lo=0, hi=None):
        hi = self.img.size if hi is None else hi
        longest = max(len(s) + o for s, _, o in SIGNATURES)
        out = []
        pos = lo
        last = time.time()
        while pos < hi:
            if time.time() - last >= 10:
                last = time.time()
                self.log(f"carving: {100 * (pos - lo) / max(hi - lo, 1):.1f}% scanned, {len(out):,} candidates")
            block = self.img.read(pos, min(BLOCK, hi - pos) + longest)
            if block.count(0) == len(block):
                pos += BLOCK
                continue
            for sig, kind, rel in SIGNATURES:
                i = block.find(sig)
                while i >= 0:
                    start = pos + i - rel
                    if i < BLOCK and start % self.align == 0 and start >= lo and not self._skipped(start):
                        out.append((start, kind))
                    i = block.find(sig, i + 1)
            pos += BLOCK
        return sorted(set(out))

    def carve(self, lo=0, hi=None):
        """[(offset, length, ext, extents, note)] of every file found, earliest first, never overlapping.

        extents: where the file's bytes are; more than one piece for a photo rebuilt from pieces."""
        from . import jpeg, png
        hits = self.hits(lo, hi)
        starts = [h[0] for h in hits]
        found = []
        claimed_to = -1
        claimed = []                        # later pieces of rebuilt photos
        for k, (off, kind) in enumerate(hits):
            if off < claimed_to or any(a <= off < a + n for a, n in claimed):
                continue                    # inside a file already carved (e.g. a photo in a document)
            r = self.reader
            nxt = next((s for s in starts[k + 1:] if s > off), None)
            note = ""
            if kind in ("jpg", "png"):
                checker = jpeg if kind == "jpg" else png
                res = checker.analyze(self.img, off, self.cluster_of(off), self._skipped)
                if res is None:
                    continue
                if res.status in ("ok", "repaired", "broken") and res.length > 0:
                    found.append((off, res.length, kind, res.extents, res.note))
                    claimed_to = res.extents[0][0] + res.extents[0][1]
                    claimed += res.extents[1:]
                    continue
                note = res.note                     # progressive: fall back to the plain end search
            try:
                if kind == "jpg":
                    ln = end_jpeg(r, off)
                elif kind == "png":
                    ln = end_png(r, off)
                elif kind == "gif":
                    ln = end_gif(r, off)
                elif kind == "pdf":
                    ln = end_pdf(r, off, nxt)
                elif kind == "zip":
                    ln = end_zip(r, off)
                elif kind == "riff":
                    ln = end_riff(r, off)
                else:
                    ln = end_mp4(r, off)
            except (struct.error, IndexError, TypeError):
                ln = None
            if not ln or ln <= 0 or off + ln > self.img.size:
                continue
            ext = kind
            if kind == "mp4":
                ext = mp4_ext(r, off)
            elif kind == "zip":
                ext = zip_ext(r, off, ln)
            elif kind == "riff":
                ext = {b"WAVE": "wav", b"AVI ": "avi", b"WEBP": "webp"}[r.get(off + 8, 4)]
            found.append((off, ln, ext, [(off, ln)], note))
            claimed_to = off + ln
        return found


def carved_name(off, ext):
    return os.path.join(ext, f"{off:012x}.{ext}")
