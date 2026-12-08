# Function guide

Every function in the project: what it does, and how much it matters for security. See
[SECURITY.md](SECURITY.md) for the threat model and the fixes.

**Security impact ranks**

| Rank | Meaning |
|---|---|
| **High** | Touches untrusted input or files directly. A mistake here could run code, corrupt memory, or let another website in. Change with care and keep the tests passing. |
| **Medium** | Handles data derived from user input or third-party data, or allocates a lot of memory. A mistake could cause script injection, a crash or memory exhaustion, but only if a High-rank check is also wrong. |
| **Low** | Internal logic on trusted or already-validated data, including the numba kernels (which don't bounds-check, but only ever see validated values and checked indexes). A bug gives wrong results, not a security hole. |
| **None** | Pure computation, display or tooling with no path for outside input. |

---

## `server.py` — entry point

| Function | Purpose | Security impact |
|---|---|---|
| `main` | Reads `PORT` and the `--highways` flag (serve `data/build_highways/` instead of `data/build/`), loads the model, starts the local-copy mirror and the web server on 127.0.0.1. | **Medium**: decides the listening address (localhost only) and validates `PORT` (1024–65535). |

## `evmap/web.py` — HTTP layer

| Function | Purpose | Security impact |
|---|---|---|
| `StaticFiles` (class) | Remembers where `web/` and the map data are served from. | Low |
| `StaticFiles.__init__` | Sets the two served folders. | Low |
| `StaticFiles.mirror` | Copies the map data to the local disk (the project may sit on a network share), then serves from there. | **Low**: copies only the build's own files, into the app's cache folder. |
| `StaticFiles.start_mirror` | Runs `mirror` in a background thread. | None |
| `StaticFiles.resolve` | Turns a URL path into a file to serve, or refuses it. Only plain name segments, no dot-files, only `.html/.js/.css/.json/.bin`, no subfolders under `web/`. | **High**: the path-traversal guard. It decides which files on disk are reachable over HTTP. |
| `AppServer` (class) | The threaded HTTP server bound to 127.0.0.1, holding the model, jobs and static files. | **High**: binds to localhost only; defines the allowed Host names and Origins. |
| `AppServer.__init__` | Binds the socket (port 0 picks a free one, for tests), then records the allowed Hosts and Origins. | **High**: as above. |
| `_one_int` | Reads one non-negative integer query parameter (`edge`, `job`), else None. | **High**: parses untrusted query strings; only 1–12 ASCII digits (`str.isdigit` would also accept `²`, which `int()` rejects), no repeats, signs or decimals. |
| `Handler` (class) | Request handler; hides the Python version and sets a socket timeout. | **High** |
| `Handler.log_message` | Silences the default per-request log line. | None |
| `Handler.end_headers` | Adds the security headers (CSP, nosniff, frame denial, referrer policy, cross-origin policies) to every response, including http.server's own error pages. | **High**: every response's security headers come from here. |
| `Handler._send` | Writes a response: status, content type and length, caching, extra headers. | Low |
| `Handler._json` | Sends a JSON response. | Low |
| `Handler._error` | Sends `{"error": message}` with a status code. | **Medium**: must only ever carry safe, intended messages. |
| `Handler._host_ok` | Checks that the Host header is `localhost:<port>` or `127.0.0.1:<port>`. | **High**: blocks DNS rebinding. |
| `Handler._same_origin` | Refuses requests whose `Sec-Fetch-Site` or `Origin` shows another website. | **High**: blocks cross-site request forgery. |
| `Handler._foreign_subresource` | Whether another site's page is loading one of our files (not a link the user followed). | **Medium**: stops other sites making the server read and send big files over and over. |
| `Handler.do_GET` | Entry for GET: Host check, query-length limit, then API calls (same-origin only) or static files (not for other sites' pages). Internal errors become a generic 500. | **High**: dispatches untrusted requests and keeps internal error text out of responses. |
| `Handler._api_get` | `/api/explain`, `/api/progress` and `/api/result`: validates the parameters, then returns JSON or the binary result. | **High**: parses untrusted parameters and returns results. |
| `Handler._static` | Serves a resolved file with Last-Modified revalidation (304). | **Medium**: relies on `resolve`; handles a malformed `If-Modified-Since` safely. |
| `Handler.do_POST` | `/api/compute`: Host and origin checks, JSON content type, body size limit (ASCII `Content-Length`), JSON parsing, scenario validation, then starts a job. Internal errors become a generic 500. | **High**: the only way user input reaches the model. |

## `evmap/scenario.py` — input validation

| Function | Purpose | Security impact |
|---|---|---|
| `ScenarioError` (class) | An invalid-input error whose message is safe to show the user. | **Medium**: only these messages ever reach the browser. |
| `_section` | Fetches a required sub-object (`vehicle`, `trip`, …). | **High** |
| `_num` | A finite number inside `[lo, hi]` (optionally a whole number). Rejects booleans, strings, NaN, infinity and integers too big for a float. | **High**: keeps bad numbers out of the numba kernels. |
| `_bool` | A real `true`/`false`. | **High** |
| `_choice` | A value from a fixed list (DC plug, weather mode). | **High** |
| `_depth` | Measures JSON nesting depth (samples long lists). | **High**: guards against pathological documents. |
| `validate` | Builds a clean scenario from checked values only: ranges, cross-field rule (reserve below charge level), exclusion list against the charger count, start point inside the map. | **High**: the single gate for all user input. |

## `evmap/jobs.py` — background jobs

| Function | Purpose | Security impact |
|---|---|---|
| `Job` (class) | One scenario computation and its progress. | Low |
| `Job.__init__` | Stores the validated scenario and its initial state. | Low |
| `Job.set_stage` | Starts a progress stage and records the previous stage's time. | None |
| `Job.pct` | Overall progress percent from the stage and the numba counters. | None |
| `Job.check` | Raises `Cancelled` if a newer job replaced this one. | **Low**: stops abandoned work from running on. |
| `Job.status` | JSON for `/api/progress`. | Low |
| `Jobs` (class) | Starts jobs and keeps the last 8. | **Medium**: bounds memory held by finished jobs. |
| `Jobs.__init__` | Holds the model and job table. | None |
| `Jobs.get` | Looks up a job by id under the lock. | Low |
| `Jobs.start` | Cancels unfinished jobs (and signals their numba searches), stores and starts the new one. | **Medium**: one job at a time stops request floods piling up work. |
| `Jobs._run` | Runs a job under the compute lock; maps errors to user-safe messages and logs unexpected ones locally. | **Medium**: keeps internal error details out of responses. |

## `evmap/model.py` — the routing model

| Function | Purpose | Security impact |
|---|---|---|
| `Cancelled` (class) | Raised when a newer job cancels this one. | None |
| `LazyWeights` (class) | Per-car energies; makes the core-graph copies only when needed. | Low |
| `LazyWeights.__init__` | Holds the core graph and the energy arrays. | None |
| `LazyWeights.__missing__` | Builds `fw/rw/fq/rq` on first use; any other key raises `KeyError`. | Low |
| `Model` (class) | Loads the graph and runs scenarios. | Medium |
| `Model.__init__` | Loads the stations and graph (fast local copy or `graph.npz`), runs the file checks before anything indexes with the arrays, builds or loads the core, starts background loaders, warms up kernels. Requires `way_names.npz`. Each build folder gets its own cache name, and only older caches of the same folder are deleted. | **High**: loads data files whose indexes the kernels trust; never unpickles. |
| `cache_root` | Cache folder: `EVMAP_CACHE` if set, else `%LOCALAPPDATA%\ev-range-risk`, else inside the build folder. | Low |
| `Model.wait_ready` | Waits for the background loaders (road names, start finder, shortcut hierarchy); used by the static export and its check. | None |
| `Model._check_graph` | Consistency checks on the loaded arrays: signed-integer index types, lengths, both CSR offset arrays, every index range (edges, permutation, road pieces, cells, ways, chargers), finite non-negative edge values, and temperatures finite and within −90…60 °C. | **High**: stops corrupt or tampered caches from causing out-of-bounds reads and writes in numba. |
| `Model._load_lookups` | Background: builds the start-point finder and loads road names. | Low |
| `Model._load_cch` | Background: builds or loads the CCH; falls back to Dijkstra on failure. | **Medium**: loads `cch.npz` (structure-checked in `cch.py`). |
| `Model.metric` | CCH customization for this car and temperature (once per energy set). | Low |
| `Model._load_graph` | Reads `graph.npz` into CSR arrays with `allow_pickle=False`. | **High**: file parsing; pickle explicitly disabled. |
| `Model.way_names` | Road-name table, loaded on first use (pickle-free). | **Medium**: third-party (OSM) text; the browser escapes it. |
| `Model.way_name` | One road name, with a bounds check. | Low |
| `Model.snap_tree` | KD-tree of start-point candidates, built on first use. | Low |
| `Model.warmup` | Runs `_warmup`; stops with instructions if numba has no thread-safe threading layer. | **Low**: the server runs parallel kernels from several threads, which numba's fallback layer can't do. |
| `Model._warmup` | Compiles the numba kernels on tiny inputs before the first request. | None |
| `Model._temp_grid` | Picks the month's temperature grid or the manual temperature. | **Low**: indexes with the validated month (1–12). |
| `Model.temperature_c` | Temperature at grid cells for the scenario's weather. | Low |
| `Model.edge_kwh` | Energy per road edge for the scenario (calls `edge_energy`). | **Medium**: user numbers flow straight into a numba kernel; safe only because they're validated. |
| `Model.active_stations` | The chargers that count, cached for the last settings. | Low |
| `Model._active_stations` | Applies the charger filters (by level or by minimum power, plug, access, status, ports, exclusions) and each charger's starting battery. Unlisted power ratings count as `UNKNOWN_KW`. | **Low**: uses validated settings; the exclusion list was bounds-checked. |
| `Model.snap_start` | Nearest start-point node to the clicked location: on a road other than a motorway, unless none is within 1 km and a motorway is nearer. | **Low**: coordinates are validated to the map area; the KD-tree result is an index from the tree itself. |
| `Model.node_road` | Name of a road touching a node. | Low |
| `Model._parallel` | Runs searches in threads, re-raises errors, honors cancellation. | Low |
| `Model._parallel.run` | Thread body that collects a result or an error. | None |
| `Model.weights_key` | Cache key from the settings that change energies. | Low |
| `Model.get_weights` | Energies for the car and temperature, caching the last 3. | **Medium**: the cache bound limits memory use. |
| `Model._graph` | Picks the search graph, its transpose and tail nodes for a direction. | None |
| `Model._full_search` | Fallback Dijkstra (bucket queue) from all chargers. | **Low**: bucket count depends on validated battery sizes. |
| `Model._update_search` | Incremental fallback search reusing the previous result. | Low |
| `Model.prepare_previews` | Pre-sorts saved searches for instant previews (fallback mode only), under the compute lock. | Low |
| `Model._preview` | Instant estimate after a car change by re-costing saved routes. | Low |
| `Model.compute` | Runs one scenario end to end: chargers, energies, searches (CCH or fallback), fill-in, colors, caching. | **Medium**: orchestrates validated input into the kernels; caches the last 4 results, each keeping only the energies an explanation needs (not the whole weights set). |
| `Model._active_meta` | Counted-charger list for the browser. | Low |
| `Model._codes_map` | Map mode: color code per road and miles per tier. | None |
| `Model._walk` | Follows predecessor links to rebuild a path (step-capped). | Low |
| `Model._path_stats` | Miles, climb, kWh and temperature along a path. | Low |
| `Model._coords` | Path coordinates for drawing. | None |
| `Model._trip_route` | Suggested route with charging stops (allocates a 20M-label pool). | **Medium**: about 1.8 GB per call; serialized by `explain`. |
| `Model.explain` | Range-checks the road-piece index, then runs `_explain` under the explain lock. | **High**: untrusted index; the lock prevents memory exhaustion from parallel calls. |
| `Model._explain` | Details for one road piece: margin, routes in and out, temperature, elevation. | **Medium**: returns third-party road names (escaped by the page). |

## `evmap/checks.py` — structural checks for loaded arrays

| Function | Purpose | Security impact |
|---|---|---|
| `index_array` | A 1-D signed-integer array (optionally of a given length). Unsigned types are refused: their differences wrap instead of going negative, and `-1` becomes a huge index. | **High**: every cache check builds on it. |
| `within` | An index array whose values all lie in `[lo, hi)`. | **High** |
| `csr` | A CSR offset array: `n + 1` entries from 0 to `m`, never decreasing. | **High** |
| `finite` | A float array whose values are all finite and inside `[lo, hi]`. | **High**: keeps NaN and infinity out of the energy kernels. |

`evmap/__init__.py` also sets `NUMBA_THREADING_LAYER=threadsafe` (unless you set it yourself) before numba is imported: explanations and computations run parallel kernels from different threads, and numba's fallback `workqueue` layer aborts the process when that happens.

## `evmap/strings.py` — pickle-free string tables

| Function | Purpose | Security impact |
|---|---|---|
| `pack` | Strings → UTF-8 bytes + offsets. | Low |
| `StringTable` (class) | Read-only string list over packed bytes. | **High**: replaces pickled object arrays. |
| `StringTable.__init__` | Checks the offsets (start at 0, never decrease, end at the byte count). | **High**: rejects corrupt files. |
| `StringTable.__len__` | Number of strings. | None |
| `StringTable.__getitem__` | One string, bounds-checked, invalid UTF-8 replaced. | Medium |
| `save` | Writes a table to `.npz` without object arrays. | Low |
| `load` | Reads a table with `allow_pickle=False`. | **High**: never unpickles. |

## `evmap/logs.py` — startup output

| Function | Purpose | Security impact |
|---|---|---|
| `log` | Prints a line with the seconds since start. | None |
| `Progress` (class) | A progress line that updates in place. | None |
| `Progress.__init__` | Remembers the label and whether output is a terminal. | None |
| `Progress.update` | Shows a fraction done. | None |
| `Progress.done` | Clears the line and prints a final message. | None |

## `evmap/tripsearch.py` — search and energy kernels (numba)

| Function | Purpose | Security impact |
|---|---|---|
| `_edge_e` | Energy model for one road edge (speed, temperature, heating, climb, regeneration), never below 1e-6 kWh. | **Medium**: user numbers end up here; it relies on `validate` for finite inputs. |
| `edge_energy` | Parallel energy for every edge. | **Medium**: indexes the temperature grid with graph cells (checked at load). |
| `color_codes` | Worst score of each road's ends → color code; miles per tier. | Low |
| `_charge` | Battery after charging at a node (DC top-up or AC kWh). | None |
| `_insert` | Adds a (cost, battery) label unless it's dominated; capped pool. | **Low**: the pool size cap prevents overflow. |
| `route_search` | Multi-label route search with charging stops. | **Medium**: allocates `N × 6` + 20M labels (about 1.8 GB); callers serialize it. |
| `boundary_seeds` | Restart points for an incremental search after chargers were removed. | Low |
| `propagate_tree` | Re-costs saved shortest-path trees with new energies (preview). | Low |
| `trip_search_seeds` | Most battery reachable at every node from a start, recharging on the way where chargers top up (trip mode passes none, so no charging). | Low |
| `local_search` | Dijkstra from the start until it reaches the core graph. | Low |
| `search_to_source` | From one spot, the best charger by offset + distance. | Low |
| `dijkstra_dial` | Fallback multi-source search with a watt-hour bucket queue. | **Medium**: bucket count = largest edge + battery spread in Wh. That was unbounded before validation (finding 1). |
| `quantize_wh` | Energies to whole Wh (at least 1). | Low |

## `evmap/core.py` — core graph

| Function | Purpose | Security impact |
|---|---|---|
| `_prune` | Removes dead-end branches, recording where each hung from. | Low |
| `_walk_chains` | Follows pass-through chains between core nodes (step-capped). | Low |
| `_expand_trees` | Fills pruned nodes from their attachment point. | Low |
| `_expand_chains` | Fills chain nodes from both chain ends. | Low |
| `score_map` | Margin % per node for map mode. | None |
| `_chain_weights` | Energy along each chain and per position. | Low |
| `score_trip` | Trip-mode margin % per node. | None |
| `Core` (class) | The contracted graph and its fill-in tables. | Medium |
| `Core.__init__` | Stores the arrays and derived lookups. | Low |
| `Core.valid` | Structural checks for a cached core: signed-integer types, index ranges, CSR offsets, the lengths of parallel arrays, and `core_of` inverting `core_full`. | **High**: stops a corrupt `core.npz` from causing out-of-bounds access in the kernels. |
| `Core.chain_weights` | Per-chain energies for a scenario. | Low |
| `Core.expand` | Core distances → every node in the full graph. | Low |
| `_csr` | Builds a CSR from edge lists. | None |
| `build_core` | Loads (with checks, no pickle) or builds the core and caches it; any error while loading means a rebuild. | **High**: file loading and validation. |
| `_edge_ids` | Position of each edge u→v in the CSR (binary search). | Low |

## `evmap/cch.py` — contraction hierarchy (numba)

| Function | Purpose | Security impact |
|---|---|---|
| `_local_csr` | Neighbor lists of one subgraph in local ids. | None |
| `_components` | Connected components by breadth-first search. | None |
| `_vertex_cut` | Minimum vertex cut between two node sets (Dinic max flow). | None |
| `_dir_masks` | Source and sink sets along one direction (inertial flow). | None |
| `_best_cut_seq` | Best cut over 4 directions, one after another. | None |
| `_best_cut_par` | Best cut over 4 directions in parallel. | None |
| `_apply_split` | Reorders a segment into its components, or A \| B \| separator. | None |
| `_split_one` | Splits one segment (components or best cut). | None |
| `_split_level` | Splits all medium segments of one level in parallel. | None |
| `_split_big` | Splits one huge segment with parallel directions. | None |
| `_next_segments` | Segments for the next level. | None |
| `nested_dissection` | The whole node order, level by level (about 20 minutes, once per build). | None |
| `_chordal` | Chordal fill: shortcut arcs and the elimination tree. | None |
| `_down_csr` | Lower neighbors of each node. | None |
| `_levels` | Elimination-tree height and nodes grouped by height. | None |
| `_input_arcs` | Maps each graph edge to its CCH arc; flags missing ones (`-2`). | **Medium**: catches structures that don't match the graph, which would otherwise index out of bounds. |
| `_cust_range` | Lower-triangle relaxation for part of one node's arcs. | Low |
| `_customize` | Customization by height in parallel (chunked near the top). | Low |
| `_init_metric_par` | Initial arc energies from the graph edges. | Low |
| `_cust_node_all` | All lower triangles of one node. | Low |
| `_up_node` | Upward sweep step. | None |
| `_down_node` | Downward sweep step. | None |
| `_sweep` | Upward then downward pass (PHAST) for both directions. | Low |
| `_seed` | Distance table with sources at their offsets. | **Low**: offsets are validated battery values. |
| `_gather` | Distances back in core order. | None |
| `_by_level` | Renumbers the CCH by height. | None |
| `CCH` (class) | Builds or loads the hierarchy; customizes and queries it. | Medium |
| `CCH.__init__` | Loads `cch.npz` (no pickle, structure-checked; rebuilt if bad) or builds it; derives the query arrays. | **High**: file loading and validation. |
| `CCH.customize` | Metric for one set of energies. | Low |
| `CCH.query` | Exact distances from sources and to the nearest source. | Low |
| `_up_lists_ok` | Every up list sorted, above its node, starting with the parent, and the rest of it inside the parent's up list (the chordal property customization relies on). | **High**: part of the cache check. |
| `_valid_structure` | Checks a cached structure's types, sizes, order permutation and index ranges, then `_up_lists_ok`. | **High**: rejects tampered or corrupt `cch.npz`. |
| `undirected_csr` | Undirected neighbor lists without loops or duplicates. | None |
| `_relabel` | Neighbor lists renumbered by rank. | None |

## `pipeline/` — data download and build (run by you, offline from the server)

| Function | Purpose | Security impact |
|---|---|---|
| `net._open` | Starts a streamed GET (no compression requested), refuses redirects when asked and a declared size over the limit. | **Medium**: every download goes through it. |
| `net._chunks` | Yields the body, stopping once it passes the limit (counted after any decompression). | **Medium**: bounds memory and disk use against hostile servers. |
| `net.get_bytes` | A whole response body, size-limited. | Medium |
| `net.get_file` | Streams a response into `<name>.part`, runs an optional check, then renames it into place. | **Medium**: no half-written file is ever trusted later. |
| `net.save` | Writes bytes through a `.part` file and a rename. | Low |
| `download._zip_member` | Reads one member of a downloaded zip, refusing over-large members and archives without it. | **Medium**: handles downloaded archives (fixed names, so no zip-slip). |
| `download.afdc` | Downloads charger data for the US states and Canadian provinces (two requests, merged by station id); the API key goes in a header, and the request refuses redirects so the key can't be forwarded. | **Medium**: handles the API key; never puts it in URLs or logs. |
| `download.ocm_reusable` | Whether an Open Charge Map data provider's license allows reuse (CC0 or CC BY, not non-commercial); never OCM's copy of AFDC. | **Medium**: decides what third-party data is republished. |
| `download.ocm` | Downloads Open Charge Map stations for the US and Canada from reusable providers only, with the provider and operator names. The key (`OCM_API_KEY`) goes in a header and redirects are refused, as for AFDC; skipped without a key. | **Medium**: handles the API key; never puts it in URLs or logs. |
| `download.prism` | Downloads monthly temperature normals for the US. | Low |
| `download.chelsa` | Downloads the CHELSA global monthly normals one at a time, opens them as GeoTIFF only, checks the size, grid and value range, crops them to `CHELSA_BOX`, averages to 1/24° and deletes the original. Saved crops that don't cover the box are fetched again. | **Low**: parses downloaded files with rasterio (GDAL), restricted to its GeoTIFF driver. |
| `download.fueleconomy` | Downloads the EPA vehicle database. | Low |
| `download_osm.expected_md5` | Fetches Geofabrik's published checksum. | **Medium**: integrity check of the downloads. |
| `download_osm.md5_of` | MD5 of a local file. | Low |
| `download_osm.fetch` | Downloads a state's or province's road extract if missing (or, with `--update`, changed); the file only appears once its checksum matches. | **Medium**: downloaded data integrity. |
| `extract_osm.passable` | Whether an ordinary EV can drive an OSM way (access, surface, track grade, construction: `construction=minor` stays, since the road is open). | None |
| `extract_osm.parse_mph` | Speed limit text → mph (5–90 or ignored). A bare number is km/h in Canadian extracts. | **Low**: parses third-party text with a bounded regex. |
| `extract_osm.extract` | Pulls drivable roads and RV parks out of one state's or province's OSM file into a pickle-free `.npz`. | **Medium**: parses third-party OSM data. |
| `extract_osm.extract_chargers` | Pulls charging stations (nodes, and areas at the average of their nodes) out of one region's OSM file into `osm_chargers_<region>.json`, with only the tags the build reads, each cut to 500 characters. | **Medium**: parses third-party OSM data. |
| `build_graph.log` | Timestamped print. | None |
| `build_graph._extract_current` | Whether a region's road extract exists and has the current `FORMAT`. | None |
| `build_graph.extract_all` | Runs the per-state road and charging-station extracts that are missing (or, for roads, from an older `FORMAT`) as subprocesses, 6 at a time (argument lists, no shell). | **Low**: state names come from the config. |
| `build_graph.load_ways` | Loads the per-state extracts (no pickle; refuses old-format files) and drops duplicate border ways and any way past the antimeridian (`MAX_LON`). With `max_cls`, keeps only roads of that class or lower, region by region. | **Medium**: file loading. |
| `build_graph.haversine` | Great-circle distance. | None |
| `build_graph.densify` | Adds points so no segment is longer than 200 m. | None |
| `build_graph.morton_key` | Z-order key for memory-friendly node numbering. | None |
| `build_graph.morton_key.spread` | Bit interleaving helper. | None |
| `build_graph.simplify_paths` | Douglas-Peucker simplification per path (numba). | None |
| `build_graph.tile_xy` | Lon/lat → elevation tile coordinates. | None |
| `build_graph.fetch_tile` | Downloads (with retries, size-limited) and decodes one elevation tile: PNG decoder only, single frame, 256 × 256. | **Low**: decodes downloaded images with Pillow. |
| `build_graph.sample_elevation` | Bilinear elevation for every point, tiles fetched in parallel. | Low |
| `build_graph.sample_elevation.batches` | Yields tiles as they download. | None |
| `build_graph.load_temps` | Builds the temperature grid on PRISM's 1/24° cells: PRISM in the US, CHELSA resampled in elsewhere, nearest-cell fill for the rest. Opens the rasters as GeoTIFF only; values outside −90…60 °C count as missing. Stops if CHELSA is needed but missing, or if the result isn't all finite and in range. | **Low**: the server refuses a `temps.npy` that isn't. |
| `build_graph._count` / `_kw` / `_coord` / `_text` | Force AFDC values to sane types: port counts 0–1000, kW 0–2000, finite coordinates, text as length-capped strings. | **Medium**: a string port count or an infinite kW would otherwise break every computation or the page. |
| `build_graph.station_record` | One AFDC record → the compact charger record the page uses, through the four helpers above. | **Medium**: third-party data; the page escapes the text. |
| `build_graph._osm_count` / `_osm_kw` | OSM socket counts ("2", "yes" as 1) and power text ("50 kW", "7200 W", lists) → sane numbers through `_count` / `_kw`. | **Low**: parses third-party text with a bounded regex. |
| `build_graph.osm_charger_record` | One OSM charging station → a charger record like `station_record`'s (`kind: "osm"`): ports from `socket:*` tags, Tesla plugs DC or Level 2 by power or name, untagged stations Level 2; `None` for e-bike chargers, planned ones and European-only plugs. | **Medium**: third-party data anyone can edit; the page escapes the text. |
| `build_graph._net_key` | Short key for matching a network's AFDC and OSM spellings ("eVgo Network" / "EVgo"). | None |
| `build_graph.load_osm_chargers` | Every region's extracted OSM charging stations, each once (refuses old-format files). | **Low**: file loading. |
| `build_graph.new_chargers` | Of a second source's charger records, those not already known (no station within 300 m, nor one of the same network within 1.5 km), one per site within 60 m. | None |
| `build_graph.osm_chargers` | OSM charging stations the earlier sources lack, through `osm_charger_record` and `new_chargers`. | None |
| `build_graph.ocm_station_record` | One Open Charge Map station → a charger record (`kind: "ocm"`, `src`: its data provider): ports from connection types and levels; `None` if not operational, from a provider without a reusable license, or only plugs North American cars can't use. | **Medium**: third-party data; the page escapes the text. |
| `build_graph.ocm_chargers` | Open Charge Map stations AFDC lacks (`new_chargers`); none without `data/raw/ocm_stations.json`. | **Low**: file loading. |
| `build_graph.main` | The whole build: graph, render tiles, temperatures, stations, road names. `--highways` builds motorway, trunk and primary roads only into `data/build_highways/`. | Medium |
| `build_graph.main.write_geom` | Writes one binary geometry file. | None |
| `build_graph._search` | Dijkstra from one node up to a distance limit, recording the nodes it touched so the table can be reset (numba). | None |
| `build_graph.charger_links` | Highways build: finds the roads near each charger it can't serve (traffic can't reach it, or can't get back, within twice the straight distance + 2 km) and links them to the charger's node, at most 5 per charger (numba). | None |
| `build_graph.cut_nodes` | Highways build: the OSM nodes in one region's extract where a road the build drops met one it keeps (ramp ends, side streets on divided highways). Those on one-way roads become graph nodes; all that are graph nodes get turnaround links through `charger_links`, one per node (the nearest it can't reach). | None |
| `build_graph.main.edge_cells` | Temperature grid cell of each directed edge (its midpoint). | None |
| `build_graph.main.snap` | Attaches chargers to the nearest non-motorway road node (within 1.5 km). The highways build allows 3 km and falls back to motorway nodes. | None |
| `export_static.main` | Exports the highways build as a static site (`data/static/`): the routing arrays the map-mode kernels read, in gzipped parts, plus a manifest, the geometry, chargers and page. Refuses any array whose values don't survive the smaller type. Writes the ODbL notice to `data/LICENSE.txt`. `--page` only copies the page files; `--source-url` must be an https link. | Low: offline tool on our own build. |
| `export_static.gzip_parts` / `save_parts` / `write_parts` | Gzip bytes in parts of at most 16 MiB raw; write the parts under names that carry a hash of their contents. | None |
| `export_static.quantize` / `dequantize` / `rounded` | A rounded input as whole numbers of its step (refusing values that don't fit the stored type), and the float32 the browser makes of them. | None |
| `export_static.round_inputs` | Gives a Model the export's rounded lengths, climbs and temperatures, for `check_static.py`. | None |
| `export_static.months_encode` | Temperatures as differences between months, and between a month's low and its mean. | None |
| `export_static.write_array` | Writes one array plain, as differences, byte-shuffled or both, whichever gzips smallest, after decoding it again to be sure it comes back. Returns its manifest entry. | None |
| `export_static.geom_arrays` | The drawn lines as node positions plus the vertices in between, refusing a geometry file whose lines don't run between their road pieces' nodes. | None |
| `export_static.as_type` | Converts an array to its manifest type, stopping if any value changes. | None |
| `export_static.write_page` | Copies the page files (including `licenses.html`) and writes `_headers` (the server's CSP, with `worker-src 'self'`). With a source URL (or the one saved in `site.json`), adds an escaped link to the project's source to `licenses.html`. | **Low**: the static site's security headers. |
| `check_static.main` | Computes 14 scenarios (3 of them trips from a start, the browser given the server's snapped start node) with the server's model and with `web/compute.js` under Node (`check_static.js`), and compares every color code, the chargers that count and the legend miles, and for 60 sample roads per scenario what a click shows. | None |
| `check_static.route_diffs` | How the server's routes for one road differ from the browser's: margin, arrival, and the energy in and out (within 0.1 kWh, since equally good routes can tie). | None |
| `check_static.scenario` | One test scenario from the base and its changes. | None |
| `build_vehicles.mass_estimate` | Weight estimate from size class and battery. | None |
| `build_vehicles.main` | EPA vehicle CSV → `vehicles.json` (estimates for battery, efficiency, weight, heat pump, plug); skips rows with implausible or non-finite range and efficiency; refuses to write NaN or Infinity. | **Low**: third-party labels; the page escapes them. |

## `web/compute.js` and `web/worker.js` — the static site's map compute

`compute.js` ports the server's map and trip kernels line for line, so the colors match byte for byte (`pipeline/check_static.py` checks it). The routes for a clicked road are found another way (in map mode by following the distances the map already computed, in trip mode by the server's route search run on the junction graph instead of every road), so the check compares their energy within a tolerance. The data comes from the same host as the page, and typed arrays are bounds-checked by the browser, so a bad file gives wrong colors, not a memory error.

| Function | Purpose | Security impact |
|---|---|---|
| `gunzipIf` | Decompresses a gzipped part (skips it if the host already did). | Low |
| `fetchParts` | Downloads a file's parts and joins them. | Low |
| `typed` | Typed-array view of downloaded bytes; the size must match the manifest. | Low |
| `loadArrays` | Downloads every routing array in the manifest, with progress. | Low |
| `decodeArray` | One manifest array from its bytes: undoes the byte shuffle, the differences and the month differences, and scales stored whole numbers to float32. The size must match the manifest, and the temperature layout and scale are checked. | Low |
| `addDownArcs` | Rebuilds the downward half of the shortcut hierarchy from the upward arcs after download (the server's `_down_csr`), so those four arrays aren't shipped. Refuses arrays that don't fit each other. | Low |
| `validate` | Port of `scenario.validate`: ranges, reserve below charge, exclusion list, and a start's battery (its place on the graph is checked by `startNode`). | **Low**: only the visitor's own tab runs it. |
| `activeStations` | Port of `Model._active_stations`. | Low |
| `edgeE` / `edgeEnergy` | Port of the energy model, per directed edge. | None |
| `chainWeights` | Port of `_chain_weights`. | None |
| `customize` | Port of the CCH customization (float32, like numba). | None |
| `query` | Port of the CCH sweeps: distances from the chargers and to the nearest one. | None |
| `expandMap` | Port of `Core.expand` for map mode. | None |
| `roundHalfEven` | Python's `round()`. | None |
| `colorMap` | Port of `score_map`. | None |
| `colorCodes` | Port of `color_codes`: per road piece, the worse end's score → code, and the miles per tier. | None |
| `weightsKey` | Port of `Model.weights_key`. | None |
| `computeMap` | One scenario end to end; keeps the last two car/temperature metrics, and the last result's distances for `explainRoad`. Hands a scenario with a start to `computeTrip`. | Low |
| `startNode` | A trip's start node: a node index (the check script), a charger's node, or one end of a road piece; every index is range-checked. | **Low**: indexes from the page. |
| `MaxHeap` | Binary heap of (key, node), largest first, on typed arrays. | None |
| `childIndex` | Each node's dead-end-tree children (CSR). | None |
| `forEachOut` | Every road edge out of a node, read from the compact graph (tree children and parent, a junction's chains, the next edge along a chain). | None |
| `localSearch` | Port of `local_search`: from the start to the first junctions, with how each node was reached. | None |
| `charge` | Port of `_charge`. | None |
| `tripSearch` | Port of `trip_search_seeds` on the junction graph: most battery on arrival and when leaving. | None |
| `expandTrip` | Port of `Core.expand`'s trip part: arrival battery along chains and dead ends. | None |
| `computeTrip` | Trip mode end to end (`Model.compute`): no charging on the way (no junction tops up), the two searches, distances to the nearest charger, `score_trip`, colors; keeps what `explainRoad` needs. | Low |
| `groupBy` | Index lists grouped by a key (CSR), for the route walks. | None |
| `routeIndex` | Lookup tables for the route walks (junction ids, chain positions, chains and road pieces at each node), built on the first click. | Low: about 80 MB in the worker. |
| `walkOut` / `walkIn` | Route from a spot to the nearest charger, and from the best charger to the spot: steps along the exact distances `computeMap` kept, through dead-end trees, road chains and junctions. A junction seen twice stops the walk (no route), so bad data can't loop. | None |
| `routeInfo` | A route's miles, climb, descent, kWh and average temperature, and its road pieces for drawing. | None |
| `routeSearch` | Port of `route_search` on the junction graph: least energy plus charging-stop costs, up to 8 labels per junction (the server keeps 6 per road node; the check allows the browser a better route, not a worse one), starting from the junctions the start reaches and ending along the chain and dead end into the spot. Rebuilds the route and its charging stops. At most 8 million labels. | **Low**: bounded memory. |
| `tripRoute` | A trip's route in the server's layout (`Model._trip_route`): legs with their numbers and road pieces, stops with arrival and departure battery. | None |
| `explainRoad` | Static-site counterpart of `Model._explain`: margin, arrival and, in map mode both routes, in trip mode the suggested route and the way out, for a clicked road piece, which is range-checked. No road name or elevation (not in the static data). | Low: the visitor's own tab. |
| `packResult` | Same layout as the server's `/api/result`. | None |
| `load` (worker) | Downloads the arrays and chargers named in `data/static.json`. | Low |
| `onmessage` (worker) | Load, compute and explain requests from the page; internal errors are logged in the console. | Low |

## `web/app.js` — the page

| Function | Purpose | Security impact |
|---|---|---|
| `stored` / `store` | Read and write `localStorage`, ignoring errors (blocked storage throws). | Low |
| `loadSaved` | Reads a saved setting; any parse error falls back to the default. | **Medium**: untrusted stored data. |
| `inBounds` | Whether a lon/lat is inside the map area (the server's `MAP_BOUNDS`). | Low |
| `tierOfCode` | Color code → legend tier. | None |
| `showField` / `setField` / `readField` | Unit fields (Wh per distance, weight, payload, manual temperature): each keeps its US value in `canon`, shown and typed in the current units. | Low |
| `U` (helpers) | US values → the current units for display (distance, elevation, temperature, Wh per distance), and the unit names. | None |
| `vLabel` | A vehicle's label with its EPA range in km when metric. | Low: third-party labels; callers escape or use `textContent`. |
| `defaultUnits` | Miles for US, UK, Liberia and Myanmar locales and plain "en", km otherwise. | None |
| `setUnits` | Switches mi / km: relabels the unit fields and the model list, redisplays their values, and sets the map scale. | Low |
| `setMassUnit` / `showUnitFields` | Switches lb / kg for weight and payload; relabels each unit field and shows its value in the units it's in now. | Low |
| `buildLuts` / `initKeyColors` / `recolor` | Key colors: builds the code → color tables from the tiers' colors, adds a color picker per key entry in Settings (saved in `evrisk.colors`, checked as #rrggbb), and repaints the map, key and road details when one changes. Turned off for now: only `buildLuts` runs; the saved-color load, the `initKeyColors()` call and the Settings rows are commented out. | Low: picker values are checked as hex before use; labels are fixed strings. |
| `vehicleNote` | The vehicle note (EPA range in the current units), set with `textContent`. | Low |
| `fetchBuf` | Downloads a binary file with progress. | Low |
| `parseGeom` | Reads the binary geometry header and arrays; checks the path starts never decrease and stay within the vertex count. | **Low**: a malformed file throws instead of hanging the tab or allocating gigabytes. |
| `loadGeom` | Loads the highway geometry. | Low |
| `buildLite` / `liteTileData` | The highways split into 2° tiles, each tile's lines copied out when it first comes into view. | None |
| `liteOverview` / `paintOverview` | Zoomed out: a grid overview (one straight line per pair of grid cells a road crosses between, in tiles), colored with the worst code among the road pieces each line stands for. | None |
| `liteLayers` / `liteClick` / `paintRoads` | The highway layers for the current view (overview tiles or detail tiles in view); a click on the overview opens the nearest real road piece; recoloring marks tiles and overviews to repaint when next drawn. | Low |
| `mb` (in `loadGeom`) | Bytes → MB text. | None |
| `tileBox` | Lon/lat box of a tile. | None |
| `viewBox` | Visible area with padding. | None |
| `hits` | Box overlap test. | None |
| `visibleTiles` | Tiles in view, nearest the center first. | None |
| `updateChunks` | Rebuilds the tile load queue and starts loaders. | None |
| `loadNext` | One tile loader: fetch, parse, color, store. | Low |
| `capTiles` | Drops the oldest off-screen tiles above the memory cap. | **Low**: memory bound. |
| `dropOffscreenTiles` | Keeps only nearby tiles after a scenario change. | None |
| `showProgress` / `hideProgress` | Progress bar (text set with `textContent`). | Low |
| `layerData` | Stable deck.gl data object per layer (so redraws don't rebuild GPU buffers). | None |
| `paint` | Colors every vertex from the result codes (a trip's unreachable roads fully transparent). | None |
| `fillSelect` | Fills a dropdown; values and labels are escaped. | **Medium**: third-party vehicle labels go into HTML. |
| `onYear` / `onMake` / `onModel` | Vehicle dropdown chain; fills the car's estimates (`textContent` for the note). | Low |
| `scenario` | Collects the panel into the scenario JSON (the server re-validates everything). On the From a start tab the reserve is 0 and the start is included. | **Medium**: produces the request body. |
| `startScenario` | The start as sent: lon/lat to the server; the chosen road piece end or charger to the worker. | Low |
| `tripMode` / `setTripMode` | Which Trip tab is on; switching shows Reserve and Leave DC, or Leave start at % and the start controls, and starts picking if there's no start yet. | None |
| `setPicking` | Turns start-point picking on or off. The button is blue only while it says "Pick start on map". | None |
| `snapStart` | Static site: the nearest drawn road vertex to a point, its road piece, and the nearer end along the road, with the distance from the point. | None |
| `setStart` | Sets or clears the trip start (at a charger, snapped on the static site), switches to the From a start tab, and recomputes. | Low |
| `updateStartNote` | Shows the start: the snapped road from the server (escaped OSM name), or on the static site the charger (escaped name) or how far the snap moved it. | **Medium**: third-party text into HTML. |
| `saveState` | Saves the panel, the Trip tab and the start (lon/lat, and a charger's id) to `localStorage`. | Low |
| `schedule` | Debounces recomputes. | None |
| `sleep` | Promise timer. | None |
| `compute` | Posts the scenario as JSON, polls progress, fetches and applies the result; errors shown with `textContent`. On the static site it asks the worker instead. On the From a start tab with no start yet, it clears the colors instead. | **Medium**: talks to the API; must keep sending `application/json`. |
| `staticFile` | Static site: downloads the charger list (or an older export's geometry file) in parts. | Low |
| `staticGeom` | Static site: puts the geometry file back together from the node positions, the in-between vertices and the road pieces' nodes. Refuses arrays that don't fit each other or a piece that names an unknown node; `parseGeom` then checks the result. | Low |
| `startWorker` | Static site: starts the compute worker and routes its messages. | Low |
| `workerCompute` / `pumpWorker` | Static site: one compute at a time in the worker; a waiting request is dropped when a newer one arrives. | None |
| `workerExplain` | Static site: asks the worker for a clicked road's routes. | None |
| `piecesCoords` | Static site: a route's road pieces (reversed where driven backwards) → drawn coordinates; out-of-range pieces are skipped. | Low |
| `showStaticInfo` | Static site, when the worker can't give the routes: a clicked road's margin from its color code. | Low |
| `applyResult` | Parses the binary result and recolors everything. | Low |
| `tripView` | Whether the colors shown (or the empty map waiting for a start) are a trip's. | None |
| `renderLegend` | Legend with tier miles (numbers forced finite); a trip lists only the four reachable tiers, with shares of the reachable miles. | **Low**: only constants and numbers go into HTML. |
| `stationData` | Charger markers to draw (cached). | None |
| `render` | Builds the deck.gl layers. | None |
| `roadClick` | Click on a road: pick a start or show details. | None |
| `stationHtml` | Charger details as HTML: every text field escaped, numbers forced finite. | **High**: AFDC and OpenStreetMap text into HTML (stored-XSS guard). |
| `port` (in `stationHtml`) | One "n× plug" entry with a numeric count. | Medium |
| `esc` | HTML-escapes `& < > " '`. | **High**: the XSS guard everything else relies on. |
| `num` | Any value → a finite number (else 0). | **High**: makes numbers safe to put into HTML. |
| `paintSwatches` | Sets swatch colors via the style property (the CSP forbids inline styles). | Low |
| `swatch` | Swatch element with numeric color data. | Low |
| `showStation` | Charger panel with the Start-trip (only where trip mode is offered) and Exclude buttons (`data-` attributes, no inline handlers). | **Medium**: third-party text, escaped through `stationHtml`. |
| `onInfoClick` | Delegated click handler for the panel buttons. | Low |
| `setExcluded` | Adds or removes excluded chargers, saves, recomputes. | Low |
| `updateExclNote` | "N chargers excluded" (`textContent`). | None |
| `closeInfo` | Closes the panel and clears drawn routes. | None |
| `shotSettings` | The screenshot's settings lines: the car (and any edits to it), leave/arrive (or for a trip, the start's battery and "no charging"), speed if not 100%, payload, temperature, the levels or minimum power that count, and charger options that differ from the defaults. | None |
| `shotColumn` | Draws (or only measures) the screenshot's left column on a canvas: settings, the full key with tier miles and markers, credits. Canvas text only, so no value is parsed as HTML. | Low |
| `shotMap` | Redraws MapLibre's and deck.gl's WebGL canvases and copies them in the same task (a WebGL canvas keeps its picture only until it's shown). Uses the overlay's `_deck`, internal to the pinned deck.gl 9.1. | None |
| `makeScreenshot` | Waits for the map's tiles, then builds the PNG: column on the left, map at device resolution on the right. | None |
| `showScreenshot` / `closeScreenshot` | Preview with **Download PNG** (a blob URL, which the CSP's `img-src blob:` allows) and Close (also Escape or a click outside); the URL is released on close. | None |
| `tripHtml` | Suggested-route panel (escaped names, numeric values). | **Medium**: third-party names into HTML. |
| `stopName` / `legRow` / `pct` (in `tripHtml`) | Stop names (escaped), leg rows, rounded numbers. | Medium |
| `showInfo` | Road details panel, from the server's `/api/explain` or (static site) the worker's `explainRoad`; waits for a result, ignores stale replies, escapes the road name. | **High**: OSM road names into HTML. |
| `leg` / `pct` (in `showInfo`) | One route leg's details (escaped names, numeric values). | Medium |
| `setPanelOpen` (in `init`) | Collapses or opens the settings panel (body class `panelClosed`), resizes the map, remembers the choice in `localStorage`. The saved state (else closed below 700 px wide) is applied before the map is created, so the first view fits. | None |
| `isMobile` / `mobileGate` | Phones and tablets: a notice (not optimized for mobile, about 70 MB) that holds back the map and all data until Continue. | None |
| `init` | Opens on the contiguous US (keeping the key's width clear where there's room) with the 2026 Model Y Long Range AWD as the default car (matched by make and model, else that model's newest year), unless saved settings say otherwise. Builds the map on OpenFreeMap's dark style (its host is in the CSP), adds the hill shading under the basemap's roads and labels, brightens place names, credits the road data (linked to OpenStreetMap's copyright page and `licenses.html`), loads data, keeps only well-formed tile tiers, restores saved settings (panel inputs only, plain values, a start point inside the map), hides trip start on the static site and the highways-only build (`chunks.json` `highways`), wires the controls. | **Medium**: restores untrusted saved state. |
| `setKeyOpen` / `showZoom` / `set` / `setMode` / `okTier` / `plain` (in `init`) | Legend toggle, zoom label, input setter, weather mode buttons, tile-tier check, plain-value filter. | Low |
