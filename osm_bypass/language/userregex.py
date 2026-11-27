# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Regular expressions from queries (tag filters, the place index's codes, [out:popup]).

Overpass compiles them with POSIX regcomp, which doesn't blow up on nested repetition. Python's re backtracks:
`nwr[name~"^([a-zA-Z ]+)+[0-9]$"]` ran for minutes on one name, holding the GIL, so neither [timeout:] nor Stop
nor the server's status page got a turn. The `regex` module avoids that backtracking for most such patterns (the
same name: 0.0001 s), and for the ones it can't (`^(a|aa)+$`) it takes a timeout and releases the GIL. A match
runs in slices of _FIRST_SLICE seconds, doubling up to _LONGEST_SLICE; between slices the running query's own
check runs (Engine.check: its [timeout:], Stop, the memory limit), which ends a hopeless match with the query's
usual error. Patterns are validated with re (ql._regex), so the accepted syntax is what it was."""

from __future__ import annotations

import threading
import weakref

import regex

_FIRST_SLICE = 0.5        # seconds a match may take before the query's check runs
_LONGEST_SLICE = 8.0      # the slices double up to this, and stop at the query's deadline; a retried slice starts
_SHORTEST_SLICE = 0.05    # the match again, so a slice is never shorter than this
_bound = threading.local()


def bind(check, remaining) -> None:
    """The running query's check and the seconds it has left (bound methods), for matches on this thread: the
    check raises to stop them, and no slice runs past the query's deadline."""
    _bound.check, _bound.remaining = weakref.WeakMethod(check), weakref.WeakMethod(remaining)


# A group or an alternation: the shapes that can still backtrack for seconds in the regex module, repeated
# (`^(a|aa)+$`, `(?:.*?,){12}P`) or not (`^(.|.)(.|.)…Q$`, 30 groups: 59 s). Without either it stays polynomial
# (`.*` thirty times, `a*` thirty times: instant; at most 0.13 s on a 255-character value in 3,000 random
# patterns), so between such matches the query's own checks are enough. A timeout costs about 0.7 µs per match
# (five times the match itself), which mattered on queries testing millions of values.
_SLICED = regex.compile(r"(?<!\\)[(|]")


class Pattern:
    """A compiled query regex; `search` as re's. One with a group or an alternation has the query's check
    between slices of matching."""
    __slots__ = ("_rx", "search")

    def __init__(self, pattern: str, icase: bool = False):
        self._rx = regex.compile(pattern, regex.V0 | (regex.IGNORECASE if icase else 0))
        self.search = self._sliced if _SLICED.search(pattern) else self._rx.search

    def _sliced(self, text: str):
        remaining = _live(getattr(_bound, "remaining", None))
        slice_ = max(_SHORTEST_SLICE, min(_FIRST_SLICE, remaining())) if remaining is not None else _FIRST_SLICE
        while True:
            try:
                return self._rx.search(text, timeout=slice_, concurrent=True)
            except TimeoutError:
                check = _live(getattr(_bound, "check", None))
                if check is None or remaining is None:     # outside a query: nothing to stop it, so no limit
                    return self._rx.search(text, concurrent=True)
                check()                                # the query's timeout or Stop ends it here
                slice_ = max(_SHORTEST_SLICE, min(slice_ * 2, _LONGEST_SLICE, remaining()))


def _live(ref):
    return ref() if ref is not None else None


def compile(pattern: str, icase: bool = False) -> Pattern:   # noqa: A001 -- as re.compile
    return Pattern(pattern, icase)


def valid(pattern: str) -> bool:
    """Whether the regex module compiles it too (ql._regex has checked it with re)."""
    try:
        regex.compile(pattern, regex.V0)
    except regex.error:
        return False
    return True
