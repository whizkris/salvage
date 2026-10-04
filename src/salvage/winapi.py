"""Thin ctypes layer over the few kernel32 calls the tool needs.

Only GENERIC_READ handles are ever opened. Every IOCTL used here was proven on a
real drive during the October 2026 Video CD recovery; see docs/NOTES.md.
"""
import ctypes
import sys

GENERIC_READ = 0x80000000
SHARE_RW = 0x1 | 0x2
OPEN_EXISTING = 3

IOCTL_DISK_GET_LENGTH_INFO = 0x0007405C
FSCTL_ALLOW_EXTENDED_DASD_IO = 0x00090083
FSCTL_LOCK_VOLUME = 0x00090018
FSCTL_UNLOCK_VOLUME = 0x0009001C
IOCTL_CDROM_RAW_READ = 0x0002403E
IOCTL_CDROM_READ_TOC_EX = 0x00024054
IOCTL_CDROM_GET_CONFIGURATION = 0x00024058
IOCTL_STORAGE_QUERY_PROPERTY = 0x002D1400
IOCTL_DISK_GET_DRIVE_GEOMETRY_EX = 0x000700A0
IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS = 0x00560000
FSCTL_SET_SPARSE = 0x000900C4

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

ERROR_INVALID_FUNCTION = 1       # wrong read mode for this sector type, not damage
ERROR_CRC = 23                   # the classic "this sector is physically unreadable"
ERROR_INVALID_PARAMETER = 87     # usually: too many sectors in one call
ERROR_ACCESS_DENIED = 5          # whole disks need administrator rights
ERROR_FILE_NOT_FOUND = 2         # no such disk number
# drive vanished, not ready, or the disc was changed: wait and reopen, never mark sectors bad
DEVICE_ERRORS = {6, 15, 21, 55, 1110, 1112, 1167}

AVAILABLE = sys.platform == "win32"

if AVAILABLE:
    import ctypes.wintypes as wt

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p,
                                wt.DWORD, wt.DWORD, ctypes.c_void_p]
    k32.ReadFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.DWORD,
                             ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    k32.SetFilePointerEx.argtypes = [ctypes.c_void_p, ctypes.c_longlong,
                                     ctypes.POINTER(ctypes.c_longlong), wt.DWORD]
    k32.DeviceIoControl.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, wt.DWORD,
                                    ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD),
                                    ctypes.c_void_p]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.SetThreadExecutionState.argtypes = [wt.DWORD]
    k32.GetVolumePathNameW.argtypes = [wt.LPCWSTR, wt.LPWSTR, wt.DWORD]
    k32.SetEndOfFile.argtypes = [ctypes.c_void_p]
    k32.GetVolumeInformationW.argtypes = [wt.LPCWSTR, wt.LPWSTR, wt.DWORD, ctypes.c_void_p,
                                          ctypes.c_void_p, ctypes.c_void_p, wt.LPWSTR, wt.DWORD]
    INVALID_HANDLE = ctypes.c_void_p(-1).value


def _need():
    if not AVAILABLE:
        raise OSError("reading a physical drive needs Windows")


def open_read(path, access=GENERIC_READ):
    """Open a device read-only; returns (handle, 0) or (None, winerror).
    access=0 opens for queries only (size, model, extents), which needs no administrator rights."""
    _need()
    h = k32.CreateFileW(path, access, SHARE_RW, None, OPEN_EXISTING, 0, None)
    if h in (None, INVALID_HANDLE):
        return None, ctypes.get_last_error()
    return h, 0


def close(h):
    if h:
        k32.CloseHandle(h)


def ioctl(h, code, inbuf=None, outsize=0):
    """DeviceIoControl; returns (bytes, 0) or (None, winerror)."""
    ob = ctypes.create_string_buffer(max(outsize, 1))
    ret = wt.DWORD(0)
    ok = k32.DeviceIoControl(h, code, inbuf, len(inbuf) if inbuf else 0,
                             ob if outsize else None, outsize, ctypes.byref(ret), None)
    if not ok:
        return None, ctypes.get_last_error()
    return ob.raw[:ret.value], 0


def read_at(h, offset, size):
    """Plain ReadFile at a byte offset; returns (bytes, 0) or (None, winerror|-1 for short)."""
    buf = ctypes.create_string_buffer(size)
    got = wt.DWORD(0)
    if not k32.SetFilePointerEx(h, offset, None, 0):
        return None, ctypes.get_last_error()
    if not k32.ReadFile(h, buf, size, ctypes.byref(got), None):
        return None, ctypes.get_last_error()
    if got.value != size:
        return None, -1
    return buf.raw, 0


def optical_drives():
    """Drive letters Windows reports as CD/DVD/BD. Deliberately not WMI: Win32_CDROMDrive runs a
    surface test that hung for minutes on a damaged disc and slowed every read 50x."""
    if not AVAILABLE:
        return []
    mask = k32.GetLogicalDrives()
    out = []
    for i in range(26):
        if mask & (1 << i):
            letter = chr(65 + i)
            if k32.GetDriveTypeW(f"{letter}:\\") == 5:      # DRIVE_CDROM
                out.append(letter)
    return out


def drive_letters():
    """All drive letters in use, with Windows' drive type (2 removable, 3 fixed, 4 network, 5 CD)."""
    if not AVAILABLE:
        return []
    mask = k32.GetLogicalDrives()
    return [(chr(65 + i), k32.GetDriveTypeW(f"{chr(65 + i)}:\\")) for i in range(26) if mask & (1 << i)]


def volume_of(path):
    """Drive letter holding a path ('D'), or None for UNC paths and the like."""
    if not AVAILABLE:
        return None
    buf = ctypes.create_unicode_buffer(300)
    if not k32.GetVolumePathNameW(path, buf, 300):
        return None
    root = buf.value
    return root[0].upper() if len(root) >= 2 and root[1] == ":" else None


def fs_name(letter):
    """Filesystem of a drive letter ('NTFS', 'exFAT', 'FAT32', ...), or '' if unknown."""
    if not AVAILABLE or not letter:
        return ""
    name = ctypes.create_unicode_buffer(64)
    ok = k32.GetVolumeInformationW(f"{letter}:\\", None, 0, None, None, None, name, 64)
    return name.value if ok else ""


def set_sparse(fileobj):
    """Mark an open file sparse so unread areas of a disk image take no space."""
    if AVAILABLE:
        import msvcrt
        ioctl(msvcrt.get_osfhandle(fileobj.fileno()), FSCTL_SET_SPARSE)


def set_size(fileobj, size):
    """Make a file `size` bytes long without writing anything.

    Python's truncate() on Windows grows a file by writing zeros (the C runtime's _chsize), which for a
    123 GB USB stick meant writing 123 GB of zeros before the first sector was copied. SetEndOfFile only
    moves the end of the file: on a sparse file that is instant and takes no space."""
    if not AVAILABLE:
        fileobj.truncate(size)
        return
    import msvcrt
    fileobj.flush()
    h = msvcrt.get_osfhandle(fileobj.fileno())
    if not k32.SetFilePointerEx(h, size, None, 0) or not k32.SetEndOfFile(h):
        raise OSError(ctypes.get_last_error(), "could not set the size of the disk image")


def keep_awake(on=True):
    """Stop the machine sleeping during a long read (screen may still turn off)."""
    if AVAILABLE:
        k32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))
