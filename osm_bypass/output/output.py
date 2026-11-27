# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
# Ports of Overpass API statements/print.cc, data/way_geometry_store.cc, data/relation_geometry_store.cc and
# data/geometry_from_quad_coords.cc (Copyright (C) 2008-2018 Roland Olbricht et al., AGPL-3.0-or-later);
# see NOTICE.md.
"""`out`: Overpass's output modes and element shapes.

print.cc modes: ids = ID; skel = ID + coordinates + node list + members; body = skel + tags;
tags = ID + tags; `center`, `bb` and `geom` add a centre, bounds, or geometry and bounds to any of
them. Areas print ID and tags only. `out … geom(s,w,n,e)` clips ways and relation members the way
Overpass's geometry stores do (dropped positions are null, member ways are chosen by index ranges).
"""

from __future__ import annotations

import math

import numpy as np
import shapely

from osm_bypass.geo import geometry as G
from osm_bypass.geo.antimeridian import WORLD_WIDTH
from osm_bypass.language import ql
from osm_bypass.engine.context import NO_WAYNODE_IDS, Ctx
from osm_bypass.engine.elements import Derived, from_mercator, ftype, is_anonymous_node, osm_tags
from osm_bypass.geo.geometry import round7
from osm_bypass.geo.overpass_index import calc_index, calc_parents, calc_ranges, in_u31_ranges, quadtile

_TYPE_ORDER = {"node": 0, "way": 1, "relation": 2, "area": 3, "derived": 4}
META_NOTE = ("out meta answered as out body: this library keeps no versions, timestamps, changesets or users (bypass serve --meta-as-body)")
_GEOM_BATCH = 2000                      # elements of an `out geom` whose points are computed together


def strip_private_fields(res: dict) -> dict:
    """Drop the renderer-only fields (`_geom`) before a result leaves the engine."""
    for e in res.get("elements", []):
        e.pop("_geom", None)
    return res


class OutputMixin:
    """Engine methods for `out`."""

    _out_geoms = None                       # {way id: points} while an `out geom` runs (_print)

    def _print(self, o: ql.Out, ctx: Ctx):
        if o.meta_as_body and META_NOTE not in ctx.notes:
            ctx.notes.append(META_NOTE)
        items = ctx.get(o.set)
        if o.verbosity == "count":
            ctx.elements.append(_count_element(items, o, ctx))
            return
        keys = self._output_order(items, o, ctx)
        if o.limit is not None:
            keys = keys[:o.limit]
        try:
            for start in range(0, len(keys), _GEOM_BATCH):
                part = keys[start:start + _GEOM_BATCH]
                # `out geom`: the ways' points (and the member ways') a batch at a time, see way_geometries; a
                # streamed answer (stream.py) writes and drops them as it goes
                self._out_geoms = _batch_geometries(part, items, o) if o.geom == "geom" and o.bbox is None else None
                for k in part:
                    self._tick()
                    if k[0] == "relation" and (o.verbosity in ("body", "skel") or o.geom):
                        self._note_partial_relation(items[k], ctx)
                    ctx.elements.append(self._element(k, items[k], o, ctx))
        finally:
            self._out_geoms = None

    def _output_order(self, items: dict, o: ql.Out, ctx: Ctx) -> list:
        if o.sort == "asc":                    # by type, then id (deriveds by their own id)
            return sorted(items, key=lambda k: (_TYPE_ORDER[k[0]], items[k].id if k[0] == "derived" else 0,
                                                k[1] if isinstance(k[1], int) else 0))
        return [k for k, _ in self._storage_order(items, ctx)]          # qt: Overpass's storage order

    # ---- one element
    def _element(self, key, f, o: ql.Out, ctx: Ctx) -> dict:
        if isinstance(f, Derived):
            return _derived_element(f, o)
        t = key[0]
        d: dict = {"type": t, "id": key[1] if isinstance(key[1], int) else 0}
        if not o.ids:
            del d["id"]
        if o.verbosity == "ids" and not o.geom:
            return d
        full = o.verbosity in ("body", "skel")
        if t == "area":
            return _add_tags(d, f, o)
        if o.bbox is not None and o.geom and t in ("way", "relation"):
            return self._element_clipped(d, t, f, o, ctx, full)
        if t == "node":
            if full or o.geom:                  # geodesk rounds these to 7 decimals already (precision7)
                d["lat"], d["lon"] = f.lat, f.lon
            if is_anonymous_node(f):           # untagged way node: no tags, nothing else to add
                return d
        else:
            self._add_center_and_bounds(d, t, f, o, ctx, full)
        if t == "way":
            self._add_way_body(d, f, o, ctx, full)
        elif t == "relation" and full:         # members need skel/body, geom alone doesn't print them
            self._add_members(d, f, o, ctx)
        return _add_tags(d, f, o)

    def _add_center_and_bounds(self, d, t, f, o: ql.Out, ctx: Ctx, full: bool):
        if not (o.geom in ("center", "bb", "geom") or full):
            return
        if t == "way":                          # GeoDesk's stored bbox is the points' extent (= shape.bounds)
            b = f.bounds
            minx, miny, maxx, maxy = b.minx, b.miny, b.maxx, b.maxy
        else:
            g = self._outline(f, ctx)
            if g.is_empty:                      # only sub-relations: Overpass prints no bounds/centre
                return
            minx, miny, maxx, maxy = g.bounds
        (s, w), (n, e) = from_mercator(minx, miny), from_mercator(maxx, maxy)
        s, w, n, e = round7(s), round7(w), round7(n), round7(e)
        if o.geom == "center":
            d["center"] = _overpass_center(s, w, n, e)
        if o.geom in ("bb", "geom"):
            d["bounds"] = {"minlat": s, "minlon": w, "maxlat": n, "maxlon": e}

    def _add_way_body(self, d, f, o: ql.Out, ctx: Ctx, full: bool):
        if full:
            if self.has_waynode_ids:
                d["nodes"] = [n.id for n in f.nodes]
            else:
                ctx.notes.append("Way 'nodes' lists omitted. " + NO_WAYNODE_IDS)
        if o.geom == "geom":
            g = self._out_geoms.get(f.id) if self._out_geoms else None
            d["geometry"] = g if g is not None else [{"lat": n.lat, "lon": n.lon} for n in f.nodes]

    def _add_members(self, d, f, o: ql.Out, ctx: Ctx):
        missing = f.tags["geodesk:missing_members"]
        if missing is not None:
            ctx.incomplete[f.id] = missing
        members = []
        for m in f.members:
            md = {"type": ftype(m), "ref": m.id, "role": m.role or ""}
            if o.geom == "geom":
                if m.is_node:
                    md["lat"], md["lon"] = m.lat, m.lon
                elif m.is_way:
                    g = self._out_geoms.get(m.id) if self._out_geoms else None
                    md["geometry"] = g if g is not None else [{"lat": n.lat, "lon": n.lon} for n in m.nodes]
            members.append(md)
        d["members"] = members

    # ---- out … geom(s,w,n,e)
    def _element_clipped(self, d, t, f, o: ql.Out, ctx: Ctx, full: bool) -> dict:
        if t == "way":
            pts = _clip_way_points([G.decoded(nd.lat, nd.lon) for nd in f.nodes], o.bbox)
            groups = [pts]
        else:
            groups = self._clip_rel_members(f, o.bbox)
        if o.geom == "geom":
            g = (G.Linestring(groups[0]) if all(p is not None for p in groups[0]) else
                 G.PartialWay([p if p is not None else G.INVALID for p in groups[0]])) if t == "way" \
                else _verbatim_rel_geom(groups)
            if g.has_bbox():
                d["bounds"] = {"minlat": G.round7(g.south()), "minlon": G.round7(g.west()),
                               "maxlat": G.round7(g.north()), "maxlon": G.round7(g.east())}
        else:
            _add_clipped_center_or_bounds(d, t, groups, o)
        if t == "way":
            if full and self.has_waynode_ids:
                d["nodes"] = [n.id for n in f.nodes]
            if o.geom == "geom":
                d["geometry"] = [_clipped_point(p) for p in groups[0]]
        elif full:
            d["members"] = [_clipped_member(mem, grp, o) for mem, grp in zip(f.members, groups)]
        return _add_tags(d, f, o)

    def _clip_rel_members(self, f, bb):
        """Relation_Geometry_Store::get_geometry with a bbox: per member a list of points."""
        inside = _bbox_matcher(bb)
        ranges = self._way_ranges_cache.get(bb)
        if ranges is None:
            ranges = self._way_ranges_cache[bb] = calc_parents(calc_ranges(bb[0], bb[2], bb[1], bb[3]))
        out = []
        for mem in f.members:
            if mem.is_node:
                p = G.decoded(mem.lat, mem.lon)
                out.append([p if inside(p) else None])
            elif mem.is_way:
                if not in_u31_ranges(calc_index([quadtile(nd) for nd in mem.nodes]), ranges):
                    out.append([])             # not loaded by Relation_Geometry_Store
                else:
                    out.append(_clip_member_way([G.decoded(nd.lat, nd.lon) for nd in mem.nodes], inside))
            else:
                out.append([])
        return out


# ---- way points in bulk

# geodesk's Node.lat/.lon are Mercator::latFromY/lonFromX rounded half away from zero to 7 decimals
# (geodesk-py PyCoordinate::precision7); the same in numpy, for all points of an `out geom` at once. A
# Python round(v, 7) on top changes nothing.
_MAP_WIDTH = WORLD_WIDTH                     # libgeodesk geom/Mercator.h MAP_WIDTH


def _lat_raw(y):
    return np.arctan(np.exp(y * np.pi * 2.0 / _MAP_WIDTH)) * 360.0 / np.pi - 90.0


def _numpy_matches_libm() -> bool:
    """numpy's exp/atan give geodesk's results only if they equal the C library's; checked once on a spread of
    values (they did on 10 million random ones on macOS). If not, latitudes are computed with math per point."""
    ys = np.linspace(-2.0 ** 31, 2.0 ** 31 - 1, 4099)
    ref = [math.atan(math.exp(v * math.pi * 2.0 / _MAP_WIDTH)) * 360.0 / math.pi - 90.0 for v in ys.tolist()]
    return _lat_raw(ys).tolist() == ref


_NUMPY_OK: list = []


def _round7(v):
    """std::round(v * 1e7) / 1e7: half away from zero, exactly (t - trunc(t) is exact)."""
    t = v * 1e7
    r = np.trunc(t)
    return (r + np.where(np.abs(t - r) >= 0.5, np.sign(t), 0.0)) / 1e7


def way_geometries(ways) -> dict:
    """{way id: [{"lat", "lon"}, ...]} for `out geom`, the same values as geodesk's Node.lat/.lon in node
    order, from the ways' shapes (whose coordinates are the nodes', closing point included). A way without
    a usable shape is left out (the caller then walks its nodes)."""
    shapes, ids = [], []
    for w in ways:
        try:
            sh = w.shape
        except Exception:                     # (a degenerate way GEOS can't build)
            continue
        if sh is not None and not sh.is_empty:
            shapes.append(sh)
            ids.append(w.id)
    if not shapes:
        return {}
    xy, idx = shapely.get_coordinates(shapes, return_index=True)
    if not _NUMPY_OK:
        _NUMPY_OK.append(_numpy_matches_libm())
    lat_raw = _lat_raw(xy[:, 1]) if _NUMPY_OK[0] else np.array(
        [math.atan(math.exp(y * math.pi * 2.0 / _MAP_WIDTH)) * 360.0 / math.pi - 90.0 for y in xy[:, 1].tolist()])
    lat, lon = _round7(lat_raw).tolist(), _round7(xy[:, 0] * 360.0 / _MAP_WIDTH).tolist()
    pts = [{"lat": a, "lon": b} for a, b in zip(lat, lon)]
    out, pos = {}, 0
    for i, c in zip(ids, np.bincount(idx, minlength=len(shapes)).tolist()):
        out[i] = pts[pos:pos + c]
        pos += c
    return out


def _batch_geometries(keys, items, o: ql.Out) -> dict:
    """The ways of an `out geom` and, for skel/body, the member ways of its relations."""
    ways = {}
    members = o.verbosity in ("body", "skel")
    for k in keys:
        f = items[k]
        if isinstance(f, Derived):
            continue
        if k[0] == "way":
            ways[f.id] = f
        elif k[0] == "relation" and members:
            for m in f.members:
                if m.is_way:
                    ways.setdefault(m.id, m)
    return way_geometries(ways.values())


# ---- element pieces

def _add_tags(d: dict, f, o: ql.Out) -> dict:
    if o.verbosity in ("body", "tags"):
        tags = osm_tags(f)
        if tags:
            d["tags"] = tags
    return d


def _derived_element(f, o: ql.Out) -> dict:
    d = {"type": f.type, "id": f.id}
    if not o.ids:
        del d["id"]
    if f.geom is not None and o.geom:
        gj = G.derived_geometry(f.geom, o.geom)
        if gj is not None:
            d["geometry"] = gj
            d["_geom"] = (f.geom, o.geom)          # for the XML renderer; stripped from JSON
    if o.verbosity != "ids" and f.tags:
        d["tags"] = dict(f.tags)
    return d


def _count_element(items: dict, o: ql.Out, ctx: Ctx) -> dict:
    c = {"node": 0, "way": 0, "relation": 0, "area": 0, "derived": 0}
    for k in items:
        c[k[0]] += 1
    return count_element(c, o, ctx)


def count_element(counts: dict, o: ql.Out, ctx: Ctx) -> dict:
    """The element `out count` prints, from counts by type (missing types count 0)."""
    c = {"node": 0, "way": 0, "relation": 0, "area": 0, **counts}
    tags = {"nodes": str(c["node"]), "ways": str(c["way"]), "relations": str(c["relation"])}
    if c["area"] or ctx.used_areas:
        tags["areas"] = str(c["area"])         # Overpass omits the key unless areas were involved
    tags["total"] = str(c["node"] + c["way"] + c["relation"] + c["area"])     # deriveds are not counted
    return {"type": "count", "id": 0, "tags": tags} if o.ids else {"type": "count", "tags": tags}


def _overpass_center(s, w, n, e) -> dict:
    """The midpoint of Overpass's decoded integer bounds (lat = ilat/1e7 - 91, lon = ilon/1e7), printed
    with %.7f -- mirrored so .5 cases round the same way."""
    la1, la2 = round((s + 91) * 1e7) / 1e7 - 91.0, round((n + 91) * 1e7) / 1e7 - 91.0
    lo1, lo2 = round(w * 1e7) / 1e7, round(e * 1e7) / 1e7
    return {"lat": float(f"{(la1 + la2) / 2:.7f}"), "lon": float(f"{(lo1 + lo2) / 2:.7f}")}


# ---- clipping to a bbox (out geom(s,w,n,e))

def _bbox_matcher(bb):
    """Is a point inside the bbox, in Overpass's integer coordinates (east < west wraps the antimeridian)?"""
    so, we, no, ea = G.ilat(bb[0]), G.ilon(bb[1]), G.ilat(bb[2]), G.ilon(bb[3])

    def inside(p):
        if no < so:
            return True
        la, lo = G.ilat(p[0]), G.ilon(p[1])
        return so <= la <= no and ((we <= lo <= ea) or (ea < we and (lo >= we or lo <= ea)))
    return inside


def _clip_way_points(pts, bb):
    """Way_Bbox_Geometry_Store::get_geometry: a point is kept while it, a neighbour or an adjacent
    segment touches the bbox; None marks a dropped position."""
    inside = _bbox_matcher(bb)
    box = G.Bbox(bb[0], bb[1], bb[2], bb[3])
    res = list(pts)
    n, i, last_dropped = len(res), 0, False
    while i < n:
        if i < n - 1 and inside(res[i + 1]):
            i += 3
        elif not last_dropped and inside(res[i]):
            i += 2
        elif not last_dropped and i > 0 and inside(res[i - 1]):
            i += 1
        elif i < n - 1 and G.bbox_intersects(box, res[i], res[i + 1]):
            i += 2
        elif not last_dropped and i > 0 and G.bbox_intersects(box, res[i - 1], res[i]):
            i += 1
        else:
            res[i] = None
            last_dropped = True
            i += 1
            continue
        last_dropped = False
    return res


def _clip_member_way(pts, inside):
    """Relation_Geometry_Store: a member way's point is dropped when it and its neighbours are outside."""
    if len(pts) == 1:
        return [pts[0] if inside(pts[0]) else None]
    if not pts:
        return pts
    ok = [inside(p) for p in pts]
    keep = list(pts)
    if not ok[0] and not ok[1]:
        keep[0] = None
    for i in range(1, len(pts) - 1):
        if not ok[i - 1] and not ok[i] and not ok[i + 1]:
            keep[i] = None
    if not ok[-2] and not ok[-1]:
        keep[-1] = None
    return keep


def _clipped_point(p):
    return {"lat": G.round7(p[0]), "lon": G.round7(p[1])} if p is not None else None


def _clipped_member(mem, grp, o: ql.Out) -> dict:
    md = {"type": ftype(mem), "ref": mem.id, "role": mem.role or ""}
    if o.geom == "geom":
        if mem.is_node:
            if grp and grp[0] is not None:
                md["lat"], md["lon"] = G.round7(grp[0][0]), G.round7(grp[0][1])
        elif mem.is_way:
            md["geometry"] = [_clipped_point(p) for p in grp]
    return md


def _add_clipped_center_or_bounds(d, t, groups, o: ql.Out):
    """Clipped `out center/bb(…)`: Overpass computes them over every position, dropped ones decoding to
    lat -91, lon -214.7483648 (G.ZERO_QUAD) -- a quirk mirrored here."""
    flat = [p if p is not None else G.ZERO_QUAD for grp in groups for p in grp]
    mnla, mxla, mnlo, mxlo = 100., -100., 200., -200.
    for la, lo in flat:
        mnla, mxla, mnlo, mxlo = min(mnla, la), max(mxla, la), min(mnlo, lo), max(mxlo, lo)
    if mnla > mxla:
        return
    if t == "relation" and mxlo - mnlo >= 180.:           # across the antimeridian
        mnlo, mxlo = 200., -200.
        for _, lo in flat:
            if lo < 0.:
                mxlo = max(mxlo, lo)
            else:
                mnlo = min(mnlo, lo)
    if o.geom == "bb":
        d["bounds"] = {"minlat": G.round7(mnla), "minlon": G.round7(mnlo),
                       "maxlat": G.round7(mxla), "maxlon": G.round7(mxlo)}
    else:
        d["center"] = {"lat": G.round7((mnla + mxla) / 2.), "lon": G.round7((mnlo + mxlo) / 2.)}


def _verbatim_rel_geom(groups):
    """The clipped relation's geometry: a compound if nothing was dropped, else a partial relation."""
    if all(grp and all(p is not None for p in grp) for grp in groups):
        return G.Compound([G.Point(*grp[0]) if len(grp) == 1 else G.Linestring(grp) for grp in groups])
    if not groups:
        return G.Null()
    pr = G.PartialRelation()
    for grp in groups:
        if not grp:
            pr.add_placeholder()
        elif len(grp) == 1 and grp[0] is not None:
            pr.add_point(grp[0])
        else:
            pr.start_way()
            for p in grp:
                if p is not None:
                    pr.add_way_point(p)
                else:
                    pr.add_way_placeholder()
    return pr
