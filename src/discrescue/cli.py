"""discrescue: careful, resumable recovery of damaged CDs and DVDs on Windows.

  discrescue drives
  discrescue identify E:
  discrescue rescue E: D:\\rescue\\holiday-2002      (run again any time to continue)
  discrescue extract D:\\rescue\\holiday-2002
  discrescue status D:\\rescue\\holiday-2002
Use --simulate vcd|data-cd|audio-cd|dvd in place of a drive letter to try it on a
built-in damaged sample disc.
"""
import argparse
import sys

from . import __version__
from . import disc as dsc
from . import drive as dv
from . import extract, report
from . import winapi as w
from .c2 import Checker
from .imager import Imager, OutOfTime, Reader
from .workspace import BAD, CHUNKFAIL, GOOD, GOOD_RAW, UNTRIED, Workspace

EXIT_OK, EXIT_ERROR, EXIT_DRIVE_LOST, EXIT_OUT_OF_TIME = 0, 1, 2, 3


def open_drive(spec, lock=True):
    if spec.lower().startswith("sim:") or spec.lower() in _samples():
        from . import fake, samples
        name = spec.split(":", 1)[-1].lower()
        if name not in samples.SAMPLES:
            raise SystemExit(f"no sample disc called {name!r}; choose from {', '.join(samples.SAMPLES)}")
        return fake.FakeDrive(samples.SAMPLES[name]())
    return dv.WinDrive(spec, lock=lock)


def _samples():
    from . import samples
    return {f"sim:{k}" for k in samples.SAMPLES}


def cmd_drives(a):
    drives = w.optical_drives()
    if not drives:
        print("No CD/DVD drives found. Plug the drive in and try again.")
        return EXIT_ERROR
    for letter in drives:
        try:
            d = dv.WinDrive(letter, lock=False)
            prof = d.profile()
            media = dv.PROFILES.get(prof, (None, "no disc" if prof in (0, None) else f"profile 0x{prof:02X}"))[1]
            print(f"{letter}:  {d.model or 'unknown model'}  -  {media}")
            d.close()
        except dv.DriveLost as e:
            print(f"{letter}:  {e}")
    return EXIT_OK


def cmd_identify(a):
    drv = open_drive(a.drive, lock=False)
    try:
        print(dsc.describe(dsc.identify(drv)))
    finally:
        drv.close()
    return EXIT_OK


def _summary(ws):
    m = ws.map
    good = m.count(GOOD) + m.count(GOOD_RAW)
    return (f"read {good:,} of {len(m):,} sectors ({100 * good / max(len(m), 1):.2f}%); "
            f"bad {m.count(BAD):,}, not tried yet {m.count(UNTRIED) + m.count(CHUNKFAIL):,}")


def cmd_rescue(a):
    drv = open_drive(a.drive)
    w.keep_awake(True)
    code = EXIT_OK
    ws = None
    try:
        info = dsc.identify(drv, log=lambda *x: None)
        ws = Workspace(a.folder, info)
        ws.log(f"discrescue {__version__}: {info.media_name}, {dsc.KIND_TEXT.get(info.kind, info.kind)}, "
               f"{info.sectors:,} sectors, work folder {ws.path}")
        reader = Reader(drv, ws, max_minutes=a.max_minutes)
        if a.simulate_fast:
            reader.retry_wait, reader.report_every = 0, 0
        im = Imager(reader)
        phases = ["1", "2", "3"] + (["retry"] if a.retry_bad else [])
        im.run(phases)
        ws.record_pass("image", _summary(ws))
        if not a.no_check:
            Checker(reader).run()
            ws.record_pass("check", ws.meta.get("check_method"))
    except OutOfTime:
        code = EXIT_OUT_OF_TIME
        if ws:
            ws.log("time budget used up; everything is saved, run the same command again to continue")
    except dv.DriveLost as e:
        code = EXIT_DRIVE_LOST
        if ws:
            ws.log(f"STOPPED: {e}. Everything read so far is saved; reconnect and run again.")
        else:
            print(f"STOPPED: {e}")
    finally:
        w.keep_awake(False)
        drv.close()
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


def cmd_status(a):
    ws = Workspace(a.folder)
    print(dsc.describe(ws.info))
    print()
    print(_summary(ws))
    for p in ws.meta.get("passes", []):
        print(f"  {p['finished']}  {p['pass']}: {p['result']}")
    ws.close()
    return EXIT_OK


def main(argv=None):
    ap = argparse.ArgumentParser(prog="discrescue", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"discrescue {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("drives", help="list CD/DVD drives and what is in them").set_defaults(fn=cmd_drives)

    p = sub.add_parser("identify", help="say what disc is in a drive, without mounting it")
    p.add_argument("drive", help="drive letter, e.g. E:  (or sim:vcd for a sample)")
    p.set_defaults(fn=cmd_identify)

    p = sub.add_parser("rescue", help="read the disc into a work folder, check it, extract files")
    p.add_argument("drive")
    p.add_argument("folder", help="work folder for this disc (created if new; reused to resume)")
    p.add_argument("--max-minutes", type=float, default=None,
                   help="stop after this long (everything is saved; run again to continue)")
    p.add_argument("--retry-bad", action="store_true", help="try sectors already marked bad once more")
    p.add_argument("--no-check", action="store_true", help="skip the C2 / re-read check of raw sectors")
    p.add_argument("--simulate-fast", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_rescue)

    p = sub.add_parser("extract", help="rebuild files and the report from a work folder (no drive needed)")
    p.add_argument("folder")
    p.set_defaults(fn=cmd_extract)

    p = sub.add_parser("status", help="show how far a work folder has got")
    p.add_argument("folder")
    p.set_defaults(fn=cmd_status)

    a = ap.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
