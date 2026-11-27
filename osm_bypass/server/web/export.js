// SPDX-License-Identifier: AGPL-3.0-or-later
// The Export dialog, laid out like Overpass Turbo's: the data as GeoJSON, GPX, KML or as it came (JSON, XML,
// CSV), the table as CSV, Load into JOSM, and the query as text or as a URL of this server's Overpass API.
// A classic script, loaded after app.js (uses last, cleanGeoJSON, tableOf, tableCSV, josmLoad, osmIds).
"use strict";

const exportov = $("exportov");
const xmlEsc = (s) => String(s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&apos;" }[c]));
const featureName = (p) => p.name || `${p["@type"]} ${p["@id"]}`;

/** Lines and rings of a GeoJSON geometry as lists of [lon, lat]; points separately. */
function parts(g) {
  const c = g.coordinates;
  switch (g.type) {
    case "Point": return { points: [c], lines: [] };
    case "MultiPoint": return { points: c, lines: [] };
    case "LineString": return { points: [], lines: [c] };
    case "MultiLineString": return { points: [], lines: c };
    case "Polygon": return { points: [], lines: c };
    case "MultiPolygon": return { points: [], lines: c.flat() };
    default: return { points: [], lines: [] };
  }
}
/** GPX 1.1: points as waypoints, lines and outlines as tracks, named after the object. */
function toGPX(fc) {
  const out = ['<?xml version="1.0" encoding="UTF-8"?>',
    '<gpx version="1.1" creator="Bypass" xmlns="http://www.topografix.com/GPX/1/1">',
    "<metadata><copyright author=\"OpenStreetMap contributors\"><license>https://opendatacommons.org/licenses/odbl/</license></copyright></metadata>"];
  for (const f of fc.features) {
    const { points, lines } = parts(f.geometry), name = xmlEsc(featureName(f.properties));
    for (const [lon, lat] of points) out.push(`<wpt lat="${lat}" lon="${lon}"><name>${name}</name></wpt>`);
    if (lines.length) out.push(`<trk><name>${name}</name>` + lines.map(l =>
      "<trkseg>" + l.map(([lon, lat]) => `<trkpt lat="${lat}" lon="${lon}"/>`).join("") + "</trkseg>").join("") + "</trk>");
  }
  return out.join("\n") + "\n</gpx>\n";
}
/** KML 2.2: one placemark per object, its tags as ExtendedData. */
function toKML(fc) {
  const coords = (l) => l.map(([lon, lat]) => `${lon},${lat}`).join(" ");
  const geom = (g) => {
    if (g.type === "Point") return `<Point><coordinates>${g.coordinates.join(",")}</coordinates></Point>`;
    if (g.type === "LineString") return `<LineString><coordinates>${coords(g.coordinates)}</coordinates></LineString>`;
    if (g.type === "Polygon") return "<Polygon>" + g.coordinates.map((r, i) =>
      `<${i ? "innerBoundaryIs" : "outerBoundaryIs"}><LinearRing><coordinates>${coords(r)}</coordinates></LinearRing></${i ? "innerBoundaryIs" : "outerBoundaryIs"}>`).join("") + "</Polygon>";
    const kids = g.type === "MultiPoint" ? g.coordinates.map(c => ({ type: "Point", coordinates: c }))
      : g.type === "MultiLineString" ? g.coordinates.map(c => ({ type: "LineString", coordinates: c }))
      : g.type === "MultiPolygon" ? g.coordinates.map(c => ({ type: "Polygon", coordinates: c })) : [];
    return "<MultiGeometry>" + kids.map(geom).join("") + "</MultiGeometry>";
  };
  const marks = fc.features.map(f => {
    const p = f.properties;
    const data = Object.entries(p).map(([k, v]) => `<Data name="${xmlEsc(k)}"><value>${xmlEsc(v)}</value></Data>`).join("");
    return `<Placemark><name>${xmlEsc(featureName(p))}</name><ExtendedData>${data}</ExtendedData>${geom(f.geometry)}</Placemark>`;
  });
  return '<?xml version="1.0" encoding="UTF-8"?>\n<kml xmlns="http://www.opengis.net/kml/2.2"><Document>' +
    "<description>Data © OpenStreetMap contributors, ODbL</description>\n" + marks.join("\n") + "\n</Document></kml>\n";
}

function openExport() {
  if (!last) { setStatus("Run a query first.", "err"); return; }
  const n = last.elements.length, ids = osmIds(last.elements).length;
  $("ex-sub").textContent = `${n.toLocaleString()} element${n === 1 ? "" : "s"} from the last run (${ids.toLocaleString()} OSM object${ids === 1 ? "" : "s"}).`;
  $("ex-raw").textContent = "Raw data (" + ({ json: "JSON", xml: "OSM XML", csv: "CSV" }[last.format] || last.format) + ")";
  $("ex-josm").disabled = !ids;
  exportov.hidden = false;
}
const EXPORTS = {
  "ex-geojson": () => downloadText(JSON.stringify(cleanGeoJSON(last.elements)), "application/geo+json", "bypass-export.geojson"),
  "ex-gpx": () => downloadText(toGPX(cleanGeoJSON(last.elements)), "application/gpx+xml", "bypass-export.gpx"),
  "ex-kml": () => downloadText(toKML(cleanGeoJSON(last.elements)), "application/vnd.google-earth.kml+xml", "bypass-export.kml"),
  "ex-raw": () => downloadText(last.body, last.content_type, "bypass-export." + ({ json: "json", xml: "osm", csv: "csv" }[last.format] || "txt")),
  "ex-csv": () => downloadText(tableCSV(tableOf(last)), "text/csv", "bypass-export.csv"),
  "ex-josm": () => josmLoad(osmIds(last.elements), last.elements),
  "ex-query": async () => {
    try { await navigator.clipboard.writeText(cm.getValue()); setStatus("Copied the query.", "ok"); } catch (e) { setStatus("Couldn't copy: " + e.message, "err"); }
  },
  "ex-url": async () => {                      // the query as run (shortcuts expanded), for scripts and OSMnx
    const url = API + "?data=" + encodeURIComponent(last.query);
    try { await navigator.clipboard.writeText(url); setStatus("Copied the API URL for this query.", "ok"); }
    catch (e) { prompt("Overpass API URL for this query:", url); }
  },
  "ex-link": copyShareLink,
};
for (const [id, fn] of Object.entries(EXPORTS)) $(id).onclick = () => { fn(); if (id !== "ex-josm") exportov.hidden = true; };
$("exportbtn").onclick = openExport;
$("ex-close").onclick = () => { exportov.hidden = true; };
exportov.addEventListener("click", ev => { if (ev.target === exportov) exportov.hidden = true; });
document.addEventListener("keydown", ev => { if (ev.key === "Escape") exportov.hidden = true; });
