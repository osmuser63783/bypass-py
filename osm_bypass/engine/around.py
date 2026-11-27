# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
# A port of Around_Statement::is_inside (Overpass API statements/around.cc, Copyright (C) 2008-2018
# Roland Olbricht et al., AGPL-3.0-or-later); see NOTICE.md.
"""The exact `around` test.

An element is within r metres of the source when one of its points is within r of a source point
(great-circle distance on Overpass's Earth model), or within r of a source segment (point-to-great-circle
distance, bounded by sqrt(len² + r²) to both segment ends), or when one of its segments meets a source
point or segment the same way. Coordinates are Overpass's decoded 1e-7° values. A shapely STRtree over
the sources in Mercator only preselects the candidates for each element.
"""

from __future__ import annotations

import math

import numpy as np
import shapely
from geodesk import to_mercator
from shapely import affinity
from shapely.geometry import LineString, Point

from osm_bypass.geo import geometry as G
from osm_bypass.geo.antimeridian import GRID_MAX, GRID_MIN, WORLD_WIDTH
from osm_bypass.engine.elements import Derived
from osm_bypass.geo.spherical import (METRES_PER_MERCATOR_UNIT, cartesian, cross, great_circle_distance, line_distance,
                        mercator_reach, segments_intersect)

_SURELY_INSIDE = 0.99          # a bounding box within this share of the radius needs no exact test
_GRID_SLACK = 0.05             # metres: GeoDesk's integer grid against Overpass's 1e-7 degrees, both ends
_RADIANS_PER_UNIT = 2 * math.pi / WORLD_WIDTH
_BATCH_MIN = 64                # from this many candidate nodes and ways, prepare() queries the STRtree in chunks
_BATCH_CHUNK = 500             # candidates per STRtree query (prepare): bounds its pairs and its time
_REFINE_OVER = 32              # a way whose grown box finds more sources, and is longer than twice the margin,
                               # asks again with its shape
_FEW_SOURCES = 8               # up to this many source points and segments, every one is a candidate: the
                               # STRtree query cost 17 of 23 us a candidate for `around` from one place


class _LazyCache(dict):
    """Computes values on first access (cartesian vectors of the source parts actually tested)."""

    def __init__(self, fn):
        super().__init__()
        self.fn = fn

    def __missing__(self, key):
        value = self[key] = self.fn(key)
        return value


class AroundTest:
    """Callable predicate: is a GeoDesk feature within `radius` metres of the sources?"""

    def __init__(self, radius: float):
        self.r = radius
        self.pts: list = []          # source points (lat, lon)
        self.sidx: list = []         # source segment j runs from pts[sidx[j]] to pts[sidx[j] + 1]
        self.single_point = False
        self.tree = None
        self.few = None
        self.pre: dict | None = None    # id(node or way) -> its candidate sources, from prepare()

    # ---- building the sources
    @classmethod
    def from_filter(cls, flt, sets: dict) -> "AroundTest":
        """`(around:r,lat,lon,…)` or `(around.set:r)`; area elements in the set are no sources."""
        test = cls(flt.radius)
        if flt.set is None:
            coords = [tuple(c) for c in flt.coords]
            if len(coords) == 1:
                test.pts.append(coords[0])
                test.single_point = flt.radius > 0
            else:
                test._add_line(coords)
        else:
            for k, f in sets.get(flt.set, {}).items():
                if not isinstance(f, Derived) and k[0] != "area":
                    test._add_feature(f)
        test._index()
        return test

    def _add_line(self, line):
        base = len(self.pts)
        self.pts.extend(line)
        self.sidx.extend(range(base, base + len(line) - 1))

    def _add_feature(self, f):
        if f.is_node:
            self.pts.append(G.decoded(f.lat, f.lon))
        elif f.is_way:
            self._add_line([G.decoded(n.lat, n.lon) for n in f.nodes])
        else:
            for m in f.members:
                if m.is_node:
                    self.pts.append(G.decoded(m.lat, m.lon))
                elif m.is_way:
                    self._add_line([G.decoded(n.lat, n.lon) for n in m.nodes])

    def _segment(self, j):
        i = self.sidx[j]
        return self.pts[i], self.pts[i + 1]

    def _index(self):
        if not self.pts:
            return
        if not self.sidx and len(self.pts) == 1 and self.r > 0:
            self.single_point = True           # one node in an input set, as in a foreach: the box shortcut too
        if self.single_point:
            self.src_xy = _merc(self.pts[0])
        self.few = (list(range(len(self.pts))), list(range(len(self.sidx)))) \
            if len(self.pts) + len(self.sidx) <= _FEW_SOURCES else None
        pxy = np.fromiter((c for p in self.pts for c in _merc(p)), float, 2 * len(self.pts)).reshape(-1, 2)
        geoms = [shapely.points(pxy)]
        if self.sidx:
            si = np.asarray(self.sidx)
            geoms.append(shapely.linestrings(np.stack([pxy[si], pxy[si + 1]], axis=1)))
        self.tree = shapely.STRtree(np.concatenate(geoms))
        self.pcart = _LazyCache(lambda i: cartesian(*self.pts[i]))
        self.scart = _LazyCache(lambda j: tuple(cartesian(*p) for p in self._segment(j)))
        self.snorm = _LazyCache(lambda j: cross(*self.scart[j]))

    # ---- the test
    def prepare(self, cands) -> None:
        """The candidate sources of many nodes and ways from STRtree queries of _BATCH_CHUNK elements each,
        instead of one query per element (shapely's per-call cost was half of `node.villages(around.roads:2000)`,
        and 4.2 of 9.4 s for 41,485 buildings around 230 bus stops: GeoDesk's core leaves areas out, so every
        building gets the exact test). A chunk is queried when the test reaches its first element and replaces
        the last one: one query for all the elements held every pair at once (Durham's highway nodes
        around:1000: 10 GB in one uninterruptible call). A node is its point, a way its bounding box grown by a
        grid unit (GeoDesk's integer grid against Overpass's 1e-7 degrees), with the margin of _candidates at
        the box's latitude furthest from the equator (an ulp of cos(lat) can't matter: the margin is 1.3 r + 50
        units), so the pairs are a superset of _candidates'; a way whose box finds more than _REFINE_OVER
        sources and is longer than twice the margin asks again with its shape (_load_chunk). Elements near the grid's edge keep _candidates,
        which also looks across the 180° meridian; relations test their members one by one."""
        if self.tree is None or self.few is not None:
            return
        feats = [f for f in cands if not f.is_relation]
        if len(feats) < _BATCH_MIN:
            return
        self._feats, self._order, self._chunk = feats, {id(f): i for i, f in enumerate(feats)}, None
        self.pre, self._refined = {}, {}

    def _load_chunk(self, i: int) -> None:
        start = i - i % _BATCH_CHUNK
        feats = self._feats[start:start + _BATCH_CHUNK]
        box = np.empty((len(feats), 4))
        lat = np.empty(len(feats))
        is_node = np.fromiter((f.is_node for f in feats), bool, len(feats))
        for j, f in enumerate(feats):
            if is_node[j]:
                x, y = _merc(G.decoded(f.lat, f.lon))
                box[j], lat[j] = (x, y, x, y), f.lat
            else:
                b = f.bounds
                box[j] = (b.minx - 1, b.miny - 1, b.maxx + 1, b.maxy + 1)
                lat[j] = _lat_of(max(abs(b.miny), abs(b.maxy)) + 1)
        margin = mercator_reach(self.r, lat)
        inner = (box[:, 2] + margin <= GRID_MAX) & (box[:, 0] - margin >= GRID_MIN)
        which = np.flatnonzero(inner)
        b, m = box[which], margin[which]
        qi, si = self.tree.query(shapely.box(b[:, 0] - m, b[:, 1] - m, b[:, 2] + m, b[:, 3] + m))
        npts, k = len(self.pts), np.arange(len(which) + 1)
        is_pt = si < npts                       # pairs come sorted by element: split once, slice per element
        self._ppts, self._psegs = si[is_pt], si[~is_pt] - npts
        bp, bs = np.searchsorted(qi[is_pt], k).tolist(), np.searchsorted(qi[~is_pt], k).tolist()
        self.pre = {id(feats[w]): (bp[j], bp[j + 1], bs[j], bs[j + 1]) for j, w in enumerate(which.tolist())}
        self._chunk = start
        # a long way's box holds every source beside it (roads within 0 m of Aberdeen's buildings: 17.5 s by
        # box, 2.1 s by line): those ways ask again with their own shape, a polygon for an area (sources
        # inside it are candidates too: more, never fewer). Not every way: dwithin on 40,000 buildings'
        # polygons took longer than the boxes saved
        side = np.maximum(b[:, 2] - b[:, 0], b[:, 3] - b[:, 1])     # a building next to a 400 m radius isn't
        heavy = [j for j, w in enumerate(which.tolist()) if not is_node[w] and side[j] > 2 * m[j]
                 and bp[j + 1] - bp[j] + bs[j + 1] - bs[j] > _REFINE_OVER]
        self._refined = {}
        if heavy:
            ws = which[heavy]
            ri, rs = self.tree.query([feats[w].shape for w in ws.tolist()], predicate="dwithin",
                                     distance=margin[ws] + 1)       # + the grid unit the boxes were grown by
            cut = np.searchsorted(ri, np.arange(len(ws) + 1)).tolist()      # pairs come sorted by way
            for j, w in enumerate(ws.tolist()):
                mine = rs[cut[j]:cut[j + 1]]
                self._refined[id(feats[w])] = (mine[mine < npts].tolist(), (mine[mine >= npts] - npts).tolist())

    def _prepared(self, f):
        """The candidate sources prepare() found for a node or way, or None (then _line_inside asks itself)."""
        if self.pre is None:
            return None
        i = self._order.get(id(f))
        if i is not None and (self._chunk is None or not self._chunk <= i < self._chunk + _BATCH_CHUNK):
            self._load_chunk(i)
        refined = self._refined.get(id(f))
        if refined is not None:
            return refined
        hit = self.pre.get(id(f))
        if hit is None:
            return None
        return self._ppts[hit[0]:hit[1]].tolist(), self._psegs[hit[2]:hit[3]].tolist()

    def __call__(self, f) -> bool:
        if self.tree is None:
            return False
        if self.single_point and not f.is_node and self._surely_inside(f):
            return True
        if f.is_node:
            return self._line_inside([G.decoded(f.lat, f.lon)], self._prepared(f))
        if f.is_way:
            return self._line_inside([G.decoded(n.lat, n.lon) for n in f.nodes], self._prepared(f))
        for m in f.members:
            if m.is_node and self._line_inside([G.decoded(m.lat, m.lon)]):
                return True
            if m.is_way and self._line_inside([G.decoded(n.lat, n.lon) for n in m.nodes]):
                return True
        return False

    def _surely_inside(self, f) -> bool:
        """The whole bounding box near enough to the single source point: inside, whatever the shape. A bound
        without trigonometry for each corner: the straight Mercator segment from the source to any point of
        the box is a path on Overpass's sphere no longer than its Mercator length times the scale nearest
        the equator, sech(y), and the great circle is never longer than a path (4 distances a building cost
        255 of 1,200 s profiled for buildings near the planet's small places). _GRID_SLACK covers
        GeoDesk's integer grid against Overpass's 1e-7 degrees."""
        b = f.bounds
        sx, sy = self.src_xy
        dx = max(abs(b.minx - sx), abs(b.maxx - sx))
        dy = max(abs(b.miny - sy), abs(b.maxy - sy))
        lo, hi = min(b.miny, sy), max(b.maxy, sy)
        y0 = 0 if lo <= 0 <= hi else min(abs(lo), abs(hi))
        reach = math.hypot(dx, dy) * METRES_PER_MERCATOR_UNIT / math.cosh(y0 * _RADIANS_PER_UNIT)
        return reach + _GRID_SLACK <= self.r * _SURELY_INSIDE

    def _line_inside(self, line, pre=None) -> bool:
        if not line:
            return False
        cand_pts, cand_segs = pre if pre is not None else self._candidates(line)
        if not cand_pts and not cand_segs:
            return False
        if any(self._point_inside(p, cand_pts, cand_segs) for p in line):
            return True
        return any(self._segment_inside(a, b, cand_pts, cand_segs) for a, b in zip(line, line[1:]))

    def _candidates(self, line):
        if self.few is not None:
            return self.few
        g = Point(_merc(line[0])) if len(line) == 1 else LineString([_merc(p) for p in line])
        lat = line[0][0]
        margin = float(mercator_reach(self.r, lat))
        idx = self.tree.query(g, predicate="dwithin", distance=margin)
        x0, _, x1, _ = g.bounds
        for shift, near_edge in ((-WORLD_WIDTH, x1 + margin > GRID_MAX), (WORLD_WIDTH, x0 - margin < GRID_MIN)):
            if near_edge:                  # sources just across the 180° meridian sit a world width away
                idx = np.union1d(idx, self.tree.query(affinity.translate(g, shift), predicate="dwithin",
                                                      distance=margin))
        npts = len(self.pts)
        return [int(i) for i in idx if i < npts], [int(i) - npts for i in idx if i >= npts]

    def _near_segment(self, p, a, b) -> bool:
        """Within the sqrt(len² + r²) bound of both segment ends (the line distance is checked first)."""
        lim = math.sqrt(great_circle_distance(a[0], a[1], b[0], b[1]) ** 2 + self.r * self.r)
        return (great_circle_distance(p[0], p[1], a[0], a[1]) <= lim
                and great_circle_distance(p[0], p[1], b[0], b[1]) <= lim)

    def _point_inside(self, p, cand_pts, cand_segs) -> bool:
        for i in cand_pts:
            q = self.pts[i]
            if (self.r > 0 and great_circle_distance(q[0], q[1], p[0], p[1]) <= self.r) or \
                    (abs(q[0] - p[0]) < 1e-7 and abs(q[1] - p[1]) < 1e-7):
                return True
        c = cartesian(*p)
        for j in cand_segs:
            a, b = self._segment(j)
            if line_distance(self.snorm[j], c) <= self.r and self._near_segment(p, a, b):
                return True
        return False

    def _segment_inside(self, a, b, cand_pts, cand_segs) -> bool:
        ca, cb = cartesian(*a), cartesian(*b)
        norm = cross(ca, cb)
        for i in cand_pts:
            if line_distance(norm, self.pcart[i]) <= self.r and self._near_segment(self.pts[i], a, b):
                return True
        return any(segments_intersect(self.scart[j], self.snorm[j], (ca, cb), norm) for j in cand_segs)


def _merc(p):
    return to_mercator(p[1], p[0])


def _lat_of(y: float) -> float:
    """The latitude of a Mercator y in GeoDesk's units."""
    return math.degrees(math.atan(math.sinh(y * _RADIANS_PER_UNIT)))
