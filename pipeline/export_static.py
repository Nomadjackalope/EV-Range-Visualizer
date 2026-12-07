"""Export the highways-only build as a static website: the browser computes the map itself (web/worker.js
and web/compute.js), so any static file host can serve it and no server runs.

    python pipeline/build_graph.py --highways      (once, if data/build_highways/ is missing)
    python pipeline/export_static.py               -> data/static/
    python pipeline/export_static.py --page        only copy the page files again (after editing web/)
    ... --source-url https://example.org/repo      add a link to the project's source to licenses.html
                                                   (remembered for later exports)
    python pipeline/check_static.py                (optional: the browser code must match the server)

Output (data/static/):
  index.html, app.js, compute.js, worker.js, style.css   the page (copied from web/)
  licenses.html                                        data sources and licenses (linked from the page)
  _headers                                             security headers for Cloudflare Pages / Netlify
  site.json                                            export settings (the source link)
  data/LICENSE.txt                                     the ODbL notice for the data files
  data/static.json                                     manifest: what to download, sizes, array types
  data/arrays/<name>.<part>.<hash>.bin                 routing arrays (typed, little-endian), gzipped
  data/files/<name>.<part>.<hash>.bin                  geom.bin and stations.json, gzipped
  data/vehicles.json, data/chunks.json                 small files, as they are

Every big file is cut into gzipped parts of at most PART_RAW bytes before compression, so no file comes
near Cloudflare Pages' 25 MiB limit, and the browser gets them compressed whatever the host does. The
page checks the gzip magic bytes, so a host that decompresses on the fly also works.

Each part's name carries a hash of its contents, so a browser can never mix a cached part from an older
export with a newer manifest (the page always revalidates data/static.json). Upload the whole folder,
replacing the old data/ folder: parts from older exports are no longer used.

The arrays are exactly what the server's map-mode kernels read (same values, smaller types where they
fit), so the browser's colors match the server's byte for byte. Clicking a road shows its routes (found
from the same distances); trip mode, road names and elevations still need the server.
"""
import argparse
import gzip
import hashlib
import html
import json
import shutil
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from evmap.model import Model  # noqa: E402
from evmap.web import CSP  # noqa: E402

BUILD = ROOT / "data" / "build_highways"
OUT = ROOT / "data" / "static"
PART_RAW = 16 * 2 ** 20          # bytes of raw data per part (gzipped parts are smaller)
PAGE_FILES = ("index.html", "app.js", "compute.js", "worker.js", "style.css", "licenses.html")
# shipped with the data files: they are a database derived from OpenStreetMap, so they go out under the ODbL
DATA_LICENSE = """The files in this folder (routing arrays, road geometry, charger list) are a database derived
from OpenStreetMap, combined with elevation, temperature and charger data. They are made available
under the Open Database License (ODbL) 1.0:

    https://opendatacommons.org/licenses/odbl/1-0/

Road data (c) OpenStreetMap contributors: https://www.openstreetmap.org/copyright

Other sources in the database, each to be credited:
  Chargers      Alternative Fuels Data Center, U.S. Department of Energy / National Laboratory of the
                Rockies (https://afdc.energy.gov/), provided as is and without their endorsement;
                for those AFDC doesn't list, Open Charge Map (https://openchargemap.org/): its contributors
                under CC BY 4.0, JuiceNet, Greems Technologies, Asynio and Electric Era under CC0,
                AddEnergie Technologies under CC BY 3.0; and OpenStreetMap
  Temperatures  PRISM Group, Oregon State University, https://prism.oregonstate.edu, accessed 30 Nov 2026;
                CHELSA v2.1 climatologies (CC0 1.0): Karger et al. (2017), Scientific Data 4, 170122,
                https://doi.org/10.1038/sdata.2017.122; data: Karger et al. (2021), EnviDat,
                https://www.doi.org/10.16904/envidat.228
  Elevation     Terrain Tiles was accessed on 30 Nov - 2 Dec 2026 from
                https://registry.opendata.aws/terrain-tiles; sources listed at
                https://github.com/tilezen/joerd/blob/master/docs/attribution.md
  Vehicles      fueleconomy.gov (U.S. EPA and Department of Energy)

See licenses.html next to the map for details. The map's code is licensed separately, under the
GNU Affero General Public License v3.0 or later.
"""
SMALL_FILES = ("vehicles.json", "chunks.json")
BIG_FILES = ("geom.bin", "stations.json")
TYPES = {"i32": np.int32, "f32": np.float32, "f64": np.float64, "u8": np.uint8}


def write_parts(data, folder, name):
    """Gzip `data` (bytes) in parts of at most PART_RAW bytes, each named after a hash of its contents:
    [[path relative to data/, gzipped size]]."""
    parts = []
    for k, i in enumerate(range(0, max(len(data), 1), PART_RAW)):
        z = gzip.compress(data[i:i + PART_RAW], compresslevel=6, mtime=0)
        rel = f"{folder}/{name}.{k}.{hashlib.sha256(z).hexdigest()[:12]}.bin"     # new contents, new name
        (OUT / "data" / rel).write_bytes(z)
        parts.append([rel, len(z)])
    return parts


def as_type(a, kind, name):
    """a converted to the manifest type `kind`, refusing any change of value."""
    b = np.ascontiguousarray(a, dtype=TYPES[kind])
    if not np.array_equal(b.astype(a.dtype), a, equal_nan=a.dtype.kind == "f"):
        raise SystemExit(f"{name}: values don't fit {kind}")
    return b


def write_page(source_url=None):
    """The page files, and its security headers for hosts that read a _headers file (Cloudflare Pages,
    Netlify). The worker is a same-origin script, so worker-src also allows 'self'. source_url (or the one
    a previous export saved in site.json) becomes a link to the project's source in licenses.html."""
    OUT.mkdir(parents=True, exist_ok=True)
    site = OUT / "site.json"
    if source_url is None and site.exists():
        source_url = json.loads(site.read_text(encoding="utf-8")).get("source_url")
    if source_url:
        site.write_text(json.dumps({"source_url": source_url}), encoding="utf-8")
    for name in PAGE_FILES:
        shutil.copy2(ROOT / "web" / name, OUT / name)
    if source_url:
        u = html.escape(source_url, quote=True)
        page = OUT / "licenses.html"
        page.write_text(page.read_text(encoding="utf-8").replace(
            "<!--SOURCE-->", f' The whole project, including the data pipeline: <a href="{u}" target="_blank" '
                             f'rel="noopener">{u}</a>.', 1), encoding="utf-8")
    csp = CSP.replace("worker-src blob:", "worker-src 'self' blob:")
    (OUT / "_headers").write_text("/*\n" + "".join(f"  {k}: {v}\n" for k, v in (
        ("Content-Security-Policy", csp), ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
        ("Referrer-Policy", "no-referrer"), ("Cross-Origin-Opener-Policy", "same-origin"))), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(description="export the highways-only build as a static website")
    ap.add_argument("--page", action="store_true", help="only copy the page files (web/) again")
    ap.add_argument("--source-url", help="link to the project's source code, shown in licenses.html (https://...)")
    args = ap.parse_args()
    if args.source_url is not None and not args.source_url.startswith("https://"):
        raise SystemExit("--source-url must start with https://")
    if args.page:
        write_page(args.source_url)
        print(f"page files copied to {OUT}")
        return
    t0 = time.time()
    if not (BUILD / "graph.npz").exists():
        raise SystemExit(f"{BUILD / 'graph.npz'} is missing. Build it with  python pipeline/build_graph.py --highways")
    model = Model(BUILD)
    model.wait_ready()                    # the shortcut hierarchy (CCH) is part of the export
    if model.cch is None:
        raise SystemExit("the shortcut hierarchy failed to load (see the log above)")
    m, c, h = model, model.core, model.cch
    g = np.load(BUILD / "graph.npz", allow_pickle=False)

    # the server derives its float64 inputs from these float32 / uint8 originals; the browser does the same
    M_PER_MI = 1609.344
    for raw, mine, f in (("dlen", "miles", lambda a: a.astype(np.float64) / M_PER_MI),
                         ("dup", "up", lambda a: a.astype(np.float64)), ("ddn", "dn", lambda a: a.astype(np.float64)),
                         ("dmph", "mph", lambda a: a.astype(np.float64)), ("dunpaved", "unpaved", lambda a: a),
                         ("dcell", "cell", lambda a: a), ("r_len", "r_len", lambda a: a.astype(np.float64) / M_PER_MI),
                         ("r_u", "r_u", lambda a: a), ("r_v", "r_v", lambda a: a)):
        if not np.array_equal(f(g[raw]), getattr(m, mine)):
            raise SystemExit(f"graph.npz {raw} doesn't match the server's {mine}; rebuild the cache")

    # temperatures: only the grid cells some road uses (about 5% of the grid), month-major
    cells, ecell = np.unique(m.cell, return_inverse=True)
    temps = m.temps[:, cells]                                  # float64 copies of float32 values
    st_node = m.st_node
    st_core = np.where(st_node >= 0, c.core_of[np.maximum(st_node, 0)], -1)
    if np.any((st_node >= 0) & (st_core < 0)):
        raise SystemExit("a charger is not on the core graph")

    arrays = {
        # per directed edge: inputs of the energy model
        "dlen": (g["dlen"], "f32"), "dup": (g["dup"], "f32"), "ddn": (g["ddn"], "f32"),
        "dmph": (g["dmph"], "u8"), "dunpaved": (g["dunpaved"].view(np.uint8), "u8"), "ecell": (ecell, "i32"),
        "temps": (temps.ravel(), "f32"),
        # core graph: chains of pass-through edges, chain nodes, and pruned trees (core.expand)
        "cedges": (c.cedges, "i32"), "cptr": (c.cptr, "i32"), "cu_core": (c.cu_core, "i32"), "cv_core": (c.cv_core, "i32"),
        "occ_node": (c.occ_node, "i32"), "occ_chain": (c.occ_chain, "i32"), "occ_pos": (c.occ_pos, "i32"),
        "occ_first": (c.occ_first, "i32"), "occ_second": (c.occ_second, "i32"), "core_full": (c.core_full, "i32"),
        "order": (c.order, "i32"), "parent": (c.parent, "i32"), "pe_down": (c.pe_down, "i32"), "pe_up": (c.pe_up, "i32"),
        # shortcut hierarchy, in level order (cch.CCH)
        "pos": (h.pos, "i32"), "up_first": (h.up_first, "i32"), "up_head": (h.up_head, "i32"),
        "down_first": (h.down_first, "i32"), "down_tail": (h.down_tail, "i32"), "down_arc": (h.down_arc, "i32"),
        "up2down": (h.up2down, "i32"), "arcs": (h.arcs, "i32"), "arc_ptr": (h.arc_ptr, "i32"),
        "arc_edge": (h.arc_edge, "i32"), "in_up": (h.in_up.view(np.uint8), "u8"),
        # road pieces (what the map draws) and chargers
        "r_u": (g["r_u"], "i32"), "r_v": (g["r_v"], "i32"), "r_len": (g["r_len"], "f32"), "st_core": (st_core, "i32"),
    }
    if (OUT / "data").exists():
        shutil.rmtree(OUT / "data")
    for sub in ("arrays", "files"):
        (OUT / "data" / sub).mkdir(parents=True)
    manifest = dict(format=1, built=int((BUILD / "graph.npz").stat().st_mtime),
                    sizes=dict(N=int(m.N), E=len(m.f_indices), K=int(c.K), C=int(c.C), M=len(h.up_head),
                               H=len(h.lvl_ptr) - 1, R=len(m.r_u), S=len(st_node), cells=len(cells)),
                    arrays={}, files={})
    raw_total = gz_total = 0
    for name, (a, kind) in arrays.items():
        b = as_type(np.asarray(a), kind, name)
        parts = write_parts(b.astype(b.dtype.newbyteorder("<"), copy=False).tobytes(), "arrays", name)
        manifest["arrays"][name] = dict(type=kind, n=len(b), parts=parts)
        raw_total += b.nbytes
        gz_total += sum(p[1] for p in parts)
        print(f"  {name:10} {kind} {len(b):>11,}  {b.nbytes / 1e6:7.1f} MB -> {sum(p[1] for p in parts) / 1e6:6.1f} MB")
    for name in BIG_FILES:
        data = (BUILD / "web" / name).read_bytes()
        parts = write_parts(data, "files", name)
        manifest["files"][name] = dict(bytes=len(data), parts=parts)
        raw_total += len(data)
        gz_total += sum(p[1] for p in parts)
        print(f"  {name:13}          {len(data) / 1e6:7.1f} MB -> {sum(p[1] for p in parts) / 1e6:6.1f} MB")
    for name in SMALL_FILES:
        if (BUILD / "web" / name).exists():
            shutil.copy2(BUILD / "web" / name, OUT / "data" / name)
    (OUT / "data" / "static.json").write_text(json.dumps(manifest, separators=(",", ":")), encoding="utf-8")
    (OUT / "data" / "LICENSE.txt").write_text(DATA_LICENSE, encoding="utf-8")
    write_page(args.source_url)
    files = [f for f in OUT.rglob("*") if f.is_file()]
    biggest = max(f.stat().st_size for f in files)
    print(f"static site: {len(files)} files in {OUT}, routing data {raw_total / 1e6:,.0f} MB raw -> "
          f"{gz_total / 1e6:,.0f} MB to download (largest file {biggest / 2 ** 20:.1f} MiB), "
          f"{time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
