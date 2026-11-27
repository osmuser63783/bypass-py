# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""GOL Tool, GeoDesk's command-line tool (https://github.com/clarisma/geodesk-gol), which builds and
updates libraries. `bypass get-gol-tool` fetches the release built for this computer, once, after the
user said yes, checks it against the SHA-256 GitHub publishes for it, and puts it in ~/.osm-bypass.

The version, file sizes and checksums are pinned here (read from GitHub's release API),
so installing needs no API call and a changed file is refused rather than run.
"""

from __future__ import annotations

import glob
import hashlib
import io
import os
import platform
import shutil
import stat
import sys
import urllib.request
import zipfile

from osm_bypass.data.agent import urlopen, user_agent
from osm_bypass.data.ask import confirm

VERSION = "2.5.3"
_BASE = f"https://github.com/clarisma/geodesk-gol/releases/download/v{VERSION}/"
# (system, machine) -> (file, bytes, sha256)
_BUILDS = {
    ("darwin", "arm64"): ("gol-2.5.3-macos.zip", 686298,
                          "e83383e4a3f00fa726af86b4897e249685a26cb1c072073ecab9af50c92a6d98"),
    ("linux", "x86_64"): ("gol-2.5.3-linux.zip", 906466,
                          "cbceffcf0c42cd75098895eb744abc379083c02ed0be538f5fe93534c32c04c8"),
    ("linux", "aarch64"): ("gol-2.5.3-linux-arm.zip", 795732,
                           "4bd3f1c185bda8ca903753e66af6ca63ac8c6b6477347a311644770b8dbad742"),
    ("windows", "amd64"): ("gol-2.5.3-win.zip", 672957,
                           "4cd7e79fb8eb8a118e868d7534b42dbd1d75106f5c59a73b41471d84e7aa04a0"),
}
_MACHINE = {"x86_64": "x86_64", "amd64": "x86_64", "arm64": "arm64", "aarch64": "aarch64"}
USER_AGENT = user_agent(f"one-off download of GOL Tool {VERSION}")


class GolToolError(Exception):
    pass


def home() -> str:
    """Where `get-gol-tool` puts GOL Tool: ~/.osm-bypass/gol-<version>/."""
    return os.path.join(os.path.expanduser("~"), ".osm-bypass", f"gol-{VERSION}")


def _exe() -> str:
    return "gol.exe" if sys.platform == "win32" else "gol"


def find(explicit: str | None = None) -> str | None:
    """GOL Tool: --gol-tool, else `gol` on PATH, else ~/.osm-bypass, else a gol-*/ folder next to the
    package (a development checkout)."""
    if explicit:
        return explicit
    on_path = shutil.which("gol")
    if on_path:
        return on_path
    mine = os.path.join(home(), _exe())
    if os.access(mine, os.X_OK):
        return mine
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # the checkout's root
    for cand in sorted(glob.glob(os.path.join(here, "gol-*", _exe())), reverse=True):
        if os.access(cand, os.X_OK):
            return cand
    return None


def build_for_this_computer() -> tuple[str, int, str]:
    system = "windows" if sys.platform == "win32" else sys.platform
    machine = platform.machine().lower()
    if system == "darwin" and machine == "x86_64":
        raise GolToolError(f"GOL Tool {VERSION}'s macOS build is for Apple Silicon only, and this Mac has an "
                           "Intel CPU. See https://github.com/clarisma/geodesk-gol for other ways to get it.")
    key = (system, _MACHINE.get(machine, machine))
    if system == "windows":
        key = ("windows", "amd64") if machine in ("amd64", "x86_64") else key
    if key not in _BUILDS:
        raise GolToolError(f"There is no GOL Tool {VERSION} build for {system} on {machine}. "
                           "See https://github.com/clarisma/geodesk-gol for the platforms it supports.")
    return _BUILDS[key]


def _elf_machine(data: bytes) -> int | None:
    """The CPU an ELF binary is for (0x3E x86-64, 0xB7 AArch64, 0x28 32-bit ARM), or None."""
    if data[:4] != b"\x7fELF" or len(data) < 20:
        return None
    return int.from_bytes(data[18:20], "little" if data[5] == 1 else "big")


def find_or_install(explicit: str | None = None, yes: bool = False, say=print) -> str:
    """GOL Tool's path: `explicit`, or found (find), or else downloaded once into home() (install, which says
    what it fetches and asks unless `yes`)."""
    tool = find(explicit)
    if tool is None:
        say("This needs GOL Tool, GeoDesk's command-line tool, which isn't installed yet.")
        tool = install(yes, say)
    return tool


def install(yes: bool = False, say=print) -> str:
    """Download, check and unpack GOL Tool into home(); returns the path of the program."""
    name, size, sha = build_for_this_computer()
    dest = home()
    target = os.path.join(dest, _exe())
    if os.access(target, os.X_OK):
        say(f"GOL Tool {VERSION} is already installed: {target}")
        return target
    what = (f"GOL Tool {VERSION} ({name}, {size / 1e6:.1f} MB) from GeoDesk's releases on GitHub, "
            f"into {dest}")
    say(f"Download {what}" + ("." if yes else ""))
    confirm(f"Download {what}", yes, GolToolError)
    req = urllib.request.Request(_BASE + name, headers={"User-Agent": USER_AGENT})
    try:
        with urlopen(req, timeout=60) as r:
            data = r.read(size + 1)
    except OSError as e:
        raise GolToolError(f"Couldn't download GOL Tool: {e}. Try again later.") from e
    if len(data) != size or hashlib.sha256(data).hexdigest() != sha:
        raise GolToolError(f"{name} failed its checksum and wasn't installed.")
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        member = next((m for m in z.namelist() if os.path.basename(m) == _exe()), None)
        if member is None:
            raise GolToolError(f"{name} has no {_exe()} in it; nothing was installed.")
        binary = z.read(member)
        extras = {os.path.basename(m): z.read(m) for m in z.namelist()
                  if os.path.basename(m) in ("LICENSE.txt", "README.txt")}
    want = {"x86_64": 0x3E, "aarch64": 0xB7}.get(platform.machine().lower())
    got = _elf_machine(binary)
    if sys.platform.startswith("linux") and want and got is not None and got != want:
        raise GolToolError(f"{name} is built for a different CPU (ELF machine {got:#x}) than this computer's "
                           f"{platform.machine()}; nothing was installed.")
    os.makedirs(dest, exist_ok=True)
    tmp = target + ".part"
    with open(tmp, "wb") as f:
        f.write(binary)
    os.chmod(tmp, os.stat(tmp).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    os.replace(tmp, target)
    for fname, content in extras.items():
        with open(os.path.join(dest, fname), "wb") as f:
            f.write(content)
    say(f"Installed GOL Tool {VERSION}: {target}")
    return target
