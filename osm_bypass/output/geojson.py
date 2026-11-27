# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Overpass JSON as a GeoJSON FeatureCollection, for scripts and static files (`bypass --gol … --geojson`).

The rules are the page's (`toGeoJSON` in web/ui-map.js, in the spirit of osmtogeojson): nodes are points
(untagged nodes of ways left out), ways lines, or polygons when closed with area tags, multipolygon and boundary
relations (multi)polygons from their member geometry, other relations their member lines and points, and
anything with only `out center` or `out bb` a point or a box. Properties are the tags plus `@type` and `@id`.
"""

from __future__ import annotations

from osm_bypass.engine.elements import COPYRIGHT

AREA_KEYS = ("building", "building:part", "landuse", "leisure", "natural", "amenity", "area", "place", "boundary",
             "shop", "tourism", "man_made", "waterway")


def feature_collection(res: dict) -> dict:
    """The FeatureCollection, with the data's credit and time as Overpass Turbo's GeoJSON has them."""
    els = res.get("elements", [])
    nodes = {e["id"]: (e["lon"], e["lat"]) for e in els if e.get("type") == "node" and "lat" in e}
    in_way = {n for e in els if e.get("type") == "way" for n in e.get("nodes", [])}
    features = []
    for e in els:
        if e.get("type") == "count":
            continue
        tags = e.get("tags") or {}
        if e.get("type") == "node" and not tags and e.get("id") in in_way:
            continue
        props = {**tags, "@type": e.get("type"), "@id": e.get("id")}
        features += [{"type": "Feature", "geometry": g, "properties": props} for g in _geometries(e, nodes)]
    out = {"type": "FeatureCollection", "copyright": res.get("osm3s", {}).get("copyright", COPYRIGHT)}
    if res.get("osm3s", {}).get("timestamp_osm_base"):
        out["timestamp"] = res["osm3s"]["timestamp_osm_base"]
    out["features"] = features
    return out


def _geometries(e: dict, nodes: dict) -> list:
    t = e.get("type")
    geoms = []
    g = e.get("geometry")
    if isinstance(g, dict) and g.get("type"):                  # make/convert output: GeoJSON already
        geoms.append(_derived(e, g))
    elif t == "node" and "lat" in e:
        geoms.append({"type": "Point", "coordinates": [e["lon"], e["lat"]]})
    elif t == "way":
        pts = ([[p["lon"], p["lat"]] for p in g if p] if isinstance(g, list)
               else [list(nodes[n]) for n in e.get("nodes", []) if n in nodes])
        if len(pts) >= 2:
            geoms.append({"type": "Polygon", "coordinates": [pts]} if _is_area(e, pts)
                         else {"type": "LineString", "coordinates": pts})
    elif t == "relation":
        poly = _relation_polygon(e)
        if poly:
            geoms.append(poly)
        else:
            lines = [[[p["lon"], p["lat"]] for p in m["geometry"] if p] for m in e.get("members", [])
                     if m.get("geometry")]
            lines = [ln for ln in lines if len(ln) >= 2]
            pts = [[m["lon"], m["lat"]] for m in e.get("members", []) if m.get("type") == "node" and "lat" in m]
            if lines:
                geoms.append({"type": "MultiLineString", "coordinates": lines})
            if pts:
                geoms.append({"type": "MultiPoint", "coordinates": pts})
    if not geoms:
        if "center" in e:
            geoms.append({"type": "Point", "coordinates": [e["center"]["lon"], e["center"]["lat"]]})
        elif "bounds" in e:
            b = e["bounds"]
            geoms.append({"type": "Polygon", "coordinates": [[[b["minlon"], b["minlat"]], [b["maxlon"], b["minlat"]],
                                                              [b["maxlon"], b["maxlat"]], [b["minlon"], b["maxlat"]],
                                                              [b["minlon"], b["minlat"]]]]})
        elif "lat" in e:
            geoms.append({"type": "Point", "coordinates": [e["lon"], e["lat"]]})
    return geoms


def _is_area(e: dict, pts: list) -> bool:
    """A closed way with area tags (isAreaWay)."""
    if len(pts) < 4 or pts[0] != pts[-1]:
        return False
    t = e.get("tags") or {}
    if t.get("area") == "no":
        return False
    return (any(k in t and not (k == "waterway" and t[k] != "riverbank") for k in AREA_KEYS)
            or (t.get("highway") == "pedestrian" and t.get("area") == "yes"))


def _join_rings(lines: list) -> list | None:
    """Member ways joined into closed rings, or None when some don't close."""
    rings, open_ = [], [list(ln) for ln in lines if len(ln) >= 2]
    while open_:
        ring = open_.pop(0)
        while ring[0] != ring[-1]:
            end = ring[-1]
            k = next((i for i, ln in enumerate(open_) if ln[0] == end or ln[-1] == end), None)
            if k is None:
                return None
            ln = open_.pop(k)
            ring += (ln if ln[0] == end else ln[::-1])[1:]
        if len(ring) >= 4:
            rings.append(ring)
    return rings


def _in_ring(p, ring) -> bool:
    inside, j = False, len(ring) - 1
    for i, (xi, yi) in enumerate(ring):
        xj, yj = ring[j]
        if (yi > p[1]) != (yj > p[1]) and p[0] < (xj - xi) * (p[1] - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def _polygons(rings: list, holes: list) -> dict:
    polys = [[r] for r in rings]
    for h in holes:
        p = next((pl for pl in polys if _in_ring(h[0], pl[0])), None)
        if p:
            p.append(h)
    return {"type": "Polygon", "coordinates": polys[0]} if len(polys) == 1 else \
        {"type": "MultiPolygon", "coordinates": polys}


def _relation_polygon(e: dict) -> dict | None:
    """A multipolygon or boundary relation's members (with out geom) as a (Multi)Polygon, or None."""
    if (e.get("tags") or {}).get("type") not in ("multipolygon", "boundary"):
        return None
    outer, inner = [], []
    for m in e.get("members", []):
        if m.get("type") == "way" and m.get("geometry"):
            (inner if m.get("role") == "inner" else outer).append([[p["lon"], p["lat"]] for p in m["geometry"] if p])
    outers, inners = _join_rings(outer), _join_rings(inner) or []
    return _polygons(outers, inners) if outers else None


def _derived(e: dict, g: dict) -> dict:
    """make/convert geometry: a closed line or joined rings with area tags become polygons (derivedGeometry)."""
    if g["type"] == "LineString" and _is_area(e, g["coordinates"]):
        return {"type": "Polygon", "coordinates": [g["coordinates"]]}
    parts = g.get("geometries") or []
    if g["type"] != "GeometryCollection" or not parts or not all(x["type"] == "LineString" for x in parts):
        return g
    rings = _join_rings([x["coordinates"] for x in parts])
    if not rings or not _is_area(e, rings[0]):
        return g
    outers = [r for r in rings if not any(o is not r and _in_ring(r[0], o) for o in rings)]
    return _polygons(outers, [r for r in rings if all(r is not o for o in outers)])
