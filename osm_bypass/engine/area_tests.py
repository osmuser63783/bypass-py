# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
# A port of the point and segment tests in Overpass API data/tilewise_geometry.h (rel_pos_ilat_ilon,
# rel_position) and their use in statements/area_query.cc (Copyright (C) 2008-2018 Roland Olbricht et
# al., AGPL-3.0-or-later); see NOTICE.md.
"""Overpass's tests for closed ways used as areas (`(area.x)` where x holds closed ways).

Everything happens in Overpass's integer coordinates (ilat = (lat + 91)·10⁷, ilon = lon·10⁷) with straight
segments in degrees, not in GeoDesk's Mercator. Each area is tested on its own (never a union):

- a point is inside, outside, or on the border (within half a unit of an edge, measured in latitude);
- a node is in an area when it is inside or on the border;
- a way is in an area when an endpoint of one of its segments is strictly inside, a segment properly
  crosses an edge, or -- where it touches edges -- the midpoint between consecutive touching points is
  strictly inside. Midpoints use C's integer division, so the midpoint of an edge shared with the area
  (terraced houses) can land half a unit inside: Overpass then counts the way as inside, and so do we.
- a relation is in an area when a node member is strictly inside or a way member is in it.

Overpass runs these tests tile by tile (0x10000 units square) with a parity carried in from each tile's
south-west corner; for ordinary rings that equals the whole-ring test here. Segments longer than a tile
pair are split by Overpass at great-circle points, which this port doesn't do (no effect for buildings,
landuse and similar outlines).
"""

from __future__ import annotations

import shapely

from osm_bypass.geo import geometry as G

OUTSIDE, INSIDE, BORDER = 0, 1, 2
_BAND_MIN = 64              # rings with more edges get longitude bands
_EDGES_PER_BAND = 16        # bands sized to the ring: about this many edges each
_MAX_BANDS = 65536


def _segment(a, b):
    """(ilat_west, ilon_west, ilat_east, ilon_east): Overpass orders segment ends west to east."""
    return (a[0], a[1], b[0], b[1]) if a[1] < b[1] else (b[0], b[1], a[0], a[1])


def _ipoints(nodes):
    return [(G.ilat(n.lat), G.ilon(n.lon)) for n in nodes]


def _cdiv2(v: int) -> int:
    """C's (int64) v / 2: truncation toward zero."""
    return v // 2 if v >= 0 else -((-v) // 2)


class ClosedWayArea:
    """One closed way as an Overpass area."""

    def __init__(self, nodes):
        pts = _ipoints(nodes)
        self.segments = [_segment(a, b) for a, b in zip(pts, pts[1:])]
        lats = [p[0] for p in pts]
        lons = [p[1] for p in pts]
        self.bounds = (min(lats), min(lons), max(lats), max(lons)) if pts else (0, 0, -1, -1)
        self._bands = None
        if len(self.segments) > _BAND_MIN:
            self._bands_for_edges()

    def _bands_for_edges(self):
        """Longitude bands, each listing the edges whose longitude range meets it. Both tests only look at
        edges whose range holds the point's longitude (or meets the segment's), and their answers don't depend
        on the order the edges come in, so a band gives the same answers as the whole ring. A country-sized
        closed way has thousands of edges, and every point tested walked all of them."""
        w, e = self.bounds[1], self.bounds[3]
        n = min(_MAX_BANDS, max(1, len(self.segments) // _EDGES_PER_BAND))
        self._w, self._width = w, max(1, -(-(e - w + 1) // n))
        n = (e - w) // self._width + 1
        self._bands = bands = [[] for _ in range(n)]
        for i, (_, lon_w, _, lon_e) in enumerate(self.segments):
            for b in range(self._band(lon_w), self._band(lon_e) + 1):
                bands[b].append(i)

    def _band(self, lon: int) -> int:
        return min(len(self._bands) - 1, max(0, (lon - self._w) // self._width))

    def _edges_at(self, lon: int):
        """The edges that can matter at this longitude (each once)."""
        if self._bands is None:
            return self.segments
        if not self.bounds[1] <= lon <= self.bounds[3]:
            return ()
        segs = self.segments
        return [segs[i] for i in self._bands[self._band(lon)]]

    def _edges_between(self, lon_a: int, lon_b: int):
        """The edges whose longitude range can meet [lon_a, lon_b] (each once)."""
        if self._bands is None:
            return self.segments
        lo, hi = max(lon_a, self.bounds[1]), min(lon_b, self.bounds[3])
        if lo > hi:
            return ()
        segs, seen = self.segments, set()
        for b in range(self._band(lo), self._band(hi) + 1):
            seen.update(self._bands[b])
        return [segs[i] for i in sorted(seen)]

    def near(self, lat: int, lon: int) -> bool:
        s, w, n, e = self.bounds
        return s <= lat <= n and w <= lon <= e

    def point(self, lat_p: int, lon_p: int) -> int:
        """rel_pos_ilat_ilon: a vertical ray from the point southwards, edges half-open [west, east)."""
        inside = False
        for lat_w, lon_w, lat_e, lon_e in self._edges_at(lon_p):
            if lon_w == lon_p:
                if lat_w == lat_p:
                    return BORDER
                if lon_w == lon_e:                         # vertical edge through the point's longitude
                    if min(lat_w, lat_e) <= lat_p <= max(lat_w, lat_e):
                        return BORDER
                else:
                    inside ^= lat_w < lat_p
            elif lon_e == lon_p:
                if lat_e == lat_p:
                    return BORDER
            elif lon_w < lon_p < lon_e:
                isect_lat = lat_w + (float(lon_p) - lon_w) * (lat_e - lat_w) / (lon_e - lon_w)
                if isect_lat - .5 < lat_p:
                    if lat_p < isect_lat + .5:
                        return BORDER
                    inside = not inside
        return INSIDE if inside else OUTSIDE

    def segment_inside(self, seg) -> bool:
        """rel_position(idx, segment, block): a proper crossing, or a touching midpoint strictly inside."""
        s_lat_w, s_lon_w, s_lat_e, s_lon_e = seg
        d_lon, d_lat = float(s_lon_e - s_lon_w), float(s_lat_e) - s_lat_w
        touching = []
        for a_lat_w, a_lon_w, a_lat_e, a_lon_e in self._edges_between(s_lon_w, s_lon_e):
            if not (a_lon_w <= s_lon_e and s_lon_w <= a_lon_e):
                continue
            scal_a_w = (float(a_lat_w) - s_lat_w) * d_lon - (a_lon_w - s_lon_w) * d_lat
            scal_a_e = (float(a_lat_e) - s_lat_w) * d_lon - (a_lon_e - s_lon_w) * d_lat
            if scal_a_e * scal_a_w > 0:
                continue
            a_d_lon, a_d_lat = float(a_lon_e - a_lon_w), float(a_lat_e) - a_lat_w
            scal_s_w = (float(s_lat_w) - a_lat_w) * a_d_lon - (s_lon_w - a_lon_w) * a_d_lat
            scal_s_e = (float(s_lat_e) - a_lat_w) * a_d_lon - (s_lon_e - a_lon_w) * a_d_lat
            if scal_s_e * scal_s_w > 0:
                continue
            if scal_a_w == 0:
                touching.append((a_lat_w, a_lon_w))
                if scal_a_e == 0:
                    touching.append((a_lat_e, a_lon_e))
            elif scal_a_e == 0:
                touching.append((a_lat_e, a_lon_e))
            elif scal_s_w == 0:
                touching.append((s_lat_w, s_lon_w))
            elif scal_s_e != 0:
                return True                                # a proper crossing
        if not touching:
            return False
        pts = sorted(set(touching + [(s_lat_w, s_lon_w), (s_lat_e, s_lon_e)]))
        return any(self.point((a[0] + b[0]) // 2, _cdiv2(a[1] + b[1])) == INSIDE for a, b in zip(pts, pts[1:]))

    # ---- elements
    def contains_node(self, lat: int, lon: int, accept_border: bool) -> bool:
        if not self.near(lat, lon):
            return False
        pos = self.point(lat, lon)
        return pos == INSIDE or (accept_border and pos == BORDER)

    def contains_way(self, pts) -> bool:
        """pts: the way's integer points. ways_contained_in: endpoints, then edges."""
        if not pts:
            return False
        lats = [p[0] for p in pts]
        lons = [p[1] for p in pts]
        s, w, n, e = self.bounds
        if max(lats) < s or min(lats) > n or max(lons) < w or min(lons) > e:
            return False
        for a, b in zip(pts, pts[1:]):
            if self.point(*a) == INSIDE or self.point(*b) == INSIDE:
                return True
            if self.segment_inside(_segment(a, b)):
                return True
        return len(pts) == 1 and self.point(*pts[0]) == INSIDE


class ClosedWayAreas:
    """A set of closed-way areas; an element is in the set when it is in one of them. An STRtree over
    the areas' bounds (in integer lon/lat) picks the areas worth testing."""

    def __init__(self, ways):
        self.areas = [ClosedWayArea(list(w.nodes)) for w in ways]
        boxes = [shapely.box(a.bounds[1], a.bounds[0], a.bounds[3], a.bounds[2]) for a in self.areas]
        self.tree = shapely.STRtree(boxes) if boxes else None

    def __bool__(self):
        return bool(self.areas)

    def _near(self, pts):
        lats = [p[0] for p in pts]
        lons = [p[1] for p in pts]
        hits = self.tree.query(shapely.box(min(lons), min(lats), max(lons), max(lats)))
        return [self.areas[i] for i in hits]

    def contains(self, f) -> bool:
        if self.tree is None:
            return False
        if f.is_node:
            return self._node_in((G.ilat(f.lat), G.ilon(f.lon)), accept_border=True)
        if f.is_way:
            return self._way_in(_ipoints(f.nodes))
        for m in f.members:                    # relations: node members strictly inside, or way members
            if m.is_node and self._node_in((G.ilat(m.lat), G.ilon(m.lon)), accept_border=False):
                return True
            if m.is_way and self._way_in(_ipoints(m.nodes)):
                return True
        return False

    def _node_in(self, p, accept_border: bool) -> bool:
        return any(a.contains_node(p[0], p[1], accept_border) for a in self._near([p]))

    def _way_in(self, pts) -> bool:
        return bool(pts) and any(a.contains_way(pts) for a in self._near(pts))
