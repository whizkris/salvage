"""LZNT1, the compression behind NTFS's "compress contents to save disk space".

A compressed file is split into compression units (normally 16 clusters = 64 KB). In the run
list, a unit that saved space has some real clusters followed by a sparse hole: the real
clusters hold LZNT1 data. A unit with no hole is stored as is; a unit that is all hole is zeros.

LZNT1 data is a series of chunks, each decoding to at most 4096 bytes. A 2-byte header says
how long the chunk is and whether it is compressed. Inside, a flag byte precedes every 8 tokens:
a 0 bit is a literal byte, a 1 bit a 2-byte back-reference whose split between offset and length
depends on how far into the 4 KB chunk the decoder is.
"""
CHUNK = 4096


class CorruptData(ValueError):
    pass


def decompress_chunk(data):
    out = bytearray()
    i, n = 0, len(data)
    while i < n:
        flags = data[i]
        i += 1
        for bit in range(8):
            if i >= n:
                break
            if not (flags >> bit) & 1:
                out.append(data[i])
                i += 1
                continue
            if i + 1 >= n:
                raise CorruptData("back-reference cut short")
            token = data[i] | data[i + 1] << 8
            i += 2
            pos = len(out)
            if pos == 0:
                raise CorruptData("back-reference before any data")
            shift, j = 12, pos - 1
            while j >= 0x10:
                j >>= 1
                shift -= 1
            length = (token & ((1 << shift) - 1)) + 3
            offset = (token >> shift) + 1
            if offset > pos:
                raise CorruptData("back-reference before the start of the chunk")
            start = pos - offset
            for k in range(length):                 # byte by byte: the copy may overlap itself
                out.append(out[start + k])
    if len(out) > CHUNK:
        raise CorruptData("chunk decodes to more than 4 KB")
    return bytes(out)


def decompress(data, limit):
    """Decode a whole compression unit's LZNT1 stream, up to `limit` bytes."""
    out = bytearray()
    i = 0
    while i + 2 <= len(data) and len(out) < limit:
        header = data[i] | data[i + 1] << 8
        if header == 0:
            break
        size = (header & 0x0FFF) + 1
        body = data[i + 2:i + 2 + size]
        if len(body) < size:
            raise CorruptData("chunk runs past the end of the unit")
        if header & 0x8000:
            out += decompress_chunk(body)
        else:
            out += body                                   # stored as is
        i += 2 + size
    return bytes(out[:limit])
