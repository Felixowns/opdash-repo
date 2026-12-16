/* opdash front end — no build step. uPlot for plots, Leaflet for the map. */
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const h = (tag, attrs = {}, ...kids) => {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "html") el.innerHTML = v;
    else if (v !== undefined && v !== null && v !== false) el.setAttribute(k, v);
  }
  for (const c of kids.flat()) if (c !== null && c !== undefined) el.append(c.nodeType ? c : document.createTextNode(c));
  return el;
};

const api = {
  async get(url) { const r = await fetch(url); const j = await r.json(); if (!r.ok) throw new Error(j.error || r.statusText); return j; },
  async post(url, body = {}) {
    const r = await fetch(url, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
    const j = await r.json(); if (!r.ok) throw new Error(j.error || r.statusText); return j;
  },
  async del(url) { const r = await fetch(url, { method: "DELETE" }); return r.json(); },
};

const ls = {
  get(k, d) { try { const v = localStorage.getItem("opdash:" + k); return v ? JSON.parse(v) : d; } catch { return d; } },
  set(k, v) { try { localStorage.setItem("opdash:" + k, JSON.stringify(v)); } catch { /* storage unavailable */ } },
};

// ------------------------------------------------------------------ formatting
const fmtDur = (s) => {
  if (s == null || !isFinite(s)) return "—";
  s = Math.max(0, Math.round(s));
  const hh = Math.floor(s / 3600), mm = Math.floor((s % 3600) / 60), ss = s % 60;
  return hh ? `${hh}:${String(mm).padStart(2, "0")}:${String(ss).padStart(2, "0")}` : `${mm}:${String(ss).padStart(2, "0")}`;
};
const fmtBytes = (b) => b > 1e9 ? (b / 1e9).toFixed(1) + " GB" : b > 1e6 ? (b / 1e6).toFixed(0) + " MB" : (b / 1e3).toFixed(0) + " kB";
const UNITS = { mph: { k: 2.236936, l: "mph", dist: 1609.344, dl: "mi" }, kmh: { k: 3.6, l: "km/h", dist: 1000, dl: "km" }, ms: { k: 1, l: "m/s", dist: 1000, dl: "km" } };
let unit = ls.get("unit", "mph");
const fmtDist = (m) => m == null ? "—" : (m / UNITS[unit].dist).toFixed(1) + " " + UNITS[unit].dl;
const fmtSpeed = (ms) => ms == null ? "—" : (ms * UNITS[unit].k).toFixed(0) + " " + UNITS[unit].l;
const fmtDate = (ms, mtime) => {
  const d = ms ? new Date(ms) : mtime ? new Date(mtime * 1000) : null;
  if (!d) return "Unknown time";
  return d.toLocaleString(undefined, { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
};
const SPEED_RX = /\/(vEgo|vEgoRaw|vEgoCluster|vLead|vLeadK|vRel|speed|speedCluster|vTarget|vTargetFuture)$/;
const isSpeed = (p) => SPEED_RX.test(p) && !/vCruise|Kph|kph/.test(p);
const fmtNum = (v) => {
  if (v == null || !isFinite(v)) return "—";
  const a = Math.abs(v);
  if (a === 0) return "0";
  if (a >= 1e5 || a < 1e-3) return v.toExponential(2);
  if (a >= 100) return v.toFixed(1);
  if (a >= 1) return v.toFixed(3);
  return v.toFixed(4);
};

// ------------------------------------------------------------------ jobs tray
const jobWatchers = new Map(); // job id -> callback(job)
const dismissed = new Set();
let jobTimer = null;
const reloadedFor = new Set();
function watchJob(job, cb) { if (cb) jobWatchers.set(job.id, cb); pollJobs(); }
let jobsCollapsed = ls.get("jobsCollapsed", false);
async function pollJobs() {
  clearTimeout(jobTimer);
  let list = [];
  try { list = (await api.get("/api/jobs")).jobs; } catch { /* server restarting */ }
  const now = Date.now() / 1000;
  let running = 0, queued = 0, failed = 0;
  const shown = [];
  for (const j of list) {
    if (j.status === "running") running++;
    if (j.status === "queued") queued++;
    const cb = jobWatchers.get(j.id);
    if (cb && (j.status === "done" || j.status === "error")) { jobWatchers.delete(j.id); cb(j); }
    // a parse of the drive that's open finished (e.g. started from the drive list or a DBC change): reload it
    // so the signal list and names match the new parse
    if (j.kind === "process" && j.status === "done" && R.id && (j.key || "").includes(R.id) && !reloadedFor.has(j.id)) {
      reloadedFor.add(j.id);
      if (j.finished && now - j.finished < 30 && !cb) openRoute(R.id);
    }
    const recent = !j.finished || now - j.finished < (j.status === "error" ? 600 : 8);
    if (!recent || dismissed.has(j.id)) continue;
    if (j.status === "error") failed++;
    shown.push(j);
  }
  // running first, then queued (oldest first = order they'll run), then finished
  const rank = { running: 0, queued: 1, error: 2, done: 3 };
  shown.sort((a, b) => rank[a.status] - rank[b.status] || (a.status === "queued" ? a.created - b.created : b.created - a.created));
  const box = $("#jobs");
  // the list is rebuilt every second while jobs run: keep where the user scrolled to
  const prevList = box.querySelector(".jobs-list"), keepScroll = prevList ? prevList.scrollTop : 0;
  box.innerHTML = "";
  if (!shown.length) { jobTimer = setTimeout(pollJobs, 5000); return; }
  const parts = [];
  if (running) parts.push(`${running} running`);
  if (queued) parts.push(`${queued} queued`);
  if (failed) parts.push(`${failed} failed`);
  if (!parts.length) parts.push("done");
  const cur = shown.find((j) => j.status === "running");
  const head = h("div", { class: "jobs-head", title: jobsCollapsed ? "Show tasks" : "Hide tasks",
    onclick: () => { jobsCollapsed = !jobsCollapsed; ls.set("jobsCollapsed", jobsCollapsed); pollJobs(); } },
    h("span", { class: "chev" }, jobsCollapsed ? "▴" : "▾"),
    h("span", { class: "ttl" }, "Tasks"),
    h("span", { class: "sum" }, ...parts.flatMap((t, i) => [i ? " · " : "", h("span", { class: t.endsWith("failed") ? "bad" : "" }, t)])),
    h("span", { class: "spacer" }),
    !running && !queued ? h("span", { class: "x", title: "Clear finished", onclick: (e) => { e.stopPropagation(); shown.forEach((j) => dismissed.add(j.id)); pollJobs(); } }, "Clear") : null);
  box.append(head);
  if (jobsCollapsed) {
    if (cur) box.append(h("div", { class: "bar mini" }, h("i", { style: `width:${cur.progress * 100}%` })));
  } else {
    const listEl = h("div", { class: "jobs-list" });
    for (const j of shown) {
      listEl.append(h("div", { class: "job " + j.status },
        h("div", { class: "ttl" }, h("span", {}, j.title),
          h("span", { class: "x", title: "dismiss", onclick: () => { dismissed.add(j.id); pollJobs(); } },
            j.status === "done" ? "✓" : j.status === "error" ? "✕" : j.status === "queued" ? "queued" : Math.round(j.progress * 100) + "%")),
        j.status === "queued" ? null : h("div", { class: "msg" }, j.error || j.message || j.status),
        j.status === "running" ? h("div", { class: "bar" }, h("i", { style: `width:${j.progress * 100}%` })) : null));
    }
    box.append(listEl);
    listEl.scrollTop = keepScroll;
  }
  jobTimer = setTimeout(pollJobs, running || queued ? 1000 : 5000);
}

// ------------------------------------------------------------------ device pill
let CONFIG = null;
let DEVICES = [], DEV_ID = null, DEV_STATUS = {};
try { DEV_ID = localStorage.getItem("opdash.device") || null; } catch {}
const devQ = (id) => (id ? `?device=${encodeURIComponent(id)}` : "");

async function loadDevices() {
  try { DEVICES = (await api.get("/api/devices")).devices; } catch { DEVICES = []; }
  if (!DEVICES.some((d) => d.id === DEV_ID)) DEV_ID = DEVICES[0]?.id || null;
  return DEVICES;
}

async function refreshDevice(showErrors = false) {
  const pill = $("#dev-pill");
  if (!DEVICES.length) await loadDevices();
  if (!DEVICES.length) {
    pill.className = "pill off"; pill.textContent = "no device set"; pill.title = "Add a device on the Device tab";
    renderDeviceInfo({ online: false, error: "No device added yet." });
    return null;
  }
  const res = await Promise.all(DEVICES.map((d) => api.get("/api/device/info" + devQ(d.id)).catch((e) => ({ online: false, error: e.message }))));
  DEVICES.forEach((d, i) => (DEV_STATUS[d.id] = res[i]));
  const on = res.filter((r) => r.online);
  const cur = DEV_STATUS[DEV_ID] || res[0];
  if (DEVICES.length === 1) {
    const info = res[0];
    if (info.online && info.transferring) { pill.className = "pill on"; pill.textContent = "online · copying files"; pill.title = "Status checks pause while a sync is transferring"; }
    else if (info.online) { pill.className = "pill on"; pill.textContent = `${info.onroad ? "driving" : "online"} · ${(info.disk_free / 1e9).toFixed(0)} GB free`; pill.title = ""; }
    else { pill.className = "pill off"; pill.textContent = "device offline"; pill.title = info.error || ""; }
  } else {
    pill.className = on.length ? "pill on" : "pill off";
    pill.textContent = `${on.length}/${DEVICES.length} devices online`;
    pill.title = DEVICES.map((d, i) => `${d.label}: ${res[i].online ? (res[i].transferring ? "copying" : res[i].onroad ? "driving" : "online") : "offline"}`).join("\n");
  }
  renderDeviceInfo(cur);
  renderDevList();
  return cur;
}

// ------------------------------------------------------------------ router
// Leaving a drive hides its view but would leave its players running (and its cabin audio audible)
function stopRoutePlayback() {
  for (const T of R.tiles.values()) T.el?.pause();
  R.aud?.el.pause();
}

function route() {
  const hash = location.hash || "#/";
  if (!hash.startsWith("#/route/")) stopRoutePlayback();
  $$(".view").forEach((v) => v.classList.add("hidden"));
  $$("nav a").forEach((a) => a.classList.remove("on"));
  if (hash.startsWith("#/route/")) {
    $("#view-route").classList.remove("hidden");
    openRoute(decodeURIComponent(hash.slice(8)));
  } else if (hash.startsWith("#/device")) {
    $("#view-device").classList.remove("hidden");
    $('[data-nav="device"]').classList.add("on");
    loadDeviceView();
  } else {
    $("#view-drives").classList.remove("hidden");
    $('[data-nav="drives"]').classList.add("on");
    loadDrives();
  }
}

// ================================================================== DRIVES
// Drive-card thumbnail: the GPS trace drawn over OpenStreetMap tiles, all inside one SVG so
// it scales cleanly with the card. Tiles load only when the card scrolls into view.
const THUMB = { W: 480, H: 132, fitW: 300, fitH: 104 };   // fit the trace in the middle so narrow cards crop map, not route
const SVGNS = "http://www.w3.org/2000/svg";
const merc = (lat, lon, z) => {
  const n = 256 * 2 ** z, s = Math.sin((lat * Math.PI) / 180);
  return [((lon + 180) / 360) * n, (0.5 - Math.log((1 + s) / (1 - s)) / (4 * Math.PI)) * n];
};
const thumbObserver = "IntersectionObserver" in window ? new IntersectionObserver((entries) => {
  for (const e of entries) if (e.isIntersecting) { thumbObserver.unobserve(e.target); e.target._loadTiles?.(); }
}, { rootMargin: "300px" }) : null;

function trackSvg(gps) {
  const { W, H } = THUMB;
  const svg = document.createElementNS(SVGNS, "svg");
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svg.setAttribute("preserveAspectRatio", "xMidYMid slice");
  svg.classList.add("thumb");
  if (!gps || gps.length < 2) {
    svg.setAttribute("viewBox", `0 0 ${W} 40`);
    svg.classList.add("nogps");
    svg.innerHTML = `<text x="${W / 2}" y="25" fill="#5d6672" font-size="13" text-anchor="middle" font-family="sans-serif">no GPS fix in this drive</text>`;
    return svg;
  }
  // highest zoom where the whole trace fits the central box
  let z = 17, pts;
  for (; z > 2; z--) {
    pts = gps.map((g) => merc(g[1], g[2], z));
    const xs = pts.map((p) => p[0]), ys = pts.map((p) => p[1]);
    if (Math.max(...xs) - Math.min(...xs) <= THUMB.fitW && Math.max(...ys) - Math.min(...ys) <= THUMB.fitH) break;
  }
  const xs = pts.map((p) => p[0]), ys = pts.map((p) => p[1]);
  const ox = (Math.min(...xs) + Math.max(...xs)) / 2 - W / 2, oy = (Math.min(...ys) + Math.max(...ys)) / 2 - H / 2;
  const tiles = document.createElementNS(SVGNS, "g");
  tiles.setAttribute("class", "tiles");
  svg.append(tiles);
  svg._loadTiles = () => {
    if (svg._tilesLoaded) return;
    svg._tilesLoaded = true;
    const n = 2 ** z;
    for (let tx = Math.floor(ox / 256); tx <= Math.floor((ox + W) / 256); tx++) {
      for (let ty = Math.floor(oy / 256); ty <= Math.floor((oy + H) / 256); ty++) {
        if (ty < 0 || ty >= n) continue;
        const img = document.createElementNS(SVGNS, "image");
        img.setAttribute("href", `https://tile.openstreetmap.org/${z}/${((tx % n) + n) % n}/${ty}.png`);
        img.setAttribute("x", tx * 256 - ox); img.setAttribute("y", ty * 256 - oy);
        img.setAttribute("width", 256); img.setAttribute("height", 256);
        tiles.append(img);
      }
    }
  };
  // route: grey when driving yourself, green when openpilot was engaged
  const P = (i) => `${(pts[i][0] - ox).toFixed(1)},${(pts[i][1] - oy).toFixed(1)}`;
  let paths = "", cur = null, d = "";
  for (let i = 0; i < gps.length; i++) {
    const e = gps[i][3];
    if (e !== cur) {
      if (d) paths += `<path d="${d}" stroke="${cur ? "#36d986" : "#e7eaef"}"/>`;
      d = i ? `M${P(i - 1)} L${P(i)}` : `M${P(i)}`; cur = e;
    } else d += ` L${P(i)}`;
  }
  if (d) paths += `<path d="${d}" stroke="${cur ? "#36d986" : "#e7eaef"}"/>`;
  const last = gps.length - 1;
  const route = document.createElementNS(SVGNS, "g");
  route.innerHTML = `<g fill="none" stroke-linecap="round" stroke-linejoin="round">
      <path d="${paths.match(/d="([^"]+)"/g).map((m) => m.slice(3, -1)).join(" ")}" stroke="#000" stroke-opacity=".55" stroke-width="6"/>
      <g stroke-width="3">${paths}</g></g>
    <circle cx="${pts[0][0] - ox}" cy="${pts[0][1] - oy}" r="4.5" fill="#59a8ff" stroke="#fff" stroke-width="1.5"><title>start</title></circle>
    <circle cx="${pts[last][0] - ox}" cy="${pts[last][1] - oy}" r="4.5" fill="#ff5f5a" stroke="#fff" stroke-width="1.5"><title>end</title></circle>
    <text x="${W - 4}" y="${H - 4}" text-anchor="end" font-size="9" fill="#cfd5dd" fill-opacity=".8" font-family="sans-serif">© OpenStreetMap</text>`;
  svg.append(route);
  if (thumbObserver) thumbObserver.observe(svg); else svg._loadTiles();
  return svg;
}

// ------------------------------------------------------------------ bulk selection
const SEL = { on: false, picked: new Set(), all: [] };
function selUi() {
  $("#view-drives").classList.toggle("selecting", SEL.on);
  $("#bulkbar").classList.toggle("hidden", !SEL.on);
  $("#sel-toggle").textContent = SEL.on ? "Done" : "Select";
  $("#sel-count").textContent = `${SEL.picked.size} selected`;
  $$("[data-bulk]").forEach((b) => (b.disabled = SEL.picked.size === 0));
}
function togglePick(id, el) {
  SEL.picked.has(id) ? SEL.picked.delete(id) : SEL.picked.add(id);
  el?.classList.toggle("picked", SEL.picked.has(id));
  selUi();
}
function initBulk() {
  $("#drives-refresh").onclick = refreshDrives;
  $("#sel-toggle").onclick = () => { SEL.on = !SEL.on; if (!SEL.on) { SEL.picked.clear(); $$(".drive.picked").forEach((x) => x.classList.remove("picked")); } selUi(); };
  $("#sel-all").onclick = () => { SEL.all.forEach((id) => SEL.picked.add(id)); $$(".drive").forEach((x) => x.classList.add("picked")); selUi(); };
  $("#sel-none").onclick = () => { SEL.picked.clear(); $$(".drive.picked").forEach((x) => x.classList.remove("picked")); selUi(); };
  $$("[data-bulk]").forEach((b) => b.onclick = async () => {
    const action = b.dataset.bulk, n = SEL.picked.size;
    const what = { reparse: `Re-parse ${$("#bulk-src").value} for ${n} drive(s)?`, postprocess: `Parse + stitch ${n} drive(s)?`,
      prune: `Delete stitched camera segments for ${n} drive(s)?\n\nOnly cameras whose stitched video covers every segment and checks out are touched. Logs and videos are kept.`,
      delete: `Delete ${n} drive(s) from this computer?\n\nLogs, stitched videos and everything else for them is removed (not from the device or comma's servers). Syncing won't download them again; you can restore them under Device → Deleted drives.` }[action];
    if (!confirm(action === "delete" ? what : what + "\n\nThey run one drive at a time; progress shows in the bottom-right corner.")) return;
    try {
      const r = await api.post("/api/bulk", { keys: [...SEL.picked], action, source: $("#bulk-src").value });
      let left = r.jobs.length;
      for (const j of r.jobs) watchJob(j, () => { if (--left === 0 && !$("#view-drives").classList.contains("hidden")) loadDrives(); });
      SEL.on = false; SEL.picked.clear(); selUi(); loadDrives();
    } catch (e) { alert(e.message); }
  });
  selUi();
}

// The server answers with its last known list and refreshes it in the background. Show that list
// right away, then check back until the refresh is done and redraw only if something changed.
const DRIVES = { data: null, timer: null };
const drivesShown = () => !$("#view-drives").classList.contains("hidden");

async function loadDrives(poll = false) {
  clearTimeout(DRIVES.timer);
  let r;
  try { r = await api.get(`/api/routes?known=${DRIVES.data?.version || ""}${poll ? "&poll=1" : ""}`); }
  catch (e) { if (!poll) throw e; DRIVES.timer = setTimeout(() => loadDrives(true), 5000); return; }
  if (!r.unchanged) DRIVES.data = r;
  if (!drivesShown()) return;
  if (!poll || !r.unchanged) {
    const y = window.scrollY;
    renderDrives(DRIVES.data, r.updated == null);
    if (poll) window.scrollTo(0, y);
  }
  drivesStatus(r);
  clearTimeout(DRIVES.timer);
  // while a list is open, look again now and then for drives that arrived by auto-sync
  DRIVES.timer = setTimeout(() => { if (drivesShown()) loadDrives(true); }, r.refreshing ? 1000 : 60000);
}

function drivesStatus({ updated, refreshing, error }) {
  const el = $("#drives-updated"), btn = $("#drives-refresh");
  btn.disabled = refreshing;
  const at = updated ? new Date(updated * 1000) : null;
  const when = at && (at.toDateString() === new Date().toDateString()
    ? at.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" })
    : at.toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }));
  el.classList.toggle("bad", !!error && !refreshing);
  el.textContent = refreshing ? "Refreshing…" : error ? `Storage can't be reached${when ? ` · list from ${when}` : ""}` : when ? `Updated ${when}` : "";
  el.title = error || (at ? `Last checked ${at.toLocaleString()}` : "");
}

async function refreshDrives() {
  $("#drives-refresh").disabled = true;
  try { await api.post("/api/routes/refresh"); } catch { /* the next check shows the state */ }
  loadDrives(true);
}

function renderDrives({ routes, storage, names = {} }, pending) {
  SEL.all = routes.map((r) => r.id);
  const grid = $("#drive-grid"); grid.innerHTML = "";
  $("#drives-empty").classList.toggle("hidden", routes.length > 0 || pending);
  let tot = { n: routes.length, dist: 0, eng: 0, time: 0 };
  const groups = new Map();
  for (const r of routes) { if (!groups.has(r.dongle)) groups.set(r.dongle, []); groups.get(r.dongle).push(r); }
  const wrap = grid.parentElement;
  $$(".dev-section", wrap).forEach((x) => x.remove());
  grid.classList.add("hidden");
  for (const [dongle, list] of groups) {
    const sec = h("div", { class: "dev-section" },
      h("div", { class: "dev-group" }, h("h2", {}, dongle === "unknown" ? "Unknown device" : names[dongle] ? [names[dongle], " ", h("span", { class: "mono muted small" }, dongle)] : ["Device ", h("span", { class: "mono" }, dongle)]),
        h("span", { class: "muted" }, `${list.length} drive${list.length > 1 ? "s" : ""}`)));
    const g = h("div", { class: "drive-grid" });
    sec.append(g);
    wrap.insertBefore(sec, $("#drives-empty"));
    for (const r of list) {
      const s = r.stats || {};
      tot.dist += s.distance_m || 0; tot.eng += s.engaged_distance_m || 0; tot.time += s.duration_s || 0;
      const dis = (s.disengagements || []).length;
      g.append(h("div", { class: "drive" + (SEL.picked.has(r.id) ? " picked" : ""), "data-id": r.id, title: r.path,
        onclick: (e) => SEL.on ? togglePick(r.id, e.currentTarget) : (location.hash = "#/route/" + encodeURIComponent(r.id)) },
        h("span", { class: "pick" }),
        h("div", {}, h("div", { class: "when" }, fmtDate(s.start_unix_ms, r.mtime)), h("div", { class: "rid" }, r.route)),
        trackSvg(s.gps),
        h("div", { class: "stats" },
          h("span", {}, h("b", {}, fmtDur(s.duration_s ?? r.segments * 60)), " time"),
          h("span", {}, h("b", {}, fmtDist(s.distance_m)), ""),
          h("span", {}, h("b", {}, s.engaged_pct != null ? s.engaged_pct.toFixed(0) + "%" : "—"), " engaged"),
          h("span", {}, h("b", {}, s.disengagements ? String(dis) : "—"), " diseng.")),
        h("div", { class: "engbar" }, h("i", { style: `width:${s.engaged_pct || 0}%` })),
        h("div", { class: "tags" },
          s.car ? h("span", { class: "tag" }, s.car) : null,
          (r.stitched?.fcamera || r.kinds.fcamera) ? h("span", { class: "tag", title: r.stitched?.fcamera ? "Road camera stitched into one video" : "Road camera segments downloaded" }, r.stitched?.fcamera ? "✓ full video" : "full video") : null,
          Object.keys(r.stitched || {}).length ? h("span", { class: "tag", title: "Stitched cameras: " + Object.keys(r.stitched).join(", ") }, `${Object.keys(r.stitched).length} cam`) : null,
          r.kinds.rlog ? h("span", { class: "tag" }, "rlog") : null,
          r.missing.length ? h("span", { class: "tag warn", title: "segments not downloaded: " + r.missing.join(", ") }, `${r.missing.length} seg missing`) : null,
          !r.stats ? h("span", { class: "tag warn" }, "not parsed") : null,
          (s.alerts || []).length ? h("span", { class: "tag" }, `${s.alerts.length} alerts`) : null)));
    }
  }
  $("#totals").innerHTML = (routes.length ? `<span><b>${tot.n}</b> drives</span><span><b>${fmtDur(tot.time)}</b> driving</span>
    <span><b>${fmtDist(tot.dist)}</b></span><span><b>${tot.dist ? ((100 * tot.eng) / tot.dist).toFixed(0) : 0}%</b> of distance engaged</span>` : "") +
    `<span class="mono" title="Storage folder (change on the Device tab)">${storage.replace(/[<&]/g, "")}</span>`;
}

// ================================================================== ROUTE VIEW
const R = {
  id: null, summary: null, stats: null, source: "qlog", signals: new Map(), data: new Map(), labels: new Map(),
  panels: [], active: 0, t: 0, duration: 0, video: null, map: null, mapLayer: null, marker: null,
  clipIn: null, clipOut: null, xRange: null, playing: false,
};
let derived = ls.get("derived", []);

const PRESETS = {
  "Overview": [
    ["/carState/vEgo", "/carState/cruiseState/speed", "/radarState/leadOne/vLead"],
    ["/carState/aEgo", "/carControl/actuators/accel", "/longitudinalPlan/aTarget"],
    ["/carState/steeringAngleDeg", "/carControl/actuators/steeringAngleDeg"],
    ["/selfdriveState/enabled", "/controlsState/enabled", "/carState/gasPressed", "/carState/brakePressed", "/carState/steeringPressed"],
  ],
  "Lateral": [
    ["/controlsState/desiredCurvature", "/controlsState/curvature"],
    ["/carState/steeringAngleDeg", "/carControl/actuators/steeringAngleDeg", "/liveParameters/angleOffsetDeg", "/vehicleParameters/angleOffsetDeg"],
    ["/carState/steeringTorque", "/carState/steeringTorqueEps", "/carControl/actuators/torque", "/carOutput/actuatorsOutput/torque"],
    ["/controlsState/lateralControlState/torqueState/desiredLateralAccel", "/controlsState/lateralControlState/torqueState/actualLateralAccel"],
    ["/controlsState/lateralControlState/torqueState/error", "/controlsState/lateralControlState/torqueState/output", "/controlsState/lateralControlState/pidState/error"],
    ["/carState/steeringPressed", "/carControl/latActive", "/carState/steerFaultTemporary", "/carState/steerFaultPermanent"],
  ],
  "Torque tuning": [
    // openpilot <0.11 used liveTorqueParameters / liveParameters; 0.11 renamed them
    ["/liveTorqueParameters/latAccelFactorFiltered", "/liveTorqueParameters/latAccelFactorRaw", "/lateralTorqueParameters/latAccelFactorFiltered", "/lateralTorqueParameters/latAccelFactorRaw"],
    ["/liveTorqueParameters/frictionCoefficientFiltered", "/liveTorqueParameters/frictionCoefficientRaw", "/lateralTorqueParameters/frictionCoefficientFiltered", "/lateralTorqueParameters/frictionCoefficientRaw"],
    ["/liveTorqueParameters/latAccelOffsetFiltered", "/lateralTorqueParameters/latAccelOffsetFiltered"],
    ["/liveTorqueParameters/totalBucketPoints", "/lateralTorqueParameters/totalBucketPoints", "/lateralTorqueParameters/calPerc"],
    ["/liveParameters/steerRatio", "/vehicleParameters/steerRatio"],
    ["/liveParameters/stiffnessFactor", "/liveParameters/angleOffsetDeg", "/vehicleParameters/stiffnessFactor", "/vehicleParameters/angleOffsetDeg"],
    ["/controlsState/lateralControlState/torqueState/desiredLateralAccel", "/controlsState/lateralControlState/torqueState/actualLateralAccel"],
  ],
  "Longitudinal": [
    ["/carState/vEgo", "/carState/cruiseState/speed", "/longitudinalPlan/speeds/0", "/carOutput/actuatorsOutput/speed"],
    ["/carState/aEgo", "/carControl/actuators/accel", "/carOutput/actuatorsOutput/accel", "/longitudinalPlan/aTarget"],
    ["/controlsState/longControlState", "/carControl/longActive"],
    ["/carState/gasPressed", "/carState/brakePressed", "/carState/standstill"],
  ],
  "Lead / radar": [
    ["/radarState/leadOne/dRel", "/radarState/leadTwo/dRel"],
    ["/radarState/leadOne/vLead", "/carState/vEgo"],
    ["/radarState/leadOne/vRel", "/radarState/leadOne/aLeadK"],
    ["/radarState/leadOne/status", "/radarState/leadOne/modelProb", "/radarState/leadOne/radar"],
    ["/radarTracks/errors/radarFault", "/radarTracks/errors/canError", "/radarTracks/errors/radarUnavailableTemporary"],
  ],
  "Driver monitoring": [
    ["/driverMonitoringState/awarenessStatus", "/driverMonitoringState/awarenessActive", "/driverMonitoringState/visionPolicyState/awarenessPercent", "/driverMonitoringState/wheeltouchPolicyState/awarenessPercent"],
    ["/driverMonitoringState/faceDetected", "/driverMonitoringState/isDistracted", "/driverMonitoringState/visionPolicyState/faceDetected", "/driverMonitoringState/visionPolicyState/isDistracted"],
    ["/driverMonitoringState/visionPolicyState/pose/pitch", "/driverMonitoringState/visionPolicyState/pose/yaw"],
    ["/driverMonitoringState/alertLevel", "/driverMonitoringState/lockout"],
    ["/driverStateV2/leftDriverData/faceProb", "/driverStateV2/rightDriverData/faceProb"],
  ],
  "Vehicle health": [
    // Hyundai/Kia names first (confirmed on Sonata LF), then "~" regexes for other cars/DBCs
    ["/can/0/EMS11/N", "/can/0/TCU11/N_TC", "~^/can/0/[^/]+/(ENG_RPM|\\w*EngRpm\\w*|\\w*EngineRpm\\w*)$"],
    ["/can/0/EMS12/TEMP_ENG", "/can/0/EMS19/CR_Ems_EngOilTemp", "/can/0/TCU11/TEMP_AT", "/can/0/EMS15/IntAirTemp",
     "~^/can/0/[^/]+/(\\w*CoolantTemp\\w*|\\w*OilTemp\\w*)$"],
    ["/can/0/BAT11/BAT_SNSR_V", "/can/0/EMS14/VB", "/peripheralState/voltage"],
    ["/can/0/BAT11/BAT_SNSR_I", "/can/0/BAT11/BAT_SOC", "/can/0/BAT11/BAT_SOH"],
    ["/can/0/TPMS11/PRESSURE_FL", "/can/0/TPMS11/PRESSURE_FR", "/can/0/TPMS11/PRESSURE_RL", "/can/0/TPMS11/PRESSURE_RR",
     "~^/can/0/TPMS\\w*/(\\w*Press\\w*)$"],
    ["/can/0/CLU13/CF_Clu_FuelDispLvl", "/can/0/CLU13/CF_Clu_DTE", "~^/can/0/[^/]+/(\\w*FuelLevel\\w*|\\w*FUEL_LEVEL\\w*)$"],
    ["/can/0/DATC11/CR_Datc_OutTempF", "/can/0/DATC11/CF_Datc_IncarTemp", "~^/can/0/[^/]+/(\\w*OutTemp\\w*|\\w*AmbTemp\\w*)$"],
    ["/can/0/TCU12/CUR_GR", "/can/0/TCU11/G_SEL_DISP", "/carState/gearShifter"],
    ["/can/0/EMS12/PV_AV_CAN", "/can/0/EMS12/TPS", "/can/0/ESP12/CYL_PRES"],
  ],
  "Radar testing": [
    // Sonata LF radar on bus 1 (opdash-data/dbc/custom/hyundai_lf_mando_radar.bus1.dbc) vs the stock SCC lead.
    // Descriptions starting with "?" are not fully understood yet.
    ["/can/0/SCC11/ACC_ObjDist", "/can/1/RADAR_TRACK_500/LONG_DIST", "/can/1/RADAR_TRACK_501/LONG_DIST", "/can/1/RADAR_TRACK_502/LONG_DIST", "/can/1/RADAR_TRACK_503/LONG_DIST",
     "/can/1/RADAR_TRACK_504/LONG_DIST", "/can/1/RADAR_TRACK_505/LONG_DIST", "/can/1/RADAR_TRACK_506/LONG_DIST", "/can/1/RADAR_TRACK_507/LONG_DIST"],
    ["/can/0/SCC11/ACC_ObjRelSpd", "/can/1/RADAR_TRACK_500/REL_SPEED", "/can/1/RADAR_TRACK_501/REL_SPEED", "/can/1/RADAR_TRACK_502/REL_SPEED", "/can/1/RADAR_TRACK_503/REL_SPEED",
     "/can/1/RADAR_TRACK_504/REL_SPEED", "/can/1/RADAR_TRACK_505/REL_SPEED", "/can/1/RADAR_TRACK_506/REL_SPEED", "/can/1/RADAR_TRACK_507/REL_SPEED"],
    ["/can/0/SCC11/ACC_ObjLatPos", "/can/1/RADAR_TRACK_500/LAT_POS", "/can/1/RADAR_TRACK_501/LAT_POS", "/can/1/RADAR_TRACK_502/LAT_POS", "/can/1/RADAR_TRACK_503/LAT_POS",
     "/can/1/RADAR_TRACK_504/LAT_POS", "/can/1/RADAR_TRACK_505/LAT_POS", "/can/1/RADAR_TRACK_506/LAT_POS", "/can/1/RADAR_TRACK_507/LAT_POS"],
    ["/can/0/SCC11/ACC_ObjStatus", "/can/1/RADAR_TRACK_501/STATE", "/can/1/RADAR_TRACK_502/STATE", "/can/1/RADAR_TRACK_503/STATE",
     "/can/1/RADAR_TRACK_501/FLAGS_B4", "/can/1/RADAR_TRACK_502/FLAGS_B4", "/can/1/RADAR_TRACK_503/FLAGS_B4"],
    ["/can/1/RADAR_DET_508/LONG_DIST", "/can/1/RADAR_DET_509/LONG_DIST", "/can/1/RADAR_DET_50A/LONG_DIST", "/can/1/RADAR_DET_50B/LONG_DIST",
     "/can/1/RADAR_DET_50C/LONG_DIST", "/can/1/RADAR_DET_50D/LONG_DIST", "/can/1/RADAR_DET_50E/LONG_DIST", "/can/1/RADAR_DET_50F/LONG_DIST"],
    ["/can/1/RADAR_DET_508/REL_SPEED", "/can/1/RADAR_DET_509/REL_SPEED", "/can/1/RADAR_DET_50A/REL_SPEED", "/can/1/RADAR_DET_50B/REL_SPEED", "/carState/vEgoRaw"],
    ["/can/1/RADAR_UNK_52D/T0_PATH_PROB", "/can/1/RADAR_UNK_52D/T1_PATH_PROB", "/can/1/RADAR_UNK_52E/T2_PATH_PROB", "/can/1/RADAR_UNK_52E/T3_PATH_PROB"],
    ["/can/1/RADAR_UNK_52D/B0", "/can/1/RADAR_UNK_52D/B1", "/can/1/RADAR_UNK_52D/B2", "/can/1/RADAR_UNK_52D/B3"],
    ["/radarTracks/errors/radarFault", "/radarTracks/errors/canError", "/radarState/leadOne/dRel", "/radarState/leadOne/modelProb"],
  ],
  "Device health": [
    ["/deviceState/maxTempC", "/deviceState/cpuTempC/0", "/deviceState/gpuTempC/0"],
    ["/deviceState/cpuUsagePercent/0", "/deviceState/memoryUsagePercent", "/deviceState/gpuUsagePercent"],
    ["/deviceState/thermalStatus", "/deviceState/fanSpeedPercentDesired"],
    ["/peripheralState/voltage", "/pandaStates/0/voltage"],
  ],
};

function initRouteUi() {
  const sel = $("#preset");
  for (const name of Object.keys(PRESETS)) sel.append(h("option", { value: name }, name));
  sel.onchange = () => { if (sel.value) applyPreset(sel.value); sel.value = ""; };
  $("#add-panel").onclick = () => { addPanel([]); };
  $("#reset-zoom").onclick = () => setXRange(null);
  $("#units").value = unit;
  $("#units").onchange = (e) => { unit = e.target.value; ls.set("unit", unit); renderChips(); rebuildPanels(); };
  $("#sig-search").oninput = renderTree;
  $("#veh-filter").oninput = () => vehRefresh(true);
  $("#veh-raw").onchange = () => vehRefresh(true);
  $$("#src-seg button").forEach((b) => b.onclick = () => switchSource(b.dataset.src));
  $("#process").onclick = () => processLogs();
  $("#build-video").onclick = buildVideo;
  $("#csv").onclick = exportCsv;
  $("#derive").onclick = openDerive;
  $$("#left-tabs button").forEach((b) => b.onclick = () => {
    $$("#left-tabs button").forEach((x) => x.classList.toggle("on", x === b));
    for (const t of ["map", "events", "vehicle", "radar", "info"]) $("#tab-" + t).classList.toggle("hidden", t !== b.dataset.tab);
    if (b.dataset.tab === "vehicle") vehRefresh(true);
    if (b.dataset.tab === "radar") radarShow();
    if (b.dataset.tab === "map" && R.map) setTimeout(() => R.map.invalidateSize(), 0);
  });
  for (const id of ["rd-tracks", "rd-dets", "rd-scc", "rd-op", "rd-lanes", "rd-trails", "rd-flip", "rd-range", "rd-color", "rd-true"]) $("#" + id).onchange = () => radarDraw(true);
  $("#radar").onmousemove = radarHover;
  $("#radar").onmouseleave = () => $("#radar-tip").classList.add("hidden");
  $("#play").onclick = togglePlay;
  $("#rate").onchange = (e) => { for (const T of R.tiles.values()) if (T.el) T.el.playbackRate = +e.target.value; if (R.aud) R.aud.el.playbackRate = +e.target.value; };
  $("#sound").onclick = () => { soundOn = !soundOn; ls.set("sound", soundOn); audioSetup(); if (R.playing) syncFollowers(R.t, true); };
  const theater = (on) => { $(".route-body").classList.toggle("theater", on); ls.set("theater", on); setTimeout(() => { for (const p of R.panels) p.resize?.(); drawTimeline(); R.map?.invalidateSize(); }, 50); };
  theater(ls.get("theater", false));
  $("#theater").onclick = () => theater(!$(".route-body").classList.contains("theater"));
  $("#ov-toggle").checked = ovOn();
  $("#ov-toggle").onchange = (e) => { ls.set("overlay", e.target.checked); overlayDraw(true); };
  window.addEventListener("resize", () => overlayDraw(true));
  $("#clip-in").onclick = () => { R.clipIn = R.t; if (R.clipOut != null && R.clipOut <= R.clipIn) R.clipOut = null; clipUi(); };
  $("#clip-out").onclick = () => { R.clipOut = R.t; if (R.clipIn != null && R.clipIn >= R.clipOut) R.clipIn = null; clipUi(); };
  $("#clip-export").onclick = exportClip;
  const tl = $("#timeline");
  tl.addEventListener("click", (e) => { const t = timelineT(e); if (t != null) setTime(t, true); });
  tl.addEventListener("mousemove", timelineHover);
  tl.addEventListener("mouseleave", () => $("#tooltip").classList.add("hidden"));
  const ro = new ResizeObserver(() => { drawTimeline(); for (const p of R.panels) p.resize?.(); });
  ro.observe($("#view-route")); ro.observe($("#plots"));

  document.addEventListener("keydown", (e) => {
    if ($("#view-route").classList.contains("hidden") || /INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName)) return;
    const step = e.shiftKey ? 30 : 5;
    if (e.code === "Space") { e.preventDefault(); togglePlay(); }
    else if (e.key === "ArrowRight") setTime(R.t + step, true);
    else if (e.key === "ArrowLeft") setTime(R.t - step, true);
    else if (e.key === ".") setTime(R.t + 0.05, true);
    else if (e.key === ",") setTime(R.t - 0.05, true);
    else if (e.key === "i") $("#clip-in").click();
    else if (e.key === "o") $("#clip-out").click();
    else if (e.key === "t") $("#theater").click();
    else if (e.key === "m") $("#sound").click();
    else if (/^[1-4]$/.test(e.key)) $$(".cam-toggle")[+e.key - 1]?.click();
  });
}

async function openRoute(id) {
  if (R.id !== id) {
    Object.assign(R, { id, data: new Map(), signals: new Map(), labels: new Map(), clipIn: null, clipOut: null, xRange: null, t: 0, video: null });
    for (const T of R.tiles.values()) if (T.el) { T.el.pause(); T.el.removeAttribute("src"); }
    if (R.aud) { R.aud.el.pause(); R.aud.el.remove(); R.aud = null; }
    R.tiles = new Map(); R.focus = null;
    $("#plots").innerHTML = ""; R.panels = [];
  }
  const s = await api.get("/api/routes/" + encodeURIComponent(id));
  R.summary = s; R.stats = s.stats || null;
  // the longest of what we have: parsed logs (may cover only the segments with rlogs) and stitched videos
  const vidEnd = Math.max(0, ...Object.values(s.videos || {}).map((v) => {
    const sg = v?.segments || []; const last = sg[sg.length - 1];
    return last && last.route_start != null && last.duration != null ? last.route_start + last.duration : v?.duration || 0;
  }));
  R.duration = Math.max(R.stats?.duration_s ? R.stats.t_end : 0, vidEnd) || (s.last_seg + 1) * 60;
  $("#r-title").textContent = fmtDate(R.stats?.start_unix_ms, s.mtime);
  $("#r-sub").textContent = `${s.dongle} / ${s.route}  ·  ${s.segments} segments${s.missing.length ? ` (${s.missing.length} missing)` : ""}`;
  $("#r-sub").title = s.path;
  if (!s.processed[R.source] && s.processed[R.source === "qlog" ? "rlog" : "qlog"]) R.source = R.source === "qlog" ? "rlog" : "qlog";
  $$("#src-seg button").forEach((b) => b.classList.toggle("on", b.dataset.src === R.source));
  renderChips(); renderCamTabs(); renderEvents(); renderInfo(); initMap(); drawTimeline(); clipUi();
  await loadSignals();
}

function renderChips() {
  const s = R.stats || {};
  const c = $("#r-chips"); c.innerHTML = "";
  const chip = (label, val, cls = "") => c.append(h("div", { class: "chip " + cls }, label, h("b", {}, val)));
  chip("Duration", fmtDur(s.duration_s));
  chip("Distance", fmtDist(s.distance_m));
  chip("Engaged", s.engaged_pct != null ? s.engaged_pct.toFixed(0) + "%" : "—", "green");
  chip("Engaged dist", fmtDist(s.engaged_distance_m), "green");
  chip("Disengages", s.disengagements ? String(s.disengagements.length) : "—", s.disengagements?.length ? "red" : "");
  chip("Max speed", fmtSpeed(s.max_speed_ms));
}

function renderInfo() {
  const s = R.stats || {}, dl = $("#info"); dl.innerHTML = "";
  const row = (k, v) => v != null && v !== "" && dl.append(h("dt", {}, k), h("dd", {}, String(v)));
  row("Car", s.car); row("Brand", s.brand); row("openpilot", s.version); row("Branch", s.branch); row("Commit", s.commit);
  row("Dongle ID", s.dongle_id); row("openpilot long", s.openpilot_long == null ? null : s.openpilot_long ? "yes" : "no");
  row("Moving time", fmtDur(s.moving_s)); row("Lane changes", s.lane_changes?.length);
  row("Max device temp", s.max_temp_c != null ? s.max_temp_c.toFixed(0) + " °C" : null);
  row("CAN database", s.dbc ? (s.dbc.join(", ") || "none") : null);
  row("Parsed from", s.source); row("Downloaded", fmtBytes(R.summary.bytes)); row("Folder", R.summary.path);
  const tot = R.summary.last_seg + 1, st = R.summary.stitched || {};
  const logs = ["qlog", "rlog"].filter((k) => R.summary.kinds[k]).map((k) => `${k} ${R.summary.kinds[k]}/${tot}`);
  const cams = Object.keys(CONFIG.cameras).filter((c) => (R.summary.have || R.summary.kinds)[c])
    .map((c) => st[c] ? `${c} ✓ stitched (${st[c]}/${tot})` : `${c} ${R.summary.kinds[c]}/${tot} segments`);
  row("Logs", logs.join("  ") || null); row("Video", cams.join("  ") || null);
  const pr = R.summary.pruned || {};
  if (Object.keys(pr).length) row("Segments deleted after stitching", Object.entries(pr).map(([k, n]) => `${k} ${n}`).join("  "));
  const routeJob = (url, label) => async () => {
    try {
      const j = await api.post(url);
      const list = j.jobs || [j]; let left = list.length;
      for (const x of list) watchJob(x, () => { if (--left === 0 && R.id) openRoute(R.id); });
    }
    catch (e) { alert(e.message); }
  };
  dl.append(h("dt", {}, "Process"), h("dd", {},
    h("button", { class: "btn sm ghost", title: "Parse logs (rlog if downloaded) and stitch every downloaded camera",
      onclick: routeJob(`/api/routes/${encodeURIComponent(R.id)}/postprocess`) }, "Parse + stitch all"), " ",
    h("button", { class: "btn sm ghost", title: "Delete camera segments that are already in a checked stitched video. Logs are kept.",
      onclick: async () => {
        if (!confirm("Delete the camera segment files that are already stitched into this drive's videos?\n\nLogs (rlog/qlog) and the stitched videos are kept. You won't be able to re-stitch these cameras from scratch.")) return;
        routeJob(`/api/routes/${encodeURIComponent(R.id)}/prune`)();
      } }, "Free up space")));
  dl.append(h("dt", {}, "Cache"), h("dd", {}, h("button", { class: "btn sm ghost", onclick: async () => {
    if (!confirm("Delete the parsed log data for this drive? It's rebuilt when you parse again. Downloaded files and stitched videos stay.")) return;
    await api.del(`/api/routes/${encodeURIComponent(R.id)}?what=cache`); R.id = null; route();
  } }, "Clear parsed data"), " ", h("button", { class: "btn sm ghost", onclick: async () => {
    if (!confirm("Delete this drive from this computer (not from the device or comma's servers)?\n\nLogs, stitched videos and everything else for it is removed. Syncing won't download it again; you can restore it under Device → Deleted drives.")) return;
    await api.del(`/api/routes/${encodeURIComponent(R.id)}?what=all`); location.hash = "#/";
  } }, "Delete local copy")));
  if (R.summary.clips?.length) {
    dl.append(h("dt", {}, "Clips"), h("dd", {}, ...R.summary.clips.map((c) => h("div", {}, h("a", { href: `/api/routes/${encodeURIComponent(R.id)}/clips/${c}`, download: c }, c)))));
  }
}

function eventItems() {
  const s = R.stats || {}, out = [];
  for (const d of s.disengagements || []) out.push({ t: d.t, kind: "dis", text: `Disengaged — ${d.cause}`, sub: d.alert });
  for (const a of s.alerts || []) out.push({ t: a.t, kind: "alr", text: a.text, sub: a.sub });
  for (const l of s.lane_changes || []) out.push({ t: l.t, kind: "lc", text: `Lane change ${l.dir || ""}` });
  for (const [a] of s.engaged_intervals || []) out.push({ t: a, kind: "eng", text: "Engaged" });
  return out.sort((a, b) => a.t - b.t);
}
const KCOL = { dis: "var(--red)", alr: "var(--amber)", lc: "var(--blue)", eng: "var(--accent)" };
function renderEvents() {
  const ul = $("#events"); ul.innerHTML = "";
  const items = eventItems();
  if (!items.length) ul.append(h("li", { class: "muted" }, R.stats ? "No events." : "Parse logs to see events."));
  for (const e of items) ul.append(h("li", { onclick: () => setTime(Math.max(0, e.t - 3), true) },
    h("span", { class: "t" }, fmtDur(e.t)), h("span", { class: "k", style: `background:${KCOL[e.kind]}` }),
    h("span", {}, e.text, e.sub ? h("div", { class: "sub" }, e.sub) : null)));
}

// ------------------------------------------------------------------ map
function initMap() {
  const gps = R.stats?.gps || [];
  $("#map-empty").classList.toggle("hidden", gps.length > 1);
  $("#map").classList.toggle("hidden", gps.length < 2);
  if (gps.length < 2 || !window.L) return;
  if (!R.map) {
    R.map = L.map("map", { zoomControl: true, attributionControl: true });
    L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 19, attribution: "© OpenStreetMap" }).addTo(R.map);
  }
  if (R.mapLayer) R.mapLayer.remove();
  R.mapLayer = L.layerGroup().addTo(R.map);
  let run = [], cur = null;
  const flush = () => run.length > 1 && L.polyline(run, { color: cur ? "#36d986" : "#a7b0bd", weight: 4, opacity: .9 }).addTo(R.mapLayer);
  for (const g of gps) {
    if (g[3] !== cur) { flush(); run = run.length ? [run[run.length - 1]] : []; cur = g[3]; }
    run.push([g[1], g[2]]);
  }
  flush();
  for (const d of R.stats.disengagements || []) {
    const p = gpsAt(d.t); if (p) L.circleMarker(p, { radius: 5, color: "#ff5f5a", fillOpacity: 1 }).bindTooltip(`Disengaged: ${d.cause}`).addTo(R.mapLayer).on("click", () => setTime(d.t - 3, true));
  }
  R.marker = L.marker([gps[0][1], gps[0][2]], { icon: L.divIcon({ className: "", html: '<div class="car-marker"></div>', iconSize: [14, 14] }) }).addTo(R.mapLayer);
  R.map.fitBounds(L.latLngBounds(gps.map((g) => [g[1], g[2]])), { padding: [16, 16] });
  setTimeout(() => R.map.invalidateSize(), 50);
}
function gpsAt(t) {
  const g = R.stats?.gps; if (!g || !g.length) return null;
  let lo = 0, hi = g.length - 1;
  if (t <= g[0][0]) return [g[0][1], g[0][2]];
  if (t >= g[hi][0]) return [g[hi][1], g[hi][2]];
  while (hi - lo > 1) { const m = (lo + hi) >> 1; if (g[m][0] <= t) lo = m; else hi = m; }
  const f = (t - g[lo][0]) / (g[hi][0] - g[lo][0] || 1);
  return [g[lo][1] + f * (g[hi][1] - g[lo][1]), g[lo][2] + f * (g[hi][2] - g[lo][2])];
}

// ------------------------------------------------------------------ cameras (multi-view, synced)
const hevcOk = (() => { const v = document.createElement("video"); return !!(v.canPlayType('video/mp4; codecs="hvc1.1.6.L93.B0"') || v.canPlayType('video/mp4; codecs="hev1.1.6.L93.B0"')); })();
const CAM_ORDER = ["fcamera", "ecamera", "dcamera", "qcamera"];
let camVis = ls.get("camVis", null);           // {camera: shown?}
R.tiles = new Map();                            // camera -> {meta, el, tile, gap}
R.main = null;                                  // camera whose clock drives everything
R.focus = null;

const camFiles = (c) => R.summary?.kinds[c] || 0;
const camVideos = (c) => (R.summary?.videos || []).filter((v) => v.camera === c);
const camAvailable = (c) => camFiles(c) > 0 || camVideos(c).length > 0;
function pickVideo(c) {
  const vids = camVideos(c);
  if (hevcOk) return vids.find((v) => v.codec === "hevc") || vids.find((v) => v.codec === "h264") || null;
  return vids.find((v) => v.codec === "h264") || null;
}
function visibleCams() {
  if (!camVis) {
    // first visit: full road if we have it, otherwise the low-res one, plus wide + driver
    camVis = {};
    const road = camAvailable("fcamera") ? "fcamera" : "qcamera";
    camVis[road] = true;
    for (const c of ["ecamera", "dcamera"]) if (camAvailable(c)) camVis[c] = true;
  }
  return CAM_ORDER.filter((c) => camVis[c] && camAvailable(c));
}

function renderCamTabs() {
  const box = $("#cam-tabs"); box.innerHTML = "";
  const vis = visibleCams();
  for (const c of CAM_ORDER) {
    const avail = camAvailable(c), on = vis.includes(c), ready = !!pickVideo(c);
    const st = ready ? "ready" : camFiles(c) ? `${camFiles(c)} seg` : "none";
    box.append(h("span", {
      class: "cam-toggle" + (on ? " on" : "") + (avail ? "" : " na"), role: "switch", "aria-checked": on ? "true" : "false",
      title: avail ? (ready ? "Stitched video ready" : `${camFiles(c)} segments downloaded — build to view`) : "Not downloaded — pull it from the Device tab",
      onclick: () => {
        if (!avail) return;
        camVis = { ...camVis, [c]: !on }; ls.set("camVis", camVis);
        if (R.focus === c && on) R.focus = null;
        renderCamTabs();
      },
    }, h("span", { class: "box" }), CONFIG.cameras[c], h("span", { class: "st" + (ready ? " ready" : "") }, st)));
  }
  $("#h264").checked = !hevcOk;
  const todo = vis.filter((c) => camFiles(c) && !pickVideo(c));
  $("#build-video").textContent = todo.length ? `Build ${todo.length} video${todo.length > 1 ? "s" : ""}` : "Rebuild";
  $("#build-video").disabled = !vis.some((c) => camFiles(c));
  buildTiles();
}

function buildTiles() {
  for (const t of R.tiles.values()) if (t.el) { t.el.pause(); t.el.removeAttribute("src"); t.el.load(); }
  R.tiles = new Map(); R.main = null; R.video = null; R.playing = false; $("#play").textContent = "▶";
  const box = $("#cams"); box.innerHTML = "";
  const vis = visibleCams();
  $("#video-empty").classList.toggle("hidden", vis.length > 0);
  box.className = `cams n${Math.min(vis.length, 4)}` + (R.focus && vis.length > 1 ? " focused" : "");
  for (const c of vis) {
    const meta = pickVideo(c);
    const tile = h("div", { class: "tile" + (R.focus === c ? " focus" : ""), "data-cam": c });
    const T = { cam: c, meta, el: null, tile, gap: null };
    if (meta) {
      const el = h("video", { playsinline: "", muted: "", preload: "auto" });
      el.muted = true;
      el.src = `/api/routes/${encodeURIComponent(R.id)}/video/${meta.file}`;
      el.playbackRate = +$("#rate").value;
      el.addEventListener("loadedmetadata", () => { const vt = coverage(R.t, meta); el.currentTime = vt ?? 0; syncFollowers(R.t, true); }, { once: true });
      el.addEventListener("error", () => {
        tile.append(h("div", { class: "msg" }, meta.codec === "hevc" ? "This browser can't play HEVC." : "Video failed to load.",
          meta.codec === "hevc" ? h("span", {}, "Tick H.264 and press Rebuild.") : null));
      });
      T.el = el; tile.append(el);
      if (OV_CAMS.has(c)) {
        T.ov = h("canvas", { class: "ov-canvas" + (ovOn() ? "" : " hidden") }); tile.append(T.ov);
        el.addEventListener("loadedmetadata", () => overlayDraw(true));
      }
      T.gap = h("div", { class: "msg gap hidden" }, "No footage at this point");
      tile.append(T.gap);
      if (!R.main) {
        R.main = c; R.video = meta;
        el.addEventListener("play", () => { R.playing = true; $("#play").textContent = "❚❚"; tick(); });
        el.addEventListener("pause", () => { R.playing = false; $("#play").textContent = "▶"; syncFollowers(R.t, false); });
        el.addEventListener("seeked", () => { if (!R.playing) setTime(videoToRoute(el.currentTime), false); });
      }
    } else {
      const n = camFiles(c);
      const hevcOnly = camVideos(c).length > 0;
      tile.append(h("div", { class: "msg" },
        hevcOnly ? "Stitched as HEVC, which this browser can't play. Build an H.264 copy:" :
          n ? `${n} segments downloaded, not stitched yet.` : "Not downloaded.",
        n || hevcOnly ? h("button", { class: "btn sm", onclick: (e) => { e.stopPropagation(); $("#h264").checked = hevcOnly || $("#h264").checked; buildVideo([c]); } }, hevcOnly ? "Build H.264" : "Build") : null));
    }
    tile.append(h("span", { class: "lbl" + (R.main === c ? " main" : "") }, CONFIG.cameras[c]));
    tile.addEventListener("click", () => {
      if (vis.length < 2) return;
      R.focus = R.focus === c ? null : c;
      box.classList.toggle("focused", !!R.focus);
      for (const x of box.children) x.classList.toggle("focus", x.dataset.cam === R.focus);
    });
    box.append(tile);
    R.tiles.set(c, T);
  }
  clipUi();
  OV.win = null; OV.key = null; overlayDraw(true);
  audioSetup();
}

// ------------------------------------------------------------------ cabin audio
// openpilot records the microphone into the low-res road video only. Its audio plays from that
// video, kept in step with the main clock like the other cameras: the low-res tile when it's shown,
// otherwise a hidden player.
let soundOn = ls.get("sound", false);
function audioSetup() {
  if (R.aud) { R.aud.el.pause(); R.aud.el.removeAttribute("src"); R.aud.el.load(); R.aud.el.remove(); R.aud = null; }
  const q = pickVideo("qcamera"), btn = $("#sound");
  const has = !!q?.audio;
  btn.classList.toggle("hidden", !has);
  btn.textContent = soundOn ? "🔊" : "🔇";
  for (const T of R.tiles.values()) if (T.el) T.el.muted = true;
  if (!has || !soundOn) return;
  const tileQ = R.tiles.get("qcamera");
  if (tileQ?.el) { tileQ.el.muted = false; return; }
  const el = h("video", { preload: "auto", playsinline: "" });
  el.style.display = "none";
  el.src = `/api/routes/${encodeURIComponent(R.id)}/video/${q.file}`;
  el.playbackRate = +$("#rate").value;
  document.body.append(el);
  R.aud = { el, meta: q };
  el.addEventListener("loadedmetadata", () => syncFollowers(R.t, true), { once: true });
}

// Route time -> position in a stitched video. coverage() returns null inside gaps;
// routeToVideo() snaps forward to the next covered segment (used for the main clock).
// The stitched video's segment table, corrected with each segment's real first-frame time from
// the logs (server: video_sync). Without it a segment is assumed to start exactly on the log
// minute, which puts the video ~1 s ahead of the data.
const segCache = new Map();
function segsOf(meta) {
  if (!meta?.segments) return null;
  const fix = R.summary?.video_sync?.[R.source]?.[meta.camera];
  if (!fix || !Object.keys(fix).length) return meta.segments;
  const key = R.id + "|" + R.source + "|" + meta.file;
  if (segCache.has(key)) return segCache.get(key);
  const fps = meta.fps || 20, out = [];
  let vstart = meta.segments[0]?.video_start || 0, shift = null;
  for (const sg of meta.segments) {
    const f = fix[sg.seg] || fix[String(sg.seg)];
    if (f && shift == null) shift = f.start - sg.route_start;
    const route_start = f ? f.start : sg.route_start + (shift ?? 0);
    let duration = f ? f.frames / fps : sg.duration;
    if (meta.duration) duration = Math.min(duration, Math.max(0, meta.duration - vstart));
    out.push({ ...sg, route_start, video_start: vstart, duration });
    vstart += f ? f.frames / fps : sg.duration;
    if (f) shift = f.start - sg.route_start;
  }
  segCache.set(key, out);
  return out;
}
function coverage(t, meta = R.video) {
  const segs = segsOf(meta); if (!segs) return null;
  for (const s of segs) if (t >= s.route_start && t < s.route_start + Math.max(s.duration, 0.001)) return s.video_start + (t - s.route_start);
  return null;
}
function routeToVideo(t, meta = R.video) {
  const segs = segsOf(meta); if (!segs) return null;
  const vt = coverage(t, meta); if (vt != null) return vt;
  const next = segs.find((s) => s.route_start > t);
  return next ? next.video_start : null;
}
function videoToRoute(vt, meta = R.video) {
  const segs = segsOf(meta); if (!segs) return vt;
  let s = segs[0];
  for (const x of segs) if (x.video_start <= vt) s = x;
  return s.route_start + (vt - s.video_start);
}
const mainEl = () => R.tiles.get(R.main)?.el || null;

// Keep every other camera locked to the main one: hard-seek on big drift,
// nudge playback rate on small drift, pause + show a notice where a camera has no footage.
function syncFollowers(t, hard) {
  const rate = +$("#rate").value;
  for (const T of [...R.tiles.values(), ...(R.aud ? [{ ...R.aud, cam: "audio" }] : [])]) {
    if (!T.el) continue;
    const vt = coverage(t, T.meta);
    T.gap?.classList.toggle("hidden", vt != null);
    if (T.cam === R.main) continue;
    if (vt == null) { if (!T.el.paused) T.el.pause(); continue; }
    if (T.el.readyState < 1) continue;
    const drift = T.el.currentTime - vt;
    if (hard || Math.abs(drift) > 0.35) { T.el.currentTime = vt; T.el.playbackRate = rate; }
    else if (R.playing) T.el.playbackRate = rate * (drift > 0.04 ? 0.94 : drift < -0.04 ? 1.06 : 1);
    if (R.playing && T.el.paused) T.el.play().catch(() => {});
    if (!R.playing && !T.el.paused) { T.el.pause(); T.el.currentTime = vt; }
  }
}
function togglePlay() {
  const m = mainEl(); if (!m) return;
  if (m.paused) m.play().catch(() => {}); else { m.pause(); for (const T of R.tiles.values()) T.el?.pause(); R.aud?.el.pause(); }
}
let lastSync = 0;
function tick() {
  if (!R.playing) return;
  const t = videoToRoute(mainEl().currentTime);
  setTime(t, false);
  const now = performance.now();
  if (now - lastSync > 200) { lastSync = now; syncFollowers(t, false); }
  requestAnimationFrame(tick);
}
async function buildVideo(cams) {
  const vis = visibleCams();
  if (!Array.isArray(cams)) {
    const todo = vis.filter((c) => camFiles(c) && !pickVideo(c));
    cams = todo.length ? todo : vis.filter((c) => camFiles(c));
  }
  const h264 = $("#h264").checked;
  let pending = cams.length;
  for (const c of cams) {
    try {
      const job = await api.post(`/api/routes/${encodeURIComponent(R.id)}/video`, { camera: c, h264: h264 && c !== "qcamera" });
      watchJob(job, () => { if (--pending === 0 && R.id) openRoute(R.id); });
    } catch (e) { alert(e.message); }
  }
}

// ------------------------------------------------------------------ vehicle tab (decoded CAN)
let vehTimer = null, vehPrev = {};
function vehRefresh(now) {
  if ($("#tab-vehicle").classList.contains("hidden") || !R.id) return;
  clearTimeout(vehTimer);
  vehTimer = setTimeout(async () => {
    const box = $("#veh-table");
    let r;
    try { r = await api.get(`/api/routes/${encodeURIComponent(R.id)}/values?source=${R.source}&prefix=/can/&t=${R.t}`); }
    catch { box.innerHTML = ""; $("#veh-note").textContent = "Parse this drive's logs first."; return; }
    const raw = $("#veh-raw").checked, q = $("#veh-filter").value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const groups = new Map();
    let n = 0;
    for (const [path, v] of Object.entries(r.values)) {
      const [, , bus, msg, sig] = path.split("/");
      if (!raw && msg.startsWith("0x")) continue;
      const m = R.signals.get(path) || {};
      const hay = (path + " " + (m.desc || "") + " " + (m.module || "")).toLowerCase();
      if (q.length && !q.every((w) => hay.includes(w))) continue;
      const k = msg + "\u0000" + bus;
      if (!groups.has(k)) groups.set(k, []);
      groups.get(k).push([path, sig, v]); n++;
    }
    const total = Object.keys(r.values).length;
    $("#veh-note").textContent = total ? `${n} of ${total} CAN signals at ${fmtDur(R.t)} · click one to plot it · amber = changed`
      : "No decoded CAN in this drive. Pick a CAN database on the Device tab, then clear cache and re-parse.";
    const scroll = box.scrollTop; box.innerHTML = "";
    for (const [k, rows] of [...groups.entries()].sort((a, b) => a[0].localeCompare(b[0]))) {
      const [msg, bus] = k.split("\u0000");
      const anyMeta = R.signals.get(rows[0]?.[0]) || {};
      box.append(h("div", { class: "veh-msg" }, msg, anyMeta.module ? h("span", { class: "mod" }, anyMeta.module) : null, h("span", { class: "bus", title: busLabel(bus) }, "bus " + bus + (busLabel(bus) ? " · " + busLabel(bus) : ""))));
      for (const [path, sig, v] of rows.sort((a, b) => a[1].localeCompare(b[1]))) {
        const meta = R.signals.get(path) || {};
        const txt = typeof v === "number" ? fmtNum(v) + (meta.unit ? " " + meta.unit : "") : String(v);
        box.append(h("div", { class: "veh-row", title: path + (meta.desc ? "\n" + meta.desc : ""), onclick: () => addSeries(path) },
          h("span", { class: "n" }, meta.desc ? [h("span", {}, meta.desc), h("span", { class: "code" }, sig)] : sig), h("span", { class: "v" + (vehPrev[path] !== undefined && vehPrev[path] !== v ? " chg" : "") }, txt)));
      }
    }
    box.scrollTop = scroll;
    vehPrev = r.values;
  }, now ? 0 : (R.playing ? 400 : 120));
}

// ------------------------------------------------------------------ time cursor
function setTime(t, seekVideo) {
  t = Math.max(0, Math.min(R.duration || t, t));
  R.t = t;
  if (seekVideo) {
    const m = mainEl(), vt = routeToVideo(t);
    if (m && vt != null) m.currentTime = vt;
    syncFollowers(t, true);
  } else if (!R.playing) syncFollowers(t, false);
  $("#clock").textContent = `${fmtDur(t)} / ${fmtDur(R.duration)}`;
  if (R.marker) { const p = gpsAt(t); if (p) R.marker.setLatLng(p); }
  drawTimeline();
  for (const p of R.panels) p.cursor?.(t);
  hud(t);
  vehRefresh(false);
  radarDraw();
  overlayDraw();
}
function hud(t) {
  const s = R.stats || {}, el = $("#hud"); el.innerHTML = "";
  const eng = (s.engaged_intervals || []).some(([a, b]) => t >= a && t <= b);
  if (s.engaged_intervals) el.append(h("span", { class: eng ? "on" : "" }, eng ? "ENGAGED" : "not engaged"));
  const sp = sampleAt("/carState/vEgo", t);
  if (sp != null) el.append(h("span", {}, fmtSpeed(sp)));
  const a = (s.alerts || []).filter((x) => x.t <= t && x.t > t - 4).pop();
  if (a) el.append(h("span", { class: "alert" }, a.text));
}
function sampleAt(path, t) {
  const d = R.data.get(path); if (!d || !d.t.length) return null;
  let lo = 0, hi = d.t.length - 1;
  if (t < d.t[0]) return null;
  while (hi - lo > 1) { const m = (lo + hi) >> 1; if (d.t[m] <= t) lo = m; else hi = m; }
  const v = d.t[hi] <= t ? d.v[hi] : d.v[lo];
  return Number.isNaN(v) ? null : v;
}


// ------------------------------------------------------------------ openpilot overlay on the road cameras
// Draws openpilot's lane lines, road edges, planned path and lead the same way the device's UI does
// (selfdrive/ui/onroad/model_renderer.py): model points are in the calibrated frame
// (x forward, y right, z down), projected with K · view_from_device · R(rpyCalib).
// Each camera frame is matched to the model output computed from it (modelV2.timestampEof).
const OV_CAMS = new Set(["fcamera", "qcamera", "ecamera"]);
const OV = { win: null, loading: null, key: null, src: null };
const ovOn = () => ls.get("overlay", false) === true;
// camera configs (openpilot common/transformations/camera.py). Picked by the video's aspect ratio:
// AR0231/OX03C10 = 1928x1208, OS04C10 (comma four) = 1344x760.
const OV_CFG = {
  arox: { road: { w: 1928, h: 1208, f: 2648 }, wide: { w: 1928, h: 1208, f: 567 } },
  os: { road: { w: 1344, h: 760, f: 1522 * 3 / 4 }, wide: { w: 1344, h: 760, f: 567 / 4 * 3 } },
};
const OV_K = Array.from({ length: 17 }, (_, i) => i * 2);
function ovPaths() {
  const ps = ["/modelV2/timestampEof", "/radarState/leadOne/dRel", "/radarState/leadOne/yRel", "/radarState/leadOne/status"];
  for (const svc of ["liveCalibration", "extrinsicsCalibration"]) {
    for (let i = 0; i < 3; i++) ps.push(`/${svc}/rpyCalib/${i}`, `/${svc}/wideFromDeviceEuler/${i}`);
    ps.push(`/${svc}/height/0`, `/${svc}/calStatus`);
  }
  for (let i = 0; i < 4; i++) { ps.push(`/modelV2/laneLineProbs/${i}`); for (const k of OV_K) ps.push(`/modelV2/laneLines/${i}/y/${k}`, `/modelV2/laneLines/${i}/z/${k}`); }
  for (let i = 0; i < 2; i++) { ps.push(`/modelV2/roadEdgeStds/${i}`); for (const k of OV_K) ps.push(`/modelV2/roadEdges/${i}/y/${k}`, `/modelV2/roadEdges/${i}/z/${k}`); }
  for (const k of OV_K) ps.push(`/modelV2/laneLines/0/x/${k}`, `/modelV2/position/x/${k}`, `/modelV2/position/y/${k}`, `/modelV2/position/z/${k}`);
  return ps;
}
async function ovFetch(t) {
  const src = R.summary?.processed?.rlog ? "rlog" : R.source;
  if (!OV.t0ns || OV.src !== R.id + src) {
    try { OV.t0ns = (await api.get(`/api/routes/${encodeURIComponent(R.id)}/signals?source=${src}`)).t0_ns; } catch { OV.t0ns = null; }
    OV.src = R.id + src;
  }
  const t0 = Math.max(0, t - 3), t1 = t + 12;
  const job = (OV.loading = api.post(`/api/routes/${encodeURIComponent(R.id)}/window`, { source: src, t0, t1, paths: ovPaths() }));
  try {
    const r = await job;
    if (OV.loading !== job) return;
    OV.win = { t0: r.t0, t1: r.t1, sig: r.signals, id: R.id };
  } catch { OV.win = null; }
  if (OV.loading === job) OV.loading = null;
  overlayDraw(true);
}
function ovIdx(d, t) {   // index of the last sample at or before t
  if (!d || !d.t.length || t < d.t[0]) return -1;
  let lo = 0, hi = d.t.length - 1;
  while (hi - lo > 1) { const m = (lo + hi) >> 1; if (d.t[m] <= t) lo = m; else hi = m; }
  return d.t[hi] <= t ? hi : lo;
}
const ovVal = (p, t) => { const d = OV.win?.sig[p]; const i = ovIdx(d, t); return i < 0 ? null : d.v[i]; };
function ovFirst(...ps) { for (const p of ps) if (OV.win?.sig[p]) return p; return null; }
function rotEuler(r, p, y) {   // Rz(yaw) @ Ry(pitch) @ Rx(roll)
  const cx = Math.cos(r), sx = Math.sin(r), cy = Math.cos(p), sy = Math.sin(p), cz = Math.cos(y), sz = Math.sin(y);
  return [[cz * cy, cz * sy * sx - sz * cx, cz * sy * cx + sz * sx],
          [sz * cy, sz * sy * sx + cz * cx, sz * sy * cx - cz * sx],
          [-sy, cy * sx, cy * cx]];
}
const mm3 = (A, B) => A.map((r) => [0, 1, 2].map((j) => r[0] * B[0][j] + r[1] * B[1][j] + r[2] * B[2][j]));
function overlayDraw(force) {
  const on = ovOn();
  for (const T of R.tiles?.values() || []) T.ov?.classList.toggle("hidden", !on);
  if (!on || !R.id) return;
  const tiles = [...R.tiles.values()].filter((T) => T.ov && T.el && T.el.videoWidth);
  if (!tiles.length) return;
  const t = R.t || 0;
  if (!OV.win || OV.win.id !== R.id || t < OV.win.t0 + 0.3 || t > OV.win.t1 - 2) { if (!OV.loading) ovFetch(t); if (!OV.win || OV.win.id !== R.id) { for (const T of tiles) ovClear(T); return; } }
  // the model output computed from the frame on screen: latest whose frame was captured at or before t
  const eof = OV.win.sig["/modelV2/timestampEof"];
  let mt = null;
  if (eof && OV.t0ns != null) {
    let best = -1;
    for (let i = 0; i < eof.t.length; i++) { const ft = (eof.v[i] - OV.t0ns) / 1e9; if (ft <= t + 0.001) best = i; else break; }
    if (best >= 0 && t - (eof.v[best] - OV.t0ns) / 1e9 < 0.3) mt = eof.t[best];
  } else {
    const d = OV.win.sig["/modelV2/laneLines/0/x/32"]; const i = ovIdx(d, t + 0.05);
    if (i >= 0 && t + 0.05 - d.t[i] < 0.3) mt = d.t[i];
  }
  const cal = ovFirst("/liveCalibration/rpyCalib/0", "/extrinsicsCalibration/rpyCalib/0");
  const svc = cal ? cal.split("/")[1] : null;
  for (const T of tiles) {
    if (mt == null || !svc || T.gap && !T.gap.classList.contains("hidden")) { ovClear(T); continue; }
    ovDrawTile(T, mt, t, svc);
  }
}
function ovClear(T) { const c = T.ov; if (!c) return; c.getContext("2d").clearRect(0, 0, c.width, c.height); }
function ovDrawTile(T, mt, t, svc) {
  const c = T.ov, el = T.el, dpr = window.devicePixelRatio || 1;
  const W = T.tile.clientWidth, H = T.tile.clientHeight;
  if (c.width !== Math.round(W * dpr) || c.height !== Math.round(H * dpr)) { c.width = Math.round(W * dpr); c.height = Math.round(H * dpr); }
  const g = c.getContext("2d"); g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, W, H);
  // where the video sits inside the tile (object-fit: contain)
  const vw = el.videoWidth, vh = el.videoHeight, s = Math.min(W / vw, H / vh), ox = (W - vw * s) / 2, oy = (H - vh * s) / 2;
  const wide = T.cam === "ecamera";
  const cfg = OV_CFG[Math.abs(vw / vh - 1344 / 760) < Math.abs(vw / vh - 1928 / 1208) ? "os" : "arox"][wide ? "wide" : "road"];
  const fx = cfg.f * vw / cfg.w, fy = cfg.f * vh / cfg.h, cx = vw / 2, cy = vh / 2;
  const at = (p) => ovVal(p, mt);
  const rpy = [0, 1, 2].map((i) => ovVal(`/${svc}/rpyCalib/${i}`, mt));
  if (rpy.some((x) => x == null)) return;
  const VFD = [[0, 1, 0], [0, 0, 1], [1, 0, 0]];   // view_from_device
  let R3 = mm3(VFD, rotEuler(...rpy));
  if (wide) {
    const w = [0, 1, 2].map((i) => ovVal(`/${svc}/wideFromDeviceEuler/${i}`, mt));
    if (w.some((x) => x == null)) return;
    R3 = mm3(VFD, mm3(rotEuler(...w), rotEuler(...rpy)));
  }
  const height = ovVal(`/${svc}/height/0`, mt) ?? 1.22;
  const proj = (x, y, z) => {
    const X = R3[0][0] * x + R3[0][1] * y + R3[0][2] * z, Y = R3[1][0] * x + R3[1][1] * y + R3[1][2] * z, Z = R3[2][0] * x + R3[2][1] * y + R3[2][2] * z;
    if (Z < 1e-3) return null;
    return [ox + s * (fx * X / Z + cx), oy + s * (fy * Y / Z + cy)];
  };
  const xs = OV_K.map((k) => at(`/modelV2/laneLines/0/x/${k}`));
  const px = OV_K.map((k) => at(`/modelV2/position/x/${k}`));
  if (xs.some((v) => v == null) || px.some((v) => v == null)) return;
  const hasZ = at("/modelV2/laneLines/1/z/0") != null;
  const line = (base, xArr, zDefault) => OV_K.map((k, i) => [xArr[i], at(`${base}/y/${k}`), hasZ ? at(`${base}/z/${k}`) ?? zDefault : zDefault]);
  // like the device UI: draw out to the end of the planned path, 10-100 m
  let maxD = Math.max(10, Math.min(100, px[px.length - 1]));
  const lanes = [0, 1, 2, 3].map((i) => ({ pts: line(`/modelV2/laneLines/${i}`, xs, height), p: at(`/modelV2/laneLineProbs/${i}`) ?? 0 }));
  const edges = [0, 1].map((i) => ({ pts: line(`/modelV2/roadEdges/${i}`, xs, height), sd: at(`/modelV2/roadEdgeStds/${i}`) ?? 1 }));
  const path = line("/modelV2/position", px, 0);
  const poly = (pts, half, zOff, dmax, noInvert) => {
    const L = [], Rr = [];
    let prev = null;
    for (let i = 0; i < pts.length; i++) {
      let [x, y, z] = pts[i];
      if (x == null || y == null || z == null) continue;
      if (x > dmax) {
        if (!prev) break;
        const f = (dmax - prev[0]) / (x - prev[0]);
        x = dmax; y = prev[1] + (y - prev[1]) * f; z = prev[2] + (z - prev[2]) * f;
      }
      if (x >= 0) {
        const a = proj(x, y - half, z + zOff), b = proj(x, y + half, z + zOff);
        if (a && b) {
          if (noInvert && L.length && a[1] > L[L.length - 1][1]) break;   // path going back up the screen on hills
          L.push(a); Rr.push(b);
        }
      }
      if (x >= dmax) break;
      prev = [x, y, z];
    }
    return L.length > 1 ? L.concat(Rr.reverse()) : null;
  };
  const fill = (pts, style) => { if (!pts) return; g.beginPath(); g.moveTo(pts[0][0], pts[0][1]); for (const q of pts.slice(1)) g.lineTo(q[0], q[1]); g.closePath(); g.fillStyle = style; g.fill(); };
  g.save(); g.beginPath(); g.rect(ox, oy, vw * s, vh * s); g.clip();
  for (const l of lanes) fill(poly(l.pts, 0.025 * Math.max(l.p, 0.3) * 2, 0, maxD), `rgba(255,255,255,${Math.min(Math.max(l.p, 0), 0.7)})`);
  for (const e of edges) fill(poly(e.pts, 0.025 * 2, 0, maxD), `rgba(255,0,0,${Math.min(Math.max(1 - e.sd, 0), 1)})`);
  // path: stops short of the lead like the device UI
  const ls1 = at("/radarState/leadOne/status"), ld = at("/radarState/leadOne/dRel"), ly = at("/radarState/leadOne/yRel");
  let pathMax = maxD;
  if (ls1 && ld != null) { const d2 = ld * 2; pathMax = Math.max(0, Math.min(maxD, d2 - Math.min(d2 * 0.35, 10))); }
  const pp = poly(path, 0.9, height, pathMax, true);
  if (pp) {
    const ys = pp.map((q) => q[1]), top = Math.min(...ys), bot = Math.max(...ys);
    const gr = g.createLinearGradient(0, bot, 0, top);
    gr.addColorStop(0, "rgba(13,248,122,0.40)"); gr.addColorStop(0.5, "rgba(114,255,92,0.35)"); gr.addColorStop(1, "rgba(114,255,92,0)");
    fill(pp, gr);
  }
  // lead chevron (openpilot's radarState lead), on the road at the lead's distance
  if (ls1 && ld != null && ly != null) {
    let zi = 0; for (let i = 0; i < px.length; i++) if (px[i] <= ld) zi = i;
    const pz = (path[zi] && path[zi][2]) || 0;
    const q = proj(ld, -ly, pz + height);
    if (q) {
      const sz = Math.max(15, Math.min(30, (25 * 30) / (ld / 3 + 30))) * 2.35 * s * (vw / cfg.w);
      const x = q[0], y = q[1];
      g.beginPath(); g.moveTo(x + sz * 1.25 + sz / 5, y + sz + sz / 10); g.lineTo(x, y - sz / 10); g.lineTo(x - sz * 1.25 - sz / 5, y + sz + sz / 10); g.closePath(); g.fillStyle = "rgba(218,202,37,1)"; g.fill();
      g.beginPath(); g.moveTo(x + sz * 1.25, y + sz); g.lineTo(x, y); g.lineTo(x - sz * 1.25, y + sz); g.closePath();
      const va = Math.min(1, (ld < 40 ? 1 - ld / 40 : 0) + Math.max(0, -(ovVal("/radarState/leadOne/vRel", mt) ?? 0) / 10));
      g.fillStyle = `rgba(201,34,49,${va})`; g.fill();
    }
  }
  g.restore();
  if (!hasZ) { g.fillStyle = "rgba(0,0,0,.55)"; g.font = "11px system-ui"; g.fillText("flat-road overlay: re-parse this drive for hills", ox + 8, oy + 16); }
}

// ------------------------------------------------------------------ radar view
// Bird's-eye view of what we think the Sonata LF radar sends on bus 1 (hyundai_lf_mando_radar.bus1.dbc):
// 0x500-0x507 tracked objects (0x500 is slot 0, not a header), 0x508-0x52C raw detections, each LONG_DIST / LAT_POS / REL_SPEED.
// Only a short window around the playhead is fetched, so long drives stay light.
const RD = { win: null, loading: null, key: null, hits: [], W: 0, H: 0 };
const RD_TRACK_RE = /^\/can\/(\d+)\/RADAR_TRACK_([0-9A-Fa-f]+)\/(LONG_DIST|LAT_POS|REL_SPEED|STATE|FLAGS_B4|COUNTER)$/;
const RD_DET_RE = /^\/can\/(\d+)\/RADAR_DET_([0-9A-Fa-f]+)\/(LONG_DIST|LAT_POS|REL_SPEED)$/;
const RD_REF = {
  scc: { d: "/can/0/SCC11/ACC_ObjDist", y: "/can/0/SCC11/ACC_ObjLatPos", v: "/can/0/SCC11/ACC_ObjRelSpd", s: "/can/0/SCC11/ACC_ObjStatus" },
  op: { d: "/radarState/leadOne/dRel", y: "/radarState/leadOne/yRel", v: "/radarState/leadOne/vRel", s: "/radarState/leadOne/status" },
};
// Radar is only fully in rlogs (qlogs keep a small fraction of CAN), so the radar view reads the rlog
// whenever the drive has one, whatever source the plots use.
const rdSource = () => (R.summary?.processed?.rlog ? "rlog" : R.source);
const rdHas = (p) => (RD.sigSet ? RD.sigSet.has(p) : R.signals.has(p));
async function radarEnsureSignals() {
  const src = rdSource();
  if (RD.sigKey === R.id + src) return;
  RD.sigKey = R.id + src; RD.sigSet = null; RD.slots = null; RD.win = null;
  if (src === R.source) { setTimeout(() => radarDraw(true), 0); return; }
  try {
    const { signals } = await api.get(`/api/routes/${encodeURIComponent(R.id)}/signals?source=${src}`);
    RD.sigSet = new Set(signals.map((x) => x.path));
  } catch { RD.sigSet = null; }
  RD.slots = null; radarDraw(true);
}
function radarSlots() {
  if (RD.key === R.id + rdSource() + (RD.sigSet ? "s" : "") && RD.slots) return RD.slots;
  const slots = new Map();
  for (const p of (RD.sigSet || R.signals.keys())) {
    const m = p.match(RD_TRACK_RE) || p.match(RD_DET_RE);
    if (!m) continue;
    const kind = p.includes("RADAR_TRACK_") ? "track" : "det";
    const id = m[2].toUpperCase();
    const s = slots.get(id) || { id, kind, bus: m[1], p: {} };
    s.p[m[3]] = p; slots.set(id, s);
  }
  RD.slots = [...slots.values()].filter((s) => s.p.LONG_DIST).sort((a, b) => parseInt(a.id, 16) - parseInt(b.id, 16));
  RD.key = R.id + rdSource() + (RD.sigSet ? "s" : ""); RD.win = null;
  return RD.slots;
}
// openpilot model geometry (kept by the parser at every other one of its 33 points)
const RD_K = Array.from({ length: 17 }, (_, i) => i * 2);
const RADAR_TO_CAMERA = 1.52;     // openpilot: the camera sits ~1.5 m behind the radar
function radarModelPaths() {
  const ps = [];
  for (let i = 0; i < 4; i++) { for (const k of RD_K) ps.push(`/modelV2/laneLines/${i}/y/${k}`); ps.push(`/modelV2/laneLineProbs/${i}`); }
  for (let i = 0; i < 2; i++) for (const k of RD_K) ps.push(`/modelV2/roadEdges/${i}/y/${k}`);
  for (const k of RD_K) ps.push(`/modelV2/laneLines/0/x/${k}`, `/modelV2/position/x/${k}`, `/modelV2/position/y/${k}`);
  return ps.filter(rdHas);
}
function radarPaths() {
  const ps = [...radarModelPaths()];
  for (const s of radarSlots()) ps.push(...Object.values(s.p));
  for (const ref of Object.values(RD_REF)) for (const p of Object.values(ref)) if (rdHas(p)) ps.push(p);
  if (rdHas("/carState/vEgo")) ps.push("/carState/vEgo");
  return ps;
}
async function radarFetch(t) {
  const paths = radarPaths();
  if (!paths.length) return;
  const t0 = Math.max(0, t - 4), t1 = t + 14;
  const job = (RD.loading = api.post(`/api/routes/${encodeURIComponent(R.id)}/window`, { source: rdSource(), t0, t1, paths }));
  try {
    const r = await job;
    if (RD.loading !== job) return;
    RD.win = { t0: r.t0, t1: r.t1, sig: r.signals };
  } catch (e) { $("#radar-note").textContent = e.message; }
  if (RD.loading === job) RD.loading = null;
  radarDraw();
}
function rdSampleT(path, t) {   // time of the sample rdAt would use (null if none)
  const d = RD.win?.sig[path]; if (!d || !d.t.length || t < d.t[0]) return null;
  let lo = 0, hi = d.t.length - 1;
  while (hi - lo > 1) { const m = (lo + hi) >> 1; if (d.t[m] <= t) lo = m; else hi = m; }
  return d.t[hi] <= t ? d.t[hi] : d.t[lo];
}
// The radar's frame counter changes every frame (20 Hz), so its newest sample says whether radar data
// exists at t. Without it, parts of a drive with no rlog would show the last positions frozen in place.
function radarLive(t) {
  const hb = radarSlots().find((s) => s.kind === "track" && s.p.COUNTER)?.p.COUNTER;
  if (!hb) return true;
  const st = rdSampleT(hb, t);
  return st != null && t - st < 0.6;
}
const modelLive = (t) => { const st = rdSampleT("/modelV2/laneLineProbs/1", t); return st != null && t - st < 0.6; };
function rdAt(path, t) {   // value held from the last sample at or before t
  const d = RD.win?.sig[path]; if (!d || !d.t.length || t < d.t[0]) return null;
  let lo = 0, hi = d.t.length - 1;
  while (hi - lo > 1) { const m = (lo + hi) >> 1; if (d.t[m] <= t) lo = m; else hi = m; }
  return d.t[hi] <= t ? d.v[hi] : d.v[lo];
}
async function radarShow() {
  await radarEnsureSignals();
  const slots = radarSlots();
  const note = $("#radar-note");
  if (!slots.length) {
    note.textContent = "No radar signals in this drive. They come from bus 1 with the hyundai_lf_mando_radar.bus1.dbc file applied to this car, and need the rlog (qlogs carry almost no CAN).";
  } else note.textContent = (rdSource() === "rlog" ? "Radar from the rlog. " : "Radar from the qlog: only a few frames are kept, so it updates rarely. Parse the rlog for smooth radar. ")
    + (rdHas("/modelV2/laneLines/1/y/0") ? "" : "Lane lines appear after this drive is re-parsed (opdash now keeps openpilot's lane geometry). ")
    + `${slots.filter((s) => s.kind === "track").length} track slots, ${slots.filter((s) => s.kind === "det").length} detection slots. Labels with ? are still guesses.`;
  radarDraw(true);
}
function radarDraw(force) {
  const tab = $("#tab-radar");
  if (!tab || tab.classList.contains("hidden") || !R.signals) return;
  if (RD.sigKey !== R.id + rdSource()) { radarEnsureSignals(); return; }
  const t = R.t || 0;
  if (!RD.win || t < RD.win.t0 + 0.5 || t > RD.win.t1 - 2) { if (!RD.loading) radarFetch(t); if (!RD.win) return; }
  const cv = $("#radar"), wrap = cv.parentElement;
  const dpr = window.devicePixelRatio || 1, W = wrap.clientWidth, H = Math.max(320, Math.min(620, Math.round(W * 1.25)));
  if (cv.width !== W * dpr || cv.height !== H * dpr) { cv.width = W * dpr; cv.height = H * dpr; cv.style.height = H + "px"; }
  const g = cv.getContext("2d"); g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, W, H);
  const range = +$("#rd-range").value, flip = $("#rd-flip").checked ? -1 : 1;
  // Sideways is normally zoomed (±15 m across the width) so lanes are readable, which makes curves look
  // several times sharper than they are. "True scale" uses the same metres per pixel both ways.
  const fwdPx = (H - 28 - 10) / range, trueScale = $("#rd-true").checked;
  const latSpan = trueScale ? (W / 2 - 8) / fwdPx : 15, stretch = ((W / 2 - 8) / latSpan) / fwdPx;
  // Drawn with + to the left (openpilot's convention). The LF radar's LAT_POS and SCC11's ACC_ObjLatPos are
  // + to the RIGHT (checked against openpilot's lane lines on 13 bends), so they're negated; Flip undoes that.
  const padB = 28, Xop = (y) => W / 2 - (y / latSpan) * (W / 2 - 8), X = (y) => Xop(-flip * y), Y = (d) => H - padB - (d / range) * (H - padB - 10);
  const css = getComputedStyle(document.body), col = (n, f) => css.getPropertyValue(n).trim() || f;
  const line = col("--line-2", "#333"), muted = col("--muted", "#888");
  // grid
  g.font = "11px ui-monospace, monospace"; g.textBaseline = "middle";
  const step = range <= 50 ? 10 : range <= 100 ? 20 : 50;
  for (let d = 0; d <= range; d += step) {
    g.strokeStyle = line; g.lineWidth = 1; g.beginPath(); g.moveTo(0, Y(d)); g.lineTo(W, Y(d)); g.stroke();
    g.fillStyle = muted; g.fillText(`${d} m`, 4, Y(d) - 7);
  }
  g.fillStyle = muted; g.textAlign = "right";
  g.fillText(trueScale ? "true scale" : `sideways stretched ×${stretch.toFixed(1)}`, W - 8, H - 12);
  g.textAlign = "start";
  // openpilot's view of the road. Model y is + to the right, so it's negated for this left-positive view;
  // its distances are from the camera, so they're shifted to the radar's position.
  const showModel = $("#rd-lanes").checked && rdHas("/modelV2/laneLines/1/y/0") && modelLive(t);
  const mx = (k) => (rdAt(`/modelV2/laneLines/0/x/${k}`, t) ?? 192 * (k / 32) ** 2) - RADAR_TO_CAMERA;
  const polyline = (pts) => { let on = false; g.beginPath();
    for (const [d, y] of pts) { if (d == null || y == null || d < 0 || d > range + 10) { on = false; continue; }
      if (!on) { g.moveTo(Xop(y), Y(d)); on = true; } else g.lineTo(Xop(y), Y(d)); }
    g.stroke(); };
  if (showModel) {
    const path = RD_K.map((k) => [rdAt(`/modelV2/position/x/${k}`, t), rdAt(`/modelV2/position/y/${k}`, t)])
      .map(([x, y]) => [x == null ? null : x - RADAR_TO_CAMERA, y == null ? null : -y]);
    g.strokeStyle = "rgba(54,217,134,.22)"; g.lineWidth = Math.max(6, (1.8 / latSpan) * (W / 2)); g.lineCap = "round"; polyline(path);
    g.lineCap = "butt";
    for (let i = 0; i < 4; i++) {
      const prob = rdAt(`/modelV2/laneLineProbs/${i}`, t) ?? 0.5;
      g.strokeStyle = `rgba(235,240,245,${(0.15 + 0.8 * prob).toFixed(2)})`; g.lineWidth = i === 1 || i === 2 ? 2.5 : 1.5;
      polyline(RD_K.map((k) => { const y = rdAt(`/modelV2/laneLines/${i}/y/${k}`, t); return [mx(k), y == null ? null : -y]; }));
    }
    g.strokeStyle = "rgba(255,90,90,.75)"; g.lineWidth = 2; g.setLineDash([8, 6]);
    for (let i = 0; i < 2; i++) polyline(RD_K.map((k) => { const y = rdAt(`/modelV2/roadEdges/${i}/y/${k}`, t); return [mx(k), y == null ? null : -y]; }));
    g.setLineDash([]);
  } else {
    g.setLineDash([6, 8]); g.strokeStyle = line;
    for (const y of [-5.4, -1.8, 1.8, 5.4]) { g.beginPath(); g.moveTo(Xop(y), Y(0)); g.lineTo(Xop(y), Y(range)); g.stroke(); }
    g.setLineDash([]);
  }
  // ego car
  g.fillStyle = col("--text", "#ddd"); g.beginPath(); g.moveTo(X(0), Y(0) - 14); g.lineTo(X(0) - 8, Y(0) + 6); g.lineTo(X(0) + 8, Y(0) + 6); g.closePath(); g.fill();
  const vEgo = rdAt("/carState/vEgo", t) ?? 0;
  g.fillStyle = muted; g.fillText(`${fmtSpeed(vEgo)} · t ${fmtDur(t)}`, X(0) + 14, Y(0));
  const colorFor = (v) => {
    if (v == null) return "#999";
    if ($("#rd-color").value === "rel") return v < -0.5 ? "#ff7a45" : v > 0.5 ? "#4da3ff" : "#cfd3d6";
    const ground = v + vEgo;            // REL_SPEED is relative: add our speed for the object's own speed
    return Math.abs(ground) < 1.5 ? "#8a9096" : "#36d986";
  };
  RD.hits = [];
  const live = radarLive(t);
  if (!live) {
    g.fillStyle = muted; g.textAlign = "center"; g.font = "13px system-ui, sans-serif";
    g.fillText("No radar data at this point in the drive", W / 2, H / 2 - 10);
    g.font = "11px system-ui, sans-serif";
    g.fillText(rdSource() === "rlog" ? "This part of the drive has no rlog (radar is only in rlogs)." : "Only qlogs for this drive: parse the rlog to see the radar.", W / 2, H / 2 + 10);
    g.textAlign = "start"; g.font = "11px ui-monospace, monospace";
  }
  const showT = $("#rd-tracks").checked && live, showD = $("#rd-dets").checked && live, trails = $("#rd-trails").checked;
  const rows = [], tc = { shown: 0, empty: 0, far: 0 };   // an empty slot reads 327.6 m (raw 0x1FFF)
  for (const s of radarSlots()) {
    if (s.kind === "track" ? !showT : !showD) continue;
    const d = rdAt(s.p.LONG_DIST, t), y = rdAt(s.p.LAT_POS, t) ?? 0, v = rdAt(s.p.REL_SPEED, t);
    if (s.kind === "track") { if (d == null || d >= 327) tc.empty++; else if (d > range + 5) tc.far++; else tc.shown++; }
    if (d == null || d > range + 5) continue;
    const c = colorFor(v), x = X(y), py = Y(d);
    if (s.kind === "track") {
      if (trails) {
        g.strokeStyle = c; g.globalAlpha = 0.45; g.lineWidth = 2; g.beginPath(); let started = false;
        for (let k = 10; k >= 0; k--) {
          const tt = t - k * 0.1, dd = rdAt(s.p.LONG_DIST, tt), yy = rdAt(s.p.LAT_POS, tt) ?? 0;
          if (dd == null) { started = false; continue; }
          if (!started) { g.moveTo(X(yy), Y(dd)); started = true; } else g.lineTo(X(yy), Y(dd));
        }
        g.stroke(); g.globalAlpha = 1;
      }
      g.fillStyle = c; g.strokeStyle = "#000"; g.lineWidth = 1.5;
      g.fillRect(x - 7, py - 7, 14, 14); g.strokeRect(x - 7, py - 7, 14, 14);
      g.fillStyle = col("--text", "#ddd"); g.fillText(s.id.slice(-1), x + 10, py);
      rows.push([s, d, y, v, rdAt(s.p.STATE, t), rdAt(s.p.FLAGS_B4, t)]);
    } else {
      g.fillStyle = c; g.globalAlpha = 0.85; g.beginPath(); g.arc(x, py, 3.5, 0, 7); g.fill(); g.globalAlpha = 1;
    }
    RD.hits.push({ x, y: py, s, d, lat: y, v });
  }
  const ref = (key, label, color, shape) => {
    const r = RD_REF[key], d = rdAt(r.d, t);
    if (d == null || !(d > 0.5) || d > range + 5) return;
    const st = rdAt(r.s, t); if (st === 0 || st === false) return;       // status 0 = no lead
    const y = rdAt(r.y, t) ?? 0, v = rdAt(r.v, t), x = key === "op" ? Xop(y) : X(y), py = Y(d);
    g.strokeStyle = color; g.lineWidth = 2.5; g.beginPath();
    if (shape === "ring") g.arc(x, py, 11, 0, 7); else { g.moveTo(x, py - 13); g.lineTo(x + 13, py); g.lineTo(x, py + 13); g.lineTo(x - 13, py); g.closePath(); }
    g.stroke(); g.fillStyle = color; g.fillText(label, x + 15, py + (shape === "ring" ? -9 : 9));
    RD.hits.push({ x, y: py, ref: label, d, lat: y, v });
  };
  if ($("#rd-scc").checked && live) ref("scc", "SCC", "#ffd166", "ring");
  if ($("#rd-op").checked && modelLive(t)) ref("op", "op", "#c77dff", "diamond");
  if (showT) {   // say why fewer than 8 tracks are on screen
    g.fillStyle = muted; g.textAlign = "right"; g.font = "11px system-ui, sans-serif";
    g.fillText(`tracks: ${tc.shown} shown` + (tc.far ? ` · ${tc.far} past ${range} m` : "") + (tc.empty ? ` · ${tc.empty} empty` : ""), W - 8, 16);
    g.textAlign = "start"; g.font = "11px ui-monospace, monospace";
  }
  // table of tracked objects
  const tb = $("#radar-table"); tb.innerHTML = "";
  if (rows.length) {
    tb.append(h("tr", {}, ...["slot", "dist", "lat (+ right)", "rel speed", "own speed", "state ?", "flags ?"].map((x) => h("th", {}, x))));
    for (const [s, d, y, v, st, fl] of rows) tb.append(h("tr", {},
      h("td", { class: "mono" }, "0x" + s.id), h("td", {}, d.toFixed(1) + " m"), h("td", {}, y.toFixed(2) + " m"),
      h("td", {}, v == null ? "—" : v.toFixed(2) + " m/s"), h("td", {}, v == null ? "—" : fmtSpeed(v + vEgo)),
      h("td", {}, st == null ? "—" : String(st)), h("td", {}, fl == null ? "—" : String(fl))));
  }
}
function radarHover(e) {
  const r = $("#radar").getBoundingClientRect(), mx = e.clientX - r.left, my = e.clientY - r.top, tip = $("#radar-tip");
  let best = null, bd = 144;
  for (const hh of RD.hits) { const dd = (hh.x - mx) ** 2 + (hh.y - my) ** 2; if (dd < bd) { bd = dd; best = hh; } }
  if (!best) { tip.classList.add("hidden"); return; }
  const name = best.ref ? `${best.ref} lead` : `${best.s.kind === "track" ? "Track" : "Stationary detection"} 0x${best.s.id}`;
  tip.innerHTML = ""; tip.append(h("b", {}, name), h("div", {}, `${best.d.toFixed(1)} m ahead`),
    h("div", {}, best.ref === "op" ? `${best.lat.toFixed(2)} m lateral (+ left, openpilot)` : `${best.lat.toFixed(2)} m lateral (+ right)`), h("div", {}, best.v == null ? "" : `${best.v.toFixed(2)} m/s relative`));
  tip.style.left = Math.min(r.width - 150, mx + 12) + "px"; tip.style.top = my + 12 + "px"; tip.classList.remove("hidden");
}

// ------------------------------------------------------------------ timeline
function timelineT(e) {
  const c = $("#timeline"), r = c.getBoundingClientRect();
  if (!R.duration) return null;
  return ((e.clientX - r.left) / r.width) * R.duration;
}
function drawTimeline() {
  const c = $("#timeline"); if (!c || c.offsetParent === null) return;
  const dpr = window.devicePixelRatio || 1, W = c.clientWidth, H = c.clientHeight;
  c.width = W * dpr; c.height = H * dpr;
  const g = c.getContext("2d"); g.scale(dpr, dpr); g.clearRect(0, 0, W, H);
  const D = R.duration || 1, x = (t) => (t / D) * W, s = R.stats || {};
  // segments present
  g.fillStyle = "#1c2128";
  const segs = R.summary?.segments ?? 0;
  if (R.summary) for (let i = 0; i <= R.summary.last_seg; i++) if (!R.summary.missing.includes(i)) g.fillRect(x(i * 60), 8, x(60) - 1, 16);
  // engaged
  g.fillStyle = "#36d986";
  for (const [a, b] of s.engaged_intervals || []) g.fillRect(x(a), 8, Math.max(1, x(b) - x(a)), 16);
  // clip
  if (R.clipIn != null || R.clipOut != null) {
    const a = R.clipIn ?? 0, b = R.clipOut ?? D;
    g.fillStyle = "rgba(179,140,255,.28)"; g.fillRect(x(a), 0, x(b) - x(a), H);
  }
  const tick = (t, col, y0, y1) => { g.fillStyle = col; g.fillRect(Math.round(x(t)) - 1, y0, 2, y1 - y0); };
  for (const a of s.alerts || []) tick(a.t, "#f3b641", 30, 40);
  for (const l of s.lane_changes || []) tick(l.t, "#59a8ff", 30, 40);
  for (const d of s.disengagements || []) tick(d.t, "#ff5f5a", 4, 48);
  // minute grid labels
  g.fillStyle = "#5d6672"; g.font = "10px JetBrains Mono, monospace";
  const stepMin = D > 3600 ? 10 : D > 1200 ? 5 : D > 300 ? 2 : 1;
  for (let m = stepMin; m * 60 < D; m += stepMin) g.fillText(m + "m", x(m * 60) + 2, H - 3);
  // playhead
  g.fillStyle = "#fff"; g.fillRect(Math.round(x(R.t)) - 1, 0, 2, H);
  void segs;
}
function timelineHover(e) {
  const t = timelineT(e), tip = $("#tooltip"); if (t == null) return;
  const s = R.stats || {}, near = R.duration / ($("#timeline").clientWidth || 1) * 5;
  const hits = eventItems().filter((ev) => ev.kind !== "eng" && Math.abs(ev.t - t) < near);
  tip.innerHTML = `<span class="mono">${fmtDur(t)}</span>` + hits.slice(0, 4).map((x) => `<div>${x.text}${x.sub ? " — " + x.sub : ""}</div>`).join("");
  tip.style.left = e.clientX + 12 + "px"; tip.style.top = e.clientY + 14 + "px";
  tip.classList.remove("hidden");
  void s;
}
function clipUi() {
  $("#clip-in").textContent = R.clipIn != null ? `In ${fmtDur(R.clipIn)}` : "In";
  $("#clip-out").textContent = R.clipOut != null ? `Out ${fmtDur(R.clipOut)}` : "Out";
  $("#clip-export").disabled = !(R.video && R.clipIn != null && R.clipOut != null);
  drawTimeline();
}
async function exportClip() {
  const mode = $("#clip-mode").value;
  const tiles = [...R.tiles.values()].filter((T) => T.meta && (mode === "all" || T.cam === R.main));
  const parts = [];
  for (const T of tiles) {
    const a = routeToVideo(R.clipIn, T.meta), b = coverage(R.clipOut, T.meta) ?? routeToVideo(R.clipOut, T.meta);
    if (a != null && b != null && b > a) parts.push({ file: T.meta.file, start: a, end: b });
  }
  if (!parts.length) return alert("The clip range isn't covered by the shown cameras' video.");
  const body = parts.length === 1 ? { ...parts[0], reencode: false } : { files: parts };
  const job = await api.post(`/api/routes/${encodeURIComponent(R.id)}/clip`, body);
  watchJob(job, (j) => { if (j.status === "done") openRoute(R.id).then(() => { $('[data-tab="info"]').click(); }); });
}

// ------------------------------------------------------------------ signals
async function switchSource(src) {
  R.source = src; R.data = new Map();
  $$("#src-seg button").forEach((b) => b.classList.toggle("on", b.dataset.src === src));
  await loadSignals();
  syncFollowers(R.t, true); const m = mainEl(), vt = routeToVideo(R.t); if (m && vt != null && !R.playing) m.currentTime = vt;
}
async function loadSignals() {
  $("#proc-src").textContent = R.source;
  try {
    const { signals } = await api.get(`/api/routes/${encodeURIComponent(R.id)}/signals?source=${R.source}`);
    R.signals = new Map(signals.map((s) => [s.path, s]));
    for (const d of derived) R.signals.set("=" + d.name, { path: "=" + d.name, kind: "num", derived: d, n: 0 });
    $("#not-processed").classList.add("hidden");
    $(".plots-area").classList.remove("hidden");
  } catch {
    R.signals = new Map();
    $("#not-processed").classList.remove("hidden");
    $(".plots-area").classList.add("hidden");
    $("#process").disabled = !R.summary.kinds[R.source];
    if (!R.summary.kinds[R.source]) $("#process").textContent = `No ${R.source} downloaded`;
    else $("#process").innerHTML = `Parse <span id="proc-src">${R.source}</span>`;
    return;
  }
  const dl = $("#sig-datalist"); dl.innerHTML = "";
  for (const p of R.signals.keys()) dl.append(h("option", { value: p }));
  renderTree();
  // preload what the HUD needs
  if (R.signals.has("/carState/vEgo")) await fetchSignal("/carState/vEgo");
  const saved = ls.get("layout", null);
  if (!R.panels.length) {
    if (saved && saved.length) for (const series of saved) addPanel(series.filter((p) => R.signals.has(p)), false);
    else applyPreset("Overview");
  } else rebuildPanels();
  setTime(R.t, false);
}
async function processLogs() {
  try {
    const job = await api.post(`/api/routes/${encodeURIComponent(R.id)}/process`, { source: R.source });
    $("#process").disabled = true; $("#process").textContent = "Parsing…";
    watchJob(job, (j) => {
      $("#process").disabled = false;
      if (j.status !== "done") { $("#process").textContent = "Retry"; return; }
      const nk = j.result?.key;
      if (nk && nk !== R.id) location.hash = "#/route/" + encodeURIComponent(nk);   // filed under its real device
      else if (R.id) openRoute(R.id);
    });
  } catch (e) { alert(e.message); }
}

async function fetchSignal(path) {
  if (R.data.has(path)) return R.data.get(path);
  const meta = R.signals.get(path);
  if (!meta) return null;
  let d;
  if (meta.derived) d = await computeDerived(meta.derived);
  else {
    const r = await fetch(`/api/routes/${encodeURIComponent(R.id)}/signal?source=${R.source}&path=${encodeURIComponent(path)}`);
    if (!r.ok) return null;
    const buf = await r.arrayBuffer();
    const n = new DataView(buf).getUint32(0, true);
    d = { t: new Float64Array(buf, 8, n), v: new Float64Array(buf, 8 + 8 * n, n) };
  }
  d.cat = meta.kind === "cat"; d.labels = meta.labels || null; d.unit = meta.unit || ""; d.values = meta.values || null;
  d.bool = !d.cat && d.v.length > 0 && d.v.every((x) => x === 0 || x === 1);
  if (d.values) d.cat = false, d.enumish = true;
  R.data.set(path, d);
  return d;
}

// What each panda bus is on this car's harness (Hyundai: the harness sits between the car and the LKAS camera)
function busLabel(bus) {
  const b = +bus, base = { 0: "car", 1: "radar", 2: "camera" };
  if (b >= 192) return `rejected by panda (tried to send to ${base[b - 192] || "bus " + (b - 192)})`;
  if (b >= 128) return `openpilot → ${base[b - 128] || "bus " + (b - 128)} (sent by the comma)`;
  return { 0: "car → comma (car's main CAN)", 1: "radar → comma (radar's own CAN)", 2: "camera → comma (LKAS camera side)" }[b] || "";
}
const busOf = (p) => (p.match(/^\/can\/(\d+)\//) || [])[1];
function renderTree() {
  const q = $("#sig-search").value.trim().toLowerCase();
  const tree = $("#sig-tree"); tree.innerHTML = "";
  const paths = [...R.signals.keys()];
  if (q) {
    const words = q.split(/\s+/);
    const hay = (p) => (p + " " + (R.signals.get(p)?.desc || "") + " " + (R.signals.get(p)?.module || "") + " " + (busOf(p) != null ? busLabel(busOf(p)) : "")).toLowerCase();
    const hits = paths.filter((p) => { const l = hay(p); return words.every((w) => l.includes(w)); }).slice(0, 400);
    for (const p of hits) {
      let html = p.replace(/[<&]/g, (c) => (c === "<" ? "&lt;" : "&amp;"));
      for (const w of words) html = html.replace(new RegExp(w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "ig"), (m) => `<em>${m}</em>`);
      const desc = R.signals.get(p)?.desc;
      tree.append(leafEl(p, html + (desc ? ` <span class="desc">${desc.replace(/[<&]/g, "")}</span>` : ""), true));
    }
    if (!hits.length) tree.append(h("div", { class: "muted small" }, "No match."));
    return;
  }
  const root = {};
  for (const p of paths) {
    const parts = p === "" ? [] : p.startsWith("=") ? ["ƒ derived", p] : p.slice(1).split("/");
    let node = root;
    parts.forEach((part, i) => { node[part] = node[part] || (i === parts.length - 1 ? { __leaf: p } : {}); node = node[part]; });
  }
  const build = (node, el, depth, parent) => {
    for (const k of Object.keys(node).sort((a, b) => (isFinite(a) && isFinite(b) ? a - b : a.localeCompare(b)))) {
      const n = node[k];
      if (n.__leaf) el.append(leafEl(n.__leaf, k));
      else {
        let mod = null;
        if (depth >= 2 && node && typeof node === "object") {
          const anyLeaf = Object.values(n).find((x) => x && x.__leaf);
          if (anyLeaf) mod = R.signals.get(anyLeaf.__leaf)?.module;
        }
        if (depth === 1 && parent === "can" && isFinite(k)) mod = busLabel(k);
        const d = h("details", {}, h("summary", { title: mod || "" }, k, mod ? h("span", { class: "desc" }, mod) : null));
        d.addEventListener("toggle", () => { if (d.open && d.children.length === 1) build(n, d, depth + 1, k); }, { once: false });
        el.append(d);
      }
    }
  };
  build(root, tree, 0);
}
function leafEl(path, label, isHtml = false) {
  const m = R.signals.get(path);
  const el = h("div", { class: "leaf " + (isHtml ? "hit " : "") + (m?.kind === "cat" ? "cat" : ""), draggable: "true", title: path });
  if (isHtml) el.innerHTML = label;
  else { el.append(h("span", {}, label)); if (m?.desc) el.append(h("span", { class: "desc" }, m.desc)); }
  if (m?.desc) el.title = path + "\n" + m.desc;
  el.addEventListener("click", () => addSeries(path));
  el.addEventListener("dragstart", (e) => e.dataTransfer.setData("text/plain", path));
  return el;
}

function fmtSig(path, v) {
  const d = R.data.get(path);
  if (v == null || !d) return "—";
  if (d.cat) return d.labels?.[v] ?? String(v);
  if (d.values && d.values[String(v)] != null) return d.values[String(v)];
  return fmtNum(isSpeed(path) ? v * UNITS[unit].k : v) + (d.unit && !isSpeed(path) ? " " + d.unit : "");
}

// ------------------------------------------------------------------ plots
const COLORS = ["#59a8ff", "#36d986", "#f3b641", "#ff5f5a", "#b38cff", "#4fd1d9", "#ff8fc8", "#c8d36b"];
let panelSeq = 0;

function saveLayout() { ls.set("layout", R.panels.map((p) => p.series)); }
function applyPreset(name) {
  for (const p of R.panels) p.destroy();
  R.panels = []; $("#plots").innerHTML = "";
  const all = [...R.signals.keys()];
  const resolve = (p) => {
    if (!p.startsWith("~")) return R.signals.has(p) ? [p] : [];
    const re = new RegExp(p.slice(1));
    return all.filter((x) => re.test(x)).slice(0, 4);
  };
  for (const series of PRESETS[name]) {
    const s = [...new Set(series.flatMap(resolve))];
    if (s.length) addPanel(s, false);
  }
  if (!R.panels.length) addPanel([], false);
  saveLayout();
}
function addSeries(path) {
  if (!R.panels.length) addPanel([]);
  const p = R.panels[Math.min(R.active, R.panels.length - 1)];
  if (!p.series.includes(path)) { p.series.push(path); p.render(); saveLayout(); }
}
function rebuildPanels() { for (const p of R.panels) p.render(); }

function addPanel(series, save = true) {
  const id = ++panelSeq;
  const el = h("div", { class: "panel" });
  const head = h("div", { class: "panel-head" });
  const body = h("div", { class: "panel-body" });
  el.append(head, body);
  $("#plots").append(el);
  const P = { id, el, series: [...series], plot: null };
  R.panels.push(P);
  const activate = () => { R.active = R.panels.indexOf(P); $$(".panel").forEach((x) => x.classList.toggle("active", x === el)); };
  el.addEventListener("mousedown", activate);
  el.addEventListener("dragover", (e) => { e.preventDefault(); el.classList.add("drop"); });
  el.addEventListener("dragleave", () => el.classList.remove("drop"));
  el.addEventListener("drop", (e) => {
    e.preventDefault(); el.classList.remove("drop");
    const p = e.dataTransfer.getData("text/plain");
    if (p && R.signals.has(p) && !P.series.includes(p)) { P.series.push(p); P.render(); saveLayout(); }
  });
  activate();

  P.destroy = () => { P.plot?.destroy(); el.remove(); };
  P.resize = () => { if (P.plot) { P.plot.setSize({ width: body.clientWidth, height: P.plot.height }); P.refreshData?.(); } };
  P.cursor = (t) => {
    if (!P.plot || !P.playhead) return;
    const x = P.plot.valToPos(t, "x");          // CSS px inside the plotting area
    const inside = x >= 0 && x <= P.plot.over.clientWidth;
    P.playhead.style.display = inside ? "" : "none";
    if (inside) P.playhead.style.transform = `translateX(${x}px)`;
    updateLegend(t);
  };
  const updateLegend = (t) => {
    for (const [i, path] of P.series.entries()) {
      const span = head.querySelector(`[data-i="${i}"] .v`); if (!span) continue;
      const d = R.data.get(path); const v = d ? sampleAt(path, t) : null;
      span.textContent = fmtSig(path, d ? v : null);
    }
  };
  P.render = async () => {
    head.innerHTML = "";
    const lab = h("div", { class: "series" });
    P.series.forEach((path, i) => {
      const meta = R.signals.get(path) || {};
      const short = path.startsWith("=") ? path : meta.desc ? meta.desc : path.split("/").slice(-2).join("/");
      lab.append(h("span", { class: "s", "data-i": i, title: path + (meta.desc ? "\n" + meta.desc : "") + (meta.module ? "\n" + meta.module : "") + (busOf(path) != null ? "\nbus " + busOf(path) + ": " + busLabel(busOf(path)) : "") },
        h("i", { style: `background:${COLORS[i % COLORS.length]}` }),
        h("span", { class: "name" }, short + (isSpeed(path) ? ` (${UNITS[unit].l})` : "")),
        h("span", { class: "v" }, "—"),
        h("span", { class: "x", title: "remove", onclick: () => { P.series.splice(i, 1); P.render(); saveLayout(); } }, "×")));
    });
    head.append(lab, h("button", { class: "close", title: "Remove plot", onclick: () => {
      P.destroy(); R.panels.splice(R.panels.indexOf(P), 1); saveLayout();
    } }, "×"));
    P.plot?.destroy(); P.plot = null; body.innerHTML = "";
    if (!P.series.length) { body.append(h("div", { class: "hint" }, "Click or drag signals here")); return; }
    const datas = await Promise.all(P.series.map(fetchSignal));
    const live = P.series.map((p, i) => [p, datas[i], i]).filter((x) => x[1] && x[1].t.length);
    if (!live.length) { body.append(h("div", { class: "hint" }, "No data for these signals in this drive")); return; }
    // Union of timestamps. Where a signal has a hole (missing segment, message stopped),
    // add a break point so the line isn't drawn straight across it.
    const breaks = live.map(([path, d]) => {
      const out = [];
      // decoded CAN is stored as change points, so long flat stretches are normal there:
      // break its line only across segments missing from this drive
      if (path.startsWith("/can/")) return (R.summary?.missing || []).map((m) => m * 60 + 30);
      if (d.t.length < 3) return out;
      const med = Math.max(d.t[d.t.length - 1] - d.t[0], 1e-6) / (d.t.length - 1);
      const lim = Math.max(1.5, med * 8);
      for (let i = 1; i < d.t.length; i++) if (d.t[i] - d.t[i - 1] > lim) out.push((d.t[i] + d.t[i - 1]) / 2);
      return out;
    });
    const kOf = live.map(([path]) => (isSpeed(path) ? UNITS[unit].k : 1));
    P.plotData = (w) => buildPlotData(live, breaks, kOf, R.xRange || [0, R.duration || 0], w);
    const allSteps = live.every(([, d]) => d.cat || d.bool || d.enumish);
    const height = allSteps ? 120 : 190;
    const opts = {
      width: body.clientWidth || 600, height,
      legend: { show: false },
      cursor: { sync: { key: "op", setSeries: false }, drag: { x: true, y: false, setScale: false }, points: { show: false } },
      scales: { x: { time: false, range: () => R.xRange || [0, R.duration || 1] } },
      axes: [
        { stroke: "#8b94a1", grid: { stroke: "#1f252c", width: 1 }, ticks: { stroke: "#2a313a" }, font: "11px JetBrains Mono", values: (u, v) => v.map(fmtDur), space: 70 },
        { stroke: "#8b94a1", grid: { stroke: "#1f252c", width: 1 }, ticks: { stroke: "#2a313a" }, font: "11px JetBrains Mono", size: 64,
          values: (u, v) => {
            const one = live.length === 1 ? live[0][1] : null;
            const cat = one?.cat ? one.labels : null, names = one?.values;
            return v.map((x) => cat ? (Number.isInteger(x) ? (cat[x] ?? "") : "")
              : names && Number.isInteger(x) && names[String(x)] != null ? names[String(x)] : fmtNum(x));
          } },
      ],
      series: [{}, ...live.map(([path, d, i]) => ({
        label: path, stroke: COLORS[i % COLORS.length], width: 1.6, spanGaps: false,
        paths: d.cat || d.bool || d.enumish || path.startsWith("/can/") ? uPlot.paths.stepped({ align: 1 }) : undefined,
        points: { show: false },
      }))],
      hooks: {
        drawClear: [(u) => shadeEngaged(u)],
        draw: [(u) => P.cursor?.(R.t)],
        setSelect: [(u) => {
          if (u.select.width > 4) {
            P.justZoomed = Date.now();
            const a = u.posToVal(u.select.left, "x"), b = u.posToVal(u.select.left + u.select.width, "x");
            u.setSelect({ left: 0, width: 0 }, false);
            setXRange([a, b]);
          }
        }],
        // Readout and hover dots use the cursor's own time, not the nearest drawn point: the value shown
        // is the real sample in effect at that instant (last one at or before it), from the full data.
        setCursor: [(u) => {
          const left = u.cursor.left, on = left != null && left >= 0, t = on ? u.posToVal(left, "x") : null;
          live.forEach(([path, d, i], si) => {
            const v = on ? sampleAt(path, t) : null, dot = P.dots?.[si];
            if (dot) {
              const y = typeof v === "number" ? u.valToPos(v * kOf[si], "y") : NaN;
              const show = on && Number.isFinite(y) && y >= 0 && y <= u.over.clientHeight;
              dot.style.display = show ? "block" : "none";
              if (show) dot.style.transform = `translate(${left}px, ${y}px)`;
            }
            if (on && !R.playing) { const sp = head.querySelector(`[data-i="${i}"] .v`); if (sp) sp.textContent = fmtSig(path, v); }
          });
        }],
      },
    };
    P.dots = null;
    P.plot = new uPlot(opts, P.plotData(body.clientWidth || 600), body);
    P.dots = live.map(([, , i]) => { const el = h("div", { class: "hoverdot" }); el.style.background = COLORS[i % COLORS.length]; P.plot.over.append(el); return el; });
    P.playhead = h("div", { class: "playhead" }); P.plot.over.append(P.playhead);
    P.refreshData = () => { if (P.plot) { P.plot.setData(P.plotData(P.plot.bbox.width / (window.devicePixelRatio || 1) || body.clientWidth), false); P.plot.redraw(); P.cursor(R.t); } };
    P.plot.over.addEventListener("click", (e) => { if (!e.detail || Date.now() - (P.justZoomed || 0) < 300) return; const t = P.plot.posToVal(e.offsetX, "x"); setTime(t, true); });
    P.plot.over.addEventListener("dblclick", () => setXRange(null));
    updateLegend(R.t);
  };
  P.render();
  if (save) saveLayout();
  return P;
}
function shadeEngaged(u) {
  const iv = R.stats?.engaged_intervals; if (!iv) return;
  const ctx = u.ctx, { top, height } = u.bbox;
  ctx.save(); ctx.fillStyle = "rgba(54,217,134,0.07)";
  for (const [a, b] of iv) {
    const x0 = u.valToPos(a, "x", true), x1 = u.valToPos(b, "x", true);
    if (x1 < u.bbox.left || x0 > u.bbox.left + u.bbox.width) continue;
    const l = Math.max(x0, u.bbox.left), r = Math.min(x1, u.bbox.left + u.bbox.width);
    ctx.fillRect(l, top, r - l, height);
  }
  ctx.restore();
}
function drawPlayhead(u) {
  const ctx = u.ctx, x = u.valToPos(R.t, "x", true);
  if (x < u.bbox.left || x > u.bbox.left + u.bbox.width) return;
  ctx.save(); ctx.strokeStyle = "rgba(255,255,255,.85)"; ctx.lineWidth = 1.5 * (window.devicePixelRatio || 1);
  ctx.beginPath(); ctx.moveTo(x, u.bbox.top); ctx.lineTo(x, u.bbox.top + u.bbox.height); ctx.stroke();
  for (const d of R.stats?.disengagements || []) {
    const dx = u.valToPos(d.t, "x", true);
    if (dx < u.bbox.left || dx > u.bbox.left + u.bbox.width) continue;
    ctx.strokeStyle = "rgba(255,95,90,.6)"; ctx.setLineDash([3, 3]); ctx.beginPath(); ctx.moveTo(dx, u.bbox.top); ctx.lineTo(dx, u.bbox.top + u.bbox.height); ctx.stroke();
  }
  ctx.restore();
}
function setXRange(r) {
  R.xRange = r;
  for (const p of R.panels) {
    if (!p.plot) continue;
    p.refreshData?.();
    p.plot.setScale("x", r ? { min: r[0], max: r[1] } : { min: 0, max: R.duration });
  }
}

// Data for one plot over [a, b]. A plot can show about one value per pixel, so long drives are
// reduced to the min and max of each pixel-wide bucket (spikes stay visible); zoomed in far
// enough, the real samples are used. uPlot: undefined = no sample (line continues), null = gap.
function lowerBound(arr, x) { let lo = 0, hi = arr.length; while (lo < hi) { const m = (lo + hi) >> 1; if (arr[m] < x) lo = m + 1; else hi = m; } return lo; }
function buildPlotData(live, breaks, kOf, [a, b], widthPx) {
  if (!(b > a)) { a = 0; b = Math.max(...live.map(([, d]) => d.t[d.t.length - 1] || 0), 1); }
  const B = Math.max(50, Math.round((widthPx || 600) * 1.5));     // buckets
  const ranges = live.map(([, d]) => [Math.max(0, lowerBound(d.t, a) - 1), Math.min(d.t.length, lowerBound(d.t, b) + 1)]);
  const inRange = ranges.reduce((s, [i0, i1]) => s + (i1 - i0), 0);
  if (inRange <= B * 2 * live.length) {
    // exact: union of the samples in range, plus the gap markers
    const parts = [];
    live.forEach(([, d], si) => { const [i0, i1] = ranges[si]; parts.push(d.t.subarray(i0, i1)); parts.push(Float64Array.from(breaks[si].filter((x) => x >= a && x <= b))); });
    let tot = 0; for (const q of parts) tot += q.length;
    const all = new Float64Array(tot); let o = 0; for (const q of parts) { all.set(q, o); o += q.length; }
    all.sort();
    let n = 0; for (let i = 0; i < all.length; i++) if (i === 0 || all[i] !== all[i - 1]) all[n++] = all[i];
    const xs = all.slice(0, n);
    const ys = live.map(([, d], si) => {
      const out = new Array(n), k = kOf[si], [i0, i1] = ranges[si];
      let j = 0;
      for (let i = i0; i < i1; i++) { while (xs[j] < d.t[i]) j++; out[j] = Number.isNaN(d.v[i]) ? null : d.v[i] * k; }
      for (const br of breaks[si]) if (br >= a && br <= b) out[lowerBound(xs, br)] = null;
      return out;
    });
    return [xs, ...ys];
  }
  // decimated: two slots per bucket (first and second extreme, in time order)
  const w = (b - a) / B, xs = new Float64Array(B * 2);
  for (let k = 0; k < B; k++) { xs[2 * k] = a + (k + 0.25) * w; xs[2 * k + 1] = a + (k + 0.75) * w; }
  const ys = live.map(([, d], si) => {
    const out = new Array(B * 2), k = kOf[si], [i0, i1] = ranges[si];
    const mn = new Float64Array(B).fill(Infinity), mx = new Float64Array(B).fill(-Infinity);
    const tmn = new Float64Array(B), tmx = new Float64Array(B), nan = new Uint8Array(B), has = new Uint8Array(B);
    for (let i = i0; i < i1; i++) {
      const t = d.t[i]; if (t < a || t > b) continue;
      const q = Math.min(B - 1, Math.floor((t - a) / w)), v = d.v[i];
      if (Number.isNaN(v)) { nan[q] = 1; continue; }
      has[q] = 1;
      if (v < mn[q]) { mn[q] = v; tmn[q] = t; }
      if (v > mx[q]) { mx[q] = v; tmx[q] = t; }
    }
    for (const br of breaks[si]) if (br >= a && br <= b) nan[Math.min(B - 1, Math.floor((br - a) / w))] = 1;
    for (let q = 0; q < B; q++) {
      if (has[q]) {
        if (mn[q] === mx[q]) { out[2 * q] = mn[q] * k; if (nan[q]) out[2 * q + 1] = null; }
        else if (tmn[q] <= tmx[q]) { out[2 * q] = mn[q] * k; out[2 * q + 1] = mx[q] * k; }
        else { out[2 * q] = mx[q] * k; out[2 * q + 1] = mn[q] * k; }
      } else if (nan[q]) out[2 * q] = null;
    }
    // a signal that started before the window: carry its last value in so the line reaches the edge
    if (!has[0] && !nan[0] && ranges[si][0] < d.t.length && d.t[ranges[si][0]] < a) {
      const v = d.v[ranges[si][0]]; if (!Number.isNaN(v)) out[0] = v * k;
    }
    return out;
  });
  return [xs, ...ys];
}

// ------------------------------------------------------------------ derived signals
function openDerive() {
  const dlg = $("#derive-dlg");
  const p = R.panels[R.active]?.series || [];
  $("#d-a").value = p[0] || ""; $("#d-b").value = p[1] || ""; $("#d-c").value = "";
  $("#d-name").value = ""; $("#d-expr").value = p[1] ? "a - b" : "a";
  dlg.showModal();
  dlg.onclose = async () => {
    if (dlg.returnValue !== "ok") return;
    const d = { name: ($("#d-name").value || "derived" + (derived.length + 1)).replace(/[^\w.-]/g, "_"),
      a: $("#d-a").value.trim(), b: $("#d-b").value.trim(), c: $("#d-c").value.trim(), expr: $("#d-expr").value.trim() };
    if (!d.a || !d.expr) return;
    try { new Function("a", "b", "c", "t", "dt", "da", "with (Math) { return (" + d.expr + "); }"); } catch (e) { return alert("Expression error: " + e.message); }
    derived = derived.filter((x) => x.name !== d.name).concat(d); ls.set("derived", derived);
    R.data.delete("=" + d.name);
    R.signals.set("=" + d.name, { path: "=" + d.name, kind: "num", derived: d });
    renderTree(); addSeries("=" + d.name);
  };
}
async function computeDerived(d) {
  const fn = new Function("a", "b", "c", "t", "dt", "da", "with (Math) { return (" + d.expr + "); }");
  const A = await fetchSignal(d.a); if (!A) return { t: new Float64Array(0), v: new Float64Array(0) };
  const B = d.b ? await fetchSignal(d.b) : null, C = d.c ? await fetchSignal(d.c) : null;
  const n = A.t.length, v = new Float64Array(n);
  let jb = 0, jc = 0;
  for (let i = 0; i < n; i++) {
    const t = A.t[i];
    let b = null, c = null;
    if (B) { while (jb + 1 < B.t.length && B.t[jb + 1] <= t) jb++; b = B.t[jb] <= t ? B.v[jb] : NaN; }
    if (C) { while (jc + 1 < C.t.length && C.t[jc + 1] <= t) jc++; c = C.t[jc] <= t ? C.v[jc] : NaN; }
    const dt = i ? t - A.t[i - 1] : NaN, da = i ? (A.v[i] - A.v[i - 1]) / dt : NaN;
    let r; try { r = +fn(A.v[i], b, c, t, dt, da); } catch { r = NaN; }
    v[i] = r;
  }
  return { t: A.t, v };
}

function exportCsv() {
  const paths = [...new Set(R.panels.flatMap((p) => p.series))].filter((p) => !p.startsWith("="));
  if (!paths.length) return alert("Add some signals to plots first.");
  const q = new URLSearchParams({ source: R.source, paths: paths.join(","), hz: "20" });
  if (R.xRange) { q.set("start", R.xRange[0]); q.set("end", R.xRange[1]); }
  location.href = `/api/routes/${encodeURIComponent(R.id)}/export.csv?${q}`;
}

// ================================================================== DEVICE
function renderDeviceInfo(info) {
  const dl = $("#dev-info"); if (!dl) return; dl.innerHTML = "";
  const row = (k, v) => v != null && v !== "" && dl.append(h("dt", {}, k), h("dd", {}, String(v)));
  if (info.transferring && info.online) row("State", "online — copying files (full status after the sync)");
  if (!info.online) {
    row("State", "offline"); if (info.error) row("Reason", info.error);
    if (info.last) row("Last seen", new Date(info.last.checked * 1000).toLocaleString());
    return;
  }
  if (!info.transferring) row("State", info.onroad ? "onroad (driving)" : "online, offroad");
  row("Dongle ID", info.dongle_id); row("Version", info.version); row("Branch", info.branch); row("Commit", info.commit);
  row("Hardware", info.model);
  row("Storage", `${fmtBytes(info.disk_free)} free of ${fmtBytes(info.disk_total)}`);
  row("Uptime", fmtDur(info.uptime_s)); row("Hottest sensor", info.max_temp_c != null ? `${info.max_temp_c.toFixed(0)} °C${info.max_temp_zone ? ` (${info.max_temp_zone})` : ""}` : null);
}
async function loadDbc() {
  try {
    const d = await api.get("/api/dbc");
    const sel = $("#dbc-choice"); sel.innerHTML = "";
    sel.append(h("option", { value: "auto" }, "Auto: what openpilot uses for this car"), h("option", { value: "none" }, "None (don't decode raw CAN)"));
    for (const f of d.files) sel.append(h("option", { value: f }, f));
    sel.value = d.choice || "auto";
    if (!d.files.length) sel.append(h("option", { disabled: "" }, "— DBC files are fetched from the device on first parse —"));
    const m = Object.entries(d.map || {});
    $("#dbc-map").textContent = m.length ? "Auto resolved: " + m.map(([fp, r]) => `${fp} → ` + Object.entries(r).map(([k, v]) => `${k}: ${v}`).join(", ")).join("; ")
      : "Auto resolves the first time a drive is parsed (the device must be reachable that once).";
    $("#dbc-custom-dir").textContent = d.custom_dir;
    renderDbcCars(d);
  } catch { /* server too old */ }
}

function renderDbcCars(d) {
  const box = $("#dbc-cars"); box.innerHTML = "";
  const cars = d.cars || [];
  if (!d.custom.length) { box.append(h("div", { class: "muted small" }, "No custom .dbc files yet. Put them in the folder above.")); return; }
  const groups = [{ fp: "*", label: "All cars", sub: "applies to every car" },
    ...cars.map((c) => ({ fp: c.fingerprint, label: c.fingerprint, sub: `${c.drives} drive${c.drives === 1 ? "" : "s"}${c.devices.length ? " · " + c.devices.join(", ") : ""}` }))];
  for (const g of groups) {
    box.append(h("div", { class: "dbc-car" },
      h("div", {}, h("b", {}, g.label), " ", h("span", { class: "muted small" }, g.sub)),
      ...d.custom.map((f) => h("label", { class: "chk" },
        h("input", { type: "checkbox", "data-file": f, "data-car": g.fp, checked: (d.custom_cars[g.fp] || []).includes(f) ? "" : null }),
        h("span", { class: "mono small" }, f)))));
  }
  $("#dbc-cars-note").textContent = cars.length ? "" : "Cars appear here once one of their drives has been parsed.";
}

async function loadEncoders() {
  const el = $("#encoder-note");
  if (!el) return;
  try {
    const r = await api.get("/api/encoders");
    if (r.error) { el.textContent = r.error; return; }
    const names = r.available.map((k) => r.labels[k]).join(", ");
    el.textContent = `Working on this PC: ${names}. Re-encoding uses ${r.labels[r.using]}` +
      (r.preferred !== "auto" && r.preferred !== r.using ? ` (${r.labels[r.preferred] || r.preferred} isn't available).` : ".");
  } catch { el.textContent = ""; }
}

function renderDevList() {
  const ul = $("#dev-list"); if (!ul) return;
  ul.innerHTML = "";
  for (const d of DEVICES) {
    const st = DEV_STATUS[d.id] || {};
    const li = h("li", { class: d.id === DEV_ID ? "sel" : "" },
      h("span", { class: "dot" + (st.online ? " on" : ""), title: st.online ? "online" : st.error || "offline" }),
      h("div", { class: "grow" }, h("div", {}, d.label + (d.auto_sync ? "  · auto-sync" : "")),
        h("div", { class: "sub" }, `${d.user || "comma"}@${d.host}` + (d.dongle_id ? `  ·  ${d.dongle_id}` : ""))),
      h("span", { class: "acts" },
      h("button", { class: "btn ghost sm", type: "button", onclick: () => selectDevice(d.id) }, "Show"),
      h("button", { class: "btn ghost sm", type: "button", onclick: () => editDevice(d) }, "Edit"),
      h("button", { class: "btn ghost sm", type: "button", onclick: async () => {
        if (!confirm(`Remove ${d.label} from opdash? Its downloaded drives stay on disk.`)) return;
        await api.del("/api/devices/" + encodeURIComponent(d.id)); await loadDevices(); renderDevList(); renderDevPick(); refreshDevice(); loadRemote();
      } }, "Remove")));
    ul.append(li);
  }
  if (!DEVICES.length) ul.append(h("li", { class: "muted" }, "No devices yet. Add one below."));
}
function renderDevPick() {
  const sel = $("#dev-pick"); sel.innerHTML = "";
  if (DEVICES.length > 1) for (const d of DEVICES) sel.append(h("option", { value: d.id }, d.label));
  sel.value = DEV_ID || "";
  const d = DEVICES.find((x) => x.id === DEV_ID);
  $("#remote-dev-name").textContent = d && DEVICES.length > 1 ? "· " + d.label : "";
}
function selectDevice(id) {
  DEV_ID = id; try { localStorage.setItem("opdash.device", id); } catch {}
  renderDevList(); renderDevPick(); renderDeviceInfo(DEV_STATUS[id] || {}); loadRemote(); refreshDevice();
}
function editDevice(d) {
  const f = $("#dev-form");
  f.id.value = d?.id || ""; f.name.value = d?.name || ""; f.host.value = d?.host || "";
  f.user.value = d?.user || "comma"; f.port.value = d?.port || 22; f.ssh_key.value = d?.ssh_key || "";
  f.auto_sync.checked = !!d?.auto_sync;
  $("#dev-save").textContent = d ? "Save device" : "Add device";
}

// ------------------------------------------------------------------ comma account
let CLOUD = null, CLOUD_DONGLE = null;
async function loadCloud(refresh = false) {
  const state = $("#cloud-state"), ul = $("#cloud-devs");
  ul.innerHTML = "";
  try { CLOUD = await api.get("/api/cloud" + (refresh ? "?refresh=1" : "")); } catch (e) { state.textContent = e.message; return; }
  $("#cloud-card").classList.toggle("hidden", !CLOUD.token_set || !!CLOUD.error);
  if (!CLOUD.token_set) { state.textContent = "Not signed in."; return; }
  if (CLOUD.error) { state.textContent = CLOUD.error; return; }
  state.textContent = `Signed in${CLOUD.user?.email ? " as " + CLOUD.user.email : ""} · ${CLOUD.devices.length} device${CLOUD.devices.length === 1 ? "" : "s"} on the account. Ticked devices are downloaded.`;
  const pick = CONFIG.config.cloud_devices || [];
  for (const d of CLOUD.devices) {
    const seen = d.last_athena_ping ? new Date(d.last_athena_ping * 1000) : null;
    const online = seen && Date.now() - seen < 5 * 60 * 1000;
    const cb = h("input", { type: "checkbox", checked: !pick.length || pick.includes(d.dongle_id) ? "" : null });
    cb.onchange = async () => {
      const all = CLOUD.devices.map((x) => x.dongle_id);
      let cur = (CONFIG.config.cloud_devices || []).length ? [...CONFIG.config.cloud_devices] : [...all];
      cur = cb.checked ? [...new Set([...cur, d.dongle_id])] : cur.filter((x) => x !== d.dongle_id);
      if (cur.length === all.length) cur = [];
      CONFIG.config = (await api.post("/api/config", { cloud_devices: cur })).config;
    };
    ul.append(h("li", {},
      h("span", { class: "dot" + (online ? " on" : ""), title: online ? "connected to comma" : "not connected to comma" }),
      h("div", { class: "grow" }, h("div", {}, (d.alias || d.dongle_id) + (d.lan_device ? "  · also on Wi-Fi" : "") + (d.prime ? "  · prime" : "")),
        h("div", { class: "sub" }, `${d.dongle_id}  ·  ${d.device_type || ""}` + (seen ? `  ·  last online ${seen.toLocaleString()}` : ""))),
      h("span", { class: "acts" }, h("label", { class: "chk", title: "Download this device's drives from comma" }, cb, "download"))));
  }
  const sel = $("#cloud-pick"); sel.innerHTML = "";
  for (const d of CLOUD.devices) sel.append(h("option", { value: d.dongle_id }, d.alias || d.dongle_id));
  if (!CLOUD.devices.some((d) => d.dongle_id === CLOUD_DONGLE)) CLOUD_DONGLE = CLOUD.devices[0]?.dongle_id || null;
  sel.value = CLOUD_DONGLE || "";
  sel.onchange = () => { CLOUD_DONGLE = sel.value; loadCloudRoutes(); };
  loadCloudRoutes();
}
async function loadCloudRoutes() {
  const tb = $("#cloud-table tbody");
  if (!CLOUD_DONGLE) { tb.innerHTML = ""; return; }
  tb.innerHTML = `<tr><td colspan="8" class="muted">Loading…</td></tr>`;
  try {
    const { routes } = await api.get("/api/cloud/routes?dongle=" + encodeURIComponent(CLOUD_DONGLE));
    tb.innerHTML = "";
    const cell = (r, kinds) => {
      const have = kinds.reduce((a, k) => Math.max(a, r.have[k] || 0), 0);
      const up = r.uploaded ? kinds.reduce((a, k) => Math.max(a, r.uploaded[k] || 0), 0) : null;
      const tot = r.segments;
      const st = kinds.length === 1 && r.stitched?.[kinds[0]];
      // same as the device table: a camera stitched into one video for the whole drive
      if (st && have >= tot) return h("td", { class: "have", title: `Stitched into one video (${st} segments). Segment files may have been cleaned up.` }, "✓ video");
      if (!have && up === 0) return h("td", { class: "none", title: "Not uploaded" }, "—");
      // got it some other way (e.g. over Wi-Fi from the device) though comma's servers don't have it
      if (have && up === 0) return h("td", { class: have >= tot ? "have" : "part", title: `${have} of ${tot} segments here (copied from the device; not on comma's servers)` },
        `${have}/${tot}` + (st ? " ✓" : ""));
      return h("td", { class: have >= (up ?? tot) ? "have" : have ? "part" : "none",
        title: up == null ? "Downloaded / segments. Uploaded count is known after the first download." : `${have} here, ${up} uploaded, ${tot} segments` },
        `${have}/${up == null ? tot : up}` + (st ? " ✓" : ""));
    };
    for (const r of routes) {
      const pull = (kinds) => api.post("/api/cloud/sync", { dongle: CLOUD_DONGLE, routes: [r.id], kinds }).then((j) => watchJob(j, () => loadCloudRoutes()));
      const sel = h("select", {}, h("option", { value: "" }, "Download…"),
        h("option", { value: "default" }, "Default set"), h("option", { value: "rlog" }, "rlog (if uploaded)"),
        h("option", { value: "fcamera" }, "Road camera (if uploaded)"), h("option", { value: "ecamera" }, "Wide camera (if uploaded)"),
        h("option", { value: "dcamera" }, "Driver camera (if uploaded)"), h("option", { value: "all" }, "Everything uploaded"));
      sel.onchange = () => {
        const v = sel.value; sel.value = "";
        if (!v) return;
        pull(v === "default" ? CONFIG.config.cloud_sync_files : v === "all" ? CONFIG.file_kinds : [v]);
      };
      const local = Object.values(r.have).some((x) => x > 0);
      tb.append(h("tr", { class: r.deleted ? "is-deleted" : "" },
        h("td", {}, local ? h("a", { href: "#/route/" + encodeURIComponent(r.key) }, r.id) : r.id, deletedTag(r),
          h("div", { class: "muted small" }, r.start_ms ? new Date(r.start_ms).toLocaleString() : "")),
        h("td", {}, String(r.segments)),
        cell(r, ["qlog", "rlog"]), cell(r, ["qcamera"]), cell(r, ["fcamera"]), cell(r, ["ecamera"]), cell(r, ["dcamera"]),
        h("td", {}, sel)));
    }
    if (!routes.length) tb.innerHTML = `<tr><td colspan="8" class="muted">No uploaded drives in the last ${CONFIG.config.cloud_days} days.</td></tr>`;
    $("#cloud-note").textContent = "Cells show downloaded / uploaded segments; ✓ video = stitched for the whole drive. If the device is on your network, its files are copied from it instead of comma's servers. comma limits how fast file lists can be read, so checking many drives takes a while.";
  } catch (e) {
    tb.innerHTML = ""; tb.append(h("tr", {}, h("td", { colspan: "8", class: "muted" }, e.message)));
  }
}

async function loadDeviceView() {
  loadDbc();
  await loadDevices();
  renderDevList(); renderDevPick();
  if (!$("#dev-form").host.value && !$("#dev-form").id.value) editDevice(null);
  $("#storage-cur").textContent = CONFIG.storage;
  if (!$("#storage-path").value) $("#storage-path").value = CONFIG.storage;
  const c = CONFIG.config, f = $("#cfg-form");
  for (const el of f.elements) {
    if (!el.name || !(el.name in c)) continue;
    if (el.type === "checkbox") el.checked = !!c[el.name]; else el.value = c[el.name];
  }
  const kc = $("#kind-checks"); kc.innerHTML = "";
  const nice = { qlog: "qlog (small logs)", rlog: "rlog (full logs)", qcamera: "qcamera (low-res video)", fcamera: "fcamera (road, ~40 MB/min)", ecamera: "ecamera (wide)", dcamera: "dcamera (driver)" };
  for (const k of CONFIG.file_kinds) kc.append(h("label", { class: "chk" }, h("input", { type: "checkbox", value: k, checked: c.sync_files.includes(k) ? "" : null }), nice[k] || k));
  const ck = $("#cloud-kind-checks"); ck.innerHTML = "";
  for (const k of CONFIG.file_kinds) ck.append(h("label", { class: "chk" }, h("input", { type: "checkbox", value: k, checked: (c.cloud_sync_files || []).includes(k) ? "" : null }), nice[k] || k));
  const cf = $("#cloud-form");
  cf.cloud_days.value = c.cloud_days; cf.cloud_auto_sync.checked = !!c.cloud_auto_sync; cf.cloud_parallel.value = c.cloud_parallel || 6;
  $("#cloud-token").placeholder = c.comma_token_set ? "Token saved. Paste a new one to replace it." : "Paste access token";
  loadCloud();
  $("#schema-note").textContent = CONFIG.schema ? "Log schema is cached locally." : "Log schema not fetched yet — it is pulled from the device on first sync.";
  refreshDevice();
  loadRemote();
  loadDeleted();
  loadEncoders();
}
// ------------------------------------------------------------------ deleted drives
const deletedTag = (r) => r.deleted ? h("span", { class: "tag red", title: "You deleted this drive from this computer, so syncing skips it. Pulling it here downloads it again and takes it off the deleted list." }, "deleted") : null;
async function loadDeleted() {
  const box = $("#deleted-list"), all = $("#deleted-restore-all");
  try {
    const { deleted, names = {} } = await api.get("/api/deleted");
    box.innerHTML = "";
    all.classList.toggle("hidden", deleted.length < 2);
    if (!deleted.length) { box.textContent = "None. Drives you delete with “Delete local copy” or the Delete button on the drives page show up here."; return; }
    const restore = async (body) => { await api.post("/api/deleted/restore", body); loadDeleted(); loadRemote(); loadCloudRoutes?.(); };
    for (const d of deleted) {
      const when = d.start_ms ? new Date(d.start_ms).toLocaleString() : d.route;
      const bits = [d.duration_s ? fmtDur(d.duration_s) : null, d.distance_m ? fmtDist(d.distance_m) : null].filter(Boolean).join(" · ");
      box.append(h("div", { class: "deleted-row" },
        h("div", {}, h("b", {}, when), " ", h("span", { class: "muted" }, names[d.dongle] || d.dongle),
          h("div", { class: "mono muted small" }, d.route + (bits ? "  ·  " + bits : "") + "  ·  deleted " + new Date(d.at * 1000).toLocaleDateString())),
        h("button", { class: "btn ghost sm", type: "button", onclick: () => restore({ keys: [d.key] }) }, "Restore")));
    }
    all.onclick = () => { if (confirm(`Restore all ${deleted.length} deleted drives? The next sync downloads them again.`)) restore({ all: true }); };
  } catch (e) { box.textContent = e.message; }
}

async function loadRemote() {
  const tb = $("#remote-table tbody"); tb.innerHTML = `<tr><td colspan="9" class="muted">Loading…</td></tr>`;
  try {
    if (!DEV_ID) { tb.innerHTML = `<tr><td colspan="9" class="muted">Add a device to see the drives on it.</td></tr>`; $("#remote-note").textContent = ""; return; }
    const { routes, at } = await api.get("/api/device/routes" + devQ(DEV_ID));
    tb.innerHTML = "";
    const cell = (r, kinds) => {
      const have = kinds.reduce((s, k) => s + (r.have[k] || 0), 0), tot = kinds.reduce((s, k) => s + (r.total[k] || 0), 0);
      if (!tot) return h("td", { class: "none" }, "—");
      const st = kinds.length === 1 && r.stitched?.[kinds[0]];
      if (st && have >= tot) return h("td", { class: "have", title: `Stitched into one video (${st} segments). Segment files may have been cleaned up.` }, "✓ video");
      return h("td", { class: have >= tot ? "have" : have ? "part" : "none", title: st ? `${st} segments already in the stitched video` : "" },
        `${have}/${tot}` + (st ? " ✓" : ""));
    };
    for (const r of routes) {
      const pull = (kinds) => api.post("/api/device/sync", { device: DEV_ID, routes: [r.id], kinds }).then((j) => watchJob(j, () => loadRemote()));
      const sel = h("select", {}, h("option", { value: "" }, "Pull…"),
        h("option", { value: "default" }, "Default set"), h("option", { value: "rlog" }, "rlog"),
        h("option", { value: "fcamera" }, "Road camera (full)"), h("option", { value: "ecamera" }, "Wide camera"),
        h("option", { value: "dcamera" }, "Driver camera"), h("option", { value: "all" }, "Everything"));
      sel.onchange = () => {
        const v = sel.value; sel.value = "";
        if (!v) return;
        pull(v === "default" ? CONFIG.config.sync_files : v === "all" ? CONFIG.file_kinds : [v]);
      };
      tb.append(h("tr", { class: r.deleted ? "is-deleted" : "" },
        h("td", {}, r.deleted ? r.id : h("a", { href: "#/route/" + encodeURIComponent(r.key) }, r.id), deletedTag(r),
          h("div", { class: "muted small" }, new Date(r.mtime * 1000).toLocaleString())),
        h("td", {}, String(r.segments)),
        h("td", {}, fmtBytes(Object.values(r.bytes).reduce((a, b) => a + b, 0))),
        cell(r, ["qlog", "rlog"]), cell(r, ["qcamera"]), cell(r, ["fcamera"]), cell(r, ["ecamera"]), cell(r, ["dcamera"]),
        h("td", {}, sel)));
    }
    if (!routes.length) tb.innerHTML = `<tr><td colspan="9" class="muted">No drives on the device.</td></tr>`;
    $("#remote-note").textContent = at ? `Listed ${new Date(at * 1000).toLocaleTimeString()}. Cells show downloaded / on device segments.` : "";
  } catch (e) {
    tb.innerHTML = ""; tb.append(h("tr", {}, h("td", { colspan: "9", class: "muted" }, "Can't reach the device: " + e.message)));
  }
}
// ------------------------------------------------------------------ folder picker
const FD = { cur: "", resolve: null };
async function fdOpen(start) {
  const dlg = $("#folder-dlg");
  await fdGo(start || "");
  dlg.showModal();
  return new Promise((res) => { FD.resolve = res; });
}
async function fdGo(path) {
  try {
    const d = await api.get("/api/fs/list?path=" + encodeURIComponent(path));
    FD.cur = d.path; FD.parent = d.parent;
    $("#fd-path").value = d.path;
    const roots = $("#fd-roots"); roots.innerHTML = "";
    for (const r of d.roots) roots.append(h("button", { type: "button", onclick: () => fdGo(r) }, r));
    const ul = $("#fd-list"); ul.innerHTML = "";
    for (const name of d.dirs) ul.append(h("li", { onclick: () => fdGo(d.path.replace(/[\\/]$/, "") + (d.path.includes("\\") ? "\\" : "/") + name) }, name));
    if (!d.dirs.length) ul.append(h("li", { class: "empty" }, "No subfolders"));
  } catch (e) { alert(e.message); }
}
function fdClose(val) { $("#folder-dlg").close(); FD.resolve?.(val); FD.resolve = null; }
function initFolderPicker() {
  $("#fd-up").onclick = () => FD.parent && fdGo(FD.parent);
  $("#fd-path").onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); fdGo(e.target.value); } };
  $("#fd-ok").onclick = () => fdClose(FD.cur);
  $("#fd-cancel").onclick = () => fdClose(null);
  $("#folder-dlg").addEventListener("cancel", () => fdClose(null));
  $("#fd-mk").onclick = async () => {
    const name = $("#fd-new").value.trim(); if (!name) return;
    try { const r = await api.post("/api/fs/mkdir", { path: FD.cur, name }); $("#fd-new").value = ""; fdGo(r.path); }
    catch (e) { alert(e.message); }
  };
  $$("[data-browse]").forEach((b) => b.onclick = async () => {
    const input = $("#" + b.dataset.browse);
    const p = await fdOpen(input.value || CONFIG.storage);
    if (p) input.value = p;
  });
}

function initDeviceUi() {
  initFolderPicker();
  $("#dbc-save").onclick = async () => { CONFIG.config = (await api.post("/api/config", { dbc: $("#dbc-choice").value })).config; loadDbc(); };
  $("#dbc-fetch").onclick = async () => { const j = await api.post("/api/dbc/fetch"); watchJob(j, loadDbc); };
  $("#dbc-cars-save").onclick = async () => {
    const m = {};
    for (const cb of $$("#dbc-cars input[type=checkbox]")) if (cb.checked) (m[cb.dataset.car] = m[cb.dataset.car] || []).push(cb.dataset.file);
    const r = await api.post("/api/dbc/custom", { custom_cars: m, reparse: $("#dbc-cars-reparse").checked });
    $("#dbc-cars-note").textContent = r.queued ? `Saved. Re-parsing ${r.queued} drive${r.queued === 1 ? "" : "s"}.` : "Saved.";
    loadDbc();
  };
  $("#storage-save").onclick = async () => {
    const path = $("#storage-path").value.trim();
    try {
      const r = await api.post("/api/storage", { path, move: $("#storage-move").checked });
      const done = async () => { CONFIG = await api.get("/api/config"); loadDeviceView(); };
      if (r.job) watchJob(r.job, done); else done();
    } catch (e) { alert(e.message); }
  };
  $("#import-go").onclick = async () => {
    const path = $("#import-path").value.trim();
    if (!path) return alert("Choose a folder to import from.");
    try {
      const j = await api.post("/api/import", { path, dongle: $("#import-dongle").value.trim(), move: $("#import-move").checked });
      watchJob(j, (x) => { if (x.status === "done") alert(`Imported ${x.result?.files ?? 0} files. Open each drive and parse it to see its stats.`); });
    } catch (e) { alert(e.message); }
  };
  $("#cfg-form").onsubmit = async (e) => {
    e.preventDefault();
    const f = e.target, body = {};
    for (const el of f.elements) {
      if (!el.name) continue;
      body[el.name] = el.type === "checkbox" ? el.checked : el.type === "number" ? +el.value : el.value.trim();
    }
    body.sync_files = $$("#kind-checks input").filter((x) => x.checked).map((x) => x.value);
    CONFIG.config = (await api.post("/api/config", body)).config;
    refreshDevice(); loadRemote(); loadEncoders();
  };
  $("#dev-form").onsubmit = async (e) => {
    e.preventDefault();
    const f = e.target;
    const body = { id: f.id.value, name: f.name.value.trim(), host: f.host.value.trim(), user: f.user.value.trim(),
                   port: +f.port.value || 22, ssh_key: f.ssh_key.value.trim(), auto_sync: f.auto_sync.checked };
    try {
      const { device } = await api.post("/api/devices", body);
      await loadDevices(); editDevice(DEVICES.find((d) => d.id === device.id)); selectDevice(device.id);
    } catch (err) { alert(err.message); }
  };
  $("#dev-new").onclick = () => editDevice(null);
  $("#dev-reboot").onclick = async () => {
    const d = DEVICES.find((x) => x.id === DEV_ID); if (!d) return;
    if (!confirm(`Reboot ${d.label}? It's offline for about a minute.`)) return;
    const note = $("#dev-diag-note");
    try {
      await api.post("/api/device/reboot", { device: DEV_ID });
      note.textContent = "Rebooting… checking Wi-Fi when it's back.";
      for (let i = 0; i < 40; i++) {
        await new Promise((r) => setTimeout(r, 5000));
        try {
          const w = await api.get("/api/device/wifi" + devQ(DEV_ID));
          if (w.band) { note.textContent = `Back up on ${w.ssid}: ${w.band}, channel ${w.channel}, signal ${w.signal}%` + (w.band === "2.4 GHz" ? " (2.4 GHz has been unreliable for this device)" : ""); refreshDevice(); return; }
        } catch {}
      }
      note.textContent = "The device hasn't come back after 3 minutes.";
    } catch (e) { note.textContent = e.message; }
  };
  $("#dev-diag").onclick = async () => {
    const note = $("#dev-diag-note"), pre = $("#dev-diag-out");
    note.textContent = "Running (about a minute: pings, a data-transfer test, then checks on the device)…"; $("#dev-diag").disabled = true;
    try {
      const r = await api.get("/api/device/diag" + devQ(DEV_ID));
      pre.textContent = `# ping from this computer to ${r.host} (small packets)\n${r.ping || "(no ping)"}\n\n` +
        `# full-size packets (1472 bytes, not split)\n${r.ping_big || "(no ping)"}\n\n# bulk data from the device over ssh\n${(r.bulk || []).join("\n")}\n\n` +
        `# on the device (ssh round trip ${r.ssh_seconds} s)\n` + (r.error ? "ERROR: " + r.error : r.device);
      pre.classList.remove("hidden"); window.__diag = r; note.textContent = "";
    } catch (e) { note.textContent = e.message; }
    $("#dev-diag").disabled = false;
  };
  $("#dev-pick").onchange = (e) => selectDevice(e.target.value);
  $("#cloud-token-save").onclick = async () => {
    const t = $("#cloud-token").value.trim(); if (!t) return;
    await api.post("/api/cloud/token", { token: t }); $("#cloud-token").value = "";
    CONFIG = await api.get("/api/config"); loadDeviceView();
  };
  $("#cloud-token-clear").onclick = async () => {
    if (!confirm("Remove the saved comma token from opdash?")) return;
    await api.post("/api/cloud/token", { token: "" }); CONFIG = await api.get("/api/config"); loadDeviceView();
  };
  $("#cloud-form").onsubmit = async (e) => {
    e.preventDefault();
    const f = e.target;
    CONFIG.config = (await api.post("/api/config", {
      cloud_days: +f.cloud_days.value || 30, cloud_auto_sync: f.cloud_auto_sync.checked,
      cloud_parallel: Math.max(1, Math.min(16, +f.cloud_parallel.value || 6)),
      cloud_sync_files: $$("#cloud-kind-checks input").filter((x) => x.checked).map((x) => x.value) })).config;
    loadCloudRoutes();
  };
  $("#cloud-sync-now").onclick = async () => { const j = await api.post("/api/cloud/sync", {}); watchJob(j, () => { loadCloudRoutes(); }); };
  $("#refresh-cloud").onclick = () => loadCloud(true);
  $("#refresh-remote").onclick = loadRemote;
  $("#fetch-schema").onclick = async () => { const j = await api.post("/api/device/schema"); watchJob(j, async () => { CONFIG = await api.get("/api/config"); loadDeviceView(); }); };
  $("#sync-now").onclick = async () => {
    try {
      if (!DEVICES.length) await loadDevices();
      const after = () => { if (!$("#view-drives").classList.contains("hidden")) loadDrives(); };
      const jobs = DEVICES.map((d) => api.post("/api/device/sync", { device: d.id }));
      if (CONFIG.config.comma_token_set) jobs.push(api.post("/api/cloud/sync", {}));
      if (!jobs.length) throw new Error("Add a device on the Device tab, or sign in to your comma account there.");
      for (const j of await Promise.all(jobs)) watchJob(j, after);
    }
    catch (e) { alert(e.message); }
  };
}

// ================================================================== boot
(async function boot() {
  CONFIG = await api.get("/api/config");
  unit = ls.get("unit", CONFIG.config.speed_unit || "mph");
  initRouteUi(); initDeviceUi(); initBulk();
  window.addEventListener("hashchange", route);
  route(); pollJobs(); refreshDevice();
  setInterval(() => refreshDevice(), 30000);
  systemCheck();
})();

// Banner when something opdash needs (ffmpeg, ssh, pycapnp, ...) isn't installed
async function systemCheck() {
  let checks;
  try { ({ checks } = await api.get("/api/system/check")); } catch { return; }
  const bad = checks.filter((c) => !c.ok);
  document.getElementById("syscheck")?.remove();
  if (!bad.length) return;
  const box = h("div", { id: "syscheck", class: "syscheck" },
    h("b", {}, "Missing on this computer: "),
    ...bad.map((c, i) => h("span", { title: c.detail }, (i ? " · " : "") + `${c.name} (${c.needed_for})`,
      c.fix ? h("code", {}, c.fix) : null)),
    h("button", { class: "ghost", onclick: () => systemCheck() }, "Check again"),
    h("button", { class: "ghost", onclick: () => box.remove() }, "✕"));
  document.body.prepend(box);
}
