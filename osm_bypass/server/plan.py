# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""The page's Run, when nothing on this computer covers the query's area.

Before a query runs, the page asks `run_plan`: run it here (the open library covers its area, or most of it),
or put the choices to the user in a "Where should this run?" dialog, each with its size: load the area from
the planet bundle, add a Geofabrik region, or the planet (a terminal command).
Never public Overpass. Nothing is fetched until the user picks a choice, except what sizing needs: the
bundle's tile table, a `HEAD` per region.

Mixed into server.App (needs engine, gol, data_dir, lock, info(), estimate(), _areas_geom, _bundle, bundle,
_closed_for_update, max_load_deg2, gol_tool, geofabrik, _region_index, _region_rows, _planet_offer).
"""

from __future__ import annotations

import glob
import math
import os

from osm_bypass.data import planet
from osm_bypass.language import ql, turbo
from osm_bypass.geo.antimeridian import bbox_parts

EARTH_M_PER_DEG = 111_320.0     # metres per degree of latitude, for an `around` circle's box
MOSTLY_COVERED = 0.5          # the open library covers at least this share of the query's box: just run it
ACROSS_COVERED = 0.8          # or spans this share of its width or of its height (Chile, Greater London in a wide view)
REGIONS_OFFERED = 3           # Geofabrik regions containing the whole area, smallest first
WORLD = (-90.0, -180.0, 90.0, 180.0)


def program_box(prog: ql.Program):
    """(s, w, n, e) around a program's explicit boxes, circles and polygons; None when it has none; "named"
    when it uses areas by name or ID (resolved only when it runs)."""
    boxes, named = [], False

    def visit(x):
        nonlocal named
        if isinstance(x, ql.Bbox):
            boxes.extend(bbox_parts(x.s, x.w, x.n, x.e))      # west > east: across the 180° meridian
        elif isinstance(x, ql.Around) and x.coords:
            boxes.extend(_circle_box(lat, lon, x.radius) for lat, lon in x.coords)
        elif isinstance(x, ql.Poly) and x.coords:
            lats, lons = [c[0] for c in x.coords], [c[1] for c in x.coords]
            boxes.append((min(lats), min(lons), max(lats), max(lons)))
        elif isinstance(x, (ql.InArea, ql.AreaIds)) or (isinstance(x, ql.Query) and x.types == "area"):
            named = True
        if hasattr(x, "__dataclass_fields__"):
            for f in x.__dataclass_fields__:
                visit(getattr(x, f))
        elif isinstance(x, (list, tuple)):
            for y in x:
                visit(y)
    visit(prog.settings.get("bbox"))
    visit(prog.statements)
    if boxes:
        return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))
    return "named" if named else None


def _circle_box(lat, lon, metres):
    dlat = metres / EARTH_M_PER_DEG
    dlon = metres / (EARTH_M_PER_DEG * max(math.cos(math.radians(lat)), 1e-6))
    return lat - dlat, lon - dlon, lat + dlat, lon + dlon


def describe_box(box) -> str:
    if box is None or _area_deg2(box) > 0.5 * _area_deg2(WORLD):
        return "the whole world"
    s, w, n, e = box
    wkm = (e - w) * 111.32 * math.cos(math.radians((s + n) / 2))
    hkm = (n - s) * 111.32
    km = lambda v: f"{v:,.0f}" if v >= 10 else f"{v:.1f}"
    return f"{km(wkm)} × {km(hkm)} km"


def _area_deg2(b) -> float:
    return max(b[2] - b[0], 0) * max(b[3] - b[1], 0)


def _deg2_box(box, deg2: float):
    """A square of `deg2` square degrees at the box's centre (the equator for the world), to put it in km."""
    lat = 0.0 if box is None else (box[0] + box[2]) / 2
    side = math.sqrt(deg2)
    return (lat - side / 2, -side / 2, lat + side / 2, side / 2)


def _spanned(intervals) -> float:
    """The length of the union of (lo, hi) intervals."""
    total, end = 0.0, None
    for lo, hi in sorted(intervals):
        if end is None or lo > end:
            total += hi - lo
            end = hi
        elif hi > end:
            total += hi - end
            end = hi
    return total


def library_extent(meta: dict):
    """Where a library has data by its .json, in lon/lat: everywhere for the planet, a region's outline, or the boxes
    its areas were loaded with (a load brings whole tiles, so the data reaches somewhat beyond them); None for a GOL
    with no such record, or one that can't be read."""
    from shapely.geometry import box as sbox, shape
    from shapely.ops import unary_union
    from osm_bypass.data import bundle_areas
    try:
        if meta.get("source") == planet.SOURCE:
            return sbox(-180, -90, 180, 90)
        if meta.get("outline"):
            return shape(meta["outline"])
        boxes = bundle_areas.boxes(meta)
        return unary_union([sbox(w, s, e, n) for s, w, n, e in boxes]) if boxes else None
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def share_covered(ext, box) -> float:
    """How much of the box (s, w, n, e) an extent (lon/lat) covers, as a planar share in degrees; a box with no area
    (a point, a line) counts as covered or not."""
    if ext is None or ext.is_empty:
        return 0.0
    from shapely.geometry import box as sbox
    s, w, n, e = box
    b = sbox(w, s, e, n)
    if b.area == 0:
        return 1.0 if ext.covers(b) else 0.0
    return ext.intersection(b).area / b.area


def mostly_covers(ext, box) -> bool:
    """Does a library's extent (lon/lat) cover enough of the box (s, w, n, e) to just run a query there? At least
    MOSTLY_COVERED of its area, or ACROSS_COVERED of its width or of its height (the part of the box the data
    reaches across, gaps left out): a narrow country, or Greater London in a 74 x 50 km view (42 % of the area,
    90 % of the height), shouldn't ask where to run."""
    if share_covered(ext, box) >= MOSTLY_COVERED:
        return True
    from shapely.geometry import box as sbox
    s, w, n, e = box
    part = ext.intersection(sbox(w, s, e, n))
    if part.is_empty:
        return False
    pieces = [g.bounds for g in getattr(part, "geoms", [part]) if not g.is_empty]
    return (_spanned([(p[0], p[2]) for p in pieces]) >= ACROSS_COVERED * (e - w)
            or _spanned([(p[1], p[3]) for p in pieces]) >= ACROSS_COVERED * (n - s))


class PlanMixin:
    _extent_cache = None               # (engine, shapely extent in lon/lat)

    # ---- where the open library has data
    def _extent(self):
        """Where the open library has data, in lon/lat: its outline (a region), or for areas loaded from a bundle the
        outlined part of the map (App._areas_geom: from the planet bundle everywhere every tile is loaded, open sea
        included; otherwise within loaded tiles of zoom 8), or for a whole GOL tile_extent. So the rule
        that a view mostly covered just runs (_covered) measures what the map shows. Where the view reaches a tile
        that isn't loaded, the run says so (partial._coverage_note)."""
        e = self.engine
        if e is None:
            return None
        if self._extent_cache is None or self._extent_cache[0] is not e:
            from shapely.geometry import shape
            from shapely.ops import unary_union
            from osm_bypass.engine.elements import shape_to_lonlat
            from osm_bypass.data.library import read_meta, tile_extent
            meta = read_meta(self.gol)
            ext = (shape(meta["outline"]) if meta.get("outline")
                   else shape_to_lonlat(unary_union(self._areas_geom(e))) if e.coverage is not None
                   else tile_extent(e))
            self._extent_cache = (e, ext)
        return self._extent_cache[1]

    def _nothing_to_load(self, box) -> bool:
        """Does the open library, loaded from the bundle, already hold every tile with data the bundle has for the
        box? Then its answer there is complete, however little of the box _extent covers (from another bundle
        _extent leaves out gaps under coarse tiles, where there's nothing left to load)."""
        from osm_bypass.data.bundle_areas import SOURCE
        from osm_bypass.data.library import read_meta
        meta = read_meta(self.gol)
        if meta.get("source") != SOURCE or not getattr(self, "bundle", None):
            return False
        try:
            info = self._bundle()
        except Exception:                               # the bundle can't be read: put the choices to the user
            return False
        if meta.get("tileset") != info.guid:
            return False
        return info.estimate([box], have=meta.get("tips", []))["tiles"] == 0

    def _covered(self, box) -> bool:
        """Does the open library cover enough of the box to just run the query? (mostly_covers)"""
        if self.info().get("planet"):
            return True
        return mostly_covers(self._extent(), box)

    def _libraries_here(self, box) -> list:
        """The other libraries in the folder that cover the box as the open one would have to (mostly_covers): a
        region by its outline, areas by their boxes, the planet everywhere. Most covered first, as
        [{"name", "region"}] (region: its place's name, if it has one), for the Run dialog's Open."""
        if box is None:
            return []
        from osm_bypass.data.library import read_meta
        out = []
        for path in sorted(glob.glob(os.path.join(self.data_dir, "*.gol"))):
            if os.path.abspath(path) == os.path.abspath(self.gol):
                continue
            meta = read_meta(path)
            ext = library_extent(meta)
            if ext is not None and mostly_covers(ext, box):
                here = {"name": os.path.basename(path), "region": meta.get("region_name")}
                out.append((-share_covered(ext, box), here))
        return [x for _, x in sorted(out, key=lambda t: t[0])]

    def _share_covered(self, box) -> float:
        """How much of the box (a planar share in degrees) the open library covers."""
        if self.info().get("planet"):
            return 1.0
        return share_covered(self._extent(), box)

    # ---- the plan
    def _program(self, query: str, bbox, center):
        with self.lock:
            x = self.engine.expand(query, bbox, center, None) if self.engine is not None \
                else turbo.expand(query, bbox=bbox, center=center)
        return ql.parse(x.text)

    def run_plan(self, query: str, bbox=None, center=None, options: bool = False) -> dict:
        """{"run": True} to run here as usual; otherwise why not, and the choices with their sizes."""
        try:
            prog = self._program(query, bbox, center)
        except (ql.QLError, ValueError):
            return {"run": True}                       # the run itself reports the error
        area = program_box(prog)
        lib = self.info().get("region") or self.info().get("gol", "").removesuffix(".gol")
        out = {"run": True, "library": lib}
        if self.engine is None:
            if self._closed_for_update():
                return out                             # run() says it's being updated
            out.update(run=False, why="no_library")
        elif area == "named":
            return out                                 # resolved by the library when it runs
        elif area is None:
            if self.info().get("planet"):
                return out
            out.update(no_area=True)                   # runs here, with a note that it searched only `lib`
        else:
            if self._covered(area) or self._nothing_to_load(area):
                return out
            share = self._share_covered(area)
            out.update(run=False, why="outside" if share == 0 else "mostly_outside", covered_share=round(share, 3))
        box = area if isinstance(area, tuple) else None
        out.update(area=list(box) if box else None, where=describe_box(box))
        if not out["run"]:
            out["here"] = self._libraries_here(box)
        if not out["run"] or options:
            out["options"] = self._options(prog, box)
        if not out["run"]:
            self._add_load_target(out["here"], out["options"]["load"])
        return out

    def _add_load_target(self, here: list, est: dict) -> None:
        """An area library that already holds every tile the view needs (the load estimate: nothing to fetch, nothing
        to merge) is here too, first, though the view reaches past the boxes it was loaded with (a load brings whole
        tiles, so a place it holds is rarely inside its box when the user comes back to it)."""
        from osm_bypass.data.library import read_meta
        if not (est.get("ok") and est.get("known") and not est.get("tiles") and not est.get("merges")
                and not est.get("new") and est.get("gol") and est["gol"] != os.path.basename(self.gol)):
            return
        if any(h["name"] == est["gol"] for h in here):
            here.sort(key=lambda h: h["name"] != est["gol"])
            return
        meta = read_meta(os.path.join(self.data_dir, est["gol"]))
        here.insert(0, {"name": est["gol"], "region": meta.get("region_name")})

    def _options(self, prog, box) -> dict:
        return {"load": self._load_option(box), "regions": self._region_options(box), "region_info": self._region_info(),
                "planet": self._planet_option()}

    def _region_info(self) -> dict:
        """What the page's add-a-region dialogs need besides the region (as regions_near gives them)."""
        from osm_bypass.data import geofabrik, goltool
        return {"geofabrik": bool(getattr(self, "geofabrik", False)), "gol_tool": bool(self.gol_tool),
                "source": geofabrik.source_name(),
                "guidance": geofabrik.GUIDANCE_URL if geofabrik.is_geofabrik() else None,
                "gol_tool_size": goltool.build_for_this_computer()[1] if not self.gol_tool else None}

    def _load_option(self, box) -> dict:
        too_big = box is None or _area_deg2(box) > self.max_load_deg2
        if too_big:                                     # explains the greyed row: the page loads up to a county or so
            return {"ok": False, "too_big": True,
                    "error": f"Too big ({describe_box(box)}). Zoom in to about "
                             f"{describe_box(_deg2_box(box, self.max_load_deg2))} or less."}
        try:
            return self.estimate(list(box))
        except Exception as e:                          # sizing must never break the dialog
            return {"ok": False, "error": f"Couldn't get the size: {e}"}

    def _region_options(self, box) -> list:
        if box is None or not getattr(self, "geofabrik", False):
            return []
        try:
            s, w, n, e = box
            hits = self._region_index().covering(s, w, n, e)[:REGIONS_OFFERED]
        except Exception:
            return []
        return self._region_rows(hits, unknown_size_too_big=True)    # the Run dialog offers only known sizes

    def _planet_option(self) -> dict | None:
        if self.info().get("planet"):
            return None
        try:
            return self._planet_offer()
        except Exception:
            return None


# ---- the page's endpoints (POST, this server's own page only: see server.Handler)

def handle_plan(app, raw: bytes) -> dict:
    import json
    try:
        req = json.loads(raw or b"{}")
        return app.run_plan(req.get("query", ""), _box(req.get("bbox")), _point(req.get("center")),
                            bool(req.get("options")))
    except (ValueError, TypeError) as e:
        return {"run": True, "error": f"bad request: {e}"}


def _box(v):
    return tuple(float(x) for x in v) if v else None


def _point(v):
    return tuple(float(x) for x in v) if v else None


ROUTES = {"/bypass/plan": handle_plan}
