# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Where libraries live: one default folder for every command and the Python API, ~/.osm-bypass/libraries (next
to the GOL Tool Bypass installs into ~/.osm-bypass). `--data` (or `data=`) names another."""

from __future__ import annotations

import os
import shlex

DEFAULT_DATA = os.path.join(os.path.expanduser("~"), ".osm-bypass", "libraries")
DATA_HELP = "folder of libraries (default: ~/.osm-bypass/libraries)"


def data_folder(data: str | None = None) -> str:
    """The folder of libraries: `data`, or the default."""
    return os.path.abspath(data or DEFAULT_DATA)


def library_path(gol: str, data: str | None = None) -> str:
    """A library given as a .gol path, or by name in the data folder ("areas" is <data>/areas.gol)."""
    if gol.endswith(".gol") or os.sep in gol or os.path.exists(gol):
        return gol
    return os.path.join(data_folder(data), gol + ".gol")


_NEEDS_QUOTES_ON_WINDOWS = " &()[]{}^=;!'+,`~$@%"   # characters cmd.exe or PowerShell read specially


def shell_arg(text: str) -> str:
    """`text` as one argument in a command for people to paste: on Windows in double quotes when it needs any
    (cmd.exe doesn't take single quotes; PowerShell takes both), elsewhere as the POSIX shells quote it."""
    if os.name == "nt":
        return f'"{text}"' if any(c in text for c in _NEEDS_QUOTES_ON_WINDOWS) else text
    return shlex.quote(text)


def data_option(folder: str) -> str:
    """" --data <folder>" for a command, or nothing for the default folder."""
    if os.path.abspath(folder) == os.path.abspath(DEFAULT_DATA):
        return ""
    return " --data " + shell_arg(folder)
