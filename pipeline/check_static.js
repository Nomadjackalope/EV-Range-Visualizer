// Runs web/compute.js under Node on the exported static data, for pipeline/check_static.py.
//   node pipeline/check_static.js <data/static/data> <scenarios.json> <out folder> [pieces.json]
// Writes <out>/<k>.bin (one color code per road piece) and <out>/<k>.json (meta) per scenario, and with
// a list of road pieces, <out>/<k>.explain.json: the routes for each of them (explainRoad).
'use strict';
const fs = require('fs');
const path = require('path');
const zlib = require('zlib');
const C = require(path.join(__dirname, '..', 'web', 'compute.js'));

const [dataDir, scenFile, outDir, piecesFile] = process.argv.slice(2);
const pieces = piecesFile ? JSON.parse(fs.readFileSync(piecesFile, 'utf8')) : [];
const manifest = JSON.parse(fs.readFileSync(path.join(dataDir, 'static.json'), 'utf8'));
const read = (parts) => {
  const bufs = parts.map(([rel]) => {
    const b = fs.readFileSync(path.join(dataDir, rel));
    return b[0] === 0x1f && b[1] === 0x8b ? zlib.gunzipSync(b) : b;
  });
  return new Uint8Array(Buffer.concat(bufs));      // a fresh buffer, offset 0
};
let t = Date.now();
const D = { sizes: manifest.sizes };
for (const [name, a] of Object.entries(manifest.arrays)) D[name] = C.decodeArray(read(a.parts), a);
C.addDownArcs(D);
const stations = JSON.parse(Buffer.from(read(manifest.files['stations.json'].parts)).toString('utf8'));
console.log(`loaded in ${Date.now() - t} ms`);
fs.mkdirSync(outDir, { recursive: true });
const cache = {};
JSON.parse(fs.readFileSync(scenFile, 'utf8')).forEach((sc, k) => {
  t = Date.now();
  try {
    const { meta, code } = C.computeMap(D, stations, sc, cache);
    fs.writeFileSync(path.join(outDir, `${k}.bin`), code);
    fs.writeFileSync(path.join(outDir, `${k}.json`), JSON.stringify(meta));
    console.log(`scenario ${k}: ${Date.now() - t} ms (${meta.how})`);
    if (pieces.length) {
      t = Date.now();
      const ex = pieces.map((p) => C.explainRoad(D, cache, p));
      fs.writeFileSync(path.join(outDir, `${k}.explain.json`), JSON.stringify(ex));
      console.log(`scenario ${k}: routes for ${pieces.length} roads in ${Date.now() - t} ms`);
    }
  } catch (e) {
    fs.writeFileSync(path.join(outDir, `${k}.json`), JSON.stringify({ error: e.message }));
    console.log(`scenario ${k}: error ${e.message}`);
  }
});
