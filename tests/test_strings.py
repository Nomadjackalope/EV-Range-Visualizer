"""Pickle-free string tables (road names)."""
import tempfile
import unittest
from pathlib import Path

import numpy as np

from evmap import strings


class StringTables(unittest.TestCase):
    def test_round_trip(self):
        names = ["", "Main Street", "I 90", "Chemin du Lac-Témiscouata", "道路", "x" * 1000]
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "names.npz"
            strings.save(p, names)
            t = strings.load(p)
        self.assertEqual(len(t), len(names))
        self.assertEqual([t[i] for i in range(len(t))], names)

    def test_empty(self):
        t = strings.StringTable(*strings.pack([]))
        self.assertEqual(len(t), 0)

    def test_index_checked(self):
        t = strings.StringTable(*strings.pack(["a", "b"]))
        for bad in (-1, 2, 10**12):
            with self.assertRaises(IndexError):
                t[bad]

    def test_corrupt_offsets_rejected(self):
        utf8, off = strings.pack(["abc", "de"])
        for bad in (np.array([0, 4, 2, 5]), np.array([1, 3, 5]), np.array([0, 3, 99]), np.array([], np.int64)):
            with self.assertRaises(ValueError):
                strings.StringTable(utf8, bad)

    def test_never_unpickles(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "evil.npz"
            np.savez(p, utf8=np.array([object()], dtype=object), offsets=np.array([0, 1]))
            with self.assertRaises(ValueError):          # numpy refuses object arrays without allow_pickle
                strings.load(p)


if __name__ == "__main__":
    unittest.main()
