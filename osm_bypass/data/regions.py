# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Adding a Geofabrik region as a library, and keeping it current. Both run only when someone asks (the CLI, the
page's Map data, the Python API), never unattended.

- add-region: one download of the region's .osm.pbf, checked against Geofabrik's MD5, then
  `gol build -w` (way-node IDs, which is what `gol update` needs; `-u` would add ID indexes that GOL Tool
  2.5.3 never reads, 1-1.6 GB a region). The download is never retried automatically, disk
  space is checked first, and the .pbf is deleted afterwards (updates use diffs, not new downloads). An add that
  stops (Ctrl-C, a server restart, a failed build) keeps what it downloaded; added again, it continues from
  there, or builds again if only the build was left (`pending_adds`).
- update: `gol update` from Geofabrik's replication server, in place or on a copy that replaces the library only
  when complete (update_mode). In place, nothing may have the library open meanwhile (readers and `gol update`
  lock each other out, "Store locked"), so a server closes it and queries get an error until it's done; a copy
  lets them go on, but every page the update rewrites takes new space beside the old file, so it's the default
  only where that costs nothing that matters: a file system that clones (APFS, btrfs, XFS) and plenty of free
  space. `--copy` and `--in-place` (CLI) choose. Updates from local .osc files are not offered: they reset the
  GOL's revision to 0, after which server updates fail.
"""

from __future__ import annotations

import datetime as _dt
import glob
import json
import os
import shutil
import subprocess
import sys
import threading
import time

from osm_bypass import licence
from osm_bypass.data import geofabrik, locks, pagecache
from osm_bypass.data.ask import confirm
from osm_bypass.data.library import gol_info, read_meta, write_meta

GOL_PER_PBF = 2.0               # an updatable GOL vs its .pbf: Luxembourg 48 -> 77 MB, Greater London 130 -> 261 MB
FREE_SPACE_FACTOR = 4.0         # .pbf + GOL (2x) + room for the build
MIN_UPDATE_INTERVAL = 3600      # Geofabrik's diffs are daily; checking more often only costs them requests


class RegionError(Exception):
    pass


def _say(msg: str):
    print(msg, file=sys.stderr, flush=True)


def _progress(done, total):
    if total:
        sys.stderr.write(f"\r  {done / 1e6:7.1f} of {total / 1e6:.1f} MB ({100 * done // total}%)")
    else:
        sys.stderr.write(f"\r  {done / 1e6:7.1f} MB")
    sys.stderr.flush()


def resolve_region(index: geofabrik.RegionIndex, text: str) -> geofabrik.Region:
    hits = index.find(text)
    if not hits:
        raise RegionError(f"No Geofabrik region matches {text!r}. Try `bypass regions <name>`.")
    exact = [r for r in hits if text.lower() in (r.id.lower(), r.name.lower())]
    if len(exact) == 1:
        return exact[0]
    if len(hits) == 1:
        return hits[0]
    names = ", ".join(f"{r.id} ({r.name})" for r in hits[:12])
    raise RegionError(f"{text!r} matches several regions: {names}. Give the ID.")


def add_region(region_text: str, data_dir: str, gol_tool: str, yes: bool = False, keep_pbf: bool = False,
               index: geofabrik.RegionIndex | None = None, progress=None, say=print) -> str:
    """Downloads and builds one Geofabrik region; returns the library's path. It first says what it fetches,
    how big, and the data's licence (through `say`), then asks unless `yes`. `progress(done, total)`
    reports the download."""
    if not gol_tool:
        raise RegionError("GOL Tool (`gol`) not found. Install it with `bypass get-gol-tool`, or put `gol` on PATH.")
    data_dir = os.path.abspath(data_dir)
    os.makedirs(data_dir, exist_ok=True)
    index = index or geofabrik.RegionIndex.load(os.path.join(data_dir, ".cache"))
    region = resolve_region(index, region_text)
    target = os.path.join(data_dir, region.file_stem + ".gol")
    if os.path.exists(target):
        raise RegionError(f"{region.file_stem} is already here. Keep it current with `bypass update`.")
    size = geofabrik.remote_size(region.pbf_url)
    need = int((size or 0) * FREE_SPACE_FACTOR)
    free = shutil.disk_usage(data_dir).free
    if size and free < need:
        raise RegionError(f"Not enough disk space. {region.name} needs about {need / 1e9:.1f} GB free, "
                          f"{free / 1e9:.1f} GB available.")
    src = geofabrik.source_name()
    what = (f"{region.name} ({region.id}): download {size / 1e6:.0f} MB from {src} once, build a library of "
            f"about {size * GOL_PER_PBF / 1e6:.0f} MB in {data_dir}" if size else
            f"{region.name} ({region.id}) from {src} (size unknown) into {data_dir}")
    if geofabrik.is_geofabrik():
        say(f"Geofabrik provides its extracts for free and asks users to download responsibly: {geofabrik.GUIDANCE_URL}")
    say(licence.NOTICE)
    if yes:
        say(f"{what}.")
    confirm(what, yes, RegionError)
    pbf = os.path.join(data_dir, f".{region.file_stem}.download.osm.pbf")
    building = os.path.join(data_dir, f".{region.file_stem}.building.gol")
    with locks.exclusive(locks.lock_path(data_dir, region.file_stem), f"{region.name} is being added already",
                         RegionError):
        _download_and_build(region, size, pbf, building, target, gol_tool, keep_pbf, progress)
    info = gol_info(gol_tool, target)
    meta = {"source": "geofabrik", "region": region.id, "region_name": region.name,     # "geofabrik": a region
            "pbf_url": region.pbf_url, "updates_url": region.updates_url, "outline": region.geometry,  # library,
            "added": _now(), "data_time": info.get("data_time"), "revision": info.get("revision")}    # whatever index
    if not geofabrik.is_geofabrik():           # from another source's index (--region-index): say whose
        meta.update(source_name=geofabrik.source_name(), region_index=geofabrik.index_url())
    write_meta(target, meta)
    _say(f"Added {target} ({os.path.getsize(target) / 1e6:.0f} MB, OSM data as of {info.get('data_time')}).")
    return target


def _download_and_build(region, size, pbf, building, target, gol_tool, keep_pbf, progress):
    """Download (or continue downloading) the region's .osm.pbf, then build the library. What a stop leaves is kept
    for the next try: the partial download (geofabrik.download continues it), or the finished one until the build
    succeeds, so a stopped build only builds again. `.<stem>.pending.json` names the region meanwhile, for the
    page's Continue or Discard (pending_adds)."""
    if os.path.exists(target):                   # another process finished it while we waited for the lock
        raise RegionError(f"{region.file_stem} was added meanwhile.")
    pending = _pending_path(os.path.dirname(target), region.file_stem)
    with open(pending, "w", encoding="utf-8") as f:
        json.dump({"region": region.id, "name": region.name, "bytes": size}, f)
    try:
        if not os.path.exists(pbf):              # downloaded already by a try whose build didn't finish
            _say(f"Downloading {region.pbf_url}")
            t = time.time()
            geofabrik.download(region.pbf_url, pbf, size, progress or _progress)
            _say(f"\n  done in {time.time() - t:.0f} s.")
        elif progress:
            progress(1, 1)
        _say("Building the library (gol build -w)...")
        r = subprocess.run([gol_tool, "build", building, pbf, "-w", "-Y", "-q"], capture_output=True, text=True)
        if r.returncode != 0:
            raise RegionError("Build failed: " + _explain((r.stdout + r.stderr).strip().splitlines()[-1]) +
                              ". Trying again skips the download.")
        os.replace(building, target)
    except geofabrik.DownloadError as e:
        raise RegionError(f"Download failed: {e}.") from e
    finally:
        for p in [building, building + ".journal"]:
            _unlink(p)
    if not keep_pbf:
        _unlink(pbf)
    _unlink(pending)


def _pending_path(data_dir: str, stem: str) -> str:
    return os.path.join(data_dir, f".{stem}.pending.json")


def pending_adds(data_dir: str) -> list:
    """Regions whose add stopped before it finished (a server restart, a failed build), with what's left for the
    next try: [{"stem", "region", "name", "bytes", "done", "downloaded"}], `done` the bytes downloaded,
    `downloaded` True when only the build is left. A note with neither a download nor a part to continue is
    deleted. A region whose lock a running process holds is
    being added now and isn't listed."""
    out = []
    for path in sorted(glob.glob(os.path.join(data_dir, ".*.pending.json"))):
        stem = os.path.basename(path)[1:-len(".pending.json")]
        if locks.held(locks.lock_path(data_dir, stem)):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                p = json.load(f)
        except (OSError, ValueError):
            continue
        pbf = os.path.join(data_dir, f".{stem}.download.osm.pbf")
        done = os.path.getsize(pbf) if os.path.exists(pbf) else geofabrik.partial_download(pbf)
        if done is None:
            _unlink(path)                        # nothing left to continue from
            continue
        out.append({"stem": stem, "region": p.get("region"), "name": p.get("name"), "bytes": p.get("bytes"),
                    "done": done, "downloaded": os.path.exists(pbf)})
    return out


def discard_pending(data_dir: str, stem: str) -> None:
    """Delete what a stopped add left (pending_adds): the partial or finished download and its notes."""
    pbf = os.path.join(data_dir, f".{stem}.download.osm.pbf")
    for p in (pbf, pbf + ".part", pbf + ".part.json", _pending_path(data_dir, stem)):
        _unlink(p)


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def update_library(path: str, gol_tool: str, force: bool = False, hourly: bool = False,
                   minutely: bool = False, show_progress: bool = False, in_place: bool | None = None,
                   ui: "UpdateUI | None" = None) -> str:
    """Brings one library up to date from its replication server. Returns the result: a line per step (per day and
    stream for the planet), and one more if the place index was rebuilt. The planet (planet.py) takes planet.osm.org's
    daily diffs, then hourly ones with `hourly`, then hourly and minutely ones with `minutely`. `show_progress`
    (`bypass update` in a terminal): GOL Tool writes its progress to the terminal. `in_place`: True (`--in-place`) on
    the library itself, False (`--copy`) on a copy even where it costs the library's size again, None update_mode's
    choice. In place, `gol update` refuses ("Store locked") if any reader has the library open.
    Afterwards a big library's place index is rebuilt if it's a week old (places.rebuild_if_due). `ui`: the server's
    hooks (UpdateUI): GOL Tool's progress into the page, and the open library reopened after each swap."""
    if in_place is None:
        in_place = update_mode(path) == "in place"
    before = read_meta(path).get("updated")
    result = _update_library(path, gol_tool, force, hourly, minutely, show_progress, in_place, ui or UpdateUI())
    if read_meta(path).get("updated") != before:      # something was applied (_run_gol_update records when)
        from osm_bypass.geocoding import places
        log = (lambda m: print(m, file=sys.stderr, flush=True)) if show_progress else None
        note = places.rebuild_if_due(os.path.abspath(path), log=log)
        if note:
            result += "\n" + note
    return result


COPY_SHARE = 0.25               # a copy is the default if a step's new pages take at most this share of the free space


def update_mode(path: str) -> str:
    """"copy" or "in place": how an update runs when nobody chose: in place, except where a copy has no real
    disadvantage. A copy keeps queries running, but each page the update rewrites takes a new block beside the old
    file until the swap: the whole library again without copy-on-write (ext4, NTFS), and on a clone everything a step
    rewrites, where in place reuses the file's own free pages (a planet day rewrites about a quarter of its tiles,
    more than 50 GB, while the file has tens of GB free inside). So a copy only where the file system clones and a
    step's new pages fit in COPY_SHARE of the free space: what the last step on a copy took, or all the free space
    a step used before the disk ran full (`update_step_bytes`), or until one is measured the library's size (a run
    can rewrite every tile; regions catch up in one run however far behind)."""
    folder = os.path.dirname(os.path.abspath(path))
    if not clones(folder):
        return "in place"
    need = read_meta(path).get("update_step_bytes") or os.path.getsize(path)
    return "copy" if need <= COPY_SHARE * shutil.disk_usage(folder).free else "in place"


_CLONES: dict = {}


def clones(folder: str) -> bool:
    """Can this folder's file system clone a file (copy-on-write, no new space)? Tried once per folder with a small
    file, the way _clone copies; never on Windows (NTFS can't; ReFS's block cloning isn't reachable from cp)."""
    folder = os.path.abspath(folder)
    if folder not in _CLONES:
        ok = False
        if os.name != "nt":
            src = os.path.join(folder, f".clone-test-{os.getpid()}")
            dst = src + "-copy"
            try:
                with open(src, "wb") as f:
                    f.write(b"x" * 4096)
                ok = _try_clone(src, dst)
            except OSError:
                pass
            finally:
                _unlink(src)
                _unlink(dst)
        _CLONES[folder] = ok
    return _CLONES[folder]


class UpdateUI:
    """Hooks for an update run by the server (server.regions._update); these defaults are the command line's.
    - run(cmd): GOL Tool's command, returning (exit code, its output); the server streams it into the page.
    - step(text): a step begins ("day 2 of 4, to 2026-11-24 00:00").
    - swapped(path): the library was replaced by the updated copy. A server must reopen it now: until it does, the
      old file's space isn't freed (the engine keeps it open), and a catch-up of several days needs two days'
      rewrites free instead of one."""

    streams = False                     # True: run() shows GOL Tool's progress, so its last line isn't the summary

    def run(self, cmd):
        r = subprocess.run(cmd + ["-q"], capture_output=True, text=True)
        return r.returncode, (r.stdout + r.stderr).strip()

    def step(self, text):
        pass

    def swapped(self, path):
        pass


def _update_library(path, gol_tool, force, hourly, minutely, show_progress, in_place, ui) -> str:
    if not gol_tool:
        raise RegionError("GOL Tool (`gol`) not found.")
    path = os.path.abspath(path)
    name = os.path.basename(path)[:-4]
    if not os.path.isfile(path):
        raise RegionError(f"{name}: no library at {path}. Pass --data <folder> (the folder that holds {name}.gol).")
    info = gol_info(gol_tool, path)
    if not info:
        raise RegionError(f"{name}: `gol info` couldn't read {path}.")
    if not info.get("updatable"):
        why = ("it has no replication URL (built from a file without replication info)" if info.get("update_url") is None
               and "update_url" in info else "built without way-node IDs")
        raise RegionError(f"{name}: not updatable ({why}). Rebuild it with add-region.")
    if info.get("revision") == 0:
        raise RegionError(f"{name} can't be updated. Add it again.")      # revision 0: updated from local files
    meta = read_meta(path)
    last = meta.get("last_check_epoch", 0)
    if not force and time.time() - last < MIN_UPDATE_INTERVAL:
        return f"{name}: checked {int((time.time() - last) / 60)} min ago; skipping (--force checks anyway)."
    folder = os.path.dirname(path)
    with locks.exclusive(locks.lock_path(folder, name), f"{name} is being updated by another process", RegionError):
        meta = read_meta(path)          # again: another process may have finished an update meanwhile
        if not force and time.time() - meta.get("last_check_epoch", 0) < MIN_UPDATE_INTERVAL:
            return f"{name}: another process has just checked it; skipping."
        for old in (glob.glob(os.path.join(folder, f".{name}.updating-*.gol"))             # left by a process that died
                    + glob.glob(os.path.join(folder, f".{name}.updating-*.gol.journal"))   # or a GOL Tool that crashed
                    + glob.glob(os.path.join(folder, f".{name}.updating-*-update.gob"))):  # and by earlier versions
            os.unlink(old)
        need, free = meta.get("update_step_bytes") or 0, shutil.disk_usage(folder).free
        if not in_place and need and free < need * _STEP_MARGIN:
            raise RegionError(f"Not enough space to update {name}. Needs about {need * _STEP_MARGIN / 1e9:.0f} GB "
                              f"free, {free / 1e9:.0f} GB available.")
        if meta.get("source") == "planet":
            from osm_bypass.data.planet import daily_steps, delayed_steps, streams
            urls, done = streams(hourly, minutely), []
            delay = meta.get("update_delay_hours") or 0
            for url in urls:
                now = gol_info(gol_tool, path)
                if delay:
                    try:
                        targets = delayed_steps(now, url, delay)
                    except RegionError as e:
                        raise RegionError(f"{name}: {e}") from e
                    if not targets:
                        kind = {"day": "daily", "hour": "hourly", "minute": "minutely"}[url.rstrip("/").rsplit("/", 1)[-1]]
                        done.append(f"{name}: no {kind} changes to apply yet ({delay:g} h update delay).")
                        continue
                    if len(targets) == 1 and show_progress:
                        print(f"{name}: applying changes up to {targets[0][1]:%Y-%m-%d %H:%M} UTC "
                              f"({delay:g} h update delay).", file=sys.stderr, flush=True)
                else:
                    targets = daily_steps(now, url) if url.endswith("/day/") else [(None, None)]
                if len(targets) > 1 and show_progress:
                    print(f"{name}: {len(targets)} days behind; catching up one day per run, so each run needs free "
                          f"space for one day's changes" + ("" if in_place else
                          " (in place reuses it between runs)") + ".", file=sys.stderr, flush=True)
                if len(targets) > 1 and show_progress:
                    print(f"{name}: (GOL Tool's own \"to\" line shows the newest diff's date on every day; each "
                          "day's real end is in the \"day N of M\" line.)", file=sys.stderr, flush=True)
                for i, (target, until) in enumerate(targets):
                    step = (f"day {i + 1} of {len(targets)}, to {until:%Y-%m-%d %H:%M}" if len(targets) > 1 else None)
                    ui.step(step or "latest changes")
                    done.append(_run_gol_update(path, name, now if i == 0 else gol_info(gol_tool, path), meta,
                                                gol_tool, url, show_progress, in_place, revision=target, step=step,
                                                ui=ui))
            return "\n".join(done)
        # a GOL built from a PBF that names no diffs (OSM France's extracts, say) follows the stream its region
        # index gave; GOL Tool then keeps that URL in the GOL
        url = None if info.get("update_url") else meta.get("updates_url")
        return _run_gol_update(path, name, info, meta, gol_tool, url, show_progress=show_progress,
                               in_place=in_place, ui=ui)


def replace_library(new: str, path: str) -> None:
    """Swap a complete copy in for the library. Windows refuses while another program has the library open (a
    server, an MCP server, a Library in a Python session): then say so, instead of a bare permission error."""
    try:
        os.replace(new, path)
    except PermissionError as e:
        if os.name != "nt":
            raise
        raise RegionError(f"{os.path.basename(path)} is open in another program. Close it and try again.") from e


def _run_gol_update(path, name, info, meta, gol_tool, url: str | None = None, show_progress: bool = False,
                    in_place: bool = False, revision: int | None = None, step: str | None = None,
                    ui: UpdateUI | None = None) -> str:
    """One `gol update` run: on the library itself (`in_place`), or on a copy that replaces the library when
    complete. `url`: a replication stream to use instead of the one the GOL records (GOL Tool then finds the
    starting diff by the GOL's timestamp). With `show_progress`, GOL Tool writes to the terminal (its progress
    bar), so its output can't be read: "up to date" is then an unchanged revision, and a failure points to GOL
    Tool's message above. `revision`: stop at that diff of the stream (`gol update -r`); `step` names it in the
    messages ("day 3 of 10"). `ui` (UpdateUI) runs GOL Tool when its output isn't shown in a terminal, and is told
    when the copy has replaced the library. Records the outcome in the library's .gol.json (revision, last check,
    a step's disk use, a failure) and raises RegionError on failure, naming a full disk."""
    work = path if in_place else os.path.join(os.path.dirname(path), f".{name}.updating-{os.getpid()}.gol")
    try:
        if not in_place:
            _clone(path, work)
        cmd = [gol_tool, "update", work] + ([url] if url else []) + (["-r", str(revision)] if revision else [])
        disk = _DiskWatch(os.path.dirname(path))
        if show_progress:
            how = ("in place; nothing else can open the library until it's done" if in_place
                   else "on a copy; the library is replaced when it's complete")
            print(f"{name}: " + (f"{step}: " if step else "") + "gol update" + (f" from {url}" if url else "")
                  + f" ({how}) …", file=sys.stderr, flush=True)
            r = subprocess.run(cmd)
            out = ""
            last_line = f"GOL Tool exited with code {r.returncode} (its message is above)."
        else:
            code, out = (ui or UpdateUI()).run(cmd)
            r = subprocess.CompletedProcess(cmd, code)
            last_line = out.splitlines()[-1] if out else ""
        used, full = disk.stop()
        if r.returncode != 0:
            why = _explain(last_line, in_place)
            if full:                         # GOL Tool aborts (-6) without saying the disk is full
                meta["update_step_bytes"] = max(meta.get("update_step_bytes") or 0, disk.free_before)
                why = (f"the disk ran full: it used all {disk.free_before / 1e9:.0f} GB that were free, and a step "
                       f"needs more ({why})")
            meta.update(last_failure_epoch=time.time(), last_failure=why)
            write_meta(path, meta)
            hint = (f" If GOL Tool said \"Store locked\": {_IN_PLACE_LOCKED}" if in_place and show_progress else "")
            raise RegionError(f"{name}: update failed: {meta['last_failure']}{hint}")
        meta["last_check_epoch"] = time.time()
        if not in_place and used:
            meta["update_step_bytes"] = used   # what a step on a copy took: the next update checks for it first
        meta.pop("last_failure_epoch", None)
        meta.pop("last_failure", None)
        streamed = show_progress or bool(ui and ui.streams)
        new = gol_info(gol_tool, work) if streamed else None
        if "No updates available" in out or (new is not None and new.get("revision") == info.get("revision")):
            write_meta(path, meta)
            return f"{name} is up to date (data as of {_when(info.get('data_time'))})."
        if not in_place:
            pagecache.warm_like(path, work)  # the readers' cached pages, so queries don't start cold
            replace_library(work, path)      # readers that have the old file open keep reading it
            (ui or UpdateUI()).swapped(path)  # a server reopens it, so the old file's space is freed now
        new = gol_info(gol_tool, path)
        meta.update(revision=new.get("revision"), data_time=new.get("data_time"), updated=_now())
        write_meta(path, meta)
        return f"Updated {name}. Data as of {_when(new.get('data_time'))}" + (f" ({step})." if step else ".")
    finally:
        # gol update leaves the changes it fetched as <gol>-update.gob; the copy goes too (with the journal a crashed
        # GOL Tool leaves), never the library. In place, a journal with content is kept for the rollback, but an
        # empty one goes: it holds nothing to roll back, and GeoDesk hangs opening a GOL next to one.
        journal = work + ".journal"
        empty_journal = os.path.isfile(journal) and os.path.getsize(journal) == 0
        for left in ([] if in_place else [work, journal]) + ([journal] if in_place and empty_journal else []) \
                + [work[:-4] + "-update.gob"]:
            try:
                os.unlink(left)
            except OSError:
                pass


_STEP_MARGIN = 1.15             # free space asked for beyond what the last update step took (days differ)
_DISK_FULL = 1_000_000_000       # less free than this when a step fails: the disk ran full


class _DiskWatch:
    """How much free space an update step took: the free space sampled every few seconds while GOL Tool runs (a
    copy's rewrites are freed when it's deleted, so only the lowest point tells). stop() -> (bytes used at the
    peak, whether the disk ran full)."""

    def __init__(self, folder: str, every: float = 2.0):
        self.folder, self.every = folder, every
        self.free_before = self.low = shutil.disk_usage(folder).free
        self._done = threading.Event()
        self._t = threading.Thread(target=self._watch, daemon=True)
        self._t.start()

    def _watch(self):
        while not self._done.wait(self.every):
            self._sample()

    def _sample(self):
        try:
            self.low = min(self.low, shutil.disk_usage(self.folder).free)
        except OSError:
            pass

    def stop(self) -> tuple:
        self._sample()
        self._done.set()
        return max(0, self.free_before - self.low), self.low < _DISK_FULL


def clean_loading_files(folder: str) -> None:
    """Remove the copies a load writes (`.<lib>.loading.gol` from the server, `.<lib>.loading-<pid>.gol` from the
    command line and the Python API) when they were left by an interrupted load: only a library whose lock no
    running process holds, so a second server on the folder doesn't delete the first one's download."""
    for path in glob.glob(os.path.join(folder, ".*.loading*.gol")) + glob.glob(os.path.join(folder, ".*.loading*.gol.journal")):
        lib = os.path.basename(path)[1:].split(".loading", 1)[0]
        if not locks.held(locks.lock_path(folder, lib)):
            try:
                os.unlink(path)
            except OSError:
                pass


def _clone(src: str, dst: str):
    """A copy that costs no space: on macOS (APFS) `cp -c`, elsewhere `cp --reflink=always` (btrfs, XFS, and
    others with copy-on-write); else a plain copy, which needs as much free space again and takes a while for a
    big library. Only macOS's cp gets `-c`: GNU cp reads it as --preserve=context (SELinux)."""
    _unlink(dst)
    if not _try_clone(src, dst):
        shutil.copyfile(src, dst)


def _try_clone(src: str, dst: str) -> bool:
    """Clone src to dst with copy-on-write (`cp -c` on macOS, `cp --reflink=always` elsewhere); False where the
    file system or the system can't (never tried on Windows)."""
    if os.name == "nt":
        return False
    cmd = ["cp", "-c", src, dst] if sys.platform == "darwin" else ["cp", "--reflink=always", src, dst]
    try:
        return subprocess.run(cmd, capture_output=True).returncode == 0
    except OSError:
        return False


_IN_PLACE_LOCKED = ("something has the library open. Update it from the page of the `bypass serve` using it "
                    "(Map data: it closes the library meanwhile), or stop that server or MCP server"
                    # on Windows a copy can't replace a file another process has open
                    + ("." if os.name == "nt" else ", or run the update with --copy, which keeps queries running and "
                       "needs free space for its changes."))


def _explain(line: str, in_place: bool = False) -> str:
    line = line.strip().lstrip("-─ ").strip()          # GOL Tool prefixes errors with " ------- "
    if "Could not establish connection" in line:
        return (line + " (GOL Tool connects directly and doesn't use HTTPS_PROXY; run the update where it can "
                "reach download.geofabrik.de)")
    if "404" in line:
        return line + ". The changes it needs are gone. Delete it and add the region again"
    if "Store locked" in line:
        return line + (". Another program has the library open. Close it, or update from that program" if in_place
                       else " (another gol command is using the copy; try again when it has finished)")
    return line


def _when(data_time) -> str:
    """A data time as the messages say it: "2026-11-25 20:00" from "2026-11-25T20:00:00Z"."""
    return str(data_time or "unknown")[:16].replace("T", " ")


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
