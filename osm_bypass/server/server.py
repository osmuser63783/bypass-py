# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Local HTTP server: an Overpass-compatible API plus the Bypass web UI.

    bypass serve --gol region.gol [--port 8765]

Endpoints
- `/api/interpreter` (GET or POST, `data=<query>`, or the query as the raw POST body): Overpass
  API behaviour, so OSMnx, scripts and Overpass Turbo/Ultra can use it by changing the server URL.
  Without an `[out:]` setting the answer is XML, as on overpass-api.de. Optional `bbox=s,w,n,e` and
  `center=lat,lon` parameters expand Overpass Turbo's {{bbox}}/{{center}}.
- `/api/status`, `/api/timestamp`: Overpass-style status lines.
- `/api/licence`: the data's licence (© OpenStreetMap contributors, ODbL) and where the open library came
  from (source, download URL, data date), for anyone using this server from elsewhere (ODbL 4.6).
- `/`: the web UI. `/bypass/run` (POST JSON) and `/bypass/info` serve it; `/bypass/stop` (POST)
  stops the running query (Engine.stop); `/bypass/tags` and `/bypass/place` give the Wizard key and
  value counts and the place name for the map view.
- With a bundle (`serve --data` uses Open Planet Data's planet bundle by default; `--bundle <url-or-file>`,
  `--no-bundle`): `/bypass/estimate?bbox=s,w,n,e` says what "Just this area" would fetch (tiles, download
  and disk size, from the bundle's own tile table, bundle.py) before anything is downloaded;
  `/bypass/load` (POST `{"bbox": [s, w, n, e]}`, `{"cancel": true}`; GET for progress) runs `gol load` in
  the background into a temporary file (a copy of the library, cloned where the file system can, or a new file)
  that replaces the library
  only when complete, so cancelling, a crash or a stopped server leave it unchanged. An area goes into a
  library from the bundle that holds an area near it, else into a new library named after the place
  (bundle_areas.py); other libraries with an area near it are merged into it and then deleted; after a new
  release every area of the library is loaded again.
- `/bypass/data` (GET; POST `{"action": "open"|"delete"|"update"|"discard", "name": …}` or
  `{"action": "add-region", "region": <Geofabrik ID>}`): the libraries (GOL files) in the folder of `--gol`,
  with region, data date and whether they update, the region adds that stopped before they finished (added
  again, they continue; `discard` deletes what they left), and free disk space. Add and update (Geofabrik diffs; for a
  bundle library, reloading after a release; for the planet, planet.osm.org's diffs) run as a background job,
  followed like a load at `/bypass/load`. An update runs on a copy where that costs nothing that matters, else in
  place (regions.update_mode); an in-place update of the open library closes it meanwhile, and queries get an
  error saying so.
- `/bypass/regions?lat=…&lon=…`: the Geofabrik regions containing a point, smallest first, with sizes, and
  the entire planet (its size and the `bypass add-planet` command).
- The page itself: `/` and the fixed list of files in `_STATIC` (osm_bypass/server/web).
- Only `/api/` answers other sites (CORS); the page's endpoints check Host and Origin
  (`Handler._refusal`), and the page can't be framed.

Binds to 127.0.0.1 by default. Queries run one at a time (the engine is not thread-safe).
"""

from __future__ import annotations

import datetime as _dt
import glob
import html
import json
import math
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from osm_bypass import licence
from osm_bypass.data import bundle_areas, goltool, planet, regions
from osm_bypass.engine.engine import Engine, QueryStopped, __version__
from osm_bypass.engine.bounded import BoundedCache
from osm_bypass.data.library import file_key, gol_info, open_engine, read_meta, sweep_links, write_meta
from osm_bypass.language.ql import IncompleteData, QLError, RuntimeQLError, Unsupported
from osm_bypass.server.regions import Cancelled, PageLoadUI, RegionsMixin
from osm_bypass.server.plan import ROUTES as PLAN_ROUTES, PlanMixin

_WEB = os.path.join(os.path.dirname(__file__), "web")
# The page's files (a fixed list, so no path from a request ever reaches the file system)
_STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
           "/index.html": ("index.html", "text/html; charset=utf-8"),
           "/app.js": ("app.js", "text/javascript; charset=utf-8"),
           "/libraries.js": ("libraries.js", "text/javascript; charset=utf-8"),
           "/rundialog.js": ("rundialog.js", "text/javascript; charset=utf-8"),
           "/wizard.js": ("wizard.js", "text/javascript; charset=utf-8"),
           "/export.js": ("export.js", "text/javascript; charset=utf-8"),
           "/examples.js": ("examples.js", "text/javascript; charset=utf-8"),
           "/ui-map.js": ("ui-map.js", "text/javascript; charset=utf-8"),
           "/ui-map-bridge.js": ("ui-map-bridge.js", "text/javascript; charset=utf-8"),
           "/vendor/overpass-wizard.js": ("vendor/overpass-wizard.js", "text/javascript; charset=utf-8"),
           "/vendor/maplibre-gl-6.18.0/maplibre-gl.css": ("vendor/maplibre-gl-6.18.0/maplibre-gl.css", "text/css; charset=utf-8"),
           "/vendor/codemirror-5.65.16/codemirror.min.css": ("vendor/codemirror-5.65.16/codemirror.min.css", "text/css; charset=utf-8"),
           "/vendor/maplibre-gl-6.18.0/maplibre-gl.mjs": ("vendor/maplibre-gl-6.18.0/maplibre-gl.mjs", "text/javascript; charset=utf-8"),
           "/vendor/maplibre-gl-6.18.0/maplibre-gl-worker.mjs": ("vendor/maplibre-gl-6.18.0/maplibre-gl-worker.mjs", "text/javascript; charset=utf-8"),
           "/vendor/js-yaml-4.3.2/js-yaml.min.js": ("vendor/js-yaml-4.3.2/js-yaml.min.js", "text/javascript; charset=utf-8"),
           "/vendor/codemirror-5.65.16/codemirror.min.js": ("vendor/codemirror-5.65.16/codemirror.min.js", "text/javascript; charset=utf-8"),
           "/vendor/codemirror-5.65.16/simple.min.js": ("vendor/codemirror-5.65.16/simple.min.js", "text/javascript; charset=utf-8"),
           "/data/presets-en.json": ("data/presets-en.json", "application/json"),
           "/data/tag2link.json": ("data/tag2link.json", "application/json")}


def _error_page(msg: str) -> str:
    """The HTML error page overpass-api.de sends for rejected queries (HTTP 400)."""
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN"\n'
            '    "http://www.w3.org/TR/xhtml1/DTD/xhtml1-strict.dtd">\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="en" lang="en">\n<head>\n'
            '  <meta http-equiv="content-type" content="text/html; charset=utf-8" lang="en"/>\n'
            '  <title>OSM3S Response</title>\n</head>\n<body>\n\n'
            '<p>The data included in this document is from www.openstreetmap.org. '
            'The data is made available under ODbL.</p>\n'
            + "".join(f'<p><strong style="color:#FF0000">Error</strong>: {html.escape(m)} </p>\n'
                      for m in msg.split("\n")) + '\n</body>\n</html>\n')


def _library_box(meta: dict) -> list | None:
    """[w, s, e, n] of a library for the map: its Geofabrik outline, or the boxes it was loaded with."""
    if meta.get("areas"):
        a = meta["areas"]                   # (s, w, n, e) each
        return [min(b[1] for b in a), min(b[0] for b in a), max(b[3] for b in a), max(b[2] for b in a)]
    outline = meta.get("outline")
    if not outline or outline.get("type") not in ("Polygon", "MultiPolygon"):
        return None
    polys = [outline["coordinates"]] if outline["type"] == "Polygon" else outline["coordinates"]
    pts = [p for poly in polys for p in poly[0]]
    if not pts:
        return None
    return [min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts)]


def _last_check(meta: dict) -> float | None:
    """When a library was last checked for an update (epoch seconds), or added, before its first check: the page
    offers Update only a day after that, since Geofabrik's extracts are a day or two old when they're new."""
    t = meta.get("last_check_epoch") or meta.get("checked_epoch")
    if t:
        return t
    try:
        return _dt.datetime.fromisoformat(meta["added"].replace("Z", "+00:00")).timestamp()
    except (KeyError, AttributeError, ValueError):       # no add time, or not a date
        return None


def _library_boxes(meta: dict) -> list:
    """[[w, s, e, n], ...] for the map: each area a bundle library was loaded with (one box around areas far apart
    would cover the land between them), else the one box of _library_box."""
    if meta.get("areas"):
        return [[b[1], b[0], b[3], b[2]] for b in meta["areas"]]
    b = _library_box(meta)
    return [b] if b else []


def _near(box, other) -> bool:
    """Is box (s, w, n, e) near enough to other to load into the same library: within NEAR_DEGREES, or its own width
    and height if more, of it."""
    s, w, n, e = box
    dy, dx = max(n - s, NEAR_DEGREES), max(e - w, NEAR_DEGREES)
    return not (other[0] > n + dy or other[2] < s - dy or other[1] > e + dx or other[3] < w - dx)


def _slug(name: str) -> str:
    """A file name for a place: "Kreuzberg, Berlin" -> "kreuzberg-berlin"; "area" for a name in another script."""
    import unicodedata
    t = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", t.lower()).strip("-")[:60] or "area"


def _floats(s: str | None, n: int):
    if not s:
        return None
    vals = [float(x) for x in s.split(",")]
    if len(vals) != n:
        raise ValueError(f"expected {n} comma-separated numbers")
    return tuple(vals)


def _release_gol():
    import gc
    from osm_bypass.engine import elements
    elements.GEOMETRY_CACHE.clear()
    gc.collect()


def find_gol_tool(explicit: str | None = None) -> str | None:
    """GOL Tool: --gol-tool, `gol` on PATH, ~/.osm-bypass (`bypass get-gol-tool`), or a gol-*/ folder."""
    from osm_bypass.data.goltool import find
    return find(explicit)


NO_LIBRARY = "no-library-yet.gol"   # what `serve --data` opens in an empty folder (never created)
LAST_LIBRARY = "last-library"       # in <data>/.cache: the library last opened in the page


def pick_library(data_dir: str) -> str:
    """The library `serve --data` opens: the one last opened in the page, else the most recently changed,
    else a placeholder that doesn't exist (the page then offers to add a region)."""
    data_dir = os.path.abspath(data_dir)
    os.makedirs(data_dir, exist_ok=True)
    try:
        with open(os.path.join(data_dir, ".cache", LAST_LIBRARY), encoding="utf-8") as f:
            last = os.path.join(data_dir, os.path.basename(f.read().strip()))
        if last.endswith(".gol") and os.path.exists(last):
            return last
    except OSError:
        pass
    libs = [p for p in glob.glob(os.path.join(data_dir, "*.gol")) if not os.path.basename(p).startswith(".")]
    return max(libs, key=os.path.getmtime) if libs else os.path.join(data_dir, NO_LIBRARY)


def _is_planet(bounds) -> bool:
    """Does a library cover the world? For a GOL without Bypass's metadata (its source says so otherwise): its
    bounds (s, w, n, e) span nearly all longitudes and more latitudes than any country (a Russia extract crosses
    the antimeridian too, but spans ~40 degrees of latitude)."""
    PLANET_LON_SPAN, PLANET_LAT_SPAN = 300, 90
    return bool(bounds) and bounds[3] - bounds[1] > PLANET_LON_SPAN and bounds[2] - bounds[0] > PLANET_LAT_SPAN


# ---- the GOL tile tree (GeoDesk: levels 0/2/4/.../12; a tile only has children where data is dense)

_SHOWN_ZOOM = 8              # outside the planet bundle, complete parts are drawn within loaded tiles this deep
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
BUNDLE_RECHECK = 3600        # seconds before the bundle's header and tile table are read again
AREAS_LIBRARY = "areas.gol"  # the CLI's default library (load-area --library areas); named for a refused box
NEAR_DEGREES = 2.0           # an area this near one a library holds goes into it (two cities 70 km apart)
SUGGEST_MAX = 50             # the Wizard's suggestions: at most this many keys or values per request
SUGGEST_FEATURES = 100_000   # features counted in the map view for them (more: the counts are a sample)
SUGGEST_CACHE = 32           # map views whose counts are kept
KM_PER_DEGREE = 111.32
PLACE_MARGIN = 0.15          # degrees beyond the view searched for the town a view lies in
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,80}\.gol$")


class App(RegionsMixin, PlanMixin):
    """The server state: a data folder of GOL files, one of them open (the "active library")."""

    def __init__(self, gol: str, *, bundle: str | None = None, gol_tool: str | None = None,
                 max_load_deg2: float = 4.0, geofabrik: bool = False, ignore_timeouts: bool = False,
                 meta_as_body: bool = False, max_memory_mb: int | None = None):
        gol = gol if gol.endswith(".gol") else gol + ".gol"
        self.data_dir = os.path.dirname(os.path.abspath(gol))
        if os.name == "nt":
            sweep_links(self.data_dir)             # links earlier runs couldn't remove, also with no library to open
        self.bundle, self.max_load_deg2 = bundle, max_load_deg2
        self.geofabrik = geofabrik                 # offer whole regions (geofabrik.py's index: Geofabrik's, or --region-index); `bypass serve` does unless --no-regions
        self.ignore_timeouts = ignore_timeouts     # `bypass serve --ignore-timeouts`: [timeout:] stops nothing
        self.meta_as_body = meta_as_body           # `bypass serve --meta-as-body`: `out meta` as `out body`
        self.max_memory_mb = max_memory_mb         # `bypass serve --max-memory`: what one query may add (MB)
        self.gol_tool = find_gol_tool(gol_tool)
        self.lock = threading.Lock()
        self.running_client: str | None = None     # who asked for the running query (kill_my_queries)
        self.running_conn = None                   # its connection, which Stop closes if it's stuck in a send
        self.started = time.time()
        self._opened_key = None
        self._info = None
        self._file_info: dict = {}
        self.job: dict = {"running": False}
        self.boot = os.urandom(4).hex()   # this server process: the page tells a restart from an ended job by it
        self.engine = None
        self.gol = os.path.abspath(gol)
        self._bundle_info = None             # (time read, bundle.Bundle): its header, tiles and sizes
        self._tag_counts = BoundedCache(SUGGEST_CACHE)    # the Wizard's suggestions, per map view
        regions.clean_loading_files(self.data_dir)    # downloads interrupted by a crash or a stopped server
        if os.path.exists(self.gol):
            self._reopen()

    # GeoDesk keeps an opened GOL's store cached per path for the life of the process; after `gol load` changed
    # the file, Features(same path) returns the stale store and segfaults. So every open goes through a fresh
    # hidden hard link, removed once open (library.open_engine).
    def _reopen(self):
        self.engine, self._opened_key = open_engine(self.gol, "view")

    # Another process may replace the library: `bypass update` on a copy (--copy, or update_mode's choice) swaps it
    # in (regions._run_gol_update); in place, GOL Tool refuses while this server has the library open. GeoDesk keeps
    # the old file open, so each request compares the path's file with the one opened, and reopens when it changed.
    # While this server's own job runs, the job reopens.
    def follow_swap(self):
        """At the start of each request: reopen if the library was swapped. A running query holds the lock, so
        then this waits for nothing; the query path checks again under the lock (`run`)."""
        if self.engine is None or file_key(self.gol) in (None, self._opened_key):
            return
        if self.lock.acquire(blocking=False):
            try:
                self._follow_swap()
            finally:
                self.lock.release()

    def _follow_swap(self):
        """The same, with self.lock held."""
        if self.engine is None or self.job.get("running"):
            return
        key = file_key(self.gol)
        if key is not None and key != self._opened_key:
            self._close()
            self._reopen()

    def _closed_for_update(self) -> bool:
        """The open library is closed for an update in place (server.regions._update)."""
        return bool(self.job.get("running") and self.job.get("closes"))

    def _close(self):
        self.engine = None                  # drop the open GOL before anything rewrites or deletes it:
        self._extent_cache = None           # (the run plan's cached extent holds the engine too)
        _release_gol()                      # GeoDesk reuses a still-referenced store (stale -> segfault); with
        self._info = None                   # geodesk 2.3.2 the store, and its lock, then go too

    # ---- running GOL Tool with progress
    def _run_tool(self, cmd, job, step=0, steps=1) -> int:
        """Runs a GOL Tool command, feeding its output lines into the job. GOL Tool only draws its
        progress bar on a terminal, so use a pseudo-terminal where the platform has one."""
        master = slave = None
        try:
            import pty
            master, slave = pty.openpty()
        except (ImportError, OSError):
            pass
        if master is not None:
            p = subprocess.Popen(cmd, stdout=slave, stderr=slave, stdin=subprocess.DEVNULL)
            os.close(slave)
            read = lambda: os.read(master, 4096)
        else:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
            read = lambda: p.stdout.read1(4096)
        job["_proc"] = p
        if job.get("cancel"):
            p.terminate()
        buf = ""
        try:
            while True:
                try:
                    chunk = read()
                except OSError:             # EIO: the pty's other end closed
                    chunk = b""
                if not chunk:
                    break
                buf += chunk.decode("utf-8", "replace")
                *parts, buf = re.split(r"[\r\n]", buf)
                for line in parts:
                    self._job_line(job, line, step, steps)
            if buf:
                self._job_line(job, buf, step, steps)
        finally:
            if master is not None:
                os.close(master)
            elif p.stdout is not None:
                p.stdout.close()            # without this the pipe leaks (a ResourceWarning in the tests)
        return p.wait()

    @staticmethod
    def _job_line(job, line, step, steps):
        line = _ANSI.sub("", line).strip()
        if not line:
            return
        job["line"] = line
        if not job["log"] or job["log"][-1] != line:
            job["log"].append(line)
            del job["log"][:-200]
        m = re.search(r"(\d{1,3}(?:\.\d+)?)\s*%", line)
        sub = float(m.group(1)) if m else (100.0 if "Done" in line else None)
        if sub is not None:
            job["pct"] = round((step + min(sub, 100) / 100) / steps * 100, 1)
        elif steps > 1:
            job["pct"] = round(step / steps * 100, 1)

    @staticmethod
    def _tool_error(job, code):
        err = next((l.strip(" -") for l in reversed(job["log"]) if l.startswith("-")), f"exit {code}")
        if "Incompatible tileset" in err:
            err += ". This library can't take tiles from the bundle. Load into a new library."
        return err

    def _start_job(self, kind, target, args, **fields):
        """Starts `target(*args)` in a thread as the background job the page follows at /bypass/load (job_status);
        `fields` go into the job dict (e.g. closes, in_place, write_path, line, region, library). Refused while a job
        runs. An exception the job doesn't expect becomes its error."""
        with self.lock:
            if self.job.get("running"):
                return {"ok": False, "error": "A download or update is already running."}
            self.job = dict(running=True, kind=kind, gol=os.path.basename(self.gol), log=[], started=time.time(),
                            path=self.gol, bytes_before=os.path.getsize(self.gol) if os.path.exists(self.gol) else 0,
                            **fields)
        job = self.job

        def run():
            try:
                target(*args)
            except Exception as ex:        # one the job doesn't expect: an error on the page, not a silent 100 %
                traceback.print_exc()
                if not job.get("error"):
                    job["error"] = f"Unexpected error: {type(ex).__name__}: {ex}"
                job["running"] = False
        threading.Thread(target=run, daemon=True).start()
        return {"ok": True}

    def job_status(self) -> dict:
        j = {k: v for k, v in self.job.items() if not k.startswith("_")}
        j["log"] = j.get("log", [])[-5:]
        j["server"] = self.boot
        if j.get("running"):
            j["elapsed"] = round(time.time() - j["started"], 1)
            try:
                j["bytes_written"] = max(0, os.path.getsize(j["write_path"]) - j.get("bytes_before", 0))
            except (OSError, KeyError, TypeError):
                j["bytes_written"] = 0
        return j

    # ---- area loading from a bundle (bundle_areas.py: gol load, the boxes kept for reloading)
    def _bundle(self):
        """The bundle's header, tiles and sizes, read again after BUNDLE_RECHECK (the planet bundle is replaced daily)."""
        if self._bundle_info is None or time.time() - self._bundle_info[0] > BUNDLE_RECHECK:
            from osm_bypass.data.bundle import read_bundle
            self._bundle_info = (time.time(), read_bundle(self.bundle))
        return self._bundle_info[1]

    def _load_target(self, box=None) -> tuple:
        """Where Load this area goes, and whether to name it after the place once loaded: a library from the bundle
        that already holds an area near this one (the open one first), so panning on and loading again extends it;
        else a new library, named after the place once it's loaded (_name_new_library), so areas far apart don't
        share one library and one box around them all. A Geofabrik region is never loaded into. With no box
        (estimate's answer to a box it refused): the open library if it came from a bundle, else AREAS_LIBRARY."""
        open_is_bundle = os.path.exists(self.gol) and read_meta(self.gol).get("source") == bundle_areas.SOURCE
        if box is None:
            if not os.path.exists(self.gol) or open_is_bundle:
                return self.gol, False
            return os.path.join(self.data_dir, AREAS_LIBRARY), False
        if not os.path.exists(self.gol) and os.path.basename(self.gol) != NO_LIBRARY:
            return self.gol, False             # the library the server was started with, by name
        near = self._near_libraries(box)
        if near:
            return near[0], False
        if open_is_bundle and not bundle_areas.boxes(read_meta(self.gol)):
            return self.gol, False
        for i in range(1, 1000):
            path = os.path.join(self.data_dir, "area.gol" if i == 1 else f"area-{i}.gol")
            if not os.path.exists(path) and not os.path.exists(path + ".json"):
                return path, True
        raise regions.RegionError("too many libraries named area-N.gol in the data folder")

    def _near_libraries(self, box) -> list:
        """The libraries from the bundle that hold an area near box (s, w, n, e): the open one first, then the most
        recently changed."""
        open_is_bundle = os.path.exists(self.gol) and read_meta(self.gol).get("source") == bundle_areas.SOURCE
        others = sorted((os.path.join(self.data_dir, n) for n in os.listdir(self.data_dir)
                         if n.endswith(".gol") and not n.startswith(".")), key=os.path.getmtime, reverse=True)
        out = []
        for path in ([self.gol] if open_is_bundle else []) + [p for p in others if p != self.gol]:
            meta = read_meta(path)
            if meta.get("source") == bundle_areas.SOURCE and any(_near(box, b) for b in bundle_areas.boxes(meta)):
                out.append(path)
        return out

    def _merges(self, target, box) -> list:
        """The other libraries a load of box into target joins: every library from the bundle with an area near the
        box, after the first (the target). Their areas go into the load, fetched again from the bundle, and once it's
        complete they're deleted, so adjacent areas end up in one library."""
        if box is None or not os.path.exists(target):
            return []
        return [p for p in self._near_libraries(box) if p != target]

    @staticmethod
    def _merged_boxes(merges) -> list:
        return [b for m in merges for b in bundle_areas.boxes(read_meta(m))]

    def _remove_library(self, path):
        """Deletes a library and what goes with it, closing it first if it's open. Call with self.lock held."""
        if path == self.gol:
            self._close()
        os.unlink(path)
        for extra in (path + ".json", path + ".places.sqlite"):   # its metadata and its place index
            if os.path.exists(extra):
                os.unlink(extra)
        self._file_info.pop(path, None)

    def _name_new_library(self, box):
        """A library just loaded into a new file gets the name of the place it shows (place_name, as Bypass Web names
        its saved areas): the file is renamed while closed, as a load swaps its file in, and reopened. Acts on the
        open library (the one just loaded), under self.lock; its .json and place index move with it, and the .json
        records the place as region_name; `<name>-N` if the name is taken; nothing if no place is found."""
        name = self.place_name(box)
        if not name:
            return
        slug = _slug(name)
        meta = read_meta(self.gol)
        meta["region_name"] = name
        write_meta(self.gol, meta)
        path = os.path.join(self.data_dir, slug + ".gol")
        for i in range(2, 1000):
            if not os.path.exists(path) and not os.path.exists(path + ".json"):
                break
            path = os.path.join(self.data_dir, f"{slug}-{i}.gol")
        else:
            return
        with self.lock:
            old = self.gol
            self._close()
            try:
                os.replace(old, path)
                for extra in (".json", ".places.sqlite"):
                    if os.path.exists(old + extra):
                        os.replace(old + extra, path + extra)
                self.gol = path
            except OSError:
                if not os.path.exists(old) and os.path.exists(path):
                    self.gol = path
            self._remember_library()
            self._reopen()

    def _check_bbox(self, bbox):
        """(s, w, n, e) or an error message."""
        if not self.bundle:
            return None, "No bundle to load from. Start the server with --data or --bundle <url-or-file>."
        try:
            s, w, n, e = bundle_areas.check_box(bbox)
        except ValueError:
            return None, "invalid bbox"
        if (n - s) * (e - w) > self.max_load_deg2:
            return None, (f"View too large to download ({(n - s) * (e - w):.2f} square degrees, limit "
                          f"{self.max_load_deg2:g}). Zoom in.")
        return (s, w, n, e), None

    def estimate(self, bbox) -> dict:
        """What `Load this area` would fetch, from the bundle's tile table and a GOL's tile index
        before anything is downloaded; also where it goes (`gol`, `new`, `named`: a new library named after the
        place), the libraries it merges and then deletes (`merges`), and GOL Tool's download if it isn't here."""
        box, err = self._check_bbox(bbox)
        try:
            target, named = self._load_target(box)
        except regions.RegionError as ex:
            return {"ok": False, "error": str(ex)}
        merges = self._merges(target, box) if not err else []
        out = {"gol": os.path.basename(target), "new": not os.path.exists(target), "named": named,
               "merges": [os.path.basename(m) for m in merges],
               "switches": target != self.gol,
               "open_is_region": os.path.exists(self.gol) and read_meta(self.gol).get("source") != bundle_areas.SOURCE,
               "free_bytes": shutil.disk_usage(self.data_dir).free}
        if err:
            return dict(out, ok=False, error=err)
        try:
            p = bundle_areas.plan(target, self._bundle(), box, self._merged_boxes(merges))
        except (OSError, ValueError) as ex:
            return dict(out, ok=True, known=False, reason=f"Couldn't read the bundle: {ex}")
        except regions.RegionError as ex:
            return dict(out, ok=False, error=str(ex))
        if not self.gol_tool:                   # fetched with the area, as add-region does (_load)
            try:
                out.update(tool=f"GOL Tool {goltool.VERSION}", tool_bytes=goltool.build_for_this_computer()[1])
            except goltool.GolToolError as ex:
                return dict(out, ok=False, error=str(ex))
        return dict(out, ok=True, known=True, tiles=p["tiles"], download_bytes=p["download_bytes"],
                    disk_bytes=p["disk_bytes"], reload=bool(p.get("replaces_release")),
                    areas=len(p["boxes"]))

    def start_load(self, bbox) -> dict:
        box, err = self._check_bbox(bbox)
        if err:
            return {"ok": False, "error": err}
        return self._start_job("load", self._load, (box,), bbox=list(box))

    def cancel(self) -> dict:
        job = self.job
        if not job.get("running"):
            return {"ok": False, "error": "nothing is running"}
        job["cancel"] = True
        p = job.get("_proc")
        if p is not None and p.poll() is None:
            p.terminate()
        return {"ok": True}

    def _load(self, bbox):
        """The page's Load this area, as a job: into a library that holds an area near it, or into a new one named
        after the place (_load_target), which is then opened; a library that isn't from a bundle is never loaded
        into. bundle_areas.load does the work on a copy swapped in only when complete, so cancelling, a crash or a
        stopped server leave the library as it was, and queries keep running on it meanwhile; after a new release
        of the bundle every box the library holds is loaded again. Other libraries with an area near it are merged
        into it (_merges) and deleted. Installs GOL Tool first if it's missing."""
        job = self.job
        try:
            target, named = self._load_target(bbox)
        except regions.RegionError as ex:
            job["error"] = str(ex)
            self._finish(job, 0)
            return
        job["gol"] = "a new library" if named else os.path.basename(target)
        e = self.engine                             # one engine: a request may swap it meanwhile (follow_swap)
        before = len([t for t in e.w.tiles if t.size]) if e is not None and target == self.gol else 0
        try:
            if not self.gol_tool:                   # the click was the yes, after the page showed its size
                job["line"] = "Downloading GOL Tool from GitHub"
                self.gol_tool = goltool.install(yes=True, say=lambda *_: None)
                self._info = None
            merges = self._merges(target, bbox)
            if merges:
                job["merges"] = [os.path.basename(m) for m in merges]
            bundle_areas.load(target, bbox, self.gol_tool, self.bundle, info=self._bundle(),
                              ui=PageLoadUI(self, job), merge=merges)
            self._after_load(target, merges, named, bbox)
        except Cancelled:
            job["cancelled"] = True
        except (OSError, ValueError) as ex:
            job["error"] = f"download failed: {ex}"
        except (regions.RegionError, goltool.GolToolError) as ex:
            job["error"] = str(ex)
        finally:
            with self.lock:
                if self.engine is None and os.path.exists(self.gol):
                    self._reopen()
                self._finish(job, before)

    def _after_load(self, target, merges, named, bbox):
        """After a load: the libraries merged into the target go, the target is the open library, and a new one is
        named after the place."""
        with self.lock:
            for path in merges:                     # their areas are in target now
                self._remove_library(path)
            if target != self.gol:
                self._close()
                self.gol = target
                self._remember_library()
                self._reopen()
        if named:
            self.job["line"] = "Naming the library"
            self._name_new_library(bbox)
            self.job["gol"] = os.path.basename(self.gol)

    def _reopen_if_open(self, path):
        """The library at `path` was replaced or changed: if it's the open one, open the file now (which also frees
        the old file's space)."""
        if os.path.abspath(path) == os.path.abspath(self.gol) and os.path.exists(path):
            with self.lock:
                self._close()
                self._reopen()

    def _finish(self, job, before):
        self._info = None
        self._file_info.pop(self.gol, None)
        job.pop("_proc", None)
        job["tiles_before"] = before
        job["tiles_after"] = len([t for t in self.engine.w.tiles if t.size]) if self.engine else 0
        job["seconds"] = round(time.time() - job["started"], 1)
        job["pct"] = 100.0
        job["running"] = False

    # ---- the data folder: libraries (GOL files)
    def _safe_path(self, name: str) -> str:
        name = (name or "").strip()
        if not name.endswith(".gol"):
            name += ".gol"
        if not _SAFE_NAME.match(name) or os.path.basename(name) != name:
            raise ValueError("Use a plain file name (letters, digits, '.', '_', '-', spaces).")
        return os.path.join(self.data_dir, name)

    def _describe_file(self, path) -> dict:
        st = os.stat(path)
        d = {"name": os.path.basename(path), "bytes": st.st_size, "mtime": int(st.st_mtime),
             "active": path == self.gol, "box": _library_box(self.library_meta(path)),
             "boxes": _library_boxes(self.library_meta(path)), "checked": _last_check(read_meta(path))}
        cached = self._file_info.get(path)
        if cached and cached[0] == (st.st_mtime, st.st_size):
            d.update(cached[1])
            d.update({k: v for k, v in self.library_meta(path).items() if k != "outline"})
            if path == self.gol and self.engine is not None:
                e = self.engine
                d.update(tiles=len(e._loaded_tiles), revision=getattr(e.w, "revision", None),
                         waynode_ids=e.has_waynode_ids, partial=e.coverage is not None)
            return d
        # `gol info` in a process of its own: not opened here, since GeoDesk caches a store per path
        g = gol_info(self.gol_tool, path)
        extra = {k: g[k] for k in ("tiles", "revision", "tileset", "waynode_ids") if k in g}
        self._file_info[path] = ((st.st_mtime, st.st_size), extra)
        d.update(extra)
        d.update({k: v for k, v in self.library_meta(path).items() if k != "outline"})
        if path == self.gol and self.engine is not None:
            e = self.engine
            d.update(tiles=len(e._loaded_tiles), revision=getattr(e.w, "revision", None),
                     waynode_ids=e.has_waynode_ids, partial=e.coverage is not None)
        return d

    def data(self) -> dict:
        files = []
        for p in sorted(glob.glob(os.path.join(self.data_dir, "*.gol"))):
            if os.path.basename(p).startswith("."):
                continue
            try:
                files.append(self._describe_file(p))
            except OSError:
                continue
        for f in files:                     # the open library's Update says when it closes it
            if f["active"] and f.get("updatable"):
                f["closes_for_update"] = self._updates_in_place(os.path.join(self.data_dir, f["name"]))
        du = shutil.disk_usage(self.data_dir)
        info = self.info()
        return {"dir": self.data_dir, "disk": {"total": du.total, "free": du.free}, "files": files,
                "active": os.path.basename(self.gol), "active_exists": os.path.exists(self.gol),
                "stopped": self.stopped(),
                "can_load": info["can_load"], "bundle": self.bundle, "busy": bool(self.job.get("running")),
                "tiles": info.get("tiles", 0), "bytes": info.get("bytes", 0)}

    def open_library(self, name: str) -> dict:
        path = self._safe_path(name)
        with self.lock:
            if self.job.get("running"):
                return {"ok": False, "error": "Wait for the running download to finish."}
            self._close()
            self.gol = path
            if os.path.exists(path):
                self._reopen()
                self._remember_library()
        return {"ok": True, "exists": os.path.exists(path)}

    def _remember_library(self):
        """For `serve --data`: reopen this library next time."""
        try:
            os.makedirs(os.path.join(self.data_dir, ".cache"), exist_ok=True)
            with open(os.path.join(self.data_dir, ".cache", LAST_LIBRARY), "w", encoding="utf-8") as f:
                f.write(os.path.basename(self.gol) + "\n")
        except OSError:
            pass

    def delete_library(self, name: str) -> dict:
        path = self._safe_path(name)
        if not os.path.exists(path):
            return {"ok": False, "error": "no such file"}
        with self.lock:
            if self.job.get("running"):
                return {"ok": False, "error": "Wait for the running download to finish."}
            self._remove_library(path)
            if path == self.gol:               # no library is open afterwards, as in an empty folder: keeping the
                self.gol = os.path.join(self.data_dir, NO_LIBRARY)   # deleted name would show it as an empty
                self._info = None              # library and send the next load into a file of that name
        return {"ok": True}

    # ---- what the UI shows
    def _areas_geom(self, e):
        """Connected regions where the engine's partial GOL holds every tile (Mercator polygons): the page outlines
        them and greys the rest, and the run plan measures them (server.plan._extent). From the planet bundle, all of them, however
        coarse the tiles: in a desert or at sea the finest tile can be zoom 6 or coarser, and a gap with no finer
        tile holds no data; near a coast this takes in open sea (an area in one coastal city: 459 square degrees of the
        Atlantic). Otherwise (another bundle, a partial GOL from elsewhere) a gap under a coarse tile may only be
        outside the extract, so there they're
        cut to loaded tiles of zoom _SHOWN_ZOOM or deeper."""
        if e is None or e.coverage is None:
            return []
        from shapely.geometry import box as _box
        from shapely.ops import unary_union
        cov = e.coverage[1]
        meta = read_meta(self.gol)
        if meta.get("source") != bundle_areas.SOURCE or meta.get("bundle", bundle_areas.PLANET_BUNDLE) != bundle_areas.PLANET_BUNDLE:
            shown = [t.bounds for t in e.w.tiles if t.size and t.zoom >= _SHOWN_ZOOM]
            # bounds are inclusive integers: +1 so neighbouring tiles touch
            cov = cov.intersection(unary_union([_box(b.minx, b.miny, b.maxx + 1, b.maxy + 1) for b in shown]))
        polys = [g for g in getattr(cov, "geoms", [cov]) if g.geom_type == "Polygon" and not g.is_empty]
        return sorted(polys, key=lambda g: (-g.bounds[3], g.bounds[0]))       # north to south

    # ---- the Wizard: suggestions and place names from the open library, in the map view

    def tag_suggest(self, bbox, key: str | None, prefix: str, limit: int) -> list:
        """Keys (key None), or one key's values, used in the map view that start with `prefix`, most common
        first, as [text, count]. Counted once per view and key (up to SUGGEST_FEATURES features)."""
        if self.engine is None or not bbox:
            return []
        slot = (self.gol, tuple(round(v, 3) for v in bbox), key)
        counts = self._tag_counts.get(slot)
        if counts is None:
            from geodesk import Box
            s, w, n, e = bbox
            counts = Counter()
            with self.lock:
                for i, f in enumerate(self.engine.w("*")(Box(west=w, south=s, east=e, north=n))):
                    if i >= SUGGEST_FEATURES:
                        break
                    if key is None:
                        counts.update(k for k, _ in f.tags)
                    elif f.str(key):
                        counts[f.str(key)] += 1
            self._tag_counts[slot] = counts
        p = prefix.lower()
        hits = [(t, c) for t, c in counts.items() if t.lower().startswith(p)]
        return sorted(hits, key=lambda x: -x[1])[:max(1, min(limit, SUGGEST_MAX))]

    def place_name(self, bbox) -> str | None:
        """The place a map view shows, from the place nodes in the library ("Kreuzberg, Berlin"; the city or town for
        a wide view), as the browser version names saved areas (worker.js placeName); None if there's none."""
        if self.engine is None or not bbox:
            return None
        s, w, n, e = bbox
        cx, cy, k = (w + e) / 2, (s + n) / 2, math.cos(math.radians((s + n) / 2))
        km = lambda el: math.hypot((el["lon"] - cx) * KM_PER_DEGREE * k, (el["lat"] - cy) * KM_PER_DEGREE)
        width = max((e - w) * KM_PER_DEGREE * k, (n - s) * KM_PER_DEGREE)
        m = PLACE_MARGIN
        try:
            with self.lock:
                els = self.engine.run(f"[out:json];node[place][name]({s - m},{w - m},{n + m},{e + m});out;")["elements"]
        except QLError:
            return None
        in_box = lambda el: s <= el["lat"] <= n and w <= el["lon"] <= e
        nearest = lambda lst: min(lst, key=lambda el: (not in_box(el), km(el)), default=None)
        place = lambda el: el["tags"]["place"]
        big = (nearest([x for x in els if place(x) == "city" and km(x) < 12])         # a suburb belongs to its city
               or nearest([x for x in els if place(x) in ("city", "town") and km(x) < 25]))
        near = lambda el: in_box(el) or km(el) < max(1.5, width / 2)
        local = (nearest([x for x in els if near(x) and place(x) in ("suburb", "quarter", "borough", "village", "town", "city")])
                 or nearest([x for x in els if in_box(x) and place(x) in ("neighbourhood", "hamlet", "locality")]))
        name = lambda el: el["tags"]["name"]
        if big and width > 8 and in_box(big):
            return name(big)
        if local and big and name(local) != name(big):
            return f"{name(local)}, {name(big)}"
        return name(local or big) if (local or big) else None

    def info(self) -> dict:
        """What the page shows about the open library. Worked out from one engine without the lock (the planet's
        tiles take ~20 s to list, and queries would wait), and kept only if that engine is still the open one:
        a swap meanwhile (a load, an update) would leave the old library's figures."""
        if self._info is None:
            base = {"version": __version__, "gol": os.path.basename(self.gol), "bundle": self.bundle,
                    "no_library": os.path.basename(self.gol) == NO_LIBRARY,
                    "can_load": bool(self.bundle)}     # GOL Tool comes with the first load if it's missing
            e = self.engine
            if e is None:
                self._info = dict(base, loaded=False, tiles=0, partial=True, bounds=None, areas=[],
                                  bytes=0, updating=self._closed_for_update())   # closed for an in-place update
                return self._info
            from osm_bypass.engine.elements import from_mercator
            tiles = e._loaded_tiles               # listed once by the engine (~20 s on the planet)

            def ll(x, y):
                return [round(v, 5) for v in from_mercator(x, y)]
            areas = []
            for g in self._areas_geom(e):
                areas.append([[ll(x, y) for x, y in r.coords] for r in [g.exterior, *g.interiors]])
            bb = None
            deepest = max((t.zoom for t in tiles), default=0)
            if deepest > 0:
                xs = [t.bounds for t in tiles if t.zoom == deepest]
                bb = ll(min(b.minx for b in xs), min(b.miny for b in xs)) + ll(max(b.maxx for b in xs), max(b.maxy for b in xs))
            ts = getattr(e.w, "timestamp", None)
            meta = self.library_meta(self.gol) if os.path.exists(self.gol) else {}
            info = dict(base, loaded=True, revision=getattr(e.w, "revision", None), region=meta.get("region"),
                              source=meta.get("source"),
                              planet=(meta["source"] == planet.SOURCE) if meta.get("source") else _is_planet(bb),
                              data_time=meta.get("data_time"), checked=_last_check(read_meta(self.gol)),
                              updatable=meta.get("updatable"), outline=meta.get("outline"),
                              timestamp=str(ts) if ts is not None else None, tiles=len(tiles),
                              partial=e.coverage is not None, waynode_ids=e.has_waynode_ids,
                              bounds=bb, areas=areas, bytes=sum(t.size for t in tiles) if e.coverage is not None
                              else _disk_bytes(self.gol))   # whole: no read of every tile (partial._coverage)
            if self.engine is not e:
                return info
            self._info = info
        return self._info

    def licence_info(self) -> dict:
        """The licence and the open library's origin: its source, the address it came from and the data's date."""
        meta = read_meta(self.gol) if os.path.exists(self.gol) else {}
        info = self.info()
        return {"attribution": "© OpenStreetMap contributors", "licence": "ODbL 1.0", "licence_url": licence.ODBL_URL,
                "copyright": licence.COPYRIGHT_URL, "source": licence.SOURCE_URL, "version": __version__,
                "data": {"library": info["gol"], "region": meta.get("region_name"), "source": meta.get("source"),
                         "from": meta.get("pbf_url") or meta.get("bundle") or meta.get("gol_url"),
                         "data_time": info.get("data_time") or meta.get("data_time")}}

    def stop(self):
        """Stop the running query (Stop, kill_my_queries). One that is writing its answer to a client that has
        stopped reading never reaches its next check: if it still runs after _STOP_GRACE, its connection is shut,
        so the send fails and the query ends (the lock is free again)."""
        if self.engine is None:
            return
        self.engine.stop()
        conn = self.running_conn
        if conn is not None:
            threading.Timer(_STOP_GRACE, self._shut_if_running, (conn,)).start()

    def _shut_if_running(self, conn):
        if self.running_conn is conn:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def data_time(self) -> str | None:
        """The open library's data time (`gol info`, cached until the file changes): Overpass's osm_base."""
        return self.library_meta(self.gol).get("data_time") if os.path.exists(self.gol) else None

    def run(self, query: str, bbox=None, center=None, default_format="xml", client: str | None = None,
            cancelled: threading.Event | None = None, quickosm: bool = False, stream=None, conn=None) -> dict:
        """`client`: the address of the API client asking, for kill_my_queries. `cancelled`: set when the client
        hangs up (Handler._watching); a query still waiting for the lock then doesn't run at all, and a running one
        stops at its next check (QueryStopped). `stream`: where a big answer is written as it's made
        (Engine.run_full, stream.py). `conn`: the client's socket, for stop()."""
        with self.lock:
            if cancelled is not None and cancelled.is_set():
                raise QueryStopped("The client hung up before the query started.")
            self._follow_swap()
            if self.engine is None:
                if self._closed_for_update():
                    raise QLError(f"{os.path.basename(self.gol)[:-4]} is being updated. Queries can run "
                                  "again when it's done.")
                raise QLError("No data loaded yet. Use Map data in Bypass's page.")
            t = time.perf_counter()
            self.engine.data_time = self.data_time()
            self.running_client, self.running_conn = client, conn
            self.engine.cancel_event = cancelled
            self.engine.ignore_timeout = self.ignore_timeouts
            self.engine.meta_as_body = self.meta_as_body
            if self.max_memory_mb:
                self.engine.max_memory = self.max_memory_mb * 1024 * 1024
            self.engine.timeout_hint = QUICKOSM_TIMEOUT_HINT if quickosm else TIMEOUT_HINT
            self.engine.remark_outside = True
            try:
                r = self.engine.run_full(query, bbox, center, default_format=default_format, stream=stream)
            finally:
                self.running_client = self.running_conn = None
                self.engine.cancel_event = None
            r["ms"] = round((time.perf_counter() - t) * 1000, 1)
            return r


# After a timeout's remark: clients ask for Overpass's short limits (QuickOSM always [timeout:25] in its map
# presets), which on a local server only stop the answer the user asked for. QuickOSM shows the remark with this
# sentence ("Overpass error: …") rather than its own timeout message, which wouldn't say what to do here. QuickOSM
# names itself (`info=QgisQuickOSMPlugin` in the URL), so only its users read about its settings.
TIMEOUT_HINT = ("This is your own Bypass server, with no other users: raise the query's [timeout:], or start the "
                "server with `bypass serve --ignore-timeouts`.")
QUICKOSM_TIMEOUT_HINT = ("This is your own Bypass server, with no other users: raise the query's [timeout:] "
                         "(QuickOSM: Quick query, Advanced; its map presets always ask for 25 s), or start the "
                         "server with `bypass serve --ignore-timeouts`.")

_LOOPBACK = ("127.0.0.1", "localhost", "::1")


def _replace_cgi(raw: str) -> str:
    """cgi-helper.cc replace_cgi: %XX and + decoded; a % without two hex digits stays."""
    out, i = bytearray(), 0
    b = raw.encode("utf-8")
    while i < len(b):
        if b[i] == 0x25 and i + 2 < len(b) and all(c in b"0123456789abcdefABCDEF" for c in b[i + 1:i + 3]):
            out.append(int(b[i + 1:i + 3], 16))
            i += 3
        else:
            out.append(0x20 if b[i] == 0x2B else b[i])
            i += 1
    return out.decode("utf-8", "replace")


def overpass_input(query_string: str, body: str) -> tuple[str, dict]:
    """The query and the parameters, by Overpass's rules (user_interface.cc get_xml_cgi, cgi-helper.cc
    decode_cgi_to_plain): for GET and HEAD the query string, for POST the body (cgi_get_to_text reads the query
    string only for GET, OPTIONS and HEAD, so a POST's URL parameters are ignored, data= included);
    Content-Type isn't looked at. Input starting with `<` is the query itself (XML). Anything else is read as a
    form, whose `data` is the query, or, when it has none, the whole input. So a raw query POSTed with a form
    Content-Type works (overpy's urlopen(url, query), osmdata's req_body_raw), where answering "empty query"
    would break them. Then Overpass's `bbox=w,s,e,n` fills in `(bbox)` (every one) and `[bbox]` (the first)."""
    text = query_string if query_string.strip() else body
    if text.lstrip().startswith("<"):
        return text, {}
    params: dict = {}
    for part in text.split("&"):
        k, eq, v = part.partition("=")
        if eq:
            params[k] = _replace_cgi(v.rstrip())
    query = params.get("data") or text
    coords = (params.get("bbox") or "").split(",")
    try:
        c = [repr(float(x)) for x in coords] if len(coords) == 4 else None
    except ValueError:
        c = None
    if c:
        flt, glob_ = f"({c[1]},{c[0]},{c[3]},{c[2]})", f"[bbox:{c[1]},{c[0]},{c[3]},{c[2]}]"
        out, last, bracket_done = [], 0, False
        while True:
            paren = query.find("(bbox)", last)
            bracket = -1 if bracket_done else query.find("[bbox]", last)
            if paren < 0 and bracket < 0:
                break
            if bracket >= 0 and (paren < 0 or bracket < paren):
                out += [query[last:bracket], glob_]
                last, bracket_done = bracket + 6, True
            else:
                out += [query[last:paren], flt]
                last = paren + 6
        query = "".join(out) + query[last:]
    return query, params


def watch_client(sock, gone: threading.Event, done: threading.Event, every: float = 0.25):
    """Set `gone` when the client closes its connection before `done` is set. HTTP/1.0 clients send their
    request and then only read, so the socket turning readable with nothing to read (EOF) means the client
    hung up: a timeout (OSMnx gives up after 180 s and may send the query again), a Stop, a closed tab.
    Overpass stops such a query too, and refuses the same query again within its timeout (duplicate_query),
    which Bypass doesn't need: here the copy that's no longer wanted stops. A client that shuts down only its
    sending side after the request would read as gone; none of the clients read does that."""
    while not done.is_set():
        try:
            readable, _, _ = select.select([sock], [], [], every)
            if readable:
                if sock.recv(1, socket.MSG_PEEK) == b"":
                    gone.set()
                    return
                done.wait(every * 2)           # bytes waiting (a pipelined request): the client is there
        except (OSError, ValueError):          # reset, or closed under us
            if not done.is_set():
                gone.set()
            return


_SEND_TIMEOUT = 60.0          # seconds a send (or a read of the request) may wait for the client (Handler.timeout)
_STOP_GRACE = 2.0             # seconds Stop waits for the query to end before it shuts its connection (App.stop)
_ANSWER_AFTER = 20.0          # seconds: a query still running then gets its answer started (_EarlyAnswer)
_KEEPALIVE_EVERY = 10.0       # seconds between the blank lines that follow
_XML_DECLARATION = '<?xml version="1.0" encoding="UTF-8"?>\n'


class _EarlyAnswer:
    """Starts the HTTP answer of a slow XML or JSON query before the query ends, and keeps the connection busy.
    QGIS (so QuickOSM) gives up on a request after 60 s without a byte, whatever the query's [timeout:]: its
    network timeout counts silence (QgsFileDownloader against a slow server: a byte every 2 s kept a
    5 s timeout from firing, headers alone didn't), and an answer that takes long to build (85 s for a country's
    buildings) sends nothing meanwhile. So after _ANSWER_AFTER: status 200, the headers, the XML declaration, then a
    newline every _KEEPALIVE_EVERY (whitespace before the root element or the JSON value: the answer stays valid);
    then the answer. An error from then on goes in the body as Overpass's remark, as Overpass does for runtime errors
    (QuickOSM reads it from the last lines). A write that fails means the client left: the query is stopped.
    Earlier than that nothing changes, so parse errors keep their 400 page.

    It is also where a big answer streams (stream.py: begin, write): the engine starts the answer itself once
    it's big, with the headers (unless the keep-alive has sent them), and writes it in batches; the keep-alive's
    newlines fall between batches. CSV streams too, without the keep-alive (a blank line would be a row)."""

    def __init__(self, handler, fmt: str, ctype: str, jsonp: str | None):
        self.h, self.fmt, self.ctype, self.jsonp = handler, fmt, ctype, jsonp
        self.lock, self.done, self.started, self.gone = threading.Lock(), threading.Event(), False, None
        self.streaming = False
        self._declared = False          # the keep-alive wrote the XML declaration: the stream's is skipped

    @classmethod
    def for_query(cls, handler, query: str, jsonp: str | None):
        """For an XML, JSON or CSV answer (the default is XML, as on Overpass); None for the rest."""
        m = (re.search(r'<osm-script[^>]*\boutput\s*=\s*"(\w+)"', query) if query.lstrip().startswith("<")
             else re.search(r"\[\s*out\s*:\s*(\w+)", query))
        fmt = m.group(1) if m else "xml"
        if fmt == "xml":
            return cls(handler, fmt, _api_type("application/osm3s+xml"), None)
        if fmt == "json":
            return cls(handler, fmt, _api_type("application/json", jsonp), jsonp)
        if fmt == "csv":
            return cls(handler, fmt, "text/csv", None)
        return None

    def start(self, gone: threading.Event):
        self.gone = gone
        if self.fmt != "csv":
            threading.Thread(target=self._keep, daemon=True).start()

    # ---- the stream's sink (stream.AnswerStream)
    def begin(self, ctype: str):
        with self.lock:
            try:
                if not self.started:
                    self.h._headers(200, _api_type(ctype, self.jsonp), None)
                    self.started = True
                if self.jsonp and _api_type(ctype) == "application/json":
                    self.h.wfile.write(f"{self.jsonp}(".encode())
            except OSError:
                self._left()
            self.streaming = True

    def write(self, data: bytes):
        with self.lock:
            if self._declared and data.startswith(_XML_DECLARATION.encode()):
                data = data[len(_XML_DECLARATION):]
            self._declared = False
            try:
                self.h.wfile.write(data)
            except OSError:
                self._left()

    def _left(self):
        """The client left while its answer was being written: stop the query."""
        if self.gone is not None:
            self.gone.set()
        raise QueryStopped("The client hung up while its answer was being sent.")

    def end_stream(self):
        """After the engine wrote the whole answer: JSONP's closing, then nothing more (no keep-alive)."""
        with self.lock:
            self.done.set()
            if self.jsonp and self.streaming:
                try:
                    self.h.wfile.write(b");\n")
                except OSError:
                    pass

    def _keep(self):
        if self.done.wait(_ANSWER_AFTER):
            return
        with self.lock:
            if self.done.is_set():
                return
            if not self.started:               # (a big answer streaming already sent them: newlines only)
                try:
                    self.h._headers(200, self.ctype, None)
                    self.h.wfile.write(_XML_DECLARATION.encode() if self.fmt == "xml" else b"\n")
                    self.h.wfile.flush()
                    self.started = True
                    self._declared = self.fmt == "xml"
                except OSError:
                    self.gone.set()
                    return
        while not self.done.wait(_KEEPALIVE_EVERY):
            with self.lock:
                if self.done.is_set():
                    return
                try:
                    self.h.wfile.write(b"\n")
                    self.h.wfile.flush()
                except OSError:                # the client left: stop the query (watch_client may not see it)
                    self.gone.set()
                    return

    def stop(self) -> None:
        with self.lock:
            self.done.set()

    def _close(self) -> bool:
        """Ends the keep-alive; True if the answer had been started."""
        with self.lock:
            self.done.set()
            return self.started

    def _rest(self, body: str) -> bool:
        if self.fmt == "xml" and body.startswith(_XML_DECLARATION):
            body = body[len(_XML_DECLARATION):]
        try:
            self.h.wfile.write(body.encode("utf-8"))
        except OSError:
            pass                               # the client hung up while the answer was being sent
        return True

    def finish(self, body: str) -> bool:
        """Sends the rest of the answer if it was started (True); else False: the caller sends it as usual."""
        return self._close() and self._rest(body)

    def finish_error(self, msg: str) -> bool:
        """An error after the answer started: Overpass's empty answer with the remark (True); else False."""
        if not self._close():
            return False
        from osm_bypass.engine.elements import COPYRIGHT
        from osm_bypass.engine.engine import _rendered, _with_remark
        res = _with_remark({"version": 0.6, "generator": f"osm-bypass {__version__}",
                            "osm3s": {"copyright": COPYRIGHT}, "elements": []}, msg)
        body = _rendered(self.fmt, res, {})[1]
        return self._rest(_jsonp(self.jsonp, body) if self.fmt == "json" else body)


def _jsonp(name: str | None, body: str) -> str:
    """output_json.cc: Overpass wraps a JSON answer as `name(...);` when the jsonp parameter is given."""
    return f"{name}({body.rstrip()});\n" if name else body


def _disk_bytes(path: str) -> int:
    """What the file takes on disk (a sparse library less than its size); its size where the system doesn't say
    (Windows has no st_blocks)."""
    st = os.stat(path)
    blocks = getattr(st, "st_blocks", None)
    return blocks * 512 if blocks is not None else st.st_size


def _api_type(ctype: str, jsonp: str | None = None) -> str:
    """The Content-Type /api/interpreter sends: plain application/json, as Overpass; with jsonp=,
    application/javascript (Overpass sends application/json, which a browser runs as a script only without
    X-Content-Type-Options: nosniff, which Bypass sends)."""
    json_type = ctype.startswith("application/json")
    return "application/javascript" if json_type and jsonp else "application/json" if json_type else ctype


# A request body: an Overpass query, a long poly: filter included, is far below this; more is refused (413).
# Overpass reads up to 16 MB (web_query.cc). The query itself, form-decoded: at most _MAX_QUERY (4 MB parses
# in 1-4 s, before the query's own [timeout:] applies; a 50,000-point poly: is 1.1 MB)
_MAX_BODY = 16 * 2**20
_MAX_QUERY = 4 * 2**20

# The page's content security policy, sent as a header so that it can carry frame-ancestors (a meta tag can't)
_PAGE_CSP = ("default-src 'self'; script-src 'self'; worker-src 'self'; style-src 'self' 'unsafe-inline'; "
             "img-src * data: blob:; connect-src * data: blob:; font-src 'self' data:; object-src 'none'; "
             "base-uri 'none'; form-action 'none'; frame-src 'none'; frame-ancestors 'none'")
# HTML from the API: links open in a new tab; no script, nothing loaded, an opaque origin
_API_HTML_CSP = ("sandbox allow-popups allow-popups-to-escape-sandbox; default-src 'none'; "
                 "style-src 'unsafe-inline'; frame-ancestors 'none'")


def _is_api(path: str) -> bool:
    """The read-only Overpass API, which any web page may call (Turbo, Ultra, web maps).
    Everything else (the page and its /bypass/ endpoints, which delete libraries and start downloads)
    is for this server's own page only."""
    return path.startswith("/api/")


def loopback_hosts(port: int) -> set:
    """The Host headers a browser sends to a server on localhost; any other means DNS rebinding."""
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
    if port == 80:
        hosts |= {"127.0.0.1", "localhost", "[::1]"}
    return hosts


class Handler(BaseHTTPRequestHandler):
    app: App = None                      # set by serve(), in its own subclass
    timeout = _SEND_TIMEOUT              # the socket's (socketserver sets it): a send to a client that stopped
                                         # reading fails then (an OSError: the client left), the lock with it
    server_version = f"osm-bypass/{__version__}"
    allowed_hosts: set | None = None     # set by serve() when bound to localhost; None: not checked
    local_only_admin = False             # set by serve() when bound beyond localhost
    page_hosts: set | None = None        # then the Host headers the page answers under (loopback_hosts)

    def _refusal(self) -> str | None:
        """Why this request is refused, or None.
        - The Host header must name localhost, so a site can't reach the server by pointing its own name at
          127.0.0.1 (DNS rebinding).
        - The page's endpoints (/bypass/) only answer the page itself, GETs too: a cross-site POST with a
          text/plain body needs no preflight, so the browser would send it, and a cross-site GET (an image or a
          no-cors fetch) would make the server fetch Geofabrik's index or read every feature's tags. The page and
          its scripts are left out: a link from another site must open them.
        - When the server is bound beyond localhost, the page's endpoints answer only local clients, and only
          under a localhost Host: else a site that points its name at this machine (DNS rebinding) is the page's
          own origin to the browser, and the Origin check lets its POSTs through."""
        host = (self.headers.get("Host") or "").lower()
        if self.allowed_hosts is not None and host not in self.allowed_hosts:
            return f"unexpected Host header {host!r}: open the page as http://localhost or http://127.0.0.1"
        if _is_api(urlparse(self.path).path):
            return None
        if self.local_only_admin and self.client_address[0] not in ("127.0.0.1", "::1"):
            return "the page and its library endpoints only answer this computer"
        if self.local_only_admin and self.page_hosts is not None and host not in self.page_hosts:
            return f"unexpected Host header {host!r}: open the page as http://localhost or http://127.0.0.1"
        if self.command == "POST" or urlparse(self.path).path.startswith("/bypass/"):
            origin = self.headers.get("Origin")
            if self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site") or (
                    origin is not None and origin.lower() != f"http://{host}"):
                return "requests to the library endpoints must come from this server's own page"
        return None

    def _refused(self) -> bool:
        why = self._refusal()
        if why:
            self._send(403, "text/plain; charset=utf-8", f"Forbidden: {why}\n")
        return bool(why)

    def log_message(self, fmt, *args):
        pass

    # ---- helpers
    def _send(self, status: int, ctype: str, body: str | bytes, extra: dict | None = None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self._headers(status, ctype, len(data), extra)
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except ConnectionError:            # broken pipe, reset, and Windows' aborted (WinError 10053)
                pass                           # the client hung up while the answer was being sent

    def _headers(self, status: int, ctype: str, length: int | None, extra: dict | None = None):
        """The status line and headers; without a length the answer ends when the connection closes."""
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("X-Content-Type-Options", "nosniff")   # no browser reads JSON or text as HTML
        if length is None:
            self.send_header("Connection", "close")
            self.close_connection = True
        else:
            self.send_header("Content-Length", str(length))
        path = urlparse(self.path).path
        if _is_api(path) and ctype.startswith("text/html"):
            # [out:popup] and error pages: any site may link here, so no script runs and the page gets no origin
            self.send_header("Content-Security-Policy", _API_HTML_CSP)
        if path.startswith("/api/") and path not in ("/api/kill_my_queries", "/api/status"):
            if self.headers.get("Origin"):     # web_output.cc: CORS headers only for a cross-origin request
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Max-Age", "600")
        elif _is_api(path):                    # status and kill_my_queries (Overpass's always send it)
            self.send_header("Access-Control-Allow-Origin", "*")   # Turbo/Ultra/web maps may call the API
        else:                                   # the page: never inside another site's frame (clickjacking)
            self.send_header("Content-Security-Policy", _PAGE_CSP)
            self.send_header("X-Frame-Options", "DENY")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def _watching(self, fn):
        """Runs fn(cancelled) while watching the connection (watch_client); a query whose client hung up is
        stopped, and nothing is sent back. Returns fn's result, or None when the client left."""
        gone, done = threading.Event(), threading.Event()
        threading.Thread(target=watch_client, args=(self.connection, gone, done), daemon=True).start()
        t = time.perf_counter()            # not monotonic(): the engine's clock, which tests replace
        try:
            return fn(gone)
        except QueryStopped:
            if not gone.is_set():
                raise
            print(f"stopped a query: {self.client_address[0]} hung up after {time.perf_counter() - t:.0f} s",
                  file=sys.stderr, flush=True)
            return None
        finally:
            done.set()

    def _body(self) -> bytes | None:
        """The request body, or None when its Content-Length is bad or past _MAX_BODY (the caller answers 413):
        int() took a negative length, and rfile.read(-1) then read until the client closed."""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if not 0 <= n <= _MAX_BODY:
            return None
        return self.rfile.read(n) if n else b""

    def _too_large(self):
        return self._send(413, "text/plain; charset=utf-8",
                          f"Request body too large or its length unreadable (at most {_MAX_BODY // 2**20} MB)\n")

    def do_OPTIONS(self):
        if self._refused():
            return
        if not _is_api(urlparse(self.path).path):           # no CORS for the page's own endpoints
            return self._send(403, "text/plain; charset=utf-8", "Forbidden: not an API endpoint\n")
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        # as Overpass (web_output.cc): whatever headers the browser asks to send; Bypass allowed only Content-Type
        self.send_header("Access-Control-Allow-Headers", self.headers.get("Access-Control-Request-Headers") or "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Access-Control-Allow-Private-Network", "true")   # not in Overpass: Chrome asks for it
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if self._refused():
            return
        self.app.follow_swap()                         # another process may have updated the library
        u = urlparse(self.path)
        if u.path in _STATIC:
            return self._static(*_STATIC[u.path])
        route = _GET_ROUTES.get(u.path)
        if route is None:
            return self._send(404, "text/plain", "not found\n")
        return route(self, u.query, parse_qs(u.query))

    def _json(self, obj, status: int = 200):
        return self._send(status, "application/json", json.dumps(obj, ensure_ascii=False))

    def _get_regions(self, q: dict):
        try:
            lat, lon = (float((q.get(k) or [""])[0]) for k in ("lat", "lon"))
        except ValueError:
            return self._json({"ok": False, "error": "lat and lon needed"})
        return self._json(self.app.regions_near(lat, lon))

    def _get_tags(self, q: dict):
        key = (q.get("key") or [None])[0]
        try:
            limit = int((q.get("limit") or ["10"])[0])
        except ValueError:
            limit = 10
        return self._json(self.app.tag_suggest(_query_box(q), key, (q.get("prefix") or [""])[0], limit))

    def _get_estimate(self, q: dict):
        try:
            bbox = _floats((q.get("bbox") or [""])[0], 4)
        except ValueError as ex:
            return self._json({"ok": False, "error": str(ex)})
        return self._json(self.app.estimate(bbox))

    def do_PUT(self):
        """Overpass reads the body for any method but GET, HEAD and OPTIONS (cgi_get_to_text), so a PUT of the
        raw query works there: osm2city sends its queries so (`httpx.put`, osm2city/utils/osmparser.py). Only
        /api/interpreter takes it here (not in the CORS preflight's methods: browsers can't send it cross-site)."""
        if self._refused():
            return
        if urlparse(self.path).path != "/api/interpreter":
            return self._send(405, "text/plain; charset=utf-8", "method not allowed\n", {"Allow": "GET, POST"})
        self.app.follow_swap()
        raw = self._body()
        if raw is None:
            return self._too_large()
        return self._interpreter(*overpass_input("", raw.decode("utf-8", "replace")))

    def do_POST(self):
        if self._refused():
            return
        self.app.follow_swap()                         # another process may have updated the library
        u = urlparse(self.path)
        raw = self._body()
        if raw is None:
            return self._too_large()
        if u.path in PLAN_ROUTES:                     # the Run dialog's plan
            return self._json(PLAN_ROUTES[u.path](self.app, raw))
        route = _POST_ROUTES.get(u.path)
        if route is None:
            return self._send(404, "text/plain", "not found\n")
        return route(self, raw)

    def _post_stop(self, raw):
        self.app.stop()                                # no lock: the running query holds it
        return self._json({"ok": True})

    def _post_load(self, raw):
        try:
            req = json.loads(raw or b"{}")
            r = self.app.cancel() if req.get("cancel") else self.app.start_load(req.get("bbox") or [])
        except (ValueError, TypeError) as e:
            r = {"ok": False, "error": f"bad request: {e}"}
        return self._json(r)

    def _post_data(self, raw):
        """The library folder's actions: open, delete, update, discard (a stopped region add), add-region."""
        try:
            req = json.loads(raw or b"{}")
            act = req.get("action")
            action = {"open": lambda: self.app.open_library(req.get("name", "")),
                      "delete": lambda: self.app.delete_library(req.get("name", "")),
                      "update": lambda: self.app.start_update(req.get("name", "")),
                      "discard": lambda: self.app.discard_pending(req.get("name", "")),
                      "add-region": lambda: self.app.start_add_region(req.get("region", ""))}.get(act)
            r = action() if action else {"ok": False, "error": f"unknown action {act!r}"}
        except (ValueError, TypeError, OSError) as e:
            r = {"ok": False, "error": str(e)}
        return self._json(r)

    # ---- endpoints
    def _static(self, name: str, ctype: str):
        with open(os.path.join(_WEB, name), "rb") as f:
            self._send(200, ctype, f.read(), {"Cache-Control": "no-cache"})

    def _interpreter(self, query: str, params: dict):
        """`params` as overpass_input gives them. `bbox` (Overpass's w,s,e,n) also fills in Turbo's {{bbox}},
        and `center=lat,lon` its {{center}}, for queries written for Turbo."""
        if not query.strip():                  # user_interface.cc get_xml_cgi
            why = "Your input is empty." if not query else "Your input contains only whitespace."
            return self._send(400, "text/html; charset=utf-8", _error_page("encoding error: " + why))
        size = len(query.encode("utf-8"))
        if size > _MAX_QUERY:                  # user_interface.cc, its wording; parsing isn't on the query's clock
            return self._send(400, "text/html; charset=utf-8", _error_page(
                f"encoding error: Input Input too long (length: {size}). The maximum query length is "
                f"{_MAX_QUERY / 2**20:g} MB."))
        jsonp = params.get("jsonp") or None
        if jsonp and not re.fullmatch(r"[A-Za-z0-9_.]+", jsonp):
            return self._send(400, "text/html; charset=utf-8", _error_page(
                'encoding error: Parameter "jsonp" must contain only letters, digits, or the underscore.'))
        early = _EarlyAnswer.for_query(self, query, jsonp)
        stream = early if early is not None and self.command != "HEAD" else None
        try:
            wsen = _floats(params.get("bbox"), 4)
            bbox = (wsen[1], wsen[0], wsen[3], wsen[2]) if wsen else None
            center = _floats(params.get("center"), 2)

            def run(gone):
                if early is not None:
                    early.start(gone)
                return self.app.run(query, bbox, center, default_format="xml", client=self.client_address[0],
                                    cancelled=gone, quickosm=self._from_quickosm(params), stream=stream,
                                    conn=self.connection)
            r = self._watching(run)
            if r is None:                      # the client hung up: nobody to answer
                return early and early.stop()
        except Exception as e:
            if getattr(e, "streamed", False):  # a big answer had begun: the engine ended it with the remark
                early.end_stream()
                print(f"error in {self.client_address[0]}'s streamed answer: {e}", file=sys.stderr, flush=True)
                return None
            if isinstance(e, RuntimeQLError):
                if e.answer is not None:      # as Overpass: HTTP 200, the output so far and the error as a remark
                    ctype = _api_type(e.answer["content_type"], jsonp)
                    body = _jsonp(jsonp, e.answer["body"]) if ctype == "application/javascript" else e.answer["body"]
                    return early and early.finish(body) or self._send(200, ctype, body)
                return early and early.finish_error(str(e)) or self._send(400, "text/html; charset=utf-8",
                                                                          _error_page(str(e)))
            if isinstance(e, (QLError, ValueError)):
                msg = str(e)
                if isinstance(e, Unsupported):
                    msg = "static error: " + msg
                return early and early.finish_error(msg) or self._send(400, "text/html; charset=utf-8",
                                                                       _error_page(msg))
            traceback.print_exc()                                 # engine bug: report, keep serving
            msg = f"runtime error: {type(e).__name__}: {e}"
            return early and early.finish_error(msg) or self._send(500, "text/html; charset=utf-8", _error_page(msg))
        for n in r.get("notes") or []:          # clients don't show Bypass's notes (JSON's `bypass` field, XML
            print(f"note for {self.client_address[0]}: {n}", file=sys.stderr, flush=True)   # comments): the terminal does
        if r.get("streamed"):                   # a big answer, written as it was made
            return early.end_stream()
        ctype = _api_type(r["content_type"], jsonp)
        body = _jsonp(jsonp, r["body"]) if ctype == "application/javascript" else r["body"]
        if early is not None and early.finish(body):
            return
        return self._send(200, ctype, body, {"X-Bypass-Ms": str(r["ms"])})

    def _from_quickosm(self, params: dict) -> bool:
        """QuickOSM names itself with `info=QgisQuickOSMPlugin`; it POSTs the query and leaves that in the URL."""
        url = parse_qs(urlparse(self.path).query).get("info", [])
        return params.get("info") == "QgisQuickOSMPlugin" or "QgisQuickOSMPlugin" in url

    def _kill(self):
        """Overpass's kill_my_queries (a shell script in its cgi-bin): stops this client's running query.
        Overpass Turbo calls it when the user presses Stop."""
        ip = self.client_address[0]
        if self.app.running_client == ip and self.app.engine is not None:
            self.app.stop()
            text = f"Killing query (pid {os.getpid()}) from IP {ip} ...\nDone!\n"
        else:
            text = f"No query running from IP {ip}\n"
        return self._send(200, "text/plain; charset=utf-8", text)

    def _status(self):
        now = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        body = (f"Connected as: 0\nCurrent time: {now}\nAnnounced endpoint: none\nRate limit: 0\n"
                f"1 slots available now.\nCurrently running queries (pid, space limit, time limit, start time):\n")
        self._send(200, "text/plain; charset=utf-8", body)

    def _ui_run(self, raw: bytes):
        try:
            req = json.loads(raw or b"{}")
            bbox = tuple(req["bbox"]) if req.get("bbox") else None
            center = tuple(req["center"]) if req.get("center") else None
            r = self._watching(lambda gone: self.app.run(req.get("query", ""), bbox, center, cancelled=gone,
                                                         default_format=req.get("default_format", "xml")))
            if r is None:                      # the page went away
                return
            out = {"ok": True, "ms": r["ms"], "content_type": r["content_type"], "format": r["format"],
                   "body": r["body"], "query": r["query"], "notes": r["notes"],
                   "elements": r["result"].get("elements", [])}
        except IncompleteData as e:
            out = {"ok": False, "kind": "incomplete", "error": str(e), "bbox": e.bbox}
        except QueryStopped as e:
            out = {"ok": False, "kind": "stopped", "error": str(e)}
        except Unsupported as e:
            out = {"ok": False, "kind": "unsupported", "error": str(e)}
        except QLError as e:
            out = {"ok": False, "kind": "error", "error": str(e)}
        except Exception as e:
            traceback.print_exc()
            out = {"ok": False, "kind": "crash", "error": f"{type(e).__name__}: {e}"}
        self._send(200, "application/json", json.dumps(out, ensure_ascii=False))



def _query_box(q: dict):
    try:
        return _floats((q.get("bbox") or [""])[0], 4)
    except ValueError:
        return None


# GET and POST endpoints: (handler, raw query string, parsed query) and (handler, body)
_GET_ROUTES = {
    "/api/interpreter": lambda h, qs, q: h._interpreter(*overpass_input(qs, "")),
    "/api/kill_my_queries": lambda h, qs, q: h._kill(),
    "/api/status": lambda h, qs, q: h._status(),
    "/api/licence": lambda h, qs, q: h._json(h.app.licence_info()),
    "/api/timestamp": lambda h, qs, q: h._send(200, "text/plain", (h.app.data_time() or "") + "\n"),
    "/bypass/info": lambda h, qs, q: h._json(h.app.info()),
    "/bypass/load": lambda h, qs, q: h._json(h.app.job_status()),
    "/bypass/data": lambda h, qs, q: h._json(h.app.data()),
    "/bypass/regions": lambda h, qs, q: h._get_regions(q),
    "/bypass/tags": lambda h, qs, q: h._get_tags(q),
    "/bypass/place": lambda h, qs, q: h._json({"name": h.app.place_name(_query_box(q))}),
    "/bypass/estimate": lambda h, qs, q: h._get_estimate(q),
}
_POST_ROUTES = {
    "/api/interpreter": lambda h, raw: h._interpreter(*overpass_input("", raw.decode("utf-8", "replace"))),
    "/api/kill_my_queries": lambda h, raw: h._kill(),
    "/bypass/run": lambda h, raw: h._ui_run(raw),
    "/bypass/stop": lambda h, raw: h._post_stop(raw),
    "/bypass/load": lambda h, raw: h._post_load(raw),
    "/bypass/data": lambda h, raw: h._post_data(raw),
}

def open_in_browser(port: int):
    """The page of the Bypass serving on this computer's `port`, in the default browser."""
    import webbrowser
    webbrowser.open(f"http://127.0.0.1:{port}/")


def bypass_at(port: int) -> bool:
    """Is Bypass serving on this computer's `port`? (Its /bypass/info answers with a version and a library.)"""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/bypass/info", timeout=2) as r:
            info = json.loads(r.read())
        return isinstance(info, dict) and "version" in info and "gol" in info
    except (OSError, ValueError):
        return False


def _title_window():
    """Call the terminal window Bypass, so a user knows which window to close."""
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleTitleW("Bypass")
        except (AttributeError, OSError):
            pass
    elif sys.stdout.isatty():
        print("\033]0;Bypass\007", end="", flush=True)


class Server(ThreadingHTTPServer):
    """The HTTP server, with room for clients that connect at once. socketserver's default listen backlog is
    5: with 6 or more connecting together (OSMnx in parallel) the OS resets some connections, so a
    query dies on "Connection reset by peer", or OSMnx's /api/status check fails and it pauses 60 s. Queries
    still run one at a time (App.lock); the others wait in the queue.

    On Windows, SO_REUSEADDR (http.server's default) lets a second server bind a port another one is listening
    on, and connections then go to either: there the port is taken exclusively, so a second `bypass serve` fails
    to bind like elsewhere (and `--open` opens the first one's page)."""
    request_queue_size = 128
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def serve(gol: str, *, host: str = "127.0.0.1", port: int = 8765, bundle: str | None = None,
          gol_tool: str | None = None, max_load_deg2: float = 4.0, geofabrik: bool = False,
          ignore_timeouts: bool = False, meta_as_body: bool = False, max_memory_mb: int | None = None,
          open_page: bool = False):
    """Serve the library (the Overpass API, the page) until interrupted; the options are App's. `open_page`: open
    the page in the browser once it's served (the desktop shortcut), in a window titled Bypass."""
    if os.path.exists(gol):
        print(f"Opening {os.path.basename(gol)} ({os.path.getsize(gol) / 1e9:.1f} GB) …", flush=True)
    try:
        app = App(gol, bundle=bundle, gol_tool=gol_tool, max_load_deg2=max_load_deg2, geofabrik=geofabrik,
                  ignore_timeouts=ignore_timeouts, meta_as_body=meta_as_body, max_memory_mb=max_memory_mb)
    except QLError as e:                      # a file that isn't a library
        print(f"error: {e}", file=sys.stderr)
        return 2
    local = host in _LOOPBACK
    # this server's own handler class: setting the shared one left it set for whatever served next in the same
    # process (a failed start, the tests)
    handler = type("Handler", (Handler,), {"app": app, "allowed_hosts": loopback_hosts(port) if local else None,
                                           "local_only_admin": not local,
                                           "page_hosts": None if local else loopback_hosts(port)})
    srv = Server((host, port), handler)
    info = app.info()
    what = (f"{info['gol']} (revision {info.get('revision')})" if info["loaded"]
            else f"{info['gol']} (empty: Map data in the page gets data)")
    print(f"Bypass {__version__} serving {what} on http://{host}:{port}/  -- Overpass API at "
          f"http://{host}:{port}/api/interpreter", flush=True)
    if bundle and not info.get("planet"):        # the planet has everything: no areas to load (the page offers none)
        print(f"Loading areas from {bundle} with {app.gol_tool or 'GOL Tool (not found!)'}", flush=True)
    if ignore_timeouts:
        print("Queries run to the end, whatever their [timeout:] (--ignore-timeouts); Stop, or a client that "
              "hangs up, still ends one.", flush=True)
    if meta_as_body:
        print("out meta is answered as out body, without versions, timestamps or users (--meta-as-body): for "
              "reading only; an editor can't upload changes made to these objects.", flush=True)
    if not local:
        print(f"Serving others: answers carry the ODbL notice, and /api/licence says where the data comes from. "
              f"{licence.NOTICE}", flush=True)
    if open_page:
        _title_window()
        print("Close this window to stop Bypass.", flush=True)
        threading.Timer(0.5, open_in_browser, (port,)).start()     # once serve_forever is listening
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
