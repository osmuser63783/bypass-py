# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Big answers written as they're made, as Overpass writes its output (engine.run_full(stream=...)).

An answer is built in memory as before (a dict per element: about 540 bytes per point of `out geom`, against
84 bytes of text) until it reaches STREAM_AFTER, counted in elements and points. Then the stream begins: the
header, the elements so far, and from then on each batch of BATCH as it's made, after which its dicts are gone.
So a small answer is exactly what it was, and a big one needs about one batch of memory, whatever its size.

The bytes are the same as the whole answer's (checked on the test corpora), with
these differences, all in big answers only:
- XML: Bypass's notes (comments) come at the end, before a remark, rather than after the header: they're known
  only once the query has run.
- The header's areas timestamp follows Overpass's own rule, from the query (ql.uses_areas), not from what ran.
- An HTTP answer has no Content-Length (it ends when the connection closes), and an error that isn't a runtime
  error, once the answer has begun, becomes a remark at its end, as runtime errors are.
JSON, XML and CSV stream; other formats (popup) are built whole.
"""

from __future__ import annotations

import json
import time

import orjson

from osm_bypass.output import render

STREAM_AFTER = 50_000       # elements plus points held before the answer starts streaming (about 25 MB of dicts)
BATCH = 50_000              # the same, per batch written once it has

FORMATS = {"json": "application/json", "xml": "application/osm3s+xml", "csv": "text/csv"}


def cost(e: dict) -> int:
    """About how much an element weighs in memory, in points (the geometry's, the members' geometry's)."""
    n = 1 + len(e.get("geometry") or ()) if isinstance(e.get("geometry"), list) else 1
    for m in e.get("members") or ():
        n += 1 + len(m.get("geometry") or ())
    return n + len(e.get("nodes") or ()) // 8


class Elements(list):
    """ctx.elements for a query whose answer may stream: a list until the answer is big, then a buffer that
    `out` fills and the stream empties."""

    def __init__(self, out: "AnswerStream"):
        super().__init__()
        self.out, self.weight = out, 0

    def append(self, e):
        super().append(e)
        self.weight += cost(e)
        if self.weight >= (BATCH if self.out.started else STREAM_AFTER):
            self.out.flush(self)


class AnswerStream:
    """Writes one answer through `sink`: an object with begin(content_type) (called once, before the first
    write) and write(bytes). `header` is the answer's head (version, generator, osm3s), `settings` the query's
    (bbox, csv).
    `pause(seconds)` gives the time spent writing back to the query's clock, so a slow client or disk doesn't
    count against [timeout:], as rendering after the run didn't."""

    def __init__(self, sink, fmt: str, settings: dict, header: dict, pause=None):
        self.sink, self.fmt, self.settings, self.header = sink, fmt, settings, header
        self.pause = pause
        self.started = False
        self.buffer: Elements | None = None      # ctx.elements, set by engine._run
        self.count = 0              # elements written
        self.empty = True           # all of them counts of zero (engine._empty)
        self.bytes = 0

    def flush(self, elements: Elements):
        """Write what's buffered (the header first), and empty the buffer."""
        t = time.perf_counter()
        parts = [] if self.started else [self._head()]
        if elements:
            parts.append(self._elements(elements))
            self.count += len(elements)
            if self.empty:
                self.empty = all(_zero_count(e) for e in elements)
        if not self.started:
            self.sink.begin(FORMATS[self.fmt])
            self.started = True
        self._write(b"".join(parts))
        del elements[:]
        elements.weight = 0
        if self.pause is not None:
            self.pause(time.perf_counter() - t)

    def finish(self, elements: Elements, remark: str | None, bypass: dict | None):
        """After the run: the rest of the elements, then the footer (a remark, Bypass's notes)."""
        self.flush(elements)
        self._write(self._tail(remark, bypass))

    # ---- the formats
    def _write(self, data: bytes):
        if data:
            self.bytes += len(data)
            self.sink.write(data)

    def _head(self) -> bytes:
        if self.fmt == "json":
            head = orjson.dumps(self.header)                       # {"version":…,"generator":…,"osm3s":{…}}
            return head[:-1] + b',"elements":['
        if self.fmt == "xml":
            return _lines(render.xml_head(self.header, self.settings.get("bbox")))
        return _lines(render.csv_head(self.settings["csv"]))

    def _elements(self, elements) -> bytes:
        if self.fmt == "json":
            for e in elements:
                e.pop("_geom", None)
            body = b",".join(_json(e) for e in elements)
            return (b"," + body) if self.count else body
        if self.fmt == "xml":
            return _lines(render.xml_elements(elements))
        return _lines(render.csv_rows(elements, self.settings["csv"]))

    def _tail(self, remark: str | None, bypass: dict | None) -> bytes:
        if self.fmt == "json":
            out = b"]"
            if remark is not None:
                out += b',"remark":' + _json(remark)
            if bypass is not None:
                out += b',"bypass":' + _json(bypass)
            return out + b"}"
        if self.fmt == "xml":
            res = {"bypass": bypass or {}}
            if remark is not None:
                res["remark"] = remark
            return _lines(render.xml_note_comments(res) + render.xml_tail(res))
        return b""                  # CSV: Overpass prints a runtime error's remark nowhere in CSV either


def _lines(lines: list[str]) -> bytes:
    return "".join(x + "\n" for x in lines).encode("utf-8")


def _json(x) -> bytes:
    try:
        return orjson.dumps(x)
    except TypeError:               # what orjson won't take (a huge int): as engine._rendered falls back
        return json.dumps(x, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _zero_count(e: dict) -> bool:
    return e.get("type") == "count" and all(v in ("0", 0) for v in (e.get("tags") or {}).values())
