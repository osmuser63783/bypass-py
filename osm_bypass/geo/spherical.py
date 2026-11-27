# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Overpass's spherical geometry (around.cc): great-circle distances on its Earth model, point-to-line
distance and segment intersection on the unit sphere."""

from __future__ import annotations

import math

import numpy as np

from osm_bypass.geo.antimeridian import WORLD_WIDTH

OVERPASS_EARTH_RADIUS = 2e7 / math.pi        # Overpass's great_circle_dist: 10,000 km per quarter meridian
METRES_PER_MERCATOR_UNIT = 2 * math.pi * OVERPASS_EARTH_RADIUS / WORLD_WIDTH   # metres per Mercator unit at the equator
_REACH_SLACK = 1.3               # the scale changes across the radius: 30 % more covers it
_REACH_PAD = 50                  # Mercator units (about 0.5 m at the equator): rounding at both ends
_REACH_MIN_COS = 0.01            # near the poles the scale is capped at 100x


def mercator_reach(metres, lat):
    """Mercator units that surely cover `metres` from a point at latitude `lat` (a number or a numpy array):
    the scale there is 1/cos(lat)."""
    return metres * _REACH_SLACK / (METRES_PER_MERCATOR_UNIT * np.maximum(np.cos(np.radians(lat)), _REACH_MIN_COS)) \
        + _REACH_PAD


def cartesian(lat, lon):
    """around.cc cartesian()."""
    a = math.acos(0)
    return (math.sin(lat / 90.0 * a), math.cos(lat / 90.0 * a) * math.sin(lon / 90.0 * a),
            math.cos(lat / 90.0 * a) * math.cos(lon / 90.0 * a))


def cross(v, w):
    return (v[1] * w[2] - v[2] * w[1], v[2] * w[0] - v[0] * w[2], v[0] * w[1] - v[1] * w[0])


def dot(v, w):
    return v[0] * w[0] + v[1] * w[1] + v[2] * w[2]


def line_distance(norm, c) -> float:
    """great_circle_line_dist: distance from a point to the great circle through a segment."""
    nn = math.sqrt(dot(norm, norm))
    if nn == 0:
        return math.inf
    sp = abs(dot(c, norm)) / nn
    if sp > 1:
        sp = 1
    return math.asin(sp) * (10 * 1000 * 1000 / math.acos(0))


def segments_intersect(sa, na, sb, nb) -> bool:
    """around.cc intersect(segment_a, segment_b)."""
    ip = cross(na, nb)
    ln = math.sqrt(dot(ip, ip))
    if ln == 0:
        return False
    ip = (ip[0] / ln, ip[1] / ln, ip[2] / ln)
    asum = tuple(x + y for x, y in zip(sa[0], sa[1]))
    bsum = tuple(x + y for x, y in zip(sb[0], sb[1]))
    return abs(dot(asum, ip)) >= dot(asum, sa[0]) and abs(dot(bsum, ip)) >= dot(bsum, sb[0])


def great_circle_distance(lat1, lon1, lat2, lon2) -> float:
    """Port of Overpass's great_circle_dist()."""
    if lat1 == lat2 and lon1 == lon2:
        return 0.0
    d = math.pi / 180
    sp = math.cos((lat2 - lat1) * d) + math.cos(lat1 * d) * math.cos(lat2 * d) * (math.cos((lon2 - lon1) * d) - 1)
    return math.acos(min(sp, 1.0)) * OVERPASS_EARTH_RADIUS
