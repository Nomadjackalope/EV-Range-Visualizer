"""Core graph: the routing graph with dead-end branches pruned and pass-through chains contracted.

Searches run on the core (~1/3 of the nodes); values for removed nodes are filled in exactly
afterwards, because every route into a pruned branch goes through its attachment point and every
route through a chain node runs along the chain.

  build_core(...)          -> Core (cached as core.npz in the local graph cache)
  Core.chain_weights(w)    -> per-core-edge energy from full-edge energies
  Core.expand(...)         -> full-graph values from core values
"""
import time
from pathlib import Path

import numpy as np
from numba import njit, prange

from .checks import csr, within


# ----------------------------------------------------------------------------- kernels

@njit(cache=True)
def _prune(ip, nbr, prot):
    """Iteratively remove unprotected nodes of degree <= 1 (dead-end branches).
    Returns removed mask, parent (the node it hung from; -1 if its whole component vanished) and
    the removal order."""
    N = ip.shape[0] - 1
    deg = np.empty(N, np.int64)
    for i in range(N):
        deg[i] = ip[i + 1] - ip[i]
    removed = np.zeros(N, np.bool_)
    parent = np.full(N, -1, np.int64)
    order = np.empty(N, np.int64)
    n_order = 0
    stack = np.empty(N, np.int64)
    top = 0
    for i in range(N):
        if deg[i] <= 1 and not prot[i]:
            stack[top] = i
            top += 1
    while top > 0:
        top -= 1
        x = stack[top]
        if removed[x]:
            continue
        removed[x] = True
        order[n_order] = x
        n_order += 1
        for j in range(ip[x], ip[x + 1]):
            y = nbr[j]
            if not removed[y]:
                parent[x] = y
                deg[y] -= 1
                if deg[y] <= 1 and not prot[y]:
                    stack[top] = y
                    top += 1
    return removed, parent, order[:n_order], deg


@njit(cache=True)
def _walk_chains(indptr, indices, is_core, removed):
    """From every core node, follow each out-edge through non-core nodes to the next core node.
    Returns core edge tails/heads (full ids), chain_ptr and chain_edges (full edge positions)."""
    N = indptr.shape[0] - 1
    E = indices.shape[0]
    cu = np.empty(E, np.int64)
    cv = np.empty(E, np.int64)
    cptr = np.empty(E + 1, np.int64)
    cedges = np.empty(E, np.int64)
    visited = np.zeros(N, np.bool_)
    nc = 0
    ne = 0
    cptr[0] = 0
    for u in range(N):
        if not is_core[u]:
            continue
        for j in range(indptr[u], indptr[u + 1]):
            v = indices[j]
            if removed[v]:
                continue
            start_ne = ne
            cedges[ne] = j
            ne += 1
            prev = u
            cur = v
            ok = True
            steps = 0
            while not is_core[cur]:
                visited[cur] = True
                nxt = -1
                for k in range(indptr[cur], indptr[cur + 1]):
                    h = indices[k]
                    if h != prev and not removed[h]:
                        nxt = k
                        break
                if nxt < 0:          # dead end in this direction (one-way into a chain)
                    ok = False
                    break
                cedges[ne] = nxt
                ne += 1
                prev = cur
                cur = indices[nxt]
                steps += 1
                if steps > N:
                    ok = False
                    break
            if not ok:
                ne = start_ne
                continue
            cu[nc] = u
            cv[nc] = cur
            nc += 1
            cptr[nc] = ne
    return cu[:nc], cv[:nc], cptr[:nc + 1], cedges[:ne], visited


@njit(cache=True)
def _expand_trees(order, parent, pe_down, pe_up, w, d_in, d_out, arr, reserve):
    """Fill pruned nodes from their parent, root-first (reverse removal order)."""
    for k in range(order.shape[0] - 1, -1, -1):
        x = order[k]
        p = parent[x]
        if p < 0:
            continue
        if pe_down[x] >= 0:
            d_in[x] = d_in[p] + w[pe_down[x]]
            a = arr[p] - w[pe_down[x]]
            arr[x] = a if a >= reserve else -np.inf
        if pe_up[x] >= 0:
            d_out[x] = w[pe_up[x]] + d_out[p]


@njit(cache=True, parallel=True)
def _expand_chains(occ_node, occ_chain, occ_pos, occ_first, occ_second, cu_core, cv_core, prefix, totals,
                   core_in, core_out, core_dep, d_in, d_out, arr, reserve, do_in, do_out, do_arr):
    """Chain (pass-through) nodes: best of entering the chain from either end."""
    for i in prange(occ_first.shape[0]):
        a = occ_first[i]
        b = occ_second[i]
        x = occ_node[a]
        ca, pa = occ_chain[a], prefix[occ_pos[a]]
        if b >= 0:
            cb, pb = occ_chain[b], prefix[occ_pos[b]]
        if do_in:
            v = core_in[cu_core[ca]] + pa
            if b >= 0:
                v = min(v, core_in[cu_core[cb]] + pb)
            d_in[x] = v
        if do_out:
            v = (totals[ca] - pa) + core_out[cv_core[ca]]
            if b >= 0:
                v = min(v, (totals[cb] - pb) + core_out[cv_core[cb]])
            d_out[x] = v
        if do_arr:
            v = core_dep[cu_core[ca]] - pa
            if b >= 0:
                v = max(v, core_dep[cu_core[cb]] - pb)
            arr[x] = v if v >= reserve else -np.inf


@njit(cache=True, parallel=True)
def score_map(d_in, d_out, smax, reserve, usable):
    """Per node: margin % above reserve after charger -> here -> nearest charger; -1000 can't reach,
    -2000 no route."""
    n = d_in.shape[0]
    out = np.empty(n)
    for i in prange(n):
        if not (d_in[i] < np.inf and d_out[i] < np.inf):
            out[i] = -2000.0
        else:
            arrive = smax - d_in[i] - reserve
            out[i] = -1000.0 if arrive < 0 else (arrive - d_out[i]) / usable * 100.0
    return out


@njit(cache=True, parallel=True)
def _chain_weights(w, cedges, cptr):
    """Per chain: running energy at each position (from the chain start) and the chain total."""
    C = cptr.shape[0] - 1
    prefix = np.empty(cedges.shape[0])
    totals = np.empty(C)
    for c in prange(C):
        acc = 0.0
        for p in range(cptr[c], cptr[c + 1]):
            acc += w[cedges[p]]
            prefix[p] = acc
        totals[c] = max(acc, 1e-9)
    return totals, prefix


@njit(cache=True, parallel=True)
def score_trip(arr, loc, s0, d_out, reserve, usable, comp, start_comp):
    """Trip mode, per node: best battery here (core search or straight from the start), minus the
    energy to reach the nearest charger, as % above reserve. Updates arr in place."""
    n = arr.shape[0]
    out = np.empty(n)
    for i in prange(n):
        a = arr[i]
        la = s0 - loc[i]
        if la >= reserve and la > a:
            a = la
            arr[i] = a
        if a > -np.inf:
            m = (a - reserve - d_out[i]) if d_out[i] < np.inf else -usable
            out[i] = m / usable * 100.0
        else:
            out[i] = -1000.0 if comp[i] == start_comp else -2000.0
    return out


# ----------------------------------------------------------------------------- core

class Core:
    FIELDS = ("is_core", "core_of", "core_full", "cu", "cv", "cptr", "cedges", "occ_node", "occ_chain",
              "occ_pos", "occ_first", "occ_second", "order", "parent", "pe_down", "pe_up",
              "f_indptr", "f_indices", "f_eid", "r_indptr", "r_indices", "r_eid")

    def __init__(self, **kw):
        for k in self.FIELDS:
            setattr(self, k, kw[k])
        self.K = len(self.core_full)
        self.C = len(self.cu)
        self.chain_start = self.cptr[:-1]
        self.chain_of_pos = np.repeat(np.arange(self.C), np.diff(self.cptr))
        self.cu_core = self.core_of[self.cu]
        self.cv_core = self.core_of[self.cv]

    def valid(self, N, E):
        """Structural checks for a Core loaded from disk (N graph nodes, E directed edges). The kernels
        index with these arrays unchecked, so a corrupt cache file must not get through."""
        K, C = self.K, self.C
        n_occ, n_first = len(self.occ_node), len(self.occ_first)
        try:
            return bool(
                # node tables
                self.is_core.dtype == np.bool_ and len(self.is_core) == N
                and within(self.core_of, -1, K) and len(self.core_of) == N and within(self.core_full, 0, N)
                and np.array_equal(self.core_of[self.core_full], np.arange(K))
                # chains: core edge c runs from cu[c] to cv[c] along cedges[cptr[c]:cptr[c + 1]]
                and within(self.cu, 0, N) and within(self.cv, 0, N) and len(self.cv) == C
                and np.all(self.core_of[self.cu] >= 0) and np.all(self.core_of[self.cv] >= 0)
                and csr(self.cptr, C, len(self.cedges)) and within(self.cedges, 0, E)
                # chain nodes: occ_* are parallel arrays, occ_first / occ_second point into them
                and within(self.occ_node, 0, N) and within(self.occ_chain, 0, C)
                and within(self.occ_pos, 0, len(self.cedges))
                and len(self.occ_chain) == n_occ and len(self.occ_pos) == n_occ
                and within(self.occ_first, 0, n_occ) and within(self.occ_second, -1, n_occ)
                and len(self.occ_second) == n_first
                # pruned trees
                and within(self.order, 0, N) and within(self.parent, -1, N) and len(self.parent) == N
                and within(self.pe_down, -1, E) and len(self.pe_down) == N
                and within(self.pe_up, -1, E) and len(self.pe_up) == N
                # core CSR in both directions: neighbor and core-edge id per entry
                and csr(self.f_indptr, K, C) and within(self.f_indices, 0, K) and within(self.f_eid, 0, C)
                and len(self.f_indices) == C and len(self.f_eid) == C
                and csr(self.r_indptr, K, C) and within(self.r_indices, 0, K) and within(self.r_eid, 0, C)
                and len(self.r_indices) == C and len(self.r_eid) == C)
        except (IndexError, ValueError, TypeError):
            return False

    # per-scenario -------------------------------------------------------------

    def chain_weights(self, w):
        """Core edge energies (sum along each chain) + energy from the chain start to the end of each
        chain position."""
        return _chain_weights(w, self.cedges, self.cptr)

    def expand(self, N, w, prefix, totals, core_in=None, core_out=None, core_arr=None, reserve=0.0, core_dep=None):
        """Full-graph values from core values. core_in/core_out are min-type (distances), core_arr is
        max-type (battery on arrival); core_dep is the battery when leaving (after any charging), used
        to fill the nodes beyond. Any may be None."""
        d_in = np.full(N, np.inf)
        d_out = np.full(N, np.inf)
        arr = np.full(N, -np.inf)
        cf = self.core_full
        if core_in is not None:
            d_in[cf] = core_in
        if core_out is not None:
            d_out[cf] = core_out
        if core_arr is not None:
            if core_dep is None:
                core_dep = core_arr
            arr[cf] = core_dep
        z = np.zeros(1)
        _expand_chains(self.occ_node, self.occ_chain, self.occ_pos, self.occ_first, self.occ_second,
                       self.cu_core, self.cv_core, prefix, totals,
                       core_in if core_in is not None else z, core_out if core_out is not None else z,
                       core_dep if core_arr is not None else z, d_in, d_out, arr, reserve,
                       core_in is not None, core_out is not None, core_arr is not None)
        _expand_trees(self.order, self.parent, self.pe_down, self.pe_up, w, d_in, d_out, arr, reserve)
        if core_arr is not None:
            arr[cf] = core_arr
        return d_in, d_out, arr


def _csr(tails, heads, K):
    o = np.lexsort((heads, tails))
    ip = np.searchsorted(tails[o], np.arange(K + 1)).astype(np.int64)
    return ip, heads[o].astype(np.int64), o.astype(np.int64)


def build_core(N, f_indptr, f_indices, protected, cache_path=None, graph_mtime=None):
    """Prune dead ends, contract pass-through chains, and return the Core (loaded from cache_path when
    it matches this graph build and passes its structure checks)."""
    if cache_path and Path(cache_path).exists():
        try:
            with np.load(cache_path, allow_pickle=False) as z:
                if graph_mtime is None or float(z["graph_mtime"]) == graph_mtime:
                    core = Core(**{k: z[k] for k in Core.FIELDS})
                    if core.valid(N, len(f_indices)):
                        return core
                    print("core graph cache failed its checks; rebuilding it", flush=True)
        except (OSError, KeyError, ValueError, IndexError, TypeError):   # Core() itself indexes with the arrays
            print("core graph cache unreadable; rebuilding it", flush=True)
    t = time.time()
    du = np.repeat(np.arange(N), np.diff(f_indptr))
    dv = f_indices
    # undirected neighbor lists
    a, b = np.minimum(du, dv), np.maximum(du, dv)
    key = np.unique(a * N + b)
    ua, ub = key // N, key % N
    src = np.concatenate([ua, ub])
    dst = np.concatenate([ub, ua])
    o = np.argsort(src, kind="stable")
    src, dst = src[o], dst[o]
    uip = np.searchsorted(src, np.arange(N + 1)).astype(np.int64)
    removed, parent, order, deg = _prune(uip, dst, protected)

    # contractible: kept, unprotected, exactly two kept neighbors, and a through-pattern of edges
    keep_e = ~removed[du] & ~removed[dv]
    indeg = np.bincount(dv[keep_e], minlength=N)
    outdeg = np.bincount(du[keep_e], minlength=N)
    contract = ~removed & ~protected & (deg == 2) & (((indeg == 2) & (outdeg == 2)) | ((indeg == 1) & (outdeg == 1)))
    is_core = ~removed & ~contract
    for _ in range(3):
        cu, cv, cptr, cedges, visited = _walk_chains(f_indptr, f_indices, is_core, removed)
        stray = contract & ~visited & ~is_core
        if not stray.any():
            break
        is_core |= stray        # rings / odd one-way patterns never reached from a core node
    core_full = np.nonzero(is_core)[0]
    core_of = np.full(N, -1, np.int64)
    core_of[core_full] = np.arange(len(core_full))
    C = len(cu)

    # interior occurrences: chain position p (not the last of its chain) ends at an interior node
    chain_of_pos = np.repeat(np.arange(C), np.diff(cptr))
    last_pos = np.zeros(len(cedges), bool)
    last_pos[cptr[1:] - 1] = True
    occ_pos = np.nonzero(~last_pos)[0]
    occ_chain = chain_of_pos[occ_pos]
    occ_node = f_indices[cedges[occ_pos]]
    so = np.argsort(occ_node, kind="stable")
    occ_pos, occ_chain, occ_node = occ_pos[so], occ_chain[so], occ_node[so]
    un, first, cnt = np.unique(occ_node, return_index=True, return_counts=True)
    occ_first = first
    occ_second = np.where(cnt >= 2, first + 1, -1)

    # pruned-tree edges to/from the parent
    pe_down = np.full(N, -1, np.int64)
    pe_up = np.full(N, -1, np.int64)
    pe_down[order] = _edge_ids(f_indptr, f_indices, parent[order], order)
    pe_up[order] = _edge_ids(f_indptr, f_indices, order, parent[order])

    # core CSR (forward + reverse), edges carry their core-edge id
    cuc, cvc = core_of[cu], core_of[cv]
    f_ip, f_ix, f_eid = _csr(cuc, cvc, len(core_full))
    r_ip, r_ix, r_eid = _csr(cvc, cuc, len(core_full))
    core = Core(is_core=is_core, core_of=core_of, core_full=core_full, cu=cu, cv=cv, cptr=cptr,
                cedges=cedges, occ_node=occ_node, occ_chain=occ_chain, occ_pos=occ_pos, occ_first=occ_first,
                occ_second=occ_second, order=order, parent=parent, pe_down=pe_down, pe_up=pe_up,
                f_indptr=f_ip, f_indices=f_ix, f_eid=f_eid, r_indptr=r_ip, r_indices=r_ix, r_eid=r_eid)
    print(f"core graph: {len(core_full):,} of {N:,} nodes ({len(core_full) / N:.0%}), {C:,} core edges, "
          f"{removed.sum():,} pruned, {len(un):,} chain nodes, built in {time.time() - t:.1f}s", flush=True)
    if cache_path:
        np.savez(cache_path, graph_mtime=graph_mtime or 0.0, **{k: getattr(core, k) for k in Core.FIELDS})
    return core


@njit(cache=True)
def _edge_ids(indptr, indices, u, v):
    """Position of edge u->v in the CSR, or -1."""
    out = np.full(u.shape[0], -1, np.int64)
    for i in range(u.shape[0]):
        if u[i] < 0 or v[i] < 0:
            continue
        lo, hi = indptr[u[i]], indptr[u[i] + 1]
        # indices are sorted within a row
        a, b = lo, hi
        while a < b:
            m = (a + b) >> 1
            if indices[m] < v[i]:
                a = m + 1
            else:
                b = m
        if a < hi and indices[a] == v[i]:
            out[i] = a
    return out
