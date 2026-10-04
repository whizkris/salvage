#!/bin/sh
# A real APFS image (a modern Mac drive) for salvage's tests.
# No stock kernel writes APFS, so: build mkfs.apfs/apfsck (apfsprogs) and the linux-apfs-rw driver
# against Ubuntu's kernel, boot that kernel in QEMU with the driver, replay populate.py's recorded
# operations through it, then check the result with apfsck. Runs in ubuntu:24.04; writes to /out.
set -eu
sed -i 's/^Components: main restricted$/Components: main restricted universe/' /etc/apt/sources.list.d/ubuntu.sources
apt-get update -qq >/dev/null
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends python3 python3-pil git ca-certificates \
    build-essential qemu-system-x86 linux-image-generic busybox-static cpio zstd kmod >/dev/null
KVER=$(ls /lib/modules | head -1)
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends "linux-headers-$KVER" >/dev/null

cd /tmp
git clone -q --depth 1 https://github.com/linux-apfs/apfsprogs.git
git clone -q --depth 1 https://github.com/linux-apfs/linux-apfs-rw.git
make -s -C apfsprogs/mkapfs 2>&1 | tail -n 5
make -s -C apfsprogs/apfsck 2>&1 | tail -n 5
# the driver's own Makefile generates version.h, then builds against the given kernel
make -s -C linux-apfs-rw KERNELRELEASE="$KVER" 2>&1 | grep -E "error|Error" | head -n 10
echo "built: $(ls apfsprogs/mkapfs/mkapfs apfsprogs/apfsck/apfsck linux-apfs-rw/apfs.ko)"

truncate -s 64M /tmp/mac.img
apfsprogs/mkapfs/mkapfs -L "Mac SSD" /tmp/mac.img

mkdir -p /stage/fs /out
RECORD_OPS=/stage/ops.tsv python3 /work/populate.py /stage/fs /out/mac-apfs.json apfs apfs
RECORD_OPS=/stage/ops.tsv python3 /work/fragment.py /stage/fs /out/mac-apfs.json
python3 /work/ops_to_sh.py /stage/ops.tsv > /stage/ops.sh

IR=/ir
mkdir -p $IR/bin $IR/proc $IR/sys $IR/dev $IR/mnt $IR/modules
cp /bin/busybox $IR/bin/busybox
cp -r /stage/blobs $IR/blobs
cp /stage/ops.sh $IR/ops.sh
i=0
for dep in $(modinfo -F depends /tmp/linux-apfs-rw/apfs.ko | tr ',' ' '); do
  f=$(modinfo -k "$KVER" -n "$dep")
  i=$((i + 1))
  case "$f" in *.zst) zstd -q -d "$f" -o "$IR/modules/$i-$dep.ko" ;; *) cp "$f" "$IR/modules/$i-$dep.ko" ;; esac
done
cp /tmp/linux-apfs-rw/apfs.ko "$IR/modules/99-apfs.ko"
cat > $IR/init <<'EOF'
#!/bin/busybox sh
/bin/busybox --install -s /bin
mount -t proc proc /proc
mount -t sysfs sys /sys
mount -t devtmpfs dev /dev
for m in /modules/*.ko; do insmod "$m" || echo "GUEST: insmod failed: $m"; done
sleep 2
if ! mount -t apfs -o readwrite /dev/vda /mnt; then
  echo "GUEST: mount FAILED"; dmesg | tail -n 15 | sed 's/^/GUEST dmesg: /'; poweroff -f
fi
echo "GUEST: mounted"
sh /ops.sh && echo "GUEST: replay done"
sync
umount /mnt && echo "GUEST: unmounted cleanly"
dmesg | grep -i apfs | tail -n 5 | sed 's/^/GUEST dmesg: /'
poweroff -f
EOF
chmod +x $IR/init
(cd $IR && find . | cpio -o -H newc 2>/dev/null | gzip -1 > /tmp/ir.cpio.gz)

qemu-system-x86_64 -m 768 -nographic -no-reboot \
    -kernel "$(ls /boot/vmlinuz-* | head -1)" -initrd /tmp/ir.cpio.gz \
    -append "console=ttyS0 panic=-1 quiet" \
    -drive file=/tmp/mac.img,format=raw,if=virtio 2>&1 | grep -E "GUEST|Kernel panic|BUG" || true

echo "apfsck: $(/tmp/apfsprogs/apfsck/apfsck /tmp/mac.img 2>&1 && echo clean)"
cp /tmp/mac.img /out/mac-apfs.img
gzip -9 -f /out/mac-apfs.img
ls -la /out/mac-apfs*
