# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Bypass (osm-bypass): Overpass QL on a local GeoDesk GOL, with Overpass's answers (no metadata or history).

    import osm_bypass as bypass
    lib = bypass.add_region("monaco")
    cafes = lib.overpass_query("nwr[amenity=cafe]; out center;")
"""
from osm_bypass.engine.engine import Engine, __version__
from osm_bypass.language.ql import IncompleteData, ParseError, QLError, Unsupported, parse
from osm_bypass.api import (BypassError, Library, Result, add_planet, add_region, libraries, load_area, open_library,
                  plan_area, update)

__all__ = ["Engine", "parse", "QLError", "ParseError", "Unsupported", "IncompleteData", "__version__",
           "BypassError", "Library", "Result", "add_planet", "add_region", "libraries", "load_area", "open_library",
           "plan_area", "update"]
