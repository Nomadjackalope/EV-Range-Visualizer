"""Check that the static site's browser code (web/compute.js) colors the map exactly like the server.

    python pipeline/export_static.py     (first)
    python pipeline/check_static.py      needs Node.js (https://nodejs.org) on the PATH

Computes a set of scenarios with the server's model (data/build_highways/, given the same rounded lengths,
climbs and temperatures the export stores) and with web/compute.js under Node on the exported files
(data/static/data/), then compares the color code of every road piece, the
miles per legend tier and the list of chargers that count. Some scenarios are trips from a start point. For
a sample of road pieces it also compares what a click shows (the server's explain and the browser's
explainRoad): the margin and arrival battery, the energy of the route in and out within ROUTE_KWH (the two
find them differently, and equally good routes can tie), and for a trip, the suggested route's
cost (kWh plus each stop's wait as kWh), which must be within TRIP_REL of the server's or better.
Exits with status 1 on any difference.
"""
import copy
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from evmap.jobs import Job  # noqa: E402
from evmap.model import Model  # noqa: E402
from evmap.scenario import ScenarioError, validate  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from export_static import round_inputs  # noqa: E402

ROUTE_PIECES = 60                 # road pieces per scenario whose routes are compared
ROUTE_KWH = 0.1                   # kWh: rounding (the server rounds a charger's start to 0.1) and float32 sums
TRIP_REL = 0.01                   # a trip's route: both searches keep a few labels per node (so both are
                                  # approximate on long trips), cut in different places
BUILD = ROOT / "data" / "build_highways"
DATA = ROOT / "data" / "static" / "data"

BASE = {
    "vehicle": {"usable_kwh": 65.0, "whpm_hwy": 290, "mass_kg": 1669, "heat_pump": False, "dc": "CCS",
                "supercharger": False, "ac_kw": 11},
    "trip": {"charge_to_pct": 100, "reserve_pct": 10, "speed_pct": 100, "payload_kg": 136.08},
    "weather": {"mode": "avg", "month": 1, "manual_f": 20},
    "chargers": {"by": "level", "min_kw": 50, "dc": True, "l2": True, "l1": False, "rv": False, "restricted": False,
                 "temp_closed": False, "l2_hours": 2, "l1_hours": 12, "min_ports_dc": 1, "min_ports_l2": 1,
                 "exclude": []},
    "start": None,
}
# (label, {section: {field: value}})
CHANGES = [
    ("default (January average)", {}),
    ("same again (weights reused)", {}),
    ("July daily low", {"weather": {"mode": "cold", "month": 7}}),
    ("manual -10 F, heat pump", {"weather": {"mode": "manual", "manual_f": -10}, "vehicle": {"heat_pump": True}}),
    ("DC only, 80% charge, 20% reserve", {"chargers": {"l2": False}, "trip": {"charge_to_pct": 80, "reserve_pct": 20}}),
    ("by power 150 kW+", {"chargers": {"by": "power", "min_kw": 150}}),
    ("by power 1 kW+ (Level 1 too)", {"chargers": {"by": "power", "min_kw": 1}}),
    ("NACS + Superchargers, fast, heavy", {"vehicle": {"dc": "NACS", "supercharger": True},
                                           "trip": {"speed_pct": 115, "payload_kg": 400}}),
    ("CHAdeMO, 2+ ports, L1 on, overnight L2", {"vehicle": {"dc": "CHAdeMO"},
                                                "chargers": {"min_ports_dc": 2, "min_ports_l2": 2, "l1": True,
                                                             "l2_hours": 99}}),
    ("restricted + temporarily closed + RV, 3 excluded", {"chargers": {"restricted": True, "temp_closed": True,
                                                                       "rv": True, "exclude": [0, 10, 500]}}),
    ("small battery, slow", {"vehicle": {"usable_kwh": 24, "whpm_hwy": 330}, "trip": {"speed_pct": 80}}),
    # trips from a start point (the page sends no reserve for these); the browser gets the node the server
    # snaps the start to
    ("trip from Denver, 90%, no reserve", {"trip": {"reserve_pct": 0},
                                           "start": {"lon": -104.99, "lat": 39.74, "soc_pct": 90}}),
    ("trip from Guymon OK, 50%, DC only", {"trip": {"reserve_pct": 0}, "chargers": {"l2": False},
                                           "start": {"lon": -101.48, "lat": 36.68, "soc_pct": 50}}),
    ("trip from central Nevada, small battery, 10% reserve",
     {"vehicle": {"usable_kwh": 40}, "trip": {"reserve_pct": 10}, "weather": {"mode": "cold", "month": 12},
      "start": {"lon": -116.0, "lat": 38.5, "soc_pct": 100}}),
]


def scenario(change):
    sc = copy.deepcopy(BASE)
    for sec, vals in change.items():
        if sc[sec] is None:
            sc[sec] = dict(vals)
        else:
            sc[sec].update(vals)
    return sc


def stop_cost(trip, ch):
    """A suggested route's search cost: kWh driven plus each stop's wait as kWh (Model.compute's nodeP)."""
    wait = {"dc": 0.5, "l2": min(ch["l2_hours"], 10), "rv": min(ch["l2_hours"], 10), "l1": min(ch["l1_hours"], 12)}
    return trip["kwh"] + sum(15.0 * wait[x["level"]] for x in trip["stops"])


def route_diffs(s, b, sc):
    """How the server's routes for one road (s) differ from the browser's (b): [] if they agree."""
    out = []
    for k in ("margin_pct", "arrive_pct"):
        x, y = s.get(k), b.get(k)
        if (x is None) != (y is None) or (x is not None and abs(x - y) > 0.051):
            out.append(f"{k} {x} vs {y}")
    for k in ("inbound", "outbound"):
        x, y = s.get(k), b.get(k)
        if (x is None) != (y is None):
            out.append(f"{k}: {'only the server' if y is None else 'only the browser'} has a route")
        elif x is not None:
            # what each search minimizes: battery spent getting here, counted from the fullest charger;
            # energy to the nearest charger
            ex = x["kwh"] - x["start_kwh"] if k == "inbound" else x["kwh"]
            ey = y["kwh"] - y["start_kwh"] if k == "inbound" else y["kwh"]
            if abs(ex - ey) > ROUTE_KWH:
                out.append(f"{k}: {x['kwh']:.2f} kWh from charger {x['station']} vs {y['kwh']:.2f} from {y['station']}")
    # a trip's suggested route: the same search on the full graph (server) and on the junction graph
    # (browser). Both keep a few labels per node, cut in different places, so either can find the better
    # route on a long trip; the browser's must cost no more than TRIP_REL above the server's
    x, y = s.get("trip"), b.get("trip")
    if (x is None) != (y is None):
        out.append(f"trip: {'only the server' if y is None else 'only the browser'} has a route")
    elif x is not None and stop_cost(y, sc["chargers"]) > stop_cost(x, sc["chargers"]) * (1 + TRIP_REL):
        out.append(f"trip: {len(x['stops'])} stops, {x['kwh']:.2f} kWh vs {len(y['stops'])} stops, {y['kwh']:.2f} kWh")
    return out


def main():
    node = shutil.which("node")
    if not node:
        raise SystemExit("Node.js is needed for this check (node was not found on the PATH)")
    if not (DATA / "static.json").exists():
        raise SystemExit(f"{DATA / 'static.json'} is missing. Run  python pipeline/export_static.py  first")
    scenarios = [scenario(c) for _, c in CHANGES]
    R = json.loads((DATA / "static.json").read_text())["sizes"]["R"]
    pieces = sorted(np.random.default_rng(1).choice(R, ROUTE_PIECES, replace=False).tolist())
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        model = Model(BUILD)
        model.wait_ready()          # the browser uses the shortcut hierarchy, so the server must too
        # the static data rounds lengths, climbs and temperatures (export_static.LEN_STEP and the others):
        # the server model gets the same rounded values, so every color must still match exactly
        round_inputs(model, np.load(BUILD / "graph.npz", allow_pickle=False))
        # the page puts a trip's start on the road graph itself: give the browser the server's snapped node
        js_scenarios = copy.deepcopy(scenarios)
        for sc in js_scenarios:
            if sc["start"]:
                s, _ = model.snap_start(sc["start"]["lon"], sc["start"]["lat"])
                sc["start"] = {"node": int(s), "soc_pct": sc["start"]["soc_pct"]}
        (tmp / "scenarios.json").write_text(json.dumps(js_scenarios))
        (tmp / "pieces.json").write_text(json.dumps(pieces))
        js = subprocess.Popen([node, str(ROOT / "pipeline" / "check_static.js"), str(DATA), str(tmp / "scenarios.json"),
                               str(tmp / "js"), str(tmp / "pieces.json")])
        py = []
        for sc in scenarios:
            try:
                meta, code = model.compute(Job(validate(sc, len(model.stations))))
                py.append((meta, code, [model.explain(p) for p in pieces]))
            except ScenarioError as e:
                py.append(({"error": str(e)}, None, None))
        if js.wait() != 0:
            raise SystemExit("the Node run failed (see above)")
        bad = 0
        for k, ((label, change), (meta, code, routes)) in enumerate(zip(CHANGES, py)):
            trip = "start" in change
            jm = json.loads((tmp / "js" / f"{k}.json").read_text())
            if code is None or "error" in jm:
                same = meta.get("error") == jm.get("error")
                print(f"{'ok  ' if same else 'DIFF'} {label}: server {meta.get('error')!r}, browser {jm.get('error')!r}")
                bad += not same
                continue
            jc = np.frombuffer((tmp / "js" / f"{k}.bin").read_bytes(), np.uint8)
            sm, bm = list(meta["tier_miles"]), list(jm["tier_miles"])
            if trip:
                # the browser can't tell "disconnected" (255) from "not reachable" (254): both unreachable
                code = np.where(code == 255, 254, code).astype(np.uint8)
                sm, bm = sm[:4] + [sm[4] + sm[5]], bm[:4] + [bm[4] + bm[5]]
            diff = np.nonzero(jc != code)[0] if len(jc) == len(code) else np.arange(len(code))
            act_same = [a[:2] for a in meta["active"]] == [a[:2] for a in jm["active"]]
            miles_same = np.allclose(sm, bm, atol=0.051 * (2 if trip else 1))
            jr = json.loads((tmp / "js" / f"{k}.explain.json").read_text())
            rdiff = [(p, d) for p, s, b in zip(pieces, routes, jr) if (d := route_diffs(s, b, scenarios[k]))]
            same_st = sum(s.get(d, {}).get("station") == b.get(d, {}).get("station")
                          for s, b in zip(routes, jr) for d in ("inbound", "outbound") if s.get(d))
            n_routes = sum(1 for s in routes for d in ("inbound", "outbound") if s.get(d))
            ok = len(diff) == 0 and act_same and miles_same and not rdiff
            bad += not ok
            print(f"{'ok  ' if ok else 'DIFF'} {label}: {len(code):,} road pieces, {len(diff):,} differ"
                  f"{'' if act_same else ', chargers differ'}{'' if miles_same else ', tier miles differ'}"
                  f"; routes for {len(pieces)} roads, {len(rdiff)} differ ({same_st} of {n_routes} to the same charger)"
                  f"  (server {meta['ms']} ms, browser code {jm['ms']} ms)")
            if len(diff):
                i = diff[:5]
                print(f"      first: pieces {i.tolist()} server {code[i].tolist()} browser {jc[i].tolist()}")
            for p, d in rdiff[:3]:
                print(f"      road piece {p}: {'; '.join(d)}")
    if bad:
        raise SystemExit(f"{bad} of {len(CHANGES)} scenarios differ")
    print(f"all {len(CHANGES)} scenarios match")


if __name__ == "__main__":
    main()
