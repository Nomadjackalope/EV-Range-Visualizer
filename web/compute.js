// SPDX-License-Identifier: AGPL-3.0-or-later  (see licenses.html; the map data is ODbL, © OpenStreetMap contributors)
/* Map and trip scoring in the browser, for the static site (pipeline/export_static.py). A port of the
   server's kernels, kept line for line:

     validate        evmap/scenario.py   validate (the start arrives already on the road graph)
     activeStations  evmap/model.py      Model._active_stations
     edgeEnergy      evmap/tripsearch.py _edge_e / edge_energy
     chainWeights    evmap/core.py       _chain_weights
     customize       evmap/cch.py        _init_metric_par + _customize
     query           evmap/cch.py        _seed + _sweep + _gather
     expandMap       evmap/core.py       Core.expand (map mode: distances in and out only)
     colorMap        evmap/core.py score_map + evmap/tripsearch.py color_codes
     computeTrip     evmap/model.py      Model.compute, trip mode (local_search, trip_search_seeds,
                                         Core.expand, score_trip)
     explainRoad     evmap/model.py      Model._explain (map mode: the routes in and out; trip mode: a
                                         route from the start and the way out)

   Same arithmetic in the same order, with Math.fround where numba works in float32, so the colors match
   the server's byte for byte; pipeline/check_static.py checks that (in trip mode, unreachable roads are all
   code 254: the static data has no component table). If you change a kernel on one side, change it here
   too. explainRoad is the exception: it finds routes by another method (see there; a trip's route is the
   best-case one, not the server's fewest-stops search), so check_static.py compares map-mode routes within
   a tolerance. Runs in a Web Worker (worker.js)
   and under Node (the check). The page also uses loadStatic() to download the big files. */
'use strict';

const M_PER_MI = 1609.344;
const UNKNOWN_KW = { dc: 50.0, l2: 7.2, l1: 1.4 };   // evmap/model.py UNKNOWN_KW
const ARRAY_TYPES = { i8: Int8Array, u8: Uint8Array, i16: Int16Array, u16: Uint16Array, i32: Int32Array,
  f32: Float32Array, f64: Float64Array };

class ScenarioError extends Error {}

// ------------------------------------------------------------------ downloading (browser)

// gzip-compressed bytes -> bytes (a host may also have decompressed them already: no gzip magic)
async function gunzipIf(u8) {
  if (u8.length < 2 || u8[0] !== 0x1f || u8[1] !== 0x8b) return u8;
  const s = new Blob([u8]).stream().pipeThrough(new DecompressionStream('gzip'));
  return new Uint8Array(await new Response(s).arrayBuffer());
}

// one manifest entry's parts ([[path, gzipped bytes]]), downloaded and joined; onBytes(n) after each part
async function fetchParts(base, parts, onBytes) {
  const bufs = await Promise.all(parts.map(async ([rel, size]) => {
    const r = await fetch(base + rel);
    if (!r.ok) throw new Error(`${rel}: ${r.status}`);
    const u8 = await gunzipIf(new Uint8Array(await r.arrayBuffer()));
    if (onBytes) onBytes(size);
    return u8;
  }));
  if (bufs.length === 1) return bufs[0];
  const out = new Uint8Array(bufs.reduce((n, b) => n + b.length, 0));
  let o = 0;
  for (const b of bufs) { out.set(b, o); o += b.length; }
  return out;
}

// typed view of bytes (copied first when the offset doesn't suit the type)
function typed(u8, type, n) {
  const T = ARRAY_TYPES[type];
  if (!T) throw new Error(`unknown array type ${type}`);
  if (u8.length !== n * T.BYTES_PER_ELEMENT) throw new Error(`array size ${u8.length} doesn't match ${n} × ${type}`);
  if (u8.byteOffset % T.BYTES_PER_ELEMENT) u8 = u8.slice();
  return new T(u8.buffer, u8.byteOffset, n);
}

// Download every routing array in the manifest: {sizes, name: typed array}. onProgress(got, total) in bytes.
async function loadArrays(base, manifest, onProgress) {
  const entries = Object.entries(manifest.arrays);
  const total = entries.reduce((n, [, a]) => n + a.parts.reduce((m, p) => m + p[1], 0), 0);
  let got = 0;
  const D = { sizes: manifest.sizes };
  await Promise.all(entries.map(async ([name, a]) => {
    const u8 = await fetchParts(base, a.parts, (n) => { got += n; if (onProgress) onProgress(got, total); });
    D[name] = decodeArray(u8, a);
  }));
  return addDownArcs(D);
}

// One manifest array from its downloaded bytes (pipeline/export_static.py write_array). The export stores
// some arrays in a form that compresses better, undone here in this order:
//   shuffle  the bytes are grouped by place (every element's first byte, then every second byte, ...)
//   delta    each element is the difference from the one before
//   months   temperatures, [24 rows of `months` cells]: each monthly mean is the difference from the month
//            before, each monthly low (rows 12-23) the difference from the same month's mean
//   store    the type stored, when it isn't `type`; with scale, the value is float32(stored * scale)
// The bytes belong to the caller no longer: they may be changed in place.
function decodeArray(u8, a) {
  const S = ARRAY_TYPES[a.store || a.type], n = a.n;
  if (!S || !ARRAY_TYPES[a.type]) throw new Error(`unknown array type ${a.store || a.type}`);
  const w = S.BYTES_PER_ELEMENT;
  if (!Number.isInteger(n) || n < 0 || u8.length !== n * w) {
    throw new Error(`array size ${u8.length} doesn't match ${n} × ${a.store || a.type}`);
  }
  if (a.shuffle && w > 1) {
    const out = new Uint8Array(n * w);
    for (let b = 0; b < w; b++) {
      const src = u8.subarray(b * n, (b + 1) * n);
      for (let i = 0, o = b; i < n; i++, o += w) out[o] = src[i];
    }
    u8 = out;
  }
  const s = typed(u8, a.store || a.type, n);
  if (a.delta) for (let i = 1; i < n; i++) s[i] += s[i - 1];        // wraps around like the export's
  if (a.months != null) {
    const c = a.months;
    if (!Number.isInteger(c) || c < 1 || n !== 24 * c) throw new Error('the temperature array has the wrong size');
    for (let i = c; i < 12 * c; i++) s[i] += s[i - c];
    for (let i = 12 * c; i < n; i++) s[i] += s[i - 12 * c];
  }
  if (a.scale == null && (a.store || a.type) === a.type) return s;
  const scale = a.scale == null ? 1 : a.scale;
  if (!Number.isFinite(scale)) throw new Error('the array scale is not a number');
  const out = new ARRAY_TYPES[a.type](n);
  for (let i = 0; i < n; i++) out[i] = s[i] * scale;
  return out;
}

// The downward half of the shortcut hierarchy, rebuilt from the upward arcs so it needn't be downloaded
// (evmap/cch.py _down_csr): for each node its lower neighbors, ascending (down_tail), with the up arc
// each one is (down_arc), and up2down, the place of every up arc in that order. Data exported before
// this was added carries the four arrays, which are kept as they are.
function addDownArcs(D) {
  if (D.down_first && D.down_tail && D.down_arc && D.up2down) return D;
  const { up_first, up_head } = D;
  const n = up_first.length - 1, m = up_head.length;
  if (n < 0 || up_first[n] !== m) throw new Error('the shortcut arrays do not match');
  const first = new Int32Array(n + 1);
  for (let a = 0; a < m; a++) {
    const y = up_head[a];
    if (!(y >= 0 && y < n)) throw new Error('the shortcut arrays do not match');
    first[y + 1]++;
  }
  for (let i = 0; i < n; i++) first[i + 1] += first[i];
  const next = first.slice(0, n);
  const tail = new Int32Array(m), arc = new Int32Array(m), up2down = new Int32Array(m);
  for (let x = 0; x < n; x++) {
    for (let a = up_first[x]; a < up_first[x + 1]; a++) {
      const p = next[up_head[a]]++;
      tail[p] = x;
      arc[p] = a;
      up2down[a] = p;
    }
  }
  D.down_first = first; D.down_tail = tail; D.down_arc = arc; D.up2down = up2down;
  return D;
}

// ------------------------------------------------------------------ scenario check (evmap/scenario.py)

function validate(raw, nStations) {
  const sec = (k) => {
    const s = raw && raw[k];
    if (!s || typeof s !== 'object' || Array.isArray(s)) throw new ScenarioError(`'${k}' must be an object`);
    return s;
  };
  const num = (s, where, key, lo, hi, def, integer) => {
    let v = s[key];
    if (v === undefined || v === null) {
      if (def === undefined) throw new ScenarioError(`${where}.${key} is required`);
      v = def;
    }
    if (typeof v !== 'number' || !Number.isFinite(v)) throw new ScenarioError(`${where}.${key} must be a number`);
    if (integer && !Number.isInteger(v)) throw new ScenarioError(`${where}.${key} must be a whole number`);
    if (v < lo || v > hi) throw new ScenarioError(`${where}.${key} must be between ${lo} and ${hi}`);
    return v;
  };
  const bool = (s, where, key, def) => {
    const v = s[key] === undefined ? def : s[key];
    if (typeof v !== 'boolean') throw new ScenarioError(`${where}.${key} must be true or false`);
    return v;
  };
  const choice = (s, where, key, options, def) => {
    const v = s[key] === undefined ? def : s[key];
    if (!options.includes(v)) throw new ScenarioError(`${where}.${key} must be one of: ${options.join(', ')}`);
    return v;
  };
  const v = sec('vehicle');
  const vehicle = {
    usable_kwh: num(v, 'vehicle', 'usable_kwh', 5, 300), whpm_hwy: num(v, 'vehicle', 'whpm_hwy', 100, 1500),
    mass_kg: num(v, 'vehicle', 'mass_kg', 300, 10000), heat_pump: bool(v, 'vehicle', 'heat_pump', false),
    dc: choice(v, 'vehicle', 'dc', ['CCS', 'NACS', 'CHAdeMO', 'none'], 'CCS'),
    supercharger: bool(v, 'vehicle', 'supercharger', false), ac_kw: num(v, 'vehicle', 'ac_kw', 1, 50, 7.2),
  };
  const t = sec('trip');
  const trip = {
    charge_to_pct: num(t, 'trip', 'charge_to_pct', 10, 100), reserve_pct: num(t, 'trip', 'reserve_pct', 0, 90),
    speed_pct: num(t, 'trip', 'speed_pct', 30, 200, 100), payload_kg: num(t, 'trip', 'payload_kg', 0, 5000, 0),
  };
  if (trip.reserve_pct >= trip.charge_to_pct) {
    throw new ScenarioError('the reserve must be lower than the charge you leave a DC charger with');
  }
  const w = sec('weather');
  const weather = { mode: choice(w, 'weather', 'mode', ['avg', 'cold', 'manual'], 'avg') };
  if (weather.mode === 'manual') weather.manual_f = num(w, 'weather', 'manual_f', -80, 140);
  else weather.month = num(w, 'weather', 'month', 1, 12, undefined, true);
  const c = sec('chargers');
  const chargers = {
    by: choice(c, 'chargers', 'by', ['level', 'power'], 'level'), min_kw: num(c, 'chargers', 'min_kw', 0, 1000, 50),
    dc: bool(c, 'chargers', 'dc', true), l2: bool(c, 'chargers', 'l2', true), l1: bool(c, 'chargers', 'l1', false),
    rv: bool(c, 'chargers', 'rv', false), restricted: bool(c, 'chargers', 'restricted', false),
    temp_closed: bool(c, 'chargers', 'temp_closed', false),
    l2_hours: num(c, 'chargers', 'l2_hours', 0.25, 99, 2), l1_hours: num(c, 'chargers', 'l1_hours', 1, 99, 12),
    min_ports_dc: num(c, 'chargers', 'min_ports_dc', 1, 10, 1, true),
    min_ports_l2: num(c, 'chargers', 'min_ports_l2', 1, 10, 1, true),
  };
  const ex = c.exclude === undefined ? [] : c.exclude;
  if (!Array.isArray(ex)) throw new ScenarioError('chargers.exclude must be a list');
  for (const i of ex) {
    if (!Number.isInteger(i) || i < 0 || i >= nStations) throw new ScenarioError('chargers.exclude holds an unknown charger');
  }
  chargers.exclude = [...new Set(ex)].sort((a, b) => a - b);
  // a trip start: the page has already put it on the road graph (a road piece's end, or a charger);
  // startNode() checks those indexes against the data
  let start = null;
  if (raw.start != null) {
    const s = raw.start;
    if (typeof s !== 'object' || Array.isArray(s)) throw new ScenarioError("'start' must be an object or null");
    start = { soc_pct: num(s, 'start', 'soc_pct', 5, 100, 90) };
    for (const k of ['node', 'piece', 'end', 'station']) if (s[k] !== undefined) start[k] = s[k];
  }
  return { vehicle, trip, weather, chargers, start };
}

// ------------------------------------------------------------------ chargers (evmap/model.py)

// [[station index, level, battery kWh when leaving it]] for every charger that counts
function activeStations(stations, sc) {
  const veh = sc.vehicle, ch = sc.chargers, trip = sc.trip;
  const usable = veh.usable_kwh;
  const reserve = usable * trip.reserve_pct / 100;
  const dcFull = usable * trip.charge_to_pct / 100;
  const conn = veh.dc, scOk = veh.supercharger, acKw = veh.ac_kw;
  const l2h = ch.l2_hours, l1h = ch.l1_hours;
  const excluded = new Set(ch.exclude);
  const byKw = ch.by === 'power', minKw = ch.min_kw;
  const useDc = byKw ? (s) => ((s.kw && s.kw.dc) || UNKNOWN_KW.dc) >= minKw : () => ch.dc;
  const useL2 = byKw ? (s) => ((s.kw && s.kw.l2) || UNKNOWN_KW.l2) >= minKw : () => ch.l2;
  const useL1 = byKw ? UNKNOWN_KW.l1 >= minKw : ch.l1;
  const out = [];
  for (let i = 0; i < stations.length; i++) {
    const s = stations[i];
    if (excluded.has(i)) continue;
    if (s.node < 0 || !(s.status === 'E' || (s.status === 'T' && ch.temp_closed))) continue;
    if (s.access !== 'public' && !ch.restricted) continue;
    if (s.kind === 'rv' && !ch.rv) continue;
    const p = s.ports;
    let dc = 0;
    if (conn === 'CCS' || conn === 'NACS') {
      dc += p.dc_ccs;
      if (conn === 'NACS' || scOk) dc += p.dc_nacs;
    } else if (conn === 'CHAdeMO') {
      dc += p.dc_chademo;
    }
    const l2 = p.l2_j1772 + p.l2_nema + ((conn === 'NACS' || scOk) ? p.l2_nacs : 0);
    if (dc >= ch.min_ports_dc && useDc(s)) {
      out.push([i, 'dc', dcFull]);
    } else if (l2 >= ch.min_ports_l2 && useL2(s)) {
      const kw = Math.min((s.kw && s.kw.l2) || UNKNOWN_KW.l2, acKw) * 0.9;
      const b = l2h >= 24 ? usable : Math.min(usable, reserve + kw * l2h);
      out.push([i, s.kind === 'rv' ? 'rv' : 'l2', b]);
    } else if (useL1 && p.l1 > 0) {
      out.push([i, 'l1', Math.min(usable, reserve + 1.2 * l1h)]);
    }
  }
  return out;
}

// ------------------------------------------------------------------ energy (evmap/tripsearch.py)

function edgeE(miles, up, dn, mph, unpaved, Tc, whpmHwy, mass, load, speedPct, heatPump) {
  let v = mph * speedPct / 100.0;
  v = Math.min(Math.max(v, 10.0), 90.0);
  if (unpaved) v = Math.min(v, 30.0);
  const Tf = Tc * 9.0 / 5.0 + 32.0;
  const r = v / 60.0;
  let whpm = whpmHwy * (0.6 * load + 0.4 * (r * r));
  if (unpaved) whpm *= 1.15;
  whpm *= 1.0 + 0.0035 * Math.min(Math.max(50.0 - Tf, 0.0), 60.0);
  let heat = Math.min(6.0, 0.065 * Math.max(60.0 - Tf, 0.0));
  if (heatPump) {
    const f = 0.45 + (0.85 - 0.45) * Math.min(Math.max((35.0 - Tf) / 40.0, 0.0), 1.0);
    heat *= f;
  }
  const hvac = heat + Math.min(2.0, 0.03 * Math.max(Tf - 75.0, 0.0));
  const eDrive = miles * whpm / 1000.0 + hvac * miles / v;
  const eUp = mass * 9.81 * up / 0.90 / 3.6e6;
  const gDn = mass * 9.81 * dn / 3.6e6;
  const direct = Math.min(gDn, eDrive);
  const e = eDrive + eUp - 0.85 * direct - 0.60 * (gDn - direct);
  return Math.max(e, 1e-6);
}

// kWh to drive each directed edge (Model.edge_kwh)
function edgeEnergy(D, sc) {
  const veh = sc.vehicle, trip = sc.trip, wx = sc.weather;
  const E = D.sizes.E, nc = D.sizes.cells;
  const { dlen, dup, ddn, dmph, dunpaved, ecell, temps } = D;
  const manual = wx.mode === 'manual';
  const Tman = manual ? (wx.manual_f - 32) * 5 / 9 : 0;
  const base = manual ? 0 : (wx.month - 1 + (wx.mode === 'cold' ? 12 : 0)) * nc;
  const payload = trip.payload_kg, massKg = veh.mass_kg;
  const mass = massKg + payload, load = 1 + 0.5 * payload / massKg;
  const out = new Float64Array(E);
  for (let i = 0; i < E; i++) {
    const T = manual ? Tman : temps[base + ecell[i]];
    out[i] = edgeE(dlen[i] / M_PER_MI, dup[i], ddn[i], dmph[i], dunpaved[i] !== 0, T, veh.whpm_hwy, mass, load,
      trip.speed_pct, veh.heat_pump);
  }
  return out;
}

// per chain (core edge): total energy, and the running energy at each chain position (evmap/core.py)
function chainWeights(D, w) {
  const { cedges, cptr } = D;
  const C = cptr.length - 1;
  const prefix = new Float64Array(cedges.length), totals = new Float64Array(C);
  for (let c = 0; c < C; c++) {
    let acc = 0.0;
    for (let p = cptr[c]; p < cptr[c + 1]; p++) {
      acc += w[cedges[p]];
      prefix[p] = acc;
    }
    totals[c] = Math.max(acc, 1e-9);
  }
  return { totals, prefix };
}

// ------------------------------------------------------------------ shortcut hierarchy (evmap/cch.py)

// Metric for core-edge energies w: each up arc x->z takes the cheapest x->w->z over lower neighbors w.
// Nodes are numbered by elimination-tree height, so one pass in node order sees every lower arc final
// (the server runs a level at a time in parallel; the minimum is the same).
function customize(D, w) {
  const { up_first, up_head, down_first, down_tail, down_arc, up2down, arcs, arc_ptr, arc_edge, in_up } = D;
  const K = D.sizes.K, M = up_head.length;
  const fwd = new Float32Array(M).fill(Infinity), bwd = new Float32Array(M).fill(Infinity);
  for (let i = 0; i < arcs.length; i++) {
    let f = Infinity, b = Infinity;
    for (let k = arc_ptr[i]; k < arc_ptr[i + 1]; k++) {
      const e = arc_edge[k], x = w[e];
      if (in_up[e]) { if (x < f) f = x; } else if (x < b) b = x;
    }
    fwd[arcs[i]] = f;                         // Float32Array rounds to nearest, like numba's cast
    bwd[arcs[i]] = b;
  }
  for (let x = 0; x < K; x++) {
    const xs = up_first[x], xe = up_first[x + 1];
    if (xs === xe) continue;
    for (let d = down_first[x]; d < down_first[x + 1]; d++) {
      const lw = down_tail[d], a1 = down_arc[d];          // arc lw -> x
      let j = a1 + 1;                                      // up(lw) after x: all of them are in up(x)
      const we = up_first[lw + 1];
      if (j >= we) continue;
      const b1 = bwd[a1], f1 = fwd[a1];
      let z = up_head[j], lo = xs, hi = xe;
      while (lo < hi) {
        const mid = (lo + hi) >> 1;
        if (up_head[mid] < z) lo = mid + 1; else hi = mid;
      }
      let p = lo;
      for (; j < we; j++) {
        z = up_head[j];
        while (up_head[p] < z) p++;
        let v = Math.fround(b1 + fwd[j]);                 // x -> lw -> z, in float32 like numba
        if (v < fwd[p]) fwd[p] = v;
        v = Math.fround(bwd[j] + f1);                     // z -> lw -> x
        if (v < bwd[p]) bwd[p] = v;
      }
    }
  }
  const fdn = new Float32Array(M), bdn = new Float32Array(M);   // the same in down order, for the up sweep
  for (let q = 0; q < M; q++) {
    fdn[up2down[q]] = fwd[q];
    bdn[up2down[q]] = bwd[q];
  }
  return { fwd, bwd, fdn, bdn };
}

// Exact core distances: from the srcIn sources (with start offsets) to every node, and from every node to
// the nearest srcOut source. Two sweeps (PHAST): upward by height, then downward.
function query(D, metric, srcIn, offIn, srcOut, offOut) {
  const { up_first, up_head, down_first, down_tail, pos } = D;
  const { fwd, bwd, fdn, bdn } = metric;
  const K = D.sizes.K;
  const d = new Float64Array(2 * K).fill(Infinity);
  for (let i = 0; i < srcIn.length; i++) {
    const r = 2 * pos[srcIn[i]];
    if (offIn[i] < d[r]) d[r] = offIn[i];
  }
  for (let i = 0; i < srcOut.length; i++) {
    const r = 2 * pos[srcOut[i]] + 1;
    if (offOut[i] < d[r]) d[r] = offOut[i];
  }
  for (let x = 0; x < K; x++) {
    let b1 = d[2 * x], b2 = d[2 * x + 1];
    for (let k = down_first[x]; k < down_first[x + 1]; k++) {
      const lw = down_tail[k];
      let v = d[2 * lw] + fdn[k];                         // lw -> x
      if (v < b1) b1 = v;
      v = d[2 * lw + 1] + bdn[k];                         // x -> lw
      if (v < b2) b2 = v;
    }
    d[2 * x] = b1;
    d[2 * x + 1] = b2;
  }
  for (let x = K - 1; x >= 0; x--) {
    let b1 = d[2 * x], b2 = d[2 * x + 1];
    for (let a = up_first[x]; a < up_first[x + 1]; a++) {
      const z = up_head[a];
      let v = d[2 * z] + bwd[a];                          // z -> x
      if (v < b1) b1 = v;
      v = d[2 * z + 1] + fwd[a];                          // x -> z
      if (v < b2) b2 = v;
    }
    d[2 * x] = b1;
    d[2 * x + 1] = b2;
  }
  const coreIn = new Float64Array(K), coreOut = new Float64Array(K);
  for (let i = 0; i < K; i++) {
    coreIn[i] = d[2 * pos[i]];
    coreOut[i] = d[2 * pos[i] + 1];
  }
  return { coreIn, coreOut };
}

// ------------------------------------------------------------------ whole graph (evmap/core.py)

// distances for every node from the core distances: chain nodes from either chain end, then the pruned
// dead-end trees from their parents (root first)
function expandMap(D, W, coreIn, coreOut) {
  const { core_full, occ_node, occ_chain, occ_pos, occ_first, occ_second, cu_core, cv_core, order, parent,
    pe_down, pe_up } = D;
  const { w, prefix, totals } = W;
  const N = D.sizes.N;
  const dIn = new Float64Array(N).fill(Infinity), dOut = new Float64Array(N).fill(Infinity);
  for (let i = 0; i < core_full.length; i++) {
    dIn[core_full[i]] = coreIn[i];
    dOut[core_full[i]] = coreOut[i];
  }
  for (let i = 0; i < occ_first.length; i++) {
    const a = occ_first[i], b = occ_second[i];
    const x = occ_node[a], ca = occ_chain[a], pa = prefix[occ_pos[a]];
    let vi = coreIn[cu_core[ca]] + pa;
    let vo = (totals[ca] - pa) + coreOut[cv_core[ca]];
    if (b >= 0) {
      const cb = occ_chain[b], pb = prefix[occ_pos[b]];
      vi = Math.min(vi, coreIn[cu_core[cb]] + pb);
      vo = Math.min(vo, (totals[cb] - pb) + coreOut[cv_core[cb]]);
    }
    dIn[x] = vi;
    dOut[x] = vo;
  }
  for (let k = order.length - 1; k >= 0; k--) {
    const x = order[k], p = parent[x];
    if (p < 0) continue;
    if (pe_down[x] >= 0) dIn[x] = dIn[p] + w[pe_down[x]];
    if (pe_up[x] >= 0) dOut[x] = w[pe_up[x]] + dOut[p];
  }
  return { dIn, dOut };
}

// Python's round(): halves go to the even neighbor
function roundHalfEven(x) {
  const r = Math.round(x);
  return Math.abs(x % 1) === 0.5 && r % 2 !== 0 ? r - 1 : r;
}

// color code per road piece (margin%+100, 254 can't reach, 255 no route) and road miles per legend tier
function colorMap(D, dIn, dOut, smax, reserve, usable) {
  const N = dIn.length;
  const score = new Float64Array(N);
  for (let i = 0; i < N; i++) {
    if (!(dIn[i] < Infinity && dOut[i] < Infinity)) score[i] = -2000.0;
    else {
      const arrive = smax - dIn[i] - reserve;
      score[i] = arrive < 0 ? -1000.0 : (arrive - dOut[i]) / usable * 100.0;
    }
  }
  return colorCodes(D, score);
}

// per road piece: the worst score of its two ends -> code and tier miles (evmap/tripsearch.py color_codes)
function colorCodes(D, score) {
  const { r_u, r_v, r_len } = D;
  const R = r_u.length;
  const code = new Uint8Array(R), miles = new Float64Array(6);
  for (let i = 0; i < R; i++) {
    const s = Math.min(score[r_u[i]], score[r_v[i]]);
    let c, t;
    if (s <= -2000) { c = 255; t = 5; } else if (s <= -1000) { c = 254; t = 4; } else {
      c = roundHalfEven(Math.min(Math.max(s, -100.0), 100.0)) + 100;
      const p = c - 100;
      t = p < 0 ? 3 : p < 10 ? 2 : p < 25 ? 1 : 0;
    }
    code[i] = c;
    miles[t] += r_len[i] / M_PER_MI;
  }
  return { code, miles: Array.from(miles, (m) => roundHalfEven(m * 10) / 10) };
}

// ------------------------------------------------------------------ one scenario

// cache key for the per-road energies: only the settings that change them (Model.weights_key)
function weightsKey(sc) {
  const veh = sc.vehicle, trip = sc.trip, wx = sc.weather;
  return JSON.stringify([veh.whpm_hwy, veh.mass_kg, veh.heat_pump, trip.speed_pct, trip.payload_kg, wx.mode,
    wx.mode === 'manual' ? wx.manual_f : wx.month]);
}

// Score every road piece for a scenario (as the page sends it). cache: {} kept between calls (the last two
// car/temperature metrics). stage(text, pct) reports progress. Returns {meta, code}.
function computeMap(D, stations, raw, cache, stage) {
  const t0 = Date.now();
  stage = stage || (() => {});
  const sc = validate(raw, stations.length);
  const usable = sc.vehicle.usable_kwh;
  const reserve = usable * sc.trip.reserve_pct / 100;
  stage('Matching chargers to your car', 0);
  const act = activeStations(stations, sc);
  if (!act.length) throw new ScenarioError('No chargers match these settings');
  const best = new Map();                       // core node -> most battery when leaving a charger there
  const bestSt = new Map();                     // core node -> that charger (the first with the most)
  for (const [i, , b] of act) {
    const k = D.st_core[i];
    if (k < 0) throw new Error('a charger is not on the core graph');
    if (!(best.get(k) >= b)) { best.set(k, b); bestSt.set(k, i); }
  }
  const src = Int32Array.from(best.keys());
  const budget = Float64Array.from(best.values());
  let smax = -Infinity;
  for (const b of budget) if (b > smax) smax = b;
  const notes = [];
  const key = weightsKey(sc);
  cache.weights = cache.weights || [];
  let W = cache.weights.find((x) => x.key === key);
  if (W) notes.push('weights reused');
  else {
    stage('Energy for every road (speed, climb, temperature)', 3);
    const w = edgeEnergy(D, sc);
    const { totals, prefix } = chainWeights(D, w);
    stage('Preparing shortcuts for this car and temperature', 10);
    W = { key, w, totals, prefix, metric: customize(D, totals) };
    cache.weights.push(W);
    if (cache.weights.length > 2) cache.weights.shift();
  }
  if (sc.start) return computeTrip(D, sc, act, src, bestSt, W, cache, stage, t0, notes);
  stage('Searching from chargers and back to the nearest one', 20);
  const offIn = budget.map((b) => smax - b);
  const { coreIn, coreOut } = query(D, W.metric, src, offIn, src, new Float64Array(src.length));
  stage('Filling in every road', 86);
  const { dIn, dOut } = expandMap(D, W, coreIn, coreOut);
  stage('Coloring roads', 94);
  const { code, miles } = colorMap(D, dIn, dOut, smax, reserve, usable);
  notes.push('in the browser');
  // kept for explainRoad (the routes for a clicked road)
  const srcOff = new Float64Array(D.sizes.K).fill(Infinity);
  src.forEach((k, j) => { srcOff[k] = offIn[j]; });
  cache.last = { mode: 'map', sc, W, dIn, dOut, smax, reserve, usable, srcOff, bestSt, act: new Map(act.map((a) => [a[0], a])) };
  const meta = {
    tier_miles: miles, active: act.map((a) => [a[0], a[1], Math.round(a[2] * 10) / 10]),
    ms: Date.now() - t0, how: notes.join('; '),
  };
  return { meta, code };
}

// ------------------------------------------------------------------ trip from a start point (Model.compute, trip mode)
// The server's trip mode, in the compact graph: a plain search from the start that stops at the first
// junctions (local_search), the most battery you can have at every junction (trip_search_seeds; with no
// charging on the way, the battery you leave with minus the least energy to get there), filled in along chains and dead ends (Core.expand), then scored against the
// distance to the nearest charger (score_trip). Unreachable roads all get code 254 (the server tells
// "disconnected" apart with a component table the static data doesn't carry).

// the graph node a trip starts at: a node index (the check script), a charger, or one end of a road piece
function startNode(D, st) {
  const isIdx = (v, n) => Number.isInteger(v) && v >= 0 && v < n;
  if (isIdx(st.node, D.sizes.N)) return st.node;
  if (isIdx(st.station, D.st_core.length) && D.st_core[st.station] >= 0) return D.core_full[D.st_core[st.station]];
  if (isIdx(st.piece, D.r_u.length) && (st.end === 0 || st.end === 1)) return st.end ? D.r_v[st.piece] : D.r_u[st.piece];
  throw new ScenarioError('The start is not on a mapped road');
}

// a binary heap of (key, node), largest key first; pop() returns the node and leaves its key in .key
class MaxHeap {
  constructor() { this.k = new Float64Array(1024); this.v = new Int32Array(1024); this.n = 0; this.key = 0; }
  push(key, val) {
    if (this.n === this.k.length) {
      const k = new Float64Array(this.n * 2), v = new Int32Array(this.n * 2);
      k.set(this.k); v.set(this.v); this.k = k; this.v = v;
    }
    const { k, v } = this;
    let i = this.n++;
    while (i > 0) {
      const p = (i - 1) >> 1;
      if (k[p] >= key) break;
      k[i] = k[p]; v[i] = v[p]; i = p;
    }
    k[i] = key; v[i] = val;
  }
  pop() {
    const { k, v } = this;
    const topK = k[0], topV = v[0], n = --this.n;
    if (n > 0) {
      const key = k[n], val = v[n];
      let i = 0;
      for (;;) {
        let c = 2 * i + 1;
        if (c >= n) break;
        if (c + 1 < n && k[c + 1] > k[c]) c++;
        if (k[c] <= key) break;
        k[i] = k[c]; v[i] = v[c]; i = c;
      }
      k[i] = key; v[i] = val;
    }
    this.key = topK;
    return topV;
  }
}

// node -> its dead-end-tree children, as {ptr, list}
function childIndex(parent, N) {
  const ptr = new Int32Array(N + 1);
  for (let i = 0; i < N; i++) if (parent[i] >= 0) ptr[parent[i] + 1]++;
  for (let v = 0; v < N; v++) ptr[v + 1] += ptr[v];
  const fill = ptr.slice(0, N), list = new Int32Array(ptr[N]);
  for (let i = 0; i < N; i++) if (parent[i] >= 0) list[fill[parent[i]]++] = i;
  return { ptr, list };
}

// every road edge leaving node u, as f(next node, edge), read from the compact graph
function forEachOut(D, X, u, f) {
  const { parent, pe_up, pe_down, cptr, cedges, occ_first, occ_second, occ_pos } = D;
  for (let j = X.kids.ptr[u]; j < X.kids.ptr[u + 1]; j++) {
    const ch = X.kids.list[j];
    if (pe_down[ch] >= 0) f(ch, pe_down[ch]);
  }
  if (parent[u] >= 0) {                                   // in a dead-end tree: up to its parent
    if (pe_up[u] >= 0) f(parent[u], pe_up[u]);
    return;
  }
  const k = X.coreOf[u];
  if (k >= 0) {                                           // a junction: the first edge of each chain out
    for (let j = X.outC.ptr[k]; j < X.outC.ptr[k + 1]; j++) {
      const p = cptr[X.outC.list[j]];
      f(X.head[p], cedges[p]);
    }
    return;
  }
  const i = X.interior[u];                                // inside a chain: the next edge along it
  if (i < 0) return;
  for (const a of [occ_first[i], occ_second[i]]) if (a >= 0) f(X.head[occ_pos[a] + 1], cedges[occ_pos[a] + 1]);
}

// Dijkstra from s over the whole graph, not past junctions, up to `limit` kWh (tripsearch.local_search).
// Returns the distances and, for the nodes reached, the [previous node, edge] they were reached by.
function localSearch(D, X, w, s, limit) {
  const dist = new Float64Array(D.sizes.N).fill(Infinity), pred = new Map();
  const heap = new MaxHeap();
  dist[s] = 0.0;
  heap.push(-0.0, s);
  while (heap.n) {
    const u = heap.pop(), d = -heap.key;
    if (d > dist[u]) continue;
    if (X.coreOf[u] >= 0 && u !== s) continue;
    forEachOut(D, X, u, (v, e) => {
      const nd = d + w[e];
      if (nd < dist[v] && nd <= limit) {
        dist[v] = nd;
        pred.set(v, [u, e]);
        heap.push(-nd, v);
      }
    });
  }
  return { dist, pred };
}

// battery after charging at a node: arriving with e, a DC top-up to B, or A kWh from AC (tripsearch._charge)
function charge(e, B, A, usable) {
  let out = e;
  if (B > out) out = B;
  if (A > 0.0) {
    const x = Math.min(e + A, usable);
    if (x > out) out = x;
  }
  return out;
}

// most battery on arrival (arr) and when leaving (dep) at every junction, from the junctions the local
// search reached, never below the reserve (tripsearch.trip_search_seeds)
function tripSearch(D, X, totals, loc, s0, reserve, usable, nodeB, nodeA) {
  const { core_full, cv_core } = D;
  const K = core_full.length;
  const arr = new Float64Array(K).fill(-Infinity), dep = new Float64Array(K).fill(-Infinity);
  const heap = new MaxHeap();
  for (let k = 0; k < K; k++) {
    const l = loc[core_full[k]];
    if (!(l < Infinity)) continue;
    const e = s0 - l;
    if (e >= reserve && e > arr[k]) {
      arr[k] = e;
      const d0 = charge(e, nodeB[k], nodeA[k], usable);
      if (d0 > dep[k]) { dep[k] = d0; heap.push(d0, k); }
    }
  }
  while (heap.n) {
    const u = heap.pop(), kk = heap.key;
    if (kk < dep[u] - 1e-12) continue;
    for (let j = X.outC.ptr[u]; j < X.outC.ptr[u + 1]; j++) {
      const c = X.outC.list[j], v = cv_core[c];
      const ev = kk - totals[c];
      if (ev < reserve || ev <= arr[v] + 1e-9) continue;
      arr[v] = ev;
      const dv = charge(ev, nodeB[v], nodeA[v], usable);
      if (dv > dep[v] + 1e-9) { dep[v] = dv; heap.push(dv, v); }
    }
  }
  return { arr, dep };
}

// battery on arrival at every node from the junction values (Core.expand, trip part)
function expandTrip(D, W, arrC, depC, reserve) {
  const { core_full, occ_node, occ_chain, occ_pos, occ_first, occ_second, cu_core, order, parent, pe_down } = D;
  const { w, prefix } = W;
  const arr = new Float64Array(D.sizes.N).fill(-Infinity);
  for (let k = 0; k < core_full.length; k++) arr[core_full[k]] = depC[k];
  for (let i = 0; i < occ_first.length; i++) {
    const a = occ_first[i], b = occ_second[i];
    let v = depC[cu_core[occ_chain[a]]] - prefix[occ_pos[a]];
    if (b >= 0) v = Math.max(v, depC[cu_core[occ_chain[b]]] - prefix[occ_pos[b]]);
    arr[occ_node[a]] = v >= reserve ? v : -Infinity;
  }
  for (let k = order.length - 1; k >= 0; k--) {
    const x = order[k], p = parent[x];
    if (p < 0 || pe_down[x] < 0) continue;
    const a = arr[p] - w[pe_down[x]];
    arr[x] = a >= reserve ? a : -Infinity;
  }
  for (let k = 0; k < core_full.length; k++) arr[core_full[k]] = arrC[k];
  return arr;
}

function computeTrip(D, sc, act, src, bestSt, W, cache, stage, t0, notes) {
  const usable = sc.vehicle.usable_kwh;
  const reserve = usable * sc.trip.reserve_pct / 100;
  const s = startNode(D, sc.start);
  const s0 = usable * sc.start.soc_pct / 100;
  const K = D.sizes.K;
  stage('Searching from your start', 20);
  const X = routeIndex(D);
  if (!X.kids) X.kids = childIndex(D.parent, D.sizes.N);
  // per junction: DC top-up level, AC kWh added, and a charging stop's cost. A trip from a start doesn't
  // charge on the way (as on the server), so none can; the searches still take them.
  const nodeB = new Float64Array(K).fill(-Infinity), nodeA = new Float64Array(K), nodeP = new Float64Array(K);
  const { dist: loc, pred: locPred } = localSearch(D, X, W.w, s, s0 - reserve);
  const { arr: arrC, dep: depC } = tripSearch(D, X, W.totals, loc, s0, reserve, usable, nodeB, nodeA);
  stage('Searching to the nearest chargers', 60);
  const { coreOut } = query(D, W.metric, new Int32Array(0), new Float64Array(0), src, new Float64Array(src.length));
  stage('Filling in every road', 86);
  const { dOut } = expandMap(D, W, new Float64Array(K).fill(Infinity), coreOut);
  const arr = expandTrip(D, W, arrC, depC, reserve);
  stage('Coloring roads', 94);
  const N = D.sizes.N, score = new Float64Array(N);
  for (let i = 0; i < N; i++) {                         // tripsearch.score_trip
    let a = arr[i];
    const la = s0 - loc[i];
    if (la >= reserve && la > a) { a = la; arr[i] = a; }
    if (a > -Infinity) score[i] = (dOut[i] < Infinity ? a - reserve - dOut[i] : -usable) / usable * 100.0;
    else score[i] = -1000.0;
  }
  const { code, miles } = colorCodes(D, score);
  notes.push('trip in the browser');
  const srcOff = new Float64Array(K).fill(Infinity);    // every counted charger ends the way out
  src.forEach((k) => { srcOff[k] = 0; });
  cache.last = { mode: 'trip', sc, W, dOut, arr, loc, locPred, s, s0, reserve, usable, nodeB,
    nodeA, nodeP, srcOff, bestSt, act: new Map(act.map((a) => [a[0], a])) };
  const meta = {
    tier_miles: miles, active: act.map((a) => [a[0], a[1], Math.round(a[2] * 10) / 10]), start: { node: s },
    ms: Date.now() - t0, how: notes.join('; '),
  };
  return { meta, code };
}

// ------------------------------------------------------------------ routes for a clicked road (Model.explain)
// The distances computeMap keeps (dIn: from the best charger to each node, dOut: from each node to the
// nearest charger) are exact, so a shortest route is found by stepping from the spot to whichever
// neighbor continues the cheapest way, until a charger is reached: no search needed. The graph is walked
// in its compact form: dead-end trees (parent), chains of road between junctions, and junctions (core).

// for every value v in [0, n): the indexes i with keys[i] === v (or keys2[i] === v), as {ptr, list}
function groupBy(n, keys, keys2) {
  const ptr = new Int32Array(n + 1);
  for (const ks of [keys, keys2]) if (ks) for (let i = 0; i < ks.length; i++) ptr[ks[i] + 1]++;
  for (let v = 0; v < n; v++) ptr[v + 1] += ptr[v];
  const fill = ptr.slice(0, n), list = new Int32Array(ptr[n]);
  for (const ks of [keys, keys2]) if (ks) for (let i = 0; i < ks.length; i++) list[fill[ks[i]]++] = i;
  return { ptr, list };
}

// lookup tables for the walks, built on the first click (~80 MB)
function routeIndex(D) {
  if (D.routeIndex) return D.routeIndex;
  const { core_full, occ_node, occ_first, occ_pos, cedges, cptr, cu_core, cv_core, r_u, r_v } = D;
  const N = D.sizes.N, K = core_full.length, C = cptr.length - 1;
  const coreOf = new Int32Array(N).fill(-1);
  for (let k = 0; k < K; k++) coreOf[core_full[k]] = k;
  const interior = new Int32Array(N).fill(-1);          // node -> its index in occ_first / occ_second
  for (let i = 0; i < occ_first.length; i++) interior[occ_node[occ_first[i]]] = i;
  const head = new Int32Array(cedges.length);           // chain position -> the node its edge ends at
  for (let a = 0; a < occ_node.length; a++) head[occ_pos[a]] = occ_node[a];
  for (let c = 0; c < C; c++) head[cptr[c + 1] - 1] = core_full[cv_core[c]];
  D.routeIndex = { coreOf, interior, head, outC: groupBy(K, cu_core), inC: groupBy(K, cv_core),
    pieces: groupBy(N, r_u, r_v) };
  return D.routeIndex;
}

// from node x to the nearest charger along dOut: {nodes, edges} in driving order, or null
function walkOut(D, X, L, x) {
  const { parent, pe_up, cptr, cedges, cv_core, core_full, occ_first, occ_second, occ_chain, occ_pos } = D;
  const { totals, prefix } = L.W, dOut = L.dOut;
  const nodes = [x], edges = [], seen = new Set();
  for (;;) {
    if (parent[x] >= 0) {                                 // dead-end tree: out through its parent
      if (pe_up[x] < 0) return null;
      edges.push(pe_up[x]);
      x = parent[x];
      nodes.push(x);
      continue;
    }
    const k = X.coreOf[x];
    let c = -1, from = 0, best = Infinity;
    if (k >= 0) {
      if (L.srcOff[k] < Infinity) return { nodes, edges, core: k };   // a charger (all start at 0 out)
      if (seen.has(k)) return null;
      seen.add(k);
      for (let j = X.outC.ptr[k]; j < X.outC.ptr[k + 1]; j++) {
        const cc = X.outC.list[j], v = totals[cc] + dOut[core_full[cv_core[cc]]];
        if (v < best) { best = v; c = cc; from = cptr[cc]; }
      }
    } else {
      const i = X.interior[x];
      if (i < 0) return null;
      for (const a of [occ_first[i], occ_second[i]]) {
        if (a < 0) continue;
        const ca = occ_chain[a], v = totals[ca] - prefix[occ_pos[a]] + dOut[core_full[cv_core[ca]]];
        if (v < best) { best = v; c = ca; from = occ_pos[a] + 1; }
      }
    }
    if (c < 0 || best === Infinity) return null;
    for (let p = from; p < cptr[c + 1]; p++) { edges.push(cedges[p]); nodes.push(X.head[p]); }
    x = nodes[nodes.length - 1];
  }
}

// from the best charger to node x along dIn (walked backwards from x): {nodes, edges} in driving order
function walkIn(D, X, L, x) {
  const { parent, pe_down, cptr, cedges, cu_core, core_full, occ_first, occ_second, occ_chain, occ_pos } = D;
  const { totals, prefix } = L.W, dIn = L.dIn;
  const nodes = [x], edges = [], seen = new Set();
  const done = (k) => ({ nodes: nodes.reverse(), edges: edges.reverse(), core: k });
  for (;;) {
    if (parent[x] >= 0) {                                 // dead-end tree: in through its parent
      if (pe_down[x] < 0) return null;
      edges.push(pe_down[x]);
      x = parent[x];
      nodes.push(x);
      continue;
    }
    const k = X.coreOf[x];
    let c = -1, to = 0, best;
    if (k >= 0) {
      best = L.srcOff[k];                                 // starting at this charger, if one is here
      if (seen.has(k)) return null;
      seen.add(k);
      for (let j = X.inC.ptr[k]; j < X.inC.ptr[k + 1]; j++) {
        const cc = X.inC.list[j], v = dIn[core_full[cu_core[cc]]] + totals[cc];
        if (v < best) { best = v; c = cc; to = cptr[cc + 1] - 1; }
      }
      if (c < 0) return best < Infinity ? done(k) : null;
    } else {
      const i = X.interior[x];
      if (i < 0) return null;
      best = Infinity;
      for (const a of [occ_first[i], occ_second[i]]) {
        if (a < 0) continue;
        const ca = occ_chain[a], v = dIn[core_full[cu_core[ca]]] + prefix[occ_pos[a]];
        if (v < best) { best = v; c = ca; to = occ_pos[a]; }
      }
      if (c < 0 || best === Infinity) return null;
    }
    for (let p = to; p >= cptr[c]; p--) {
      edges.push(cedges[p]);
      nodes.push(p > cptr[c] ? X.head[p - 1] : core_full[cu_core[c]]);
    }
    x = nodes[nodes.length - 1];
  }
}

// a route's numbers (Model._path_stats) and its road pieces for drawing: p when driven r_u -> r_v, ~p
// when driven the other way
function routeInfo(D, X, L, route) {
  const { dlen, dup, ddn, ecell, temps, r_u, r_v, r_len } = D;
  const { nodes, edges } = route;
  const wx = L.sc.weather, w = L.W.w;
  const manual = wx.mode === 'manual';
  const base = manual ? 0 : (wx.month - 1 + (wx.mode === 'cold' ? 12 : 0)) * D.sizes.cells;
  let m = 0, up = 0, dn = 0, kwh = 0, tw = 0, twm = 0;
  const pieces = [];
  for (let k = 0; k < edges.length; k++) {
    const e = edges[k], mi = dlen[e] / M_PER_MI;
    const T = manual ? (wx.manual_f - 32) * 5 / 9 : temps[base + ecell[e]];
    m += mi; up += dup[e]; dn += ddn[e]; kwh += w[e];
    tw += T * (mi + 1e-9); twm += mi + 1e-9;
    const a = nodes[k], b = nodes[k + 1];
    let got = null, gap = Infinity;
    for (let j = X.pieces.ptr[a]; j < X.pieces.ptr[a + 1]; j++) {
      const p = X.pieces.list[j], fwd = r_u[p] === a && r_v[p] === b;
      if (!fwd && !(r_u[p] === b && r_v[p] === a)) continue;
      const g = Math.abs(r_len[p] - dlen[e]);           // parallel pieces: the one this edge was made from
      if (g < gap) { gap = g; got = fwd ? p : ~p; }
    }
    if (got !== null) pieces.push(got);
  }
  return { miles: m, climb_ft: up * 3.281, descent_ft: dn * 3.281, kwh,
    avg_temp_f: edges.length ? tw / twm * 9 / 5 + 32 : 0, pieces, edges };
}

const round1 = (x) => Math.round(x * 10) / 10;

// Trip mode: the route a click shows, start -> node x (tripsearch.route_search, run on the junction graph):
// least driving energy, never below the reserve, where each charging stop costs its wait as driving energy
// (nodeP), so the route only stops when it has to and prefers quick DC stops. Up to ROUTE_K non-dominated
// (cost, battery) labels per junction. Returns {nodes, edges, charges: [{at, k, arrive, leave}], arrive}
// with charges at node index `at`, or null.
const ROUTE_K = 8, ROUTE_LABELS = 8e6;
function routeSearch(D, X, L, x) {
  const { parent, pe_down, cptr, cedges, cv_core, cu_core, core_full, occ_first, occ_second, occ_chain, occ_pos } = D;
  const { w, totals, prefix } = L.W;
  const { reserve, usable, nodeB, nodeA, nodeP, loc } = L;
  const K = core_full.length;
  // the ways into x: from a junction (along part of a chain, then down a dead end), and the energy it takes
  const up = [];                                          // [edge, node above] from x up to the tree's root
  let x0 = x, down = 0;
  while (parent[x0] >= 0 && down < Infinity) {
    if (pe_down[x0] < 0) down = Infinity;
    else { down += w[pe_down[x0]]; up.push([pe_down[x0], parent[x0]]); x0 = parent[x0]; }
  }
  const entries = [];                                     // [junction, energy to x, chain (-1: none), position]
  if (down < Infinity) {
    if (X.coreOf[x0] >= 0) entries.push([X.coreOf[x0], down, -1, 0]);
    else if (X.interior[x0] >= 0) {
      const i = X.interior[x0];
      for (const a of [occ_first[i], occ_second[i]]) {
        if (a >= 0) entries.push([cu_core[occ_chain[a]], down + prefix[occ_pos[a]], occ_chain[a], occ_pos[a]]);
      }
    }
  }
  const entryAt = new Map();
  entries.forEach((en, j) => { if (!entryAt.has(en[0])) entryAt.set(en[0], []); entryAt.get(en[0]).push(j); });

  // the label pool: cost, battery, previous label, junction (for the destination: its entry, -1 straight
  // from the start), and how it was reached: a chain, -1 from the start, -2 charged here, -3 the destination
  let cap = 1 << 18, n = 0;
  let lc = new Float64Array(cap), le = new Float64Array(cap), lp = new Int32Array(cap), ln = new Int32Array(cap);
  let lhow = new Int32Array(cap), dead = new Uint8Array(cap);
  const live = new Int32Array(K * ROUTE_K).fill(-1);
  const add = (c, e, pred, v, how) => {
    if (n === cap) {
      if (cap >= ROUTE_LABELS) return -1;
      cap *= 2;
      const g = (A) => { const B = new A.constructor(cap); B.set(A); return B; };
      lc = g(lc); le = g(le); lp = g(lp); ln = g(ln); lhow = g(lhow); dead = g(dead);
    }
    lc[n] = c; le[n] = e; lp[n] = pred; ln[n] = v; lhow[n] = how;
    return n++;
  };
  const insert = (v, c, e, pred, how) => {             // tripsearch._insert
    const base = v * ROUTE_K;
    for (let k = 0; k < ROUTE_K; k++) {
      const j = live[base + k];
      if (j >= 0 && !dead[j] && lc[j] <= c + 1e-12 && le[j] >= e - 1e-12) return -1;
    }
    let free = -1, worst = -1, worstc = -1.0;
    for (let k = 0; k < ROUTE_K; k++) {
      const j = live[base + k];
      if (j < 0 || dead[j]) { if (free === -1) free = k; continue; }
      if (c <= lc[j] && e >= le[j]) { dead[j] = 1; if (free === -1) free = k; continue; }
      if (lc[j] > worstc) { worstc = lc[j]; worst = k; }
    }
    if (free === -1) {
      if (c < worstc) { dead[live[base + worst]] = 1; free = worst; } else return -1;
    }
    const id = add(c, e, pred, v, how);
    if (id >= 0) live[base + free] = id;
    return id;
  };
  const heap = new MaxHeap();                             // cheapest first: keys are -cost
  const reach = (v, c, e, pred, how) => {                 // a label at junction v, then charging there
    const a = insert(v, c, e, pred, how);
    if (a < 0) return;
    heap.push(-c, a);
    if (nodeB[v] > -Infinity || nodeA[v] > 0.0) {
      const f = charge(e, nodeB[v], nodeA[v], usable);
      if (f > e + 0.5) {
        const b = insert(v, c + nodeP[v], f, a, -2);
        if (b >= 0) heap.push(-(c + nodeP[v]), b);
      }
    }
  };
  for (let k = 0; k < K; k++) {                           // junctions the start reaches directly
    const l = loc[core_full[k]];
    if (l < Infinity && L.s0 - l >= reserve) reach(k, l, L.s0 - l, -1, -1);
  }
  if (loc[x] < Infinity && L.s0 - loc[x] >= reserve) {    // x itself, without passing a junction
    const d = add(loc[x], L.s0 - loc[x], -1, -1, -3);
    if (d >= 0) heap.push(-loc[x], d);
  }
  let dest = -1;
  while (heap.n) {
    const li = heap.pop(), c = -heap.key;
    if (dead[li]) continue;
    if (lhow[li] === -3) { dest = li; break; }
    const u = ln[li], e = le[li];
    for (const j of entryAt.get(u) || []) {
      const ee = e - entries[j][1];
      if (ee < reserve) continue;
      const d = add(c + entries[j][1], ee, li, j, -3);
      if (d >= 0) heap.push(-(c + entries[j][1]), d);
    }
    for (let j = X.outC.ptr[u]; j < X.outC.ptr[u + 1]; j++) {
      const ch = X.outC.list[j], ev = e - totals[ch];
      if (ev >= reserve) reach(cv_core[ch], c + totals[ch], ev, li, ch);
    }
  }
  if (dest < 0) return null;

  // the route, walked back from x
  const nodes = [x], edges = [], marks = [];
  const back = (edge, node) => { edges.push(edge); nodes.push(node); };
  const chainBack = (ch, to) => {
    for (let p = to; p >= cptr[ch]; p--) back(cedges[p], p > cptr[ch] ? X.head[p - 1] : core_full[cu_core[ch]]);
  };
  const local = (y) => {                                  // straight from the start (the local search)
    while (y !== L.s) {
      const q = L.locPred.get(y);
      if (!q) return false;
      back(q[1], q[0]);
      y = q[0];
    }
    return true;
  };
  if (ln[dest] < 0) {
    if (!local(x)) return null;
  } else {
    for (const [edge, node] of up) back(edge, node);
    const en = entries[ln[dest]];
    if (en[2] >= 0) chainBack(en[2], en[3]);
    for (let l = lp[dest]; l >= 0; l = lp[l]) {
      const how = lhow[l];
      if (how >= 0) chainBack(how, cptr[how + 1] - 1);
      else if (how === -2) marks.push({ at: nodes.length - 1, k: ln[l], arrive: le[lp[l]], leave: le[l] });
      else if (!local(core_full[ln[l]])) return null;
    }
  }
  const last = nodes.length - 1;
  nodes.reverse();
  edges.reverse();
  const charges = marks.map((m) => ({ ...m, at: last - m.at })).reverse();
  return { nodes, edges, charges, arrive: le[dest] };
}

// Trip mode: the route to node x in the server's layout (Model._trip_route), with road pieces
function tripRoute(D, X, L, x) {
  const r = routeSearch(D, X, L, x);
  if (!r) return null;
  const { nodes, edges, charges } = r, usable = L.usable;
  const legs = [];
  const leg = (a, b, lv) => {
    if (b <= a) return;
    const info = routeInfo(D, X, L, { nodes: nodes.slice(a, b + 1), edges: edges.slice(a, b) });
    delete info.edges;
    legs.push({ ...info, leave_pct: round1(lv / usable * 100) });
  };
  let from = 0, leave = L.s0;
  for (const c of charges) { leg(from, c.at, leave); from = c.at; leave = c.leave; }
  leg(from, edges.length, leave);
  const stops = charges.map((c) => {
    const station = L.bestSt.get(c.k), a = L.act.get(station);
    return { station, level: a ? a[1] : null, arrive_pct: round1(c.arrive / usable * 100),
      leave_pct: round1(c.leave / usable * 100), at_start: c.at === 0 };
  });
  return { legs, stops, miles: legs.reduce((m, l) => m + l.miles, 0), kwh: legs.reduce((m, l) => m + l.kwh, 0),
    arrive_pct: round1(r.arrive / usable * 100), start_pct: round1(L.s0 / usable * 100),
    lastEdge: edges.length ? edges[edges.length - 1] : -1 };
}

// Details for road piece `piece` in the last map computeMap scored, like the server's /api/explain but with
// road pieces instead of coordinates, and no road name or elevation (not in the static data).
function explainRoad(D, cache, piece) {
  const L = cache.last;
  if (!L) throw new ScenarioError('No scenario computed yet');
  if (!(Number.isInteger(piece) && piece >= 0 && piece < D.r_u.length)) throw new ScenarioError('unknown road piece');
  const X = routeIndex(D);
  const { dOut, reserve, usable } = L;
  const trip = L.mode === 'trip';
  const pct = trip
    ? (n) => (L.arr[n] > -Infinity ? (dOut[n] < Infinity ? L.arr[n] - reserve - dOut[n] : -usable) / usable * 100 : NaN)
    : (n) => (L.dIn[n] < Infinity && dOut[n] < Infinity ? (L.smax - L.dIn[n] - reserve - dOut[n]) / usable * 100 : NaN);
  const u = D.r_u[piece], v = D.r_v[piece];
  const pu = Number.isFinite(pct(u)) ? pct(u) : 1e9, pv = Number.isFinite(pct(v)) ? pct(v) : 1e9;
  const node = pu <= pv ? u : v;
  const res = { mode: L.mode, usable_kwh: usable, reserve_kwh: reserve };
  let tempEdge = -1;
  if (trip && L.arr[node] > -Infinity) {
    res.arrive_pct = round1(L.arr[node] / usable * 100);
    res.trip = tripRoute(D, X, L, node);
    if (res.trip) {
      tempEdge = res.trip.lastEdge;                       // the temperature of the road into this spot
      delete res.trip.lastEdge;
    }
  }
  const { dIn, smax } = L;
  if (!trip && dIn[node] < Infinity) {
    const r = walkIn(D, X, L, node);
    if (r) {
      const st = L.bestSt.get(r.core), a = L.act.get(st);
      const info = routeInfo(D, X, L, r);
      if (info.edges.length) tempEdge = info.edges[info.edges.length - 1];
      res.inbound = { station: st, level: a[1], start_kwh: round1(a[2]), arrive_kwh: round1(smax - dIn[node]), ...info };
    }
    res.arrive_pct = round1((smax - dIn[node]) / usable * 100);
  }
  if (dOut[node] < Infinity) {
    const r = walkOut(D, X, L, node);
    if (r) {
      const st = L.bestSt.get(r.core), a = L.act.get(st);
      const info = routeInfo(D, X, L, r);
      if (info.edges.length) tempEdge = info.edges[0];
      res.outbound = { station: st, level: a ? a[1] : null, ...info };
    }
  }
  if (Number.isFinite(pct(node))) res.margin_pct = round1(pct(node));
  if (tempEdge >= 0) {
    const wx = L.sc.weather;
    const T = wx.mode === 'manual' ? (wx.manual_f - 32) * 5 / 9
      : D.temps[(wx.month - 1 + (wx.mode === 'cold' ? 12 : 0)) * D.sizes.cells + D.ecell[tempEdge]];
    res.temp_f = Math.round(T * 9 / 5 + 32);
  }
  for (const k of ['inbound', 'outbound']) if (res[k]) delete res[k].edges;
  return res;
}

// the server's /api/result layout: [u32 json length][json][pad to 4][u8 code per road piece]
function packResult(meta, code) {
  const j = new TextEncoder().encode(JSON.stringify(meta));
  const pad = (4 - ((4 + j.length) % 4)) % 4;
  const buf = new ArrayBuffer(4 + j.length + pad + code.length);
  const u8 = new Uint8Array(buf);
  new DataView(buf).setUint32(0, j.length, true);
  u8.set(j, 4);
  u8.fill(0x20, 4 + j.length, 4 + j.length + pad);
  u8.set(code, 4 + j.length + pad);
  return buf;
}

if (typeof module === 'object' && module.exports) {
  module.exports = { ScenarioError, validate, activeStations, edgeEnergy, chainWeights, customize, query, expandMap,
    colorMap, computeMap, explainRoad, packResult, typed, decodeArray, addDownArcs };
}
