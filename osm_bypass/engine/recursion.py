# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Recursion: `> >> < <<`, the recurse filters `(r) (w) (bn) (bw) (br)`, `way_cnt`/`way_link` and `pivot`.

Overpass semantics (recurse.cc): areas have no members or parents; `>>` keeps the input relations; `<`
climbs from nodes and ways only and also adds the relations of the ways it found; `<<` keeps climbing.

Finding the ways a node belongs to is GeoDesk's slow spot: `node.parents` of an untagged way node is a
spatial search (~30 µs). For many nodes the ways near them are scanned once, cell by cell, and their
node IDs matched; the result is cached per node for later statements.
"""

from __future__ import annotations

from geodesk import Box

from osm_bypass.language import ql
from osm_bypass.engine.areas import without_areas
from osm_bypass.engine.context import NO_WAYNODE_IDS, Ctx
from osm_bypass.engine.elements import Derived, fkey, ftype, is_anonymous_node
from osm_bypass.language.ql import Unsupported

_BULK_PARENTS = 300              # from this many uncached nodes on, scan ways by cell instead
_CELL_SHIFT = 16                 # grid cells of 2**16 Mercator units (~350 m at 56°N)
_PARENT_CACHE_LIMIT = 500_000    # cached nodes before the cache is dropped (one < on a country's nodes: 466 MB)


class RecursionMixin:
    """Engine methods for recursion."""

    # ---- members and parents of one element
    def _nodes_of(self, way, ctx: Ctx) -> list:
        if not self.has_waynode_ids:
            raise Unsupported("way-node IDs", "Recursing from ways to their nodes needs way-node IDs. "
                              + NO_WAYNODE_IDS)
        return list(way.nodes)

    def _members(self, rel):
        return list(rel.members)

    def _parents(self, f):
        if f.is_node and f.id == 0:
            return []
        return list(f.parents)

    # ---- parents of many elements
    def _parents_union(self, feats) -> dict:
        """All parents (ways and relations) of the given elements, keyed."""
        out: dict = {}
        nodes = []
        for f in feats:
            if not f.is_node:
                out.update((fkey(p), p) for p in self._parents(f))
            elif f.id:
                nodes.append(f)
        todo = self._cached_node_parents(nodes, out)
        if len(todo) < _BULK_PARENTS:
            for f in todo:
                out.update((fkey(p), p) for p in f.parents)
        else:
            for f in todo:
                self._add_relation_parents(f, out)
            self._node_ways_by_cell(todo, out)
        return out

    def _cached_node_parents(self, nodes, out: dict) -> list:
        """Adds the parents of nodes already in the cache; returns the others."""
        todo = []
        for f in nodes:
            ways = self._parent_ways.get(f.id)
            if ways is None:
                todo.append(f)
            else:
                out.update((fkey(p), p) for p in ways)
                self._add_relation_parents(f, out)       # the cache holds ways only
        return todo

    @staticmethod
    def _add_relation_parents(node, out: dict):
        """A node's relations come from its own relation table (untagged way nodes have none)."""
        if not is_anonymous_node(node):
            out.update((fkey(p), p) for p in node.parents.relations)

    def _node_ways_by_cell(self, nodes, out: dict):
        """The ways through `nodes`: scan the ways meeting each small cell of nodes once, match node IDs.
        Complete per node (every way through a node meets the node's cell box), so it is cached."""
        cache = self._parent_ways
        if len(cache) > _PARENT_CACHE_LIMIT:
            cache.clear()
        fresh = {f.id: [] for f in nodes}      # only the nodes looked up now; cached once the scan is complete
        cells: dict = {}
        for f in nodes:
            cells.setdefault((f.x >> _CELL_SHIFT, f.y >> _CELL_SHIFT), []).append(f)
        seen: set = set()
        for group in cells.values():
            box = Box(min(f.x for f in group), min(f.y for f in group), max(f.x for f in group), max(f.y for f in group))
            for wy in self._scan(self.w("wa")(box)):
                # "wa" also yields relations that are areas, and a relation can have a way's ID: keyed by ID alone,
                # one met first hid the way (way 13774198 by relation 13774198 on the planet, in GeoDesk's order
                # of the moment, so counts changed between runs;)
                if wy.is_way and wy.id not in seen:
                    seen.add(wy.id)
                    if self._record_way(wy, fresh):
                        out[fkey(wy)] = wy
        cache.update(fresh)                    # not before: a stopped scan would leave its lists incomplete

    @staticmethod
    def _record_way(wy, fresh: dict) -> bool:
        """Adds the way to the parent lists of its nodes that are being looked up."""
        hit = False
        for n in wy.nodes:
            ways = fresh.get(n.id) if n.id else None
            if ways is not None and (not ways or ways[-1] is not wy):
                ways.append(wy)
                hit = True
        return hit

    # ---- recurse filters (r) (w) (bn) (bw) (br)
    def _relfilter(self, r: ql.RelFilter, allowed: set, ctx: Ctx) -> dict:
        src = [f for f in without_areas(ctx.get(r.set)).values() if not isinstance(f, Derived)]
        found: list = []
        positions = r.positions
        if r.kind == "w":
            for f in src:
                self._step()
                if f.is_way:
                    found += _pick_positions(self._nodes_of(f, ctx), positions)
        elif r.kind == "r":
            for f in src:
                if f.is_relation:
                    self._note_partial_relation(f, ctx)
                    found += [m for m in self._members(f) if r.role is None or m.role == r.role]
        elif r.kind == "bn":
            nodes = [f for f in src if f.is_node]
            found = list(self._parents_union(nodes).values())
            ids = {f.id for f in nodes}
            if r.positions:                    # way(bn:2): ways with one of these nodes at that position
                found = self._passing(found, lambda p: not p.is_way or _ids_at(self._nodes_of(p, ctx), positions, ids))
            if r.role is not None:             # rel(bn:"via"): relations with one of these nodes in that role
                found = [p for p in found if not p.is_relation or _has_member(self._members(p), "node", ids, r.role)]
        else:                                  # bw, br: the relations a way or relation is a member of
            want_way = r.kind == "bw"
            members = [f for f in src if (f.is_way if want_way else f.is_relation)]
            for f in members:
                found += [p for p in self._parents(f) if p.is_relation]
            if r.role is not None:
                ids = {f.id for f in members}
                kind = "way" if want_way else "relation"
                found = [p for p in found if _has_member(self._members(p), kind, ids, r.role)]
        return {fkey(f): f for f in found if ftype(f) in allowed}

    # ---- > >> < <<
    def _recurse(self, st: ql.Recurse, ctx: Ctx) -> dict:
        src = without_areas(ctx.get(st.input))
        if st.op in (">", ">>"):
            return self._recurse_down(src, st.op == ">>", ctx)
        return self._recurse_up(src, st.op == "<<")

    def _recurse_down(self, src: dict, deep: bool, ctx: Ctx) -> dict:
        out: dict = {}
        seen_rel: set = set()
        if deep:                               # >> keeps the input relations (not the nodes or ways)
            for f in src.values():
                if not isinstance(f, Derived) and f.is_relation:
                    out[fkey(f)] = f
                    seen_rel.add(f.id)
        stack = list(src.values())
        while stack:
            self._tick()
            f = stack.pop()
            if isinstance(f, Derived):
                continue
            if f.is_way:
                out.update((fkey(n), n) for n in self._nodes_of(f, ctx))
            elif f.is_relation:
                self._note_partial_relation(f, ctx)
                for m in self._members(f):
                    if not m.is_relation:
                        out[fkey(m)] = m
                        if m.is_way:
                            stack.append(m)
                    elif deep and m.id not in seen_rel:
                        seen_rel.add(m.id)
                        out[fkey(m)] = m
                        stack.append(m)
        return out

    def _recurse_up(self, src: dict, deep: bool) -> dict:
        out: dict = {}
        seen = set(src.keys())
        frontier = list(src.values())
        while frontier:
            nxt = []
            climb = [f for f in frontier if not isinstance(f, Derived) and (deep or not f.is_relation)]
            for k, p in self._parents_union(climb).items():
                if k not in out:
                    out[k] = p
                    if deep and k not in seen:
                        seen.add(k)
                        nxt.append(p)
            if not deep:                       # `<` also adds the relations of the ways it found
                for way in [p for p in out.values() if p.is_way]:
                    out.update((fkey(r), r) for r in self._parents(way) if r.is_relation)
            frontier = nxt
        return out

    # ---- way_cnt, way_link, pivot
    def _waycount(self, wc: ql.WayCount, allowed: set, ctx: Ctx) -> dict:
        """`(way_cnt.s:lo-hi)`: nodes in that many ways of s; `(way_link.s:…)`: met by that many segments."""
        if "node" not in allowed:
            return {}
        counts: dict = {}
        nodes_by_key: dict = {}
        for f in ctx.get(wc.set).values():
            if isinstance(f, Derived) or not f.is_way:
                continue
            nodes = self._nodes_of(f, ctx)
            if wc.kind == "way_cnt":
                for k, n in {fkey(n): n for n in nodes}.items():
                    counts[k] = counts.get(k, 0) + 1
                    nodes_by_key[k] = n
            else:
                last = len(nodes) - 1
                for i, n in enumerate(nodes):
                    k = fkey(n)
                    counts[k] = counts.get(k, 0) + (i > 0) + (i < last)
                    nodes_by_key[k] = n
        return {k: nodes_by_key[k] for k, c in counts.items() if c >= wc.lo and (wc.hi is None or c <= wc.hi)}

    def _pivot(self, p: ql.Pivot, allowed: set, ctx: Ctx) -> dict:
        """`(pivot.s)`: the element an area was made from (area keys hold that way or relation)."""
        return {fkey(f): f for f in ctx.get(p.set).values() if not isinstance(f, Derived) and ftype(f) in allowed}


def _has_member(members, kind: str, ids: set, role: str) -> bool:
    """has_a_child_with_id_and_role (abstract_processing.h): a member of that type, ID and role."""
    is_kind = {"node": "is_node", "way": "is_way", "relation": "is_relation"}[kind]
    return any(m.role == role and m.id in ids and getattr(m, is_kind) for m in members)


def _ids_at(nodes: list, positions, ids: set) -> bool:
    """has_a_child_with_id with positions (abstract_processing.h): one of `ids` at one of the positions."""
    return any(n.id in ids for n in _pick_positions(nodes, positions))


def _pick_positions(nodes: list, positions) -> list:
    """`(w.x:2-4)`: the way's nodes at 1-based positions; negative positions count from the end."""
    if not positions:
        return nodes
    n = len(nodes)
    picked = set()
    for a, b in positions:
        a, b = (a if a > 0 else n + a + 1), (b if b > 0 else n + b + 1)
        picked.update(range(max(a, 1), min(b, n) + 1))     # only positions the way has: (w:1-1000000) is cheap
    return [x for i, x in enumerate(nodes, 1) if i in picked]