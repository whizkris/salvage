"""`salvage gui`: a friendly window onto the same engine, in the browser, on this computer only.

A tiny HTTP server on 127.0.0.1 serves one page and a JSON API. Every job runs the ordinary
command line (`python -m salvage rescue ...`) as a child process, so the window can never do
anything the tested commands do not, and stopping a job is the same as pressing Ctrl+C: what
was read is saved and the next run continues. A random key in the address, checked on every
request together with the Host header, keeps other websites and other users out.
"""
import ctypes
import http.server
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser

from . import __version__, blockdev, phone
from . import winapi as w
from .rangemap import RangeMap
from .states import BAD, CHUNKFAIL, GOOD, GOOD_RAW, SKIP, UNTRIED

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE)
SOURCE_RE = re.compile(r"^(?:[A-Za-z]:?|disk\d{1,3}|sim:[a-z0-9-]{1,20}|[A-Za-z0-9._:-]{1,64})$")
PROGRESS = [
    (re.compile(r"good [\d,]+/[\d,]+ \(([\d.]+)%\)"), "Copying"),
    (re.compile(r"copied ([\d,]+) of ([\d,]+) files"), "Copying"),
    (re.compile(r"carving: ([\d.]+)% scanned"), "Carving"),
]
TIME_RE = re.compile(r"^\d\d:\d\d:\d\d ")
PHASES = [("phase 1", "First pass: the easy areas"), ("phase 2", "Filling in the gaps"),
          ("trim", "Closing in on damaged spots"), ("phase 3", "Sector by sector through the damage"),
          ("retry", "One more try at bad sectors"), ("checking", "Checking raw sectors with the drive's error flags"),
          ("partition", "Reading the file lists"), ("carving: looking", "Carving: finding files by content"),
          ("Google", "Listing the phone's files"), ("copied", "Copying from the phone")]
SIMS = [("sim:camera-card", "Camera card with deleted photos (simulated)", "card"),
        ("sim:usb-stick", "USB stick (simulated, damaged)", "usb"), ("sim:sd-card", "Memory card (simulated)", "card"),
        ("sim:ssd", "SSD with BitLocker (simulated)", "ssd"), ("sim:vcd", "Video CD (simulated, scratched)", "disc"),
        ("sim:audio-cd", "Audio CD (simulated)", "disc"), ("sim:phone", "Android phone (simulated)", "phone")]


FROZEN = getattr(sys, "frozen", False)


def self_command(*args):
    """How to run salvage again: salvage.exe itself when frozen, else this Python with -m salvage."""
    return [sys.executable, *args] if FROZEN else [sys.executable, "-u", "-m", "salvage", *args]


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


class Job:
    def __init__(self, args, folder, kind):
        self.args, self.folder, self.kind = args, folder, kind
        self.lines = []
        self.code = None
        self.started = time.time()
        self.progress = None
        self.phase = "Starting"
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1",
                   PYTHONPATH=SRC + os.pathsep + os.environ.get("PYTHONPATH", ""))
        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        self.proc = subprocess.Popen(self_command(*args), stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env,
                                     creationflags=flags, encoding="utf-8", errors="replace")
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.proc.stdout:
            line = line.rstrip("\n")
            self.lines.append(line)
            for pat, phase in PROGRESS:
                m = pat.search(line)
                if m:
                    self.phase = phase
                    if len(m.groups()) == 2:
                        done, total = (int(x.replace(",", "")) for x in m.groups())
                        self.progress = 100 * done / max(total, 1)
                    else:
                        self.progress = float(m.group(1))
            msg = line[9:] if TIME_RE.match(line) else line
            for start, phase in PHASES:
                if msg.startswith(start):
                    self.phase = phase
                    if start in ("phase 2", "trim", "phase 3", "retry", "checking"):
                        self.progress = None          # the map shows these better than a percentage
                    break
        self.proc.stdout.close()
        self.code = self.proc.wait()

    def stop(self):
        if self.code is None and self.proc.poll() is None:
            if os.name == "nt":
                self.proc.send_signal(signal.CTRL_BREAK_EVENT)      # the CLI turns this into a clean stop
            else:
                self.proc.send_signal(signal.SIGINT)

    def state(self, since=0):
        return {"running": self.code is None, "code": self.code, "lines": self.lines[since:], "next": len(self.lines),
                "progress": self.progress, "phase": self.phase, "folder": self.folder, "kind": self.kind,
                "elapsed": time.time() - self.started}


class App:
    def __init__(self):
        self.token = secrets.token_urlsafe(18)
        self.job = None
        self.folders = set()          # folders this session worked in: the only ones it will open/read

    # -- what is plugged in -------------------------------------------------------------------------
    def devices(self):
        out = {"admin": is_admin(), "adb": bool(phone.find_adb()), "items": [], "sims": [], "version": __version__}
        from . import drive as dv
        for letter in w.optical_drives():
            item = {"source": f"{letter}:", "kind": "disc", "name": "CD/DVD drive", "detail": "", "ready": True}
            try:
                d = dv.WinDrive(letter, lock=False)
                prof = d.profile()
                item["name"] = d.model or "CD/DVD drive"
                item["detail"] = dv.PROFILES.get(prof, (None, "no disc" if prof in (0, None) else "disc"))[1]
                item["ready"] = prof not in (0, None)
                d.close()
            except dv.DriveLost as e:
                item["detail"], item["ready"] = str(e), False
            out["items"].append(item)
        for d in blockdev.list_disks():
            kind = blockdev.kind_of(d)
            icon = ("card" if "card" in kind else "usb" if "USB" in kind or "external" in kind
                    else "ssd" if "SSD" in kind else "hdd")
            out["items"].append({
                "source": f"disk{d['number']}", "kind": icon, "name": d["model"] or kind.capitalize(),
                "detail": f"{kind}, {'no media' if d['no_media'] else blockdev.human_size(d['size'])}",
                "letters": d["letters"], "system": d["system"], "ready": not d["no_media"], "needs_admin": True})
        exe = phone.find_adb()
        if exe:
            try:
                for s, state, props in phone.Adb(exe).devices():
                    out["items"].append({"source": s, "kind": "phone",
                                         "name": (state == "device" and phone.phone_name(phone.Adb(exe, s)))
                                         or props.get("model", "Android phone").replace("_", " "),
                                         "detail": {"device": "ready", "unauthorized":
                                                    "unlock it and tap Allow on the phone"}.get(state, state),
                                         "ready": state == "device"})
            except (OSError, subprocess.SubprocessError):
                pass
        out["sims"] = [{"source": s, "name": n, "kind": k, "detail": "built-in practice device", "ready": True}
                       for s, n, k in SIMS]
        return out

    def destinations(self):
        out = []
        for letter, kind in w.drive_letters():
            if kind not in (2, 3):
                continue
            try:
                free = shutil.disk_usage(f"{letter}:\\").free
            except OSError:
                continue
            out.append({"letter": letter, "free": free, "free_text": blockdev.human_size(free), "fs": w.fs_name(letter),
                        "disks": blockdev.disks_of_letter(letter)})
        return out

    # -- jobs ---------------------------------------------------------------------------------------------
    def start(self, req):
        if self.job and self.job.code is None:
            raise ValueError("a job is already running")
        action = req.get("action")
        raw = str(req.get("folder", "")).strip()
        if not re.match(r"^[A-Za-z]:[\\/].+", raw):
            raise ValueError("choose a full folder path, like D:\\salvage\\my-card")
        folder = os.path.abspath(raw)
        source = str(req.get("source", ""))
        if action in ("rescue", "phone") and not SOURCE_RE.match(source):
            raise ValueError("unknown source")
        opts = req.get("options") or {}
        if action == "rescue":
            args = ["rescue", source, folder]
            if opts.get("max_minutes"):
                args += ["--max-minutes", str(float(opts["max_minutes"]))]
            if opts.get("bad_sector_seconds") is not None:
                args += ["--bad-sector-seconds", str(float(opts["bad_sector_seconds"]))]
            if opts.get("retry_bad"):
                args.append("--retry-bad")
            if source.startswith("sim:"):
                args.append("--simulate-fast")
        elif action == "files":
            args = ["files", folder]
            if opts.get("deleted_only"):
                args.append("--deleted-only")
            if opts.get("no_carve"):
                args.append("--no-carve")
        elif action == "phone":
            args = ["phone", folder] + (["--serial", source] if source else [])
            only = [c for c in (opts.get("only") or []) if c in phone.CATEGORY_NAMES]
            if only:
                args += ["--only", ",".join(only)]
            if opts.get("verify"):
                args.append("--verify")
            if opts.get("no_messages"):
                args.append("--no-messages")
        else:
            raise ValueError("unknown action")
        self.folders.add(os.path.normcase(folder))
        self.job = Job(args, folder, action)
        return {"ok": True}

    def allowed(self, folder):
        return os.path.normcase(os.path.abspath(folder)) in self.folders

    def sector_map(self, folder, bins=1600):
        """The work folder's map squeezed into `bins` cells: fractions good / bad / pending per cell."""
        if not self.allowed(folder):
            raise ValueError("not a folder from this session")
        meta_p = os.path.join(folder, "meta.json")
        if not os.path.exists(meta_p):
            return {"bins": []}
        with open(meta_p, encoding="utf-8") as f:
            meta = json.load(f)
        info = meta.get("disk") or meta.get("disc")
        n = info["sectors"]
        cells = [[0, 0, 0] for _ in range(min(bins, max(n, 1)))]
        k = len(cells)

        def add(a, b, st):
            idx = 0 if st in (GOOD, GOOD_RAW, SKIP) else 1 if st == BAD else 2
            while a < b:
                c = a * k // n
                end = min(b, -(-(c + 1) * n // k))
                cells[c][idx] += end - a
                a = end
        if "disk" in meta and os.path.exists(os.path.join(folder, "disk.map")):
            with open(os.path.join(folder, "disk.map"), encoding="ascii") as f:
                m = RangeMap.from_mapfile(f.read(), n, info["block_size"])
            for a, b, st in m.iter_runs():
                add(a, b, st)
        elif os.path.exists(os.path.join(folder, "map.bin")):
            with open(os.path.join(folder, "map.bin"), "rb") as f:
                raw = f.read()
            i = 0
            while i < len(raw):
                j = i
                st = raw[i]
                while j < len(raw) and raw[j] == st:
                    j += 1
                add(i, j, st)
                i = j
        else:
            add(0, n, UNTRIED)
        out = []
        for g, bad, pend in cells:
            tot = g + bad + pend or 1
            out.append([round(g / tot, 3), round(bad / tot, 3)])
        return {"bins": out, "sectors": n, "kind": "disk" if "disk" in meta else "disc"}

    def report(self, folder):
        if not self.allowed(folder):
            raise ValueError("not a folder from this session")
        for name in ("REPORT.txt", os.path.join("recovered", "REPORT.txt")):
            p = os.path.join(folder, name)
            if os.path.exists(p):
                with open(p, encoding="utf-8") as f:
                    return {"text": f.read(), "path": p}
        return {"text": "", "path": ""}

    def open_folder(self, folder):
        if not self.allowed(folder) or not os.path.isdir(folder):
            raise ValueError("not a folder from this session")
        os.startfile(folder)
        return {"ok": True}

    def browse(self):
        """A native folder picker, shown on this computer by the server process."""
        import tkinter
        from tkinter import filedialog
        root = tkinter.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        path = filedialog.askdirectory(title="Where should salvage keep the copy?", mustexist=False)
        root.destroy()
        return {"path": os.path.normpath(path) if path else ""}


class Handler(http.server.BaseHTTPRequestHandler):
    app = None
    port = 0
    server_version = "salvage"

    def log_message(self, *a):
        pass

    def _guard(self):
        host = self.headers.get("Host", "")
        if host not in (f"127.0.0.1:{self.port}", f"localhost:{self.port}"):
            self.send_error(403)
            return False
        q = urllib.parse.urlparse(self.path)
        token = urllib.parse.parse_qs(q.query).get("k", [""])[0] or self.headers.get("X-Salvage-Key", "")
        if not secrets.compare_digest(token, self.app.token):
            self.send_error(403, "open salvage from the address it printed")
            return False
        return True

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if "text" in ctype or "json" in ctype else ""))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                    "script-src 'self' 'unsafe-inline'; img-src 'self' data:")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._guard():
            return
        q = urllib.parse.urlparse(self.path)
        args = {k: v[0] for k, v in urllib.parse.parse_qs(q.query).items()}
        try:
            if q.path == "/":
                with open(os.path.join(HERE, "gui.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html")
            if q.path == "/api/devices":
                return self._send(200, self.app.devices())
            if q.path == "/api/destinations":
                return self._send(200, self.app.destinations())
            if q.path == "/api/job":
                job = self.app.job
                return self._send(200, job.state(int(args.get("since", 0))) if job else {"running": False, "none": True})
            if q.path == "/api/map":
                return self._send(200, self.app.sector_map(args.get("folder", "")))
            if q.path == "/api/report":
                return self._send(200, self.app.report(args.get("folder", "")))
            self._send(404, {"error": "not found"})
        except (ValueError, OSError, KeyError) as e:
            self._send(400, {"error": str(e)})

    def do_POST(self):
        if not self._guard():
            return
        q = urllib.parse.urlparse(self.path)
        try:
            n = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(min(n, 1 << 16)) or b"{}")
            if q.path == "/api/start":
                return self._send(200, self.app.start(req))
            if q.path == "/api/stop":
                if self.app.job:
                    self.app.job.stop()
                return self._send(200, {"ok": True})
            if q.path == "/api/open":
                return self._send(200, self.app.open_folder(req.get("folder", "")))
            if q.path == "/api/browse":
                return self._send(200, self.app.browse())
            if q.path == "/api/elevate":
                return self._send(200, elevate())
            if q.path == "/api/quit":
                self._send(200, {"ok": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            self._send(404, {"error": "not found"})
        except (ValueError, OSError, KeyError, json.JSONDecodeError) as e:
            self._send(400, {"error": str(e)})


def elevate():
    """Start an administrator copy of the window (Windows asks first) and close this one."""
    # an elevated process does not inherit this one's environment, so it finds the code by itself
    params = "gui" if FROZEN else (f'-c "import sys; sys.path.insert(0, r\'{SRC}\'); from salvage.cli import main; '
              f'sys.exit(main([\'gui\']))"')
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, os.getcwd(), 1)
    if rc <= 32:
        return {"ok": False, "error": "Windows did not start the administrator copy (cancelled?)"}
    threading.Timer(1.0, lambda: os._exit(0)).start()
    return {"ok": True}


def serve(port=0, open_browser=True):
    app = App()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    Handler.app, Handler.port = app, server.server_address[1]
    url = f"http://127.0.0.1:{Handler.port}/?k={app.token}"
    print(f"salvage is open in your browser. If it is not, open this address:\n  {url}\n"
          f"Close this window (or press Ctrl+C) to quit.", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if app.job:
            app.job.stop()
    return 0
