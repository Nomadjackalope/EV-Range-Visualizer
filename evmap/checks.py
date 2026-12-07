"""Structural checks for arrays loaded from disk before numba kernels index with them.

The kernels do not bounds-check, so every index array read from a cache or build file must be a 1-D
signed-integer array whose values lie in range, and every CSR offset array must start at 0, end at the
edge count and never decrease. Unsigned arrays are refused outright: their differences wrap around
instead of going negative, which would hide a decreasing offset array, and -1 sentinels in them become
huge positive indexes.
"""
import numpy as np


def index_array(a, n=None):
    """True if a is a 1-D signed-integer array (of length n, if given)."""
    a = np.asarray(a)
    return a.ndim == 1 and a.dtype.kind == "i" and (n is None or len(a) == n)


def within(a, lo, hi):
    """True if a is an index array whose values all lie in [lo, hi)."""
    if not index_array(a):
        return False
    return len(a) == 0 or (int(a.min()) >= lo and int(a.max()) < hi)


def csr(ip, n, m):
    """True if ip is a CSR offset array for n rows and m entries: n + 1 entries from 0 to m, never decreasing."""
    return (index_array(ip, n + 1) and int(ip[0]) == 0 and int(ip[-1]) == m
            and not np.any(np.diff(ip) < 0))


def finite(a, lo=-np.inf, hi=np.inf):
    """True if a is a floating-point array whose values are all finite and inside [lo, hi]."""
    a = np.asarray(a)
    return a.dtype.kind == "f" and bool(np.all(np.isfinite(a))) and (a.size == 0 or (a.min() >= lo and a.max() <= hi))
