# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""The 180° meridian: Overpass's rules for boxes and polygons that cross it, and keeping query geometries on
GeoDesk's grid.

Overpass (0.7.62) reads a box with west > east as crossing the meridian (bbox_query.h matches_bbox), and a
polygon edge from west of -90° to east of +90°, or back, as crossing it the short way
(core/type_area.h Area::calc_aligned_segments). GeoDesk's coordinates are 32-bit integers; a query geometry
that reaches past that grid finds nothing at all, with no error, so buffers and boxes
near ±180° are wrapped back onto it.
"""

from __future__ import annotations

import math

from geodesk import to_mercator
from shapely import affinity
from shapely.geometry import box as sbox
from shapely.ops import unary_union

GRID_MIN, GRID_MAX = -(2 ** 31), 2 ** 31 - 1      # GeoDesk's 32-bit Mercator grid
WORLD_WIDTH = 4_294_967_294.9999                  # Mercator units per turn of longitude (geom/Mercator.h)
_GRID = sbox(GRID_MIN, GRID_MIN, GRID_MAX, GRID_MAX)
_CROSSING_LON = 90.0        # an edge from below -90° to above +90° crosses the meridian (Overpass's rule)


def bbox_parts(s: float, w: float, n: float, e: float) -> list[tuple[float, float, float, float]]:
    """A box as boxes that don't cross the meridian: west > east is the box across it, as in Overpass."""
    if w <= e:
        return [(s, w, n, e)]
    return [(s, w, n, 180.0), (s, -180.0, n, e)]


def unwrapped(coords):
    """(lat, lon) vertices of a ring with longitudes made continuous across the meridian (some past ±180°)
    by Overpass's edge rule, or None when the ring crosses it an odd number of times (it goes round a pole)."""
    out, shift, prev = [], 0.0, None
    for lat, lon in coords:
        if prev is not None:
            if prev < -_CROSSING_LON and lon > _CROSSING_LON:
                shift -= 360.0
            elif prev > _CROSSING_LON and lon < -_CROSSING_LON:
                shift += 360.0
        out.append((lat, lon + shift))
        prev = lon
    first, last = coords[0][1], coords[-1][1]
    closing = (-360.0 if last < -_CROSSING_LON and first > _CROSSING_LON
               else 360.0 if last > _CROSSING_LON and first < -_CROSSING_LON else 0.0)
    return out if shift + closing == 0 else None


def mercator_x(lon: float) -> float:
    """GeoDesk's x of a longitude that may lie past ±180° (an unwrapped ring)."""
    turns = 0 if -180.0 <= lon <= 180.0 else math.floor((lon + 180.0) / 360.0)
    return to_mercator(lon - 360.0 * turns, 0.0)[0] + turns * WORLD_WIDTH


def on_grid(g):
    """`g` (Mercator) as GeoDesk can query it: the parts past ±180° moved one world width back, so they
    cover the other side of the meridian, and the rest clamped to the grid."""
    if g.is_empty:
        return g
    x0, y0, x1, y1 = g.bounds
    if x0 >= GRID_MIN and x1 <= GRID_MAX and y0 >= GRID_MIN and y1 <= GRID_MAX:
        return g
    parts = [g.intersection(_GRID)]
    if x1 > GRID_MAX:
        parts.append(affinity.translate(g.intersection(sbox(GRID_MAX, GRID_MIN, x1, GRID_MAX)), -WORLD_WIDTH))
    if x0 < GRID_MIN:
        parts.append(affinity.translate(g.intersection(sbox(x0, GRID_MIN, GRID_MIN, GRID_MAX)), WORLD_WIDTH))
    return unary_union([p for p in parts if not p.is_empty]).intersection(_GRID)
