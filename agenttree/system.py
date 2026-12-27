"""Console output, shared file access and process checks."""
import json
import os
import sys

WINDOWS = os.name == "nt"

if WINDOWS:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    GENERIC_READ = 0x80000000
    SHARE_READ_WRITE_DELETE = 0x7
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x80
    INVALID_HANDLE = ctypes.c_void_p(-1).value
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]


def say(text):
    # sys.stdout is None under pythonw.
    if sys.stdout:
        print(text, flush=True)


def open_shared(path):
    """Open a file for reading without stopping other programs from renaming or deleting it."""
    if not WINDOWS:
        return open(path, "rb")
    handle = kernel32.CreateFileW(
        path,
        GENERIC_READ,
        SHARE_READ_WRITE_DELETE,
        None,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle is None or handle == INVALID_HANDLE:
        raise OSError(ctypes.get_last_error(), "cannot open", path)
    return os.fdopen(msvcrt.open_osfhandle(handle, os.O_RDONLY), "rb")


def read_json(path):
    try:
        with open_shared(path) as file:
            return json.loads(file.read())
    except (OSError, ValueError):
        return None


def process_alive(pid, started):
    """Check that a process is running and, where possible, that its pid was not reused."""
    started = str(started or "")
    if WINDOWS:
        return _alive_on_windows(pid, started)
    if os.path.isdir("/proc/self"):
        return _alive_on_linux(pid, started)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _alive_on_windows(pid, started):
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        exit_code = wintypes.DWORD()
        if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            if exit_code.value != STILL_ACTIVE:
                return False
        if not started.isdigit():
            return True
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        times = [ctypes.byref(value) for value in (created, exited, kernel, user)]
        if not kernel32.GetProcessTimes(handle, *times):
            return True
        # Both values count 100-nanosecond ticks. Allow one second of difference.
        actual = (created.dwHighDateTime << 32) | created.dwLowDateTime
        return abs(actual - int(started)) < 10_000_000
    finally:
        kernel32.CloseHandle(handle)


def _alive_on_linux(pid, started):
    try:
        with open(f"/proc/{pid}/stat") as file:
            start_ticks = file.read().rsplit(")", 1)[1].split()[19]
        with open(f"/proc/{pid}/cmdline", "rb") as file:
            command = file.read()
    except (OSError, IndexError):
        return False
    return start_ticks == started or b"claude" in command
