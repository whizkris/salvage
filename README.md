# salvage

Careful, resumable data recovery on Windows. One tool for a scratched CD, a dying hard
disk, a USB stick that stopped opening or a memory card the camera says is corrupt.

It started as the rescue of a scratched 2002 Video CD that Windows could not play: 99.7 % of
the footage came back, and the report said exactly which seconds were damaged and which were
gone. salvage keeps the same rules for every device:

1. **Read only.** The source is opened for reading and nothing else. It is never repaired,
   formatted or "fixed" in place.
2. **Copy first, recover from the copy.** Each failing read wears a dying device further, so the
   whole thing is copied once, easy areas first, and everything after that works on the copy.
3. **Stop and resume at any moment.** Progress is saved every 15 seconds. Unplug it, stop it
   or lose power, then run the same command again and it carries on. The overall time limit
   is 0 (unlimited) by default, so a run attempts the whole disc or disk; set one only to
   take the easy data first and stop.
4. **Say plainly what came back.** Every run ends with a `REPORT.txt`: what is certainly correct,
   what is damaged, what is gone, and where.

Pure Python standard library. Nothing to install, no drivers.

![The salvage window after copying a damaged USB stick: a map of the stick, green where it was read and red where it could not be](docs/window-map.png)

*A damaged USB stick, copied: every square is a part of the stick, red is what could not be read.
(This is the built-in practice device, so you can try it with no hardware.)*

![The report after a camera card: 13 files and 7 deleted files found, one photo with 512 bytes lost](docs/window-report.png)

*The report for a camera card: what came back, what was deleted and found again, and exactly which
photo is damaged.*

## What can come back

| Device | What salvage does | Honest limits |
|---|---|---|
| CD / DVD: Video CD, data, audio, DVD-Video | reads every sector it can, checks raw sectors with the drive's own per-byte error flags (C2), rebuilds `.mpg` / files / `.wav` / `.iso` | holes in the disc's reflective layer are permanent; copy-protected DVDs are not decrypted |
| Hard disk, USB stick, memory card | copies the whole disk sector for sector into `disk.img`, skipping past bad patches and coming back for them, then names every unreadable area and the partition it is in | a disk that clicks or grinds needs a clean-room lab, not software |
| Files on those disks: FAT, exFAT, NTFS, ext2/3/4, Mac HFS+ and APFS | every file the filesystem still lists, every **deleted** file whose entry survived (with its name and folder), then **carving** finds photos, videos and documents by content in the space left over | a deleted file whose space was reused is gone (salvage says which ones); carved files have no names, and a file stored in pieces carves badly |
| SSD | the same copy: damaged and failing areas are saved | on SSDs with TRIM, files deleted a while ago are erased by the drive itself and cannot come back. salvage says so instead of pretending |
| BitLocker / encrypted partitions | copied as they are | you need the recovery key to open them from the copy |
| Android phones | copies everything still reachable over USB, most precious first: recently deleted photos still in the phone's bin, the camera, screenshots, WhatsApp/Telegram/Signal media, documents, recordings, then the rest; contacts and call log (and texts where Android allows) | phones encrypt their storage: anything deleted and emptied from the bin cannot be undeleted by any software, and chats live in app-private storage (use the app's own backup) |

## Get it

**Windows, no Python needed:** download `salvage.exe` (about 13 MB) and double-click it. The window
opens in your browser. The exe is not code-signed yet, so Windows SmartScreen may say "Windows protected
your PC": choose *More info*, then *Run anyway*. Each release lists the file's SHA-256 so you can check
the download (`Get-FileHash salvage.exe`).

**With Python 3.10+:** `pip install .` in this folder, or run it in place with `python -m salvage`
from `src`.

**Build the exe yourself:** `powershell -File tools\exe\build-exe.ps1` makes its own build environment
with PyInstaller and Pillow, then writes `dist\salvage.exe` and its `.sha256`.

## Use

**The easy way:** `salvage gui` opens a window in your browser. Choose the device, choose where the
copy goes, and press Start. You watch a live map of the device fill in as it is read: green read,
red unreadable, grey not read yet. When it finishes you get the report and an *Open the folder*
button. Disks get their files pulled out automatically afterwards. *Stop safely* keeps everything
read so far, and starting again from the same folder carries on. The window runs on this computer
only; a one-time key in its address keeps other websites and users out. It has a *Restart as
administrator* button for disks, and practice devices (a camera card with deleted photos, a
scratched Video CD, a phone...) to try first.

**The command line**, for scripts and for people who like it:

```
salvage devices                                    what is plugged in: CD/DVD drives and disks
salvage identify E:                                what is on it (reads a few sectors, never writes)
salvage rescue E: D:\rescue\holiday-2002           copy it off; run again any time to continue
salvage files D:\rescue\holiday-2002               disks: live files, deleted files, then carving
salvage status D:\rescue\holiday-2002
salvage extract D:\rescue\holiday-2002             discs: rebuild files + report from the copy
```

**Opening the `.iso`:** a data CD/DVD rescue stores the disc once, as `disc.iso` in the
work folder itself (unreadable sectors are zeros in it) — there is no second copy in
`recovered\` — and the files themselves in `recovered\files`. To open
the image, double-click `disc.iso` in Windows, or right-click it and choose *Mount*: it
appears as a drive in *This PC*, and you right-click that drive and choose *Eject* when done.
If Windows will not mount it (the filesystem itself may be damaged), right-click it and open
it with 7-Zip (*7-Zip > Open archive*) instead, or just use `recovered\files`.

For a phone: turn on USB debugging (Settings > About phone > tap *Build number* 7 times, then
Developer options > USB debugging), plug it in, unlock it, tap *Allow*, then:

```
salvage phone D:\rescue\my-phone                 copy it off; run again any time to continue
salvage phone D:\rescue\my-phone --only deleted,camera --verify
```

It needs Google's adb (the free *SDK Platform-Tools* zip). salvage finds it on PATH, in the Android
SDK, or in `C:\platform-tools`.

`salvage files` also works on any disk image, including one made by another tool:
`salvage files old-card.img --out D:\recovered`. Add `--list` to see what would come back
without saving anything, or `--deleted-only` to skip files that are still there.

A source can be:

- a CD/DVD drive letter (`E:`)
- any other drive letter (`F:`), where salvage copies the **whole disk** that letter lives on, so other
  partitions, deleted files and free space come along too
- `disk2` or `\\.\PhysicalDrive2`, as listed by `salvage devices`
- an image file

Reading a whole disk needs Terminal opened **as administrator**. Listing devices and reading CDs
do not.

Without installing: `python -m salvage ...` from the `src` folder (or set `PYTHONPATH=src`).

Try it with no hardware at all, on simulated damaged devices with known damage:

```
salvage rescue sim:usb-stick D:\rescue\demo-usb      (also sim:ssd, sim:sd-card)
salvage rescue sim:vcd D:\rescue\demo-vcd            (also sim:data-cd, sim:audio-cd, sim:dvd)
```

### Before you start on a failing disk

- **Copy to a different disk.** salvage refuses a work folder on the disk being rescued, and checks
  there is room for the copy.
- **Don't let Windows "scan and fix" it,** and don't run chkdsk on it. Repairs write to the
  failing disk and can make things worse.
- If the disk clicks, grinds, or keeps disconnecting, every hour of reading costs more. The
  first pass takes the easy data first; stop it whenever you like and run it again to continue.

## How it reads

**Disks** (the same approach as GNU ddrescue, and the map is in ddrescue's format so `ddrescueview`
can draw it):

1. **Phase 1:** forward in 1 MiB reads. On an error, jump ahead (1 MiB, doubling up to 1 % of the
   disk) so one bad patch can't eat the time before the rest is safe.
2. **Phase 2:** go back for what phase 1 jumped over.
3. **Trim:** for each failed read, read inwards a sector at a time from both edges until the first
   error. This saves the good sectors beside a bad patch early.
4. **Phase 3:** sector by sector through what is left. If one unreadable sector takes over
   2 seconds to fail (`--bad-sector-seconds`, or the drop-down in the window, next to the
   overall time limit entry, where 0 minutes means unlimited), salvage probes
   ahead over the bad patch instead of wasting that time on every sector in it: a patch of
   any size costs a handful of slow failures, the good sectors at its far edge are still
   read, and the sectors given up on are counted in the report. `--bad-sector-seconds 0`
   tries every sector, however long each takes. One drive read cannot be cut short from
   software (the drive does its own retries), so the first slow failure still costs what
   the drive costs; it is the next thousand that are skipped quickly.
5. **Retry:** one more try at each bad sector. Weak sectors often read on a later try.
   `--retry-bad` also tries, one by one, the sectors phase 3 skipped.

**CDs and DVDs**: identify without mounting, image with the same skip-ahead phases, then check raw
sectors (Video CD video, audio) with the drive's C2 error flags. A flag-free read is certainly correct.
A damaged sector is rebuilt byte by byte from reads where that byte was not flagged. Drives without
C2 fall back to re-read and compare. Details and the hard-won gotchas: [docs/NOTES.md](docs/NOTES.md).

**Files** (`salvage files`), always from the copy:

- **FAT12/16/32:** follows each file's cluster chain. Deleted files keep their directory entry and
  first cluster. They are read as one piece from there, which is right for most files written in
  one go. An 8.3 name loses its first letter (`_MG_0003.JPG`); long names survive whole. A bad
  sector in the FAT is replaced from the backup copy.
- **exFAT:** deleted entries keep name, first cluster and length, and files written in one piece say
  so, so they come back exactly.
- **NTFS:** walks every record in the MFT instead of the folder indexes. That finds deleted files with
  their full path and cluster list until their record is reused. Windows-compressed files are
  decompressed (LZNT1), deleted ones too.
- **Wiped boot sector or partition table** (a failed format, a bad write): salvage uses the
  filesystem's own backup boot sector (FAT32 sector 6, exFAT sector 12, NTFS's last sector), reads a GPT
  whose first sector is gone, and finds partitions again by their boot sectors when the table is lost.
- **ext2 / ext3 / ext4** (Linux, Raspberry Pi, NAS): every live file, through ext4 extent trees or the
  older block maps. Linux wipes a deleted file's block list and, on current kernels, its name too, so
  deleted ext files come back only by carving. That works well on ext4; on ext2/3 a carved file longer
  than 12 blocks usually has a block-map block inside it, and salvage marks those copies as probably
  damaged.
- **Mac drives (HFS+ / Mac OS Extended):** every file through the catalog, including files in more
  than 8 pieces (the extents-overflow tree), with Mac names turned into the form Windows expects. Deleted
  Mac files leave the catalog, so they come back only by carving.
- **APFS** (every Mac since 2017, Mac-formatted SSDs): finds the newest checkpoint, follows the object
  maps to each volume's file tree, and checks every metadata block's checksum, so damage is reported, not
  trusted. A wiped first block is survived by using a checkpoint copy. Encrypted volumes (FileVault or
  an encrypted drive) need their password: salvage says so. Deleted files come back only by carving.
- **Overwritten?** Each deleted file's clusters are checked against the allocation map. If something
  now lives there, the file is saved anyway but flagged.
- **Carving:** JPEG, PNG, GIF, PDF, ZIP (and docx/xlsx/pptx/odt/apk), MP4/MOV/HEIC/3GP, WAV/AVI/WebP.
  Only sector-aligned starts count, each type's own structure says where it ends, and space already
  owned by recovered files is skipped.
- **Photos stored in pieces are put back together.** Every carved JPEG is checked: its restart markers
  must run in order to the end, and where needed its image data is decoded (nothing is drawn, it just has to
  be valid). A photo that breaks off is followed to where it continues, a cluster at a time, with each
  join proved by decoding and, without restart markers, by how well the picture's brightness lines up with
  the row above. Up to 4 pieces. A photo whose pieces cannot all be found is saved as far as it is its own,
  and marked; it is never filled in with something else. Progressive JPEGs are not checked.
- **PNG images stored in pieces too.** Every PNG chunk carries a checksum, so a join only counts when the
  chunk it completes has the right CRC-32 and is followed by a real chunk. When a piece is smaller than one
  of the image's data chunks, the join is checked by decompressing across it (every row of pixels must start
  with a valid filter byte), and the chunk's checksum still has to match where it ends.
- Every file whose bytes fall in unreadable sectors is saved with zeros there and listed in
  `files.csv` with the exact number of bytes lost.

## Roadmap

- [x] CDs and DVDs: Video CD, data, audio, DVD-Video
- [x] Whole disks: hard disks, SSDs, USB sticks, memory cards, image files
- [x] Files out of a disk copy: FAT / exFAT / NTFS, including deleted files
- [x] Carving: photos, videos and documents found by their contents when the filesystem is gone
- [x] NTFS-compressed files, backup boot sectors, lost partition tables
- [x] ext2 / ext3 / ext4
- [x] HFS+ (Mac OS Extended) and APFS
- [x] Photos (JPEG) and PNG images stored in pieces
- [ ] Encrypted APFS with a password, macOS-compressed files, EFS-encrypted NTFS files, other file types stored in pieces
- [x] Phones: copy everything still reachable off an Android phone (simulated so far; first real phone run pending)
- [x] A simple window on top for people who don't use a terminal (`salvage gui`)

## Tests

`python -m unittest discover -s tests` runs every engine against simulated devices that fail like
real ones (dead sectors, weak sectors that read on a later try, drives that vanish mid-run) and
compares every recovered byte with the truth.

The filesystem tests use **real** FAT32, exFAT and NTFS images in `tests/fixtures`. They were made by
the genuine Linux `mkfs` tools, filled with files, then had some files and a folder deleted.
`tools/fixtures/make-fixtures.ps1` rebuilds them in a throwaway Docker container. If 7-Zip is
installed, a test also checks salvage's file list against 7-Zip's.

## Licence

MIT. See [LICENSE](LICENSE).
