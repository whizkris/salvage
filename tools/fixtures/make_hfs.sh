#!/bin/sh
# A real HFS+ image (a Mac-formatted drive) for salvage's tests.
# Docker Desktop's kernel has no HFS+ driver, so: mkfs.hfsplus makes the volume, populate.py and
# fragment.py record what to write, and a tiny Ubuntu kernel booted in QEMU replays it through its
# own hfsplus driver. Runs in ubuntu:24.04 (Debian dropped hfsprogs); writes to /out.
set -eu
sed -i 's/^Components: main restricted$/Components: main restricted universe/' /etc/apt/sources.list.d/ubuntu.sources
apt-get update -qq >/dev/null
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends hfsprogs python3 python3-pil \
    qemu-system-x86 linux-image-generic busybox-static cpio zstd kmod >/dev/null

truncate -s 40M /tmp/mac.img
mkfs.hfsplus -v "Mac Drive" /tmp/mac.img >/dev/null

mkdir -p /stage/fs /out
RECORD_OPS=/stage/ops.tsv python3 /work/populate.py /stage/fs /out/mac-hfsplus.json hfsplus hfsplus
RECORD_OPS=/stage/ops.tsv python3 /work/fragment.py /stage/fs /out/mac-hfsplus.json
python3 /work/ops_to_sh.py /stage/ops.tsv > /stage/ops.sh

# the guest: busybox, the hfsplus module (decompressed: busybox insmod cannot read .zst), the data
KVER=$(ls /lib/modules | head -1)
IR=/ir
mkdir -p $IR/bin $IR/proc $IR/sys $IR/dev $IR/mnt $IR/modules
cp /bin/busybox $IR/bin/busybox
cp -r /stage/blobs $IR/blobs
cp /stage/ops.sh $IR/ops.sh
i=0
# hfsplus converts names through the kernel's UTF-8 table, a separate module on Ubuntu
for dep in nls_utf8 $(modinfo -k "$KVER" -F depends hfsplus | tr ',' ' ') hfsplus; do
  f=$(modinfo -k "$KVER" -n "$dep")
  i=$((i + 1))
  case "$f" in *.zst) zstd -q -d "$f" -o "$IR/modules/$i-$dep.ko" ;; *) cp "$f" "$IR/modules/$i-$dep.ko" ;; esac
done
cat > $IR/init <<'EOF'
#!/bin/busybox sh
/bin/busybox --install -s /bin
mount -t proc proc /proc
mount -t sysfs sys /sys
mount -t devtmpfs dev /dev
for m in /modules/*.ko; do insmod "$m" || echo "GUEST: insmod failed: $m"; done
sleep 2
echo "GUEST: disks: $(ls /dev | grep -E '^(vd|sd|hd)' | tr '\n' ' ')"
echo "GUEST: filesystems: $(grep -c hfsplus /proc/filesystems) hfsplus"
DEV=/dev/vda
[ -e $DEV ] || DEV=/dev/sda
if ! mount -t hfsplus $DEV /mnt; then
  echo "GUEST: mount FAILED"; dmesg | tail -n 15 | sed 's/^/GUEST dmesg: /'; poweroff -f
fi
echo "GUEST: mounted $DEV"
sh /ops.sh && echo "GUEST: replay done"
sync
umount /mnt && echo "GUEST: unmounted cleanly"
poweroff -f
EOF
chmod +x $IR/init
(cd $IR && find . | cpio -o -H newc 2>/dev/null | gzip -1 > /tmp/ir.cpio.gz)

qemu-system-x86_64 -m 512 -nographic -no-reboot \
    -kernel "$(ls /boot/vmlinuz-* | head -1)" -initrd /tmp/ir.cpio.gz \
    -append "console=ttyS0 panic=-1 quiet" \
    -drive file=/tmp/mac.img,format=raw,if=virtio 2>&1 | grep -E "GUEST|hfsplus|error|Kernel panic" || true

cp /tmp/mac.img /out/mac-hfsplus.img
gzip -9 -f /out/mac-hfsplus.img
ls -la /out/mac-hfsplus*
