# discrescue

Careful, resumable recovery of damaged CDs and DVDs on Windows. Pure Python
standard library: nothing to install, no drivers, no administrator rights.

It grew out of a real rescue of a scratched 2002 Video CD that Windows could not
play: 99.7 % of the footage came back, and the report said exactly which seconds
were damaged and which were gone.

## What it handles

| Disc | What you get |
|---|---|
| Video CD / Super Video CD | each video as `.mpg`, plus the other files |
| Data CD / DVD | every file (damaged ones saved with zeros where data was lost) + a mountable `disc.iso` |
| Audio CD | each track as `.wav` |
| DVD-Video | the `VIDEO_TS` files + `disc.iso` (home-made discs; copy-protected discs are not decrypted) |

Every run ends with `recovered/REPORT.txt` in plain language: what is certainly
correct, what will glitch, what is gone, in play time.

## Use

```
discrescue drives                              # which drive letter is the CD/DVD drive?
discrescue identify E:                         # what is on the disc (does not mount it)
discrescue rescue E: D:\rescue\holiday-2002    # read, check, extract; run again to continue
discrescue status D:\rescue\holiday-2002
discrescue extract D:\rescue\holiday-2002      # rebuild files + report, no drive needed
```

Without installing: `python -m discrescue ...` from the `src` folder (or set `PYTHONPATH=src`).
Try it with no disc at all: `discrescue rescue sim:vcd D:\rescue\demo` (also `sim:data-cd`,
`sim:audio-cd`, `sim:dvd`).

## How it reads a damaged disc

1. **Identify without mounting**: raw read-only handle, table of contents, disc profile, filesystem.
   Each track gets a read method: drive-corrected 2048-byte reads for data, raw 2352-byte reads for
   Video CD video and audio (those sectors have no error correction the computer can see).
2. **Image like ddrescue**: easy areas first, jump past scratches, come back for the rest, then sector by
   sector. A per-sector map is saved every 15 s, so a run can stop at any moment and resume.
3. **C2 check for raw sectors**: the drive flags every byte its own error correction could not fix. A
   flag-free read is certainly correct; a damaged sector is rebuilt byte by byte from reads where that
   byte was not flagged, moving the laser far away between reads so the drive cannot answer from its
   cache. Bytes flagged on every read are reported as lost. Drives without C2 fall back to re-read and
   compare.
4. **Extract and report**.

It only ever opens the drive for reading and locks the volume so Explorer and antivirus stay out of
the way. Details and the hard-won gotchas: [docs/NOTES.md](docs/NOTES.md).

## Tests

`python -m unittest discover -s tests` runs the whole pipeline against a simulated drive that
behaves like a real damaged one, and compares every recovered byte with the truth.
