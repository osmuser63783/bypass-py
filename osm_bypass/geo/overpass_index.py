# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
# A port of Overpass API core/index_computations.h and data/collect_members.cc (Copyright (C) 2008-2018
# Roland Olbricht et al., AGPL-3.0-or-later); see NOTICE.md.
"""Overpass's quadtile index arithmetic.

Nodes are stored by a 32-bit quadtile of their position (ll_upper), ways and relations by calc_index
of their nodes' quadtiles (a compound index when they span several tiles). This gives Overpass's
storage order (`out qt`, `foreach`, `convert`) and the index ranges that `out geom(bbox)` and `local`
use to pick member ways (calc_ranges, calc_parents).
"""

from __future__ import annotations


def _spread_bits(x: int) -> int:
    x &= 0xffff0000
    x |= x >> 8; x &= 0xff00ff00
    x |= x >> 4; x &= 0xf0f0f0f0
    x |= x >> 2; x &= 0xcccccccc
    x |= x >> 1; x &= 0xaaaaaaaa
    return x


# _spread_bits reads only the upper 16 bits, so a table of them does the same in one lookup: the set order
# (_ovidx, two spreads a node) took 375 of 989 s in a profile of the planet queries
_SPREAD = [_spread_bits(h << 16) for h in range(0x10000)]


def quadtile(f) -> int:
    """Overpass's ll_upper_(lat, lon): the node index that `out qt` sorts by."""
    ilat = int((f.lat + 91.0) * 10000000 + 0.5)
    ilon = int(f.lon * 10000000 + (0.5 if f.lon > 0 else -0.5))
    return (_SPREAD[(ilat >> 16) & 0xffff] | (_SPREAD[(ilon >> 16) & 0xffff] >> 1)) ^ 0x40000000


def _ll_upper(ilat: int, ilon: int) -> int:
    return _SPREAD[(ilat >> 16) & 0xffff] | (_SPREAD[(ilon >> 16) & 0xffff] >> 1)


def _upper(q: int, shift: int) -> int:
    r = (q >> shift) & 0x55555555
    r |= r >> 1; r &= 0x33333333
    r |= r >> 2; r &= 0x0f0f0f0f
    r |= r >> 4; r &= 0x00ff00ff
    r |= r >> 8
    return r & 0xffff


def _upper_ilat(q: int) -> int:
    return _upper(q & 0xaaaaaaaa, 1)


def _upper_ilon(q: int) -> int:
    return _upper(q & 0x55555555, 0)


# level bit -> (lat mask, lon mask, tile extent), from Overpass's calc_index
_LEVELS = [(0x01, 0x2aaaaaa8, 0x55555554, 0x3), (0x02, 0x2aaaaa80, 0x55555540, 0xf),
           (0x04, 0x2aaaa800, 0x55555400, 0x3f), (0x08, 0x2aaa8000, 0x55554000, 0xff),
           (0x10, 0x2aa80000, 0x55540000, 0x3ff), (0x20, 0x2a800000, 0x55400000, 0xfff),
           (0x40, 0x28000000, 0x54000000, 0x3fff)]


def _flagged_box(i: int):
    for bit, lam, lom, add in _LEVELS:
        if i & bit:
            la, lo = i & lam, i & lom
            return (la, lo, _ll_upper(((_upper_ilat(la) + add) << 16) & 0xffffffff, 0),
                    _ll_upper(0, ((_upper_ilon(lo) + add) << 16) & 0xffffffff))
    return None


def calc_index(idxs: list[int]) -> int:
    """Port of Overpass's calc_index(): the storage index of a way or relation."""
    if not idxs:
        return 0xfe
    first = idxs[0]
    if first & 0x80000000:
        b = _flagged_box(first)
        if b is None:
            return 0x80000080
        lat_min, lon_min, lat_max, lon_max = b
    else:
        lat_min = lat_max = first & 0x2aaaaaaa
        lon_min = lon_max = first & 0x55555555
    for i in idxs[1:]:
        if i & 0x80000000:
            b = _flagged_box(i)
            if b is None:
                return 0x80000080
            la, lo, la_u, lo_u = b
            lat_min, lat_max = min(lat_min, la), max(lat_max, la_u)
            lon_min, lon_max = min(lon_min, lo), max(lon_max, lo_u)
        else:
            la, lo = i & 0x2aaaaaaa, i & 0x55555555
            if la < lat_min:
                lat_min = la
            elif la > lat_max:
                lat_max = la
            if lo < lon_min:
                lon_min = lo
            elif lo > lon_max:
                lon_max = lo
    if lat_max == lat_min and lon_max == lon_min:
        return idxs[0]
    a, b_ = _upper_ilat(lat_min), _upper_ilat(lat_max)
    c, d = _upper_ilon(lon_min), _upper_ilon(lon_max)
    base = lon_min | lat_min
    for m, lim, keep, flag in ((0xfffe, 4, 0xfffffffc, 0x80000001), (0xfff8, 0x10, 0xffffffc0, 0x80000002),
                               (0xffe0, 0x40, 0xfffffc00, 0x80000004), (0xff80, 0x100, 0xffffc000, 0x80000008),
                               (0xfe00, 0x400, 0xfffc0000, 0x80000010), (0xf800, 0x1000, 0xffc00000, 0x80000020),
                               (0xe000, 0x4000, 0xfc000000, 0x80000040)):
        if (b_ & m) - (a & m) < lim and (d & m) - (c & m) < lim:
            return (base & keep) | flag
    return 0x80000080


def _u32(x):
    return x & 0xffffffff


def _i32(x):
    x &= 0xffffffff
    return x - 0x100000000 if x & 0x80000000 else x


def _llu_(ilat: int, ilon: int) -> int:
    return _ll_upper(ilat & 0xffffffff, ilon & 0xffffffff) ^ 0x40000000


def _rec_ranges(south, north, west, east, bitlevel, out):
    dist = (0xffff0000 >> bitlevel) & 0xffff0000
    if _u32(south + dist) == north and _i32(west + dist) == _i32(east):
        out.append((_llu_(south, west), _u32(_llu_(north, east) + 1)))
        return
    dist = (dist >> 1) & 0xffff0000
    if (north | dist) != (south | dist):
        if (_u32(east) | dist) != (_u32(west) | dist):
            _rec_ranges(south, south | dist, west, _i32(west | dist), bitlevel + 1, out)
            _rec_ranges(south, south | dist, _i32((west | dist) + 0x10000), east, bitlevel + 1, out)
            _rec_ranges(_u32((south | dist) + 0x10000), north, west, _i32(west | dist), bitlevel + 1, out)
            _rec_ranges(_u32((south | dist) + 0x10000), north, _i32((west | dist) + 0x10000), east, bitlevel + 1, out)
        else:
            _rec_ranges(south, south | dist, west, east, bitlevel + 1, out)
            _rec_ranges(_u32((south | dist) + 0x10000), north, west, east, bitlevel + 1, out)
    else:
        if (_u32(east) | dist) != (_u32(west) | dist):
            _rec_ranges(south, north, west, _i32(west | dist), bitlevel + 1, out)
            _rec_ranges(south, north, _i32((west | dist) + 0x10000), east, bitlevel + 1, out)
        else:
            _rec_ranges(south, north, west, east, bitlevel + 1, out)


def _merge_ranges(rs, key=lambda v: v):
    rs = sorted(rs, key=lambda r: (key(r[0]), key(r[1])))
    out = []
    for lo, hi in rs:
        if out and not key(out[-1][1]) < key(lo):
            if key(hi) > key(out[-1][1]):
                out[-1] = (out[-1][0], hi)
        else:
            out.append((lo, hi))
    return out


def calc_ranges(south, north, west, east):
    s_ = _u32(int((south + 91.0) * 10000000 + 0.5)) & 0xffff0000
    n_ = _u32(int((north + 91.0) * 10000000 + 0.5)) & 0xffff0000
    w_ = _i32(int(west * 10000000 + (0.5 if west > 0 else -0.5)) & 0xffff0000)
    e_ = _i32(int(east * 10000000 + (0.5 if east > 0 else -0.5)) & 0xffff0000)
    out: list = []
    if west <= east:
        if west < 0 <= east:
            _rec_ranges(s_, n_, 0, e_, 1, out)
            _rec_ranges(s_, n_, w_, _i32(0xffff0000), 1, out)
        else:
            _rec_ranges(s_, n_, w_, e_, 1, out)
    else:
        e180 = _i32(int(180.0 * 10000000 + 0.5) & 0xffff0000)
        w180 = _i32(int(-180.0 * 10000000 - 0.5) & 0xffff0000)
        if west < 0:
            _rec_ranges(s_, n_, w_, _i32(0xffff0000), 1, out)
            _rec_ranges(s_, n_, 0, e180, 1, out)
        else:
            _rec_ranges(s_, n_, w_, e180, 1, out)
        if east > 0:
            _rec_ranges(s_, n_, w180, _i32(0xffff0000), 1, out)
            _rec_ranges(s_, n_, 0, e_, 1, out)
        else:
            _rec_ranges(s_, n_, w180, e_, 1, out)
    return _merge_ranges(out)


def _decomp(lo, hi, out):
    steps = (0x3, 0xf, 0x3f, 0xff, 0x3ff, 0xfff, 0x3fff, 0xffff, 0x3ffff, 0xfffff, 0x3fffff, 0xffffff,
             0x3ffffff, 0xfffffff, 0x3fffffff)
    while lo < hi:
        up = None
        size = 1
        for mask in steps:
            if (lo & mask) != 0 or lo + mask + 1 > hi:
                up = lo + size
                break
            size = mask + 1
        if up is None:
            up = lo + 0x40000000
        out.append((lo, up))
        lo = up


def _u31key(v):
    return (v & 0x7fffffff, v)


def _blur(distance, bitmask, lower, upper, out):
    sb = 0x10000 - distance
    min_lat, min_lon = _upper_ilat(lower) & sb, _upper_ilon(lower) & sb
    max_lat, max_lon = _upper_ilat(upper) & sb, _upper_ilon(upper) & sb

    def push(idx):
        out.append((idx, (idx + 1) & 0x7fffffff))

    lat = _u32(min_lat - distance)
    while lat <= max_lat:
        push(_ll_upper(_u32(lat << 16), _u32((min_lon - distance) << 16)) | bitmask)
        lat = _u32(lat + distance)
        if lat == 0:
            break
    lon = min_lon
    while lon <= max_lon:
        push(_ll_upper(_u32((min_lat - distance) << 16), _u32(lon << 16)) | bitmask)
        lon += distance
    push(_ll_upper(_u32(max_lat << 16), _u32(max_lon << 16)) | bitmask)


def calc_parents(node_ranges):
    dec: list = []
    for lo, hi in node_ranges:
        _decomp(lo, hi, dec)
    out = [(0x80000080, 0x80000081)]
    for lo, hi in dec:
        out.append((lo, hi))
        for dist, bit, mask in ((2, 0x80000001, 0x7ffffffc), (8, 0x80000002, 0x7fffffc0),
                                (0x20, 0x80000004, 0x7ffffc00), (0x80, 0x80000008, 0x7fffc000),
                                (0x200, 0x80000010, 0x7ffc0000), (0x800, 0x80000020, 0x7fc00000),
                                (0x2000, 0x80000040, 0x7c000000)):
            _blur(dist, bit, lo & mask, _u32(hi - 1) & mask, out)
    return _merge_ranges(out, _u31key)


def in_u31_ranges(idx, ranges) -> bool:
    k = _u31key(idx)
    return any(_u31key(lo) <= k < _u31key(hi) for lo, hi in ranges)
