# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Query statements (`node[…](…)`, `way.a(…)`, `area[…]`, `derived.x[…]`).

A query is answered in steps: classify its filters; add Overpass's "Filters too weak" remark if only
`if:` is left (and read everything, as Overpass does); collect candidates from the narrowest source
(input sets and recursion filters, IDs, or a GeoDesk scan using GOQL for the exact tag filters and the
filled spatial geometry as a superset); narrow them to Overpass's outline semantics; then apply the
remaining tag filters and `if:` evaluators.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field

import numpy as np
import shapely
from geodesk import Box
from shapely.prepared import prep

from osm_bypass.engine import expr as ex
from osm_bypass.language import ql
from osm_bypass.engine.context import NO_WAYNODE_IDS, Ctx
from osm_bypass.engine.elements import (GOQL_TYPECODE, REL_AREA_OFFSET, TYPESET, WAY_AREA_OFFSET, Derived, FeatureElem,
                       eval_element, fkey, ftype, is_anonymous_node, way_is_closed)
from osm_bypass.language.ql import QLError, Unsupported
from osm_bypass.engine.areas import note_cut_area
from osm_bypass.engine.spatial import _LARGE_AROUND_SET, SurelyInside, prefilter_geometry
from osm_bypass.engine.tagfilter import (accepts_untagged, derived_tag_matches, goql_condition, goql_prefilter, key_alternatives,
                        presence_key, presence_selectors, tag_matches)

# map_ql_parser.cc compiles a statement with a single filter (no tag filter, no input set) into that
# filter's own statement when the criterion allows it (can_standalone in id_query.h, bbox_query.h,
# around.h, polygon_query.h, pivot.h, recurse.h). Only query statements get the global [bbox:].
STANDALONE_CRITERIA = {
    ql.Ids: lambda t: t in ("node", "way", "relation"),
    ql.Bbox: lambda t: t == "node", ql.Around: lambda t: t == "node", ql.Poly: lambda t: t == "node",
    ql.Pivot: lambda t: t == "node", ql.RelFilter: lambda t: t != "nwr", ql.WayCount: lambda t: t != "nwr",
}
_SPATIAL = (ql.Bbox, ql.Around, ql.InArea, ql.Poly, ql.AreaIds)
_TOO_WEAK = "runtime error: Filters too weak in query statement: specify in addition a bbox, a tag filter, or similar."
_POSITIVE_TAG_OPS = ("has", "not_has", "eq", "ne", "re", "nre")   # [k!=v] too reads every element, with no remark
_MAX_PRESENCE_KEYS = 3                  # presence keys turned into a GOQL selector union
_MAX_SELECTORS = 64                     # selectors in that union: geodesk crashes on about a thousand (2.3.2 too)
_AROUND_POOL_PREFILTER_MIN = 32         # input-set candidates from which a GeoDesk prefilter pays (_around_near)
_POOL_INDEX_MIN = 256                   # a reused input set this big gets its own spatial index (_pool_near)
_ARGMAX_ONCE_MIN = 1000                 # candidates from which an argmax `(if:)` reads each value once (_argmax_once)
_UNINDEXED_KINDS = ("relation", "area", "derived")   # set members _around_near can't vouch for: always tested
# How fast a statement with no indexed key and nothing spatial reads a whole library: the planet GOL
# (173 GB on disk) in 60 s, warm. Cold reads are slower, so estimates from it are low.
_FULL_READ_BYTES_PER_SECOND = 2.9e9
_FULL_AREA_READ_NOTE_SECONDS = 5.0           # an area statement past this, with no indexed tag, gets a note
_ISO_KEYS = ("ISO3166-1", "ISO3166-1:alpha2", "ISO3166-2")


def is_standalone(q: ql.Query) -> bool:
    if q.inputs or len(q.filters) != 1:
        return False
    test = STANDALONE_CRITERIA.get(type(q.filters[0]))
    return bool(test and test(q.types))


def _core_decides(cand) -> int:
    """How many candidates an `around` core can decide (_around_core leaves relations and areas out): for
    41,485 buildings around 230 bus stops none, and building the core cost 1.5 s of GeoDesk queries."""
    return sum(1 for f in cand if not f.is_relation and not f.is_area)


@dataclass
class _Filters:
    """A query's filters by kind."""
    tags: list = field(default_factory=list)
    ids: list = field(default_factory=list)
    spatial: list = field(default_factory=list)
    rels: list = field(default_factory=list)
    recursions: list = field(default_factory=list)
    pivots: list = field(default_factory=list)
    way_counts: list = field(default_factory=list)
    ifs: list = field(default_factory=list)
    cores: dict = field(default_factory=dict)      # id(around filter) -> AroundCore, set by _candidates_from_scan

    @classmethod
    def of(cls, q: ql.Query, ctx: Ctx) -> "_Filters":
        f = cls()
        for x in q.filters:
            if isinstance(x, ql.Tag):
                f.tags.append(x)
            elif isinstance(x, ql.Ids):
                f.ids.extend(x.ids)
            elif isinstance(x, _SPATIAL):
                f.spatial.append(x)
            elif isinstance(x, ql.RelFilter):
                f.rels.append(x)
            elif isinstance(x, ql.RecurseFilter):
                f.recursions.append(x)
            elif isinstance(x, ql.Pivot):
                f.pivots.append(x)
            elif isinstance(x, ql.WayCount):
                f.way_counts.append(x)
            elif isinstance(x, ql.IfFilter):
                f.ifs.append(x)
        if ctx.bbox and not is_standalone(q):
            f.spatial.append(ctx.bbox)         # query.cc: [bbox:] constrains every *query* statement
        return f

    def strong_enough(self, q: ql.Query) -> bool:
        """A spatial filter, IDs, an input set, a recursion filter or a tag filter. Without one (only `(if:)`)
        Overpass reports "Filters too weak" and reads every element anyway (query.cc)."""
        return bool(self.spatial or self.ids or q.inputs or self.rels or self.pivots or self.recursions
                    or self.way_counts or any(t.op in _POSITIVE_TAG_OPS for t in self.tags))


def _common_box(geoms):
    """The geodesk.Box (Mercator) of the region all spatial filters share, or None without any."""
    if not geoms:
        return None
    b = [g.bounds for g in geoms]
    x0, y0 = max(v[0] for v in b), max(v[1] for v in b)
    x1, y1 = min(v[2] for v in b), min(v[3] for v in b)
    if x0 > x1 or y0 > y1:                     # the filters share no region: nothing can pass them all
        x1, y1 = x0, y0                        # (a point box; the exact tests reject what it finds)
    return Box(math.floor(x0), math.floor(y0), math.ceil(x1), math.ceil(y1))


def _bbox_test(g, exact):
    """A bbox filter decided from GeoDesk's own coordinates: a node by its position (the exact test is a
    point in the closed box, the same comparison), a way by its stored bounding box when that lies inside
    the filter's box (some point of it is in) or misses it; only ways crossing the box's border, relations
    (their GeoDesk bbox includes sub-relations) and derived elements get the exact test. In a `foreach` over
    849 streets with a `[bbox:]` setting, the exact test had run 721,469 times."""
    boxes = [p.bounds for p in getattr(g, "geoms", [g])]     # two boxes across the 180° meridian

    def test(f):
        if isinstance(f, Derived) or f.is_relation:
            return exact(f)
        if f.is_node:
            return any(x0 <= f.x <= x1 and y0 <= f.y <= y1 for x0, y0, x1, y1 in boxes)
        b = f.bounds
        if any(b.minx >= x0 and b.maxx <= x1 and b.miny >= y0 and b.maxy <= y1 for x0, y0, x1, y1 in boxes):
            return True
        if all(b.maxx < x0 or b.minx > x1 or b.maxy < y0 or b.miny > y1 for x0, y0, x1, y1 in boxes):
            return False
        return exact(f)
    return test


def _indexed_place_name(flt: _Filters) -> str | None:
    """The name an area query asks for when the place index holds everything it can match: an exact
    `name` and a `boundary` or `place` tag that must be present."""
    name = next((t.value for t in flt.tags if t.key == "name" and t.op == "eq" and not t.key_re), None)
    kind = any(t.key in ("boundary", "place") and t.op in ("has", "eq", "re") and not t.key_re for t in flt.tags)
    return name if kind else None


def _indexed_place_code(flt: _Filters):
    """(key, value, compiled regex) of an area query by ISO 3166 code the place index can answer: an exact code or a
    regex on one of places.CODE_KEYS, and a `boundary` or `place` tag that must be present (the index holds every
    named area with one of those; 9 coded areas on the planet have neither, so without such a filter the scan must
    run). None otherwise."""
    from osm_bypass.geocoding.places import CODE_KEYS
    if not any(t.key in ("boundary", "place") and t.op in ("has", "eq", "re") and not t.key_re for t in flt.tags):
        return None
    for t in flt.tags:
        if t.key in CODE_KEYS and not t.key_re:
            if t.op == "eq":
                return t.key, t.value, None
            if t.op == "re":
                from osm_bypass.language import userregex
                return t.key, None, userregex.compile(t.value or "", t.icase)
    return None


class QueryMixin:
    """Engine methods for query statements."""

    def _query(self, q: ql.Query, ctx: Ctx) -> dict:
        if q.types != "area":
            return self._run_query(q, ctx)
        # query.cc: type "area" is QUERY_AREA | QUERY_WAY | QUERY_CLOSED_WAY -- the area objects
        # plus the closed ways that pass the same filters (spatial filters only bind the ways)
        res = self._run_query(q, ctx)
        n = len(ctx.notes)
        ways = self._run_query(ql.Query("way", q.inputs, q.filters, q.into), ctx, area_ways=True)
        ctx.notes[n:] = [x for x in ctx.notes[n:] if x not in ctx.notes[:n]]
        out = {k: f for k, f in ways.items() if way_is_closed(f)}
        out.update(res)
        return out

    def _run_query(self, q: ql.Query, ctx: Ctx, area_ways: bool = False) -> dict:
        """area_ways: the closed-way half of an `area` query."""
        types = q.types
        if types == "area":
            ctx.used_areas = True
        flt = _Filters.of(q, ctx)
        if not flt.strong_enough(q):
            ctx.remark = ctx.remark or _TOO_WEAK
        if types == "area":
            # spatial filters don't filter area objects (bbox_query.cc has no area case; around.cc,
            # polygon_query.cc, area_query.cc: "TODO: areas") -- they only make the statement strong
            flt.spatial = []
        if types == "derived":
            return self._query_derived(q, flt, ctx)
        geoms = [self._geometry(f, ctx) for f in flt.spatial]
        if any(g.is_empty for g in geoms):
            return {}
        self._note_search_region(q, flt, geoms, ctx, area_ways)
        pools = self._input_pools(q, flt, ctx)
        if pools:
            cand, py_tags = self._candidates_from_pools(pools, types, flt, geoms, ctx), flt.tags
        elif types == "area" and flt.ids:
            feats = []
            for f in self._area_features(flt.ids):
                if self._type_ok(f, types):
                    feats.append(f)
                else:
                    note_cut_area(f, [], ctx)
            cand, py_tags = self._narrow(feats, flt.spatial, geoms, ctx), flt.tags
        elif flt.ids:
            untagged = accepts_untagged(flt.tags) and not self._ifs_refuse_untagged(flt, ctx)
            cand, py_tags = self._narrow(self._by_id(TYPESET[types], flt.ids, _common_box(geoms), untagged),
                                         flt.spatial, geoms, ctx), flt.tags
        elif (types == "area" or area_ways) and _indexed_place_name(flt) and self._large_place_index():
            cand, py_tags = self._narrow(self._named_places(types, flt), flt.spatial, geoms, ctx), flt.tags
        elif (types == "area" or area_ways) and _indexed_place_code(flt) and self._coded_place_index():
            cand, py_tags = self._narrow(self._coded_places(types, flt), flt.spatial, geoms, ctx), flt.tags
        else:
            cand, py_tags = self._candidates_from_scan(types, flt, geoms, ctx)
        for x in flt.spatial:
            if isinstance(x, ql.Around):
                within = self._around_exact(x, ctx)
                if id(x) not in flt.cores and x.set is not None and pools:   # input sets: no scan base yet
                    flt.cores[id(x)] = self._around_core(
                        x, self.w(presence_selectors(GOQL_TYPECODE[types], [], [])), ctx, _core_decides(cand))
                core = flt.cores.get(id(x))
                within.prepare(cand)
                if core:                       # GeoDesk's core is inside already (_around_core)
                    cand = self._passing(cand, lambda f: (not f.is_relation and fkey(f) in core) or within(f))
                else:
                    cand = self._passing(cand, within)
        return self._final_filter(cand, types, flt, py_tags, ctx)

    def _around_near(self, flt: _Filters, geoms, types, n_pool: int, ctx: Ctx):
        """For candidates from input sets: the keys of the features GeoDesk finds intersecting every `around`
        filter's superset geometry (`_around_geometry`, GeoDesk's own buffer of the sources), or None. One
        query in C each, instead of the exact test on every candidate: in a `foreach` over 849 streets with
        `way.streets(around.street:0)` the exact test ran 720,801 times (15.5 s CPU, now 5.7 s). Features
        GeoDesk doesn't index as such are let through to the exact test (_UNINDEXED_KINDS, untagged way
        nodes). Below _AROUND_POOL_PREFILTER_MIN candidates the query costs more than it saves. A set of more
        than _LARGE_AROUND_SET sources has only its grown envelope as geometry, so the query can return every
        feature of a continent or the planet (8,961 airports near any of 68,251 towns: over 3 hours and 72 GB,
        now 22 s): such a filter is left to the exact test."""
        if n_pool < _AROUND_POOL_PREFILTER_MIN:
            return None
        near = None
        for x, g in zip(flt.spatial, geoms):
            if isinstance(x, ql.Around):
                if x.set is not None and len(ctx.get(x.set)) > _LARGE_AROUND_SET:
                    continue
                if g.is_empty:
                    return set()
                keys = {fkey(f) for f in self._scan(self.w(presence_selectors(GOQL_TYPECODE[types], [], []))
                                                    .intersecting(prefilter_geometry(g)))}
                near = keys if near is None else near & keys
        return near

    # ---- notes for partial GOLs
    def _note_search_region(self, q, flt: _Filters, geoms, ctx: Ctx, area_ways: bool = False):
        """A note when the query's region reaches past the library's data: the loaded tiles of a partial GOL,
        or the region a whole-tile library (a Geofabrik region) holds (partial._region_extent)."""
        region = None
        if geoms:
            region = geoms[0]                  # all spatial filters must hold: their intersection
            for g in geoms[1:]:
                region = region.intersection(g)
        unbounded = not geoms and not (flt.ids or q.inputs or flt.rels or flt.pivots)
        if self.coverage is None:
            # an area statement (`area[name=…]`) finds the area a later filter uses: that filter's region counts
            self._region_note(ctx, region, unbounded and q.types != "area" and not area_ways)
        elif region is not None:
            self._coverage_note(ctx, region, "the query's search region")
        elif unbounded and q.types != "area" and not area_ways:      # as above: the area's later filter counts
            ctx.note_outside("This library only holds part of the map (a partial load) and the query has no "
                             "spatial filter, so it only searched the loaded region.")

    # ---- candidates
    def _input_pools(self, q, flt: _Filters, ctx: Ctx) -> list:
        """Element sets the result must lie in: input sets and recursion-type filters."""
        allowed = TYPESET[q.types]
        recursed = [{k: f for k, f in self._recurse(ql.Recurse(r.op, r.set, "_"), ctx).items()
                     if not isinstance(f, Derived) and ftype(f) in allowed} for r in flt.recursions]
        return ([ctx.get(n) for n in q.inputs] + [self._relfilter(r, allowed, ctx) for r in flt.rels]
                + [self._pivot(p, allowed, ctx) for p in flt.pivots]
                + [self._waycount(w, allowed, ctx) for w in flt.way_counts] + recursed)

    def _pool_near(self, pool: dict, flt: _Filters, geoms, ctx: Ctx) -> list | None:
        """The keys of an input set's members whose boxes meet every spatial filter's superset geometry, in
        the set's order, from a spatial index of the set; or None. An element that passes a spatial filter has
        a box that meets its geometry, so this only narrows; the filters are still tested exactly. The index is
        built the second time the same set (the same dict, at the same size) is a pool, as in a self-join,
        `foreach.s->.me { nwr.s(around.me:150); }`, which walked the whole set and asked GeoDesk for every
        feature nearby on every iteration (quadratic: about 23,000 cafés ran past 20 minutes on the planet),
        or a preloaded set per area, `foreach.countries->.c { way.ferries(area.c); }`. Relations, areas and
        derived elements are always let through, as in _around_near."""
        spatial = list(zip(flt.spatial, geoms))
        if not spatial or len(pool) < _POOL_INDEX_MIN:
            return None
        hit = ctx.pool_index.get(id(pool))
        if hit is None or hit[0] is not pool or hit[1] != len(pool):
            ctx.pool_index[id(pool)] = [pool, len(pool), None]           # first use: the usual path
            return None
        if hit[2] is None:
            keys, boxes, indexed, always = list(pool), [], [], []
            for i, (k, f) in enumerate(pool.items()):
                if k[0] in _UNINDEXED_KINDS:
                    always.append(i)
                else:
                    b = f.bounds
                    boxes.append((b.minx, b.miny, b.maxx, b.maxy))
                    indexed.append(i)
            tree = shapely.STRtree(shapely.box(*np.array(boxes, dtype=float).T)) if boxes else None
            hit[2] = (keys, tree, np.array(indexed, dtype=np.int64), np.array(always, dtype=np.int64))
        keys, tree, indexed, always = hit[2]
        found = None
        for x, g in spatial:
            pos = (indexed[tree.query(prefilter_geometry(g), predicate="intersects")] if tree is not None
                   else np.array([], dtype=np.int64))
            found = pos if found is None else np.intersect1d(found, pos)
            if isinstance(x, ql.Around):
                flt.cores[id(x)] = None        # few candidates: the exact test is cheaper than GeoDesk's core
        return [keys[i] for i in np.union1d(found, always)]

    def _candidates_from_pools(self, pools, types, flt: _Filters, geoms, ctx: Ctx) -> list:
        pools.sort(key=len)
        first, rest = pools[0], pools[1:]
        in_index = self._pool_near(first, flt, geoms, ctx)
        near = self._around_near(flt, geoms, types, len(first), ctx) if in_index is None else None
        if in_index is not None:               # the set's own index, built once (a self-join in a loop)
            cand = [first[k] for k in in_index if all(k in p for p in rest) and self._type_ok(first[k], types)]
        elif near is None:
            cand = [f for k, f in first.items() if all(k in p for p in rest) and self._type_ok(f, types)]
        else:                                  # one set lookup rejects most of a large pool
            cand = [f for k, f in first.items()
                    if (k in near or k[0] in _UNINDEXED_KINDS or (k[0] == "node" and is_anonymous_node(f)))
                    and all(k in p for p in rest) and self._type_ok(f, types)]
        if flt.ids:
            idset = set(flt.ids)
            cand = [f for f in cand if f.id in idset]
        if flt.tags and flt.spatial:           # cheap tag tests before exact geometry
            cand = self._tags_pass(cand, flt.tags)
        # around is decided exactly afterwards, so skip its (superset) geometry here
        spatial = [(x, g) for x, g in zip(flt.spatial, geoms) if not isinstance(x, ql.Around)]
        return self._narrow(cand, [x for x, _ in spatial], [g for _, g in spatial], ctx)

    def _candidates_from_scan(self, types, flt: _Filters, geoms, ctx: Ctx):
        """A GeoDesk query: exact tag filters in GOQL, the filled spatial geometry as a superset, then
        Overpass's outline semantics. Returns the candidates and the tag filters still to apply."""
        conds, keys, py_tags, pre = self._split_tag_filters(flt.tags, prefilters=True, global_keys=self.global_keys)
        if not geoms:
            if types == "area":
                self._note_full_area_read(flt, [k for k, _ in conds + pre] + keys, ctx)
        conds = conds + pre                    # (prefilters narrow GeoDesk's scan; py_tags keeps their test)
        base, padded = self._spatial_base(types, conds, keys, geoms)
        edges = [None if isinstance(x, ql.Around) else
                 (lambda b: None if b is None else self._edge_keys(base, b))(self._edge_band(x, g, ctx))
                 for x, g in zip(flt.spatial, geoms)]
        cand, cut = [], []
        for f in self._scan(base):
            if self._type_ok(f, types):
                cand.append(f)
            elif types == "area":
                cut.append(f)
        for f in sorted(cut, key=lambda f: f.id):     # in ID order: GeoDesk's threads find them in any order
            note_cut_area(f, py_tags, ctx)
        if py_tags:                            # cheap tag tests before exact geometry
            cand = self._tags_pass(cand, py_tags)
        for i, x in enumerate(flt.spatial):
            if isinstance(x, ql.Around):       # the reverse of a band: what GeoDesk decides is inside
                # a base without the spatial prefilter: GeoDesk would prepare that polygon again for each
                # around() call (18 source nodes in a union of 29 circles took 5 s); the core's keys are only
                # tested against candidates the prefilter already chose
                core = self._around_core(x, self.w(presence_selectors(GOQL_TYPECODE[types], conds, keys)), ctx,
                                         _core_decides(cand))
                if core is not None:
                    flt.cores[id(x)] = core
                edges[i] = core
        # nodes are exact after GeoDesk's test, unless the prefilter geometry had to be padded; away from
        # a filter's edge band every candidate is (_edge_band). `around` is decided exactly afterwards
        # (_run_query, with its core), so not against its superset here: that built a shapely outline for each
        # candidate (buildings near the planet's small places: 366 of 1,200 s profiled)
        rest = [(x, g, e) for x, g, e in zip(flt.spatial, geoms, edges) if not isinstance(x, ql.Around)]
        cand = self._narrow(cand, [x for x, _, _ in rest], [g for _, g, _ in rest], ctx, nodes_exact=not padded,
                            edges=[e for _, _, e in rest])
        if "node" in TYPESET[types] and accepts_untagged(flt.tags) and not self._ifs_refuse_untagged(flt, ctx):
            untagged = self._untagged_nodes(geoms, ctx)
            areas = [(x, g) for x, g in zip(flt.spatial, geoms) if isinstance(x, (ql.InArea, ql.AreaIds))]
            cand += self._narrow(untagged, [x for x, _ in areas], [g for _, g in areas], ctx)
        if flt.ids:                            # area + ids
            idset = set(flt.ids)
            cand = [f for f in cand if f.id in idset]
        return cand, py_tags

    @staticmethod
    def _ifs_refuse_untagged(flt: _Filters, ctx: Ctx) -> bool:
        """Is one of the (if:) conditions false for every untagged node? Only when it reads nothing but tags
        (expr.reads_only_tags), so one test decides them all: `node(box)(if: count_tags() > 0)` read and
        tested every way node (232,945 tests for 2,900 tagged nodes in a city centre)."""
        el = ex.UntaggedNode()
        for i in flt.ifs:
            if not ex.reads_only_tags(i.expr):
                continue
            try:
                if not ex.truthy(ex.evaluate(i.expr, el, sets=ctx.resolver())):
                    return True
            except Exception:                  # whatever it is, the elements are tested one by one as before
                continue
        return False

    def _note_full_area_read(self, flt: _Filters, keys, ctx: Ctx):
        """An area statement with no indexed tag reads every area of the library, about a minute on the
        planet (`area["ISO3166-1"="KE"]` 79 s; with [boundary=administrative] first 4 s; an SSD, warm): say
        so, with the query's own code where it has one. The note gives the size, not a time, which depends on
        the disk. The indexed form can find less: Kenya's code is also on its
        1986-2011 boundary (boundary=historic:administrative)."""
        if any(k in self.indexed for k in keys):
            return
        size = os.path.getsize(self.path)
        if size / _FULL_READ_BYTES_PER_SECOND < _FULL_AREA_READ_NOTE_SECONDS:
            return
        iso = next((t for t in flt.tags if t.op == "eq" and not t.key_re and t.key in _ISO_KEYS), None)
        if iso is None:
            better = "[boundary=administrative] or [place] before the other filters"
        else:
            level = "[admin_level=2]" if iso.key.startswith("ISO3166-1") else ""
            better = f'area[boundary=administrative]["{iso.key}"="{iso.value}"]{level}'
        note = (f"This area statement reads all of the library ({size / 1e9:,.0f} GB): none of its tags is "
                f"indexed. With an indexed tag it reads a small part, and finds only areas with that tag: "
                f"{better}.")
        if note not in ctx.notes:
            ctx.notes.append(note)

    def _named_places(self, types, flt: _Filters) -> list:
        """Candidates of `area["name"="…"][boundary]` from the place index (geocoding/places.py) instead
        of a scan for the name, which reads every tile ("name" isn't one of GeoDesk's indexed keys: 56 s
        on the planet). The index holds every named area with a `boundary` or `place` tag; the tag
        filters are all applied afterwards."""
        from osm_bypass.geocoding.places import feature
        want = "relation" if types == "area" else "way"
        places = [p for _, p in self._large_place_index().matches(_indexed_place_name(flt), 1) if p.type == want]
        feats = [f for f in (feature(self.w, p) for p in places) if f is not None]
        return [f for f in feats if self._type_ok(f, types)]

    def _coded_place_index(self):
        """The large library's place index, if it keeps ISO 3166 codes (older versions' indexes don't)."""
        idx = self._large_place_index()
        return idx if idx is not None and idx.has_codes else None

    def _coded_places(self, types, flt: _Filters) -> list:
        """Candidates of `area["ISO3166-1"="LU"][boundary=administrative]` (or a regex on the code, or ISO3166-2) from
        the place index instead of a scan of every administrative area: on the planet 10.7 GB read cold for
        Luxembourg, against tens of MB. All tag filters are applied afterwards."""
        from osm_bypass.geocoding.places import feature
        key, value, pattern = _indexed_place_code(flt)
        want = "relation" if types == "area" else "way"
        places = [p for p in self._coded_place_index().coded(key, value, pattern) if p.type == want]
        feats = [f for f in (feature(self.w, p) for p in places) if f is not None]
        return [f for f in feats if self._type_ok(f, types)]

    @staticmethod
    def _split_tag_filters(tags, prefilters: bool = False, global_keys: frozenset = frozenset()):
        """(GOQL conditions, presence keys for a selector union, filters left for Python), and with
        `prefilters` a fourth list: GOQL clauses that only narrow GeoDesk's scan, their filters staying in
        Python (tagfilter.goql_prefilter). A negated clause is listed under "!key" (presence_selectors then
        leaves out the [k=no] arm of [k!=no]).
        `global_keys`: the GOL's global string table (Engine.global_keys); without it, no negated clause."""
        conds, keys, py_tags, pre = [], [], [], []
        arms = 1                               # the union's selectors so far: each key is "[k]" or "[k=no]"
        in_goql = set()                        # one GOQL clause per key: geodesk (2.3.2 too) segfaults on
        positive = set()                       # wa["k"="a"]["k"=6] (a GeoDesk bug); the rest in Python.
        has_tags = {}                          # The presence arms count: [k][k="4"] became n["k"=4]["k"="no"],
        for t in tags:                         # which 2.3.2 crashes on even with an area filter (2.3.1 didn't)
            def claim(negative: bool):         # a GOQL clause on t.key: presence arms for it go (see above)
                nonlocal arms
                in_goql.add(t.key)
                if not negative:
                    positive.add(t.key)
                if t.key in keys:              # an arm came first: implied by a positive clause, else in Python
                    keys.remove(t.key)
                    arms //= 2
                    if negative and t.key in has_tags:
                        py_tags.append(has_tags[t.key])
            c = goql_condition(t, global_keys) if t.key not in in_goql else None
            if c:
                conds.append(("!" + t.key if t.op == "ne" else t.key, c))
                claim(t.op == "ne")
                continue
            p = goql_prefilter(t, global_keys) if prefilters and t.key not in in_goql else None
            if p:
                pre.append(("!" + t.key if t.op == "not_has" else t.key, p))
                claim(t.op in ("not_has", "ne", "nre"))
                py_tags.append(t)
                continue
            ka = key_alternatives(t) if prefilters else None
            if ka and ka not in keys and len(keys) < _MAX_PRESENCE_KEYS and arms * 2 * len(ka) <= _MAX_SELECTORS:
                keys.append(ka)                # one of these keys; the regexes stay in Python
                arms *= 2 * len(ka)
                py_tags.append(t)
                continue
            k = presence_key(t)
            if k and k in in_goql:             # no arms beside a clause on the same key (see above)
                if not (t.op == "has" and k in positive):
                    py_tags.append(t)          # [k] beside [k="4"] is implied; anything else in Python
                continue
            if k and k not in keys and len(keys) < _MAX_PRESENCE_KEYS and arms * 2 <= _MAX_SELECTORS:
                keys.append(k)
                arms *= 2
                if t.op == "has":
                    has_tags[k] = t
                    continue                   # the selector union is exact for presence
            py_tags.append(t)
        return (conds, keys, py_tags, pre) if prefilters else (conds, keys, py_tags)

    def _spatial_base(self, types, conds, keys, geoms):
        """The GeoDesk query for the exact tag filters and the spatial prefilters, and whether a prefilter
        geometry had to be padded."""
        base = self.w(presence_selectors(GOQL_TYPECODE[types], conds, keys))
        padded = False
        for g in geoms:
            pre = prefilter_geometry(g)
            padded = padded or pre is not g
            base = base.intersecting(pre)
        return base, padded

    def _narrow(self, cand, spatial, geoms, ctx: Ctx, nodes_exact: bool = False, edges=None) -> list:
        """Keep candidates that meet every spatial filter: outline semantics for bbox/poly/around, the
        exact area tests for (area) filters. `edges`: per filter, the keys of GeoDesk candidates near its
        edge (None: test all), or of those surely inside (SurelyInside); nodes and ways away from the edge
        are inside already. Relations are always tested: GeoDesk's geometry of a relation includes its
        sub-relations, which Overpass's doesn't (a route super-relation inside an area matches in GeoDesk,
        not in Overpass)."""
        for i, (x, g) in enumerate(zip(spatial, geoms)):
            edge = edges[i] if edges else None
            test = self._exact_test(x, g, ctx, nodes_exact)
            if isinstance(edge, SurelyInside):   # around's core, an area's within: accepted; the rest tested
                cand = self._passing(cand, lambda f: (not f.is_relation and fkey(f) in edge) or test(f))
            else:
                cand = self._passing(cand, lambda f: (edge is not None and not f.is_relation and fkey(f) not in edge)
                                     or test(f))
        return cand

    def _exact_test(self, x, g, ctx: Ctx, nodes_exact: bool):
        """The exact test of one spatial filter, built on first use (preparing an area's shape is the
        costly part, and candidates away from the edge never need it)."""
        built = []

        def test(f):
            if not built:
                if isinstance(x, (ql.InArea, ql.AreaIds)):
                    built.append(self._area_test(x, ctx))
                else:
                    pg = prep(g)
                    built.append(lambda e: (nodes_exact and e.is_node) or self._spatial_ok(e, pg, ctx))
            return built[0](f)
        if isinstance(x, ql.Bbox):
            return _bbox_test(g, test)
        return test

    def _tags_pass(self, cand, tags) -> list:
        """The candidates that pass every tag filter, with the clock read as they're tested: a key regex reads
        every key of every feature (Durham, `nwr[~"^[a-z:_]+[0-9]$"~"."]`: 1.95 million keys, 2 s)."""
        return self._passing(cand, lambda f: all(tag_matches(t, f) for t in tags))

    def _final_filter(self, cand, types, flt: _Filters, py_tags, ctx: Ctx) -> dict:
        res: dict = {}
        anon_ok = accepts_untagged(flt.tags)   # an untagged way node then passes every tag filter
        once = [_argmax_once(i.expr, ctx) if len(cand) >= _ARGMAX_ONCE_MIN else None for i in flt.ifs]
        for f in cand:
            self._step()                       # a slow regex per element outruns the plain ticks
            if not ((anon_ok and is_anonymous_node(f)) or all(tag_matches(t, f) for t in py_tags)):
                continue
            key = self._key(f, types)
            if all(ex.truthy(ex.evaluate(i.expr, eval_element(key, f), sets=ctx.resolver())) if o is None or key not in o[0]
                   else ex._compare("==", o[0][key], o[1]) for i, o in zip(flt.ifs, once)):
                res[key] = f
        return res

    # ---- derived elements and untagged nodes
    def _query_derived(self, q, flt: _Filters, ctx: Ctx) -> dict:
        """`derived.set[...](if: ...)`: filters make/convert results of the input sets by tags and
        evaluators. Derived elements have no location, so spatial filters match nothing."""
        if flt.ids:
            raise QLError('static error: For the attribute "type" of the element "id-query" the only allowed '
                          'values are "node", "way", "relation", or "area".')
        if flt.spatial or not q.inputs:
            return {}
        pools = [ctx.get(n) for n in q.inputs]
        res: dict = {}
        for k, f in pools[0].items():
            self._tick()
            if not isinstance(f, Derived) or not all(k in p for p in pools[1:]):
                continue
            el = FeatureElem(f)
            if all(derived_tag_matches(t, el) for t in flt.tags) and \
                    all(ex.truthy(ex.evaluate(i.expr, el, sets=ctx.resolver())) for i in flt.ifs):
                res[k] = f
        return res

    def _untagged_nodes(self, geoms, ctx: Ctx) -> list:
        """Untagged nodes are not GeoDesk features; reach them through the ways that use them."""
        if not self.has_waynode_ids:
            raise Unsupported("untagged nodes", "Untagged nodes need way-node IDs. " + NO_WAYNODE_IDS)
        ways = self.w("wa")
        for g in geoms:
            ways = ways.intersecting(g)
        seen, cand = set(), []
        for w in self._scan(ways):
            if not w.is_way:                   # "wa" yields area relations too, whose nodes are members, not way nodes
                continue
            for n in w.nodes:
                if n.id not in seen:
                    seen.add(n.id)
                    if is_anonymous_node(n) or not dict(n.tags):
                        cand.append(n)
        if not cand or not geoms:
            return cand
        xs = np.fromiter((n.x for n in cand), float, len(cand))
        ys = np.fromiter((n.y for n in cand), float, len(cand))
        keep = np.ones(len(cand), bool)
        for g in geoms:
            shapely.prepare(g)
            keep &= shapely.intersects_xy(g, xs, ys)
        return [n for n, k in zip(cand, keep) if k]

    @staticmethod
    def _key(f, types):
        if types == "area":
            return ("area", (WAY_AREA_OFFSET if f.is_way else REL_AREA_OFFSET) + f.id)
        return fkey(f)

    def _type_ok(self, f, types) -> bool:
        if types == "area":
            return f.is_relation and self._area_or_incomplete(f)
        return ftype(f) in TYPESET[types]


def _argmax_once(expr, ctx: Ctx):
    """`(if: A == x.max(A))` (or min, or the sides swapped), the argmax idiom (SQL's DISTINCT ON), with A
    reading only the element: ({key of each member of x: A}, the max), or None for any other condition.
    Evaluated as written, A runs twice for every member, once for the max (memoised, expr._memoizable) and
    once for the comparison, `length()` on millions of ways at 4 to 8 us each, and the max first puts the whole
    set in Overpass's order. Here A runs once, in the set's own order: min and max don't depend on the order
    (expr._numeric_aggregate: the type only moves int -> double -> string, NaN never replaces a value, strings
    compare as bytes)."""
    if not (isinstance(expr, tuple) and expr[:2] == ("bin", "==")):
        return None
    for a, s in ((expr[2], expr[3]), (expr[3], expr[2])):
        if (isinstance(s, tuple) and s[0] == "setcall" and s[1] is not None and s[2] in ("max", "min")
                and len(s[3]) == 1 and s[3][0] == a and _element_only(a)):
            break
    else:
        return None
    vals = {k: ex.evaluate(a, eval_element(k, f)) for k, f in ctx.get(s[1]).items()}
    return vals, ex._numeric_aggregate(s[2], list(vals.values()))


def _element_only(ast) -> bool:
    """No set call, `.val` or aggregate anywhere in it: its value depends on the element alone."""
    if isinstance(ast, list):
        return all(_element_only(x) for x in ast)
    if not isinstance(ast, tuple) or not ast:
        return True
    if ast[0] in ("setcall", "val") or (ast[0] == "call" and ast[1] in ex._AGGREGATES):
        return False
    return all(_element_only(x) for x in ast[1:])

