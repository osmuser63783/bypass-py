// SPDX-License-Identifier: AGPL-3.0-or-later
// The Run dialog. Before a query runs, the server says whether the open library covers the
// query's area (/bypass/plan: half of it, or 80 % of its width or height, measured on the part the map outlines,
// or nothing left to load there). If it doesn't (no library yet, or the query is about somewhere else, or the
// whole world is in view), "Where should this run?" lists the ways to answer it, each with its size worked
// out: load just this area (the planet bundle), add a Geofabrik region, or the planet (a terminal command).
// Choices that can't be used are shown greyed with the reason (too big to load: zoom in). When the
// open library covers part of the area, a line under the title offers to run on it or go back to it.
// Never public Overpass.
// A query without any area on a regional library runs as usual, with a note that it searched only that library.
// A classic script, loaded after app.js and libraries.js.
"use strict";

let runPlan = null;                   // the server's plan for the last Run
let runHereOnce = false;              // "Run on <library> only": the next Run skips the plan

let planning = false;
/** True: run here as usual. False: don't run now: the Run dialog has taken over, a plan is already being asked
 *  for, or a job is running (the status line says so). */
async function planRun(fm, v, options = false) {
  runPlan = null;
  if (runHereOnce && !options) { runHereOnce = false; return true; }
  if (planning) return false;          // a second click while the first is asked about
  planning = true;
  // the dialog's sizes take a moment to work out (the bundle's tile table, the regions): say so meanwhile
  const wait = setTimeout(() => {
    const st = setStatus("Checking the query's area…");
    const sp = document.createElement("span"); sp.className = "spinner"; st.prepend(sp);
  }, RUN_BUSY_DELAY_MS);
  let p;
  try { p = await postJSON("/bypass/plan", { query: fm.query, bbox: v.bbox, center: v.center, options }); }
  catch (e) { return true; }          // the run itself reports what's wrong
  finally { clearTimeout(wait); planning = false; }
  runPlan = p;
  if (!p.run || options) setStatus("");
  if (p.run && !options) return true;
  showRunDialog(p, fm, v);
  return false;
}

const WHY = {
  no_library: "No library is open yet",
  outside: "The open library has no data there",
  mostly_outside: "The open library covers little of it",
};

function showRunDialog(p, fm, v) {
  if (jobRunning) {                    // its dialog shows the job's progress, and only one job runs at a time
    setStatus(`${p.why ? WHY[p.why] + ". " : ""}A download is running. Progress is in Map data.`, "err");
    return;
  }
  const o = p.options || {};
  const lead = p.why ? `${WHY[p.why]}${p.library && p.why !== "no_library" ? ` (${libLabel(p.library)})` : ""}. ` : "";
  dlShow("Where should this run?", `${lead}The query covers ${p.where}.`, "");
  rmap.setBox("download", p.area ? p.area : null);
  stayRow(p);
  const rows = [hereRow(p.here || []), loadRow(p, o.load), regionRow(o.regions || [], o.region_info), planetRow(o.planet)].filter(Boolean);
  const box = document.createElement("div"); box.className = "choices";
  rows.forEach(r => box.appendChild(r.el));
  $("dl-body").appendChild(box);
  const best = rows.find(r => r.best);
  dlButtons(best ? { label: best.best.label, fn: best.best.fn } : null, { label: "Close", fn: dlClose });
}

function choice(title, text, wide = false) {
  const el = document.createElement("div"); el.className = "choice" + (wide ? " wide" : "");
  el.innerHTML = `<h4>${esc(title)}</h4><p class="muted">${text}</p>`;
  return el;
}
function grey(el, why) {
  el.style.opacity = "0.6";
  el.insertAdjacentHTML("beforeend", `<div class="choice-note">${esc(why)}</div>`);
}
function actions(el, list) {
  const row = document.createElement("div"); row.className = "row";
  for (const [label, fn, opts] of list) {
    const b = button(label, fn, opts && opts.title);
    if (opts && opts.disabled) b.disabled = true;
    if (opts && opts.primary) b.className = "primary";
    row.appendChild(b);
  }
  el.appendChild(row);
}

/** When a library is open: run only on the part of the area it covers, or go back to it. */
function stayRow(p) {
  if (p.why === "no_library" || !info || !info.loaded) return;
  const list = [];
  if (p.why === "mostly_outside")
    list.push([`Run on ${libLabel(p.library)} only`, () => { dlClose(); runHereOnce = true; run(); },
               { title: `Use only the data ${libLabel(p.library)} has` }]);
  if (info.bounds) list.push([`Back to ${libLabel(p.library)}`, () => { const [s, w, n, e] = info.bounds; rmap.fit([s, w, n, e], 14); dlClose(); }]);
  if (!list.length) return;
  const d = document.createElement("div"); d.className = "row"; d.style.flexWrap = "wrap";
  d.innerHTML = `<span class="muted">Or stay with ${esc(libLabel(p.library))}:</span>`;
  for (const [label, fn, opts] of list) d.appendChild(button(label, fn, opts && opts.title));
  $("dl-body").appendChild(d);
}

/** A click that opens a library on this computer, then runs the query on it. */
function openAndRun(name) {
  return async () => { dlClose(); await openLibrary(name, null, false); if (info && info.gol === name) run(); };
}

/** Libraries on this computer that cover the area (the plan's `here`): open one, and the query runs on it. */
function hereRow(here) {
  if (!here.length) return null;
  const el = choice("A library on this computer", "Has this area already.");
  const name = lib => lib.region || capital(libLabel(lib.name));
  actions(el, here.map((lib, i) => [`Open ${name(lib)}`, openAndRun(lib.name), { primary: i === 0 }]));
  return { el, best: { label: `Open ${name(here[0])}`, fn: openAndRun(here[0].name) } };
}

function loadRow(p, est) {
  const el = choice("Just this area", "Ready in seconds. Reloaded after each daily release.");
  if (!info || !info.can_load) { grey(el, "Not available. Start the server with --data or --bundle."); return { el }; }
  if (!est || !est.ok) { grey(el, (est && est.error) || "Can't be loaded."); return { el }; }
  if (est.known && !est.tiles) { el.insertAdjacentHTML("beforeend", '<div class="choice-size">Already loaded.</div>'); return { el }; }
  const size = est.known ? `${est.tiles} tiles · ${fmtBytes(est.download_bytes)} download · about ${fmtBytes(est.disk_bytes)} on disk`
                         : `Size unknown. ${est.reason}.`;
  el.insertAdjacentHTML("beforeend", `<div class="choice-size">${esc(size)}</div>`);
  const short = est.known && est.free_bytes < est.disk_bytes;
  if (short) { grey(el, "Not enough disk space."); return { el }; }
  const go = () => loadArea(p.area);
  actions(el, [["Download this area…", go, { primary: true }]]);
  return { el, best: { label: "Download this area…", fn: go } };
}

function regionRow(regions, r) {
  if (r && r.geofabrik === false) return null;          // the server doesn't offer regions (--no-regions)
  const src = (r && r.source) || "Geofabrik";
  const el = choice("A whole region", `A ${src} extract. Downloaded once, then updated daily.`);
  if (!regions.length) { grey(el, `No single ${src} region contains this area.`); return { el }; }
  const t = document.createElement("table"); t.className = "small";
  let best = null;
  regions.forEach(g => {
    const tr = document.createElement("tr");
    tr.innerHTML = `<td>${esc(g.name)}</td><td class="num">${g.bytes ? fmtBytes(g.bytes) : "size unknown"}</td><td></td>`;
    const td = tr.lastChild;
    if (g.have && info && info.gol === g.file) td.textContent = "open now";
    else if (g.have) td.appendChild(button("Open", openAndRun(g.file)));
    else if (g.too_big) td.appendChild(button("Terminal command…", () => showCommand(g), "Size unknown. Add it in a terminal."));
    else {
      const fn = () => confirmAdd(g, r);
      td.appendChild(button("Add…", fn));
      if (!best) best = { label: `Add ${g.name}…`, fn };
    }
    t.appendChild(tr);
  });
  el.appendChild(t);
  return { el, best };
}

function planetRow(pl) {
  if (!pl) return null;
  const el = choice("The entire planet", "Every place, updated daily. Runs in a terminal.");
  el.insertAdjacentHTML("beforeend", `<div class="choice-size">${pl.bytes ? "about " + fmtBytes(pl.bytes) : "size unknown"}</div>`);
  const short = pl.need_bytes && pl.free_bytes < pl.need_bytes;
  if (pl.have) { grey(el, "Already downloaded. Open it in Map data."); return { el }; }
  if (short) grey(el, `Needs about ${fmtBytes(pl.need_bytes)} free, ${fmtBytes(pl.free_bytes)} available.`);
  actions(el, [["Terminal command…", () => showPlanetCommand(pl)]]);
  return { el };
}

/** After a run here: a query without any area searched only the open library (not on the planet). */
function afterRunNotes(fm, v) {
  if (!runPlan || !runPlan.no_area) return;
  const box = $("notes");
  if (box.querySelector(".empty")) box.innerHTML = "";
  // a saved area's engine already says so ("…no spatial filter, so it only searched the loaded region")
  let d = [...box.querySelectorAll(".note")].find(n => /no spatial filter/.test(n.textContent));
  if (!d) {
    d = document.createElement("div"); d.className = "note info";
    d.textContent = `The query has no area. It searched only ${libLabel(runPlan.library)}.`;
    box.prepend(d);
  }
  badge(box.querySelectorAll(".note").length);
}
