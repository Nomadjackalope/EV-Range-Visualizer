"""Pull drivable roads and RV parks out of one Geofabrik .osm.pbf extract (a state or province), or with
--chargers its charging stations.

Writes data/build/osm_<region>.npz with flat node arrays per way, plus way attributes, and with --chargers
data/build/osm_chargers_<region>.json. Run for all regions with build_graph.py (which calls this in parallel).
"""
import json
import re
import sys
from pathlib import Path

import numpy as np
import osmium

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config import BUILD, METRIC_OSM, OSM_FILES, RAW  # noqa: E402
from evmap import strings  # noqa: E402

FORMAT = 3          # osm_<state>.npz version: plain arrays only (no pickled object arrays); 3 keeps roads
                    # under minor construction
TOURISM = ("caravan_site", "camp_site")
CHARGER_FORMAT = 1  # osm_chargers_<region>.json layout
# the charging-station tags build_graph.osm_charger_record reads (plus every socket:*), kept as text
CHARGER_TAGS = {"name", "brand", "operator", "network", "access", "motorcar", "motor_vehicle", "bicycle", "scooter",
                "motorcycle", "capacity", "opening_hours", "check_date", "survey:date", "operational_status",
                "charging_station:output", "addr:city", "addr:state", "construction", "proposed"}

# Road class codes (lower = more major). Used for default speeds and line widths.
CLASSES = {
    "motorway": 0, "motorway_link": 0,
    "trunk": 1, "trunk_link": 1,
    "primary": 2, "primary_link": 2,
    "secondary": 3, "secondary_link": 3,
    "tertiary": 4, "tertiary_link": 4,
    "unclassified": 5, "road": 5,
    "residential": 6, "living_street": 6,
    "track": 7,
}
DEFAULT_MPH = {0: 70, 1: 60, 2: 55, 3: 50, 4: 45, 5: 35, 6: 25, 7: 15}
# Canada: 100 km/h freeways, 90 km/h two-lane highways, 80 km/h regional roads, 50 km/h in town
DEFAULT_MPH_METRIC = {0: 62, 1: 56, 2: 56, 3: 50, 4: 45, 5: 35, 6: 31, 7: 15}
LINK_MPH = 40

UNPAVED = {"unpaved", "gravel", "fine_gravel", "compacted", "dirt", "earth", "ground", "sand",
           "grass", "mud", "pebblestone", "rock", "woodchips", "grass_paver", "clay"}
PAVED = {"paved", "asphalt", "concrete", "concrete:plates", "concrete:lanes", "chipseal",
         "paving_stones", "sett", "bricks", "metal", "wood"}
BAD_SMOOTHNESS = {"very_bad", "horrible", "very_horrible", "impassable"}
NO_ACCESS = {"no", "private", "agricultural", "forestry", "delivery", "permit", "military"}
# construction=* on an ordinary road: "minor" means works on a road that stays open (a closed one is
# highway=construction). US-64 north of Guymon, OK was cut in two by a bridge tagged this way.
OPEN_CONSTRUCTION = {"no", "minor"}


def passable(t, cls):
    """Only roads an ordinary passenger EV could reasonably drive."""
    if t.get("area") == "yes" or t.get("highway") == "construction":
        return False
    if "construction" in t and t.get("construction") not in OPEN_CONSTRUCTION:
        return False
    mv = t.get("motor_vehicle") or t.get("motorcar") or t.get("vehicle")
    if mv in NO_ACCESS:
        return False
    if t.get("access") in NO_ACCESS and mv not in ("yes", "designated", "destination", "permissive"):
        return False
    if t.get("4wd_only") in ("yes", "recommended") or t.get("smoothness") in BAD_SMOOTHNESS:
        return False
    if t.get("seasonal") == "yes" and cls == 7:
        return False
    if cls == 7:
        tt = t.get("tracktype")
        if tt in ("grade4", "grade5"):
            return False
        if tt in ("grade1", "grade2", "grade3"):
            return True
        s = t.get("surface")
        if s in PAVED or s in ("gravel", "fine_gravel", "compacted"):
            return True
        if t.get("smoothness") in ("excellent", "good", "intermediate", "bad"):
            return True
        return False  # unknown-quality track: treat as not passable
    return True


def parse_mph(s, metric=False):
    """A maxspeed tag in mph, or None. A bare number means km/h where metric is set (OSM's default);
    elsewhere (US data often leaves the unit off) it is read as mph unless it is implausibly high."""
    if not s:
        return None
    m = re.match(r"\s*(\d+(?:\.\d+)?)\s*(mph|km/h|kmh)?", s)
    if not m:
        return None
    v = float(m.group(1))
    unit = m.group(2) or ("mph" if "mph" in s else None)
    if unit in ("km/h", "kmh") or (unit is None and (metric or v > 90)):
        v /= 1.609
    return int(round(v)) if 5 <= v <= 90 else None


def extract(state):
    pbf = RAW / "osm" / f"{state}-latest.osm.pbf"
    metric = state in METRIC_OSM
    defaults = DEFAULT_MPH_METRIC if metric else DEFAULT_MPH
    way_ids, cls_a, mph_a, unpaved_a, oneway_a, names = [], [], [], [], [], []
    starts, nids, lons, lats = [0], [], [], []
    rv = []  # (osm id, lon, lat, name, has_power)

    fp = (osmium.FileProcessor(str(pbf))
          .with_locations()
          .with_filter(osmium.filter.KeyFilter("highway", "tourism")))
    for o in fp:
        t = o.tags
        tour = t.get("tourism")
        if tour in ("caravan_site", "camp_site"):
            power = t.get("power_supply") in ("yes",) or t.get("power_supply:maxcurrent") is not None
            if tour == "camp_site" and not power:
                continue
            if o.is_node():
                lon, lat = o.location.lon, o.location.lat
            elif o.is_way():
                pts = [(n.lon, n.lat) for n in o.nodes if n.location.valid()]
                if not pts:
                    continue
                lon = sum(p[0] for p in pts) / len(pts)
                lat = sum(p[1] for p in pts) / len(pts)
            else:
                continue
            rv.append((o.id, lon, lat, t.get("name", ""), bool(power), TOURISM.index(tour)))
            continue
        if not o.is_way():
            continue
        hw = t.get("highway")
        cls = CLASSES.get(hw)
        if cls is None or not passable(t, cls):
            continue
        nodes = [n for n in o.nodes if n.location.valid()]
        if len(nodes) < 2:
            continue
        mph = parse_mph(t.get("maxspeed"), metric) or (LINK_MPH if hw.endswith("_link") else defaults[cls])
        surf = t.get("surface")
        unp = (surf in UNPAVED) or (cls == 7 and surf not in PAVED)
        ow = t.get("oneway")
        if ow in ("yes", "true", "1"):
            one = 1
        elif ow == "-1":
            one = -1
        elif ow == "no":
            one = 0
        elif hw in ("motorway",) or t.get("junction") in ("roundabout", "circular"):
            one = 1
        else:
            one = 0
        way_ids.append(o.id)
        cls_a.append(cls)
        mph_a.append(mph)
        unpaved_a.append(unp)
        oneway_a.append(one)
        ref, name = t.get("ref", ""), t.get("name", "")
        names.append(f"{ref} {name}".strip() if ref and name and ref not in name else (ref or name))
        for n in nodes:
            nids.append(n.ref)
            lons.append(n.lon)
            lats.append(n.lat)
        starts.append(len(nids))

    out = BUILD / f"osm_{state}.npz"
    names_utf8, names_off = strings.pack(names)
    rv_utf8, rv_off = strings.pack([r[3] for r in rv])
    np.savez(
        out, format=FORMAT,
        way_ids=np.array(way_ids, np.int64), cls=np.array(cls_a, np.uint8),
        mph=np.array(mph_a, np.uint8), unpaved=np.array(unpaved_a, bool),
        oneway=np.array(oneway_a, np.int8), names_utf8=names_utf8, names_off=names_off,
        starts=np.array(starts, np.int64), nids=np.array(nids, np.int64),
        lons=np.array(lons, np.float64), lats=np.array(lats, np.float64),
        rv_id=np.array([r[0] for r in rv], np.int64), rv_lon=np.array([r[1] for r in rv], np.float64),
        rv_lat=np.array([r[2] for r in rv], np.float64), rv_power=np.array([r[4] for r in rv], bool),
        rv_tourism=np.array([r[5] for r in rv], np.uint8), rv_name_utf8=rv_utf8, rv_name_off=rv_off,
    )
    print(f"{state}: {len(way_ids)} ways, {len(nids)} way-nodes, {len(rv)} RV/camp sites", flush=True)
    return out


def extract_chargers(state):
    """amenity=charging_station nodes and areas (at the average of their nodes) ->
    data/build/osm_chargers_<region>.json: {"format", "chargers": [{"id": "n123", "lon", "lat", "tags"}]}."""
    pbf = RAW / "osm" / f"{state}-latest.osm.pbf"
    out = []
    fp = (osmium.FileProcessor(str(pbf))
          .with_locations()
          .with_filter(osmium.filter.TagFilter(("amenity", "charging_station"))))
    for o in fp:
        if o.is_node():
            lon, lat, oid = o.location.lon, o.location.lat, f"n{o.id}"
        elif o.is_way():
            pts = [(n.lon, n.lat) for n in o.nodes if n.location.valid()]
            if not pts:
                continue
            lon, lat, oid = sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts), f"w{o.id}"
        else:
            continue
        tags = {t.k: t.v[:500] for t in o.tags if t.k in CHARGER_TAGS or t.k.startswith("socket:")}
        out.append(dict(id=oid, lon=round(lon, 7), lat=round(lat, 7), tags=tags))
    path = BUILD / f"osm_chargers_{state}.json"
    path.write_text(json.dumps(dict(format=CHARGER_FORMAT, chargers=out)), encoding="utf-8")
    print(f"{state}: {len(out)} charging stations", flush=True)
    return path


if __name__ == "__main__":
    BUILD.mkdir(parents=True, exist_ok=True)
    args = sys.argv[1:]
    chargers = args[:1] == ["--chargers"]
    if chargers:
        args = args[1:]
    if len(args) != 1 or args[0] not in OSM_FILES:
        sys.exit("usage: extract_osm.py [--chargers] <region>   (a Geofabrik name from config.OSM_FILES, e.g. idaho)")
    (extract_chargers if chargers else extract)(args[0])
