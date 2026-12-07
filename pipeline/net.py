"""HTTP downloads for the pipeline, with size limits and complete-or-nothing files.

- Every response is read as a stream and refused once it passes a per-source size limit. The count is
  taken after any decompression (requests decodes gzip or deflate whenever the server sends it, even
  though we ask for none), so a broken or hostile server can't fill the memory or the disk.
- Files are written as "<name>.part" and renamed only once they're complete (and pass an optional
  check), so an interrupted download never leaves a half-written file that a later run would trust.
- Requests that carry the API key don't follow redirects: requests drops an Authorization header when a
  redirect leads to another host, but it forwards custom headers such as X-Api-Key.
"""
import os
from pathlib import Path

import requests

CHUNK = 1 << 22


def _open(url, limit, headers, params, timeout, redirects):
    r = requests.get(url, params=params, headers={"Accept-Encoding": "identity", **(headers or {})},
                     timeout=timeout, stream=True, allow_redirects=redirects)
    try:
        if 300 <= r.status_code < 400:
            raise RuntimeError(f"{url} answered with a redirect ({r.status_code}); not following it")
        r.raise_for_status()
        n = r.headers.get("Content-Length", "")
        if n.isascii() and n.isdigit() and int(n) > limit:
            raise RuntimeError(f"{url} is larger than expected ({int(n):,} bytes)")
        return r
    except BaseException:
        r.close()
        raise


def _chunks(r, url, limit):
    got = 0
    for chunk in r.iter_content(CHUNK):
        got += len(chunk)
        if got > limit:
            raise RuntimeError(f"{url} is larger than expected (over {limit:,} bytes)")
        yield chunk


def get_bytes(url, limit, headers=None, params=None, timeout=300, redirects=True):
    """The body of url (at most `limit` bytes)."""
    with _open(url, limit, headers, params, timeout, redirects) as r:
        return b"".join(_chunks(r, url, limit))


def get_file(url, path, limit, headers=None, params=None, timeout=300, redirects=True, check=None):
    """Stream url into path (at most `limit` bytes). check(part_path), if given, runs on the finished
    download and raises to reject it; path only appears once the download is complete and accepted."""
    path = Path(path)
    part = path.with_name(path.name + ".part")
    try:
        with _open(url, limit, headers, params, timeout, redirects) as r, open(part, "wb") as f:
            for chunk in _chunks(r, url, limit):
                f.write(chunk)
        if check is not None:
            check(part)
        os.replace(part, path)
    finally:
        part.unlink(missing_ok=True)
    return path.stat().st_size


def save(path, data):
    """Write bytes to path all at once: a .part file renamed into place."""
    path = Path(path)
    part = path.with_name(path.name + ".part")
    try:
        part.write_bytes(data)
        os.replace(part, path)
    finally:
        part.unlink(missing_ok=True)
