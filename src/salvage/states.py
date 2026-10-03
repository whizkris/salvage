"""Per-sector states shared by the optical map (one byte per sector) and the disk RangeMap."""
UNTRIED, GOOD, BAD, CHUNKFAIL, SKIP, GOOD_RAW = 0, 1, 2, 3, 4, 5
STATE_NAMES = {UNTRIED: "untried", GOOD: "good", BAD: "bad", CHUNKFAIL: "chunk-failed",
               SKIP: "skipped", GOOD_RAW: "good (raw)"}
UNSCANNED, UNREADABLE = 0xFFFF, 0xFFFE     # c2res.bin values (optical discs only)
