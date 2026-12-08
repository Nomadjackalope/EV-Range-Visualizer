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
  data/static.json                                     manifest: what to download, sizes, array types and
                                                       how each array is stored (see write_array)
  data/arrays/<name>.<part>.<hash>.bin                 routing arrays (typed, little-endian), gzipped
  data/geom/<name>.<part>.<hash>.bin                   the drawn road lines, as arrays (see geom_arrays)
  data/files/<name>.<part>.<hash>.bin                  stations.json, gzipped
  data/vehicles.json, data/chunks.json                 small files, as they are

Every big file is cut into gzipped parts of at most PART_RAW bytes before compression, so no file comes
near Cloudflare Pages' 25 MiB limit, and the browser gets them compressed whatever the host does. The
page checks the gzip magic bytes, so a host that decompresses on the fly also works.

Each part's name carries a hash of its contents, so a browser can never mix a cached part from an older
export with a newer manifest (the page always revalidates data/static.json). Upload the whole folder,
replacing the old data/ folder: parts from older exports are no longer used.

The arrays are what the server's kernels read, except that lengths, climbs and temperatures are rounded
(LEN_STEP, CLIMB_STEP, TEMP_STEP) and the drawn lines are stored to about 1 m (GEOM_STEP). Given the
same rounded values (round_inputs), the server's colors match the browser's byte for byte, which is
what check_static.py tests. Road names and elevations still need the server.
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
BIG_FILES = ("stations.json",)          # geom.bin goes out as arrays: see geom_arrays()
TYPES = {"i8": np.int8, "u8": np.uint8, "i16": np.int16, "u16": np.uint16, "i32": np.int32,
         "f32": np.float32, "f64": np.float64}
M_PER_MI = 1609.344

# The static data rounds four inputs to these steps and stores them as whole numbers of steps, which
# compress far better than float32. The browser reads float32(count * step); round_inputs() gives a
# Model the same values, which is how check_static.py still compares the two exactly.
LEN_STEP = 0.1        # m: edge and road-piece lengths
CLIMB_STEP = 0.1      # m: climb and descent per edge
TEMP_STEP = 0.1       # deg C: monthly temperature normals
GEOM_STEP = 1e-5      # degrees (about 1 m): the drawn lines, which are already simplified to 40 m


def quantize(a, step, store, name):
    """a as whole numbers of `step`, in the integer type `store`."""
    q = np.round(np.asarray(a, np.float64) / step)
    lim = np.iinfo(TYPES[store])
    if not np.isfinite(q).all() or q.min() < lim.min or q.max() > lim.max:
        raise SystemExit(f"{name}: values don't fit {store} in steps of {step}")
    return q.astype(TYPES[store])


def dequantize(q, step):
    """What the browser makes of stored counts: float32(count * step), the product taken in float64."""
    return (np.asarray(q, np.float64) * step).astype(np.float32)


def rounded(a, step):
    """a (float32) as the static site reads it after rounding to `step`. NaN (no data) stays NaN."""
    out = np.array(a, np.float32)
    ok = np.isfinite(out)
    out[ok] = dequantize(np.round(out[ok].astype(np.float64) / step), step)
    return out


def round_inputs(model, g):
    """Give a Model (of the build graph.npz `g` came from) the rounded lengths, climbs and temperatures
    the static site computes with, so the two can be compared exactly. Drops its cached energies."""
    model.miles = rounded(g["dlen"], LEN_STEP).astype(np.float64) / M_PER_MI
    model.up = rounded(g["dup"], CLIMB_STEP).astype(np.float64)
    model.dn = rounded(g["ddn"], CLIMB_STEP).astype(np.float64)
    model.r_len = rounded(g["r_len"], LEN_STEP).astype(np.float64) / M_PER_MI
    model.temps = rounded(model.temps, TEMP_STEP).astype(np.float64)
    model.wcache.clear()


def months_encode(q):
    """[24, cells] temperatures (12 monthly means, then 12 monthly lows) as differences: each mean from
    the month before, each low from the same month's mean. Mostly small numbers."""
    e = q.copy()
    e[1:12] -= q[0:11]
    e[12:] -= q[:12]
    return e


def gzip_parts(data):
    """`data` (bytes) gzipped in parts of at most PART_RAW bytes."""
    return [gzip.compress(data[i:i + PART_RAW], compresslevel=6, mtime=0)
            for i in range(0, max(len(data), 1), PART_RAW)]


def save_parts(chunks, folder, name):
    """Write gzipped parts, each named after a hash of its contents: [[path relative to data/, size]]."""
    parts = []
    for k, z in enumerate(chunks):
        rel = f"{folder}/{name}.{k}.{hashlib.sha256(z).hexdigest()[:12]}.bin"     # new contents, new name
        (OUT / "data" / rel).write_bytes(z)
        parts.append([rel, len(z)])
    return parts


def write_parts(data, folder, name):
    """Gzip `data` (bytes) in parts and write them: [[path relative to data/, gzipped size]]."""
    return save_parts(gzip_parts(data), folder, name)


def _delta(a):
    d = a.copy()
    d[1:] = a[1:] - a[:-1]            # wraps around like the browser's typed arrays
    return d


def _shuffle(a):
    """Bytes of a, all the first bytes of every element, then all the second ones, and so on: the high
    bytes of small numbers are long runs of 0 or 255, which gzip packs well."""
    return np.ascontiguousarray(a).view(np.uint8).reshape(len(a), a.itemsize).T.tobytes()


def write_array(name, stored, kind, folder="arrays", **extra):
    """Write one array of the stored (little-endian) values, trying it as it is, as differences from the
    previous element, and either of those byte-shuffled, and keeping the smallest. Returns its manifest
    entry (web/compute.js decodeArray reads it) and the bytes it holds raw and gzipped. `kind` is the type
    the browser ends up with; `extra` are the entry's other fields (scale, months)."""
    stored = np.ascontiguousarray(stored)
    store = next(k for k, t in TYPES.items() if np.dtype(t) == stored.dtype)
    stored = stored.astype(stored.dtype.newbyteorder("<"), copy=False)
    best = None
    for delta in (False, True):
        if delta and stored.dtype.kind == "f":
            continue
        x = _delta(stored) if delta else stored
        for shuffle in (False, True):
            if shuffle and stored.itemsize == 1:
                continue
            chunks = gzip_parts(_shuffle(x) if shuffle else x.tobytes())
            size = sum(map(len, chunks))
            if best is None or size < best[0]:
                best = (size, delta, shuffle, chunks)
    size, delta, shuffle, chunks = best
    # undo it the way the browser will, to be sure the stored values come back
    data = np.frombuffer(b"".join(gzip.decompress(z) for z in chunks), np.uint8)
    if shuffle:
        data = np.ascontiguousarray(data.reshape(stored.itemsize, len(stored)).T).ravel()
    back = data.view(stored.dtype)
    if delta:
        back = np.cumsum(back, dtype=stored.dtype)
    if not np.array_equal(back, stored, equal_nan=stored.dtype.kind == "f"):
        raise SystemExit(f"{name}: the stored array doesn't decode to itself")
    entry = dict(type=kind, n=len(stored), parts=save_parts(chunks, folder, name), **extra)
    if store != kind:
        entry["store"] = store
    if delta:
        entry["delta"] = True
    if shuffle:
        entry["shuffle"] = True
    how = "+".join(w for w, on in (("delta", delta), ("shuffle", shuffle)) if on) or "plain"
    print(f"  {name:10} {store:>3} {len(stored):>11,}  {stored.nbytes / 1e6:7.1f} MB -> {size / 1e6:6.1f} MB  {how}")
    return entry, stored.nbytes, size


def geom_arrays(g, r_u, r_v):
    """The drawn road lines (data/build_highways/web/geom.bin) as arrays that compress well: every line
    starts at its road piece's first node and ends at its second, so only the node positions (in steps
    of GEOM_STEP) and the few vertices in between (as steps from the vertex before) are stored. The page
    puts geom.bin back together (web/app.js staticGeom). Returns ({name: (stored array, type)}, extra
    header fields)."""
    buf = (BUILD / "web" / "geom.bin").read_bytes()
    hlen = int(np.frombuffer(buf, "<u4", 1)[0])
    hdr = np.frombuffer(buf, "<u4", hlen, 4)
    E, V, off = int(hdr[0]), int(hdr[1]), 4 + hlen * 4
    starts = np.frombuffer(buf, "<u4", E + 1, off).astype(np.int64)
    pos = np.frombuffer(buf, "<f4", V * 2, off + (E + 1) * 4)
    count = np.diff(starts)
    if E != len(r_u) or starts[0] != 0 or starts[-1] != V or count.min() < 2 or count.max() > 257:
        raise SystemExit("geom.bin doesn't hold one line of 2 to 257 points per road piece")
    x, y = quantize(pos[0::2], GEOM_STEP, "i32", "geom lon"), quantize(pos[1::2], GEOM_STEP, "i32", "geom lat")
    nx = quantize(g["node_lon"], GEOM_STEP, "i32", "node lon")
    ny = quantize(g["node_lat"], GEOM_STEP, "i32", "node lat")
    first, last = starts[:-1], starts[1:] - 1
    for k, (c, n) in enumerate(((x, nx), (y, ny))):
        c[first], c[last] = n[r_u], n[r_v]
        if np.abs(dequantize(c, GEOM_STEP).astype(np.float64) - pos[k::2]).max() > 3 * GEOM_STEP:
            raise SystemExit("geom.bin's lines don't start and end at their road pieces' nodes")
    inner = np.ones(V, bool)
    inner[first] = inner[last] = False
    step = lambda c: quantize(np.diff(c.astype(np.int64), prepend=0)[inner], 1, "i16", "geom vertex step")
    return {"node_x": (nx, "i32"), "node_y": (ny, "i32"), "more": ((count - 2).astype(np.uint8), "u8"),
            "in_x": (step(x), "i16"), "in_y": (step(y), "i16")}, [int(v) for v in hdr[2:]]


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
    for raw, mine, f in (("dlen", "miles", lambda a: a.astype(np.float64) / M_PER_MI),
                         ("dup", "up", lambda a: a.astype(np.float64)), ("ddn", "dn", lambda a: a.astype(np.float64)),
                         ("dmph", "mph", lambda a: a.astype(np.float64)), ("dunpaved", "unpaved", lambda a: a),
                         ("dcell", "cell", lambda a: a), ("r_len", "r_len", lambda a: a.astype(np.float64) / M_PER_MI),
                         ("r_u", "r_u", lambda a: a), ("r_v", "r_v", lambda a: a)):
        if not np.array_equal(f(g[raw]), getattr(m, mine)):
            raise SystemExit(f"graph.npz {raw} doesn't match the server's {mine}; rebuild the cache")

    # temperatures: only the grid cells some road uses (about 5% of the grid), month-major
    cells, ecell = np.unique(m.cell, return_inverse=True)
    temps = m.temps[:, cells].astype(np.float32)               # the float32 values the server widened
    if len(temps) != 24 or not np.isfinite(temps).all():
        raise SystemExit("a road lies in a temperature cell without data")
    st_node = m.st_node
    st_core = np.where(st_node >= 0, c.core_of[np.maximum(st_node, 0)], -1)
    if np.any((st_node >= 0) & (st_core < 0)):
        raise SystemExit("a charger is not on the core graph")

    def steps(name, step, store):
        """A rounded input: its whole numbers of `step`, and the manifest fields that say so."""
        return quantize(g[name], step, store, name), "f32", dict(scale=step)

    # name: (values, the type the browser ends up with[, other manifest fields])
    arrays = {
        # per directed edge: inputs of the energy model (lengths, climbs and temperatures rounded: see LEN_STEP)
        "dlen": steps("dlen", LEN_STEP, "i32"), "dup": steps("dup", CLIMB_STEP, "u16"),
        "ddn": steps("ddn", CLIMB_STEP, "u16"),
        "dmph": (g["dmph"], "u8"), "dunpaved": (g["dunpaved"].view(np.uint8), "u8"), "ecell": (ecell, "i32"),
        "temps": (months_encode(quantize(temps, TEMP_STEP, "i16", "temps")).ravel(), "f32",
                  dict(scale=TEMP_STEP, months=len(cells))),
        # core graph: chains of pass-through edges, chain nodes, and pruned trees (core.expand)
        "cedges": (c.cedges, "i32"), "cptr": (c.cptr, "i32"), "cu_core": (c.cu_core, "i32"), "cv_core": (c.cv_core, "i32"),
        "occ_node": (c.occ_node, "i32"), "occ_chain": (c.occ_chain, "i32"), "occ_pos": (c.occ_pos, "i32"),
        "occ_first": (c.occ_first, "i32"), "occ_second": (c.occ_second, "i32"), "core_full": (c.core_full, "i32"),
        "order": (c.order, "i32"), "parent": (c.parent, "i32"), "pe_down": (c.pe_down, "i32"), "pe_up": (c.pe_up, "i32"),
        # shortcut hierarchy, in level order (cch.CCH)
        "pos": (h.pos, "i32"), "up_first": (h.up_first, "i32"), "up_head": (h.up_head, "i32"),
        # (the downward half, down_first / down_tail / down_arc / up2down, is the same arcs grouped by head:
        # the browser rebuilds it, compute.js addDownArcs)
        "arcs": (h.arcs, "i32"), "arc_ptr": (h.arc_ptr, "i32"),
        "arc_edge": (h.arc_edge, "i32"), "in_up": (h.in_up.view(np.uint8), "u8"),
        # road pieces (what the map draws) and chargers
        "r_u": (g["r_u"], "i32"), "r_v": (g["r_v"], "i32"), "r_len": steps("r_len", LEN_STEP, "i32"),
        "st_core": (st_core, "i32"),
    }
    geom, geom_extra = geom_arrays(g, g["r_u"], g["r_v"])
    if (OUT / "data").exists():
        shutil.rmtree(OUT / "data")
    for sub in ("arrays", "geom", "files"):
        (OUT / "data" / sub).mkdir(parents=True)
    manifest = dict(format=2, built=int((BUILD / "graph.npz").stat().st_mtime),
                    sizes=dict(N=int(m.N), E=len(m.f_indices), K=int(c.K), C=int(c.C), M=len(h.up_head),
                               H=len(h.lvl_ptr) - 1, R=len(m.r_u), S=len(st_node), cells=len(cells)),
                    arrays={}, geom=dict(step=GEOM_STEP, extra=geom_extra, arrays={}), files={})
    raw_total = gz_total = 0
    for folder, group, into in (("arrays", arrays, manifest["arrays"]), ("geom", geom, manifest["geom"]["arrays"])):
        for name, (a, kind, *extra) in group.items():
            a = np.asarray(a)
            # values kept as they are must fit the browser's type; rounded ones were checked by quantize()
            b = a if extra else as_type(a, kind, name)
            into[name], raw, size = write_array(name, b, kind, folder, **(extra[0] if extra else {}))
            raw_total += raw
            gz_total += size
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
