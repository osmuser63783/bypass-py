# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Partially loaded GOLs and ID lookups.

A partial GOL (`gol load -b`) keeps the whole tile index but leaves unloaded tiles empty. This module
knows the region every tile covers, scans tile by tile (GeoDesk 2.3's global and large-box queries miss
features there), adds notes or raises IncompleteData when an answer reaches beyond the loaded region,
and looks elements up by ID, including untagged way nodes, which GeoDesk can't find by ID.
"""

from __future__ import annotations

import os

from geodesk import Box
from shapely.geometry import box as sbox
from shapely.ops import unary_union
from shapely.prepared import prep

from osm_bypass.engine.context import Ctx
from osm_bypass.engine.elements import WAY_AREA_OFFSET, Derived, from_mercator, ftype
from osm_bypass.language.ql import IncompleteData, Unsupported, load_hint

_WORLD_BOX = (-2 ** 31, -2 ** 31, 2 ** 31 - 1, 2 ** 31 - 1)
_WHOLE_SOURCES = ("planet", "geofabrik")   # libraries built whole; areas go into bundle libraries only
_UNTAGGED_SCAN_LIMIT = 4 * 2 ** 30     # GOL size up to which node(ID) may scan way nodes for untagged nodes
# IDs from here up are Overpass area IDs: no way or relation has one (in 2026 way IDs are near 1.5 billion,
# relation IDs near 20 million). `area(id:…)` also asks for the closed way with that ID, and GeoDesk, which
# has no ID index, takes half a minute on the planet to find that there is none.
_FIRST_AREA_ID = WAY_AREA_OFFSET


class PartialGolMixin:
    """Engine methods for partial GOLs and ID lookups."""

    def _coverage(self, library_path: str):
        """Region (Mercator) where this library holds every tile, or None when it holds all of them.
        A partial `gol load -b` keeps the whole tile index but leaves unloaded tiles empty. Finding the empty ones
        reads every tile's header (`t.size`): on the planet 12 s and 1.7 GB from a cold disk, 58,711 page-ins, at
        every start (measured). A library whose .json says it came whole (the planet,
        a Geofabrik region) is never loaded into, so it isn't scanned."""
        from osm_bypass.data.library import read_meta
        tiles = self.w.tiles
        if read_meta(library_path).get("source") in _WHOLE_SOURCES:
            self._loaded_tiles = list(tiles)
            return None
        missing = [t.bounds for t in tiles if not t.size]
        self._loaded_tiles = [t for t in tiles if t.size]
        if not missing:
            return None
        world = sbox(*_WORLD_BOX)
        cov = world.difference(unary_union([sbox(b.minx, b.miny, b.maxx + 1, b.maxy + 1) for b in missing]))
        return prep(cov), cov

    def _scan(self, features):
        """Iterate a GeoDesk query. On partial GOLs, GeoDesk 2.3's global and large-box queries
        silently miss features (in a test, 97 of 395 bus routes); querying each loaded tile's box
        and merging finds them all. `_late` (Engine._arm) is tested at every feature: on the planet GeoDesk can
        scan for seconds before it yields the next one (6 s for `n[cuisine=vegetarian]`)."""
        tick = self._tick
        if self.coverage is None:
            for f in features:
                tick()
                if self._late:
                    self.check()
                yield f
            return
        seen = set()
        for t in self._loaded_tiles:
            b = t.bounds
            for f in features(Box(b.minx, b.miny, b.maxx, b.maxy)):
                k = (ftype(f), f.id)
                if self._late:
                    self.check()
                if k not in seen:
                    seen.add(k)
                    tick()
                    yield f

    def _covered(self, g) -> bool:
        return self.coverage is None or self.coverage[0].contains(g)

    def _feature_covered(self, f) -> bool:
        """Does this way or relation lie within the loaded tiles? Its box first; when the box reaches past them
        (a library of several boxes holds less than the box around them all), its shape, and for a relation only if
        its rings close, so no member is missing."""
        b = f.bounds
        if self._covered(sbox(b.minx, b.miny, b.maxx, b.maxy)):
            return True
        if f.is_relation:
            from osm_bypass.engine.areas import _rings_closed
            if not _rings_closed(f, self._rings_cache):
                return False
        try:
            g = f.shape
        except Exception:                  # no shape GeoDesk can build: count it as reaching past
            return False
        return g is not None and not g.is_empty and self._covered(g)

    @staticmethod
    def _wsen(minx, miny, maxx, maxy):
        s, w = from_mercator(minx, miny)
        n, e = from_mercator(maxx, maxy)
        return (w, s, e, n)

    def _region_extent(self):
        """(prepared, geometry, name) of where a library holding whole tiles has data, in Mercator: a Geofabrik
        region's outline (from its .json), else the extent of its tiles (library.tile_extent, a little larger
        than the data). None for the planet and for partial GOLs (self.coverage). Worked out on first use, when
        `path` is the library's own (open_engine sets it after opening)."""
        if "_extent" not in self.__dict__:
            from shapely.geometry import shape
            from osm_bypass.engine.elements import shape_to_mercator
            from osm_bypass.data.library import library_label, read_meta, tile_extent
            meta = read_meta(self.path)
            ext = None
            if self.coverage is None and meta.get("source") != "planet":
                try:
                    ext = shape(meta["outline"]) if meta.get("outline") else tile_extent(self)
                except (ValueError, TypeError, KeyError):
                    ext = None
            if ext is not None and not ext.is_empty:
                m = shape_to_mercator(ext)
                name = library_label(self.path, meta)
                self._extent = (prep(m), m, name)
            else:
                self._extent = None
        return self._extent

    def _region_note(self, ctx: Ctx, region, unbounded: bool):
        """The region counterpart of _coverage_note: a query past a region library's border gets an answer
        without what lies outside: without a note, clients of the HTTP API take a partial answer for the
        whole."""
        ext = self._region_extent()
        if ext is None:
            return
        if region is not None and not region.is_empty and not ext[0].contains(region):
            ctx.note_outside(f"This library holds {ext[2]} only; the query's search region reaches beyond it, so "
                             "elements outside are missing. A library that covers all of it, or the planet, gives "
                             "the whole answer.")
        elif unbounded:
            ctx.note_outside(f"This library holds {ext[2]} only, and the query has no spatial filter, so the answer "
                             f"covers {ext[2]} only.")

    def _coverage_note(self, ctx: Ctx, g, what: str):
        if self.coverage is not None and not g.is_empty and not self._covered(g):
            ctx.note_outside(f"This library only holds part of the map (a partial load); {what} reaches beyond "
                             f"it, so elements outside are missing. For a complete answer: "
                             f"{load_hint(self._wsen(*g.bounds), self.path)}.")

    def _note_partial_relation(self, f, ctx: Ctx):
        if self.coverage is None or isinstance(f, Derived) or not f.is_relation:
            return
        b = f.bounds
        if not self._feature_covered(f):
            ctx.partial_rels[f.id] = self._wsen(b.minx, b.miny, b.maxx, b.maxy)

    def _area_or_incomplete(self, f) -> bool:
        """Does this relation have an Overpass area? A relation with area tags whose member ways don't
        close into rings is not one, except on a partial GOL, where they may not close only because
        some members lie in tiles that weren't loaded: then refuse rather than silently drop the area."""
        from osm_bypass.engine.areas import _rings_closed, area_tags
        if not area_tags(f):
            return False
        if _rings_closed(f, self._rings_cache):
            return True
        self._require_complete(f)
        return False

    def _require_complete(self, f):
        """Area outlines and member lists of features extending beyond the loaded tiles are broken."""
        if self.coverage is None or isinstance(f, Derived) or f.is_node:
            return
        b = f.bounds
        if not self._feature_covered(f):
            name = f.tags["name"]
            raise IncompleteData(f"{ftype(f).capitalize()} {f.id}{f' ({name})' if name else ''} reaches beyond the "
                                 "library.", self._wsen(b.minx, b.miny, b.maxx, b.maxy), self.path)

    def _by_id(self, allowed: set, ids: list[int], box=None, untagged: bool = True) -> list:
        """Features by ID. `box`: a geodesk.Box the features must meet (the query's spatial filter, if any):
        GeoDesk has no ID index, and its docs say to constrain a lookup to a box first (on the planet
        one `way(id)` took 3.5 s, 11 ms inside a city's box). Exact for the query: a feature that passes
        the spatial filter has a bounding box meeting the filter's. `untagged`: whether the query can match
        an untagged node at all; if not, a node ID GeoDesk doesn't find isn't looked for among the way nodes
        (a scan of every way: `node["name"="Firenze"](61753360)` on a region that hasn't the node, took
        3.0 s;)."""
        out = []
        for t in ("node", "way", "relation"):
            if t not in allowed:
                continue
            missing = []
            for i in ids:
                f = self._one_by_id(t, i, box)
                if f is not None:
                    out.append(f)
                elif t == "node":
                    missing.append(i)
            if missing and untagged and self.has_waynode_ids:
                out += self._untagged_nodes_by_id(missing, box)
        return out

    def _one_by_id(self, t: str, i: int, box=None):
        if t != "node" and i >= _FIRST_AREA_ID:
            return None
        f = self._by_id_from_places(t, i)
        if f is None:
            try:
                f = getattr(self.w if box is None else self.w(box), t)(i)
            except Exception:                      # GeoDesk raises for IDs outside its index
                f = None
        if f is None and self.coverage is not None:
            # GeoDesk 2.3's ID lookup misses some features in partially loaded GOLs
            # (~14% of relations, ~0.5% of ways in a test); partial GOLs are small, so scan
            f = self._id_scan(t).get(i)
        return f

    def _large_place_index(self):
        """The place index of a very large library, if it's built and current, else None (looked for again
        until it's there: a build may finish while the engine runs)."""
        idx = self.__dict__.get("_place_index")
        if idx is not None and idx.replaced():                 # rebuilt meanwhile (places.rebuild_if_due)
            idx = self._place_index = None
        if idx is None:
            from osm_bypass.geocoding import places
            if not places.is_large(self.path):
                return None
            if places.existing_path(self.path) is None:
                places.build_in_background(self.path)          # once; used when it's there
                return None
            idx = self._place_index = places.current(self.path, self.w)
        return idx

    def _by_id_from_places(self, t: str, i: int):
        """A boundary or place area found through the library's place index (geocoding/places.py), which
        knows where it is. Only on very large libraries: there GeoDesk's lookup by ID (it has no ID index)
        searches for seconds; elsewhere it's fast enough."""
        idx = self._large_place_index()
        p = idx.find(t, i) if idx is not None and t != "node" else None
        if p is None:
            return None
        from osm_bypass.geocoding.places import feature
        return feature(self.w, p)

    def _untagged_nodes_by_id(self, ids: list, box=None) -> list:
        """Untagged way nodes are not GeoDesk features, so `w.node(id)` can't find them; scan the way
        nodes instead: of the ways in `box` (the query's spatial filter), else of all ways (fine for
        extracts and partial loads, refused for very large GOLs)."""
        if box is None and os.path.getsize(self.path) > _UNTAGGED_SCAN_LIMIT:
            raise Unsupported("node(id) of an untagged node",
                              "GeoDesk can't look up untagged way nodes by ID, and scanning every way of a "
                              "GOL this large would take too long. Select the node by position or through "
                              "its way instead (e.g. `way(…); node(w)(…)`).")
        want, found = set(ids), {}
        for wy in self._scan(self.w("wa") if box is None else self.w("wa")(box)):
            if not wy.is_way:                  # "wa" yields area relations too
                continue
            for n in wy.nodes:
                if n.id in want and n.id not in found:
                    found[n.id] = n
            if len(found) == len(want):
                break
        return [found[i] for i in ids if i in found]

    def _id_scan(self, t: str) -> dict:
        cache = self.__dict__.setdefault("_id_cache", {})
        if t not in cache:
            code = {"node": "n", "way": "wa", "relation": "ra"}[t]
            cache[t] = {f.id: f for f in self._scan(self.w(code)) if ftype(f) == t}
        return cache[t]

    def _first_ways(self, n: int):
        out = []
        for f in self.w("w[highway]"):
            out.append(f)
            if len(out) >= n:
                break
        return out
