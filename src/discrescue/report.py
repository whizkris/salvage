"""Plain-language REPORT.txt: what came back, what is damaged, what is gone, in play time."""
import os
import time

from .disc import KIND_TEXT
from .extract import clock
from .workspace import BAD, CHUNKFAIL, GOOD, GOOD_RAW, SKIP, UNTRIED


def _pct(a, b):
    return f"{100 * a / b:.2f}%" if b else "-"


def build(ws, results):
    info = ws.info
    m = ws.map
    total = len(m) - m.count(SKIP)
    got = m.count(GOOD) + m.count(GOOD_RAW)
    lines = ["DISC RECOVERY REPORT", "=" * 20, "",
             f"Made:      {time.strftime('%Y-%m-%d %H:%M')} by discrescue",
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
            lines.append(f"  {os.path.basename(r['saved_as'])}: a mountable copy of the whole disc "
                         f"(double-click in Windows to open it like a drive).")
            lines.append("")
    lines.append("WHAT NEXT")
    if lost and (m.count(UNTRIED) or m.count(CHUNKFAIL)):
        lines.append("  Run the rescue again to continue where it stopped.")
    elif lost:
        lines.append("  The remaining sectors failed every read on this drive. A different drive model "
                     "sometimes reads a few more, so that is the only further step worth trying. "
                     "Do not wash or polish the disc unless you know the damage is on the surface.")
    else:
        lines.append("  Nothing left to recover. Copy the recovered folder somewhere safe.")
    return "\n".join(lines) + "\n"


def write(ws, results):
    text = build(ws, results)
    path = os.path.join(ws.path, "recovered", "REPORT.txt")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path, text
