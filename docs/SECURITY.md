# Security review

Two reviews of the whole project (server, routing kernels, web page, data pipeline) before publishing,
with the fixes made, both in December 2026. The second one re-checked every fix of the first and found
findings 19–33. [FUNCTIONS.md](FUNCTIONS.md) covers every function with its security impact.

## What the app is, and who could attack it

The map server runs on your own computer, holds about 20 GB of road data in memory, and listens on
127.0.0.1 only. It has no accounts and no secrets: everything it serves comes from public datasets. The
realistic attackers are:

| Attacker | How they could reach the app | What they could try |
|---|---|---|
| **Any web page open in the same browser** | Browsers let pages send requests to `localhost` | Start heavy jobs, cancel yours, read data via DNS rebinding |
| **Whoever edits third-party data** | OpenStreetMap and Open Charge Map entries (anyone can edit) and AFDC charger records end up in the page | Inject HTML or script (stored XSS) |
| **A compromised CDN or download** | The page loads MapLibre and deck.gl from unpkg; the pipeline downloads OSM, AFDC, Open Charge Map, PRISM, CHELSA and EPA data | Run script in the page; plant a malicious data file |
| **A tampered data or cache file** | Someone hands you a prebuilt `data/build`, or edits files in the cache folder | Run code on load (pickle), or crash or corrupt memory through bad array indexes |
| **Bad input to the API** | Hand-made requests from the page or a local process | NaN or huge numbers that the unchecked numba kernels index memory with or allocate from |

Out of scope: other user accounts or malware already running on the same computer, which can read the
data and use the API directly anyway.

## Findings and fixes (first review)

Severity: **High** = could run code or corrupt memory; **Medium** = cross-site attack, script injection
or memory exhaustion; **Low** = hardening or information leaks; **Info** = robustness with security
value.

| # | Severity | Finding | Fix |
|---|---|---|---|
| 1 | High | **Unvalidated scenario input reached the numba kernels**, which do no bounds checks. Any JSON was accepted: NaN, infinity, strings, huge values. For example, `usable_kwh = 1e12` made the bucket-queue search try to allocate an array of about 10^15 entries; `month = 30` or a string crashed the job; NaN energies could put garbage keys into the bucket queue. | `evmap/scenario.py` validates every field: type, finiteness, range, fixed choices, and whole numbers where needed. Unknown keys are dropped, nesting depth is capped, and the exclusion list is checked against the charger count. The model only ever sees the clean copy. 31 unit tests cover it. |
| 2 | High | **Pickle deserialization of data files.** Road names were stored as a pickled object array in `graph.npz` (loaded with `allow_pickle=True`), and so were the per-state OSM intermediates. A tampered file, for example a prebuilt dataset shared online, would run arbitrary code when loaded. | Names are now stored as UTF-8 bytes plus offsets (`evmap/strings.py`). The server and pipeline never pass `allow_pickle=True`. (A one-time migration script that still did was removed in the second review: finding 19.) |
| 3 | Medium | **Cross-site request forgery.** Any web page could `POST /api/compute` as a "simple" `text/plain` request, starting 2 GB / multi-second jobs and cancelling yours, and could poll the other API calls. | API calls are refused when `Sec-Fetch-Site` is cross-site or the `Origin` isn't the map. The scenario must be sent as `application/json`, which forces a CORS preflight the server never approves. |
| 4 | Medium | **DNS rebinding.** A hostile domain that resolves to 127.0.0.1 could read every response (data, results, explanations) as if it were the site itself. | Every request must carry `Host: localhost:<port>` or `127.0.0.1:<port>`; anything else gets 400. |
| 5 | Medium | **Stored XSS from third-party data.** Several charger fields (`state`, `access`, last-confirmed date, kW, port counts) and the vehicle dropdown labels went into `innerHTML` unescaped. OSM and AFDC text is controlled by outside editors. | Every interpolated value goes through `esc()` (now also escapes `'`) or is forced to a finite number with `num()`. A strict Content Security Policy is a second layer: no inline scripts, handlers or styles. Tested with injected `<img onerror>` / `<script>` payloads, which render as text. |
| 6 | Medium | **CDN scripts without integrity checks.** A compromised or hijacked unpkg response would run with full access to the page. | `integrity` (SHA-384) and `crossorigin` on both libraries and the stylesheet, at pinned versions. The CSP only allows scripts from the page itself and the two exact library URLs (finding 22). |
| 7 | Medium | **Memory exhaustion via `/api/explain`.** Each trip-mode explanation allocates about 1.8 GB (a 20M-label pool plus a per-node table), and the threaded server ran them in parallel. A negative `edge` silently wrapped around to the end of the array. | Explanations run one at a time (`explain_lock`), and `edge` must be a single non-negative integer inside the road-piece range. |
| 8 | Low | **Static file serving** relied on `..` checks over Windows paths, which have many edge cases: backslashes, `::$DATA` streams, device names, NUL bytes that raised exceptions. | A strict path allowlist: plain name segments, no leading dots, only `.html/.js/.css/.json/.bin`, and no subfolders under `web/`. 21 traversal and edge-case paths are tested. |
| 9 | Low | **Internal error text was sent to the browser** (`str(e)` could include file paths). A non-numeric `job=` raised an unhandled exception. | Only intentional `ScenarioError` messages reach the browser; anything else returns "internal error; see the server window" and logs the traceback locally. Query parameters are parsed defensively. |
| 10 | Low | **No security headers;** the `Server` header advertised the Python version. | Every response sends CSP, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `frame-ancestors 'none'`, `Referrer-Policy: no-referrer` and the cross-origin opener and resource policies (COOP, CORP; there is no COEP, so the page isn't cross-origin isolated). `Server: EVRangeRisk`. (Python's own error pages were missed until finding 29.) |
| 11 | Low | **Unbounded request bodies:** `Content-Length` was trusted as is; a missing or invalid one crashed the handler. | Bodies are capped at 256 KB (413), a length is required (411), JSON content type is required (415), a socket timeout is set, and the query string is limited to 2 KB with at most 8 fields. |
| 12 | Low | **Cache files were trusted blindly.** `core.npz`, `cch.npz` and the `.npy` graph copy in `%LOCALAPPDATA%` feed array indexes into unchecked numba code; a corrupt or edited file could read or write out of bounds. | Structural checks on load (array lengths, CSR offsets, index ranges, the CCH's sorted up-lists and parents). A bad cache is rebuilt, or the server stops with instructions. (The checks had gaps until finding 20.) |
| 13 | Low | **API key in the URL.** `download.py` sent `api_key=` in the query string, so it could show up in error messages, logs and proxies. | The key goes in the `X-Api-Key` header. It's read from the `NLR_API_KEY` environment variable and never stored in the repository. |
| 14 | Low | **OSM downloads weren't integrity-checked** (file size only). | Each file is verified against Geofabrik's published MD5 checksum, and a mismatch is deleted. |
| 15 | Low | **`download.py` called `globals()[name]()`** with command-line arguments, so any module-level function could be run by name. | An explicit allowlist of steps. `extract_osm.py` also only accepts state names from the config. |
| 16 | Info | Zip extraction in `download.py` used fixed member names (no zip-slip path writes) but had no size limit. | Members over 2 GB are refused. |
| 17 | Info | Saved settings in `localStorage` were applied to any element id, and corrupt JSON stopped the page loading. | Only the panel's own inputs are restored; parsing failures fall back to defaults; the saved start point must be numeric. |
| 18 | Info | Clicking a road before the first result existed threw errors, and a late explanation could overwrite a newer one. | `showInfo` waits for a result and drops stale responses. |

Other cleanup during the review: the Python code moved into the `evmap` package (`web`, `jobs`,
`model`, `scenario`, `strings`, `logs` and the three kernel modules), and `server.py` is now a short
entry point. Three unused search kernels were removed (`dijkstra_multi`, `trip_search`,
`dijkstra_warm`), along with an unused parameter and import. Functions that lacked docstrings got one,
and `requirements.txt`, `.gitignore` and `tests/` were added.

## Findings and fixes (second review)

The second review ran four audits in parallel: the HTTP layer (probed live), the page, the numba
kernels (with `NUMBA_BOUNDSCHECK=1` to prove any out-of-bounds access), and the pipeline and
dependencies.

| # | Severity | Finding | Fix |
|---|---|---|---|
| 19 | Medium | **A pickle load was left behind.** `pipeline/migrate_way_names.py` loaded `graph.npz` with `allow_pickle=True`, and when `way_names.npz` was missing the server told you to run it. A shared prebuilt `data/build` without `way_names.npz` and with a pickle in `graph.npz` would run code as soon as you followed that advice. | The script and the hint are gone: every build since the first commit writes `way_names.npz`, so nobody with this code has an old-format graph. Data files are never unpickled. |
| 20 | Medium | **The cache checks of finding 12 had gaps**, each reproduced as a crash (and once as silent heap corruption) through a kernel: `r_indptr` was never checked; an unsigned array type defeated every "offsets never decrease" test (differences wrap instead of going negative); `Core.valid` didn't compare the lengths of parallel arrays; the core was built from the cached graph before the graph was checked; and the CCH check didn't verify the chordal property that customization relies on to stay inside its arrays. Exploiting them needs write access to the cache folder. | `evmap/checks.py`: index arrays must be 1-D signed integers in range, CSR offsets start at 0, end at the edge count and never decrease. `_check_graph` covers every index array (and runs before anything uses them), `Core.valid` checks lengths and that `core_of` inverts `core_full`, the CCH check verifies each up list minus the parent is inside the parent's, and any error while loading a cache means a rebuild. All the reproductions are now refused; 11 tests in `tests/test_checks.py`. |
| 21 | Low | **MapLibre 5.0.0 has a published XSS advisory**, GHSA-jrc7-96c5-q579 / CVE-2026-85061 (its HTML sanitizer skipped attributes). It wasn't reachable here (the attribution text is hard-coded and the CSP blocks inline handlers), but it would raise Dependabot alerts. | MapLibre 5.24.1 (the fixed release), with new SRI hashes. deck.gl 9.1.0 has no advisories. |
| 22 | Low | **The CSP allowed whole hosts:** all of unpkg (any npm package) for scripts and styles, all of `s3.amazonaws.com` (any bucket) for images and fetches. With an HTML injection, that would let a page pull in anyone's script or send data anywhere. | The CSP names the exact library URLs and the two tile path prefixes (`LIBRARIES` and `TILES` in `evmap/web.py`), and adds `frame-src 'none'` so frames don't fall back to `child-src blob:`. |
| 23 | Low | **Charger data wasn't type-checked.** One string port count from AFDC made every computation fail until a rebuild; an infinite kW was written to `stations.json` as `Infinity`, which the browser can't parse, so the page never started. | `build_graph.py` forces counts, kW, coordinates and text fields to sane types and sizes, and writes JSON with `allow_nan=False` (`vehicles.json` too). The output for all 106,848 real AFDC records is unchanged. |
| 24 | Low | **Temperatures weren't checked for NaN or infinity.** They gave wrong colors, 500 errors and invalid JSON from `/api/explain`, but no out-of-bounds access (every kernel was run with bounds checking). | The build treats values outside −90…60 °C as missing and refuses a grid that isn't all finite and in range; the server refuses such a `temps.npy` at load. |
| 25 | Low | **Numba's threading layer wasn't pinned.** With numba's fallback `workqueue` layer, a road click during a computation aborted the whole process (two threads launching parallel kernels). This machine uses OpenMP, which is safe; other installs might not. | `evmap/__init__.py` sets `NUMBA_THREADING_LAYER=threadsafe`; without OpenMP or TBB the server stops at startup with instructions instead of crashing later. |
| 26 | Low | **Downloads:** the `X-Api-Key` header would have followed a redirect to another host (requests only strips `Authorization`); responses had no size limit after decompression; GDAL opened downloaded files by content (a VRT disguised as `.tif` could read other files); Pillow decoded terrain tiles in any format; interrupted downloads left half-written files that the next run trusted. | `pipeline/net.py`: streamed downloads with a per-source limit counted after decompression, no redirects for the keyed request, and `.part` files renamed into place only when complete (OSM: only once the checksum matches). Rasters open with `driver="GTiff"`; tiles with `formats=["PNG"]`, one frame, 256 × 256. |
| 27 | Low | **Inputs that crashed a request:** `str.isdigit()` accepts `²`, which `int()` rejects (`Content-Length`, `edge=`, `job=`), and a 400-digit JSON number raised `OverflowError` in `_num`. The connection dropped or a generic 500 came back, with a traceback in the server window. | ASCII-only digit checks; `OverflowError` becomes a normal validation message; `do_POST` has the same catch-all as `do_GET`. |
| 28 | Low | **Static files were served to other sites' pages.** The browser hides the response from them (CORP), but the server still read and sent the file, e.g. the 69 MB highway geometry, as often as a hostile page asked. | Static requests marked `cross-site` or `same-site` are refused unless they're a navigation (following a link to the map still works). |
| 29 | Low | **Python's built-in error pages** (unsupported methods, bad request lines, oversized headers) carried none of the security headers. | `Handler.end_headers` adds them to every response. |
| 30 | Low | **Memory:** each cached result kept its whole set of energies alive (core copies, CCH metric, saved searches: about 2–3 GB), so the "last 3 energy sets" limit didn't bound memory (estimated 13 GB extra after four car or temperature changes). | Results keep only the per-road energies an explanation needs. |
| 31 | Info | **The page trusted its data files and saved settings too much:** a tile size of 0 in `chunks.json` hung the tab; geometry offsets weren't checked (billions of loop steps or a 17 GB allocation); a saved vehicle setting that wasn't a plain value, or blocked site storage, stopped the page loading; a saved start point outside the map made every computation fail. | `parseGeom` checks offsets against the vertex count, tile tiers need a finite size of at least 0.01°, vehicle settings must be plain values, the start point must be inside the map, and storage errors are ignored. |
| 32 | Info | Trip-route explanations (up to 20M labels) held Python's global lock, freezing the server's other threads meanwhile. | `route_search` and its helper release it (`nogil`). |
| 33 | Info | **Doc errors:** "no data file is ever unpickled" (finding 19; numba's own kernel cache in `__pycache__` is also read with pickle, with the same trust as `.pyc` files); "every response" (finding 29); "cross-origin isolation headers" (there is no COEP); and the advice to self-host the libraries in `web/vendor/`, which the server never serves (it serves no subfolders of `web/`). | Corrected here and in the README. |

## How it was checked (second review)

- **Unit tests:** 48 in total, all passing. New: the load checks on tampered graphs, core caches and CCH structures (`tests/test_checks.py`); other sites loading files; security headers on Python's error pages; non-ASCII digits and oversized numbers.
- **The kernel reproductions** from the audit (tampered `r_indptr`, unsigned offsets, short core arrays, a cache that crashes `Core()`, a non-chordal CCH) all run again: each tampered file is now refused and rebuilt.
- **Real data:** the new checks pass on the real caches (25.0M nodes, 57.7M edges, a 9.66M-node core and 65.8M CCH arcs) and take a few seconds at startup.
- **The page,** served by the real HTTP layer with a stand-in model: MapLibre 5.24.1 and deck.gl load under the pinned CSP with no violations; the real highway geometry and street tiles pass the new checks; a road name holding `<img onerror>` renders as text; deliberately broken saved settings fall back to defaults.
- **Charger records:** the new type checks give identical output for all 106,848 real AFDC records.

## How it was checked (first review)

- **Unit tests** (`python -m unittest discover -s tests -t .`), 35 at the time, all passing (the four
  speed-limit parsing tests were added with Canada):
  - scenario validation: NaN and infinity, wrong types, ranges, choices, the exclusion list, the start point, deep nesting, and that unknown keys are dropped;
  - the HTTP layer, run against a real server on a free port: the security headers, 21 path-traversal and edge-case paths, Host header rebinding, cross-site `Origin` / `Sec-Fetch-Site` / content types, body limits, malformed JSON, query parsing, and that internal errors aren't leaked;
  - string tables: round trip, corrupt offsets, and that a pickled file is refused.
- **End to end with the full road graph:** the refactored server loaded the real caches (all integrity checks passed) and computed the lower 48 with the CCH. The page ran with the CSP and SRI active and no policy violations. Tiles, road details, the charger panel and exclude toggle, trip mode, and the legend all worked.
- **Live probes against that server:** a cross-site `text/plain` POST (403), a rebinding Host header (400), `..%2f` traversal (404), NaN and out-of-range scenarios (400 with a clear message).
- **Pipeline:** the new OSM extract format was run on DC and Delaware. Road names and RV sites came out identical to the old pickled format.

## What's left (accepted risks)

- **No authentication.** Any program on this computer can use the API. It only serves public data, but it can keep the CPU busy. Jobs run one at a time and each new job cancels the previous one, which bounds the damage.
- **Numba kernels don't check bounds** (that's what makes them fast). Their safety rests on the input validation and the load-time file checks above. Build `data/build` yourself rather than using someone else's prebuilt copy.
- **Numba's kernel cache** (`evmap/__pycache__`, `pipeline/__pycache__`) is read with pickle, like Python's own `.pyc` files are trusted. Anyone who can write there can already change the code.
- **Python 3.10 is out of support** (since October 2026), and the pinned Pillow 12.3.0 has published advisories that are only fixed in Pillow 13, which needs Python 3.11 or later. Pillow only decodes terrain tiles in the pipeline (PNG only, checked size), but move to Python 3.12+ and current pins when you can.
- **Dependency pins** aren't hash-checked (`--require-hashes`), and indirect dependencies aren't pinned.
- **Existing OSM extracts** are only re-checked against Geofabrik's checksum with `download_osm.py --update`.
- **Third-party map tiles** (OpenFreeMap basemap, AWS terrain) are fetched directly by the browser, so those providers see your IP address and the areas you look at. unpkg also sees the page load. SRI guarantees the libraries' integrity, not their availability. For an offline or fully self-hosted copy, put the two library files (and MapLibre's CSS) directly in `web/` (the server serves no subfolders there), point `index.html` at them, and replace their unpkg URLs in `LIBRARIES` in `evmap/web.py` with `'self'`.
- **MD5 checksums** come from the same HTTPS server as the downloads. They catch corruption and tampering in transit, not a compromised Geofabrik.
- **Dependencies** are pinned in `requirements.txt` but not automatically scanned. Run `pip-audit` (or GitHub's Dependabot once the repository is published) from time to time.
- **Python's `http.server`** is fine on localhost but isn't a hardened internet-facing server.

## Hosting it publicly

Everything above assumes the server stays on 127.0.0.1. Before putting it on the internet:

1. Put it behind a real web server or reverse proxy (nginx, Caddy) with TLS. Keep the Python server on 127.0.0.1 and add the public host name to `AppServer.hosts` / `origins` in `evmap/web.py`.
2. Add rate limits and request quotas at the proxy. Each computation takes 1–3 s of all CPU cores, and each explanation up to about 2 GB of memory. The single shared "last result" behind `/api/explain` would also need to become per-user.
3. Each instance needs about 20 GB of RAM. Plan capacity, or precompute common scenarios.
4. Check the data licenses in the README: ODbL attribution and share-alike for OpenStreetMap (see `web/licenses.html`), and PRISM (name, URL and access date), CHELSA (CC0, with its citations) and AFDC credits.

## Publishing checklist

- `data/`, `.venv/`, caches and local tool settings (`.claude/`) are in `.gitignore`. The data is tens of GB, and redistributing it has licensing strings attached.
- No secrets in the code: the two keys (`NLR_API_KEY`, `OCM_API_KEY`) come from the environment, go in request headers, and `DEMO_KEY` is the public default for AFDC. A search for keys, tokens, passwords and personal paths found none.
- The code is licensed under AGPL-3.0-or-later (`LICENSE`). If you host a public copy, the AGPL asks that users can get its source, so link to the repository from the page.
- If you upgrade MapLibre or deck.gl, update the `integrity` hashes in `web/index.html` and the library URLs in `LIBRARIES` in `evmap/web.py`.
- Commits carry the name and email from your git config, and they become public when you push. Use your GitHub noreply address if you don't want your personal email published.
