"""Synthetic damaged discs for the FakeDrive: tests, demos (`discrescue --simulate vcd ...`).

Every sample is built from scratch (no real disc content), with known damage, so a
test can check the tool recovers exactly what was recoverable and reports exactly
what was not.
"""
import struct

from .fake import FakeDisc, noise, scr_bytes, xa_form1_sector, xa_form2_sector

DATE = bytes([126, 1, 8, 12, 0, 0, 0])      # 2026-01-08 12:00:00 GMT


def _both16(n):
    return struct.pack("<H", n) + struct.pack(">H", n)


def _both32(n):
    return struct.pack("<I", n) + struct.pack(">I", n)


def _record(name, lba, size, is_dir, xa_form2=False):
    nb = name if isinstance(name, bytes) else name.encode("ascii")
    pad = b"" if len(nb) % 2 else b"\0"
    su = b""
    if xa_form2:
        su = b"\0\0\0\0" + struct.pack(">H", 0x1555) + b"XA" + b"\x01" + b"\0" * 5
    rl = 33 + len(nb) + len(pad) + len(su)
    return (bytes([rl, 0]) + _both32(lba) + _both32(size) + DATE + bytes([2 if is_dir else 0, 0, 0])
            + _both16(1) + bytes([len(nb)]) + nb + pad + su)


def build_iso(tree, label="FAKE", first_free=19, placed=None):
    """tree: {'NAME': bytes | dict | ('extent', lba, size, xa_form2)}.

    Returns (sectors {lba: 2048 bytes}, next free lba). Files given as bytes are
    stored after the directories; ('extent', ...) entries point at sectors the
    caller fills (e.g. Video CD video tracks).
    """
    sectors = {}
    nxt = [first_free]

    def alloc(n):
        a = nxt[0]
        nxt[0] += n
        return a

    # first pass: give every directory one sector (enough for small samples)
    def assign(node):
        info = {"lba": alloc(1), "children": {}}
        for name, val in sorted(node.items()):
            if isinstance(val, dict):
                info["children"][name] = assign(val)
        return info
    dirs = assign(tree)

    def write(node, info, parent_lba):
        recs = [_record(b"\x00", info["lba"], 2048, True), _record(b"\x01", parent_lba, 2048, True)]
        for name, val in sorted(node.items()):
            if isinstance(val, dict):
                recs.append(_record(name, info["children"][name]["lba"], 2048, True))
                write(val, info["children"][name], info["lba"])
            elif isinstance(val, tuple):
                _, lba, size, xa2 = val
                recs.append(_record(name + ";1", lba, size, False, xa2))
            else:
                n = max(1, -(-len(val) // 2048))
                lba = alloc(n)
                for i in range(n):
                    sectors[lba + i] = val[i * 2048:(i + 1) * 2048].ljust(2048, b"\0")
                recs.append(_record(name + ";1", lba, len(val), False))
        blob = b"".join(recs)
        assert len(blob) <= 2048, "sample directory too big for one sector"
        sectors[info["lba"]] = blob.ljust(2048, b"\0")
    write(tree, dirs, dirs["lba"])

    pvd = bytearray(2048)
    pvd[0], pvd[1:6], pvd[6] = 1, b"CD001", 1
    pvd[40:72] = label.encode("ascii").ljust(32)
    total = placed or nxt[0]
    pvd[80:88] = _both32(total)
    pvd[120:124] = _both16(1)
    pvd[124:128] = _both16(1)
    pvd[128:132] = _both16(2048)
    root = _record(b"\x00", dirs["lba"], 2048, True)
    pvd[156:156 + len(root)] = root
    sectors[16] = bytes(pvd)
    term = bytearray(2048)
    term[0], term[1:6], term[6] = 255, b"CD001", 1
    sectors[17] = bytes(term)
    return sectors, nxt[0]


def _mpeg_payload(t_seconds, seed):
    return scr_bytes(t_seconds) + noise(seed, 2324 - 12)


def video_cd(minutes=0.5):
    """Track 1 = filesystem (with 8 form-2 CD-i sectors), tracks 2-3 = MPEG video in form 2."""
    t1_len = 300
    v1 = int(20 * 75)                      # 20 s short video
    v2 = int(minutes * 60 * 75)
    gap = 150
    t2, t3 = t1_len, t1_len + v1 + gap
    total = t3 + v2
    tree = {"CDI": {"CDI_VCD.APP": ("extent", 250, 8 * 2324, True)},
            "MPEGAV": {"AVSEQ01.DAT": ("extent", t2, v1 * 2324, True),
                       "AVSEQ02.DAT": ("extent", t3, v2 * 2324, True)},
            "VCD": {"INFO.VCD": b"VIDEO_CD" + bytes(2040), "ENTRIES.VCD": b"ENTRYVCD" + bytes(2040)}}
    fs, _ = build_iso(tree, "NEW", placed=total)
    d = FakeDisc(0x09, total, [(1, 0, False), (2, t2, False), (3, t3, False)], label="NEW")
    for lba in range(t1_len):
        d.content[lba] = ("form1", xa_form1_sector(lba, fs.get(lba, bytes(2048))))
    for lba in range(250, 258):
        d.content[lba] = ("xa", xa_form2_sector(lba, noise(f"cdi{lba}", 2324)))
    for start, n in ((t2, v1), (t3, v2)):
        for i in range(n):
            d.content[start + i] = ("xa", xa_form2_sector(start + i, _mpeg_payload(i / 75, f"v{start + i}")))
    for i in range(t2 + v1, t3):
        d.content[i] = ("xa", xa_form2_sector(i, bytes(2324)))          # pregap padding
    # damage like the real disc: a dead patch, flaky bytes around it, some bytes gone for good
    d.dead.update(range(t3 + 600, t3 + 606))
    d.dead.add(5)                                                       # inside track 1
    for lba in range(t3 + 590, t3 + 600):
        d.flaky[lba] = set(range(100, 140))
    for lba in range(t3 + 606, t3 + 612):
        d.flaky[lba] = set(range(400, 430))
        d.gone[lba] = set(range(1000, 1010))
    d.flaky[t2 + 30] = {2000}
    d.expected = {"dead": len(d.dead), "gone_sectors": 6}
    return d


def data_cd():
    files = {"PHOTOS": {f"IMG_{i:04d}.JPG": noise(f"img{i}", 30000 + i * 1000) for i in range(6)},
             "README.TXT": b"hello from a fake disc\r\n" * 50}
    fs, nxt = build_iso(files, "HOLIDAY")
    total = nxt + 200
    d = FakeDisc(0x09, total, [(1, 0, False)], label="HOLIDAY")
    for lba in range(total):
        d.content[lba] = ("cooked", fs.get(lba, bytes(2048)))
    # kill two sectors inside the third photo
    target = None
    for lba, data in fs.items():
        if data.startswith(noise("img2", 64)):
            target = lba
    d.dead.update({target + 3, target + 4})
    d.expected = {"damaged_file": "/PHOTOS/IMG_0002.JPG"}
    return d


def audio_cd(tracks=3, seconds=8):
    starts, lba = [], 0
    for _ in range(tracks):
        starts.append(lba)
        lba += seconds * 75
    d = FakeDisc(0x08, lba, [(i + 1, s, True) for i, s in enumerate(starts)], label="")
    for i in range(lba):
        d.content[i] = ("cdda", noise(f"pcm{i}", 2352))
    mid = starts[1] + 200
    d.dead.update(range(mid, mid + 3))
    for x in range(mid + 3, mid + 8):
        d.flaky[x] = set(range(10, 60))
    d.gone[mid + 8] = {5, 6, 7}
    return d


def data_dvd():
    files = {"VIDEO_TS": {"VIDEO_TS.IFO": noise("ifo", 12288), "VTS_01_1.VOB": noise("vob", 400000)},
             "AUDIO_TS": {}}
    fs, nxt = build_iso(files, "MYDVD")
    total = nxt + 64
    d = FakeDisc(0x11, total, [(1, 0, False)], label="MYDVD")
    for lba in range(total):
        d.content[lba] = ("cooked", fs.get(lba, bytes(2048)))
    for lba, data in fs.items():
        if data.startswith(noise("vob", 64)):
            d.dead.update(range(lba + 32, lba + 48))       # one whole 16-sector ECC block
    return d


SAMPLES = {"vcd": video_cd, "data-cd": data_cd, "audio-cd": audio_cd, "dvd": data_dvd}
