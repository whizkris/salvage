"""Files in an NTFS folder marked compressed: some compress well, some do not, one is deleted."""
import hashlib
import json
import os
import random
import sys

root, manifest = sys.argv[1:3]
rng = random.Random("compressed")
files = {}


def put(rel, data):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    files[rel] = {"path": "/" + rel, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                  "deleted": False, "overwritten": False}


words = [w.encode() for w in "the quick brown fox jumps over a lazy dog while salvage reads every sector".split()]
text = b" ".join(rng.choice(words) for _ in range(120000))            # ~0.6 MB, compresses well
put("Compressed/report.txt", text)
put("Compressed/log-small.txt", b"line of a log file\n" * 300)        # inside one 64 KB unit
put("Compressed/random.bin", rng.randbytes(200000))                   # does not compress: stored as is
mixed = b"".join((rng.randbytes(30000) if i % 2 else b"A" * 40000) for i in range(6))
put("Compressed/mixed.bin", mixed)                                    # some units compressed, some not
put("Compressed/zeros-and-text.bin", bytes(150000) + b"tail text\n" * 500)   # sparse-like zeros
put("Compressed/tiny.txt", b"tiny\n")                                 # resident in the record
put("Compressed/deleted-notes.txt", b"these notes were deleted afterwards\n" * 2000)
put("Plain/uncompressed.txt", b"not in the compressed folder\n" * 1000)
os.sync()
os.remove(os.path.join(root, "Compressed/deleted-notes.txt"))
files["Compressed/deleted-notes.txt"]["deleted"] = True
os.sync()
with open(manifest, "w") as f:
    json.dump({"fs": "ntfs-compressed", "files": sorted(files.values(), key=lambda x: x["path"])}, f, indent=1)
print(f"ntfs-compressed: {len(files)} files")
