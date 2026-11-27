# Credits and licences

Bypass is free software, licensed under the **GNU Affero General Public License, version 3 or
(at your option) any later version** (`AGPL-3.0-or-later`, see `LICENSE`) — the same licence as the
Overpass API, whose behaviour it reproduces.

## Overpass API

Bypass reimplements the query language of the [Overpass API](https://github.com/drolbr/Overpass-API)
by Roland Olbricht et al. (AGPL-3.0-or-later), checked against the
[fossgis fork](https://github.com/fossgis/Overpass-API) 0.7.62.11 (commit 87bfad18). To reproduce its
results exactly, several parts are line-by-line ports of its C++ source:

| Bypass (`osm_bypass/`) | Overpass API source |
|---|---|
| `osm_bypass/geo/geometry.py` | `core/geometry.cc`, `core/geometry.h`, `core/four_field_index.cc` |
| `osm_bypass/geo/overpass_index.py` | `core/index_computations.h` (quadtile index, `calc_index`, `calc_ranges`, `calc_parents`), `data/collect_members.cc` |
| `osm_bypass/engine/localize.py` | `statements/localize.cc` |
| `osm_bypass/output/output.py` | `statements/print.cc`, `data/way_geometry_store.cc`, `data/relation_geometry_store.cc`, `data/geometry_from_quad_coords.cc` |
| `osm_bypass/engine/around.py`, `osm_bypass/geo/spherical.py` | `statements/around.cc` |
| `osm_bypass/engine/area_tests.py` | `data/tilewise_geometry.h`, `statements/area_query.cc`, `statements/coord_query.cc` |
| `osm_bypass/engine/elements.py`, `osm_bypass/engine/query.py`, `osm_bypass/engine/areas.py` | `statements/evaluator.cc`, `statements/per_member.cc`, `statements/tag_value.cc`, `statements/query.cc`, `statements/map_to_area.cc`, `rules/areas.osm3s` (semantics) |
| `osm_bypass/engine/expr.py` | `statements/binary_operators.cc`, `statements/unary_operators.cc`, `statements/string_endomorphisms.cc`, `statements/aggregators.cc`, `statements/set_list_operators.cc`, `statements/explicit_geometry.cc`, `data/utils.h` |
| `osm_bypass/language/ql.py` | `frontend/map_ql_parser.cc`, `output_formats/output_popup_factory.cc` |
| `osm_bypass/output/render.py` | `output_formats/output_json.cc`, `output_xml.cc`, `output_csv.cc`, `output_popup.cc` |
| `osm_bypass/language/limits.py` | `statements/osm_script.cc` (`eval_number_with_suffix`) |
| `osm_bypass/language/xmlquery.py` | `frontend/user_interface.cc` (input normalisation), `dispatch/scripting_core.cc`, `statements/statement.cc`, `statements/statement_dump.cc`, and the XML constructors and `dump_compact_ql` of `statements/*.{cc,h}` |

Copyright © 2008–2018 Roland Olbricht et al. Thank you for Overpass, and to its operators
(FOSSGIS, Lonvia and others) for keeping the public instances running.

## Overpass Turbo

`osm_bypass/language/turbo.py` ports the shortcut expansion of [Overpass Turbo](https://github.com/tyrasd/overpass-turbo)
(`js/query.ts`, `js/shortcuts.ts`), which is MIT-licensed:

> Copyright (c) 2012 Martin Raifer <tyr.asd@gmail.com>
>
> Permission is hereby granted, free of charge, to any person obtaining a copy of this software and
> associated documentation files (the "Software"), to deal in the Software without restriction,
> including without limitation the rights to use, copy, modify, merge, publish, distribute,
> sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is
> furnished to do so, subject to the following conditions:
>
> The above copyright notice and this permission notice shall be included in all copies or
> substantial portions of the Software.
>
> THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT
> NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
> NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM,
> DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT
> OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

The pages also use Overpass Turbo code by the same author under the same licence: Bypass Web's `src/turbo.js`
ports the same shortcut expansion, and Bypass Web's `vendor/overpass-wizard.js` (copied unchanged to
`osm_bypass/server/web/vendor/` for the server's page) bundles [overpass-wizard](https://github.com/tyrasd/overpass-wizard) 0.0.9 (Copyright (c) Martin
Raifer, MIT, as stated in its `package.json`) unchanged, for the query builder.

## iD tagging schema

Bypass Web's `data/presets-en.json` (and its copy `osm_bypass/server/web/data/presets-en.json`) holds the names, search terms, tags and geometry of the presets in
[id-tagging-schema](https://github.com/openstreetmap/id-tagging-schema) 7.3.0, used by the query builder
to turn names such as "Drinking Water" into tags. ISC licence:

> Copyright (c) iD Contributors
>
> Permission to use, copy, modify, and/or distribute this software for any purpose with or without fee
> is hereby granted, provided that the above copyright notice and this permission notice appear in all
> copies.
>
> THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES WITH REGARD TO THIS SOFTWARE
> INCLUDING ALL IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE
> FOR ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES WHATSOEVER RESULTING FROM
> LOSS OF USE, DATA OR PROFITS, WHETHER IN AN ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION,
> ARISING OUT OF OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.

## tag2link

Bypass Web's `data/tag2link.json` (and its copy `osm_bypass/server/web/data/tag2link.json`; the URL to link each key's values to, as openstreetmap.org does) is built by
Bypass Web's `tools-tag2link.mjs` from [tag2link](https://github.com/JOSM/tag2link) 2026.5.21 (ISC licence), whose
data comes from Wikidata (CC0) and the OpenStreetMap wiki.

## The pages' maps

Bypass Web's `index.html` and `osm_bypass/server/web/index.html` (whose map code, `ui-map.js`, is the same file) use
[MapLibre GL JS](https://maplibre.org) 6.18.0 (BSD-3-Clause), [js-yaml](https://github.com/nodeca/js-yaml)
4.3.2 (MIT) for the front matter, and [CodeMirror](https://codemirror.net) 5.65.16 (MIT). The browser
page includes them unchanged in Bypass Web's `vendor/`, each with its licence file, and lists every notice in
Bypass Web's `LICENSES.txt` (shipped with the page, with a copy of the AGPL as Bypass Web's `AGPL-3.0.txt`). The
server's page ships the same files, with their licence files, in `osm_bypass/server/web/vendor/`. Its basemaps are
[OpenFreeMap](https://openfreemap.org) vector tiles (OpenMapTiles schema, data © OpenStreetMap
contributors) or OpenStreetMap's raster tiles, credited on the map. The front-matter styling follows
[Overpass Ultra](https://overpass-ultra.us) ([gitlab.com/trailstash/ultra](https://gitlab.com/trailstash/ultra)), whose documentation describes the format;
no Ultra code is used.

## GeoDesk

`osm_bypass/data/bundle.py` reads GeoDesk's bundle (.gob) format: header, catalog and tile index. It ports the
Bypass Web's `src/bundle.js`, written from GOL Tool's `src/tile/tes/TesArchive.h` and
`src/gol/load/TileLoader.cpp` (AGPL-3.0) and libgeodesk's `TileIndexWalker.cpp`, `Tile.h` and `Mercator.h`
(LGPL-3.0), by Clarisma.

Data access uses the [GeoDesk](https://www.geodesk.com) Python library and GOL Tool by Clarisma,
as dependencies under their own licences; they are not included here.

## OpenStreetMap data

Query results contain data © OpenStreetMap contributors, available under the
[Open Database Licence](https://www.openstreetmap.org/copyright).

## Trademark

Bypass is not endorsed by or affiliated with the OpenStreetMap Foundation.
