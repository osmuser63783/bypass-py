# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Geofabrik's regional extracts: finding the region for an area, and downloading one extract politely.

Geofabrik asks users to "download responsibly" (blog post of 2025-09-10): no repeated downloads of the
same file, diffs instead of fresh downloads for updates, and automation that can't run away. So:
- the region index (index-v1.json, 3.5 MB) is fetched first, cached, and fetched again at most once a week;
- a region is downloaded once and then kept current with its diffs, never downloaded again for an update;
- the index can be another source's in the same format (`--region-index`, `configure()`): GeoJSON features with
  `id`, `name`, `parent`, `urls.pbf` and `urls.updates`, and the region's outline as geometry; a URL or a file;
- a download happens once, is checked against Geofabrik's MD5, and is never retried automatically; a stopped one
  keeps its part, and adding the region again continues it (If-Range);
- every request names osm-bypass in its User-Agent.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import time
import urllib.request
from dataclasses import dataclass

from osm_bypass.data.agent import urlopen, user_agent
from osm_bypass.data.folders import shell_arg

INDEX_URL = "https://download.geofabrik.de/index-v1.json"
# Geofabrik publishes no terms or limits; this post is its guidance (one download, then diffs; the planet
# from planet.openstreetmap.org; monitor automation). Shown where Bypass asks before a download.
GUIDANCE_URL = "https://blog.geofabrik.de/index.php/2025/09/10/download-responsibly/"
USER_AGENT = user_agent("local Overpass QL engine; one download per region, then diffs")
INDEX_MAX_AGE = 7 * 24 * 3600          # Geofabrik's region list changes rarely
_index_url = INDEX_URL                 # the region index in use: Geofabrik's unless the CLI says otherwise


def configure(index_url: str | None):
    """Use another region index (a URL or a file in Geofabrik's format) for this process; None: Geofabrik's."""
    global _index_url
    _index_url = index_url or INDEX_URL


def index_url() -> str:
    return _index_url


def source_name() -> str:
    """How the pages name the region source: "Geofabrik", or the other index's host (or file name)."""
    from urllib.parse import urlsplit
    if _index_url == INDEX_URL:
        return "Geofabrik"
    u = urlsplit(_index_url)
    return u.hostname or os.path.basename(u.path or _index_url)


def is_geofabrik() -> bool:
    return _index_url == INDEX_URL


def index_option() -> str:
    """What a suggested `bypass add-region` command needs to find the same region: nothing for Geofabrik's index."""
    return "" if is_geofabrik() else " --region-index " + shell_arg(_index_url)
_CHUNK = 1 << 20


@dataclass(frozen=True)
class Region:
    id: str                            # e.g. "greater-london", "us/california"
    name: str
    parent: str | None
    pbf_url: str
    updates_url: str | None
    geometry: dict                     # GeoJSON (Multi)Polygon in lon/lat

    @property
    def file_stem(self) -> str:
        """The library file name for this region ("us/california" -> "us-california")."""
        return self.id.replace("/", "-")


def _request(url: str, method: str = "GET"):
    return urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT})


class RegionIndex:
    """Geofabrik's regions with their outlines, from a cached copy of index-v1.json."""

    def __init__(self, regions: list[Region]):
        from shapely.geometry import shape
        from shapely.strtree import STRtree
        self.regions = regions
        self.by_id = {r.id: r for r in regions}
        self._shapes = [shape(r.geometry) for r in regions]
        self._tree = STRtree(self._shapes)

    @classmethod
    def from_geojson(cls, data: dict) -> "RegionIndex":
        regions = []
        for f in data.get("features", []):
            p, urls = f.get("properties", {}), f.get("properties", {}).get("urls", {})
            if f.get("geometry") and urls.get("pbf"):
                regions.append(Region(p["id"], p.get("name", p["id"]), p.get("parent"), urls["pbf"],
                                      urls.get("updates"), f["geometry"]))
        return cls(regions)

    @classmethod
    def load(cls, cache_dir: str, fetch: bool = True) -> "RegionIndex":
        """The index in use (configure()): a file is read as it is; a URL comes from a copy in `cache_dir`, fetched
        again when older than a week (if `fetch`). Each index has its own copy (Geofabrik's keeps its old name)."""
        url = _index_url
        if "://" not in url or url.startswith("file://"):
            with open(url[len("file://"):] if url.startswith("file://") else url, encoding="utf-8") as f:
                return cls.from_geojson(json.load(f))
        name = ("geofabrik-index-v1.json" if url == INDEX_URL
                else "region-index-" + hashlib.sha1(url.encode()).hexdigest()[:12] + ".json")
        path = os.path.join(cache_dir, name)
        stale = not os.path.exists(path) or time.time() - os.path.getmtime(path) > INDEX_MAX_AGE
        if stale and fetch:
            os.makedirs(cache_dir, exist_ok=True)
            tmp = path + ".part"
            with urlopen(_request(url), timeout=60) as r, open(tmp, "wb") as out:
                shutil.copyfileobj(r, out)
            os.replace(tmp, path)
        if not os.path.exists(path):
            raise FileNotFoundError(f"The region index ({url}) isn't cached yet and fetching was not allowed.")
        with open(path, encoding="utf-8") as f:
            return cls.from_geojson(json.load(f))

    def covering(self, south: float, west: float, north: float, east: float) -> list[Region]:
        """Regions whose outline contains the whole box, smallest first."""
        from shapely.geometry import Point, box
        b = Point(west, south) if (west, south) == (east, north) else box(west, south, east, north)
        hits = [i for i in self._tree.query(b) if self._shapes[i].covers(b)]
        return [self.regions[i] for i in sorted(hits, key=lambda i: self._shapes[i].area)]

    def find(self, text: str) -> list[Region]:
        """Regions by ID or name (exact matches first, then substrings)."""
        t = text.strip().lower()
        exact = [r for r in self.regions if t in (r.id.lower(), r.name.lower())]
        return exact or [r for r in self.regions if t in r.id.lower() or t in r.name.lower()]


def remote_size(url: str) -> int | None:
    """The size of a download in bytes (a HEAD request; Geofabrik redirects -latest to the dated file)."""
    if url.startswith("file://"):
        return os.path.getsize(url[7:])
    try:
        with urlopen(_request(url, "HEAD"), timeout=30) as r:
            n = r.headers.get("Content-Length")
            return int(n) if n else None
    except OSError:
        return None


class DownloadError(Exception):
    pass


class DownloadStopped(Exception):
    """Raised by a download's `progress` to stop it (the page's Pause download): what arrived is kept, as after
    any other stop, and the next download() of the same file continues it."""


_MAX_CONTINUATIONS = 3            # a dropped connection is continued (missing bytes only), never restarted


def download(url: str, dest: str, expected_size: int | None = None, progress=None) -> str:
    """Downloads `url` to `dest`, checking Geofabrik's MD5 file when there is one, and returns the MD5. The whole file
    is never fetched twice:
    - a dropped connection is continued with up to three range requests for the missing bytes of the same dated
      file (-latest redirects to it);
    - if that fails too, or the program stops (a server restart, Ctrl+C), the partial file stays with what it is
      of (`<dest>.part.json`: the dated address, its ETag and size), and the next call continues it (If-Range with
      the ETag, so a file replaced meanwhile isn't spliced; then the part is deleted and the call says so).
    A part is deleted when it can't be continued (the server ignores ranges) or fails the checksum. On failure
    DownloadError says what happened; the caller must not loop on it."""
    part, state_path = dest + ".part", dest + ".part.json"
    state = _read_state(state_path) if os.path.exists(part) else None
    md5 = hashlib.md5()
    done, total, final_url, etag = 0, None, url, None
    if state:
        done, total, final_url, etag = os.path.getsize(part), state.get("total"), state["url"], state.get("etag")
        with open(part, "rb") as f:                 # the checksum covers the bytes from the earlier run too
            while chunk := f.read(_CHUNK):
                md5.update(chunk)
    try:
        with open(part, "ab" if state else "wb") as out:
            if not state:
                with urlopen(_request(url), timeout=60) as r:
                    final_url = r.geturl()     # -latest redirects to the dated file: continue and check that one
                    total = int(r.headers.get("Content-Length") or expected_size or 0) or None
                    etag = r.headers.get("ETag")
                    _write_state(state_path, final_url, etag, total)
                    done, _ = copy_response(r, out, done, total, progress, md5)
            for _ in range(_MAX_CONTINUATIONS + (1 if state else 0)):
                if not total or done >= total:
                    break
                req = _request(final_url)
                req.add_header("Range", f"bytes={done}-")
                if etag:
                    req.add_header("If-Range", etag)
                try:
                    with urlopen(req, timeout=60) as r:
                        if r.status != 206:    # ignored, or If-Range: replaced since. Don't download it all again
                            _drop(part, state_path)
                            raise DownloadError("the server sent the whole file again instead of the missing part"
                                                if not state else "there's a newer file. The partial download was "
                                                "deleted. Add the region again")
                        done, _ = copy_response(r, out, done, total, progress, md5)
                except DownloadError:
                    raise
                except OSError:
                    continue                   # the next continuation, or the next call, picks it up
        if total and done != total:
            raise DownloadError(f"stopped at {done / 1e6:,.0f} of {total / 1e6:,.0f} MB. It can be continued")
        expected = _published_md5(final_url)
        if expected is None and not final_url.startswith("file://"):
            print(f"note: Geofabrik's checksum for {final_url} couldn't be read, so the download isn't checked "
                  "against it.", file=sys.stderr)
        if expected and expected != md5.hexdigest():
            _drop(part, state_path)
            raise DownloadError("the file doesn't match Geofabrik's MD5 checksum")
        os.replace(part, dest)
        _drop(state_path)
        return md5.hexdigest()
    except DownloadError:
        raise
    except OSError as e:                         # kept: the next call continues from what arrived
        if not os.path.exists(state_path):       # nothing to continue from: no state was written
            _drop(part)
        raise DownloadError(f"{e}. It can be continued"
                            if os.path.exists(part) else str(e)) from e


def partial_download(dest: str) -> int | None:
    """Bytes of an unfinished download of `dest` that a call to download() would continue, or None."""
    part = dest + ".part"
    return os.path.getsize(part) if os.path.exists(part) and _read_state(part + ".json") else None


def _read_state(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
        return st if st.get("url") else None
    except (OSError, ValueError):
        return None


def _write_state(path: str, url: str, etag: str | None, total: int | None):
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"url": url, "etag": etag, "total": total}, f)


def _drop(*paths):
    for p in paths:
        try:
            os.unlink(p)
        except OSError:
            pass


def copy_response(r, out, done: int, total: int | None, progress=None, digest=None) -> tuple[int, bool]:
    """Write a response to `out` as it arrives (and into `digest`, a hashlib object): (bytes so far, whether the
    response ended cleanly). A connection that drops (IncompleteRead) keeps what arrived, for the caller to
    continue from. Shared by the region and the planet downloads, whose policies differ."""
    import http.client
    try:
        while chunk := r.read(_CHUNK):
            out.write(chunk)
            if digest is not None:
                digest.update(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
        return done, True
    except http.client.IncompleteRead as e:     # keep what arrived; the caller continues from there
        out.write(e.partial)
        if digest is not None:
            digest.update(e.partial)
        return done + len(e.partial), False


def _published_md5(url: str) -> str | None:
    if url.startswith("file://"):
        return None
    try:
        with urlopen(_request(url + ".md5"), timeout=30) as r:
            return r.read(200).decode("ascii", "replace").split()[0].lower()
    except (OSError, IndexError):
        return None
