"""Download the Geofabrik .osm.pbf extract for every state/province in config.OSM_FILES that's missing.

    python pipeline/download_osm.py              fetch the extracts you don't have yet
    python pipeline/download_osm.py --update     also refresh ones that changed on Geofabrik

Downloads 3 at a time (Geofabrik asks for moderation). Each download is checked against the MD5
checksum Geofabrik publishes next to it, so a truncated or altered file is never used. Without --update,
existing files are left alone; --update also re-checks each one against the current checksum and
downloads it again if it doesn't match.
"""
import concurrent.futures as cf
import hashlib
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config import OSM_FILES, OSM_PATHS, RAW  # noqa: E402
from net import get_bytes, get_file  # noqa: E402

BASE = "https://download.geofabrik.de/north-america/{}-latest.osm.pbf"
MAX_PBF = 10_000_000_000          # largest extract accepted (California is ~1.3 GB)


def expected_md5(url):
    """The checksum Geofabrik publishes at <url>.md5 ("<hex>  <file name>")."""
    text = get_bytes(url + ".md5", 10_000, timeout=60).decode("ascii", errors="replace")
    m = re.match(r"\s*([0-9a-fA-F]{32})(?![0-9a-fA-F])", text)
    if not m:
        raise RuntimeError(f"unexpected checksum file at {url}.md5")
    return m.group(1).lower()


def md5_of(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 22), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch(name, update=False):
    """Download one region's extract if missing (or, with update, changed), verified against its MD5."""
    out = RAW / "osm" / f"{name}-latest.osm.pbf"
    if out.exists() and not update:
        return f"{name}: already have {out.stat().st_size / 1e6:.0f} MB"
    url = BASE.format(OSM_PATHS[name])
    want = expected_md5(url)
    if out.exists() and md5_of(out) == want:
        return f"{name}: already have {out.stat().st_size / 1e6:.0f} MB"

    def check(part):
        if md5_of(part) != want:
            raise RuntimeError(f"{name}: download does not match its published checksum")

    get_file(url, out, MAX_PBF, timeout=120, check=check)     # out only appears once it matches
    return f"{name}: {out.stat().st_size / 1e6:.0f} MB"


if __name__ == "__main__":
    args = sys.argv[1:]
    if any(a != "--update" for a in args):
        sys.exit("usage: download_osm.py [--update]")
    (RAW / "osm").mkdir(parents=True, exist_ok=True)
    with cf.ThreadPoolExecutor(3) as ex:
        for msg in ex.map(lambda n: fetch(n, update=bool(args)), OSM_FILES):
            print(msg, flush=True)
