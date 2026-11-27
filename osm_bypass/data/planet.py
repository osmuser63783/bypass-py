# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""The entire planet as one library: Open Planet Data's planet GOL (about 141 GB, with way-node IDs), downloaded
once and then kept current with planet.openstreetmap.org's daily diffs (hourly or minutely ones on request).

- Their GOL is built `--updatable`, and its revision is planet.osm.org's *hourly* replication sequence,
  but it records no replication URL, so updates pass one to `gol update`. When the URL differs
  from the one the GOL last used, GOL Tool finds the matching diff in the new stream by the GOL's timestamp
  (`ChangeIngester::download`, `Replication::findCurrentState`). `streams()`: daily diffs by default (once
  a day: the update costs minutes of CPU, and each new revision means rebuilding the place index), hourly ones
  on top with `hourly`, and hourly then minutely ones with `minutely`.
- GOL Tool starts a new stream at the state at or before the GOL's timestamp, so switching streams re-applies
  the overlap: 25 s going from hourly to minutely (fine), up to a day for a daily update after a finer one.
- More than a day behind, the daily diffs go one per `gol update -r` run (`daily_steps`): one run is
  one transaction, so a run over many days needs free space for most of the planet again (a 10-day run can fill
  the disk). A day per run needs one day's changes; in place, each run reuses the last one's space.
- The download keeps its partial file when interrupted, and the next run continues from there. Each range
  request carries `If-Range` with the file's ETag: if `planet-latest` was replaced meanwhile (it is, daily), the
  server answers with the whole new file, and the download stops, deletes the old part and says so; the next run
  asks with the new size (`_start_again`).
- Updates run in place unless a copy is nearly free (regions.update_mode): even a clone takes new space for every
  page a day rewrites (more than 50 GB), where in place reuses the file's own free pages.
"""

from __future__ import annotations

import datetime as _dt
import math
import os
import shutil
import time
import urllib.error
import urllib.request

from osm_bypass import licence
from osm_bypass.data import geofabrik
from osm_bypass.data.agent import urlopen, user_agent
from osm_bypass.data.bundle_areas import bundle_url
from osm_bypass.data.library import gol_info, write_meta
from osm_bypass.data.ask import confirm
from osm_bypass.data.locks import exclusive, held, lock_path
from osm_bypass.data.regions import RegionError, _unlink

PLANET_GOL = "https://download.openplanetdata.com/osm/planet/gol/v2/planet-latest.osm.gol"
REPLICATION = "https://planet.osm.org/replication/"     # + day/, hour/, minute/
PLANET_REPLICATION = REPLICATION + "day/"             # the default stream (the GOL's own revision is hourly)
LIBRARY = "planet.gol"
AGENT = user_agent("local Overpass QL engine; the planet once, then its diffs")
SOURCE = "planet"
FREE_SPACE_FACTOR = 1.2           # the GOL plus room for it to grow with updates
MAX_ATTEMPTS = 20                 # dropped connections continued within one run (the next run continues too)
RETRY_WAIT_MAX = 60               # seconds between attempts at most (1, 2, 4, ... before that)


def streams(hourly: bool = False, minutely: bool = False) -> list:
    """The replication streams to apply, in order: daily, then hourly with `hourly` or `minutely`, then minutely."""
    return [REPLICATION + s + "/" for s in ["day"] + (["hour"] if hourly or minutely else [])
            + (["minute"] if minutely else [])]


def daily_steps(info: dict, url: str = PLANET_REPLICATION, state=None) -> list:
    """(target revision, the time that diff ends) for catching up with the daily stream one diff per `gol update -r`
    run, or [(None, None)] (one run to the latest) when at most one diff is missing or the stream's state can't be
    read. The time is Bypass's to print: GOL Tool's "to" line shows the stream's latest time for every target (its
    `ChangeIngester::download` TODO), though it records the right one. One run is one
    transaction (GOL Tool's `Updater`): each changed tile is written anew, and the old one's space is free only at
    the commit, so a run of many days needs room for most of the planet again; a day per run needs one day's worth
    `info`: `gol info` of the library; `state`: (sequence, time) for tests."""
    try:
        seq, at = state or _stream_state(url)
    except (OSError, ValueError):
        return [(None, None)]
    if info.get("update_url") == url and info.get("revision"):
        base = info["revision"]          # GOL Tool goes on from the revision when the stream is the one it last used
    elif info.get("data_time"):          # otherwise from the state at or before the library's time
        then = _dt.datetime.fromisoformat(info["data_time"].replace("Z", "+00:00"))
        base = seq - math.ceil((at - then).total_seconds() / 86400)
    else:
        return [(None, None)]
    if seq - base <= 1:
        return [(None, None)]
    return [(n, at - _dt.timedelta(days=seq - n)) for n in range(base + 1, seq + 1)]


STEP_SECONDS = {"day/": 86400, "hour/": 3600, "minute/": 60}


def delayed_steps(info: dict, url: str, delay_hours: float, state=None, now=None) -> list:
    """Like `daily_steps`, but only diffs that ended at least `delay_hours` ago (the update delay, so changes can be
    checked before they reach the library). [] when none is old enough yet. A diff's end is estimated as the
    stream's latest time minus one interval per diff; streams with gaps make that later than the real end, so the
    estimate errs towards waiting longer. Without the stream's state nothing is applied."""
    step = STEP_SECONDS[url[len(REPLICATION):]]
    try:
        seq, at = state or _stream_state(url)
    except (OSError, ValueError) as e:
        raise RegionError(f"Couldn't read {url}state.txt ({e}). Nothing applied.")
    now = now or _dt.datetime.now(_dt.timezone.utc)
    cutoff = now - _dt.timedelta(hours=delay_hours)
    newest = seq if at <= cutoff else seq - math.ceil((at - cutoff).total_seconds() / step)

    def end(n):
        return at - _dt.timedelta(seconds=(seq - n) * step)

    if info.get("update_url") == url and info.get("revision"):
        base = info["revision"]
    elif info.get("data_time"):
        then = _dt.datetime.fromisoformat(info["data_time"].replace("Z", "+00:00"))
        if end(newest) <= then:
            return []
        base = seq - math.ceil((at - then).total_seconds() / step)
    else:
        raise RegionError("The library records neither its stream nor its data time. The update delay can't "
                          "be applied.")
    if newest <= base:
        return []
    if url.endswith("/day/") and newest - base > 1:
        return [(n, end(n)) for n in range(base + 1, newest + 1)]
    return [(newest, end(newest))]


def _stream_state(url: str) -> tuple:
    """(sequence number, time) of a replication stream's latest diff, from its state.txt (a few bytes)."""
    req = urllib.request.Request(url + "state.txt", headers={"User-Agent": AGENT})
    with urlopen(req, timeout=30) as r:
        fields = dict(line.split("=", 1) for line in r.read().decode().splitlines() if "=" in line)
    at = _dt.datetime.fromisoformat(fields["timestamp"].replace("\\", "").replace("Z", "+00:00"))
    return int(fields["sequenceNumber"]), at


def planet_url(client: str) -> str:
    return bundle_url(client, PLANET_GOL)


def remote_size(client: str = "cli") -> int | None:
    return geofabrik.remote_size(planet_url(client))


def add_planet(data_dir: str, gol_tool: str | None, yes: bool = False, progress=None, say=print) -> str:
    """Download the planet GOL into <data_dir>/planet.gol; returns its path. It first says what it fetches,
    how big, and the data's licence (through `say`), then asks unless `yes`."""
    data_dir = os.path.abspath(data_dir)
    os.makedirs(data_dir, exist_ok=True)
    target = os.path.join(data_dir, LIBRARY)
    if os.path.exists(target):
        raise RegionError(f"{target} exists already; `bypass update --data {data_dir}` keeps it current.")
    url = planet_url("cli")
    size = geofabrik.remote_size(url)
    if not size:
        raise RegionError("The planet's size couldn't be determined (is download.openplanetdata.com reachable?).")
    part = target + ".part"
    have = os.path.getsize(part) if os.path.exists(part) else 0
    free = shutil.disk_usage(data_dir).free + have
    need = int(size * FREE_SPACE_FACTOR)
    if free < need:
        raise RegionError(f"Not enough disk space: the planet is {size / 1e9:.0f} GB and needs about "
                          f"{need / 1e9:.0f} GB free; {free / 1e9:.0f} GB available in {data_dir}.")
    what = (f"The entire planet from Open Planet Data: {size / 1e9:.0f} GB into {target}"
            + (f" ({have / 1e9:.0f} GB already downloaded; continuing)" if have else "")
            + ". Afterwards `bypass update` applies planet.openstreetmap.org's daily diffs (--hourly or --minutely "
            "for fresher data; a few minutes each on a recent Mac). Each update runs in place, and queries can't "
            "run until it's done; with --copy they go on, but every page a day rewrites needs free space beside the "
            "old file, more than 50 GB")
    say(licence.NOTICE)
    if yes:
        say(f"{what}.")
    confirm(what, yes, RegionError)
    with exclusive(lock_path(data_dir, "planet"), "The planet is being downloaded by another process", RegionError):
        download(url, target, progress)
    info = gol_info(gol_tool, target) if gol_tool else {}
    if gol_tool and not info:
        raise RegionError(f"{target} was downloaded, but `gol info` can't read it. Delete it and try again.")
    write_meta(target, {"source": SOURCE, "region_name": "Planet", "gol_url": PLANET_GOL,
                        "updates_url": PLANET_REPLICATION, "data_time": info.get("data_time"),
                        "revision": info.get("revision"),
                        "added": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    say(f"Added {target} ({os.path.getsize(target) / 1e9:.0f} GB, OSM data as of {info.get('data_time')}). "
        f"Open it with: bypass serve --data {data_dir}. Keep it current with: bypass update --data {data_dir}")
    return target


def stopped_download(data_dir: str) -> dict | None:
    """A planet download that stopped before it finished (its part and ETag kept: running add-planet again
    continues it), for the page's list of stopped downloads: {"stem", "name", "done", "planet"}. None while a running
    process downloads it (its lock), or when there's none."""
    done = partial_download(os.path.join(data_dir, LIBRARY))
    if done is None:
        return None
    if held(lock_path(data_dir, "planet")):
        return None
    return {"stem": "planet", "name": "The entire planet", "done": done, "planet": True}


def discard_download(data_dir: str) -> None:
    """Delete what a stopped planet download left (stopped_download)."""
    for p in _part_files(os.path.join(data_dir, LIBRARY)):
        _unlink(p)


def _part_files(dest: str) -> tuple:
    """(part, its ETag file): what an unfinished download of `dest` keeps for the next run to continue."""
    return dest + ".part", dest + ".part.etag"


def partial_download(dest: str) -> int | None:
    """Bytes of an unfinished download of `dest` that download() would continue, or None."""
    part, tag_file = _part_files(dest)
    return os.path.getsize(part) if os.path.exists(part) and os.path.exists(tag_file) else None


def download(url: str, dest: str, progress=None):
    """Download to dest, continuing a partial download from an earlier run of the same file (If-Range with its
    ETag). On failure the partial file stays, and the next run continues it; if the file on the server was
    replaced meanwhile, the part is deleted and RegionError says so (_start_again)."""
    part, tag_file = _part_files(dest)
    done = partial_download(dest) or 0
    etag = _read(tag_file) if done else None
    total = None
    for attempt in range(MAX_ATTEMPTS):
        if attempt:
            time.sleep(min(RETRY_WAIT_MAX, 2 ** (attempt - 1)))   # a moment for the network or the server to recover
        req = urllib.request.Request(url, headers={"User-Agent": AGENT})
        if done and etag:
            req.add_header("Range", f"bytes={done}-")
            req.add_header("If-Range", etag)
        try:
            with urlopen(req, timeout=60) as r:
                if r.status == 200 and done:              # If-Range failed: the file changed since the part began
                    _start_again(part, tag_file, done, int(r.headers.get("Content-Length") or 0))
                if r.status == 200:                       # from the start: no partial one
                    done, etag = 0, r.headers.get("ETag") or ""
                    with open(tag_file, "w", encoding="utf-8") as f:
                        f.write(etag)
                    total = int(r.headers.get("Content-Length") or 0) or None
                elif r.status == 206:
                    total = int(r.headers.get("Content-Range", "/0").rsplit("/", 1)[-1] or 0) or total
                with open(part, "ab" if done else "wb") as out:
                    done, ended = geofabrik.copy_response(r, out, done, total, progress)
        except (urllib.error.URLError, OSError) as e:
            if not os.path.exists(part):
                raise RegionError(f"Download failed: {e}") from e
            continue                                       # continue from what arrived
        if (total and done >= total) or (total is None and ended):   # without a size, a clean end is the end
            break
    else:
        raise RegionError(f"The download stopped after {done / 1e9:.1f} of {(total or 0) / 1e9:.1f} GB. Run the same "
                          f"command again to continue (the partial file is {part}).")
    os.replace(part, dest)
    os.unlink(tag_file)


def _start_again(part: str, tag_file: str, had: int, size: int):
    """The file on the server was replaced while a partial download of it waited: restarting from byte 0 without a
    word would fetch a whole new planet, and on a line that needs more than a day it would never finish. So stop,
    remove the old part, and leave the decision to a new run, which asks with the new size."""
    for p in (part, tag_file):
        try:
            os.unlink(p)
        except OSError:
            pass
    new = f" ({size / 1e9:.0f} GB)" if size else ""
    raise RegionError(f"The file was replaced by a newer one on the server while it downloaded: the {had / 1e9:.1f} GB "
                      f"already here were of the old one and are deleted. Run the same command again to download the "
                      f"new one{new}.")


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read().strip()
