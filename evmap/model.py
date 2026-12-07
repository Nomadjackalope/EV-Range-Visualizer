"""The routing model: loads the road graph once, then computes and explains scenarios.

Inputs arrive already validated (see scenario.py), so the code here can index arrays with them. The
only other external input is the road-piece index for /api/explain, which explain() range-checks.
"""
import collections
import json
import math
import os
import shutil
import threading
import time
import traceback
from pathlib import Path

import numpy as np
from scipy.spatial import cKDTree

from . import strings
from .cch import CCH
from .checks import csr, finite, within
from .core import build_core, score_map, score_trip
from .logs import Progress, log
from .scenario import ScenarioError
from .tripsearch import (boundary_seeds, color_codes, dijkstra_dial, edge_energy, local_search, propagate_tree,
                         quantize_wh, route_search, search_to_source, trip_search_seeds)

M_PER_MI = 1609.344
BIG_KEY = np.int64(1) << 62
SNAP_ANY_M = 1000.0           # a start snaps to a motorway only when no other road is this close (snap_start)
ROUTE_LABELS = 20_000_000      # label pool for one trip-route explanation (~0.7 GB plus ~1 GB per node table)
TEMP_MIN_C, TEMP_MAX_C = -90.0, 60.0   # plausible range for the climate normals in temps.npy
# power assumed for a charger whose rating AFDC doesn't list (kW): the "by power" filter compares against
# these, and Level 2 charging uses the l2 value (about 0.3% of DC sites and 13% of Level 2 sites lack one)
UNKNOWN_KW = {"dc": 50.0, "l2": 7.2, "l1": 1.4}


def cache_root(build):
    """Folder for the fast-load copies: EVMAP_CACHE if set (the cloud image sets it), else
    %LOCALAPPDATA%/ev-range-risk on Windows, else <build>/ev-range-risk."""
    env = os.environ.get("EVMAP_CACHE")
    if env:
        return Path(env)
    return Path(os.environ.get("LOCALAPPDATA") or build) / "ev-range-risk"


class Cancelled(Exception):
    """Raised inside a computation when a newer job replaced it."""


class LazyWeights(dict):
    """Energies for one car/temperature. Core-CSR copies (fw/rw) and their Dijkstra bucket keys (fq/rq)
    are only made when a search needs them."""

    def __init__(self, core, **kw):
        super().__init__(**kw)
        self.core = core

    def __missing__(self, k):
        c = self.core
        if k == "fw":
            v = self["totals"][c.f_eid]
        elif k == "rw":
            v = self["totals"][c.r_eid]
        elif k == "fq":
            v = quantize_wh(self["fw"])
        elif k == "rq":
            v = quantize_wh(self["rw"])
        else:
            raise KeyError(k)
        self[k] = v
        return v


class Model:
    ARRAYS = ("f_indptr", "f_indices", "rperm", "r_indptr", "r_indices", "miles", "up", "dn", "mph", "unpaved",
              "cell", "node_lon", "node_lat", "node_elev", "node_cell", "r_u", "r_v", "r_way", "r_len", "way_cls",
              "temps", "comp", "snap_nodes")

    def __init__(self, build_dir):
        t = time.time()
        self.build = Path(build_dir)
        graph = self.build / "graph.npz"
        names = self.build / "way_names.npz"
        if not names.exists():
            raise SystemExit(f"{names} is missing. Rebuild the graph with  python pipeline/build_graph.py  "
                             "to create it.")
        mtime = graph.stat().st_mtime
        # uncompressed copy of everything on the local disk: loads in seconds instead of minutes. Each build
        # folder gets its own cache name ("graph-" for data/build, "<folder>-graph-" for any other), so
        # running the highways-only build never deletes the full build's cache, or the other way round.
        prefix = "graph" if self.build.name == "build" else f"{self.build.name}-graph"
        cache = cache_root(self.build) / f"{prefix}-{int(mtime)}"
        self.stations = json.loads((self.build / "web" / "stations.json").read_text(encoding="utf-8"))
        self.st_node = np.array([s["node"] for s in self.stations], np.int64)
        log(f"chargers: {len(self.stations):,} stations loaded")
        if (cache / "ok").exists():
            paths = [cache / f"{k}.npy" for k in self.ARRAYS]
            total = sum(f.stat().st_size for f in paths)
            pr = Progress("road graph")
            got = 0
            for i, (k, f) in enumerate(zip(self.ARRAYS, paths)):
                setattr(self, k, np.load(f, allow_pickle=False))
                got += f.stat().st_size
                pr.update(got / total, f"{i + 1}/{len(paths)} arrays, {got / 1e9:.1f} of {total / 1e9:.1f} GB")
            self.N = len(self.node_lon)
            pr.done(f"road graph: loaded {total / 1e9:.1f} GB from the local cache in {time.time() - t:.1f}s")
            self._check_graph()                 # before anything indexes with the arrays
            prot = np.zeros(self.N, bool)
            prot[self.st_node[self.st_node >= 0]] = True
            log("core graph: loading")
            self.core = build_core(self.N, self.f_indptr, self.f_indices, prot, cache / "core.npz", mtime)
        else:
            log(f"road graph: first start after a build, reading {graph} (about 1.5 minutes)")
            self._load_graph(graph)
            self._check_graph()
            prot = np.zeros(self.N, bool)
            prot[self.st_node[self.st_node >= 0]] = True
            cache.mkdir(parents=True, exist_ok=True)
            log("core graph: building (prune dead ends, merge pass-through chains)")
            self.core = build_core(self.N, self.f_indptr, self.f_indices, prot, cache / "core.npz", mtime)
            pr = Progress("saving a fast-load copy")
            for i, k in enumerate(self.ARRAYS):
                np.save(cache / f"{k}.npy", getattr(self, k))
                pr.update((i + 1) / len(self.ARRAYS), k)
            (cache / "ok").write_text("ok")
            pr.done(f"road graph: fast-load copy saved to {cache}")
            for old in cache.parent.glob(f"{prefix}-*"):     # drop caches of older builds of this folder
                if old != cache:
                    shutil.rmtree(old, ignore_errors=True)
                    log(f"removed the cache of an older build: {old.name}")
        self.cache_dir = cache
        self._way_names = None
        self._snap_tree = None
        self._snap_any = None
        self.wcache = collections.OrderedDict()   # weights key -> energies + saved searches
        self.rcache = collections.OrderedDict()   # scenario -> finished result
        self.compute_lock = threading.Lock()      # one scenario at a time
        self.state_lock = threading.Lock()        # guards self.last
        self.explain_lock = threading.Lock()      # one explanation at a time (each can use ~2 GB)
        self.last = None
        self.cch = None
        self._loaders = [threading.Thread(target=f, daemon=True) for f in (self._load_lookups, self._load_cch)]
        for th in self._loaders:
            th.start()
        log(f"road graph ready: {self.N:,} nodes, {len(self.f_indices):,} edges, {len(self.r_u):,} road pieces, "
            f"core {self.core.K:,} nodes")
        self.warmup()

    def wait_ready(self):
        """Block until the background loaders (road names, start finder, shortcut hierarchy) finish."""
        for th in self._loaders:
            th.join()

    def _check_graph(self):
        """Cheap consistency checks on the loaded arrays. The numba kernels trust these indexes, so a
        corrupt or tampered cache must be rejected here rather than read out of bounds later."""
        N, E = self.N, len(self.f_indices)
        T, R = self.temps, len(self.r_u)
        try:
            ok = bool(
                N > 0 and E > 0
                # road graph in both directions (CSR), and the permutation between them
                and csr(self.f_indptr, N, E) and within(self.f_indices, 0, N)
                and csr(self.r_indptr, N, E) and within(self.r_indices, 0, N) and len(self.r_indices) == E
                and within(self.rperm, 0, E) and len(self.rperm) == E
                # per-edge values: finite, non-negative numbers, and a temperature cell for each
                and all(len(getattr(self, k)) == E and finite(getattr(self, k), 0)
                        for k in ("miles", "up", "dn", "mph"))
                and len(self.unpaved) == E and within(self.cell, 0, T.shape[1] if T.ndim == 2 else 0)
                and len(self.cell) == E
                # monthly temperatures (deg C): 12 averages and 12 lows per cell
                and T.ndim == 2 and T.shape[0] == 24 and finite(T, TEMP_MIN_C, TEMP_MAX_C)
                # per-node values
                and all(len(getattr(self, k)) == N for k in ("node_lon", "node_lat", "node_elev"))
                and within(self.node_cell, 0, T.shape[1]) and len(self.node_cell) == N
                and within(self.comp, 0, N) and len(self.comp) == N
                # road pieces (what the map draws): end nodes and the way they belong to
                and within(self.r_u, 0, N) and within(self.r_v, 0, N) and len(self.r_v) == R
                and within(self.r_way, 0, len(self.way_cls)) and len(self.r_way) == R and len(self.r_len) == R
                # start-point candidates and charger nodes (-1: charger not on the road graph)
                and within(self.snap_nodes, 0, N) and len(self.snap_nodes) > 0
                and within(self.st_node, -1, N))
        except (AttributeError, TypeError, ValueError):
            ok = False
        if not ok:
            raise SystemExit("The road graph files are inconsistent. Delete the cache folder "
                             f"{cache_root(self.build)} and restart, "
                             "or rebuild the graph.")

    def _load_lookups(self):
        t = time.time()
        self.snap_tree
        self.way_names
        log(f"start-point finder and road names ready ({time.time() - t:.0f}s)")

    def _load_cch(self):
        """Customizable contraction hierarchy over the core graph. The first run after a graph build
        computes its node order (about 20 minutes, cached); until it is ready, searches use Dijkstra."""
        try:
            c = self.core
            path = self.cache_dir / "cch.npz"
            if path.exists():
                log("shortcut hierarchy (CCH): loading in the background; until then recomputes use the slower search")
            else:
                log("shortcut hierarchy (CCH): first start after a build, computing its node order in the background "
                    "(about 20 minutes). The map works meanwhile, with slower recomputes")
            lon = self.node_lon[c.core_full].astype(np.float64)
            lat = self.node_lat[c.core_full].astype(np.float64)
            self.cch = CCH(c.K, c.cu_core, c.cv_core, lon, lat, path,
                           log=lambda m: log(m.strip() if m.startswith("CCH") else "CCH: " + m.strip()))
            log("shortcut hierarchy ready: recomputes now use it")
        except Exception:
            traceback.print_exc()
            log("shortcut hierarchy failed (error above); recomputes keep using the slower search")

    def metric(self, W, job):
        """CCH metric (customized shortcut energies) for this car/temperature, made once per weights."""
        m = W.get("metric")
        if m is None:
            job.set_stage("Preparing shortcuts for this car and temperature", 10, 8)
            m = W["metric"] = self.cch.customize(W["totals"])
        return m

    def _load_graph(self, graph):
        """Read graph.npz (built by pipeline/build_graph.py) into CSR arrays. Never unpickles."""
        g = np.load(graph, allow_pickle=False)
        self.N = int(g["N"])
        pr = Progress("reading graph.npz")
        pr.update(0.0, "edges")
        du, dv = g["du"].astype(np.int64), g["dv"].astype(np.int64)
        # edges are sorted by (du, dv) -> forward CSR directly
        self.f_indptr = np.searchsorted(du, np.arange(self.N + 1)).astype(np.int64)
        self.f_indices = dv
        self.rperm = np.argsort(dv, kind="stable")          # (du already sorted) == lexsort((du, dv))
        self.r_indptr = np.searchsorted(dv[self.rperm], np.arange(self.N + 1)).astype(np.int64)
        self.r_indices = du[self.rperm]
        pr.update(0.3, "edge lengths, climbs, speeds")
        self.miles = g["dlen"].astype(np.float64) / M_PER_MI
        self.up = g["dup"].astype(np.float64)
        self.dn = g["ddn"].astype(np.float64)
        self.mph = g["dmph"].astype(np.float64)
        self.unpaved = g["dunpaved"].astype(np.bool_)
        self.cell = g["dcell"].astype(np.int64)
        pr.update(0.6, "nodes and road pieces")
        self.node_lon, self.node_lat = g["node_lon"], g["node_lat"]
        self.node_elev, self.node_cell = g["node_elev"], g["node_cell"]
        self.r_u, self.r_v, self.r_way = g["r_u"].astype(np.int64), g["r_v"].astype(np.int64), g["r_way"]
        self.r_len = g["r_len"].astype(np.float64) / M_PER_MI
        self.way_cls = g["way_cls"]
        self.temps = np.load(self.build / "temps.npy", allow_pickle=False).reshape(24, -1).astype(np.float64)
        self.comp = g["comp"]
        # start-point snapping candidates: nodes in large components that touch a non-motorway road
        big = np.bincount(self.comp)[self.comp] >= 500
        nm = self.way_cls[self.r_way] != 0
        cand = np.zeros(self.N, bool)
        cand[self.r_u[nm]] = True
        cand[self.r_v[nm]] = True
        self.snap_nodes = np.nonzero(cand & big)[0]
        pr.done(f"road graph: read {self.N:,} nodes from {graph.name}")

    @property
    def way_names(self):
        """Road name per OSM way (StringTable, loaded on first use)."""
        if self._way_names is None:
            self._way_names = strings.load(self.build / "way_names.npz")
        return self._way_names

    def way_name(self, way):
        names = self.way_names
        return names[way] if 0 <= way < len(names) else ""

    @property
    def snap_tree(self):
        """KD-tree over the start-point candidates (meters, equirectangular), built on first use."""
        if self._snap_tree is None:
            lat = self.node_lat[self.snap_nodes]
            self._snap_tree = cKDTree(np.c_[self.node_lon[self.snap_nodes] * np.cos(np.radians(lat)) * 111320,
                                            lat * 110574])
        return self._snap_tree

    @property
    def snap_any(self):
        """(KD-tree, nodes) over every node on a drawn road in a large component, motorways included."""
        if self._snap_any is None:
            big = np.bincount(self.comp)[self.comp] >= 500
            cand = np.zeros(self.N, bool)
            cand[self.r_u] = True
            cand[self.r_v] = True
            nodes = np.nonzero(cand & big)[0]
            lat = self.node_lat[nodes]
            self._snap_any = (cKDTree(np.c_[self.node_lon[nodes] * np.cos(np.radians(lat)) * 111320, lat * 110574]),
                              nodes)
        return self._snap_any

    def warmup(self):
        """Compile the numba kernels (or load them from numba's cache) before the first request."""
        try:
            self._warmup()
        except ValueError as e:
            if "threading layer" not in str(e).lower():
                raise
            raise SystemExit("Numba found no thread-safe threading layer (OpenMP or TBB), which the server "
                             "needs because it runs searches in parallel from several threads. Install one, "
                             "for example:  pip install tbb") from None

    def _warmup(self):
        t = time.time()
        log("search kernels: compiling (or loading them from numba's cache)")
        ip = np.array([0, 1, 1], np.int64)
        ix = np.array([1], np.int64)
        w = np.array([1.0])
        prog = np.zeros(2, np.int64)
        one = np.array([0], np.int64)
        d, o, pr = np.full(2, np.inf), np.full(2, -1, np.int64), np.full(2, -1, np.int64)
        boundary_seeds(ip, ix, one, w, d, o, np.zeros(2, np.bool_))
        dijkstra_dial(ip, ix, one, w, np.ones(1, np.int64), np.full(2, np.inf), np.full(2, BIG_KEY), o.copy(), pr.copy(),
                      one, np.array([0.0]), one, np.array([-1], np.int64), prog)
        quantize_wh(w)
        propagate_tree(one, pr, one, w, np.zeros(2))
        trip_search_seeds(ip, ix, w, one, np.array([10.0]), 1.0, 50.0, np.full(2, -np.inf), np.zeros(2), prog)
        local_search(ip, ix, w, 0, np.zeros(2, np.bool_), 10.0)
        search_to_source(ip, ix, w, 0, np.zeros(2), np.inf)
        route_search(ip, ix, w, 0, 1, 10.0, 1.0, 50.0, np.full(2, -np.inf), np.zeros(2), np.zeros(2), 6, 100)
        color_codes(np.zeros(2), np.zeros(1, np.int64), np.ones(1, np.int64), np.ones(1))
        score_map(np.zeros(2), np.zeros(2), 1.0, 0.1, 1.0)
        score_trip(np.zeros(2), np.zeros(2), 1.0, np.zeros(2), 0.1, 1.0, np.zeros(2, np.int32), 0)
        edge_energy(w, w, w, w, np.zeros(1, np.bool_), np.zeros(1, np.int64), np.zeros(1), math.nan,
                    280.0, 1600.0, 1.0, 100.0, False)
        K, E = self.core.K, len(self.f_indices)
        tot, pre = self.core.chain_weights(np.ones(E))
        self.core.expand(self.N, np.ones(E), pre, tot, np.zeros(K), np.zeros(K), np.zeros(K), 0.0, np.zeros(K))
        log(f"search kernels ready ({time.time() - t:.1f}s)")

    # ------------------------------------------------------------------ scenario pieces

    def _temp_grid(self, weather):
        """(temperature grid for the month, or the manual temperature in deg C / NaN)."""
        if weather["mode"] == "manual":
            return self.temps[0], (weather["manual_f"] - 32) * 5 / 9
        return self.temps[weather["month"] - 1 + (12 if weather["mode"] == "cold" else 0)], math.nan

    def temperature_c(self, weather, cells):
        """Temperature (deg C) at the given PRISM grid cells for this scenario's weather setting."""
        grid, manual = self._temp_grid(weather)
        return np.full(len(cells), manual) if weather["mode"] == "manual" else grid[cells]

    def edge_kwh(self, sc, idx=None):
        """kWh to drive each directed edge (or the subset idx)."""
        veh, trip = sc["vehicle"], sc["trip"]
        sel = (lambda a: a) if idx is None else (lambda a: a[idx])
        tgrid, manual = self._temp_grid(sc["weather"])
        payload = trip["payload_kg"]
        mass = veh["mass_kg"]
        return edge_energy(sel(self.miles), sel(self.up), sel(self.dn), sel(self.mph), sel(self.unpaved),
                           sel(self.cell), tgrid, manual, veh["whpm_hwy"], mass + payload,
                           1 + 0.5 * payload / mass, trip["speed_pct"], veh["heat_pump"])

    def active_stations(self, sc):
        """Chargers that count for this car and charger settings (cached for the last settings)."""
        k = json.dumps([sc["vehicle"], sc["chargers"], sc["trip"]["reserve_pct"], sc["trip"]["charge_to_pct"]],
                       sort_keys=True)
        if getattr(self, "_act_key", None) == k:
            return self._act_val
        self._act_val = self._active_stations(sc)
        self._act_key = k
        return self._act_val

    def _active_stations(self, sc):
        """[(station index, level, battery kWh when leaving it)] for every charger that counts."""
        veh, ch, trip = sc["vehicle"], sc["chargers"], sc["trip"]
        usable = veh["usable_kwh"]
        reserve = usable * trip["reserve_pct"] / 100
        dc_full = usable * trip["charge_to_pct"] / 100
        conn = veh["dc"]
        sc_ok = veh["supercharger"]
        ac_kw = veh["ac_kw"]
        l2h, l1h = ch["l2_hours"], ch["l1_hours"]
        min_dc, min_l2 = ch["min_ports_dc"], ch["min_ports_l2"]
        excluded = set(ch["exclude"])   # chargers the user switched off on the map
        # by power: any charger rated min_kw or more counts, whatever its level (unknown ratings are
        # taken as UNKNOWN_KW); by level: the DC / L2 / L1 switches decide
        by_kw, min_kw = ch["by"] == "power", ch["min_kw"]
        use_dc = (lambda s: (s["kw"].get("dc") or UNKNOWN_KW["dc"]) >= min_kw) if by_kw else (lambda s: ch["dc"])
        use_l2 = (lambda s: (s["kw"].get("l2") or UNKNOWN_KW["l2"]) >= min_kw) if by_kw else (lambda s: ch["l2"])
        use_l1 = UNKNOWN_KW["l1"] >= min_kw if by_kw else ch["l1"]
        out = []
        for i, s in enumerate(self.stations):
            if i in excluded:
                continue
            if s["node"] < 0 or not (s["status"] == "E" or (s["status"] == "T" and ch["temp_closed"])):
                continue
            if s["access"] != "public" and not ch["restricted"]:
                continue
            if s["kind"] == "rv" and not ch["rv"]:
                continue
            p = s["ports"]
            dc = 0
            if conn in ("CCS", "NACS"):
                dc += p["dc_ccs"]
                if conn == "NACS" or sc_ok:
                    dc += p["dc_nacs"]
            elif conn == "CHAdeMO":
                dc += p["dc_chademo"]
            l2 = p["l2_j1772"] + p["l2_nema"] + (p["l2_nacs"] if (conn == "NACS" or sc_ok) else 0)
            if dc >= min_dc and use_dc(s):
                out.append((i, "dc", dc_full))
            elif l2 >= min_l2 and use_l2(s):
                kw = min(s["kw"].get("l2") or UNKNOWN_KW["l2"], ac_kw) * 0.9
                b = usable if l2h >= 24 else min(usable, reserve + kw * l2h)
                out.append((i, "rv" if s["kind"] == "rv" else "l2", b))
            elif use_l1 and p["l1"] > 0:
                b = min(usable, reserve + 1.2 * l1h)
                out.append((i, "l1", b))
        return out

    def snap_start(self, lon, lat):
        """Nearest start-point candidate node to lon/lat, and the distance to it in meters: on a road other
        than a motorway, unless none is within SNAP_ANY_M and a motorway is nearer (the highways-only build
        has few other roads, so a click on a rural interstate would jump to the next exit's crossroad)."""
        xy = [lon * math.cos(math.radians(lat)) * 111320, lat * 110574]
        d, i = self.snap_tree.query(xy)
        if d > SNAP_ANY_M:
            tree, nodes = self.snap_any
            d2, i2 = tree.query(xy)
            if d2 < d:
                return int(nodes[i2]), float(d2)
        return int(self.snap_nodes[i]), float(d)

    def node_road(self, node):
        """Name of a road touching the node ("" if unnamed)."""
        hit = np.nonzero(self.r_u == node)[0]
        if not len(hit):
            hit = np.nonzero(self.r_v == node)[0]
        return self.way_name(int(self.r_way[hit[0]])) if len(hit) else ""

    @staticmethod
    def _parallel(job, fns):
        """Run numba (GIL-free) searches in threads; re-raise errors; honor cancel."""
        out, errs = [None] * len(fns), []

        def run(k, fn):
            try:
                out[k] = fn()
            except Exception as e:  # pragma: no cover
                errs.append(e)
        th = [threading.Thread(target=run, args=(k, fn)) for k, fn in enumerate(fns)]
        for t in th:
            t.start()
        for t in th:
            t.join()
        if errs:
            raise errs[0]
        job.check()
        return out

    # ------------------------------------------------------------------ caches

    @staticmethod
    def weights_key(sc):
        """Cache key for the per-road energies: only the settings that change them."""
        veh, trip, wx = sc["vehicle"], sc["trip"], sc["weather"]
        return json.dumps([veh["whpm_hwy"], veh["mass_kg"], veh["heat_pump"], trip["speed_pct"], trip["payload_kg"],
                           wx["mode"], wx.get("manual_f", wx.get("month"))])

    def get_weights(self, sc, job):
        """Edge energies for this car/temperature (full graph + core), cached for the last few."""
        k = self.weights_key(sc)
        W = self.wcache.get(k)
        if W is not None:
            self.wcache.move_to_end(k)
            return W, False
        job.set_stage("Energy for every road (speed, climb, temperature)", 3, 7)
        w = self.edge_kwh(sc)
        totals, prefix = self.core.chain_weights(w)
        W = LazyWeights(self.core, key=k, w=w, totals=totals, prefix=prefix, states={})
        self.wcache[k] = W
        while len(self.wcache) > 3:
            self.wcache.popitem(last=False)
        return W, True

    # ------------------------------------------------------------------ core searches (fallback while the CCH loads)

    def _graph(self, kind, W):
        """(search CSR + weights, its transpose, tail node of each core edge) for one search direction."""
        c = self.core
        if kind == "fwd":   # search direction: chargers -> everywhere (distance TO each node)
            return (c.f_indptr, c.f_indices, c.f_eid, W["fw"], W["fq"]), (c.r_indptr, c.r_indices, c.r_eid, W["rw"]), c.cu_core
        return (c.r_indptr, c.r_indices, c.r_eid, W["rw"], W["rq"]), (c.f_indptr, c.f_indices, c.f_eid, W["fw"]), c.cv_core

    def _full_search(self, kind, W, src, off, prog):
        """Multi-source search from scratch on the core graph (Dial's bucket queue)."""
        K = self.core.K
        st = dict(dist=np.full(K, np.inf), key=np.full(K, BIG_KEY), origin=np.full(K, -1, np.int64),
                  pred=np.full(K, -1, np.int64), src=src, off=off, order=None)
        (ip, ix, eid, wp, wq), _, _ = self._graph(kind, W)
        dijkstra_dial(ip, ix, eid, wp, wq, st["dist"], st["key"], st["origin"], st["pred"], src, off, src,
                      np.full(len(src), -1, np.int64), prog)
        return st, "full"

    def _update_search(self, kind, W, src, off, prog):
        """Bring W's saved search up to date with a new source set, redoing only what changed."""
        st = W["states"].get(kind)
        if st is None:
            return self._full_search(kind, W, src, off, prog)
        if len(st["src"]) == len(src) and np.array_equal(st["src"], src) and np.allclose(st["off"], off):
            return st, "reused"
        K = self.core.K
        old = np.full(K, np.inf)
        old[st["src"]] = st["off"]
        new = np.full(K, np.inf)
        new[src] = off
        worse = np.nonzero(new > old + 1e-12)[0]          # removed or lower budget
        better = np.nonzero(new < old - 1e-12)[0]         # added or higher budget
        if len(worse) > 0.3 * max(len(src), 1):
            return self._full_search(kind, W, src, off, prog)
        st = dict(dist=st["dist"].copy(), key=st["key"].copy(), origin=st["origin"].copy(), pred=st["pred"].copy(),
                  src=src, off=off, order=None)
        (ip, ix, eid, wp, wq), (tip, tix, teid, twp), _ = self._graph(kind, W)
        if len(worse):
            wmask = np.zeros(K, bool)
            wmask[worse] = True
            inval = wmask[np.maximum(st["origin"], 0)] & (st["origin"] >= 0)
            st["dist"][inval] = np.inf
            st["key"][inval] = BIG_KEY
            st["origin"][inval] = -1
            st["pred"][inval] = -1
            bn, bd, bo, bp = boundary_seeds(tip, tix, teid, twp, st["dist"], st["origin"], inval)
            inside = np.nonzero(inval & np.isfinite(new))[0]      # sources inside the cleared area
            sn = np.concatenate([better, bn, inside])
            sd = np.concatenate([new[better], bd, new[inside]])
            so = np.concatenate([better, bo, inside])
            sp = np.concatenate([np.full(len(better), -1, np.int64), bp, np.full(len(inside), -1, np.int64)])
        else:
            sn, sd, so, sp = better, new[better], better, np.full(len(better), -1, np.int64)
        dijkstra_dial(ip, ix, eid, wp, wq, st["dist"], st["key"], st["origin"], st["pred"], sn.astype(np.int64), sd,
                      so.astype(np.int64), sp.astype(np.int64), prog)
        return st, f"incremental ({len(better)} added/better, {len(worse)} removed/worse)"

    def prepare_previews(self):
        """Sort the newest saved searches by distance now, so the next car/temperature preview is instant."""
        if self.cch is not None:
            return
        with self.compute_lock:
            for W in list(self.wcache.values()):
                for st in list(W["states"].values()):
                    if st.get("order") is None:
                        fin = np.isfinite(st["dist"])
                        o = np.argsort(st["dist"], kind="stable")
                        st["order"] = o[: int(fin.sum())]

    def _preview(self, kind, W, src, off):
        """Instant estimate after a car/temperature change: re-add energies along the routes saved for
        the previous car. Paths are real, so this can only be slightly pessimistic."""
        for k in reversed(list(self.wcache)):
            if k == W["key"]:
                continue
            st = self.wcache[k]["states"].get(kind)
            if st is None or len(st["src"]) != len(src) or not np.array_equal(st["src"], src):
                continue
            if st["order"] is None:
                fin = np.isfinite(st["dist"])
                o = np.argsort(st["dist"], kind="stable")
                st["order"] = o[: int(fin.sum())]
            root = np.full(self.core.K, np.inf)
            root[src] = off
            _, _, tail = self._graph(kind, W)
            return propagate_tree(st["order"], st["pred"], tail, W["totals"], root)
        return None

    # ------------------------------------------------------------------ compute

    def compute(self, job):
        """Score every road piece for the job's (validated) scenario. Returns (meta dict, uint8 codes)."""
        t0 = time.time()
        sc = job.sc
        veh, trip = sc["vehicle"], sc["trip"]
        usable = veh["usable_kwh"]
        reserve = usable * trip["reserve_pct"] / 100
        N, c = self.N, self.core
        ckey = json.dumps(sc, sort_keys=True)
        hit = self.rcache.get(ckey)
        if hit is not None:
            self.rcache.move_to_end(ckey)
            with self.state_lock:
                self.last = hit[2]
            job.set_stage("Reusing a recent result", 99, 1)
            return hit[0], hit[1]

        job.set_stage("Matching chargers to your car", 0, 3)
        act = self.active_stations(sc)
        if not act:
            raise ScenarioError("No chargers match these settings")
        best = {}
        for i, lvl, b in act:
            n = int(self.st_node[i])
            if b > best.get(n, (-1, -1))[0]:
                best[n] = (b, i)
        src_full = np.array(sorted(best), np.int64)
        budget = np.array([best[n][0] for n in src_full])
        smax = budget.max()
        src = c.core_of[src_full]                     # chargers are always core nodes
        if not (src >= 0).all():
            raise RuntimeError("a charger is not on the core graph; rebuild the cache")
        node_station = {int(n): best[n][1] for n in src_full}
        job.check()

        W, new_w = self.get_weights(sc, job)
        job.check()
        start = sc["start"]
        mode = "trip" if start else "map"
        p1, p2 = np.zeros(2, np.int64), np.zeros(2, np.int64)
        job.progs_arrays = (p1, p2)
        meta = {}
        notes = []

        cch = self.cch
        # ---- instant preview (map mode, new car/temperature; only needed without the CCH) ------
        if mode == "map" and new_w and cch is None:
            pin = self._preview("fwd", W, src, smax - budget)
            pout = self._preview("rev", W, src, np.zeros(len(src)))
            if pin is not None and pout is not None:
                job.set_stage("Preview ready - refining", 10, 2)
                d_in, d_out, _ = c.expand(N, W["w"], W["prefix"], W["totals"], pin, pout)
                code, miles = self._codes_map(d_in, d_out, smax, reserve, usable)
                job.preview = (dict(tier_miles=miles, preview=True, active=self._active_meta(act)), code)
                notes.append("preview")

        # ---- searches on the core graph ------------------------------------------------------
        if mode == "map" and cch is not None:
            metric = self.metric(W, job)
            job.check()
            job.set_stage("Searching from chargers and back to the nearest one", 20, 66)
            core_in, core_out = cch.query(metric, src, smax - budget, src, np.zeros(len(src)))
            notes.append("CCH")
            job.check()
            job.set_stage("Filling in every road", 86, 8)
            d_in, d_out, _ = c.expand(N, W["w"], W["prefix"], W["totals"], core_in, core_out)
            job.set_stage("Coloring roads", 94, 5)
            code, miles = self._codes_map(d_in, d_out, smax, reserve, usable)
            job.set_stage("Packaging the result", 99, 1)
            L = dict(mode="map", d_in=d_in, d_out=d_out, smax=smax)
        elif mode == "map":
            job.set_stage("Searching from chargers and back to the nearest one", 12, 72, (p1, p2), c.K)
            (st_in, how_in), (st_out, how_out) = self._parallel(job, [
                lambda: self._update_search("fwd", W, src, smax - budget, p1),
                lambda: self._update_search("rev", W, src, np.zeros(len(src)), p2)])
            W["states"]["fwd"], W["states"]["rev"] = st_in, st_out
            notes += [f"in: {how_in}", f"out: {how_out}"]
            job.set_stage("Filling in every road", 86, 8)
            d_in, d_out, _ = c.expand(N, W["w"], W["prefix"], W["totals"], st_in["dist"], st_out["dist"])
            job.set_stage("Coloring roads", 94, 5)
            code, miles = self._codes_map(d_in, d_out, smax, reserve, usable)
            job.set_stage("Packaging the result", 99, 1)
            L = dict(mode="map", d_in=d_in, d_out=d_out, smax=smax)
        else:
            s, snap_m = self.snap_start(start["lon"], start["lat"])
            s0 = usable * start["soc_pct"] / 100
            # a trip from a start doesn't charge on the way: no charger tops up the battery (the searches and
            # the route a click shows still support it: nodeB = DC top-up level, nodeA = AC kWh, nodeP = the
            # cost of a stop), so the colors are what's left at the nearest charger after each spot, driving
            # there on the battery you leave with
            nodeB = np.full(N, -np.inf)
            nodeA = np.zeros(N)
            nodeP = np.full(N, np.inf)

            def trip():
                loc = local_search(self.f_indptr, self.f_indices, W["w"], s, c.is_core, s0 - reserve)
                seeds = c.core_full[np.isfinite(loc[c.core_full])]
                arr_c, dep_c = trip_search_seeds(c.f_indptr, c.f_indices, W["fw"], c.core_of[seeds], s0 - loc[seeds],
                                                 reserve, usable, nodeB[c.core_full], nodeA[c.core_full], p1)
                return loc, arr_c, dep_c
            if cch is not None:
                metric = self.metric(W, job)
                job.set_stage("Searching from your start and to the nearest chargers", 18, 66,
                              (p1,), c.K)
                none = np.zeros(0, np.int64)
                (loc, arr_c, dep_c), (_, core_out) = self._parallel(job, [
                    trip, lambda: cch.query(metric, none, np.zeros(0), src, np.zeros(len(src)))])
                notes.append("out: CCH")
            else:
                job.set_stage("Searching from your start and to the nearest chargers", 12, 72,
                              (p1, p2), c.K)
                (loc, arr_c, dep_c), (st_out, how_out) = self._parallel(job, [
                    trip, lambda: self._update_search("rev", W, src, np.zeros(len(src)), p2)])
                W["states"]["rev"] = st_out
                core_out = st_out["dist"]
                notes.append(f"out: {how_out}")
            job.set_stage("Filling in every road", 86, 8)
            _, d_out, arr = c.expand(N, W["w"], W["prefix"], W["totals"], None, core_out, arr_c, reserve, dep_c)
            score = score_trip(arr, loc, s0, d_out, reserve, usable, self.comp, self.comp[s])
            pct = np.where(score > -1000, score, np.nan)
            code, miles = color_codes(score, self.r_u, self.r_v, self.r_len)
            miles = miles.round(1).tolist()
            L = dict(mode="trip", d_out=d_out, arr=arr, start=s, s0=s0, pct=pct, nodeB=nodeB, nodeA=nodeA,
                     nodeP=np.where(np.isfinite(nodeP), nodeP, 0.0))
            meta["start"] = dict(lon=float(self.node_lon[s]), lat=float(self.node_lat[s]),
                                 road=self.node_road(s) or "(unnamed road)", snap_m=round(snap_m))
        job.check()
        # explanations only need the per-edge energies (and the reverse-order copy they make once), so the
        # result keeps that small view rather than W: otherwise every cached result would keep its W's core
        # copies, CCH metric and saved searches (~2-3 GB) alive after W leaves the weights cache
        ew = W.setdefault("explain", {"w": W["w"]})
        L.update(sc=sc, W=ew, reserve=reserve, usable=usable, node_station=node_station,
                 act={a[0]: (a[1], a[2]) for a in act}, src_full=src_full, budget=budget)
        meta.update(tier_miles=miles, active=self._active_meta(act), ms=round((time.time() - t0) * 1000),
                    how="; ".join(notes))
        with self.state_lock:
            self.last = L
        job.set_stage("Done", 100, 0)
        log(f"job {job.id} done in {time.time() - t0:.2f}s: " + " | ".join(job.timing) + f"  ({meta['how']})")
        self.rcache[ckey] = (meta, code, L)
        while len(self.rcache) > 4:
            self.rcache.popitem(last=False)
        return meta, code

    @staticmethod
    def _active_meta(act):
        """Counted chargers for the browser: [[station index, level, kWh when leaving]]."""
        return [[int(a[0]), a[1], round(a[2], 1)] for a in act]

    def _codes_map(self, d_in, d_out, smax, reserve, usable):
        """Map mode: color code per road piece and road miles per legend tier."""
        code, miles = color_codes(score_map(d_in, d_out, smax, reserve, usable), self.r_u, self.r_v, self.r_len)
        return code, miles.round(1).tolist()

    # ------------------------------------------------------------------ explain one road piece

    @staticmethod
    def _walk(pred, start):
        """Follow predecessor links from start to a source (at most 500k steps)."""
        path = [int(start)]
        cur = start
        while pred[cur] >= 0 and len(path) < 500000:
            cur = pred[cur]
            path.append(int(cur))
        return path

    def _path_stats(self, path, sc):
        """Miles, climb, descent, kWh and average temperature along a node path (in driving order)."""
        if len(path) < 2:
            return dict(miles=0.0, climb_ft=0.0, descent_ft=0.0, kwh=0.0, avg_temp_f=0.0)
        a, b = np.array(path[:-1]), np.array(path[1:])
        idx = np.empty(len(a), np.int64)
        for k, (u, v) in enumerate(zip(a, b)):
            lo, hi = self.f_indptr[u], self.f_indptr[u + 1]
            idx[k] = lo + np.searchsorted(self.f_indices[lo:hi], v)
        T_c = self.temperature_c(sc["weather"], self.cell[idx])
        e = self.edge_kwh(sc, idx)
        return dict(miles=float(self.miles[idx].sum()), climb_ft=float(self.up[idx].sum() * 3.281),
                    descent_ft=float(self.dn[idx].sum() * 3.281), kwh=float(e.sum()),
                    avg_temp_f=float(np.average(T_c, weights=self.miles[idx] + 1e-9) * 9 / 5 + 32))

    def _coords(self, path):
        """[[lon, lat], ...] for a node path."""
        return [[float(self.node_lon[p]), float(self.node_lat[p])] for p in path]

    def _trip_route(self, L, node):
        """Practical route start -> node: least driving energy, charging only when needed."""
        li, lc, le, lp, ln, lch = route_search(
            self.f_indptr, self.f_indices, L["W"]["w"], L["start"], node, L["s0"], L["reserve"], L["usable"],
            L["nodeB"], L["nodeA"], L["nodeP"], 6, ROUTE_LABELS)
        if li < 0:
            return None
        chain = []
        while li >= 0:
            chain.append(int(li))
            li = lp[li]
        chain.reverse()
        usable = L["usable"]
        legs, stops = [], []
        path = [int(ln[chain[0]])]
        leave = float(le[chain[0]])
        for lab in chain[1:]:
            nd = int(ln[lab])
            if lch[lab]:  # charged here
                if len(path) > 1:
                    legs.append((path, leave))
                st = L["node_station"].get(nd)
                stops.append(dict(station=st, level=L["act"][st][0] if st is not None else None,
                                  arrive_pct=round(float(le[lp[lab]]) / usable * 100, 1),
                                  leave_pct=round(float(le[lab]) / usable * 100, 1),
                                  at_start=len(legs) == 0 and len(path) == 1))
                path, leave = [nd], float(le[lab])
            else:
                path.append(nd)
        if len(path) > 1:
            legs.append((path, leave))
        sc = L["sc"]
        out = [dict(coords=self._coords(pth), leave_pct=round(lv / usable * 100, 1), **self._path_stats(pth, sc))
               for pth, lv in legs]
        return dict(legs=out, stops=stops, miles=sum(x["miles"] for x in out), kwh=sum(x["kwh"] for x in out),
                    arrive_pct=round(float(le[chain[-1]]) / usable * 100, 1),
                    start_pct=round(L["s0"] / usable * 100, 1))

    def explain(self, edge):
        """Details for road piece `edge` in the last finished scenario: margin, routes in and out."""
        if not 0 <= edge < len(self.r_u):
            raise ScenarioError("unknown road piece")
        with self.state_lock:
            L = self.last
        if L is None:
            raise ScenarioError("No scenario computed yet")
        with self.explain_lock:
            return self._explain(L, edge)

    def _explain(self, L, edge):
        u, v = int(self.r_u[edge]), int(self.r_v[edge])
        if L["mode"] == "map" and "pct" not in L:
            L["arrive"] = L["smax"] - L["d_in"] - L["reserve"]
            L["pct"] = (L["arrive"] - L["d_out"]) / L["usable"] * 100
        pct = L["pct"]
        pu = pct[u] if np.isfinite(pct[u]) else 1e9
        pv = pct[v] if np.isfinite(pct[v]) else 1e9
        node = u if pu <= pv else v
        sc, usable, W = L["sc"], L["usable"], L["W"]
        if "wr" not in W:
            W["wr"] = W["w"][self.rperm]
        way = int(self.r_way[edge])
        T_c = float(self.temperature_c(sc["weather"], np.array([self.node_cell[node]]))[0])
        res = dict(
            mode=L["mode"], road=self.way_name(way) or "(unnamed road)", lon=float(self.node_lon[node]),
            lat=float(self.node_lat[node]), elev_ft=round(float(self.node_elev[node]) * 3.281),
            temp_f=round(T_c * 9 / 5 + 32), usable_kwh=usable, reserve_kwh=L["reserve"],
        )
        if L["mode"] == "map" and np.isfinite(L["d_in"][node]):
            # search backwards from the spot for the charger with the best (offset + distance)
            off = np.full(self.N, np.inf)
            off[L["src_full"]] = L["smax"] - L["budget"]
            best, _, pred = search_to_source(self.r_indptr, self.r_indices, W["wr"], node, off, np.inf)
            path = self._walk(pred, best)                      # charger ... spot, in driving order
            st = L["node_station"].get(int(best))
            res["inbound"] = dict(station=st, level=L["act"][st][0], start_kwh=round(L["act"][st][1], 1),
                                  arrive_kwh=round(float(L["smax"] - L["d_in"][node]), 1),
                                  coords=self._coords(path), **self._path_stats(path, sc))
            res["arrive_pct"] = round(float((L["arrive"][node] + L["reserve"]) / usable * 100), 1)
        if L["mode"] == "trip" and np.isfinite(L["arr"][node]):
            res["arrive_pct"] = round(float(L["arr"][node] / usable * 100), 1)
            res["trip"] = self._trip_route(L, node)
        if np.isfinite(L["d_out"][node]):
            off = np.full(self.N, np.inf)
            off[L["src_full"]] = 0.0
            best, _, pred = search_to_source(self.f_indptr, self.f_indices, W["w"], node, off, np.inf)
            fwd = self._walk(pred, best)[::-1]                 # spot ... charger
            st = L["node_station"].get(int(best))
            res["outbound"] = dict(station=st, level=L["act"][st][0] if st is not None else None,
                                   coords=self._coords(fwd), **self._path_stats(fwd, sc))
        if np.isfinite(pct[node]):
            res["margin_pct"] = round(float(pct[node]), 1)
        return res
