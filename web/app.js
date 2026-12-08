// SPDX-License-Identifier: AGPL-3.0-or-later  (see licenses.html; the map data is ODbL, © OpenStreetMap contributors)
/* EV Range Risk map: loads road geometry once, asks the local server to score a scenario,
   and recolors every road piece by the battery margin left after a charger -> here -> charger trip.
   As a static site (pipeline/export_static.py writes data/static.json), a Web Worker computes the map
   in the browser instead (worker.js + compute.js). The Trip section's "From a start" tab scores every road
   for a trip from one point instead; it has no reserve, and roads you can't reach aren't colored. */
const $ = (id) => document.getElementById(id);
const LB = 0.453592;

// Risk tiers (dark-mode status palette) — always shown with a text label.
const TIERS = [
  { key: 'ok', label: 'Comfortable', note: '25%+ battery to spare', color: [12, 163, 12] },
  { key: 'tight', label: 'Tight', note: '10–25% to spare', color: [250, 178, 25] },
  { key: 'vtight', label: 'Very tight', note: '0–10% to spare', color: [236, 131, 90] },
  { key: 'cant_return', label: "Can't get back", note: 'reachable, but not round trip', color: [208, 59, 59] },
  { key: 'cant_reach', label: "Can't reach", note: 'not even one way', color: [144, 133, 233] },
  { key: 'no_route', label: 'No road route', note: 'disconnected from the network', color: [92, 91, 87] },
];
const LEVEL_COLOR = { dc: [57, 135, 229], l2: [158, 197, 244], l1: [240, 239, 236], rv: [213, 81, 129] };
const LEVEL_NAME = { dc: 'DC fast', l2: 'Level 2', l1: 'Level 1', rv: 'RV park / campground' };
const EXCLUDED_COLOR = [235, 40, 40];

// chargers the user switched off (by station id, so the list survives a data rebuild)
// saved settings: tolerate anything (a corrupt or hand-edited entry must not stop the page loading, and
// localStorage itself throws when the browser blocks site storage: then settings just aren't kept)
function stored(key) {
  try { return localStorage.getItem(key); } catch (e) { return null; }
}
function store(key, value) {
  try { localStorage.setItem(key, value); } catch (e) { /* storage blocked or full */ }
}
function loadSaved(key, fallback) {
  try {
    const v = JSON.parse(stored(key));
    return v ?? fallback;
  } catch (e) {
    return fallback;
  }
}
// Basemap: OpenFreeMap's dark style (OpenStreetMap data, free, no key). Its host must stay in the Content
// Security Policy (TILES in evmap/web.py).
const BASEMAP_STYLE = 'https://tiles.openfreemap.org/styles/dark';

// the lon/lat box the map (and the server, MAP_BOUNDS in evmap/scenario.py) accepts
const MAP_BOUNDS = [[-180, 15], [-45, 73]];
// the first view: the contiguous United States
const START_VIEW = [[-124.8, 24.4], [-66.9, 49.4]];
const inBounds = (lon, lat) => Number.isFinite(lon) && Number.isFinite(lat)
  && lon >= MAP_BOUNDS[0][0] && lon <= MAP_BOUNDS[1][0] && lat >= MAP_BOUNDS[0][1] && lat <= MAP_BOUNDS[1][1];
const excluded = new Set([loadSaved('evrisk.excluded', [])].flat().filter((id) => typeof id === 'string'));
let exclVersion = 0, stIndex = new Map();

// code (0..200 = margin% + 100, 254 can't reach, 255 no route) -> RGBA lookup
const LUT = new Uint8Array(256 * 4);
const LUT_TRIP = new Uint8Array(256 * 4);   // a trip from a start: roads you can't reach get no color at all
function tierOfCode(c) {
  if (c === 255) return 5;
  if (c === 254) return 4;
  const p = c - 100;
  return p < 0 ? 3 : p < 10 ? 2 : p < 25 ? 1 : 0;
}

// The key's colors can be changed in Settings (kept in evrisk.colors as hex); the map, the key, road details
// and the screenshot all follow them.
const DEFAULT_COLORS = TIERS.map((t) => t.color.slice());
const toHex = (c) => '#' + c.map((v) => v.toString(16).padStart(2, '0')).join('');
const fromHex = (h) => [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16));
const isHex = (h) => typeof h === 'string' && /^#[0-9a-f]{6}$/i.test(h);
function buildLuts() {
  for (let c = 0; c < 256; c++) {
    const t = TIERS[tierOfCode(c)];
    // comfortable roads recede so risk stands out
    LUT.set([...t.color, c === 255 ? 140 : tierOfCode(c) === 0 ? 120 : 255], c * 4);
  }
  LUT_TRIP.set(LUT);
  LUT_TRIP[254 * 4 + 3] = 0;
  LUT_TRIP[255 * 4 + 3] = 0;
}
// Key colors are turned off for now (with initKeyColors() in init() and the Settings rows in index.html),
// so colors saved earlier are not applied either.
// {
//   const saved = loadSaved('evrisk.colors', null);
//   if (Array.isArray(saved) && saved.length === TIERS.length && saved.every(isHex)) {
//     saved.forEach((h, i) => { TIERS[i].color = fromHex(h); });
//   }
// }
buildLuts();
const TRIP_TIERS = 4;            // tiers a trip's key lists (the rest aren't drawn)

let vehicles = [], stations = [], geom = null, lastMeta = null, codes = null;
let selectedPaths = [], selectedStops = [], activeSet = new Map(), deckOverlay, map;
// trip start point {lon, lat}; on the static site also where it sits on the road graph: {piece, end} (one end of
// a road piece) or {station, stationId} (a charger)
let start = null, picking = false, pickedAt = 0;

// the panel's scenario inputs (the key color pickers in Settings are kept apart, in evrisk.colors)
const PANEL_FIELDS = '#panel input:not([type=color]), #panel select';

const NOTES = {
  map: ['25%+ battery to spare', '10–25% to spare', '0–10% to spare', 'reachable, but not round trip', 'not even one way', 'disconnected from the network'],
  trip: ['25%+ battery left at the next charger', '10–25% left', '0–10% left', 'reachable, but no charger after it', 'not reachable from your start', 'disconnected from your start'],
};

const DEFAULTS = {
  // matched by make and model (labels carry EPA miles, which change with the data); that year, else the newest
  vehicle: { make: 'Tesla', model: 'Model Y Long Range AWD', year: 2026 },
  trip: { charge_to_pct: 100, reserve_pct: 0, speed_pct: 100, payload_lb: 300 },
  weather: { mode: 'avg', month: 1, manual_f: 20 },
  chargers: { by: 'level', min_kw: 50, dc: true, l2: true, l1: false, rv: false, restricted: false, l2_hours: 2, l1_hours: 12,
              rel: 'any', show: true },
};

// ------------------------------------------------------------------ units
// The server, the data and the scenario all work in US units. The mi / km switch only changes what the page
// shows and what you type: each unit field keeps its US value (canon), so switching back and forth never
// drifts a number. Metric also means Wh/km, °C and metres; weight has a switch of its own (lb / kg).
const KM_PER_MI = 1.609344, M_PER_FT = 0.3048;
let metric = false, kgMode = false;
const canon = {};                // field id -> its value in US units
const UNIT_FIELDS = {
  vWh: { us: 'Wh/mi @60', si: 'Wh/km @97', toSi: (x) => x / KM_PER_MI, fromSi: (x) => x * KM_PER_MI, dp: 0, step: [5, 3],
         tip: ['Battery energy per mile at ~60 mph on flat ground, mild weather', 'Battery energy per km at ~97 km/h on flat ground, mild weather'] },
  vMass: { us: 'Weight lb', si: 'Weight kg', toSi: (x) => x * LB, fromSi: (x) => x / LB, dp: 0, step: [50, 25], mass: true },
  tPayload: { us: 'Payload lb', si: 'Payload kg', toSi: (x) => x * LB, fromSi: (x) => x / LB, dp: 0, step: [50, 25], mass: true },
  wManual: { us: '°F everywhere', si: '°C everywhere', toSi: (f) => (f - 32) * 5 / 9, fromSi: (c) => c * 9 / 5 + 32, dp: 1, step: [5, 1] },
};
const roundTo = (x, dp) => Math.round(x * 10 ** dp) / 10 ** dp;
const siOf = (f) => (f.mass ? kgMode : metric);     // is this field shown in metric units now?
const ml = () => (kgMode ? 'kg' : 'lb');
function showField(id) {
  const f = UNIT_FIELDS[id], v = canon[id];
  $(id).value = Number.isFinite(v) ? String(roundTo(siOf(f) ? f.toSi(v) : v, f.dp)) : '';
}
function setField(id, usValue) { canon[id] = +usValue; showField(id); }
function readField(id) {
  const x = +$(id).value;
  canon[id] = siOf(UNIT_FIELDS[id]) ? UNIT_FIELDS[id].fromSi(x) : x;
}
// display conversions from US values, and the unit names
const U = {
  dist: (mi) => (metric ? mi * KM_PER_MI : mi), dl: () => (metric ? 'km' : 'mi'),
  elev: (ft) => (metric ? ft * M_PER_FT : ft), el: () => (metric ? 'm' : 'ft'),
  temp: (f) => (metric ? (f - 32) * 5 / 9 : f), tl: () => (metric ? '°C' : '°F'),
  per: (whPerMi) => (metric ? whPerMi / KM_PER_MI : whPerMi), pl: () => (metric ? 'Wh/km' : 'Wh/mi'),
};
// a vehicle's label, with its EPA range in km when metric
const vLabel = (v) => (metric ? v.label.replace(/ - (\d+) mi EPA$/, (m, n) => ` - ${Math.round(n * KM_PER_MI)} km EPA`) : v.label);
// no saved choice: miles where roads are signed in miles (and plain "en"), km elsewhere
function defaultUnits() {
  const lang = navigator.language || 'en-US';
  return /^en$/i.test(lang) || /-(US|GB|LR|MM)$/i.test(lang) ? 'mi' : 'km';
}
let scaleCtl = null;
// each unit field's label, tip and step for the units it's shown in now, and its value again
function showUnitFields() {
  for (const [id, f] of Object.entries(UNIT_FIELDS)) {
    const lab = id === 'wManual' ? $('wManualL') : $(id).closest('label');
    const si = siOf(f);
    lab.firstChild.nodeValue = si ? f.si : f.us;
    if (f.tip) lab.title = f.tip[si ? 1 : 0];
    $(id).step = f.step[si ? 1 : 0];
    showField(id);
  }
}
function setMassUnit(u) {
  kgMode = u === 'kg';
  document.querySelectorAll('#uMass button').forEach((b) => b.classList.toggle('on', b.dataset.v === u));
  showUnitFields();
}
function setUnits(u) {
  metric = u === 'km';
  document.querySelectorAll('#uSys button').forEach((b) => b.classList.toggle('on', b.dataset.v === u));
  showUnitFields();
  const y = +$('vYear').value, mk = $('vMake').value;
  for (const o of $('vModel').options) {
    const v = vehicles[+o.value];
    if (v) o.textContent = vLabel(v).replace(`${y} ${mk} `, '');
  }
  const v = vehicles[+$('vModel').value];
  if (v) vehicleNote(v);
  if (scaleCtl) scaleCtl.setUnit(metric ? 'metric' : 'imperial');
}

// ------------------------------------------------------------------ data loading
// fetch with a byte-progress callback
async function fetchBuf(url, onProgress) {
  const r = await fetch(url);
  if (!r.ok) throw new Error(`${url}: ${r.status}`);
  const total = +r.headers.get('Content-Length') || 0;   // the server sends files uncompressed
  if (!r.body || !onProgress || !total) return r.arrayBuffer();
  const reader = r.body.getReader();
  let out = new Uint8Array(total);
  let got = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    if (got + value.length > out.length) { const bigger = new Uint8Array((got + value.length) * 2); bigger.set(out); out = bigger; }
    out.set(value, got); got += value.length;
    onProgress(got, total);
  }
  return got === out.length ? out.buffer : out.slice(0, got).buffer;
}

// Views into a geometry file: [u32 header length][header: E paths, V vertices, extra...][E+1 path starts]
// [V lon/lat pairs]. Sizes that don't fit the file throw (typed-array views are bounds-checked); the path
// starts must also never decrease and stay within V, or painting would loop billions of times or allocate
// gigabytes for a corrupt or tampered file.
function parseGeom(buf) {
  const hlen = new Uint32Array(buf, 0, 1)[0];
  if (hlen < 2) throw new Error('geometry header is too short');
  const hdr = new Uint32Array(buf, 4, hlen);
  const E = hdr[0], V = hdr[1], extra = Array.from(hdr.slice(2));
  const sOff = 4 + hlen * 4;
  const starts = new Uint32Array(buf, sOff, E + 1);
  const pos = new Float32Array(buf, sOff + (E + 1) * 4, V * 2);
  for (let i = 0; i < E; i++) if (starts[i] > starts[i + 1]) throw new Error('geometry path starts decrease');
  if (starts[E] > V) throw new Error('geometry paths run past the vertex list');
  return { E, V, extra, starts, pos };
}

async function loadGeom() {
  const mb = (x) => (x / 1e6).toFixed(0);
  const progress = (got, total) => { $('loading').textContent = `Loading road network… ${mb(got)} of ${mb(total)} MB`; };
  let buf;
  if (STATIC && STATIC.geom) {
    buf = await staticGeom(progress);
  } else if (STATIC) {                     // an export from before the geometry went out as arrays
    const u8 = await staticFile('geom.bin', progress);
    buf = u8.byteOffset === 0 && u8.byteLength === u8.buffer.byteLength ? u8.buffer : u8.slice().buffer;
  } else {
    buf = await fetchBuf('data/geom.bin', progress);
  }
  const g = parseGeom(buf);
  g.breaks = g.extra;
  return g;
}

// ------------------------------------------------------------------ zoom-tiered road tiles
// Tier 0 (highways) is geom.bin, always loaded. Rural/forest roads and residential streets come in
// tiles that load for the visible area once you zoom in far enough.
const STREET_ZOOM = 10;
let TIERS_META = [];             // [{name, prefix, deg, minzoom, chunks: Map(cid -> [cid, first, count])}]
const chunks = new Map();        // "prefix_cid" -> layer data; kept until the scenario changes
const chunkLoading = new Set();
const TIER_WIDTH = { r: 1.2, s: 0.8 };
const TIER_LABEL = { r: 'Loading rural & forest roads…', s: 'Loading local streets…' };
const MAX_VERTS = 60e6;          // safety cap (~1 GB) on tile vertices held in the page
const LOADERS = 6;               // parallel tile requests (the browser allows 6 per host)
let tileVerts = 0;

function tileBox(t, cid) {       // [west, south, east, north] of a tile
  const x = Math.floor(cid / 10000), y = cid % 10000;
  return [x * t.deg - 180, y * t.deg - 90, (x + 1) * t.deg - 180, (y + 1) * t.deg - 90];
}
function viewBox(pad) {
  const b = map.getBounds(), w = b.getEast() - b.getWest(), h = b.getNorth() - b.getSouth();
  return [b.getWest() - w * pad, b.getSouth() - h * pad, b.getEast() + w * pad, b.getNorth() + h * pad];
}
const hits = (a, b) => a[0] <= b[2] && a[2] >= b[0] && a[1] <= b[3] && a[3] >= b[1];

// tiles for the current view (pad = extra fraction of the view on each side), nearest the center first
function visibleTiles(pad = 0) {
  const out = [];
  if (!TIERS_META.length) return out;
  const v = viewBox(pad), z = map.getZoom(), c = map.getCenter();
  for (const t of TIERS_META) {
    if (z < t.minzoom) continue;
    const d = t.deg;
    for (let x = Math.floor((v[0] + 180) / d); x <= Math.floor((v[2] + 180) / d); x++)
      for (let y = Math.floor((v[1] + 90) / d); y <= Math.floor((v[3] + 90) / d); y++) {
        const cid = x * 10000 + y;
        if (!t.chunks.has(cid)) continue;
        const dist = Math.hypot((x + 0.5) * d - 180 - c.lng, (y + 0.5) * d - 90 - c.lat) / d;
        out.push({ key: `${t.prefix}_${cid}`, dist });
      }
  }
  return out.sort((a, b) => a.dist - b.dist).map((o) => o.key);
}

// One shared queue: every map move re-sorts it to what's on screen now (plus a ring around it, loaded
// last), so panning quickly never waits on tiles you've already left.
let tileQueue = [], loadersBusy = 0, tilesDone = 0, tilesTotal = 0, renderTimer = null;
function updateChunks() {
  const want = visibleTiles(0), ring = visibleTiles(0.5);
  const seen = new Set(), q = [];
  for (const k of [...want, ...ring]) if (!seen.has(k) && !chunks.has(k) && !chunkLoading.has(k)) { seen.add(k); q.push(k); }
  tileQueue = q;
  const shown = want.filter((k) => !chunks.has(k)).length;
  tilesTotal = tilesDone + shown;
  if (shown) showProgress(TIER_LABEL[want.find((k) => !chunks.has(k))[0]], (100 * tilesDone) / tilesTotal);
  while (loadersBusy < LOADERS && tileQueue.length) loadNext();
  render();
}
async function loadNext() {
  loadersBusy++;
  while (tileQueue.length) {
    const k = tileQueue.shift();
    if (chunks.has(k) || chunkLoading.has(k)) continue;
    chunkLoading.add(k);
    try {
      const g = parseGeom(await fetchBuf(`data/chunks/${k}.bin`));
      const t = TIERS_META.find((m) => m.prefix === k[0]);
      const ld = { tier: k[0], from: g.extra[0], starts: g.starts, pos: g.pos, colors: new Uint8Array(g.V * 4),
                   version: 0, box: tileBox(t, +k.slice(2)), verts: g.V, lastUsed: performance.now() };
      paint(ld);
      chunks.set(k, ld);
      tileVerts += g.V;
    } catch (e) { /* missing tile: skip */ } finally {
      chunkLoading.delete(k);
      tilesDone++;
      if (tilesDone <= tilesTotal) showProgress(TIER_LABEL[k[0]], (100 * tilesDone) / Math.max(1, tilesTotal));
      clearTimeout(renderTimer);
      renderTimer = setTimeout(render, 30);   // batch tiles that land together into one redraw
    }
  }
  if (--loadersBusy === 0) {
    tilesDone = tilesTotal = 0;
    if (!computing) hideProgress();
    capTiles();
    render();
  }
}
// tiles stay loaded until the scenario changes; this only kicks in if the page would hold ~1 GB of roads
function capTiles() {
  if (tileVerts <= MAX_VERTS) return;
  const v = viewBox(0.5);
  for (const [k, ld] of [...chunks.entries()].sort((a, b) => a[1].lastUsed - b[1].lastUsed)) {
    if (tileVerts <= MAX_VERTS * 0.8) break;
    if (hits(ld.box, v)) continue;
    chunks.delete(k); tileVerts -= ld.verts;
  }
}
// new scenario: keep (and repaint) only the tiles around the current view
function dropOffscreenTiles() {
  const v = viewBox(0.5);
  for (const [k, ld] of chunks) if (!hits(ld.box, v)) { chunks.delete(k); tileVerts -= ld.verts; }
}

// ------------------------------------------------------------------ progress bar
function showProgress(text, pct) {
  $('progress').hidden = false;
  $('progressTxt').textContent = pct == null ? text : `${text} ${Math.round(pct)}%`;
  $('progressBar').style.width = `${Math.max(2, Math.min(100, pct || 0))}%`;
}
function hideProgress() { $('progress').hidden = true; }

// deck.gl rebuilds a layer's GPU buffers (path tessellation of every vertex) whenever `data` is a new
// object, so each road layer keeps one data object for its lifetime. A recolor swaps in a new color
// buffer, which deck uploads on its own without re-tessellating the paths.
function layerData(ld) {
  return ld.data || (ld.data = { length: ld.starts.length - 1, startIndices: ld.starts,
    attributes: { getPath: { value: ld.pos, size: 2 }, getColor: { value: ld.colors, size: 4 } } });
}

function paint(ld) {
  const { starts, from, ids } = ld;         // ids: the road piece of each line, when they aren't from, from + 1, ...
  const colors = new Uint8Array(ld.colors.length);
  const n = starts.length - 1;
  const lut = lastMeta?.start ? LUT_TRIP : LUT;
  for (let i = 0; i < n; i++) {
    const c = codes ? codes[ids ? ids[i] : from + i] : 255;
    const o = c * 4, r = lut[o], gg = lut[o + 1], b = lut[o + 2], a = codes ? lut[o + 3] : 60;
    for (let k = starts[i] * 4, e = starts[i + 1] * 4; k < e; k += 4) {
      colors[k] = r; colors[k + 1] = gg; colors[k + 2] = b; colors[k + 3] = a;
    }
  }
  ld.colors = colors;
  if (ld.data) ld.data.attributes.getColor = { value: colors, size: 4 };
  ld.version++;
}

// ------------------------------------------------------------------ vehicle UI
function fillSelect(sel, items, value) {
  sel.innerHTML = items.map((x) => `<option value="${esc(x.value ?? x)}">${esc(x.text ?? x)}</option>`).join('');
  if (value !== undefined && [...sel.options].some((o) => o.value === String(value))) sel.value = String(value);
}
function onYear(keepMake) {
  const y = +$('vYear').value;
  const makes = [...new Set(vehicles.filter((v) => v.year === y).map((v) => v.make))].sort();
  fillSelect($('vMake'), makes, keepMake ?? $('vMake').value);
  onMake();
}
function onMake(keepId) {
  const y = +$('vYear').value, mk = $('vMake').value;
  const list = vehicles.filter((v) => v.year === y && v.make === mk);
  fillSelect($('vModel'), list.map((v) => ({ value: v.id, text: vLabel(v).replace(`${y} ${mk} `, '') })), keepId);
  onModel();
}
function onModel() {
  const v = vehicles[+$('vModel').value];
  if (!v) return;
  $('vKwh').value = v.usable_kwh; setField('vWh', v.whpm_hwy); setField('vMass', Math.round(v.mass_kg / LB / 10) * 10);
  $('vDc').value = v.dc; $('vHp').checked = v.heat_pump; $('vSc').checked = v.supercharger;
  vehicleNote(v);
  schedule();
}
function vehicleNote(v) {
  $('vNote').textContent = `${v.vclass}, ${v.drive}. EPA ${Math.round(U.dist(v.range))} ${U.dl()}. Battery, weight, heat pump and plug access are estimates—edit to match your car.`;
}

// ------------------------------------------------------------------ scenario
function scenario() {
  const rel = $('cRel').value;
  return {
    vehicle: {
      usable_kwh: +$('vKwh').value, whpm_hwy: canon.vWh, mass_kg: canon.vMass * LB,
      heat_pump: $('vHp').checked, dc: $('vDc').value, supercharger: $('vSc').checked,
      ac_kw: (vehicles[+$('vModel').value] || {}).ac_kw || 7.2,
    },
    // a trip from a start has no reserve: its colors show the battery left
    trip: { charge_to_pct: +$('tCharge').value, reserve_pct: tripMode() ? 0 : +$('tReserve').value, speed_pct: +$('tSpeed').value,
            payload_kg: canon.tPayload * LB },
    weather: { mode: document.querySelector('#wMode .on').dataset.v, month: +$('wMonth').value, manual_f: canon.wManual },
    chargers: { by: document.querySelector('#cBy .on').dataset.v, min_kw: +$('cMinKw').value,
                dc: $('cDc').checked, l2: $('cL2').checked, l1: $('cL1').checked, rv: false,
                restricted: $('cRestricted').checked, temp_closed: $('cTemp').checked, l2_hours: +$('cL2h').value, l1_hours: +$('cL1h').value,
                min_ports_dc: rel === 'any' ? 1 : 2, min_ports_l2: rel === 'all2' ? 2 : 1,
                exclude: [...excluded].map((id) => stIndex.get(id)).filter((i) => i != null).sort((a, b) => a - b) },
    start: tripMode() && start ? startScenario() : null,
  };
}
// the server snaps lon/lat to a road itself; the browser gets the spot on the road graph the page chose
function startScenario() {
  const soc_pct = +$('sSoc').value;
  if (!STATIC) return { lon: start.lon, lat: start.lat, soc_pct };
  return start.station != null ? { station: start.station, soc_pct } : { piece: start.piece, end: start.end, soc_pct };
}

// ------------------------------------------------------------------ trip start
// the Trip section's tabs: 'map' (from chargers) or 'start' (from a start point)
const tripMode = () => document.querySelector('#tMode .on')?.dataset.v === 'start';
function setTripMode(m) {
  document.querySelectorAll('#tMode button').forEach((b) => b.classList.toggle('on', b.dataset.v === m));
  const trip = m === 'start';
  $('tReserveL').hidden = trip;           // no reserve on a trip: the colors show what's left
  $('tChargeL').hidden = trip;            // and no charging on the way
  $('sSocL').hidden = !trip;
  $('startBox').hidden = !trip;
  if (map) setPicking(trip && !start);    // no start yet: the next click on the map places it
}

function setPicking(on) {
  picking = on;
  $('pickBtn').textContent = on ? 'Click a spot on the map…' : start ? 'Move start' : 'Pick start on map';
  $('pickBtn').classList.toggle('on', !on && !start);   // blue only as the call to action
  map.getCanvas().style.cursor = on ? 'crosshair' : '';
  if (on && !start) $('startNote').textContent = 'Click the map to choose where the trip starts.';
}

// Static site: the road-graph node nearest a point, as the nearer end of the nearest drawn road piece
// (the always-loaded roads are every road the static data routes on). {lon, lat, piece, end, miles}: where
// the start goes, and how far that is from the point.
function snapStart(lon, lat) {
  const { pos, starts, E, V } = geom;
  const kx = Math.cos(lat * Math.PI / 180);
  let best = Infinity, bi = -1;
  for (let i = 0; i < V; i++) {
    const dx = (pos[2 * i] - lon) * kx, dy = pos[2 * i + 1] - lat, d = dx * dx + dy * dy;
    if (d < best) { best = d; bi = i; }
  }
  if (bi < 0) return null;
  let lo = 0, hi = E - 1;                 // the last piece starting at or before that vertex
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1;
    if (starts[mid] <= bi) lo = mid; else hi = mid - 1;
  }
  const a = starts[lo], b = starts[lo + 1] - 1;
  const seg = (i) => Math.hypot((pos[2 * i + 2] - pos[2 * i]) * kx, pos[2 * i + 3] - pos[2 * i + 1]);
  let toA = 0, toB = 0;                   // along the road to each end
  for (let i = a; i < bi; i++) toA += seg(i);
  for (let i = bi; i < b; i++) toB += seg(i);
  const end = toA <= toB ? 0 : 1, v = end ? b : a;
  const s = { lon: pos[2 * v], lat: pos[2 * v + 1], piece: lo, end };
  s.miles = Math.hypot((s.lon - lon) * kx, s.lat - lat) * 69.1;
  return s;
}

// place the start (station: start at that charger), or clear it (lon null)
function setStart(lon, lat, station) {
  if (lon == null) start = null;
  else if (station) start = { lon: station.lon, lat: station.lat, station: station._i, stationId: station.id };
  else if (STATIC) start = snapStart(lon, lat);
  else start = { lon, lat };
  pickedAt = Date.now();
  if (start && !tripMode()) setTripMode('start');
  setPicking(false);
  $('startNote').textContent = start ? (STATIC ? '' : 'Finding the nearest road…') : 'Click the map to choose where the trip starts.';
  updateStartNote();
  closeInfo();
  schedule();
}
function updateStartNote() {
  if (!start) return;
  const how = 'Roads are colored by the battery you’d have left at the nearest charger after them, driving there without charging. Roads you can’t reach aren’t colored.';
  if (!STATIC) {                          // the server snaps the start to a road: see applyResult
    if (start.road != null) $('startNote').innerHTML = `Start: <b>${esc(start.road)}</b>. ${how}`;
    return;
  }
  const st = start.station != null ? stations[start.station] : null;
  $('startNote').innerHTML = st ? `Start: <b>${esc(st.name)}</b>. ${how}`
    : `Start: the marked spot${start.miles > 0.5 ? `, on the nearest mapped road (${U.dist(num(start.miles)).toFixed(1)} ${U.dl()} from where you clicked)` : ''}. ${how}`;
}

function saveState() {
  const s = {};
  document.querySelectorAll(PANEL_FIELDS).forEach((el) => {
    s[el.id] = el.id in UNIT_FIELDS ? canon[el.id] : el.type === 'checkbox' ? el.checked : el.value;   // unit fields in US units
  });
  s.wMode = document.querySelector('#wMode .on').dataset.v;
  s.cBy = document.querySelector('#cBy .on').dataset.v;
  s.tMode = tripMode() ? 'start' : 'map';
  s.start = start && { lon: start.lon, lat: start.lat, stationId: start.stationId };
  store('evrisk', JSON.stringify(s));
}

// ------------------------------------------------------------------ static site: compute in a worker
let STATIC = null;                 // data/static.json when this is the static site
let worker = null, workerReady = null, onWorkerLoading = null, wRun = null, wNext = null, wSeq = 0;

// a big file of the static site, downloaded in gzipped parts; onProgress(got, total) in bytes
async function staticFile(name, onProgress) {
  const f = STATIC.files[name];
  const total = f.parts.reduce((n, p) => n + p[1], 0);
  let got = 0;
  return fetchParts('data/', f.parts, (n) => { got += n; if (onProgress) onProgress(got, total); });
}

// The static site's road lines, put back into a geometry file (see parseGeom) from the arrays the export
// stores them as (pipeline/export_static.py geom_arrays): every line runs from its road piece's first node
// to its second, so the file holds the node positions (whole numbers of `step` degrees), how many vertices
// each line has in between (`more`) and those vertices as steps from the vertex before. The pieces' nodes
// (r_u, r_v) are the worker's routing arrays, read here from the browser's cache or downloaded with it.
async function staticGeom(onProgress) {
  const G = STATIC.geom, R = STATIC.arrays;
  const want = { node_x: G.arrays.node_x, node_y: G.arrays.node_y, more: G.arrays.more, in_x: G.arrays.in_x,
    in_y: G.arrays.in_y, r_u: R.r_u, r_v: R.r_v };
  const step = G.step, extra = G.extra;
  if (Object.values(want).some((a) => !a) || !(step > 0 && step < 1) || !Array.isArray(extra)) {
    throw new Error('the geometry description is incomplete');
  }
  const total = Object.values(want).reduce((n, a) => n + a.parts.reduce((m, p) => m + p[1], 0), 0);
  let got = 0;
  const A = {};
  await Promise.all(Object.entries(want).map(async ([name, a]) => {
    A[name] = decodeArray(await fetchParts('data/', a.parts, (n) => { got += n; if (onProgress) onProgress(got, total); }), a);
  }));
  const { node_x: nx, node_y: ny, more, in_x: ix, in_y: iy, r_u: ru, r_v: rv } = A;
  const E = ru.length, N = nx.length;
  let V = 2 * E;
  for (let i = 0; i < more.length; i++) V += more[i];
  if (rv.length !== E || more.length !== E || ny.length !== N || ix.length !== V - 2 * E || iy.length !== ix.length) {
    throw new Error('the geometry arrays do not match each other');
  }
  const hdr = [E, V, ...extra];
  const sOff = 4 + hdr.length * 4, pOff = sOff + (E + 1) * 4;
  const buf = new ArrayBuffer(pOff + V * 8);
  new Uint32Array(buf, 0, 1 + hdr.length).set([hdr.length, ...hdr]);
  const starts = new Uint32Array(buf, sOff, E + 1), pos = new Float32Array(buf, pOff, V * 2);
  let v = 0, k = 0;
  for (let i = 0; i < E; i++) {
    const a = ru[i], b = rv[i];
    if (!(a >= 0 && a < N && b >= 0 && b < N)) throw new Error('a road piece ends at an unknown node');
    starts[i] = v;
    let x = nx[a], y = ny[a];
    pos[2 * v] = x * step; pos[2 * v + 1] = y * step; v++;
    for (let j = more[i]; j > 0; j--, k++, v++) {
      x += ix[k]; y += iy[k];
      pos[2 * v] = x * step; pos[2 * v + 1] = y * step;
    }
    pos[2 * v] = nx[b] * step; pos[2 * v + 1] = ny[b] * step; v++;
  }
  starts[E] = v;
  return buf;
}

function startWorker() {
  worker = new Worker('worker.js');
  workerReady = new Promise((resolve, reject) => {
    worker.onerror = (e) => reject(new Error(e.message || 'the map worker failed to start'));
    worker.onmessage = (e) => {
      const m = e.data;
      if (m.type === 'loading') { if (onWorkerLoading) onWorkerLoading(m.got, m.total); }
      else if (m.type === 'ready') resolve();
      else if (m.type === 'failed') reject(new Error(m.error));
      else if (m.type === 'progress') { if (wRun && m.id === wRun.id) wRun.onProgress(m.stage, m.pct); }
      else if (m.type === 'explain') {
        const p = wExplain.get(m.id);
        wExplain.delete(m.id);
        if (p) { if (m.error) p.reject(new Error(m.error)); else p.resolve(m.res); }
      }
      else if (m.type === 'result' || m.type === 'error') {
        const r = wRun;
        wRun = null;
        if (r) { if (m.type === 'result') r.resolve(m.buf); else r.reject(new Error(m.error)); }
        pumpWorker();
      }
    };
  });
  worker.postMessage({ type: 'load' });
}

// Score a scenario in the worker. The worker does one at a time; a request still waiting when a newer one
// arrives is dropped (resolves null), so a burst of setting changes only computes the last one.
function workerCompute(sc, onProgress) {
  return new Promise((resolve, reject) => {
    if (wNext) wNext.resolve(null);
    wNext = { id: ++wSeq, sc, resolve, reject, onProgress };
    pumpWorker();
  });
}
// routes for a clicked road piece in the worker's last map (answered after any scoring still running)
const wExplain = new Map();
function workerExplain(edge) {
  return new Promise((resolve, reject) => {
    const id = ++wSeq;
    wExplain.set(id, { resolve, reject });
    worker.postMessage({ type: 'explain', id, edge });
  });
}
function pumpWorker() {
  if (wRun || !wNext) return;
  wRun = wNext;
  wNext = null;
  worker.postMessage({ type: 'compute', id: wRun.id, sc: wRun.sc });
}

let timer = null, gen = 0, computing = false;
function schedule() { clearTimeout(timer); timer = setTimeout(compute, 80); }
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// Start a server job (which cancels any older one), poll its progress, then fetch the colors.
async function compute() {
  if (!geom) return;
  const my = ++gen;
  if (tripMode() && !start) {             // a trip with nowhere to start: nothing to color yet
    saveState();
    computing = false;
    hideProgress();
    codes = null;
    lastMeta = null;
    paintRoads();
    chunks.forEach(paint);
    renderLegend();
    closeInfo();
    $('busy').textContent = 'click the map to start';
    return;
  }
  computing = true;
  $('busy').textContent = 'computing…';
  showProgress('Starting…', 0);
  const t0 = performance.now();
  try {
    const sc = scenario(), forStart = start;   // the start this run is for (it may move while it runs)
    saveState();
    if (STATIC) {
      const mb = (x) => (x / 1e6).toFixed(0);
      onWorkerLoading = (got, total) => {
        if (my === gen) showProgress(`Downloading road data… ${mb(got)} of ${mb(total)} MB`, 100 * got / Math.max(total, 1));
      };
      await workerReady;
      if (my !== gen) return;
      const buf = await workerCompute(sc, (stage, pct) => { if (my === gen) showProgress(stage, pct); });
      if (my !== gen || !buf) return;
      showProgress('Painting roads…', 100);
      await sleep(0);
      applyResult(buf, false, forStart);
      $('busy').textContent = `updated in ${((performance.now() - t0) / 1000).toFixed(1)} s`;
      if (infoEdge != null) showInfo(infoEdge);
      return;
    }
    const { job, error } = await (await fetch('api/compute', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(sc),
    })).json();
    if (error) throw new Error(error);
    let gotPreview = false;
    for (;;) {
      await sleep(60);
      if (my !== gen) return;                       // a newer change superseded this one
      const p = await (await fetch(`api/progress?job=${job}`)).json();
      if (my !== gen) return;
      if (p.error === 'cancelled') return;
      if (p.error) throw new Error(p.error);
      if (p.preview && !gotPreview && !p.done) {   // instant estimate while the exact search runs
        gotPreview = true;
        const r = await fetch(`api/result?job=${job}&preview=1`);
        if (r.ok && my === gen) applyResult(await r.arrayBuffer(), true);
      }
      showProgress(p.stage, p.pct);
      if (p.done) break;
    }
    showProgress('Downloading colors…', 99);
    const r = await fetch(`api/result?job=${job}`);
    const buf = await r.arrayBuffer();
    if (my !== gen) return;
    if (!r.ok) throw new Error(JSON.parse(new TextDecoder().decode(buf)).error);
    showProgress('Painting roads…', 100);
    await sleep(0);
    applyResult(buf, false, forStart);
    $('busy').textContent = `updated in ${((performance.now() - t0) / 1000).toFixed(1)} s`;
    if (infoEdge != null) showInfo(infoEdge);
  } catch (e) {
    if (my === gen) $('busy').textContent = 'error: ' + e.message;
  } finally {
    if (my === gen) { computing = false; hideProgress(); }
  }
}

// result body: [u32 json_len][json][pad][u8 code per road piece]
function applyResult(buf, isPreview, forStart) {
  const jl = new Uint32Array(buf, 0, 1)[0];
  const meta = JSON.parse(new TextDecoder().decode(new Uint8Array(buf, 4, jl)));
  const off = 4 + jl + ((4 - ((4 + jl) % 4)) % 4);
  codes = new Uint8Array(buf, off, buf.byteLength - off);
  lastMeta = meta;
  activeSet = new Map(meta.active.map((a) => [a[0], { level: a[1], kwh: a[2] }]));
  // server: move the marker to the road the start was snapped to, once, and only with the answer for
  // the start as it is now (an older run's answer would put a moved start back where it was)
  if (!isPreview && !STATIC && meta.start && start && forStart === start && start.road == null) {
    start.lon = meta.start.lon; start.lat = meta.start.lat; start.road = meta.start.road ?? '';
  }
  if (!isPreview) updateStartNote();
  paintRoads();
  if (!isPreview) dropOffscreenTiles();
  chunks.forEach(paint);
  renderLegend();
  render();
  if (isPreview) $('busy').textContent = 'preview - refining…';
}

// whether the colors (or the empty map waiting for a start) are a trip's
const tripView = () => (lastMeta ? !!lastMeta.start : tripMode());

function renderLegend() {
  const trip = tripView();
  // a trip's shares are of the roads you can reach
  const miles = (lastMeta?.tier_miles || new Array(6).fill(0)).slice(0, trip ? TRIP_TIERS : TIERS.length);
  const total = miles.reduce((a, b) => a + b, 0) || 1;
  $('legendTitle').textContent = trip ? 'Battery left on a trip from your start' : 'Battery left after the round trip';
  $('legendNote').textContent = trip
    ? (start ? 'The battery you’d have at each spot, driving there from the start without charging, minus what it takes to reach the nearest charger after it. Roads you can’t reach aren’t colored. Click a road for the route.'
      : 'Click the map to choose where the trip starts.')
    : 'Margin = battery above your reserve after driving from the best charger to a spot and on to the nearest charger. Click any road for the details.';
  $('legend').innerHTML = TIERS.slice(0, trip ? TRIP_TIERS : TIERS.length).map((t, i) => {
    const mi = num(miles[i]);
    return `
    <div class="item"><span class="sw" data-rgb="${t.color.join(',')}"></span>
    <span class="lab">${t.label}<small>${NOTES[trip ? 'trip' : 'map'][i]}</small></span>
    <span class="mi">${mi ? Math.round(U.dist(mi)).toLocaleString() + ' ' + U.dl() : ''}${mi ? ` · ${Math.round(100 * mi / total)}%` : ''}</span></div>`;
  }).join('');
  paintSwatches($('legend'));
}

// ------------------------------------------------------------------ map + layers
let infoEdge = null;

// charger markers: rebuilt only when the scenario, the zoom band, the toggle or the exclusions change
let stCache = { key: null, data: [] };
function stationData(z) {
  const showSt = $('cShow').checked;
  const key = [lastMeta, z >= 7, showSt, exclVersion];
  if (stCache.key && key.every((v, i) => v === stCache.key[i])) return stCache.data;
  // zoomed out, only DC fast markers (38k chargers would bury the map); everything from zoom 7 in.
  // Excluded chargers always show (in red) so they can be switched back on.
  const data = !showSt ? [] : stations.filter((s, i) => excluded.has(s.id) || (activeSet.has(i) && (z >= 7 || activeSet.get(i).level === 'dc')));
  stCache = { key, data };
  return data;
}

// ------------------------------------------------------------------ drawing the highways
// One deck.gl layer of every road piece (2.8 million lines for the US and Canada) makes the GPU work
// through all of them for every frame, whatever the zoom. A desktop card does that in a few milliseconds;
// a phone can't, so panning stutters. So the highways are drawn in pieces, and only what's on screen
// costs anything:
//   zoomed in (LITE_DETAIL_ZOOM and up)  the real lines, split into LITE_TILE_DEG tiles: only the tiles in
//                                        view are layers, each built when it first comes into view
//   zoomed out                           an overview: the map is cut into a grid (LITE_LODS[].cell degrees,
//                                        finer as you zoom in) and every road piece that crosses from one
//                                        cell to another becomes a straight line between the two cell
//                                        centers. Lines that fall on each other are drawn once, with the
//                                        worst battery margin among them, so a risky stretch never
//                                        disappears behind a comfortable one. Pieces inside one cell are
//                                        smaller than a pixel or two at these zooms and aren't drawn.
let lite = null, liteGen = 0;
const LITE_TILE_DEG = 2, LITE_DETAIL_ZOOM = 6.5, LITE_TILE_PAD = 0.06;
// overviews: grid cell in degrees, used below this zoom, drawn in tiles this many degrees wide
const LITE_LODS = [{ cell: 0.04, below: 4.5, tile: 30 }, { cell: 0.01, below: LITE_DETAIL_ZOOM, tile: 4 }];
const LITE_MAX_PIXEL_RATIO = 2;

// a grid overview of the roads: {cell, below, n lines, seg (road piece -> line, or -1), tiles: [{from, to,
// box, data (one LineLayer's)}]}
function liteOverview(g, cell, below, tileDeg) {
  const { E, starts, pos } = g;
  const W = Math.ceil(360 / cell) + 1;
  const cellOf = (v) => Math.floor((pos[2 * v] + 180) / cell) + W * Math.floor((pos[2 * v + 1] + 90) / cell);
  const a = new Int32Array(E), b = new Int32Array(E);
  let crossing = 0;
  for (let i = 0; i < E; i++) {
    const x = cellOf(starts[i]), y = cellOf(starts[i + 1] - 1);
    a[i] = Math.min(x, y); b[i] = Math.max(x, y);
    if (x !== y) crossing++;
  }
  // (cell, cell) -> line: a hash table in typed arrays (a Map this size would take several times the memory)
  let cap = 1024;
  while (cap < crossing * 2) cap *= 2;
  const mask = cap - 1, slot = new Int32Array(cap).fill(-1);
  const seg = new Int32Array(E).fill(-1), la = new Int32Array(crossing), lb = new Int32Array(crossing);
  let n = 0;
  for (let i = 0; i < E; i++) {
    const x = a[i], y = b[i];
    if (x === y) continue;
    let h = (Math.imul(x, 0x9e3779b1) ^ Math.imul(y, 0x85ebca6b)) & mask;
    for (;;) {
      const s = slot[h];
      if (s < 0) { slot[h] = n; la[n] = x; lb[n] = y; seg[i] = n++; break; }
      if (la[s] === x && lb[s] === y) { seg[i] = s; break; }
      h = (h + 1) & mask;
    }
  }
  // the lines grouped by the tile their first end is in, so each tile is one stretch of the arrays and a
  // layer of its own, drawn only when it is in view
  const lon = (c) => (c % W + 0.5) * cell - 180, lat = (c) => (Math.floor(c / W) + 0.5) * cell - 90;
  const tkey = new Int32Array(n), count = new Map();
  for (let j = 0; j < n; j++) {
    const k = Math.floor((lon(la[j]) + 180) / tileDeg) * 1000 + Math.floor((lat(la[j]) + 90) / tileDeg);
    tkey[j] = k;
    count.set(k, (count.get(k) || 0) + 1);
  }
  const src = new Float32Array(n * 2), dst = new Float32Array(n * 2), tiles = [], next = new Map();
  let at = 0;
  for (const [k, c] of count) {
    const x = Math.floor(k / 1000) * tileDeg - 180, y = (k % 1000) * tileDeg - 90, p = 2 * cell + LITE_TILE_PAD;
    const t = { key: k, from: at, to: at + c, box: [x - p, y - p, x + tileDeg + p, y + tileDeg + p] };
    t.data = { length: c, attributes: {
      getSourcePosition: { value: src.subarray(2 * t.from, 2 * t.to), size: 2 },
      getTargetPosition: { value: dst.subarray(2 * t.from, 2 * t.to), size: 2 }, getColor: null } };
    tiles.push(t);
    next.set(k, at);
    at += c;
  }
  const place = new Int32Array(n);            // line -> its place in tile order
  for (let j = 0; j < n; j++) {
    const o = next.get(tkey[j]);
    next.set(tkey[j], o + 1);
    place[j] = o;
    src[2 * o] = lon(la[j]); src[2 * o + 1] = lat(la[j]);
    dst[2 * o] = lon(lb[j]); dst[2 * o + 1] = lat(lb[j]);
  }
  for (let i = 0; i < E; i++) if (seg[i] >= 0) seg[i] = place[seg[i]];
  return { cell, below, n, seg, tiles, gen: -1, version: 0 };
}

// color an overview: each line takes the worst code of its road pieces. On the map that is can't reach,
// then the smallest margin; on a trip, roads out of reach have no color, so the smallest margin comes first
function paintOverview(lod) {
  const { n, seg } = lod, E = seg.length;
  const trip = !!lastMeta?.start, lut = trip ? LUT_TRIP : LUT;
  const rank = new Uint16Array(256);
  for (let c = 0; c < 256; c++) rank[c] = c === 254 ? (trip ? 400 : 0) : c === 255 ? 500 : c + 1;
  const worst = new Uint8Array(n).fill(255);
  if (codes) {
    for (let i = 0; i < E; i++) {
      const j = seg[i];
      if (j >= 0 && rank[codes[i]] < rank[worst[j]]) worst[j] = codes[i];
    }
  }
  const colors = new Uint8Array(n * 4);
  for (let j = 0; j < n; j++) {
    const o = worst[j] * 4;
    colors[4 * j] = lut[o]; colors[4 * j + 1] = lut[o + 1]; colors[4 * j + 2] = lut[o + 2]; colors[4 * j + 3] = codes ? lut[o + 3] : 60;
  }
  for (const t of lod.tiles) t.data.attributes.getColor = { value: colors.subarray(4 * t.from, 4 * t.to), size: 4 };
  lod.gen = liteGen;
  lod.version++;
}

function buildLite(g) {
  const { E, starts, pos } = g, d = LITE_TILE_DEG;
  // road pieces by the tile their first point is in
  const key = new Int32Array(E), count = new Map();
  for (let i = 0; i < E; i++) {
    const v = starts[i];
    const k = Math.floor((pos[2 * v] + 180) / d) * 1000 + Math.floor((pos[2 * v + 1] + 90) / d);
    key[i] = k;
    count.set(k, (count.get(k) || 0) + 1);
  }
  const tiles = new Map();
  for (const [k, n] of count) {
    const x = Math.floor(k / 1000) * d - 180, y = (k % 1000) * d - 90, p = LITE_TILE_PAD;   // pieces reach a little past the tile
    tiles.set(k, { ids: new Int32Array(n), n: 0, ld: null, box: [x - p, y - p, x + d + p, y + d + p] });
  }
  for (let i = 0; i < E; i++) { const t = tiles.get(key[i]); t.ids[t.n++] = i; }
  return { tiles, lods: LITE_LODS.map((l) => liteOverview(g, l.cell, l.below, l.tile)) };
}

// a tile's lines, copied out of the geometry the first time the tile is drawn
function liteTileData(t) {
  if (!t.ld) {
    const { starts, pos } = geom, ids = t.ids, n = ids.length;
    const st = new Uint32Array(n + 1);
    for (let i = 0; i < n; i++) st[i + 1] = st[i] + starts[ids[i] + 1] - starts[ids[i]];
    const p = new Float32Array(st[n] * 2);
    for (let i = 0; i < n; i++) p.set(pos.subarray(starts[ids[i]] * 2, starts[ids[i] + 1] * 2), st[i] * 2);
    t.ld = { ids, from: 0, starts: st, pos: p, colors: new Uint8Array(st[n] * 4), version: 0, gen: -1 };
  }
  if (t.ld.gen !== liteGen) { paint(t.ld); t.ld.gen = liteGen; }
  return t.ld;
}

// the highway layers for the current view
function liteLayers(z) {
  const lod = lite.lods.find((l) => z < l.below);
  if (lod) {
    for (const t of lite.tiles.values()) t.ld = null;      // the detail tiles aren't needed at this zoom
    if (lod.gen !== liteGen) paintOverview(lod);
    const view = viewBox(0.2);
    return lod.tiles.filter((t) => hits(t.box, view)).map((t) => new deck.LineLayer({
      id: `overview-${lod.cell}-${t.key}`, data: t.data, widthUnits: 'pixels', getWidth: 2, widthMinPixels: 1.5,
      pickable: true, updateTriggers: { getColor: lod.version }, onClick: liteClick,
    }));
  }
  const near = viewBox(0.2), keep = viewBox(1), out = [];
  for (const [k, t] of lite.tiles) {
    if (hits(t.box, near)) {
      const ld = liteTileData(t);
      out.push(new deck.PathLayer({
        id: 'road-' + k, data: layerData(ld), _pathType: 'open', widthUnits: 'pixels', getWidth: 2.2, widthMinPixels: 1.5,
        pickable: true, autoHighlight: true, highlightColor: [255, 255, 255, 220],
        updateTriggers: { getColor: ld.version }, onClick: (info) => roadClick(info, ld),
      }));
    } else if (!hits(t.box, keep)) t.ld = null;
  }
  return out;
}

// a tap on the overview: the details of the nearest real road piece, if one is close to the tap
function liteClick(info) {
  if (picking) { setStart(info.coordinate[0], info.coordinate[1]); return true; }
  if (Date.now() - pickedAt < 400) return true;
  const s = snapStart(info.coordinate[0], info.coordinate[1]);
  if (s && s.miles < 30) showInfo(s.piece);
  return true;
}

// every highway recolored (a new result, new key colors, or nothing to show)
function paintRoads() {
  liteGen++;                                 // the tiles and overviews repaint when they are next drawn
}

function render() {
  const z = map.getZoom();
  const stData = stationData(z);
  const minz = Object.fromEntries(TIERS_META.map((t) => [t.prefix, t.minzoom]));
  // tiles near the view are drawn; ones a little further out stay as hidden layers (so panning back
  // doesn't rebuild them); the rest drop their GPU buffers but stay in memory
  const near = viewBox(0.25), keep = viewBox(1), now = performance.now();
  const tiles = [...chunks.entries()].filter(([k, ld]) => z >= (minz[ld.tier] ?? 99) - 1 && hits(ld.box, keep))
    .sort((a, b) => (a[1].tier === 's' ? -1 : 1) - (b[1].tier === 's' ? -1 : 1));   // streets under rural
  const layers = [
    ...tiles.map(([k, ld]) => {
      const vis = z >= (minz[ld.tier] ?? 99) - 0.01 && hits(ld.box, near);
      if (vis) ld.lastUsed = now;
      return new deck.PathLayer({
        id: 'tile-' + k, data: layerData(ld), visible: vis,
        _pathType: 'open', widthUnits: 'pixels', getWidth: TIER_WIDTH[ld.tier], widthMinPixels: 0.6, pickable: true,
        autoHighlight: true, highlightColor: [255, 255, 255, 220], updateTriggers: { getColor: ld.version },
        onClick: (info) => roadClick(info, ld),
      });
    }),
    ...liteLayers(z),
    new deck.PathLayer({
      id: 'route', data: selectedPaths, getPath: (d) => d.coords, getColor: (d) => d.color,
      widthUnits: 'pixels', getWidth: 6, capRounded: true, jointRounded: true,
    }),
    new deck.ScatterplotLayer({
      id: 'stops', data: selectedStops, radiusUnits: 'pixels', getPosition: (d) => d.pos, getRadius: 7,
      getFillColor: [250, 178, 25], getLineColor: [13, 13, 13], stroked: true, lineWidthUnits: 'pixels', getLineWidth: 2,
    }),
    new deck.ScatterplotLayer({
      id: 'start', data: start && tripMode() ? [start] : [], radiusUnits: 'pixels', getPosition: (d) => [d.lon, d.lat], getRadius: 9,
      getFillColor: [255, 255, 255], getLineColor: [57, 135, 229], stroked: true, lineWidthUnits: 'pixels', getLineWidth: 4,
      updateTriggers: { getPosition: start ? start.lon + ',' + start.lat : '' },
    }),
    new deck.ScatterplotLayer({
      id: 'stations', data: stData, pickable: true, radiusUnits: 'pixels',
      getPosition: (s) => [s.lon, s.lat],
      getRadius: (s) => (excluded.has(s.id) ? 5 : activeSet.get(s._i)?.level === 'dc' ? (z < 7 ? 3 : 5) : 3),
      updateTriggers: { getFillColor: [lastMeta, exclVersion], getRadius: [lastMeta, z < 7, exclVersion], getLineColor: exclVersion },
      getFillColor: (s) => (excluded.has(s.id) ? EXCLUDED_COLOR : LEVEL_COLOR[activeSet.get(s._i)?.level || 'l1']),
      getLineColor: (s) => (excluded.has(s.id) ? [255, 255, 255] : [13, 13, 13]),
      lineWidthUnits: 'pixels', getLineWidth: 1.5, stroked: true,
      onClick: (info) => {
        if (picking) { setStart(info.object.lon, info.object.lat, info.object); return true; }
        if (Date.now() - pickedAt < 400) return true;
        showStation(info.object); return true;
      },
    }),
  ];
  deckOverlay.setProps({ layers });
}

function roadClick(info, ld) {
  if (picking) { setStart(info.coordinate[0], info.coordinate[1]); return true; }
  if (Date.now() - pickedAt < 400) return true;
  showInfo(ld.ids ? ld.ids[info.index] : ld.from + info.index);
  return true;
}

// Charger details come from third-party data (AFDC, and OpenStreetMap names anyone can edit), so every
// field is escaped or forced to a number before it goes into HTML.
function stationHtml(s, level) {
  const p = s.ports || {};
  const parts = [];
  const port = (n, label) => { if (num(n)) parts.push(`${num(n)}× ${label}`); };
  port(p.dc_ccs, 'CCS'); port(p.dc_nacs, 'Tesla DC'); port(p.dc_chademo, 'CHAdeMO'); port(p.l2_j1772, 'J1772');
  port(p.l2_nacs, 'Tesla L2'); if (s.kind !== 'rv') port(p.l2_nema, '14-50'); port(p.l1, 'L1');
  const kwDc = num(s.kw?.dc);
  return `<b>${esc(s.name)}</b>${s.city ? ` · ${esc(s.city)}, ${esc(s.state)}` : ''}<br>
    <span class="muted">${esc(LEVEL_NAME[level] || '')}${s.network ? ' · ' + esc(s.network) : ''}${kwDc ? ` · ${kwDc} kW` : ''}</span><br>
    ${s.kind === 'rv' ? 'Assumed 14-50 outlet (~9.6 kW). Call ahead—many close in winter and not all allow EV charging.' : parts.join(', ')}
    ${s.status === 'T' ? '<br><b>Temporarily unavailable</b>' : ''}${s.access !== 'public' ? `<br><b>${esc(s.access)}</b>` : ''}${s.hours ? `<br><span class="muted">${esc(s.hours)}</span>` : ''}
    ${s.updated ? `<br><span class="muted">Last confirmed ${esc(s.updated)}</span>` : ''}
    ${s.kind === 'osm' ? '<br><span class="muted">From OpenStreetMap (not in AFDC): plugs and power may be incomplete.</span>' : ''}
    ${s.kind === 'ocm' ? `<br><span class="muted">From Open Charge Map (${esc(s.src || 'contributors')}; not in AFDC): plugs and power may be incomplete.</span>` : ''}`;
}
// HTML-escape any value for use in element content or a quoted attribute
const esc = (t) => String(t ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
// a finite number (0 for anything else), safe to put into HTML as-is
const num = (x) => (Number.isFinite(+x) ? +x : 0);
// rgb() swatches are set through the style property after the HTML is in place: the Content Security
// Policy blocks inline style="" attributes
function paintSwatches(root) {
  root.querySelectorAll('[data-rgb]').forEach((el) => { el.style.background = `rgb(${el.dataset.rgb})`; });
}
const swatch = (rgb) => `<i data-rgb="${rgb.map(num).join(',')}"></i>`;

function showStation(s) {
  infoEdge = null; selectedPaths = []; render();
  const a = activeSet.get(s._i), off = excluded.has(s.id);
  $('info').hidden = false;
  $('info').innerHTML = `<button class="close" data-action="close" aria-label="Close">×</button>${stationHtml(s, a?.level)}
    ${off ? `<p class="excl"><i></i>Excluded: the map treats this charger as if it weren't there.</p>`
          : a ? `<p class="muted">Counts as leaving with ${num(a.kwh)} kWh (${Math.round(100 * num(a.kwh) / +$('vKwh').value)}%).</p>` : ''}
    <div class="btnrow">
      <button class="btn" data-action="trip-here" data-station="${num(s._i)}">Start a trip here</button>
      <button class="btn${off ? ' on' : ''}" aria-pressed="${off}" data-action="exclude" data-station="${num(s._i)}">${off ? 'Use this charger again' : 'Exclude this charger'}</button>
    </div>`;
}

// buttons inside the info panel (no inline onclick handlers: the Content Security Policy forbids them)
function onInfoClick(e) {
  const b = e.target.closest('[data-action]');
  if (!b) return;
  const s = stations[+b.dataset.station];
  if (b.dataset.action === 'close') closeInfo();
  else if (b.dataset.action === 'trip-here' && s) setStart(s.lon, s.lat, s);
  else if (b.dataset.action === 'exclude' && s) { setExcluded([s.id], !excluded.has(s.id)); showStation(s); }
}

function setExcluded(ids, on) {
  ids.forEach((id) => (on ? excluded.add(id) : excluded.delete(id)));
  store('evrisk.excluded', JSON.stringify([...excluded]));
  exclVersion++;
  updateExclNote();
  render();
  schedule();
}
function updateExclNote() {
  const n = [...excluded].filter((id) => stIndex.has(id)).length;
  $('exclNote').hidden = !n;
  $('exclCount').textContent = `${n} charger${n === 1 ? '' : 's'} excluded (red on the map)`;
}

function closeInfo() { $('info').hidden = true; infoEdge = null; selectedPaths = []; selectedStops = []; if (geom) render(); }

function tripHtml(t, kwh) {
  if (!t) return `<div class="leg"><h4>Suggested route</h4><span class="muted">No route found within the search limits.</span></div>`;
  const stopName = (s) => {
    const st = stations[s.station];
    return st ? `${esc(st.name)} <span class="muted">(${esc(LEVEL_NAME[s.level] || '')}${st.city ? ', ' + esc(st.city) : ''})</span>` : 'Charger';
  };
  const pct = (x) => Math.round(num(x));
  const legRow = (l) => `<div class="hop"><span class="muted">↓ ${pct(U.dist(num(l.miles)))} ${U.dl()} · climb ${pct(U.elev(num(l.climb_ft))).toLocaleString()} ${U.el()} · ${pct(U.temp(num(l.avg_temp_f)))} ${U.tl()} · ${num(l.kwh).toFixed(1)} kWh (${pct(100 * num(l.kwh) / kwh)}%)</span></div>`;
  const nStops = t.stops.length;
  let html = `<div class="leg"><h4>${swatch([57, 135, 229])}Suggested route</h4>
    <div>${pct(U.dist(num(t.miles)))} ${U.dl()} · ${nStops ? nStops + ' charging stop' + (nStops > 1 ? 's' : '') : 'no charging stops'} · arrive with ${pct(t.arrive_pct)}%</div>
    <div class="muted small">${t.stops.length ? 'Fewest charging stops; shortest drive between them.' : 'The drive that uses the least energy.'}</div>
    <div class="hops"><div class="stop"><b>Start</b> <span class="muted">leave with ${pct(t.start_pct)}%</span></div>`;
  let li = 0;
  t.stops.forEach((s) => {
    if (!s.at_start && li < t.legs.length) html += legRow(t.legs[li++]);
    html += `<div class="stop"><span class="pin"></span>${stopName(s)}<br><span class="muted">arrive ${pct(s.arrive_pct)}% → charge to ${pct(s.leave_pct)}%</span></div>`;
  });
  while (li < t.legs.length) html += legRow(t.legs[li++]);
  html += `<div class="stop"><b>Here</b> <span class="muted">arrive with ${pct(t.arrive_pct)}%</span></div></div></div>`;
  return html;
}

// the static site's routes come as road pieces (p, or ~p when driven backwards): their drawn geometry
function piecesCoords(pieces) {
  const out = [];
  for (const sp of pieces || []) {
    const p = sp < 0 ? ~sp : sp;
    if (!(p >= 0 && p < geom.E)) continue;
    const pts = [];
    for (let k = geom.starts[p]; k < geom.starts[p + 1]; k++) pts.push([geom.pos[2 * k], geom.pos[2 * k + 1]]);
    if (sp < 0) pts.reverse();
    out.push(...(out.length ? pts.slice(1) : pts));        // each piece starts where the last one ended
  }
  return out;
}

async function showInfo(edge) {
  if (!codes) return;                       // no result yet (first load, or the server is restarting)
  infoEdge = edge;
  let r;
  try {
    if (STATIC) {
      r = await workerExplain(edge);
      for (const l of [r.inbound, r.outbound, ...(r.trip?.legs || [])]) if (l) l.coords = piecesCoords(l.pieces);
    } else {
      r = await (await fetch('api/explain?edge=' + num(edge))).json();
    }
  } catch (e) {
    if (STATIC && infoEdge === edge && codes) showStaticInfo(edge);
    return;
  }
  if (r.error || infoEdge !== edge || !codes) return;   // failed, or another road was clicked meanwhile
  const tier = TIERS[tierOfCode(codes[edge])];
  const kwh = +$('vKwh').value;
  const pct = (x) => Math.round(num(x));
  const leg = (l, title, color) => {
    if (!l) return `<div class="leg"><h4>${title}</h4><span class="muted">No route.</span></div>`;
    const s = stations[l.station];
    return `<div class="leg"><h4>${swatch(color)}${title}</h4>
      ${s ? `${esc(s.name)} <span class="muted">(${esc(LEVEL_NAME[l.level] || '')}${s.city ? ', ' + esc(s.city) : ''})</span>` : ''}
      <dl><dt>Distance</dt><dd>${pct(U.dist(num(l.miles)))} ${U.dl()}</dd>
      <dt>Climb / descent</dt><dd>${pct(U.elev(num(l.climb_ft))).toLocaleString()} ${U.el()} / ${pct(U.elev(num(l.descent_ft))).toLocaleString()} ${U.el()}</dd>
      <dt>Avg temp</dt><dd>${pct(U.temp(num(l.avg_temp_f)))} ${U.tl()}</dd>
      <dt>Energy</dt><dd>${num(l.kwh).toFixed(1)} kWh (${pct(100 * num(l.kwh) / kwh)}% of battery), ${pct(U.per(1000 * num(l.kwh) / Math.max(num(l.miles), 0.1)))} ${U.pl()}</dd>
      ${l.start_kwh != null ? `<dt>Leave with</dt><dd>${pct(100 * num(l.start_kwh) / kwh)}%</dd>` : ''}</dl></div>`;
  };
  const m = r.margin_pct;
  const trip = r.mode === 'trip';
  const reserve = pct(100 * num(r.reserve_kwh) / num(r.usable_kwh));
  const above = reserve ? `battery above your ${reserve}% reserve` : 'battery left';
  $('info').hidden = false;
  $('info').innerHTML = `<button class="close" data-action="close" aria-label="Close">×</button>
    <h3>${esc(r.road || 'This road')}</h3>
    ${r.elev_ft != null || r.temp_f != null ? `<div class="muted">${[r.elev_ft != null ? `${pct(U.elev(num(r.elev_ft))).toLocaleString()} ${U.el()} elevation` : '',
      r.temp_f != null ? `${pct(U.temp(num(r.temp_f)))} ${U.tl()}` : ''].filter(Boolean).join(' · ')}</div>` : ''}
    <div class="gap"><span class="big">${m == null ? '—' : (m > 0 ? '+' : '') + pct(m) + '%'}</span>
    <span class="tier">${swatch(tier.color)}${tier.label}</span></div>
    <div class="muted">${trip
      ? `${above} at the nearest charger after this spot, driving here from the start without charging`
      : `${above} when you get back to a charger`}</div>
    ${!trip && r.arrive_pct != null ? `<dl><dt>Arrive here with</dt><dd>${pct(r.arrive_pct)}%</dd></dl>` : ''}
    ${trip ? (r.arrive_pct != null ? tripHtml(r.trip, kwh) : '<div class="leg muted">Not reachable from your start with these settings.</div>')
           : leg(r.inbound, 'Getting here from', [57, 135, 229])}
    ${leg(r.outbound, 'Nearest charger from here', [240, 239, 236])}`;
  paintSwatches($('info'));
  selectedPaths = [];
  selectedStops = [];
  if (r.inbound) selectedPaths.push({ coords: r.inbound.coords, color: [57, 135, 229, 230] });
  if (r.trip) {
    r.trip.legs.forEach((l) => selectedPaths.push({ coords: l.coords, color: [57, 135, 229, 230] }));
    let li = 0;
    r.trip.stops.forEach((s) => {
      if (s.at_start) selectedStops.push({ pos: [start.lon, start.lat] });
      else { const c = r.trip.legs[li++]?.coords; if (c) selectedStops.push({ pos: c[c.length - 1] }); }
    });
  }
  if (r.outbound) selectedPaths.push({ coords: r.outbound.coords, color: [240, 239, 236, 200] });
  render();
}

// static site, if the worker couldn't give the routes: the road's margin from its color code
function showStaticInfo(edge) {
  const c = codes[edge], tier = TIERS[tierOfCode(c)];
  const m = c <= 200 ? c - 100 : null;
  const trip = !!lastMeta?.start;
  const reserve = trip ? 0 : Math.round(num($('tReserve').value));
  $('info').hidden = false;
  $('info').innerHTML = `<button class="close" data-action="close" aria-label="Close">×</button>
    <h3>This road</h3>
    <div class="gap"><span class="big">${m == null ? '—' : (m > 0 ? '+' : '') + m + '%'}</span>
    <span class="tier">${swatch(tier.color)}${tier.label}</span></div>
    <div class="muted">${m == null ? esc(NOTES[trip ? 'trip' : 'map'][tierOfCode(c)])
      : trip ? 'battery left at the nearest charger after this spot, driving here without charging'
      : `battery above your ${reserve}% reserve when you get back to a charger`}</div>
    <p class="note">The routes for this road couldn't be found.</p>`;
  paintSwatches($('info'));
  selectedPaths = [];
  selectedStops = [];
  render();
}

// ------------------------------------------------------------------ screenshot
// One PNG: the map as framed now (basemap, roads, routes, chargers), with a column on the left giving the
// settings that differ from what you'd assume, and the full key. Drawn on a canvas, so no page text or
// third-party value is ever parsed as HTML.

// the settings as short lines under headings: [[heading, [line, ...]], ...]
function shotSettings() {
  const d = DEFAULTS, out = [];
  const v = vehicles[+$('vModel').value];
  const veh = [v ? vLabel(v).replace(/ - /, ' – ') : 'Custom vehicle'];
  if (v) {
    const ed = [];
    if (+$('vKwh').value !== v.usable_kwh) ed.push(`${num($('vKwh').value)} kWh usable`);
    if (canon.vWh !== v.whpm_hwy) ed.push(`${num($('vWh').value)} ${U.pl()}`);
    if (canon.vMass !== Math.round(v.mass_kg / LB / 10) * 10) ed.push(`${num($('vMass').value).toLocaleString()} ${ml()}`);
    if ($('vDc').value !== v.dc) ed.push($('vDc').value === 'none' ? 'no DC fast charging' : `${$('vDc').value} plug`);
    if ($('vHp').checked !== v.heat_pump) ed.push($('vHp').checked ? 'heat pump' : 'no heat pump');
    if ($('vSc').checked !== v.supercharger) ed.push($('vSc').checked ? 'Supercharger access' : 'no Supercharger access');
    if (ed.length) veh.push('Edited: ' + ed.join(', '));
  }
  out.push(['Vehicle', veh]);
  const trip = tripMode()
    ? [`From the marked start, leaving at ${num($('sSoc').value)}%`, 'No charging on the way']
    : [`Leave: ${num($('tCharge').value)}%`, `Arrive: ${num($('tReserve').value)}%`];
  if (+$('tSpeed').value !== 100) trip.push(`Max speed: ${num($('tSpeed').value)}% of the limit`);
  trip.push(`Payload: ${num($('tPayload').value).toLocaleString()} ${ml()}`);
  out.push(['Trip', trip]);
  const mode = document.querySelector('#wMode .on').dataset.v;
  const month = $('wMonth').selectedOptions[0]?.text || '';
  out.push(['Temperature', [mode === 'manual' ? `${num($('wManual').value)}${U.tl()} everywhere`
    : `${month} typical${mode === 'cold' ? ' daily low' : ''}`]]);
  const ch = [], byPower = document.querySelector('#cBy .on').dataset.v === 'power';
  let l2 = $('cL2').checked, l1 = $('cL1').checked;
  if (byPower) {
    const kw = +$('cMinKw').value;
    ch.push(kw <= 1 ? 'Any power (1 kW+)' : `${kw} kW+`);
    l2 = kw <= 19;                                         // Level 2 sites still count below that
    l1 = kw <= 1;
  } else {
    const lv = [l1 && 1, l2 && 2, $('cDc').checked && 3].filter(Boolean);
    const contiguous = lv.length > 1 && lv[lv.length - 1] - lv[0] === lv.length - 1;
    ch.push(!lv.length ? 'None' : lv.length === 1 ? `Level ${lv[0]}` : contiguous ? `Levels ${lv[0]}–${lv[lv.length - 1]}`
      : `Levels ${lv.join(' and ')}`);
  }
  const hours = (sel) => sel.selectedOptions[0]?.text || '';
  if (l2 && +$('cL2h').value !== d.chargers.l2_hours) ch.push(`Level 2 wait: ${hours($('cL2h'))}`);
  if (l1 && +$('cL1h').value !== d.chargers.l1_hours) ch.push(`Level 1 wait: ${hours($('cL1h'))}`);
  if ($('cRestricted').checked) ch.push('Includes restricted / private sites');
  if ($('cTemp').checked) ch.push('Includes "temporarily unavailable" sites');
  if ($('cRel').value !== d.chargers.rel) ch.push($('cRel').value === 'dc2' ? 'DC fast sites need 2+ ports' : 'All sites need 2+ ports');
  const nEx = [...excluded].filter((id) => stIndex.has(id)).length;
  if (nEx) ch.push(`${nEx} charger${nEx === 1 ? '' : 's'} excluded`);
  out.push(['Chargers', ch]);
  return out;
}

// the left column, at CSS-pixel scale; draw = false only measures. Returns the height used.
function shotColumn(ctx, W, draw) {
  const F = 'system-ui, -apple-system, "Segoe UI", Roboto, sans-serif';
  const INK = '#f0efec', INK2 = '#c3c2b7', MUTED = '#898781', LINE = '#383835';
  const P = 18, inner = W - 2 * P;
  let y = P;
  const font = (px, weight) => { ctx.font = `${weight || 400} ${px}px ${F}`; };
  const wrap = (text, width) => {
    const lines = [];
    let cur = '';
    for (const w of String(text).split(/\s+/)) {
      const t = cur ? cur + ' ' + w : w;
      if (cur && ctx.measureText(t).width > width) { lines.push(cur); cur = w; } else cur = t;
    }
    if (cur) lines.push(cur);
    return lines;
  };
  const text = (s, x, px, color, weight, width, lh) => {      // wrapped text, top at y; moves y down
    font(px, weight);
    for (const line of wrap(s, width ?? inner - (x - P))) {
      if (draw) { ctx.fillStyle = color; ctx.fillText(line, x, y); }
      y += lh ?? Math.round(px * 1.4);
    }
  };
  const rule = () => {
    if (draw) { ctx.fillStyle = LINE; ctx.fillRect(P, y, inner, 1); }
    y += 12;
  };
  ctx.textBaseline = 'top';
  text('EV Range Risk', P, 20, INK, 600);
  y += 4;
  for (const [head, lines] of shotSettings()) {
    rule();
    text(head.toUpperCase(), P, 11, INK2, 600);
    y += 2;
    for (const l of lines) text(l, P + 10, 13.5, INK);
    y += 4;
  }
  // the key: tiers with the road miles in each, the note, and the charger markers shown
  rule();
  text($('legendTitle').textContent.toUpperCase(), P, 11, INK2, 600);
  y += 4;
  const trip = tripView();
  const miles = (lastMeta?.tier_miles || []).slice(0, trip ? TRIP_TIERS : TIERS.length);
  const total = miles.reduce((a, b) => a + num(b), 0) || 1;
  TIERS.slice(0, trip ? TRIP_TIERS : TIERS.length).forEach((t, i) => {
    const y0 = y, mi = num(miles[i]);
    if (draw) { ctx.fillStyle = `rgb(${t.color.join(',')})`; ctx.fillRect(P, y0 + 7, 18, 4); }
    text(t.label, P + 28, 13.5, INK, 500, inner - 28 - 92, 18);
    text(NOTES[trip ? 'trip' : 'map'][i], P + 28, 11.5, MUTED, 400, inner - 28 - 92, 15);
    if (draw && mi) {
      font(12);
      ctx.fillStyle = INK2;
      ctx.textAlign = 'right';
      ctx.fillText(`${Math.round(U.dist(mi)).toLocaleString()} ${U.dl()} · ${Math.round(100 * mi / total)}%`, P + inner, y0 + 2);
      ctx.textAlign = 'left';
    }
    y += 6;
  });
  text($('legendNote').textContent, P, 11.5, MUTED, 400);
  if ($('cShow').checked) {
    y += 6;
    const dots = [['DC fast charger', LEVEL_COLOR.dc]];
    if (map.getZoom() >= 7) {                     // zoomed out, only DC fast markers are drawn
      dots.push(['Level 2 charger', LEVEL_COLOR.l2]);
      if (scenario().chargers.l1) dots.push(['Level 1 outlet', LEVEL_COLOR.l1]);
    }
    if ([...excluded].some((id) => stIndex.has(id))) dots.push(['Excluded charger', EXCLUDED_COLOR]);
    for (const [label, c] of dots) {
      if (draw) {
        ctx.fillStyle = `rgb(${c.join(',')})`;
        ctx.beginPath(); ctx.arc(P + 9, y + 9, 5, 0, 2 * Math.PI); ctx.fill();
      }
      text(label, P + 28, 13, INK, 400, undefined, 19);
    }
  }
  y += 8;
  rule();
  const site = /^https?:$/.test(location.protocol) && !/^(localhost|127\.|\[::1\])/.test(location.hostname)
    ? location.host + location.pathname.replace(/\/(index\.html)?$/, '') : '';
  text('Estimates only—not for navigation.' + (site ? ' ' + site : ''), P, 11, MUTED);
  text('Road data © OpenStreetMap contributors (ODbL). Chargers: AFDC (U.S. DOE), Open Charge Map, OpenStreetMap. '
    + 'Temperatures: PRISM, CHELSA. Basemap: OpenFreeMap © OpenMapTiles. Terrain: AWS Terrain Tiles.', P, 11, MUTED);
  return y + P;
}

// the map's two WebGL canvases (MapLibre's basemap, deck.gl's roads and markers), redrawn and copied in the
// same task: a WebGL canvas only keeps its picture until the browser shows it
function shotMap(ctx, x, w, h) {
  map.redraw();
  ctx.drawImage(map.getCanvas(), x, 0, w, h);
  const dk = deckOverlay._deck;                   // the overlay's own deck.gl instance (deck.gl 9.1, pinned)
  if (dk) {
    dk.redraw('screenshot');
    const c = dk.getCanvas ? dk.getCanvas() : dk.canvas;
    if (c) ctx.drawImage(c, x, 0, w, h);
  }
}

async function makeScreenshot() {
  if (!map.areTilesLoaded()) await new Promise((r) => map.once('idle', r));
  const box = $('map').getBoundingClientRect();
  const s = map.getCanvas().width / box.width;          // device pixels per CSS pixel
  const colW = 320, mapW = Math.round(box.width * s), mapH = Math.round(box.height * s);
  const canvas = document.createElement('canvas');
  const ctx = canvas.getContext('2d');
  const colH = shotColumn(ctx, colW, false);
  canvas.width = Math.round(colW * s) + mapW;
  canvas.height = Math.max(mapH, Math.ceil(colH * s));
  ctx.fillStyle = '#1a1a19';
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.fillStyle = '#0d0d0d';
  ctx.fillRect(Math.round(colW * s), 0, mapW, canvas.height);
  shotMap(ctx, Math.round(colW * s), mapW, mapH);
  ctx.save();
  ctx.scale(s, s);
  shotColumn(ctx, colW, true);
  ctx.restore();
  return new Promise((resolve, reject) => canvas.toBlob((b) => (b ? resolve(b) : reject(new Error('no image'))), 'image/png'));
}

let shotUrl = null;
async function showScreenshot() {
  const btn = $('shotBtn');
  btn.disabled = true;
  btn.textContent = 'Generating…';
  try {
    const blob = await makeScreenshot();
    if (shotUrl) URL.revokeObjectURL(shotUrl);
    shotUrl = URL.createObjectURL(blob);
    $('shotImg').src = shotUrl;
    $('shotSave').href = shotUrl;
    $('shotSave').download = `ev-range-risk-${new Date().toISOString().slice(0, 10)}.png`;
    $('shot').hidden = false;
    $('shotSave').focus();
  } catch (e) {
    $('busy').textContent = 'screenshot failed: ' + e.message;
  } finally {
    btn.disabled = false;
    btn.textContent = 'Generate Screenshot';
  }
}
function closeScreenshot() {
  $('shot').hidden = true;
  $('shotImg').removeAttribute('src');
  if (shotUrl) URL.revokeObjectURL(shotUrl);
  shotUrl = null;
}

// ------------------------------------------------------------------ init
// Phones and tablets (a touch screen no wider than a tablet, or a mobile browser): the page is built for a
// desktop and the static site downloads about 70 MB, so say so first; nothing loads until Continue.
function isMobile() {
  if (navigator.userAgentData?.mobile || /Mobi|Android|iPhone|iPad|iPod/i.test(navigator.userAgent)) return true;
  return matchMedia('(pointer: coarse)').matches && Math.min(screen.width, screen.height) <= 1024;
}
function mobileGate() {
  if (!isMobile()) return Promise.resolve();
  $('loading').hidden = true;
  $('mobileNote').hidden = false;
  $('mobileGo').focus();
  return new Promise((resolve) => $('mobileGo').addEventListener('click', () => {
    $('mobileNote').hidden = true;
    $('loading').hidden = false;
    resolve();
  }, { once: true }));
}

// Settings: a color picker per key entry; the map recolors as you pick
function showKeyColors() {
  $('key').querySelector('.mini').style.background = `linear-gradient(90deg, ${[[0, 25], [25, 45], [45, 60], [60, 80], [80, 100]]
    .map(([a, b], i) => `${toHex(TIERS[i].color)} ${a}% ${b}%`).join(', ')})`;
  document.querySelectorAll('#keyColors input').forEach((el) => { el.value = toHex(TIERS[+el.dataset.i].color); });
  const changed = TIERS.some((t, i) => toHex(t.color) !== toHex(DEFAULT_COLORS[i]));
  $('kcReset').hidden = !changed;
}
function recolor() {
  buildLuts();
  if (lite) { paintRoads(); chunks.forEach(paint); render(); }
  renderLegend();
  if (infoEdge != null) showInfo(infoEdge);
  showKeyColors();
}
function initKeyColors() {
  $('keyColors').innerHTML = TIERS.map((t, i) =>
    `<label class="kc"><input type="color" data-i="${i}" value="${toHex(t.color)}" aria-label="${t.label} color"> ${t.label}</label>`).join('');
  const save = () => {
    const changed = TIERS.some((t, i) => toHex(t.color) !== toHex(DEFAULT_COLORS[i]));
    if (changed) store('evrisk.colors', JSON.stringify(TIERS.map((t) => toHex(t.color))));
    else try { localStorage.removeItem('evrisk.colors'); } catch (e) { /* storage blocked */ }
  };
  document.querySelectorAll('#keyColors input').forEach((el) => {
    el.addEventListener('input', () => {
      if (!isHex(el.value)) return;
      TIERS[+el.dataset.i].color = fromHex(el.value);
      recolor();
    });
    el.addEventListener('change', save);
  });
  $('kcReset').addEventListener('click', () => {
    TIERS.forEach((t, i) => { t.color = DEFAULT_COLORS[i].slice(); });
    recolor();
    save();
  });
  showKeyColors();
}

async function init() {
  await mobileGate();
  // the settings panel as last left (on a narrow screen it starts closed), before the map sizes itself
  const panelPref = stored('evrisk.panelOpen');
  document.body.classList.toggle('panelClosed', panelPref ? panelPref !== '1' : innerWidth < 700);
  // the first view leaves the key's width clear on the right, where there's room for both
  // units as last chosen, else from the browser's language (applied to the panel once it's filled)
  const su = stored('evrisk.units'), sm = stored('evrisk.mass');
  metric = (su === 'mi' || su === 'km' ? su : defaultUnits()) === 'km';
  kgMode = sm === 'lb' || sm === 'kg' ? sm === 'kg' : metric;   // weight follows distance until chosen
  const mapW = $('map').clientWidth, keyW = $('key').offsetWidth;
  const startPad = { top: 20, bottom: 20, left: 20, right: mapW > 3 * keyW ? keyW + 30 : 20 };
  // a phone's screen has 3 or more device pixels per CSS pixel: drawing at 2 looks the same and is far less work
  const pixelRatio = Math.min(devicePixelRatio || 1, LITE_MAX_PIXEL_RATIO);
  map = new maplibregl.Map({
    container: 'map',
    pixelRatio,
    style: BASEMAP_STYLE,
    bounds: START_VIEW, fitBoundsOptions: { padding: startPad }, maxBounds: MAP_BOUNDS,
    // the colored roads are OpenStreetMap data too (the basemap credits its own copy)
    attributionControl: { customAttribution: '<a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">'
      + 'Road data © OpenStreetMap contributors</a> (ODbL) · <a href="licenses.html" target="_blank">Data &amp; licenses</a>' },
  });
  // the dark style names an icon its sprite sheet lacks (circle-11, for small towns): a blank one avoids the warning
  map.on('styleimagemissing', (e) => {
    if (!map.hasImage(e.id)) map.addImage(e.id, { width: 1, height: 1, data: new Uint8Array(4) });
  });
  // hillshade under the basemap's roads and labels: before its first layer that isn't an area fill
  map.on('style.load', () => {
    if (map.getSource('dem')) return;
    map.addSource('dem', { type: 'raster-dem', encoding: 'terrarium', tileSize: 256, maxzoom: 12,
      tiles: ['https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png'],
      attribution: '<a href="https://github.com/tilezen/joerd/blob/master/docs/attribution.md" target="_blank" rel="noopener">Terrain: AWS Terrain Tiles</a>' });
    const before = map.getStyle().layers.find((l) => l.type !== 'background' && l.type !== 'fill')?.id;
    map.addLayer({ id: 'hill', type: 'hillshade', source: 'dem', paint: { 'hillshade-exaggeration': 0.6,
      'hillshade-shadow-color': '#000000', 'hillshade-highlight-color': '#6a6a64' } }, before);
    // the dark style's place names are too dim over hill shading
    for (const l of map.getStyle().layers) {
      if (l.type === 'symbol' && l.id.startsWith('place_')) {
        map.setPaintProperty(l.id, 'text-color', '#b4b3a9');
        map.setPaintProperty(l.id, 'text-halo-color', '#0d0d0d');
      }
    }
  });
  map.on('load', () => map.resize());
  // key (top right): collapsible legend + zoom controls
  const setKeyOpen = (open) => {
    $('key').classList.toggle('open', open);
    $('keyToggle').setAttribute('aria-expanded', String(open));
    $('keyToggle').title = open ? 'Collapse key' : 'Show key';
    store('evrisk.keyOpen', open ? '1' : '0');
  };
  setKeyOpen(stored('evrisk.keyOpen') !== '0');
  // the settings panel: collapsible, remembered
  const setPanelOpen = (open) => {
    document.body.classList.toggle('panelClosed', !open);
    $('panelToggle').setAttribute('aria-expanded', String(open));
    $('panelToggle').title = open ? 'Hide settings' : 'Show settings';
    map.resize();
  };
  setPanelOpen(!document.body.classList.contains('panelClosed'));
  $('panelToggle').addEventListener('click', () => {
    const open = document.body.classList.contains('panelClosed');
    store('evrisk.panelOpen', open ? '1' : '0');
    setPanelOpen(open);
  });
  $('keyToggle').addEventListener('click', () => setKeyOpen(!$('key').classList.contains('open')));
  $('zoomIn').addEventListener('click', () => map.zoomIn());
  $('zoomOut').addEventListener('click', () => map.zoomOut());
  const showZoom = () => { $('zoomLevel').textContent = `Zoom ${map.getZoom().toFixed(1)}`; };
  map.on('zoom', showZoom);
  showZoom();
  scaleCtl = new maplibregl.ScaleControl({ unit: metric ? 'metric' : 'imperial' });
  map.addControl(scaleCtl, 'bottom-left');
  deckOverlay = new deck.MapboxOverlay({ interleaved: false, layers: [], pickingRadius: isMobile() ? 14 : 8,
    useDevicePixels: pixelRatio,
    getTooltip: ({ object, layer }) => layer?.id === 'stations' && object ? { html: stationHtml(object, activeSet.get(object._i)?.level) } : null });
  map.addControl(deckOverlay);

  // the manifest and small files change with each export: always revalidate them (the big parts are
  // named after their contents, so they can stay cached)
  STATIC = await fetch('data/static.json', { cache: 'no-cache' }).then((r) => (r.ok ? r.json() : null)).catch(() => null);
  if (STATIC) startWorker();
  const [v, s, g, ci] = await Promise.all([
    fetch('data/vehicles.json', { cache: 'no-cache' }).then((r) => r.json()),
    STATIC ? staticFile('stations.json').then((u8) => JSON.parse(new TextDecoder().decode(u8)))
      : fetch('data/stations.json').then((r) => r.json()),
    loadGeom(),
    fetch('data/chunks.json', { cache: 'no-cache' }).then((r) => (r.ok ? r.json() : null)).catch(() => null),
  ]);
  vehicles = v; stations = s; geom = g;
  stations.forEach((x, i) => (x._i = i));
  stIndex = new Map(stations.map((x, i) => [x.id, i]));
  updateExclNote();
  $('info').addEventListener('click', onInfoClick);
  $('shotBtn').addEventListener('click', showScreenshot);
  $('shotClose').addEventListener('click', closeScreenshot);
  $('shot').addEventListener('click', (e) => { if (e.target === $('shot')) closeScreenshot(); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !$('shot').hidden) closeScreenshot(); });
  $('exclClear').addEventListener('click', () => {
    setExcluded([...excluded], false);
    const open = $('info').querySelector('[aria-pressed="true"]');
    if (open) closeInfo();
  });
  // tile tiers: a tile size of 0 (or NaN) would make the visible-tile loops run forever, so check them
  const okTier = (t) => t && typeof t.prefix === 'string' && Number.isFinite(t.minzoom) && Number.isFinite(t.deg)
    && t.deg >= 0.01 && t.deg <= 180 && Array.isArray(t.chunks) && t.chunks.every(Array.isArray);
  if (Array.isArray(ci?.tiers)) {
    TIERS_META = ci.tiers.filter(okTier).map((t) => ({ ...t, chunks: new Map(t.chunks.map((c) => [c[0], c])) }));
  }
  // load tiles while the map is still moving (throttled), and once more when it stops
  let moveT = 0;
  map.on('move', () => { const t = performance.now(); if (t - moveT > 200) { moveT = t; updateChunks(); } });
  map.on('moveend', updateChunks);
  lite = buildLite(geom);                  // the highways, in tiles: see liteLayers
  $('loading').hidden = true;
  map.resize();

  // controls
  const months = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'];
  fillSelect($('wMonth'), months.map((m, i) => ({ value: i + 1, text: m })));
  const years = [...new Set(vehicles.map((x) => x.year))].sort((a, b) => b - a);
  fillSelect($('vYear'), years);

  let saved = loadSaved('evrisk', null);
  if (typeof saved !== 'object' || Array.isArray(saved)) saved = null;
  const dv = DEFAULTS.vehicle;
  const def = vehicles.filter((x) => x.make === dv.make && x.model === dv.model)
    .sort((a, b) => (b.year === dv.year) - (a.year === dv.year) || b.year - a.year)[0] || vehicles[0];
  const plain = (x) => (typeof x === 'string' || typeof x === 'number' ? x : undefined);   // not objects
  $('vYear').value = plain(saved?.vYear) || def.year;
  onYear(plain(saved?.vMake) || def.make);
  onMake(plain(saved?.vModel) || def.id);
  const d = DEFAULTS;
  const set = (id, val) => { const el = $(id); if (el.type === 'checkbox') el.checked = !!val; else el.value = val; };
  set('tCharge', d.trip.charge_to_pct); set('tReserve', d.trip.reserve_pct); set('tSpeed', d.trip.speed_pct);
  setField('tPayload', d.trip.payload_lb); set('wMonth', d.weather.month); setField('wManual', d.weather.manual_f);
  set('cDc', d.chargers.dc); set('cL2', d.chargers.l2); set('cL1', d.chargers.l1);
  set('cRestricted', d.chargers.restricted); set('cL2h', d.chargers.l2_hours); set('cL1h', d.chargers.l1_hours);
  set('cRel', d.chargers.rel); set('cShow', d.chargers.show); set('cMinKw', d.chargers.min_kw);
  let mode = d.weather.mode, by = d.chargers.by;
  if (saved) {
    // only restore the panel's own inputs; the server checks every value again anyway
    const own = new Set([...document.querySelectorAll(PANEL_FIELDS)].map((el) => el.id));
    for (const [k, val] of Object.entries(saved)) {
      if (!own.has(k) || ['vYear', 'vMake', 'vModel'].includes(k) || !['string', 'number', 'boolean'].includes(typeof val)) continue;
      if (k in UNIT_FIELDS) { if (Number.isFinite(+val)) setField(k, +val); } else set(k, val);
    }
    if (['avg', 'cold', 'manual'].includes(saved.wMode)) mode = saved.wMode;
    if (['level', 'power'].includes(saved.cBy)) by = saved.cBy;
  }
  // chargers: by level (the DC / L2 / L1 switches) or by power (a minimum kW)
  const setBy = (m) => {
    document.querySelectorAll('#cBy button').forEach((b) => b.classList.toggle('on', b.dataset.v === m));
    $('cLevels').classList.toggle('by-power', m === 'power');   // keeps the wait times, hides the switches
    $('cPower').hidden = m !== 'power';
  };
  setBy(by);
  document.querySelectorAll('#cBy button').forEach((b) => b.addEventListener('click', () => { setBy(b.dataset.v); schedule(); }));
  const setMode = (m) => {
    document.querySelectorAll('#wMode button').forEach((b) => b.classList.toggle('on', b.dataset.v === m));
    $('wMonthL').style.display = m === 'manual' ? 'none' : '';
    $('wManualL').style.display = m === 'manual' ? '' : 'none';
  };
  setMode(mode);
  document.querySelectorAll('#wMode button').forEach((b) => b.addEventListener('click', () => { setMode(b.dataset.v); schedule(); }));
  $('vYear').addEventListener('change', () => onYear());
  $('vMake').addEventListener('change', () => onMake());
  $('vModel').addEventListener('change', onModel);
  document.querySelectorAll(PANEL_FIELDS).forEach((el) => {
    if (['vYear', 'vMake', 'vModel'].includes(el.id)) return;
    if (el.id in UNIT_FIELDS) el.addEventListener('change', () => { readField(el.id); schedule(); });
    else el.addEventListener('change', el.id === 'cShow' ? () => { saveState(); render(); } : schedule);
  });
  // units: everything shown again in the new ones (nothing to recompute)
  setMassUnit(kgMode ? 'kg' : 'lb');
  setUnits(metric ? 'km' : 'mi');
  document.querySelectorAll('#uSys button').forEach((b) => b.addEventListener('click', () => {
    if (b.classList.contains('on')) return;
    setUnits(b.dataset.v);
    store('evrisk.units', b.dataset.v);
    renderLegend();
    updateStartNote();
    if (infoEdge != null) showInfo(infoEdge);
  }));
  document.querySelectorAll('#uMass button').forEach((b) => b.addEventListener('click', () => {
    if (b.classList.contains('on')) return;
    setMassUnit(b.dataset.v);
    store('evrisk.mass', b.dataset.v);
  }));
  // initKeyColors();   // key colors are turned off for now (see buildLuts above)
  // the Trip section's tabs, and placing the start
  $('pickBtn').addEventListener('click', () => setPicking(!picking));
  document.querySelectorAll('#tMode button').forEach((b) => b.addEventListener('click', () => {
    if (b.classList.contains('on')) return;
    setTripMode(b.dataset.v);
    closeInfo();
    updateStartNote();
    render();
    schedule();
  }));
  map.on('click', (e) => { if (picking) setStart(e.lngLat.lng, e.lngLat.lat); });
  // the start as last left: at a charger (by its id, which survives a data rebuild), else a point
  const s0 = saved?.start;
  if (s0 && typeof s0 === 'object' && inBounds(s0.lon, s0.lat)) {
    const st = typeof s0.stationId === 'string' ? stations[stIndex.get(s0.stationId)] : null;
    if (st) start = { lon: st.lon, lat: st.lat, station: st._i, stationId: st.id };
    else start = STATIC ? snapStart(s0.lon, s0.lat) : { lon: s0.lon, lat: s0.lat };
  }
  // the tab as last left (older saves only had the "Start from a specific point" box)
  setTripMode(saved?.tMode === 'start' || (saved && !saved.tMode && saved.tStartOn === true) ? 'start' : 'map');
  updateStartNote();
  paintRoads();
  render();
  updateChunks();
  schedule();   // the vehicle setup above already scheduled one; this just makes sure
}
init();
