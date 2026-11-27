# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""A persistent index of the places in one library, for fast name lookups on very large libraries.

It holds place nodes and named boundary and place areas: type, id, name, name variants (normalised as in
`name_key`), place and admin level, Wikipedia presence, area, bounds and a centre point. Each place node is
linked to the one boundary it stands for (Nominatim links them the same way), so "Luxembourg" finds the
commune, not the canton that merely has the city as its admin centre.

"name" isn't one of GeoDesk's indexed keys, so `*["name"="…"]` reads every tile: on the planet over a
minute. The index is built per library (`place` and `boundary` are indexed keys, so the build reads only the
tiles' place and boundary features) and saved next to the library as `<name>.gol.places.sqlite`, or in a cache
folder when the library's folder isn't writable.

An index belongs to a GOL's identity: its tileset ID, which `gol update` keeps and a rebuild or a new release
changes, and for bundle libraries the tiles loaded. Regional libraries rebuild it after every change (an update
too), in about a second. Very large ones (the planet) keep using it through updates, since places rarely change
and the build takes long (about 4 minutes on an SSD, much longer on a hard disk): a server builds a missing one in the background, once
(`build_in_background`), `bypass add-planet` builds it after the download, and it can be rebuilt by hand:
    bypass build-place-index path/to/library.gol      (or python -m osm_bypass.geocoding.places path/to/library.gol)
"""

from __future__ import annotations

import calendar
import hashlib
import json
import os
import pathlib
import re
import sqlite3
import sys
import threading
import time
import unicodedata
import uuid
from typing import NamedTuple


SUFFIX = ".places.sqlite"
FORMAT = "2"                     # the name keys changed (name_key): an index of another format is rebuilt
# Words place names write both ways, mapped to one form: St Andrews / Saint Andrews / St. Gallen / Sankt Gallen,
# Sainte-Foy, Mount Pleasant, Fort William. Only these: most other variants are OSM's own alternative names,
# which the index holds anyway (NAME_KEYS), and rules for more ("Pt": Point or Port?) would match wrongly.
_SAME_WORDS = {"st": "st", "saint": "st", "sankt": "st", "ste": "ste", "sainte": "ste",
               "mt": "mount", "mount": "mount", "ft": "fort", "fort": "fort"}
_NON_WORD = re.compile(r"[^\w]+", re.UNICODE)

def name_key(name: str) -> str:
    """A name's lookup key: lower case without accents ("Straße Müller" -> "strasse muller"), punctuation gone,
    and the words of _SAME_WORDS in one form, so "St. Andrews" and "Saint Andrews" meet."""
    folded = unicodedata.normalize("NFKD", str(name).replace("ß", "ss").replace("ẞ", "ss"))
    folded = "".join(c for c in folded if not unicodedata.combining(c)).lower()
    return " ".join(_SAME_WORDS.get(w, w) for w in _NON_WORD.split(folded) if w)


# Name keys, in the order a match ranks (`name` first). Overpass Turbo's shortcuts use the first seven.
NAME_KEYS = ("name", "name:en", "int_name", "official_name", "short_name", "alt_name", "loc_name",
             "old_name", "reg_name", "nat_name")
_QUERIES = ("n[place][name]", "a[place][name]", "a[boundary][name][!place]")   # each place once
# Codes kept with each place, so `area["ISO3166-1"="LU"][boundary=administrative]` needn't visit every administrative
# area on the planet (10.7 GB read cold, against 25 MB by name). On the planet: all
# 216 countries (admin_level=2) have ISO3166-1, the same as their ISO3166-1:alpha2; 34 more codes are dependent
# territories at levels 3-4; ISO3166-2 is on 5,011 administrative areas, 4,997 distinct, in 198 countries. Every
# coded area has a name and a boundary or place tag, so the scan for names finds them all. The wiki (Country_code,
# Key:ISO3166-1): ISO3166-1 holds the alpha-2 code, as ISO3166-1:alpha2 does more explicitly (read
# alpha2 first, fall back to ISO3166-1); alpha3 and numeric are the other two forms; ISO3166-2 is a subdivision's.
CODE_KEYS = ("ISO3166-1", "ISO3166-1:alpha2", "ISO3166-1:alpha3", "ISO3166-1:numeric", "ISO3166-2")
_BATCH = 50_000                     # rows per executemany
# Above this size a library's place index isn't built on first use (the planet takes long), and geocoding
# keeps to it: no in-memory index of every named object, no scans of the whole library for a name.
LARGE_LIBRARY_BYTES = 2 * 1024 ** 3


def is_large(gol_path: str) -> bool:
    return os.path.getsize(gol_path) > LARGE_LIBRARY_BYTES
# How a boundary relation's node member stands for it, best first (see `_link_strength`).
_LABEL, _SAME_WIKIDATA, _SAME_NAME, _CONTAINED_NAME = 0, 1, 2, 3


class Place(NamedTuple):
    row: int
    type: str                       # "node", "way" or "relation"
    id: int
    name: str
    place: str | None
    boundary: str | None
    admin_level: str | None
    wiki: bool                      # has a wikipedia or wikidata tag
    area: float                     # square metres; 0 for nodes
    minx: int                       # bounds in GeoDesk's Mercator units
    miny: int
    maxx: int
    maxy: int
    lat: float                      # the node; for an area its linked place node, else its bounds' centre
    lon: float
    link: int | None                # row of the linked boundary (node) or place node (area)


def osm_type(f) -> str:
    return "node" if f.is_node else "way" if f.is_way else "relation"


def _tag(f, k) -> str | None:
    v = f[k]
    return str(v) if v is not None and v != "" else None


def place_of(f, row: int = -1) -> Place:
    """A Place for a GeoDesk feature (not yet linked)."""
    b = f.bounds
    if f.is_node:
        lat, lon = f.lat, f.lon
    else:
        from osm_bypass.engine.elements import from_mercator
        s, w = from_mercator(b.minx, b.miny)
        n, e = from_mercator(b.maxx, b.maxy)
        lat, lon = (s + n) / 2, (w + e) / 2
    wiki = f["wikidata"] is not None or f["wikipedia"] is not None
    return Place(row, osm_type(f), f.id, _tag(f, "name") or "", _tag(f, "place"), _tag(f, "boundary"),
                 _tag(f, "admin_level"), wiki, 0.0 if f.is_node else float(f.area),
                 b.minx, b.miny, b.maxx, b.maxy, lat, lon, None)


def feature(features, p: Place):
    """The GeoDesk feature of a place: a query of the tiny box at the centre of its bounds."""
    from geodesk import Box
    cx, cy = (p.minx + p.maxx) // 2, (p.miny + p.maxy) // 2
    hits = features("n" if p.type == "node" else "a")(Box(cx, cy, cx, cy))
    return next((f for f in hits if f.id == p.id and osm_type(f) == p.type), None)


def name_keys(f) -> dict:
    """{normalised name: lowest tier (position in NAME_KEYS)} of a feature."""
    out: dict = {}
    for tier, k in enumerate(NAME_KEYS):
        v = _tag(f, k)
        if v:
            key = name_key(v)
            if key and key not in out:
                out[key] = tier
    return out


def _link_strength(rel, node, role: str) -> int | None:
    """Nominatim links a place node to a boundary that has it as `label`, or as `admin_centre` when both
    describe the same place: the same Wikidata item, else the same name or a boundary name containing it."""
    if role == "label":
        return _LABEL
    if role != "admin_centre":
        return None
    wd_r, wd_n = rel["wikidata"], node["wikidata"]
    if wd_r is not None and wd_n is not None:
        return _SAME_WIKIDATA if wd_r == wd_n else None
    rn, nn = name_key(rel["name"] or ""), name_key(node["name"] or "")
    if nn and nn == rn:
        return _SAME_NAME
    if nn and nn in rn:
        return _CONTAINED_NAME
    return None


# ------------------------------------------------------------------ building

_TILESET_ID_AT = 64                 # a GOL's header: its tileset ID (GUID, little-endian), as `gol info` shows it


def tileset_id(gol_path: str) -> str | None:
    """The GOL's tileset ID: kept by `gol update`, new after a rebuild or with a new release of a bundle."""
    try:
        with open(gol_path, "rb") as f:
            f.seek(_TILESET_ID_AT)
            b = f.read(16)
        return str(uuid.UUID(bytes_le=b)) if len(b) == 16 and any(b) else None
    except OSError:
        return None


def _loaded_tiles(gol_path: str) -> int | None:
    """How many tiles a bundle library holds, from its `.gol.json` (bundle_areas.record): loading an area adds
    tiles to the same tileset. Other libraries never get tiles loaded into them."""
    try:
        with open(gol_path + ".json", encoding="utf-8") as f:
            tips = json.load(f).get("tips")
    except (OSError, ValueError, AttributeError):
        return None
    return len(tips) if isinstance(tips, list) else None


def library_key(gol_path: str) -> str:
    """Which library the index belongs to: the same through updates, different after a rebuild, a new release or
    tiles loaded."""
    return f"{tileset_id(gol_path)}/{_loaded_tiles(gol_path)}"


def _version(gol_path: str, features) -> str:
    """Changes with every change of the library: its revision (an update) and its file size."""
    return f"{getattr(features, 'revision', None)}/{os.path.getsize(gol_path)}"


def paths(gol_path: str) -> tuple[str, str]:
    """Where a library's index may be: next to it, or in the cache folder."""
    here = os.path.abspath(gol_path) + SUFFIX
    cache = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    digest = hashlib.sha1(os.path.abspath(gol_path).encode()).hexdigest()[:12]
    return here, os.path.join(cache, "osm-bypass", "places", f"{os.path.basename(gol_path)}-{digest}{SUFFIX}")


def default_path(gol_path: str) -> str:
    """Where to write the index: next to the library, or in the cache folder when the library's folder
    isn't writable. Readers look in both (`existing_path`): the index may have been built by a user who
    could write there, and be read by a server that can't."""
    here, cache = paths(gol_path)
    return here if os.access(os.path.dirname(here), os.W_OK) else cache


def existing_path(gol_path: str) -> str | None:
    return next((p for p in paths(gol_path) if os.path.exists(p)), None)


_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE places (row INTEGER PRIMARY KEY, type TEXT, id INTEGER, name TEXT, place TEXT, boundary TEXT,
    admin_level TEXT, wiki INTEGER, area REAL, minx INTEGER, miny INTEGER, maxx INTEGER, maxy INTEGER,
    lat REAL, lon REAL, link INTEGER);
CREATE TABLE names (key TEXT, row INTEGER, tier INTEGER, PRIMARY KEY (key, row)) WITHOUT ROWID;
CREATE TABLE codes (key TEXT, value TEXT, row INTEGER);
"""
_FAST_WRITES = ("PRAGMA journal_mode = OFF", "PRAGMA synchronous = OFF", "PRAGMA cache_size = -500000")


class _Writer:
    """Streams places and names into the database, and remembers how place nodes link to boundaries."""

    def __init__(self, db):
        self.db, self.rows, self.names, self.count, self.name_count = db, [], [], 0, 0
        self.codes: list = []
        self.links: dict = {}            # node id -> (strength, boundary area, boundary row)

    def add(self, f):
        p = place_of(f, self.count)
        if p.type != "node" and p.area <= 0:          # members missing (cut off by an extract's edge)
            return
        self.count += 1
        self.rows.append(p)
        self.names += [(key, p.row, tier) for key, tier in name_keys(f).items()]
        self.codes += [(k, f.str(k), p.row) for k in CODE_KEYS if f[k] is not None]
        if f.is_relation and f["boundary"] is not None:
            for m in f.members.nodes:
                s = _link_strength(f, m, m.role) if m["place"] is not None and m["name"] is not None else None
                best = self.links.get(m.id)
                if s is not None and (best is None or (s, p.area) < best[:2]):
                    self.links[m.id] = (s, p.area, p.row)
        if len(self.rows) >= _BATCH:
            self.flush()

    def flush(self):
        self.db.executemany("INSERT INTO places VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", self.rows)
        self.db.executemany("INSERT OR IGNORE INTO names VALUES (?,?,?)", self.names)
        self.db.executemany("INSERT INTO codes VALUES (?,?,?)", self.codes)
        self.name_count += len(self.names)
        self.rows, self.names, self.codes = [], [], []

    def apply_links(self):
        """Each place node to its best boundary; each boundary to the best of the nodes that chose it."""
        chosen: dict = {}                # boundary row -> (strength, lat, lon, node row)
        for node_id, (strength, _, rel_row) in self.links.items():
            hit = self.db.execute("SELECT row, lat, lon FROM places WHERE type = 'node' AND id = ?",
                                  (node_id,)).fetchone()
            if hit is None:
                continue
            self.db.execute("UPDATE places SET link = ? WHERE row = ?", (rel_row, hit[0]))
            if rel_row not in chosen or strength < chosen[rel_row][0]:
                chosen[rel_row] = (strength, hit[1], hit[2], hit[0])
        self.db.executemany("UPDATE places SET link = ?, lat = ?, lon = ? WHERE row = ?",
                            [(node_row, lat, lon, rel_row) for rel_row, (_, lat, lon, node_row) in chosen.items()])


def build(gol_path: str, features, scan=None, path: str | None = None, log=None) -> str:
    """Write the place index of a library; returns its path. `scan(query)` iterates a GeoDesk query
    (default: `features(query)`; the engine passes one that also works on partial libraries)."""
    t = time.time()
    path = path or default_path(gol_path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    db = sqlite3.connect(tmp)
    try:
        for pragma in _FAST_WRITES:
            db.execute(pragma)
        db.executescript(_SCHEMA)
        out = _Writer(db)
        for q in _QUERIES:
            for f in (scan or features)(q):
                out.add(f)
            if log:
                log(f"  {q}: {out.count:,} places so far, {time.time() - t:.0f} s")
        out.flush()
        db.execute("CREATE INDEX places_by_id ON places (id, type)")
        db.execute("CREATE INDEX codes_by_value ON codes (key, value)")
        out.apply_links()
        meta = {"format": FORMAT, "library": library_key(gol_path), "version": _version(gol_path, features),
                "revision": str(getattr(features, "revision", None)), "gol": os.path.abspath(gol_path),
                "built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "seconds": f"{time.time() - t:.1f}",
                "places": str(out.count), "names": str(out.name_count)}
        db.executemany("INSERT INTO meta VALUES (?,?)", meta.items())
        db.commit()
    finally:
        db.close()
    os.replace(tmp, path)
    if log:
        log(f"Place index: {out.count:,} places, {out.name_count:,} names in {time.time() - t:.1f} s -> {path}")
    return path


# ------------------------------------------------------------------ reading

class PlaceIndex:
    """Read access to a built index; thread-safe."""

    def __init__(self, path: str):
        self.path = path
        self._file = _file_id(path)
        # as a file: URI with the path escaped: a #, ? or % in the folder's name broke the plain f"file:{path}"
        # (and a # dropped mode=ro); as_uri also writes Windows paths right
        uri = pathlib.Path(path).resolve().as_uri() + "?mode=ro"
        self._db = sqlite3.connect(uri, uri=True, check_same_thread=False)
        self._lock = threading.Lock()
        self.meta = dict(self._db.execute("SELECT key, value FROM meta"))

    def _query(self, sql: str, args=()) -> list:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def matches(self, name: str, max_tier: int = len(NAME_KEYS)) -> list[tuple[int, Place]]:
        """(tier, place) for each place with this name: the position of the first name key that has it.
        Every key counts, since many places' `name` is in the local script (東京都 is Tokyo in `name:en`)."""
        hits = self._query("SELECT n.tier, p.* FROM names n JOIN places p ON p.row = n.row "
                           "WHERE n.key = ? AND n.tier < ? ORDER BY n.tier", (name_key(name), max_tier))
        return [(h[0], _place(h[1:])) for h in hits]

    @property
    def has_codes(self) -> bool:
        """Indexes built by older versions have no codes table: queries by code then scan, as without an index."""
        return bool(self._query("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'codes'"))

    def coded(self, key: str, value: str | None = None, pattern=None) -> list[Place]:
        """Places whose `key` (one of CODE_KEYS) is `value`, or matches the compiled regex `pattern`."""
        if value is not None:
            hits = self._query("SELECT p.* FROM codes c JOIN places p ON p.row = c.row WHERE c.key = ? AND c.value = ?",
                               (key, value))
            return [_place(h) for h in hits]
        hits = self._query("SELECT c.value, p.* FROM codes c JOIN places p ON p.row = c.row WHERE c.key = ?", (key,))
        return [_place(h[1:]) for h in hits if pattern.search(h[0])]

    def find(self, osm_type: str, osm_id: int) -> Place | None:
        """The place with this type ("node", "way", "relation") and ID, if it's in the index."""
        hit = self._query("SELECT * FROM places WHERE id = ? AND type = ?", (osm_id, osm_type))
        return _place(hit[0]) if hit else None

    def row(self, row: int) -> Place | None:
        hit = self._query("SELECT * FROM places WHERE row = ?", (row,))
        return _place(hit[0]) if hit else None

    def replaced(self) -> bool:
        """True once a rebuild has replaced the file this was opened from (`rebuild_if_due`)."""
        return _file_id(self.path) != self._file

    def close(self):
        with self._lock:
            self._db.close()


def _file_id(path: str):
    try:
        st = os.stat(path)
        return st.st_ino, st.st_mtime_ns
    except OSError:
        return None


def _place(r) -> Place:
    return Place(r[0], r[1], r[2], r[3], r[4], r[5], r[6], bool(r[7]), *r[8:])


def current(gol_path: str, features, path: str | None = None, exact: bool = False) -> PlaceIndex | None:
    """The library's index, if one was built for this library, else None. It may be from an earlier revision
    (before updates), unless `exact`, which wants one built for the library as it is now. Without a tileset ID
    to tell libraries apart, only an exact one is returned."""
    path = path or existing_path(gol_path)
    if path is None or not os.path.exists(path):
        return None
    try:
        idx = PlaceIndex(path)
    except sqlite3.Error:
        return None
    meta, key = idx.meta, library_key(gol_path)
    exact = exact or key.startswith("None/")
    if (meta.get("format") == FORMAT and meta.get("library") == key
            and (not exact or meta.get("version") == _version(gol_path, features))):
        return idx
    idx.close()
    return None


# ---- big libraries: a build in the background, once (a request shouldn't wait for the planet's)

STALE_BUILD_SECONDS = 3 * 3600     # a build marker older than this is from a build that died (the planet: ~5 min)
_BUILDS: dict = {}                 # index path -> its build thread, in this process
_BUILDS_LOCK = threading.Lock()


def _marker(gol_path: str) -> str:
    return default_path(gol_path) + ".building"


def building_since(gol_path: str) -> float | None:
    """When the build of this library's index began (in this process or another), or None if none is running:
    a marker next to the index names the builder's process; a dead one's or an old marker doesn't count."""
    m = _marker(gol_path)
    try:
        started = os.path.getmtime(m)
        with open(m) as f:
            pid = int(f.read().strip() or 0)
        os.kill(pid, 0)                                 # still running? (raises if not)
    except (OSError, ValueError):
        return None
    return started if time.time() - started < STALE_BUILD_SECONDS else None


def build_in_background(gol_path: str, log=None) -> bool:
    """Start building a big library's index in a thread of its own, with its own GeoDesk handle, unless an
    index exists or a build is running. True if a build is now running."""
    target = _marker(gol_path)
    with _BUILDS_LOCK:
        t = _BUILDS.get(target)
        if (t is not None and t.is_alive()) or building_since(gol_path) is not None:
            return True
        if existing_path(gol_path) is not None:
            return False
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w") as f:
                f.write(str(os.getpid()))
        except OSError:
            return False

        def run():
            try:
                import geodesk
                build(gol_path, geodesk.Features(gol_path), path=default_path(gol_path), log=log)
            except Exception as e:                      # the next start tries again; geocoding says so meanwhile
                if log:
                    log(f"Place index for {gol_path} not built: {e}")
            finally:
                try:
                    os.remove(target)
                except OSError:
                    pass
        _BUILDS[target] = threading.Thread(target=run, daemon=True, name=f"place index {os.path.basename(gol_path)}")
        _BUILDS[target].start()
        return True


REBUILD_AFTER_DAYS = 7               # a big library's index is rebuilt this often through its updates


def rebuild_due(gol_path: str) -> bool:
    """A big library's index is kept through updates (places rarely change; the planet's takes minutes on an SSD and
    1.2 GB to build), but rebuilt once it's a week old, so areas added or renamed since are found."""
    path = existing_path(gol_path)
    if not is_large(gol_path) or path is None:
        return False
    try:
        idx = PlaceIndex(path)
    except sqlite3.Error:
        return False
    try:
        built = idx.meta.get("built")
    finally:
        idx.close()
    try:
        age = time.time() - calendar.timegm(time.strptime(built, "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return True
    return age >= REBUILD_AFTER_DAYS * 86400


def rebuild_if_due(gol_path: str, log=None) -> str | None:
    """After an update: rebuild a big library's index if it's a week old (`rebuild_due`) and no build is
    running. Opens the library through a fresh link (library.open_engine), since GeoDesk would give a long-running
    process the store it opened by this path before, from before the update. Returns a line to report, or None."""
    if not rebuild_due(gol_path) or building_since(gol_path) is not None:
        return None
    name = os.path.basename(gol_path)[:-4]
    target = _marker(gol_path)
    try:
        with open(target, "w") as f:
            f.write(str(os.getpid()))
    except OSError:
        return None
    try:
        from osm_bypass.data.library import open_engine
        if log:
            log(f"{name}: rebuilding the place index (weekly; for the planet about 4 minutes on an SSD, much longer on a hard disk) ...")
        eng, _ = open_engine(gol_path, "places")
        t = time.time()
        build(gol_path, eng.w, path=default_path(gol_path), log=log)
        return f"{name}: place index rebuilt ({time.time() - t:.0f} s)."
    except Exception as e:                              # the next update tries again
        return f"{name}: the place index wasn't rebuilt ({e}); the one from before is used."
    finally:
        try:
            os.remove(target)
        except OSError:
            pass


def open_or_build(gol_path: str, features, scan=None, path: str | None = None, log=None) -> PlaceIndex:
    """For regional libraries: the index of the library as it is now, rebuilt after any change (about a second)."""
    return current(gol_path, features, path, exact=True) or PlaceIndex(build(gol_path, features, scan, path, log))


def main(argv=None) -> int:
    import geodesk
    args = argv if argv is not None else sys.argv[1:]
    if not args:
        print(__doc__.strip().splitlines()[-1].strip())
        return 2
    for gol in args:
        w = geodesk.Features(gol)
        up = current(gol, w, exact=True)
        if up is not None and up.has_codes:
            print(f"{gol}: the place index is up to date ({existing_path(gol)})")
            continue
        if up is not None:
            print(f"{gol}: the place index has no ISO 3166 codes (an older version built it); rebuilding it")
            up.close()
        old = current(gol, w) if up is None else None
        if old is not None:
            print(f"{gol}: the place index is from revision {old.meta.get('revision')} (now {w.revision}); "
                  "rebuilding it")
            old.close()
        build(gol, w, log=print)
    return 0


if __name__ == "__main__":
    sys.exit(main())
