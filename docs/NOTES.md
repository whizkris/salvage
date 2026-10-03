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
read about 50x, and survived killing the caller. `discrescue drives` uses `GetDriveTypeW` instead.

## Open questions for the next real-drive session

* Does SCSI pass-through (READ CD 0xBE) work without administrator rights? It would give form 1 raw
  reads, subchannel data and exact BIN/CUE images.
* Merging reads from two different drives (a sector one drive cannot read, another sometimes can).
* UDF-only data DVDs (no ISO9660 bridge) need a UDF reader; the image is saved either way.
