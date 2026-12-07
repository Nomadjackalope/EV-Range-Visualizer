"""Build the routing graph + render geometry from the OSM extracts, DEM tiles, climate normals and AFDC
(plus OpenStreetMap charging stations that AFDC doesn't list).

Outputs (data/build/):
  graph.npz        directed edges (u, v, length_m, ascent_m, descent_m, mph, unpaved, temp_cell),
                   node lon/lat/elev, render-edge -> node mapping, way names
  temps.npy        [24, H, W] float32 deg C: tmean months 1-12 then tmin months 1-12, on PRISM's
                   1/24 degree grid (PRISM in the US, CHELSA elsewhere)
  web/geom.bin     render geometry for the browser (see write_render())
  web/stations.json  chargers + RV parks (with graph node, for the browser)

Usage:  python pipeline/build_graph.py              (extracts OSM regions that are missing, then builds)
        python pipeline/build_graph.py --highways   (motorway, trunk and primary roads only, written to
                                                     data/build_highways/: about a tenth of the memory)
"""
import argparse
import concurrent.futures as cf
import heapq
import shutil
import json
import math
import re
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import rasterio
from numba import njit
from PIL import Image
from scipy.ndimage import distance_transform_edt
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components
from scipy.spatial import cKDTree

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config import BUILD, CHELSA_BOX, DEM_ZOOM, MAX_EDGE_M, MAX_LON, OSM_FILES, RAW, ROOT, SNAP_MAX_M  # noqa: E402
from extract_osm import CHARGER_FORMAT, FORMAT, TOURISM  # noqa: E402
from net import get_bytes, save  # noqa: E402
from evmap import strings  # noqa: E402

PY = sys.executable
DENSIFY_M = 200.0
TIER_DEG = {1: 2.0, 2: 0.5}   # tile size (degrees) for the rural and street render tiers
SMOOTH_M = 250.0
HIGHWAYS_DIR = ROOT / "data" / "build_highways"
HIGHWAY_MAX_CLS = 2           # motorway 0, trunk 1, primary 2 (see extract_osm.CLASSES)
HIGHWAY_SNAP_M = 3000.0       # chargers just off a highway are snapped to it (the detour isn't charged)
# A highways-only build lacks the local streets that join ramps to crossroads and a town's highways to each
# other, so a charger snapped to one road (one carriageway, a ramp end, a highway through town) can be out of
# reach of the others nearby. Such chargers get "local street" links to the roads they can't serve.
LINK_CANDIDATES = 48          # nearest road nodes (within HIGHWAY_SNAP_M) checked per charger
LINK_SLOTS = 6                # the charger's node plus at most 5 linked nodes
LINK_SLACK_M = 2000.0         # a road counts as served if reachable within 2 x straight distance + this
LINK_MPH = 30                 # speed on a link (it stands for town streets)
LINK_NAME = "local streets to a charger (not on the map)"
# It also lacks the crossroad at most rural interchanges: both ramps on each side end where it was, so you
# could get off the freeway and back on going the same way, but not across the bridge to go back - the
# next turnaround might be 40 miles on. Wherever a dropped road met a kept one (a ramp's end, the stub left
# of a crossroad, a side street on a divided highway), that "cut" node gets a "turnaround" link to the
# nearest cut node it can't reach, or be reached from, within 2 x the straight distance + TURN_SLACK_M.
TURN_M = 800.0                # cut nodes this close are checked
TURN_CANDIDATES = 8           # nearest cut nodes checked per cut node
TURN_SLOTS = 2                # the node plus at most 1 linked node: the nearest it can't reach
TURN_SLACK_M = 1500.0
TURN_NAME = "local road (not on the map)"
TEMP_RANGE_C = (-90.0, 60.0)  # plausible climate normals; the server refuses temps.npy outside this
MAX_TILE = 5_000_000          # largest terrain tile accepted (they're ~50-150 KB)
# Open Charge Map and OpenStreetMap charging stations fill gaps in AFDC (in that order): one counts only if
# no station already in (any status or access) is within DUP_M, nor one of the same network within DUP_NET_M
# (the same site, mapped a little apart), and new stations within SAME_SITE_M of each other are one site
DUP_M = 300.0
DUP_NET_M = 1500.0
SAME_SITE_M = 60.0
# Open Charge Map connection types -> port key ("tesla": DC or Level 2 by level or power; "unknown": by level).
# 33 (CCS Type 2) and the Level 2 CCS listings are taken as CCS1 DC: North American cars have no Type 2.
OCM_CONN = {32: "dc_ccs", 33: "dc_ccs", 2: "dc_chademo", 27: "tesla", 30: "tesla", 1: "l2_j1772", 11: "l2_nema",
            9: "l1", 22: "l1", 0: "unknown"}
OCM_GONE = (100, 150, 200, 210)   # status: not operational, planned, removed, removed as a duplicate
# socket:<type> -> port key; None = Tesla's connector, DC or Level 2 by its power or name (see osm_charger_record).
# type2 / type2_combo are European plugs: in North America the CCS tag is often written as type2_combo.
OSM_SOCKETS = {"type1_combo": "dc_ccs", "type2_combo": "dc_ccs", "chademo": "dc_chademo",
               "tesla_supercharger": "dc_nacs", "tesla_supercharger_ccs": "dc_ccs", "nacs": None,
               "tesla_standard": None, "type1": "l2_j1772", "tesla_destination": "l2_nacs",
               "nema_14_50": "l2_nema", "nema_5_15": "l1", "nema_5_20": "l1"}
OSM_DC_KW = 25.0              # a Tesla connector rated this much or more is DC (destination chargers are <= 19 kW)
# networks that only run DC fast chargers: a station with no socket tags but one of these is DC (CCS)
OSM_DC_NETWORKS = ("electrify america", "evgo", "ionna", "electrify canada", "petro-canada", "ivy", "mercedes-benz")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ----------------------------------------------------------------------------- OSM

def _extract_current(path):
    """Whether a region's road extract exists and is from this version of extract_osm.py."""
    try:
        with np.load(path, allow_pickle=False) as d:
            return "format" in d.files and int(d["format"]) == FORMAT
    except (OSError, ValueError):
        return False


def extract_all():
    """Run extract_osm.py for every region whose roads (osm_<region>.npz) aren't extracted yet or were
    extracted by an older version, or whose charging stations (osm_chargers_<region>.json) aren't, six at
    a time."""
    todo = [[s] for s in OSM_FILES if not _extract_current(BUILD / f"osm_{s}.npz")]
    todo += [["--chargers", s] for s in OSM_FILES if not (BUILD / f"osm_chargers_{s}.json").exists()]
    running = []
    while todo or running:
        while todo and len(running) < 6:          # each extract can use a few GB
            running.append(subprocess.Popen([PY, str(ROOT / "pipeline" / "extract_osm.py"), *todo.pop(0)]))
        time.sleep(0.5)
        for p in list(running):
            if p.poll() is not None:
                running.remove(p)
                if p.returncode != 0:
                    raise SystemExit("OSM extract failed")


def cut_nodes(d, max_cls):
    """OSM node ids in one region's extract where a road of class above max_cls (one a highways-only build
    drops) meets a road of class max_cls or lower (one it keeps)."""
    st, nids = d["starts"], d["nids"]
    lens = np.diff(st)
    kept1 = np.repeat(d["cls"] <= max_cls, lens)
    ku = np.unique(nids[:st[-1]][kept1])
    if not len(ku):
        return ku
    drop = np.repeat(d["cls"] > max_cls, lens)
    hit = np.zeros(len(ku), bool)
    step = 1 << 24
    for a in range(0, int(st[-1]), step):          # in pieces: a big state has tens of millions of points
        x = nids[a:a + step][drop[a:a + step]]
        i = np.minimum(np.searchsorted(ku, x), len(ku) - 1)
        hit[i[ku[i] == x]] = True
    return ku[hit]


def load_ways(max_cls=None):
    """All ways from the per-region extracts, or with max_cls only those of that class or lower (filtered
    region by region, so a highways-only build never holds the full network in memory), and then also the
    OSM node ids where a dropped road met a kept one (see cut_nodes; empty without max_cls)."""
    parts = []
    for s in OSM_FILES:
        d = np.load(BUILD / f"osm_{s}.npz", allow_pickle=False)
        if "format" not in d.files or int(d["format"]) != FORMAT:
            raise SystemExit(f"{BUILD / f'osm_{s}.npz'} is from an older version. Delete data/build/osm_*.npz "
                             "and run build_graph.py again (it re-extracts them).")
        parts.append(d)
    seen = np.zeros(0, np.int64)
    W = {k: [] for k in ("cls", "mph", "unpaved", "oneway")}
    names = []
    nids, lons, lats, wayidx, rv, cuts = [], [], [], [], [], []
    nway = 0
    for d in parts:
        st = d["starts"]
        ids = d["way_ids"]
        keep = ~np.isin(ids, seen)                    # ways on state borders appear in both extracts
        seen = np.union1d(seen, ids)
        if max_cls is not None:
            keep &= d["cls"] <= max_cls
            cuts.append(cut_nodes(d, max_cls))
        # drop ways reaching past the antimeridian (config.MAX_LON): the map doesn't wrap around
        lens_all = np.diff(st)
        has = lens_all > 0
        east = np.zeros(len(lens_all), bool)
        if has.any():
            east[has] = np.maximum.reduceat(d["lons"][:st[-1]], st[:-1][has]) > MAX_LON
        keep &= ~east
        idx = np.nonzero(keep)[0]
        for k in W:
            W[k].append(d[k][idx])
        tab = strings.StringTable(d["names_utf8"], d["names_off"])
        names.extend(tab[i] for i in idx)
        lens = np.diff(st)[idx]
        tot = int(lens.sum())
        sel = np.repeat(st[idx] - (np.cumsum(lens) - lens), lens) + np.arange(tot)
        nids.append(d["nids"][sel]); lons.append(d["lons"][sel]); lats.append(d["lats"][sel])
        wayidx.append(np.repeat(np.arange(nway, nway + len(idx)), lens))
        nway += len(idx)
        rv_names = strings.StringTable(d["rv_name_utf8"], d["rv_name_off"])
        rv.extend((int(d["rv_id"][i]), float(d["rv_lon"][i]), float(d["rv_lat"][i]), rv_names[i],
                   bool(d["rv_power"][i]), TOURISM[int(d["rv_tourism"][i])]) for i in range(len(d["rv_id"]))
                  if d["rv_lon"][i] <= MAX_LON)
    ways = {k: np.concatenate(v) for k, v in W.items()}
    ways["names"] = names
    pts = dict(nid=np.concatenate(nids), lon=np.concatenate(lons), lat=np.concatenate(lats),
               way=np.concatenate(wayidx))
    # dedupe RV sites by osm id
    rvd = {}
    for r in rv:
        rvd[(r[5], r[0])] = r
    cut = np.unique(np.concatenate(cuts)) if cuts else np.zeros(0, np.int64)
    log(f"ways {nway:,}  points {len(pts['nid']):,}  rv/camp {len(rvd)}"
        + (f"  cut nodes {len(cut):,}" if max_cls is not None else ""))
    return ways, pts, list(rvd.values()), cut


def haversine(lon1, lat1, lon2, lat2):
    R = 6371008.8
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dp, dl = p2 - p1, np.radians(lon2 - lon1)
    a = np.sin(dp / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dl / 2) ** 2
    return 2 * R * np.arcsin(np.sqrt(a))


def densify(pts):
    n = len(pts["nid"])
    w = pts["way"]
    same = np.zeros(n, bool)
    same[:-1] = w[:-1] == w[1:]
    nxt = np.minimum(np.arange(n) + 1, n - 1)
    L = haversine(pts["lon"], pts["lat"], pts["lon"][nxt], pts["lat"][nxt])
    k = np.where(same, np.maximum(1, np.ceil(L / DENSIFY_M)), 1).astype(np.int64)
    rep = np.repeat(np.arange(n), k)
    start = np.cumsum(k) - k
    j = np.arange(len(rep)) - start[rep]
    frac = j / k[rep]
    out = dict(
        lon=pts["lon"][rep] + frac * (pts["lon"][nxt[rep]] - pts["lon"][rep]),
        lat=pts["lat"][rep] + frac * (pts["lat"][nxt[rep]] - pts["lat"][rep]),
        nid=np.where(j == 0, pts["nid"][rep], -1),
        way=w[rep],
    )
    log(f"densified to {len(rep):,} points")
    return out


def morton_key(lon, lat):
    """Interleave 16-bit lon/lat into a Z-order key."""
    def spread(v):
        v = (v | (v << np.uint64(8))) & np.uint64(0x00FF00FF)
        v = (v | (v << np.uint64(4))) & np.uint64(0x0F0F0F0F)
        v = (v | (v << np.uint64(2))) & np.uint64(0x33333333)
        v = (v | (v << np.uint64(1))) & np.uint64(0x55555555)
        return v
    x = ((lon + 180) / 360 * 65535).astype(np.uint64)
    y = ((lat + 90) / 180 * 65535).astype(np.uint64)
    return spread(x) | (spread(y) << np.uint64(1))


@njit(cache=True)
def _search(indptr, indices, w, src, limit, dist, touched, nt):
    """Dijkstra from src up to `limit` meters, into dist (inf where not reached). Nodes reached are
    appended to touched[nt:] (to reset dist later); returns the new count."""
    dist[src] = 0.0
    touched[nt] = src
    nt += 1
    heap = [(0.0, np.int64(src))]
    while heap:
        d, u = heapq.heappop(heap)
        if d > dist[u]:
            continue
        for k in range(indptr[u], indptr[u + 1]):
            v = indices[k]
            nd = d + w[k]
            if nd <= limit and nd < dist[v]:
                if dist[v] == np.inf:
                    touched[nt] = v
                    nt += 1
                dist[v] = nd
                heapq.heappush(heap, (nd, np.int64(v)))
    return nt


@njit(cache=True)
def charger_links(f_ip, f_ix, f_w, r_ip, r_ix, r_w, twoway, nx, ny, hub, cand, slots, slack, limit):
    """Extra links for chargers that can't serve the roads around them (highways-only build).

    For each charger: hub[i] is its node, cand[i] the nearest road nodes (-1 = none), nearest first.
    A node x is served if traffic there can reach the charger (x -> a linked node) or get back to x
    from it (a linked node -> x), each within 2 x the straight distance + slack. On a one-way road one
    of the two is enough (upstream of a link you reach it, downstream you come back to it); on a two-way
    road both are needed. Each node not served gets a link to the hub, up to `slots` - 1 per charger.
    Returns (hub, node) pairs."""
    N = nx.shape[0]
    S, C = cand.shape
    dF = np.full((slots, N), np.inf)                  # dF[k, x]: chosen node k -> x
    dR = np.full((slots, N), np.inf)                  # dR[k, x]: x -> chosen node k
    tF = np.empty((slots, N), np.int32)
    tR = np.empty((slots, N), np.int32)
    nF = np.zeros(slots, np.int64)
    nR = np.zeros(slots, np.int64)
    chosen = np.empty(slots, np.int64)
    out_h = np.empty(S * (slots - 1), np.int64)
    out_x = np.empty(S * (slots - 1), np.int64)
    m = 0
    for i in range(S):
        h = hub[i]
        if h < 0:
            continue
        chosen[0] = h
        nF[0] = _search(f_ip, f_ix, f_w, h, limit, dF[0], tF[0], 0)
        nR[0] = _search(r_ip, r_ix, r_w, h, limit, dR[0], tR[0], 0)
        nc = 1
        for j in range(C):
            x = cand[i, j]
            if x < 0 or nc == slots:
                break
            reach_in = False                      # x -> charger
            reach_out = False                     # charger -> x
            for k in range(nc):
                s = chosen[k]
                b = 2.0 * math.hypot(nx[s] - nx[x], ny[s] - ny[x]) + slack
                if dR[k, x] <= b:
                    reach_in = True
                if dF[k, x] <= b:
                    reach_out = True
            if (reach_in and reach_out) or (not twoway[x] and (reach_in or reach_out)):
                continue
            chosen[nc] = x
            nF[nc] = _search(f_ip, f_ix, f_w, x, limit, dF[nc], tF[nc], 0)
            nR[nc] = _search(r_ip, r_ix, r_w, x, limit, dR[nc], tR[nc], 0)
            out_h[m] = h
            out_x[m] = x
            m += 1
            nc += 1
        for k in range(nc):                       # reset the distance tables for the next charger
            for t in range(nF[k]):
                dF[k, tF[k, t]] = np.inf
            for t in range(nR[k]):
                dR[k, tR[k, t]] = np.inf
    return out_h[:m], out_x[:m]


@njit(cache=True)
def simplify_paths(starts, x, y, tol):
    """Douglas-Peucker per path; returns a keep mask over all vertices. tol is per path (m)."""
    keep = np.zeros(x.shape[0], np.bool_)
    longest = 2
    for p in range(starts.shape[0] - 1):
        longest = max(longest, starts[p + 1] - starts[p])
    stack = np.empty((longest + 2, 2), np.int64)
    for p in range(starts.shape[0] - 1):
        s0, s1 = starts[p], starts[p + 1] - 1
        keep[s0] = True
        keep[s1] = True
        if s1 - s0 < 2:
            continue
        t2 = tol[p] * tol[p]
        top = 0
        stack[0, 0] = s0
        stack[0, 1] = s1
        top = 1
        while top > 0:
            top -= 1
            i0, i1 = stack[top, 0], stack[top, 1]
            if i1 - i0 < 2:
                continue
            ax, ay, bx, by = x[i0], y[i0], x[i1], y[i1]
            dx, dy = bx - ax, by - ay
            L2 = dx * dx + dy * dy
            best, bi = -1.0, -1
            for k in range(i0 + 1, i1):
                px, py = x[k] - ax, y[k] - ay
                if L2 > 0:
                    t = (px * dx + py * dy) / L2
                    t = min(max(t, 0.0), 1.0)
                    ex, ey = px - t * dx, py - t * dy
                else:
                    ex, ey = px, py
                d2 = ex * ex + ey * ey
                if d2 > best:
                    best, bi = d2, k
            if best > t2:
                keep[bi] = True
                stack[top, 0] = i0
                stack[top, 1] = bi
                stack[top + 1, 0] = bi
                stack[top + 1, 1] = i1
                top += 2
    return keep


# ----------------------------------------------------------------------------- elevation

def tile_xy(lon, lat, z):
    n = 2 ** z
    x = (lon + 180.0) / 360.0 * n
    lr = np.radians(lat)
    y = (1.0 - np.log(np.tan(lr) + 1.0 / np.cos(lr)) / np.pi) / 2.0 * n
    return x, y


def fetch_tile(z, x, y):
    p = RAW / "dem" / str(z) / str(x) / f"{y}.png"
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
        for attempt in range(4):
            try:
                save(p, get_bytes(url, MAX_TILE, timeout=60))
                break
            except Exception:
                if attempt == 3:
                    raise
                time.sleep(2)
    # PNG only (Pillow would otherwise pick any of its decoders by content), and only the expected size
    with Image.open(p, formats=["PNG"]) as im:
        if im.size != (256, 256) or getattr(im, "n_frames", 1) != 1:
            raise RuntimeError(f"{p} is not a 256 x 256 terrain tile; delete it and run the build again")
        a = np.asarray(im.convert("RGB"), dtype=np.float32)
    return a[..., 0] * 256 + a[..., 1] + a[..., 2] / 256 - 32768


def sample_elevation(lon, lat):
    z = DEM_ZOOM
    fx, fy = tile_xy(lon, lat, z)
    tx, ty = np.floor(fx).astype(np.int64), np.floor(fy).astype(np.int64)
    key = tx * (2 ** z) + ty
    order = np.argsort(key, kind="stable")
    uk, first = np.unique(key[order], return_index=True)
    bounds = np.append(first, len(order))
    log(f"elevation: {len(uk)} z{z} tiles")
    tiles = list(zip(uk // (2 ** z), uk % (2 ** z)))
    elev = np.empty(len(lon), np.float32)

    def batches():
        with cf.ThreadPoolExecutor(16) as ex:
            for b0 in range(0, len(tiles), 512):
                part = tiles[b0:b0 + 512]
                for k, a in enumerate(ex.map(lambda t: fetch_tile(z, int(t[0]), int(t[1])), part)):
                    yield b0 + k, a
    for i, a in batches():
        sel = order[bounds[i]:bounds[i + 1]]
        px = (fx[sel] - tiles[i][0]) * 256 - 0.5
        py = (fy[sel] - tiles[i][1]) * 256 - 0.5
        x0 = np.clip(np.floor(px).astype(int), 0, 254)
        y0 = np.clip(np.floor(py).astype(int), 0, 254)
        dx = np.clip(px - x0, 0, 1)
        dy = np.clip(py - y0, 0, 1)
        elev[sel] = (a[y0, x0] * (1 - dx) * (1 - dy) + a[y0, x0 + 1] * dx * (1 - dy)
                     + a[y0 + 1, x0] * (1 - dx) * dy + a[y0 + 1, x0 + 1] * dx * dy)
    return elev


# ----------------------------------------------------------------------------- temperature

def load_temps(bbox):
    """Monthly normals for the box around all roads, on PRISM's grid: [24, H, W] deg C and the transform.

    PRISM (1991-2020, US only) is used wherever it has data. Everywhere else (Canada, and lakes and
    ocean near the coast) is filled from CHELSA (1981-2010), bilinearly resampled onto the same grid;
    cells outside both are copied from the nearest filled cell.
    """
    from rasterio.enums import Resampling
    from rasterio.transform import Affine
    from rasterio.warp import reproject
    from rasterio.windows import Window

    lon0, lat0, lon1, lat1 = bbox
    # driver="GTiff" everywhere: GDAL would otherwise open any format by content, including a VRT that
    # reads other files or URLs
    with rasterio.open(RAW / "prism" / "tmean_01.tif", driver="GTiff") as src:
        ref, prism_box = src.transform, src.bounds
    use_chelsa = lon0 < prism_box.left or lat0 < prism_box.bottom or lon1 > prism_box.right or lat1 > prism_box.top
    if use_chelsa:
        missing = [f"{v}_{m:02d}.tif" for v in ("tmean", "tmin") for m in range(1, 13)
                   if not (RAW / "chelsa" / f"{v}_{m:02d}.tif").exists()]
        if missing:
            raise SystemExit("Roads extend beyond PRISM's US coverage and CHELSA normals are missing: "
                             "run `python pipeline/download.py chelsa` first.")
        if (lon0 < min(CHELSA_BOX[0], prism_box.left) or lat0 < min(CHELSA_BOX[1], prism_box.bottom)
                or lon1 > max(CHELSA_BOX[2], prism_box.right) or lat1 > max(CHELSA_BOX[3], prism_box.top)):
            log("warning: some roads lie outside both PRISM and config.CHELSA_BOX; "
                "they get the nearest cell's temperatures")
    res = ref.a
    c0 = int(np.floor((lon0 - 0.1 - ref.c) / res))
    c1 = int(np.ceil((lon1 + 0.1 - ref.c) / res))
    r0 = int(np.floor((ref.f - (lat1 + 0.1)) / res))
    r1 = int(np.ceil((ref.f - (lat0 - 0.1)) / res))
    H, W = r1 - r0, c1 - c0
    transform = Affine(res, 0, ref.c + c0 * res, 0, -res, ref.f - r0 * res)
    win = Window(c0, r0, W, H)

    grids = []
    for var in ("tmean", "tmin"):
        for m in range(1, 13):
            with rasterio.open(RAW / "prism" / f"{var}_{m:02d}.tif", driver="GTiff") as src:
                a = src.read(1, window=win, boundless=True, fill_value=-9999).astype(np.float32)
                if src.nodata is not None:
                    a[a == src.nodata] = np.nan
                a[~((a >= TEMP_RANGE_C[0]) & (a <= TEMP_RANGE_C[1]))] = np.nan    # nodata, inf, garbage
            gap = np.isnan(a)
            if gap.any() and use_chelsa:
                fill = np.full((H, W), np.nan, np.float32)
                with rasterio.open(RAW / "chelsa" / f"{var}_{m:02d}.tif", driver="GTiff") as src:
                    # PRISM's NAD83 and CHELSA's WGS84 differ by about a meter here: treat both as WGS84
                    reproject(source=rasterio.band(src, 1), destination=fill, src_transform=src.transform,
                              src_crs="EPSG:4326", dst_transform=transform, dst_crs="EPSG:4326",
                              resampling=Resampling.bilinear, src_nodata=np.nan, dst_nodata=np.nan)
                a[gap] = fill[gap]
                a[~((a >= TEMP_RANGE_C[0]) & (a <= TEMP_RANGE_C[1]))] = np.nan
            grids.append(a)
    T = np.stack(grids)
    bad = np.isnan(T).any(axis=0)
    if bad.all():
        raise SystemExit("no temperature data covers the road network")
    if bad.any():  # cells with no data: copy the nearest valid cell
        idx = distance_transform_edt(bad, return_distances=False, return_indices=True)
        T = T[:, idx[0], idx[1]]
    if not (np.isfinite(T).all() and TEMP_RANGE_C[0] <= T.min() and T.max() <= TEMP_RANGE_C[1]):
        raise SystemExit("the temperature grid has values outside the plausible range")
    return T, transform


# ----------------------------------------------------------------------------- stations

def _count(v):
    """A port count from AFDC: a whole number of ports 0-1000, else 0. AFDC data comes from outside, and
    the server and the page do arithmetic with these, so a string or NaN must not get through."""
    ok = isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and 0 <= v <= 1000
    return int(v) if ok else 0


def _kw(v):
    """A charger power in kW, 0-2000, else 0."""
    ok = isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and 0 <= v <= 2000
    return float(v) if ok else 0.0


def _text(v, n=200):
    """A text field: strings (cut to n characters) and numbers as text, anything else empty. The page
    escapes them; this only keeps the types and sizes sane."""
    if isinstance(v, str):
        return v[:n]
    return str(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else ""


def _coord(v, lo, hi):
    ok = isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and lo <= v <= hi
    return float(v) if ok else None


def station_record(s):
    units = s.get("ev_charging_units")
    units = [u for u in units if isinstance(u, dict)] if isinstance(units, list) else []
    ports = dict(dc_ccs=0, dc_nacs=0, dc_chademo=0, l2_j1772=0, l2_nacs=0, l2_nema=0, l1=0)
    kw = dict(dc=0.0, l2=0.0)
    for u in units:
        lvl = u.get("charging_level")
        conns = u.get("connectors")
        for name, c in (conns.items() if isinstance(conns, dict) else ()):
            if not isinstance(c, dict):
                continue
            n = _count(c.get("port_count"))
            if not n:
                continue
            p = _kw(c.get("power_kw"))
            if lvl == "dc_fast":
                key = {"J1772COMBO": "dc_ccs", "TESLA": "dc_nacs", "J3400": "dc_nacs", "CHADEMO": "dc_chademo"}.get(name)
                if key:
                    ports[key] += n
                    kw["dc"] = max(kw["dc"], p)
            elif lvl == "2":
                key = {"J1772": "l2_j1772", "TESLA": "l2_nacs", "J3400": "l2_nacs", "NEMA1450": "l2_nema"}.get(name)
                if key:
                    ports[key] += n
                    kw["l2"] = max(kw["l2"], p)
            elif lvl == "1":
                ports["l1"] += n
    if not units:  # fall back to station-level counts
        ct = s.get("ev_connector_types")
        ct = {c for c in ct if isinstance(c, str)} if isinstance(ct, list) else set()
        dc = _count(s.get("ev_dc_fast_num"))
        if dc:
            if "TESLA" in ct and s.get("ev_network") == "Tesla":
                ports["dc_nacs"] = dc
            elif "J1772COMBO" in ct:
                ports["dc_ccs"] = dc
            elif "CHADEMO" in ct:
                ports["dc_chademo"] = dc
            elif "TESLA" in ct:
                ports["dc_nacs"] = dc
        l2 = _count(s.get("ev_level2_evse_num"))
        if l2:
            if "J1772" in ct:
                ports["l2_j1772"] = l2
            elif "TESLA" in ct:
                ports["l2_nacs"] = l2
            elif "NEMA1450" in ct:
                ports["l2_nema"] = l2
            else:
                ports["l2_j1772"] = l2
        ports["l1"] = _count(s.get("ev_level1_evse_num"))
    if s.get("access_code") == "private":
        access = "private"
    elif s.get("restricted_access"):
        access = "restricted"
    else:
        access = "public"
    return dict(
        id=f"afdc:{_text(s.get('id'), 40)}", name=_text(s.get("station_name"), 500),
        lon=_coord(s.get("longitude"), -180, 180), lat=_coord(s.get("latitude"), -90, 90),
        city=_text(s.get("city")), state=_text(s.get("state"), 10), network=_text(s.get("ev_network")),
        access=access, status=_text(s.get("status_code"), 10), hours=_text(s.get("access_days_time"), 2000),
        facility=_text(s.get("facility_type")), updated=_text(s.get("date_last_confirmed"), 40),
        ports=ports, kw=kw, kind="afdc",
    )


def _osm_count(v):
    """An OSM socket or capacity count: a whole number ("2"), "yes" as 1, anything else 0."""
    v = (v or "").strip().lower()
    if v == "yes":
        return 1
    return _count(int(v)) if v.isdigit() and len(v) <= 4 else 0


def _osm_kw(v):
    """An OSM power tag ("50 kW", "7.2kW", "7200 W", "11 kVA"; the highest of a list "7;22 kW") in kW, else 0."""
    best = 0.0
    for part in (v or "").lower().replace(",", ".").split(";"):
        m = re.match(r"\s*(\d+(?:\.\d+)?)\s*(kw|kva|w|va)?\s*$", part)
        if m:
            x = float(m.group(1)) / (1000 if m.group(2) in ("w", "va") else 1)
            best = max(best, _kw(x))
    return best


def osm_charger_record(c):
    """One OpenStreetMap charging station (extract_osm.extract_chargers) -> a charger record like
    station_record's, or None when it isn't for cars, isn't open, or has no plug a car here can use.
    Socket counts give the ports; a station with no socket tags is taken as Level 2 (most are), or DC when
    its name says Supercharger or its network only runs DC chargers."""
    t = c["tags"] if isinstance(c.get("tags"), dict) else {}
    t = {k: v for k, v in t.items() if isinstance(k, str) and isinstance(v, str)}
    lon, lat = _coord(c.get("lon"), -180, 180), _coord(c.get("lat"), -90, 90)
    if lon is None or lat is None or "construction" in t or "proposed" in t:
        return None
    car = t.get("motorcar") or t.get("motor_vehicle")
    if car == "no":
        return None
    if car not in ("yes", "designated") and any(t.get(k) in ("yes", "designated")
                                                 for k in ("bicycle", "scooter", "motorcycle")):
        return None                                    # an e-bike or scooter charger
    label = " ".join(t.get(k, "") for k in ("name", "brand", "operator", "network")).lower()
    station_kw = _osm_kw(t.get("charging_station:output"))
    ports = dict(dc_ccs=0, dc_nacs=0, dc_chademo=0, l2_j1772=0, l2_nacs=0, l2_nema=0, l1=0)
    kw = dict(dc=0.0, l2=0.0)
    socketed = False
    for k, v in t.items():
        if not k.startswith("socket:") or k.count(":") != 1:
            continue
        typ = k[7:]
        if typ not in OSM_SOCKETS:
            socketed = socketed or _osm_count(v) > 0
            continue
        n = _osm_count(v)
        if not n:
            continue
        socketed = True
        p = _osm_kw(t.get(f"{k}:output"))
        key = OSM_SOCKETS[typ]
        if key is None:                                # Tesla's connector: Supercharger or destination
            dc = (p or station_kw) >= OSM_DC_KW if (p or station_kw) else "supercharger" in label
            key = "dc_nacs" if dc else "l2_nacs"
        ports[key] += n
        if key.startswith("dc_"):
            kw["dc"] = max(kw["dc"], p)
        elif key.startswith("l2_"):
            kw["l2"] = max(kw["l2"], p)
    if not socketed:                                   # no plug types mapped
        n = _osm_count(t.get("capacity")) or 1
        if "supercharger" in label:
            ports["dc_nacs"] = n
        elif any(x in label for x in OSM_DC_NETWORKS) or station_kw >= OSM_DC_KW:
            ports["dc_ccs"] = n
        else:
            ports["l2_j1772"] = n
        kw["dc" if ports["l2_j1772"] == 0 else "l2"] = station_kw
    if not any(ports.values()):
        return None                                    # only plugs North American cars can't use
    acc = t.get("access", "")
    access = ("private" if acc in ("private", "no") else
              "restricted" if acc in ("customers", "permit", "destination", "delivery") else "public")
    status = "T" if t.get("operational_status") in ("closed", "out_of_order", "broken", "non-operational") else "E"
    oid = _text(c.get("id"), 40)
    return dict(
        id=f"osm:charging_station:{oid}",
        name=_text(t.get("name") or t.get("brand") or t.get("operator") or "Charging station", 500),
        lon=lon, lat=lat, city=_text(t.get("addr:city")), state=_text(t.get("addr:state"), 10),
        network=_text(t.get("network") or t.get("brand") or t.get("operator")
                      or ("Tesla" if "supercharger" in label else "")), access=access, status=status,
        hours=_text(t.get("opening_hours"), 2000), facility="",
        updated=_text(t.get("check_date") or t.get("survey:date"), 40), ports=ports, kw=kw, kind="osm",
    )


def _net_key(network):
    """A short key for comparing charging networks across AFDC and OSM spellings ("eVgo Network" / "EVgo",
    "DIRT_ROAD" / "Dirt Road", "Tesla" / "Supercharger"): its first four letters or digits, "" if none."""
    k = re.sub(r"[^a-z0-9]", "", network.lower().replace("network", ""))
    return "tesl" if "supercharger" in k else k[:4]


def load_osm_chargers():
    """Every region's extracted OSM charging stations (osm_chargers_<region>.json), each once."""
    out, seen = [], set()
    for s in OSM_FILES:
        d = json.loads((BUILD / f"osm_chargers_{s}.json").read_text(encoding="utf-8"))
        if not isinstance(d, dict) or d.get("format") != CHARGER_FORMAT or not isinstance(d.get("chargers"), list):
            raise SystemExit(f"{BUILD / f'osm_chargers_{s}.json'} is from an older version. Delete "
                             "data/build/osm_chargers_*.json and run build_graph.py again (it re-extracts them).")
        for c in d["chargers"]:
            if isinstance(c, dict) and c.get("id") not in seen:      # border stations are in both extracts
                seen.add(c.get("id"))
                out.append(c)
    return out


def new_chargers(known, recs):
    """Of charger records from a second source (recs), those not already in `known`: no known station
    within DUP_M, nor one of the same network within DUP_NET_M (the same site, mapped a little apart).
    One per site: of new stations within SAME_SITE_M of each other, the one with most ports."""
    if not recs:
        return []

    def xy(rs):
        return np.array([(r["lon"] * math.cos(math.radians(r["lat"])) * 111320, r["lat"] * 110574) for r in rs])
    p = xy(recs)
    if known:
        k_xy = xy(known)
        d, _ = cKDTree(k_xy).query(p, distance_upper_bound=DUP_M)
        keep = ~np.isfinite(d)
        k_net = np.array([_net_key(a["network"]) for a in known])
        r_net = np.array([_net_key(r["network"]) for r in recs])
        for net in set(r_net[keep]) - {""}:
            mine, theirs = np.nonzero(keep & (r_net == net))[0], k_net == net
            if theirs.any():
                dd, _ = cKDTree(k_xy[theirs]).query(p[mine], distance_upper_bound=DUP_NET_M)
                keep[mine[np.isfinite(dd)]] = False
        recs, p = [r for r, k in zip(recs, keep) if k], p[keep]
    if not recs:
        return []
    order = sorted(range(len(recs)), key=lambda i: -sum(recs[i]["ports"].values()))
    tree, taken, out = cKDTree(p), np.zeros(len(recs), bool), []
    for i in order:
        if not taken[i]:
            out.append(recs[i])
            taken[tree.query_ball_point(p[i], SAME_SITE_M)] = True
    return out


def osm_chargers(known, raw):
    """The OpenStreetMap charging stations (raw, from load_osm_chargers) that `known` lacks, as charger
    records (see new_chargers)."""
    return new_chargers(known, [r for r in map(osm_charger_record, raw) if r])


def ocm_station_record(p, providers, operators):
    """One Open Charge Map station (download.ocm) -> a charger record like station_record's, or None when
    it isn't operational, comes from a provider not in `providers`, or has no plug a car here can use."""
    a = p.get("AddressInfo") if isinstance(p.get("AddressInfo"), dict) else {}
    lon, lat = _coord(a.get("Longitude"), -180, 180), _coord(a.get("Latitude"), -90, 90)
    prov = providers.get(str(p.get("DataProviderID")))
    if lon is None or lat is None or not isinstance(prov, dict) or p.get("StatusTypeID") in OCM_GONE:
        return None
    ports = dict(dc_ccs=0, dc_nacs=0, dc_chademo=0, l2_j1772=0, l2_nacs=0, l2_nema=0, l1=0)
    kw = dict(dc=0.0, l2=0.0)
    conns = p.get("Connections")
    for c in (conns if isinstance(conns, list) else ()):
        if not isinstance(c, dict) or c.get("StatusTypeID") in OCM_GONE or c.get("ConnectionTypeID") not in OCM_CONN:
            continue
        key, lvl, pw = OCM_CONN[c["ConnectionTypeID"]], c.get("LevelID"), _kw(c.get("PowerKW"))
        n = _count(c.get("Quantity")) or 1                # a listed connection without a count is one port
        if key == "tesla":                                 # Supercharger or destination charger
            dc = lvl == 3 or pw >= OSM_DC_KW or (lvl is None and not pw and c["ConnectionTypeID"] == 27)
            key = "dc_nacs" if dc else "l2_nacs"
        elif key == "unknown":
            key = "dc_ccs" if lvl == 3 else "l1" if lvl == 1 else "l2_j1772"
        elif key == "l2_j1772" and lvl == 1:
            key = "l1"
        ports[key] += n
        if key.startswith("dc_"):
            kw["dc"] = max(kw["dc"], pw)
        elif key.startswith("l2_"):
            kw["l2"] = max(kw["l2"], pw)
    if not any(ports.values()):
        return None
    use = p.get("UsageTypeID")
    access = "private" if use == 2 else "restricted" if use in (3, 6) else "public"
    op = operators.get(str(p.get("OperatorID")), "")
    return dict(
        id=f"ocm:{_text(p.get('ID'), 20)}", name=_text(a.get("Title"), 500) or "Charging station", lon=lon, lat=lat,
        city=_text(a.get("Town")), state=_text(a.get("StateOrProvince"), 30),
        network=_text("" if op.startswith("(") else op), access=access, status="T" if p.get("StatusTypeID") == 30 else "E",
        hours="", facility="", updated=_text(p.get("DateLastVerified"), 10), ports=ports, kw=kw, kind="ocm",
        src=_text(prov.get("title"), 100),
    )


def ocm_chargers(known):
    """Open Charge Map stations (data/raw/ocm_stations.json, from download.py ocm) that `known` lacks, as
    charger records (see new_chargers); none if that file is missing."""
    path = RAW / "ocm_stations.json"
    if not path.exists():
        return []
    d = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(d, dict) or not isinstance(d.get("stations"), list):
        raise SystemExit(f"{path} isn't an Open Charge Map download; run  python pipeline/download.py ocm  again")
    providers = d.get("providers") if isinstance(d.get("providers"), dict) else {}
    operators = {k: v for k, v in (d.get("operators") or {}).items() if isinstance(v, str)} \
        if isinstance(d.get("operators"), dict) else {}
    recs = [r for r in (ocm_station_record(p, providers, operators) for p in d["stations"] if isinstance(p, dict)) if r]
    return new_chargers(known, recs)


# ----------------------------------------------------------------------------- main build

def main(highways=False):
    """Build everything into data/build/, or with highways=True a highways-only copy into
    data/build_highways/ (same OSM extracts, terrain tiles and climate data; no street tiles)."""
    out = HIGHWAYS_DIR if highways else BUILD
    web = out / "web"
    BUILD.mkdir(parents=True, exist_ok=True)
    web.mkdir(parents=True, exist_ok=True)
    extract_all()
    if highways:
        log(f"highways-only build (motorway, trunk, primary) into {out}")
    ways, pts0, rv, cut_ids = load_ways(HIGHWAY_MAX_CLS if highways else None)
    P = densify(pts0)
    del pts0
    n = len(P["nid"])
    w = P["way"]
    same = np.zeros(n, bool)          # same[i]: point i and i+1 are on the same way
    same[:-1] = w[:-1] == w[1:]
    first = np.ones(n, bool)
    first[1:] = ~same[:-1]
    last = ~same

    # segment lengths and cumulative distance within each way
    seg = np.zeros(n)
    seg[:-1] = haversine(P["lon"][:-1], P["lat"][:-1], P["lon"][1:], P["lat"][1:])
    seg[~same] = 0
    cum_all = np.concatenate([[0], np.cumsum(seg)[:-1]])
    way_start_cum = cum_all[np.nonzero(first)[0]]
    cum = cum_all - way_start_cum[np.cumsum(first) - 1]
    del cum_all, way_start_cum

    # elevation and up/down per segment
    log("sampling elevation")
    elev_raw = sample_elevation(P["lon"], P["lat"]).astype(np.float64)
    # Smooth along each road (+-SMOOTH_M) so ~110 m DEM pixels on canyon walls don't add fake climbs.
    # Mean elevation over a window = difference of the running integral of elevation along the road.
    X = cum + w.astype(np.float64) * 1e7                 # monotonic coordinate, ways separated by gaps
    seg_int = np.zeros(n)
    seg_int[:-1] = 0.5 * (elev_raw[:-1] + elev_raw[1:]) * seg[:-1]
    I = np.concatenate([[0], np.cumsum(seg_int)[:-1]])
    first_idx = np.nonzero(first)[0]
    last_idx = np.nonzero(last)[0]
    wid = np.cumsum(first) - 1
    xlo = np.maximum(X - SMOOTH_M, X[first_idx][wid])
    xhi = np.minimum(X + SMOOTH_M, X[last_idx][wid])
    span = xhi - xlo
    elev = np.where(span > 1, (np.interp(xhi, X, I) - np.interp(xlo, X, I)) / np.maximum(span, 1), elev_raw)
    elev = elev.astype(np.float32)
    del elev_raw, X, seg_int, I, xlo, xhi, span, wid
    dz = np.zeros(n, np.float32)
    dz[:-1] = elev[1:] - elev[:-1]
    dz[~same] = 0
    cpos = np.concatenate([[0], np.cumsum(np.maximum(dz, 0), dtype=np.float64)[:-1]])
    cneg = np.concatenate([[0], np.cumsum(np.maximum(-dz, 0), dtype=np.float64)[:-1]])
    del dz

    # split points: way ends, junctions, cut nodes on one-way roads (highways-only build: a two-way road can
    # turn around anywhere), and every MAX_EDGE_M along a way
    real = P["nid"] >= 0
    cut_pt = real & np.isin(P["nid"], cut_ids)
    cut_split = cut_pt & (ways["oneway"][w] != 0)
    ids, counts = np.unique(P["nid"][real], return_counts=True)
    junction = np.zeros(n, bool)
    junction[real] = counts[np.searchsorted(ids, P["nid"][real])] > 1
    bucket = np.floor(cum / MAX_EDGE_M).astype(np.int64)
    bchange = np.zeros(n, bool)
    bchange[1:] = (bucket[1:] != bucket[:-1]) & ~first[1:]
    split = first | last | junction | bchange | cut_split
    del ids, counts, junction, bucket, bchange

    # graph node ids
    key = np.where(real, P["nid"], -(np.arange(n, dtype=np.int64) + 1))
    sidx = np.nonzero(split)[0]
    node_keys, node_of_split = np.unique(key[sidx], return_inverse=True)
    N = len(node_keys)
    node_of_point = np.full(n, -1, np.int64)
    node_of_point[sidx] = node_of_split
    del key, node_keys
    node_lon = np.zeros(N); node_lat = np.zeros(N); node_elev = np.zeros(N, np.float32)
    node_lon[node_of_split] = P["lon"][sidx]
    node_lat[node_of_split] = P["lat"][sidx]
    node_elev[node_of_split] = elev[sidx]
    # renumber nodes along a Morton (Z-order) curve so neighbors sit close in memory (~25% faster searches)
    perm = np.argsort(morton_key(node_lon, node_lat), kind="stable")   # new id -> old id
    inv = np.empty(N, np.int64)
    inv[perm] = np.arange(N)
    node_lon, node_lat, node_elev = node_lon[perm], node_lat[perm], node_elev[perm]
    node_of_point = np.where(node_of_point >= 0, inv[np.maximum(node_of_point, 0)], -1)
    node_cut = np.zeros(N, bool)
    node_cut[node_of_point[cut_pt & split]] = True      # the cut nodes that are graph nodes
    del cut_pt, cut_split
    log(f"graph nodes {N:,}")

    # edges between consecutive split points on the same way
    a, b = sidx[:-1], sidx[1:]
    ok = (w[a] == w[b]) & ~last[a]
    a, b = a[ok], b[ok]
    E = len(a)
    e_u, e_v = node_of_point[a], node_of_point[b]
    e_len = (cum[b] - cum[a]).astype(np.float32)
    e_up = (cpos[b] - cpos[a]).astype(np.float32)
    e_dn = (cneg[b] - cneg[a]).astype(np.float32)
    e_way = w[a]
    del cpos, cneg, seg
    log(f"render edges {E:,}  total road {e_len.sum() / 1609.34:,.0f} mi")

    # render geometry: kept points = real OSM nodes + split points, thinned to >= 15 m spacing
    keep = real | split
    # thinning: drop real points within 15 m of previous kept point (not split points)
    ck = np.nonzero(keep)[0]
    d_prev = np.zeros(len(ck))
    d_prev[1:] = cum[ck[1:]] - cum[ck[:-1]]
    thin = (d_prev < 15) & ~split[ck] & ~first[ck]
    keep[ck[thin]] = False
    kc = np.cumsum(keep)  # kc[i] = number of kept points with index <= i
    g_start = kc[a] - 1    # index into kept array of edge start point
    g_end = kc[b] - 1
    g_cnt = g_end - g_start + 1
    kidx = np.nonzero(keep)[0]
    rep = np.repeat(np.arange(E), g_cnt)
    offs = np.arange(len(rep)) - np.repeat(np.cumsum(g_cnt) - g_cnt, g_cnt)
    gp = kidx[g_start[rep] + offs]

    # order render pieces into zoom tiers (the browser loads tier 0 once, the others by area on zoom-in):
    #   0 overview  motorway, trunk, primary            always       DP 40 m   geom.bin
    #   1 rural     secondary..unclassified, forest     zoom >= 5.5  DP 15 m   chunks/r_<cell>.bin (2 deg)
    #   2 streets   residential                         zoom >= 10   DP 6 m    chunks/s_<cell>.bin (0.5 deg)
    cls = ways["cls"][e_way]
    tier = np.where(cls <= 2, 0, np.where(cls == 6, 2, 1))
    lon0, lat0 = P["lon"][a], P["lat"][a]
    cell = np.zeros(E, np.int64)
    for t_, deg in ((1, TIER_DEG[1]), (2, TIER_DEG[2])):
        m_ = tier == t_
        cell[m_] = (np.floor((lon0[m_] + 180) / deg).astype(np.int64) * 10000
                    + np.floor((lat0[m_] + 90) / deg).astype(np.int64))
    order = np.lexsort((cls, cell, tier))
    path_starts_sorted = np.concatenate([[0], np.cumsum(g_cnt[order])])
    starts_unsorted = np.cumsum(g_cnt) - g_cnt
    rep2 = np.repeat(order, g_cnt[order])
    off2 = np.arange(len(rep2)) - np.repeat(path_starts_sorted[:-1], g_cnt[order])
    pos_idx = gp[starts_unsorted[rep2] + off2]
    plon, plat = P["lon"][pos_idx], P["lat"][pos_idx]

    tol = np.array([40.0, 15.0, 6.0])[tier[order]]
    kx = plon * np.cos(np.radians(plat)) * 111320.0
    ky = plat * 110574.0
    kmask = simplify_paths(path_starts_sorted.astype(np.int64), kx, ky, tol)
    kcum = np.concatenate([[0], np.cumsum(kmask)])
    new_starts = kcum[path_starts_sorted]
    plon, plat = plon[kmask], plat[kmask]
    log(f"simplified render vertices {len(kmask):,} -> {int(kmask.sum()):,}")

    def write_geom(path, s0, s1, extra):
        v0, v1 = new_starts[s0], new_starts[s1]
        pos = np.empty((v1 - v0) * 2, np.float32)
        pos[0::2] = plon[v0:v1]
        pos[1::2] = plat[v0:v1]
        with open(path, "wb") as f:
            hdr = np.array([s1 - s0, v1 - v0] + extra, np.uint32)
            f.write(np.array([len(hdr)], np.uint32).tobytes())
            f.write(hdr.tobytes())
            f.write((new_starts[s0:s1 + 1] - v0).astype(np.uint32).tobytes())
            f.write(pos.tobytes())

    tier_s = tier[order]
    cls_sorted = cls[order]
    cell_s = cell[order]
    E0 = int((tier_s == 0).sum())
    class_breaks = [int(np.searchsorted(cls_sorted[:E0], c)) for c in range(9)]
    write_geom(web / "geom.bin", 0, E0, class_breaks)
    log(f"geom.bin (overview): {E0:,} paths, {new_starts[E0]:,} vertices, {(web / 'geom.bin').stat().st_size / 1e6:.0f} MB")
    cdir = web / "chunks"
    if cdir.exists():
        for f in cdir.glob("*.bin"):
            f.unlink()
    cdir.mkdir(exist_ok=True)
    tiers_out = []
    for t_, name, prefix_, minzoom in ((1, "rural", "r", 5.5), (2, "streets", "s", 10.0)):
        lo_, hi_ = int(np.searchsorted(tier_s, t_)), int(np.searchsorted(tier_s, t_ + 1))
        if hi_ == lo_:                  # a highways-only build has no rural or street tiles
            continue
        ucid, cfirst, ccount = np.unique(cell_s[lo_:hi_], return_index=True, return_counts=True)
        index = []
        for c, f0, n_ in zip(ucid.tolist(), cfirst.tolist(), ccount.tolist()):
            s0 = int(lo_ + f0)
            write_geom(cdir / f"{prefix_}_{c}.bin", s0, s0 + n_, [s0])
            index.append([c, s0, n_])
        tiers_out.append(dict(name=name, prefix=prefix_, deg=TIER_DEG[t_], minzoom=minzoom, chunks=index))
        log(f"{name} tiles: {len(index):,} files, {hi_ - lo_:,} paths, {new_starts[hi_] - new_starts[lo_]:,} vertices")
    # "highways" tells the page this is the highways-only build (it offers no trip start there)
    (web / "chunks.json").write_text(json.dumps({"total": int(E), "main": E0, "tiers": tiers_out,
                                                 "highways": bool(highways)}))

    # directed routing edges
    one = ways["oneway"][e_way]
    fwd = one >= 0
    rev = one <= 0
    nonloop = e_u != e_v
    fwd &= nonloop; rev &= nonloop
    du = np.concatenate([e_u[fwd], e_v[rev]])
    dv = np.concatenate([e_v[fwd], e_u[rev]])
    dlen = np.concatenate([e_len[fwd], e_len[rev]])
    dup = np.concatenate([e_up[fwd], e_dn[rev]])
    ddn = np.concatenate([e_dn[fwd], e_up[rev]])
    dway = np.concatenate([e_way[fwd], e_way[rev]])
    # keep the shortest of parallel edges between the same node pair
    o = np.lexsort((dlen, dv, du))
    du, dv, dlen, dup, ddn, dway = du[o], dv[o], dlen[o], dup[o], ddn[o], dway[o]
    firstpair = np.ones(len(du), bool)
    firstpair[1:] = (du[1:] != du[:-1]) | (dv[1:] != dv[:-1])
    du, dv, dlen, dup, ddn, dway = (x[firstpair] for x in (du, dv, dlen, dup, ddn, dway))
    log(f"directed edges {len(du):,}")

    # temperature cell for each directed edge (edge midpoint)
    bbox = (node_lon.min(), node_lat.min(), node_lon.max(), node_lat.max())
    T, tr = load_temps(bbox)
    H, Wd = T.shape[1:]

    def edge_cells(du, dv):
        mid_lon = (node_lon[du] + node_lon[dv]) / 2
        mid_lat = (node_lat[du] + node_lat[dv]) / 2
        col = np.clip(((mid_lon - tr.c) / tr.a).astype(np.int64), 0, Wd - 1)
        row = np.clip(((mid_lat - tr.f) / tr.e).astype(np.int64), 0, H - 1)
        return (row * Wd + col).astype(np.int32)
    dcell = edge_cells(du, dv)
    ncol = np.clip(((node_lon - tr.c) / tr.a).astype(np.int64), 0, Wd - 1)
    nrow = np.clip(((node_lat - tr.f) / tr.e).astype(np.int64), 0, H - 1)
    ncell = (nrow * Wd + ncol).astype(np.int32)
    np.save(out / "temps.npy", T.astype(np.float32))

    # connected components (weak) - chargers only snap into large components
    A = coo_matrix((np.ones(len(du)), (du, dv)), shape=(N, N)).tocsr()
    ncomp, comp = connected_components(A, directed=True, connection="weak")
    comp_size = np.bincount(comp)
    big = comp_size[comp] >= 500
    log(f"components {ncomp:,}; nodes in big components {big.mean():.1%}")

    # snap candidates: nodes in big components touching a non-motorway road. A highways-only build falls
    # back to motorway nodes (mostly interchange ramps) for chargers with no trunk or primary road nearby.
    def snapper(edge_mask, max_m):
        cand = np.zeros(N, bool)
        cand[e_u[edge_mask]] = True
        cand[e_v[edge_mask]] = True
        cidx = np.nonzero(cand & big)[0]
        tree = cKDTree(np.c_[node_lon[cidx] * np.cos(np.radians(node_lat[cidx])) * 111320, node_lat[cidx] * 110574])

        def snap(lon, lat):
            lon, lat = np.asarray(lon), np.asarray(lat)
            d, i = tree.query(np.c_[lon * np.cos(np.radians(lat)) * 111320, lat * 110574])
            return np.where(d <= max_m, cidx[np.minimum(i, len(cidx) - 1)], -1), d
        return snap

    snap_nm = snapper(cls != 0, HIGHWAY_SNAP_M if highways else SNAP_MAX_M)
    if highways:
        snap_any = snapper(cls >= 0, HIGHWAY_SNAP_M)

        def snap(lon, lat):
            n1, d1 = snap_nm(lon, lat)
            n2, d2 = snap_any(lon, lat)
            return np.where(n1 >= 0, n1, n2), np.where(n1 >= 0, d1, d2)
    else:
        snap = snap_nm

    stations = [station_record(s) for s in json.load(open(RAW / "afdc_stations.json"))]
    stations = [s for s in stations if s["lon"] is not None and s["lat"] is not None]
    extra = ocm_chargers(stations)
    log(f"Open Charge Map stations not in AFDC: {len(extra):,}")
    stations += extra
    extra = osm_chargers(stations, load_osm_chargers())
    log(f"OpenStreetMap charging stations not in AFDC or Open Charge Map: {len(extra):,}")
    stations += extra
    for r in rv:
        oid, lon, lat, name, power, tour = r
        stations.append(dict(
            id=f"osm:{tour}:{oid}", name=name or ("RV park" if tour == "caravan_site" else "Campground (power)"),
            lon=float(lon), lat=float(lat), city="", state="", network="", access="public", status="E",
            hours="", facility="RV_PARK" if tour == "caravan_site" else "CAMPGROUND", updated="",
            ports=dict(dc_ccs=0, dc_nacs=0, dc_chademo=0, l2_j1772=0, l2_nacs=0, l2_nema=1, l1=0),
            kw=dict(dc=0.0, l2=9.6), kind="rv", rv_power_tagged=bool(power)))
    nodes, dist = snap([s["lon"] for s in stations], [s["lat"] for s in stations])
    for s, nd, d in zip(stations, nodes, dist):
        s["node"] = int(nd)
        s["snap_m"] = round(float(d))
    inreg = [s for s in stations if s["node"] >= 0]
    log(f"stations snapped {len(inreg):,} of {len(stations):,}")

    if highways:
        t0 = time.time()
        nx = node_lon * np.cos(np.radians(node_lat)) * 111320
        ny = node_lat * 110574

        def adjacency():
            """forward / reverse CSR of the directed edges (du is sorted), and which nodes are on a two-way
            road, for charger_links"""
            f_ip = np.searchsorted(du, np.arange(N + 1)).astype(np.int64)
            ro = np.argsort(dv, kind="stable")
            r_ip = np.searchsorted(dv[ro], np.arange(N + 1)).astype(np.int64)
            pair = du.astype(np.int64) * N + dv
            twoway = np.zeros(N, np.bool_)
            back = np.isin(dv.astype(np.int64) * N + du, pair)      # the reverse edge exists too
            twoway[du[back]] = True
            return (f_ip, dv.astype(np.int64), dlen.astype(np.float64), r_ip, du[ro].astype(np.int64),
                    dlen[ro].astype(np.float64), twoway)

        def add_links(lh, lx, name):
            """each (lh, lx) pair as a link both ways, as long as the straight line plus a quarter, uphill /
            downhill from the node heights, on a way of its own (not drawn on the map)"""
            nonlocal du, dv, dlen, dup, ddn, dway
            key = np.unique(np.minimum(lh, lx) * N + np.maximum(lh, lx))
            la, lb = key // N, key % N
            wid = len(ways["cls"])
            for k, v in (("cls", 3), ("mph", LINK_MPH), ("unpaved", False), ("oneway", 0)):
                ways[k] = np.append(ways[k], np.array([v], ways[k].dtype))
            ways["names"].append(name)
            lu, lv = np.r_[la, lb], np.r_[lb, la]
            llen = (1.25 * haversine(node_lon[lu], node_lat[lu], node_lon[lv], node_lat[lv]) + 30).astype(dlen.dtype)
            rise = node_elev[lv].astype(np.float64) - node_elev[lu]
            du, dv = np.r_[du, lu].astype(du.dtype), np.r_[dv, lv].astype(dv.dtype)
            dlen = np.r_[dlen, llen]
            dup = np.r_[dup, np.maximum(rise, 0).astype(dup.dtype)]
            ddn = np.r_[ddn, np.maximum(-rise, 0).astype(ddn.dtype)]
            dway = np.r_[dway, np.full(len(lu), wid, dway.dtype)]
            o = np.lexsort((dlen, dv, du))
            du, dv, dlen, dup, ddn, dway = du[o], dv[o], dlen[o], dup[o], ddn[o], dway[o]
            firstpair = np.ones(len(du), bool)
            firstpair[1:] = (du[1:] != du[:-1]) | (dv[1:] != dv[:-1])
            du, dv, dlen, dup, ddn, dway = (x[firstpair] for x in (du, dv, dlen, dup, ddn, dway))
            return len(key)

        # turnaround links between cut nodes (see TURN_M): each is checked against the cut nodes near it
        # with the same test as a charger's (charger_links: on a two-way road both ways must work)
        on_road = np.zeros(N, bool)
        on_road[du] = True
        on_road[dv] = True
        adj = adjacency()
        cnodes = np.nonzero(node_cut & on_road)[0]
        hubs = cnodes
        n_turn = 0
        if len(hubs):
            d_, i_ = cKDTree(np.c_[nx[cnodes], ny[cnodes]]).query(np.c_[nx[hubs], ny[hubs]], k=TURN_CANDIDATES + 1,
                                                                    distance_upper_bound=TURN_M)
            cand = np.where(np.isfinite(d_), cnodes[np.minimum(i_, len(cnodes) - 1)], -1)
            cand[cand == hubs[:, None]] = -1                       # not itself; the rest stay nearest first
            cand = np.take_along_axis(cand, np.argsort(cand < 0, axis=1, kind="stable"), 1)
            th, tx = charger_links(*adj, nx, ny, hubs.astype(np.int64), cand.astype(np.int64),
                                   TURN_SLOTS, TURN_SLACK_M, 4 * TURN_M + TURN_SLACK_M)
            n_turn = add_links(th, tx, TURN_NAME)
            adj = adjacency()
        log(f"turnaround links: {n_turn:,} at {len(hubs):,} cut nodes ({time.time() - t0:.0f}s)")

        # links for chargers that can't serve the roads around them (see charger_links)
        t0 = time.time()
        cidx = np.nonzero(on_road & big)[0]
        tree = cKDTree(np.c_[nx[cidx], ny[cidx]])
        slon = np.array([s["lon"] for s in inreg])
        slat = np.array([s["lat"] for s in inreg])
        d_, i_ = tree.query(np.c_[slon * np.cos(np.radians(slat)) * 111320, slat * 110574], k=LINK_CANDIDATES,
                            distance_upper_bound=HIGHWAY_SNAP_M)
        cand = np.where(np.isfinite(d_), cidx[np.minimum(i_, len(cidx) - 1)], -1)
        lh, lx = charger_links(*adj, nx, ny, np.array([s["node"] for s in inreg], np.int64), cand.astype(np.int64),
                               LINK_SLOTS, LINK_SLACK_M, 4 * HIGHWAY_SNAP_M + LINK_SLACK_M)
        n_link = add_links(lh, lx, LINK_NAME)
        dcell = edge_cells(du, dv)
        A = coo_matrix((np.ones(len(du)), (du, dv)), shape=(N, N)).tocsr()
        ncomp, comp = connected_components(A, directed=True, connection="weak")
        log(f"charger links: {n_link:,} links for {len(np.unique(lh)):,} of {len(inreg):,} chargers "
            f"({time.time() - t0:.0f}s); directed edges now {len(du):,}")
    # allow_nan=False: a NaN or Infinity would make the whole file invalid JSON for the browser
    (web / "stations.json").write_text(json.dumps(inreg, separators=(",", ":"), allow_nan=False))

    np.savez(
        out / "graph.npz",
        N=N, du=du.astype(np.int32), dv=dv.astype(np.int32), dlen=dlen, dup=dup, ddn=ddn,
        dmph=ways["mph"][dway], dunpaved=ways["unpaved"][dway], dcell=dcell, dway=dway.astype(np.int32),
        node_lon=node_lon, node_lat=node_lat, node_elev=node_elev, node_cell=ncell, comp=comp.astype(np.int32),
        # render edge (sorted order) -> endpoints, way
        r_u=e_u[order].astype(np.int32), r_v=e_v[order].astype(np.int32), r_way=e_way[order].astype(np.int32),
        r_len=e_len[order], way_cls=ways["cls"], temp_shape=np.array(T.shape),
    )
    strings.save(out / "way_names.npz", ways["names"])    # pickle-free (see evmap/strings.py)
    if highways:
        veh = BUILD / "web" / "vehicles.json"
        if veh.exists():
            shutil.copyfile(veh, web / "vehicles.json")
        else:
            log("note: run  python pipeline/build_vehicles.py  and build again to get the vehicle list")
    log("done")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Build the road graph, chargers and map files.")
    ap.add_argument("--highways", action="store_true",
                    help="motorway, trunk and primary roads only, into data/build_highways/ (low memory)")
    main(ap.parse_args().highways)
