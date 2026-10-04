"""Turn a recorded operations log (put / rm / rmdir / append / sync) into a busybox shell script
that replays it on /mnt inside the QEMU guest, where a real kernel driver does the writing."""
import sys


def q(path):
    return "'" + path.replace("'", "'\\''") + "'"


out = ["set -e"]
for line in open(sys.argv[1], encoding="utf-8"):
    parts = line.rstrip("\n").split("\t")
    op = parts[0]
    if op == "put":
        rel, blob = parts[1], parts[2]
        if "/" in rel:
            out.append(f"mkdir -p {q('/mnt/' + rel.rsplit('/', 1)[0])}")
        out.append(f"cat /blobs/{blob} > {q('/mnt/' + rel)}")
    elif op == "append":
        rel, blob = parts[1], parts[2]
        if "/" in rel:
            out.append(f"mkdir -p {q('/mnt/' + rel.rsplit('/', 1)[0])}")
        out.append(f"cat /blobs/{blob} >> {q('/mnt/' + rel)}")
    elif op == "rm":
        out.append(f"rm {q('/mnt/' + parts[1])}")
    elif op == "rmdir":
        out.append(f"rmdir {q('/mnt/' + parts[1])}")
    elif op == "sync":
        out.append("sync")
print("\n".join(out))
