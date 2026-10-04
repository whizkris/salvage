"""Android phones over adb: copy off everything still reachable, most precious first.

Modern phones encrypt their storage, so deleted data cannot be undeleted from software, and the
raw flash is out of reach without root. What a careful pull CAN save, in this order:
  1. recently deleted photos and videos (Android 11+ keeps them 30 days as hidden ".trashed-"
     files; some gallery apps keep a ".Trash" folder)
  2. the camera (DCIM), then screenshots and other pictures
  3. WhatsApp / Telegram / Signal media
  4. documents, downloads, recordings, music, films
  5. everything else in shared storage
  6. contacts, text messages and the call log, where the phone's Android version allows it

The phone is only ever read. Progress is saved after every batch, so an unplugged cable or a
dying battery costs at most one batch; run the same command again to carry on.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import time

from .files import long_path, safe_part

ROOT = "/sdcard/"
DEVICE_GONE = ("no devices", "device offline", "device not found", "device unauthorized", "closed",
               "protocol fault", "no emulators", "connection reset", "failed to get feature set")
TRASHED = re.compile(r"^\.trashed-\d+-(.+)$")

CATEGORIES = [   # (name, plain words, test on the path below /sdcard/)
    ("deleted", "recently deleted photos and videos",
     lambda p, n: bool(TRASHED.match(n)) or "/.Trash/" in "/" + p or p.startswith("Android/.Trash/")),
    ("camera", "camera photos and videos", lambda p, n: p.startswith("DCIM/")),
    ("pictures", "screenshots and other pictures", lambda p, n: p.startswith("Pictures/")),
    ("messaging", "WhatsApp, Telegram and Signal media",
     lambda p, n: any(p.startswith(x) for x in ("Android/media/com.whatsapp/", "WhatsApp/",
                                                "Android/media/org.telegram.messenger/", "Telegram/",
                                                "Android/media/org.thoughtcrime.securesms/",
                                                "Android/media/com.whatsapp.w4b/"))),
    ("documents", "documents and downloads", lambda p, n: p.startswith(("Documents/", "Download/"))),
    ("audio", "recordings and music",
     lambda p, n: p.startswith(("Recordings/", "Music/", "Podcasts/", "Audiobooks/", "Ringtones/",
                                "Notifications/", "Alarms/", "Call/", "Sounds/"))),
    ("videos", "films", lambda p, n: p.startswith("Movies/")),
    ("other", "everything else in phone storage", lambda p, n: True),
]
CATEGORY_NAMES = [c[0] for c in CATEGORIES]


def category(rel):
    name = rel.rsplit("/", 1)[-1]
    for cname, _, test in CATEGORIES:
        if test(rel, name):
            return cname
    return "other"


def find_adb():
    """adb from SALVAGE_ADB, PATH, the Android SDK, or the usual hand-unzipped places."""
    env = os.environ.get("SALVAGE_ADB")
    if env and os.path.isfile(env):
        return env
    found = shutil.which("adb")
    if found:
        return found
    la = os.environ.get("LOCALAPPDATA", "")
    for cand in (os.path.join(la, "Android", "Sdk", "platform-tools", "adb.exe"),
                 r"C:\adb\adb.exe", r"C:\platform-tools\adb.exe",
                 os.path.join(os.path.expanduser("~"), "platform-tools", "adb.exe")):
        if os.path.isfile(cand):
            return cand
    return None


def sh_quote(s):
    return "'" + s.replace("'", "'\\''") + "'"


class DeviceGone(Exception):
    pass


class Adb:
    """The few adb operations salvage needs. A fake phone replaces this class in tests."""

    def __init__(self, exe, serial=None):
        self.exe, self.serial = exe, serial

    def _run(self, args, timeout=600, text=True):
        base = [self.exe] + (["-s", self.serial] if self.serial else [])
        try:
            p = subprocess.run(base + args, capture_output=True, timeout=timeout,
                               encoding="utf-8" if text else None, errors="replace" if text else None)
        except subprocess.TimeoutExpired:
            return 1, "", "timed out"
        return p.returncode, p.stdout, p.stderr

    def devices(self):
        """[(serial, state, {'model': ..., ...})]; state: device / unauthorized / offline / ..."""
        p = subprocess.run([self.exe, "devices", "-l"], capture_output=True, text=True, timeout=60)
        rows = []
        for line in p.stdout.splitlines()[1:]:
            parts = line.split()
            if len(parts) < 2:
                continue
            props = dict(x.split(":", 1) for x in parts[2:] if ":" in x)
            rows.append((parts[0], parts[1], props))
        return rows

    def shell(self, cmd, timeout=600):
        code, out, err = self._run(["shell", cmd], timeout)
        if code != 0 and any(g in (err or "").lower() for g in DEVICE_GONE):
            raise DeviceGone(err.strip())
        return code, out

    def pull(self, remotes, local):
        """Copy remote files into a local folder (or one remote to a local file name), keeping times."""
        code, out, err = self._run(["pull", "-a", *remotes, local], timeout=3600)
        msg = (err or "") + (out or "")
        if code != 0 and any(g in msg.lower() for g in DEVICE_GONE):
            raise DeviceGone(msg.strip()[-200:])
        return code == 0, msg

    def wait(self, seconds):
        code, _, _ = self._run(["wait-for-device"], timeout=seconds)
        return code == 0


# -- what is on the phone ----------------------------------------------------------------------------
# Where the phone's real name can be. Custom ROMs (e.g. a Treble GSI on a Lenovo K9) leave the standard
# fields empty or put the ROM's name there, while the vendor partition still holds the real one.
NAME_PROPS = {
    "manufacturer": ("ro.product.manufacturer", "ro.product.vendor.manufacturer", "ro.vendor.product.manufacturer",
                     "ro.product.odm.manufacturer", "ro.product.system.manufacturer"),
    "model": ("ro.product.model", "ro.product.vendor.model", "ro.vendor.product.model", "ro.product.odm.model",
              "ro.product.system.model"),
}
PLACEHOLDERS = {"", "unknown", "android", "phh-treble with gapps", "phh-treble vanilla"}


def all_props(adb):
    code, out = adb.shell("getprop", 60)
    props = {}
    for line in out.splitlines():
        m = re.match(r"\[([^\]]+)\]: \[(.*)\]$", line.strip())
        if m:
            props[m.group(1)] = m.group(2)
    return props


def pick(props, names):
    for n in names:
        v = props.get(n, "").strip()
        if v.lower() not in PLACEHOLDERS and not v.lower().startswith("phh-treble"):
            return v
    return ""


def phone_name(adb):
    props = all_props(adb)
    maker, model = pick(props, NAME_PROPS["manufacturer"]), pick(props, NAME_PROPS["model"])
    if maker and model.lower().startswith(maker.lower()):
        model = model[len(maker):].strip()
    return " ".join(x for x in (maker, model) if x)


def device_info(adb):
    props = all_props(adb)
    info = {"manufacturer": pick(props, NAME_PROPS["manufacturer"]), "model": pick(props, NAME_PROPS["model"]),
            "android": props.get("ro.build.version.release", ""), "sdk": props.get("ro.build.version.sdk", ""),
            "patch": props.get("ro.build.version.security_patch", ""), "serial": adb.serial or ""}
    if info["manufacturer"] and info["model"].lower().startswith(info["manufacturer"].lower()):
        info["model"] = info["model"][len(info["manufacturer"]):].strip()     # "Lenovo" + "Lenovo L38043"
    code, out = adb.shell("df -k /sdcard/ 2>/dev/null | tail -n 1", 30)
    parts = out.split()
    if len(parts) >= 4 and parts[1].isdigit():
        info["storage_total"], info["storage_used"] = int(parts[1]) * 1024, int(parts[2]) * 1024
    return info


def list_files(adb, root=ROOT):
    """[(size, mtime, path relative to /sdcard/)], plus the folders that could not be read."""
    code, out = adb.shell(f"find {root} -type f -exec stat -c '%s %Y %n' {{}} + 2>/dev/null", 3600)
    files = []
    for line in out.splitlines():
        parts = line.split(" ", 2)
        if len(parts) != 3 or not parts[0].isdigit() or not parts[1].lstrip("-").isdigit():
            continue
        path = parts[2]
        if not path.startswith(root):
            continue
        files.append((int(parts[0]), int(parts[1]), path[len(root):]))
    code, denied = adb.shell(f"find {root} -type d ! -readable 2>/dev/null | head -n 50", 600)
    return files, [d[len(root):] for d in denied.splitlines() if d.startswith(root)]


def parse_rows(out, keys):
    """`content query` output ('Row: 0 a=1, b=x, y') -> [dict]; values may contain commas."""
    rows = []
    pat = re.compile(r"(?:^|, )(" + "|".join(map(re.escape, keys)) + r")=")
    for line in out.splitlines():
        m = re.match(r"Row: \d+ (.*)$", line)
        if not m:
            if rows and line and not line.startswith("Row:"):
                last_key = list(rows[-1])[-1]          # a value with a line break in it
                rows[-1][last_key] += "\n" + line
            continue
        body = m.group(1)
        hits = list(pat.finditer(body))
        row = {}
        for i, h in enumerate(hits):
            end = hits[i + 1].start() if i + 1 < len(hits) else len(body)
            v = body[h.end():end]
            row[h.group(1)] = "" if v == "NULL" else v
        rows.append(row)
    return rows


def content_query(adb, uri, keys):
    """Rows, or None if this Android version does not let adb read it."""
    code, out = adb.shell(f"content query --uri {uri} --projection {':'.join(keys)}", 600)
    low = out.lower()
    if "permission denial" in low or "securityexception" in low or "unknown uri" in low or "error" in low[:200]:
        return None
    if code != 0 and not out.startswith("Row:"):
        return None
    return parse_rows(out, keys)


# -- the pull -------------------------------------------------------------------------------------------
class PhonePull:
    def __init__(self, adb, folder, log=print, max_minutes=None, patience=300, verify=False):
        self.adb, self.folder, self.log = adb, os.path.abspath(folder), log
        self.deadline = time.time() + max_minutes * 60 if max_minutes else None
        self.patience = patience            # seconds to wait for a phone that disappeared
        self.verify = verify
        self.state_path = os.path.join(self.folder, "phone.json")
        self.state = None
        self.last_save = 0

    # state ------------------------------------------------------------------------------------------
    def load(self, info):
        os.makedirs(self.folder, exist_ok=True)
        if os.path.exists(self.state_path):
            with open(self.state_path, encoding="utf-8") as f:
                self.state = json.load(f)
            had = self.state["device"]
            if had.get("serial") and info.get("serial") and had["serial"] != info["serial"]:
                raise SystemExit(f"{self.folder} belongs to another phone ({had.get('manufacturer')} "
                                 f"{had.get('model')}); use a new folder for this one")
            self.state["device"].update(info)
        else:
            if os.path.exists(os.path.join(self.folder, "meta.json")):
                raise SystemExit(f"{self.folder} is a disc/disk work folder; use a new folder for the phone")
            self.state = {"tool": "salvage", "kind": "phone", "created": time.strftime("%Y-%m-%d %H:%M:%S"),
                          "device": info, "files": {}, "denied": [], "extras": {}, "passes": []}
        self.save(force=True)

    def save(self, force=False):
        if not force and time.time() - self.last_save < 15:
            return
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_path)
        self.last_save = time.time()

    # where each file goes ----------------------------------------------------------------------------
    def local_rel(self, rel):
        parts = rel.split("/")
        m = TRASHED.match(parts[-1])
        if m:
            return os.path.join("recently-deleted", *[safe_part(x) for x in parts[:-1]], safe_part(m.group(1)))
        return os.path.join("storage", *[safe_part(x) for x in parts])

    # the copy -------------------------------------------------------------------------------------------
    def _patient(self, fn, *a):
        while True:
            try:
                return fn(*a)
            except DeviceGone as e:
                self.save(force=True)
                self.log(f"the phone stopped answering ({e}); waiting up to {self.patience // 60} min for it to "
                         f"come back. Reconnect the cable and unlock the phone.")
                if not self.adb.wait(self.patience):
                    raise

    def run(self, only=None):
        files, denied = self._patient(list_files, self.adb)
        self.state["denied"] = denied
        todo = []
        for size, mtime, rel in files:
            cat = category(rel)
            if only and cat not in only:
                continue
            done = self.state["files"].get(rel)
            if done and done["status"] == "ok" and done["size"] == size and done["mtime"] == mtime:
                continue
            todo.append((CATEGORY_NAMES.index(cat), rel, size, mtime, cat))
        todo.sort()
        need = sum(t[2] for t in todo)
        free = shutil.disk_usage(self.folder).free
        if need > free:
            raise SystemExit(f"the phone has {need / 1e9:.1f} GB to copy but {self.folder} has only "
                             f"{free / 1e9:.1f} GB free; choose a bigger disk or use --only")
        self.log(f"{len(files):,} files on the phone, {len(todo):,} to copy ({need / 1e9:.2f} GB)")
        # batch by folder: one adb call copies many files, a failed batch is retried file by file
        batches, cur, cur_dir, cur_len = [], [], None, 0
        for t in todo:
            rel = t[1]
            d = rel.rsplit("/", 1)[0] if "/" in rel else ""
            lrel = self.local_rel(rel)
            plain = os.path.basename(lrel) == rel.rsplit("/", 1)[-1] and len(os.path.join(self.folder, lrel)) < 240
            key = (d, os.path.dirname(lrel)) if plain else None
            if key is None or key != cur_dir or len(cur) >= 200 or cur_len + len(rel) > 24000:
                if cur:
                    batches.append((cur_dir, cur))
                cur, cur_dir, cur_len = [], key, 0
            cur.append(t)
            cur_len += len(rel) + 10
        if cur:
            batches.append((cur_dir, cur))
        copied = bytes_done = 0
        t0 = time.time()
        last = t0
        for key, batch in batches:
            if self.deadline and time.time() > self.deadline:
                self.save(force=True)
                return "out-of-time"
            if key is not None and len(batch) > 1:
                ok = self._pull_batch(key[1], batch)
            else:
                ok = False
            if not ok:
                for t in batch:
                    self._pull_one(t)
            for t in batch:
                st = self.state["files"].get(t[1], {})
                if st.get("status") == "ok":
                    copied += 1
                    bytes_done += t[2]
            self.save()
            if time.time() - last >= 10:
                last = time.time()
                rate = bytes_done / max(last - t0, 1e-6) / 1e6
                self.log(f"copied {copied:,} of {len(todo):,} files, {bytes_done / 1e9:.2f} GB, {rate:.1f} MB/s")
        self.save(force=True)
        return "done"

    def _record(self, t, status, note=""):
        _, rel, size, mtime, cat = t
        self.state["files"][rel] = {"size": size, "mtime": mtime, "category": cat, "status": status,
                                    "local": self.local_rel(rel), "note": note}

    def _check(self, t):
        dest = os.path.join(self.folder, self.local_rel(t[1]))
        try:
            return os.path.getsize(long_path(dest)) == t[2]
        except OSError:
            return False

    def _pull_batch(self, local_dir, batch):
        dest = long_path(os.path.join(self.folder, local_dir))
        os.makedirs(dest, exist_ok=True)
        ok, msg = self._patient(self.adb.pull, [ROOT + t[1] for t in batch], dest)
        good = [t for t in batch if self._check(t)]
        if self.verify and good:
            good = self._verify(good)
        for t in good:
            self._record(t, "ok")
        return len(good) == len(batch)

    def _pull_one(self, t):
        if self.state["files"].get(t[1], {}).get("status") == "ok" and self._check(t):
            return
        dest = long_path(os.path.join(self.folder, self.local_rel(t[1])))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        ok, msg = self._patient(self.adb.pull, [ROOT + t[1]], dest)
        if not ok or not self._check(t):
            note = (msg.strip().splitlines()[-1][:200] if not ok and msg.strip()
                    else "size differs from the phone's after copying")
            self._record(t, "failed", note)
            self.log(f"  could not copy {t[1]}: {note}")
        elif self.verify and not self._verify([t]):                  # _verify recorded why
            self.log(f"  could not copy {t[1]}: {self.state['files'][t[1]]['note']}")
        else:
            self._record(t, "ok")

    def _verify(self, batch):
        """MD5 on the phone vs the copy; returns the files that match."""
        cmd = "md5sum " + " ".join(sh_quote(ROOT + t[1]) for t in batch)
        code, out = self._patient(self.adb.shell, cmd, 3600)
        remote = {}
        for line in out.splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2 and len(parts[0]) == 32:
                remote[parts[1].strip()] = parts[0]
        good = []
        for t in batch:
            h = hashlib.md5()
            with open(long_path(os.path.join(self.folder, self.local_rel(t[1]))), "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            if remote.get(ROOT + t[1]) == h.hexdigest():
                good.append(t)
            else:
                self._record(t, "failed", "contents differ from the phone's copy (MD5)")
        return good

    # contacts, messages, calls -----------------------------------------------------------------------
    def extras(self):
        import csv
        out = {}
        specs = {
            "contacts": ("content://com.android.contacts/data",
                         ["contact_id", "display_name", "mimetype", "data1", "data2"]),
            "messages": ("content://sms", ["address", "date", "type", "read", "body"]),
            "calls": ("content://call_log/calls", ["number", "name", "date", "duration", "type"]),
        }
        os.makedirs(os.path.join(self.folder, "phone-data"), exist_ok=True)
        for name, (uri, keys) in specs.items():
            rows = self._patient(content_query, self.adb, uri, keys)
            if rows is None:
                out[name] = {"status": "denied"}
                continue
            path = os.path.join(self.folder, "phone-data", f"{name}.csv")
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.DictWriter(f, keys, extrasaction="ignore")
                w.writeheader()
                for r in rows:
                    if "date" in r and r["date"].isdigit():
                        r["date"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(r["date"]) / 1000))
                    if name == "messages":
                        r["type"] = {"1": "received", "2": "sent", "3": "draft"}.get(r.get("type", ""), r.get("type"))
                    if name == "calls":
                        r["type"] = {"1": "incoming", "2": "outgoing", "3": "missed", "5": "rejected"}.get(
                            r.get("type", ""), r.get("type"))
                    w.writerow(r)
            out[name] = {"status": "ok", "count": len(rows)}
            if name == "contacts":
                out[name]["count"] = len({r.get("contact_id") for r in rows})
                self._vcf(rows)
        self.state["extras"] = out
        self.save(force=True)
        return out

    def _vcf(self, rows):
        people = {}
        for r in rows:
            p = people.setdefault(r.get("contact_id"), {"name": r.get("display_name", ""), "tel": [], "email": []})
            mt = r.get("mimetype", "")
            if mt.endswith("/phone_v2") and r.get("data1"):
                p["tel"].append(r["data1"])
            elif mt.endswith("/email_v2") and r.get("data1"):
                p["email"].append(r["data1"])
        with open(os.path.join(self.folder, "phone-data", "contacts.vcf"), "w", encoding="utf-8", newline="\r\n") as f:
            for p in people.values():
                f.write("BEGIN:VCARD\nVERSION:3.0\n")
                f.write(f"FN:{p['name']}\n")
                for t in p["tel"]:
                    f.write(f"TEL:{t}\n")
                for e in p["email"]:
                    f.write(f"EMAIL:{e}\n")
                f.write("END:VCARD\n")


def report(state):
    from .blockdev import human_size as hs
    d = state["device"]
    files = state["files"]
    ok = {k: v for k, v in files.items() if v["status"] == "ok"}
    failed = {k: v for k, v in files.items() if v["status"] == "failed"}
    lines = ["PHONE RECOVERY REPORT", "=" * 21, "",
             f"Made:      {time.strftime('%Y-%m-%d %H:%M')} by salvage",
             f"Phone:     {d.get('manufacturer', '')} {d.get('model', '')}".rstrip(),
             f"Android:   {d.get('android', '?')} (security patch {d.get('patch', '?')})"]
    if d.get("storage_used"):
        lines.append(f"Storage:   {hs(d['storage_used'])} used of {hs(d['storage_total'])}")
    lines += ["", "COPIED FROM PHONE STORAGE",
              f"  {len(ok):,} files, {hs(sum(v['size'] for v in ok.values()))}."]
    for cname, words, _ in CATEGORIES:
        n = [v for v in ok.values() if v["category"] == cname]
        if n:
            lines.append(f"    {words:<38} {len(n):>7,}  {hs(sum(v['size'] for v in n)):>9}")
    deleted = [k for k, v in ok.items() if v["category"] == "deleted"]
    if deleted:
        lines.append(f"  {len(deleted):,} recently deleted photos/videos were still in the phone's bin; they are in "
                     f"the 'recently-deleted' folder with their original names.")
    thumbs = [k for k in ok if "/.thumbnails/" in "/" + k]
    if thumbs:
        lines.append(f"  {len(thumbs):,} small previews (.thumbnails) were copied too; some can be of photos "
                     f"deleted long ago.")
    if failed:
        lines.append(f"  {len(failed):,} files could not be copied:")
        for k, v in list(failed.items())[:20]:
            lines.append(f"    /sdcard/{k}: {v['note']}")
        if len(failed) > 20:
            lines.append("    ... the rest are in phone.json")
    if state.get("denied"):
        lines.append(f"  Android kept adb out of {len(state['denied'])} folder(s) (apps' private data), e.g. "
                     f"{', '.join(state['denied'][:3])}.")
    ex = state.get("extras") or {}
    if ex:
        lines += ["", "CONTACTS, MESSAGES, CALLS"]
        words = {"contacts": "contacts", "messages": "text messages", "calls": "calls in the call log"}
        for k, v in ex.items():
            if v["status"] == "ok":
                lines.append(f"  {v['count']:,} {words[k]} saved in phone-data/{k}.csv"
                             + (" (and contacts.vcf)" if k == "contacts" else ""))
            else:
                lines.append(f"  {words[k].capitalize()}: this Android version does not let adb read them. "
                             f"Use the phone's own export or a Google account backup.")
    lines += ["", "WHAT CANNOT COME BACK",
              "  Phones encrypt their storage: photos, messages and chats deleted from the phone (and emptied",
              "  from its bin) cannot be undeleted by any software. App data such as WhatsApp chats lives in",
              "  the app's private storage; use the app's own backup (WhatsApp: Settings > Chats > Chat backup).",
              "", "WHAT NEXT",
              "  Run the same command again at any time: only new or changed files are copied."]
    return "\n".join(lines) + "\n"
