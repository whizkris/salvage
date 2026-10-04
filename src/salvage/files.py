"""Get files out of a disk copy: live files, deleted files, then carving of the space left over.

  recovered/files/<partition>/...      files the filesystem still lists
  recovered/deleted/<partition>/...    deleted files whose directory entry or MFT record survived
  recovered/carved/<type>/...          files found by content in space no surviving entry covers
  recovered/files.csv                  every file: where it came from, size, bytes lost, notes

Nothing is ever written next to the source. A file whose bytes fall partly in unreadable
sectors is saved anyway, with zeros there, and listed with the number of bytes lost.
"""
import csv
import os
import re
import shutil

from . import blockdev, carve
from .fs import open_fs

CHUNK = 4 << 20
BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_part(name):
    name = BAD_CHARS.sub("_", name).rstrip(" .")
    if not name or name in (".", ".."):
        name = "_"
    if name.split(".")[0].upper() in RESERVED:
        name = "_" + name
    return name[:200]


def long_path(p):
    """Windows needs the \\\\?\\ prefix for paths over 260 characters (deep folders, long names)."""
    p = os.path.abspath(p)
    if os.name == "nt" and len(p) > 240 and not p.startswith("\\\\?\\"):
        return "\\\\?\\" + p
    return p


def unique(path, taken):
    base, ext = os.path.splitext(path)
    n, cand = 2, path
    while cand.lower() in taken or os.path.exists(long_path(cand)):
        cand = f"{base} ({n}){ext}"
        n += 1
    taken.add(cand.lower())
    return cand


def part_label(p):
    lab = f"-{safe_part(p.label)}" if p.label else ""
    return f"P{p.index}{lab}" if p.scheme != "none" else (safe_part(p.label) or (p.fs or "volume"))


def mark_renames(entries):
    """A rename or move leaves the old entry 'deleted' with its clusters 'in use': by the same file under its
    new name. That is not overwritten data, so say what it really is (found on a real exFAT stick)."""
    live = {}
    for e in entries:
        if not e.deleted and not e.is_dir and e.extents:
            live.setdefault((e.size, tuple(e.extents)), e.path)
    for e in entries:
        if e.deleted and e.overwritten and e.extents:
            same = live.get((e.size, tuple(e.extents)))
            if same:
                e.overwritten = False
                e.notes = [n for n in e.notes if not n.startswith("deleted:")]
                e.notes.append(f"renamed or moved: the same data is still there as {same}")


class Recovery:
    def __init__(self, img, info, out, log=print):
        self.img, self.info, self.out, self.log = img, info, out, log
        self.rows = []
        self.taken = set()
        self.partitions = []          # summary per partition
        self.carved = []
        self.readers = {}             # partition index -> filesystem reader, for carving notes

    # -- writing one file ---------------------------------------------------------------------
    def _write(self, dest, entry=None, extents=None, size=None):
        dest = long_path(dest)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        lost = 0
        with open(dest, "wb") as f:
            if entry is not None and entry.resident is not None:
                f.write(entry.resident[:entry.size])
            elif entry is not None and entry.decode is not None:
                for chunk in entry.decode(self.img):
                    f.write(chunk)
                lost = sum(self.img.lost(o, l) for o, l in extents if o is not None)
            else:
                left = size
                for off, ln in extents:
                    ln = min(ln, left)
                    if off is None:
                        f.write(bytes(ln))
                    else:
                        lost += self.img.lost(off, ln)
                        for k in range(0, ln, CHUNK):
                            f.write(self.img.read(off + k, min(CHUNK, ln - k)))
                    left -= ln
                    if left <= 0:
                        break
                if left > 0:
                    f.write(bytes(left))
                    lost += left
        if entry is not None and entry.mtime:
            try:
                os.utime(dest, (entry.mtime, entry.mtime))
            except OSError:
                pass
        return lost

    # -- filesystem files -----------------------------------------------------------------------
    def from_filesystems(self, live=True, deleted=True, only=None, list_only=False):
        for p in self.info.partitions:
            if only and p.index not in only:
                continue
            summary = {"partition": p.index, "name": part_label(p), "fs": p.fs, "label": p.label,
                       "live": 0, "deleted": 0, "damaged": 0, "overwritten": 0, "unreadable": 0,
                       "notes": [], "status": "read"}
            self.partitions.append(summary)
            try:
                fs = open_fs(self.img, p)
                self.readers[p.index] = fs
            except ValueError as e:
                summary["status"] = f"could not read the {p.fs} filesystem: {e}"
                continue
            if fs is None:
                summary["status"] = (f"{p.fs} is encrypted; files cannot be read without its key"
                                     if p.fs in ("BitLocker", "LUKS") else
                                     f"salvage cannot read {p.fs or 'this filesystem'} yet; carving covers it")
                continue
            summary["notes"] = list(fs.notes)
            self.log(f"partition {p.index} ({p.fs}): reading the file list")
            entries = fs.entries()
            summary["notes"] = list(fs.notes)
            if not p.label and getattr(fs, "label", ""):          # some volumes name themselves only in their catalog
                p.label = fs.label
                summary["name"], summary["label"] = part_label(p), p.label
            mark_renames(entries)
            for e in entries:
                if e.is_dir or (e.deleted and not deleted) or (not e.deleted and not live):
                    continue
                kind = "deleted" if e.deleted else "live"
                rel = "/".join(safe_part(x) for x in e.path.strip("/").split("/"))
                top = "deleted" if e.deleted else "files"
                dest = unique(os.path.join(self.out, top, summary["name"], *rel.split("/")), self.taken)
                row = {"source": kind, "partition": p.index, "path": e.path, "size": e.size, "lost_bytes": 0,
                       "overwritten": "yes" if e.overwritten else "", "notes": "; ".join(e.notes),
                       "saved_as": "", "_extents": e.extents}
                summary[kind] += 1
                if e.overwritten:
                    summary["overwritten"] += 1
                if not e.readable:
                    summary["unreadable"] += 1
                elif not list_only:
                    row["lost_bytes"] = self._write(dest, e, e.extents, e.size)
                    row["saved_as"] = os.path.relpath(dest, self.out)
                elif e.resident is None:
                    row["lost_bytes"] = sum(self.img.lost(o, l) for o, l in e.extents if o is not None)
                if row["lost_bytes"]:
                    summary["damaged"] += 1
                self.rows.append(row)
            self.log(f"partition {p.index}: {summary['live']:,} files, {summary['deleted']:,} deleted files")

    # -- carving --------------------------------------------------------------------------------
    def carve(self, list_only=False):
        skip = []
        for row in self.rows:
            if row["source"] == "deleted" and row["overwritten"]:
                continue                       # its old space may hold something else worth carving
            skip += [(o, o + l) for o, l in row["_extents"] if o is not None]
        self.log("carving: looking for photos, videos and documents in the space left over")
        found = carve.Carver(self.img, skip, align=512, log=self.log, cluster_of=self._cluster_of).carve()
        for off, ln, ext, extents, note in found:
            dest = os.path.join(self.out, "carved", carve.carved_name(off, ext))
            row = {"source": "carved", "partition": "", "path": "", "size": ln, "lost_bytes": 0,
                   "overwritten": "", "notes": f"found by content at byte {off:,}" + (f"; {note}" if note else ""),
                   "saved_as": "", "_extents": extents}
            p = self.info.partition_at(off) if hasattr(self.info, "partition_at") else None
            row["partition"] = p.index if p else ""
            fs = self.readers.get(p.index) if p else None
            if fs is not None and getattr(fs, "kind", "") == "ext2/3" and ln > 12 * fs.bs:
                # ext2/3 puts a block-map block after a file's first 12 blocks, inside the carved bytes
                row["notes"] += ("; on ext2/3 a file this long usually has a block-map block inside it, "
                                 "so this copy is probably damaged")
            if not list_only:
                row["lost_bytes"] = self._write(dest, None, extents, ln)
                row["saved_as"] = os.path.relpath(dest, self.out)
            else:
                row["lost_bytes"] = sum(self.img.lost(o, n) for o, n in extents)
            self.rows.append(row)
            status = "rebuilt" if len(extents) > 1 else "broken" if note.startswith("stored in pieces") else ""
            self.carved.append((ext, ln, row["lost_bytes"], status))
        self.log(f"carving: {len(found):,} files found")

    def _cluster_of(self, off):
        """The cluster size of the filesystem holding a byte offset (pieces start on cluster boundaries)."""
        p = self.info.partition_at(off) if hasattr(self.info, "partition_at") else None
        fs = self.readers.get(p.index) if p else None
        size = getattr(fs, "cs", None) or getattr(fs, "bs", None)
        return size if size and size >= 512 else 4096

    # -- results --------------------------------------------------------------------------------
    def write_csv(self):
        path = os.path.join(self.out, "files.csv")
        os.makedirs(self.out, exist_ok=True)
        cols = ["source", "partition", "path", "size", "lost_bytes", "overwritten", "notes", "saved_as"]
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(self.rows)
        return path

    def summary(self):
        by_type = {}
        for ext, ln, lost, status in self.carved:
            t = by_type.setdefault(ext, [0, 0, 0, 0, 0])
            t[0] += 1
            t[1] += ln
            t[2] += 1 if lost else 0
            t[3] += status == "rebuilt"
            t[4] += status == "broken"
        damaged = [{"path": r["path"], "partition": r["partition"], "size": r["size"], "lost": r["lost_bytes"],
                    "source": r["source"]}
                   for r in self.rows if r["lost_bytes"] and r["source"] != "carved"]
        return {"partitions": self.partitions, "carved": by_type, "damaged": damaged[:200],
                "damaged_total": len(damaged), "out": self.out,
                "bytes": sum(r["size"] for r in self.rows)}


def needed_space(rec):
    return sum(r["size"] for r in rec.rows)


def run(img, info, out, live=True, deleted=True, do_carve=True, only=None, list_only=False,
        ignore_space=False, log=print):
    # list first (cheap, quiet), check space, then write
    rec = Recovery(img, info, out, log=log if list_only else (lambda *a: None))
    rec.from_filesystems(live, deleted, only, list_only=True)
    need = needed_space(rec)
    if not list_only:
        os.makedirs(out, exist_ok=True)
        free = shutil.disk_usage(out).free
        if need > free and not ignore_space:
            raise SystemExit(f"the files need {blockdev.human_size(need)} but {out} has "
                             f"{blockdev.human_size(free)} free; free some space, choose another place "
                             f"with --out, or limit it (--partition, --deleted-only)")
        rec = Recovery(img, info, out, log=log)
        rec.from_filesystems(live, deleted, only, list_only=False)
    if do_carve:
        rec.carve(list_only=list_only)
    rec.write_csv()
    return rec
