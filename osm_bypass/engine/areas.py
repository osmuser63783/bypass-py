# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Overpass areas: which relations have one (rules/areas.osm3s plus closed rings), `is_in`,
`map_to_area` and the area pool."""

from __future__ import annotations

import heapq

from collections import Counter

import shapely
from geodesk import Box, to_mercator
from shapely.geometry import Point, Polygon, box as sbox
from shapely.ops import unary_union

from osm_bypass.geo import geometry as G
from osm_bypass.language import ql
from osm_bypass.engine.area_tests import BORDER, OUTSIDE, ClosedWayArea
from osm_bypass.engine.context import Ctx
from osm_bypass.engine.elements import REL_AREA_OFFSET, WAY_AREA_OFFSET, Derived, fkey, from_mercator, ftype, way_is_closed
from osm_bypass.engine.tagfilter import tag_matches

# is_in's ring tests (Engine._rings) before they are dropped, counted in edges: a planet run met every country's,
# state's and building's ring, and a long-running server kept them all (about 200 bytes an edge)
_RINGS_EDGE_LIMIT = 3_000_000
_CUT_NOTE_POINTS = 20                # is_in points looked at for relations the extract's edge cut


def _rings_closed(f, cache: dict) -> bool:
    """Do the relation's member ways form closed rings (every way end met an even number of times)?
    `cache` is the engine's own (relation id -> answer): the answer depends on which GOL holds the
    relation, since a partial or smaller GOL may lack member ways."""
    v = cache.get(f.id)
    if v is None:
        ends: Counter = Counter()
        nways = 0
        v = True
        for m in f.members:
            if m.is_way:
                ns = list(m.nodes)
                nways += 1
                if not ns:
                    v = False
                    break
                a, b = ns[0], ns[-1]
                ka, kb = (a.id or (a.x, a.y)), (b.id or (b.x, b.y))
                if ka != kb:
                    ends[ka] += 1
                    ends[kb] += 1
        v = v and nways > 0 and all(c % 2 == 0 for c in ends.values())
        cache[f.id] = v
    return v


def area_tags(f) -> bool:
    """The tag part of Overpass's default area rules (rules/areas.osm3s)."""
    t = f.tags
    name = t["name"] is not None
    return ((t["type"] in ("multipolygon", "boundary") and name) or (t["admin_level"] is not None and name)
            or t["postal_code"] is not None or t["addr:postcode"] is not None)


def has_overpass_area(f, cache: dict) -> bool:
    """Overpass's default area rules (rules/areas.osm3s). A relation cut by the GOL's edge still gets
    an area when its member ways close into rings (the missing members were nodes or sub-relations):
    checked on all 17 cut boundaries of a region extract."""
    # make_area builds no area when the member ways don't close into rings (associatedStreet
    # relations, loose `site` relations, boundaries without ways)
    return area_tags(f) and _rings_closed(f, cache)


# Relations Overpass's area rules accept without a multipolygon or boundary type, which GeoDesk doesn't treat
# as areas (a church's `type=building` relation with an address): their areas are assembled here
_OTHER_AREA_RELATIONS = 'r["addr:postcode"], r["postal_code"], r["admin_level"]["name"]'


def relation_rings(f) -> list:
    """The closed rings (node lists) of a relation's member ways, any role, joined end to end as
    Overpass's make_area joins them. The joins are the ones a scan makes (the last open line starts a ring;
    each join takes the first open line, in member order, with an end at the ring's end), found through a heap
    per line end instead of a scan of every open line per join, which would be quadratic."""
    key = lambda n: n.id or (n.x, n.y)
    rings, open_ = [], []
    for m in f.members:
        if m.is_way:
            ns = list(m.nodes)
            if len(ns) > 1 and key(ns[0]) == key(ns[-1]):
                rings.append(ns)
            elif len(ns) > 1:
                open_.append(ns)
    ends: dict = {}
    for i, w in enumerate(open_):
        heapq.heappush(ends.setdefault(key(w[0]), []), i)
        heapq.heappush(ends.setdefault(key(w[-1]), []), i)
    alive = [True] * len(open_)
    top = len(open_) - 1
    while True:
        while top >= 0 and not alive[top]:
            top -= 1
        if top < 0:
            break
        alive[top] = False                     # the last open line starts a ring
        ring = list(open_[top])
        while key(ring[0]) != key(ring[-1]):
            heap = ends.get(key(ring[-1]), [])
            while heap and not alive[heap[0]]:
                heapq.heappop(heap)
            if not heap:
                break                          # doesn't close: _rings_closed has already said so
            i = heapq.heappop(heap)
            alive[i] = False
            w = open_[i]
            ring.extend(w[1:] if key(w[0]) == key(ring[-1]) else w[-2::-1])
        if key(ring[0]) == key(ring[-1]):
            rings.append(ring)
    return rings


def rings_shape(rings: list):
    """The area of rings as Overpass counts it (an odd number of crossings): their symmetric difference."""
    shape = None
    for ring in rings:
        p = Polygon([(n.x, n.y) for n in ring])
        p = p if p.is_valid else shapely.make_valid(p)
        shape = p if shape is None else shape.symmetric_difference(p)
    return shape


def union_of_areas(shapes: list):
    """Union of area shapes; invalid ones (self-touching rings in real data) are repaired first. One valid
    shape is itself: its union costs a second for a long coast (Highland: 0.95 s; is_valid 0.06 s)."""
    if not shapes:
        return Polygon()
    if len(shapes) == 1 and shapes[0].is_valid:
        return shapes[0]
    try:
        return unary_union(shapes)
    except shapely.errors.GEOSException:   # TopologyException on an invalid ring
        return unary_union([shapely.make_valid(g) if not g.is_valid else g for g in shapes])


def without_areas(d: dict) -> dict:
    """The set without its area elements (areas have no members or parents in Overpass)."""
    return d if not any(k[0] == "area" for k in d) else {k: f for k, f in d.items() if k[0] != "area"}


def note_cut_area(f, py_tags, ctx: Ctx):
    """A relation that matches but is cut by the extract's edge has no area here (nor in Overpass on the same
    extract): say so instead of returning nothing silently."""
    if f.is_relation and f.tags["geodesk:missing_members"] is not None and all(tag_matches(t, f) for t in py_tags):
        name = f.tags["name"]
        note = f"Relation {f.id}{f' ({name})' if name else ''} is cut by the library's edge and has no area here."
        ctx.note_outside(note)

class AreasMixin:
    """Engine methods for `is_in`, `map_to_area` and area IDs."""

    def _area_pool(self):
        """GeoDesk area features (closed ways and multipolygon-like relations) containing candidates."""
        return self.w("a")

    def _is_in(self, st: ql.IsIn, ctx: Ctx) -> dict:
        ctx.used_areas = True
        pts = []
        if st.coords:
            lat, lon = st.coords
            pts.append(tuple(to_mercator(lon, lat)))
        else:
            for f in ctx.get(st.input).values():
                if isinstance(f, Derived) or not f.is_node:     # coord_query.cc: only the input's nodes
                    continue
                pts.append((f.x, f.y))
        out: dict = {}
        if self.coverage is not None:
            self._note_areas_beyond(pts, ctx)
        else:
            self._note_cut_areas(pts, ctx)
        for pt in dict.fromkeys(pts):
            hit = self._isin_cache.get(pt)            # loops often ask about the same points again
            if hit is None:
                hit = {}
                self._is_in_point(pt, hit)
                self._isin_cache[pt] = hit
            out.update(hit)
        return out

    def _note_cut_areas(self, pts, ctx: Ctx):
        """On an extract, relations its edge cut have no area (nor in Overpass on the same extract), so is_in
        leaves them out: the region's own county, the country. Say which, as area[...] does
        (note_cut_area). They are big, so the first points tell."""
        cut = {}
        for pt in list(dict.fromkeys(pts))[:_CUT_NOTE_POINTS]:
            for a in self._scan(self.w("r")(Box(int(pt[0]), int(pt[1]), int(pt[0]), int(pt[1])))):
                if a.tags["geodesk:missing_members"] is not None and area_tags(a):
                    cut[a.id] = a.tags["name"]
        if cut:
            names = [f"relation {i}" + (f" ({n})" if n else "") for i, n in sorted(cut.items())]
            ctx.note_outside(f"is_in left out {len(cut)} area(s) cut by the library's edge: {', '.join(names[:5])}.")

    def _note_areas_beyond(self, pts, ctx: Ctx):
        """On a partial GOL, areas extending beyond the loaded tiles can't be tested: say which."""
        beyond = {}
        for pt in pts:
            lat, lon = from_mercator(*pt)
            for a in self._scan(self._area_pool()(Box(west=lon, south=lat, east=lon, north=lat))):
                b = a.bounds
                if not self._covered(sbox(b.minx, b.miny, b.maxx, b.maxy)):
                    beyond[fkey(a)] = a.tags["name"] or f"{ftype(a)} {a.id}"
        if beyond:
            names = sorted(map(str, beyond.values()))
            ctx.note_outside(f"is_in left out {len(beyond)} area(s) that reach beyond the library, "
                             f"e.g. {', '.join(names[:5])}.")

    def _is_in_point(self, pt, out: dict):
        """Areas and closed ways containing one point (Mercator). Closed ways use Overpass's own test
        (coord_query.cc: inside or on the border, every closed way whose bounds hold the point);
        relation areas GeoDesk's containment."""
        lat, lon = from_mercator(*pt)
        ilat, ilon = G.ilat(lat), G.ilon(lon)
        for wy in self._scan(self.w("wa")(Box(int(pt[0]), int(pt[1]), int(pt[0]), int(pt[1])))):
            if not wy.is_way:                  # "wa" yields area relations too; _rings is keyed by way ID
                continue
            ring = self._ring(wy)
            if ring is not None and ring.point(ilat, ilon) != OUTSIDE:
                out[("way", wy.id)] = wy
        for a in self._scan(self._area_pool().containing(Point(pt))):
            if a.is_relation and has_overpass_area(a, self._rings_cache):
                out[("area", REL_AREA_OFFSET + a.id)] = a
        for a in self._scan(self.w(_OTHER_AREA_RELATIONS)(Box(int(pt[0]), int(pt[1]), int(pt[0]), int(pt[1])))):
            if not a.is_area and has_overpass_area(a, self._rings_cache) and self._in_rings(a, ilat, ilon):
                out[("area", REL_AREA_OFFSET + a.id)] = a

    def _in_rings(self, rel, ilat, ilon) -> bool:
        """Overpass's test for an area assembled from rings: on any border, or inside an odd number."""
        tests = self._rings.get(("rel", rel.id))
        if tests is None:
            tests = self._cache_ring(("rel", rel.id), [ClosedWayArea(r) for r in relation_rings(rel)])
        inside = 0
        for t in tests:
            v = t.point(ilat, ilon)
            if v == BORDER:
                return True
            inside += v != OUTSIDE
        return inside % 2 == 1

    def _ring(self, wy):
        """The closed way as an Overpass area test (None if the way isn't closed). Cached: is_in tests
        the same rings for many points."""
        v = self._rings.get(wy.id, False)
        if v is False:
            v = self._cache_ring(wy.id, ClosedWayArea(list(wy.nodes)) if way_is_closed(wy) else None)
        return v

    def _cache_ring(self, key, v):
        """Keeps a ring test in Engine._rings, dropping them all past _RINGS_EDGE_LIMIT edges."""
        edges = sum(len(t.segments) for t in (v if isinstance(v, list) else [v]) if t is not None)
        if self._rings_edges + edges > _RINGS_EDGE_LIMIT:
            self._rings.clear()
            self._rings_edges = 0
        self._rings[key] = v
        self._rings_edges += edges
        return v

    def _map_to_area(self, st: ql.MapToArea, ctx: Ctx) -> dict:
        """map_to_area.cc: relations become the areas Overpass built for them (rules/areas.osm3s);
        closed ways pass through as ways, the way areas query statements and (area) filters accept."""
        out: dict = {}
        for k, f in ctx.get(st.input).items():
            if isinstance(f, Derived) or k[0] in ("node", "area"):
                continue
            if f.is_way:
                if way_is_closed(f):
                    out[k] = f
            elif self._area_or_incomplete(f):
                out[("area", REL_AREA_OFFSET + f.id)] = f
            elif area_tags(f):
                note_cut_area(f, [], ctx)              # as area[...] does: no silent nothing
        return out

    def _area_features(self, ids) -> list:
        """The ways/relations behind area IDs (2400000000 + way id, 3600000000 + relation id)."""
        out = []
        for i in ids:
            if i >= REL_AREA_OFFSET:
                f = self._by_id({"relation"}, [i - REL_AREA_OFFSET])
            elif i >= WAY_AREA_OFFSET:
                f = self._by_id({"way"}, [i - WAY_AREA_OFFSET])
            else:
                f = []
            out.extend(f)
        return out
