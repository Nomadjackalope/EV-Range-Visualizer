"""HTTP security checks, run against a real server on a free port with a stand-in model."""
import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path

import numpy as np

from evmap.scenario import ScenarioError
from evmap.web import AppServer, StaticFiles
from tests.test_scenario import good


class FakeJob:
    def __init__(self, i, sc):
        self.id, self.sc = i, sc
        self.done, self.error, self.preview = True, None, None
        self.result = ({"tier_miles": [1, 2, 3, 4, 5, 6]}, np.arange(5, dtype=np.uint8))

    def status(self):
        return dict(stage="Done", pct=100.0, done=True, error=None, preview=False)


class FakeJobs:
    def __init__(self):
        self.jobs, self.started = {}, []

    def start(self, sc):
        job = FakeJob(len(self.started) + 1, sc)
        self.started.append(sc)
        self.jobs[job.id] = job
        return job

    def get(self, i):
        return self.jobs.get(i)


class FakeModel:
    stations = [{}] * 1000

    def explain(self, edge):
        if edge >= 100:
            raise ScenarioError("unknown road piece")
        if edge == 99:
            raise RuntimeError("secret internal detail C:\\Users\\someone")
        return {"road": "Main St", "edge": edge}


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        web, data = root / "web", root / "data"
        (data / "chunks").mkdir(parents=True)
        web.mkdir()
        (web / "index.html").write_text("<!doctype html><title>t</title>")
        (web / "app.js").write_text("// app")
        (web / ".hidden.js").write_text("secret")
        (web / "notes.txt").write_text("secret")
        (data / "stations.json").write_text("[]")
        (data / "chunks" / "r_1.bin").write_bytes(b"\x00" * 8)
        (root / "server.py").write_text("SECRET = 1")             # outside the served folders
        cls.jobs = FakeJobs()
        cls.srv = AppServer(0, FakeModel(), cls.jobs, StaticFiles(web, data))
        cls.port = cls.srv.port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.tmp.cleanup()

    def request(self, method, path, body=None, headers=None):
        h = {"Host": f"localhost:{self.port}"}
        h.update(headers or {})
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for k, v in h.items():
            if v is not None:
                c.putheader(k, v)
        data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
        if data is not None and "Content-Length" not in h:
            c.putheader("Content-Length", str(len(data)))
        c.endheaders(data)
        r = c.getresponse()
        out = r.status, dict(r.getheaders()), r.read()
        c.close()
        return out

    def post(self, body, **headers):
        h = {"Content-Type": "application/json"}
        h.update(headers)
        return self.request("POST", "/api/compute", body, h)

    # ---------------------------------------------------------------- static files

    def test_serves_page_with_security_headers(self):
        status, h, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"<title>", body)
        self.assertEqual(h["X-Content-Type-Options"], "nosniff")
        self.assertIn("default-src 'none'", h["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'", h["Content-Security-Policy"])
        self.assertEqual(h["X-Frame-Options"], "DENY")
        self.assertNotIn("Python", h.get("Server", ""))
        self.assertEqual(self.request("GET", "/data/chunks/r_1.bin")[0], 200)

    def test_path_traversal_and_unlisted_files(self):
        for path in ("/../server.py", "/%2e%2e/server.py", "/data/../server.py", "/data/..%2f..%2fserver.py",
                     "/data/chunks/../../server.py", "/data/%2e%2e/%2e%2e/server.py", "/..%5cserver.py",
                     "/data/chunks%5c..%5c..%5cserver.py", "/C:/Windows/win.ini", "/data/C:%5cWindows%5cwin.ini",
                     "/app.js::$DATA", "/app.js%00.html", "/.hidden.js", "/notes.txt", "/data/", "/data",
                     "//etc/passwd", "/data//chunks/r_1.bin", "/chunks/r_1.bin", "/CON.js", "/data/nul.json"):
            status, _, body = self.request("GET", path)
            self.assertEqual(status, 404, path)
            self.assertNotIn(b"SECRET", body)

    def test_other_sites_cannot_load_files(self):
        # an img/script/fetch from another site's page: refused (the browser would hide it, but not the work)
        for site in ("cross-site", "same-site"):
            h = {"Sec-Fetch-Site": site, "Sec-Fetch-Mode": "no-cors"}
            self.assertEqual(self.request("GET", "/data/chunks/r_1.bin", headers=h)[0], 403, site)
        # following a link to the map from another site still works, and so does the page's own loading
        h = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"}
        self.assertEqual(self.request("GET", "/", headers=h)[0], 200)
        h = {"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors"}
        self.assertEqual(self.request("GET", "/data/chunks/r_1.bin", headers=h)[0], 200)

    def test_builtin_error_pages_have_security_headers(self):
        for method in ("HEAD", "OPTIONS", "PUT"):
            status, h, _ = self.request(method, "/")
            self.assertEqual(status, 501, method)
            self.assertIn("default-src 'none'", h.get("Content-Security-Policy", ""), method)
            self.assertEqual(h.get("X-Frame-Options"), "DENY", method)

    def test_dns_rebinding_host_header(self):
        for host in ("evil.example", f"evil.example:{self.port}", "localhost", f"localhost:{self.port + 1}", None):
            self.assertEqual(self.request("GET", "/", headers={"Host": host})[0], 400, host)
        self.assertEqual(self.request("GET", "/", headers={"Host": f"127.0.0.1:{self.port}"})[0], 200)

    # ---------------------------------------------------------------- API: cross-site and input checks

    def test_compute_accepts_the_page_request(self):
        status, _, body = self.post(good(), Origin=f"http://localhost:{self.port}", **{"Sec-Fetch-Site": "same-origin"})
        self.assertEqual(status, 200, body)
        self.assertIn("job", json.loads(body))
        self.assertEqual(self.jobs.started[-1]["chargers"]["exclude"], [3, 5])     # the validated copy

    def test_cross_site_requests_refused(self):
        n = len(self.jobs.started)
        self.assertEqual(self.post(good(), Origin="https://evil.example")[0], 403)
        self.assertEqual(self.post(good(), **{"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.post(good(), **{"Sec-Fetch-Site": "same-site"})[0], 403)
        self.assertEqual(self.request("GET", "/api/progress?job=1", headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        # a plain HTML form / no-preflight fetch can only send text/plain or form encodings
        for ct in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data", None):
            self.assertEqual(self.request("POST", "/api/compute", good(), {"Content-Type": ct})[0], 415, ct)
        self.assertEqual(len(self.jobs.started), n)

    def test_body_limits(self):
        self.assertEqual(self.post(b"x" * 300_000)[0], 413)
        self.assertEqual(self.post(b"{}", **{"Content-Length": "abc"})[0], 411)
        self.assertEqual(self.post(b"{}", **{"Content-Length": "-5"})[0], 411)
        self.assertEqual(self.post(b"{}", **{"Content-Length": "²"})[0], 411)     # "²".isdigit() is True
        # a JSON integer too big for a float: a clean 400, not a dropped connection
        self.assertEqual(self.post(b'{"vehicle":{"usable_kwh":1' + b"0" * 400 + b"}}")[0], 400)
        self.assertEqual(self.post(b"{not json")[0], 400)
        self.assertEqual(self.post(b"\xff\xfe\x00")[0], 400)
        # deeply nested JSON under the size limit: rejected cleanly (RecursionError), not a crash
        self.assertEqual(self.post(b"[" * 100000 + b"]" * 100000)[0], 400)
        self.assertEqual(self.request("GET", "/")[0], 200)                 # server still fine

    def test_invalid_scenario_message(self):
        raw = good()
        raw["vehicle"]["usable_kwh"] = 1e308
        status, _, body = self.post(raw)
        self.assertEqual(status, 400)
        self.assertIn("vehicle.usable_kwh", json.loads(body)["error"])
        self.assertEqual(self.post(json.dumps(raw).replace("1e+308", "NaN").encode())[0], 400)
        self.assertEqual(self.post(json.dumps(raw).replace("1e+308", "Infinity").encode())[0], 400)

    def test_query_parameters(self):
        self.assertEqual(self.request("GET", "/api/explain?edge=5")[0], 200)
        for q in ("edge=-1", "edge=1.5", "edge=abc", "edge=", "edge=1&edge=2", "edge=99999999999999999999", "",
                  "edge=%C2%B2", "edge=%D9%A3", "edge=+5", "edge=%205"):
            self.assertEqual(self.request("GET", "/api/explain?" + q)[0], 400, q)
        self.assertEqual(self.request("GET", "/api/explain?edge=100")[0], 400)
        for q in ("job=abc", "job=-1", "job=", "job=999"):
            self.assertEqual(self.request("GET", "/api/progress?" + q)[0], 404, q)
        self.assertEqual(self.request("GET", "/api/explain?" + "&".join(f"a{i}=1" for i in range(20)))[0], 400)
        self.assertEqual(self.request("GET", "/api/explain?edge=1&x=" + "y" * 5000)[0], 414)
        self.assertEqual(self.request("GET", "/api/nothing")[0], 404)

    def test_internal_errors_are_not_leaked(self):
        status, _, body = self.request("GET", "/api/explain?edge=99")
        self.assertEqual(status, 500)
        self.assertNotIn(b"secret", body)
        self.assertNotIn(b"Users", body)

    def test_result_format(self):
        status, _, body = self.post(good())
        job = json.loads(body)["job"]
        status, h, body = self.request("GET", f"/api/result?job={job}")
        self.assertEqual(status, 200)
        n = int.from_bytes(body[:4], "little")
        self.assertEqual(json.loads(body[4:4 + n])["tier_miles"][0], 1)
        self.assertEqual(h["Content-Type"], "application/octet-stream")


if __name__ == "__main__":
    unittest.main()
