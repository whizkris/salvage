#!/bin/sh
# Builds real filesystem images with real mkfs tools, for salvage's tests.
# Runs inside a privileged Linux container (see make-fixtures.ps1); writes to /out.
#   card-fat32.img   FAT32 on the whole device (no partition table), like many SD cards
#   card-exfat.img   exFAT on the whole device, like SDXC cards
#   disk-mbr.img     MBR disk: partition 1 FAT32, partition 2 NTFS
# Each gets <name>.json: every file written, its SHA-256, and whether it was deleted afterwards.
set -eu
apt-get update -qq >/dev/null
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq dosfstools exfatprogs ntfs-3g fdisk util-linux attr e2fsprogs >/dev/null
pip install -q pillow >/dev/null 2>&1

mkdir -p /out /mnt/fs
cd /work

populate() {   # $1 = mount point, $2 = manifest path, $3 = seed, $4 = fs type
  python3 /work/populate.py "$1" "$2" "$3" "$4"
}

# ---- FAT32 card -------------------------------------------------------------
truncate -s 40M /out/card-fat32.img
mkfs.vfat -F 32 -n HOLIDAY -s 1 /out/card-fat32.img >/dev/null
mount -o loop,utf8 /out/card-fat32.img /mnt/fs
populate /mnt/fs /out/card-fat32.json fat32 vfat
umount /mnt/fs

# ---- exFAT card -------------------------------------------------------------
truncate -s 24M /out/card-exfat.img
mkfs.exfat -L CAMERA /out/card-exfat.img >/dev/null
mount -o loop /out/card-exfat.img /mnt/fs
populate /mnt/fs /out/card-exfat.json exfat exfat
umount /mnt/fs

# ---- MBR disk: FAT32 + NTFS ---------------------------------------------------
truncate -s 96M /out/disk-mbr.img
printf 'label: dos\nstart=2048, size=81920, type=c\nstart=86016, type=7\n' | sfdisk -q /out/disk-mbr.img
# Docker Desktop's VM does not create partition nodes, so give each partition its own loop device
P1=$(losetup -f --show --offset $((2048*512)) --sizelimit $((81920*512)) /out/disk-mbr.img)
P2=$(losetup -f --show --offset $((86016*512)) /out/disk-mbr.img)
mkfs.vfat -F 32 -n PHOTOS -s 1 "$P1" >/dev/null
mkntfs -q -f -L DATA -c 4096 -p 86016 -H 255 -S 63 "$P2"
mount -o utf8 "$P1" /mnt/fs
populate /mnt/fs /out/disk-mbr-p1.json mbrfat vfat
umount /mnt/fs
mount -t ntfs-3g "$P2" /mnt/fs
populate /mnt/fs /out/disk-mbr-p2.json ntfs ntfs
umount /mnt/fs
losetup -d "$P1" "$P2"

# ---- NTFS with a compressed folder (Windows "compress contents to save disk space") ----
truncate -s 24M /out/ntfs-compressed.img
mkntfs -q -F -f -L PACKED -c 4096 /out/ntfs-compressed.img
mount -t ntfs-3g -o loop,compression /out/ntfs-compressed.img /mnt/fs
mkdir /mnt/fs/Compressed
setfattr -n system.ntfs_attrib_be -v 0x00000800 /mnt/fs/Compressed
python3 /work/populate_compressed.py /mnt/fs /out/ntfs-compressed.json
umount /mnt/fs

# ---- ext4 (a Raspberry Pi / Linux data card) and ext2 (old-style block maps) -------------
truncate -s 32M /out/card-ext4.img
mkfs.ext4 -q -F -L PI-DATA -b 4096 /out/card-ext4.img
mount -o loop /out/card-ext4.img /mnt/fs
populate /mnt/fs /out/card-ext4.json ext4 ext4
umount /mnt/fs
truncate -s 16M /out/old-ext2.img
mkfs.ext2 -q -F -L OLDDISK -b 1024 /out/old-ext2.img
mount -o loop /out/old-ext2.img /mnt/fs
populate /mnt/fs /out/old-ext2.json ext2 ext2
umount /mnt/fs

cd /out
for f in *.img; do gzip -9 -f "$f"; done
ls -la /out
