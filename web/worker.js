// SPDX-License-Identifier: AGPL-3.0-or-later  (see licenses.html)
/* Static-site compute worker: downloads the routing arrays once, then scores the map for each scenario
   the page sends (compute.js), off the page's main thread.

   page -> worker  {type: 'load'}                    start downloading (data/static.json says what)
                   {type: 'compute', id, sc}         score one scenario
                   {type: 'explain', id, edge}       routes for road piece `edge` in the last scored map
   worker -> page  {type: 'loading', got, total}     download progress, bytes
                   {type: 'ready'} / {type: 'failed', error}
                   {type: 'progress', id, stage, pct}
                   {type: 'result', id, buf}         same layout as the server's /api/result
                   {type: 'error', id, error}
                   {type: 'explain', id, res} / {type: 'explain', id, error} */
'use strict';
importScripts('compute.js');

let D = null, stations = null;
const cache = {};

async function load() {
  const base = new URL('data/', self.location.href).href;
  const manifest = await (await fetch(base + 'static.json', { cache: 'no-cache' })).json();
  const st = manifest.files['stations.json'];
  const extra = st.parts.reduce((n, p) => n + p[1], 0);
  let arraysGot = 0, total = 0, stGot = 0;
  const report = () => postMessage({ type: 'loading', got: arraysGot + stGot, total: total + extra });
  const [arrays, stBytes] = await Promise.all([
    loadArrays(base, manifest, (got, t) => { arraysGot = got; total = t; report(); }),
    fetchParts(base, st.parts, (n) => { stGot += n; report(); }),
  ]);
  D = arrays;
  stations = JSON.parse(new TextDecoder().decode(stBytes));
  if (D.st_core.length !== stations.length) throw new Error('the charger list does not match the routing data');
}

self.onmessage = async (e) => {
  const m = e.data;
  if (m.type === 'load') {
    try {
      await load();
      postMessage({ type: 'ready' });
    } catch (err) {
      postMessage({ type: 'failed', error: String(err.message || err) });
    }
  } else if (m.type === 'explain') {
    try {
      postMessage({ type: 'explain', id: m.id, res: explainRoad(D, cache, m.edge) });
    } catch (err) {
      if (!(err instanceof ScenarioError)) console.error(err);
      postMessage({ type: 'explain', id: m.id, error: String(err.message || err) });
    }
  } else if (m.type === 'compute') {
    try {
      const { meta, code } = computeMap(D, stations, m.sc, cache,
        (stage, pct) => postMessage({ type: 'progress', id: m.id, stage, pct }));
      const buf = packResult(meta, code);
      postMessage({ type: 'result', id: m.id, buf }, [buf]);
    } catch (err) {
      const msg = err instanceof ScenarioError ? err.message : `internal error: ${err.message || err}`;
      if (!(err instanceof ScenarioError)) console.error(err);
      postMessage({ type: 'error', id: m.id, error: msg });
    }
  }
};
