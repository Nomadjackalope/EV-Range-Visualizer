# EV Range Risk Map

![The map of the US and Canada, with roads colored by battery left after a round trip from the nearest charger](docs/screenshot.webp)

A local map of every drivable road in the 50 states, DC and Canada. Each road is colored by how much
battery you'd have left after driving **from the best charger to that spot and on to the nearest
charger**. It's meant to show where an EV trip gets risky, not to plan a route.

| Color | Meaning |
|---|---|
| Green | 25%+ of the battery left after the round trip |
| Yellow | 10–25% left |
| Orange | 0–10% left |
| Red | You can reach it, but can't get to a charger again |
| Purple | You can't get there from any charger, even one way |
| Grey | The road isn't connected to the rest of the network |

Pick the car, battery levels, payload, temperature and which chargers count; the map recolors in a few
seconds. Click a road to see the route from the best charger and on to the nearest one, with miles,
climb, temperature and kWh. You can also score every road for a trip from one start point.

Live demo: https://nomadjackalope.com/evrange

- This only shows highways or major roads

## Run it

The map data isn't in the repository, so there are three steps: install, download the raw data, then
build and start either the large or the small map. Both sizes need the same downloads.

### 1. Install (Python 3.10+)

```powershell
python -m venv .venv
```

```powershell
.venv\Scripts\python -m pip install -r requirements.txt
```

### 2. Download the raw data

About 17 GB of OpenStreetMap extracts plus chargers, temperatures and the EPA vehicle list, into
`data/raw`. Run these in order:

```powershell
.venv\Scripts\python pipeline\download.py
```

```powershell
.venv\Scripts\python pipeline\build_vehicles.py
```

```powershell
.venv\Scripts\python pipeline\download_osm.py
```

No account or API key is needed.

### 3. Build and start one of the two maps

The first build also reads every OSM extract and downloads terrain tiles, so it takes much longer than
later ones.

**Large: every road, about 20 GB of RAM**

```powershell
.venv\Scripts\python pipeline\build_graph.py
```

```powershell
.venv\Scripts\python server.py
```

**Small: highways and main roads only, about 2.5 GB of RAM**

Motorways, trunk roads and primary highways (US routes, provincial highways), for testing or a small
machine. It writes to `data/build_highways/` and leaves the large build alone. It can also be exported
as a [static site](docs/DETAILS.md#static-site-no-server) that needs no server, like the live demo.

```powershell
.venv\Scripts\python pipeline\build_graph.py --highways
```

```powershell
.venv\Scripts\python server.py --highways
```

Either way, open http://localhost:8765 once the server says it's ready. The first start after a build
is slow; see [Run it](docs/DETAILS.md#run-it) in the details.

## More

- [Details](docs/DETAILS.md): using the map, how it's built, the energy model, rebuilding the data, known limits
- [Security review](docs/SECURITY.md): read "Hosting it publicly" before putting the server on the internet
- [Function guide](docs/FUNCTIONS.md): every function and its security impact

## Data and license

Estimates only, not for navigation. Wind, weather on the road, battery aging and charging time aren't
modeled; see [Known limits](docs/DETAILS.md#known-limits).

Road data © OpenStreetMap contributors (ODbL). Chargers: AFDC (U.S. DOE), Open Charge Map,
OpenStreetMap. Temperatures: PRISM, CHELSA. Vehicles: EPA fueleconomy.gov. Basemap: OpenFreeMap ©
OpenMapTiles. Terrain: AWS Terrain Tiles. Each source's terms are in
[Data sources and licenses](docs/DETAILS.md#data-sources-and-licenses).

Copyright (C) 2026 nomadjackalope. The code is licensed under `AGPL-3.0-or-later`
([LICENSE](LICENSE)): you can use, change and share it, but if you distribute a modified version or run
one as a network service, you must make your source available under the same license. The license
covers the code only; the data keeps its own terms.
