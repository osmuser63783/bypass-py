# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""The web UI's Geofabrik libraries: which regions cover a point, and adding or updating one as a
background job. Every download is started by a click in the page after it showed the size, so these
are the user's own requests, like `bypass add-region` in a terminal. Mixed into server.App, which has
the job machinery (`_start_job`, `job`) and the open library."""

from __future__ import annotations

import os
import shutil
import sys
import time

from osm_bypass.data import bundle_areas, geofabrik, goltool, pagecache, planet, regions
from osm_bypass.data.folders import data_option
from osm_bypass.data.library import gol_info, library_label, read_meta
from osm_bypass.server.plan import library_extent
from osm_bypass.data.updates import update_one

REGIONS_SHOWN = 6                      # Geofabrik regions offered for a point, smallest first


class Cancelled(Exception):
    """The page's Cancel stopped a load or a reload (GOL Tool was stopped; the library is as it was)."""


class PageUpdateUI(regions.UpdateUI):
    """An update's GOL Tool progress into the page and the server's terminal, and the open library reopened after
    each day's swap (which frees the old file's space then, not after the last day)."""
    streams = True

    def __init__(self, app, job, name):
        self.app, self.job, self.name = app, job, name

    def run(self, cmd):
        start = len(self.job["log"])
        code = self.app._run_tool(cmd, self.job)
        lines = [ln for ln in self.job["log"][start:] if "%" not in ln]       # without the progress bar
        return code, "\n".join(lines)

    def step(self, text):
        self.job.update(step=text, pct=None)
        print(f"{self.name}: updating, {text}", file=sys.stderr, flush=True)

    def swapped(self, path):
        self.app._reopen_if_open(path)


class PageLoadUI(bundle_areas.LoadUI):
    """A load or a reload from the page (bundle_areas.load): GOL Tool's progress, the plan's tiles and size from the
    start (without a pseudo-terminal, on Windows, GOL Tool's own lines may only come when it exits), Cancel until
    the copy is complete, and the swap under the server's lock, closing and reopening the library if it's open."""

    def __init__(self, app, job):
        self.app, self.job = app, job

    def run(self, cmd):
        code = self.app._run_tool(cmd, self.job)
        if self.job.get("cancel"):
            raise Cancelled
        if code != 0:
            raise regions.RegionError(self.app._tool_error(self.job, code))

    def planned(self, p, gol, work):
        self.job.update(tiles_total=p["tiles"], download_bytes=p["download_bytes"], can_stop=True, write_path=work,
                        bytes_before=0 if p["fresh"] or not os.path.exists(gol) else os.path.getsize(gol))
        if self.job.get("reload"):
            self.job["line"] = "Reloading areas from the new release"

    def swap(self, work, gol):
        # GOL Tool said 100 % and Done.; the swap and the reopen take a few seconds more: no percentage meanwhile,
        # so the bar doesn't look stuck at 100 %
        self.job.update(can_stop=False, pct=None, line="Opening the library")
        if os.path.exists(gol):
            pagecache.warm_like(gol, work)  # the queries' cached pages, before they switch
        with self.app.lock:                 # queries wait only for the swap
            is_open = os.path.abspath(gol) == os.path.abspath(self.app.gol)
            if is_open:
                self.app._close()
            regions.replace_library(work, gol)
            if is_open:
                self.app._reopen()


INSIDE_SHARE = 0.99       # of a smaller region's outline inside a new region: the new one contains it


class RegionsMixin:
    """Engine-side helpers for the Libraries panel (needs App's data_dir, gol, lock, job, _start_job)."""

    _sizes: dict                        # region id -> download bytes (one HEAD per region per process)
    _index = None                       # Geofabrik's region index, loaded on first use

    def _region_index(self) -> geofabrik.RegionIndex:
        if self._index is None:
            self._index = geofabrik.RegionIndex.load(os.path.join(self.data_dir, ".cache"))
        return self._index

    def _region_size(self, region) -> int | None:
        if not hasattr(self, "_sizes"):
            self._sizes = {}
        if region.id not in self._sizes:
            self._sizes[region.id] = geofabrik.remote_size(region.pbf_url)
        return self._sizes[region.id]

    def _region_rows(self, hits, unknown_size_too_big: bool = False) -> list:
        """The page's rows for regions: sizes of the download, the library and the free space it needs, whether
        it's here already, or left to a terminal (only a region of unknown size, if `unknown_size_too_big`: the Run
        dialog offers known sizes). There's no size limit: a region's download continues after a stop
        (regions.pending_adds), and the dialog says the size and the space it needs before anything starts."""
        have = {p[:-4] for p in os.listdir(self.data_dir) if p.endswith(".gol")}
        out = []
        for r in hits:
            size = self._region_size(r)
            out.append({"id": r.id, "name": r.name, "bytes": size, "have": r.file_stem in have,
                        "gol_bytes": int(size * regions.GOL_PER_PBF) if size else None, "file": r.file_stem + ".gol",
                        "need_bytes": int(size * regions.FREE_SPACE_FACTOR) if size else None,
                        "too_big": not size and unknown_size_too_big,
                        "command": self._add_command(r)})
        return out

    def regions_near(self, lat: float, lon: float) -> dict:
        """The regions containing the point (Geofabrik's, or --region-index's), smallest first, with download sizes;
        with regions off (`--no-regions`), none and no request for the index: the page then hides the choice."""
        if not getattr(self, "geofabrik", False):
            return {"ok": True, "geofabrik": False, "regions": [], "gol_tool": bool(self.gol_tool),
                    "planet": self._planet_offer()}
        try:
            hits = self._region_index().covering(lat, lon, lat, lon)[:REGIONS_SHOWN]
        except OSError as e:
            return {"ok": False, "error": f"Couldn't get {geofabrik.source_name()}'s region list: {e}"}
        out = self._region_rows(hits)
        return {"ok": True, "geofabrik": True, "regions": out, "gol_tool": bool(self.gol_tool),
                "source": geofabrik.source_name(), "guidance": geofabrik.GUIDANCE_URL if geofabrik.is_geofabrik() else None,
                "planet": self._planet_offer(),
                "gol_tool_size": goltool.build_for_this_computer()[1] if not self.gol_tool else None}

    _planet_size = None                  # the planet's size: one HEAD request per server process (_planet_offer)

    def _planet_offer(self) -> dict:
        """The entire planet (planet.py): its size and the command."""
        if self._planet_size is None:
            self._planet_size = planet.remote_size("server")
        return {"bytes": self._planet_size, "have": os.path.exists(os.path.join(self.data_dir, planet.LIBRARY)),
                "free_bytes": shutil.disk_usage(self.data_dir).free,
                "need_bytes": int(self._planet_size * planet.FREE_SPACE_FACTOR) if self._planet_size else None,
                "command": self._add_planet_command()}

    def _add_planet_command(self) -> str:
        return f"bypass add-planet{data_option(self.data_dir)}"

    def _add_command(self, region) -> str:
        return f"bypass add-region {region.id}{data_option(self.data_dir)}{geofabrik.index_option()}"

    # ---- add a region (download once, build an updatable library)
    def start_add_region(self, region_id: str) -> dict:
        if not getattr(self, "geofabrik", False):
            return {"ok": False, "error": "Regions aren't available on this server."}
        try:
            region = regions.resolve_region(self._region_index(), region_id)
        except (OSError, regions.RegionError) as e:
            return {"ok": False, "error": str(e)}
        return self._start_job("add-region", self._add_region, (region,), region=region.name,
                               write_path=None, line="Starting…")

    def _add_region(self, region):
        job = self.job

        def progress(done, total):
            if job.get("cancel"):                  # the page's Pause: the part stays for Continue (pending_adds)
                raise geofabrik.DownloadStopped
            if total and done >= total:            # the download is complete: the build shows no percentage, so the
                job["pct"] = None                  # bar moves without one rather than sit at 100 %
                job["line"] = "Building the library. This can take several minutes."
                job["can_stop"] = False            # the build can't be stopped from the page
            else:
                job["pct"] = round(100 * done / total, 1) if total else None
                job["line"] = f"Downloading from {geofabrik.source_name()}"
                job["can_stop"] = True
        try:
            if not self.gol_tool:
                job["line"] = "Downloading GOL Tool from GitHub"
                self.gol_tool = goltool.install(yes=True, say=lambda *_: None)   # the click was the yes
            path = regions.add_region(region.id, self.data_dir, self.gol_tool, yes=True,   # the click was the yes,
                                      index=self._region_index(), progress=progress,    # after the page showed
                                      say=lambda *_: None)                              # size and licence
            job.update(added=os.path.basename(path), covered=self._areas_inside(path),
                       result=f"Added {region.name} ({os.path.getsize(path) / 1e6:.0f} MB).")
        except geofabrik.DownloadStopped:
            job["cancelled"] = True
        except (regions.RegionError, goltool.GolToolError, OSError) as e:
            job["error"] = str(e)
        finally:
            job.update(running=False, seconds=round(time.time() - job["started"], 1))

    def stopped(self) -> list:
        """The downloads that stopped before they finished, for Map data: region adds (regions.pending_adds) and the
        planet's (planet.stopped_download, with the command that continues it in a terminal)."""
        out = regions.pending_adds(self.data_dir)
        p = planet.stopped_download(self.data_dir)
        if p:
            out.append(dict(p, bytes=self._planet_size, command=self._add_planet_command()))
        return out

    def discard_pending(self, stem: str) -> dict:
        """Delete what a stopped region add or planet download left (stopped): the page's Discard."""
        if stem == "planet" and planet.stopped_download(self.data_dir):
            planet.discard_download(self.data_dir)
            return {"ok": True}
        if any(p["stem"] == stem for p in regions.pending_adds(self.data_dir)):
            regions.discard_pending(self.data_dir, stem)
            return {"ok": True}
        return {"ok": False, "error": "Nothing to discard."}

    def _areas_inside(self, region_path: str) -> list:
        """The libraries a region just added makes unnecessary: areas from the bundle that lie wholly inside it, and
        smaller regions it contains (Niederbayern once Bayern is there). The page offers to delete them, since the
        new region holds the same data. Nothing is deleted here. A smaller region counts as contained when nearly all
        of its outline is inside (INSIDE_SHARE): two outlines of the same border are drawn separately."""
        region = library_extent(read_meta(region_path))
        if region is None:
            return []
        out = []
        for name in sorted(os.listdir(self.data_dir)):
            path = os.path.join(self.data_dir, name)
            if not name.endswith(".gol") or name.startswith(".") or path == region_path:
                continue
            meta = read_meta(path)
            source = meta.get("source")
            ext = library_extent(meta) if source in (bundle_areas.SOURCE, "geofabrik") else None
            if ext is None or ext.is_empty:
                continue
            try:
                inside = region.covers(ext) if source == bundle_areas.SOURCE else \
                    ext.area > 0 and region.intersection(ext).area >= INSIDE_SHARE * ext.area
            except Exception:              # an outline shapely can't work with: not offered
                inside = False
            if inside:
                out.append({"name": name, "label": library_label(path, meta), "bytes": os.path.getsize(path),
                            "open": path == self.gol, "kind": "area" if source == bundle_areas.SOURCE else "region"})
        return out

    # ---- update a library from its replication server (Geofabrik's daily diffs)
    def start_update(self, name: str) -> dict:
        """Geofabrik regions follow their daily diffs, the planet planet.osm.org's; bundle libraries are loaded again
        after a new release. The job says whether it runs in place (regions.update_mode) and whether that closes
        the open library meanwhile (`closes`)."""
        try:
            path = self._safe_path(name)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        if not os.path.exists(path):
            return {"ok": False, "error": f"No library {name}."}
        reload = read_meta(path).get("source") == bundle_areas.SOURCE      # areas: loaded again after a release
        in_place = self._updates_in_place(path)
        return self._start_job("update", self._update, (path,), library=os.path.basename(path), write_path=None,
                               line="Checking for a new release" if reload else "Getting the latest changes",
                               in_place=in_place, reload=reload,
                               closes=in_place and os.path.abspath(path) == os.path.abspath(self.gol))

    @staticmethod
    def _updates_in_place(path) -> bool:
        """Does an update of this library run in place (regions.update_mode)? Never a reload of areas, which works
        on a copy."""
        return read_meta(path).get("source") != bundle_areas.SOURCE and regions.update_mode(path) == "in place"

    def _update(self, path):
        """The update job: diffs for a region or the planet, a reload for areas (start_update). An update in place
        of the open library closes it first; the open library is opened again at the end, also after a failure."""
        job = self.job
        name = os.path.basename(path)[:-4]
        try:
            if job.get("closes"):               # in place: GeoDesk lets go of its lock with the last reader, so
                with self.lock:                 # close it; until it reopens, run() answers that it's being updated
                    self._close()
                    print(f"{name}: updating in place; queries can't run until it's done.", file=sys.stderr,
                          flush=True)
            job["result"] = update_one(path, self.gol_tool, "server", force=True,   # the click asks for a check now
                                       in_place=job.get("in_place"), ui=PageUpdateUI(self, job, name),
                                       load_ui=PageLoadUI(self, job))
            print(job["result"], file=sys.stderr, flush=True)
        except Cancelled:
            job["cancelled"] = True
        except (regions.RegionError, OSError) as e:
            job["error"] = str(e)
        finally:
            try:
                self._reopen_if_open(path)      # swapped, changed in place or closed for it: open the file now
            finally:
                job.update(running=False, seconds=round(time.time() - job["started"], 1))

    # ---- what the page shows about a library
    def library_meta(self, path: str) -> dict:
        """Region name, data date and whether it updates, from the library's metadata and `gol info`
        (cached until the file changes: `gol info` is a subprocess)."""
        if not hasattr(self, "_meta_cache"):
            self._meta_cache = {}
        st = os.stat(path)
        key = (st.st_mtime, st.st_size)
        hit = self._meta_cache.get(path)
        if hit and hit[0] == key:
            return hit[1]
        meta, info = read_meta(path), gol_info(self.gol_tool, path)
        from_bundle = meta.get("source") == bundle_areas.SOURCE
        d = {"region": meta.get("region_name"), "source": meta.get("source"), "source_name": meta.get("source_name"),
             "data_time": meta.get("data_time") if from_bundle else info.get("data_time") or meta.get("data_time"),
             "updatable": bool(info.get("updatable")), "outline": meta.get("outline")}
        if from_bundle:                     # reloaded after a new release instead of updated with diffs
            d["areas"] = [list(b) for b in bundle_areas.boxes(meta)]
        self._meta_cache[path] = (key, d)
        return d

