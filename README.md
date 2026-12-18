# Bypass

Run [Overpass QL](https://wiki.openstreetmap.org/wiki/Overpass_API/Overpass_QL) on OpenStreetMap data on your
own computer instead of the public Overpass servers: the same answers, offline, in milliseconds. Everything
except edit metadata and history (`out meta`, `[date:]`, `user`, …) works, including Overpass Turbo's
`{{bbox}}` and `{{geocodeArea:…}}`. The data is a [GeoDesk](https://www.geodesk.com) library: any area, a
region, or the whole planet.

For the JavaScript version that runs entirely in your browser, see [Bypass Web](https://bypass-web.pages.dev).
Just want to query your area? Use that.

> **Experimental.** Expect bugs, and changes to commands, options and APIs between versions. Updates use
> GOL Tool's `gol update`, which [GeoDesk marks experimental](https://docs.geodesk.com/gol/update), and areas and
> the planet come from [Open Planet Data](https://openplanetdata.com/terms/), a volunteer-run service. Check
> answers that matter against [openstreetmap.org](https://www.openstreetmap.org). Feedback is very welcome:
> please [open an issue](https://github.com/osmuser63783/bypass-py/issues), ideally with the query and the area.

## Install

### macOS and Linux

With pip, in a virtual environment (Python 3.12 or later):

```bash
python3 -m venv ~/bypass-env && source ~/bypass-env/bin/activate
pip install https://github.com/osmuser63783/bypass-py/releases/download/v0.0.2/osm_bypass-0.0.2-py3-none-any.whl
```

`bypass` then works in terminals where that environment is active: in a new terminal, run
`source ~/bypass-env/bin/activate` first. Installed with uv (below), it works in every terminal.

Alternatively, with [uv](https://docs.astral.sh/uv/), which installs Python too if yours is older than 3.12. On macOS with
[Homebrew](https://brew.sh):

```bash
brew install uv
```

Elsewhere, uv's installer (it downloads a script from astral.sh and runs it):

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Then:

```bash
uv tool install "osm-bypass @ https://github.com/osmuser63783/bypass-py/releases/download/v0.0.2/osm_bypass-0.0.2-py3-none-any.whl"
```

If `bypass` isn't found after installing with uv, run `uv tool update-shell` and open a new terminal. To use the
Python API in a project, add the same address there (`uv add` or `pip install`). GOL Tool, GeoDesk's
command-line tool that builds and updates libraries, comes with it.

### Windows

The recommended route is to use [uv](https://docs.astral.sh/uv/): it installs Python too if you don't have it. Open PowerShell (Start menu, type
`powershell`) and install it:

```powershell
winget install astral-sh.uv
```

Close PowerShell and open it again, then run:

```powershell
uv tool install "osm-bypass @ https://github.com/osmuser63783/bypass-py/releases/download/v0.0.2/osm_bypass-0.0.2-py3-none-any.whl"
```

If PowerShell says *The term 'uv' is not recognized as the name of a cmdlet, function, script file, or operable
program*, it's still the window from before uv was installed: close it and open a new one. If it says the same
about `bypass` after the install, uv's folder of tools isn't on your PATH yet: run `uv tool update-shell`, then
open a new PowerShell.

If Windows says *Smart App Control has blocked part of this app*, it has blocked `bypass.exe`, a small launcher uv
makes on your computer, so Windows doesn't know it. Leave Smart App Control on and start Bypass through Python:

```powershell
cd "$(uv tool dir)\osm-bypass\Scripts"
.\python.exe -m osm_bypass serve --open
```

For other commands, too, write `.\python.exe -m osm_bypass` instead of `bypass`, in that folder. The shortcut
that `bypass shortcut` makes uses the same launcher, so it's blocked too.

## Quick start

```bash
bypass serve
```

For an icon on the desktop (and in the applications menu on Linux), run `bypass shortcut` once. Double-click it to
start Bypass in a terminal window and open its page in the browser. Close the terminal window to stop it.

Your libraries (the map data) are stored in `~/.osm-bypass/libraries`, which is created when it is first needed. To use a different folder, start Bypass with `bypass serve --data <folder>` (`data=` in Python).

Queries time out like they do on a "real" Overpass server
(`[timeout:]`, 180 s by default), but you can turn this off ( `bypass serve --ignore-timeouts`), and let every query run to the end.

Ways to use it:

### Browser page (similar to Bypass Web)

Open http://127.0.0.1:8765/, pan to your area and click **Map data** to load it. Map data offers, each with its
size before anything is downloaded:

- **Just this area**, from the planet bundle: nearby areas go into one library, named after the first place;
  a place far away gets a library of its own.
- **A whole region**, from Geofabrik: downloaded once, then kept current with daily diffs. A download can be
  paused and continued later.
- **The entire planet**: a command to run in a terminal.

It also lets you manage the libraries already on your computer (open, update, delete) and shows any in-progress downloads. The map shows an outline where the library has complete data, everything else is greyed.

### Command line

Example usage:

```bash
bypass load-area 52.51,13.37,52.53,13.41          # a box (south,west,north,east) into the library "areas"
bypass --gol areas 'nwr[amenity=cafe](52.51,13.37,52.53,13.41); out center;'
bypass --gol areas --geojson 'nwr[amenity=drinking_water](52.51,13.37,52.53,13.41); out center;' > water.geojson
bypass update                                      # keep every library current
```

### In Python code

Example usage:
```python
import osm_bypass as bypass

lib = bypass.open_library("areas")                    # or bypass.load_area((52.51, 13.37, 52.53, 13.41))
cafes = lib.overpass_query("nwr[amenity=cafe](52.51,13.37,52.53,13.41); out center;")
print(len(cafes))
cafes.to_geodataframe()                               # GeoPandas
```

The same library is a GeoDesk GOL, so instead of Overpass QL you can also use GeoDesk:

```python
for cafe in lib.features("na[amenity=cafe]"):          # geodesk.Features
    print(cafe.name)
```

`to_geojson()`, `to_dataframe()` and `to_xml()` give other formats. `to_dataframe()` needs pandas, and
`to_geodataframe()` GeoPandas.

### OSMnx

With OSMnx installed (`pip install osmnx`), build a street graph from a query:

```python
roads = lib.overpass_query("way[highway](52.51,13.37,52.53,13.41); (._; >;); out;")
G = roads.to_graph()
```

Or point OSMnx at the server, and its own functions work as usual:

```python
import osmnx as ox
ox.settings.overpass_url = "http://127.0.0.1:8765/api"
ox.settings.overpass_rate_limit = False     # no rate limit here to wait for
ox.settings.requests_timeout = 3600         # also the query's [timeout:]
G = ox.graph_from_point((52.52, 13.40), dist=1000)
```

### Other tools

The server answers `http://127.0.0.1:8765/api/interpreter` like overpass-api.de, so any tool that talks to Overpass API and lets you change
the server URL should work. Careful: Some want the address with `interpreter`, some without it (they add it
themselves), so copy the address as shown.

For example, for SUMO:

```bash
python "$SUMO_HOME/tools/osmGet.py" -b=13.38,52.51,13.41,52.53 -p osm -u http://127.0.0.1:8765/api/interpreter
```

Various existing Python libraries can be pointed at Bypass in a single line of code:

```python
overpy.Overpass(url="http://127.0.0.1:8765/api/interpreter")

overpass.API(endpoint="http://127.0.0.1:8765/api/interpreter")                # mvexel's overpass

OSMPythonTools.overpass.Overpass(endpoint="http://127.0.0.1:8765/api/")       # the slash at the end matters

osmnet.load.OVERPASS_URL = "http://127.0.0.1:8765/api/interpreter"            # osmnet, Pandana, UrbanAccess
osmnet.load.OVERPASS_STATUS_URL = "http://127.0.0.1:8765/api/status"
```

- **cityseer:** `io.osm_graph_from_poly(poly, overpass_url="http://127.0.0.1:8765/api/interpreter")` (or the
  `CITYSEER_OVERPASS_URL` environment variable), plus the OSMnx settings above, which it uses to clean the graph.
- **prettymaps:** the OSMnx settings above. It installs only on Python 3.11 or older (it needs numpy older
  than 1.25), so give it an environment of its own.
- **srai:** the OSMnx settings above, for `OSMOnlineLoader`. Its `AdministrativeBoundaryRegionalizer` also
  looks up each region's outline with Nominatim, which Bypass doesn't answer.

Other languages:

```r
osmdata::set_overpass_url("http://127.0.0.1:8765/api/interpreter")             # R
```

```julia
LightOSM.OSM_URLS[:overpass_map] = "http://127.0.0.1:8765/api/interpreter"     # Julia
LightOSM.OSM_URLS[:overpass_status] = "http://127.0.0.1:8765/api/status"
```

```js
overpass(query, { endpoint: "http://127.0.0.1:8765/api/interpreter" })        // overpass-ts
new L.OverPassLayer({ endPoint: "http://127.0.0.1:8765/api/", query })         // leaflet-overpass-layer
```

On the command line, `query-overpass --overpass-url http://127.0.0.1:8765/api/interpreter query.ql`.

Programs:
- **QuickOSM** (QGIS): Parameters → Overpass API → *Add a custom Overpass server*: `http://127.0.0.1:8765/api/`,
  then pick it and save.
- **BlenderGIS** (Blender): Preferences → Add-ons → BlenderGIS → Remote datasource → Overpass server, **+**:
  `http://127.0.0.1:8765/api/interpreter`. Its map viewer's place search still uses the public Nominatim.
- You can also use **Overpass Turbo** with Bypass: Settings → General Settings → Server: `http://127.0.0.1:8765/api/`. Turbo looks up
  `{{geocodeArea:…}}` names on the public Nominatim before the query reaches Bypass; Bypass's own page looks
  them up in your library.
- **Overpass Ultra:** in the query's front matter, `server: http://127.0.0.1:8765/api` (no slash at the end).

Turbo and Ultra run on public websites, so your browser may ask whether the page is allowed to reach your computer.

## Data sources

- **An area** of [Open Planet Data](https://openplanetdata.com)'s planet bundle: any box. Only the tiles it needs
  (a city centre: 10-20 MB), loaded again from the latest release by `bypass update`.
- **A region** from [Geofabrik](https://download.geofabrik.de): `bypass regions london` lists the
  regions whose name matches, `bypass regions 51.5,-0.12` lists regions at this point, then
  `bypass add-region greater-london` downloads one. `bypass update` then applies its daily diffs.
- **The planet** from Open Planet Data: `bypass add-planet` (about 141 GB); `bypass update` then applies the daily diffs from
  planet.openstreetmap.org.

Libraries are downloaded only after you've seen their size and confirmed. `bypass update` and the page's Update
fetch what's new without asking again, and the list of regions (3.5 MB) and the bundle's tile table (under 1 MB)
are fetched when needed. Queries never leave your computer. A library (unless it's the planet) only holds its own area, so a query can't return data outside the area stored in the library.

`bypass update` chooses whether to run on copy (so you can keep querying the library) and updating in-place (which locks the library during the update) depending on your file system and how much free space you have available. Use `bypass update --copy` or `--in-place` to make the choice yourself.

## System requirements

| | The planet | A large region (Germany) | A city |
|---|---|---|---|
| Disk | 200 GB, SSD | 8 GB (20 GB while it's built) | under 1 GB |
| RAM | 16 GB (8 GB works) | 8 GB | 4 GB |

Bypass runs on Macs, on Linux (x86-64) and on Windows (x64). The install itself is a 15-21 MB download. Tested on
macOS (Apple Silicon), Windows and Linux. GOL Tool, which builds and updates libraries, needs an Apple Silicon Mac
with macOS 11 or later, or on Linux glibc 2.34 and OpenSSL 3 (Ubuntu 22.04, Debian 12, Fedora 36 and newer). Bypass
checks that GOL Tool runs before it downloads any map data, and says so if it doesn't.

## Managing Bypass

- Ctrl-C stops the server
- `bypass --help` lists every command
- `bypass --version` says which Bypass you have.
- Your map data is in `~/.osm-bypass/libraries`: each library's `.gol` with its `.gol.json` and
  `.gol.places.sqlite`. (Bypass 0.0.1 also put GOL Tool in `~/.osm-bypass/gol-2.5.3`; it now comes with Bypass,
  so that folder can go.)
- To uninstall: `bypass shortcut --remove` if you made one, then `uv tool uninstall osm-bypass` (or `pip uninstall osm-bypass`), then delete `~/.osm-bypass`.
- Bugs and questions: https://github.com/osmuser63783/bypass-py/issues

## Compared with Overpass

Answers are checked against Overpass 0.7.62.11 on the same data: about 3,000 queries give the same elements,
tags, geometry and order, and about 1,000 broken ones the same error, apart from these known differences:
- No metadata or history: such queries are refused. `bypass serve --meta-as-body` answers `out meta` as
  `out body`, for tools that ask for it but don't need it
- A relation that crosses a library's edge only keeps its members inside
- Overpass bugs aren't copied; Bypass follows Overpass's documented rules instead.
- Points within about 1 cm of an area's border can fall on the other side.
- An empty answer for a query that reaches past the library gets an error remark instead of nothing.
- `[out:custom]` and the XML forms of `make`, `convert`, `if`, `for` and `filter` are refused.
- Regular expressions are matched with Python's `regex` module, not POSIX ERE; ordinary patterns match the same.
- Behind a reverse proxy, pass on only `/api/`.

## Licence

The data is © OpenStreetMap contributors, under the [Open Database License](https://opendatacommons.org/licenses/odbl/1-0/).
Credit "© OpenStreetMap contributors", linked to [openstreetmap.org/copyright](https://www.openstreetmap.org/copyright),
wherever you use or share it; see the [attribution guidelines](https://osmfoundation.org/wiki/Licence/Attribution_Guidelines).

The code is AGPL-3.0-or-later, like the Overpass API it reimplements; parts are ports of Overpass API and Overpass
Turbo code. See `LICENSE` and `NOTICE.md`. Bypass is not endorsed by or affiliated with the OpenStreetMap
Foundation.
