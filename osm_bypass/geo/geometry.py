# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
# Parts are ports of Overpass API core/geometry.cc and core/four_field_index.cc
#   (Copyright (C) 2008-2018 Roland Olbricht et al., AGPL-3.0-or-later); see NOTICE.md.
"""Port of Overpass's geometry model (src/overpass_api/core/geometry.cc, four_field_index.cc).

Geometries are what `geom()`, `center()`, `trace()`, `hull()`, `gcat()`, `pt()`, `lstr()` and
`poly()` produce, what `make`/`convert` store under `::geom`, and what `lat()`, `lon()`,
`length()` and `angle()` read. Points are (lat, lon) tuples of doubles; (100., 200.) marks an
invalid point. The algorithms, thresholds and C integer arithmetic follow the C++ line by line
so that outputs (vertex order, ring orientation, interpolated points) are identical.
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right

INVALID = (100.0, 200.0)
_DEG = math.acos(0) / 90.0


# ---------------------------------------------------------------- C integer helpers

def u32(x: int) -> int:
    return x & 0xffffffff


def i32(x: int) -> int:
    x &= 0xffffffff
    return x - 0x100000000 if x & 0x80000000 else x


def ilat(lat: float) -> int:
    """index_computations.h: uint32 ilat(double)."""
    return u32(int((lat + 91.0) * 10000000 + 0.5))


def ilon(lon: float) -> int:
    """int32 ilon(double): truncation toward zero after +-0.5."""
    return i32(int(lon * 10000000 + (0.5 if lon > 0 else -0.5)))


def lat_of(ilat_u32: int) -> float:
    return u32(ilat_u32) / 10000000 - 91.0


def lon_of(ilon_i32: int) -> float:
    return i32(ilon_i32) / 10000000


def decoded(lat: float, lon: float) -> tuple[float, float]:
    """The double Overpass holds for a stored coordinate (1e-7 integer grid). In range, (lat + 91) * 1e7 is
    below 2^32 and |lon * 1e7| below 2^31, so the 32-bit wrap of ilat/ilon can't change anything and is
    skipped: the same doubles at half the cost (1.3 million points; it was 4.4 of 8 us a way in
    length())."""
    if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
        return (int((lat + 91.0) * 10000000 + 0.5) / 10000000 - 91.0,
                int(lon * 10000000 + (0.5 if lon > 0 else -0.5)) / 10000000)
    return lat_of(ilat(lat)), lon_of(ilon(lon))


def eps_equal(a, b) -> bool:
    return abs(a[0] - b[0]) < 1e-7 and abs(a[1] - b[1]) < 1e-7


# ---------------------------------------------------------------- bounds

class Bbox:
    __slots__ = ("south", "west", "north", "east")

    def __init__(self, s, w, n, e):
        self.south, self.west, self.north, self.east = s, w, n, e

    def valid(self) -> bool:
        return (-90.0 <= self.south <= self.north <= 90.0 and -180.0 <= self.east <= 180.0
                and -180.0 <= self.west <= 180.0)

    def center_lat(self) -> float:
        return (self.south + self.north) / 2

    def center_lon(self) -> float:
        if self.west <= self.east:
            return (self.west + self.east) / 2
        if (self.west + self.east) / 2 <= 0:
            return (self.west + self.east) / 2 + 180.0
        return (self.west + self.east) / 2 - 180.0


def bbox_intersects(bb: Bbox, frm, to) -> bool:
    """Bbox_Double::intersects (segment against box, 5e-8 tolerance)."""
    s, w, n, e = bb.south, bb.west, bb.north, bb.east
    flon, tlon = frm[1], to[1]
    if frm[1] < 0. and to[1] - frm[1] > 180.:
        flon += 360.
    if to[1] < 0. and frm[1] - to[1] > 180.:
        tlon += 360.
    df = 0.0
    if frm[0] + 5e-8 < s:
        if to[0] + 5e-8 < s:
            return False
        if to[0] - 5e-8 > frm[0]:
            df = (tlon - flon) * (s - frm[0]) / (to[0] - frm[0])
    elif frm[0] - 5e-8 > n:
        if to[0] - 5e-8 > n:
            return False
        if to[0] + 5e-8 < frm[0]:
            df = (tlon - flon) * (n - frm[0]) / (to[0] - frm[0])
    if to[0] + 5e-8 < s and frm[0] - 5e-8 > to[0]:
        tlon += (flon - tlon) * (s - to[0]) / (frm[0] - to[0])
    elif to[0] - 5e-8 > n and frm[0] + 5e-8 < to[0]:
        tlon += (flon - tlon) * (n - to[0]) / (frm[0] - to[0])
    flon += df
    lo, hi = min(flon, tlon), max(flon, tlon)
    if w <= e:
        if hi < 180.:
            return lo - 5e-8 <= e and hi + 5e-8 >= w
        if lo > 180.:
            return lo - 5e-8 - 360. <= e and hi + 5e-8 - 360. >= w
        return lo - 5e-8 <= e and hi + 5e-8 - 360. >= w
    if hi < 180.:
        return lo - 5e-8 <= e or hi + 5e-8 >= w
    if lo > 180.:
        return lo - 5e-8 - 360. <= e or hi + 5e-8 - 360. >= w
    return True


ZERO_QUAD = (-91.0, -214.7483648)       # what ::lat/::lon decode Quad_Coord(0, 0) -- a dropped point -- to


def _invalid_bbox():
    return Bbox(100.0, 200.0, 100.0, 200.0)


def _bounds_of_points(pts) -> Bbox:
    south, west, north, east = 100.0, 200.0, -100.0, -200.0
    for la, lo in pts:
        if la < 100.:
            south, west = min(south, la), min(west, lo)
            north, east = max(north, la), max(east, lo)
    if north == -100.0:
        return _invalid_bbox()
    if east - west > 180.0:
        ww, we = 180.0, -180.0
        for la, lo in pts:
            if la < 100.:
                if lo > 0:
                    ww = min(ww, lo)
                else:
                    we = max(we, lo)
        if ww - we > 180.0:
            return Bbox(south, ww, north, we)
        return Bbox(south, -180.0, north, 180.0)
    return Bbox(south, west, north, east)


def _bounds_of_lines(lines) -> Bbox:
    return _bounds_of_points([p for ln in lines for p in ln])


def _bounds_of_components(comps) -> Bbox:
    south, west, north, east = 100.0, 200.0, -100.0, -200.0
    wrapped = False
    for c in comps:
        if c.has_bbox():
            south, north = min(south, c.south()), max(north, c.north())
            west, east = min(west, c.west()), max(east, c.east())
            wrapped |= c.east() < c.west()
    if north == -100.0:
        return _invalid_bbox()
    if not wrapped and east - west <= 180.:
        return Bbox(south, west, north, east)
    west, east = 200., -200.
    for c in comps:
        if not c.has_bbox():
            continue
        if c.east() <= 0:
            east = max(east, c.east())
            if c.west() >= 0:
                west = min(west, c.west())
        elif c.west() >= 0:
            west = min(west, c.west())
        else:
            return Bbox(south, -180.0, north, 180.0)
    if west - east > 180.:
        return Bbox(south, west, north, east)
    return Bbox(south, -180.0, north, 180.0)


# ---------------------------------------------------------------- geometry classes

class Geometry:
    def has_center(self): return False
    def center_lat(self): return 0.0
    def center_lon(self): return 0.0
    def has_bbox(self): return False
    def south(self): return 0.0
    def north(self): return 0.0
    def west(self): return 0.0
    def east(self): return 0.0
    def has_line_geometry(self): return False
    def line(self): return None
    def has_multiline_geometry(self): return False
    def multiline(self): return None
    def has_components(self): return False
    def components(self): return None
    def has_faithful_way_geometry(self): return False
    def way_size(self): return 0
    def way_pos_is_valid(self, i): return False
    def way_pos(self, i): return (0.0, 0.0)


class Null(Geometry):
    pass


class Point(Geometry):
    def __init__(self, lat, lon):
        self.pt = (lat, lon)

    def has_center(self): return True
    def center_lat(self): return self.pt[0]
    def center_lon(self): return self.pt[1]
    def has_bbox(self): return True
    def south(self): return self.pt[0]
    def north(self): return self.pt[0]
    def west(self): return self.pt[1]
    def east(self): return self.pt[1]


class _Bounded(Geometry):
    _b = None

    def _bounds(self) -> Bbox:
        raise NotImplementedError

    def b(self):
        if self._b is None:
            self._b = self._bounds()
        return self._b

    def center_lat(self): return self.b().center_lat()
    def center_lon(self): return self.b().center_lon()
    def south(self): return self.b().south
    def north(self): return self.b().north
    def west(self): return self.b().west
    def east(self): return self.b().east


class Linestring(_Bounded):
    def __init__(self, points):
        self.points = list(points)

    def _bounds(self): return _bounds_of_points(self.points)
    def has_center(self): return True
    def has_bbox(self): return True
    def has_line_geometry(self): return True
    def line(self): return self.points
    def has_faithful_way_geometry(self): return True
    def way_size(self): return len(self.points)
    def way_pos_is_valid(self, i): return i < len(self.points)
    def way_pos(self, i): return self.points[i]


class PartialWay(_Bounded):
    def __init__(self, points=()):
        self.points = []
        self.segments = []
        self.has_coords = False
        for p in points:
            self.add_point(p)

    def add_point(self, p):
        self._b = None
        if p[0] < 100.:
            if not self.points or self.points[-1][0] >= 100.:
                self.segments.append([])
            self.segments[-1].append(p)
            self.has_coords = True
        self.points.append(p)

    def _bounds(self): return _bounds_of_points(self.points)
    def has_center(self): return self.has_coords
    def center_lat(self): return self.b().center_lat() if self.has_coords else 0.0
    def center_lon(self): return self.b().center_lon() if self.has_coords else 0.0
    def has_bbox(self): return self.has_coords
    def has_line_geometry(self): return len(self.segments) == 1
    def line(self): return self.segments[0] if len(self.segments) == 1 else None
    def has_multiline_geometry(self): return True
    def multiline(self): return self.segments
    def has_faithful_way_geometry(self): return True
    def way_size(self): return len(self.points)
    def way_pos_is_valid(self, i): return i < len(self.points) and self.points[i][0] < 100.
    def way_pos(self, i): return self.points[i]


class FreePolygon(_Bounded):
    def __init__(self, lines=()):
        self.lines = []
        for ln in lines:
            ln = list(ln)
            if ln[0] != ln[-1]:
                ln.append(ln[0])
            self.lines.append(ln)

    def add_linestring(self, ln):
        if len(ln) < 2:
            return
        self._b = None
        ln = list(ln)
        if ln[0] != ln[-1]:
            ln.append(ln[0])
        self.lines.append(ln)

    def _bounds(self): return _bounds_of_lines(self.lines)
    def has_center(self): return True
    def has_bbox(self): return True
    def has_multiline_geometry(self): return True
    def multiline(self): return self.lines


class Compound(_Bounded):
    def __init__(self, comps=None):
        self.comps = list(comps or [])

    def add_component(self, g):
        self._b = None
        self.comps.append(g)

    def _bounds(self): return _bounds_of_components(self.comps)
    def has_center(self): return self.b().valid()
    def has_bbox(self): return self.b().valid()
    def has_components(self): return True
    def components(self): return self.comps


class PartialRelation(Compound):
    def __init__(self):
        super().__init__()
        self.has_coords = False

    def add_placeholder(self):
        self.comps.append(Null())

    def add_point(self, p):
        self._b = None
        if p[0] < 100.:
            self.has_coords = True
            self.comps.append(Point(*p))
        else:
            self.comps.append(Null())

    def start_way(self):
        self.comps.append(PartialWay())

    def add_way_point(self, p):
        self._b = None
        if isinstance(self.comps[-1], PartialWay):
            self.has_coords = True
            self.comps[-1].add_point(p)

    def add_way_placeholder(self):
        if isinstance(self.comps[-1], PartialWay):
            self.comps[-1].add_point(INVALID)

    def has_center(self): return self.has_coords and self.b().valid()
    def center_lat(self): return self.b().center_lat() if self.has_coords else 0.0
    def center_lon(self): return self.b().center_lon() if self.has_coords else 0.0
    def has_bbox(self): return self.has_coords and self.b().valid()


# ---------------------------------------------------------------- length, trace, hull

def great_circle_dist(lat1, lon1, lat2, lon2) -> float:
    if lat1 == lat2 and lon1 == lon2:
        return 0.0
    sp = math.cos((lat2 - lat1) * _DEG) + math.cos(lat1 * _DEG) * math.cos(lat2 * _DEG) * (
        math.cos((lon2 - lon1) * _DEG) - 1)
    if sp > 1:
        sp = 1.0
    return math.acos(sp) * (10 * 1000 * 1000 / math.acos(0))


_GC_METRES = 10 * 1000 * 1000 / math.acos(0)     # Overpass's metres per radian (great_circle_dist)


def _line_length(ln) -> float:
    """The sum of great_circle_dist over a line's segments, with the same operations in the same order (so
    the same doubles), inlined and with each vertex's cos(lat) taken once instead of twice."""
    if len(ln) < 2:
        return 0.0
    cos, acos = math.cos, math.acos
    r = 0.0
    la0, lo0 = ln[0]
    c0 = cos(la0 * _DEG)
    for i in range(1, len(ln)):
        la1, lo1 = ln[i]
        c1 = cos(la1 * _DEG)
        if la0 != la1 or lo0 != lo1:
            sp = cos((la1 - la0) * _DEG) + c0 * c1 * (cos((lo1 - lo0) * _DEG) - 1)
            r += acos(1.0 if sp > 1 else sp) * _GC_METRES
        la0, lo0, c0 = la1, lo1, c1
    return r


def length(g: Geometry) -> float:
    r = 0.0
    if g.has_components():
        for c in g.components():
            r += length(c) if c is not None else 0.0
    elif g.has_line_geometry():
        r += _line_length(g.line())
    elif g.has_faithful_way_geometry():
        for i in range(1, g.way_size()):
            if g.way_pos_is_valid(i - 1) and g.way_pos_is_valid(i):
                a, b = g.way_pos(i - 1), g.way_pos(i)
                r += great_circle_dist(a[0], a[1], b[0], b[1])
    return r


def _collect(nodes, lines, g):
    if g.has_components():
        for c in g.components():
            if c is not None:
                _collect(nodes, lines, c)
    elif g.has_line_geometry():
        lines.append(list(g.line()))
    elif g.has_multiline_geometry():
        lines.extend(list(x) for x in g.multiline())
    elif g.has_center():
        nodes.append((g.center_lat(), g.center_lon()))


def _lstr_key(pts):
    """Linestring_Geometry_Ptr ordering: size, then points read from the smaller end."""
    seq = pts[::-1] if pts[-1] < pts[0] else pts
    return (len(pts), tuple(seq))


def make_trace(g: Geometry) -> Geometry:
    nodes, lines = [], []
    _collect(nodes, lines, g)
    nodes = sorted(set(nodes))
    count: dict = {}
    for p in nodes:
        count[p] = count.get(p, 0) + 1
    for ln in lines:
        if not ln:
            continue
        count[ln[0]] = count.get(ln[0], 0) + 2
        count[ln[-1]] = count.get(ln[-1], 0) + 2
        for p in ln[1:-1]:
            count[p] = count.get(p, 0) + 1
    res = Compound()
    for p in nodes:
        res.add_component(Point(*p))
    seen = set()

    def emit(pts):
        k = _lstr_key(pts)
        if k not in seen:
            seen.add(k)
            res.add_component(Linestring(pts))

    for ln in lines:
        if not ln:
            continue
        pts = [ln[0]]
        for p in ln[1:-1]:
            if count.get(p, 0) > 1:
                pts.append(p)
                emit(pts)
                pts = []
            pts.append(p)
        pts.append(ln[-1])
        emit(pts)
    return res


def _collect_points(nodes, g):
    if g.has_components():
        for c in g.components():
            if c is not None:
                _collect_points(nodes, c)
    elif g.has_line_geometry():
        nodes.extend(g.line())
    elif g.has_multiline_geometry():
        for ln in g.multiline():
            nodes.extend(ln)
    elif g.has_center():
        nodes.append((g.center_lat(), g.center_lon()))


class _SV:
    """Spherical_Vector."""
    __slots__ = ("x", "y", "z")

    def __init__(self, x=0.0, y=0.0, z=0.0):
        self.x, self.y, self.z = x, y, z

    @staticmethod
    def of(pt):
        c = math.cos(pt[0] * _DEG)
        return _SV(math.sin(pt[0] * _DEG), c * math.sin(pt[1] * _DEG), c * math.cos(pt[1] * _DEG))

    @staticmethod
    def cross(a, b):
        x, y, z = a.y * b.z - a.z * b.y, a.z * b.x - a.x * b.z, a.x * b.y - a.y * b.x
        ln = math.sqrt(x * x + y * y + z * z)
        if ln == 0:
            return _SV(math.nan, math.nan, math.nan)
        return _SV(x / ln, y / ln, z / ln)

    def dot(self, o):
        return self.x * o.x + self.y * o.y + self.z * o.z


class _Seg:
    __slots__ = ("ll", "s", "edge")

    def __init__(self, ll, s=None):
        self.ll = ll
        self.s = s if s is not None else _SV.of(ll)
        self.edge = _SV()


def make_hull(g: Geometry) -> Geometry:
    nodes = []
    _collect_points(nodes, g)
    nodes.sort(key=lambda p: (p[1], p[0]))
    uniq = []
    for p in nodes:                         # std::unique: consecutive duplicates
        if not uniq or uniq[-1] != p:
            uniq.append(p)
    nodes = uniq
    if not nodes:
        return Null()
    if len(nodes) == 1:
        return Point(*nodes[0])
    if len(nodes) == 2:
        return Linestring(nodes + [nodes[0]])
    min_lat, max_lat = (100., 0.), (-100., 0.)
    for p in nodes:
        if p[0] < min_lat[0]:
            min_lat = p
        if p[0] > max_lat[0]:
            max_lat = p
    max_delta = nodes[0][1] + 360. - nodes[-1][1]
    west_end, east_end = nodes[0], nodes[-1]
    for i in range(1, len(nodes)):
        if max_delta < nodes[i][1] - nodes[i - 1][1]:
            max_delta = nodes[i][1] - nodes[i - 1][1]
            west_end, east_end = nodes[i], nodes[i - 1]

    segs: list = []
    s, w, n, e = min_lat, west_end, max_lat, east_end
    if w[1] != e[1]:
        segs = [_Seg(w), _Seg(e)]
    elif n[0] != s[0]:
        segs = [_Seg(s), _Seg(n)]
    if segs:
        segs[1].edge = _SV.cross(segs[0].s, segs[1].s)
        segs[0].edge = _SV.cross(segs[1].s, segs[0].s)

    for rhs in nodes:
        sp = _SV.of(rhs)
        fi = 0
        while fi < len(segs) and segs[fi].edge.dot(sp) < 1e-8:
            fi += 1
        if not (fi < len(segs) and segs[fi].edge.dot(sp) >= 1e-8):
            continue
        if segs[0].edge.dot(sp) >= 0:
            fi = len(segs) - 1
            while fi != 0 and segs[fi].edge.dot(sp) >= 0:
                fi -= 1
            fi += 1
            del segs[fi:]
            ti = 0
            while ti < len(segs) and segs[ti].edge.dot(sp) >= 0:
                ti += 1
            ti -= 1
            fi = 0
            segs[ti].edge = _SV.cross(sp, segs[ti].s)
            if fi == ti:
                segs.insert(fi, _Seg(rhs, sp))
            else:
                fi += 1
                del segs[fi:ti]
                fi -= 1
                segs[fi] = _Seg(rhs, sp)
        else:
            ti = fi
            while ti < len(segs) and segs[ti].edge.dot(sp) >= 0:
                ti += 1
            ti -= 1
            while fi != 0 and segs[fi].edge.dot(sp) >= 0:
                fi -= 1
            fi += 1
            segs[ti].edge = _SV.cross(sp, segs[ti].s)
            if fi == ti:
                segs.insert(fi, _Seg(rhs, sp))
            else:
                fi += 1
                del segs[fi:ti]
                fi -= 1
                segs[fi] = _Seg(rhs, sp)
        if fi == 0:
            segs[0].edge = _SV.cross(segs[-1].s, sp)
        else:
            segs[fi].edge = _SV.cross(segs[fi - 1].s, sp)

    line = [x.ll for x in segs]
    if len(line) < 3:
        return Linestring(line)
    return rhr_polygon(FreePolygon([line]))


# ---------------------------------------------------------------- RHR polygon

def _interpolation_point(ox, oy, oz, lx, lz, factor, llon):
    sf, cf = math.sin(factor), math.cos(factor)
    nx, ny, nz = sf * ox + cf * lx, sf * oy, sf * oz + cf * lz
    nlat = math.asin(max(-1.0, min(1.0, nx))) / _DEG
    nlon = math.atan2(ny, nz) / _DEG + llon
    if nlon < -180.:
        nlon += 360.
    elif nlon > 180.:
        nlon -= 360.
    return (nlat, nlon)


class _Collector:
    def __init__(self, ox, oy, oz, lx, lz, dist, llon, target):
        self.ox, self.oy, self.oz, self.lx, self.lz, self.llon = ox, oy, oz, lx, lz, llon
        self.target = target
        center = dist if lx == 0 else math.atan(ox / lx)
        bounded = max(min(center, dist), 0.)
        ex = _interpolation_point(ox, oy, oz, lx, lz, bounded, llon)
        self.ex_gc_lat = ex[0]
        self.acc = .0065536 * math.cos(ex[0] * _DEG)
        if self.acc < .0016384 and center != bounded:
            self.ex_gc_lat = _interpolation_point(ox, oy, oz, lx, lz, center, llon)[0]
        self.center = bounded

    def point(self, d):
        self.target.append(_interpolation_point(self.ox, self.oy, self.oz, self.lx, self.lz, d, self.llon))

    def sequence(self, frm, to, step):
        n = int((to - frm) / step) + 1
        for j in range(1, n):
            self.point(frm + (to - frm) * j / n)

    def collect_center(self, frm, to, divisor):
        thr = .0065536 / divisor
        if self.acc < thr and divisor < 65536:
            d = math.acos(math.sqrt(1 - 1. / divisor / divisor) / math.sin(self.ex_gc_lat * _DEG))
            bl = max(min(self.center - d, to), frm)
            br = max(min(self.center + d, to), frm)
            self.sequence(frm, bl, thr * _DEG)
            if 0 < bl < to:
                self.point(bl)
            self.collect_center(bl, br, divisor * 4)
            if 0 < br < to:
                self.point(br)
            self.sequence(br, to, thr * _DEG)
        else:
            if self.acc < 1e-9:
                self.acc = 1e-9
            self.acc *= _DEG
            self.sequence(frm, self.center, self.acc)
            if frm < self.center < to:
                self.point(self.center)
            self.sequence(self.center, to, self.acc)


def _interpolate_segment(llat, llon, rlat, rlon, target):
    if abs(rlat - llat) < .0065536 and abs(rlon - llon) < .0065536:
        target.append((rlat, rlon))
        return
    if abs(rlon - llon) > 180.:
        rlon = rlon - 360. if llon < 0 else rlon + 360.
    if abs(rlon - llon) > 179.999999:
        pole = 90. if llat + rlat >= 0 else -90.
        n = int(abs(pole - llat) / .0065536) + 1
        for j in range(1, n):
            target.append((llat + (pole - llat) * j / n, llon))
        target.append((pole, llon))
        n = int(abs(rlon - llon) / .0065536) + 1
        for j in range(1, n):
            target.append((pole, llon + (rlon - llon) * j / n))
        target.append((pole, rlon))
        n = int(abs(rlat - pole) / .0065536) + 1
        for j in range(1, n):
            target.append((pole + (rlat - pole) * j / n, rlon))
    else:
        lcos = math.cos(llat * _DEG)
        lx, lz = math.sin(llat * _DEG), lcos
        rcos = math.cos(rlat * _DEG)
        rx = math.sin(rlat * _DEG)
        ry = math.sin((rlon - llon) * _DEG) * rcos
        rz = math.cos((rlon - llon) * _DEG) * rcos
        prod = lx * rx + lz * rz
        dist = math.acos(max(-1.0, min(1.0, prod)))
        ox, oy, oz = rx - prod * lx, ry, rz - prod * lz
        lg = math.sqrt(ox * ox + oy * oy + oz * oz)
        ox, oy, oz = ox / lg, oy / lg, oz / lg
        _Collector(ox, oy, oz, lx, lz, dist, llon, target).collect_center(0, dist, 4)
    if rlon < -180.:
        rlon += 360.
    elif rlon > 180.:
        rlon -= 360.
    target.append((rlat, rlon))


def _idx(p) -> int:
    return (ilat(p[0]) & 0xffff0000) | (u32(ilon(p[1])) >> 16)


def _add_segment(spi, frm, to, pos):
    la, lo, ra, ro = ilat(frm[0]), ilon(frm[1]), ilat(to[0]), ilon(to[1])
    spi.setdefault((la & 0xffff0000) | (u32(lo) >> 16), []).append(pos)
    if (lo & 0xffff0000) != (ro & 0xffff0000):
        spi.setdefault((la & 0xffff0000) | (u32(ro) >> 16), []).append(pos)
    if (la & 0xffff0000) != (ra & 0xffff0000):
        spi.setdefault((ra & 0xffff0000) | (u32(lo) >> 16), []).append(pos)
        if (lo & 0xffff0000) != (ro & 0xffff0000):
            spi.setdefault((ra & 0xffff0000) | (u32(ro) >> 16), []).append(pos)


def _replace_in(lst, old, new):
    for i, v in enumerate(lst):
        if v == old:
            lst[i] = new


def _replace_segment(spi, frm, via, to, old, new):
    la, lo = ilat(frm[0]) & 0xffff0000, i32(ilon(frm[1]) & 0xffff0000)
    ra, ro = ilat(to[0]) & 0xffff0000, i32(ilon(to[1]) & 0xffff0000)
    va, vo = ilat(via[0]) & 0xffff0000, i32(ilon(via[1]) & 0xffff0000)

    def key(a, o):
        return a | (u32(o) >> 16)

    if va == la and vo == lo:
        new += 1
    _replace_in(spi.setdefault(key(la, lo), []), old, new)
    if lo != ro:
        _replace_in(spi.setdefault(key(la, ro), []), old, new)
    if la != ra:
        _replace_in(spi.setdefault(key(ra, lo), []), old, new)
        if lo != ro:
            if (va == la and vo == lo) or (va == ra and vo == ro):
                _replace_in(spi.setdefault(key(ra, ro), []), old, new)
            else:
                spi.setdefault(key(la, ro), []).append(new + 1)
                spi.setdefault(key(ra, lo), []).append(new + 1)
                _replace_in(spi.setdefault(key(ra, ro), []), old, new + 1)
    if va == la and vo == lo:
        spi.setdefault(key(la, lo), []).append(new - 1)
    elif va == ra and vo == ro:
        spi.setdefault(key(ra, ro), []).append(new + 1)


def _try_intersect(lf, lt, rf, rt):
    """Returns the intersection point or None."""
    rfmlt_lat, rfmlt_lon = rf[0] - lt[0], rf[1] - lt[1]
    if not rfmlt_lat and not rfmlt_lon:
        return None
    if lf == rt or lf == rf or lt == rt:
        return None
    lfmlt_lat, lfmlt_lon = lf[0] - lt[0], lf[1] - lt[1]
    rfmrt_lat, rfmrt_lon = rf[0] - rt[0], rf[1] - rt[1]
    det = lfmlt_lat * rfmrt_lon - rfmrt_lat * lfmlt_lon
    if det == 0:
        if lfmlt_lat * rfmlt_lon - lfmlt_lon * rfmlt_lat != 0:
            return None
        c = 0 if abs(rfmlt_lat) > abs(rfmlt_lon) else 1
        if lf[c] < lt[c]:
            if rf[c] < rt[c]:
                if lt[c] < rf[c] or rt[c] < lf[c]:
                    return None
                return rf if lf[c] < rf[c] else lf
            if lt[c] < rt[c] or rf[c] < lf[c]:
                return None
            return rt if lf[c] < rt[c] else lf
        if rf[c] < rt[c]:
            if lf[c] < rf[c] or rt[c] < lt[c]:
                return None
            return rf if lt[c] < rf[c] else lt
        if lf[c] < rt[c] or rf[c] < lt[c]:
            return None
        return rt if lt[c] < rt[c] else lt
    x = (rfmrt_lon * rfmlt_lat - rfmrt_lat * rfmlt_lon) / det
    y = (lfmlt_lat * rfmlt_lon - lfmlt_lon * rfmlt_lat) / det
    if x <= -1e-7 or x >= 1 + 1e-7 or y <= -1e-7 or y >= 1 + 1e-7:
        return None
    return (lt[0] + x * lfmlt_lat, lt[1] + x * lfmlt_lon)


def _split_segments(segs, gaps, spi):
    # std::map iteration: keys inserted during the loop are visited if they sort after the current one. Keys are
    # only ever added, so a sorted list, sorted again when some were, visits the same keys in the same order
    # (finding the next key by scanning them all was quadratic: a 3-point hull across Russia took 18 s)
    order, i = sorted(spi), 0
    while i < len(order):
        key, n = order[i], len(spi)
        _split_one(segs, gaps, spi, key)
        if len(spi) != n:
            order = sorted(spi)
            i = bisect_right(order, key)
        else:
            i += 1


def _split_one(segs, gaps, spi, key):
    lst = spi[key]
    i = 1
    while i < len(lst):
        for j in range(i):
            lj, li = lst[j], lst[i]
            isect = _try_intersect(segs[lj], segs[lj + 1], segs[li], segs[li + 1])
            if isect is None:
                continue
            if _idx(isect) != key:
                continue
            for k in range(len(lst)):
                if eps_equal(isect, segs[lst[k]]):
                    isect = segs[lst[k]]
                if eps_equal(isect, segs[lst[k] + 1]):
                    isect = segs[lst[k] + 1]
            for m in (j, i):
                s = lst[m]
                if isect != segs[s] and isect != segs[s + 1]:
                    segs.append(segs[s])
                    segs.append(isect)
                    segs.append(segs[s + 1])
                    gaps.insert(bisect_left(gaps, s + 1), s + 1)
                    gaps.append(len(segs))
                    _replace_segment(spi, segs[s], isect, segs[s + 1], s, len(segs) - 3)
                    lst = spi[key]
        i += 1


_UMAX = 0xffffffff


def _div_idx(idx, remote):
    return idx * 2 + int((remote - idx - 1) / 2)          # C integer division truncates


def _collect_divertions(segs, key, lst, divs):
    pos = []
    for s in lst:
        if _idx(segs[s]) == key:
            pos.append((segs[s], s, s + 1))
        if _idx(segs[s + 1]) == key:
            pos.append((segs[s + 1], s + 1, s))
    if not pos:
        return
    pos.sort(key=lambda t: (t[0][0], t[0][1], t[1]))
    same = 0
    i = 0
    while i <= len(pos):
        if i == len(pos) or pos[i][0] != pos[same][0]:
            if i - same == 2:
                a, b = pos[same], pos[same + 1]
                divs[_div_idx(a[1], a[2])] = (b[1], b[2])
                divs[_div_idx(b[1], b[2])] = (a[1], a[2])
            else:
                grad = sorted((math.atan2(segs[pos[j][2]][1] - segs[pos[j][1]][1],
                                          segs[pos[j][2]][0] - segs[pos[j][1]][0]), j) for j in range(same, i))
                j = 0
                while j < len(grad):
                    if j + 3 < len(grad) and grad[j + 1][0] == grad[j + 2][0]:
                        p0, p1, p2, p3 = (pos[grad[j + k][1]] for k in range(4))
                        divs[_div_idx(p0[1], p0[2])] = (p3[1], p3[2])
                        divs[_div_idx(p1[1], p1[2])] = (p2[1], p2[2])
                        divs[_div_idx(p2[1], p2[2])] = (p1[1], p1[2])
                        divs[_div_idx(p3[1], p3[2])] = (p0[1], p0[2])
                        j += 2
                    elif j + 1 < len(grad):
                        p0, p1 = pos[grad[j][1]], pos[grad[j + 1][1]]
                        divs[_div_idx(p0[1], p0[2])] = (p1[1], p1[2])
                        divs[_div_idx(p1[1], p1[2])] = (p0[1], p0[2])
                    j += 2
            same = i
        i += 1


def _assemble(segs, divs, out):
    """assemble_linestrings. Where an odd number of segment ends meet (a ring that closes one ulp off its
    start, after a +-360 degree round trip, and so crosses itself there), collect_divertions in C++ reads past
    the end of a vector and a divertion can stay unset: the C++ then follows garbage (undefined behaviour).
    Here an unset divertion ends the line, and the search stops when no unused one is left. On a hull of three
    points from the Caspian to Chukotka this gives Overpass's ring point for point."""
    pos = 0
    count = sum(1 for i in range(0, len(divs), 2) if divs[i + 1][0] == _UMAX)
    idle = 0                                         # positions passed since a divertion was last used
    while count < len(segs) and idle <= len(segs):
        tried = 0
        while divs[2 * pos][0] == _UMAX:
            pos += 1
            if pos >= len(segs) - 1:
                pos = 0
            tried += 1
            if tried > len(segs):
                return
        before = count
        cur: list = []
        out.append(cur)
        d = 1
        while divs[2 * pos + d][0] != _UMAX:
            if len(cur) >= 2 and eps_equal(segs[pos], cur[-2]):
                cur.pop()
            elif not cur or not eps_equal(segs[pos], cur[-1]):
                cur.append(segs[pos])
            old_i = 2 * pos + d
            dv = divs[2 * pos + (3 * d - 1) // 2]
            count += 1
            divs[old_i] = (_UMAX, divs[old_i][1])
            if dv[0] == _UMAX:                       # unset: see above
                break
            d = dv[1] - dv[0]
            pos = dv[0]
        idle = idle + tried + 1 if count == before else 0
        pos += 1
        if pos >= len(segs) - 1:
            pos = 0
        if len(cur) <= 2:
            out.pop()
        else:
            cur.append(cur[0])


def _toggle(state, border_lat, border_lon, pt, lhs, rhs):
    """toggle_if_inside; state = [is_inside, on_vertex, on_segment]."""
    lhs, rhs = list(lhs), list(rhs)
    if pt[1] < -179.9:
        lhs[1] -= 360. if lhs[1] > 0 else 0.
        rhs[1] -= 360. if rhs[1] > 0 else 0.
    elif pt[1] > 179.9:
        lhs[1] += 360. if lhs[1] < 0 else 0.
        rhs[1] += 360. if rhs[1] < 0 else 0.
    plat, plon = pt
    if lhs[0] == rhs[0]:
        if lhs[0] < plat:
            state[0] ^= ((lhs[1] - plon) * (rhs[1] - plon) < 0)
        elif lhs[0] == plat:
            if plon == lhs[1] or plon == rhs[1]:
                state[1] = True
            else:
                state[2] |= ((lhs[1] - plon) * (rhs[1] - plon) < 0)
    elif lhs[1] == rhs[1]:
        if (plat == lhs[0] and plon == lhs[1]) or (plat == rhs[0] and plon == rhs[1]):
            state[1] = True
        elif plon == lhs[1] and (plat - lhs[0]) * (plat - rhs[0]) < 0:
            state[2] = True
        elif lhs[1] < plon and (lhs[0] < border_lat or rhs[0] < border_lat):
            state[0] = not state[0]
    elif (lhs[0] - rhs[0]) * (lhs[1] - rhs[1]) < 0:
        if (plat == lhs[0] and plon == lhs[1]) or (plat == rhs[0] and plon == rhs[1]):
            state[1] = True
        elif (plon - lhs[1]) * (plon - rhs[1]) < 0:
            il = lhs[0] + (rhs[0] - lhs[0]) * (plon - lhs[1]) / (rhs[1] - lhs[1])
            if il < plat:
                state[0] = not state[0]
            elif il == plat:
                state[2] = True
        elif plon == lhs[1] and rhs[1] < plon:
            if lhs[0] < plat:
                state[0] = not state[0]
        elif plon == rhs[1] and lhs[1] < plon:
            if rhs[0] < plat:
                state[0] = not state[0]
        elif (border_lat - lhs[0]) * (border_lat - rhs[0]) < 0:
            io = lhs[1] + (rhs[1] - lhs[1]) * (border_lat - lhs[0]) / (rhs[0] - lhs[0])
            if border_lon < io < plon:
                state[0] = not state[0]
    else:
        if (border_lat - lhs[0]) * (border_lat - rhs[0]) < 0:
            io = lhs[1] + (rhs[1] - lhs[1]) * (border_lat - lhs[0]) / (rhs[0] - lhs[0])
            if (lhs[1] <= plon or rhs[1] <= plon) and border_lon < io:
                state[0] = not state[0]
        if (plat == lhs[0] and plon == lhs[1]) or (plat == rhs[0] and plon == rhs[1]):
            state[1] = True
            return
        if (plon - lhs[1]) * (plon - rhs[1]) < 0:
            il = lhs[0] + (rhs[0] - lhs[0]) * (plon - lhs[1]) / (rhs[1] - lhs[1])
            if il < plat:
                state[0] = not state[0]
            elif il == plat:
                state[2] = True
        elif plon == lhs[1] and rhs[1] < plon:
            if lhs[0] < plat:
                state[0] = not state[0]
        elif plon == rhs[1] and lhs[1] < plon:
            if rhs[0] < plat:
                state[0] = not state[0]


class _Oracle:
    """RHR_Polygon_Area_Oracle."""

    def __init__(self, segs, spi):
        self.segs, self.spi = segs, spi
        self.inside = set()

    def build_area(self, sw, value, se_ref, nw_ref):
        lst = self.spi.get(u32(value))
        if lst is None:
            return
        segs = self.segs
        if sw:
            self.inside.add(u32(value))
        v16 = i32(value << 16)
        vlat = u32(value) & 0xffff0000
        if lon_of(u32(value) << 16) > -179.99:
            if nw_ref is not None:
                nw = sw
                for s in lst:
                    lo1 = i32(ilon(segs[s][1]) & 0xffff0000)
                    lo2 = i32(ilon(segs[s + 1][1]) & 0xffff0000)
                    if (lo1 < v16 and lo2 == v16) or (lo1 == v16 and lo2 < v16):
                        il = segs[s][0] + (segs[s + 1][0] - segs[s][0]) * (
                            lon_of(u32(value) << 16) - segs[s][1]) / (segs[s + 1][1] - segs[s][1])
                        if (ilat(il) & 0xffff0000) == vlat:
                            nw = not nw
                nw_ref[0] = nw
            if se_ref is not None:
                se = sw
                for s in lst:
                    la1 = ilat(segs[s][0]) & 0xffff0000
                    la2 = ilat(segs[s + 1][0]) & 0xffff0000
                    if (la1 < vlat and la2 == vlat) or (la1 == vlat and la2 < vlat):
                        io = segs[s][1] + (segs[s + 1][1] - segs[s][1]) * (
                            lat_of(vlat) - segs[s][0]) / (segs[s + 1][0] - segs[s][0])
                        if u32(ilon(io) & 0xffff0000) == u32(u32(value) << 16):
                            se = not se
                se_ref[0] = se
        else:
            if nw_ref is not None:
                nw = sw
                for s in lst:
                    l1 = segs[s][1] - (360. if segs[s][1] > 0 else 0.)
                    l2 = segs[s + 1][1] - (360. if segs[s + 1][1] > 0 else 0.)
                    if lon_of(u32(value) << 16) > -180.:
                        lo1, lo2 = i32(ilon(l1) & 0xffff0000), i32(ilon(l2) & 0xffff0000)
                        if (lo1 < v16 and lo2 == v16) or (lo1 == v16 and lo2 < v16):
                            il = segs[s][0] + (segs[s + 1][0] - segs[s][0]) * (
                                lon_of(u32(value) << 16) - segs[s][1]) / (segs[s + 1][1] - segs[s][1])
                            if (ilat(il) & 0xffff0000) == vlat:
                                nw = not nw
                    elif (l1 <= -180. < l2) or (l2 <= -180. < l1):
                        il = segs[s][0] + (segs[s + 1][0] - segs[s][0]) * (
                            -180. - segs[s][1]) / (segs[s + 1][1] - segs[s][1])
                        if (ilat(il) & 0xffff0000) == vlat:
                            nw = not nw
                nw_ref[0] = nw
            if se_ref is not None:
                se = sw
                for s in lst:
                    la1 = ilat(segs[s][0]) & 0xffff0000
                    la2 = ilat(segs[s + 1][0]) & 0xffff0000
                    if (la1 < vlat and la2 == vlat) or (la1 == vlat and la2 < vlat):
                        io = segs[s][1] + (segs[s + 1][1] - segs[s][1]) * (
                            lat_of(vlat) - segs[s][0]) / (segs[s + 1][0] - segs[s][0])
                        if io >= -180. and u32(ilon(io) & 0xffff0000) == u32(u32(value) << 16):
                            se = not se
                se_ref[0] = se

    def point_status(self, value, lat, lon) -> int:
        if value == 1:
            return 1
        lst = self.spi.get(u32(value))
        if lst is None:
            return 0
        border_lon = max(lon_of(u32(value) << 16), -180.)
        border_lat = lat_of(u32(value) & 0xffff0000)
        st = [u32(value) in self.inside, False, False]
        for s in lst:
            _toggle(st, border_lat, border_lon, (lat, lon), self.segs[s], self.segs[s + 1])
        if st[1]:
            return 0x20 + 2 * st[0]
        if st[2]:
            return 0x10 + 2 * st[0]
        return 2 * st[0]


class _FourField:
    """Four_Field_Index; entries are [sw, se, nw, ne]."""

    def __init__(self, oracle):
        self.tree: list = []
        self.base_lat = 0
        self.base_lon = u32(2000000000)
        self.bits = 0
        self.oracle = oracle
        self.min_lon = ilon(-180.)

    @staticmethod
    def _slot(ilat_, ilon_):
        return (2 if ilat_ & 0x00010000 else 0) + (1 if ilon_ & 0x00010000 else 0)

    def add_point(self, lat, lon, value):
        if lat < -90. or lat > 90. or lon < -180. or lon > 180.:
            return 0
        la, lo = ilat(lat), ilon(lon)
        e = self._make_available(la & 0xfffe0000, u32(lo) & 0xfffe0000, 15)
        k = self._slot(la, u32(lo))
        old, e[k] = e[k], i32(value)
        return old

    def _make_available(self, lat, lon, sig):
        t = self.tree
        if not t:
            self.base_lat, self.base_lon, self.bits = lat, lon, sig
            t.append([0, 0, 0, 0])
            return t[-1]
        mask = u32(~(0xffffffff >> self.bits))
        while (lat & mask) != (self.base_lat & mask) or (lon & mask) != (self.base_lon & mask):
            self.bits -= 1
            t.append(t[0])
            t[0] = [0, 0, 0, 0]
            bit = 0x80000000 >> self.bits
            k = (2 if self.base_lat & bit else 0) + (1 if self.base_lon & bit else 0)
            t[0][k] = -len(t) + 1
            mask = u32(~(0xffffffff >> self.bits))
            self.base_lat &= mask
            self.base_lon &= mask
        cur, pos = self.bits, 0
        while cur < sig:
            bit = 0x80000000 >> cur
            k = (2 if lat & bit else 0) + (1 if lon & bit else 0)
            if t[pos][k] < 0:
                pos = -t[pos][k]
            else:
                t[pos][k] = -len(t)
                pos = len(t)
                t.append([0, 0, 0, 0])
            if pos == len(t):
                t.append([0, 0, 0, 0])
            cur += 1
        return t[pos]

    def compute_inside_parts(self):
        if self.oracle and self.tree:
            self._cip(self.base_lat, self.base_lon, self.bits, 0, False, None, None)

    def _cip(self, lat, lon, sig, pos, sw, r_se, r_nw):
        t, o = self.tree, self.oracle
        half = 0x80000000 >> sig if sig < 32 else 0
        if not sig or self.min_lon <= i32(i32(lon) + i32(half)):
            se, nw, ne = [False], [False], [False]
            e = t[pos]
            if e[0] < 0:
                self._cip(lat, lon, sig + 1, -e[0], sw, se, nw)
            elif e[0] > 0:
                o.build_area(sw, e[0], se, nw)
            else:
                e[0] = int(sw)
                se[0] = sw
                nw[0] = sw
            if e[1] < 0:
                self._cip(lat, u32(lon + half), sig + 1, -e[1], se[0], r_se, None)
            elif e[1] > 0:
                o.build_area(se[0], e[1], r_se, None)
            else:
                e[1] = int(se[0])
                if r_se is not None:
                    r_se[0] = se[0]
            if e[2] < 0:
                self._cip(u32(lat + half), lon, sig + 1, -e[2], nw[0], ne, r_nw)
            elif e[2] > 0:
                o.build_area(nw[0], e[2], ne, r_nw)
            else:
                e[2] = int(nw[0])
                ne[0] = nw[0]
                if r_nw is not None:
                    r_nw[0] = nw[0]
            if e[3] < 0:
                self._cip(u32(lat + half), u32(lon + half), sig + 1, -e[3], ne[0], None, None)
            elif e[3] > 0:
                o.build_area(ne[0], e[3], None, None)
            else:
                e[3] = int(ne[0])
        else:
            ne = [False]
            e = t[pos]
            if e[1] < 0:
                self._cip(lat, u32(lon + half), sig + 1, -e[1], sw, r_se, ne)
            elif e[1] > 0:
                o.build_area(sw, e[1], r_se, ne)
            else:
                e[1] = int(sw)
                if r_se is not None:
                    r_se[0] = sw
            if e[3] < 0:
                self._cip(u32(lat + half), u32(lon + half), sig + 1, -e[3], ne[0], None, r_nw)
            elif e[3] > 0:
                o.build_area(ne[0], e[3], None, r_nw)
            else:
                e[3] = int(ne[0])
                if r_nw is not None:
                    r_nw[0] = ne[0]

    def point_status(self, lat, lon) -> int:
        if not self.oracle or not self.tree:
            return 0
        la, lo = ilat(lat), u32(ilon(lon))
        cur, pos = self.bits, 0
        while cur < 32:
            bit = 0x80000000 >> cur
            k = (2 if la & bit else 0) + (1 if lo & bit else 0)
            v = self.tree[pos][k]
            if v < 0:
                pos = -v
            elif v > 0:
                return self.oracle.point_status(v, lat, lon)
            else:
                return 0
            cur += 1
        return 0


def _strictly_west(a, b):
    return a - 360. < b if a - b > 180. else a < b


def _weakly_west(a, b):
    return a - 360. <= b if a - b > 180. else a <= b


class RHRPolygon(_Bounded):
    def __init__(self, lines):
        self.lines = lines

    def _bounds(self): return _bounds_of_lines(self.lines)
    def has_center(self): return True
    def has_bbox(self): return True
    def has_multiline_geometry(self): return True
    def multiline(self): return self.lines


def rhr_polygon(free: FreePolygon) -> RHRPolygon:
    segs: list = []
    gaps = [0]
    for ln in free.lines:
        segs.append(ln[0])
        for a, b in zip(ln, ln[1:]):
            _interpolate_segment(a[0], a[1], b[0], b[1], segs)
        gaps.append(len(segs))
    spi: dict = {}
    gi = 0
    for i in range(len(segs)):
        if gaps[gi] == i:
            gi += 1
        else:
            _add_segment(spi, segs[i - 1], segs[i], i - 1)
    _split_segments(segs, gaps, spi)
    divs = [(_UMAX, _UMAX)] * (2 * len(segs))           # Line_Divertion() is "no successor"
    for g in gaps[1:]:
        divs[g * 2 - 2] = (_UMAX, _UMAX)
        divs[g * 2 - 1] = (_UMAX, _UMAX)
    for key in sorted(spi):
        _collect_divertions(segs, key, spi[key], divs)
    lines: list = []
    _assemble(segs, divs, lines)
    oracle = _Oracle(segs, spi)
    ff = _FourField(oracle)
    for key in sorted(spi):
        ff.add_point(lat_of(key | 0x8000), lon_of(u32(key << 16) | 0x8000), key)
    ff.compute_inside_parts()
    for ln in lines:
        if len(ln) <= 2:
            continue
        a, b, c = ln[0], ln[1], ln[2]
        ins = bool(ff.point_status(b[0], b[1]) & 0x3)
        if _strictly_west(a[1], b[1]):
            if _weakly_west(b[1], c[1]):
                rev = ins
            else:
                rev = ins ^ ((b[0] - a[0]) / (b[1] - a[1]) < (c[0] - b[0]) / (c[1] - b[1]))
        elif _strictly_west(c[1], b[1]):
            rev = not ins
        elif a[1] == b[1]:
            rev = ins ^ (a[0] < b[0])
        elif c[1] == b[1]:
            rev = ins ^ (b[0] < c[0])
        else:
            rev = ins ^ ((b[0] - a[0]) / (b[1] - a[1]) < (c[0] - b[0]) / (c[1] - b[1]))
        if rev:
            ln.reverse()
    return RHRPolygon(lines)


# ---------------------------------------------------------------- output (output_json.cc)

def round7(v: float) -> float:
    return float(f"{v:.7f}")


def to_geojson(g: Geometry):
    if g.has_components():
        return {"type": "GeometryCollection",
                "geometries": [to_geojson(c) for c in g.components() if c is not None and c.has_center()]}
    if g.has_line_geometry():
        return {"type": "LineString", "coordinates": [[round7(lo), round7(la)] for la, lo in g.line()]}
    if g.has_multiline_geometry():
        return {"type": "Polygon", "coordinates": [[[round7(lo), round7(la)] for la, lo in ln] for ln in g.multiline()]}
    if g.has_center():
        return {"type": "Point", "coordinates": [round7(g.center_lon()), round7(g.center_lat())]}
    return None


def derived_geometry(g: Geometry, mode: str):
    """print_geometry(geometry, mode) for a derived element: mode in body/geom/bb/center."""
    if mode == "geom" and g.has_center():
        return to_geojson(g)
    if mode == "bb" and g.has_bbox():
        w, s, e, n = round7(g.west()), round7(g.south()), round7(g.east()), round7(g.north())
        return {"type": "Polygon", "coordinates": [[w, s], [e, s], [e, n], [w, n], [w, s]]}
    if mode == "center" and g.has_center():
        return {"type": "Point", "coordinates": [round7(g.center_lon()), round7(g.center_lat())]}
    return None
