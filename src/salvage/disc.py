"""Work out what is in the drive without mounting it, and how each track must be read.

Read methods:
  cooked  ReadFile, 2048 user bytes, drive-corrected (data CD tracks, all DVD / BD)
  xa      raw mode 2 form 2, 2352 bytes, no ECC (Video CD / Super Video CD video tracks)
  cdda    raw audio, 2352 bytes
Raw methods have no error correction the host can see, so they get the C2 pass.
"""
import hashlib
import json

from . import drive as dv
from . import iso9660
from . import winapi as w

RAW_METHODS = ("xa", "cdda")
MODE_FOR = {"xa": dv.XA, "cdda": dv.CDDA}


class Track:
    def __init__(self, number, start, end, audio, method=None, session=1):
        self.number, self.start, self.end = number, start, end      # end is exclusive
        self.audio, self.method, self.session = audio, method, session

    @property
    def length(self):
        return self.end - self.start

    def to_json(self):
        return {"number": self.number, "start": self.start, "end": self.end,
                "audio": self.audio, "method": self.method, "session": self.session}

    @classmethod
    def from_json(cls, d):
        return cls(d["number"], d["start"], d["end"], d["audio"], d["method"], d.get("session", 1))

    def __repr__(self):
        return f"Track({self.number}, {self.start}-{self.end}, {self.method})"


class DiscInfo:
    source = "disc"
    block_size = 2048

    def __init__(self):
        self.drive_model = ""
        self.profile = None
        self.media = "CD"            # CD / DVD / BD / unknown
        self.media_name = "unknown"
        self.sectors = 0
        self.tracks = []
        self.kind = "unknown"        # video-cd, super-video-cd, audio-cd, data-cd, mixed-cd,
        #                              enhanced-cd, data-dvd, video-dvd, data-bd
        self.label = ""
        self.filesystem = None       # "iso9660", "iso9660+joliet", "udf", "udf+iso9660", None
        self.notes = []

    def fingerprint(self):
        """Identifies this disc so a work folder is never mixed with another disc's reads."""
        key = json.dumps([self.profile, self.sectors, [(t.number, t.start, t.audio) for t in self.tracks]])
        return hashlib.sha256(key.encode()).hexdigest()[:16]

    def raw_tracks(self):
        return [t for t in self.tracks if t.method in RAW_METHODS]

    def track_of(self, lba):
        for t in self.tracks:
            if t.start <= lba < t.end:
                return t
        return None

    def to_json(self):
        return {"drive_model": self.drive_model, "profile": self.profile, "media": self.media,
                "media_name": self.media_name, "sectors": self.sectors, "kind": self.kind,
                "label": self.label, "filesystem": self.filesystem, "notes": self.notes,
                "tracks": [t.to_json() for t in self.tracks], "fingerprint": self.fingerprint()}

    @classmethod
    def from_json(cls, d):
        i = cls()
        for k in ("drive_model", "profile", "media", "media_name", "sectors", "kind", "label",
                  "filesystem", "notes"):
            setattr(i, k, d.get(k, getattr(i, k)))
        i.tracks = [Track.from_json(t) for t in d["tracks"]]
        return i


KIND_TEXT = {
    "video-cd": "Video CD (VCD): MPEG-1 video in mode 2 form 2 tracks",
    "super-video-cd": "Super Video CD (SVCD): MPEG-2 video in mode 2 form 2 tracks",
    "audio-cd": "Audio CD",
    "data-cd": "Data CD (files)",
    "mixed-cd": "Mixed-mode CD (a data track followed by audio tracks)",
    "enhanced-cd": "Enhanced CD (audio tracks plus a data session)",
    "data-dvd": "Data DVD (files)",
    "video-dvd": "DVD-Video (VIDEO_TS)",
    "data-bd": "Blu-ray data disc (files)",
    "unknown": "not recognised",
}


def _probe_points(t):
    """A few sectors inside a track to test the read method on (skip the 2 s pregap area)."""
    span = t.length
    pts = [t.start + min(16, span - 1), t.start + span // 3, t.start + 2 * span // 3, t.end - 1,
           t.start + min(160, span - 1)]
    return sorted({p for p in pts if t.start <= p < t.end})


def choose_method(drv, t):
    """Try cooked first, then raw XA; damage (anything but 'wrong mode') is skipped over."""
    if t.audio:
        return "cdda"
    for lba in _probe_points(t):
        data, err = drv.read_cooked(lba, 1)
        if data is not None:
            return "cooked"
        if err == w.ERROR_INVALID_FUNCTION:
            data, err2 = drv.read_raw(lba, 1, dv.XA)
            if data is not None:
                return "xa"
    return "cooked"      # nothing answered: imaging will find out sector by sector


def identify(drv, log=print):
    info = DiscInfo()
    info.drive_model = drv.model
    info.profile = drv.profile()
    info.media, info.media_name = dv.PROFILES.get(info.profile, ("unknown", "unknown"))
    if info.profile == 0:
        raise SystemExit("the drive reports no disc (or a blank one)")
    info.sectors = drv.sectors()
    toc = drv.toc()
    if info.media in ("DVD", "BD") or not toc:
        if not toc and info.media == "CD":
            info.notes.append("no table of contents returned; treating the whole disc as one data track")
        info.tracks = [Track(1, 0, info.sectors, False, "cooked")]
    else:
        entries = sorted([e for e in toc if e.number != 0xAA], key=lambda e: e.start)
        ends = [e.start for e in entries[1:]] + [info.sectors]
        for e, end in zip(entries, ends):
            info.tracks.append(Track(e.number, e.start, end, not e.data))
        for t in info.tracks:
            t.method = choose_method(drv, t)

    def read_user(lba):
        if not 0 <= lba < info.sectors:
            return None
        d, err = drv.read_cooked(lba, 1)
        return d
    _classify(info, read_user, drv.last_session_start(), log)
    return info


def _classify(info, read_user, last_session, log):
    audio = [t for t in info.tracks if t.audio]
    data = [t for t in info.tracks if not t.audio]
    entries = []
    vol = None
    for base in sorted({0, last_session}) if data else ():
        vol = iso9660.find_volume(read_user, base) or vol
    if vol:
        info.label = vol.label
        info.filesystem = "iso9660+joliet" if vol.joliet else "iso9660"
        problems = []
        entries = iso9660.walk(read_user, vol, max_depth=2, problems=problems)
        info.notes.extend(problems[:5])
    udf = _has_udf(read_user) if data else False
    if udf:
        info.filesystem = "udf+" + info.filesystem if info.filesystem else "udf"

    if info.media == "DVD":
        info.kind = "video-dvd" if iso9660.has(entries, "/VIDEO_TS") or udf == "video" else "data-dvd"
    elif info.media == "BD":
        info.kind = "data-bd"
    elif data and not audio:
        if iso9660.has(entries, "/VCD") and any(t.method == "xa" for t in data):
            info.kind = "video-cd"
        elif iso9660.has(entries, "/SVCD") and any(t.method == "xa" for t in data):
            info.kind = "super-video-cd"
        else:
            info.kind = "data-cd"
    elif audio and not data:
        info.kind = "audio-cd"
    elif audio and data:
        info.kind = "mixed-cd" if not info.tracks[0].audio else "enhanced-cd"
    if info.kind == "data-cd" and any(t.method == "xa" for t in data):
        info.notes.append("some data tracks hold mode 2 form 2 sectors; they will be read raw")


def _has_udf(read_user):
    """'video' if UDF with a VIDEO_TS folder is likely, True for UDF, False otherwise."""
    for i in range(16, 32):
        d = read_user(i)
        if d is None:
            continue
        if d[1:6] in (b"NSR02", b"NSR03"):
            return True
        if d[1:6] not in (b"BEA01", b"CD001", b"CDW02", b"BOOT2", b"TEA01"):
            break
    return False


def describe(info):
    lines = [f"Drive:      {info.drive_model or 'unknown model'}",
             f"Disc:       {info.media_name} (profile 0x{info.profile or 0:02X})",
             f"Contents:   {KIND_TEXT.get(info.kind, info.kind)}",
             f"Size:       {info.sectors:,} sectors"]
    if info.label:
        lines.append(f"Label:      {info.label}")
    if info.filesystem:
        lines.append(f"Filesystem: {info.filesystem}")
    if len(info.tracks) > 1 or info.media == "CD":
        lines.append("Tracks:")
        for t in info.tracks:
            secs = t.length / 75
            lines.append(f"  {t.number:>2}  {'audio' if t.audio else 'data '}  LBA {t.start:>7}-{t.end - 1:<7}"
                         f"  {int(secs // 60):>3}:{secs % 60:04.1f}  read as {t.method}")
    for n in info.notes:
        lines.append(f"Note:       {n}")
    return "\n".join(lines)
