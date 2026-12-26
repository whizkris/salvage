"""Turn a work folder into usable files. Never touches the drive.

  Video CD / SVCD  each video track -> .mpg (one 2324-byte MPEG pack per sector)
  data CD / DVD    every file from the filesystem, unreadable parts zero-filled;
                   the mountable disc.iso is the sector store in the work folder
                   itself (zeros where sectors were lost), never a second copy
                   in recovered/
  audio CD         each track -> .wav (16-bit 44.1 kHz stereo)
Each extractor returns plain dicts that report.py turns into words.

Sector verdicts:
  certain    read and confirmed (drive ECC for cooked sectors, flag-free C2 for raw)
  stable     raw, confirmed only by re-reading (drive had no C2)
  damaged    raw, some bytes could not be read (count known)
  unchecked  raw, read once but never checked
  missing    never read
"""
import os
import struct

from . import iso9660
from .drive import COOKED, RAW
from .workspace import GOOD, GOOD_RAW, UNREADABLE, UNSCANNED

PACK = b"\x00\x00\x01\xba"
SYNC = b"\x00" + b"\xff" * 10 + b"\x00"


def verdict(ws, lba):
    st = ws.map[lba]
    if st not in (GOOD, GOOD_RAW):
        return "missing"
    t = ws.info.track_of(lba)
    raw = st == GOOD_RAW or (t is not None and t.method != "cooked")
    if not raw:
        return "certain"
    r = ws.c2[lba]
    if r == 0:
        return "certain" if ws.meta.get("check_method") != "reread" else "stable"
    if r in (UNSCANNED, UNREADABLE):
        return "unchecked"
    return "damaged"


def clock(seconds):
    seconds = max(0.0, seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:04.1f}" if h else f"{int(m):02d}:{s:04.1f}"


def stretches(events, join=150):
    """[(lba, kind)] -> [[first, last, n_missing, n_damaged]] merging events < `join` sectors apart."""
    out = []
    for lba, kind in events:
        if out and lba - out[-1][1] <= join:
            out[-1][1] = lba
        else:
            out.append([lba, lba, 0, 0])
        out[-1][2 if kind == "missing" else 3] += 1
    return out


def _out(ws, *parts):
    path = os.path.join(ws.path, "recovered", *parts)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return path


def _safe(name):
    bad = '<>:"\\|?*'
    return "".join("_" if c in bad or ord(c) < 32 else c for c in name).strip() or "_"


# -- filesystem -------------------------------------------------------------
def read_fs(ws):
    def read(lba):
        if 0 <= lba < ws.info.sectors:
            return ws.user_data(lba)
        return None
    vol = None
    for t in ws.info.tracks:
        if not t.audio:
            vol = iso9660.find_volume(read, 0) or vol
            break
    if vol is None:
        return None, [], []
    problems = []
    return vol, iso9660.walk(read, vol, problems=problems), problems


def extract_files(ws, skip_prefixes=()):
    vol, entries, problems = read_fs(ws)
    res = {"kind": "files", "volume": vol.label if vol else None, "files": [], "problems": problems}
    if vol is None:
        res["problems"].append("no ISO9660 filesystem could be read (UDF-only discs are not yet "
                               "supported); the sector image is still saved as disc.iso")
        return res
    for e in entries:
        if e.is_dir or any(e.path.upper().startswith(p) for p in skip_prefixes):
            continue
        rel = [_safe(p) for p in e.path.strip("/").split("/")]
        dest = _out(ws, "files", *rel)
        counts = {"certain": 0, "stable": 0, "damaged": 0, "unchecked": 0, "missing": 0}
        bad_ranges = []
        remaining = e.size
        with open(dest, "wb") as f:
            for i in range(e.sectors):
                lba = e.lba + i
                if lba >= ws.info.sectors:
                    v, data = "missing", b""
                else:
                    v = verdict(ws, lba)
                    if v == "missing":
                        data = b""
                    elif e.xa_form2 or ws.map[lba] == GOOD_RAW and ws.get_raw(lba)[18] & 0x20:
                        data = ws.xa_payload(lba)[0]
                    else:
                        data = ws.user_data(lba) or b""
                size = 2324 if e.xa_form2 else COOKED
                take = min(size, remaining)
                f.write(data[:take].ljust(take, b"\0"))
                remaining -= take
                counts[v] += 1
                if v in ("missing", "damaged"):
                    off = i * size
                    if bad_ranges and bad_ranges[-1][1] == off:
                        bad_ranges[-1][1] = off + take
                    else:
                        bad_ranges.append([off, off + take])
        res["files"].append({"path": e.path, "size": e.size, "sectors": e.sectors, "counts": counts,
                             "bad_bytes": bad_ranges, "saved_as": dest})
    return res


def export_iso(ws):
    """Finish the mountable image in place: disc.iso in the work folder is the
    sector store itself, so the disc is stored once, not copied into recovered/.
    Lost sectors are zeroed and the file is padded to the disc's full size."""
    if not ws.iso_name or ws.user_name != ws.iso_name:
        return None
    dest = ws.p(ws.iso_name)
    f = ws.user
    total = ws.info.sectors
    lba = 0
    while lba < total:                       # zero anything not read good
        n = min(512, total - lba)
        if any(ws.map[lba + i] != GOOD for i in range(n)):
            block = bytearray(ws.get_user(lba, n))
            for i in range(n):
                if ws.map[lba + i] != GOOD:
                    block[i * COOKED:(i + 1) * COOKED] = bytes(COOKED)
            f.seek(lba * COOKED)
            f.write(block)
        lba += n
    f.truncate(total * COOKED)               # full size; the tail reads as zeros
    f.flush()
    os.fsync(f.fileno())
    old_copy = os.path.join(ws.path, "recovered", "disc.iso")
    if os.path.exists(old_copy):             # duplicate left by an older version
        os.remove(old_copy)
    return dest


# -- Video CD ---------------------------------------------------------------
def _scr(ws, lba):
    p = ws.get_raw(lba)[24:33]
    if p[:4] != PACK:
        return None
    if p[4] & 0xC0 == 0x40:                         # MPEG-2 pack header (SVCD)
        scr = ((p[4] >> 3) & 7) << 30 | (p[4] & 3) << 28 | p[5] << 20 | (p[6] >> 3) << 15 \
            | (p[6] & 3) << 13 | p[7] << 5 | p[8] >> 3
    else:
        scr = ((p[4] >> 1) & 7) << 30 | p[5] << 22 | (p[6] >> 1) << 15 | p[7] << 7 | p[8] >> 1
    return scr / 90000


def extract_video_cd(ws, keep_damaged=True):
    vol, entries, _ = read_fs(ws)
    names = {}
    for e in entries:
        up = e.path.upper()
        if not e.is_dir and (up.startswith("/MPEGAV/") or up.startswith("/MPEG2/")):
            names[e.lba] = os.path.splitext(e.path.split("/")[-1])[0]
    res = {"kind": "video", "videos": []}
    for t in ws.info.tracks:
        if t.method != "xa":
            continue
        # the file extent may start a little after the track (pregap); name by the nearest extent
        name = next((names[l] for l in sorted(names) if t.start <= l < t.end), f"track{t.number:02d}")
        first = min((l for l in names if t.start <= l < t.end), default=t.start)
        dest = _out(ws, "video", f"{_safe(name)}.mpg")
        c = {"written": 0, "certain": 0, "stable": 0, "damaged": 0, "damaged_bytes": 0,
             "unchecked": 0, "missing": 0, "header_lost": 0, "padding": 0}
        events = []
        with open(dest, "wb") as f:
            for lba in range(first, t.end):
                v = verdict(ws, lba)
                if v == "missing":
                    c["missing"] += 1
                    events.append((lba, "missing"))
                    continue
                sec = ws.get_raw(lba)
                payload = sec[24:24 + 2324]
                if sec[:12] != SYNC or payload[:4] != PACK:
                    if v == "damaged" or sec[:12] != SYNC:
                        c["header_lost"] += 1
                        events.append((lba, "missing"))
                    else:
                        c["padding"] += 1
                    continue
                c[v] += 1
                if v == "damaged":
                    c["damaged_bytes"] += ws.c2[lba]
                    events.append((lba, "damaged"))
                    if not keep_damaged:
                        continue
                f.write(payload)
                c["written"] += 1

        def stamp(lba, step):
            while first <= lba < t.end:
                if verdict(ws, lba) in ("certain", "stable"):
                    s = _scr(ws, lba)
                    if s is not None:
                        return s
                lba += step
            return None
        t0 = stamp(first, 1) or 0.0
        t_end = stamp(t.end - 1, -1)
        ranges = []
        for a, b, nm, nd in stretches(events):
            ta, tb = stamp(a, -1), stamp(b, 1)
            ranges.append({"from": (ta - t0) if ta is not None else 0.0,
                           "to": (tb - t0) if tb is not None else ((t_end or 0) - t0),
                           "missing": nm, "damaged": nd, "lba": (a, b)})
        res["videos"].append({"name": name, "track": t.number, "saved_as": dest,
                              "duration": (t_end - t0) if t_end is not None else c["written"] / 75,
                              "counts": c, "stretches": ranges})
    return res


# -- audio CD ---------------------------------------------------------------
def _wav_header(nbytes):
    return (b"RIFF" + struct.pack("<I", 36 + nbytes) + b"WAVEfmt " +
            struct.pack("<IHHIIHH", 16, 1, 2, 44100, 44100 * 4, 4, 16) + b"data" + struct.pack("<I", nbytes))


def extract_audio(ws):
    res = {"kind": "audio", "tracks": []}
    for t in ws.info.tracks:
        if not t.audio:
            continue
        dest = _out(ws, "audio", f"track{t.number:02d}.wav")
        c = {"certain": 0, "stable": 0, "damaged": 0, "damaged_bytes": 0, "unchecked": 0, "missing": 0}
        events = []
        with open(dest, "wb") as f:
            f.write(_wav_header(t.length * RAW))
            for lba in range(t.start, t.end, 64):
                n = min(64, t.end - lba)
                block = bytearray(ws.get_raw(lba, n))
                for i in range(n):
                    v = verdict(ws, lba + i)
                    c[v] += 1
                    if v == "missing":
                        block[i * RAW:(i + 1) * RAW] = bytes(RAW)     # silence
                        events.append((lba + i, "missing"))
                    elif v == "damaged":
                        c["damaged_bytes"] += ws.c2[lba + i]
                        events.append((lba + i, "damaged"))
                f.write(block)
        ranges = [{"from": (a - t.start) / 75, "to": (b + 1 - t.start) / 75, "missing": nm, "damaged": nd,
                   "lba": (a, b)} for a, b, nm, nd in stretches(events, join=75)]
        res["tracks"].append({"track": t.number, "saved_as": dest, "duration": t.length / 75,
                              "counts": c, "stretches": ranges})
    return res


def extract_all(ws):
    if ws.disk:
        return []          # the image is the result; file extraction from disks comes next
    kind = ws.info.kind
    out = []
    if kind in ("video-cd", "super-video-cd"):
        out.append(extract_video_cd(ws))
        out.append(extract_files(ws, skip_prefixes=("/MPEGAV/", "/MPEG2/")))
    elif kind == "audio-cd":
        out.append(extract_audio(ws))
    elif kind in ("mixed-cd", "enhanced-cd"):
        out.append(extract_audio(ws))
        out.append(extract_files(ws))
    else:
        out.append(extract_files(ws))
        iso = export_iso(ws)
        if iso:
            out.append({"kind": "image", "saved_as": iso})
    return out
