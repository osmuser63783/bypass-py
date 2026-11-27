# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Libraries filled from a bundle, by default Open Planet Data's planet bundle: any box anywhere, only the tiles
it needs (a city centre: 13 MB), with no build. The other source, Geofabrik regions (regions.py), suits a
region kept for a long time, since it follows daily diffs; this one suits a question about somewhere else.

- **Identification:** Open Planet Data asks that the traffic be identifiable, so its URL carries
  `?client=osm-bypass-<who>` (server, cli; the browser version sends web). GOL Tool keeps the query
  string on every request.
- **Updating:** bundles have no diffs. A partially loaded GOL can't take `gol update` (GOL Tool crashes on it)
  and each daily release is a new tileset whose tiles can't be mixed with the old ones. So a library records
  the boxes it was loaded with (in its .gol.json), and after a new release it is loaded again in full from
  them. Open Planet Data asks for that at most daily; `refresh` checks the release with one 64-byte read.
- Loads go into a copy that replaces the library only when complete, under the library's lock (regions.py),
  so a cancelled or failed load, or another process, never leaves a half-written library.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import os
import subprocess
import time
from urllib.parse import urlsplit

from osm_bypass.data import bundle as gob
from osm_bypass.data.library import read_meta, write_meta
from osm_bypass.data.locks import exclusive, lock_path
from osm_bypass.data.regions import RegionError, _clone, clean_loading_files, replace_library

PLANET_BUNDLE = "https://download.openplanetdata.com/osm/planet/gob/v1/planet-latest.osm.gob"
REFRESH_AFTER = 86400            # Open Planet Data releases daily (about 01:00 UTC) and asks not to reload more often
MAX_DELAY_HOURS = 23             # a release is replaced by the next a day later, so a longer delay would never load one
SOURCE = "bundle"                # the `source` a library's metadata records


def check_box(bbox) -> tuple[float, float, float, float]:
    """A box to load, as (south, west, north, east) floats; ValueError if it isn't one (four numbers, south below
    north and west of east, inside the world). The CLI, the API and the page say it in their own way."""
    try:
        s, w, n, e = (float(x) for x in bbox)
    except (TypeError, ValueError):
        raise ValueError(BOX_ERROR) from None
    if not (-90 <= s < n <= 90 and -180 <= w < e <= 180):
        raise ValueError(BOX_ERROR)
    return s, w, n, e


BOX_ERROR = "bbox must be south,west,north,east with south < north and west < east"


def bundle_url(client: str, url: str = PLANET_BUNDLE) -> str:
    """The bundle URL with `?client=osm-bypass-<client>` for Open Planet Data, who asked to tell its users apart."""
    if "openplanetdata.com" not in (urlsplit(url).hostname or "") or "client=" in url:
        return url
    return url + ("&" if "?" in url else "?") + f"client=osm-bypass-{client}"


def boxes(meta: dict) -> list:
    """The boxes (s, w, n, e) a bundle library was loaded with."""
    return [tuple(b) for b in meta.get("boxes", [])] if meta.get("source") == SOURCE else []


def plan(gol: str, info: gob.Bundle, bbox, merge=()) -> dict:
    """What loading a box into `gol` takes. `fresh`: the library is new, or from an older release, so every box is
    loaded again from this one into a new file; otherwise only the new box's missing tiles. `load` lists the boxes
    (s, w, n, e) to load. `merge`: the boxes of other libraries merged into this one, loaded with the new box."""
    meta = read_meta(gol) if os.path.exists(gol) else {}
    if os.path.exists(gol) and meta.get("source") != SOURCE:
        raise RegionError(f"Areas can't be added to {meta.get('region_name') or os.path.basename(gol)}. Load them "
                          "into a new library.")
    same = os.path.exists(gol) and meta.get("tileset") == info.guid
    kept = boxes(meta)
    new = []
    for b in [tuple(b) for b in merge] + ([tuple(bbox)] if bbox is not None else []):
        if b not in new:
            new.append(b)
        if b not in kept:
            kept.append(b)
    if same:
        return {"fresh": False, "load": new, "boxes": kept, **info.estimate(new, have=meta.get("tips", [])),
                "way_node_ids": meta.get("way_node_ids", info.way_node_ids)}
    return {"fresh": True, "load": kept, "boxes": kept, **info.estimate(kept), "way_node_ids": info.way_node_ids,
            "replaces_release": bool(meta.get("tileset")) and meta.get("source") == SOURCE}


def load_commands(gol_tool: str, target: str, url: str, load: list, way_node_ids: bool) -> list:
    """One `gol load` per box (it takes one -b), into `target`."""
    flags = ["-w"] if way_node_ids else []
    return [[gol_tool, "load", target, url, "-b", f"{w},{s},{e},{n}", "-Y"] + flags for s, w, n, e in load]


def record(gol: str, url: str, info: gob.Bundle, kept: list, way_node_ids: bool, name: str | None = None):
    """After a successful load: the release, the boxes and the tiles, for estimates and the next refresh."""
    meta = read_meta(gol)
    tips = set(meta.get("tips", [])) if meta.get("tileset") == info.guid else set()
    for b in kept:
        tips.update(info.tiles_for_box(*b))
    data_time = _dt.datetime.fromtimestamp(info.timestamp_ms / 1000, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    meta.update(source=SOURCE, bundle=url.split("?")[0], tileset=info.guid, revision=info.revision,
                data_time=data_time, way_node_ids=way_node_ids, boxes=[list(b) for b in kept], tips=sorted(tips),
                checked_epoch=time.time())
    meta.pop("wait_until_epoch", None)
    if name and not meta.get("region_name"):
        meta["region_name"] = name
    meta.setdefault("added", _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    write_meta(gol, meta)


def _run(cmd: list):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        lines = [l.strip(" -─") for l in (p.stdout + p.stderr).splitlines() if l.strip()]
        raise RegionError(f"gol load failed: {lines[-1] if lines else f'exit {p.returncode}'}")


class LoadUI:
    """Hooks for a load run by the server (its page's loads and reloads); these defaults are the command line's.
    - run(cmd): one `gol load`; raises RegionError if it fails (the server streams its progress into the page).
    - planned(p, gol, work): the plan (plan(): tiles, download_bytes, …) before anything is fetched, and the copy
      `work` that replaces `gol` when it's complete.
    - swap(work, gol): the complete copy replaces the library (a server closes it first, under its lock, since
      Windows won't replace a file that's open, and opens it again)."""

    def run(self, cmd):
        _run(cmd)

    def planned(self, p, gol, work):
        pass

    def swap(self, work, gol):
        replace_library(work, gol)


def load(gol: str, bbox, gol_tool: str, url: str, name: str | None = None, info: gob.Bundle | None = None,
         ui: LoadUI | None = None, merge=()) -> str:
    """Load a box into a library: creating it, or loading it again in full from a newer release (bbox None: only
    its own boxes). `merge`: other libraries whose areas go into it too (the caller deletes them afterwards). It
    works on a copy that replaces the library only when complete, holding the library's lock (and the merged
    ones'), so a cancelled or failed load, or another process, never leaves it half-written. `ui` (LoadUI): how
    GOL Tool runs and who hears of the plan and the swap. One-line result."""
    ui = ui or LoadUI()
    if not gol_tool:
        raise RegionError("GOL Tool (`gol`) not found.")
    info = info or gob.read_bundle(url)
    lib = os.path.basename(gol)[:-4]
    folder = os.path.dirname(os.path.abspath(gol))
    os.makedirs(folder, exist_ok=True)                  # `load-area --data new-folder`
    clean_loading_files(folder)                         # copies left by interrupted loads
    with contextlib.ExitStack() as held:
        for path in [gol, *merge]:
            stem = os.path.basename(path)[:-4]
            held.enter_context(exclusive(lock_path(os.path.dirname(os.path.abspath(path)), stem),
                                         f"{stem} is being loaded or updated by another process", RegionError))
        p = plan(gol, info, bbox, [b for m in merge for b in boxes(read_meta(m))])
        work = os.path.join(folder, f".{lib}.loading-{os.getpid()}.gol")
        ui.planned(p, gol, work)
        try:
            if os.path.exists(work):
                os.unlink(work)
            if not p["fresh"]:
                _clone(gol, work)
            for cmd in load_commands(gol_tool, work, url, p["load"], p["way_node_ids"]):
                ui.run(cmd)
            ui.swap(work, gol)
        finally:
            # A `gol load` with nothing new to load ("All tiles already loaded": an area inside tiles another one
            # brought) leaves an empty journal next to the copy; it would stay behind after the swap
            for left in (work, work + ".journal"):
                if os.path.exists(left):
                    os.unlink(left)
        record(gol, url, info, p["boxes"], p["way_node_ids"], name)
    n, mb = len(p["boxes"]), p["download_bytes"] / 1e6
    if p["fresh"] and p.get("replaces_release"):
        return f"Reloaded {n} area{'s' if n != 1 else ''} of {lib} from the new release ({mb:.0f} MB)."
    return (f"{lib}: loaded {p['tiles']} tiles ({mb:.0f} MB) from the bundle's release {info.revision}; "
            f"{n} area{'s' if n != 1 else ''} in all.")


def refresh_due(gol: str, now: float | None = None) -> bool:
    """A bundle library whose release was last checked over a day ago, or whose new release waited out its update
    delay (`wait_until_epoch`, set by `refresh`)."""
    meta = read_meta(gol)
    if meta.get("source") != SOURCE:
        return False
    now = now or time.time()
    if meta.get("wait_until_epoch"):
        return now >= meta["wait_until_epoch"]
    return now - meta.get("checked_epoch", 0) >= REFRESH_AFTER


def refresh(gol: str, gol_tool: str, client: str, ui: LoadUI | None = None) -> str:
    """After a new release, load every box of a bundle library again from it (through `ui`, LoadUI); otherwise just
    note the check."""
    meta = read_meta(gol)
    if meta.get("source") != SOURCE or not meta.get("boxes"):
        raise RegionError(f"{os.path.basename(gol)} wasn't loaded from a bundle.")
    url = bundle_url(client, meta.get("bundle", PLANET_BUNDLE))
    head = gob.read_header(url)
    lib = os.path.basename(gol)[:-4]
    if head["guid"] == meta.get("tileset"):
        meta["checked_epoch"] = time.time()
        meta.pop("wait_until_epoch", None)
        write_meta(gol, meta)
        return f"{lib} is up to date."
    delay = meta.get("update_delay_hours") or 0
    ready = head["timestamp_ms"] / 1000 + delay * 3600
    if delay and time.time() < ready:
        meta.update(checked_epoch=time.time(), wait_until_epoch=ready)
        write_meta(gol, meta)
        return (f"A new release of {lib} is waiting. It loads from {_utc(ready)} ({delay:g} h update "
                "delay).")
    return load(gol, None, gol_tool, url, ui=ui)


def _utc(epoch: float) -> str:
    return _dt.datetime.fromtimestamp(epoch, _dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
