"""Write two files in alternating slices with a sync between each, so each ends up in many pieces
(more than the 8 extents an HFS+ catalog record holds, which forces the extents-overflow file)."""
import hashlib
import json
import os
import random
import sys

root, manifest = sys.argv[1:3]
rng = random.Random("fragments")
paths = {"Pieces/interleaved-a.bin": bytearray(), "Pieces/interleaved-b.bin": bytearray()}
os.makedirs(os.path.join(root, "Pieces"), exist_ok=True)
handles = {k: open(os.path.join(root, k), "wb") for k in paths}
OPS = os.environ.get("RECORD_OPS")
n = 1000
for i in range(14):
    for k, f in handles.items():
        chunk = rng.randbytes(9000)
        f.write(chunk)
        f.flush()
        os.fsync(f.fileno())
        paths[k] += chunk
        if OPS:
            n += 1
            with open(os.path.join(os.path.dirname(OPS), "blobs", str(n)), "wb") as b:
                b.write(chunk)
            with open(OPS, "a", encoding="utf-8") as o:
                o.write(f"append\t{k}\t{n}\nsync\n")
for f in handles.values():
    f.close()
os.sync()
with open(manifest) as f:
    m = json.load(f)
for k, data in paths.items():
    m["files"].append({"path": "/" + k, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                       "deleted": False, "overwritten": False})
m["files"].sort(key=lambda x: x["path"])
with open(manifest, "w") as f:
    json.dump(m, f, indent=1)
print("fragmented files written")
