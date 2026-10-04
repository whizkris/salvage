"""Fill a freshly made filesystem with known files, then delete some, and write a manifest.

Everything is generated from a seed: random-noise photos, a small PDF, a ZIP, text with long
and non-ASCII names, a fragmented file (written around a gap left by a deleted file), a deleted
folder, and a deleted file whose space is then reused (so it cannot come back intact).
"""
import hashlib
import io
import json
import os
import random
import sys
import zipfile

from PIL import Image

root, manifest, seed, fstype = sys.argv[1:5]
rng = random.Random(seed)
files = {}
OPS = os.environ.get("RECORD_OPS")      # replay log for filesystems this kernel cannot write (HFS+)
blob_n = [0]


def record(*parts):
    if OPS:
        with open(OPS, "a", encoding="utf-8") as f:
            f.write("\t".join(parts) + "\n")


def sync():
    os.sync()
    record("sync")


def put(rel, data):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    if OPS:
        blob_n[0] += 1
        blob = os.path.join(os.path.dirname(OPS), "blobs", str(blob_n[0]))
        os.makedirs(os.path.dirname(blob), exist_ok=True)
        with open(blob, "wb") as f:
            f.write(data)
        record("put", rel, str(blob_n[0]))
    files[rel] = {"path": "/" + rel, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                  "deleted": False, "overwritten": False}


def delete(rel):
    os.remove(os.path.join(root, rel))
    record("rm", rel)
    files[rel]["deleted"] = True


def jpeg(w, h, q=90):
    img = Image.frombytes("RGB", (w, h), rng.randbytes(w * h * 3))
    b = io.BytesIO()
    img.save(b, "JPEG", quality=q)
    return b.getvalue()


def png(w, h):
    img = Image.frombytes("RGB", (w, h), rng.randbytes(w * h * 3))
    b = io.BytesIO()
    img.save(b, "PNG")
    return b.getvalue()


def pdf(text):
    body = f"BT /F1 24 Tf 72 720 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length " + str(len(body)).encode() + b" >>\nstream\n" + body + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out = bytearray(b"%PDF-1.4\n")
    offs = []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for o in offs:
        out += f"{o:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def zipped(names):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        for n in names:
            z.writestr(n, rng.randbytes(3000).hex())
    return b.getvalue()


# photos (some deleted later)
for i in range(1, 9):
    put(f"DCIM/100CAMERA/IMG_{i:04d}.JPG", jpeg(96 + 8 * i, 64 + 4 * i))
put("DCIM/100CAMERA/PANORAMA.PNG", png(120, 40))
# documents, long and non-ASCII names, a tiny file (resident in an NTFS record)
put("Documents/report.pdf", pdf("Quarterly report"))
put("Documents/notes.txt", b"Shopping: rice, dal, chillies\r\n" * 40)
put("Documents/A rather long file name, with spaces and café.txt", rng.randbytes(5000))
put("Documents/tiny.txt", b"small enough to live inside the file record\n")
put("Documents/archive.zip", zipped(["a.txt", "b/c.txt"]))
# a folder that will be deleted as a whole
put("Trip/day1.jpg", jpeg(80, 60))
put("Trip/day2.jpg", jpeg(80, 60))
sync()
# gap-and-fill: delete a file, then write a big file that must wrap around the gap (fragmented)
put("filler/a.bin", rng.randbytes(60000))
put("filler/b.bin", rng.randbytes(60000))
put("filler/c.bin", rng.randbytes(60000))
sync()
delete("filler/b.bin")
files["filler/b.bin"]["overwritten"] = True       # its space is about to be reused
sync()
put("Video/clip.bin", rng.randbytes(400000))
sync()
# plain deletions whose space is NOT reused afterwards
for rel in ("DCIM/100CAMERA/IMG_0003.JPG", "DCIM/100CAMERA/IMG_0007.JPG", "Documents/report.pdf",
            "Documents/archive.zip", "Trip/day1.jpg", "Trip/day2.jpg"):
    delete(rel)
os.rmdir(os.path.join(root, "Trip"))
record("rmdir", "Trip")
sync()

with open(manifest, "w") as f:
    json.dump({"fs": fstype, "seed": seed, "files": sorted(files.values(), key=lambda x: x["path"])}, f, indent=1)
print(f"{fstype}: {len(files)} files, {sum(f['deleted'] for f in files.values())} deleted")
