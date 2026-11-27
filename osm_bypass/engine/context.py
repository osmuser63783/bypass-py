# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""The state of one query run: named sets, output, notes, and the counters Overpass keeps."""

from __future__ import annotations

from dataclasses import dataclass, field

from osm_bypass.language import ql
from osm_bypass.engine.elements import eval_element


@dataclass
class Ctx:
    """Sets by name, the output elements, notes, and per-run caches and counters."""
    sets: dict = field(default_factory=dict)
    bbox: ql.Bbox | None = None
    elements: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    outside: list = field(default_factory=list)   # the notes on data this library doesn't hold (note_outside)
    remark: str | None = None     # a runtime error Overpass reports and then goes on ("Filters too weak")
    val: str = ""
    n_derived: int = 0
    derived_ids: int = 0
    used_areas: bool = False      # Overpass prints "areas" in counts once area data is involved
    head_areas: bool | None = None  # the header's areas timestamp: Overpass's rule, from the query (ql.uses_areas)
    forvals: dict = field(default_factory=dict)
    outlines: dict = field(default_factory=dict)       # element key -> its outline for spatial tests (spatial._outline)
    storage_index: dict = field(default_factory=dict)  # element key -> Overpass's storage index (engine._ovidx)
    incomplete: dict = field(default_factory=dict)
    partial_rels: dict = field(default_factory=dict)   # relation id -> bounds, beyond a partial load
    order: object = None          # the engine's storage order for a set's items (Overpass's set order)
    _ordered: dict = field(default_factory=dict)       # (set name, ordered) -> (its dict, size, its elements)
    setcalls: dict = field(default_factory=dict)       # memo of `set.f(…)` results (expr.evaluate)
    pool_index: dict = field(default_factory=dict)     # id(set) -> spatial index of an input set (query._pool_near)
    area_prefilter: dict = field(default_factory=dict) # id(filter) -> (set, size, geometry) (spatial._area_set_geometry)

    def resolver(self):
        """A named set's elements in Overpass's order, for set functions (`a.gcat()` concatenates in it). With
        `ordered=False`, in the set's own order, for the functions whose answer doesn't depend on it (min, max,
        count, set, u): the storage order reads every member's geometry, which on a big set costs more than the
        function."""
        def r(name, ordered=True):
            items = self.get(name)
            cached = self._ordered.get((name, ordered))
            if cached is None or cached[0] is not items or cached[1] != len(items):
                pairs = self.order(items) if ordered and self.order is not None else items.items()
                cached = self._ordered[(name, ordered)] = (items, len(items), [eval_element(k, f) for k, f in pairs])
            return cached[2], self.forvals.get(name, self.val if name == "_" else "")
        r.memo = self.setcalls
        r.exists = lambda name: name in self.sets
        return r

    def note_outside(self, note: str):
        """A note that part of what the query asks for isn't in this library (a region's or a partial load's
        edge, a relation cut by it): an empty answer then gets a remark on the HTTP API (engine.run_full)."""
        if note not in self.notes:
            self.notes.append(note)
        if note not in self.outside:
            self.outside.append(note)

    def get(self, name: str) -> dict:
        return self.sets.get(name, {})


# Both main sources have way-node IDs (Geofabrik regions built with -w; Open Planet Data's planet GOL, and its
# bundle since the release of 10 November 2026), so only older or custom libraries lack them. Every guard says so.
NO_WAYNODE_IDS = ("This library has no way-node IDs (older data). Reload it in Map data, or rebuild the GOL with "
                  "`gol build -w`.")
