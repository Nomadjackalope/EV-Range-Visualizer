"""Pickle-free string tables.

NumPy can only store Python strings of varying length as object arrays, and loading those needs
``allow_pickle=True``, which runs arbitrary code from a tampered file. Road names are therefore
stored as one UTF-8 byte array plus offsets, which loads as plain numbers.
"""
from pathlib import Path

import numpy as np


def pack(strings):
    """Turn a sequence of str into (utf8 bytes as uint8, offsets as int64 with len(strings) + 1 entries)."""
    data = [str(s).encode("utf-8") for s in strings]
    off = np.zeros(len(data) + 1, np.int64)
    if data:
        off[1:] = np.cumsum([len(b) for b in data])
    return np.frombuffer(b"".join(data), np.uint8).copy(), off


class StringTable:
    """Read-only list of strings backed by packed UTF-8 bytes and offsets."""

    def __init__(self, utf8, offsets):
        utf8 = np.asarray(utf8, np.uint8)
        offsets = np.asarray(offsets, np.int64)
        # structural checks: a corrupt file should fail loudly here, not return garbage later
        if offsets.ndim != 1 or len(offsets) < 1 or offsets[0] != 0 or offsets[-1] != len(utf8) \
                or np.any(np.diff(offsets) < 0):
            raise ValueError("string table offsets are inconsistent")
        self._bytes = utf8.tobytes()
        self._off = offsets

    def __len__(self):
        return len(self._off) - 1

    def __getitem__(self, i):
        i = int(i)
        if not 0 <= i < len(self):
            raise IndexError(i)
        return self._bytes[self._off[i]:self._off[i + 1]].decode("utf-8", errors="replace")


def save(path, strings):
    """Write strings to an .npz file that loads without pickle."""
    utf8, off = pack(strings)
    np.savez(path, utf8=utf8, offsets=off)


def load(path):
    """Load a StringTable saved by save() (never unpickles)."""
    with np.load(Path(path), allow_pickle=False) as z:
        return StringTable(z["utf8"], z["offsets"])
