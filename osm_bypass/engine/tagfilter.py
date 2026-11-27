# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Tag filters: exact Overpass matching in Python, and translation to GeoDesk GOQL where GOQL matches
exactly (GeoDesk's own rules: [k] skips k=no, * is a wildcard even in quotes)."""

from __future__ import annotations

import re

from osm_bypass.language import ql, userregex
from osm_bypass.engine.bounded import BoundedCache
from osm_bypass.engine.elements import tag_text


def accepts_untagged(tags: list) -> bool:
    """Would these tag filters accept an element with no tags at all?"""
    return all(t.op in ("not_has", "ne", "nre") and not t.key_re for t in tags)


_RX = BoundedCache(10_000)                 # compiled patterns of tag filters: a server meets many


def _rx(pattern: str, icase: bool):
    r = _RX.get((pattern, icase))
    if r is None:
        r = _RX[(pattern, icase)] = userregex.compile(pattern, icase)
    return r


def _value_matches(t: ql.Tag, v) -> bool:
    """A tag filter's test on one tag's value (None: the element hasn't the tag)."""
    if t.op == "has":
        return v is not None
    if t.op == "not_has":
        return v is None
    if t.op == "eq":
        return v == t.value
    if t.op == "ne":
        return v != t.value
    rx = _rx(t.value or "", t.icase)
    if t.op == "re":
        return v is not None and rx.search(v) is not None
    return v is None or rx.search(v) is None          # nre


def tag_matches(t: ql.Tag, f) -> bool:
    """A tag filter on a GeoDesk feature (keys GeoDesk adds itself, geodesk:..., aren't OSM tags)."""
    if t.key_re:
        kre, vre = _rx(t.key, t.icase), _rx(t.value or "", t.icase)
        for k, v in dict(f.tags).items():          # keys first: most fail there, before any value text
            if kre.search(k) and not k.startswith("geodesk:") \
                    and vre.search(v if isinstance(v, str) else f.str(k)):
                return True
        return False
    if t.key.startswith("geodesk:"):
        return t.op in ("not_has", "ne", "nre")
    return _value_matches(t, tag_text(f, t.key))


def derived_tag_matches(t: ql.Tag, el) -> bool:
    """A tag filter on a derived element (make, convert)."""
    if t.key_re:
        kre, vre = _rx(t.key, t.icase), _rx(t.value or "", t.icase)
        return any(kre.search(k) and vre.search(v) for k, v in el.tags().items())
    return _value_matches(t, el.tag(t.key))


_NUMERIC = re.compile(r"^[-+]?[\d.]+([eE][-+]?\d+)?$")


def goql_condition(t: ql.Tag, global_keys: frozenset = frozenset()) -> str | None:
    """GOQL for the tag filters GOQL expresses exactly; None -> filter in Python."""
    if t.key_re or '"' in t.key or "\\" in t.key or "*" in t.key:
        return None
    k = f'"{t.key}"'
    if t.op == "has":
        return None                  # presence: see presence_selectors
    if t.op == "not_has":
        return None                  # GOQL's [!k] counts k=no as absent: see goql_prefilter
    if t.op == "ne":
        # exact for text values (absent keys included, indexed keys too: checked on 18,428 features);
        # GOQL compares numbers as numbers ([level!=0] drops "0.0"), so those stay in Python.
        # Only for keys in the GOL's global string table: GeoDesk ignores [k!=v] for any other key
        if t.key not in global_keys or not t.value or '"' in t.value or "\\" in t.value or "*" in t.value \
                or _NUMERIC.match(t.value) or t.key.startswith("geodesk:"):
            return None
        return f'[{k}!="{t.value}"]'
    if t.op == "eq":
        # GeoDesk stores canonical numbers as numbers, so a quoted "123" would not match.
        # Compare numeric-looking values as strings in Python instead.
        # GOQL treats * as a wildcard even inside quotes: Overpass compares it literally
        if '"' in t.value or "\\" in t.value or "*" in t.value or _NUMERIC.match(t.value):
            return None
        return f'[{k}="{t.value}"]'
    if t.op == "re" and not t.icase:
        # ["highway"~"^(primary|secondary)$"], Overpass Turbo's wizard form and 3 % of the OverpassNL queries:
        # an anchored alternation of plain words is a GOQL value list (exact, case-sensitive), so GeoDesk
        # filters it in C instead of Python testing the regex on every feature. Not `^a|b$` ("starts with
        # a or ends with b"), and numeric-looking words stay in Python as for `=`
        words = _plain_alternation(t.value)
        if words and not any(_NUMERIC.match(w) for w in words):
            return f'[{k}=' + ",".join(f'"{w}"' for w in words) + "]"
    return None


_ALTERNATION = re.compile(r"\^\(([A-Za-z0-9_:-]+(?:\|[A-Za-z0-9_:-]+)*)\)\$|\^([A-Za-z0-9_:-]+)\$", re.ASCII)


def _plain_alternation(v: str | None) -> list[str] | None:
    """The words of `^(a|b|c)$` or `^a$` (letters, digits, _ : -), else None."""
    m = _ALTERNATION.fullmatch(v or "")
    return (m.group(1) or m.group(2)).split("|") if m else None


_SIMPLE_NUMBER = re.compile(r"^-?\d{1,9}(\.\d{1,9})?$")


def goql_prefilter(t: ql.Tag, global_keys: frozenset = frozenset()) -> str | None:
    """GOQL for a tag filter GOQL can't express exactly but whose matches it contains: a prefilter for
    GeoDesk, with the filter still tested in Python (tag_matches). `[!k]`: GOQL also counts k=no as absent.
    Numeric `[k=v]`: GOQL compares the leading number, so it also matches "1;2" for 1 and "30 mph" for 30
    (checked on admin_level, capacity, lanes, layer, level and maxspeed). `[!k]` only for keys
    in the GOL's global string table: for any other key, after another clause, GeoDesk drops features that
    lack the key (a region extract, `na[amenity=school][!"isced:level"]`: 20 of 194)."""
    if t.key_re or '"' in t.key or "\\" in t.key or "*" in t.key or t.key.startswith("geodesk:"):
        return None
    if t.op == "not_has":
        return f'[!"{t.key}"]' if t.key in global_keys else None
    if t.op == "eq" and _SIMPLE_NUMBER.match(t.value):
        return f'["{t.key}"={t.value}]'
    return None


def key_alternatives(t: ql.Tag) -> tuple | None:
    """The keys of a key regex `^(a|b|c)$` of plain words (taginfo's "typos of highway"), else None: the
    filter needs one of them, so GeoDesk can look for each instead of every feature being read."""
    if not t.key_re or t.icase:
        return None
    words = _plain_alternation(t.key)
    if not words or len(words) > 8 or any(w.startswith("geodesk:") for w in words):
        return None
    return tuple(words)


def presence_key(t: ql.Tag) -> str | None:
    """Key that must be present for this filter to match (has, regex, numeric =)."""
    if t.op in ("has", "re", "eq") and not t.key_re and '"' not in t.key and "\\" not in t.key and "*" not in t.key:
        return t.key
    return None


# GeoDesk's default indexed keys (`gol build` indexed-keys), for a GOL that doesn't say which it has: a statement
# with none of them reads the whole library (Engine._note_full_area_read). GeoDesk (2.3.2 and later) uses the
# index whatever the clause order, so clauses keep the query's order.
DEFAULT_INDEXED_KEYS = frozenset("""aerialway aeroway amenity boundary building building:part communication craft
    emergency geological healthcare highway historic industrial landuse leisure man_made military
    natural office place power railway route shop telecom tourism waterway""".split())


def presence_selectors(code: str, conds: list, keys: list) -> str:
    """GOQL for "these keys are present". GeoDesk's [k] skips k=no and [k=*] skips numeric
    values, so presence is the union [k], [k=no] -- one selector per combination.
    `conds` are (key, clause) pairs, a negated one under "!key". A tuple in `keys` is "one of these keys"
    (key_alternatives)."""
    from itertools import product
    # [k][k!=no] needs no [k=no] arm, and GeoDesk answers [k="no"][k!="no"] wrongly (a k=no feature)
    alts = [tuple(c for x in k for c in (f'["{x}"]', f'["{x}"="no"]')) if isinstance(k, tuple) else
            (f'["{k}"]',) if ("!" + k, f'["{k}"!="no"]') in conds else (f'["{k}"]', f'["{k}"="no"]') for k in keys]
    groups = [(c,) for _, c in conds] + alts
    return ", ".join(code + "".join(c) for c in product(*groups))
