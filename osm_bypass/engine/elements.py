# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""GeoDesk features as Overpass elements.

Element types and keys (`("node", id)`; untagged way nodes without IDs are keyed by position), tags as
text, Overpass's geometry of an element, and the views the evaluators read (`FeatureElem`, and
`AreaElem` for area elements, which Overpass gives no geometry or members).
"""

from __future__ import annotations

import math

from osm_bypass.engine import expr as ex
from osm_bypass.geo import geometry as G
from osm_bypass.engine.bounded import BoundedCache

# GeoDesk's w/r mean *non-area* ways/relations; closed ways and multipolygons are 'a'. So Overpass `way`
# is 'wa' and `relation` is 'ra'; `area` scans all relations ('ar') because Overpass's area rules are not
# GeoDesk's is_area. The real element type is checked afterwards.
GOQL_TYPECODE = {"node": "n", "way": "wa", "relation": "ra", "nwr": "nwra", "nw": "nwa", "nr": "nra",
                 "wr": "wra", "area": "ar", "derived": ""}
TYPESET = {"node": {"node"}, "way": {"way"}, "relation": {"relation"}, "nwr": {"node", "way", "relation"},
           "nw": {"node", "way"}, "nr": {"node", "relation"}, "wr": {"way", "relation"}, "area": {"area"},
           "derived": {"derived"}}
WAY_AREA_OFFSET, REL_AREA_OFFSET = 2_400_000_000, 3_600_000_000      # Overpass area IDs
COPYRIGHT = ("The data included in this document is from www.openstreetmap.org. "
             "The data is made available under ODbL.")
_MERCATOR_WORLD = 4_294_967_294.9999   # GeoDesk's own constant for its 2**32-unit grid (geom/Mercator.h)


def ftype(f) -> str:
    """"node", "way" or "relation" (GeoDesk's own types include areas)."""
    return "node" if f.is_node else "way" if f.is_way else "relation"


def fkey(f):
    """The key of an element in a set."""
    t = ftype(f)
    if t == "node" and f.id == 0:             # anonymous way node
        return ("node", f.x, f.y)
    return (t, f.id)


def from_mercator(x: float, y: float) -> tuple[float, float]:
    """Mercator (GeoDesk units) -> (lat, lon)."""
    lon = x * 360.0 / _MERCATOR_WORLD
    lat = math.degrees(2 * math.atan(math.exp(y * 2 * math.pi / _MERCATOR_WORLD)) - math.pi / 2)
    return lat, lon


def shape_to_mercator(g):
    """A shapely geometry in lon/lat -> the same geometry in Mercator (GeoDesk units)."""
    import numpy as np
    import shapely

    def conv(xy):
        x = xy[:, 0] * _MERCATOR_WORLD / 360.0
        lat = np.radians(np.clip(xy[:, 1], -85.0511, 85.0511))
        y = np.log(np.tan(np.pi / 4 + lat / 2)) * _MERCATOR_WORLD / (2 * np.pi)
        return np.column_stack([x, y])
    return shapely.transform(g, conv)


def shape_to_lonlat(g):
    """A shapely geometry in Mercator (GeoDesk units) -> the same geometry in lon/lat."""
    import numpy as np
    import shapely

    def conv(xy):
        lon = xy[:, 0] * 360.0 / _MERCATOR_WORLD
        lat = np.degrees(2 * np.arctan(np.exp(xy[:, 1] * 2 * np.pi / _MERCATOR_WORLD)) - np.pi / 2)
        return np.column_stack([lon, lat])
    return shapely.transform(g, conv)




def tag_text(f, k: str):
    """A tag value as its original text (GeoDesk hands numeric-looking values back as numbers)."""
    v = f.tags[k]
    if v is None or isinstance(v, str):
        return v
    return f.str(k)


def osm_tags(f) -> dict:
    """OSM tags as strings, without GeoDesk's synthetic `geodesk:*` tags, sorted by key as Overpass stores them
    (the GOL keeps its own order)."""
    return {k: v if isinstance(v, str) else f.str(k) for k, v in sorted(dict(f.tags).items())
            if not k.startswith("geodesk:")}


_DEG = math.acos(0) / 90.0


class Derived:
    """Result of make/convert: a tag bag with a type name, an id and optionally a geometry."""
    def __init__(self, typ: str, id_: int, tags: dict, geom=None):
        self.type, self.id, self._tags, self.geom = typ, id_, tags, geom

    @property
    def tags(self) -> dict:
        return self._tags


GEOMETRY_CACHE = BoundedCache(200_000)     # element key -> Overpass geometry, shared by every engine in the process


def feature_geometry(f):
    """The geometry Overpass attaches to an element (evaluator.cc new_opaque_geometry):
    nodes a point, ways a linestring, relations one component per member (sub-relations empty)."""
    if isinstance(f, Derived):
        return f.geom if f.geom is not None else G.Null()
    k = fkey(f)
    g = GEOMETRY_CACHE.get(k)
    if g is None:
        if f.is_node:
            g = G.Point(*G.decoded(f.lat, f.lon))
        elif f.is_way:
            g = G.Linestring([G.decoded(n.lat, n.lon) for n in f.nodes])
        else:
            comps = []
            for m in f.members:
                if m.is_node:
                    comps.append(G.Point(*G.decoded(m.lat, m.lon)))
                elif m.is_way:
                    comps.append(G.Linestring([G.decoded(n.lat, n.lon) for n in m.nodes]))
                else:
                    comps.append(G.Null())
            g = G.Compound(comps)
        GEOMETRY_CACHE[k] = g
    return g


_ANONYMOUS_NODE = []                   # geodesk.AnonymousNode, once seen (the class isn't exported)


def is_anonymous_node(f) -> bool:
    """An untagged way node GeoDesk doesn't store as a feature (geodesk.AnonymousNode, not exported)."""
    t = type(f)
    if _ANONYMOUS_NODE:
        return t is _ANONYMOUS_NODE[0]
    if t.__name__ == "AnonymousNode":
        _ANONYMOUS_NODE.append(t)
        return True
    return False


def way_is_closed(w) -> bool:
    ns = list(w.nodes)
    if not ns:
        return False
    a, b = ns[0], ns[-1]
    if a.id and b.id:
        return a.id == b.id
    return (a.x, a.y) == (b.x, b.y)            # no way-node IDs: compare the stored coordinates


def eval_element(key, f):
    """The evaluator's view of a set member: an area key gets Overpass's area semantics."""
    return AreaElem(f, key[1]) if key[0] == "area" else FeatureElem(f)


class FeatureElem(ex.Elem):
    """Adapter so evaluators can read a GeoDesk feature or a Derived."""

    def __init__(self, f):
        self.f = f

    def tag(self, k):
        if isinstance(self.f, Derived):
            return self.f.tags.get(k)
        return None if k.startswith("geodesk:") else tag_text(self.f, k)

    def tags(self) -> dict:
        return osm_tags(self.f) if not isinstance(self.f, Derived) else self.f.tags

    def etype(self) -> str:
        f = self.f
        return f.type if isinstance(f, Derived) else ftype(f)

    def count_tags(self) -> int:
        f = self.f
        if isinstance(f, Derived):
            return len(f.tags)
        if is_anonymous_node(f):
            return 0
        return sum(1 for k, _v in f.tags if not k.startswith("geodesk:"))

    def members(self):
        f = self.f
        if isinstance(f, Derived) or f.is_node:
            return []
        if f.is_way:
            return [("node", n.id, "") for n in f.nodes]
        return [(ftype(m), m.id, m.role or "") for m in f.members]

    def geometry(self):
        return feature_geometry(self.f)

    def angle(self, pos: int) -> str:
        """Angle_Eval_Task (per_member.cc)."""
        f = self.f
        if isinstance(f, Derived) or not f.is_way:
            return ""
        g = self.geometry()
        n = len(g.points)
        if not (pos + 1 < n or way_is_closed(f)):
            return ""
        if pos == 0 or not g.has_line_geometry():
            return ""

        def cart(p):
            c = math.cos(p[0] * _DEG)
            return (math.sin(p[0] * _DEG), c * math.sin(p[1] * _DEG), c * math.cos(p[1] * _DEG))

        prev, mid = cart(g.points[pos - 1]), cart(g.points[pos])
        nxt = cart(g.points[pos + 1] if pos + 1 < n else g.points[1])
        i_ = (mid[1] * prev[2] - mid[2] * prev[1], mid[2] * prev[0] - mid[0] * prev[2], mid[0] * prev[1] - mid[1] * prev[0])
        o_ = (nxt[1] * mid[2] - nxt[2] * mid[1], nxt[2] * mid[0] - nxt[0] * mid[2], nxt[0] * mid[1] - nxt[1] * mid[0])
        li, lo = math.sqrt(sum(x * x for x in i_)), math.sqrt(sum(x * x for x in o_))
        if li < 1e-10 or lo < 1e-10:
            return "NaN"
        prod = sum(a * b for a, b in zip(i_, o_)) / li / lo
        cw = sum((m - p) * o for m, p, o in zip(mid, prev, o_))
        if abs(prod) > 1:
            return "0.000"
        return f"{math.copysign(math.acos(prod) / math.acos(0) * 90., cw):.3f}"

    def meta(self, name):
        f = self.f
        if name in ("pos", "mtype", "ref", "role", "angle"):
            return ""                                   # only meaningful inside per_member()/per_vertex()
        if name in ("lat", "lon"):
            g = self.geometry()
            if not g.has_center():
                return "NaN"
            return f"{(g.center_lat() if name == 'lat' else g.center_lon()):.7f}"
        if isinstance(f, Derived):
            if name == "length":
                return "0"
            if name == "is_closed":
                return "NaW"
            return {"type": f.type, "id": str(f.id)}.get(name, "NaN")
        if name == "type":
            return ftype(f)
        if name == "id":
            return str(f.id)
        if name == "length":
            return "0" if f.is_node else f"{G.length(self.geometry()):.3f}"
        if name == "is_closed":
            return ("1" if way_is_closed(f) else "0") if f.is_way else "NaW"
        if name == "count_members":
            return str(len(list(f.nodes if f.is_way else f.members))) if not f.is_node else "0"
        if name == "count_distinct_members":
            ms = f.nodes if f.is_way else f.members if f.is_relation else []
            return str(len({(ftype(m), m.id, m.x, m.y) if m.is_node else (ftype(m), m.id) for m in ms}))
        return "NaN"


class AreaElem(FeatureElem):
    """An Overpass area: its tags, but no geometry or members (the evaluators see type "area", the
    area ID, length 0, lat/lon NaN, is_closed NaW, member counts 0)."""

    def __init__(self, f, area_id: int):
        super().__init__(f)
        self.area_id = area_id

    def members(self):
        return []

    def geometry(self):
        return G.Null()

    def etype(self) -> str:
        return "area"

    def meta(self, name):
        if name in ("pos", "mtype", "ref", "role", "angle"):
            return ""
        return {"type": "area", "id": str(self.area_id), "length": "0", "lat": "NaN", "lon": "NaN",
                "is_closed": "NaW", "count_members": "0", "count_distinct_members": "0"}.get(name, "NaN")
