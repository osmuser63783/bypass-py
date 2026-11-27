# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""A desktop shortcut that starts Bypass and opens its page (`bypass shortcut`): `bypass serve --open` in a
window of its own, which stops Bypass when it's closed.

- Windows: Bypass.lnk on the desktop (the real one, also when OneDrive moved it), made by Windows' own shell
  (WScript.Shell, through PowerShell).
- macOS: Bypass.command on the desktop, which Terminal runs when it's double-clicked; its icon is set and its
  extension hidden through AppKit (from JavaScript for Automation), else it shows as Bypass.command with the
  system's script icon.
- Linux: bypass.desktop in the applications menu (~/.local/share/applications) and a copy on the desktop, run in a
  terminal; GNOME is told the copy is trusted, else it asks once before launching it.

Each gets Bypass Web's icon (icons/, made from its icon.svg by osm-bypass's tools/make_icon.py).

Nothing is installed at install time (uv and pip run no code then): the user runs `bypass shortcut` once."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

NAME = "Bypass"
ICONS = Path(__file__).parent / "icons"


class ShortcutError(Exception):
    pass


def launcher() -> list[str]:
    """The command that runs Bypass here: the `bypass` program if it's on PATH or is what's running, else this
    Python with `-m osm_bypass` (which works from any install)."""
    found = shutil.which("bypass")
    if found:
        return [found]
    me = Path(sys.argv[0])
    if me.stem.lower() == "bypass" and me.exists():
        return [str(me.resolve())]
    return [sys.executable, "-m", "osm_bypass"]


def serve_args(data: str | None) -> list[str]:
    return ["serve", "--open"] + (["--data", os.path.abspath(data)] if data else [])


def create(data: str | None = None) -> list[str]:
    """Make the shortcut (`data`: the folder of libraries it serves, else the default one); returns what was made."""
    command = launcher() + serve_args(data)
    if os.name == "nt":
        return [_windows(command)]
    if sys.platform == "darwin":
        return [_macos(command)]
    return _linux(command)


def remove() -> list[str]:
    """Delete the shortcuts `create` makes; returns what was there."""
    if os.name == "nt":
        paths = [Path(_windows_desktop()) / f"{NAME}.lnk"]
    elif sys.platform == "darwin":
        paths = [Path.home() / "Desktop" / f"{NAME}.command"]
    else:
        paths = [_applications() / "bypass.desktop", _linux_desktop() / "bypass.desktop"]
    gone = []
    for p in paths:
        if p.exists():
            p.unlink()
            gone.append(str(p))
    return gone


# ---- Windows

_POWERSHELL_LNK = (
    "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:BYPASS_LNK); "
    "$s.TargetPath = $env:BYPASS_TARGET; $s.Arguments = $env:BYPASS_ARGS; "
    "$s.WorkingDirectory = $env:USERPROFILE; $s.IconLocation = $env:BYPASS_ICON; "
    "$s.Description = 'Bypass: Overpass queries on this computer'; $s.Save()")


def _powershell(script: str, env: dict | None = None) -> str:
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                           capture_output=True, text=True, env={**os.environ, **(env or {})}, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ShortcutError(f"PowerShell didn't run: {e}") from e
    if r.returncode != 0:
        raise ShortcutError("PowerShell couldn't make the shortcut: " + (r.stderr.strip().splitlines() or ["?"])[-1])
    return r.stdout.strip()


def _windows_desktop() -> str:
    """The desktop folder Windows shows (OneDrive may have moved it from %USERPROFILE%\\Desktop)."""
    return _powershell("[Environment]::GetFolderPath('Desktop')") or str(Path.home() / "Desktop")


def _windows(command: list[str]) -> str:
    lnk = str(Path(_windows_desktop()) / f"{NAME}.lnk")
    # values reach PowerShell as environment variables, so no path needs quoting inside the script
    _powershell(_POWERSHELL_LNK, {"BYPASS_LNK": lnk, "BYPASS_TARGET": command[0],
                                  "BYPASS_ARGS": subprocess.list2cmdline(command[1:]),
                                  "BYPASS_ICON": str(ICONS / "icon.ico")})
    return lnk


# ---- macOS

_SET_ICON = ('ObjC.import("AppKit"); function run(a) { const i = $.NSImage.alloc.initWithContentsOfFile(a[0]); '
             'const ok = $.NSWorkspace.sharedWorkspace.setIconForFileOptions(i, a[1], 0); '
             '$.NSFileManager.defaultManager.setAttributesOfItemAtPathError($({NSFileExtensionHidden: true}), a[1], '
             'null); return ok; }')                    # and Finder shows "Bypass", not "Bypass.command"


def _macos(command: list[str]) -> str:
    path = Path.home() / "Desktop" / f"{NAME}.command"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n# Starts Bypass and opens its page; close this window to stop it.\n"
                    f"exec {shlex.join(command)}\n", encoding="utf-8")
    path.chmod(0o755)
    try:
        subprocess.run(["osascript", "-l", "JavaScript", "-e", _SET_ICON, str(ICONS / "icon.icns"), str(path)],
                       capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        pass                                            # it still works, with the system's script icon
    return str(path)


# ---- Linux

def _applications() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "applications"


def _linux_desktop() -> Path:
    try:
        r = subprocess.run(["xdg-user-dir", "DESKTOP"], capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            return Path(r.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        pass
    return Path.home() / "Desktop"


def _desktop_exec(command: list[str]) -> str:
    """A command as a .desktop file's Exec line: arguments with spaces or specials in double quotes, with
    `"`, `` ` ``, `$` and `\\` escaped (the Desktop Entry Specification)."""
    def quote(a: str) -> str:
        if a and not any(c in a for c in ' \t\n"\'\\><~|&;$*?#()`'):
            return a
        return '"' + "".join("\\" + c if c in '"`$\\' else c for c in a) + '"'
    return " ".join(quote(a) for a in command)


def _linux(command: list[str]) -> list[str]:
    entry = ("[Desktop Entry]\nType=Application\nName=Bypass\nComment=Overpass queries on this computer\n"
             f"Exec={_desktop_exec(command)}\nIcon={ICONS / 'icon.png'}\nTerminal=true\nCategories=Science;Geography;\n")
    made = []
    for folder in (_applications(), _linux_desktop()):
        if folder == _linux_desktop() and not folder.is_dir():
            continue                                    # no desktop folder (a server, some desktops): the menu only
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "bypass.desktop"
        path.write_text(entry, encoding="utf-8")
        path.chmod(0o755)
        made.append(str(path))
    if len(made) > 1 and shutil.which("gio"):           # GNOME asks before launching an untrusted desktop file
        subprocess.run(["gio", "set", made[-1], "metadata::trusted", "true"], capture_output=True)
    return made
