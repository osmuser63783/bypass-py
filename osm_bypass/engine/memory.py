# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""The process's own memory, for the cap on what one query may add (engine.check). It counts what the process
allocated, not the pages of the mapped GOL it touched: the system can drop those, and the resident size counts
them. None where it can't be read: then there is no cap."""

from __future__ import annotations

import ctypes
import os
import sys


def footprint() -> int | None:
    """Bytes: macOS's phys_footprint (Activity Monitor's "Memory"), Linux's RssAnon, Windows's private bytes."""
    try:
        if sys.platform == "darwin":
            return _darwin_footprint()
        if sys.platform.startswith("linux"):
            return _linux_anonymous()
        if sys.platform == "win32":
            return _windows_private()
    except (OSError, AttributeError, ValueError):
        pass
    return None


def physical_memory() -> int | None:
    """The machine's RAM in bytes."""
    try:
        if sys.platform == "win32":
            return _windows_physical()
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (OSError, AttributeError, ValueError):
        return None


class _RUsageInfoV0(ctypes.Structure):          # <sys/resource.h> rusage_info_v0
    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [(n, ctypes.c_uint64) for n in (
        "user_time", "system_time", "pkg_idle_wkups", "interrupt_wkups", "pageins", "wired_size", "resident_size",
        "phys_footprint", "proc_start_abstime", "proc_exit_abstime")]


_libproc = None


def _darwin_footprint() -> int | None:
    global _libproc
    if _libproc is None:
        _libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    info = _RUsageInfoV0()
    if _libproc.proc_pid_rusage(os.getpid(), 0, ctypes.byref(info)) != 0:     # RUSAGE_INFO_V0
        return None
    return info.phys_footprint


def _linux_anonymous() -> int | None:
    with open("/proc/self/status", encoding="ascii") as f:
        for line in f:
            if line.startswith("RssAnon:"):
                return int(line.split()[1]) * 1024                            # kB
    return None


class _ProcessMemoryCountersEx(ctypes.Structure):   # psapi.h PROCESS_MEMORY_COUNTERS_EX
    _fields_ = [("cb", ctypes.c_uint32), ("PageFaultCount", ctypes.c_uint32)] + [(n, ctypes.c_size_t) for n in (
        "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
        "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage",
        "PrivateUsage")]


def _windows_private() -> int | None:
    k = ctypes.windll.kernel32
    c = _ProcessMemoryCountersEx()
    c.cb = ctypes.sizeof(c)
    k.GetCurrentProcess.restype = ctypes.c_void_p
    if not k.K32GetProcessMemoryInfo(ctypes.c_void_p(k.GetCurrentProcess()), ctypes.byref(c), c.cb):
        return None
    return c.PrivateUsage


class _MemoryStatusEx(ctypes.Structure):           # sysinfoapi.h MEMORYSTATUSEX
    _fields_ = [("dwLength", ctypes.c_uint32), ("dwMemoryLoad", ctypes.c_uint32)] + [(n, ctypes.c_uint64) for n in (
        "ullTotalPhys", "ullAvailPhys", "ullTotalPageFile", "ullAvailPageFile", "ullTotalVirtual",
        "ullAvailVirtual", "ullAvailExtendedVirtual")]


def _windows_physical() -> int | None:
    s = _MemoryStatusEx()
    s.dwLength = ctypes.sizeof(s)
    return s.ullTotalPhys if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(s)) else None
