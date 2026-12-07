"""EV range-risk map: local web server.

    .venv\\Scripts\\python server.py              then open http://localhost:8765
    .venv\\Scripts\\python server.py --highways   the highways-only build (data/build_highways/, ~1/10 the memory)

Set the PORT environment variable to use another port. The server only accepts connections from this
computer (127.0.0.1). The code lives in the evmap package; see evmap/web.py for the API.
"""
import argparse
import os
from pathlib import Path

from evmap.jobs import Jobs
from evmap.logs import log
from evmap.model import Model
from evmap.web import AppServer, StaticFiles

ROOT = Path(__file__).resolve().parent
BUILD = ROOT / "data" / "build"
HIGHWAYS_BUILD = ROOT / "data" / "build_highways"
DEFAULT_PORT = 8765


def main():
    ap = argparse.ArgumentParser(description="EV range-risk map server")
    ap.add_argument("--highways", action="store_true",
                    help="serve the highways-only build (python pipeline/build_graph.py --highways)")
    build = HIGHWAYS_BUILD if ap.parse_args().highways else BUILD
    if not (build / "graph.npz").exists():
        hint = " --highways" if build == HIGHWAYS_BUILD else ""
        raise SystemExit(f"{build / 'graph.npz'} is missing. Build it with  python pipeline/build_graph.py{hint}")
    port_text = os.environ.get("PORT", str(DEFAULT_PORT))
    if not (port_text.isascii() and port_text.isdigit()) or not 1024 <= int(port_text) <= 65535:
        raise SystemExit(f"PORT must be a number from 1024 to 65535, not {port_text!r}")
    port = int(port_text)
    log("EV range-risk map server starting" + (" (highways-only build)" if build == HIGHWAYS_BUILD else ""))
    model = Model(build)
    static = StaticFiles(ROOT / "web", build / "web")
    static.start_mirror(model.cache_dir / "web")
    try:
        srv = AppServer(port, model, Jobs(model), static)
    except OSError:
        raise SystemExit(f"Port {port} is already in use - is the map server already running? "
                         f"Open http://localhost:{port} or stop the other server first.")
    log(f"EV range-risk map ready at http://localhost:{port}  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("stopped")


if __name__ == "__main__":
    main()
