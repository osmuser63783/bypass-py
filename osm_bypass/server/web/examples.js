// SPDX-License-Identifier: AGPL-3.0-or-later
// Example queries for the page: a compact tour of the Overpass QL Bypass runs, one feature or idea per
// example, for mappers doing QA and for analysts. All work on the map view ({{bbox}} and {{center}},
// Overpass Turbo's shortcuts), so they run as fast on the planet as in a small region. Each query starts
// with a comment naming what it shows. The exception is the planet group (planet: true): whole countries,
// continents and the world, listed only when the open library is the planet.
// A classic script: it defines the global EXAMPLES.
"use strict";
// Every Door's idea of a POI (its "amenity" mode), for the freshness map
const POI_UNION = '(\n' +
  '  nwr["shop"]["shop"!="no"];\n  nwr["craft"]["craft"!="no"];\n  nwr["office"]["office"!="no"];\n' +
  '  nwr["healthcare"]["healthcare"!="no"];\n  nwr["club"]["club"!="no"];\n' +
  '  nwr["amenity"]["amenity"!~"^(no|recycling|parking|bench|parking_space|clothes_dryer|dressing_room|shower|waste_basket|bicycle_parking|shelter|post_box|drinking_water|hunting_stand|grave_yard|waste_disposal|fountain|parking_entrance|telephone|taxi|water_point|bbq|motorcycle_parking|grit_bin|clock|watering_place|public_bookcase|food_sharing|give_box|car_sharing|bicycle_repair_station|loading_dock|letter_box|waste_dump_site|compressed_air|sanitary_dump_station|lavoir|waste_transfer_station|boat_storage|weightbridge|feeding_place|game_feeding|trolley_bay|ticket_validator|health_post|kneipp_water_cure|vacuum_cleaner|car_pooling|table|garages|vehicle_ramp|water|yes|chair|nameplate|lounger)$"];\n' +
  '  nwr["amenity"="recycling"]["recycling_type"="centre"];\n' +
  '  nwr["tourism"]["tourism"!~"^(no|attraction|viewpoint|artwork|picnic_site|camp_pitch|wilderness_hut|cabin|information)$"];\n' +
  '  nwr["tourism"="information"]["information"~"^(office|visitor_centre)$"];\n' +
  '  nwr["leisure"~"^(sports_centre|fitness_centre|stadium|golf_course|marina|horse_riding|resort|sauna|water_park|sports_hall|beach_resort|miniature_golf|dance|ice_rink|adult_gaming_centre|bowling_alley|amusement_arcade|tanning_salon|escape_game|hackerspace|climbing|trampoline_park|social_club|club|maze|shooting_ground|spa|trampoline|indoor_play|racetrack|hot_spring|arena|turkish_bath|water_slide|karaoke|bird_hide|wildlife_hide)$"];\n' +
  '  nwr["emergency"~"^(ambulance_station|mountain_rescue|ses_station|water_rescue|air_rescue_service)$"];\n' +
  '  nwr["military"~"^(office|school|academy)$"];\n' +
  '  nwr["attraction"~"^(big_wheel|amusement_ride|winery|maze|carousel|geosite|train|summer_toboggan|river_rafting)$"];\n' +
  '  nwr["xmas:feature"]["xmas:feature"!~"^(no|tree)$"];\n)->.poi;\n';
/**
 * The freshness map's convert for one type (node, way or relation) of the POIs in .poi: the type and id stay the
 * object's own, so its popup links to OpenStreetMap, Edit in iD and Load in JOSM, which a made-up type can't.
 */
const FRESH = (type, set, geom) => `${set}.poi; convert ${type} ::=::, ::id=id(), ::geom=${geom},\n` +
  '  bucket=t["check_date"] == "" ? "none"\n    : (t["check_date"] >= "{{date:1 year}}" ? "green"\n' +
  '    : (t["check_date"] >= "{{date:5 years}}" ? "orange" : "red"));\nout geom;';
/** One circle layer of the freshness map: radius r, colours for green, orange, red and none. */
const GLOW = (r, c) => `    - type: circle\n      paint:\n        circle-blur: ${r > 3 ? 3 : 0}\n        circle-radius: ${r}\n` +
  `        circle-color:\n          - match\n          - [get, bucket]\n          - green\n          - ${c[0]}\n          - orange\n` +
  `          - ${c[1]}\n          - red\n          - ${c[2]}\n          - ${c[3]}\n`;

// The 3D buildings example: a building's height and base in metres from its tags (Simple 3D Buildings), as
// MapLibre expressions. Unknown heights draw 4 m high; heights that aren't plain numbers ("12 m") fall back too.
const UNKNOWN_HEIGHT_M = 4, LEVEL_M = 3;
// Mapterhorn's public terrain tiles (Terrarium-encoded WebP). Zoom 12 exists everywhere, finer zooms only where
// it has finer data (404s elsewhere), so MapLibre overzooms 12.
const DEM_SOURCE = '{type: raster-dem, tiles: ["https://tiles.mapterhorn.com/{z}/{x}/{y}.webp"], encoding: terrarium,\n' +
  '           tileSize: 512, maxzoom: 12, attribution: "<a href=\'https://mapterhorn.com/attribution\'>© Mapterhorn</a>"}';
/** A two-line `case` expression, its second line indented to sit under the first's conditions. */
const caseExpr = (l1, l2) => (indent) => l1 + "\n" + indent + " ".repeat('["case", '.length) + l2;
const HEIGHT_EXPR = caseExpr(`["case", ["has", "height"], ["to-number", ["get", "height"], ${UNKNOWN_HEIGHT_M}],`,
  `["has", "building:levels"], ["*", ${LEVEL_M}, ["to-number", ["get", "building:levels"], 1]], ${UNKNOWN_HEIGHT_M}]`);
const BASE_EXPR = caseExpr(`["case", ["has", "min_height"], ["to-number", ["get", "min_height"], 0],`,
  `["has", "building:min_level"], ["*", ${LEVEL_M}, ["to-number", ["get", "building:min_level"], 0]], 0]`);

var EXAMPLES = [
  // ---- filters: what to match
  { group: "Filters", name: "Missing tags: shops without opening hours", q:
    '// [!key]: objects that lack a tag, the classic mapper to-do list\n// out center: one point for each building or area\n' +
    '[out:json];\nnwr[shop][!opening_hours]({{bbox}});\nout center;' },
  { group: "Filters", name: "Values: regular expressions, not-equal, ignoring case", q:
    '// ~ matches a regular expression, ,i ignores case, != excludes one value\n' +
    '[out:json];\nnwr[amenity=restaurant][cuisine~"italian|pizza",i][takeaway!=only]({{bbox}});\nout center;' },
  { group: "Filters", name: "Keys by pattern: fixme notes in any spelling", q:
    '// [~"key"~"value"]: any tag whose key and value match the patterns (FIXME, fixme, Fixme, …)\n' +
    '[out:json];\nnwr[~"^fixme$"~".",i]({{bbox}});\nout center;' },
  { group: "Filters", name: "Numbers: roads with more than two lanes", q:
    '// (if: …) filters with an expression; number() reads a tag as a number\n' +
    '[out:json];\nway[highway][lanes]({{bbox}})(if: number(t["lanes"]) > 2);\nout geom;' },
  { group: "Where", name: "Around a point: drinking water near the map centre", q:
    '// (around:radius,lat,lon); {{center}} is the map centre\n[out:json];\nnode[amenity=drinking_water](around:500,{{center}});\nout;' },
  { group: "Where", name: "Around a set: schools with no bus stop within 150 m", q:
    '// ->.name keeps a set; (around.set:r) is near any of its members; ( a; - b; ) is a difference\n' +
    '[out:json];\nnwr[amenity=school]({{bbox}})->.schools;\nnode[highway=bus_stop](around.schools:150)->.stops;\n' +
    'nwr.schools(around.stops:150)->.served;\n(.schools; - .served;);\nout center;' },
  { group: "Where", name: "Inside areas: benches in parks", q:
    '// map_to_area turns closed ways and multipolygons into areas; (area.set) is inside them\n' +
    '[out:json];\nnwr[leisure=park]({{bbox}});\nmap_to_area->.parks;\nnode[amenity=bench](area.parks);\nout;' },
  { group: "Where", name: "Which areas contain the map centre?", q:
    '// is_in: the areas around a point (boundaries, parks, buildings, …)\n[out:json];\nis_in({{center}})->.a;\narea.a[name];\nout tags;' },
  { group: "Relations and parents", name: "Bus routes, their streets and stops", q:
    '// (r.set) members of relations, whatever their role (stops come as stop, platform, platform_entry_only, …)\n' +
    '[out:json];\nrel[route=bus]({{bbox}})->.routes;\n(\n  way(r.routes);\n  node(r.routes);\n);\nout geom;' },
  { group: "Relations and parents", name: "Parents: roads with traffic signals", q:
    '// way(bn.set): the ways those nodes belong to\n' +
    '[out:json];\nnode[highway=traffic_signals]({{bbox}})->.signals;\nway(bn.signals)[highway];\nout geom;' },
  { group: "Relations and parents", name: "Ways down to their nodes (OSMnx-style network)", q:
    '// > recurses down: ways to all their nodes, also the untagged ones\n' +
    '[out:json];\n(\n  way[highway~"^(primary|secondary|tertiary|residential|unclassified)$"]({{bbox}});\n  >;\n);\nout skel;' },
  { group: "Statistics", name: "Counting: buildings, by object type", q:
    '// out count: only the number of nodes, ways and relations (see the Table tab)\n[out:json];\nnwr[building]({{bbox}});\nout count;' },
  { group: "Statistics", name: "Grouping: amenities by type", q:
    '// for (expression): one group per value; make: a new object with computed tags\n[out:json];\n' +
    'nwr[amenity]({{bbox}})->.all;\nfor.all (t["amenity"]) {\n  make stat amenity=_.val, count=count(nwr);\n  out;\n}' },
  { group: "Statistics", name: "Totals: kilometres of cycleway and footway", q:
    '// set.sum(): over the set kept as ->.set (no leading dot here); length() in metres per way\n[out:json];\n' +
    'way[highway=cycleway]({{bbox}})->.cycle;\nway[highway=footway]({{bbox}})->.foot;\n' +
    'make stat cycleway_km=cycle.sum(length())/1000, footway_km=foot.sum(length())/1000;\nout;' },
  { group: "Statistics", name: "Per object: benches within 50 m of each pub", q:
    '// foreach: once per member of a set; p.u(t["name"]) is the pub\'s name\n[out:json];\n' +
    'nwr[amenity=pub]({{bbox}})->.pubs;\nforeach.pubs->.p {\n  node[amenity=bench](around.p:50);\n' +
    '  make pub name=p.u(t["name"]), benches=count(nodes);\n  out;\n}' },
  { group: "Statistics", name: "New geometry: outline around all schools", q:
    '// make with ::geom: hull() of all schools\' geometry, drawn on the map\n[out:json];\n' +
    'nwr[amenity=school]({{bbox}});\nmake hull ::geom=hull(gcat(geom())), schools=count(nwr);\nout geom;' },

  // ---- output
  { group: "Output", name: "CSV for a spreadsheet: cafés with address", q:
    '// [out:csv(…)]: chosen columns; ::lat, ::lon, ::id are the object\'s own\n' +
    '[out:csv(::type, ::id, name, "addr:street", "addr:housenumber", ::lat, ::lon; true; ",")];\nnwr[amenity=cafe]({{bbox}});\nout center;' },
  { group: "Map styling (Overpass Ultra front matter)", name: "POI freshness: when were they last checked?", q:
    '---\n# Every POI that Every Door\'s "amenity" mode would show, as a glowing light:\n' +
    '#   green  = check_date less than a year ago\n#   orange = check_date 1 to 5 years ago\n' +
    '#   red    = check_date more than 5 years ago\n#   grey   = no check_date: never confirmed on the ground\n' +
    '# Libraries hold no edit timestamps (metadata), so unlike the Ultra version this can\'t fall\n' +
    '# back to the last edit: only check_date counts. {{date:…}} is expanded before the query runs.\n' +
    'style:\n  # a dark basemap, so the lights stand out (OpenFreeMap\'s; any MapLibre style URL works)\n  extends: https://tiles.openfreemap.org/styles/dark\n  layers:\n' +
    GLOW(30, ["rgba(0, 200, 50, 0.25)", "rgba(255, 150, 0, 0.25)", "rgba(255, 30, 30, 0.25)", "rgba(120, 120, 120, 0.12)"]) +
    GLOW(14, ["rgba(0, 255, 100, 0.4)", "rgba(255, 180, 0, 0.4)", "rgba(255, 60, 60, 0.4)", "rgba(140, 140, 140, 0.25)"]) +
    GLOW(2.5, ['"#16a34a"', '"#f59e0b"', '"#dc2626"', '"#9ca3af"']) +
    '---\n[out:json][timeout:180][bbox:{{bbox}}];\n' + POI_UNION +
    '// convert: one new object per input, with computed tags; one convert per type, keeping its id, so the popups\n' +
    '// link to OpenStreetMap, iD and JOSM\n' +
    '// ?: groups to the left in Overpass (a ? b : c ? d : e is (a ? b : c) ? d : e), so each later choice is in brackets\n' +
    [FRESH("node", "node", "geom()"), FRESH("way", "way", "center(geom())"), FRESH("relation", "rel", "center(geom())")].join("\n") },
  { group: "Map styling (Overpass Ultra front matter)", name: "Shops coloured by opening hours, with names", q:
    '---\n# YAML front matter (as in Overpass Ultra): MapLibre layers; tags are feature properties\nstyle:\n  layers:\n' +
    '    - type: circle\n      circle-radius: 6\n      circle-stroke-color: white\n      circle-stroke-width: 1\n' +
    '      circle-color: ["case", ["has", "opening_hours"], "#16a34a", "#dc2626"]\n' +
    '    - type: symbol\n      text-field: ["get", "name"]\n      text-size: 11\n      text-offset: [0, 1.1]\n' +
    '      text-anchor: top\n      text-halo-color: white\n      text-halo-width: 1.5\n---\n' +
    '[out:json];\nnwr[shop]({{bbox}});\nout center;' },
  { group: "Map styling (Overpass Ultra front matter)", name: "3D buildings on terrain: how far to the nearest bus stop?", q:
    '---\n# Buildings in 3D, coloured by how far they are from a bus stop: in a straight line from the building\'s\n' +
    '# nearest edge (walking is further). Blue dots are the bus stops.\n' +
    '#   green: up to 100 m · light green: 100 to 200 m · orange: 200 to 400 m · red: over 400 m\n' +
    '# Height: height, else building:levels × 3 m (4 m when neither is mapped); min_height or\n' +
    '# building:min_level lifts a building:part off the ground.\n' +
    '# Terrain: Mapterhorn\'s elevation model at true height, shaded under the roads.\n' +
    '# Ctrl+drag (or right-drag) tilts and turns the map; click a building for its tags.\n' +
    'options:\n  pitch: 60\nstyle:\n' +
    '  # Positron: flat footprints underneath. Liberty draws 3D buildings of its own, which would show through.\n' +
    '  extends: https://tiles.openfreemap.org/styles/positron\n' +
    '  sources:\n    # Mapterhorn\'s public terrain tiles (zoom 12: about 10 m per pixel here)\n' +
    `    dem: ${DEM_SOURCE}\n` +
    '    # the same tiles for the hillshade: MapLibre shades better from a source of its own\n' +
    `    hillshade: ${DEM_SOURCE}\n` +
    '  terrain: {source: dem, exaggeration: 1}\n  layers:\n' +
    '    # hillshade goes on the land and water, under the basemap\'s roads and buildings, by itself\n' +
    '    - type: hillshade\n      source: hillshade\n' +
    '      hillshade-exaggeration: 0.4\n' +
    '    - type: fill-extrusion\n      filter: ["==", ["get", "@geometry"], "area"]\n' +
    `      fill-extrusion-height:\n        ${HEIGHT_EXPR("        ")}\n` +
    `      fill-extrusion-base:\n        ${BASE_EXPR("        ")}\n` +
    '      fill-extrusion-color:\n' +
    '        ["match", ["get", "bus_stop_m"], "100", "#1a9850", "200", "#91cf60", "400", "#fdae61", "#d73027"]\n' +
    '      fill-extrusion-opacity: 0.9\n' +
    '    - type: circle\n      filter: ["==", ["get", "@geometry"], "point"]\n      circle-radius: 5\n' +
    '      circle-color: "#1d4ed8"\n      circle-stroke-color: white\n      circle-stroke-width: 1.5\n---\n' +
    '[out:json][timeout:120];\n' +
    'wr[building]({{bbox}})->.outlines;\n' +
    'wr["building:part"]({{bbox}})->.parts;\n' +
    'node(w.parts)->.pn;\n' +
    '// a building outline with parts would hide them inside it, so it\'s left out. Such an outline shares most\n' +
    '// of its nodes with its parts; a neighbour shares only a wall\n' +
    'way(bn.pn)->.w;\n' +
    '(way.w[building]; rel(bw.w)[building];)->.cand;\n' +
    'foreach.cand->.one(\n' +
    '  (.one; >;); node._->.n;\n' +
    '  node.n.pn->.shared;\n' +
    '  if (shared.count(nodes) * 2 > n.count(nodes)) { (.drop; .one;)->.drop; }\n' +
    ');\n' +
    '(.outlines; - .drop;)->.outlines;\n' +
    '(.outlines; .parts;)->.shown;\n' +
    '// bus stops up to 400 m from any of them, also outside the view; then the buildings in each distance band\n' +
    'nwr[highway=bus_stop](around.shown:400)->.stops;\n' +
    'nwr.shown(around.stops:100)->.d100;\n' +
    'nwr.shown(around.stops:200)->.d200;\n' +
    'nwr.shown(around.stops:400)->.d400;\n' +
    '(.d400; - .d200;)->.b400;\n' +
    '(.d200; - .d100;)->.b200;\n' +
    '(.shown; - .d400;)->.far;\n' +
    '// convert keeps the tags and id and adds the band. It makes new elements, of the type you write after it:\n' +
    '// called way or relation, with the id kept, a click on the map still opens each one in iD\n' +
    'way.d100; convert way ::=::, ::id=id(), ::geom=geom(), bus_stop_m=100; out geom;\n' +
    'rel.d100; convert relation ::=::, ::id=id(), ::geom=geom(), bus_stop_m=100; out geom;\n' +
    'way.b200; convert way ::=::, ::id=id(), ::geom=geom(), bus_stop_m=200; out geom;\n' +
    'rel.b200; convert relation ::=::, ::id=id(), ::geom=geom(), bus_stop_m=200; out geom;\n' +
    'way.b400; convert way ::=::, ::id=id(), ::geom=geom(), bus_stop_m=400; out geom;\n' +
    'rel.b400; convert relation ::=::, ::id=id(), ::geom=geom(), bus_stop_m=400; out geom;\n' +
    'way.far; convert way ::=::, ::id=id(), ::geom=geom(), bus_stop_m="more"; out geom;\n' +
    'rel.far; convert relation ::=::, ::id=id(), ::geom=geom(), bus_stop_m="more"; out geom;\n' +
    '.stops out center;' },
  // ---- the planet: whole countries, continents and the world (shown only on the planet library; they
  // don't use the map view). Quick ones, simplest first; copied from tests/corpus/planet/showcase/.
  { group: "The planet (countries, continents, the world)", planet: true, name: 'Every lighthouse, in its light\'s colour (globe)', q:
    '---\n' +
    '# Every lighthouse, in its light\'s colour, the glow grows with the light\'s range\n' +
    'options:\n' +
    '  center: [-25, 38]\n' +
    '  zoom: 1.9\n' +
    'style:\n' +
    '  extends: https://tiles.openfreemap.org/styles/dark\n' +
    '  projection: {type: globe}\n' +
    '  # a black sky around the globe; the glow at its rim fades as you zoom in\n' +
    '  sky:\n' +
    '    sky-color: "#03050c"\n' +
    '    atmosphere-blend: ["interpolate", ["linear"], ["zoom"], 0, 1, 5, 0.5, 7, 0]\n' +
    '  layers:\n' +
    '    - type: circle\n' +
    '      circle-color: &light\n' +
    '        ["let", "c", ["coalesce", ["get", "seamark:light:colour"], ["get", "seamark:light:1:colour"], ""],\n' +
    '          ["match",\n' +
    '            ["case", ["in", ";", ["var", "c"]], ["slice", ["var", "c"], 0, ["index-of", ";", ["var", "c"]]], ["var", "c"]],\n' +
    '            "red", "#ff453a", "green", "#30d158", "yellow", "#ffd60a", "blue", "#64d2ff",\n' +
    '            ["orange", "amber"], "#ff9f0a", "violet", "#bf5af2",\n' +
    '            "#fff4cf"]]\n' +
    '      circle-blur: 1\n' +
    '      # fainter where no range is tagged\n' +
    '      circle-opacity: ["case", ["any", ["has", "seamark:light:range"], ["has", "seamark:light:1:range"]], 0.35, 0.15]\n' +
    '      # seamark:light:range is in nautical miles; 10 if it\'s not tagged or it isn\'t a number\n' +
    '      circle-radius:\n' +
    '        ["interpolate", ["exponential", 1.7], ["zoom"],\n' +
    '          1, ["*", 0.25, &range\n' +
    '            ["to-number", ["coalesce", ["get", "seamark:light:range"], ["get", "seamark:light:1:range"], "none"], 10]],\n' +
    '          10, ["*", 6, *range]]\n' +
    '    - type: circle\n' +
    '      circle-color: *light\n' +
    '      circle-radius: ["interpolate", ["linear"], ["zoom"], 1, 0.8, 10, 4]\n' +
    '---\n' +
    '[out:json][timeout:600];\n' +
    '// all nodes, ways and relations with the tag\n' +
    'nwr[man_made=lighthouse];\n' +
    '// out center: one point each, with all tags. The style above can then read the colour and range from the tags, \n' +
    '// colour from seamark:light:colour (or the first sector\'s, seamark:light:1:colour) and the range from seamark:light:range.\n' +
    'out center;\n' },
  { group: "The planet (countries, continents, the world)", planet: true, name: 'Every ferry route (globe)', q:
    '---\n' +
    '# Every ferry route mapped as a way. Orange for the ones tagged as taking cars, all others in blue\n' +
    'options:\n' +
    '  center: [100, 10]\n' +
    '  zoom: 1.8\n' +
    'style:\n' +
    '  extends: https://tiles.openfreemap.org/styles/dark\n' +
    '  projection: {type: globe}\n' +
    '  # a dark blue sky around the globe\n' +
    '  sky:\n' +
    '    sky-color: "#061a2b"\n' +
    '    atmosphere-blend: ["interpolate", ["linear"], ["zoom"], 0, 1, 6, 0.6, 8, 0]\n' +
    '  layers:\n' +
    '    - type: line\n' +
    '      line-color: ["match", ["get", "cars"], "yes", "#ffa94d", "#4dabf7"]\n' +
    '      line-opacity: 0.25\n' +
    '      line-blur: 3\n' +
    '      line-width: ["interpolate", ["linear"], ["zoom"], 1, 3, 10, 10]\n' +
    '    - type: line\n' +
    '      line-color: ["match", ["get", "cars"], "yes", "#ffd8a8", "#a5d8ff"]\n' +
    '      line-width: ["interpolate", ["linear"], ["zoom"], 1, 0.6, 10, 2]\n' +
    '---\n' +
    '[out:json][timeout:300];\n' +
    '// a ferry\'s line across the water is a way with route=ferry\n' +
    'way[route=ferry];\n' +
    '// convert way: a new way with only the tags listed. ::id=id() keeps its id, so a click still opens it on\n' +
    '// openstreetmap.org; ::geom=geom() keeps its shape.\n' +
    '// cond ? a : b picks a value: "yes" when the ferry is tagged motor_vehicle=yes or motorcar=yes\n' +
    'convert way ::id=id(), ::geom=geom(), name=t["name"], duration=t["duration"],\n' +
    '  cars=(t["motor_vehicle"] == "yes" || t["motorcar"] == "yes" ? "yes" : "no");\n' +
    'out geom;\n' },
  { group: "The planet (countries, continents, the world)", planet: true, name: 'Where the world plays cricket (heat map)', q:
    '---\n' +
    '# Cricket pitches, stadiums and sports centres. A heat map from afar, one dot each close up (stadiums red).\n' +
    'options:\n' +
    '  center: [40, 15]\n' +
    '  zoom: 1.2\n' +
    'style:\n' +
    '  extends: https://tiles.openfreemap.org/styles/positron\n' +
    '  layers:\n' +
    '    - type: heatmap\n' +
    '      maxzoom: 9\n' +
    '      heatmap-intensity: ["interpolate", ["linear"], ["zoom"], 0, 0.8, 9, 3]\n' +
    '      heatmap-radius: ["interpolate", ["linear"], ["zoom"], 0, 3, 9, 20]\n' +
    '      heatmap-opacity: ["interpolate", ["linear"], ["zoom"], 7, 1, 9, 0]\n' +
    '      heatmap-color:\n' +
    '        ["interpolate", ["linear"], ["heatmap-density"],\n' +
    '          0, "rgba(0,0,0,0)", 0.2, "#d3f9d8", 0.5, "#69db7c", 0.8, "#2b8a3e", 1, "#0b3d1a"]\n' +
    '    - type: circle\n' +
    '      minzoom: 7\n' +
    '      circle-color: ["match", ["get", "leisure"], "stadium", "#c92a2a", "#2b8a3e"]\n' +
    '      circle-radius: ["match", ["get", "leisure"], "stadium", 6, 4]\n' +
    '      circle-stroke-color: "#ffffff"\n' +
    '      circle-stroke-width: 1\n' +
    '---\n' +
    '[out:json][timeout:300];\n' +
    '// ~ matches a regular expression. sport can list several sports ("cricket;football"), the regular expression\n' +
    '// below will find cricket whether it\'s by itself or in a semicolon-delimited list; it also leaves out sport=cricket_nets\n' +
    'nwr[leisure~"^(pitch|stadium|sports_centre)$"][sport~"(^|;)cricket(;|$)"];\n' +
    '// out center: one point each, also for pitches mapped as areas\n' +
    'out center;\n' },
  { group: "The planet (countries, continents, the world)", planet: true, name: 'Viking England: place names ending in -by and -thorpe (heat map)', q:
    '---\n' +
    '# Places in England named in Old Norse: -by (a farm or village: Whitby, Grimsby) in red, -thorpe (an outlying\n' +
    '# farm: Scunthorpe) in blue. They mark the Danelaw. The match is on spelling only, so a few other names get in.\n' +
    'options:\n' +
    '  center: [-1.6, 53.0]\n' +
    '  zoom: 5.8\n' +
    'style:\n' +
    '  extends: https://tiles.openfreemap.org/styles/positron\n' +
    '  layers:\n' +
    '    - type: heatmap\n' +
    '      maxzoom: 9\n' +
    '      heatmap-weight: 0.6\n' +
    '      heatmap-intensity: ["interpolate", ["linear"], ["zoom"], 5, 0.6, 9, 2]\n' +
    '      heatmap-radius: ["interpolate", ["linear"], ["zoom"], 5, 6, 9, 22]\n' +
    '      heatmap-opacity: ["interpolate", ["linear"], ["zoom"], 7.5, 0.85, 9, 0]\n' +
    '      heatmap-color:\n' +
    '        ["interpolate", ["linear"], ["heatmap-density"],\n' +
    '          0, "rgba(0,0,0,0)", 0.15, "#ffe3e3", 0.4, "#ff8787", 0.7, "#e03131", 1, "#5c0a0a"]\n' +
    '    - type: circle\n' +
    '      minzoom: 7\n' +
    '      circle-color: ["match", ["get", "ending"], "thorpe", "#1971c2", "#e03131"]\n' +
    '      circle-radius: ["interpolate", ["linear"], ["zoom"], 7, 2.5, 12, 6]\n' +
    '      circle-stroke-color: "#ffffff"\n' +
    '      circle-stroke-width: 0.8\n' +
    '    - type: symbol\n' +
    '      minzoom: 9\n' +
    '      text-field: ["get", "name"]\n' +
    '      text-size: 11\n' +
    '      text-offset: [0, 1]\n' +
    '      text-anchor: top\n' +
    '      text-color: ["match", ["get", "ending"], "thorpe", "#0b3d6e", "#7a1010"]\n' +
    '      text-halo-color: "#ffffff"\n' +
    '      text-halo-width: 1.2\n' +
    '---\n' +
    '[out:json][timeout:300];\n' +
    '// area: England\'s boundary as an area to search in, kept in the set .england\n' +
    'area[boundary=administrative][admin_level=4][name="England"]->.england;\n' +
    '// name~"…",i: a regular expression, any case. A word ending in by after a letter (Whitby, Kirkby Stephen, but\n' +
    '// not Stoke-by-Nayland), or in thorp or thorpe (Scunthorpe, Thorpe-le-Soken, Burnham Thorpe).\n' +
    'node[place~"^(city|town|village|hamlet)$"][name~"([a-z]by|thorpe?)([ -]|$)",i](area.england)->.norse;\n' +
    '// node.norse[…]: filter a set again\n' +
    'node.norse[name~"thorpe?([ -]|$)",i]->.thorpe;\n' +
    '// (a; - b;): the elements of a not in b\n' +
    '(node.norse; - node.thorpe;)->.by;\n' +
    '\n' +
    '// convert node: a new node with only the tags listed. ::id=id() keeps its id, so a click still opens it on\n' +
    '// openstreetmap.org. ending is a tag we make here, so the style can use it to assign the colour\n' +
    'node.by;\n' +
    'convert node ::id=id(), ::geom=geom(), name=t["name"], place=t["place"], ending="by";\n' +
    'out geom;\n' +
    '\n' +
    'node.thorpe;\n' +
    'convert node ::id=id(), ::geom=geom(), name=t["name"], place=t["place"], ending="thorpe";\n' +
    'out geom;\n' },
  { group: "The planet (countries, continents, the world)", planet: true, name: 'Cities and towns within 20 km of an active volcano (globe)', q:
    '---\n' +
    '# Cities and towns within 20 km of a volcano tagged active, and those volcanoes. Click a town for their names.\n' +
    'options:\n' +
    '  center: [140, 5]\n' +
    '  zoom: 2.2\n' +
    '  pitch: 45\n' +
    '  bearing: -25\n' +
    'style:\n' +
    '  extends: https://tiles.openfreemap.org/styles/dark\n' +
    '  projection: {type: globe}\n' +
    '  # a black sky around the globe, the glow at its rim fades as you zoom in\n' +
    '  sky:\n' +
    '    sky-color: "#0b0303"\n' +
    '    atmosphere-blend: ["interpolate", ["linear"], ["zoom"], 0, 0.5, 4, 0]\n' +
    '  layers:\n' +
    '    - type: circle\n' +
    '      filter: ["==", ["get", "kind"], "volcano"]\n' +
    '      circle-color: "#ff3b1f"\n' +
    '      circle-blur: 1\n' +
    '      circle-opacity: 0.5\n' +
    '      circle-radius: ["interpolate", ["exponential", 2], ["zoom"], 1, 4, 10, 120]\n' +
    '    - type: circle\n' +
    '      filter: ["==", ["get", "kind"], "volcano"]\n' +
    '      circle-color: "#ffd000"\n' +
    '      circle-radius: 2.5\n' +
    '    - type: circle\n' +
    '      filter: ["==", ["get", "kind"], "town"]\n' +
    '      circle-color: ["match", ["get", "place"], "city", "#ffffff", "#9ecbff"]\n' +
    '      circle-radius: ["match", ["get", "place"], "city", 4, 2.5]\n' +
    '      circle-stroke-color: "#000000"\n' +
    '      circle-stroke-width: 0.6\n' +
    '    - type: symbol\n' +
    '      filter: ["==", ["get", "kind"], "town"]\n' +
    '      minzoom: 5\n' +
    '      text-field: ["get", "name"]\n' +
    '      text-size: 11\n' +
    '      text-offset: [0, 1]\n' +
    '      text-anchor: top\n' +
    '      text-color: "#ffffff"\n' +
    '      text-halo-color: "#000000"\n' +
    '      text-halo-width: 1.2\n' +
    '---\n' +
    '[out:json][timeout:600];\n' +
    '// a key with a colon needs quotes\n' +
    'node[natural=volcano]["volcano:status"=active]->.volcanoes;\n' +
    '// around.set:metres: within that distance of anything in the set, in a straight line\n' +
    'node[place~"^(city|town)$"](around.volcanoes:20000)->.towns;\n' +
    '// foreach: run the block once per town, with that town alone in .t\n' +
    'foreach.towns->.t {\n' +
    '  // the volcanoes near this one town\n' +
    '  node.volcanoes(around.t:20000)->.near;\n' +
    '  node.t;\n' +
    '  // convert node: a new node with only the tags listed; ::id=id() keeps the town\'s id.\n' +
    '  // near.set(t["name"]): the names in .near, joined with semicolons\n' +
    '  convert node ::id=id(), ::geom=geom(), kind="town", name=t["name"], place=t["place"], population=t["population"],\n' +
    '    volcanoes=near.set(t["name"]);\n' +
    '  out geom;\n' +
    '}\n' +
    'node.volcanoes;\n' +
    'convert node ::id=id(), ::geom=geom(), kind="volcano", name=t["name"], ele=t["ele"];\n' +
    'out geom;\n' },
  { group: "The planet (countries, continents, the world)", planet: true, name: 'Tanzania: villages by distance to a school', q:
    '---\n' +
    '# Tanzania\'s villages and hamlets by distance to the nearest mapped school (amenity=school), in a straight line.\n' +
    '# Green: under 2 km. Amber: 2 to 5 km. Red: over 5 km, or the school isn\'t mapped yet.\n' +
    'options:\n' +
    '  center: [35, -7.5]\n' +
    '  zoom: 5.2\n' +
    '  pitch: 45\n' +
    '  bearing: -15\n' +
    'style:\n' +
    '  extends: https://tiles.openfreemap.org/styles/positron\n' +
    '  layers:\n' +
    '    - type: circle\n' +
    '      circle-color: ["match", ["get", "school_km"], "under 2", "#2f9e44", "2 to 5", "#f59f00", "#e03131"]\n' +
    '      circle-radius: ["interpolate", ["linear"], ["zoom"], 5, ["match", ["get", "school_km"], "over 5", 2.4, 1.4], 12, 6]\n' +
    '      circle-opacity: 0.85\n' +
    '---\n' +
    '[out:json][timeout:300];\n' +
    '// a country as an area, found by its ISO code\n' +
    'area[boundary=administrative][admin_level=2]["ISO3166-1"="TZ"]->.tz;\n' +
    'nwr[amenity=school](area.tz)->.schools;\n' +
    'node[place~"^(village|hamlet)$"](area.tz)->.places;\n' +
    '// around.schools:2000: within 2,000 m of any school (of its outline, if it is mapped as an area)\n' +
    'node.places(around.schools:2000)->.within2;\n' +
    'node.places(around.schools:5000)->.within5;\n' +
    '// (a; - b;): in a but not in b. That gives the bands without measuring any distance.\n' +
    '(.within5; - .within2;)->.from2to5;\n' +
    '(.places; - .within5;)->.beyond5;\n' +
    '// convert node: a new node with only the tags listed; ::id=id() keeps its id, so a click still opens the\n' +
    '// village on openstreetmap.org. school_km is a tag made here, for the style\'s colours.\n' +
    'node.within2;  convert node ::id=id(), ::geom=geom(), name=t["name"], place=t["place"], school_km="under 2"; out geom;\n' +
    'node.from2to5; convert node ::id=id(), ::geom=geom(), name=t["name"], place=t["place"], school_km="2 to 5"; out geom;\n' +
    'node.beyond5;  convert node ::id=id(), ::geom=geom(), name=t["name"], place=t["place"], school_km="over 5"; out geom;\n' },
  { group: "The planet (countries, continents, the world)", planet: true, name: 'Shared taxis and minibuses: every road, by number of routes (globe)', q:
    '---\n' +
    '# Shared-taxi and minibus routes. From afar a heat map of the routes; close up, each road they use, brighter\n' +
    '# and wider the more routes run along it. Click a road for the number.\n' +
    'options:\n' +
    '  center: [60, 15]\n' +
    '  zoom: 1.6\n' +
    'style:\n' +
    '  extends: https://tiles.openfreemap.org/styles/dark\n' +
    '  projection: {type: globe}      # a globe (MapLibre style spec)\n' +
    '  # a violet sky around the globe\n' +
    '  sky:\n' +
    '    sky-color: "#160b26"\n' +
    '    atmosphere-blend: 0.4\n' +
    '  layers:\n' +
    '    # from afar: where the routes are, fading out as the roads come in\n' +
    '    - type: heatmap\n' +
    '      filter: ["==", ["get", "@type"], "relation"]\n' +
    '      maxzoom: 10\n' +
    '      heatmap-radius: ["interpolate", ["linear"], ["zoom"], 0, 6, 9, 30]\n' +
    '      heatmap-intensity: ["interpolate", ["linear"], ["zoom"], 0, 1, 9, 2]\n' +
    '      heatmap-opacity: ["interpolate", ["linear"], ["zoom"], 7, 0.9, 10, 0]\n' +
    '      heatmap-color:\n' +
    '        ["interpolate", ["linear"], ["heatmap-density"],\n' +
    '          0, "rgba(0,0,0,0)", 0.15, "#7a1fa2", 0.4, "#ff6b35", 0.7, "#ffb347", 1, "#ffffff"]\n' +
    '    # close up: each road, by its number of routes\n' +
    '    - type: line\n' +
    '      filter: ["==", ["get", "@type"], "way"]\n' +
    '      minzoom: 7\n' +
    '      line-color: "#ff9f1c"\n' +
    '      line-opacity: 0.15\n' +
    '      line-blur: 4\n' +
    '      line-width: ["interpolate", ["linear"], ["zoom"], 2, 4, 14, 18]\n' +
    '    - type: line\n' +
    '      filter: ["==", ["get", "@type"], "way"]\n' +
    '      minzoom: 7\n' +
    '      line-cap: round\n' +
    '      line-join: round\n' +
    '      line-color:\n' +
    '        ["interpolate", ["linear"], ["to-number", ["get", "routes"]],\n' +
    '          1, "#ffb347", 5, "#ff6b35", 20, "#ff2e63", 50, "#ffffff"]\n' +
    '      line-width:\n' +
    '        ["interpolate", ["linear"], ["zoom"],\n' +
    '          2, 0.8,\n' +
    '          14, ["interpolate", ["linear"], ["to-number", ["get", "routes"]], 1, 1.5, 50, 8]]\n' +
    '---\n' +
    '[out:json][timeout:900];\n' +
    '// a public transport line is a relation with type=route; route= says what runs on it\n' +
    'rel[type=route][route~"^(share_taxi|minibus)$"]->.routes;\n' +
    '// way(r.set): the ways that are members of those relations, each once\n' +
    'way(r.routes)->.roads;\n' +
    'foreach.roads->.w {\n' +
    '  // rel(bw.set): the relations this way is a member of ("backwards" from way to relation)\n' +
    '  rel.routes(bw.w)->.on;\n' +
    '  way.w;\n' +
    '  // convert way: a new way with only the tags listed; ::id=id() keeps its id, ::geom=geom() its line.\n' +
    '  // on.count(relations): how many routes use this road\n' +
    '  convert way ::id=id(), ::geom=geom(), name=t["name"], routes=on.count(relations);\n' +
    '  out geom;\n' +
    '}\n' +
    '// one point per route, for the heat map: center() of the route\'s whole geometry\n' +
    'rel.routes;\n' +
    'convert relation ::id=id(), ::geom=center(geom()), name=t["name"];\n' +
    'out geom;\n' },
  { group: "The planet (countries, continents, the world)", planet: true, name: 'Mobile money agents and banks per country (3D columns)', q:
    '---\n' +
    '# Mobile money agents per country, as 3D columns: the height is the number mapped, the colour the agents per\n' +
    '# mapped bank (purple: no bank mapped). Only countries with an agent. It counts what is mapped, which varies\n' +
    '# a lot between countries. Ctrl+drag (or right-drag) tilts the map.\n' +
    'options:\n' +
    '  center: [20, -2]\n' +
    '  zoom: 2.7\n' +
    '  pitch: 50\n' +
    '  bearing: -15\n' +
    'style:\n' +
    '  extends: https://tiles.openfreemap.org/styles/positron\n' +
    '  # a low sun from the west shades the columns\' east faces (anchor: map keeps it put when the map turns)\n' +
    '  light: {anchor: map, position: [1.5, 270, 70], color: "#fff0d9", intensity: 0.6}\n' +
    '  layers:\n' +
    '    - type: fill-extrusion\n' +
    '      fill-extrusion-height: ["*", 12000, ["sqrt", ["to-number", ["get", "agents"]]]]\n' +
    '      fill-extrusion-opacity: 0.85\n' +
    '      fill-extrusion-color:\n' +
    '        ["case", ["<", ["to-number", ["get", "per_bank"]], 0], "#7c3aed",\n' +
    '          ["interpolate", ["linear"], ["to-number", ["get", "per_bank"]],\n' +
    '            0, "#fde68a", 1, "#fbbf24", 5, "#f97316", 20, "#dc2626"]]\n' +
    '---\n' +
    '[out:json][timeout:900];\n' +
    '// every country: an admin_level=2 boundary with a two-letter ISO code\n' +
    'area[boundary=administrative][admin_level=2]["ISO3166-1"~"^..$"]->.countries;\n' +
    '// foreach: run the block once per country, with that country alone in .c\n' +
    'foreach.countries->.c {\n' +
    '  nwr[amenity=mobile_money_agent](area.c)->.agents;\n' +
    '  // if: only countries with at least one agent\n' +
    '  if (agents.count(nwr) > 0) {\n' +
    '    nwr[amenity=bank](area.c)->.banks;\n' +
    '    // pivot: from the area back to the boundary relation it was made from\n' +
    '    rel(pivot.c)->.country;\n' +
    '    // where the column stands: the relation\'s member with the role label, else its capital (admin_centre).\n' +
    '    // A country with neither gets no column.\n' +
    '    node(r.country:"label")->.anchor;\n' +
    '    if (anchor.count(nodes) == 0) { node(r.country:"admin_centre")->.anchor; }\n' +
    '    node.anchor;\n' +
    '    // convert relation: a new element with the country\'s id (country.u(id()): the id of the one relation\n' +
    '    // in .country), so a click opens the country on openstreetmap.org. Its shape is a square of 1.6 degrees\n' +
    '    // around the node: pt makes a point, lstr a line through points, poly a polygon from a closed line.\n' +
    '    convert relation ::id=country.u(id()),\n' +
    '      ::geom=poly(lstr(pt(lat() - 0.8, lon() - 0.8), pt(lat() - 0.8, lon() + 0.8),\n' +
    '                       pt(lat() + 0.8, lon() + 0.8), pt(lat() + 0.8, lon() - 0.8),\n' +
    '                       pt(lat() - 0.8, lon() - 0.8))),\n' +
    '      name=c.u(is_tag("name:en") ? t["name:en"] : t["name"]),\n' +
    '      agents=agents.count(nwr), banks=banks.count(nwr),\n' +
    '      // -1: agents but no bank mapped at all (purple)\n' +
    '      per_bank=(banks.count(nwr) > 0 ? agents.count(nwr) / banks.count(nwr) : -1);\n' +
    '    out geom;\n' +
    '  }\n' +
    '}\n' },
  { group: "The planet (countries, continents, the world)", planet: true, name: 'Indonesia: religions by regency (choropleth; about 20 s, 89 MB)', q:
    '---\n' +
    '# Indonesia\'s regencies and cities, coloured by the religion with the most mapped places of worship: Muslim\n' +
    '# green, Christian blue, Hindu orange, Buddhist yellow, Confucian, Taoist or Chinese folk pink, none grey.\n' +
    '# Stronger colour: a larger share. It counts places of worship, not people. About 20 s and 89 MB.\n' +
    'options:\n' +
    '  center: [118, -2.5]\n' +
    '  zoom: 3.9\n' +
    'style:\n' +
    '  extends: https://tiles.openfreemap.org/styles/positron\n' +
    '  layers:\n' +
    '    # the style finds the largest count (Overpass QL has no max of two numbers): its religion is the colour,\n' +
    '    # its share of the regency\'s places the strength (40 % faint, all of them strong)\n' +
    '    - type: fill\n' +
    '      fill-color:\n' +
    '        ["let", "i", ["to-number", ["get", "islam"]], "k", ["to-number", ["get", "christian"]],\n' +
    '          "h", ["to-number", ["get", "hindu"]],\n' +
    '          "b", ["to-number", ["get", "buddhist"]], "c", ["to-number", ["get", "confucian_taoist_chinese_folk"]],\n' +
    '          ["let", "m", ["max", ["var", "i"], ["var", "k"], ["var", "h"], ["var", "b"], ["var", "c"]],\n' +
    '            ["case", ["==", ["var", "m"], 0], "#adb5bd",\n' +
    '              ["==", ["var", "m"], ["var", "h"]], "#f76707", ["==", ["var", "m"], ["var", "i"]], "#2f9e44",\n' +
    '              ["==", ["var", "m"], ["var", "k"]], "#1971c2",\n' +
    '              ["==", ["var", "m"], ["var", "b"]], "#fab005", "#c2255c"]]]\n' +
    '      fill-opacity:\n' +
    '        ["let", "i", ["to-number", ["get", "islam"]], "k", ["to-number", ["get", "christian"]],\n' +
    '          "h", ["to-number", ["get", "hindu"]],\n' +
    '          "b", ["to-number", ["get", "buddhist"]], "c", ["to-number", ["get", "confucian_taoist_chinese_folk"]],\n' +
    '          ["let", "m", ["max", ["var", "i"], ["var", "k"], ["var", "h"], ["var", "b"], ["var", "c"]],\n' +
    '            ["interpolate", ["linear"], ["/", ["var", "m"], ["max", 1, ["to-number", ["get", "places"]]]],\n' +
    '              0.4, 0.25, 1, 0.8]]]\n' +
    '    - type: line\n' +
    '      line-color: "#495057"\n' +
    '      line-width: 0.6\n' +
    '---\n' +
    '[out:json][timeout:300];\n' +
    'area[boundary=administrative][admin_level=2]["ISO3166-1"="ID"]->.indonesia;\n' +
    '// admin_level=5 in Indonesia: regencies (kabupaten) and cities (kota)\n' +
    'rel[boundary=administrative][admin_level=5](area.indonesia)->.regencies;\n' +
    '// foreach: run the block once per regency, with that one relation in .r\n' +
    'foreach.regencies->.r {\n' +
    '  // map_to_area: the relation as an area to search in\n' +
    '  .r map_to_area->.a;\n' +
    '  // [religion]: has the key, with any value\n' +
    '  nwr[amenity=place_of_worship][religion](area.a)->.pw;\n' +
    '  nwr.pw[religion=muslim]->.islam;\n' +
    '  nwr.pw[religion=christian]->.christian;\n' +
    '  nwr.christian[denomination~"catholic"]->.catholic;\n' +
    '  nwr.pw[religion=hindu]->.hindu;\n' +
    '  nwr.pw[religion=buddhist]->.buddhist;\n' +
    '  nwr.pw[religion~"^(confucian|taoist|chinese_folk)$"]->.confucian;\n' +
    '  rel.r;\n' +
    '  // convert relation: a new relation with only the tags listed; ::id=id() keeps its id, ::geom=geom() its\n' +
    '  // outline. The boundary tag makes the page fill it as a polygon. set.count(nwr): how many are in the set.\n' +
    '  convert relation ::id=id(), ::geom=geom(), boundary=t["boundary"], name=t["name"],\n' +
    '    places=pw.count(nwr), islam=islam.count(nwr), christian=christian.count(nwr), of_them_catholic=catholic.count(nwr),\n' +
    '    hindu=hindu.count(nwr), buddhist=buddhist.count(nwr), confucian_taoist_chinese_folk=confucian.count(nwr);\n' +
    '  out geom;\n' +
    '}\n' },
];
