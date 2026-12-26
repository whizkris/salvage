"""Plain-language REPORT.txt: what came back, what is damaged, what is gone, in play time."""
import os
import time

from .disc import KIND_TEXT
from .extract import clock
from .workspace import BAD, CHUNKFAIL, GOOD, GOOD_RAW, SKIP, UNTRIED


def _pct(a, b):
    return f"{100 * a / b:.2f}%" if b else "-"


def build(ws, results):
    if ws.disk:
        return build_disk(ws)
    info = ws.info
    m = ws.map
    total = len(m) - m.count(SKIP)
    got = m.count(GOOD) + m.count(GOOD_RAW)
    lines = ["DISC RECOVERY REPORT", "=" * 20, "",
             f"Made:      {time.strftime('%Y-%m-%d %H:%M')} by salvage",
             f"Disc:      {info.media_name}, {KIND_TEXT.get(info.kind, info.kind)}",
             f"Label:     {info.label or '(none)'}",
             f"Drive:     {info.drive_model or 'unknown'}",
             "",
             "READING THE DISC",
             f"  {got:,} of {total:,} sectors read ({_pct(got, total)}).",
             ]
    lost = m.count(BAD) + m.count(UNTRIED) + m.count(CHUNKFAIL)
    if lost:
        lines.append(f"  {lost:,} sectors could not be read at all"
                     + (f" ({m.count(UNTRIED) + m.count(CHUNKFAIL):,} of them not tried yet: run again "
                        f"to continue)" if m.count(UNTRIED) + m.count(CHUNKFAIL) else "") + ".")
    skipped = ws.meta.get("skipped_sectors", 0)
    if skipped:
        lines.append(f"  {skipped:,} of those were skipped without being tried one by one, because "
                     f"one unreadable sector was taking too long to fail. They are zeros in the copy. "
                     f"Run again with --retry-bad to try every one of them.")
    method = ws.meta.get("check_method")
    if info.raw_tracks():
        if method == "c2":
            lines.append("  Raw sectors were checked with the drive's per-byte C2 error flags, so "
                         "'certainly correct' below is a guarantee, not a guess.")
        elif method == "reread":
            lines.append("  This drive gives no C2 error flags; raw sectors were re-read and compared "
                         "instead. 'Read the same every time' is strong evidence, not proof.")
        else:
            lines.append("  Raw sectors have not been checked yet (run the check pass).")
    else:
        lines.append("  Every sector on this disc carries error correction that the drive checks "
                     "itself: a sector that was read is correct.")
    lines.append("")

    for r in results:
        if r["kind"] == "video":
            lines.append("VIDEOS")
            for v in r["videos"]:
                c = v["counts"]
                sure = c["certain"] + c["stable"]
                lines.append(f"  {os.path.basename(v['saved_as'])}  ({clock(v['duration'])} long)")
                lines.append(f"    certainly correct: {sure:,} sectors; kept with unreadable bytes: "
                             f"{c['damaged']:,} ({c['damaged_bytes']:,} bytes); gone: "
                             f"{c['missing'] + c['header_lost']:,} sectors (~{(c['missing'] + c['header_lost']) / 75:.1f} s)")
                if c["unchecked"]:
                    lines.append(f"    not checked: {c['unchecked']:,} sectors")
                if v["stretches"]:
                    lines.append("    where it will glitch or skip (player time):")
                    for s in v["stretches"]:
                        lines.append(f"      {clock(s['from'])} - {clock(s['to'])}   "
                                     f"{s['damaged']} damaged, {s['missing']} gone")
                else:
                    lines.append("    plays cleanly from start to end.")
            lines.append("")
        elif r["kind"] == "audio":
            lines.append("AUDIO TRACKS")
            for t in r["tracks"]:
                c = t["counts"]
                state = ("perfect" if not t["stretches"] else
                         f"{len(t['stretches'])} damaged spot(s)")
                lines.append(f"  {os.path.basename(t['saved_as'])}  {clock(t['duration'])}  {state}")
                for s in t["stretches"]:
                    lines.append(f"      {clock(s['from'])} - {clock(s['to'])}   "
                                 f"{s['damaged']} damaged, {s['missing']} silent (unreadable)")
            lines.append("")
        elif r["kind"] == "files":
            files = r["files"]
            bad = [f for f in files if f["counts"]["missing"] or f["counts"]["damaged"]]
            lines.append("FILES")
            lines.append(f"  {len(files) - len(bad):,} of {len(files):,} files recovered complete and correct.")
            if bad:
                lines.append("  Damaged files (saved anyway; unreadable parts are filled with zeros):")
                for f in bad:
                    nbytes = sum(b - a for a, b in f["bad_bytes"])
                    lines.append(f"    {f['path']}  ({f['size']:,} bytes, {nbytes:,} bytes lost "
                                 f"in {len(f['bad_bytes'])} place(s))")
            for p in r["problems"]:
                lines.append(f"  Note: {p}")
            lines.append("")
        elif r["kind"] == "image":
            lines.append("DISC IMAGE")
            lines.append(f"  {os.path.basename(r['saved_as'])} (in the work folder, stored only "
                         f"once): a mountable copy of the whole disc. "
                         f"Double-click it in Windows (or right-click, Mount) and it opens like a "
                         f"drive in This PC; right-click that drive and choose Eject when done. "
                         f"If Windows will not mount it, open it with 7-Zip instead "
                         f"(right-click, 7-Zip, Open archive). The files are also in the "
                         f"recovered\\files folder, so the .iso is not the only way in.")
            lines.append("")
    lines.append("WHAT NEXT")
    if lost and (m.count(UNTRIED) or m.count(CHUNKFAIL)):
        lines.append("  Run the rescue again to continue where it stopped.")
    elif lost and skipped:
        lines.append("  Run again with --retry-bad if you want every skipped sector tried one by one, "
                     "however long each takes. Otherwise, a different drive model "
                     "sometimes reads a few more, so that is the only further step worth trying. "
                     "Do not wash or polish the disc unless you know the damage is on the surface.")
    elif lost:
        lines.append("  The remaining sectors failed every read on this drive. A different drive model "
                     "sometimes reads a few more, so that is the only further step worth trying. "
                     "Do not wash or polish the disc unless you know the damage is on the surface.")
    else:
        lines.append("  Nothing left to recover. Copy disc.iso and the recovered folder "
                     "somewhere safe.")
    return "\n".join(lines) + "\n"


def write(ws, results):
    text = build(ws, results)
    path = os.path.join(ws.path, "recovered", "REPORT.txt")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path, text


def _where(info, lo_byte):
    p = info.partition_at(lo_byte)
    if not p:
        return "outside any partition"
    lab = f" '{p.label}'" if p.label else ""
    return f"partition {p.index} ({p.fs or p.type_name}{lab})"


def build_disk(ws):
    from .blockdev import human_size as hs
    info, m, bs = ws.info, ws.map, ws.bs
    c = m.counts()
    got, bad = c.get(GOOD, 0), c.get(BAD, 0)
    pending = c.get(UNTRIED, 0) + c.get(CHUNKFAIL, 0)
    total = len(m)
    lines = ["DISK RECOVERY REPORT", "=" * 20, "",
             f"Made:      {time.strftime('%Y-%m-%d %H:%M')} by salvage",
             f"Device:    {info.drive_model or 'unknown'}"
             + (f" (disk {info.disk_number})" if info.disk_number is not None else ""),
             f"Kind:      {info.media_name}"]
    if info.serial:
        lines.append(f"Serial:    {info.serial}")
    lines += ["", "COPYING THE DISK",
              f"  {hs(got * bs)} of {hs(info.size)} copied ({_pct(got, total)}; {got:,} of {total:,} sectors)."]
    if bad:
        lines.append(f"  {hs(bad * bs)} ({bad:,} sectors) could not be read and are zeros in the copy.")
    skipped = ws.meta.get("skipped_sectors", 0)
    if skipped:
        lines.append(f"  {skipped:,} of those were skipped without being tried one by one, because "
                     f"one unreadable sector was taking too long to fail. "
                     f"Run again with --retry-bad to try every one of them.")
    if pending:
        lines.append(f"  {hs(pending * bs)} not tried yet: run the same command again to continue.")
    if not bad and not pending:
        lines.append("  Every sector was read. The copy is complete and exact.")
    lines += ["  The copy is disk.img in the work folder, sector for sector. disk.map lists every",
              "  unreadable range in GNU ddrescue format (ddrescueview can draw it).", ""]

    if bad or pending:
        lines.append("WHERE THE DAMAGE IS")
        for p in info.partitions:
            lo, hi = p.start // bs, min(-(-p.end // bs), total)
            pb = m.count(BAD, lo, hi)
            pp = m.count(UNTRIED, lo, hi) + m.count(CHUNKFAIL, lo, hi)
            if pb or pp:
                lines.append(f"  {_where(info, p.start)}: {hs(pb * bs)} unreadable"
                             + (f", {hs(pp * bs)} not tried yet" if pp else ""))
            else:
                lines.append(f"  {_where(info, p.start)}: no damage")
        runs = ws.runs(BAD)
        if runs:
            lines.append(f"  Unreadable areas ({len(runs):,}):")
            for a, b in runs[:25]:
                n = b - a + 1
                lines.append(f"    at {a * bs / 1e6:>12,.3f} MB  {n:>9,} sector{'s' if n > 1 else ' '}  "
                             f"({hs(n * bs)}) in {_where(info, a * bs)}")
            if len(runs) > 25:
                lines.append(f"    ... and {len(runs) - 25:,} more (all of them are in disk.map)")
        lines.append("")
    if info.notes:
        lines.append("NOTES")
        lines += [f"  {n}." for n in info.notes]
        lines.append("")

    files = ws.meta.get("files")
    if files:
        lines.append(build_files(files))
    lines.append("WHAT NEXT")
    if pending:
        lines.append("  Run the rescue again to continue where it stopped.")
    elif bad:
        lines.append("  The unreadable sectors failed every try. 'salvage rescue ... --retry-bad' tries them once "
                     "more; stop if the disk clicks, gets hot or slows down, since each pass wears it further.")
    lines.append("  From now on work only from disk.img; leave the original device alone.")
    if not files:
        lines.append(f"  Get the files out: salvage files \"{ws.path}\"  (live and deleted files, then carving).")
    return "\n".join(lines) + "\n"


def build_files(s):
    """The FILES section, from files.Recovery.summary()."""
    from .blockdev import human_size as hs
    lines = ["FILES"]
    for p in s["partitions"]:
        head = f"  {p['name']} ({p['fs'] or 'unknown'})"
        if p["status"] != "read":
            lines.append(f"{head}: {p['status']}.")
            continue
        lines.append(f"{head}: {p['live']:,} files, {p['deleted']:,} deleted files found")
        if p["deleted"]:
            ok = p["deleted"] - p["overwritten"]
            lines.append(f"    deleted files: {ok:,} look intact"
                         + (f", {p['overwritten']:,} partly or wholly overwritten since (saved anyway, may be "
                            f"garbage)" if p["overwritten"] else ""))
        if p["damaged"]:
            lines.append(f"    {p['damaged']:,} file(s) have bytes in unreadable sectors (zeros there)")
        if p["unreadable"]:
            lines.append(f"    {p['unreadable']:,} compressed or encrypted file(s) listed but not saved")
        for n in p["notes"]:
            lines.append(f"    note: {n}")
    if s["carved"]:
        total = sum(v[0] for v in s["carved"].values())
        lines.append(f"  Found by content (carved): {total:,} files")
        for ext, counts in sorted(s["carved"].items()):
            n, size, damaged = counts[:3]
            rebuilt, broken = (counts[3], counts[4]) if len(counts) >= 5 else (0, 0)
            extra = [f"{damaged:,} with unreadable parts"] if damaged else []
            if rebuilt:
                extra.append(f"{rebuilt:,} rebuilt from pieces")
            if broken:
                extra.append(f"{broken:,} in pieces that could not all be found (first part saved)")
            lines.append(f"    {ext:<5} {n:>6,}  {hs(size):>9}" + (f"   {'; '.join(extra)}" if extra else ""))
        lines.append("    Carved files have no names or folders. Photos (JPEG) and PNG images are checked and rebuilt when they "
                     "were stored in pieces; other carved files stored in pieces come out cut short or mixed "
                     "with other data, so open them to check.")
    if s["damaged"]:
        lines.append(f"  Files with unreadable parts ({s['damaged_total']:,}):")
        for d in s["damaged"][:25]:
            lines.append(f"    {d['path']}  ({d['lost']:,} of {d['size']:,} bytes lost)")
        if s["damaged_total"] > 25:
            lines.append("    ... the rest are in files.csv")
    lines.append(f"  Everything is in {s['out']}, listed in files.csv.")
    return "\n".join(lines) + "\n"
