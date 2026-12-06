# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""GOL Tool, GeoDesk's command-line tool (https://github.com/clarisma/geodesk-gol), which builds, loads and updates
libraries. It comes with Bypass: the geodesk-gol package, a dependency, puts the `gol` program in the environment's
scripts folder, and Bypass finds it there through the package's record of its files, also where that folder isn't
on PATH (`uv tool install` puts only `bypass` there). GeoDesk builds it for Apple Silicon Macs, Linux on x86-64 and
ARM, and Windows on x64; elsewhere `--gol-tool` names one.
"""

from __future__ import annotations

import glob
import importlib.metadata
import os
import re
import shutil
import subprocess
import sys

ISSUES = "https://github.com/osmuser63783/bypass-py/issues"
NOT_INSTALLED = ("GOL Tool isn't installed. It comes with Bypass on Apple Silicon Macs, 64-bit Linux and Windows on "
                 "x64; elsewhere, pass its path with --gol-tool.")
_OPENSSL = re.compile(r"OPENSSL_(\d+\.\d+)")
_runs: dict = {}                      # program path -> its `--version` line, once it has run in this process


class GolToolError(Exception):
    pass


def _exe() -> str:
    return "gol.exe" if sys.platform == "win32" else "gol"


def _from_package() -> str | None:
    """The `gol` the geodesk-gol package installed, wherever its installer put scripts."""
    try:
        dist = importlib.metadata.distribution("geodesk-gol")
    except importlib.metadata.PackageNotFoundError:
        return None
    for f in dist.files or ():
        if f.name == _exe():
            path = os.path.abspath(str(f.locate()))
            if os.access(path, os.X_OK):
                return path
    return None


def find(explicit: str | None = None) -> str | None:
    """GOL Tool: --gol-tool, else the geodesk-gol package's, else `gol` on PATH, else a gol-*/ folder next to the
    package (a development checkout)."""
    if explicit:
        return explicit
    tool = _from_package() or shutil.which("gol")
    if tool:
        return tool
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # the checkout's root
    for cand in sorted(glob.glob(os.path.join(here, "gol-*", _exe())), reverse=True):
        if os.access(cand, os.X_OK):
            return cand
    return None


def require(explicit: str | None = None) -> str:
    """GOL Tool's path, checked to run here (check); GolToolError saying what to do if there's none."""
    tool = find(explicit)
    if tool is None:
        raise GolToolError(NOT_INSTALLED)
    check(tool)
    return tool


def check(tool: str) -> str:
    """Make sure GOL Tool starts here, before any download it would be needed for: run `gol --version` (once per
    program and process) and return its line. A build that can't run on this system (a Linux build needing a newer
    OpenSSL than the system's, say) raises GolToolError with one plain sentence."""
    if tool in _runs:
        return _runs[tool]
    try:
        r = subprocess.run([tool, "--version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GolToolError(f"GOL Tool can't run on this computer ({e}).") from e
    out = (r.stdout or "").strip()
    if r.returncode != 0 or not out:
        err = (r.stderr or "").strip()
        m = _OPENSSL.search(err)
        if m:
            raise GolToolError(f"GOL Tool can't run on this computer: it needs OpenSSL {m.group(1)} or later. "
                               f"See {ISSUES}/1.")
        raise GolToolError("GOL Tool can't run on this computer: "
                           + ((err.splitlines() or [f"exit code {r.returncode}"])[-1]) + ".")
    _runs[tool] = out.splitlines()[0]
    return _runs[tool]
