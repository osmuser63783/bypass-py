# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""`query; out count;` and `query; make x n=count(…);` from GeoDesk's own counts, without building the set.

GeoDesk counts a query in C++ on several threads (Great Britain's 18 million buildings in 0.06 s), while
building the set costs microseconds per element in Python. The shortcut applies when GeoDesk's query is the
whole of the statement's work:
- a plain query (node, way, relation, nwr, nw, nr, wr): no input sets, IDs, recursion, pivot, way-count or
  `if:` filters, no `around`, and tag filters that are all exact in GOQL and need a tag (untagged nodes
  aren't GeoDesk features);
- every spatial filter has an edge band (spatial._edge_band): the few elements near an edge get the
  engine's exact tests, and the counts are corrected by them;
- a complete GOL (partial ones need the per-tile scan, partial.py);
- the set isn't read again before something else replaces it.
Otherwise the statements run as usual.
"""

from __future__ import annotations

import dataclasses

from osm_bypass.engine import expr as ex
from osm_bypass.language import ql
from osm_bypass.engine.context import Ctx
from osm_bypass.engine.elements import TYPESET, fkey, ftype
from osm_bypass.output.output import count_element
from osm_bypass.engine.query import _Filters
from osm_bypass.engine.tagfilter import accepts_untagged

_COUNTABLE = ("node", "way", "relation", "nwr", "nw", "nr", "wr")
_PLURAL = {"node": "nodes", "way": "ways", "relation": "relations"}     # GeoDesk's subsets by type


class CountMixin:
    """Engine methods for counting a query without building its set."""

    def _count_pair(self, statements, i: int, ctx: Ctx) -> bool:
        """If statements[i] is a query whose set the next statement only counts, and nothing later reads it,
        run the pair from GeoDesk's counts and say so (True); else leave both to run. Counting is
        `out count`, or a `make` whose assignments read the set only through count(…): counts per area are
        written `foreach.areas { nwr[…](area._); make stat n=count(nwr); out; }` (planet: buildings in each
        of 54 African countries, 457 s profiled, building the sets)."""
        q = statements[i]
        if not isinstance(q, ql.Query) or i + 1 >= len(statements):
            return False
        o = statements[i + 1]
        is_out = isinstance(o, ql.Out) and o.verbosity == "count" and o.set == q.into
        is_make = (isinstance(o, ql.Make) and o.kind == "make" and o.input == q.into
                   and ex.counts_only(o.assigns, q.into))
        if not (is_out or is_make):
            return False
        if (is_out or o.into != q.into) and self._read_after(statements, i, q.into):
            return False
        counts = self._count_only(q, ctx)
        if counts is None:
            return False
        ctx.sets[q.into] = {}
        if is_out:
            ctx.elements.append(count_element(counts, o, ctx))
        else:
            self.check()
            made: dict = {}
            self._derive(o, None, ex.CountedGroup(counts), {}, ctx, made)
            ctx.sets[o.into] = made
        return True

    def _read_after(self, statements, i: int, name: str) -> bool:
        """Might set `name` be read after the pair at statements[i:i+2], here or after the blocks around it
        (Engine._frames)? In a loop, the body's earlier statements run again first. foreach and for empty their
        variable when they end; complete reads its input after each round and replaces its own set at the end. An outer loop's whole body counts as read
        (it holds this pair), so a nested loop keeps the slow path."""
        use = first_use(statements[i + 2:], name)
        if use:
            return use == "read"
        inner = True
        for following, block in reversed(self._frames):
            if isinstance(block, _LOOPS):
                again = statements[:i] if inner else [block]
                if any(_mentions(st, name) for st in again):
                    return True
                if isinstance(block, ql.Complete) and name == block.input:
                    return True                # complete reads its input after each round
                if name == (block.var if isinstance(block, (ql.Foreach, ql.For)) else block.into):
                    return False
            use = first_use(following, name)
            if use:
                return use == "read"
            inner = False
        return False

    def _count_only(self, q: ql.Query, ctx: Ctx) -> dict | None:
        """Counts by type of the query's result, or None when the query needs the engine's own steps."""
        if q.types not in _COUNTABLE or q.inputs or self.coverage is not None:
            return None
        flt = _Filters.of(q, ctx)
        if (not flt.strong_enough(q) or flt.ids or flt.rels or flt.recursions or flt.pivots or flt.way_counts
                or flt.ifs or accepts_untagged(flt.tags) or any(isinstance(x, ql.Around) for x in flt.spatial)):
            return None
        conds, keys, py_tags = self._split_tag_filters(flt.tags, global_keys=self.global_keys)
        if py_tags:
            return None
        geoms = [self._geometry(x, ctx) for x in flt.spatial]
        self._note_search_region(q, flt, geoms, ctx)    # a region past the library's: the note and its remark
        types = TYPESET[q.types]
        if any(g.is_empty for g in geoms):
            return {t: 0 for t in types}
        bands = [self._count_band(self._edge_band(x, g, ctx)) for x, g in zip(flt.spatial, geoms)]
        if any(b is None for b in bands):
            return None
        base, _ = self._spatial_base(q.types, conds, keys, geoms)
        # relations always get the exact test (_narrow), so they're counted from it; nodes and ways only
        # near an edge, so their counts are GeoDesk's, corrected
        counts = {t: 0 if t == "relation" else getattr(base, _PLURAL[t]).count for t in types}
        check = {fkey(f): f for f in self._scan(base.relations)} if "relation" in types else {}
        for b in bands:
            for f in self._scan(base.intersecting(b)):
                if ftype(f) in types and not f.is_relation:
                    check[fkey(f)] = f
        kept = {fkey(f) for f in self._narrow(list(check.values()), flt.spatial, geoms, ctx)}
        for k in check:
            if k[0] == "relation":
                counts["relation"] += k in kept
            elif k not in kept:
                counts[k[0]] -= 1
        return counts


_LOOPS = (ql.Foreach, ql.For, ql.Complete)


def first_use(statements, name: str) -> str | None:
    """"read" if a statement might read set `name` before another one replaces it, "replaced" if one replaces
    it first, else None. Conservative: any mention of the name (other than as a target) counts as a read, and
    block statements never count as replacing it."""
    for st in statements:
        if _mentions(st, name):
            return "read"
        if getattr(st, "into", None) == name and isinstance(st, (ql.Query, ql.Union, ql.Recurse, ql.Copy)):
            return "replaced"
    return None


def _mentions(obj, name: str) -> bool:
    """Whether a statement (or part of one) might read set `name`: a mention of the name, or an `if`, whose
    condition's aggregates (`count(nodes)`) read `_` without naming it."""
    if isinstance(obj, str):
        return obj == name
    if isinstance(obj, ql.If) and name == "_":
        return True
    if isinstance(obj, (list, tuple)):
        return any(_mentions(x, name) for x in obj)
    if dataclasses.is_dataclass(obj):
        return any(_mentions(getattr(obj, f.name), name) for f in dataclasses.fields(obj) if f.name != "into")
    return False
