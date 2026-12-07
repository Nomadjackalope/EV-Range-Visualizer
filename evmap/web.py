"""HTTP layer: the JSON API, the static files, and the security checks in front of both.

The server only listens on 127.0.0.1, but any web page open in the same browser can still send requests
to it (cross-site request forgery), and a hostile domain can point its DNS at 127.0.0.1 to read responses
(DNS rebinding). So every request must name this server in its Host header, API calls must come from the
map's own page, the compute call must be a JSON POST (which a foreign page cannot send without a CORS
preflight, which this server never approves), and bodies are size-limited and validated.

API
  POST /api/compute            scenario JSON -> {"job": id}   (starts a background job; cancels the previous)
  GET  /api/progress?job=id    -> {"stage", "pct", "done", "error", "preview"}
  GET  /api/result?job=id      -> binary: [u32 json_len][json][pad to 4][u8 code per road piece]
  GET  /api/explain?edge=i     -> JSON details + paths for road piece i in the last finished scenario
Static
  /            -> web/            (index.html, app.js, style.css)
  /data/...    -> data/build/web/ (or its local mirror): geometry, chunks, chargers, vehicles
"""
import email.utils
import json
import re
import shutil
import struct
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from .logs import Progress, log
from .scenario import MAX_BODY_BYTES, ScenarioError, validate

# Only these file types are ever served, with these content types.
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
    ".bin": "application/octet-stream",
}
# A static path: plain name segments (letters, digits, _ . -), none starting with a dot. This excludes
# "..", hidden files, backslashes, drive letters, alternate data streams (":") and NUL bytes.
SAFE_PATH = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*(/[A-Za-z0-9_-][A-Za-z0-9_.-]*)*")
MAX_QUERY = 2048                 # longest accepted URL query string

# Third-party files the page may load, as exact URLs or path prefixes rather than whole hosts: unpkg serves
# every npm package and s3.amazonaws.com every public bucket, so allowing the hosts would let injected
# markup pull in anyone's script or send data anywhere. Keep in sync with web/index.html (library
# versions and their integrity hashes) and the map style in web/app.js (tile URLs).
LIBRARIES = {
    "script": ("https://unpkg.com/maplibre-gl@5.24.1/dist/maplibre-gl.js", "https://unpkg.com/deck.gl@9.1.0/dist.min.js"),
    "style": ("https://unpkg.com/maplibre-gl@5.24.1/dist/maplibre-gl.css",),
}
# The basemap host serves only map styles, tiles, fonts and icons, so the whole host is allowed (its style
# names versioned paths that change with each tile release).
TILES = ("https://tiles.openfreemap.org/",                                      # OpenFreeMap basemap (OSM)
         "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/")            # terrain (hillshade)
CSP = "; ".join([
    "default-src 'none'",
    "script-src 'self' " + " ".join(LIBRARIES["script"]),
    "style-src 'self' " + " ".join(LIBRARIES["style"]),
    "img-src 'self' data: blob: " + " ".join(TILES),
    "connect-src 'self' " + " ".join(TILES),
    "worker-src blob:",               # MapLibre builds its worker from the (hashed) bundle
    "child-src blob:",
    "frame-src 'none'",               # otherwise frames fall back to child-src and blob: would be allowed
    "base-uri 'none'",
    "form-action 'none'",
    "frame-ancestors 'none'",
    "object-src 'none'",
])
SECURITY_HEADERS = (
    ("Content-Security-Policy", CSP),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
)


class StaticFiles:
    """Where /data/ is served from. Starts on the project folder and switches to a local-disk mirror."""

    def __init__(self, webdir, data_dir):
        self.webdir = Path(webdir)
        self.data_dir = Path(data_dir)

    def mirror(self, dst):
        """Copy the map's data files to the local disk (the project may sit on a network share), then
        serve from there. An existing copy is served right away and refreshed if the build changed."""
        src = self.data_dir
        t = time.time()
        if (dst / "ok").exists():
            self.data_dir = dst
        try:
            todo = []
            for f in src.rglob("*"):
                if not f.is_file():
                    continue
                g = dst / f.relative_to(src)
                st = f.stat()
                if g.exists() and g.stat().st_size == st.st_size and int(g.stat().st_mtime) == int(st.st_mtime):
                    continue
                todo.append((f, g, st.st_size))
            if todo:
                total = sum(x[2] for x in todo)
                self.data_dir = src
                log(f"map files: copying {len(todo):,} files ({total / 1e6:,.0f} MB) to the local disk; "
                    f"roads load from the project folder until it's done")
                pr = Progress("map files")
                got = 0
                for i, (f, g, size) in enumerate(todo):
                    g.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(f, g)
                    got += size
                    if i % 50 == 0 or i == len(todo) - 1:
                        pr.update(got / total, f"{got / 1e6:,.0f} of {total / 1e6:,.0f} MB")
                pr.done(f"map files: copied to {dst} in {time.time() - t:.0f}s")
            else:
                log("map files: local copy is up to date")
            (dst / "ok").write_text("ok")
            self.data_dir = dst
        except OSError as e:
            log(f"map files: could not copy them locally ({e}); serving from {src}")
            self.data_dir = src

    def start_mirror(self, dst):
        threading.Thread(target=self.mirror, args=(Path(dst),), daemon=True).start()

    def resolve(self, url_path):
        """Map a URL path to a servable file, or None. Never leaves the two served folders."""
        if url_path.startswith("/data/"):
            base, rel = self.data_dir, unquote(url_path[len("/data/"):])
        else:
            base, rel = self.webdir, unquote(url_path.lstrip("/")) or "index.html"
            if "/" in rel:                        # web/ is flat; only /data/ has subfolders
                return None
        if not SAFE_PATH.fullmatch(rel) or Path(rel).suffix not in CONTENT_TYPES:
            return None
        f = base / rel
        try:
            return f if f.is_file() else None
        except (OSError, ValueError):
            return None


class AppServer(ThreadingHTTPServer):
    allow_reuse_address = False      # on Windows, reuse would let two servers share the port silently
    daemon_threads = True

    def __init__(self, port, model, jobs, static):
        """Listen on 127.0.0.1:port (0 picks a free port, for tests)."""
        self.model, self.jobs, self.static = model, jobs, static
        super().__init__(("127.0.0.1", port), Handler)
        self.port = self.server_address[1]
        self.hosts = {f"localhost:{self.port}", f"127.0.0.1:{self.port}"}
        self.origins = {f"http://{h}" for h in self.hosts}


DIGITS = re.compile(r"[0-9]{1,12}")   # ASCII only: str.isdigit() also accepts "²", which int() rejects


def _one_int(q, key):
    """The single non-negative integer query parameter `key`, or None."""
    v = q.get(key)
    if not v or len(v) != 1 or not DIGITS.fullmatch(v[0]):
        return None
    return int(v[0])


class Handler(BaseHTTPRequestHandler):
    server_version = "EVRangeRisk"   # don't advertise the Python version
    sys_version = ""
    timeout = 60                     # seconds a client may stall mid-request

    def log_message(self, fmt, *args):
        pass

    # ------------------------------------------------------------------ responses

    def end_headers(self):
        """Every response gets the security headers, including http.server's own error pages (bad
        request lines, unsupported methods, oversized headers), which don't go through _send."""
        for k, v in SECURITY_HEADERS:
            self.send_header(k, v)
        super().end_headers()

    def _send(self, code, body, ctype="application/json", headers=(), cache="no-store"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj).encode())

    def _error(self, code, msg):
        self._json({"error": msg}, code)

    # ------------------------------------------------------------------ request checks

    def _host_ok(self):
        """The Host header names this server (blocks DNS rebinding)."""
        return (self.headers.get("Host") or "").lower() in self.server.hosts

    def _same_origin(self):
        """The request comes from the map's own page (blocks cross-site requests)."""
        site = self.headers.get("Sec-Fetch-Site")
        if site is not None and site not in ("same-origin", "none"):
            return False
        origin = self.headers.get("Origin")
        return origin is None or origin.lower() in self.server.origins

    def _foreign_subresource(self):
        """Another site's page is loading one of our files (an img, script or fetch, not a link the user
        followed). The browser hides the response from it anyway (CORP), but the server would still read
        and send the file, e.g. the 69 MB geometry over and over."""
        return (self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site")
                and self.headers.get("Sec-Fetch-Mode") != "navigate")

    # ------------------------------------------------------------------ GET

    def do_GET(self):
        if not self._host_ok():
            return self._error(400, "unexpected Host header")
        u = urlparse(self.path)
        if len(u.query) > MAX_QUERY:
            return self._error(414, "query too long")
        if u.path.startswith("/api/"):
            if not self._same_origin():
                return self._error(403, "cross-site request refused")
            try:
                q = parse_qs(u.query, max_num_fields=8)
            except ValueError:
                return self._error(400, "too many query parameters")
            try:
                return self._api_get(u.path, q)
            except ScenarioError as e:
                return self._error(400, str(e))
            except Exception:
                traceback.print_exc()
                return self._error(500, "internal error; see the server window")
        if self._foreign_subresource():
            return self._error(403, "cross-site request refused")
        return self._static(u.path)

    def _api_get(self, path, q):
        if path == "/api/explain":
            edge = _one_int(q, "edge")
            if edge is None:
                return self._error(400, "edge must be a road piece number")
            return self._json(self.server.model.explain(edge))
        if path in ("/api/progress", "/api/result"):
            jid = _one_int(q, "job")
            job = self.server.jobs.get(jid) if jid is not None else None
            if job is None:
                return self._error(404, "unknown job")
            if path == "/api/progress":
                return self._json(job.status())
            if q.get("preview"):
                if job.preview is None:
                    return self._error(409, "no preview")
                meta, code = job.preview
            else:
                if not job.done or job.error:
                    return self._error(409, job.error or "not finished")
                meta, code = job.result
            j = json.dumps(meta).encode()
            pad = (-(4 + len(j))) % 4
            # no compression: the server only listens on this PC, where gzip costs more than it saves
            body = struct.pack("<I", len(j)) + j + b" " * pad + code.tobytes()
            return self._send(200, body, "application/octet-stream")
        return self._error(404, "unknown API call")

    def _static(self, path):
        """Serve a file from web/ or the map data, revalidated with Last-Modified (the big geometry is
        only downloaded again when it changes)."""
        f = self.server.static.resolve(path)
        if f is None:
            return self._send(404, b"not found", "text/plain; charset=utf-8")
        mtime = int(f.stat().st_mtime)
        lm = email.utils.formatdate(mtime, usegmt=True)
        ims = self.headers.get("If-Modified-Since")
        if ims:
            try:
                if int(email.utils.parsedate_to_datetime(ims).timestamp()) >= mtime:
                    self.send_response(304)
                    self.send_header("Last-Modified", lm)
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    return
            except (TypeError, ValueError, OverflowError):
                pass
        self._send(200, f.read_bytes(), CONTENT_TYPES[f.suffix], [("Last-Modified", lm)], cache="no-cache")

    # ------------------------------------------------------------------ POST

    def do_POST(self):
        if not self._host_ok():
            return self._error(400, "unexpected Host header")
        if not self._same_origin():
            return self._error(403, "cross-site request refused")
        if urlparse(self.path).path != "/api/compute":
            return self._error(404, "unknown API call")
        # a JSON content type forces a CORS preflight for any cross-site sender, which is never approved
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            return self._error(415, "send the scenario as application/json")
        n = self.headers.get("Content-Length") or ""
        if not DIGITS.fullmatch(n):
            return self._error(411, "Content-Length required")
        n = int(n)
        if n > MAX_BODY_BYTES:
            return self._error(413, "scenario too large")
        try:
            raw = json.loads(self.rfile.read(n).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            return self._error(400, "the scenario is not valid JSON")
        try:
            sc = validate(raw, len(self.server.model.stations))
            return self._json({"job": self.server.jobs.start(sc).id})
        except ScenarioError as e:
            return self._error(400, str(e))
        except Exception:
            traceback.print_exc()
            return self._error(500, "internal error; see the server window")
