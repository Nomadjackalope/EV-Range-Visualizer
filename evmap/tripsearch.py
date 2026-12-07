"""Numba kernels for the range-risk server.

  edge_energy        kWh per directed road edge (parallel)
  color_codes        score per node -> color code per road piece, and miles per legend tier
  trip_search_seeds  most battery you can have at each node from a start, recharging along the way
  local_search       plain Dijkstra from the start until it reaches the core graph
  search_to_source   from one spot, the best charger (for the route drawn on the map)
  route_search       practical route start -> spot with the fewest / quickest charging stops
  dijkstra_dial      multi-source search on the core graph (used until the CCH has loaded)

Progress arrays: prog[0] = nodes settled so far (written every 32k pops), prog[1] != 0 -> cancel.

Numba does not bounds-check array indexes. Every index used here comes from the road graph itself
(checked when it loads, see Model._check_graph), and every number from the user is range-checked
first (see scenario.py).
"""
import heapq
import math

import numpy as np
from numba import njit, prange


@njit(cache=True, nogil=True)
def _edge_e(miles, up, dn, mph, unpaved, T_c, whpm_hwy, mass, load, speed_pct, heat_pump):
    """Energy model for one road edge (kWh): speed and aero, temperature, heating/cooling, climb, and
    regeneration on the way down. Never below 1e-6, so searches always see positive weights."""
    v = mph * speed_pct / 100.0
    v = min(max(v, 10.0), 90.0)
    if unpaved:
        v = min(v, 30.0)
    T_f = T_c * 9.0 / 5.0 + 32.0
    whpm = whpm_hwy * (0.6 * load + 0.4 * (v / 60.0) ** 2)
    if unpaved:
        whpm *= 1.15
    whpm *= 1.0 + 0.0035 * min(max(50.0 - T_f, 0.0), 60.0)
    heat = min(6.0, 0.065 * max(60.0 - T_f, 0.0))
    if heat_pump:
        f = 0.45 + (0.85 - 0.45) * min(max((35.0 - T_f) / 40.0, 0.0), 1.0)
        heat *= f
    hvac = heat + min(2.0, 0.03 * max(T_f - 75.0, 0.0))
    e_drive = miles * whpm / 1000.0 + hvac * miles / v
    e_up = mass * 9.81 * up / 0.90 / 3.6e6
    g_dn = mass * 9.81 * dn / 3.6e6
    direct = min(g_dn, e_drive)
    e = e_drive + e_up - 0.85 * direct - 0.60 * (g_dn - direct)
    return max(e, 1e-6)


@njit(cache=True, parallel=True)
def edge_energy(miles, up, dn, mph, unpaved, cell, tgrid, manual_c, whpm_hwy, mass, load, speed_pct, heat_pump):
    """kWh for each edge. tgrid is the month's temperature grid (deg C, flattened); manual_c overrides
    it when not NaN."""
    n = miles.shape[0]
    out = np.empty(n)
    use_manual = not math.isnan(manual_c)
    for i in prange(n):
        T = manual_c if use_manual else tgrid[cell[i]]
        out[i] = _edge_e(miles[i], up[i], dn[i], mph[i], unpaved[i], T, whpm_hwy, mass, load, speed_pct,
                         heat_pump)
    return out


@njit(cache=True, parallel=True)
def color_codes(score, r_u, r_v, r_len):
    """Per road piece: worst score of its two ends -> u8 code (margin%+100, 254 can't reach, 255 no
    route) and road miles per legend tier."""
    n = r_u.shape[0]
    code = np.empty(n, np.uint8)
    tier = np.empty(n, np.int64)
    for i in prange(n):
        s = min(score[r_u[i]], score[r_v[i]])
        if s <= -2000:
            c, t = 255, 5
        elif s <= -1000:
            c, t = 254, 4
        else:
            c = int(round(min(max(s, -100.0), 100.0))) + 100
            p = c - 100
            t = 3 if p < 0 else 2 if p < 10 else 1 if p < 25 else 0
        code[i] = c
        tier[i] = t
    miles = np.zeros(6)
    for i in range(n):
        miles[tier[i]] += r_len[i]
    return code, miles




@njit(cache=True, nogil=True)
def _charge(e, B, A, usable):
    """Battery after charging at a node: arriving with e, a DC top-up to B, or A kWh from AC (<= usable)."""
    out = e
    if B > out:
        out = B
    if A > 0.0:
        x = e + A
        if x > usable:
            x = usable
        if x > out:
            out = x
    return out




@njit(cache=True, nogil=True)       # long trip explanations shouldn't block the server's other threads
def _insert(v, c, e, pred, charged, live, lc, le, lp, ln, lch, dead, n, K):
    """Add a (cost, energy) label at node v unless dominated. Returns (label id or -1, new pool size)."""
    free = -1
    worst = -1
    worstc = -1.0
    for k in range(K):
        j = live[v, k]
        if j >= 0 and not dead[j] and lc[j] <= c + 1e-12 and le[j] >= e - 1e-12:
            return -1, n
    for k in range(K):
        j = live[v, k]
        if j < 0 or dead[j]:
            if free == -1:
                free = k
            continue
        if c <= lc[j] and e >= le[j]:
            dead[j] = True
            if free == -1:
                free = k
            continue
        if lc[j] > worstc:
            worstc = lc[j]
            worst = k
    if free == -1:
        if c < worstc:
            dead[live[v, worst]] = True
            free = worst
        else:
            return -1, n
    if n >= lc.shape[0]:
        return -1, n
    lc[n] = c
    le[n] = e
    lp[n] = pred
    ln[n] = v
    lch[n] = charged
    live[v, free] = n
    return n, n + 1


@njit(cache=True, nogil=True)       # long trip explanations shouldn't block the server's other threads
def route_search(indptr, indices, w, start, dest, s0, reserve, usable, nodeB, nodeA, nodeP, K, cap):
    """Cheapest-energy route start -> dest that never drops below the reserve, charging when needed.

    Multi-label (cost, battery) Dijkstra with up to K non-dominated labels per node. Each charge costs
    nodeP[node] kWh-equivalent (stop time converted to driving energy) so the route only stops when it
    has to and prefers quick DC stops over long Level 2 dwells. Returns the dest label id (or -1)
    and the label pool (cost, energy, pred, node, charged).
    """
    N = indptr.shape[0] - 1
    live = np.full((N, K), -1, np.int64)
    lc = np.empty(cap)
    le = np.empty(cap)
    lp = np.empty(cap, np.int64)
    ln = np.empty(cap, np.int64)
    lch = np.zeros(cap, np.bool_)
    dead = np.zeros(cap, np.bool_)
    n = 0
    lid, n = _insert(start, 0.0, s0, -1, False, live, lc, le, lp, ln, lch, dead, n, K)
    heap = [(0.0, np.int64(lid))]
    f = _charge(s0, nodeB[start], nodeA[start], usable)
    if f > s0 + 0.5:
        l2, n = _insert(start, nodeP[start], f, lid, True, live, lc, le, lp, ln, lch, dead, n, K)
        if l2 >= 0:
            heapq.heappush(heap, (nodeP[start], np.int64(l2)))
    while len(heap) > 0:
        c, li = heapq.heappop(heap)
        if dead[li]:
            continue
        u = ln[li]
        if u == dest:
            return li, lc[:n], le[:n], lp[:n], ln[:n], lch[:n]
        e = le[li]
        for j in range(indptr[u], indptr[u + 1]):
            v = indices[j]
            ev = e - w[j]
            if ev < reserve:
                continue
            cv = c + w[j]
            a, n = _insert(v, cv, ev, li, False, live, lc, le, lp, ln, lch, dead, n, K)
            if a < 0:
                continue
            heapq.heappush(heap, (cv, np.int64(a)))
            if nodeB[v] > -1e300 or nodeA[v] > 0.0:
                f = _charge(ev, nodeB[v], nodeA[v], usable)
                if f > ev + 0.5:
                    b, n = _insert(v, cv + nodeP[v], f, a, True, live, lc, le, lp, ln, lch, dead, n, K)
                    if b >= 0:
                        heapq.heappush(heap, (cv + nodeP[v], np.int64(b)))
    return -1, lc[:n], le[:n], lp[:n], ln[:n], lch[:n]


# ============================================================================ core-graph kernels
# Searches over the contracted core graph. CSR positions j carry an edge id eid[j] (core edge) and a
# weight wpos[j]; pred[] stores the core-edge id of the edge that reached each node.



@njit(cache=True, nogil=True)
def boundary_seeds(t_indptr, t_indices, t_eid, t_wpos, dist, origin, invalid):
    """For every invalidated node, the best label reachable in one edge from a still-valid node.
    t_* is the transpose of the search graph (incoming edges)."""
    n = 0
    for v in range(invalid.shape[0]):
        if invalid[v]:
            n += 1
    sn = np.empty(n, np.int64)
    sd = np.empty(n, np.float64)
    so = np.empty(n, np.int64)
    sp = np.empty(n, np.int64)
    k = 0
    for v in range(invalid.shape[0]):
        if not invalid[v]:
            continue
        best = np.inf
        bo = -1
        be = -1
        for j in range(t_indptr[v], t_indptr[v + 1]):
            u = t_indices[j]
            if invalid[u]:
                continue
            c = dist[u] + t_wpos[j]
            if c < best:
                best = c
                bo = origin[u]
                be = t_eid[j]
        if best < np.inf:
            sn[k] = v
            sd[k] = best
            so[k] = bo
            sp[k] = be
            k += 1
    return sn[:k], sd[:k], so[:k], sp[:k]


@njit(cache=True, nogil=True, parallel=False)
def propagate_tree(order, pred, tail_of_eid, wc, root_dist):
    """Re-add path energies along saved shortest-path trees with new edge weights (instant preview).
    order = nodes in non-decreasing old distance (parents first); root_dist = new offset at sources."""
    nd = np.full(pred.shape[0], np.inf)
    for k in range(order.shape[0]):
        v = order[k]
        e = pred[v]
        if e < 0:
            nd[v] = root_dist[v]
        else:
            nd[v] = nd[tail_of_eid[e]] + wc[e]
    return nd


@njit(cache=True, nogil=True)
def trip_search_seeds(indptr, indices, wpos, seed_nodes, seed_e, reserve, usable, nodeB, nodeA, prog):
    """Most battery you can have on arrival (arr) and when leaving after any charging (dep) at every
    node, starting from several seeds with known battery, never dropping below the reserve. Charging at
    a node: DC tops up to nodeB, Level 2/1 adds nodeA kWh (capped at usable)."""
    N = indptr.shape[0] - 1
    arr = np.full(N, -np.inf)
    dep = np.full(N, -np.inf)
    heap = [(0.0, np.int64(0))]
    heap.pop()
    for i in range(seed_nodes.shape[0]):
        s = seed_nodes[i]
        e = seed_e[i]
        if e >= reserve and e > arr[s]:
            arr[s] = e
            d0 = _charge(e, nodeB[s], nodeA[s], usable)
            if d0 > dep[s]:
                dep[s] = d0
                heapq.heappush(heap, (-d0, np.int64(s)))
    done = 0
    while len(heap) > 0:
        nk, u = heapq.heappop(heap)
        k = -nk
        if k < dep[u] - 1e-12:
            continue
        done += 1
        if (done & 32767) == 0:
            prog[0] = done
            if prog[1] != 0:
                break
        for j in range(indptr[u], indptr[u + 1]):
            v = indices[j]
            ev = k - wpos[j]
            if ev < reserve or ev <= arr[v] + 1e-9:
                continue
            arr[v] = ev
            dv = _charge(ev, nodeB[v], nodeA[v], usable)
            if dv > dep[v] + 1e-9:
                dep[v] = dv
                heapq.heappush(heap, (-dv, np.int64(v)))
    prog[0] = done
    return arr, dep


@njit(cache=True, nogil=True)
def local_search(indptr, indices, wpos, start, stop_at, limit):
    """Plain Dijkstra on the full graph from start that does not expand past stop_at nodes (core)."""
    N = indptr.shape[0] - 1
    dist = np.full(N, np.inf)
    dist[start] = 0.0
    heap = [(0.0, np.int64(start))]
    while len(heap) > 0:
        d, u = heapq.heappop(heap)
        if d > dist[u]:
            continue
        if stop_at[u] and u != start:
            continue
        for j in range(indptr[u], indptr[u + 1]):
            v = indices[j]
            nd = d + wpos[j]
            if nd < dist[v] and nd <= limit:
                dist[v] = nd
                heapq.heappush(heap, (nd, np.int64(v)))
    return dist


@njit(cache=True, nogil=True)
def search_to_source(indptr, indices, wpos, start, node_offset, limit):
    """From start, find the node s minimizing dist(start, s) + node_offset[s] (finite offsets mark
    sources). Stops once nothing better is possible. Returns (best node, best total, pred array)."""
    N = indptr.shape[0] - 1
    dist = np.full(N, np.inf)
    pred = np.full(N, -1, np.int64)
    dist[start] = 0.0
    heap = [(0.0, np.int64(start))]
    best = np.inf
    bn = -1
    while len(heap) > 0:
        d, u = heapq.heappop(heap)
        if d > dist[u]:
            continue
        if d >= best or d > limit:
            break
        t = d + node_offset[u]
        if t < best:
            best = t
            bn = u
        for j in range(indptr[u], indptr[u + 1]):
            v = indices[j]
            nd = d + wpos[j]
            if nd < dist[v]:
                dist[v] = nd
                pred[v] = u
                heapq.heappush(heap, (nd, np.int64(v)))
    return bn, best, pred


@njit(cache=True, nogil=True)
def dijkstra_dial(indptr, indices, eid, wpos, wq, dist, key, origin, pred, seed_nodes, seed_dist, seed_origin,
                  seed_pred, prog):
    """Same contract as dijkstra_warm, but ordered by integer watt-hour keys in a circular bucket
    queue (Dial's algorithm) instead of a binary heap. dist[] holds the exact float energy of the chosen
    path; key[] the integer Wh used for ordering (rounding error <= 0.5 Wh per edge)."""
    N = indptr.shape[0] - 1
    maxw = 1
    for j in range(wq.shape[0]):
        if wq[j] > maxw:
            maxw = wq[j]
    kmin = np.int64(1) << 62
    kmax = np.int64(0)
    for i in range(seed_nodes.shape[0]):
        k = np.int64(np.rint(seed_dist[i] * 1000.0))
        kmin = min(kmin, k)
        kmax = max(kmax, k)
    if seed_nodes.shape[0] == 0:
        return 0
    B = maxw + (kmax - kmin) + 2
    head = np.full(B, -1, np.int64)
    nxt = np.full(N, -1, np.int64)
    prv = np.full(N, -1, np.int64)
    inq = np.zeros(N, np.bool_)
    count = 0
    for i in range(seed_nodes.shape[0]):
        s = seed_nodes[i]
        d = seed_dist[i]
        k = np.int64(np.rint(d * 1000.0))
        if k < key[s] or (k == key[s] and d < dist[s]):
            if inq[s]:
                b = key[s] % B
                if prv[s] >= 0:
                    nxt[prv[s]] = nxt[s]
                else:
                    head[b] = nxt[s]
                if nxt[s] >= 0:
                    prv[nxt[s]] = prv[s]
                count -= 1
            key[s] = k
            dist[s] = d
            origin[s] = seed_origin[i]
            pred[s] = seed_pred[i]
            b = k % B
            nxt[s] = head[b]
            prv[s] = -1
            if head[b] >= 0:
                prv[head[b]] = s
            head[b] = s
            inq[s] = True
            count += 1
    cur = kmin
    done = 0
    while count > 0:
        b = cur % B
        while head[b] >= 0:
            u = head[b]
            head[b] = nxt[u]
            if nxt[u] >= 0:
                prv[nxt[u]] = -1
            inq[u] = False
            count -= 1
            done += 1
            if (done & 32767) == 0:
                prog[0] = done
                if prog[1] != 0:
                    return done
            ku = key[u]
            du = dist[u]
            ou = origin[u]
            for j in range(indptr[u], indptr[u + 1]):
                v = indices[j]
                nk = ku + wq[j]
                if nk < key[v]:
                    if inq[v]:
                        bv = key[v] % B
                        if prv[v] >= 0:
                            nxt[prv[v]] = nxt[v]
                        else:
                            head[bv] = nxt[v]
                        if nxt[v] >= 0:
                            prv[nxt[v]] = prv[v]
                        count -= 1
                    key[v] = nk
                    dist[v] = du + wpos[j]
                    origin[v] = ou
                    pred[v] = eid[j]
                    bn = nk % B
                    nxt[v] = head[bn]
                    prv[v] = -1
                    if head[bn] >= 0:
                        prv[head[bn]] = v
                    head[bn] = v
                    inq[v] = True
                    count += 1
        cur += 1
    prog[0] = done
    return done


@njit(cache=True, parallel=True)
def quantize_wh(w):
    """Edge energies as whole watt-hours (at least 1) for the bucket queue of dijkstra_dial."""
    out = np.empty(w.shape[0], np.int64)
    for i in prange(w.shape[0]):
        out[i] = max(np.int64(1), np.int64(np.rint(w[i] * 1000.0)))
    return out
