# EV Range Risk Map: details

Everything the [README](../README.md) leaves out: how the map behaves, how it's built, how to rebuild
the data, and where the data comes from.

**Contents:** [Run it](#run-it) · [What the colors mean](#what-the-colors-mean) · [Trip from a start](#trip-from-a-start) · [Project layout](#project-layout) · [Security](#security) · [How it's built](#how-its-built) · [Energy model](#energy-model) · [Rebuilding the data](#rebuilding-the-data) · [Data sources and licenses](#data-sources-and-licenses) · [Known limits](#known-limits)

## Run it

One-time setup (Python 3.10+):

```powershell
python -m venv .venv
```

```powershell
.venv\Scripts\python -m pip install -r requirements.txt
```

The map needs the built data in `data/build` (see [Rebuilding the data](#rebuilding-the-data)). Then:

```powershell
.venv\Scripts\python server.py
```

Open http://localhost:8765. To use another port, set `PORT` (1024–65535) before starting. The server only accepts connections from this computer.

- **First start after a build** takes a while, all of it cached in `%LOCALAPPDATA%\ev-range-risk`:
  - about 1.5 minutes to write an uncompressed copy of the graph (about 9 GB);
  - a copy of the map's road tiles (840 MB), so they don't come over the network share;
  - about 20 minutes for the contraction hierarchy's node order (in the background, cached in `cch.npz`). The map works meanwhile, just with slower recomputes.

  Later starts take about 15 s, and caches from older builds are deleted automatically.
- **First page load:** the browser loads the 69 MB highway file once. After that it revalidates the file instead of downloading it again.
- **Each settings change** shows a progress bar while the server recomputes, and a newer change cancels the one still running. Typical times for the whole map (US and Canada):

| Change | Server | In the browser |
|---|---|---|
| Reserve %, leave-DC %, charger toggles | ~1.1 s | ~1.4 s |
| Car or temperature | ~3 s | ~3.3 s |
| Trip from a start point | ~4–5 s | ~4–5.5 s |

Highways are always shown. Rural and forest roads load area by area from zoom 5.5, and residential streets from about city level (zoom 10). Tiles start loading while you pan, nearest the center first. Loaded areas stay loaded until you change a setting; then only the ones around the current view are kept.

## What the colors mean

| Tier | Meaning |
|---|---|
| Comfortable | 25%+ of the battery left above your reserve after the round trip |
| Tight | 10–25% left |
| Very tight | 0–10% left |
| Can't get back | You can reach it, but you can't get to a charger again without dipping below your reserve |
| Can't reach | You can't get there from any charger, even one way |
| No road route | The road isn't connected to the rest of the network (islands, gaps in OSM) |

Click a road to see the charger you'd come from and the nearest charger you could get to, with miles, climb, temperature and kWh for each leg. Both routes are drawn on the map.

The **Settings** section at the bottom of the panel changes how the page shows things, never the map, so nothing recomputes (each choice is remembered):

- **Distance, mi / km:** miles, feet, °F and Wh/mi, or kilometres, metres, °C and Wh/km. Without a saved choice, US and UK English browsers start in miles and the rest in km.
- **Weight, lb / kg:** vehicle weight and payload. Until you choose, it follows the distance switch.
<!-- Key colors are turned off for now (commented out in web/index.html and web/app.js):
- **Key colors:** a color picker per entry in the key. The map, the key, road details and screenshots recolor as you pick; **Reset to default** puts the original colors back.
-->

The Reserve setting starts at 0%: the colors already show how much battery you'd have to spare.

The tab on the settings panel's right edge collapses it, giving the map the whole window (remembered; on a phone-sized screen the panel starts collapsed).

**Generate Screenshot** (below the Chargers section) makes a PNG of the map as framed, with a column on the left: the car, trip, temperature and charger settings (only the ones that differ from the defaults are listed, beyond the basics), then the full key with road miles per tier and the charger markers shown, and the data credits. A preview opens with **Download PNG**.

Click a charger and choose **Exclude this charger** to see the map without it, for example one you know is broken. Excluded chargers turn red with a white ring and stay on the map at every zoom level. Click one and choose **Use this charger again** to bring it back. The Chargers section shows how many are excluded and has **Use all again**. The list is saved in the browser by station ID, so it survives reloads and data rebuilds.

The **Chargers** section picks which chargers count, in one of two ways:

- **By level:** switch DC fast, Level 2 and Level 1 on or off. The Level 2 and Level 1 lines also set how long you'd wait there.
- **By power:** set a minimum power (1 to 350 kW). Every charger rated at least that much counts, whatever its level. It uses each site's highest listed power from AFDC. A site without a listed power counts as 50 kW if it's DC fast and 7.2 kW if it's Level 2; about 0.3% of DC fast sites and 13% of Level 2 sites have none.

In both modes, the wait times and the restricted-access, temporarily-unavailable and reliability settings still apply. RV parks have no switch on the page and don't count (the server still supports them).

## Trip from a start

The **Trip** section has two tabs, like the Chargers section. **From chargers** is the map described above. **From a start** scores every road for a trip from one place instead: choose the tab, then click the map where the trip starts (**Move start** picks a new spot). You can also open a charger and choose **Start a trip here**. Set **Leave start at %**, the battery you leave with. It shows how far that one charge takes you: there's no charging on the way.

- **No reserve, no charging.** The tab has no Reserve or Leave DC setting: the colors already show the battery left, so a road you'd reach with 3% to spare is Very tight.
- **Roads you can't reach aren't colored.** The rest use the same colors as the map: the key lists Comfortable, Tight, Very tight and Can't get back (reachable, but no charger after it), with each one's share of the roads you can reach.
- **What the colors show:** the battery you'd have at each spot, driving there from the start on the least energy, minus the energy to reach the nearest charger after it. So green roads are ones you can reach and still get to a charger with plenty left; red ones you can reach but would be stranded.
- **Click a road for the route:** the drive from the start that uses the least energy, with its miles, climb, temperature and kWh, the battery you arrive with, and the way on to the nearest charger.
- **Where the start goes:** the server moves it to the nearest road it can start from and names the road. The highways-only map (the static site and `server.py --highways`) only has highways and main rural roads, so a click in town can land a few miles away on the nearest one; the note under the tab says how far.
- The tab and the start point are remembered. **From chargers** goes back to the map; the start stays saved for next time.

## Project layout

| Path | What it is |
|---|---|
| `server.py` | Entry point: loads the model and starts the web server |
| `evmap/web.py` | HTTP layer: API, static files, and the security checks and headers in front of them |
| `evmap/scenario.py` | Validates every setting the browser sends (the only way user input reaches the model) |
| `evmap/jobs.py` | Background computation jobs |
| `evmap/model.py` | Loads the road graph; computes and explains scenarios |
| `evmap/core.py`, `evmap/cch.py`, `evmap/tripsearch.py` | Routing data structures and numba search kernels |
| `evmap/checks.py` | Structural checks on cached arrays before the numba kernels index with them |
| `evmap/strings.py`, `evmap/logs.py` | Pickle-free string tables (road names); startup output |
| `web/` | The page: `index.html`, `app.js`, `style.css` |
| `pipeline/` | Downloads the raw data and builds `data/build` |
| `tests/` | Unit tests for input validation, the HTTP security checks, the cache-file checks and string tables |
| `docs/DETAILS.md` | This document |
| [`docs/SECURITY.md`](SECURITY.md) | Security review: threat model, findings, fixes, and what's left |
| [`docs/FUNCTIONS.md`](FUNCTIONS.md) | Every function: its purpose and its security impact |

Run the tests with:

```powershell
.venv\Scripts\python -m unittest discover -s tests -t .
```

## Security

The server is built to run on your own computer and listens only on 127.0.0.1. Other web pages open in the same browser can still try to reach it, so it checks the Host header (against DNS rebinding), refuses cross-site API calls, takes the scenario only as a size-limited JSON POST, and validates every value before it reaches the numba kernels, which don't bounds-check; cached graph files are structure-checked for the same reason. The page escapes all third-party text (OpenStreetMap names, charger data) and runs under a strict Content Security Policy that names the exact library and map-tile URLs it may load. The two CDN libraries are pinned with Subresource Integrity hashes. No data file is ever unpickled, and the pipeline's downloads are size-limited and only kept once complete. See [SECURITY.md](SECURITY.md) for the full review, and read its "Hosting it publicly" section before putting the server on the internet.

## How it's built

- `server.py` and `evmap/jobs.py` run each scenario as a background job (`/api/compute` → `/api/progress` → `/api/result`). A newer change cancels the job still running. `/api/explain` answers clicks on single roads with targeted searches, one at a time.
- `evmap/core.py` builds the **core graph** (cached next to the local graph copy):
  - prunes dead-end branches (cul-de-sacs, spur roads);
  - contracts pass-through chains;
  - the result is 39% of the full graph's nodes (8.9M). Searches run on it, and the removed points are filled in exactly afterwards.
- `evmap/cch.py` builds a **customizable contraction hierarchy (CCH)** over the core graph, in numba:
  - **Node order** (once per road build): nested dissection by inertial flow. The graph is split along one of four directions at a minimum vertex cut (max flow between the 25% of nodes at each end), recursively, with each separator ranked above both halves.
  - **Chordal fill:** eliminating nodes in that order gives 60.8M shortcut arcs, each node with at most 363 higher neighbors.
  - **Customization** (once per car and temperature, ~1.2 s): every shortcut gets its cheapest energy through lower nodes (668M triangles), run in parallel by elimination-tree height.
  - **Query** (every change, ~0.25 s): one upward and one downward sweep over all arcs (PHAST). This gives exact distances from every counted charger to every node, and from every node to the nearest charger, both at once. They match plain Dijkstra to within float rounding (about 1e-6 kWh).
- **What happens after a change:**

  | What changed | What the server does |
  |---|---|
  | Display options, or the same scenario again | Reuses the result |
  | Reserve %, leave-DC %, charger toggles | Runs the two sweeps again with the new chargers and starting batteries |
  | Car or temperature | New energies, a new customization, then the sweeps |

- Until the CCH is loaded (the first ~10 s after startup, or the first ~20 minutes after a road rebuild), the server uses the older path: a Dijkstra with a whole-watt-hour bucket queue, incremental updates, and an instant preview after car changes.
- `evmap/tripsearch.py` holds the other numba kernels: parallel per-road energy, the Dijkstra fallback with its incremental and preview helpers, the start-point search (it can also recharge at chargers on the way, which makes it a different problem from shortest paths, so it doesn't use the CCH; trips from a start currently don't charge), and the suggested-route search.
- `pipeline/build_graph.py` writes:
  - `graph.npz`: the routing graph, with nodes numbered along a Z-order curve for memory locality;
  - `way_names.npz`: road names as UTF-8 bytes plus offsets (no pickle);
  - three render tiers:
    - `geom.bin`: interstates, US routes and primary roads, always loaded;
    - `chunks/r_*.bin`: secondary, rural and forest roads in 2° tiles, from zoom 5.5;
    - `chunks/s_*.bin`: residential streets in 0.5° tiles, from zoom 10.
- Each road layer keeps the same data object for as long as it exists, and recoloring swaps in a new color buffer. deck.gl rebuilds a layer's GPU buffers whenever its `data` object changes, which used to cost about 0.7 s on every pan step. Tiles that slide just off screen stay as hidden layers, so panning back doesn't rebuild them.
- The server only listens on this PC, so it sends data uncompressed. Map data files are copied to the local cache at startup, so tiles don't come over a network drive.

## Energy model

Computed in `evmap/tripsearch.py` (`_edge_e`). For each road piece (≤ ~1 mile long), in each direction:

- **Driving:** EPA highway Wh/mi × (0.6 + 0.4·(speed/60 mph)²). Gravel or dirt roads add 15% and are capped at 30 mph.
- **Cold:** drivetrain and battery use 0.35% more energy for every °F below 50 °F. Cabin heat uses 0.065 kW per °F below 60 °F, capped at 6 kW; a heat pump cuts that to 45–85% depending on temperature. AC costs a little above 75 °F.
- **Elevation:** smoothed along each road over ±250 m, so canyon walls in the ~110 m terrain grid don't add fake climbs. Climbing costs m·g·h at 90% efficiency. On descents, gravity first covers the driving load, and what's left over is recovered at 60% through regen.
- **Temperature:** each road gets its own month's average or average daily low from climate normals (PRISM 1991–2020 in the US, CHELSA 1981–2010 in Canada), or you can set one manual °F for everywhere.

Usable battery is estimated as EPA range × EPA kWh/100 mi × 0.9. Weight and heat pump are guesses. All of these can be edited in the panel.

## Rebuilding the data

```powershell
.venv\Scripts\python pipeline\download.py
```

That fetches chargers (US and Canada), climate normals (PRISM for the lower 48; CHELSA for Alaska, Hawaii and Canada, about 2.7 GB of global files that are cropped to about 300 MB and then deleted; changing `CHELSA_BOX` fetches them again) and EPA vehicles. Set `NLR_API_KEY` to use your own key from https://developer.nlr.gov/signup/ instead of `DEMO_KEY`. The key goes in a request header, so it never appears in URLs or error messages. Keep it out of the repository: set it in your environment, not in a file.

```powershell
.venv\Scripts\python pipeline\build_vehicles.py
```

The OSM road extracts (`data/raw/osm/<region>-latest.osm.pbf`, about 12 GB for the US and 5 GB for Canada) come from https://download.geofabrik.de/north-america/. Download any missing ones with the command below; each file is checked against the MD5 checksum Geofabrik publishes. Add `--update` to also refresh the ones you have:

```powershell
.venv\Scripts\python pipeline\download_osm.py
```

```powershell
.venv\Scripts\python pipeline\build_graph.py
```

To refresh only the chargers, run `download.py afdc` and then `build_graph.py`; the per-region OSM extracts are cached in `data/build/osm_*.npz`, and their charging stations in `data/build/osm_chargers_*.json` (delete those to pick up newer OSM chargers).

**Chargers AFDC misses.** AFDC misses some chargers, many of them Tesla destination chargers at hotels. The build adds them from two more sources, in this order: Open Charge Map (`download.py ocm`, below), then OpenStreetMap charging stations (`amenity=charging_station`). A station from either counts only if no station already in is within 300 m, nor one of the same network within 1.5 km, and new stations within 60 m of each other are one site. Open Charge Map's connection types and levels give the ports. For OSM, plug types come from the `socket:*` tags; a Tesla plug is DC if it's rated 25 kW or more or the name says Supercharger, otherwise Level 2. A station without socket tags is taken as Level 2 (DC for Supercharger and DC-only networks such as Electrify America and EVgo). E-bike chargers and stations with only European plugs are left out. Open Charge Map adds about 2,400 chargers (about 450 DC fast) and OSM about 1,800 more (about 190 DC fast). Their popup names the source.

Open Charge Map needs a free API key (https://openchargemap.org/site/profile/applications). Set it as `OCM_API_KEY` in your environment, not in a file, then:

```powershell
.venv\Scripts\python pipeline\download.py ocm
```

It fetches only stations from data providers whose license allows reuse: OCM's own contributors (CC BY 4.0) and providers under CC0 or CC BY. It skips OCM's copy of AFDC, providers without a license and the non-commercial one. Without a key the step is skipped and the build uses AFDC and OSM only. Extracts made before December 2026 used pickled arrays: delete `data/build/osm_*.npz` once and `build_graph.py` re-extracts them in the new format.

### Highways-only build (low memory)

A smaller copy of the map with only motorways, trunk roads and primary highways (US routes, provincial highways), for testing or for hosting on a small machine. It reads the same OSM extracts, terrain tiles and climate data as the full build, and writes to `data/build_highways/` without touching `data/build/`:

```powershell
.venv\Scripts\python pipeline\build_graph.py --highways
```

```powershell
.venv\Scripts\python server.py --highways
```

Measured on the US (all 50 states) and Canada:

| | Full build | Highways only |
|---|---|---|
| Build time (extracts already made) | — | about 4 minutes |
| Road nodes / directed edges | 25.2M / 57.9M | 2.3M / 3.4M |
| `graph.npz` + road names | 3.3 GB | 0.26 GB |
| Local cache (`%LOCALAPPDATA%\ev-range-risk`) | about 11 GB | 1.1 GB |
| Server memory (peak working set) | about 20 GB | 2.5 GB |
| Shortcut hierarchy, first start | about 20 minutes | 46 s |
| Recompute (reserve %, charger toggles) | ~1.1 s | ~0.5 s |
| Chargers and RV parks on the network | 118,551 | 113,074 |

**Charger links.** Without local streets, ramps end where the crossroad used to be, and a town's highways often don't meet. A charger attached to one of them (one carriageway, a ramp end, US-90 through Van Horn) could then only be reached, or left, through a long detour, so the highway beside it didn't benefit. The build checks every charger: any road within 3 km whose traffic can't reach the charger, or get back from it, within twice the straight distance plus 2 km gets a link to the charger's node, standing in for the town streets (at most 5 per charger, 1.25 × the straight distance, 30 mph, not drawn). About 43,000 chargers get links; the rest already connect properly.

**Turnaround links.** The missing crossroads also cut freeways in two directions. At most rural interchanges both ramps on each side end where the crossroad was, so in the highways-only build you could get off and back on going the same way, but not cross over to go back: the next turnaround could be 40 miles on, and the two carriageways of I-25 between Casper and Buffalo were colored differently. The build finds every node where a road it drops met one it keeps (a ramp's end, the stub left of a crossroad, a side street on a divided highway) and checks the others within 800 m, with the same test as a charger's (twice the straight distance plus 1.5 km): each one it can't reach, or be reached from, gets a link (only the nearest, 1.25 × the straight distance, 30 mph, not drawn).

Limits: only highways are colored, and there are no rural or street tiles. Chargers up to 3 km from a highway are attached to its nearest point (motorway ramps only when there's no trunk or primary road nearby), and the drive to and from them isn't counted. Places whose main road is tagged secondary, common in the rural West, drop out. Both builds keep separate caches, so you can switch between them; they use the same port, so run one at a time (or set `PORT`).

### Static site (no server)

The highways-only map can also run as plain static files: the browser downloads the routing data once and computes the map itself in a Web Worker (`web/worker.js`, `web/compute.js`), so any static host can serve it and nothing runs on a server. Clicking a road shows the same details as the server: the route from the best charger and to the nearest one, drawn on the map, with miles, climb, temperature and kWh. The browser finds them by following the distances it already computed for the map, so a click answers at once. The static data has no road names or elevations, so the panel leaves those out. Trips from a start work too: the browser runs the server's trip search on the same data, and its route search for a clicked road (about 0.1–1 s).

```powershell
.venv\Scripts\python pipeline\export_static.py
```

That writes `data/static/` (about 0.3 GB raw, 55 files, none over 9 MiB, so it fits Cloudflare Pages' 25 MiB limit). After editing anything in `web/`, `export_static.py --page` copies just the page files again. To try it locally:

```powershell
.venv\Scripts\python -m http.server 8770 --bind 127.0.0.1 --directory data\static
```

Then open http://localhost:8770.

- **First visit** downloads about 70 MB (gzipped parts: routing arrays 55 MB, road geometry 9 MB, chargers 5 MB), then the browser's cache keeps it. On a phone or tablet the page first says it isn't made for mobile and how much it downloads, and loads nothing until **Continue**. The tab uses about 0.55 GB of memory (the last result's distances are kept for road clicks), and about 80 MB more after the first click (lookup tables for the routes).
- **The highways are drawn in pieces**, because a phone's GPU can't redraw 2.8 million lines for every frame: below zoom 6.5 an overview on a grid (4 km cells below zoom 4.5, 1 km above), where overlapping roads show the worst margin among them, and from zoom 6.5 the real lines, only for the 2° tiles in view. The page also draws at no more than 2 device pixels per CSS pixel. On a screen narrower than 700 px the key and the road details are hidden while the settings panel is open, since the panel covers nearly the whole screen.
- **Each change** takes about 0.2–0.4 s (chargers, reserve) or 0.6–0.9 s (car, month, temperature) on a desktop, single-threaded.
- **Smaller download:** the export leaves out what the browser can rebuild (the downward half of the shortcut hierarchy), stores whole-number arrays as differences or with their bytes regrouped where that compresses better, and rounds four inputs: lengths and climbs to 0.1 m, temperatures to 0.1 °C, and the drawn lines to 0.00001° (about 1 m), each line running between its two nodes' positions. Against the server on the unrounded values, 0.1–0.3% of road pieces come out one percentage point of battery different (measured on six of the check's scenarios), and at most 85 of 2.8 million change color tier.
- **Same colors as the server:** `compute.js` is a line-for-line port of the map and trip kernels. The check gives the server the same rounded inputs, so every color has to match. `pipeline\check_static.py` (needs Node.js) runs 14 scenarios both ways (3 of them trips from a start) and compares every road piece; all match exactly. (On a trip, the browser can't tell "disconnected" from "not reachable", but neither is drawn.) It also compares what a click shows for 60 sample roads per scenario: margin, arrival, and the energy in and out, within 0.1 kWh, since two equally good routes can tie; for a trip, that the suggested route costs no more than the server's (energy plus stop waits, within 1%: both searches keep only a few partial routes per spot, so on a long trip either can come out slightly ahead). Run it after changing either side.
- **Hosting:** upload `data/static/` as is, replacing the old `data/` folder. Each data part's name carries a hash of its contents and the page always revalidates `data/static.json`, so a browser can't mix cached parts from an older export with a newer one. The scripts (`app.js`, `compute.js`, `worker.js`) keep fixed names, so a host's cache can serve old copies after an upload: Hostinger's CDN keeps `.js` files for a week. Purge or turn off the cache after uploading changed scripts. `_headers` sets the same security headers as the server for hosts that read it (Cloudflare Pages, Netlify).
- **Licenses:** the site ships OpenStreetMap-derived data to every visitor, so that data goes out under the ODbL. The export puts the ODbL notice in `data/LICENSE.txt`, and the page credits OpenStreetMap with a link to its copyright page and links to `licenses.html` (all data sources, the ODbL terms, the code license). Add a link to your published source with `--source-url https://…` (kept for later exports).

To add states or provinces:

1. Edit `pipeline/config.py` (`US_STATES` or `CA_PROVINCES`). Regions outside the US and Canada also need `CHELSA_BOX` and `MAP_BOUNDS` in `evmap/scenario.py` (and `maxBounds` in `web/app.js`) to cover them.
2. Download the new `.osm.pbf` files.
3. Run `download.py afdc`.
4. Run `build_graph.py`.
5. Restart the server.

## Data sources and licenses

Check these terms before publishing the data or hosting the map:

- **Roads:** © OpenStreetMap contributors, under the Open Database License (ODbL). Shared maps must credit OpenStreetMap, and a published copy of the road database has to stay under the ODbL. The page credits it (linked) in the panel footer and the map corner, and `web/licenses.html` lists every source and license.
- **Chargers:** Alternative Fuels Data Center (U.S. DOE / National Laboratory of the Rockies). Its terms ask for that credit and forbid using their names to endorse anything; the data is provided as is. Canadian stations come to AFDC from Natural Resources Canada. Chargers AFDC lacks come from [Open Charge Map](https://openchargemap.org) (its contributors under CC BY 4.0; JuiceNet, Greems Technologies, Asynio and Electric Era under CC0; AddÉnergie under CC BY 3.0, credited on the licenses page) and from OpenStreetMap (ODbL, like the roads).
- **Temperatures:** PRISM Group, Oregon State University, https://prism.oregonstate.edu (1991–2020 normals, lower 48). PRISM's terms ask for its name, URL and the date you accessed the data. Alaska, Hawaii and Canada: CHELSA v2.1 climatologies (CC0 1.0), cited as Karger et al. 2017, *Scientific Data* 4, 170122, and Karger et al. 2021, EnviDat, doi:10.16904/envidat.228.
- **Vehicles:** EPA fueleconomy.gov (U.S. government data).
- **Elevation:** AWS Terrain Tiles (Mapzen terrarium), which combine several sources with their own attributions. The registry asks for the citation "Terrain Tiles was accessed on DATE from https://registry.opendata.aws/terrain-tiles".
- **Access dates:** `web/licenses.html` and the `DATA_LICENSE` text in `pipeline/export_static.py` state when the PRISM and terrain data were downloaded. If you download them again, update those dates before you publish a build.
- **Basemap:** [OpenFreeMap](https://openfreemap.org) dark style (© OpenMapTiles, data © OpenStreetMap contributors): free, no account or key. MapLibre shows its credit automatically.
- **Code:** AGPL-3.0-or-later, see [LICENSE](../LICENSE). It covers the code only; the data keeps the terms above.
- **Libraries:** MapLibre GL JS (BSD-3-Clause) and deck.gl (MIT) from unpkg; NumPy, SciPy, Numba, rasterio, Pillow, pyosmium and requests on the Python side.

## Known limits

- Roads near the Mexican border look worse than they really are, because chargers across it aren't loaded. Nunavut isn't included (it has no roads to the rest of the continent), nor are the few roads on Alaska's western Aleutians past the 180° meridian (Shemya, Attu).
- Ferries aren't routed. Hawaii's islands, Vancouver Island, Newfoundland, Southeast Alaska's towns (Juneau, Ketchikan, Sitka) and other places without a road link are computed on their own, using only their own chargers.
- The temperature sources change at the border: PRISM (1991–2020) in the lower 48 and CHELSA (1981–2010) in Alaska, Hawaii and Canada. CHELSA's older period runs a little colder, roughly 0.5 °C.
- Distances and temperatures are shown in miles and °F, also in Canada.
- Seasonal closures are ignored. Routes may use summer-only passes, e.g. Lemhi/Bannock Pass out of Salmon toward Dell, MT.
- Roads OSM marks as under construction are left out, except `construction=minor` (works on a road that stays open). A road tagged as closed for works is a gap, so check odd detours around one.
- Forest service roads are included only when OSM marks them passable (track grade 1–3 or a gravel/paved surface). Unclassified forest roads are included.
- RV parks are assumed to have a 14-50 outlet that allows EV charging. Call ahead; many close in winter.
- AFDC station status can lag reality. Arco's DC charger, for example, is currently marked temporarily unavailable.
- Chargers from Open Charge Map and OpenStreetMap are less certain than AFDC's: some may have closed, and plug counts and power are often missing. Click one and switch it off if you know it's gone.
- Not included: wind, rain/snow on the road, battery aging, or charging time.
