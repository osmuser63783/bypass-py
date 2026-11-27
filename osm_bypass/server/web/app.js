// SPDX-License-Identifier: AGPL-3.0-or-later
// The Bypass page: editor, map, running queries on the server's open library, and the results (map,
// raw data, table, notes) with their exports: download, GeoJSON, CSV, Load into JOSM.
// The map is ui-map.js (shared with the browser version); libraries.js and wizard.js add the dialogs.
// A classic script: start() runs once every script has loaded.
"use strict";

const LS = { get(k, d) { try { const v = localStorage.getItem("bypass." + k); return v === null ? d : v; } catch (e) { return d; } },
             set(k, v) { try { localStorage.setItem("bypass." + k, v); } catch (e) {} } };
const API = location.origin + "/api/interpreter";
const DEFAULT_QUERY = '// Ctrl/Cmd+Enter runs the query; Examples has more\n[out:json];\nnwr[shop][!opening_hours]({{bbox}});\nout center;';
const MAP_LIMIT = 200000;              // elements drawn on the map at most (MapLibre copes; the browser tab is the limit)
const TABLE_PAGE = 100;                // rows on one page of the Table tab
const TABLE_COLS = 30;                 // tag columns shown at first, the most common ones (a button shows all)
const TABLE_FILTER_MS = 200;           // typing in the Table's filter: wait this long before filtering
const JOSM_LIMIT = 2000;               // objects sent to JOSM's Remote Control at once
const OSM_TYPES = { node: "n", way: "w", relation: "r" };
const FM_IGNORED = ["server", "type", "controls", "transform", "querySources"];   // Ultra front matter not used here
const $ = (id) => document.getElementById(id);

let info = null;                       // /bypass/info: the open library
let lastView = null;                   // the map view a query's {{bbox}}/{{center}} come from
let last = null;                       // the last successful result, for exports

function esc(s) { return String(s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
function setStatus(t, cls) { const s = $("status"); s.textContent = t; s.className = cls || ""; return s; }
function fmtBytes(n) {
  if (n == null) return "–";
  const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0;
  while (n >= 1000 && i < u.length - 1) { n /= 1000; i++; }
  return (i ? n.toFixed(n < 10 ? 1 : 0) : n) + " " + u[i];
}
function fmtDate(iso) {
  if (!iso) return null;
  const d = new Date(iso);
  return isNaN(d) ? String(iso).slice(0, 10) : d.toLocaleDateString([], { day: "numeric", month: "short", year: "numeric" });
}
async function postJSON(url, body) {
  return (await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })).json();
}
function downloadText(text, type, name) {
  const a = document.createElement("a"); a.href = URL.createObjectURL(new Blob([text], { type }));
  a.download = name; document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 60000);
}
function button(label, fn, title) {
  const b = document.createElement("button"); b.textContent = label; b.onclick = fn; if (title) b.title = title; return b;
}
const FLASH_MS = 1200;
/** Shows on a button, briefly, that its action happened (for actions with nothing else to see, such as copying). */
function flash(b, text) {
  if (!b || b.dataset.label) return;
  b.dataset.label = b.textContent; b.textContent = text;
  setTimeout(() => { b.textContent = b.dataset.label; delete b.dataset.label; }, FLASH_MS);
}
/**
 * The few back-end commands the Wizard uses (the browser version's worker commands), answered by this server.
 * "run" fails with the error's kind, as the worker's calls do.
 */
async function call(cmd, args = {}) {
  if (cmd === "run") {
    const res = await postJSON("/bypass/run", { query: args.query, bbox: args.bbox, center: args.center, default_format: "xml" });
    if (!res.ok) throw Object.assign(new Error(res.error), { kind: res.kind });
    return res;
  }
  if (cmd === "tagSuggest") {
    const p = new URLSearchParams({ prefix: args.prefix || "", limit: args.limit || 10 });
    if (args.key) p.set("key", args.key);
    if (lastView) p.set("bbox", lastView.bbox.join(","));
    return (await fetch("/bypass/tags?" + p)).json();
  }
  if (cmd === "suggestName") return (await (await fetch("/bypass/place?bbox=" + args.bbox.join(","))).json()).name;
  throw new Error("unknown command " + cmd);
}

// ---- editor: a small Overpass QL mode
CodeMirror.defineSimpleMode("overpassql", {
  start: [
    { regex: /\/\*/, token: "comment", next: "comment" },
    { regex: /\/\/.*/, token: "comment" },
    { regex: /^---\s*$/, token: "meta" },
    { regex: /#.*/, token: "comment", sol: true },     // YAML comments in front matter (Overpass QL has no #)
    { regex: /\s+#.*/, token: "comment" },
    { regex: /"(?:[^\\"]|\\.)*"?|'(?:[^\\']|\\.)*'?/, token: "string" },
    { regex: /\{\{[\s\S]*?\}\}/, token: "meta" },
    { regex: /\b(?:node|way|relation|rel|nwr|nw|nr|wr|area|derived|out|make|convert|foreach|for|if|else|complete|is_in|map_to_area|local|timeline|retro|compare)\b/, token: "keyword" },
    { regex: /\b(?:body|skel|ids|tags|meta|count|geom|bb|center|qt|asc|noids|around|poly|pivot|bbox|timeout|maxsize|date|diff|adiff|csv|json|xml|popup)\b/, token: "variable-2" },
    { regex: /-?\d+(?:\.\d+)?(?:e[-+]?\d+)?/i, token: "number" },
    { regex: /->|!=|!~|=|~|<<|>>|<|>|\.|::|&&|\|\||!/, token: "operator" },
  ],
  comment: [{ regex: /.*?\*\//, token: "comment", next: "start" }, { regex: /.*/, token: "comment" }],
});
const cm = CodeMirror($("editor"), {
  value: LS.get("query", DEFAULT_QUERY), mode: "overpassql", lineNumbers: true, lineWrapping: true, indentUnit: 2,
  extraKeys: { "Ctrl-Enter": () => run(), "Cmd-Enter": () => run() },
});
cm.on("change", () => LS.set("query", cm.getValue()));
// The front matter's view options (center, zoom, bounds, pitch, bearing) apply only when they're new: on the first
// Run of a query opened in the editor (an example, a saved query, a link) or after they were edited. Other Runs
// leave the map as the user set it. Overpass Ultra applies them only when the page loads.
let appliedOptions = null;               // the options last applied, as JSON
// A shared link's view (C and camera) is the view its sender had: the first Run of its query keeps it, without the
// front matter's options or zoom to data. Its options apply once they're edited, like any other Run's.
let linkViewPending = false, linkViewNote = null;
cm.on("change", (_, ch) => { if (ch?.origin === "setValue") { appliedOptions = null; linkViewPending = false; } });
const VIEW_OPTIONS = ["center", "zoom", "bounds", "pitch", "bearing", "roll"];
/** Called when a link set the map view, with the query now in the editor. */
function keepLinkView(text) {
  let options = null;
  try { options = splitFrontMatter(text).config?.options ?? null; } catch (e) { /* the Run shows the error */ }
  appliedOptions = JSON.stringify(options);
  linkViewPending = true;
  const set = options && typeof options === "object" ? VIEW_OPTIONS.filter(k => k in options) : [];
  linkViewNote = set.length ? `Showing the link's map view. The front matter's ${set.join(", ")} apply once you ` +
    "change them." : null;
}
/** Applies the front matter's view options if they're new; returns a note saying so, or null. */
function applyNewOptions(options) {
  const key = JSON.stringify(options ?? null);
  if (key === appliedOptions) return null;
  appliedOptions = key;
  const o = options && typeof options === "object" ? options : {};
  rmap.applyOptions(o);                  // also with none: levels a tilt the last front matter set
  const set = VIEW_OPTIONS.filter(k => k in o);
  if (!set.length) return null;
  return `Map ${set.join(", ")} set by the front matter. Run won't move the map again until you change them.`;
}

// ---- map
function savedView() {
  try { const v = JSON.parse(LS.get("view", "")); return v && v.z >= 3 ? v : null; } catch (e) { return null; }
}
// a first visit (or a saved view zoomed out past 3) opens on one of these places, picked at random; a regional
// library then fits the map to its data (showInfo), the planet and no library keep the place: the world in view
// would run a query on the whole planet, or offer to load it. Each is mapped in detail and on another continent.
// The map opens zoomed so that all of it lies inside a box FIRST_VIEW_HALF_KM around the place, whatever the
// screen's size: loading that box from the planet bundle is 14–26 MB (November 2026), about zoom 13 on a desktop.
// As in Bypass Web (browser/app/map.js).
const FIRST_PLACES = [                   // [lat, lng]
  [-6.8160, 39.2800],                    // Dar es Salaam, Kariakoo
  [35.6600, 139.7000],                   // Tokyo, Shibuya
  [-37.8140, 144.9630],                  // Melbourne, the city centre
  [45.5230, -73.5800],                   // Montréal, Le Plateau
  [-34.9050, -56.1850],                  // Montevideo, Centro
];
const FIRST_VIEW_HALF_KM = 3;
const KM_PER_DEGREE = 111.32;            // of latitude, and of longitude at the equator
const WORLD_PX_AT_ZOOM_0 = 512;          // MapLibre draws the world 512 px wide (and 512 px tall, in Mercator) at zoom 0
const NO_SIZE_ZOOM = 13;                 // a page opened with no size yet (log2(0) would zoom out to the world)
const mercY = lat => Math.log(Math.tan(Math.PI / 4 + lat * Math.PI / 360));   // radians; the world is 2π tall
/** The zoom at which the whole map element fits in a box halfKm around [lat, lng]. */
function zoomInside([lat, lng], halfKm, el) {
  const wPx = el.clientWidth || window.innerWidth, hPx = el.clientHeight || window.innerHeight;
  if (!(wPx > 0 && hPx > 0)) return NO_SIZE_ZOOM;
  const dLat = halfKm / KM_PER_DEGREE, dLng = dLat / Math.cos(lat * Math.PI / 180);
  const zx = Math.log2(wPx / WORLD_PX_AT_ZOOM_0 * 360 / (2 * dLng));
  const zy = Math.log2(hPx / WORLD_PX_AT_ZOOM_0 * 2 * Math.PI / (mercY(lat + dLat) - mercY(lat - dLat)));
  return Math.max(zx, zy);
}
const sv = savedView();
const firstPlace = FIRST_PLACES[Math.floor(Math.random() * FIRST_PLACES.length)];
const firstView = sv ? null : { center: firstPlace, zoom: zoomInside(firstPlace, FIRST_VIEW_HALF_KM, $("map")) };
const rmap = new ResultMap($("map"), {
  basemap: LS.get("basemap", DEFAULT_BASEMAP), center: sv ? [sv.lat, sv.lng] : firstView.center, zoom: sv ? sv.z : firstView.zoom,
  onError: (m) => { if (!/Failed to fetch|AbortError/.test(m)) console.warn("map:", m); },
  onAreaClick: (id, name, box) => { if (!running && dl.hidden) openLibrary(id, box); },
  // a query's front matter style replaces the basemap: no menu while it does (the saved choice stays for later)
  onStyleSource: (fromQuery) => { $("basemap").hidden = fromQuery; },
});
for (const [k, b] of Object.entries(BASEMAPS)) { const o = document.createElement("option"); o.value = k; o.textContent = b.label; $("basemap").appendChild(o); }
$("basemap").value = rmap.basemapName;
$("basemap").onchange = () => { rmap.setBasemap($("basemap").value); LS.set("basemap", $("basemap").value); };
rmap.on("moveend", () => { const v = rmap.view(); if (v) LS.set("view", JSON.stringify({ lat: v.center[0], lng: v.center[1], z: v.zoom })); });
function noteView() { const v = rmap.view(); if (v) lastView = { bbox: v.bbox, center: v.center }; }
rmap.on("moveend", noteView);
rmap.on("resize", noteView);

// ---- the line between the query and the map: drag it, or focus it and use the arrow keys, to resize them.
// Side by side it moves left and right; on narrow screens (the query above the map) up and down. The sizes are
// % of the page (CSS variables), so they follow the window, and are remembered. Ported from the browser version.
const SPLIT_MIN_PX = 280;                // neither side smaller: the toolbar stays usable, the map keeps its controls
const SPLIT_KEY_STEP = 2;                // % per arrow key
const SPLIT_VAR = { cols: "--left-w", rows: "--top-h" };
const mainEl = document.querySelector("main"), split = $("split");
/** "cols" (side by side) or "rows" (one above the other); null if the page isn't a grid. */
function splitMode() {
  const cs = getComputedStyle(mainEl);
  if (cs.display !== "grid") return null;
  return cs.gridTemplateColumns.trim().split(/\s+/).length > 1 ? "cols" : "rows";
}
/** The query's share of the page in %, kept SPLIT_MIN_PX from either edge. */
function setSplit(mode, pct) {
  const r = mainEl.getBoundingClientRect(), size = mode === "cols" ? r.width : r.height;
  const min = Math.min(50, SPLIT_MIN_PX / size * 100);
  pct = Math.max(min, Math.min(100 - min, pct));
  mainEl.style.setProperty(SPLIT_VAR[mode], pct.toFixed(1) + "%");
  split.setAttribute("aria-valuenow", Math.round(pct));
  return pct;
}
// MapLibre follows its container only every 50 ms (its ResizeObserver is throttled): in between, a dragged map
// keeps its old canvas size, so it shifts or shows a strip of background, then jumps. Resizing and redrawing it
// (what MapLibre's own handler does) once per animation frame keeps it in step.
let mapFitFrame = 0;
function fitMapSoon() {
  if (!mapFitFrame) mapFitFrame = requestAnimationFrame(() => { mapFitFrame = 0; rmap.map.resize(); rmap.map.redraw(); });
}
function splitPct(mode) {
  const l = $("left").getBoundingClientRect(), r = mainEl.getBoundingClientRect();
  return mode === "cols" ? l.width / r.width * 100 : l.height / r.height * 100;
}
for (const mode of Object.keys(SPLIT_VAR)) {
  const v = parseFloat(LS.get("split-" + mode, ""));
  if (isFinite(v)) mainEl.style.setProperty(SPLIT_VAR[mode], v + "%");
}
split.addEventListener("pointerdown", ev => {
  const mode = splitMode();
  if (!mode || ev.button !== 0) return;
  ev.preventDefault();
  split.setPointerCapture(ev.pointerId);
  split.classList.add("drag"); document.body.dataset.splitting = mode;
  let pct = splitPct(mode);
  const move = (e) => {
    const r = mainEl.getBoundingClientRect();
    pct = setSplit(mode, mode === "cols" ? (e.clientX - r.left) / r.width * 100 : (e.clientY - r.top) / r.height * 100);
    fitMapSoon();
  };
  const end = () => {
    split.removeEventListener("pointermove", move); split.removeEventListener("pointerup", end); split.removeEventListener("pointercancel", end);
    split.classList.remove("drag"); delete document.body.dataset.splitting;
    LS.set("split-" + mode, pct.toFixed(1));
  };
  split.addEventListener("pointermove", move);
  split.addEventListener("pointerup", end);
  split.addEventListener("pointercancel", end);
});
split.addEventListener("dblclick", () => {        // back to the stylesheet's sizes
  const mode = splitMode();
  if (!mode) return;
  mainEl.style.removeProperty(SPLIT_VAR[mode]); LS.set("split-" + mode, "");
  fitMapSoon();
});
split.addEventListener("keydown", ev => {
  const mode = splitMode(), keys = mode === "cols" ? ["ArrowLeft", "ArrowRight"] : ["ArrowUp", "ArrowDown"];
  const k = keys.indexOf(ev.key);
  if (!mode || k < 0) return;
  ev.preventDefault();
  LS.set("split-" + mode, setSplit(mode, splitPct(mode) + (k ? 1 : -1) * SPLIT_KEY_STEP).toFixed(1));
  fitMapSoon();
});
/** For screen readers: the line runs up and down (vertical) side by side, across (horizontal) one above the other. */
function splitOrientation() {
  const mode = splitMode();
  if (mode) split.setAttribute("aria-orientation", mode === "rows" ? "horizontal" : "vertical");
}
splitOrientation();
addEventListener("resize", splitOrientation);

// CodeMirror measures itself on window resizes only: the line moving resizes it too
new ResizeObserver(() => cm.refresh()).observe($("editor"));

// ---- tabs
document.querySelectorAll("#tabs button").forEach(b => b.onclick = () => showTab(b.dataset.v));
function showTab(v) {
  document.querySelectorAll("#tabs button").forEach(x => x.classList.toggle("active", x.dataset.v === v));
  document.querySelectorAll(".view").forEach(x => x.classList.toggle("active", x.id === "v-" + v));
  if (v === "map") setTimeout(() => rmap.map.resize(), 0);
}
function badge(n) { const b = $("nbadge"); b.hidden = !n; b.textContent = n; }

// ---- the open library: header line and its outline on the map
/** Rings ([lat, lon] each) of a GeoJSON Polygon or MultiPolygon (a Geofabrik region's outline). */
function outlineRings(g) {
  if (!g) return null;
  const polys = g.type === "Polygon" ? [g.coordinates] : g.type === "MultiPolygon" ? g.coordinates : [];
  return polys.map(p => p[0].map(([lo, la]) => [la, lo]));
}
// areas.gol is the CLI's default library for load-area; the page calls it this
const AREAS_LABEL = "downloaded areas";
/** A library's name in the page: its file name without .gol, "downloaded areas" for areas.gol. */
function libLabel(gol) { const n = String(gol || "").replace(/\.gol$/, ""); return n === "areas" ? AREAS_LABEL : n; }
const capital = s => s.charAt(0).toUpperCase() + s.slice(1);
async function refreshInfo(first) {
  info = await (await fetch("/bypass/info")).json();
  const name = info.no_library ? "No library open" : info.planet ? "Planet" : info.region || capital(libLabel(info.gol));
  const bits = [`<strong>${esc(name)}</strong>`];
  if (info.updating) bits.push("updating · queries paused until done");
  else if (!info.loaded) bits.push(info.no_library || info.can_load ? "no data yet · pan to your area, then click Map data" : "no data");
  else {
    const date = fmtDate(info.data_time || info.timestamp);
    if (date) bits.push("data as of " + esc(date));
    // "data as of" is already there: say only when an update is likely, never "up to date" (a diff can be out
    // within hours of the last check)
    if (info.source === "bundle") { if (updateDue(info.data_time, info.checked)) bits.push("a new release may be out (Map data → Reload)"); }
    else if (!info.updatable) bits.push("doesn't update");
    else if (updateDue(info.data_time, info.checked)) bits.push("update available (Map data)");
    if (info.partial && info.source !== "bundle") bits.push(info.tiles + " tiles loaded");
  }
  $("meta").innerHTML = bits.join(" · ");
  document.title = info.no_library ? "Bypass" : `${name} · Bypass`;
  $("meta").title = `${info.gol}, revision ${info.revision ?? "–"}`;
  fillExamples();
  // info.areas: polygons, each [exterior, ...holes]; setCoverage takes a flat list of rings and nests them itself
  const rings = info.areas && info.areas.length ? info.areas.flat(1) : outlineRings(info.outline);
  if (rings && rings.length) rmap.setCoverage(rings);
  // the planet has data everywhere: its bounds (of the deepest tiles) leave out the poles and the strip at 180°,
  // which a globe shows as a shaded band
  else if (info.bounds && !info.planet) { const [s, w, n, e] = info.bounds; rmap.setCoverage([[[s, w], [s, e], [n, e], [n, w], [s, w]]]); }
  else rmap.setCoverage(null);
  // a regional library opens on its data: on a first visit, or when the view saved last time (on another library,
  // say the planet) lies outside it, where every query would come back empty. A shared link's view stays.
  const saved = savedView();
  const savedHasData = saved && openLibraryCovers([saved.lat, saved.lng]);
  if (first && info.bounds && !info.planet && !savedHasData && !linkView) { const [s, w, n, e] = info.bounds; rmap.fit([s, w, n, e], 14); }
  refreshOtherLibraries();
}

// ---- the other libraries: their outlines on the map (a click opens one), and a banner offering one in view
let otherLibs = [];                    // [{ id: file name, name, boxes: [[w, s, e, n]] }]
let dismissedLib = null;               // the library whose offer was closed with ×
async function refreshOtherLibraries() {
  let d;
  try { d = await (await fetch("/bypass/data")).json(); } catch (e) { return; }
  otherLibs = (d.files || []).filter(f => !f.active && f.box)
    .map(f => ({ id: f.name, name: f.region_name || f.region || f.name.replace(/\.gol$/, ""), boxes: f.boxes && f.boxes.length ? f.boxes : [f.box] }));
  rmap.setOtherAreas(otherLibs);
  offerOtherLibrary();
}
/** When the open library is out of view and another is in it, a banner offers that one (covering most of the view). */
function offerOtherLibrary() {
  const banner = $("area-offer"), v = rmap.view();
  if (!v) return;
  const [s, w, n, e] = v.bbox, b = info && info.bounds;
  const openInView = b && !(b[3] < w || b[1] > e || b[2] < s || b[0] > n);
  let best = null, bestBox = null, bestOverlap = 0;
  for (const a of otherLibs) for (const [bw, bs, be, bn] of a.boxes) {
    const ow = Math.min(e, be) - Math.max(w, bw), oh = Math.min(n, bn) - Math.max(s, bs);
    if (ow > 0 && oh > 0 && ow * oh > bestOverlap) { best = a; bestBox = [bw, bs, be, bn]; bestOverlap = ow * oh; }
  }
  if (!best || openInView || running || !dl.hidden || best.id === dismissedLib) { banner.hidden = true; return; }
  banner.querySelector("span").textContent = `${best.name} covers this view.`;
  banner.querySelector(".open").textContent = "Open";
  banner.querySelector(".open").onclick = () => { banner.hidden = true; openLibrary(best.id, bestBox, false); };
  banner.querySelector(".close").onclick = () => { banner.hidden = true; dismissedLib = best.id; };
  banner.hidden = false;
}
rmap.on("moveend", offerOtherLibrary);

// ---- examples
function fillExamples() {
  const sel = $("examples");
  sel.innerHTML = '<option value="">Examples…</option>';
  const saved = savedQueries();
  if (saved.length) {
    const g = document.createElement("optgroup"); g.label = "Saved queries";
    saved.forEach((x, i) => { const o = document.createElement("option"); o.value = "s" + i; o.textContent = x.name; g.appendChild(o); });
    const o = document.createElement("option"); o.value = "manage"; o.textContent = "Rename or delete saved queries…"; g.appendChild(o);
    sel.appendChild(g);
  }
  const groups = new Map();
  EXAMPLES.forEach((x, i) => {
    if (x.planet && !info?.planet) return;            // whole countries and continents: only on the planet
    if (!groups.has(x.group)) groups.set(x.group, []);
    groups.get(x.group).push(i);
  });
  for (const [label, idx] of groups) {
    const g = document.createElement("optgroup"); g.label = label;
    for (const i of idx) {
      const x = EXAMPLES[i], o = document.createElement("option");
      o.value = i; o.textContent = x.name;
      g.appendChild(o);
    }
    sel.appendChild(g);
  }
}
$("examples").onchange = () => {
  const sel = $("examples"), v = sel.value;
  sel.value = "";
  if (v === "") return;
  if (v === "manage") { openSaved(); return; }
  cm.setValue(v[0] === "s" ? savedQueries()[+v.slice(1)]?.query ?? "" : EXAMPLES[+v].q);
  cm.focus();
};

// ---- saved queries (as Overpass Turbo's Save/Load): kept in this browser, listed at the top of Examples
function savedQueries() { try { return JSON.parse(LS.get("saved", "[]")); } catch (e) { return []; } }
function storeSaved(list) { LS.set("saved", JSON.stringify(list)); fillExamples(); }
/** A name for the editor's query: its first comment, or the date. */
function defaultQueryName(q) {
  const c = /^\s*\/\/\s*(.+)$/m.exec(q.replace(/^---[\s\S]*?\n---\s*\n/, ""));
  return c ? c[1].slice(0, 60) : "Query of " + new Date().toLocaleDateString();
}
$("savebtn").onclick = (ev) => {
  const q = cm.getValue();
  if (!q.trim()) { setStatus("The editor is empty.", "err"); return; }
  const name = prompt("Name for this query:", defaultQueryName(q));
  if (name === null || !name.trim()) return;
  const list = savedQueries(), at = list.findIndex(x => x.name === name.trim());
  if (at >= 0 && !confirm(`Replace the saved query “${name.trim()}”?`)) return;
  const entry = { name: name.trim().slice(0, 80), query: q, saved: Date.now() };
  if (at >= 0) list[at] = entry; else list.unshift(entry);
  storeSaved(list);
  flash(ev.currentTarget, "Saved");
  setStatus(`Saved “${entry.name}” to the top of Examples.`, "ok");
};
const savedov = $("savedov");
function openSaved() {
  const list = savedQueries(), t = $("sv-list");
  t.innerHTML = list.length ? "" : '<tr><td class="muted">No saved queries. Use Save in the toolbar.</td></tr>';
  list.forEach((x, i) => {
    const tr = document.createElement("tr"), name = document.createElement("td"), when = document.createElement("td"), acts = document.createElement("td");
    name.textContent = x.name; when.className = "muted"; when.textContent = new Date(x.saved).toLocaleDateString();
    const div = document.createElement("div"); div.className = "acts";
    div.append(button("Load", () => { cm.setValue(x.query); savedov.hidden = true; }),
      button("Rename", () => { const n = prompt("New name:", x.name); if (n && n.trim()) { list[i].name = n.trim().slice(0, 80); storeSaved(list); openSaved(); } }),
      button("Delete", () => { if (confirm(`Delete the saved query “${x.name}”?`)) { list.splice(i, 1); storeSaved(list); openSaved(); } }));
    acts.append(div); tr.append(name, when, acts); t.append(tr);
  });
  savedov.hidden = false;
}
$("sv-close").onclick = () => { savedov.hidden = true; };
savedov.addEventListener("click", ev => { if (ev.target === savedov) savedov.hidden = true; });

// ---- About (privacy, licence, credits): a static dialog in index.html
const privov = $("privov");
$("privbtn").onclick = () => { privov.hidden = false; };
$("pv-close").onclick = () => { privov.hidden = true; };
privov.addEventListener("click", ev => { if (ev.target === privov) privov.hidden = true; });
document.addEventListener("keydown", ev => { if (ev.key === "Escape") { savedov.hidden = true; privov.hidden = true; } });

// ---- run
const runBtn = $("run");
runBtn.onclick = () => running ? stopRun() : run();
// ---- run, and Stop while it runs
const RUN_BUSY_DELAY_MS = 250;         // quicker runs finish without an animation flashing up
const RUN_TICK_MS = 100;
const DRAW_NOTICE_MIN = 5000;          // from this many elements, "Drawing…" before the map draws them
let running = false, busyTimer = null;
let queriesClosed = false;            // the open library is closed for its update (libraries.js watchJob)
function setRunning(on) {
  running = on;
  runBtn.textContent = on ? "Stop" : "Run";
  runBtn.classList.toggle("primary", !on);
  runBtn.classList.toggle("stop", on);
  runBtn.title = on ? "Stop the query (Esc)" : "Run (Ctrl/Cmd+Enter)";
  runBtn.disabled = !on && queriesClosed;
}
/** The spinner, elapsed time and moving bar, shown once a run takes longer than RUN_BUSY_DELAY_MS. */
function showBusy(t0) {
  const tick = () => {
    const st = setStatus(`Running… ${((performance.now() - t0) / 1000).toFixed(1)} s`);
    const sp = document.createElement("span"); sp.className = "spinner"; st.prepend(sp);
    $("busybar").hidden = false;
    busyTimer = setTimeout(tick, RUN_TICK_MS);
  };
  busyTimer = setTimeout(tick, RUN_BUSY_DELAY_MS);
}
function hideBusy() { clearTimeout(busyTimer); busyTimer = null; $("busybar").hidden = true; }
/** Asks the server to stop the query; the engine stops at its next check and the run answers "stopped". */
async function stopRun() {
  if (!running) return;
  runBtn.disabled = true; runBtn.textContent = "Stopping…";
  try { await fetch("/bypass/stop", { method: "POST" }); } catch (e) { /* the run's own answer says what happened */ }
}
document.addEventListener("keydown", ev => {      // Esc stops a running query (dialogs close on Esc instead)
  if (ev.key === "Escape" && running && !document.querySelector(".overlay:not([hidden])")) stopRun();
});

async function run() {
  if (running) return;
  let fm;
  try { fm = splitFrontMatter(cm.getValue()); } catch (e) { showError({ kind: "error", error: e.message }); return; }
  fm.optionsNote = applyNewOptions(fm.config?.options);
  rmap.setBox("incomplete", null);
  noteView();
  const v = lastView || { bbox: null, center: null };
  if (!fm.query.trim()) { setStatus("Write a query first, or pick one from Examples.", "err"); return; }
  if (!(await planRun(fm, v))) return;          // nothing here covers the query's area: the Run dialog (rundialog.js)
  setRunning(true); setStatus("Running…");
  const t0 = performance.now();
  showBusy(t0);
  let res;
  try { res = await postJSON("/bypass/run", { query: fm.query, bbox: v.bbox, center: v.center, default_format: "xml" }); }
  catch (e) { hideBusy(); setRunning(false); setStatus("The server didn't answer: " + e.message, "err"); return; }
  hideBusy(); setRunning(false);
  if (!res.ok && res.kind === "stopped") { setStatus(`Stopped after ${((performance.now() - t0) / 1000).toFixed(1)} s.`); return; }
  if (!res.ok) { showError(res); return; }
  if (res.elements.length >= DRAW_NOTICE_MIN) {      // drawing blocks the page: say so, and let the browser show it
    const st = setStatus(`Drawing ${res.elements.length.toLocaleString()} elements on the map…`);
    const sp = document.createElement("span"); sp.className = "spinner"; st.prepend(sp);
    await new Promise(r => requestAnimationFrame(() => setTimeout(r, 0)));
  }
  showRunResult(res, fm, Math.round(performance.now() - t0));
  afterRunNotes(fm, v);
}
/** A successful answer from the open library. */
function showRunResult(res, fm, total) {
  const n = res.elements.length;
  last = res;
  const keepView = linkViewPending;
  linkViewPending = false;
  const drawn = draw(res.elements, fm.config, { fit: !keepView });
  const notes = [...(res.notes || [])];
  if (fm.optionsNote) notes.push(fm.optionsNote);
  if (keepView && linkViewNote) notes.push(linkViewNote);
  const ignored = FM_IGNORED.filter(k => fm.config && k in fm.config);
  if (ignored.length) notes.push(`Front matter ${ignored.join(", ")} ignored. Queries run on the open library.`);
  const where = `${res.ms} ms engine, ${total} ms total`;
  const counted = n === 1 && res.elements[0].type === "count" ? +res.elements[0].tags.total : null;
  setStatus((counted != null ? `${counted.toLocaleString()} counted` : `${n.toLocaleString()} element${n === 1 ? "" : "s"}`) +
            ` · ${where}` +
            (drawn.skipped ? ` · ${drawn.skipped.toLocaleString()} not drawn (no coordinates or over the limit)` : ""), "ok");
  showData(res); showTable(res); showNotes(notes, res.query !== fm.query ? res.query : null);
  if (n && !drawn.count) showTab("table");
  else if (drawn.count) showTab("map");
}

const OUT_META = /\bout(\s+(?:\w+\s+)*)meta\b/;             // test with this; replace all with a global copy
function showError(res) {
  rmap.clearResults();
  const prefix = { unsupported: "", incomplete: "Incomplete data: ", crash: "Bug in Bypass: " }[res.kind] ?? "Error: ";
  const msg = res.kind === "incomplete" ? res.error.replace(/ Load its full extent: gol load.*$/, "") : res.error;
  const st = setStatus(prefix + msg, "err");
  const box = $("notes");
  box.innerHTML = `<div class="note err">${esc(prefix + msg)}</div>`;
  const note = box.firstChild;
  if (res.kind === "incomplete" && res.bbox) {               // outline what's missing, and offer to load it
    const [w, s, e, n] = res.bbox;
    rmap.setBox("incomplete", [s, w, n, e]);
    if (info && info.can_load) { st.appendChild(button("Download this area…", () => loadArea([s, w, n, e]))); note.appendChild(button("Download this area…", () => loadArea([s, w, n, e]))); }
  }
  if (res.kind === "unsupported" && OUT_META.test(cm.getValue()))      // JOSM-style queries: the tags and geometry still work
    note.appendChild(button("Use out body instead", () => { const kept = appliedOptions; cm.setValue(cm.getValue().replace(new RegExp(OUT_META.source, "g"), "out$1body")); appliedOptions = kept; run(); },
                            "Same objects, without version and user"));
  if (res.kind === "unsupported")
    box.insertAdjacentHTML("beforeend", '<div class="note info">Bypass has the current map only. No metadata ' +
      '(<code>out meta</code>, <code>user</code>, <code>uid</code>, <code>newer</code>, <code>changed</code>) or history ' +
      '(<code>[date:]</code>, <code>[diff:]</code>, <code>[adiff:]</code>).</div>');
  if (res.kind === "crash") box.insertAdjacentHTML("beforeend", '<div class="note info">This is a bug in Bypass. Please report it with the query.</div>');
  badge(1); showTab("notes");
}

function showNotes(notes, expanded) {
  let h = "";
  for (const t of notes || []) h += `<div class="note">${esc(t)}</div>`;
  if (expanded) h += `<div class="note info">Query with shortcuts expanded:<pre>${esc(expanded.replace(/^\s*\n/, ""))}</pre></div>`;
  $("notes").innerHTML = h || '<div class="empty">No notes.</div>';
  badge((notes || []).length);
}

// ---- results: raw data, table, exports
function osmIds(els) { return [...new Set(els.filter(e => OSM_TYPES[e.type] && e.id).map(e => OSM_TYPES[e.type] + e.id))]; }
const PRETTY_LIMIT = 2e6;              // JSON up to this size is shown indented (the server sends it compact, for speed)
const SHOWN_LIMIT = 3e6;               // characters of raw data shown in the Data tab (Download has all of it)
function displayText(res) {
  let txt = res.body;
  if (res.format === "json" && txt.length <= PRETTY_LIMIT) {
    try { txt = JSON.stringify(JSON.parse(txt), null, 1); } catch (e) { /* show it as it came */ }
  }
  return txt.length > SHOWN_LIMIT ? txt.slice(0, SHOWN_LIMIT) + "\n… (truncated, Download has the rest)" : txt;
}
function showData(res) {
  const box = $("data");
  const txt = displayText(res);
  const label = { json: "JSON", xml: "XML", csv: "CSV" }[res.format] || res.format;
  box.innerHTML = `<div class="dbar"><span class="muted" style="flex:1">${fmtBytes(res.body.length)} of ${esc(label)}</span></div><pre>${esc(txt)}</pre>`;
  const bar = box.firstChild;
  bar.appendChild(button("Download", () => downloadText(res.body, res.content_type, "bypass-result." + ({ json: "json", xml: "osm", csv: "csv" }[res.format] || "txt"))));
  bar.appendChild(button("Copy", async () => {
    try { await navigator.clipboard.writeText(res.body); setStatus("Copied the result.", "ok"); } catch (e) { setStatus("Couldn't copy: " + e.message, "err"); }
  }));
  bar.appendChild(button("GeoJSON", () => downloadText(JSON.stringify(cleanGeoJSON(res.elements)), "application/geo+json", "bypass-result.geojson"),
                         "The results as GeoJSON, with the tags as properties"));
  bar.appendChild(button("Load into JOSM", () => josmLoad(osmIds(res.elements), res.elements), "Load these objects into JOSM to edit them (current versions from the OSM API)"));
}
function cleanGeoJSON(els) {
  const { fc } = toGeoJSON(els, { showUntagged: true });
  for (const f of fc.features) { delete f.id; for (const k of ["@i", "@dim", "@tagged", "@geometry"]) delete f.properties[k]; }
  return fc;
}
function parseCsvLine(l) {
  const out = []; let cur = "", q = false;
  for (let i = 0; i < l.length; i++) {
    const ch = l[i];
    if (q) { if (ch === '"' && l[i + 1] === '"') { cur += '"'; i++; } else if (ch === '"') q = false; else cur += ch; }
    else if (ch === '"') q = true; else if (ch === "," || ch === "\t" || ch === "|") { out.push(cur); cur = ""; } else cur += ch;
  }
  out.push(cur); return out;
}
function csvCell(v) { const s = String(v ?? ""); return /[",\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s; }
/** The Table tab's columns and cells, and its CSV: type, id, name, lat, lon, then one column per tag key (most common
 *  first); a CSV result's own columns. Cells are read when asked for (`cell(row, column)`): all shops of a region have
 *  thousands of tag keys, and a full grid of them took minutes to build. `text(row)` is what the filter searches. */
function tableOf(res) {
  if (res.format === "csv") {
    const lines = res.body.replace(/\n$/, "").split("\n").filter(l => l !== "").map(parseCsvLine);
    const rows = lines.slice(1);
    return { head: lines[0] || [], n: rows.length, fixed: 0, cell: (i, j) => rows[i][j] ?? "", text: i => rows[i].join("\n") };
  }
  const els = res.elements, freq = new Map();
  for (const e of els) for (const k of Object.keys(e.tags || {})) if (k !== "name") freq.set(k, (freq.get(k) || 0) + 1);
  const keys = [...freq.entries()].sort((a, b) => b[1] - a[1]).map(([k]) => k);
  const fixed = [e => e.type, e => e.id ?? "", e => (e.tags || {}).name ?? "",
                 e => (e.lat !== undefined ? e : e.center || {}).lat ?? "", e => (e.lat !== undefined ? e : e.center || {}).lon ?? ""];
  return { head: ["type", "id", "name", "lat", "lon", ...keys], n: els.length, fixed: fixed.length,
           cell: (i, j) => j < fixed.length ? fixed[j](els[i]) : (els[i].tags || {})[keys[j - fixed.length]] ?? "",
           text: i => { const e = els[i]; return `${e.type} ${e.id ?? ""}\n` + Object.entries(e.tags || {}).map(([k, v]) => `${k}=${v}`).join("\n"); } };
}
/** The rows to show, as row numbers: those whose text has every word of `filter` (any case; `shop=bakery` matches the
 *  tag), sorted by column `col` (numbers as numbers, empty cells last) when one is chosen. `texts` caches the rows'
 *  lower-case text between calls. */
function tableRows(t, filter, col, desc, texts) {
  let ix = Array.from({ length: t.n }, (_, i) => i);
  const words = filter.toLowerCase().split(/\s+/).filter(Boolean);
  if (words.length) ix = ix.filter(i => { const s = texts[i] ??= t.text(i).toLowerCase(); return words.every(w => s.includes(w)); });
  if (col >= 0) {
    const vals = new Map(ix.map(i => [i, t.cell(i, col)]));
    const num = v => typeof v === "number" ? v : v !== "" && isFinite(v) ? Number(v) : NaN;
    ix.sort((a, b) => {
      const x = vals.get(a), y = vals.get(b);
      if (x === "" || y === "") return x === y ? a - b : x === "" ? 1 : -1;
      const p = num(x), q = num(y);
      const c = !isNaN(p) && !isNaN(q) ? p - q : String(x).localeCompare(String(y), undefined, { numeric: true, sensitivity: "base" });
      return (desc ? -c : c) || a - b;
    });
  }
  return ix;
}
function tableCSV(t) {
  const out = [t.head.map(csvCell).join(",")];
  for (let i = 0; i < t.n; i++) { const r = []; for (let j = 0; j < t.head.length; j++) r.push(csvCell(t.cell(i, j))); out.push(r.join(",")); }
  return out.join("\n") + "\n";
}
/** The Table tab: a page of rows at a time, a filter box, and a click on a column's heading sorts by it (again: the
 *  other way round; a third time: the result's own order). */
function showTable(res) {
  const box = $("table"), t = tableOf(res);
  if (!t.n) { box.innerHTML = '<div class="empty">No rows.</div>'; return; }
  const st = { filter: "", col: -1, desc: false, page: 0, allCols: false, ix: null, texts: [] };
  box.innerHTML = '<div class="dbar"><span class="muted" id="tb-count"></span>' +
    '<input id="tb-filter" type="search" placeholder="Filter rows, e.g. bakery or shop=bakery" style="flex:1;min-width:140px">' +
    '<span id="tb-nav"></span></div><div id="tb-grid"></div>';
  const bar = box.firstChild, nav = $("tb-nav");
  const prev = button("‹", () => { st.page--; draw(); }, "Previous page"), next = button("›", () => { st.page++; draw(); }, "Next page");
  const where = document.createElement("span"); where.className = "muted"; where.style.margin = "0 6px";
  nav.append(prev, where, next);
  const extra = t.head.length - t.fixed - TABLE_COLS;
  const cols = button("", () => { st.allCols = !st.allCols; draw(); });
  if (extra > 0) bar.appendChild(cols);
  bar.appendChild(button("Download CSV", () => downloadText(tableCSV(t), "text/csv", "bypass-table.csv"), "All rows and columns, for a spreadsheet"));
  function draw() {
    st.ix ??= tableRows(t, st.filter, st.col, st.desc, st.texts);
    const n = st.ix.length, pages = Math.max(1, Math.ceil(n / TABLE_PAGE));
    st.page = Math.min(Math.max(st.page, 0), pages - 1);
    const from = st.page * TABLE_PAGE, rows = st.ix.slice(from, from + TABLE_PAGE);
    const ncol = st.allCols || extra <= 0 ? t.head.length : t.fixed + TABLE_COLS;
    $("tb-count").textContent = (n === t.n ? `${n.toLocaleString()} rows` : `${n.toLocaleString()} of ${t.n.toLocaleString()} rows`) +
      ` × ${t.head.length.toLocaleString()} columns`;
    where.textContent = n ? `${(from + 1).toLocaleString()}–${(from + rows.length).toLocaleString()}` : "0";
    prev.disabled = st.page === 0; next.disabled = st.page >= pages - 1;
    cols.textContent = st.allCols ? `The ${TABLE_COLS} most common columns` : `All ${(t.head.length - t.fixed).toLocaleString()} tag columns`;
    let h = "<table><thead><tr>";
    for (let j = 0; j < ncol; j++)
      h += `<th data-col="${j}" title="Sort by this column">${esc(t.head[j])}${j === st.col ? (st.desc ? " ▼" : " ▲") : ""}</th>`;
    h += "</tr></thead><tbody>";
    for (const i of rows) {
      h += "<tr>";
      for (let j = 0; j < ncol; j++) { const c = t.cell(i, j); h += `<td${typeof c === "number" ? ' class="num"' : ""}>${esc(c)}</td>`; }
      h += "</tr>";
    }
    $("tb-grid").innerHTML = h + "</tbody></table>" + (n ? "" : '<div class="empty">No rows match the filter.</div>');
  }
  $("tb-grid").onclick = ev => {
    const th = ev.target.closest("th"); if (!th) return;
    const j = +th.dataset.col;
    if (st.col !== j) { st.col = j; st.desc = false; } else if (!st.desc) st.desc = true; else st.col = -1;
    st.ix = null; st.page = 0; draw();
  };
  let wait = null;
  $("tb-filter").oninput = ev => {
    clearTimeout(wait);
    wait = setTimeout(() => { st.filter = ev.target.value; st.ix = null; st.page = 0; draw(); }, TABLE_FILTER_MS);
  };
  draw();
}

// ---- drawing, popups, JOSM
let lastEls = [];
// ---- tag values as links, as openstreetmap.org shows them (openstreetmap-website app/helpers/browse_tags_helper.rb):
// Wikipedia, Wikidata, Wikimedia Commons, email, phone, a colour swatch, then tag2link's URL for the key
// (data/tag2link.json, from the browser version). Each ;-separated part is linked on its own; text only.
let TAG2LINK = {};
fetch("data/tag2link.json").then(r => r.json()).then(d => { TAG2LINK = d; }).catch(() => { /* links from rules only */ });
const QID = /^Q[1-9]\d*$/i, PHONE = /^\+[\d\s()/.-]{6,25}$/, EMAIL = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
const BARE_DOMAIN = /^[\w-]+(\.[\w-]+)+(\/\S*)?$/, WEBSITE_KEY = /(^|:)(website|url)$/;
const urlPart = (v) => encodeURIComponent(v).replace(/%2F/g, "/").replace(/%3A/g, ":");
const extLink = (href, text) => `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer nofollow">${esc(text)}</a>`;
/** The link for one part of a tag value, or null. */
function tagPartHref(k, t) {
  const wp = /(^|:)wikipedia(:([a-z-]+))?$/.exec(k);
  if (wp) {
    const m = /^([a-z-]{2,12}):(.+)$/.exec(t), lang = m ? m[1] : wp[3], title = m ? m[2] : t;
    if (!lang) return null;
    const [page, section] = title.split("#");
    return `https://${lang}.wikipedia.org/wiki/${encodeURIComponent(page.trim().replace(/ /g, "_"))}${section ? "#" + encodeURIComponent(section.replace(/ /g, "_")) : ""}`;
  }
  if (/(^|:)wikidata$/.test(k)) return QID.test(t) ? `https://www.wikidata.org/wiki/${t.toUpperCase()}` : null;
  if (/(^|:)wikimedia_commons$/.test(k)) return /^(file|category):/i.test(t) ? `https://commons.wikimedia.org/wiki/${urlPart(t.split("#")[0].replace(/ /g, "_"))}` : null;
  if ((k === "email" || k === "contact:email") && EMAIL.test(t)) return "mailto:" + t;
  if (PHONE.test(t)) return "tel:" + t.replace(/\s/g, "");
  if (WEBSITE_KEY.test(k) && BARE_DOMAIN.test(t)) return "https://" + t;
  const tpl = TAG2LINK[k];
  return tpl && !/^https?:/i.test(t) ? tpl.replace("$1", urlPart(t.replace(/^#/, ""))) : null;
}
/** A tag value as HTML: escaped text, with links where the value names a page elsewhere. */
function formatTagValue(k, v) {
  v = String(v ?? "");
  if (/^https?:\/\/\S+$/i.test(v)) return extLink(v, v);
  if (/(^|:)colour$/.test(k) && /^(#[0-9a-f]{3}|#[0-9a-f]{6}|[a-z]+)$/i.test(v) && CSS.supports("color", v))
    return `<span class="swatch" style="background:${esc(v)}"></span>${esc(v)}`;
  return v.split(";").map(part => {
    const t = part.trim(), href = t && tagPartHref(k, t);
    return href ? esc(part.slice(0, part.indexOf(t))) + extLink(href, t) + esc(part.slice(part.indexOf(t) + t.length)) : esc(part);
  }).join(";");
}
// ---- "Similar": the clicked result's main tag, searched in the map view
const MAIN_KEYS = ["amenity", "shop", "tourism", "leisure", "craft", "office", "healthcare", "emergency", "historic",
  "man_made", "public_transport", "railway", "highway", "aeroway", "power", "natural", "landuse", "building", "sport",
  "barrier", "place", "boundary", "route", "waterway"];
function similarTag(e) { const k = MAIN_KEYS.find(k => e.tags?.[k] && e.tags[k] !== "yes" || (k === "building" && e.tags?.[k])); return k ? [k, e.tags[k]] : null; }
document.addEventListener("click", ev => {
  const sim = ev.target.closest?.("[data-similar]"), josm = ev.target.closest?.("[data-josm]");
  if (josm) { josmLoad([josm.dataset.josm]); return; }
  if (!sim) return;
  const [k, v] = JSON.parse(sim.dataset.similar);
  cm.setValue(`// like the one you clicked: ${k}=${v} in the map view\n[out:json];\nnwr[${JSON.stringify(k)}=${JSON.stringify(v)}]({{bbox}});\nout center;`);
  run();
});
function popupItem(e) {
  const typ = e.type, id = e.id, osm = OSM_TYPES[typ] && id;
  const title = osm ? `<a href="https://www.openstreetmap.org/${typ}/${esc(id)}" target="_blank" rel="noopener">${typ} ${esc(id)}</a>` : `${esc(typ)} ${esc(id ?? "")}`;
  const rows = Object.entries(e.tags || {}).map(([k, v]) => `<tr><td>${esc(k)}</td><td>${formatTagValue(k, v)}</td></tr>`).join("");
  const main = similarTag(e);
  const similar = main ? `<button data-similar="${esc(JSON.stringify(main))}" title="Find ${esc(main[0])}=${esc(main[1])} in the map view">Similar</button>` : "";
  const acts = osm || similar ? `<div class="acts">` +
    (osm ? `<a href="https://www.openstreetmap.org/edit?editor=id&${typ}=${esc(id)}" target="_blank" rel="noopener">Edit in iD</a>` +
           `<button data-josm="${OSM_TYPES[typ]}${Number(id)}" title="Loads the current version from the OSM API into JOSM (Remote Control must be on)">Load into JOSM</button>` : "") +
    similar + "</div>" : "";
  return `<strong>${title}</strong>${rows ? "<table>" + rows + "</table>" : ""}${acts}`;
}
function popup(items) {
  return items.slice(0, 3).map(i => popupItem(lastEls[i])).join("<hr>") +
    (items.length > 3 ? `<p class="muted">and ${items.length - 3} more here</p>` : "");
}
const JOSM = "http://127.0.0.1:8111";
const JOSM_TYPES = { n: "node", w: "way", r: "relation" };
const JOSM_MARGIN = 0.0005;            // degrees around a single point, so JOSM zooms to a street, not one node
/** The [s, w, n, e] around the coordinates of some elements (nodes, centres, bounds, geometry). */
function elementsBBox(els) {
  let s = 90, w = 180, n = -90, e = -180;
  const add = (lat, lon) => { if (lat == null || lon == null) return; s = Math.min(s, lat); n = Math.max(n, lat); w = Math.min(w, lon); e = Math.max(e, lon); };
  for (const x of els) {
    add(x.lat, x.lon);
    if (x.center) add(x.center.lat, x.center.lon);
    if (x.bounds) { add(x.bounds.minlat, x.bounds.minlon); add(x.bounds.maxlat, x.bounds.maxlon); }
    for (const p of x.geometry && Array.isArray(x.geometry) ? x.geometry : []) if (p) add(p.lat, p.lon);
    for (const m of x.members || []) for (const p of m.geometry || []) if (p) add(p.lat, p.lon);
  }
  return s <= n ? [s - JOSM_MARGIN, w - JOSM_MARGIN, n + JOSM_MARGIN, e + JOSM_MARGIN] : null;
}
async function josmCall(path) {
  const r = await fetch(JOSM + path);                     // JOSM sends Access-Control-Allow-Origin: *, so its answer is readable
  const text = (await r.text()).trim();
  if (!r.ok) throw new Error(text || `HTTP ${r.status}`);
  return text;
}
/**
 * JOSM's Remote Control: load_object downloads the current versions from the OSM API, ready to edit; then
 * zoom moves JOSM's view there and selects them (load_object alone leaves the view where it was).
 */
async function josmLoad(ids, els) {
  if (!ids.length) { setStatus("No OSM objects in this result to load.", "err"); return; }
  if (ids.length > JOSM_LIMIT) { setStatus(`Too many objects for JOSM (${ids.length.toLocaleString()}). Narrow the query to ${JOSM_LIMIT.toLocaleString()} or fewer.`, "err"); return; }
  setStatus(`Sending ${ids.length} object${ids.length === 1 ? "" : "s"} to JOSM…`);
  try {
    await josmCall("/load_object?new_layer=false&relation_members=true&objects=" + ids.join(","));
    const bb = elementsBBox(els || lastEls.filter(e => ids.includes(OSM_TYPES[e.type] + e.id)));
    if (bb) {
      const select = ids.slice(0, JOSM_LIMIT).map(i => JOSM_TYPES[i[0]] + i.slice(1)).join(",");
      await josmCall(`/zoom?left=${bb[1]}&right=${bb[3]}&bottom=${bb[0]}&top=${bb[2]}&select=${select}`);
    }
    setStatus(`Loaded ${ids.length} object${ids.length === 1 ? "" : "s"} into JOSM.`, "ok");
  } catch (e) {
    setStatus(e instanceof TypeError ? "JOSM isn't answering. Start it and turn on Remote Control in Preferences."
                                     : "JOSM refused: " + e.message, "err");
  }
}
/** Draws the results; `fit: false` leaves the map where it is. */
function draw(els, config, { fit = true } = {}) {
  lastEls = els;
  const { fc, count, skipped } = toGeoJSON(els, { showUntagged: $("untagged").checked, max: MAP_LIMIT });
  rmap.setResults(fc, config, popup);
  if (fit && count && $("fit").checked) rmap.fitResults();
  return { count, skipped };
}

// ---- links in Overpass Turbo's format: ?Q=<query>&C=<lat>;<lon>;<zoom>[&R] (R: run at once), plus &camera= (the
// exact zoom, bearing, pitch and roll: ui-map.js viewLinkParams), which Turbo ignores
function shareLink() {
  const v = rmap.view(), u = new URL(location.href.split(/[?#]/)[0]);
  u.searchParams.set("Q", cm.getValue());
  if (v) for (const [k, val] of Object.entries(viewLinkParams(v))) u.searchParams.set(k, val);
  return u.toString();
}
async function copyShareLink(ev) {
  const link = shareLink();
  try { await navigator.clipboard.writeText(link); flash(ev?.currentTarget, "Copied"); setStatus("Link copied. It opens in Bypass.", "ok"); }
  catch (e) { prompt("Link to this query and view:", link); }
}
$("share").onclick = copyShareLink;
let runOnOpen = false, linkView = false, linkHold = null;
{
  const q = new URLSearchParams(location.search);
  if (q.has("Q")) cm.setValue(q.get("Q"));
  const view = viewFromLink(q);
  if (view) { rmap.setView(view.lat, view.lon, view.zoom, view.camera); keepLinkView(cm.getValue()); }
  runOnOpen = q.has("R"); linkView = !!view;
  const hosts = q.has("Q") ? frontMatterHosts(q.get("Q")) : [];
  if (runOnOpen && hosts.length) {                  // a link doesn't get to make this browser contact other sites unasked
    runOnOpen = false;
    linkHold = `This query loads files from ${hosts.join(", ")}. Check it, then press Run.`;
  }
  if (q.has("Q") || q.has("C")) history.replaceState(null, "", location.pathname);
}
$("copyapi").onclick = async () => {
  try { await navigator.clipboard.writeText(API); setStatus(`Copied ${API}. For OSMnx use overpass_url = "${location.origin}/api".`, "ok"); }
  catch (e) { setStatus(API); }
};

// ---- start, once every script has loaded (deferred scripts run before DOMContentLoaded; not inline, for the CSP)
addEventListener("DOMContentLoaded", () => start());
async function start() {
  try { await refreshInfo(true); }
  catch (e) { setStatus("The Bypass server isn't answering: " + e.message, "err"); return; }
  noteView();
  const j = await (await fetch("/bypass/load")).json();
  if (j.running) watchJob();
  if (!info.loaded && !info.can_load) {
    const st = setStatus("No map data yet. Pan to your area, then click Map data.");
    st.appendChild(button("Map data…", () => openLibraries()));
  }
  if (runOnOpen) run();
  else if (linkHold) setStatus(linkHold);
}
