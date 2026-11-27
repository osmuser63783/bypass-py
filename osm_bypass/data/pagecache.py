# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Carrying the page cache over to a library's next version before it's swapped in.

An update on a copy works on a clone of the library and replaces it when complete (regions._run_gol_update).
The clone shares the original's disk blocks but not its cached pages: the page cache belongs to a file
(measured on APFS: a clone of a fully cached GOL starts 0% cached). So after every swap, queries would read from disk
what they read from memory before: about 100 µs a page instead of under 1 µs, for random reads on a Mac's SSD.

`warm_like(old, new)` asks the system which pages of the old file are in memory (`mincore`) and reads the same
ranges of the new one. Tiles the update didn't change are at the same offsets in both, so the queries' working
set is cached before readers switch. Only on systems with `mincore` (macOS, Linux); elsewhere it does nothing.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import mmap
import os
import re

PAGE = mmap.PAGESIZE
READ_CHUNK = 8 << 20           # bytes per read while warming: large reads, a bounded buffer
_libc = None
_IN_MEMORY = bytes(b & 1 for b in range(256))


def _lib():
    global _libc
    if _libc is None:
        if os.name == "nt":
            _libc = False
        else:
            try:
                lib = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
                lib.mmap.restype = ctypes.c_void_p
                lib.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                     ctypes.c_int64]
                lib.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
                lib.mincore.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_char_p]
                _libc = lib
            except (OSError, AttributeError):
                _libc = False
    return _libc


def cached_runs(path: str) -> list[tuple[int, int]] | None:
    """(offset, length) of each run of the file's pages that is in memory; None where this can't be asked."""
    lib = _lib()
    if not lib:
        return None
    size = os.path.getsize(path)
    if size == 0:
        return []
    fd = os.open(path, os.O_RDONLY)
    try:
        addr = lib.mmap(None, size, mmap.PROT_READ, mmap.MAP_SHARED, fd, 0)
        if addr in (None, ctypes.c_void_p(-1).value):
            return None
        try:
            pages = (size + PAGE - 1) // PAGE
            vec = ctypes.create_string_buffer(pages)
            if lib.mincore(addr, size, vec) != 0:
                return None
            flags = vec.raw
        finally:
            lib.munmap(addr, size)
    finally:
        os.close(fd)
    resident = flags.translate(_IN_MEMORY)          # bit 0 of each page's flags: in memory
    return [(m.start() * PAGE, (m.end() - m.start()) * PAGE) for m in re.finditer(rb"\x01+", resident)]


def warm_like(old: str, new: str) -> int:
    """Read into memory the ranges of `new` that are cached of `old`; returns the bytes read (0 if unsupported)."""
    runs = cached_runs(old)
    if not runs:
        return 0
    size, done = os.path.getsize(new), 0
    fd = os.open(new, os.O_RDONLY)
    try:
        for offset, length in runs:
            end = min(offset + length, size)
            while offset < end:
                n = len(os.pread(fd, min(READ_CHUNK, end - offset), offset))
                if n == 0:
                    break
                offset += n
                done += n
    finally:
        os.close(fd)
    return done
