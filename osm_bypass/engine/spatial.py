# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Spatial filters: the geometry of `(bbox)`, `(poly:…)`, `(around…)`, `(area…)`, and Overpass's outline
semantics (spatial tests see points, way segments and a relation's members, never filled polygons)."""

from __future__ import annotations

import math

import numpy as np
import shapely
from geodesk import buffer, to_mercator
from shapely.geometry import GeometryCollection, LinearRing, LineString, Point, Polygon, box as sbox
from shapely.ops import polygonize, unary_union
from shapely.prepared import prep

from osm_bypass.geo import geometry as G
from osm_bypass.language import ql
from osm_bypass.geo.antimeridian import WORLD_WIDTH, bbox_parts, mercator_x, on_grid, unwrapped
from osm_bypass.engine.area_tests import ClosedWayAreas
from osm_bypass.engine.around import AroundTest
from osm_bypass.engine.areas import union_of_areas
from osm_bypass.engine.context import Ctx
from osm_bypass.engine.elements import Derived, fkey, from_mercator, way_is_closed
from osm_bypass.geo.spherical import mercator_reach

_BUFFER_SLACK = 1.05            # geodesk.buffer() polygons sit slightly inside the true circle
_LARGE_AROUND_SET = 300         # above this many sources, prefilter by their envelope, not a union
_AROUND_RUN = 50                # points per box of a long around polyline's prefilter (_grown_runs)
_LARGE_AREA_SET = 200           # likewise for (area) sources
# The edge band of a padded filter geometry reaches this far (Mercator units, 1-3 cm) to each side of its
# border: beyond the prefilter's 1-unit pad plus GeoDesk's rounding of query polygons (up to half a unit)
_EDGE_MARGIN = 3.0
_MAX_EDGE_VERTICES = 20_000     # buffering a bigger padded geometry for its band costs more than it saves
_EARTH_RADIUS = 6_371_000.0
_MERCATOR_UNITS_PER_RADIAN = WORLD_WIDTH / (2 * math.pi)       # libgeodesk Mercator MAP_WIDTH / 2π
_OVERPASS_UNIT_DEG = 1e-7       # Overpass's integer coordinates: 10^-7 degree
_BEND_SAFETY = 1.25             # over the bend bound (true/bound reached 0.998 on a region's long edges)
_MIN_CLOSED_WAY_BAND_M2 = 50_000   # smaller closed-way areas (5 ha in all): building the strips and one more
                                   # GeoDesk query cost more than testing their few candidates (~0.3 ms)
_AROUND_CORE_MARGIN = 1.005     # beyond GeoDesk's own scale error, for the sphere against Mercator
_AROUND_CORE_MAX_SOURCES = 5_000   # one GeoDesk query per source node; more cost more than they save (to measure)
_AROUND_CORE_CAND_PER_SOURCE = 4  # fewer candidates per source node: the exact test alone is cheaper
# A (poly:) edge is split until the middle of each piece, drawn straight in degrees, is this close to its Mercator
# chord: one unit of GeoDesk's integer grid (about 5 mm at 56°N), which rounds every point by up to half a unit.
# It is halved at most _POLY_EDGE_MAX_SPLITS times (_straight_in_degrees).
_POLY_EDGE_TOLERANCE = 1.0
# A self-crossing (poly:) is cut into faces, about one per crossing, each tested against every edge: 4,949 (a
# star through 101 points) take 0.7 s, 19,899 (201 points) 4 s, and a star through 1,001 points has 499,499 (6.9 s
# and 2 GB past [timeout:1]). Nobody draws that on purpose: past this, a plain error.
_MAX_POLY_CROSSINGS = 5_000
_CROSSING_BATCH = 100           # edges per STRtree query while they're counted
_POLY_EDGE_MAX_SPLITS = 16


class SurelyInside(frozenset):
    """Keys of the candidates that are surely inside a spatial filter: _narrow accepts them without the exact
    test and tests the rest."""


class AroundCore(SurelyInside):
    """Inside an `(around:r,lat,lon)` filter: GeoDesk's `around()` with a reduced radius."""


class InsideAreas(SurelyInside):
    """Inside an `(area)` filter of relation areas: GeoDesk's `within()` (_within_keys)."""


class WithinAreas:
    """The edge band of an `(area)` filter with relation areas among its sources: no band polygon, GeoDesk's
    `within` decides which candidates are inside (_edge_keys). Only `out count`'s shortcut needs the band
    itself (_count_band)."""
    is_empty = False

    def __init__(self, rels: list, ways: list = ()):
        self.rels, self.ways = rels, list(ways)


def _mercator(lat: float, lon: float) -> tuple:
    return mercator_x(lon), to_mercator(0.0, lat)[1]


def _straight_in_degrees(ring, tick=lambda: None) -> list:
    """A (poly:) ring's Mercator points, its long edges split so that they follow Overpass's edges, which are
    straight in degrees (type_area.h splits them at its index tiles, on the straight line). GeoDesk draws an
    edge straight in Mercator: on an edge from 0.5°N to 55.91°N, 8 m off at 55.76°N. `tick` per point: long
    edges make many (82 edges round the world, 490,934), so [timeout:], Stop and the memory limit apply."""
    pts = list(ring)
    if pts[0] != pts[-1]:
        pts.append(pts[0])
    out = []
    for a, b in zip(pts, pts[1:]):
        # Mercator bends one way on each side of the equator: an edge across it is split there first
        on_equator = (0.0, a[1] + (b[1] - a[1]) * a[0] / (a[0] - b[0])) if a[0] * b[0] < 0 else None
        for p, q in ((a, on_equator), (on_equator, b)) if on_equator else ((a, b),):
            mp = _mercator(*p)
            out.append(mp)
            _split_edge(p, q, mp, _mercator(*q), _POLY_EDGE_MAX_SPLITS, out, tick)
    return out


def _split_edge(a, b, ma, mb, splits: int, out: list, tick):
    """Append the Mercator points that keep the edge a-b (degrees) within _POLY_EDGE_TOLERANCE of the Mercator
    chords between them, a and b excluded. On one side of the equator the edge bends one way in Mercator, so
    its middle is where it's farthest from the chord."""
    if splits == 0:
        return
    m = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
    mm = _mercator(*m)
    if _off_chord(mm, ma, mb) <= _POLY_EDGE_TOLERANCE:
        return
    _split_edge(a, m, ma, mm, splits - 1, out, tick)
    out.append(mm)
    tick()
    _split_edge(m, b, mm, mb, splits - 1, out, tick)


def _off_chord(p, a, b) -> float:
    """The distance from p to the line through a and b."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = math.hypot(dx, dy)
    if length == 0:
        return math.hypot(p[0] - a[0], p[1] - a[1])
    return abs(dx * (p[1] - a[1]) - dy * (p[0] - a[0])) / length


def _crosses_itself_more_than(ring, limit: int) -> bool:
    """Whether the ring's edges (straight in degrees) cross each other more than `limit` times. Counted with an
    STRtree, _CROSSING_BATCH edges at a time, and stopped past the limit: a star through 2,001 points crosses
    itself 1,998,999 times, and counting them all took 7.8 s."""
    xy = np.array([(lon, lat) for lat, lon in ring] + [(ring[0][1], ring[0][0])], dtype=float)
    if len(xy) < 4:
        return False
    segs = shapely.linestrings(np.stack([xy[:-1], xy[1:]], axis=1))
    tree, count = shapely.STRtree(segs), 0
    for i in range(0, len(segs), _CROSSING_BATCH):
        a, b = tree.query(segs[i:i + _CROSSING_BATCH], predicate="crosses")
        count += int((a + i < b).sum())
        if count > limit:
            return True
    return False


def _even_odd_polygon(coords, degrees=None, tick=lambda: None):
    """A (poly:...) ring as Overpass reads it: inside = an odd number of edge crossings, so
    self-intersecting rings keep their odd-parity faces (Shapely leaves invalid rings undefined).
    `coords` in Mercator; `degrees`, the ring as given ((lat, lon), unwrapped), if `coords` are its split
    points: each face's parity is then counted on those edges, straight in degrees as Overpass draws them, not
    on the split points (a 101-point star: 4,849 faces against 101 edges, not 381,709)."""
    ring = list(coords)
    if ring[0] != ring[-1]:
        ring.append(ring[0])
    if len(ring) < 4:
        return Polygon()
    if LinearRing(ring).is_simple:
        return Polygon(ring)
    if degrees is None:
        edges, to_ring = list(zip(ring, ring[1:])), (lambda p: p)
    else:
        lonlat = [(lon, lat) for lat, lon in degrees]
        edges = list(zip(lonlat, lonlat[1:] + lonlat[:1]))
        to_ring = lambda p: from_mercator(*p)[::-1]      # noqa: E731 -- (lon, lat), as the edges

    def odd(pt):
        tick()
        x, y = to_ring((pt.x, pt.y))
        crossings = sum(1 for (x1, y1), (x2, y2) in edges
                        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1))
        return crossings % 2 == 1
    faces = [f for f in polygonize(unary_union(LineString(ring))) if odd(f.representative_point())]
    return unary_union(faces) if faces else Polygon()


def prefilter_geometry(g):
    """The geometry for a GeoDesk prefilter. GeoDesk rounds a query polygon to its integer grid, which
    moves the computed vertices of unions and buffers by up to half a unit and can drop a feature
    right at the edge; such geometries are padded by a unit (callers then test exactly)."""
    c = shapely.get_coordinates(g)
    if len(c) == 0 or (c == c.round()).all():
        return g
    return on_grid(g.buffer(1.0, join_style="mitre"))


def _overpass_keeps_straight(a, b) -> bool:
    """Whether Overpass draws the edge a-b straight in degrees: tilewise_geometry.h touched_index hands an edge
    spanning more than neighbouring tiles (0x10000 units of 10^-7 degree) to calculate_auxiliary_points, which
    bends it along the great circle unless both ends lie in the same longitude tile column."""
    la, lb = G.ilat(a.lat) >> 16, G.ilat(b.lat) >> 16
    oa, ob = G.ilon(a.lon) >> 16, G.ilon(b.lon) >> 16
    return oa == ob or (abs(la - lb) <= 1 and abs(oa - ob) <= 1)


def closed_way_bend(f, overpass_straight_only: bool = False) -> float:
    """How far, in Mercator units, the closed way's edges drawn straight in degrees (as area_tests.py does)
    can lie from the straight edges GeoDesk draws (straight in Mercator): for each edge, the Mercator y of a
    degree-straight segment bows from its chord by at most R·sec φ·tan φ·Δφ²/8 (φ the edge's latitude nearest
    a pole, R Mercator units per radian), times _BEND_SAFETY. Under one unit for 99.9 % of a region's closed
    ways; the Lammermuir Hills' 9-node outline bends by about 200. `overpass_straight_only`: only the edges
    Overpass itself keeps straight in degrees (long ones it bends along the great circle, the other way,
    which area_tests.py doesn't port)."""
    nodes = list(f.nodes)
    worst = 0.0
    for a, b in zip(nodes, nodes[1:]):
        if a.lat != b.lat and (not overpass_straight_only or _overpass_keeps_straight(a, b)):
            phi = math.radians(max(abs(a.lat), abs(b.lat)))
            d = math.radians(b.lat - a.lat)
            worst = max(worst, _MERCATOR_UNITS_PER_RADIAN / math.cos(phi) * math.tan(phi) * d * d / 8)
    return worst * _BEND_SAFETY


def closed_way_band(f):
    """A strip around one closed way's ring where Overpass's integer tests (area_tests.py) and GeoDesk's
    Mercator geometry can disagree: _EDGE_MARGIN, two Overpass units (its border is half a unit wide, and
    its 10^-7-degree coordinates round differently from GeoDesk's), and the bend of its edges. Each ring
    gets its own strip, also where rings touch: Overpass tests every closed way on its own, so a way along a
    wall two areas share is decided by the midpoint rule, though it lies inside their union."""
    ring = [(n.x, n.y) for n in f.nodes]
    return LineString(ring).buffer(closed_way_margin(f), join_style="mitre")


def closed_way_margin(f, overpass_straight_only: bool = False) -> float:
    """How far (Mercator units) Overpass's integer tests of one closed way can reach past GeoDesk's ring:
    _EDGE_MARGIN, two Overpass units (its border is half a unit wide, and its 10^-7-degree coordinates round
    differently from GeoDesk's), and the bend of its edges (closed_way_bend)."""
    lat = max(abs(n.lat) for n in f.nodes)
    unit = _MERCATOR_UNITS_PER_RADIAN * math.radians(_OVERPASS_UNIT_DEG) / math.cos(math.radians(lat))
    return _EDGE_MARGIN + 2 * unit + closed_way_bend(f, overpass_straight_only)


class SpatialMixin:
    """Engine methods for spatial filters."""

    def _geometry(self, flt, ctx: Ctx):
        """A Mercator geometry for the filter: exact for bbox, poly and areas, a superset for around."""
        if isinstance(flt, (ql.InArea, ql.AreaIds)):
            ctx.used_areas = True
        build = {ql.Bbox: self._bbox_geometry, ql.Poly: self._poly_geometry, ql.Around: self._around_geometry,
                 ql.InArea: self._area_set_geometry, ql.AreaIds: self._area_ids_geometry}[type(flt)]
        return on_grid(build(flt, ctx))      # buffers and rings past ±180° wrap to the other side

    @staticmethod
    def _bbox_geometry(flt, ctx):
        """The box; west > east crosses the 180° meridian (two boxes), as in Overpass."""
        boxes = []
        for s, w, n, e in bbox_parts(flt.s, flt.w, flt.n, flt.e):
            x1, y1 = to_mercator(w, s)
            x2, y2 = to_mercator(e, n)
            boxes.append(sbox(min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)))
        return boxes[0] if len(boxes) == 1 else unary_union(boxes)

    def _poly_geometry(self, flt, ctx):
        """The ring, its edges across the 180° meridian taken the short way (Overpass's rule; a ring round a
        pole, crossing it an odd number of times, stays as given)."""
        ring = unwrapped(flt.coords) or flt.coords
        if _crosses_itself_more_than(ring, _MAX_POLY_CROSSINGS):
            raise ql.RuntimeQLError(f"runtime error: A (poly:) polygon can cross itself at most "
                                    f"{_MAX_POLY_CROSSINGS:,} times; this one crosses itself more often.")
        return _even_odd_polygon(_straight_in_degrees(ring, self._tick), ring, self._tick)

    def _around_geometry(self, flt, ctx):
        """A superset of the around region (the exact test is AroundTest)."""
        r = flt.radius * _BUFFER_SLACK + 1
        if flt.set is None:
            pts = [to_mercator(lon, lat) for lat, lon in flt.coords]
            if len(pts) > _LARGE_AROUND_SET:       # GeoDesk's buffer of a long line is one long call (3,000
                return _grown_runs(pts, r)         # points in Durham: past [timeout:1] by 30 s, 7.7 GB)
            return buffer(Point(pts[0]) if len(pts) == 1 else LineString(pts), r)
        src = [f for k, f in ctx.get(flt.set).items() if not isinstance(f, Derived) and k[0] != "area"]
        if not src:
            return Polygon()
        if len(src) > _LARGE_AROUND_SET:
            return _grown_envelope(src, r)
        # nodes as shapely points: GeoDesk's buffer of a node feature at exactly 0,0 crashes the process
        return unary_union([buffer(Point(f.x, f.y) if f.is_node else f, r) for f in src])

    def _area_sources(self, flt, ctx):
        """(relation areas, closed ways) of an (area.set) or (area:IDs) filter. area_query.cc reads
        input->areas and input->ways (closed ones); nodes and plain relations are not area sources."""
        if isinstance(flt, ql.AreaIds):
            feats = [(("way" if f.is_way else "area"), f) for f in self._area_features(flt.ids)]
        else:
            feats = [(k[0], f) for k, f in ctx.get(flt.set).items()
                     if not isinstance(f, Derived) and k[0] in ("area", "way")]
        rels, ways = [], []
        for kind, f in feats:
            if kind == "way" and not way_is_closed(f):
                continue
            self._require_complete(f)
            (ways if kind == "way" else rels).append(f)
        return rels, ways

    def _area_set_geometry(self, flt, ctx):
        """The prefilter geometry of an area filter: the union of its areas, or for many areas the union of
        their bounding boxes (the exact test is _area_test). Not one box around them all: for Germany's fuel
        stations that box is Germany, and every highway in it got the exact test (158 s; the union of the
        stations' boxes 3.8 s, the same 11,305 ways)."""
        rels, ways = self._area_sources(flt, ctx)
        feats = rels + ways
        if not feats:
            return Polygon()
        # Overpass tests closed ways in its own integer degrees, where a node on the outline counts as inside, and
        # their edges are straight in degrees, bowing out of GeoDesk's Mercator ring: pad by that reach, or a way
        # whose node lies on the outline in degrees but just outside in Mercator never becomes a candidate (way
        # 27235216 at fuel station 283272306, found by the planet benchmark)
        pad = 0.0
        for w in ways:                         # 54,494 forests in one country: 7 s
            self._step()
            pad = max(pad, closed_way_margin(w, overpass_straight_only=True))
        if len(feats) > _LARGE_AREA_SET:
            src = ctx.get(flt.set) if isinstance(flt, ql.InArea) else None
            hit = ctx.area_prefilter.get(id(flt))
            if src is not None and hit is not None and hit[0] is src and hit[1] == len(src):
                return hit[2]                  # `out count` asks twice: the count shortcut, then the query
            m = max(pad, 1.0)
            b = np.array([(f.bounds.minx, f.bounds.miny, f.bounds.maxx, f.bounds.maxy) for f in feats], dtype=float)
            lo, hi = np.floor(b[:, :2] - m), np.ceil(b[:, 2:] + m)      # whole units: prefilter_geometry needn't pad
            g = shapely.union_all(shapely.box(lo[:, 0], lo[:, 1], hi[:, 0], hi[:, 1]))     # the planet's stations: 15 s
            if src is not None:
                ctx.area_prefilter[id(flt)] = (src, len(src), g)
            return g
        def build():
            g = union_of_areas([s for s in (_area_shape(f) for f in feats) if s is not None])
            return g.buffer(pad, join_style="mitre") if pad else g
        return self._kept("prefilter", feats, build)

    _area_ids_geometry = _area_set_geometry

    def _area_test(self, flt, ctx):
        """Predicate: is the element in one of the filter's areas? Each area on its own, never their union
        (area_query.cc), so a way along a border two areas of the set share is in neither. Closed ways use
        Overpass's own tests in its integer coordinates (area_tests.py); relation areas the outline test
        (_spatial_ok)."""
        rels, ways = self._area_sources(flt, ctx)
        closed = ClosedWayAreas(ways)
        assembled = [_RingArea(f) for f in rels if not f.is_area]
        whole = [f for f in rels if f.is_area]
        areas = self._kept("areas", whole, lambda: _RelationAreas(whole)) if whole else None

        def inside(f):
            if areas and any(self._spatial_ok(f, areas.prepared[i], ctx, areas.shapes[i])
                             for i in areas.near(self._outline(f, ctx))):
                return True
            if any(a.contains(f, self, ctx) for a in assembled):
                return True
            return closed.contains(f)
        return inside

    def _edge_band(self, flt, g, ctx):
        """Where GeoDesk's own spatial test and Overpass's rules can disagree, or None when every candidate
        needs the exact test. A candidate GeoDesk found with the filter's prefilter geometry that doesn't
        touch the band lies entirely inside the geometry, and Overpass's outline rules then match it too.
        - around: none (its geometry is only a superset).
        - (area): at most _LARGE_AREA_SET areas (more are prefiltered by their bounding box). Relation areas
          as below; each closed way gets its own strip (closed_way_band), since Overpass tests them one by
          one in its integer coordinates.
        - With relation areas among the sources: no band, WithinAreas (GeoDesk's `within`, _within_keys). The band was a strip of
          _EDGE_MARGIN around the border, which stood only for "touches the border": relation areas are decided
          on GeoDesk's own geometry (_spatial_ok), so the strip had no Mercator-against-degrees role. Buffering
          a long coast cost seconds a statement (Highland, 355,079 vertices: 3.1 s, its union 0.95 s;).
          A strip around a closed way's ring does have that role (the bend): a set of closed ways only keeps
          its strips as the band; with relation areas, each closed way's strip marks its candidates near the ring.
        - Integer coordinates otherwise: a strip of _EDGE_MARGIN around the border. Not the border line
          itself: GeoDesk's `intersecting(line)` misses a way whose end node lies on the line, so a way outside
          that only touches the border at a node was taken as inside (11 ways along one
          border).
        - Otherwise the geometry was padded: a strip of _EDGE_MARGIN to each side."""
        if isinstance(flt, ql.Around) or g.is_empty:
            return None
        if isinstance(flt, (ql.InArea, ql.AreaIds)):
            rels, ways = self._area_sources(flt, ctx)
            if not (rels or ways) or len(rels) + len(ways) > _LARGE_AREA_SET or not all(r.is_area for r in rels):
                return None                    # (rings assembled here: their prefilter is only a superset)
            if rels:
                return WithinAreas(rels, ways)
            if sum(w.area for w in ways) < _MIN_CLOSED_WAY_BAND_M2:
                return None
            return unary_union([closed_way_band(w) for w in ways])
        c = shapely.get_coordinates(g)
        if (c == c.round()).all():
            return g.boundary.buffer(_EDGE_MARGIN, join_style="mitre")
        if len(c) > _MAX_EDGE_VERTICES:
            return None
        outer = g.buffer(_EDGE_MARGIN, join_style="mitre")
        return outer.difference(g.buffer(-_EDGE_MARGIN, join_style="mitre"))

    def _around_core(self, flt, base, ctx: Ctx | None = None, n_cand: int = 0):
        """The candidates GeoDesk's `around()` finds well inside an `around` filter, as an AroundCore (None
        when it can't help). From a point, `around()` measures to the candidates' geometry, as Overpass does;
        from anything else it measures from the centroid; to an area it measures from its filled shape, so areas
        are left out. So the sources are the single point of
        `(around:r,lat,lon)`, or the nodes of `(around.set:r)` (one GeoDesk query per node; anything within r
        of one source node is within r of the set, so way sources can only add to the exact answer, never
        contradict the core).
        GeoDesk converts metres to Mercator units at the centre's latitude, so towards the equator it can
        reach up to cos(|lat| - d) / cos(lat) times further than r (d = r as an angle); the core radius
        divides that out, plus _AROUND_CORE_MARGIN. On a region extract the core decided 94-100 % of the features and
        never one outside the exact answer (48 combinations of point, radius and type)."""
        if flt.radius <= 0:
            return None
        if flt.set is None:
            if len(flt.coords) != 1:
                return None
            centres = [tuple(flt.coords[0])]
        else:
            if ctx is None:
                return None
            centres = [(f.lat, f.lon) for k, f in ctx.get(flt.set).items()
                       if k[0] == "node" and not isinstance(f, Derived)]
            # one GeoDesk query per source pays off only with several candidates per source (waste
            # baskets within 50 m of waste baskets: as many sources as candidates, 0.027 -> 0.063 s)
            if not centres or len(centres) > _AROUND_CORE_MAX_SOURCES or len(centres) * _AROUND_CORE_CAND_PER_SOURCE > n_cand:
                return None
        d = flt.radius / _EARTH_RADIUS
        keys = set()
        for lat, lon in centres:
            phi = math.radians(abs(lat))
            if phi + d >= math.radians(85):
                return None
            meters = flt.radius / (math.cos(max(phi - d, 0.0)) / math.cos(phi)) / _AROUND_CORE_MARGIN
            # GeoDesk measures to an area's filled shape (0 m from inside it), Overpass to its outline: a point
            # inside a university's outline is not within 40 m of it, so areas get the exact test
            keys.update(fkey(f) for f in self._scan(base.around(lat=lat, lon=lon, meters=meters)) if not f.is_area)
        return AroundCore(keys)

    def _edge_keys(self, base, band):
        """Keys of the features of a GeoDesk query that touch an edge band, or for WithinAreas those surely
        inside (InsideAreas). On the grid: a band reaching past ±180° would find nothing, and every candidate
        would pass as inside."""
        if isinstance(band, WithinAreas):
            return self._within_keys(base, band.rels, band.ways)
        return {fkey(f) for f in self._scan(base.intersecting(on_grid(band)))}

    def _within_keys(self, base, rels, ways=()) -> InsideAreas:
        """The features of a GeoDesk query that GeoDesk finds within one of the areas, as InsideAreas.
        Such a feature passes the exact test (_spatial_ok): a node within is inside; a way within has interior
        in the area's interior. Except a closed way GeoDesk treats as an area whose ring runs along the border
        all the way round (an island or coastline ring that is the area's own outline, often tagged
        boundary=administrative): within, but Overpass doesn't count a way that only runs along the border.
        Its ring is then the outer ring of one of the area's polygon parts (a hole's ring isn't within, and
        valid parts touch only at points), so its bounding box is that part's; those get the exact test.
        Checked against the exact test on every candidate of five Scottish areas and nine selectors, about
        1.6 million: never wrong for nodes and line ways; 90 such rings, all caught.
        A closed way among the sources is tested by Overpass in its integer degrees: a feature within its ring
        counts unless it touches the ring's strip (closed_way_band), as with the band of closed ways only."""
        keys = set()
        for a in rels:
            parts = {tuple(int(round(v)) for v in shapely.bounds(p))
                     for p in shapely.get_parts(a.shape) if not p.is_empty}
            for f in self._scan(base.within(a)):
                if f.is_way and f.is_area:
                    b = f.bounds
                    if (b.minx, b.miny, b.maxx, b.maxy) in parts:
                        continue
                keys.add(fkey(f))
        for w in ways:
            ring = _area_shape(w)
            if ring is None:
                continue
            near = {fkey(f) for f in self._scan(base.intersecting(on_grid(closed_way_band(w))))}
            keys.update(k for k in (fkey(f) for f in self._scan(base.within(on_grid(ring)))) if k not in near)
        return InsideAreas(keys)

    def _count_band(self, band):
        """The band polygon for `out count`'s shortcut (fastcount), which counts with GeoDesk and corrects
        the features in the band; for WithinAreas the strip around each area's own border (a border two
        areas share lies inside their union, but the exact test needs it), kept per area set (a long coast's
        buffer costs seconds)."""
        if not isinstance(band, WithinAreas):
            return band

        def build():
            areas = self._kept("areas", band.rels, lambda: _RelationAreas(band.rels))
            strips = [closed_way_band(w) for w in band.ways]
            return unary_union(strips + [s.boundary.buffer(_EDGE_MARGIN, join_style="mitre") for s in areas.shapes])
        return self._kept("count band", band.rels + band.ways, build)

    def _kept(self, kind: str, feats, build):
        """A geometry built from a set of area sources, kept per set and kind (an engine never changes its
        GOL): every statement on the set asked for it again, and for a long coast it costs seconds (Highland
        and six parks: their shapes' union 1.1 s, the count strip about 4 s)."""
        key = (kind, tuple(sorted(fkey(f) for f in feats)))
        cache = self._area_geometries
        g = cache.get(key)
        if g is None:
            g = build()
            cache[key] = g
        return g

    def _outline(self, f, ctx: Ctx):
        """Geometry Overpass uses for spatial tests: points, way segments, and a relation's
        node/way members -- never filled polygons, never sub-relations."""
        k = fkey(f)
        g = ctx.outlines.get(k)
        if g is None:
            if f.is_node:
                g = Point(f.x, f.y)
            elif f.is_way:
                sh = f.shape
                g = LineString(sh.exterior.coords) if sh.geom_type == "Polygon" else sh
            else:
                parts = [Point(m.x, m.y) if m.is_node else self._outline(m, ctx)
                         for m in f.members if m.is_node or m.is_way]
                g = GeometryCollection(parts)
            ctx.outlines[k] = g
        return g

    def _spatial_ok(self, f, pg, ctx: Ctx, area=None) -> bool:
        """Does the element's outline meet the (prepared) filter geometry? For `(area)` a way that only
        runs along (or touches) the border doesn't count."""
        o = self._outline(f, ctx)
        if not pg.intersects(o):
            return False
        if area is None or f.is_node or pg.contains_properly(o):
            return True
        parts = o.geoms if o.geom_type == "GeometryCollection" else [o]
        return any(pg.intersects(g) if g.geom_type == "Point" else g.relate_pattern(area, "T********")
                   for g in parts)

    def _around_exact(self, flt: ql.Around, ctx: Ctx):
        return AroundTest.from_filter(flt, ctx.sets)


class _RelationAreas:
    """The relation areas of an `(area)` filter that GeoDesk treats as areas, for the exact test: each
    one's shape (repaired if invalid) and its prepared form, and an STRtree that picks the shapes whose box
    meets a candidate's outline."""

    def __init__(self, feats):
        shapes = (union_of_areas([s]) for s in (_area_shape(f) for f in feats) if s is not None)
        self.shapes = [s for s in shapes if not s.is_empty]
        self.prepared = [prep(s) for s in self.shapes]
        self.tree = shapely.STRtree(self.shapes) if len(self.shapes) > 1 else None

    def __bool__(self):
        return bool(self.shapes)

    def near(self, outline):
        return range(len(self.shapes)) if self.tree is None else self.tree.query(outline)


class _RingArea:
    """The area Overpass assembles for a relation GeoDesk doesn't treat as one (areas.relation_rings). A
    node on any ring's border, or inside an odd number of rings, is in it (coord_query.cc's rule, as for
    is_in). Ways and relations by the outline test against the rings' symmetric difference: an
    approximation, since Overpass tests them against its area blocks)."""

    def __init__(self, f):
        from osm_bypass.engine.area_tests import ClosedWayArea
        from osm_bypass.engine.areas import relation_rings, rings_shape
        rings = relation_rings(f)
        self.tests = [ClosedWayArea(r) for r in rings]
        self.shape = rings_shape(rings)
        self.prepared = prep(self.shape) if self.shape is not None else None

    def contains(self, f, engine, ctx) -> bool:
        if f.is_node:
            from osm_bypass.geo import geometry as G
            from osm_bypass.engine.area_tests import BORDER, OUTSIDE
            lat, lon = G.ilat(f.lat), G.ilon(f.lon)
            inside = 0
            for t in self.tests:
                if not t.near(lat, lon):
                    continue
                v = t.point(lat, lon)
                if v == BORDER:
                    return True
                inside += v != OUTSIDE
            return inside % 2 == 1
        return self.prepared is not None and engine._spatial_ok(f, self.prepared, ctx, self.shape)


def _area_shape(f):
    """The polygon of an area source: a relation's area, or a closed way's ring. A relation GeoDesk
    doesn't treat as an area (areas.relation_rings) gets the area Overpass assembles from its rings."""
    g = f.shape
    if f.is_way and g.geom_type == "LineString":
        g = Polygon(g.coords) if g.is_ring else None
    elif f.is_relation and not f.is_area:                  # a superset: the exact test is _RingArea's
        from osm_bypass.engine.areas import relation_rings
        g = union_of_areas([Polygon([(n.x, n.y) for n in r]) for r in relation_rings(f)])
    return g if g is not None and g.geom_type in ("Polygon", "MultiPolygon") else None


def _grown_runs(pts, r, run: int = _AROUND_RUN):
    """A superset of the around region of a long polyline (Mercator points): the union of each run of points'
    bounding box grown by r metres, the runs sharing their end points so that every segment is in one."""
    boxes = []
    for i in range(0, len(pts) - 1 or 1, run):
        part = pts[i:i + run + 1]
        xs, ys = [p[0] for p in part], [p[1] for p in part]
        lat = from_mercator(0, max(abs(min(ys)), abs(max(ys))))[0]
        m = float(mercator_reach(r, lat))
        boxes.append(sbox(min(xs) - m, min(ys) - m, max(xs) + m, max(ys) + m))
    return unary_union(boxes)


def _grown_envelope(features, r):
    """The features' common bounding box grown by r metres (a prefilter for large around sets)."""
    x0 = min(f.bounds.minx for f in features)
    y0 = min(f.bounds.miny for f in features)
    x1 = max(f.bounds.maxx for f in features)
    y1 = max(f.bounds.maxy for f in features)
    lat = from_mercator(0, max(abs(y0), abs(y1)))[0]
    m = float(mercator_reach(r, lat))
    return sbox(x0 - m, y0 - m, x1 + m, y1 + m)
