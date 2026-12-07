"""Customizable contraction hierarchy (CCH) over the core graph.

Setup (once per road graph, cached next to the core graph):
  1. Nested-dissection node order by inertial flow: split the graph along a direction with a minimum
     vertex cut (max flow between the 25% of nodes at each end), recurse on both halves, and rank the
     separator nodes above them.
  2. Chordal fill: eliminate nodes in rank order; each node's higher-ranked neighbors become a clique.
     The result is the CCH arc set (every arc goes from a lower to a higher rank).
Per energy model (car / temperature):
  3. Customization: every arc gets the cheapest energy through lower-ranked nodes (lower triangles),
     processed by elimination-tree height in parallel.
Per scenario:
  4. Two linear sweeps (PHAST): an upward pass by height and a downward pass, giving exact distances from
     a set of sources with start offsets to every node, for both directions at once.
"""
import time
from pathlib import Path

import numpy as np
from numba import njit, prange

from .checks import index_array

LEAF = 8          # subgraphs this small keep their order
FRAC = 0.25       # source / sink share of nodes for each inertial-flow cut
BIG = 200_000     # subgraphs above this try their 4 cut directions in parallel


# ============================================================================ ordering

@njit(cache=True)
def _local_csr(nodes, sub_tag, tag, xadj, adj, loc):
    """Neighbor lists (local ids 0..n-1) of the subgraph induced by `nodes` (those tagged `tag`)."""
    n = len(nodes)
    for i in range(n):
        loc[nodes[i]] = i
    lx = np.zeros(n + 1, np.int64)
    for i in range(n):
        g = nodes[i]
        c = 0
        for k in range(xadj[g], xadj[g + 1]):
            if sub_tag[adj[k]] == tag:
                c += 1
        lx[i + 1] = lx[i] + c
    la = np.empty(lx[n], np.int32)
    for i in range(n):
        g = nodes[i]
        p = lx[i]
        for k in range(xadj[g], xadj[g + 1]):
            h = adj[k]
            if sub_tag[h] == tag:
                la[p] = loc[h]
                p += 1
    return lx, la


@njit(cache=True)
def _components(n, lx, la):
    """Connected components of a local subgraph by breadth-first search: (count, component per node)."""
    comp = np.full(n, -1, np.int32)
    q = np.empty(n, np.int32)
    nc = 0
    for s in range(n):
        if comp[s] >= 0:
            continue
        comp[s] = nc
        q[0] = s
        h, t = 0, 1
        while h < t:
            v = q[h]
            h += 1
            for k in range(lx[v], lx[v + 1]):
                u = la[k]
                if comp[u] < 0:
                    comp[u] = nc
                    q[t] = u
                    t += 1
        nc += 1
    return nc, comp


@njit(cache=True)
def _vertex_cut(n, lx, la, src, snk, limit):
    """Minimum vertex cut between node sets src and snk (Dinic on the split graph: in(v)=2v,
    out(v)=2v+1, unit capacity in->out). Returns (cut size, side) with side 0 = source side,
    1 = sink side, 2 = separator; cut size -1 if it exceeds limit."""
    S = 2 * n
    T = 2 * n + 1
    NN = 2 * n + 2
    INF = np.int32(1 << 30)
    first = np.zeros(NN + 1, np.int64)
    for v in range(n):
        first[2 * v + 1] += 1            # in -> out
        first[2 * v + 1 + 1] += 1        # (reverse at out)
        for k in range(lx[v], lx[v + 1]):
            first[2 * v + 1 + 1] += 1    # out(v) -> in(u)
            first[2 * la[k] + 1] += 1    # reverse at in(u)
        if src[v]:
            first[S + 1] += 1
            first[2 * v + 1] += 1
        if snk[v]:
            first[2 * v + 1 + 1] += 1
            first[T + 1] += 1
    for i in range(NN):
        first[i + 1] += first[i]
    M = first[NN]
    head = np.empty(M, np.int32)
    cap = np.empty(M, np.int32)
    rev = np.empty(M, np.int64)
    pos = first[:-1].copy()

    for v in range(n):
        # in -> out
        i = pos[2 * v]
        pos[2 * v] += 1
        j = pos[2 * v + 1]
        pos[2 * v + 1] += 1
        head[i] = 2 * v + 1
        cap[i] = 1
        rev[i] = j
        head[j] = 2 * v
        cap[j] = 0
        rev[j] = i
        for k in range(lx[v], lx[v + 1]):
            u = la[k]
            i = pos[2 * v + 1]
            pos[2 * v + 1] += 1
            j = pos[2 * u]
            pos[2 * u] += 1
            head[i] = 2 * u
            cap[i] = INF
            rev[i] = j
            head[j] = 2 * v + 1
            cap[j] = 0
            rev[j] = i
        if src[v]:
            i = pos[S]
            pos[S] += 1
            j = pos[2 * v]
            pos[2 * v] += 1
            head[i] = 2 * v
            cap[i] = INF
            rev[i] = j
            head[j] = S
            cap[j] = 0
            rev[j] = i
        if snk[v]:
            i = pos[2 * v + 1]
            pos[2 * v + 1] += 1
            j = pos[T]
            pos[T] += 1
            head[i] = T
            cap[i] = INF
            rev[i] = j
            head[j] = 2 * v + 1
            cap[j] = 0
            rev[j] = i

    level = np.empty(NN, np.int32)
    it = np.empty(NN, np.int64)
    q = np.empty(NN, np.int32)
    path = np.empty(NN, np.int64)
    flow = 0
    while True:
        level[:] = -1
        level[S] = 0
        q[0] = S
        h, t = 0, 1
        while h < t:
            v = q[h]
            h += 1
            for a in range(first[v], first[v + 1]):
                if cap[a] > 0 and level[head[a]] < 0:
                    level[head[a]] = level[v] + 1
                    q[t] = head[a]
                    t += 1
        if level[T] < 0:
            break
        for v in range(NN):
            it[v] = first[v]
        depth = 0
        v = S
        while True:
            if v == T:
                f = INF
                for i in range(depth):
                    if cap[path[i]] < f:
                        f = cap[path[i]]
                for i in range(depth):
                    a = path[i]
                    cap[a] -= f
                    cap[rev[a]] += f
                flow += f
                if flow > limit:
                    return -1, np.zeros(0, np.int8)
                depth = 0
                v = S
                continue
            moved = False
            while it[v] < first[v + 1]:
                a = it[v]
                u = head[a]
                if cap[a] > 0 and level[u] == level[v] + 1:
                    path[depth] = a
                    depth += 1
                    v = u
                    moved = True
                    break
                it[v] += 1
            if not moved:
                if v == S:
                    break
                level[v] = -1
                depth -= 1
                a = path[depth]
                v = head[rev[a]]
                it[v] += 1

    # residual reachability from S -> sides
    reach = np.zeros(NN, np.bool_)
    reach[S] = True
    q[0] = S
    h, t = 0, 1
    while h < t:
        v = q[h]
        h += 1
        for a in range(first[v], first[v + 1]):
            u = head[a]
            if cap[a] > 0 and not reach[u]:
                reach[u] = True
                q[t] = u
                t += 1
    side = np.empty(n, np.int8)
    for v in range(n):
        side[v] = 0 if reach[2 * v + 1] else (2 if reach[2 * v] else 1)
    return flow, side


@njit(cache=True)
def _dir_masks(n, px, py, d, frac):
    """Inertial flow: sort nodes along direction d (x, y, x+y, x-y); the first and last `frac` of them
    become the source and sink sets of the cut."""
    if d == 0:
        proj = px
    elif d == 1:
        proj = py
    elif d == 2:
        proj = px + py
    else:
        proj = px - py
    o = np.argsort(proj)
    k = max(1, int(n * frac))
    src = np.zeros(n, np.bool_)
    snk = np.zeros(n, np.bool_)
    for i in range(k):
        src[o[i]] = True
        snk[o[n - 1 - i]] = True
    return src, snk


@njit(cache=True)
def _best_cut_seq(n, lx, la, px, py, frac):
    """Smallest vertex cut over the four directions, tried one after another (each bounded by the best so far)."""
    best = np.int64(-1)
    best_side = np.zeros(n, np.int8)
    for d in range(4):
        src, snk = _dir_masks(n, px, py, d, frac)
        lim = best if best >= 0 else np.int64(1) << 60
        f, side = _vertex_cut(n, lx, la, src, snk, lim)
        if f >= 0 and (best < 0 or f < best):
            best = f
            best_side = side
    return best, best_side


@njit(parallel=True, cache=True)
def _best_cut_par(n, lx, la, px, py, frac):
    """Smallest vertex cut over the four directions, tried in parallel (for very large subgraphs)."""
    flows = np.zeros(4, np.int64)
    sides = np.zeros((4, n), np.int8)
    for d in prange(4):
        src, snk = _dir_masks(n, px, py, d, frac)
        f, side = _vertex_cut(n, lx, la, src, snk, np.int64(1) << 60)
        flows[d] = f
        sides[d, :] = side
    b = np.argmin(flows)
    return flows[b], sides[b].copy()


@njit(cache=True)
def _apply_split(perm, s, nodes, comp_or_side, is_comp, nc, cbound):
    """Reorder the segment: components in order (is_comp), or A | B | separator. Returns (nA, nB)."""
    n = len(nodes)
    if is_comp:
        o = np.argsort(comp_or_side, kind="mergesort")
        prev = -1
        for j in range(n):
            perm[s + j] = nodes[o[j]]
            c = comp_or_side[o[j]]
            if c != prev:
                cbound[s + j] = 1
                prev = c
        return 0, 0
    p = s
    for part in range(3):
        for j in range(n):
            if comp_or_side[j] == part:
                perm[p] = nodes[j]
                p += 1
    nA = 0
    nB = 0
    for j in range(n):
        if comp_or_side[j] == 0:
            nA += 1
        elif comp_or_side[j] == 1:
            nB += 1
    return nA, nB


@njit(cache=True)
def _split_one(xadj, adj, px_all, py_all, perm, s, e, tag, sub_tag, loc, cbound, frac):
    """Split one segment of the order: into its components if disconnected, else by the best cut
    (A | B | separator). Returns (kind, size of A, size of B, cut size)."""
    nodes = perm[s:e].copy()
    n = e - s
    lx, la = _local_csr(nodes, sub_tag, tag, xadj, adj, loc)
    nc, comp = _components(n, lx, la)
    if nc > 1:
        _apply_split(perm, s, nodes, comp, True, nc, cbound)
        return 2, 0, 0, 0
    px = px_all[nodes]
    py = py_all[nodes]
    f, side = _best_cut_seq(n, lx, la, px, py, frac)
    nA, nB = _apply_split(perm, s, nodes, side, False, 0, cbound)
    return 1, nA, nB, f


@njit(parallel=True, cache=True)
def _split_level(xadj, adj, px_all, py_all, perm, seg_s, seg_e, tag0, sub_tag, loc, cbound, kind, nA, nB,
                 leaf, frac, big):
    """Split every medium-sized segment of one dissection level in parallel (tiny ones are leaves,
    huge ones go to _split_big)."""
    S = len(seg_s)
    for i in prange(S):
        s, e = seg_s[i], seg_e[i]
        for j in range(s, e):
            sub_tag[perm[j]] = tag0 + i
    for i in prange(S):
        s, e = seg_s[i], seg_e[i]
        if e - s <= leaf or e - s > big:
            kind[i] = 0
            continue
        k, a, b, f = _split_one(xadj, adj, px_all, py_all, perm, s, e, tag0 + i, sub_tag, loc, cbound, frac)
        kind[i] = k
        nA[i] = a
        nB[i] = b


@njit(cache=True)
def _split_big(xadj, adj, px_all, py_all, perm, s, e, tag, sub_tag, loc, cbound, frac):
    """Like _split_one for a very large segment, trying the four cut directions in parallel."""
    nodes = perm[s:e].copy()
    n = e - s
    lx, la = _local_csr(nodes, sub_tag, tag, xadj, adj, loc)
    nc, comp = _components(n, lx, la)
    if nc > 1:
        _apply_split(perm, s, nodes, comp, True, nc, cbound)
        return 2, 0, 0, 0
    px = px_all[nodes]
    py = py_all[nodes]
    f, side = _best_cut_par(n, lx, la, px, py, frac)
    nA, nB = _apply_split(perm, s, nodes, side, False, 0, cbound)
    return 1, nA, nB, f


@njit(cache=True)
def _next_segments(seg_s, seg_e, kind, nA, nB, cbound):
    """Segments for the next dissection level: both sides of each cut, or each component."""
    out_s = []
    out_e = []
    for i in range(len(seg_s)):
        s, e = seg_s[i], seg_e[i]
        if kind[i] == 1:
            if nA[i] > 0:
                out_s.append(s)
                out_e.append(s + nA[i])
            if nB[i] > 0:
                out_s.append(s + nA[i])
                out_e.append(s + nA[i] + nB[i])
        elif kind[i] == 2:
            start = s
            for j in range(s + 1, e):
                if cbound[j]:
                    out_s.append(start)
                    out_e.append(j)
                    start = j
            out_s.append(start)
            out_e.append(e)
            for j in range(s, e):
                cbound[j] = 0
    return np.array(out_s, np.int64), np.array(out_e, np.int64)


def nested_dissection(n, xadj, adj, px, py, log=print):
    """Rank order (order[rank] = node) for an undirected graph in CSR form with node coordinates."""
    t = time.time()
    perm = np.arange(n, dtype=np.int64)
    sub_tag = np.full(n, -1, np.int64)
    loc = np.zeros(n, np.int64)
    cbound = np.zeros(n + 1, np.uint8)
    seg_s = np.array([0], np.int64)
    seg_e = np.array([n], np.int64)
    tag0 = 0
    lvl = 0
    while len(seg_s):
        S = len(seg_s)
        kind = np.zeros(S, np.int8)
        nA = np.zeros(S, np.int64)
        nB = np.zeros(S, np.int64)
        _split_level(xadj, adj, px, py, perm, seg_s, seg_e, tag0, sub_tag, loc, cbound, kind, nA, nB,
                     LEAF, FRAC, BIG)
        sep = 0
        for i in np.nonzero(seg_e - seg_s > BIG)[0]:
            k, a, b, f = _split_big(xadj, adj, px, py, perm, seg_s[i], seg_e[i], tag0 + i, sub_tag, loc,
                                    cbound, FRAC)
            kind[i], nA[i], nB[i] = k, a, b
            sep += f
        tag0 += S
        seg_s, seg_e = _next_segments(seg_s, seg_e, kind, nA, nB, cbound)
        lvl += 1
        if lvl <= 6 or lvl % 5 == 0:
            log(f"  nested dissection level {lvl}: {len(seg_s):,} parts, largest "
                f"{int((seg_e - seg_s).max()) if len(seg_s) else 0:,} nodes ({time.time() - t:.0f}s)")
    log(f"  nested dissection done in {time.time() - t:.0f}s, {lvl} levels")
    return perm


# ============================================================================ chordal fill

@njit(cache=True)
def _chordal(n, uxadj, uadj):
    """Elimination in rank order (uxadj/uadj: undirected CSR in rank ids). Returns the upward CSR
    (up_first, up_head sorted per node) and the elimination-tree parent."""
    cap = max(len(uadj) * 2, 1024)
    up_head = np.empty(cap, np.int32)
    up_first = np.zeros(n + 1, np.int64)
    parent = np.full(n, -1, np.int64)
    ch_head = np.full(n, -1, np.int64)
    ch_next = np.full(n, -1, np.int64)
    mark = np.full(n, -1, np.int64)
    buf = np.empty(n, np.int32)
    m = 0
    for x in range(n):
        k = 0
        for j in range(uxadj[x], uxadj[x + 1]):
            y = uadj[j]
            if y > x and mark[y] != x:
                mark[y] = x
                buf[k] = y
                k += 1
        c = ch_head[x]
        while c >= 0:
            for j in range(up_first[c], up_first[c + 1]):
                y = up_head[j]
                if y != x and mark[y] != x:
                    mark[y] = x
                    buf[k] = y
                    k += 1
            c = ch_next[c]
        if m + k > cap:
            while m + k > cap:
                cap *= 2
            nh = np.empty(cap, np.int32)
            nh[:m] = up_head[:m]
            up_head = nh
        srt = np.sort(buf[:k])
        up_head[m:m + k] = srt
        m += k
        up_first[x + 1] = m
        if k > 0:
            p = srt[0]
            parent[x] = p
            ch_next[x] = ch_head[p]
            ch_head[p] = x
    return up_first, up_head[:m].copy(), parent


@njit(cache=True)
def _down_csr(n, up_first, up_head):
    """Transpose of the upward arcs: for each node, its lower neighbors (ascending) and the arc ids."""
    m = len(up_head)
    down_first = np.zeros(n + 1, np.int64)
    for a in range(m):
        down_first[up_head[a] + 1] += 1
    for i in range(n):
        down_first[i + 1] += down_first[i]
    pos = down_first[:-1].copy()
    down_tail = np.empty(m, np.int32)
    down_arc = np.empty(m, np.int64)
    for x in range(n):
        for a in range(up_first[x], up_first[x + 1]):
            y = up_head[a]
            down_tail[pos[y]] = x
            down_arc[pos[y]] = a
            pos[y] += 1
    return down_first, down_tail, down_arc


@njit(cache=True)
def _levels(n, parent):
    """Elimination-tree height of each node, and the nodes grouped by height (ascending rank inside)."""
    h = np.zeros(n, np.int64)
    for x in range(n):
        p = parent[x]
        if p >= 0 and h[p] < h[x] + 1:
            h[p] = h[x] + 1
    H = h.max() + 1 if n else 0
    ptr = np.zeros(H + 1, np.int64)
    for x in range(n):
        ptr[h[x] + 1] += 1
    for i in range(H):
        ptr[i + 1] += ptr[i]
    pos = ptr[:-1].copy()
    nodes = np.empty(n, np.int64)
    for x in range(n):
        nodes[pos[h[x]]] = x
        pos[h[x]] += 1
    return ptr, nodes


@njit(cache=True)
def _input_arcs(up_first, up_head, ru, rv):
    """CCH arc of each input edge (ru -> rv in rank ids) and whether it runs upward; -1 for loops,
    -2 if the structure lacks the edge (only possible with a corrupt cache)."""
    m = len(ru)
    arc = np.full(m, -1, np.int64)
    up = np.zeros(m, np.bool_)
    for e in range(m):
        a, b = ru[e], rv[e]
        if a == b:
            continue
        lo, hi = (a, b) if a < b else (b, a)
        s, t = up_first[lo], up_first[lo + 1]
        end = t
        while s < t:
            mid = (s + t) // 2
            if up_head[mid] < hi:
                s = mid + 1
            else:
                t = mid
        arc[e] = s if s < end and up_head[s] == hi else -2
        up[e] = a < b
    return arc, up


SERIAL = 512      # sweep levels with fewer nodes run on one thread (a parallel launch costs more)
CHUNK = 256       # customization near the top: lower neighbors per parallel task


@njit(inline="always")
def _cust_range(x, d0, d1, up_first, up_head, down_tail, down_arc, fwd, bwd, outf, outb, base):
    """Lower triangles of x's up arcs through down arcs d0..d1; results go to outf/outb[p - base]."""
    xs, xe = up_first[x], up_first[x + 1]
    if xs == xe:
        return
    for d in range(d0, d1):
        w = down_tail[d]
        a1 = down_arc[d]                # arc w -> x
        j = a1 + 1                      # up(w) after x: nodes above x, all of them in up(x)
        we = up_first[w + 1]
        if j >= we:
            continue
        b1 = bwd[a1]                    # x -> w
        f1 = fwd[a1]                    # w -> x
        z = up_head[j]
        lo, hi = xs, xe
        while lo < hi:
            mid = (lo + hi) // 2
            if up_head[mid] < z:
                lo = mid + 1
            else:
                hi = mid
        p = lo
        while j < we:
            z = up_head[j]
            while up_head[p] < z:
                p += 1
            v = b1 + fwd[j]             # x -> w -> z
            if v < outf[p - base]:
                outf[p - base] = v
            v = bwd[j] + f1             # z -> w -> x
            if v < outb[p - base]:
                outb[p - base] = v
            j += 1


@njit(parallel=True, cache=True)
def _customize(up_first, up_head, down_first, down_tail, down_arc, lvl_ptr, fwd, bwd, up2down, fdn, bdn):
    """Basic customization: each arc x->z takes the cheapest x->w->z over lower neighbors w. Nodes are
    numbered by elimination-tree height; nodes of one height only read arcs of lower heights."""
    for L in range(len(lvl_ptr) - 1):
        a, b = lvl_ptr[L], lvl_ptr[L + 1]
        if b - a >= 64:
            for x in prange(a, b):
                _cust_node_all(x, up_first, up_head, down_first, down_tail, down_arc, fwd, bwd)
                for q in range(up_first[x], up_first[x + 1]):     # copy in down order for the sweep
                    fdn[up2down[q]] = fwd[q]
                    bdn[up2down[q]] = bwd[q]
            continue
        # Near the top: few nodes per level, but separator nodes have many lower neighbors. Split each
        # node's lower neighbors into chunks, run all chunks of the level in one parallel loop with their
        # own scratch row, then keep the minimum.
        nt = 0
        ns = 0
        for x in range(a, b):
            nc = (down_first[x + 1] - down_first[x] + CHUNK - 1) // CHUNK
            nt += nc
            ns += nc * (up_first[x + 1] - up_first[x])
        t_x = np.empty(nt, np.int64)
        t_d0 = np.empty(nt, np.int64)
        t_d1 = np.empty(nt, np.int64)
        t_off = np.empty(nt, np.int64)
        k = 0
        o = 0
        for x in range(a, b):
            d0, d1 = down_first[x], down_first[x + 1]
            nu = up_first[x + 1] - up_first[x]
            for s in range(d0, d1, CHUNK):
                t_x[k] = x
                t_d0[k] = s
                t_d1[k] = min(d1, s + CHUNK)
                t_off[k] = o
                o += nu
                k += 1
        sf = np.full(ns, np.inf, np.float32)
        sb = np.full(ns, np.inf, np.float32)
        for k in prange(nt):
            x = t_x[k]
            o = t_off[k]
            nu = up_first[x + 1] - up_first[x]
            _cust_range(x, t_d0[k], t_d1[k], up_first, up_head, down_tail, down_arc, fwd, bwd,
                        sf[o:o + nu], sb[o:o + nu], up_first[x])
        for k in range(nt):
            x = t_x[k]
            o = t_off[k]
            xs = up_first[x]
            for p in range(up_first[x + 1] - xs):
                if sf[o + p] < fwd[xs + p]:
                    fwd[xs + p] = sf[o + p]
                if sb[o + p] < bwd[xs + p]:
                    bwd[xs + p] = sb[o + p]
        for x in range(a, b):
            for q in range(up_first[x], up_first[x + 1]):
                fdn[up2down[q]] = fwd[q]
                bdn[up2down[q]] = bwd[q]


@njit(parallel=True, cache=True)
def _init_metric_par(m, arcs, arc_ptr, arc_edge, in_up, w):
    """Arc energies from the input edges mapped to each arc (arcs with input edges, and a CSR from
    them to the edges)."""
    fwd = np.empty(m, np.float32)
    bwd = np.empty(m, np.float32)
    for a in prange(m):
        fwd[a] = np.inf
        bwd[a] = np.inf
    for i in prange(len(arcs)):
        a = arcs[i]
        f = np.inf
        b = np.inf
        for k in range(arc_ptr[i], arc_ptr[i + 1]):
            e = arc_edge[k]
            x = w[e]
            if in_up[e]:
                if x < f:
                    f = x
            elif x < b:
                b = x
        fwd[a] = f
        bwd[a] = b
    return fwd, bwd


@njit(inline="always")
def _cust_node_all(x, up_first, up_head, down_first, down_tail, down_arc, fwd, bwd):
    """Customize all up arcs of node x in place (all its lower triangles)."""
    _cust_range(x, down_first[x], down_first[x + 1], up_first, up_head, down_tail, down_arc, fwd, bwd, fwd, bwd, 0)


@njit(inline="always")
def _up_node(x, down_first, down_tail, fdn, bdn, d):
    """Upward sweep step: improve node x from its lower neighbors (both directions)."""
    b1 = d[x, 0]
    b2 = d[x, 1]
    for k in range(down_first[x], down_first[x + 1]):
        w = down_tail[k]
        v = d[w, 0] + fdn[k]            # w -> x
        if v < b1:
            b1 = v
        v = d[w, 1] + bdn[k]            # x -> w
        if v < b2:
            b2 = v
    d[x, 0] = b1
    d[x, 1] = b2


@njit(inline="always")
def _down_node(x, up_first, up_head, fwd, bwd, d):
    """Downward sweep step: improve node x from its higher neighbors (both directions)."""
    b1 = d[x, 0]
    b2 = d[x, 1]
    for a in range(up_first[x], up_first[x + 1]):
        z = up_head[a]
        v = d[z, 0] + bwd[a]            # z -> x
        if v < b1:
            b1 = v
        v = d[z, 1] + fwd[a]            # x -> z
        if v < b2:
            b2 = v
    d[x, 0] = b1
    d[x, 1] = b2


@njit(parallel=True, cache=True)
def _sweep(up_first, up_head, down_first, down_tail, lvl_ptr, fwd, bwd, fdn, bdn, d):
    """d[:, 0]: distance from the sources (seeded with their offsets) to each node; d[:, 1]: distance
    from each node to the sources. Upward pass by height, then downward pass (PHAST)."""
    H = len(lvl_ptr) - 1
    for L in range(H):
        a, b = lvl_ptr[L], lvl_ptr[L + 1]
        if b - a < SERIAL:
            for x in range(a, b):
                _up_node(x, down_first, down_tail, fdn, bdn, d)
        else:
            for x in prange(a, b):
                _up_node(x, down_first, down_tail, fdn, bdn, d)
    for L in range(H - 1, -1, -1):
        a, b = lvl_ptr[L], lvl_ptr[L + 1]
        if b - a < SERIAL:
            for x in range(a, b):
                _down_node(x, up_first, up_head, fwd, bwd, d)
        else:
            for x in prange(a, b):
                _down_node(x, up_first, up_head, fwd, bwd, d)


@njit(cache=True)
def _seed(n, pos, src_in, off_in, src_out, off_out):
    """Distance table (n x 2) with the sources set to their start offsets, everything else infinite."""
    d = np.full((n, 2), np.inf)
    for i in range(len(src_in)):
        r = pos[src_in[i]]
        if off_in[i] < d[r, 0]:
            d[r, 0] = off_in[i]
    for i in range(len(src_out)):
        r = pos[src_out[i]]
        if off_out[i] < d[r, 1]:
            d[r, 1] = off_out[i]
    return d


@njit(parallel=True, cache=True)
def _gather(d, pos):
    """Distances back in core-node order (from the level-ordered CCH numbering)."""
    n = len(pos)
    a = np.empty(n)
    b = np.empty(n)
    for i in prange(n):
        a[i] = d[pos[i], 0]
        b[i] = d[pos[i], 1]
    return a, b


@njit(cache=True)
def _by_level(K, up_first, up_head, lvl_nodes):
    """Renumber the CCH so nodes run by elimination-tree height (each level contiguous in memory).
    Up lists stay sorted: within any up list (one ancestor path) height order equals rank order."""
    nid = np.empty(K, np.int64)
    for i in range(K):
        nid[lvl_nodes[i]] = i
    nf = np.zeros(K + 1, np.int64)
    for i in range(K):
        x = lvl_nodes[i]
        nf[i + 1] = nf[i] + up_first[x + 1] - up_first[x]
    m = len(up_head)
    nh = np.empty(m, np.int32)
    old2new = np.empty(m, np.int64)
    for i in range(K):
        x = lvl_nodes[i]
        p = nf[i]
        for a in range(up_first[x], up_first[x + 1]):
            nh[p] = nid[up_head[a]]
            old2new[a] = p
            p += 1
    return nid, nf, nh, old2new


class CCH:
    """Customizable contraction hierarchy: built (or loaded) once per graph, customized once per energy
    model, then queried in two sweeps per scenario."""

    STRUCT = ("order", "up_first", "up_head", "parent")

    def __init__(self, K, cu, cv, lon, lat, cache_path=None, log=print):
        """K core nodes, directed core edges cu -> cv (core ids), node coordinates."""
        t = time.time()
        cached = None
        if cache_path and Path(cache_path).exists():
            try:
                with np.load(cache_path, allow_pickle=False) as z:
                    if int(z["K"]) == K and int(z["E"]) == len(cu):
                        cached = tuple(z[k] for k in self.STRUCT)
                if cached is not None and not _valid_structure(K, *cached):
                    log("CCH cache failed its checks; rebuilding it")
                    cached = None
            except (OSError, KeyError, ValueError, IndexError, TypeError):
                log("CCH cache unreadable; rebuilding it")
                cached = None
        if cached is not None:
            order, up_first, up_head, parent = cached
            how = "cache"
        else:
            xadj, adj = undirected_csr(K, cu, cv)
            px = lon * np.cos(np.radians(np.median(lat)))
            order = nested_dissection(K, xadj, adj, px, lat.astype(np.float64), log)
            rank = np.empty(K, np.int64)
            rank[order] = np.arange(K)
            rx, radj = _relabel(K, xadj, adj, rank, order)
            t2 = time.time()
            up_first, up_head, parent = _chordal(K, rx, radj)
            log(f"  chordal fill: {len(up_head):,} arcs in {time.time() - t2:.0f}s")
            if cache_path:
                np.savez(cache_path, K=K, E=len(cu), order=order, up_first=up_first, up_head=up_head,
                         parent=parent)
            how = "built"
        self.K = K
        rank = np.empty(K, np.int64)
        rank[order] = np.arange(K)
        lvl_ptr, lvl_nodes = _levels(K, parent)
        in_arc, in_up = _input_arcs(up_first, up_head, rank[cu], rank[cv])
        if np.any(in_arc == -2):
            if how != "cache":
                raise RuntimeError("CCH structure is missing graph edges")
            log("CCH cache does not match the graph; rebuilding it")
            Path(cache_path).unlink()
            self.__init__(K, cu, cv, lon, lat, cache_path, log)
            return
        # work in level order from here on
        nid, self.up_first, self.up_head, old2new = _by_level(K, up_first, up_head, lvl_nodes)
        self.pos = nid[rank]                                   # core node -> CCH node
        self.in_arc = np.where(in_arc >= 0, old2new[np.maximum(in_arc, 0)], -1)
        self.in_up = in_up
        ok = np.nonzero(self.in_arc >= 0)[0]
        self.arc_edge = ok[np.argsort(self.in_arc[ok], kind='stable')]          # arcs with input edges
        ea = self.in_arc[self.arc_edge]
        first = np.r_[True, ea[1:] != ea[:-1]]
        self.arcs = ea[first]
        self.arc_ptr = np.r_[np.nonzero(first)[0], len(ea)]
        self.lvl_ptr = lvl_ptr
        self.down_first, self.down_tail, down_arc = _down_csr(K, self.up_first, self.up_head)
        self.down_arc = down_arc.astype(np.int32)
        self.up2down = np.empty(len(self.up_head), np.int32)
        self.up2down[down_arc] = np.arange(len(down_arc), dtype=np.int32)
        d = np.diff(self.up_first)
        self.stats = dict(arcs=len(self.up_head), height=len(lvl_ptr) - 1, max_up=int(d.max()),
                          triangles=int((d * (d - 1) // 2).sum()))
        log(f"CCH ({how}) ready in {time.time() - t:.0f}s: {self.stats['arcs']:,} arcs, height "
            f"{self.stats['height']:,}, {self.stats['triangles']:,} triangles")

    def customize(self, w):
        """Metric for core-edge energies w (one per directed core edge)."""
        fwd, bwd = _init_metric_par(len(self.up_head), self.arcs, self.arc_ptr, self.arc_edge, self.in_up, w)
        fdn = np.empty(len(fwd), np.float32)      # the same, in down order: the upward sweep reads them in sequence
        bdn = np.empty(len(fwd), np.float32)
        _customize(self.up_first, self.up_head, self.down_first, self.down_tail, self.down_arc, self.lvl_ptr,
                   fwd, bwd, self.up2down, fdn, bdn)
        return fwd, bwd, fdn, bdn

    def query(self, metric, src_in, off_in, src_out, off_out):
        """Exact core distances: from the src_in sources (with start offsets) to every node, and from
        every node to the nearest src_out source (plus its offset)."""
        fwd, bwd, fdn, bdn = metric
        d = _seed(self.K, self.pos, src_in, off_in, src_out, off_out)
        _sweep(self.up_first, self.up_head, self.down_first, self.down_tail, self.lvl_ptr, fwd, bwd, fdn, bdn, d)
        return _gather(d, self.pos)


@njit(cache=True)
def _up_lists_ok(K, up_first, up_head, parent):
    """Every up list is sorted, strictly above its node, and starts with the node's parent, and the rest
    of it is contained in the parent's up list (the chordal property: customization scans up(x) for every
    node of up(w) above x, for each lower neighbor w, and must find it). By induction from the top of the
    elimination tree, the parent rule gives that property for every arc, not just tree edges."""
    for x in range(K):
        s, e = up_first[x], up_first[x + 1]
        if s > e:
            return False
        if s == e:
            if parent[x] != -1:
                return False
            continue
        if up_head[s] <= x or up_head[s] >= K or up_head[s] != parent[x]:
            return False
        for a in range(s + 1, e):
            if up_head[a] <= up_head[a - 1] or up_head[a] >= K:
                return False
        # up(x) minus the parent must be a subset of up(parent): merge walk over two sorted lists
        p = up_head[s]
        q, qe = up_first[p], up_first[p + 1]
        for a in range(s + 1, e):
            z = up_head[a]
            while q < qe and up_head[q] < z:
                q += 1
            if q == qe or up_head[q] != z:
                return False
    return True


def _valid_structure(K, order, up_first, up_head, parent):
    """Checks for a cached CCH structure. The sweeps index with it unchecked, so a corrupt or tampered
    cch.npz must be rebuilt rather than trusted."""
    if not (index_array(order, K) and index_array(up_first, K + 1) and index_array(up_head)
            and index_array(parent, K)):
        return False                 # wrong shape, or an unsigned / float type that would hide bad values
    if up_first[0] != 0 or up_first[-1] != len(up_head) or np.any(np.diff(up_first) < 0):
        return False
    if K and (order.min() < 0 or order.max() >= K or len(np.unique(order)) != K):
        return False
    if len(up_head) and (up_head.min() < 0 or up_head.max() >= K):
        return False
    return bool(_up_lists_ok(K, up_first.astype(np.int64), up_head, parent.astype(np.int64)))


def undirected_csr(K, cu, cv):
    """Undirected neighbor lists (CSR) of the core graph, without loops or duplicate edges."""
    m = cu != cv
    a, b = np.minimum(cu[m], cv[m]), np.maximum(cu[m], cv[m])
    key = np.unique(a.astype(np.int64) * K + b)
    ua, ub = key // K, key % K
    src = np.concatenate([ua, ub])
    dst = np.concatenate([ub, ua])
    o = np.argsort(src, kind="stable")
    xadj = np.searchsorted(src[o], np.arange(K + 1)).astype(np.int64)
    return xadj, dst[o].astype(np.int64)


@njit(cache=True)
def _relabel(K, xadj, adj, rank, order):
    """Neighbor lists renumbered by rank (node order position)."""
    rx = np.zeros(K + 1, np.int64)
    for r in range(K):
        g = order[r]
        rx[r + 1] = rx[r] + xadj[g + 1] - xadj[g]
    radj = np.empty(len(adj), np.int32)
    for r in range(K):
        g = order[r]
        p = rx[r]
        for k in range(xadj[g], xadj[g + 1]):
            radj[p] = rank[adj[k]]
            p += 1
    return rx, radj
