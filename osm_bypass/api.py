# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Bypass from Python: everything the command line does, as functions that return objects.

    import osm_bypass as bypass
    lib = bypass.add_region("monaco")
    cafes = lib.overpass_query("nwr[amenity=cafe]; out center;")

Calling a function that downloads is the request to download: it says what it fetches and how big it is,
then fetches it, without asking again. Nothing here reads from the keyboard or exits; errors are
`BypassError` (or the engine's `QLError` for a query).

Arguments the functions share:
- `data`: the folder of libraries, by default ~/.osm-bypass/libraries.
- `say`: where messages go, a function taking one string (print by default; `say=lambda m: None` silences
  them): sizes and the licence before a download, GOL Tool's download, an old library's age warning.
- `progress(done, total)`: called as a download arrives, in bytes (`total` None when unknown).
- `gol_tool`: GOL Tool's path; by default `gol` on PATH, or the one Bypass installed (downloaded on first need).
"""
import os

from osm_bypass.engine.engine import Engine
from osm_bypass.data.folders import DEFAULT_DATA, data_folder
from osm_bypass.language.ql import QLError

REGION_DIFF_DAYS = 100    # Geofabrik keeps a region's daily diffs this long
REGION_WARN_DAYS = 60     # from here a region's library warns that it needs an update
OTHER_WARN_DAYS = 30      # the planet and bundle areas: warn from here
CLIENT = "python"          # the client name sent with downloads from Open Planet Data


class BypassError(Exception):
    """A download, build or update that didn't work; the message says why and what to do."""


def _say(msg: str):
    print(msg, flush=True)


def _data(data: str | None) -> str:
    return data_folder(data)


def _gol_tool(gol_tool: str | None, say) -> str:
    """GOL Tool, installed into ~/.osm-bypass on first use (checked against the SHA-256 GeoDesk published)."""
    from osm_bypass.data import goltool
    try:
        return goltool.find_or_install(gol_tool, yes=True, say=say)
    except goltool.GolToolError as e:
        raise BypassError(str(e)) from e


def _errors():
    """The exceptions the download and build modules raise, turned into BypassError by the functions below."""
    from osm_bypass.data import goltool
    from osm_bypass.data.regions import RegionError
    return RegionError, goltool.GolToolError, OSError, ValueError


# ---------------------------------------------------------------- results



def _with_tags(row: dict, tags: dict, own: tuple) -> dict:
    """The row with a column per tag; a tag named like one of the row's own columns goes in as tag:<key>."""
    for k, v in tags.items():
        row["tag:" + k if k in own else k] = v
    return row

class Result:
    """A query's answer. Iterate over it for the elements (Overpass JSON dicts: type, id, tags, lat/lon,
    nodes, members, geometry, …). `notes` are Bypass's notes on the answer (partial data, hints). `remark` is
    Overpass's remark, or None: a runtime error after the elements printed so far (a timeout), a warning such as
    "Filters too weak", or for an empty answer that the data isn't in this library. `json` is the whole answer
    as Overpass returns it."""

    def __init__(self, answer: dict):
        self.json = answer
        self.elements: list = answer.get("elements", [])
        self.notes: list = answer.get("bypass", {}).get("notes", [])
        self.remark: str | None = answer.get("remark")

    def __iter__(self):
        return iter(self.elements)

    def __len__(self):
        return len(self.elements)

    def __getitem__(self, i):
        return self.elements[i]

    def __repr__(self):
        return f"<Result: {len(self.elements)} elements{', ' + str(len(self.notes)) + ' notes' if self.notes else ''}>"

    def count(self) -> int:
        """`out count`'s total (the per-type counts are in the element's tags: nodes, ways, relations, areas)."""
        for e in self.elements:
            if e.get("type") == "count":
                return int(e.get("tags", {}).get("total", 0))
        raise BypassError("The answer has no count: the query needs `out count;`.")

    def to_geojson(self) -> dict:
        """A GeoJSON FeatureCollection (tags as properties, with @type and @id), credit included."""
        from osm_bypass.output.geojson import feature_collection
        return feature_collection(self.json)

    def to_dataframe(self):
        """A pandas DataFrame: one row per element, columns type, id, lat, lon and one per tag. A tag named like
        one of those columns goes in as tag:<key> (a relation's type tag is tag:type)."""
        import pandas as pd
        rows = []
        for e in self.elements:
            row = {"type": e.get("type"), "id": e.get("id")}
            c = e.get("center") or e
            if "lat" in c:
                row.update(lat=c["lat"], lon=c["lon"])
            rows.append(_with_tags(row, e.get("tags") or {}, ("type", "id", "lat", "lon")))
        return pd.DataFrame(rows)

    @property
    def __geo_interface__(self) -> dict:
        """The answer as a GeoJSON FeatureCollection, so shapely, GeoPandas, folium and others take a Result as it is."""
        return self.to_geojson()

    def to_geodataframe(self):
        """A GeoPandas GeoDataFrame in EPSG:4326 indexed by (element, id) as OSMnx's features: a geometry column and
        one column per tag (a tag named geometry is tag:geometry). Ways and relations get the geometry the query output (out geom, or >; for the nodes):
        closed ways with area tags polygons as Overpass decides, multipolygon and boundary relations (multi)polygons
        (repaired with make_valid), other relations their members. An element with several parts gets one row each."""
        import geopandas as gpd
        import pandas as pd
        from shapely import make_valid
        from shapely.geometry import shape
        rows, index = [], []
        for f in self.to_geojson()["features"]:
            props = dict(f["properties"])
            g = shape(f["geometry"])
            if not g.is_valid:
                g = make_valid(g)
            index.append((props.pop("@type"), props.pop("@id")))
            rows.append(_with_tags({"geometry": g}, props, ("geometry",)))
        mi = pd.MultiIndex.from_tuples(index, names=["element", "id"])
        if not rows:
            return gpd.GeoDataFrame({"geometry": []}, geometry="geometry", crs="EPSG:4326", index=mi)
        return gpd.GeoDataFrame(rows, geometry="geometry", crs="EPSG:4326", index=mi)

    def to_xml(self) -> str:
        """The answer as OSM XML (what Overpass's [out:xml] returns)."""
        from osm_bypass.output.render import to_xml
        return to_xml(self.json)

    def to_graph(self, **options):
        """An OSMnx street graph (networkx MultiDiGraph) from the answer's ways and nodes, through
        osmnx.graph_from_xml; `options` go to it (simplify, retain_all, bidirectional). The query must output
        the ways' nodes: `way[highway](...); (._; >;); out;`. Needs osmnx."""
        import tempfile
        import osmnx as ox
        ids = {e["id"] for e in self.elements if e.get("type") == "node"}
        if not any(e.get("type") == "way" for e in self.elements):
            raise BypassError("The answer has no ways: query the streets, e.g. `way[highway](...); (._; >;); out;`.")
        if any(n not in ids for e in self.elements if e.get("type") == "way" for n in e.get("nodes", [])):
            raise BypassError("The answer lacks the ways' nodes: add them with `(._; >;); out;`.")
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "answer.osm")
            with open(path, "w", encoding="utf-8") as f:
                f.write(self.to_xml())
            return ox.graph_from_xml(path, **options)


# ---------------------------------------------------------------- libraries


class Library:
    """One library (a .gol file): query it, update it. `say` gets its age warning (once), when it's old."""

    def __init__(self, path: str, gol_tool: str | None = None, say=_say):
        if not os.path.exists(path):
            raise BypassError(f"No library at {path}.")
        self.path = os.path.abspath(path)
        self.name = os.path.basename(path)[:-4]
        self._gol_tool = gol_tool
        self._engine: Engine | None = None
        self._key = None                 # which file the engine opened (library.file_key)
        self._warned = False             # the age warning is said once per Library
        self._say = say

    def __repr__(self):
        return f"<Library {self.name}: {self.path}>"

    @property
    def engine(self) -> Engine:
        """The query engine on this library: opened on first use, and again once the file has changed (an
        update, a load_area into it, another process), as the server does: GeoDesk gives the store already open for
        a path, the old file after a swap, while anything refers to it, so the path itself could give the old data
        (library.open_engine)."""
        from osm_bypass.data.library import file_key, open_engine
        if self._engine is None or file_key(self.path) != self._key:
            from osm_bypass.data.library import gol_info
            from osm_bypass.server.server import find_gol_tool
            self._engine, self._key = open_engine(self.path, "api")
            self._engine.remark_outside = True     # as the HTTP API's: an empty answer says what's missing
            self._engine.data_time = gol_info(find_gol_tool(self._gol_tool), self.path).get("data_time")
            warning = None if self._warned else self.age_warning()
            if warning:
                self._say(warning)
                self._warned = True
        return self._engine

    @property
    def features(self):
        """The library as geodesk.Features, for GOQL and GeoDesk's own methods: lib.features("na[amenity=cafe]").
        The engine's, so it follows the file as the queries do."""
        return self.engine.w

    def _data_time(self) -> str | None:
        try:
            return self.engine.data_time or self.meta.get("data_time")
        except Exception:
            return self.meta.get("data_time")

    def _data_time_text(self) -> str:
        t = self._data_time()
        return f" (data from {t[:10]})" if t else ""

    def age_warning(self, now: float | None = None) -> str | None:
        """A line telling the user to update when the library is old, or None. Geofabrik keeps a region's daily
        diffs for 100 days: past REGION_WARN_DAYS it says to update, past that it says a new download is needed.
        The planet and bundle areas: past their WARN_DAYS it says to update."""
        import time
        from datetime import datetime
        from osm_bypass.data import bundle_areas
        t = self.engine.data_time if self._engine is not None else self.meta.get("data_time")
        if not t:
            return None
        try:
            age = ((now or time.time()) - datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp()) / 86400
        except ValueError:
            return None
        days, source = int(age), self.meta.get("source")
        if source == "geofabrik":
            if age > REGION_DIFF_DAYS:
                return (f"{self.name}'s data is from {t[:10]}, {days} days ago. Its daily updates are kept for "
                        f"{REGION_DIFF_DAYS} days, so lib.update() may not be able to catch up: if it fails, delete "
                        f"{self.path} and call add_region again.")
            if age > REGION_WARN_DAYS:
                return (f"{self.name}'s data is from {t[:10]}, {days} days ago. Update it with lib.update() within "
                        f"{REGION_DIFF_DAYS - days} days: after {REGION_DIFF_DAYS} days it needs a new download.")
        elif source in ("planet", bundle_areas.SOURCE) and age > OTHER_WARN_DAYS:
            how = ("lib.update() (if it's months behind, downloading the planet again may be quicker)"
                   if source == "planet" else "lib.update() (it loads the areas again from the latest release)")
            return f"{self.name}'s data is from {t[:10]}, {days} days ago. Update it with {how}."
        return None

    @property
    def meta(self) -> dict:
        """What Bypass recorded about the library: where it came from, its data time, its areas."""
        from osm_bypass.data.library import read_meta
        return read_meta(self.path)

    def overpass_query(self, ql: str, bbox=None, center=None) -> Result:
        """Run Overpass QL. bbox=(south, west, north, east) and center=(lat, lon) fill {{bbox}} and {{center}}."""
        return Result(self.engine.run(ql, bbox, center))

    def overpass_query_text(self, ql: str, bbox=None, center=None) -> str:
        """Run Overpass QL and return the answer as text in its [out:json|xml|csv] format (JSON without one)."""
        return self.engine.run_text(ql, bbox, center)[1]

    def update(self, hourly: bool = False, minutely: bool = False, in_place: bool | None = None, force: bool = False,
               say=_say) -> str:
        """Bring the library up to date: small diffs, or for an area from the planet bundle its new daily release.
        Returns the result: a line per step (per day and stream for the planet), and one more if the place index was
        rebuilt.
        - `hourly`, `minutely` (the planet): after the daily diffs, also the hourly ones up to the last hour, or
          the minutely ones up to the last minute; a few minutes of CPU each on the planet (a recent Mac).
        - `in_place`: True updates the library itself (nothing else may have it open meanwhile), False a copy that
          replaces it when complete (other processes keep querying, but it needs free space for every page the update
          rewrites: the library's size again without copy-on-write). None (the default): a copy only where the file
          system clones and there's plenty of free space, else in place (regions.update_mode).
        - `force`: check again even if it was checked within the last hour (diffs) or day (a bundle area).
        - `say`: where messages go (print by default), such as the GOL Tool download's."""
        from osm_bypass.data.updates import update_one
        tool = _gol_tool(self._gol_tool, say)
        self._engine = None                      # reopened on next use, on the new data (engine)
        try:
            return update_one(self.path, tool, CLIENT, force, hourly, minutely, in_place)
        except _errors() as e:
            raise BypassError(str(e)) from e


def open_library(path_or_name: str, data: str | None = None, say=_say) -> Library:
    """A library by its .gol path, or by name in `data`."""
    path = path_or_name if path_or_name.endswith(".gol") else os.path.join(_data(data), path_or_name + ".gol")
    return Library(path, say=say)


def libraries(data: str | None = None, say=_say) -> list[Library]:
    """The libraries in a folder."""
    folder = _data(data)
    if not os.path.isdir(folder):
        return []
    return [Library(os.path.join(folder, f), say=say) for f in sorted(os.listdir(folder))
            if f.endswith(".gol") and not f.startswith(".")]


# ---------------------------------------------------------------- getting data


def add_region(region: str, data: str | None = None, keep_pbf: bool = False, gol_tool: str | None = None,
               progress=None, say=_say) -> Library:
    """Download one Geofabrik region (an ID or name, e.g. "monaco" or "greater-london") once and build an
    updatable library from it. If the region is there already, that library is returned without a download."""
    from osm_bypass.data.regions import add_region as _add, resolve_region
    from osm_bypass.data.geofabrik import RegionIndex
    folder = _data(data)
    try:
        index = RegionIndex.load(os.path.join(folder, ".cache"))
        existing = os.path.join(folder, resolve_region(index, region).file_stem + ".gol")
        if os.path.exists(existing):
            lib = Library(existing, gol_tool, say)
            warning = lib.age_warning()
            lib._warned = bool(warning)
            say(warning or
                f"{lib.name} is already downloaded{lib._data_time_text()}. To bring it up to date: lib.update().")
            return lib
        tool = _gol_tool(gol_tool, say)
        quiet = progress or (lambda done, total: None)    # no progress bar on stderr unless asked for
        return Library(_add(region, folder, tool, yes=True, keep_pbf=keep_pbf, index=index, progress=quiet,
                            say=say), tool, say)
    except _errors() as e:
        raise BypassError(str(e)) from e


def plan_area(bbox, data: str | None = None, library: str = "areas", bundle: str | None = None) -> dict:
    """What load_area would download, without downloading tiles. bbox=(south, west, north, east). Its keys:
    - `tiles`, `download_bytes`, `disk_bytes`: what this load adds (the library's other areas included when
      `fresh`), and `release`, the bundle's release it comes from;
    - `fresh`: the library is new, or the bundle has a new release, so all its areas are loaded again;
      `replaces_release` says it's the latter;
    - `boxes`: every box the library holds afterwards; `load`: the boxes loaded now;
    - `way_node_ids`: whether the library keeps way-node IDs (for `node(w)`, `>`)."""
    return _area_plan(bbox, data, library, bundle)[0]


def load_area(bbox, data: str | None = None, library: str = "areas", bundle: str | None = None,
              gol_tool: str | None = None, say=_say) -> Library:
    """Load a box (south, west, north, east) from Open Planet Data's planet bundle (only the tiles it needs; more
    boxes can go into one library). Returns the library."""
    from osm_bypass.data import bundle_areas
    p, gol, url, info = _area_plan(bbox, data, library, bundle)
    if p["tiles"]:
        tool = _gol_tool(gol_tool, say)
        say(f"{library}: {p['tiles']} tiles, about {p['download_bytes'] / 1e6:.0f} MB from {url.split('?')[0]} "
            f"(release {info.revision}).")
        try:
            say(bundle_areas.load(gol, _box(bbox), tool, url, info=info))
        except _errors() as e:
            raise BypassError(str(e)) from e
    return Library(gol, gol_tool, say)


def _box(bbox):
    from osm_bypass.data.bundle_areas import check_box
    try:
        return check_box(bbox)
    except ValueError as e:
        raise BypassError(f"{e}.") from None


def _area_plan(bbox, data, library, bundle):
    from osm_bypass.data import bundle as gob, bundle_areas
    box = _box(bbox)
    folder = _data(data)
    os.makedirs(folder, exist_ok=True)
    gol = os.path.join(folder, library + ".gol")
    url = bundle_areas.bundle_url(CLIENT, bundle or bundle_areas.PLANET_BUNDLE)
    try:
        info = gob.read_bundle(url)
        p = bundle_areas.plan(gol, info, box)
    except _errors() as e:
        raise BypassError(str(e)) from e
    p = {**p, "release": info.revision}
    return p, gol, url, info


def add_planet(data: str | None = None, gol_tool: str | None = None, progress=None, say=_say) -> Library:
    """Download the entire planet (Open Planet Data's planet GOL, about 141 GB) into <data>/planet.gol, then
    build its place index (for {{geocodeArea}}). An interrupted download continues when called again."""
    from osm_bypass.data import planet
    from osm_bypass.geocoding import places
    folder = _data(data)
    if os.path.exists(os.path.join(folder, planet.LIBRARY)):
        return Library(os.path.join(folder, planet.LIBRARY), gol_tool, say)
    tool = _gol_tool(gol_tool, say)
    try:
        path = planet.add_planet(folder, tool, yes=True, progress=progress, say=say)
    except _errors() as e:
        raise BypassError(str(e)) from e
    import geodesk
    places.build(path, geodesk.Features(path), log=say)
    return Library(path, tool, say)


def update(data: str | None = None, say=_say, **options) -> list[str]:
    """Update every updatable library in a folder; each one's result (Library.update). `options`: Library.update's
    (hourly, minutely, in_place, force), and gol_tool."""
    from osm_bypass.data.updates import updatable
    tool = _gol_tool(options.get("gol_tool"), say)
    out = []
    for lib in libraries(data, say):
        if updatable(lib.path, tool):
            lib._gol_tool = tool
            out.append(lib.update(**{k: v for k, v in options.items() if k != "gol_tool"}, say=say))
    return out


__all__ = ["BypassError", "QLError", "Result", "Library", "open_library", "libraries", "add_region", "plan_area",
           "load_area", "add_planet", "update", "DEFAULT_DATA"]
