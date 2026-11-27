# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
# A port of Overpass API statements/localize.cc (Copyright (C) 2008-2018 Roland Olbricht et al.,
# AGPL-3.0-or-later); see NOTICE.md.
"""`local [ll|llb][(s,w,n,e)]`: Overpass's localized representation of a set.

The input's ways are split into *links* at every node shared with another way (or used twice); tagged
nodes become *vertices*; each relation becomes a chain of *trigraphs* (one per member, or per link of a
member way, linked by `_previous`/`_next`). Nodes at the same position get `_local_id`s. Mode `l` keeps
tagged objects only, `ll` adds untagged ways and empty members, `llb` adds everything plus the OSM
references (`_node_ref`, `_way_ref`, …).
"""

from __future__ import annotations

from osm_bypass.geo import geometry as G
from osm_bypass.engine.context import NO_WAYNODE_IDS, Ctx
from osm_bypass.engine.elements import Derived, osm_tags
from osm_bypass.geo.overpass_index import calc_parents, calc_ranges, in_u31_ranges, quadtile
from osm_bypass.language.ql import Unsupported

_MODES = {"l": 0, "ll": 1, "llb": 2}           # data < also_loose < all
_NO_POS = 100.                                 # latitude marking "no coordinate yet"
_EPS = 5e-8                                    # bbox tolerance in degrees (localize.cc)


class _NodeInfo:
    """Per node: local id among nodes at the same position, how often ways use it, its coordinate,
    and the ways leaving it (start node -> way ids) for numbering parallel links."""
    __slots__ = ("local_id", "count", "lat", "lon", "links")

    def __init__(self):
        self.local_id, self.count, self.lat, self.lon, self.links = 0, 0, _NO_POS, 0., {}


class _Section:
    """A link: the part of a way between two split nodes."""
    __slots__ = ("pos", "id", "local_from", "local_to", "pts")

    def __init__(self, pos: int, local_from: int, first_point):
        self.pos, self.id, self.local_from, self.local_to, self.pts = pos, 0, local_from, 0, [first_point]


class LocalizeMixin:
    """Engine method for `local`."""

    def _localize(self, st, ctx: Ctx) -> dict:
        if not self.has_waynode_ids:
            raise Unsupported("local", "`local` splits ways at shared nodes, which needs way-node IDs. "
                              + NO_WAYNODE_IDS)
        return Localizer(self, st, ctx).run()


class Localizer:
    def __init__(self, engine, st, ctx: Ctx):
        self.engine, self.ctx = engine, ctx
        self.mode = _MODES[st.mode]
        self.bbox = G.Bbox(*st.bbox) if st.bbox else None
        items = [(k, f) for k, f in engine._storage_order(ctx.get(st.input), ctx) if not isinstance(f, Derived)]
        self.in_nodes = [f for k, f in items if k[0] == "node"]
        self.in_ways = [f for k, f in items if k[0] == "way"]
        self.in_rels = [f for k, f in items if k[0] == "relation"]
        self.nodes: dict = {}                  # id -> node: every node of the relevant ways
        self.ways: dict = {}                   # id -> way: input ways, member ways, ways through those nodes
        self.info: dict = {}                   # node id -> _NodeInfo
        self.sections: dict = {}               # way id -> [_Section]
        self.way_order: list = []
        self.out: dict = {}

    def run(self) -> dict:
        self._collect()
        self._number_nodes()
        self._emit_vertices()
        self._split_ways()
        self._number_links()
        self._emit_links()
        self._emit_trigraphs()
        return self.out

    # ---- the bbox
    def _contains(self, p) -> bool:
        b = self.bbox
        if b is None:
            return True
        la, lo = p
        if la + _EPS < b.south or la - _EPS > b.north:
            return False
        if b.east >= b.west:
            return lo + _EPS >= b.west and lo - _EPS <= b.east
        return lo + _EPS >= b.west or lo - _EPS <= b.east

    def _admissible(self, points) -> bool:
        if self.bbox is None or any(self._contains(p) for p in points):
            return True
        return any(G.bbox_intersects(self.bbox, a, b) for a, b in zip(points, points[1:]))

    # ---- relevant objects (add_nw_member_objects + collect_ways)
    def _collect(self):
        node_ok, way_ok = self._index_filters()
        for r in self.in_rels:
            for m in r.members:
                if m.is_node and node_ok(m):
                    self.nodes[m.id] = m
                elif m.is_way and way_ok(m):
                    self.ways[m.id] = m
        self.ways = {**{w.id: w for w in self.in_ways}, **self.ways}
        for w in self.ways.values():
            for n in w.nodes:
                self.nodes.setdefault(n.id, n)
        for n in list(self.nodes.values()):
            for p in self.engine._parents(n):
                if p.is_way:
                    self.ways.setdefault(p.id, p)
        for n in self.in_nodes:
            self.nodes.setdefault(n.id, n)

    def _index_filters(self):
        """Members are taken if their storage index falls in the bbox's index ranges."""
        if self.bbox is None:
            return (lambda f: True), (lambda f: True)
        b = self.bbox
        r32 = calc_ranges(b.south, b.north, b.west, b.east)
        r31 = calc_parents(r32)
        return (lambda n: any(lo <= quadtile(n) < hi for lo, hi in r32),
                lambda w: in_u31_ranges(self.engine._ovidx(w, self.ctx), r31))

    # ---- nodes: local ids, coordinates, use counts
    def _node(self, i) -> _NodeInfo:
        c = self.info.get(i)
        if c is None:
            c = self.info[i] = _NodeInfo()
        return c

    def _number_nodes(self):
        by_pos: dict = {}                      # same position = same index and ll_lower; ordered by id
        for n in self.nodes.values():
            la, lo = G.decoded(n.lat, n.lon)
            by_pos.setdefault((G.ilat(la), G.ilon(lo)), []).append(n.id)
        for ids in by_pos.values():
            if len(ids) > 1:
                for j, i in enumerate(sorted(ids)):
                    self._node(i).local_id = j + 1
        for n in self.nodes.values():
            c = self._node(n.id)
            c.lat, c.lon = G.decoded(n.lat, n.lon)
        ovidx = lambda w: self.engine._ovidx(w, self.ctx)
        self.way_order = sorted(self.ways.values(), key=lambda w: (ovidx(w) & 0x7fffffff, ovidx(w), w.id))
        for w in self.way_order:
            nds = [n.id for n in w.nodes]
            if nds:
                self._node(nds[0]).count += 2
                for i in nds[1:-1]:
                    self._node(i).count += 1
                self._node(nds[-1]).count += 2

    # ---- output elements
    def _emit(self, name, geom, tags, extra):
        ctx = self.ctx
        ctx.derived_ids += 1
        ctx.n_derived += 1
        t = sorted(((("_" + k) if k.startswith("_") else k), v) for k, v in tags.items())
        t += sorted(extra)
        d = Derived(name, ctx.derived_ids, dict(sorted(t)), geom)
        self.out[("derived", ctx.n_derived)] = d
        return d

    def _wanted(self, tags) -> bool:
        return self.mode == 2 or bool(tags)

    def _emit_vertices(self):
        for n in self.in_nodes:
            tags = osm_tags(n)
            if not self._wanted(tags):
                continue
            c = self._node(n.id)
            if tags:
                c.count += 1
            if self._contains((c.lat, c.lon)):
                extra = [("_local_id", str(c.local_id))] if c.local_id else []
                if self.mode == 2:
                    extra.append(("_node_ref", str(n.id)))
                self._emit("vertex", G.Point(*G.decoded(n.lat, n.lon)), tags, extra)

    # ---- links: every relevant way, partitioned at nodes used more than once
    def _split_ways(self):
        for w in self.way_order:
            nds = [n.id for n in w.nodes]
            secs = self.sections.setdefault(w.id, [])
            cs = [self.info.get(i) for i in nds]
            if not nds or any(c is None or c.lat == _NO_POS for c in cs):
                continue
            start = 0
            sec = _Section(0, cs[0].local_id, (cs[0].lat, cs[0].lon))
            secs.append(sec)
            for i in range(1, len(nds) - 1):
                c = cs[i]
                sec.pts.append((c.lat, c.lon))
                if c.local_id or c.count > 1:
                    c.links.setdefault(nds[start], []).append(w.id)
                    start = i
                    sec.local_to = c.local_id
                    self._drop_outside(sec)
                    sec = _Section(start, c.local_id, (c.lat, c.lon))
                    secs.append(sec)
            c = cs[-1]
            sec.pts.append((c.lat, c.lon))
            sec.local_to = c.local_id
            c.links.setdefault(nds[start], []).append(w.id)
            self._drop_outside(sec)
        for c in self.info.values():
            for v in c.links.values():
                v.sort()

    def _drop_outside(self, sec: _Section):
        if not self._admissible(sec.pts):
            sec.pts = []

    def _number_links(self):
        """Parallel links between the same two nodes get _local_id 1, 2, … in way-id order."""
        for w in self.way_order:
            nds = [n.id for n in w.nodes]
            secs = self.sections.get(w.id, [])
            if not nds:
                continue
            seen_pairs = []
            for i, sec in enumerate(secs):
                target = nds[secs[i + 1].pos] if i + 1 < len(secs) else nds[-1]
                parallel = self.info[target].links.get(nds[sec.pos], [])
                if len(parallel) <= 1:
                    continue
                pp = 0
                while pp < len(parallel) and parallel[pp] != w.id:
                    pp += 1
                if pp + 1 < len(parallel) and parallel[pp + 1] == w.id:   # the same way twice
                    pp += sum(1 for a, b in seen_pairs if a == nds[sec.pos] and b == target)
                    seen_pairs.append((nds[sec.pos], target))
                sec.id = pp + 1

    def _emit_links(self):
        for w in self.in_ways:
            tags = osm_tags(w)
            if not self._wanted(tags):
                continue
            for sec in self.sections.get(w.id, []):
                if not sec.pts:
                    continue
                extra = []
                if sec.local_from:
                    extra.append(("_local_from", str(sec.local_from)))
                if sec.local_to:
                    extra.append(("_local_to", str(sec.local_to)))
                if sec.id:
                    extra.append(("_local_id", str(sec.id)))
                if self.mode == 2:
                    extra.append(("_way_ref", str(w.id)))
                self._emit("link", G.Linestring(sec.pts), tags, extra)
        if self.mode >= 1:                     # ways without nodes
            for w in self.in_ways:
                tags = osm_tags(w)
                if self._wanted(tags) and not list(w.nodes):
                    self._emit("link", G.Null(), tags, [("_way_ref", str(w.id))] if self.mode == 2 else [])

    # ---- trigraphs: relation members in order, chained by _previous/_next
    def _emit_trigraphs(self):
        for r in self.in_rels:
            tags = osm_tags(r)
            if self._wanted(tags):
                _TrigraphChain(self, r, tags).run()


class _TrigraphChain:
    """The trigraphs of one relation."""

    def __init__(self, loc: Localizer, rel, tags):
        self.loc, self.rel, self.tags = loc, rel, tags
        self.mems = list(rel.members)
        self.last = None                       # the previous trigraph, if the chain continues
        self.last_pt = (_NO_POS, 0.)           # where the previous member way ended

    def run(self):
        for mi, m in enumerate(self.mems):
            if m.is_node:
                self._node_member(m)
            elif m.is_way:
                self._way_member(mi, m)
            elif self.loc.mode >= 1:
                refs = [("_child_relation_ref", str(m.id)), ("_relation_ref", str(self.rel.id))]
                self._chain(self.loc._emit("trigraph", G.Null(), self.tags, refs if self.loc.mode == 2 else []))
            else:
                self.last = None

    def _chain(self, d):
        if self.last is not None:
            self.last.tags["_next"] = str(d.id)
            d.tags["_previous"] = str(self.last.id)
            d._tags = dict(sorted(d.tags.items()))
        self.last = d

    def _node_member(self, m):
        c = self.loc.info.get(m.id) or _NodeInfo()
        if not self.loc._contains((c.lat, c.lon)):
            self.last = None
            return
        extra = [("_local_ref", str(c.local_id))] if c.local_id else []
        if self.loc.mode == 2:
            extra += [("_child_node_ref", str(m.id)), ("_relation_ref", str(self.rel.id))]
        self._chain(self.loc._emit("trigraph", G.Point(c.lat, c.lon), self.tags, extra))

    def _way_member(self, mi: int, m):
        secs = self.loc.sections.get(m.id, [])
        if not secs:
            self.last = None
            return
        backwards = self._orientation(mi, secs) == 2
        for sec in (secs[::-1] if backwards else secs):
            if not sec.pts:
                self.last = None
                continue
            pts = sec.pts[::-1] if backwards else sec.pts
            a, b = (sec.local_to, sec.local_from) if backwards else (sec.local_from, sec.local_to)
            extra = []
            if a:
                extra.append(("_vertex_local_from", str(a)))
            if b:
                extra.append(("_vertex_local_to", str(b)))
            if sec.id:
                extra.append(("_local_ref", str(sec.id)))
            if self.loc.mode == 2:
                extra += [("_child_way_ref", str(m.id)), ("_relation_ref", str(self.rel.id))]
            self._chain(self.loc._emit("trigraph", G.Linestring(pts), self.tags, extra))
        end_sec = secs[0] if backwards else secs[-1]
        if not end_sec.pts:
            self.last_pt = (_NO_POS, 0.)
        else:
            self.last_pt = end_sec.pts[0] if backwards else end_sec.pts[-1]

    def _orientation(self, mi: int, secs) -> int:
        """0 either way, 1 forwards, 2 backwards: continue from the previous member, else meet the next."""
        first = secs[0].pts[0] if secs[0].pts else None
        final = secs[-1].pts[-1] if secs[-1].pts else None
        if self.last is not None and self.last_pt[0] <= 90.:
            if first is not None and self.last_pt == first:
                return 1
            if final is not None and self.last_pt == final:
                return 2
        if mi + 1 < len(self.mems) and self.mems[mi + 1].is_way:
            nxt = self.loc.sections.get(self.mems[mi + 1].id, [])
            if nxt:
                nf = nxt[0].pts[0] if nxt[0].pts else None
                nb = nxt[-1].pts[-1] if nxt[-1].pts else None
                if final is not None and (nf == final or nb == final):
                    return 1
                if first is not None and (nf == first or nb == first):
                    return 2
        return 0
