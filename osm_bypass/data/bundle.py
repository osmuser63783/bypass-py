# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Reading a GeoDesk bundle (.gob) without GOL Tool: its header, tile table and tile index, so the tiles and
bytes that `gol load -b` would fetch for a box are known before anything is downloaded.

The format, from GOL Tool 2.x (`src/tile/tes/TesArchive.h`, `src/gol/load/TileLoader.cpp`) and libgeodesk
(`TileIndexWalker.cpp`, `Tile.h`, `Mercator.h`). Little-endian throughout:
- a 64-byte header: magic, version 2.0, tileset GUID, flags (bit 0: way-node IDs), tile count, base revision,
  revision, revision timestamp (ms), compressed metadata size;
- the catalog: one (tip u32, compressed size u32) per tile, then a CRC32C;
- the metadata as a sealed chunk (u32 size, u32 CRC32C, raw deflate): sections PROPERTIES, SETTINGS
  (zoom levels), TILE_INDEX (u32 array), STRING_TABLE, INDEXED_KEYS;
- then the tile blobs, in catalog order.
For the 2026 planet the header, catalog and metadata are about 770 KB, in two range requests.
"""

from __future__ import annotations

import math
import struct
import urllib.request
import zlib

from osm_bypass.data.agent import urlopen, user_agent
from osm_bypass.geo.antimeridian import WORLD_WIDTH

AGENT = user_agent("local Overpass QL engine; reading a bundle's tile table")

# The first four bytes of every bundle file (60 b0 f6 e0 in file order, read as a little-endian u32).
GOB_SIGNATURE = 0xE0F6B060
HEADER_SIZE = 0x40
DISK_FACTOR = 2.4            # a GOL is about 2.4x its compressed tiles (19.2 MB of tiles -> 46.1 MB)
MAX_TILES = 1_000_000        # a hostile header can't make us allocate more (the planet has about 59,000)
MAX_METADATA_BYTES = 64_000_000
MAP_WIDTH = WORLD_WIDTH          # GeoDesk's Mercator grid, with its own constant (geom/Mercator.h)
WAY_NODE_IDS_FLAG = 1


class Bundle:
    """What a bundle holds: tileset, revision, whether it has way-node IDs, and every tile with its size."""

    def __init__(self, source: str, guid: str, revision: int, timestamp_ms: int, flags: int, sizes: dict,
                 tiles: list):
        self.source, self.guid, self.revision, self.timestamp_ms = source, guid, revision, timestamp_ms
        self.way_node_ids = bool(flags & WAY_NODE_IDS_FLAG)
        self.sizes = sizes                   # tip -> compressed bytes
        self.tiles = tiles                   # [(tip, zoom, col, row)]

    @property
    def total(self) -> int:
        return sum(self.sizes.values())

    def tiles_for_box(self, s: float, w: float, n: float, e: float) -> list:
        """The tips `gol load -b` takes for a lon/lat box: every tile intersecting it, at every level."""
        x0, x1, y0, y1 = x_from_lon(w), x_from_lon(e), y_from_lat(s), y_from_lat(n)
        out = []
        for tip, z, col, row in self.tiles:
            minx, miny, maxx, maxy = tile_bounds(col, row, z)
            if minx <= x1 and maxx >= x0 and miny <= y1 and maxy >= y0:
                out.append(tip)
        return out

    def estimate(self, boxes, have=()) -> dict:
        """What loading the boxes (s, w, n, e) would fetch, leaving out the tips in `have`."""
        want = set()
        for b in boxes:
            want.update(self.tiles_for_box(*b))
        want = [t for t in want if t not in set(have) and self.sizes.get(t)]
        nbytes = sum(self.sizes[t] for t in want)
        return {"tiles": len(want), "download_bytes": nbytes, "disk_bytes": int(nbytes * DISK_FACTOR)}


# ---- Mercator and tiles (libgeodesk Mercator.h, Tile.h)

def x_from_lon(lon: float) -> int:
    return round(MAP_WIDTH * lon / 360)


def y_from_lat(lat: float) -> int:
    lat = max(-85.0511, min(85.0511, lat))
    return round(math.log(math.tan((lat + 90) * math.pi / 360)) * (MAP_WIDTH / 2 / math.pi))


def lon_from_x(x: int) -> float:
    return x * 360 / MAP_WIDTH


def lat_from_y(y: int) -> float:
    return math.atan(math.exp(y * 2 * math.pi / MAP_WIDTH)) * 360 / math.pi - 90


def tile_bounds(col: int, row: int, z: int) -> tuple:
    """Inclusive integer bounds (minx, miny, maxx, maxy) of a tile."""
    extent = 2 ** (32 - z)
    minx = (col - 2 ** (z - 1)) * extent if z else -2 ** 31
    maxy = 2 ** 31 - 1 - row * extent
    return minx, maxy - extent + 1, minx + extent - 1, maxy


# ---- reading

def _guid(b: bytes) -> str:
    a, b2, c = struct.unpack_from("<IHH", b, 0)
    rest = b[8:16].hex()
    return f"{a:08x}-{b2:04x}-{c:04x}-{rest[:4]}-{rest[4:]}"


def _read(source: str, start: int, length: int) -> bytes:
    if source.startswith(("http://", "https://")):
        req = urllib.request.Request(source, headers={"Range": f"bytes={start}-{start + length - 1}",
                                                      "User-Agent": AGENT})
        with urlopen(req, timeout=60) as r:
            if r.status != 206:           # range ignored: reading on would fetch the whole bundle (planet-sized)
                raise ValueError(f"{source}: the server doesn't answer byte ranges (HTTP {r.status})")
            return r.read(length)
    with open(source, "rb") as f:
        f.seek(start)
        return f.read(length)


def read_header(source: str) -> dict:
    """The 64-byte header alone (one small read): enough to see whether a new release is out."""
    head = _read(source, 0, HEADER_SIZE)
    if len(head) < HEADER_SIZE or struct.unpack_from("<I", head, 0)[0] != GOB_SIGNATURE:
        raise ValueError(f"{source}: not a GeoDesk bundle (.gob)")
    major, minor = struct.unpack_from("<HH", head, 4)
    if (major, minor) != (2, 0):
        raise ValueError(f"{source}: bundle format {major}.{minor}, expected 2.0")
    flags, count, _base, revision = struct.unpack_from("<IIII", head, 0x18)
    timestamp_ms, meta_size = struct.unpack_from("<qI", head, 0x28)
    if count > MAX_TILES or meta_size > MAX_METADATA_BYTES:
        raise ValueError(f"{source}: implausible bundle header ({count} tiles, {meta_size} bytes of metadata)")
    return {"head": head, "guid": _guid(head[8:24]), "flags": flags, "count": count, "revision": revision,
            "timestamp_ms": timestamp_ms, "meta_size": meta_size}


def read_bundle(source: str) -> Bundle:
    """Header, catalog and tile index of a bundle file or URL (two reads)."""
    h = read_header(source)
    n = h["count"]
    catalog_size = HEADER_SIZE + 8 * n + 4
    rest = _read(source, HEADER_SIZE, catalog_size - HEADER_SIZE + h["meta_size"])
    if len(rest) < catalog_size - HEADER_SIZE + h["meta_size"]:
        raise ValueError(f"{source}: bundle cut short")
    sizes = dict(struct.unpack_from("<II", rest, 8 * i) for i in range(n))
    meta = _unseal(rest[catalog_size - HEADER_SIZE:])
    zoom_levels, index = _parse_metadata(meta)
    return Bundle(source, h["guid"], h["revision"], h["timestamp_ms"], h["flags"], sizes,
                  walk_tile_index(index, zoom_levels))


def _unseal(chunk: bytes) -> bytes:
    """A sealed chunk: u32 uncompressed size, u32 CRC32C, raw deflate (inflated at most to its declared size)."""
    size = struct.unpack_from("<I", chunk, 0)[0]
    if size > MAX_METADATA_BYTES:
        raise ValueError(f"bundle metadata declares {size} bytes")
    d = zlib.decompressobj(-15)
    out = d.decompress(chunk[8:], size + 1)
    if len(out) != size:
        raise ValueError(f"bundle metadata: {len(out)} bytes, expected {size}")
    return out


def _varint(buf: bytes, pos: int) -> tuple:
    v = shift = 0
    while True:
        if pos >= len(buf) or shift > 63:
            raise ValueError("bundle metadata: bad varint")
        b = buf[pos]
        pos += 1
        v |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            return v, pos


def _parse_metadata(buf: bytes) -> tuple:
    """(zoom levels bitmask, tile index as a list of u32) from the metadata sections."""
    p, zoom_levels, index, present = 0, None, None, 0
    while p < len(buf):
        section = buf[p]
        size, p = _varint(buf, p + 1)
        present |= 1 << section
        if section == 2:
            zoom_levels = struct.unpack_from("<H", buf, p)[0]
        elif section == 3:
            index = list(struct.unpack_from(f"<{size // 4}I", buf, p))
        p += size
    if present & 0x3E != 0x3E or zoom_levels is None or index is None:
        raise ValueError("bundle metadata: missing sections")
    return zoom_levels, index


def walk_tile_index(index: list, zoom_levels: int) -> list:
    """Every tile of a tile index (libgeodesk TileIndexWalker without a box), as (tip, zoom, col, row).
    An entry whose low two bits are 01 has children: its page is at tip + ((v ^ 1) >> 2) (signed), and holds
    the tile's own entry, a child mask (one u32 for a 4x4 step, two for 8x8), then one entry per child."""
    steps, zoom, z = [], 0, zoom_levels >> 1
    while z:
        step = (z & -z).bit_length()             # trailing zeros + 1
        zoom += step
        steps.append((step, zoom))
        z >>= step
    out, pages = [(1, 0, 0, 0)], set()
    stack = [(1, 0, 0, 0)]                       # (page, col, row, level): the root's page starts at TIP 1
    while stack:
        page, col, row, level = stack.pop()
        if level >= len(steps):
            continue
        if page in pages or not page + 2 < len(index):
            raise ValueError(f"tile index: bad page {page}")
        pages.add(page)
        step, tz = steps[level]
        mask = index[page + 1] | (index[page + 2] << 32 if step == 3 else 0)
        child = page + (3 if step == 3 else 2)
        extent = 1 << step
        for bit in range(extent * extent):
            if not mask >> bit & 1:
                continue
            c, r = (col << step) + (bit & (extent - 1)), (row << step) + (bit >> step)
            tip, v = child, index[child]
            child += 1
            if v & 3 == 1:
                signed = v - 2 ** 32 if v & 0x80000000 else v
                tip += (signed ^ 1) >> 2
                stack.append((tip, c, r, level + 1))
            out.append((tip, tz, c, r))
            if len(out) > MAX_TILES:
                raise ValueError("tile index: too many tiles")
    return out
