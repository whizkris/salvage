"""salvage: careful, resumable data recovery on Windows, from discs, disks, sticks and cards.

  salvage devices                                   what can be rescued on this machine
  salvage identify E:                               what is on it (reads, never writes)
  salvage rescue E: D:\\rescue\\holiday-2002          copy it off (run again any time to continue)
  salvage extract D:\\rescue\\holiday-2002            rebuild files + report, no device needed
  salvage status D:\\rescue\\holiday-2002
A source is a CD/DVD drive letter, any other drive letter (the whole disk it lives on is
copied), disk2, \\\\.\\PhysicalDrive2, or an image file. Try it with no hardware at all:
sim:vcd, sim:data-cd, sim:audio-cd, sim:dvd, sim:usb-stick, sim:ssd, sim:sd-card.
"""
import argparse
import os
import re
import shutil
import signal
import subprocess
import sys

from . import __version__
from . import blockdev
from . import disc as dsc
from . import diskinfo
from . import drive as dv
from . import extract, report
from . import winapi as w
from .c2 import Checker
from .imager import Imager, OutOfTime, Reader
from .workspace import BAD, CHUNKFAIL, GOOD, GOOD_RAW, UNTRIED, Workspace

EXIT_OK, EXIT_ERROR, EXIT_DRIVE_LOST, EXIT_OUT_OF_TIME, EXIT_STOPPED = 0, 1, 2, 3, 130
DISK_RE = re.compile(r"^(?:\\\\\.\\)?(?:disk|physicaldrive)(\d+)$", re.I)


def open_source(spec, lock=True, say=print):
    """('disc', Drive) for optical drives and sample discs, ('disk', device) for everything else."""
    low = spec.lower()
    if low.startswith("sim:"):
        from . import fake, fakedisk, samples
        name = low[4:]
        if name in samples.SAMPLES:
            return "disc", fake.FakeDrive(samples.SAMPLES[name]())
        if name in fakedisk.DISK_SAMPLES:
            return "disk", fakedisk.DISK_SAMPLES[name]()
        raise SystemExit(f"no sample called {name!r}; choose from "
                         f"{', '.join(list(samples.SAMPLES) + list(fakedisk.DISK_SAMPLES))}")
    m = DISK_RE.match(spec.strip())
    if m:
        return "disk", blockdev.WinDisk(int(m.group(1)))
    letter = spec.strip().rstrip(":\\/")
    if len(letter) == 1 and letter.isalpha():
        letter = letter.upper()
        if letter in w.optical_drives():
            return "disc", dv.WinDrive(letter, lock=lock)
        disks = blockdev.disks_of_letter(letter)
        if len(disks) == 1:
            say(f"{letter}: lives on disk {disks[0]}; salvage copies the whole disk, so other partitions, "
                f"deleted files and free space come along too.")
            return "disk", blockdev.WinDisk(disks[0])
        if len(disks) > 1:
            raise SystemExit(f"{letter}: spans disks {disks}; rescue each disk separately (disk{disks[0]}, ...)")
        raise SystemExit(f"cannot find drive {letter}: (is it plugged in?)")
    if os.path.isfile(spec):
        return "disk", blockdev.FileDevice(spec)
    raise SystemExit(f"do not know how to read {spec!r}: give a drive letter, diskN, or an image file")


def identify_source(kind, dev, log=print):
    return dsc.identify(dev, log=log) if kind == "disc" else diskinfo.identify(dev, log=log)


def describe(info):
    return diskinfo.describe(info) if info.source == "disk" else dsc.describe(info)


def cmd_devices(a):
    found = False
    for letter in w.optical_drives():
        found = True
        try:
            d = dv.WinDrive(letter, lock=False)
            prof = d.profile()
            media = dv.PROFILES.get(prof, (None, "no disc" if prof in (0, None) else f"profile 0x{prof:02X}"))[1]
            print(f"{letter}:      CD/DVD drive  {d.model or 'unknown model'}  -  {media}")
            d.close()
        except dv.DriveLost as e:
            print(f"{letter}:      CD/DVD drive  {e}")
    for d in blockdev.list_disks():
        found = True
        letters = " ".join(f"{x}:" for x in d["letters"]) or "no drive letter"
        size = "no media" if d["no_media"] else blockdev.human_size(d["size"])
        extra = "  (Windows runs from this disk)" if d["system"] else ""
        print(f"disk{d['number']:<3} {blockdev.kind_of(d):<24} {size:>9}  {d['model'] or 'unknown model'}"
              f"  [{letters}]{extra}")
    from . import phone
    exe = phone.find_adb()
    if exe:
        try:
            for s, state, props in phone.Adb(exe).devices():
                found = True
                what = {"device": "ready", "unauthorized": "unlock it and tap Allow on the USB debugging prompt",
                        "offline": "offline: re-plug and unlock"}.get(state, state)
                name = props.get("model", "Android phone").replace("_", " ")
                if state == "device":
                    name = phone.phone_name(phone.Adb(exe, s)) or name     # custom ROMs: the vendor's name
                print(f"phone   {name:<24} {s}  -  {what}")
        except (OSError, subprocess.SubprocessError):
            pass
    if not found:
        print("Nothing found. Plug the device in and try again.")
        return EXIT_ERROR
    print("\nReading a whole disk needs Terminal opened as administrator; CD/DVD drives do not.")
    print("Phones need USB debugging on" + ("" if exe else ", and Google's adb (SDK Platform-Tools)") + ".")
    return EXIT_OK


def cmd_identify(a):
    kind, dev = open_source(a.source, lock=False)
    try:
        print(describe(identify_source(kind, dev)))
    finally:
        dev.close()
    return EXIT_OK


def _summary(ws):
    m = ws.map
    good = m.count(GOOD) + m.count(GOOD_RAW)
    return (f"read {good:,} of {len(m):,} sectors ({100 * good / max(len(m), 1):.2f}%); "
            f"bad {m.count(BAD):,}, not tried yet {m.count(UNTRIED) + m.count(CHUNKFAIL):,}")


def check_destination(info, folder, ignore_space=False):
    """Refuse to write the copy onto the device being rescued, or onto a disk too small for it."""
    if info.source != "disk":
        return
    letter = w.volume_of(os.path.abspath(folder))
    if info.size >= 1 << 32 and w.fs_name(letter).upper().startswith("FAT"):
        raise SystemExit(f"{letter}: is formatted {w.fs_name(letter)}, which cannot hold a file over 4 GB; "
                         f"the copy will be {blockdev.human_size(info.size)}. Use an NTFS or exFAT disk.")
    if info.disk_number is not None:
        if letter and info.disk_number in blockdev.disks_of_letter(letter):
            raise SystemExit(f"{folder} is on the disk being rescued. Writing there could overwrite the very "
                             f"data you are trying to save: choose a folder on another disk.")
    os.makedirs(folder, exist_ok=True)
    ws_map = os.path.join(folder, "disk.map")
    need = info.size
    if os.path.exists(ws_map):
        return               # resuming: the image already holds what was read; the check ran on the first run
    free = shutil.disk_usage(folder).free
    if free < need and not ignore_space:
        raise SystemExit(f"the copy needs up to {blockdev.human_size(need)} but {folder} has only "
                         f"{blockdev.human_size(free)} free. Choose a bigger disk (or --ignore-space "
                         f"if you know most of the source is empty and will stay sparse).")


def cmd_rescue(a):
    kind, dev = open_source(a.source)
    w.keep_awake(True)
    code = EXIT_OK
    ws = None
    try:
        info = identify_source(kind, dev, log=lambda *x: None)
        check_destination(info, a.folder, a.ignore_space)
        ws = Workspace(a.folder, info)
        ws.log(f"salvage {__version__}: {info.media_name}, "
               f"{dsc.KIND_TEXT.get(info.kind, info.drive_model)}, {info.sectors:,} sectors, work folder {ws.path}")
        reader = Reader(dev, ws, bad_sector_seconds=a.bad_sector_seconds, max_minutes=a.max_minutes)
        if a.simulate_fast or a.source.lower().startswith("sim:"):
            reader.retry_wait = 0
        if a.simulate_fast:
            reader.report_every = 0
        im = Imager(reader)
        im.retry_skipped = a.retry_bad
        if ws.disk:
            phases = ["1", "2", "trim", "3", "retry"]      # one retry is cheap and saves weak sectors
            if a.retry_bad:
                phases.append("retry")
        else:
            phases = ["1", "2", "3"] + (["retry"] if a.retry_bad else [])
        im.run(phases)
        ws.record_pass("image", _summary(ws))
        if not a.no_check and not ws.disk:
            Checker(reader).run()
            ws.record_pass("check", ws.meta.get("check_method"))
    except OutOfTime:
        code = EXIT_OUT_OF_TIME
        if ws:
            ws.log("overall time limit reached; everything is saved, run the same command again to continue")
    except dv.DriveLost as e:
        code = EXIT_DRIVE_LOST
        if ws:
            ws.log(f"STOPPED: {e}. Everything read so far is saved; reconnect and run again.")
        else:
            print(f"STOPPED: {e}")
    finally:
        w.keep_awake(False)
        dev.close()
        if ws:
            ws.save()
    if ws is None:
        return code or EXIT_ERROR
    ws.log(_summary(ws))
    results = extract.extract_all(ws)
    path, text = report.write(ws, results)
    print()
    print(text)
    print(f"Report saved to {path}")
    ws.close()
    return code


def cmd_extract(a):
    ws = Workspace(a.folder)
    results = extract.extract_all(ws)
    path, text = report.write(ws, results)
    print(text)
    print(f"Report saved to {path}")
    ws.close()
    return EXIT_OK


def cmd_files(a):
    from . import files
    from .fs import Image
    ws = None
    if os.path.isdir(a.source):
        ws = Workspace(a.source)
        img = Image.from_workspace(ws)
        info = ws.info
        out = a.out or ws.p("recovered")
        pending = ws.map.count(UNTRIED) + ws.map.count(CHUNKFAIL)
        if pending:
            print(f"Note: the copy is not finished ({pending:,} sectors not tried yet); files in that area "
                  f"will show as damaged. Run 'rescue' again first for the best result.")
    elif os.path.isfile(a.source):
        dev = blockdev.FileDevice(a.source)
        try:
            info = diskinfo.identify(dev, log=lambda *x: None)
        finally:
            dev.close()
        img = Image(a.source)
        out = a.out or os.path.splitext(os.path.abspath(a.source))[0] + "-recovered"
    else:
        raise SystemExit(f"{a.source} is neither a work folder nor an image file")
    if not info.partitions:
        print("No partitions or filesystem found; carving the whole disk instead.")
    try:
        rec = files.run(img, info, out, live=not a.deleted_only, deleted=not a.no_deleted,
                        do_carve=not a.no_carve, only=set(a.partition or ()) or None,
                        list_only=a.list, ignore_space=a.ignore_space)
    finally:
        img.close()
    summary = rec.summary()
    text = report.build_files(summary)
    if ws is not None and not a.list:
        ws.meta["files"] = summary
        ws.save_meta()
        path, _ = report.write(ws, [])
        ws.close()
    else:
        if ws is not None:
            ws.close()
        path = os.path.join(out, "FILES.txt")
        os.makedirs(out, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    print()
    print(text)
    print(f"Report saved to {path}")
    return EXIT_OK


def open_phone(serial):
    from . import phone
    if serial and serial.lower().startswith("sim:"):
        from . import fakephone
        return fakephone.sample_phone()
    exe = phone.find_adb()
    if not exe:
        raise SystemExit("adb was not found. Install Google's 'SDK Platform-Tools' (a free zip), unzip it to "
                         "C:\\platform-tools, or set SALVAGE_ADB to the full path of adb.exe")
    adb = phone.Adb(exe)
    devs = adb.devices()
    if serial:
        devs = [d for d in devs if d[0] == serial]
    if not devs:
        raise SystemExit("No phone found. Plug it in with a data cable, unlock it, and turn on USB debugging "
                         "(Settings > About phone > tap Build number 7 times, then Developer options > USB "
                         "debugging).")
    if len(devs) > 1:
        raise SystemExit("Several phones are connected; choose one with --serial: "
                         + ", ".join(f"{d[0]} ({d[2].get('model', '?')})" for d in devs))
    s, state, props = devs[0]
    if state == "unauthorized":
        raise SystemExit("The phone has not allowed this computer yet: unlock it and tap 'Allow' on the "
                         "'Allow USB debugging?' prompt (tick 'Always allow'), then run again.")
    if state != "device":
        raise SystemExit(f"The phone is connected but '{state}'; unplug it, plug it back in and unlock it.")
    adb.serial = s
    return adb


def cmd_phone(a):
    from . import phone
    adb = open_phone(a.serial)
    info = phone.device_info(adb)
    pull = phone.PhonePull(adb, a.folder, max_minutes=a.max_minutes, verify=a.verify)
    if a.serial and a.serial.lower().startswith("sim:"):
        pull.patience = 1
    pull.load(info)
    print(f"{info['manufacturer']} {info['model']}, Android {info['android']}: copying into {pull.folder}")
    only = set(a.only.split(",")) if a.only else None
    if only and only - set(phone.CATEGORY_NAMES):
        raise SystemExit(f"--only takes: {', '.join(phone.CATEGORY_NAMES)}")
    code = EXIT_OK
    try:
        result = pull.run(only)
        if result == "out-of-time":
            code = EXIT_OUT_OF_TIME
            print("time budget used up; everything copied so far is kept, run again to continue")
        elif not a.no_messages:
            pull.extras()
    except phone.DeviceGone as e:
        code = EXIT_DRIVE_LOST
        print(f"STOPPED: the phone went away ({e}). Everything copied so far is kept; reconnect and run again.")
    finally:
        pull.save(force=True)
    text = phone.report(pull.state)
    path = os.path.join(pull.folder, "REPORT.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    print()
    print(text)
    print(f"Report saved to {path}")
    return code


def cmd_gui(a):
    from . import gui            # a plain import, so the .exe build sees and bundles it
    return gui.serve(a.port, not a.no_browser)


def cmd_status(a):
    ws = Workspace(a.folder)
    print(describe(ws.info))
    print()
    print(_summary(ws))
    for p in ws.meta.get("passes", []):
        print(f"  {p['finished']}  {p['pass']}: {p['result']}")
    ws.close()
    return EXIT_OK


def main(argv=None):
    ap = argparse.ArgumentParser(prog="salvage", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"salvage {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    for name in ("devices", "drives"):
        sub.add_parser(name, help="list CD/DVD drives and disks, and what is in them"
                       if name == "devices" else argparse.SUPPRESS).set_defaults(fn=cmd_devices)

    p = sub.add_parser("identify", help="say what is on a disc or disk, without mounting or writing")
    p.add_argument("source", help="E:, disk2, an image file, or sim:usb-stick for a sample")
    p.set_defaults(fn=cmd_identify)

    p = sub.add_parser("rescue", help="copy a disc or disk into a work folder, check it, extract files")
    p.add_argument("source")
    p.add_argument("folder", help="work folder for this source (created if new; reused to resume)")
    p.add_argument("--max-minutes", type=float, default=0,
                   help="overall time limit in minutes; 0 (the default) means unlimited, so the "
                        "whole disc is attempted. With a limit, everything is saved when it is "
                        "reached and running the same command again continues")
    p.add_argument("--bad-sector-seconds", type=float, default=2.0,
                   help="skip ahead over a bad patch when one unreadable sector takes longer "
                        "than this to fail, instead of wasting that time on every sector in it; "
                        "0 tries every sector however long it takes (default: 2)")
    p.add_argument("--retry-bad", action="store_true",
                   help="try sectors already marked bad (including skipped ones) once more, one by one")
    p.add_argument("--no-check", action="store_true", help="skip the C2 / re-read check of raw disc sectors")
    p.add_argument("--ignore-space", action="store_true",
                   help="start even if the destination has less free space than the source's size")
    p.add_argument("--simulate-fast", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_rescue)

    p = sub.add_parser("extract", help="rebuild files and the report from a work folder (no device needed)")
    p.add_argument("folder")
    p.set_defaults(fn=cmd_extract)

    p = sub.add_parser("files", help="get files out of a disk copy: live files, deleted files, carving")
    p.add_argument("source", help="a work folder made by 'rescue', or any disk image file")
    p.add_argument("--out", help="where to save the files (default: the work folder's 'recovered' folder, "
                                 "or <image>-recovered next to an image file)")
    p.add_argument("--list", action="store_true", help="only list what would come back (files.csv), save nothing")
    p.add_argument("--partition", type=int, action="append", help="only this partition number (repeatable)")
    p.add_argument("--deleted-only", action="store_true", help="only deleted files (and carving)")
    p.add_argument("--no-deleted", action="store_true", help="skip deleted files")
    p.add_argument("--no-carve", action="store_true", help="skip carving")
    p.add_argument("--ignore-space", action="store_true", help="start even if the destination looks too small")
    p.set_defaults(fn=cmd_files)

    p = sub.add_parser("phone", help="copy everything reachable off an Android phone (USB debugging on)")
    p.add_argument("folder", help="where to put the copy (created if new; reused to continue)")
    p.add_argument("--serial", help="which phone, if several are plugged in (see 'salvage devices'); "
                                    "sim:phone for a simulated one")
    p.add_argument("--only", help="comma-separated: deleted,camera,pictures,messaging,documents,audio,videos,other")
    p.add_argument("--no-messages", action="store_true", help="skip contacts, text messages and call log")
    p.add_argument("--verify", action="store_true", help="also compare every file's MD5 with the phone's (slower)")
    p.add_argument("--max-minutes", type=float, default=None, help="stop after this long; run again to continue")
    p.set_defaults(fn=cmd_phone)

    p = sub.add_parser("gui", help="open salvage's window (in your browser, on this computer only)")
    p.add_argument("--port", type=int, default=0, help=argparse.SUPPRESS)
    p.add_argument("--no-browser", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_gui)

    p = sub.add_parser("status", help="show how far a work folder has got")
    p.add_argument("folder")
    p.set_defaults(fn=cmd_status)

    if argv is None:
        argv = sys.argv[1:]
    if not argv and getattr(sys, "frozen", False):
        argv = ["gui"]                       # salvage.exe double-clicked: open the window
    a = ap.parse_args(argv)
    if hasattr(signal, "SIGBREAK"):
        # the window stops a job with Ctrl+Break: make it a clean stop that saves, like Ctrl+C
        signal.signal(signal.SIGBREAK, _interrupt)
    try:
        return a.fn(a)
    except blockdev.AdminNeeded as e:
        print(f"salvage: {e}")
        return EXIT_ERROR
    except KeyboardInterrupt:
        print("Stopped. Everything read so far is saved; run the same command again to continue.")
        return EXIT_STOPPED


def _interrupt(*_):
    raise KeyboardInterrupt


if __name__ == "__main__":
    sys.exit(main())
