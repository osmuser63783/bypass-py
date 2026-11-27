# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
import argparse
import json
import os
import sys

from osm_bypass import Engine, QLError, __version__, licence
from osm_bypass.data.folders import DATA_HELP, data_folder, library_path



_REGION_INDEX_HELP = ("the region index to use, a URL or a file in Geofabrik's format (GeoJSON features with id, name, "
                      "parent, urls.pbf, urls.updates and the outline; default: Geofabrik's, "
                      "https://download.geofabrik.de/index-v1.json)")


def _use_region_index(url):
    from osm_bypass.data import geofabrik
    geofabrik.configure(url)

def _port(text: str) -> int:
    """--port: a TCP port, 0-65535 (0: any free one)."""
    try:
        n = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} isn't a port number") from None
    if not 0 <= n <= 65535:
        raise argparse.ArgumentTypeError(f"{n} isn't a port: they go from 0 to 65535")
    return n


def serve_main(argv) -> int:
    ap = argparse.ArgumentParser(prog="bypass serve", epilog=licence.NOTICE,
                                 description="Serve an Overpass-compatible API and the web UI on localhost")
    ap.add_argument("--gol", help="a .gol file to open, or a library's name in ~/.osm-bypass/libraries")
    ap.add_argument("--data", help="folder of libraries (default: ~/.osm-bypass/libraries): opens the one last opened "
                                   "in the page, else the newest; without any, the page offers to load an area or add "
                                   "the planet")
    ap.add_argument("--host", default="127.0.0.1", help="interface to bind (default: 127.0.0.1, local only). On another interface the Overpass API answers the network; the page and its library endpoints still answer only this computer")
    ap.add_argument("--port", type=_port, default=8765)
    ap.add_argument("--open", action="store_true", help="open the page in the browser once it's served; if Bypass "
                                                       "is already serving on --port, just open it (the desktop "
                                                       "shortcut's way)")
    ap.add_argument("--bundle", help="GOB bundle (URL or file) the page loads areas from (default with --data: "
                                     "Open Planet Data's planet bundle, which loads any box worldwide)")
    ap.add_argument("--no-bundle", action="store_true", help="don't offer to load areas from a bundle")
    ap.add_argument("--no-regions", action="store_true", help="don't offer whole regions in the page (by default "
                    "Geofabrik's: downloaded once, then kept current with their daily diffs)")
    ap.add_argument("--region-index", help=_REGION_INDEX_HELP)
    ap.add_argument("--gol-tool", help="path to GOL Tool (default: `gol` on PATH, or the one `bypass get-gol-tool` installed)")
    ap.add_argument("--ignore-timeouts", action="store_true", help="run every query to the end, whatever its "
                    "[timeout:] (QuickOSM's map presets always ask for 25 s); Stop, or a client that hangs up, still "
                    "ends one")
    ap.add_argument("--meta-as-body", action="store_true", help="answer `out meta` as `out body`, without "
                    "versions, timestamps or users (the library has none), for read-only programs that ask for "
                    "them out of habit, such as Ortho4XP; editors such as JOSM still can't upload what they load")
    ap.add_argument("--max-memory", type=int, metavar="MB", help="most memory one query may add before it stops "
                    "with Overpass's \"Query ran out of memory\" (default: half this computer's RAM)")
    ap.add_argument("--max-load-area", type=float, default=4.0, help="largest area one load may cover, in square "
                                                                      "degrees (default 4)")
    a = ap.parse_args(argv)
    if a.gol and a.data:
        ap.error("pass --gol <file> or --data <folder>, not both")
    if a.gol:
        a.gol = library_path(a.gol)                 # a .gol file, or a library's name in the default folder
    else:
        a.data = data_folder(a.data)
    from osm_bypass.data import bundle_areas
    from osm_bypass.server.server import pick_library, serve
    gol = a.gol or pick_library(a.data)
    if a.no_bundle:
        a.bundle = None
    elif a.bundle or a.data:
        a.bundle = bundle_areas.bundle_url("server", a.bundle or bundle_areas.PLANET_BUNDLE)
    if a.gol and not a.bundle and not os.path.exists(a.gol if a.gol.endswith(".gol") else a.gol + ".gol"):
        ap.error(f"{a.gol} does not exist (use --data <folder> to start without one, or --bundle to load areas)")
    _use_region_index(a.region_index)
    try:
        return serve(gol, host=a.host, port=a.port, bundle=a.bundle, gol_tool=a.gol_tool,
                     max_load_deg2=a.max_load_area, geofabrik=not a.no_regions, ignore_timeouts=a.ignore_timeouts,
                     meta_as_body=a.meta_as_body, max_memory_mb=a.max_memory, open_page=a.open) or 0
    except OSError as e:                     # most often the port: another server (or bypass serve) has it
        from osm_bypass.server.server import bypass_at, open_in_browser
        if a.open and bypass_at(a.port):     # the shortcut double-clicked again: the running one's page
            print(f"Bypass is already running on port {a.port}: opening its page.")
            open_in_browser(a.port)
            return 0
        print(f"error: can't serve on {a.host}:{a.port}: {e.strerror or e}. Pick another port with --port.",
              file=sys.stderr)
        return 1


def add_region_main(argv) -> int:
    ap = argparse.ArgumentParser(prog="bypass add-region", epilog=licence.NOTICE, description="Download one Geofabrik region once "
                                 "and build an updatable library (GOL with way-node IDs) from it.")
    ap.add_argument("region", help="Geofabrik region ID or name, e.g. greater-london (see `bypass regions`)")
    ap.add_argument("--data", default=None, help=DATA_HELP)
    ap.add_argument("--yes", "-y", action="store_true", help="don't ask before downloading")
    ap.add_argument("--keep-pbf", action="store_true", help="keep the downloaded .osm.pbf")
    ap.add_argument("--region-index", help=_REGION_INDEX_HELP)
    ap.add_argument("--gol-tool", help="GOL Tool's path (default: `gol` on PATH or the one Bypass installed)")
    a = ap.parse_args(argv)
    a.data = data_folder(a.data)
    _use_region_index(a.region_index)
    from osm_bypass.data import goltool
    from osm_bypass.data.regions import RegionError, add_region
    try:
        tool = goltool.find_or_install(a.gol_tool, a.yes)
        add_region(a.region, a.data, tool, a.yes, a.keep_pbf)
    except (RegionError, goltool.GolToolError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


def load_area_main(argv) -> int:
    ap = argparse.ArgumentParser(prog="bypass load-area", epilog=licence.NOTICE, description="Load a box from Open "
                                 "Planet Data's planet bundle (or another bundle) into a library: only the tiles it needs, no build. It is loaded again in full after "
                                 "each daily release of the bundle (`bypass update`); only a planet library follows "
                                 "small daily diffs.")
    ap.add_argument("bbox", help="south,west,north,east in degrees, e.g. 52.51,13.37,52.53,13.41")
    ap.add_argument("--data", default=None, help=DATA_HELP)
    ap.add_argument("--library", default="areas", help="library name (default: areas); more boxes can go into one")
    ap.add_argument("--bundle", default=None, help="bundle URL or file (default: Open Planet Data's planet bundle)")
    ap.add_argument("--yes", "-y", action="store_true", help="don't ask before downloading")
    ap.add_argument("--gol-tool", help="GOL Tool's path (default: `gol` on PATH or the one Bypass installed)")
    a = ap.parse_args(argv)
    a.data = data_folder(a.data)
    from osm_bypass.data import bundle as gob, bundle_areas, goltool
    from osm_bypass.data.ask import confirm
    from osm_bypass.data.regions import RegionError
    try:
        box = bundle_areas.check_box(a.bbox.split(","))
    except ValueError as e:
        ap.error(str(e))
    url = bundle_areas.bundle_url("cli", a.bundle or bundle_areas.PLANET_BUNDLE)
    gol = os.path.join(a.data, a.library + ".gol")
    try:
        tool = goltool.find_or_install(a.gol_tool, a.yes)
        info = gob.read_bundle(url)
        p = bundle_areas.plan(gol, info, box)
        n_areas = len(p["boxes"])
        what = ("all its areas again from the newest release, plus this one" if p.get("replaces_release")
                else "this area" if not p["fresh"] or n_areas == 1 else "its areas")
        print(f"{a.library}: {what}: {p['tiles']} tiles, about {p['download_bytes'] / 1e6:.0f} MB from "
              f"{url.split('?')[0]} (release {info.revision}), about {p['disk_bytes'] / 1e6:.0f} MB on disk.")
        print(licence.NOTICE)
        if not p["tiles"]:
            print("Nothing to download: the area is loaded already.")
            return 0
        try:
            confirm("Download it", a.yes, RegionError)
        except RegionError as ex:
            print(f"{ex} Nothing downloaded.")
            return 1
        print(bundle_areas.load(gol, box, tool, url, info=info))
        print("It is loaded again in full after each daily release (`bypass update`); only a planet library "
              "follows small daily diffs.")
    except (RegionError, goltool.GolToolError, OSError, ValueError) as ex:
        print(f"error: {ex}", file=sys.stderr)
        return 1
    return 0


def add_planet_main(argv) -> int:
    ap = argparse.ArgumentParser(prog="bypass add-planet", epilog=licence.NOTICE, description="Download the entire planet once as one "
                                 "library (Open Planet Data's planet GOL, about 141 GB, with way-node IDs) into "
                                 "<data>/planet.gol. An interrupted download continues when run again. Afterwards "
                                 "`bypass update` keeps it current with planet.openstreetmap.org's daily diffs (--hourly or --minutely for "
                                 "fresher data).")
    ap.add_argument("--data", default=None, help=DATA_HELP)
    ap.add_argument("--yes", "-y", action="store_true", help="don't ask before downloading")
    ap.add_argument("--gol-tool", help="GOL Tool's path (default: `gol` on PATH or the one Bypass installed)")
    a = ap.parse_args(argv)
    a.data = data_folder(a.data)
    from osm_bypass.data import goltool, planet
    from osm_bypass.data.regions import RegionError

    def progress(done, total):
        if total:
            print(f"\r{done / 1e9:6.1f} of {total / 1e9:.0f} GB ({100 * done / total:4.1f}%)", end="", flush=True)
    try:
        tool = goltool.find_or_install(a.gol_tool, a.yes)
        path = planet.add_planet(a.data, tool, a.yes, progress=progress)
        print("\nBuilding the planet's place index for {{geocodeArea}} (about 4 minutes on an SSD, much longer on a hard disk) ...")
        from osm_bypass.geocoding import places
        places.main([path])
    except (RegionError, goltool.GolToolError) as e:
        print(f"\nerror: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped. Run the same command again to continue the download.", file=sys.stderr)
        return 1
    return 0


def build_place_index_main(argv) -> int:
    ap = argparse.ArgumentParser(prog="bypass build-place-index", epilog=licence.NOTICE, description="Build the place "
                                 "index of libraries (place and boundary names, saved next to each as "
                                 "<library>.gol.places.sqlite), which {{geocodeArea}} and areas by name use on "
                                 "libraries over 2 GB (the planet): for the planet about 4 minutes on an SSD, much longer on a hard disk. Smaller libraries build theirs on first use, "
                                 "and servers build a missing one in the background.")
    ap.add_argument("libraries", nargs="+", help=".gol files")
    from osm_bypass.geocoding import places
    return places.main(ap.parse_args(argv).libraries)


def shortcut_main(argv) -> int:
    ap = argparse.ArgumentParser(prog="bypass shortcut", description="Put a Bypass shortcut on the desktop (and, on "
                                 "Linux, in the applications menu): it starts `bypass serve --open`, in a window that "
                                 "stops Bypass when it's closed.")
    ap.add_argument("--data", default=None, help=DATA_HELP + ", which the shortcut serves")
    ap.add_argument("--remove", action="store_true", help="delete the shortcut instead")
    a = ap.parse_args(argv)
    from osm_bypass.server import shortcut
    try:
        paths = shortcut.remove() if a.remove else shortcut.create(a.data)
    except (shortcut.ShortcutError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if a.remove:
        print("Removed " + ", ".join(paths) + "." if paths else "There was no Bypass shortcut.")
    else:
        print("Made " + " and ".join(paths) + ". Double-click it to start Bypass; close its window to stop it.")
    return 0


def get_gol_tool_main(argv) -> int:
    ap = argparse.ArgumentParser(prog="bypass get-gol-tool", description="Download GOL Tool, GeoDesk's "
                                 "command-line tool that builds and updates libraries, into ~/.osm-bypass "
                                 "(once; checked against the SHA-256 GeoDesk published).")
    ap.add_argument("--yes", "-y", action="store_true", help="don't ask before downloading")
    a = ap.parse_args(argv)
    from osm_bypass.data import goltool
    try:
        goltool.install(a.yes)
    except goltool.GolToolError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


MAX_BUNDLE_DELAY = 23   # bundle_areas.MAX_DELAY_HOURS (not imported at module level: the CLI starts fast)


def set_update_delay(path: str, hours: float) -> str:
    """Save the update delay with a library (`update_delay_hours` in its .gol.json); 0 removes it."""
    from osm_bypass.data.library import read_meta, write_meta
    from osm_bypass.data.regions import RegionError
    name, meta = os.path.basename(path)[:-4], read_meta(path)
    if meta.get("source") not in ("planet", "bundle"):
        raise RegionError(f"{name}: an update delay works for the planet and for areas from the planet bundle.")
    if meta.get("source") == "bundle" and hours > MAX_BUNDLE_DELAY:
        raise RegionError(f"{name}: an area from the planet bundle can wait at most {MAX_BUNDLE_DELAY} hours (a new "
                          "release comes daily and replaces the last).")
    if hours:
        meta["update_delay_hours"] = hours
    else:
        meta.pop("update_delay_hours", None)
        meta.pop("wait_until_epoch", None)
    write_meta(path, meta)
    return (f"{name}: changes now reach it once they are {hours:g} h old." if hours
            else f"{name}: no update delay.")


def update_main(argv) -> int:
    ap = argparse.ArgumentParser(prog="bypass update", epilog=licence.NOTICE, description="Bring libraries up to date with small "
                                 "diffs from their replication server: on a copy that replaces the library when "
                                 "complete, so running servers keep working, where the file system clones files "
                                 "(APFS, btrfs, XFS) and there's plenty of free space; else in place, while nothing "
                                 "else has the library open.")
    ap.add_argument("libraries", nargs="*", help="library names or .gol paths (default: all updatable in --data, "
                                                 "and those loaded from a bundle, which are loaded again after a new release)")
    ap.add_argument("--data", default=None, help=DATA_HELP)
    ap.add_argument("--force", action="store_true", help="check even if checked within the last hour (diffs) or day "
                    "(areas from the planet bundle)")
    ap.add_argument("--hourly", action="store_true", help="the planet: after the daily diffs (the default), also "
                                                         "the hourly ones, up to the last hour (a few minutes of "
                                                         "CPU a run on the planet, on a recent Mac)")
    ap.add_argument("--minutely", action="store_true", help="the planet: after the daily and hourly diffs, also the "
                                                           "minutely ones, up to the last minute (a few minutes of "
                                                           "CPU a run on the planet, on a recent Mac)")
    ap.add_argument("--delay", type=float, metavar="HOURS",
                    help="keep the libraries at least HOURS behind OpenStreetMap from now on, so vandalism can be "
                         "noticed and reverted before it arrives (saved with each library; 0 turns it off; "
                         "default: no delay). Works for the planet and for areas from the planet bundle (at most "
                         f"{MAX_BUNDLE_DELAY} hours: a new release comes daily and replaces the last)")
    how = ap.add_mutually_exclusive_group()
    how.add_argument("--in-place", dest="in_place", action="store_const", const=True, default=None,
                     help="update the library itself, even where a copy would be free. Nothing else may have it "
                          "open: update it from the server's page, or stop the server, first")
    how.add_argument("--copy", dest="in_place", action="store_const", const=False,
                     help="update a copy that replaces the library when complete, so servers using it keep "
                          "answering, even where it costs the library's size again in free space (ext4, NTFS) or "
                          "more than a quarter of the free space. A planet more than a day behind is caught up one "
                          "daily diff per run either way")
    ap.add_argument("--gol-tool", help="GOL Tool's path (default: `gol` on PATH or the one Bypass installed)")
    ap.add_argument("--yes", action="store_true", help="download GOL Tool without asking if it isn't installed "
                                                     "(for runs without a terminal, such as cron)")
    a = ap.parse_args(argv)
    a.data = data_folder(a.data)
    import glob
    from osm_bypass.data import goltool
    from osm_bypass.data.library import read_meta
    from osm_bypass.data.regions import RegionError
    from osm_bypass.data.updates import update_one, updatable
    if a.delay is not None and a.delay < 0:
        ap.error("--delay takes a number of hours, 0 or more")
    try:
        tool = goltool.find_or_install(a.gol_tool, a.yes)
    except goltool.GolToolError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if a.libraries:
        paths = [p if p.endswith(".gol") else os.path.join(a.data, p + ".gol") for p in a.libraries]
    else:
        paths = [p for p in sorted(glob.glob(os.path.join(a.data, "*.gol")))
                 if not os.path.basename(p).startswith(".") and updatable(p, tool)]
        if not paths:
            print(f"No updatable libraries in {a.data}.", file=sys.stderr)
            return 1
    status = 0
    for p in paths:
        try:
            if a.delay is not None and (a.libraries or read_meta(p).get("source") in ("planet", "bundle")):
                print(set_update_delay(p, a.delay))     # named libraries get an error when they can't take one
            print(update_one(p, tool, "cli", a.force, a.hourly, a.minutely, a.in_place, sys.stderr.isatty()))
        except (RegionError, OSError, ValueError) as e:
            print(f"error: {e}", file=sys.stderr)
            status = 1
    return status


def regions_main(argv) -> int:
    ap = argparse.ArgumentParser(prog="bypass regions", description="Find Geofabrik regions by name, or the "
                                 "regions containing a point.")
    ap.add_argument("what", help="a name (e.g. london) or a point as LAT,LON")
    ap.add_argument("--data", default=None, help=DATA_HELP + "; its .cache holds the region index")
    ap.add_argument("--region-index", help=_REGION_INDEX_HELP)
    a = ap.parse_args(argv)
    a.data = data_folder(a.data)
    _use_region_index(a.region_index)
    from osm_bypass.data.geofabrik import RegionIndex, remote_size
    try:
        index = RegionIndex.load(os.path.join(a.data, ".cache"))
    except (OSError, ValueError) as e:       # offline, or a --region-index that isn't there or isn't GeoJSON
        print(f"error: the region index couldn't be read: {e}", file=sys.stderr)
        return 1
    try:
        lat, lon = (float(x) for x in a.what.split(","))
        hits = index.covering(lat, lon, lat, lon)
    except ValueError:
        hits = index.find(a.what)
    if not hits:
        print(f"No Geofabrik region matches {a.what!r}: try part of the name, or a point inside it as LAT,LON.",
              file=sys.stderr)
    for r in hits[:20]:
        size = remote_size(r.pbf_url) if len(hits) <= 5 else None
        print(f"{r.id:32} {r.name}" + (f"  ({size / 1e6:.0f} MB)" if size else ""))
    return 0 if hits else 1


_COMMANDS = {"serve": serve_main, "add-region": add_region_main, "load-area": load_area_main,
             "add-planet": add_planet_main,
             "update": update_main,
             "regions": regions_main, "get-gol-tool": get_gol_tool_main, "build-place-index": build_place_index_main,
             "shortcut": shortcut_main}


def _data_time(gol: str) -> str | None:
    """The GOL's data time from `gol info` (if GOL Tool is installed), for Overpass's timestamp_osm_base."""
    from osm_bypass.data.library import gol_info
    from osm_bypass.server.server import find_gol_tool
    return gol_info(find_gol_tool(), gol).get("data_time")


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] in (["--version"], ["-V"]):
        print(f"osm-bypass {__version__} ({licence.SOURCE_URL})")
        return 0
    if argv[:1] and argv[0] in _COMMANDS:
        return _COMMANDS[argv[0]](argv[1:])
    ap = argparse.ArgumentParser(prog="bypass", epilog=licence.NOTICE, description="Run Overpass QL against a local GeoDesk GOL. "
                                 "Other commands: serve (HTTP API and web UI), "
                                 "load-area (a box from the planet bundle), add-planet (the entire planet), update, add-region and regions (Geofabrik's regions, optional), build-place-index ({{geocodeArea}} on the planet), get-gol-tool, shortcut (a desktop shortcut). "
                                 f"--version says which Bypass this is. Bugs and questions: {licence.ISSUES_URL}")
    ap.add_argument("--gol", required=True, help="a .gol file, or a library's name in the data folder (e.g. areas)")
    ap.add_argument("--data", help=DATA_HELP + ", where --gol names are looked up")
    ap.add_argument("query", nargs="?", help="Overpass QL (default: read stdin)")
    ap.add_argument("--pretty", action="store_true", help="print the JSON answer indented, whatever [out:] says")
    ap.add_argument("--geojson", action="store_true",
                    help="print the answer as a GeoJSON FeatureCollection (out center for points, out geom for lines "
                         "and areas), with the data's credit")
    ap.add_argument("--bbox", help="map view for {{bbox}}: S,W,N,E")
    ap.add_argument("--center", help="map centre for {{center}}: LAT,LON")
    ap.add_argument("--expand", action="store_true", help="only print the query with Turbo shortcuts expanded")
    if not argv:                                     # `bypass` alone: the commands, not "--gol is required"
        ap.print_help()
        return 2
    a = ap.parse_args(argv)
    a.gol = library_path(a.gol, a.data)
    if not os.path.exists(a.gol):
        ap.error(f"{a.gol} does not exist")
    try:
        bbox = tuple(float(x) for x in a.bbox.split(",")) if a.bbox else None
        center = tuple(float(x) for x in a.center.split(",")) if a.center else None
        if (bbox and len(bbox) != 4) or (center and len(center) != 2):
            raise ValueError
    except ValueError:
        ap.error("--bbox takes S,W,N,E and --center LAT,LON, in degrees")
    text = a.query if a.query is not None else sys.stdin.read()
    try:
        eng = Engine(a.gol)
        eng.remark_outside = True                  # as the HTTP API's: an empty answer says what's missing
        eng.data_time = _data_time(a.gol)
        if a.expand:
            x = eng.expand(text, bbox, center)
            sys.stdout.write(x.text + "\n")
            for n in x.notes:
                print(f"note: {n}", file=sys.stderr)
            return 0
        if a.geojson:
            from osm_bypass.output.geojson import feature_collection
            json.dump(feature_collection(eng.run(text, bbox, center)), sys.stdout, ensure_ascii=False,
                      indent=2 if a.pretty else None)
            print()
        elif a.pretty:
            result = eng.run(text, bbox, center)
            json.dump(result, sys.stdout, indent=2, ensure_ascii=False)
            print()
        else:                                                # honours [out:json|xml|csv(...)]
            out = _StdoutSink()
            r = eng.run_full(text, bbox, center, stream=out)       # a big answer is written as it's made
            if not r.get("streamed"):
                out.write(r["body"].encode("utf-8"))
            out.end()
    except QLError as e:
        if getattr(e, "streamed", False):                    # the answer so far, ended with its remark
            out.end()
        print(f"error: {e}", file=sys.stderr)
        return 2
    except (OverflowError, RecursionError, ValueError, RuntimeError) as e:   # absurd input: 1e999, 600 operators
        print(f"error: the query can't be run ({type(e).__name__}: {e}). If it looks reasonable to you, please "
              f"report it with the query: {licence.ISSUES_URL}", file=sys.stderr)
        return 2
    except BrokenPipeError:                                  # the reader stopped early (`| head`): no traceback
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())   # Python exits flushing stdout
        return 1
    return 0




class _StdoutSink:
    """Standard output as a big answer's stream (stream.py). The answer ends with a newline, as it always did."""

    def __init__(self):
        self.last = b"\n"
        sys.stdout.flush()

    def begin(self, content_type: str):
        sys.stdout.flush()

    def write(self, data: bytes):
        if data:
            sys.stdout.buffer.write(data)
            self.last = data[-1:]

    def end(self):
        if self.last != b"\n":
            sys.stdout.buffer.write(b"\n")
        sys.stdout.buffer.flush()

if __name__ == "__main__":
    sys.exit(main())
