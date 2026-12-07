"""Load-time checks on cached arrays: the numba kernels index with them unchecked, so tampered or corrupt
files must be refused (and rebuilt) before any kernel runs."""
import tempfile
import types
import unittest
from pathlib import Path

import numpy as np

from evmap.cch import _valid_structure
from evmap.checks import csr, finite, index_array, within
from evmap.core import build_core
from evmap.model import Model


def tiny_graph(N=8):
    """Bidirectional ring 0-1-..-N-1 plus a chord 0-4, with the arrays Model._load_graph makes."""
    pairs = [(i, (i + 1) % N) for i in range(N)] + [(0, 4)]
    e = sorted(set(pairs + [(b, a) for a, b in pairs]))
    du = np.array([a for a, _ in e], np.int64)
    dv = np.array([b for _, b in e], np.int64)
    E = len(dv)
    g = types.SimpleNamespace(N=N, build=Path("."))
    g.f_indptr = np.searchsorted(du, np.arange(N + 1)).astype(np.int64)
    g.f_indices = dv
    g.rperm = np.argsort(dv, kind="stable")
    g.r_indptr = np.searchsorted(dv[g.rperm], np.arange(N + 1)).astype(np.int64)
    g.r_indices = du[g.rperm]
    g.miles, g.up, g.dn, g.mph = np.ones(E), np.zeros(E), np.zeros(E), np.full(E, 50.0)
    g.unpaved, g.cell = np.zeros(E, bool), np.zeros(E, np.int64)
    g.node_lon, g.node_lat = np.linspace(-100, -99, N), np.linspace(40, 41, N)
    g.node_elev, g.node_cell, g.comp = np.zeros(N, np.float32), np.zeros(N, np.int32), np.zeros(N, np.int32)
    g.r_u, g.r_v, g.r_way, g.r_len = du.copy(), dv.copy(), np.zeros(E, np.int32), np.ones(E)
    g.way_cls, g.temps = np.zeros(1, np.uint8), np.zeros((24, 4))
    g.snap_nodes, g.st_node = np.arange(N), np.array([0, 4], np.int64)
    return g


def graph_ok(g):
    try:
        Model._check_graph(g)
        return True
    except SystemExit:
        return False


class HelperTest(unittest.TestCase):
    def test_index_array(self):
        self.assertTrue(index_array(np.arange(3)))
        self.assertTrue(index_array(np.arange(3, dtype=np.int32), 3))
        for bad in (np.arange(3, dtype=np.uint64), np.arange(3.0), np.zeros((2, 2), np.int64), np.ones(3, bool)):
            self.assertFalse(index_array(bad), bad.dtype)
        self.assertFalse(index_array(np.arange(3), 4))

    def test_within(self):
        self.assertTrue(within(np.array([0, 4]), 0, 5))
        self.assertTrue(within(np.array([], np.int64), 0, 0))
        self.assertFalse(within(np.array([0, 5]), 0, 5))
        self.assertFalse(within(np.array([-1, 2]), 0, 5))
        self.assertFalse(within(np.array([0, 4], np.uint8), 0, 5))

    def test_csr(self):
        self.assertTrue(csr(np.array([0, 2, 2, 5]), 3, 5))
        self.assertFalse(csr(np.array([0, 3, 2, 5]), 3, 5))            # decreasing
        self.assertFalse(csr(np.array([1, 2, 2, 5]), 3, 5))            # doesn't start at 0
        self.assertFalse(csr(np.array([0, 2, 2, 4]), 3, 5))            # doesn't end at m
        self.assertFalse(csr(np.array([0, 2, 5]), 3, 5))               # wrong length
        self.assertFalse(csr(np.array([0, 1 << 36, 2, 5], np.uint64), 3, 5))   # unsigned hides the drop

    def test_finite(self):
        self.assertTrue(finite(np.array([0.0, 5.0]), 0, 10))
        for bad in (np.array([np.nan]), np.array([np.inf]), np.array([11.0]), np.array([-1.0]), np.array([1], np.int64)):
            self.assertFalse(finite(bad, 0, 10), bad)


class GraphCheckTest(unittest.TestCase):
    def test_good_graph_passes(self):
        self.assertTrue(graph_ok(tiny_graph()))

    def tampered(self, **changes):
        g = tiny_graph()
        for k, f in changes.items():
            setattr(g, k, f(getattr(g, k)))
        return graph_ok(g)

    def test_tampered_graphs_fail(self):
        def bump(i, v):
            def f(a):
                a = a.copy()
                a[i] = v
                return a
            return f
        cases = {
            "r_indptr interior beyond E": dict(r_indptr=bump(3, 1 << 36)),
            "r_indptr not starting at 0": dict(r_indptr=bump(0, 1)),
            "unsigned f_indptr": dict(f_indptr=lambda a: bump(1, 1 << 36)(a.astype(np.uint64))),
            "f_indices out of range": dict(f_indices=bump(0, 8)),
            "rperm out of range": dict(rperm=bump(0, 10 ** 6)),
            "negative cell": dict(cell=bump(0, -1)),
            "node_cell out of range": dict(node_cell=bump(0, 4)),
            "r_way out of range": dict(r_way=bump(0, 1)),
            "charger node out of range": dict(st_node=bump(0, 8)),
            "NaN temperature": dict(temps=lambda a: np.where(np.arange(a.size).reshape(a.shape) == 0, np.nan, a)),
            "infinite temperature": dict(temps=lambda a: a + np.inf),
            "1-D temperatures": dict(temps=lambda a: a.ravel()),
            "NaN miles": dict(miles=bump(0, np.nan)),
            "negative climb": dict(up=bump(0, -5.0)),
            "short r_len": dict(r_len=lambda a: a[:-1]),
        }
        for name, ch in cases.items():
            self.assertFalse(self.tampered(**ch), name)


class CoreCacheTest(unittest.TestCase):
    """A tampered core.npz must be rebuilt, not loaded."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "core.npz"
        self.g = tiny_graph()
        self.prot = np.zeros(self.g.N, bool)
        self.prot[[0, 4]] = True
        core = build_core(self.g.N, self.g.f_indptr, self.g.f_indices, self.prot, self.path, 1.0)
        self.fields = {k: getattr(core, k) for k in core.FIELDS}

    def tearDown(self):
        self.tmp.cleanup()

    def reload_with(self, **changes):
        np.savez(self.path, graph_mtime=1.0, **{**self.fields, **changes})
        core = build_core(self.g.N, self.g.f_indptr, self.g.f_indices, self.prot, self.path, 1.0)
        return core

    def test_untouched_cache_is_valid(self):
        self.assertTrue(self.reload_with().valid(self.g.N, len(self.g.f_indices)))

    def test_tampered_caches_are_rebuilt(self):
        f = self.fields
        ip = f["f_indptr"].astype(np.uint64)
        ip[1] = 1 << 36
        cases = {
            "short f_indices/f_eid": dict(f_indices=f["f_indices"][:-1], f_eid=f["f_eid"][:-1]),
            "short occ arrays": dict(occ_chain=f["occ_chain"][:-1], occ_pos=f["occ_pos"][:-1]),
            "unsigned f_indptr": dict(f_indptr=ip),
            "cu out of range (Core() itself indexes)": dict(cu=f["cu"] + 10 ** 6),
            "core_of not inverse of core_full": dict(core_full=f["core_full"][::-1].copy()),
        }
        for name, ch in cases.items():
            core = self.reload_with(**ch)
            # the rebuilt core is the original one again
            for k in ("f_indices", "f_indptr", "occ_chain", "cu", "core_full"):
                np.testing.assert_array_equal(getattr(core, k), f[k], err_msg=name)
            self.assertTrue(core.valid(self.g.N, len(self.g.f_indices)), name)


class CCHStructureTest(unittest.TestCase):
    @staticmethod
    def structure(up_lists):
        K = len(up_lists)
        up_first = np.zeros(K + 1, np.int64)
        up_first[1:] = np.cumsum([len(u) for u in up_lists])
        up_head = np.array([z for u in up_lists for z in u], np.int32)
        parent = np.array([u[0] if u else -1 for u in up_lists], np.int64)
        return K, np.arange(K), up_first, up_head, parent

    def test_chordal_structure_passes(self):
        # 0 -> {1, 3}; 1 -> {2, 3}; 2 -> {3}: up(0) minus its parent ({3}) is inside up(1)
        self.assertTrue(_valid_structure(*self.structure([[1, 3], [2, 3], [3], []])))

    def test_non_chordal_structure_fails(self):
        # up(0) = [1, 3] but up(1) = [2]: customization would scan past up(1) looking for 3
        self.assertFalse(_valid_structure(*self.structure([[1, 3], [2], [3], []])))

    def test_unsigned_parent_fails(self):
        K, order, up_first, up_head, parent = self.structure([[1, 3], [2, 3], [3], []])
        self.assertFalse(_valid_structure(K, order, up_first, up_head, parent.astype(np.uint64)))


if __name__ == "__main__":
    unittest.main()
