// SPDX-License-Identifier: AGPL-3.0-or-later
// Map data: one dialog for getting data and managing it. On top, "Get data for the map view" offers both
// sources side by side, each with its size worked out: just this area, from the planet bundle (no build, loaded
// again after releases), or a whole Geofabrik region (downloaded once, then daily diffs; offered unless the
// server runs with `--no-regions`). With the planet open, only the libraries are shown. Below, the libraries
// (GOL files) in the server's data folder: open, update or reload, delete. Downloads, additions and updates run
// on the server as one job at a time, shown in the progress dialog (watchJob). loadArea() remains for a
// specific box (a query that needs data beyond the loaded tiles).
// A classic script, loaded after app.js.
"use strict";

const libov = $("libov"), dl = $("dl");
const POLL_MS = 500;                   // how often the progress dialog asks the server
const MISSED_POLLS = 4;               // unanswered polls in a row before the dialog says the server stopped
const LOW_SPACE = 2e9;                 // warn when a download would leave less free disk space than this
const DAY_MS = 864e5;                  // daily diffs (Geofabrik, planet "day") move the data forward one day each
let libState = null;

// ---- the progress dialog
function dlButtons(primary, secondary) {
  const p = $("dl-primary"), q = $("dl-secondary");
  p.hidden = !primary; if (primary) { p.textContent = primary.label; p.disabled = !!primary.disabled; p.onclick = primary.fn; }
  q.hidden = !secondary; if (secondary) { q.textContent = secondary.label; q.disabled = !!secondary.disabled; q.onclick = secondary.fn; }
}
function dlShow(title, sub, body) {
  $("dl-title").textContent = title; $("dl-sub").textContent = sub || "";
  $("dl-body").innerHTML = body || ""; $("dl-prog").hidden = true; dl.hidden = false;
}
function dlClose() { dl.hidden = true; rmap.setBox("download", null); }

const JOB_TITLES = { load: "Downloading tiles", "add-region": "Adding a region", update: "Updating" };
let jobRunning = false;               // a download, region or update: the Run dialog can't start another meanwhile
/** Follows the server's job (also one still running when the page was opened) until it ends. Queries run on
 *  meanwhile, except while the open library is closed for its update (the job's `closes`). */
async function watchJob() {
  dl.hidden = false; $("dl-body").innerHTML = ""; $("dl-prog").hidden = false;
  let j = await (await fetch("/bypass/load")).json();
  jobRunning = !!j.running;
  $("dl-title").textContent = JOB_TITLES[j.kind] || "Working";
  let shown = null;                     // which buttons are up (jobButtons' key): redrawn only when that changes
  let missed = 0;                       // polls in a row the server didn't answer
  while (j.running) {
    if (missed < MISSED_POLLS) {        // otherwise the dialog says the server stopped (showServerGone)
      showJobInLibraries(j);
      if (!!j.closes !== queriesClosed) closeQueries(!!j.closes);
      $("pg-note").textContent = jobNote(j);
      $("dl-sub").textContent = jobSubtitle(j);
      showJobProgress(j);
      const b = jobButtons(j);
      if (b.key !== shown) { shown = b.key; dlButtons(b.primary, b.secondary); }
    }
    await new Promise(res => setTimeout(res, POLL_MS));
    let now = null;
    try { now = await (await fetch("/bypass/load")).json(); } catch (e) { /* the server isn't answering */ }
    if (!now) {
      if (++missed === MISSED_POLLS) { showServerGone(j); shown = null; }
      continue;
    }
    if (missed >= MISSED_POLLS) { $("dl-title").textContent = JOB_TITLES[j.kind] || "Working"; $("dl-prog").hidden = false; $("dl-body").innerHTML = ""; }
    missed = 0;
    // another server process answers: the one that ran this job stopped, and the job with it
    j = now.server !== j.server ? { ...j, running: false, stopped: true } : now;
  }
  showJobInLibraries(null);
  jobRunning = false;
  closeQueries(false);
  await refreshInfo(false);
  if (!libov.hidden) openLibraries();
  showJobResult(j);
  return j;
}
/** While the open library is closed for its update, Run can't be clicked (a query already running keeps its Stop). */
function closeQueries(on) {
  queriesClosed = on;
  if (!running) runBtn.disabled = on;
  if (on) refreshInfo(false);           // the header says it's being updated
}
/** What the progress dialog says under the bar: whether queries run meanwhile, and what a stop leaves. */
function jobNote(j) {
  return (j.closes ? "Queries can't run until the update is done. " : "") + "You can close this page."
    + (j.kind === "add-region" ? " If the server stops, continue from Map data."
    : j.kind === "load" ? " If the server stops, nothing is changed." : "");
}
function jobSubtitle(j) {
  return j.kind === "add-region" ? `${j.region} from ${regionSource}`
    : j.kind === "update" && j.reload ? `Reloading ${j.library} from the new release`
    : j.kind === "update" ? `${j.library}: ${j.step || "latest changes"}`
    : `Into ${j.gol} from ${bundleLabel(info ? info.bundle : "")}`;
}
/** The bar (a percentage when GOL Tool gives one), the tiles and size, the bytes written, the time and GOL Tool's line. */
function showJobProgress(j) {
  const det = typeof j.pct === "number";
  $("pg-bar").classList.toggle("indet", !det);
  $("pg-bar").firstElementChild.style.width = det ? j.pct + "%" : "";
  const parts = [];
  if (det) parts.push(Math.round(j.pct) + "%");
  if (j.tiles_total) parts.push(j.tiles_total + " tile" + (j.tiles_total === 1 ? "" : "s")
    + (j.download_bytes ? ", " + fmtBytes(j.download_bytes) + " to download" : ""));
  if (j.bytes_written > 0) parts.push(fmtBytes(j.bytes_written) + " written");
  $("pg-left").textContent = parts.join(" · ") || "Starting…";
  $("pg-right").textContent = j.elapsed != null ? Math.round(j.elapsed) + " s" : "";
  $("pg-line").textContent = j.line || "";
}
/** The dialog's buttons for the job as it is now: a load's Cancel; a region's Pause while it downloads (it continues
 *  later) and a reload's Cancel until its copy is complete, each with Hide; Hide alone otherwise. */
function jobButtons(j) {
  const busy = j.kind === "add-region" ? "Pausing…" : "Cancelling…";
  const cancel = async () => { dlButtons(null, { label: busy, disabled: true }); await postJSON("/bypass/load", { cancel: true }); };
  const hide = { label: "Hide", fn: () => { dl.hidden = true; setStatus("Running in the background. Progress is in Map data."); } };
  if (j.cancel) return { key: "cancelling", primary: null, secondary: { label: busy, disabled: true } };
  if (j.kind === "load") return { key: "load", primary: null, secondary: { label: "Cancel download", fn: cancel } };
  if (j.can_stop) return { key: "stop", primary: { label: j.reload ? "Cancel" : "Pause download", fn: cancel }, secondary: hide };
  return { key: "hide", primary: null, secondary: hide };
}
/** A job whose dialog was hidden still shows in Map data, with its progress and a way back to the dialog. */
function showJobInLibraries(j) {
  const el = $("lib-job");
  el.hidden = !j;
  if (!j) return;
  const what = (JOB_TITLES[j.kind] || "Working") + (j.region ? ": " + j.region : j.library ? ": " + j.library : j.gol ? " into " + j.gol : "");
  el.children[1].textContent = what + (typeof j.pct === "number" ? ` · ${Math.round(j.pct)}%` : j.line ? ` · ${j.line}` : "");
  el.children[2].onclick = () => { libov.hidden = true; dl.hidden = false; };
}
/** After a region is added: the saved areas wholly inside it and the smaller regions it contains, each with a Delete
 *  button (the user decides; nothing is deleted otherwise). The new region holds the same data. */
function offerToDeleteCovered(j) {
  const box = document.createElement("div");
  const kinds = new Set(j.covered.map(a => a.kind || "area"));
  const what = kinds.size > 1 ? "library" : [...kinds][0], many = j.covered.length > 1;
  box.innerHTML = `<p>The new region covers ${many ? "these " + (what === "library" ? "libraries" : what + "s") + ". Delete them" : "this " + what + ". Delete it"} ` +
    "to free space?</p>";
  const t = document.createElement("table"); t.className = "small";
  for (const a of j.covered) {
    const tr = document.createElement("tr");
    tr.innerHTML = `<td>${esc(a.label)}<span class="small">${esc(a.name)}</span></td><td class="num">${fmtBytes(a.bytes)}</td><td></td>`;
    tr.lastChild.appendChild(button("Delete", async (ev) => {
      ev.currentTarget.disabled = true;
      if (a.open && j.added) await libPost({ action: "open", name: j.added });   // the region takes its place
      const r = await libPost({ action: "delete", name: a.name });
      tr.lastChild.textContent = r.ok ? "deleted" : "not deleted";
      await refreshInfo(false);
      if (!libov.hidden) openLibraries();
    }, `Delete ${a.name}. This can't be undone.`));
    t.appendChild(tr);
  }
  box.appendChild(t);
  $("dl-body").appendChild(box);
}
/** What a job that stopped with its server leaves, and where to go on. */
function stoppedText(j) {
  return j.kind === "add-region" ? "The download didn't finish. Continue from Map data."
    : j.kind === "update" ? "The update didn't finish. Update again from Map data."
    : "The download didn't finish. Nothing was changed.";
}
/** The server stopped answering while its job ran: say so instead of a bar that looks busy. The dialog goes on
 *  asking, and shows what happened once a server answers again. */
function showServerGone(j) {
  dl.hidden = false; $("dl-prog").hidden = true;
  $("dl-title").textContent = "Server stopped";
  const then = j.kind === "add-region" ? "continue from Map data" : j.kind === "update" ? "update again from Map data" : "download the area again";
  $("dl-body").innerHTML = `<div class="dl-msg err">The Bypass server isn't answering. Start it again, then ${then}.</div>`;
  showJobInLibraries(null);
  dlButtons(null, { label: "Close", fn: dlClose });
}
function showJobResult(j) {
  dl.hidden = false; $("dl-prog").hidden = true;
  const body = $("dl-body");
  if (j.stopped) {
    $("dl-title").textContent = "Server stopped";
    body.innerHTML = `<div class="dl-msg err">The server stopped during the ${j.kind === "update" ? "update" : "download"}. ${esc(stoppedText(j))}</div>`;
  } else if (j.cancelled && j.kind === "add-region") {
    $("dl-title").textContent = "Paused";
    body.innerHTML = '<div class="dl-msg">Download paused. Use "Map data" to either continue or discard.</div>';
  } else if (j.cancelled) {
    $("dl-title").textContent = "Cancelled";
    body.innerHTML = '<div class="dl-msg">Nothing was changed.</div>';
  } else if (j.error) {
    $("dl-title").textContent = j.kind === "update" ? "Update failed" : j.kind === "add-region" ? "Couldn't add the region" : "Download failed";
    body.innerHTML = `<div class="dl-msg err">${esc(j.error)}</div><p class="muted">Nothing was changed. Try again from Map data.</p>`;
  } else if (j.kind === "load") {
    const added = j.tiles_after - j.tiles_before;
    $("dl-title").textContent = "Download complete";
    body.innerHTML = `<div class="dl-msg ok">${added ? `Added ${added} tile${added === 1 ? "" : "s"} in ${j.seconds} s` : "This area was already loaded"}.</div>`;
  } else {
    $("dl-title").textContent = j.kind === "update" ? "Update finished" : "Region added";
    body.innerHTML = `<div class="dl-msg ok">${esc(j.result || "Done.")}</div>`;
    if (j.covered && j.covered.length) offerToDeleteCovered(j);
    if (j.added && info && j.added !== info.gol) { dlButtons({ label: "Open", fn: () => { dlClose(); openLibrary(j.added); } }, { label: "Close", fn: dlClose }); return; }
  }
  dlButtons(null, { label: "Close", fn: dlClose });
}

/** Whether to say an update may be available (the header, a highlighted Update): the data is a day old and nothing
 *  has checked for a day (`checked`, epoch seconds: the last check, or the add before the first; a region is a day
 *  or two old when Geofabrik makes it). Update itself is always offered. */
function updateDue(dataTime, checked) {
  if (checked && Date.now() < checked * 1000 + DAY_MS) return false;
  const t = Date.parse(dataTime || "");
  return !isFinite(t) || Date.now() >= t + DAY_MS;
}

// ---- Map data: the libraries list
async function libPost(body) {
  const r = await postJSON("/bypass/data", body);
  if (!r.ok) alert(r.error);
  return r;
}
let opening = null;                    // the library being opened: clicks meanwhile are ignored
/** Opens a library and shows it: the area that was clicked ([w, s, e, n]), else all of it; or, with fit false (the
 *  banner, Map data's Open, the Run dialog), the view stays where it is, on that library's data. */
async function openLibrary(name, box = null, fit = true) {
  if (opening) return;
  opening = name;
  document.body.dataset.busy = "1";       // the busy cursor everywhere on the page: the status line is easy to miss
  const wait = setTimeout(() => {         // opening a big library takes a few seconds: say so
    const st = setStatus(`Opening ${capital(libLabel(name))}…`);
    const sp = document.createElement("span"); sp.className = "spinner"; st.prepend(sp);
  }, RUN_BUSY_DELAY_MS);
  let r;
  try { r = await libPost({ action: "open", name }); }
  finally { clearTimeout(wait); opening = null; delete document.body.dataset.busy; }
  if (r.ok) {
    await refreshInfo(false);
    if (fit && box) { const [w, s, e, n] = box; rmap.fit([s, w, n, e], 14); }
    else if (fit && info.bounds) { const [s, w, n, e] = info.bounds; rmap.fit([s, w, n, e], 14); }
    if (!libov.hidden) openLibraries();
    setStatus("Opened " + (info.region || name) + ".", "ok");
  }
}
/** A bundle's address without the ?client= that identifies Bypass to the host. */
function bundleLabel(url) { try { const u = new URL(url); return u.host + " · " + u.pathname.split("/").pop(); } catch (e) { return String(url || "the bundle").split("?")[0]; } }
/** Where each kind of library comes from (the `source` in its .gol.json), named in its row. */
const SOURCE_LABEL = { geofabrik: "Geofabrik", bundle: "Open Planet Data", planet: "Open Planet Data" };
function libRow(f, busy) {
  const date = fmtDate(f.data_time);
  const fromBundle = f.source === "bundle";
  // Update and Reload are always there (a click checks, and applies what's new); updateDue only highlights them:
  // a new diff can be out within hours of a download, which a rule of "a day after the last check" hid
  const due = updateDue(f.data_time, f.checked) ? ' class="primary"' : "";
  const upd = fromBundle
    ? `<button data-upd="${esc(f.name)}"${due} ${busy ? "disabled" : ""} title="Reload the ${(f.areas || []).length} areas if there's a new release">Reload</button>`
    : !f.updatable ? ""
    : `<button data-upd="${esc(f.name)}"${due} ${busy ? "disabled" : ""} title="Get the latest changes${f.closes_for_update ? ". Queries can't run during the update." : ""}">Update</button>`;
  return `<tr class="${f.active ? "active" : ""}"><td>${esc(f.region || capital(libLabel(f.name)))}${f.active ? '<span class="pill">open</span>' : ""}` +
    `<span class="small">${esc(f.name)}${f.source_name || SOURCE_LABEL[f.source] ? " · from " + esc(f.source_name || SOURCE_LABEL[f.source]) : ""}</span></td><td>${date ? esc(date) : "–"}<span class="small">${fromBundle ? `${(f.areas || []).length} area${(f.areas || []).length === 1 ? "" : "s"}` : f.updatable ? "updates daily" : "doesn't update"}</span></td>` +
    `<td class="num">${fmtBytes(f.bytes)}</td><td><div class="acts">${upd}` +
    (f.active ? "" : `<button data-open="${esc(f.name)}" ${busy ? "disabled" : ""}>Open</button>`) +
    `<button class="danger" data-del="${esc(f.name)}" ${busy ? "disabled" : ""}>Delete…</button></div></td></tr>`;
}
/** Downloads that didn't finish: region adds (paused, a server restart, a failed build), where Continue
 *  picks up where it stopped (only the missing bytes, or only the build), and the planet's, which continues in a
 *  terminal. Discard deletes what's there. Nothing continues by itself. */
function showStopped(d) {
  const el = $("lib-stopped");
  el.innerHTML = "";
  el.hidden = !(d.stopped || []).length;
  for (const p of d.stopped || []) {
    const row = document.createElement("div"); row.className = "row";
    const what = p.downloaded ? `downloaded, not built (${fmtBytes(p.done)})`
      : `${fmtBytes(p.done)}${p.bytes ? " of " + fmtBytes(p.bytes) : ""} downloaded`;
    row.innerHTML = `<span><strong>${esc(p.name || p.stem)}</strong>: ${what}.</span>`;
    if (p.planet) row.appendChild(button("Continue…", () => showTerminalCommand("The entire planet",
      `${fmtBytes(p.done)} downloaded`, "<p>Run this in a terminal to continue the download.</p>",
      p.command), "Continue in a terminal"));
    else row.appendChild(button(p.downloaded ? "Build it" : "Continue", async () => {
      if ((await libPost({ action: "add-region", region: p.region })).ok) { libov.hidden = true; watchJob(); }
    }, p.downloaded ? "Build the library from the finished download" : "Download the rest, then build"));
    row.appendChild(button("Discard", async () => {
      if (!confirm(`Discard the ${p.name || p.stem} download (${fmtBytes(p.done)})?`)) return;
      if ((await libPost({ action: "discard", name: p.stem })).ok) openLibraries();
    }));
    if (d.busy) row.querySelectorAll("button").forEach(b => { b.disabled = true; });
    el.appendChild(row);
  }
}
async function openLibraries() {
  libov.hidden = false;
  const d = libState = await (await fetch("/bypass/data")).json();
  $("lib-dir").textContent = "Folder: " + d.dir + " · © OpenStreetMap contributors, ODbL (see DATA-LICENCE.txt)";
  const used = d.disk.total - d.disk.free, pct = Math.round(used / d.disk.total * 100);
  const stoppedBytes = (d.stopped || []).reduce((a, p) => a + (p.done || 0), 0);    // unfinished downloads take space too
  const mine = d.files.reduce((a, f) => a + f.bytes, 0) + stoppedBytes;
  $("lib-disk").innerHTML = `<div class="row" style="justify-content:space-between"><span><strong>${fmtBytes(d.disk.free)}</strong> free of ${fmtBytes(d.disk.total)}</span>` +
    `<span class="muted">libraries: ${fmtBytes(mine)}</span></div>` +
    `<div class="bar" style="margin:6px 0 10px" title="${pct}% of the disk used"><div style="width:${pct}%;${pct > 90 ? "background:var(--err)" : ""}"></div></div>`;
  const t = $("lib-files");
  let h = '<tr><th>Library</th><th>Data as of</th><th class="num">Size</th><th></th></tr>';
  if (!d.active_exists && !(info && info.no_library)) h += `<tr class="active"><td>${esc(d.active)}<span class="pill">open</span></td><td>–</td><td class="num">–</td><td class="muted">empty</td></tr>`;
  h += d.files.map(f => libRow(f, d.busy)).join("");
  t.innerHTML = h;
  showStopped(d);
  t.querySelectorAll("[data-open]").forEach(b => b.onclick = () => openLibrary(b.dataset.open));
  t.querySelectorAll("[data-upd]").forEach(b => b.onclick = async () => { if ((await libPost({ action: "update", name: b.dataset.upd })).ok) watchJob(); });
  t.querySelectorAll("[data-del]").forEach(b => b.onclick = async () => {
    const f = d.files.find(x => x.name === b.dataset.del);
    if (!confirm(`Delete ${f.region || f.name} (${f.name}, ${fmtBytes(f.bytes)})? This can't be undone.` +
                 (f.active ? "\n\nIt's open now. No library will be open afterwards." : ""))) return;
    if ((await libPost({ action: "delete", name: f.name })).ok) { await refreshInfo(false); openLibraries(); setStatus("Deleted " + f.name + ".", "ok"); }
  });
  $("lib-note").textContent = d.can_load && d.active_exists && d.tiles && info && info.partial && !info.planet
    ? `${d.active}: ${d.tiles} tiles (${fmtBytes(d.bytes)}). To free space, delete the whole library.` : "";
  refreshGet();
}

// ---- Get data for the map view: both sources, side by side
const km = v => v.toFixed(v < 10 ? 1 : 0);
/** Whether the open library has data at the map centre: its loaded areas, or its region's outline
 *  (inRing from ui-map.js; points and rings are both [lat, lon]). */
function openLibraryCovers(center) {
  if (!info || !info.loaded) return false;
  if (info.planet) return true;
  const rings = info.areas && info.areas.length ? info.areas.flat(1) : outlineRings(info.outline);
  if (rings && rings.length) return rings.filter(r => inRing(center, r)).length % 2 === 1;
  const b = info.bounds;
  return !!b && center[0] >= b[0] && center[0] <= b[2] && center[1] >= b[1] && center[1] <= b[3];
}
let getSeq = 0;
async function refreshGet() {
  const seq = ++getSeq;
  // the planet has every place: nothing to download for any view, so Map data is only its update and the list
  $("lib-get").hidden = !!(info && info.planet);
  if (info && info.planet) return;
  noteView();
  if (!lastView) return;
  const bbox = lastView.bbox, [s, w, n, e] = bbox;
  const wkm = (e - w) * 111.32 * Math.cos((s + n) / 2 * Math.PI / 180), hkm = (n - s) * 111.32;
  $("get-where").textContent = `Map view: ${km(wkm)} × ${km(hkm)} km. Move the map to choose another place.`;
  call("suggestName", { bbox }).then(name => {
    if (name && seq === getSeq) $("get-where").textContent = `Map view: ${km(wkm)} × ${km(hkm)} km around ${name}. Move the map to choose another place.`;
  }).catch(() => {});
  const covered = openLibraryCovers(lastView.center);
  $("get-covered").hidden = !covered;
  if (covered) $("get-covered").textContent = `${info.planet ? "The planet" : info.region || capital(libLabel(info.gol))} (open) has data here.`;
  refreshAreaChoice(bbox, seq);
  findRegions();
}
/** "a", "a and b", "a, b and c" */
function andList(list) { return list.length < 2 ? list.join("") : list.slice(0, -1).join(", ") + " and " + list[list.length - 1]; }
/** Where a load goes, as the page says it: a new library is named after the place once it's loaded. */
function loadTarget(est) { return est.named ? "a new library, named after the place" : est.gol + (est.new ? " (a new library)" : ""); }
/** The libraries a load merges into its target (App._merges), or "". */
function mergeNote(est) {
  const m = est.merges || [], one = m.length === 1;
  return m.length ? `${andList(m)} ${one ? "overlaps" : "overlap"} this view and will be merged into ${est.gol}. ` +
                    `The size includes ${one ? "it" : "them"}.` : "";
}
async function refreshAreaChoice(bbox, seq) {
  const size = $("ch-area-size"), btn = $("ch-area-btn"), note = $("ch-area-note");
  btn.disabled = true; btn.textContent = "Download this area"; note.textContent = "";
  if (!info.can_load) { size.textContent = "Not available. Start the server with --data or --bundle <url-or-file>."; return; }
  size.textContent = "Working out the size…";
  let est;
  try { est = await (await fetch("/bypass/estimate?bbox=" + bbox.map(v => v.toFixed(6)).join(","))).json(); }
  catch (ex) { est = { ok: false, error: "the server didn't answer: " + ex }; }
  if (seq !== getSeq) return;
  if (!est.ok) { size.textContent = est.error; return; }
  if (!est.known) { size.textContent = `Size unknown. ${est.reason}.`; }
  else if (!est.tiles && !(est.merges || []).length) {
    size.textContent = `Already in ${capital(libLabel(est.gol))}.`;
    if (!est.new && info && est.gol !== info.gol) {        // in another library on this computer: open it
      btn.textContent = `Open ${capital(libLabel(est.gol))}`; btn.disabled = !!(libState && libState.busy);
      btn.onclick = () => openFromMapData(est.gol);
    }
    return;
  }
  else size.textContent = `${est.tiles} tiles · ${fmtBytes(est.download_bytes)} download · about ${fmtBytes(est.disk_bytes)} on disk`;
  if (est.tool_bytes) size.textContent += ` · plus GOL Tool from GitHub (${fmtBytes(est.tool_bytes)})`;
  const short = est.known && est.free_bytes < est.disk_bytes;
  note.textContent = (short ? "Not enough disk space. " : "") + `Into ${loadTarget(est)}` +
    (est.switches ? ", which then opens" : "") + "." +
    (mergeNote(est) ? " " + mergeNote(est) : "") +
    (est.reload ? ` Its ${est.areas} areas are reloaded from the new release too.` : "");
  btn.textContent = est.known ? `Download this area (${fmtBytes(est.download_bytes + (est.tool_bytes || 0))})` : "Download this area";
  btn.disabled = short || (libState && libState.busy);
  btn.onclick = async () => {
    btn.disabled = true;
    const r = await postJSON("/bypass/load", { bbox });
    if (!r.ok) { size.textContent = r.error; return; }
    watchJob();
  };
}

// ---- adding a region (Geofabrik's by default; `bypass serve --region-index` names another source, --no-regions none)
let regionsOffered = false, regionSource = "Geofabrik";
async function findRegions() {
  noteView();
  const note = $("lib-findnote"), t = $("lib-regions");
  if (!lastView) return;
  const [lat, lon] = lastView.center;
  note.textContent = "Looking up the regions here…"; t.innerHTML = "";
  let r;
  try { r = await (await fetch(`/bypass/regions?lat=${lat.toFixed(5)}&lon=${lon.toFixed(5)}`)).json(); }
  catch (e) { r = { ok: false, error: e.message }; }
  if (!r.ok) { note.textContent = r.error; return; }
  showPlanet(r.planet);
  regionsOffered = r.geofabrik !== false;
  $("ch-region").hidden = !regionsOffered;
  if (!regionsOffered) return;
  regionSource = r.source || "Geofabrik";
  if (!r.guidance) $("ch-region-intro").textContent = `A ${regionSource} extract around the map centre. ` +
    "Downloaded once, then updated daily. Best for a place you keep working in.";
  if (!r.regions.length) { note.textContent = `No ${regionSource} region here. Move the map.`; return; }
  note.textContent = "Smallest first";
  t.innerHTML = '<tr><th>Region</th><th class="num">Download</th><th></th></tr>' + r.regions.map((g, i) =>
    `<tr><td>${esc(g.name)}<span class="small">${esc(g.id)}</span></td><td class="num">${fmtBytes(g.bytes)}</td><td><div class="acts">` +
    (g.have && info && info.gol === g.file ? '<span class="muted">open now</span>'
      : g.have ? `<button data-open="${i}" ${libState && libState.busy ? "disabled" : ""}>Open</button>`
      : `<button data-add="${i}" ${libState && libState.busy ? "disabled" : ""}>Add…</button>`) + "</div></td></tr>").join("");
  t.querySelectorAll("[data-add]").forEach(b => b.onclick = () => confirmAdd(r.regions[+b.dataset.add], r));
  t.querySelectorAll("[data-open]").forEach(b => b.onclick = () => openFromMapData(r.regions[+b.dataset.open].file));
}
/** The entire planet: too big for the page, so its size and the terminal command. */
function showPlanet(p) {
  const box = $("ch-planet");
  box.hidden = !p || (info && info.planet);
  if (box.hidden) return;
  $("ch-planet-size").textContent = p.bytes ? `about ${fmtBytes(p.bytes)}` : "size unknown";
  const short = p.need_bytes && p.free_bytes < p.need_bytes;
  $("ch-planet-note").textContent = p.have ? "Already downloaded. Open it below."
    : short ? `Needs about ${fmtBytes(p.need_bytes)} free, ${fmtBytes(p.free_bytes)} available.` : "Runs in a terminal.";
  $("ch-planet-btn").disabled = !!p.have;
  $("ch-planet-btn").onclick = () => showPlanetCommand(p);
}
/** The entire planet's terminal command (Map data, the Run dialog): the planet is too big for the page. */
function showPlanetCommand(p) {
  showTerminalCommand("The entire planet", p.bytes ? fmtBytes(p.bytes) + " from Open Planet Data" : "from Open Planet Data",
    "<p>Run this in a terminal. It shows the size and asks first. Run it again to resume a stopped download.</p>",
    p.command, '<p class="muted">Queries can\'t run during an update (a few minutes a day).</p>');
}
/** A command for the user's terminal, with Copy command: what the page leaves to a terminal. `before` and `after`:
 *  HTML around the command. */
function showTerminalCommand(title, sub, before, command, after = "") {
  dlShow(title, sub, `${before}<pre class="cmd">${esc(command)}</pre>${after}`);
  dlButtons({ label: "Copy command", fn: async () => {
    try { await navigator.clipboard.writeText(command); setStatus("Copied: " + command, "ok"); } catch (e) { setStatus(command); }
    dlClose();
  } }, { label: "Close", fn: dlClose });
}
/** Open from Map data: the dialog closes and the view stays where it is, on that library's data. */
function openFromMapData(name) {
  libov.hidden = true;
  openLibrary(name, null, false);
}
/** Run dialog only (Map data adds regions of any size): a region whose size isn't known in advance gets the terminal
 *  command, which shows the size and asks before downloading. */
function showCommand(g) {
  showTerminalCommand("Add " + g.name, g.id,
    "<p>Size unknown. Run this in a terminal. It shows the size and asks first.</p>", g.command);
}
function confirmAdd(g, r) {
  const free = libState ? libState.disk.free : null;
  const lib = g.gol_bytes, need = g.need_bytes;          // the server's estimates (regions.GOL_PER_PBF, FREE_SPACE_FACTOR)
  const src = r.source || "Geofabrik";
  let h = `<dl class="dl-grid"><dt>Download</dt><dd>${fmtBytes(g.bytes)} from ${esc(src)}, once</dd>` +
    `<dt>Library</dt><dd>about ${fmtBytes(lib)} (${esc(g.file)})</dd>` +
    (free != null ? `<dt>Free space</dt><dd>${fmtBytes(free)}</dd>` : "") + "</dl>" +
    '<p class="muted">Then Update gets the daily changes. If it\'s interrupted, continue it from Map data.</p>' +
    (r.guidance ? `<p class="muted">Bypass follows Geofabrik's <a href="${esc(r.guidance)}" target="_blank" ` +
    'rel="noopener">download responsibly</a> guidance.</p>' : "");
  if (!r.gol_tool) h += `<div class="dl-msg">Also downloads GOL Tool from GitHub (${fmtBytes(r.gol_tool_size)}).</div>`;
  const short = free != null && need && free < need;
  if (short) h += `<div class="dl-msg err">Not enough disk space. Needs about ${fmtBytes(need)} free.</div>`;
  else if (free != null && lib && free - lib < LOW_SPACE) h += '<div class="dl-msg">This leaves less than 2 GB free.</div>';
  dlShow("Add " + g.name, g.id, h);
  dlButtons({ label: "Download", disabled: short, fn: async () => {
    if ((await libPost({ action: "add-region", region: g.id })).ok) watchJob();
  } }, { label: "Cancel", fn: dlClose });
}

// ---- Load this area for a specific box (a query needing data beyond the loaded tiles): the estimate, then the download
async function loadArea(bbox) {
  const [s, w, n, e] = bbox;
  const hkm = (n - s) * 111.32, wkm = (e - w) * 111.32 * Math.cos((s + n) / 2 * Math.PI / 180);
  const km = v => v.toFixed(v < 10 ? 1 : 0);
  rmap.setBox("download", bbox);
  dlShow("Download this area", `${km(wkm)} × ${km(hkm)} km, from ${bundleLabel(info.bundle)}`, '<p class="muted">Working out the size…</p>');
  dlButtons({ label: "Download", disabled: true }, { label: "Cancel", fn: dlClose });
  let est;
  try { est = await (await fetch("/bypass/estimate?bbox=" + bbox.map(v => v.toFixed(6)).join(","))).json(); }
  catch (ex) { est = { ok: false, error: "the server didn't answer: " + ex }; }
  if (!est.ok) { $("dl-body").innerHTML = `<div class="dl-msg err">${esc(est.error)}</div>`; dlButtons(null, { label: "Close", fn: dlClose }); return; }
  $("dl-sub").textContent += ` into ${loadTarget(est)}` +
    (est.switches ? ", which then opens" : "");
  let h = "";
  if (mergeNote(est)) h += `<div class="dl-msg">${esc(mergeNote(est))}</div>`;
  if (est.reload) h += `<div class="dl-msg">All ${est.areas} areas are reloaded from the new release.</div>`;
  if (est.known) {
    const after = est.free_bytes - est.disk_bytes;
    h += `<dl class="dl-grid"><dt>Tiles to fetch</dt><dd>${est.tiles}</dd><dt>Download</dt><dd>${fmtBytes(est.download_bytes)}</dd>` +
        `<dt>On disk</dt><dd>about ${fmtBytes(est.disk_bytes)}</dd><dt>Free space after</dt><dd>${fmtBytes(Math.max(after, 0))}</dd></dl>`;
    if (!est.tiles && !(est.merges || []).length) h += '<div class="dl-msg ok">Everything in this view is already loaded.</div>';
    else {
      if (after < LOW_SPACE) h += `<div class="dl-msg${after < 0 ? " err" : ""}">${after < 0 ? "Not enough disk space." : "This leaves less than 2 GB free."}</div>`;
      if (regionsOffered) h += '<p class="muted">For a place you keep working in, use Map data → <em>A whole region</em>.</p>';
    }
  } else h += `<p class="muted">Size unknown. ${esc(est.reason)}.</p>`;
  $("dl-body").innerHTML = h;
  const nothing = est.known && ((!est.tiles && !(est.merges || []).length) || est.free_bytes < est.disk_bytes);
  dlButtons({ label: "Download", disabled: nothing, fn: async () => {
    const r = await postJSON("/bypass/load", { bbox });
    if (!r.ok) { $("dl-body").innerHTML = `<div class="dl-msg err">${esc(r.error)}</div>`; dlButtons(null, { label: "Close", fn: dlClose }); return; }
    watchJob();
  } }, { label: nothing ? "Close" : "Cancel", fn: dlClose });
}

$("libbtn").onclick = () => openLibraries();
$("lib-close").onclick = () => { libov.hidden = true; };
libov.addEventListener("click", ev => { if (ev.target === libov) libov.hidden = true; });
document.addEventListener("keydown", ev => { if (ev.key === "Escape") { libov.hidden = true; wizov.hidden = true; } });
