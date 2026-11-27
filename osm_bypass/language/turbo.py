# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
# Ports overpass-turbo js/query.ts and js/shortcuts.ts, Copyright (c) 2012 Martin Raifer,
#   MIT licence (reproduced in NOTICE.md).
"""Overpass Turbo's query shortcuts ({{bbox}}, {{geocodeArea:…}}, {{date:…}}, …).

Turbo expands these in the browser before a query reaches Overpass; this is a port of
overpass-turbo js/query.ts and js/shortcuts.ts (tyrasd/overpass-turbo, master, 2026-11).
The map view ({{bbox}}, {{wsen}}, {{center}}) comes from the caller. Geocoding uses the
GOL instead of Nominatim (see `Geocoder`), so it works offline; the chosen object is
reported in a note because Nominatim may rank candidates differently. Place names are looked up in the
library's place index (geocoding/places.py), so they are fast on the planet too.
"""

from __future__ import annotations

import datetime as _dt
import math
import re
import sqlite3

from geodesk import Box

from osm_bypass.engine.bounded import BoundedCache
from osm_bypass.geocoding import places
from osm_bypass.language.ql import QLError

_CONSTANT = re.compile(r"{{([A-Za-z0-9_]+)=(.+?)}}")
_STATEMENT = re.compile(r"{{([A-Za-z0-9_]+)(:([\s\S]*?))?}}")
_MUSTACHE = re.compile(r"{{[\S\s]*?}}")
_REL_TIME = re.compile(r"(-?[0-9]+) ?(seconds?|minutes?|hours?|days?|weeks?|months?|years?)?")
_INTERVAL = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800,
             "month": 2628000, "year": 31536000}


def _coord(v: float, limit: float) -> str:
    """clamp(Number(value), -limit, limit).toFixed(7)"""
    return f"{max(-limit, min(limit, float(v))):.7f}"


def _js_number(v: float) -> str:
    """String(Number(x)) for a coordinate: shortest round-trip form, no trailing .0."""
    r = repr(float(v))
    return r[:-2] if r.endswith(".0") else r


def _iso(t: _dt.datetime) -> str:
    """Date.prototype.toISOString(): milliseconds and Z."""
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def relative_time(instr: str, now: _dt.datetime) -> str:
    if instr == "":
        instr = "0 seconds"
    m = _REL_TIME.search(instr.lower())
    if m is None:
        return ""
    count = int(m.group(1))
    unit = (m.group(2) or "day").rstrip("s")
    return _iso(now - _dt.timedelta(seconds=count * _INTERVAL.get(unit, 86400)))


class Expansion:
    def __init__(self, text: str, notes: list[str]):
        self.text, self.notes = text, notes


def expand(query: str, *, bbox=None, center=None, now=None, geocoder=None) -> Expansion:
    """Expand Turbo shortcuts. bbox = (s, w, n, e), center = (lat, lon), now = aware datetime."""
    if "{{" not in query:
        return Expansion(query, [])
    notes: list[str] = []
    now = now or _dt.datetime.now(_dt.timezone.utc)
    from osm_bypass.language.xmlquery import is_xml
    xml = is_xml(query)                 # Turbo's getQueryLang(): XML forms of the shortcuts (shortcuts.ts)

    def need(what, v):
        if v is None:
            raise QLError(f"{{{{{what}}}}} needs the map view: pass bbox=(south, west, north, east) and "
                          f"center=(lat, lon) (CLI: --bbox S,W,N,E --center LAT,LON).")
        return v

    def geo(kind):
        def f(instr):
            if geocoder is None:
                raise QLError(f"{{{{{kind}:{instr}}}}} needs a geocoder")
            return geocoder.shortcut(kind, instr, notes, center=center, bbox=bbox, xml=xml)
        return f

    def box(lang_xml):
        b = need("bbox", bbox)
        s_, w, n, e = _coord(b[0], 90), _coord(b[1], 180), _coord(b[2], 90), _coord(b[3], 180)
        return f's="{s_}" w="{w}" n="{n}" e="{e}"' if lang_xml else f"{s_},{w},{n},{e}"

    def centre():
        c = need("center", center)
        lat, lon = _coord(c[0], 90), _coord(c[1], 180)
        return f'lat="{lat}" lon="{lon}"' if xml else f"{lat},{lon}"

    shortcuts: dict = {
        "bbox": lambda: box(xml),
        "__bbox__global_bbox_xml__ezs4K8__": lambda: box(False),
        "wsen": lambda: ",".join([_coord(need("wsen", bbox)[1], 180), _coord(bbox[0], 90),
                                  _coord(bbox[3], 180), _coord(bbox[2], 90)]),
        "center": centre,
    }
    functions: dict = {
        "date": lambda instr: relative_time(instr, now),
        "geocodeId": geo("geocodeId"), "geocodeArea": geo("geocodeArea"),
        "geocodeBbox": geo("geocodeBbox"), "geocodeCoords": geo("geocodeCoords"),
        "nominatimId": lambda i: geo("geocodeId")(i) + ("" if xml else ";"),
        "nominatimArea": lambda i: geo("geocodeArea")(i) + ("" if xml else ";"),
        "nominatimBbox": geo("geocodeBbox"), "nominatimCoords": geo("geocodeCoords"),
    }
    # 1. user-defined constants
    constants: dict = {}

    def constant(m):
        constants[m.group(1)] = m.group(2)
        return ""
    query = _replace_each(_CONSTANT, query, constant)
    if xml:     # the global bbox of <osm-script bbox="{{bbox}}"> takes the QL form (Turbo's ide.ts)
        query = re.sub(r"(<osm-script[^>]*bbox\s*=\s*[\"'])\{\{bbox\}\}([\"'])",
                       r"\1{{__bbox__global_bbox_xml__ezs4K8__}}\2", query)
    # 2. statements, constants and shortcuts
    def statement(m):
        name, instr = m.group(1), m.group(3) or ""
        if name in constants:
            rep = constants[name]
        elif name in functions:
            rep = functions[name](instr)
        elif name in shortcuts:
            rep = shortcuts[name]()
        else:
            rep = ""                                  # e.g. {{style:…}}, {{data:…}}: Turbo-only
        return rep + "\n" * (len(re.split(r"\r?\n|\r", instr)) - 1)
    query = _replace_each(_STATEMENT, query, statement)
    # 3. remaining (unknown) mustache templates
    query = _replace_each(_MUSTACHE, query, lambda m: "\n" * (len(re.split(r"\r?\n|\r", m.group(0))) - 1))
    return Expansion(query, notes)


_MAX_RESCANS = 1000         # replacements that make Turbo's whole-text search start again (see _replace_each)


def _replace_each(pattern, query: str, replace) -> str:
    """Turbo's loop (shortcuts.ts): replace the first match, then search the whole text again, until none is
    left; in one pass. A replacement can only start a new match where the text changed: inside it if it holds
    `{{`, or from an earlier `{{` not yet closed by `}}`. Only then is the rest of the text searched again (at
    most _MAX_RESCANS times); the search stops at the last `}}`, as no match ends after it."""
    out, rescans = [], 0
    pos, end = 0, query.rfind("}}") + 2
    while True:
        m = pattern.search(query, pos, max(end, pos))
        if not m:
            out.append(query[pos:])
            return "".join(out)
        rep = replace(m)
        back = query.rfind("{{", pos, m.start())
        if back >= 0 and "}}" in query[back:m.start()]:
            back = -1
        if back < 0 and "{{" not in rep:
            out += [query[pos:m.start()], rep]
            pos = m.end()
            continue
        rescans += 1
        if rescans > _MAX_RESCANS:
            raise QLError(f"Turbo shortcuts: more than {_MAX_RESCANS} replacements start a new one.")
        start = back if back >= 0 else m.start()
        out.append(query[pos:start])
        query = query[start:m.start()] + rep + query[m.end():]
        pos, end = 0, query.rfind("}}") + 2


# ---------------------------------------------------------------- geocoding from the GOL

_NAME_KEYS = places.NAME_KEYS[:7]        # name, name:en, int_name, official_name, short_name, alt_name, loc_name
_PLACE_RANK = {"continent": 0, "country": 1, "state": 2, "region": 3, "province": 3, "county": 4,
               "district": 5, "municipality": 5, "city": 6, "borough": 7, "town": 7, "suburb": 8,
               "quarter": 9, "village": 9, "neighbourhood": 10, "hamlet": 10, "locality": 11}
_SETTLEMENTS = {"city", "town", "village"}  # ranked before other areas of the same name (counties, districts)
_COUNTRY_LEVEL = 3                       # admin_level 2 or place=country: before a same-name settlement
_NAMES_KEPT = 2_000                      # names looked up, kept by the geocoder
_PLACES_KEPT = 50_000                    # places it has met
NEAR_KM = 30                             # with a map view, place nodes this close to its centre come first
_KM_PER_DEGREE = 111.2
_BUILD_HINT = "bypass build-place-index {path}"


class Geocoder:
    """Nominatim stand-in: exact name matches (ignoring case, accents and punctuation) among the library's
    places (geocoding/places.py: place nodes, boundaries, place areas), else among all named objects; ranked
    roughly as Nominatim would (boundary or place first, near the map centre, Wikipedia, level, size)."""

    def __init__(self, engine):
        self.e = engine
        # on a large library objects that aren't places are only looked for in the map view: a scan of the
        # whole planet for one name takes over a minute
        self.large = places.is_large(engine.path)
        self._index = None                   # PlaceIndex, or False when there is none
        # bounded: a server meets many names over its life
        self._cache = BoundedCache(_NAMES_KEPT)          # ("index" | "scan", name key, ...) -> candidates
        self._features = BoundedCache(_PLACES_KEPT)      # (type, id) -> GeoDesk feature
        self._tiers = BoundedCache(_PLACES_KEPT)         # (name looked up, type, id) -> first name key that matched
        self._stands_for = BoundedCache(_PLACES_KEPT)    # (type, id) of a boundary -> the place node it was found through

    def _places(self):
        """The place index: built on first use for regional libraries, used if already built for large ones
        (also when built by hand while the server runs)."""
        if self._index is False and self.large and places.existing_path(self.e.path):
            self._index = None
        if self._index is None:
            try:
                if self.large:
                    self._index = places.current(self.e.path, self.e.w) or False
                    if self._index is False:
                        places.build_in_background(self.e.path)       # used once it's there (above)
                else:
                    self._index = places.open_or_build(self.e.path, self.e.w, scan=self._scan)
            except (OSError, sqlite3.Error):
                self._index = False          # e.g. no writable folder: fall back to scanning
        return self._index or None

    def _scan(self, query: str):
        return self.e._scan(self.e.w(query))

    def _candidates(self, name: str, view=None, areas: bool = False) -> list:
        """Places with this name; if none (or no place area when `areas`), other objects with it too."""
        found = self._indexed(name)
        if any(_is_place(p) and (not areas or _is_area(p)) for p in found):
            return found
        seen = {(p.type, p.id) for p in found}
        return found + [p for p in self._named_objects(name, view) if (p.type, p.id) not in seen]

    def _indexed(self, name: str) -> list:
        key = ("index", places.name_key(name))
        if key not in self._cache:
            found: dict = {}
            idx = self._places()
            for tier, p in idx.matches(name, len(_NAME_KEYS)) if idx else []:
                found.setdefault((p.type, p.id), p)
                self._tiers.setdefault((key[1], p.type, p.id), tier)
                if p.type == "node" and p.link is not None:   # a place node stands for its boundary
                    b = idx.row(p.link)
                    found.setdefault((b.type, b.id), b)
                    self._tiers.setdefault((key[1], b.type, b.id), tier)
                    self._stands_for.setdefault((b.type, b.id), p)
            self._cache[key] = list(found.values())
        return self._cache[key]

    def _named_objects(self, name: str, view) -> list:
        """Any object with this name: the whole library if it's regional, else only the map view."""
        if self.large and view is None:
            return []
        key = ("scan", places.name_key(name), view if self.large else None)
        if key not in self._cache:
            self._cache[key] = self._scan_names(name, view)
        return self._cache[key]

    def _scan_names(self, name: str, view) -> list:
        # GOQL reads * and ? in a value as wildcards ({{geocodeArea:*}} matched any object): such names aren't
        # looked for by a scan
        values = ",".join(f'"{v}"' for v in _variants(name) if not any(c in v for c in '"\\*?'))
        if not values:
            return []
        for k in _NAME_KEYS:                 # name first; other name keys only if nothing matched
            q = f'*["{k}"={values}]'
            if self.large:
                s, w, n, e = view
                hits = self.e.w(q)(Box(west=w, south=s, east=e, north=n))
            else:
                hits = self._scan(q)
            found = [places.place_of(f) for f in hits]
            if found:
                return found
        return []

    def _rank(self, p, name: str, center=None):
        """Boundary or place first; then near the map centre (an area whose bounds hold it, a node within
        NEAR_KM), the name key that matched (`name` and `name:en` before the others: "Lyon" is the city before
        the US counties with it as another name), a country (Togo before the town of Tōgō, name:en Togo), a
        settlement (a city, town or village, or the boundary its node stands for: Kraków the city before the
        county of the same name), Wikipedia, level, size. The name key is the one `name` matched under, not
        under an earlier query's name (an object found by alt_name once stayed an alt_name match)."""
        admin = p.boundary == "administrative"
        cls = 0 if admin or p.place is not None else 1
        far = 0 if center is None or _km_to(p, center) <= (NEAR_KM if p.type == "node" else 0) else 1
        try:
            lvl = int(p.admin_level) if p.admin_level is not None else 99
        except ValueError:
            lvl = 99
        prank = _PLACE_RANK.get(p.place, 50) if p.place is not None else 50
        level = min(lvl, prank + 2) if admin else prank + 2
        tier = self._tiers.get((places.name_key(name), p.type, p.id), 0)
        if tier == 1:                         # name:en counts as name: it's what people type for a place named in
            tier = 0                          # another script or two languages (Suomi / Finland, not an islet)
        node = self._stands_for.get((p.type, p.id))
        settlement = p.place in _SETTLEMENTS or (node is not None and node.place in _SETTLEMENTS)
        country = level <= _COUNTRY_LEVEL
        return (cls, far, tier, 0 if country else 1, 0 if settlement else 1, 0 if p.wiki else 1, level, -p.area,
                0 if p.type == "relation" else 1, p.id)

    def _qualified(self, instr: str, center, view, areas: bool) -> list:
        """"A, B": A inside B."""
        parts = [p.strip() for p in instr.split(",") if p.strip()]
        if not parts:
            return []
        cands = self._candidates(parts[0], view, areas)
        for q in parts[1:]:
            outer = [a for a in self._candidates(q, view, areas=True) if _is_area(a)]
            cands = [c for c in cands                       # inside another area: "Durham, County Durham"
                     if any(self._inside(c, a) for a in outer if (a.type, a.id) != (c.type, c.id))]
        return sorted(cands, key=lambda p: self._rank(p, parts[0], center))

    def _inside(self, c, a) -> bool:
        if c.maxx < a.minx or c.minx > a.maxx or c.maxy < a.miny or c.miny > a.maxy:
            return False
        outer, pt = self._feature(a), self._point(c)
        return (outer is not None and pt is not None
                and outer.shape.geom_type in ("Polygon", "MultiPolygon") and outer.shape.contains(pt))

    def _feature(self, p):
        k = (p.type, p.id)
        if k not in self._features:
            self._features[k] = places.feature(self.e.w, p)
        return self._features[k]

    def _point(self, p):
        from shapely.geometry import Point
        if p.type == "node":
            return Point(p.minx, p.miny)
        f = self._feature(p)
        return f.shape.representative_point() if f is not None else None

    def best(self, instr: str, areas_only: bool = False, center=None, view=None):
        for c in self._qualified(instr, center, view, areas_only):
            if areas_only and not _is_area(c):
                continue
            return c
        return None

    def shortcut(self, kind: str, instr: str, notes: list, center=None, bbox=None, xml=False) -> str:
        """The expansion of {{kind:instr}}. center = (lat, lon) and bbox = (s, w, n, e) of the map view."""
        self.e._start_clock(None)            # scans count against the default timeout, not a past query's
        f = self.best(instr, areas_only=(kind == "geocodeArea"), center=center, view=bbox)
        unindexed = self.large and self._places() is None
        if unindexed:
            notes.append(f"This library is large and has no place index yet, so {{{{{kind}:…}}}} only looked "
                         f"in the map view. Build the index with: {_BUILD_HINT.format(path=self.e.path)}")
        if f is None:
            raise QLError(f"{{{{{kind}:{instr}}}}}: no object named {instr!r} in this library"
                          + (" (other objects than places were looked for in the map view only)"
                             if self.large else ""))
        notes.append(f"{{{{{kind}:{instr}}}}} resolved from the GOL to {f.type} {f.id}"
                     f"{f' ({f.name})' if f.name else ''}; Nominatim may rank candidates differently.")
        if kind == "geocodeId":
            return f'type="{f.type}" ref="{f.id}"' if xml else f"{f.type}({f.id})"
        if kind == "geocodeArea":
            if f.type == "way":
                return (f'type="area" ref="{2400000000 + f.id}" ref_1="{f.id}"' if xml
                        else f"area(id:{2400000000 + f.id},{f.id})")
            return f'type="area" ref="{3600000000 + f.id}"' if xml else f"area(id:{3600000000 + f.id})"
        s, w_, n, e = _lat_lon_bounds(f)
        if kind == "geocodeBbox":
            b = _coord(s, 90), _coord(w_, 180), _coord(n, 90), _coord(e, 180)
            return 's="%s" w="%s" n="%s" e="%s"' % b if xml else ",".join(b)
        lat, lon = _js_number(round(f.lat, 7)), _js_number(round(f.lon, 7))   # a linked place node's
        return f'lat="{lat}" lon="{lon}"' if xml else f"{lat},{lon}"


def _variants(s: str) -> list:
    out = []
    for v in (s, s.title(), s.lower(), s.upper(), s[:1].upper() + s[1:]):
        if v not in out:
            out.append(v)
    return out


def _is_place(p) -> bool:
    return p.boundary == "administrative" or p.place is not None


def _is_area(p) -> bool:
    return p.type != "node" and p.area > 0


def _lat_lon_bounds(p) -> tuple:
    from osm_bypass.engine.elements import from_mercator
    s, w = from_mercator(p.minx, p.miny)
    n, e = from_mercator(p.maxx, p.maxy)
    return s, w, n, e


def _km_to(p, center) -> float:
    """Distance from (lat, lon) to the nearest point of a place's bounds."""
    s, w, n, e = _lat_lon_bounds(p)
    lat, lon = center
    dlat = max(s - lat, 0.0, lat - n)
    dlon = max(w - lon, 0.0, lon - e)
    return _KM_PER_DEGREE * math.hypot(dlat, dlon * math.cos(math.radians(lat)))
