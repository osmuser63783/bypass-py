# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Libraries: what each GOL file holds, and opening them safely.

A library Bypass made (add-region, add-planet, load-area) has a metadata file next to it (`<name>.gol.json`)
saying where it came from: its Geofabrik region and outline, the planet, or the boxes loaded from the planet
bundle. For other GOLs the extent is worked out from the tiles (`tile_extent`), rounded to tiles, so a little
larger than the data.

GeoDesk gives the store already open for a path (the old file, after a swap) while anything still refers to it, and an
update on a copy or a load replaces the file (see regions.py). So each library is opened through a private hard link,
and opened again through a new link when the file has changed (`open_engine`).
"""

from __future__ import annotations

import itertools
import json
import os
import re
import subprocess
import threading

from shapely.geometry import box
from shapely.ops import unary_union
from shapely.strtree import STRtree

from osm_bypass.data import locks
from osm_bypass.engine.engine import Engine
from osm_bypass.licence import write_data_licence
from osm_bypass.engine.elements import shape_to_lonlat

META_SUFFIX = ".json"                   # luxembourg.gol -> luxembourg.gol.json
_LINKS = itertools.count(1)             # numbers the links each process opens libraries through
_OPENING = threading.Lock()             # open_engine: one at a time per process


def file_key(path: str):
    """Which file a path is: a swap (os.replace) changes the inode, an in-place change the time or size."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


def open_engine(path: str, tag: str) -> tuple[Engine, tuple | None]:
    """Open a library, and say which file was opened (`file_key`).

    GeoDesk caches a store per path, and opening the path again gives that store, the old file after a swap,
    for as long as anything still refers to it (a query in another thread, a feature kept in a cache); the store,
    its file and its lock go once the last reference does. So it opens a fresh hidden hard link
    (`.<name>.<tag>-<pid>-<n>.gol`), then removes the link: GeoDesk keeps the file it opened, and a process that
    dies leaves no link behind keeping an old version on disk. Windows refuses to remove a link that's open, so
    there the links left are swept away at the next open of any library in the folder (sweep_links). The engine's `path` is the library's own
    path, for its size, its place index and the commands its notes suggest; nothing reopens it by that path."""
    d, b = os.path.split(os.path.abspath(path))
    with _OPENING:                      # a link is never swept between its making and its opening
        if os.name == "nt":
            sweep_links(d)
        link = os.path.join(d, f".{b[:-4]}.{tag}-{os.getpid()}-{next(_LINKS)}.gol")
        try:
            os.link(path, link)
        except OSError:
            link = None                 # no hard links here: open directly (after an update, a restart)
        try:
            eng = Engine(link or path, library=path)
            key = file_key(link or path)
        finally:
            if link:
                try:
                    os.unlink(link)
                except OSError:
                    pass
    eng.path = path
    return eng, key


_LINK_NAME = re.compile(r"^\.(?P<stem>.+)\.[a-z]+-(?P<pid>\d+)-\d+\.gol$")


def sweep_links(folder: str) -> None:
    """Remove the hidden links open_engine left in a folder on Windows, where a file another handle has open can't
    be unlinked: each one left keeps its version of a library on disk. Every library's links go, not only those
    of the one being opened: a library renamed after its first load, merged into another or deleted is never
    opened under that name again, and its links stayed for good (the user's folder, 2026-11-27). A link still
    open fails to go and stays for a later sweep; a running process's other links are left alone (it may be about
    to open one)."""
    try:
        names = os.listdir(folder)
    except OSError:
        return
    for name in names:
        m = _LINK_NAME.match(name)
        if not m:
            continue
        pid = int(m["pid"])
        if pid != os.getpid() and locks.running(pid):
            continue
        try:
            os.unlink(os.path.join(folder, name))
        except OSError:
            pass


def library_label(path: str, meta: dict) -> str:
    """A library's name for people: its place's name (a region, or the place its first area showed), else its file's."""
    return meta.get("region_name") or os.path.basename(path).removesuffix(".gol")


def read_meta(gol_path: str) -> dict:
    try:
        with open(gol_path + META_SUFFIX, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def write_meta(gol_path: str, meta: dict) -> None:
    tmp = gol_path + META_SUFFIX + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    os.replace(tmp, gol_path + META_SUFFIX)
    write_data_licence(os.path.dirname(os.path.abspath(gol_path)))   # every new or updated library gets the notice


def gol_info(gol_tool: str | None, path: str) -> dict:
    """What `gol info` says about a GOL: revision and its time, tiles, tileset, whether it has way-node IDs, and
    whether it can be updated."""
    if not gol_tool:
        return {}
    try:
        out = subprocess.run([gol_tool, "info", path], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    info = {}
    m = re.search(r"^Revision:\s*(\d+)(?:\s*•\s*([0-9-]+ [0-9:]+))?", out, re.M)
    if m:
        info["revision"] = int(m.group(1))
        if m.group(2) and m.group(2) >= "2004":   # GOLs built from files without a timestamp show 1970
            info["data_time"] = m.group(2).replace(" ", "T") + "Z"
    m = re.search(r"^Tiles:\s*(\d+)", out, re.M)
    if m:
        info["tiles"] = int(m.group(1))
    m = re.search(r"^Tileset ID:\s*(\S+)", out, re.M)
    if m:
        info["tileset"] = m.group(1)
    m = re.search(r"^Updatable:\s*(.*)$", out, re.M)
    if m:
        info["waynode_ids"] = "without waynode" not in m.group(1)
        info["update_url"] = m.group(1).split("•", 1)[1].strip() if "•" in m.group(1) else None
        # "Yes" without a URL: built from a file with no replication info, so `gol update` can't find changes,
        # unless the library's .json names the stream to pass it (the planet GOL records none: planet.py)
        info["updatable"] = m.group(1).startswith("Yes") and bool(info["update_url"]
                                                                   or read_meta(path).get("updates_url"))
    return info


_COMPLETE_ZOOM = 8         # a partial GOL is complete where it holds loaded tiles of this zoom or deeper
_MIN_RELATIVE_DENSITY = 0.02


def _cell(t):
    b = t.bounds                                     # inclusive integers: +1 so neighbours touch
    return box(b.minx, b.miny, b.maxx + 1, b.maxy + 1)


def tile_extent(engine: Engine):
    """Where a GOL has data, in lon/lat.

    - Partial GOL (`gol load -b`): the area it holds completely, i.e. its coverage within loaded tiles of
      zoom 8 or deeper (the coarse tiles every load brings cover far more than the area loaded).
    - Full GOL: GeoDesk splits a tile into children only where data is dense, so each tile's own data
      covers its *remainder* (its area minus its children's). The extent is the union of the remainders
      that hold real data: at least 2% of the median data per area. That drops the near-empty coarse
      tiles every GOL has, and the coarse tiles of an extract cut along a line that hold only the far
      ends of ways crossing it (in one region a zoom-6 tile with 1.1 MB spread over 4,096 zoom-12 cells).
      Sparse parts inside the area (the Firth of Forth) stay, because their parent tile's remainder
      holds the surrounding land too. The result is rounded to tiles, so a little larger than the data.
    """
    tiles = [t for t in engine.w.tiles if t.size]
    if engine.coverage is not None:
        complete = unary_union([_cell(t) for t in tiles if t.zoom >= _COMPLETE_ZOOM])
        return shape_to_lonlat(engine.coverage[1].intersection(complete))
    cells = [_cell(t) for t in tiles]
    tree = STRtree(cells)
    rows = []
    for t, c in zip(tiles, cells):
        kids = [cells[i] for i in tree.query(c) if tiles[i].zoom > t.zoom and c.contains(cells[i].centroid)]
        rem = c.difference(unary_union(kids)) if kids else c
        if rem.area > 0:
            rows.append((rem, t.size / rem.area))
    if not rows:
        return None
    median = sorted(d for _, d in rows)[len(rows) // 2]
    return shape_to_lonlat(unary_union([rem for rem, d in rows if d >= _MIN_RELATIVE_DENSITY * median]))
