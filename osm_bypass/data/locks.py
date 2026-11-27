# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""One process at a time per library: a lock file `.<name>.lock` beside it, holding the PID of the process that
writes the library (a load, an update, a region's add, the planet's download). A server and `bypass update` may
both run, and a second server may share the folder. A lock whose process is gone (killed, or Ctrl-C) is stale and
taken over. No imports from the rest of Bypass, so any module can use it."""

from __future__ import annotations

import contextlib
import os
import time

STALE_LOCK = 3 * 3600           # a lock with no PID in it yet: older than this, it was left by a dead process


def lock_path(folder: str, stem: str) -> str:
    """The lock of the library (or download) `stem` in `folder`."""
    return os.path.join(folder, f".{stem}.lock")


@contextlib.contextmanager
def exclusive(path: str, busy_message: str, error=RuntimeError):
    """Hold the lock at `path` meanwhile, taking over a stale one; if a running process holds it, raise
    `error(busy_message + "; try again later.")`."""
    if stale(path):
        try:
            os.unlink(path)
        except OSError:
            pass
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise error(busy_message + "; try again later.") from None
    try:
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        yield
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def held(path: str) -> bool:
    """Does a running process hold the lock at `path`?"""
    return os.path.exists(path) and not stale(path)


def stale(path: str) -> bool:
    """A lock left by a process that is gone: its PID isn't running. For a lock whose PID isn't written yet, the
    age rule (STALE_LOCK) instead."""
    try:
        with open(path) as f:
            pid = f.read().strip()
        age = time.time() - os.path.getmtime(path)
    except OSError:
        return False
    if pid.isdigit() and os.name in ("posix", "nt"):
        return not running(int(pid))
    return age > STALE_LOCK


def running(pid: int) -> bool:
    """Is the process `pid` running?"""
    if os.name == "nt":
        return _running_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:                    # someone else's process
        return True
    return True


def _running_windows(pid: int) -> bool:
    """On Windows os.kill(pid, 0) would send the process a Ctrl-C, so ask the system (OpenProcess, then
    GetExitCodeProcess)."""
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    h = k.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ctypes.get_last_error() == 5      # ERROR_ACCESS_DENIED: it exists, someone else's
    try:
        code = wintypes.DWORD()
        return bool(k.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259    # STILL_ACTIVE
    finally:
        k.CloseHandle(h)
