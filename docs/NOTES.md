# Method notes and gotchas

Measured on a TSSTcorp SN-S083F (slim USB DVD writer) with a damaged CD-R Video CD,
October 2026. Re-measure on other drives before trusting any number here.

## IOCTLs (all on a `GENERIC_READ` handle to `\.\E:`)

| Code | Name | Use |
|---|---|---|
| 0x90083 | FSCTL_ALLOW_EXTENDED_DASD_IO | read past what the filesystem claims |
| 0x90018 / 0x9001C | FSCTL_LOCK_VOLUME / UNLOCK | keep Explorer out while reading |
| 0x7405C | IOCTL_DISK_GET_LENGTH_INFO | size, when there is no TOC |
| 0x24058 | IOCTL_CDROM_GET_CONFIGURATION | current MMC profile (CD-R, DVD+R, ...) |
| 0x24054 | IOCTL_CDROM_READ_TOC_EX | tracks (format 0) and sessions (format 1) |
| 0x2403E | IOCTL_CDROM_RAW_READ | input `<qII` = (LBA*2048, count, mode) |

RAW_READ modes: 0 YellowMode2, 1 XAForm2 (2352 B), 2 CDDA (2352 B), 4 RawWithC2
(2352 + 296: 294 flag bytes MSB-first, one bit per data byte, then the block-error byte and a pad).
Per-call limits on this drive: 26-27 sectors XA, 24 with C2; more gives error 87.

## Behaviour that shaped the design

* Mode 2 form 2 sectors (Video CD video) have no ECC: the drive hands back corrupt data with no error.
  An imaging pass alone cannot tell good from bad; the C2 pass can.
* On this drive unflagged bytes never differed between reads, and every byte that differed was
  flagged. That is what makes "flag-free = certainly correct" safe.
* Byte-majority voting over plain re-reads barely helped: the same bytes fail every read.
* Seek ~20,000 sectors away between re-reads of one sector, or the drive answers from its buffer.
* `ReadFile` on a form 2 sector gives error 1 (wrong mode, not damage). RAW_READ in every mode fails on
  form 1 sectors (error 1 / 1117), so the filesystem track only reads cooked, and an exact BIN/CUE copy
  needs SCSI pass-through (not used yet).
* A truly unreadable sector costs 6.4 s (sometimes 12.8 s) and fails with error 23.
* IOCTL_CDROM_SET_SPEED is accepted, but this drive never went below 4x.
* A dry microfibre wipe changed nothing on pinhole damage (holes in the reflective layer are permanent).

## Never do this on a damaged disc

`Get-CimInstance Win32_CDROMDrive` (and anything else that touches WMI's CD-ROM class) runs a surface
test inside WmiPrvSE: it hung for minutes, logged a "bad block" event every 6 s, slowed every other
read about 50x, and survived killing the caller. `salvage drives` uses `GetDriveTypeW` instead.

## Open questions for the next real-drive session

* Does SCSI pass-through (READ CD 0xBE) work without administrator rights? It would give form 1 raw
  reads, subchannel data and exact BIN/CUE images.
* Merging reads from two different drives (a sector one drive cannot read, another sometimes can).
* UDF-only data DVDs (no ISO9660 bridge) need a UDF reader; the image is saved either way.

# Disks (hard disks, SSDs, USB sticks, cards)

## Windows calls (all on `\.\PhysicalDriveN`)

| Code | Name | Use | Admin? |
|---|---|---|---|
| 0x2D1400 | IOCTL_STORAGE_QUERY_PROPERTY | model, serial, bus (id 0), seek penalty = HDD vs SSD (id 7), TRIM (id 8) | no (handle opened with access 0) |
| 0x700A0 | IOCTL_DISK_GET_DRIVE_GEOMETRY_EX | bytes per sector, size | no |
| 0x560000 | IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS | which disk a drive letter lives on | no (on `\.\F:`) |
| 0x900C4 | FSCTL_SET_SPARSE | the copy takes no space for unread areas | n/a (our own file) |
| ReadFile | | the copy itself, sector-aligned offsets and sizes | **yes** (error 5 otherwise) |

Verified 4 Oct 2026 on the dev laptop without admin: listing found the SATA WD hard disk and the
NVMe SSD with correct sizes, sector size, bus and HDD/SSD kind; reading a disk returned error 5 as expected.
Not yet run elevated against a real failing disk.

## Behaviour that shaped the design

* One byte per sector does not scale (a 2 TB disk is 4 billion sectors), so disks use a run-length map
  (`rangemap.py`) saved as a GNU ddrescue mapfile.
* Adjacent failed 1 MiB reads merge into one run of "chunk failed" sectors; trimming works on each
  original 1 MiB piece, otherwise only the outer edges of the merged run get trimmed.
* Bad sectors on USB devices usually come back as error 1117 (I/O device error), on SATA as 23 (CRC).
  Both mean damage. "Not ready" style errors mean the device went away: wait, reopen, never mark bad.
* A WD SMR hard disk reports TRIM support, so "SSD" comes from the seek-penalty property, not TRIM.
* A FAT32 destination cannot hold a file over 4 GB: checked before starting.

## Open questions for the first real failing-disk run

* Read timeouts: how long does a bad sector take on a USB stick vs a SATA disk, and does the
  USB bridge reset (device vanishes) after a run of bad reads?
* Does a disk that drops off the bus come back under the same PhysicalDrive number?

# Files (Phase 2)

Checked 4 Oct 2026 against real images made by mkfs.vfat 4.2, mkfs.exfat (exfatprogs) and mkntfs
(ntfs-3g) inside Docker, filled by the Linux drivers: 20/20 files byte-exact on each of FAT32, exFAT and
NTFS, including 7 deleted files and a deleted folder per volume; 7-Zip 26.03 lists the same live files.
Carving on the raw images found every JPEG/PNG/PDF/ZIP byte-exact with no false finds, and
218 MB/s with 0 false finds on 512 MB of random data.

* FAT deleted long names: the 8-bit LFN checksum is satisfied by *some* first byte for almost any short
  name, so it only proves a match when that byte is the long name's first letter (short names are
  generated from the long name).
* FAT deleted folders: their chain is gone; read cluster by cluster while the data still looks like
  directory entries and the clusters are free.
* exFAT: entry-set checksums are verified only for live sets (a deleted set's type bytes changed, but
  are excluded anyway; torn live sets are skipped).
* NTFS: update-sequence stride is 512 bytes. Extension records (base reference set) donate their data
  runs to the base record. A deleted file whose parent record has a different sequence number goes
  to `/$orphans/`.
* Linux vfat did not reuse a freed gap for the next big file, so the "overwritten" fixture file is
  in fact intact; the test therefore asserts "wrong content implies flagged", not the reverse.

Not done: NTFS LZNT1 decompression, EFS, ext4/HFS+/APFS, FAT32/NTFS backup boot sectors when the
primary is wiped, $LogFile / USN journal, fragmented carving.

# Android phones (Phase 3)

Built 4 Oct 2026 against a simulated phone (fakephone.py); **not yet run on a real phone**.
adb found on this laptop at %LOCALAPPDATA%\Android\Sdk\platform-tools (v36.0.0).

What it relies on, to confirm on the first real phone:
* `find /sdcard/ -type f -exec stat -c '%s %Y %n' {} +` (toybox) lists every file with size and mtime in one call.
* `adb pull -a f1 f2 ... dir` copies many files per call (batches of 200 or ~24 KB of paths, one folder each);
  a failed batch is retried file by file, and names Windows refuses (`:` `?` ...) are pulled one at a time to
  a safe local name.
* `content query` for contacts and the call log works for the shell user on most phones; SMS is refused on
  recent Android (reported, not an error).
* Android 11+ MediaStore trash: hidden `.trashed-<expiry>-<name>` files beside the originals, kept 30 days.
* `md5sum` (toybox) for `--verify`.
* Android/data and Android/obb are usually closed to adb on Android 11+; listed as "kept out", not failures.
* A phone with a broken screen cannot approve USB debugging; an OTG mouse sometimes gets past the prompt.

# The window (salvage gui)

* Local HTTP server on 127.0.0.1 (random port), one page + JSON API, standard library only, no web fonts or
  CDNs. Every request needs the per-run key (query `k` or header `X-Salvage-Key`) and a 127.0.0.1/localhost
  Host header (blocks DNS rebinding). Only fixed actions run (rescue/files/phone with whitelisted options),
  sources must match a strict pattern, folders must be full `X:\...` paths, and map/report/open only work on
  folders this session started.
* Jobs are the ordinary CLI in a child process; Stop sends CTRL_BREAK, which the CLI turns into
  KeyboardInterrupt, so the usual `finally: save` paths run (exit 130).
* "Restart as administrator" uses ShellExecute runas. The elevated process does not inherit this process's
  environment, so it is started with `-c` and inserts the source folder into sys.path itself.
* Checked 4 Oct 2026 in headless Edge (DevTools protocol click-through): light and dark, 1100 px and
  500 px wide, pick → destination → rescue → automatic file extraction → report.

# salvage.exe (PyInstaller)

* `tools/exe/build-exe.ps1`: one-file, console build (the console shows the window's address and closes
  salvage when closed), icon drawn by `make_icon.py` from the same lifebuoy as the page, Windows version
  resource from `__version__`, gui.html and data/*.gz bundled, SHA-256 written beside it. Build venv
  defaults to %LOCALAPPDATA%\salvage-build\venv (PyInstaller 6.22.3, Pillow 12.3, Python 3.14.7).
* Double-click (no arguments) opens the window; any arguments behave as the command line.
* When frozen, jobs and "Restart as administrator" relaunch salvage.exe itself (`gui.self_command`).
* PyInstaller only bundles modules it can see imported: a dynamic `__import__("salvage.gui")` was missed
  even with --collect-submodules; it is now a plain import in `cmd_gui`.
* Verified 4 Oct 2026 from a folder with spaces: --version (0.7 s cold start), devices, rescue/files on
  sim:camera-card, sim:vcd, phone on sim:phone, the window over HTTP (child jobs run the exe), and Ctrl+Break
  on a running exe stops cleanly with exit 130 (the one-file bootloader passes it to the child).
* Unsigned: SmartScreen will warn on downloaded copies.

# Compression and wiped boot sectors (v0.7.0)

* NTFS compression checked 4 Oct 2026 on a real ntfs-3g volume (`-o compression`, folder marked with
  FILE_ATTRIBUTE_COMPRESSED via `setfattr -n system.ntfs_attrib_be -v 0x00000800`): 8/8 files byte-exact,
  incl. multi-unit text, incompressible data (stored units), mixed units, all-zero units, a resident file
  and a deleted compressed file. Unit = 2^(attr offset 34) clusters; a unit with a sparse tail holds LZNT1,
  a full unit is stored, an all-sparse unit is zeros. Back-reference split: start at 12 length bits and
  drop one per doubling of (position in the 4 KB chunk - 1) from 0x10.
* Backup boot sectors are trusted only when their own fields match where they were found: FAT32 BPB
  backup-sector field (offset 50), exFAT 12 << BytesPerSectorShift, NTFS total sectors x bytes per sector.
* Lost partition table: probe sector 63, then every 1 MiB (max 2^18 probes = first 256 GiB), sizing each
  find from its boot sector and skipping past it. A GPT disk with sector 0 wiped is read from LBA 1 (or the
  backup header at the end).

# ext2/3/4 (v0.8.0)

* Real fixtures from mkfs.ext4 (4 KB blocks, extents, 64-bit descriptors) and mkfs.ext2 (1 KB blocks, block
  maps; the 400 KB file uses double-indirect blocks), filled by the Linux driver: all 13 live files byte-exact
  on each.
* Finding on the real images: the Linux 6.x kernel in Docker Desktop zeroes a deleted directory entry's name
  (the previous entry's rec_len swallows it, and the bytes are blank), and ext wipes the inode's block list.
  So deleted ext files cannot be listed or followed; the slack-space name scan stays for older systems.
* Carving: on ext4 all 6 deleted photos/PDF/ZIP came back exact. On ext2 one photo (13.8 KB > 12 x 1 KB)
  carved with its indirect block inside it; such carved files are now flagged "probably damaged" instead of
  silently wrong. Skipping indirect blocks during carving (as PhotoRec does) is possible future work.

# HFS+ (v0.9.0)

* Fixture: Docker Desktop's kernel has no hfsplus driver and Debian dropped hfsprogs. So an ubuntu:24.04
  container runs mkfs.hfsplus, records populate.py/fragment.py's operations (RECORD_OPS), and boots
  Ubuntu's own kernel in QEMU (TCG) with busybox + nls_utf8 + hfsplus in an initramfs; the guest replays
  the operations through the real hfsplus driver and unmounts cleanly (tools/fixtures/make_hfs.sh).
  The guest prints its diagnostics; the first attempt failed with "hfsplus: unable to load nls for utf8".
* Result: 15/15 live files byte-exact; the two interleaved files have 15 and 14 extents (more than the 8
  in a catalog record), so the extents-overflow B-tree is exercised; 7-Zip 26.03 lists the same files
  (it keeps Mac's decomposed Unicode, salvage composes it).
* The fixture's deleted files cannot be carved: the hfsplus driver reused their freed blocks for the
  fragmented files written afterwards (checked: none of their bytes remain anywhere in the image, while
  the same check finds the live files). Carving itself is proven on the other filesystems.
* Not done: APFS, macOS decmpfs compression (reported, not decoded), HFS wrapper (classic HFS).

# APFS (v0.10.0)

* Fixture: no stock kernel writes APFS. tools/fixtures/make_apfs.sh builds apfsprogs (mkapfs, apfsck) and the
  out-of-tree linux-apfs-rw driver (its own Makefile, KERNELRELEASE=<guest kernel>; a plain kbuild fails on
  the generated version.h) in ubuntu:24.04, boots Ubuntu's kernel in QEMU with the driver, replays the
  recorded operations with `mount -o readwrite` (experimental write support), then runs apfsck: clean.
  7-Zip 26.03 lists the same 15 files (for APFS its -slt output has a Unix Mode, not a Folder field).
* Reader: newest valid NXSB from the checkpoint descriptor area (block 0 fallback scan when it is wiped),
  container omap → APSB → volume omap → virtual FS tree; Fletcher-64 on every node; inode xfields for the
  dstream size; hashed and plain dir-record keys; file extents keyed by the inode's private id.
* Results: 15/15 exact. The driver rewrites block 0 on unmount (xid 37 = newest checkpoint), so the
  checkpoint path is exercised by a test that wipes block 0. Deleted files are overwritten in this fixture
  (the driver reused their blocks; checked like HFS+), so APFS carving is untested here.
* Encryption is detected from APFS_FS_UNENCRYPTED; the test flips it and re-signs the block so the checksum
  stays valid.

# Photos stored in pieces (v0.11.0)

* jpeg.py: header parser, a baseline Huffman decoder used only as a validity check (DC/AC symbol limits,
  block overflow, padding, restart order), and a backtracking search over pieces on the cluster grid.
* Photos with restart markers (most camera photos): a byte scan checks the markers run 0..7 in order to the
  exact count the header implies, no decoding. A break is refined by decoding from the last piece's start
  (decoy data with the same marker phase otherwise hides the true break), cut points are cluster
  boundaries just before it (a marker's FF can be the last byte of a piece), continuations must show the
  right next marker inside their cluster (it can straddle the cut), and each join decodes one interval.
* Without restart markers, decoding alone is NOT enough: Huffman data resynchronises, and a stress run
  produced one WRONG rebuild (1 KB of a decoy photo with the same standard tables stood in for a 512-byte
  piece and still ended on the right block count). Fix: a brightness-continuity score (luminance DC of each
  block vs the block above) for the row across the join, compared with the new piece's next row; joins are
  rejected when far rougher and otherwise tried smoothest first. Zero runs of 512 bytes are breaks (zeros
  decode as valid codes with standard tables).
* Stress test (tools/fixtures/frag_stress.py, 108 layouts: 4 test photos, 2-4 pieces, random / zero /
  decoy-photo gaps, clusters 512 B, 4 KB, 16 KB, 32 KB): 98 exact, 10 reported broken, 0 wrong, 41 s. All 10
  broken are 512-byte clusters with ~1 KB pieces; every 4/16/32 KB layout was rebuilt exactly.
* Test photos: tools/fixtures/make_jpegs.py (Pillow, restart_marker_rows / _blocks) -> tests/fixtures/jpeg.

# PNG pieces and CI (v0.12.0)

* png.py: walk chunks checking CRC-32; the failing chunk holds the cut; cut points are cluster boundaries in
  it; a candidate continuation must complete the chunk with the right CRC and be followed by a plausible
  chunk header (or be IEND). Randomised check (40 layouts, 8 KB and 64 KB IDAT chunks, 4 KB / 32 KB clusters,
  random / zero / decoy-PNG gaps): 35 exact, 5 incomplete, 0 wrong, 1.3 s. All 5 incomplete have a piece
  smaller than a chunk (a chunk spread over 3+ pieces); proving those needs inflating the data and checking
  each row's filter byte (future work).
* Test PNGs from tools/fixtures/make_jpegs.py; "8 KB" ones are re-chunked like Android screenshots, Pillow
  itself writes 64 KB IDAT chunks.
* CI (.github/workflows/ci.yml): tests on Windows with Python 3.10 / 3.12 / 3.14, the JPEG stress test, an exe
  build + smoke test as an artifact. Running the suite on Python 3.11 locally found a 3.12-only f-string
  (multi-line expression) in diskinfo.py that broke every import on older Pythons.

# PNG pieces smaller than a chunk (v0.13.0)

* When no continuation can finish the failing chunk (a piece smaller than an IDAT chunk), png.py finds where
  decompressing the chained data first fails (zlib error or a row filter byte > 4, at 256-byte resolution),
  tries only the cluster boundaries just before it, and tests each continuation from a zlib decompressor
  snapshot (Decompress.copy()) at the cut: one cluster must inflate cleanly with valid row filter bytes. The
  chunk's CRC is still checked once it completes, so a wrong guess fails later and is backed out.
* A chunk can span several pieces: cut ranges are computed in chained (virtual) positions and mapped into the
  last piece (computing them from the first piece's absolute offsets was a bug: 3 layouts failed).
* tools/fixtures/png_stress.py (now in CI): 40/40 exact, 0 wrong, 0.7 s (was 35 exact, 5 incomplete).
* CI actions moved to checkout / setup-python / upload-artifact v7 (Node 20 deprecation warnings).

# First real-hardware test: SanDisk Cruzer Blade 123 GB USB stick (4 Oct 2026)

* Bug found: Workspace sized the sparse disk.img with Python's truncate(), which on Windows (the C runtime's
  _chsize) grows a file by WRITING ZEROS. On the 123 GB stick salvage sat at 100% CPU writing zeros (66 GB
  of them across two runs) before copying a single sector; the simulated disks were only megabytes. Fixed
  with winapi.set_size (SetFilePointerEx + SetEndOfFile): a 100 GB image is now created in 0.02 s and uses
  no space until sectors are read (new test TestBigImage).
* Then, as administrator: identify correct (MBR, one exFAT partition, serial read), 3-minute copy of 774 MB
  with 0 unreadable sectors, sparse image using only the copied space; `files` listed exactly what Windows
  shows (3 live files) and openwrt.bin came back byte-identical (SHA-256) with its original timestamp.
* A rename on exFAT leaves the old entry deleted with its clusters in use by the new name: it was reported
  "overwritten (may be garbage)". files.mark_renames now says "renamed or moved: the same data is still
  there as <path>" when a deleted entry has exactly a live file's size and extents.
* Speed: raw reads 4-6 MB/s at 1-16 MB per read, buffered or unbuffered; the stick (USB 2) is the limit, the
  1 MiB chunk is fine. A full 123 GB copy of this stick would take 6-9 hours.
* Elevated runs from the tool shell: Start-Process -Verb RunAs (cmd /c ... > log); the UAC prompt has to be approved at the desk.

# Real-hardware test 2: Lenovo K9 (L38043) running a Treble GSI, Android 10 (4 Oct 2026)

* adb listing (find + stat), multi-file `adb pull -a`, `--verify` MD5, contacts / SMS / call-log queries all worked:
  94 files, 403 MB, 32 s (~18 MB/s). Independent check: SHA-256 computed on the phone for all 94 files equals the
  copies, and every modified time matches. Android 10 let the shell user query SMS (0 rows on this phone).
* Finding: ro.product.manufacturer/model are empty and ro.product.system.* name the ROM ("Phh-Treble with GApps")
  on a GSI; the real name is in ro.vendor.product.* ("Lenovo" / "Lenovo L38043"). device_info now reads all
  props in one `getprop` and picks the first non-placeholder from standard → vendor → odm → system; the devices
  list and the window use the same name.
