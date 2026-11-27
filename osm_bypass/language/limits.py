# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
# Ports eval_number_with_suffix (statements/osm_script.cc) of Overpass API (Copyright (C) 2008-2018
# Roland Olbricht et al., AGPL-3.0-or-later); see NOTICE.md.
"""Overpass's [timeout:] and [maxsize:] values, read as Overpass reads them.

[timeout:] is enforced (engine.py). [maxsize:] is only checked for validity: on Overpass's shared servers
it reserves memory and stops a query once Overpass's own estimate of its sets (a fixed number of bytes per
element) passes it. That estimate says nothing about Bypass's memory, and refusing would only turn
answers Bypass can give into Overpass's error.
"""

from __future__ import annotations

from osm_bypass.language.cnum import strtoll0

_SUFFIXES = {"ki": 1 << 10, "Mi": 1 << 20, "Gi": 1 << 30, "k": 1000, "M": 1_000_000, "G": 1_000_000_000}


def number_with_suffix(text) -> int:
    """eval_number_with_suffix: '512Mi' -> 536870912; 0 for anything Overpass can't read."""
    value, rest = strtoll0(str(text))
    if value is None:
        return 0
    if not rest:
        return value
    factor = _SUFFIXES.get(rest[1:] if rest.startswith(" ") else rest)
    return value * factor if factor else 0


def static_error(attribute: str) -> str:
    return (f'static error: For the attribute "{attribute}" of the element "osm-script" the only allowed values '
            'are positive integers optionally with suffix "ki", "Mi", or "Gi".')
