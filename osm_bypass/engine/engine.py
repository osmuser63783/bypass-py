# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""The query engine: runs parsed Overpass QL against a GeoDesk GOL.

`Engine` is composed of one mixin per concern (each in its own module): query statements, spatial
filters, recursion, areas, partial GOLs, output and `local`. This module holds the statement loop,
the block statements (`if`, `complete`, `foreach`, `for`), unions and `make`/`convert`.
"""

from __future__ import annotations

import json
import math
import threading
import time
import weakref

import orjson
from geodesk import Features

from osm_bypass.engine import expr as ex
from osm_bypass.language import limits, ql, userregex
from osm_bypass.engine import memory
from osm_bypass.engine.areas import AreasMixin
from osm_bypass.engine.bounded import BoundedCache
from osm_bypass.engine.context import Ctx
from osm_bypass.engine.elements import COPYRIGHT, GEOMETRY_CACHE, Derived, eval_element, fkey
from osm_bypass.engine.fastcount import CountMixin
from osm_bypass.engine.localize import LocalizeMixin
from osm_bypass.output.output import OutputMixin, strip_private_fields
from osm_bypass.geo.overpass_index import calc_index, quadtile
from osm_bypass.engine.partial import PartialGolMixin
from osm_bypass.engine.query import QueryMixin
from osm_bypass.language.ql import QLError
from osm_bypass.engine.recursion import RecursionMixin
from osm_bypass.engine.spatial import SpatialMixin
from osm_bypass.output.stream import FORMATS, AnswerStream, Elements
from osm_bypass.output import render
from osm_bypass.engine.tagfilter import DEFAULT_INDEXED_KEYS

__version__ = "0.0.1"

DEFAULT_TIMEOUT = 180.0                 # seconds, as on overpass-api.de
_TIMEOUT_CHECK_EVERY = 20_000           # _tick() calls between clock reads
# What one query may add to the process's memory, by default (bypass serve --max-memory): half the machine's RAM.
# A safety net against a runaway query, measured (memory.footprint), not Overpass's [maxsize:] estimate.
DEFAULT_MEMORY_SHARE = 0.5
# check() runs before every statement: in a big foreach that is often, and on Linux the footprint is a file to read
_MEMORY_CHECK_EVERY = 0.05             # seconds between footprint reads
_LONGEST_ALARM = 30 * 86400             # seconds: a longer [timeout:] arms no timer (_arm)
# entries the engine's caches hold before they empty (bounded.BoundedCache): a server runs for weeks
_ISIN_CACHE = 20_000                    # is_in points (200,000 held about 1.2 GB)
_RINGS_CACHE = 500_000                  # relations whose rings were checked (about 50 MB at most)
_WAY_RANGES_CACHE = 1_000               # out geom(bbox) boxes: one per distinct box, and a server meets many
_AREA_GEOMETRIES = 16                   # area sets' unions and strips (Highland's: tens of MB)
_TYPE_ORDER = {"node": 0, "way": 1, "relation": 2, "area": 3, "derived": 4}
# Overpass's statement names (each statement's get_name()), which its runtime errors quote
_STATEMENT_NAMES = {ql.Query: "query", ql.Union: "union", ql.Recurse: "recurse", ql.Copy: "item",
                    ql.Foreach: "foreach", ql.For: "for", ql.If: "if", ql.Complete: "complete",
                    ql.IsIn: "coord-query", ql.MapToArea: "map-to-area", ql.Out: "print",
                    ql.Localize: "localize"}


class QueryStopped(QLError):
    """The query was stopped by Engine.stop() (the page's Stop button)."""


class _Plain:
    """A query without Turbo shortcuts (same shape as turbo.Expansion)."""

    def __init__(self, text: str, notes: list):
        self.text, self.notes = text, notes


def _geodesk_version() -> str:
    try:
        from importlib.metadata import version
        return version("geodesk")
    except Exception:
        return "?"


class Engine(AreasMixin, SpatialMixin, RecursionMixin, PartialGolMixin, QueryMixin, OutputMixin, LocalizeMixin,
             CountMixin):
    def __init__(self, gol_path: str, library: str | None = None):
        """`library`: the library's own path when `gol_path` is a link to it (library.open_engine), for its .json."""
        self.path = gol_path
        try:
            self.w = Features(gol_path)
        except RuntimeError as e:              # GeoDesk's "Invalid store": not a GOL, or a damaged one
            raise QLError(f"{library or gol_path} isn't a library GeoDesk can open ({e}): "
                          "not a .gol file, or a damaged one.") from None
        self.indexed = frozenset(getattr(self.w, "indexed_keys", None) or DEFAULT_INDEXED_KEYS)
        self.global_keys = frozenset(self.w.strings)  # GOQL's [!k] and [k!=v] are right only for these keys
        self.has_waynode_ids = self._probe_waynode_ids()
        self.coverage = self._coverage(library or gol_path)
        self._way_ranges_cache = BoundedCache(_WAY_RANGES_CACHE)    # bbox -> Overpass's index ranges (out geom(bbox))
        self._rings: dict = {}                 # way id or ("rel", id) -> is_in's ring test(s), or None (areas.py)
        self._rings_edges = 0                  # their edges, bounded by areas._RINGS_EDGE_LIMIT
        self._isin_cache = BoundedCache(_ISIN_CACHE)         # (x, y) -> is_in result for that point
        self._rings_cache = BoundedCache(_RINGS_CACHE)       # relation id -> do its member ways close (areas.py)
        self._area_geometries = BoundedCache(_AREA_GEOMETRIES)    # (kind, area set) -> union, prepared, strip (spatial._kept)
        self._parent_ways: dict = {}           # node id -> ways through it (bulk parent lookups)
        self._frames: list = []                # (statements after a block, the block) while it runs
        self._deadline, self._timeout, self._ticks = float("inf"), DEFAULT_TIMEOUT, 0
        self._started = 0.0                    # when the running query's clock started
        self._current = None                   # the statement running now (innermost), for runtime errors
        self._stop = False                  # set from another thread by stop(); checked in _tick()
        ram = memory.physical_memory()
        self.max_memory: int | None = int(ram * DEFAULT_MEMORY_SHARE) if ram else None   # bytes one query may add
        self._memory_start: int | None = None  # the process's footprint when the running query started
        self._memory_checked = 0.0             # when check() last read the footprint
        self._late = False                     # set by _alarm at the deadline, for loops that rarely tick
        self._alarm: threading.Timer | None = None
        self.ignore_timeout = False            # `bypass serve --ignore-timeouts`: [timeout:] doesn't stop a query
        self.meta_as_body = False              # `bypass serve --meta-as-body`: `out meta` answered as `out body`
        self.timeout_hint: str | None = None   # a sentence after the timeout remark (the local server's, server.py)
        self.remark_outside = False            # an empty answer about data this library lacks gets a remark (server.py)
        self.last_outside: list = []           # the last run's notes on data this library doesn't hold
        self.last_remark: str | None = None    # the last run's remark Overpass prints and goes on after
        self.cancel_event = None            # a threading.Event: set, the running query stops (a cancelled call)
        self._asked_given = False
        self._geocoder = None
        self.data_time: str | None = None      # the OSM data's time (e.g. 2026-11-09T21:22:17Z), set by whoever
                                               # opened the GOL from `gol info`; Overpass's timestamp_osm_base

    def _probe_waynode_ids(self) -> bool:
        """Without -w, untagged way nodes have ID 0 (tagged ones keep theirs)."""
        seen = False
        for way in self._first_ways(50):
            for n in way.nodes:
                if n.id == 0:
                    return False
                seen = True
        return seen

    # -------------------------------------------------- public API

    def expand(self, text: str, bbox=None, center=None, now=None):
        """Expand Overpass Turbo shortcuts ({{bbox}}, {{geocodeArea:…}}, …); see turbo.py."""
        if "{{" not in text:
            return _Plain(text, [])
        from osm_bypass.language import turbo
        if self._geocoder is None:
            self._geocoder = turbo.Geocoder(self)
        return turbo.expand(text, bbox=bbox, center=center, now=now, geocoder=self._geocoder)

    def run(self, text: str, bbox=None, center=None, now=None) -> dict:
        """Run a query and return Overpass-shaped JSON (as a dict), whatever [out:] says.
        bbox=(s, w, n, e) and center=(lat, lon) stand in for Turbo's map view."""
        self._stop = False
        x = self.expand(text, bbox, center, now)
        with ql.deep_enough():
            return strip_private_fields(self._remarked(self._run(ql.parse(x.text, self.meta_as_body), x.notes)))

    def run_text(self, text: str, bbox=None, center=None, now=None, default_format: str = "json") -> tuple[str, str]:
        """Run a query and render it in the requested [out:json|xml|csv|popup] format.
        `default_format` applies when the query has no [out:] setting (Overpass itself uses xml)."""
        r = self.run_full(text, bbox, center, now, default_format)
        return r["content_type"], r["body"]

    def run_full(self, text: str, bbox=None, center=None, now=None, default_format: str = "json",
                 stream=None) -> dict:
        """Run a query once; return the rendered body plus the JSON-shaped result (for maps),
        the query after Turbo expansion, and the notes.

        `stream`: where a big JSON, XML or CSV answer is written as it's made (stream.py: begin(content_type),
        write(bytes)). If it was, the result has "streamed": True, "body" None, "bytes" and "count", and
        "result" without its elements; a small answer is returned as without it. An error after the stream began ends the answer with Overpass's remark; the error
        is raised with `streamed` set."""
        with ql.deep_enough():            # Overpass's 1023 nesting levels: a few Python frames each
            return self._run_full(text, bbox, center, now, default_format, stream)

    def _run_full(self, text, bbox, center, now, default_format, stream) -> dict:
        self._stop = False
        x = self.expand(text, bbox, center, now)
        prog = ql.parse(x.text, self.meta_as_body)
        fmt = prog.settings.get("out", default_format)
        out = None
        if stream is not None and fmt in FORMATS:
            out = AnswerStream(stream, fmt, prog.settings, header={}, pause=self._pause)
            if fmt == "csv":
                render.csv_head(prog.settings["csv"])        # its check (metadata fields), before running
        try:
            res = self._run(prog, x.notes, out)
        except ql.RuntimeQLError as e:          # the output so far with Overpass's remark, for the HTTP API
            if out is not None and out.started:
                out.finish(e.result["elements"], e.overpass, e.result.get("bypass"))
                e.answer, e.streamed = {"content_type": FORMATS[fmt], "body": None, "streamed": True}, True
                raise
            e.answer = dict(zip(("content_type", "body"),
                                _rendered(fmt, _with_remark(e.result, e.overpass), prog.settings)))
            raise
        except Exception as e:
            if out is not None and out.started and not isinstance(e, QueryStopped):
                msg = (f"static error: {e}" if isinstance(e, ql.Unsupported) else str(e) if isinstance(e, QLError)
                       else f"runtime error: {type(e).__name__}: {e}")
                try:
                    out.finish(out.buffer, msg, None)
                except (OSError, QLError):
                    pass
                e.streamed = True
            raise
        if out is not None and out.started:
            remark = self.last_remark
            if self.remark_outside and self.last_outside and out.empty and _empty(res):
                remark = _OUTSIDE_REMARK + " ".join(self.last_outside)
            out.finish(res["elements"], remark, res.get("bypass"))
            res["elements"] = []
            return {"content_type": FORMATS[fmt], "body": None, "streamed": True, "bytes": out.bytes,
                    "count": out.count, "format": fmt, "result": res, "query": x.text,
                    "notes": res.get("bypass", {}).get("notes", [])}
        res["elements"] = list(res["elements"])          # a plain list again (stream.Elements)
        res = self._remarked(res)
        ctype, body = _rendered(fmt, res, prog.settings)
        res = strip_private_fields(res)
        return {"content_type": ctype, "body": body, "format": fmt, "result": res, "query": x.text,
                "notes": res.get("bypass", {}).get("notes", [])}

    def _remarked(self, res: dict) -> dict:
        """The answer with its run's remark, as Overpass prints it after the elements: for an empty answer
        about data this library lacks, that (remark_outside); else Overpass's own, such as "Filters too weak"."""
        if self.remark_outside and self.last_outside and _empty(res):
            return _with_remark(res, _OUTSIDE_REMARK + " ".join(self.last_outside))
        if self.last_remark:
            return _with_remark(res, self.last_remark)
        return res

    def _pause(self, seconds: float):
        """Time spent writing a streamed answer doesn't count against the query's [timeout:] (stream.py)."""
        self._deadline += seconds

    # -------------------------------------------------- running a program

    def _run(self, prog, notes=(), out: AnswerStream | None = None) -> dict:
        GEOMETRY_CACHE.clear()
        self._start_clock(prog.settings.get("timeout"))
        # [maxsize:] isn't enforced (ql.parse refuses invalid values, as Overpass): on a shared server it reserves
        # memory; here it would only refuse queries Bypass can answer
        ctx = Ctx(bbox=prog.settings.get("bbox"))
        # the header's areas timestamp as Overpass decides it, before running (a streamed answer's header is
        # written before the query ends); what ran would miss map_to_area and area statements in loops that
        # don't run
        ctx.head_areas = ql.uses_areas(prog.statements)
        if out is not None:
            ctx.elements = out.buffer = Elements(out)
            out.header.update(self._head(ctx))
        ctx.order = lambda items: self._storage_order(items, ctx)
        ctx.notes.extend(notes)
        try:
            self._exec_all(prog.statements, ctx)
        except ql.RuntimeQLError as e:
            e.result = self._answer(ctx)                     # what was printed before it, as Overpass keeps
            raise
        return self._answer(ctx)

    def _answer(self, ctx: Ctx) -> dict:
        """The Overpass-shaped result of what the query has printed."""
        return {**self._head(ctx), "elements": ctx.elements, "bypass": self._run_info(ctx)}

    def _head(self, ctx: Ctx, areas: bool | None = None) -> dict:
        return {"version": 0.6, "generator": f"osm-bypass {__version__} (geodesk {_geodesk_version()})",
                "osm3s": self._osm3s(ctx, areas)}

    def _osm3s(self, ctx: Ctx, areas: bool | None = None) -> dict:
        """Overpass's osm3s block (output_json.cc): the data's time, the areas' time when the query used areas
        (built here from the same data, so the same time), then the copyright. Without a known time both are
        left out rather than made up. `areas`: whether it does, when known before the run (ql.uses_areas)."""
        out = {}
        if self.data_time:
            out["timestamp_osm_base"] = self.data_time
            if areas if areas is not None else ctx.head_areas if ctx.head_areas is not None else ctx.used_areas:
                out["timestamp_areas_base"] = self.data_time
        out["copyright"] = COPYRIGHT
        return out

    def _start_clock(self, timeout):
        # ql.parse refused an invalid [timeout:] already, with Overpass's static error
        asked = float(limits.number_with_suffix(timeout)) if timeout is not None else DEFAULT_TIMEOUT
        self._asked, self._asked_given = asked, timeout is not None
        self._timeout = math.inf if self.ignore_timeout else asked
        self._started = time.monotonic()
        self._deadline, self._ticks = self._started + self._timeout, 0
        self._arm(self._timeout)
        self._memory_start = memory.footprint() if self.max_memory else None
        self._memory_checked = 0.0
        userregex.bind(self.check, self._remaining)   # a long regex match checks the clock and Stop too

    def _remaining(self) -> float:
        """Seconds until the query's deadline (inf with --ignore-timeouts)."""
        return self._deadline - time.monotonic()

    def stop(self):
        """Stop the running query at its next check (from another thread): it raises QueryStopped."""
        self._stop = True

    def stopped(self) -> bool:
        """Has stop() been called, or the call's cancel_event been set?"""
        return self._stop or (self.cancel_event is not None and self.cancel_event.is_set())

    def _tick(self):
        """Cooperative [timeout:] and stop check, cheap enough for hot loops."""
        self._ticks += 1
        if self._ticks >= _TIMEOUT_CHECK_EVERY:
            self.check()

    def _step(self):
        """_tick, and the deadline's timer (_arm): for loops whose steps can each take long (a way's storage
        index, an exact spatial test, a slow regex), where 20,000 ticks could be many seconds."""
        self._tick()
        if self._late:
            self.check()

    def _passing(self, cand, keep) -> list:
        """The candidates `keep` accepts, the clock read as they're tested (_step)."""
        step, out = self._step, []
        for f in cand:
            step()
            if keep(f):
                out.append(f)
        return out

    def _arm(self, seconds: float):
        """Set `_late` after `seconds`, for loops that can't count on _tick: on the planet GeoDesk can scan for
        seconds before it yields a feature (partial._scan), so a count of ticks let such scans run minutes past
        [timeout:]."""
        if self._alarm is not None:
            self._alarm.cancel()
        self._late, self._alarm = False, None
        if seconds < _LONGEST_ALARM:          # past that, a timer thread can't wait (time_t); the ticks still check
            # a weak reference: a timer still waiting after the query kept the engine, and so the library's store
            # and its lock, alive until its deadline (an in-place update said "Store locked" after the server closed it)
            ref = weakref.ref(self)
            self._alarm = threading.Timer(max(0.0, seconds), lambda: setattr(ref(), "_late", True) if ref() else None)
            self._alarm.daemon = True
            self._alarm.start()

    def check(self):
        """The [timeout:] and stop check of _tick, now."""
        self._ticks = 0
        if self.stopped():
            raise QueryStopped("Stopped.")
        now = time.monotonic()
        if now > self._deadline:
            raise self._timed_out()
        if self._late:                         # the deadline moved on (time spent writing doesn't count)
            self._arm(self._deadline - now)
        if self._memory_start is not None and now - self._memory_checked >= _MEMORY_CHECK_EVERY:
            self._memory_checked = now
            used = (memory.footprint() or 0) - self._memory_start
            if used > self.max_memory:
                raise self._out_of_memory(used)

    def _out_of_memory(self, used: int) -> ql.RuntimeQLError:
        """Overpass's words for a query its resource manager stops (dispatch/web_query.cc), with what it added."""
        mb = used // (1024 * 1024)
        return ql.RuntimeQLError(f"runtime error: Query ran out of memory{self._where()}. It would need at least "
                                 f"{mb} MB of RAM to continue.")

    def _timed_out(self) -> ql.RuntimeQLError:
        """The timeout, naming the statement and line it stopped in. The remark for the HTTP API is Overpass's
        sentence (dispatch/web_query.cc), with the seconds it ran; the message also names the limit that
        applied."""
        where = self._where()
        ran = max(1, round(time.monotonic() - self._started))
        overpass = f"runtime error: Query timed out{where} after {ran} seconds."
        hint = f" {self.timeout_hint}" if self.timeout_hint else ""
        overpass += hint                       # after "seconds.": QuickOSM then shows the remark, not its own text
        setting = (f"the query's [timeout:{self._asked:g}]" if self._asked_given
                   else f"Overpass's default [timeout:], {DEFAULT_TIMEOUT:g} s")
        return ql.RuntimeQLError(f"runtime error: Query timed out{where} after {self._timeout:g} seconds "
                                 f"({setting}).{hint}", overpass)

    def _where(self) -> str:
        """` in "query" at line 3`: the running statement as Overpass names it. Overpass may name a part of
        it instead (a filter such as "around"), since it checks the clock inside them."""
        st = self._current
        if st is None:
            return ""
        if isinstance(st, ql.Make):
            name = st.kind                                    # make | convert
        elif isinstance(st, ql.Union) and any(sign == "-" for sign, _ in st.items):
            name = "difference"
        else:
            name = _STATEMENT_NAMES.get(type(st), "query")
        return f' in "{name}" at line {getattr(st, "line", 1)}'

    def _run_info(self, ctx: Ctx) -> dict:
        """The `bypass` block of a result: GOL revision and notes."""
        info = {"gol_revision": getattr(self.w, "revision", None)}
        if ctx.incomplete:
            rid, n = next(iter(ctx.incomplete.items()))
            ctx.notes.append(f"{len(ctx.incomplete)} relation(s) reach beyond the library and miss members "
                             f"(e.g. relation {rid}: {n} missing).")
        if ctx.partial_rels:
            rid = next(iter(ctx.partial_rels))
            ctx.note_outside(f"{len(ctx.partial_rels)} relation(s) extend beyond the tiles this library holds (a "
                             f"partial load); their member lists, geometry and centres are incomplete (e.g. relation "
                             f"{rid}: {ql.load_hint(ctx.partial_rels[rid], self.path)}).")
        if ctx.notes:
            info["notes"] = list(dict.fromkeys(ctx.notes))
        self.last_outside = list(ctx.outside)
        self.last_remark = ctx.remark
        return info

    # -------------------------------------------------- statements

    def _exec(self, st, ctx: Ctx):
        # The clock is read before every statement, not only every _TIMEOUT_CHECK_EVERY ticks: a foreach
        # whose body takes milliseconds per element would otherwise run minutes past its [timeout:] before the
        # next clock read.
        outer, self._current = self._current, st
        try:
            self.check()
            handler = self._BLOCKS.get(type(st))
            if handler is not None:
                handler(self, st, ctx)
            else:
                ctx.sets[st.into] = self._eval(st, ctx)
        finally:
            self._current = outer

    def _exec_out(self, st: ql.Out, ctx: Ctx):
        self._print(st, ctx)

    def _exec_if(self, st: ql.If, ctx: Ctx):
        group = [eval_element(k, f) for k, f in ctx.get("_").items()]      # bare aggregates count `_`
        cond = ex.evaluate(st.cond, None, group, ctx.val, ctx.resolver())
        self._exec_all(st.then if ex.truthy(cond) else st.orelse, ctx)

    def _exec_complete(self, st: ql.Complete, ctx: Ctx):
        """complete.cc: repeat the body until the input set stops growing (at most maxnum rounds)."""
        acc = dict(ctx.get(st.input))
        for _ in range(st.maxnum + 1):
            ctx.sets[st.into] = dict(acc)
            self._exec_all(st.body, ctx)
            before = len(acc)
            acc.update(ctx.get(st.input))
            if len(acc) == before:
                break
        ctx.sets[st.into] = acc

    def _exec_foreach(self, st: ql.Foreach, ctx: Ctx):
        """foreach.cc: one element at a time, in storage order; the loop variable is left empty."""
        for k, f in self._storage_order(ctx.get(st.input), ctx):
            self._tick()
            ctx.sets[st.var] = {k: f}
            self._exec_all(st.body, ctx)
        ctx.sets[st.var] = {}

    def _exec_for(self, st: ql.For, ctx: Ctx):
        """for.cc: one group per value of the key expression, values ordered as strings."""
        groups = self._for_groups(st, ctx.get(st.input), ctx)
        ctx.sets[st.var] = {}
        for value in sorted(groups):
            ctx.sets[st.var] = groups[value]
            ctx.forvals[st.var] = value
            if st.var == "_":
                ctx.val = value
            self._exec_all(st.body, ctx)
        ctx.sets[st.var] = {}
        ctx.val = ""

    def _for_groups(self, st: ql.For, items: dict, ctx: Ctx) -> dict:
        groups: dict = {}
        by_keys = st.key[:2] == ("call", "keys")                 # for (keys()): one group per key
        for k, f in self._sorted_items(items):
            el = eval_element(k, f)
            values = el.tags() if by_keys else [ex.evaluate(st.key, el, sets=ctx.resolver())]
            for value in values:
                groups.setdefault(value, {})[k] = f
        return groups

    def _exec_all(self, statements, ctx: Ctx):
        """Run statements in order; `query; out count;` pairs from GeoDesk's counts (fastcount)."""
        i = 0
        while i < len(statements):
            if self._count_pair(statements, i, ctx):          # counts per area in a foreach, too
                i += 2
                continue
            st = statements[i]
            if type(st) in self._BLOCKS and not isinstance(st, ql.Out):
                self._frames.append((statements[i + 1:], st))   # what runs after the block (_read_after)
                try:
                    self._exec(st, ctx)
                finally:
                    self._frames.pop()
            else:
                self._exec(st, ctx)
            i += 1

    _BLOCKS = {ql.Out: _exec_out, ql.If: _exec_if, ql.Complete: _exec_complete,
               ql.Foreach: _exec_foreach, ql.For: _exec_for}

    # -------------------------------------------------- statements that produce a set

    def _eval(self, st, ctx: Ctx) -> dict:
        producer = self._PRODUCERS.get(type(st))
        if producer is not None:
            return producer(self, st, ctx)
        # block statements inside a union: run them, the union takes what they leave in their set
        self._exec(st, ctx)
        return dict(ctx.get(_result_name(st)))

    def _eval_union(self, st: ql.Union, ctx: Ctx) -> dict:
        acc: dict = {}
        for sign, sub in st.items:
            res = self._eval(sub, ctx)
            ctx.sets[_result_name(sub)] = res        # so `(way; >;)` works: inner statements write their set
            if sign == "+":
                acc.update(res)
            else:
                for k in res:
                    acc.pop(k, None)
        return acc

    def _eval_copy(self, st: ql.Copy, ctx: Ctx) -> dict:
        return dict(ctx.get(st.input))

    _PRODUCERS = {
        ql.Query: lambda self, st, ctx: self._query(st, ctx),
        ql.Union: _eval_union,
        ql.Recurse: lambda self, st, ctx: self._recurse(st, ctx),
        ql.Copy: _eval_copy,
        ql.Make: lambda self, st, ctx: self._make(st, ctx),
        ql.IsIn: lambda self, st, ctx: self._is_in(st, ctx),
        ql.MapToArea: lambda self, st, ctx: self._map_to_area(st, ctx),
        ql.Localize: lambda self, st, ctx: self._localize(st, ctx),
    }

    # -------------------------------------------------- set order

    def _ovidx(self, f, ctx: Ctx) -> int:
        """Overpass's storage index for an element (nodes: quadtile; ways/relations: calc_index)."""
        k = fkey(f)
        v = ctx.storage_index.get(k)
        if v is None:
            if f.is_node:
                v = quadtile(f)
            elif f.is_way:
                v = calc_index([quadtile(n) for n in f.nodes])
            else:
                v = calc_index([self._ovidx(m, ctx) for m in f.members if not m.is_relation])
            ctx.storage_index[k] = v
        return v

    def _storage_order(self, items: dict, ctx: Ctx):
        """Overpass's internal set order: by type, then storage index, then id."""
        step = self._step                      # a way's index reads all its nodes: 5 s for a country's highways

        def key(kv):
            step()
            k, f = kv
            num = k[1] if isinstance(k[1], int) else 0
            if isinstance(f, Derived) or k[0] in ("area", "derived"):
                return (_TYPE_ORDER.get(k[0], 5), 0, 0, num)
            v = self._ovidx(f, ctx)
            return (_TYPE_ORDER[k[0]], v & 0x7fffffff if k[0] != "node" else v, v, num)
        return sorted(items.items(), key=key)

    @staticmethod
    def _sorted_items(items: dict):
        """By type, then ID (Overpass's order for `for` groups and `out` without qt)."""
        return sorted(items.items(),
                      key=lambda kv: (_TYPE_ORDER.get(kv[0][0], 5), kv[0][1] if isinstance(kv[0][1], int) else 0))

    # -------------------------------------------------- make / convert

    def _make(self, st: ql.Make, ctx: Ctx) -> dict:
        """make.cc / convert.cc: `make` builds one element from the whole set, `convert` one per element."""
        items = ctx.get(st.input)
        order_matters = st.kind == "convert" or "'gcat'" in repr(st.assigns)
        src = self._storage_order(items, ctx) if order_matters else list(items.items())
        out: dict = {}
        if st.kind == "convert":
            for k, f in src:
                self._step()
                el = eval_element(k, f)
                self._derive(st, el, None, el.tags(), ctx, out)
        else:
            self._derive(st, None, [eval_element(k, f) for k, f in src], {}, ctx, out)
        return out

    def _derive(self, st: ql.Make, el, group, base: dict, ctx: Ctx, out: dict):
        """One derived element from the assignments (set_prop.cc)."""
        declared = {a.key for a in st.assigns if not a.key.startswith("::")}
        resolver = ctx.resolver()
        evaluate = lambda expr: ex.evaluate(expr, el, group, ctx.val, resolver)
        tags, id_, geom = {}, None, None
        for a in st.assigns:
            if a.key == "::=":                     # every key, sorted, minus the declared ones
                keys = self._generic_keys(a.keys_from, base, ctx)
                tags.update((k, evaluate(ex.bind_key(a.expr, k))) for k in keys if k not in declared)
            elif a.expr is None:                   # `!key`: declared without a value
                continue
            elif a.key == "::id":
                id_ = ex.try_int64(evaluate(a.expr))
            elif a.key == "::geom":
                geom = evaluate(a.expr)
            elif not ex.over_missing_set(a.expr, resolver):
                tags[a.key] = evaluate(ex.bind_key(a.expr, a.key))
        ctx.n_derived += 1
        if id_ is None:                            # dispense_derived_id(): one global 1, 2, 3, ...
            ctx.derived_ids += 1
            id_ = ctx.derived_ids
        out[("derived", ctx.n_derived)] = Derived(st.type, id_, tags, geom)


    @staticmethod
    def _generic_keys(keys_from, base: dict, ctx: Ctx) -> list:
        """set_prop.cc: `::=` takes the element's keys, `set::=` the keys of every element in the set."""
        if keys_from is None:
            return sorted(base)
        keys: set = set()
        for k, f in ctx.get(keys_from).items():
            keys.update(eval_element(k, f).tags())
        return sorted(keys)


def _result_name(st) -> str:
    """The set a statement writes: `->.x`, a loop's variable, else `_`."""
    return getattr(st, "into", None) or getattr(st, "var", None) or "_"


# An empty answer whose query reaches past what the library holds: clients show "no data" (QuickOSM: "Successful
# query, but no OSM data matched"), when the data isn't here at all. As a remark, QuickOSM shows the reason
# ("Overpass error: …") and Turbo an error. Only for an empty answer: a partial one keeps its elements, and its
# note stays a comment (a remark would make QuickOSM drop them).
_OUTSIDE_REMARK = "runtime error: Nothing found, and part of what the query asks for isn't in this library: "


def _empty(res: dict) -> bool:
    """No elements, or only counts of zero."""
    return all(e.get("type") == "count" and all(v in ("0", 0) for v in (e.get("tags") or {}).values())
               for e in res["elements"])


def _with_remark(res: dict, remark: str) -> dict:
    """The result with Overpass's remark after the elements (output_json.cc write_footer; XML prints it last)."""
    out = {k: v for k, v in res.items() if k != "bypass"}
    out["remark"] = remark
    if "bypass" in res:
        out["bypass"] = res["bypass"]
    return out


def _rendered(fmt: str, res: dict, settings: dict) -> tuple[str, str]:
    """(content type, body) in any format."""
    ctype, body = _render(fmt, res, settings)
    if body is None:
        res = strip_private_fields(res)
        try:
            body = orjson.dumps(res).decode()   # several times json.dumps on large answers
        except TypeError:                       # anything orjson won't take (a non-string key, a huge int)
            body = json.dumps(res, ensure_ascii=False)
    return ctype, body


def _render(fmt: str, res: dict, settings: dict):
    """(content type, body) for XML/CSV/popup; JSON is rendered by the caller (body None)."""
    from osm_bypass.output import render
    if fmt == "xml":
        return "application/osm3s+xml", render.to_xml(res, settings.get("bbox"))
    if fmt == "csv":
        return "text/csv", render.to_csv(res, settings["csv"])
    if fmt == "popup":
        return "text/html; charset=utf-8", render.to_popup(res, settings["popup"])
    return "application/json", None
