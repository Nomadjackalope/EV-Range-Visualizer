"""Chargers from OpenStreetMap and Open Charge Map (pipeline/build_graph.osm_charger_record,
ocm_station_record, new_chargers): their tags and connections to ports, and which ones are already known."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pipeline"))
import build_graph as bg  # noqa: E402


def rec(lon=-100.0, lat=40.0, oid="n1", **tags):
    return bg.osm_charger_record(dict(id=oid, lon=lon, lat=lat, tags={k.replace("__", ":"): v for k, v in tags.items()}))


def ports(r):
    return {k: v for k, v in r["ports"].items() if v}


class Record(unittest.TestCase):
    def test_sockets(self):
        r = rec(socket__type1_combo="2", socket__type1_combo__output="150 kW", socket__type1="yes",
                socket__type1__output="7,2 kW")
        self.assertEqual(ports(r), {"dc_ccs": 2, "l2_j1772": 1})
        self.assertEqual(r["kw"], {"dc": 150.0, "l2": 7.2})
        self.assertEqual((r["kind"], r["access"], r["status"]), ("osm", "public", "E"))

    def test_tesla_plug_dc_or_level2(self):
        self.assertEqual(ports(rec(socket__nacs="8", name="Tesla Supercharger")), {"dc_nacs": 8})
        self.assertEqual(ports(rec(socket__nacs="2", socket__nacs__output="250 kW")), {"dc_nacs": 2})
        self.assertEqual(ports(rec(socket__nacs="1", name="Tesla Destination Charger")), {"l2_nacs": 1})
        self.assertEqual(ports(rec(socket__nacs="2", socket__nacs__output="11 kW", name="Supercharger")), {"l2_nacs": 2})

    def test_no_socket_tags(self):
        self.assertEqual(ports(rec(capacity="4")), {"l2_j1772": 4})
        self.assertEqual(ports(rec()), {"l2_j1772": 1})
        self.assertEqual(ports(rec(capacity="4", brand="Electrify America")), {"dc_ccs": 4})
        self.assertEqual(ports(rec(name="Supercharger Twin Falls")), {"dc_nacs": 1})
        r = rec(charging_station__output="150 kW")
        self.assertEqual((ports(r), r["kw"]["dc"]), ({"dc_ccs": 1}, 150.0))

    def test_left_out(self):
        self.assertIsNone(rec(bicycle="designated"))
        self.assertIsNone(rec(motorcar="no"))
        self.assertIsNone(rec(socket__type2="2"))               # European plug only
        self.assertIsNone(rec(socket__schuko="1"))
        self.assertIsNone(rec(construction="yes"))
        self.assertIsNone(rec(lon=float("nan")))
        self.assertIsNotNone(rec(bicycle="yes", motorcar="yes"))

    def test_access_status_and_bad_values(self):
        self.assertEqual(rec(access="private")["access"], "private")
        self.assertEqual(rec(access="customers")["access"], "restricted")
        self.assertEqual(rec(operational_status="closed")["status"], "T")
        r = rec(socket__type1="lots", capacity="99999", socket__type1__output="Infinity kW")
        self.assertEqual(ports(r), {"l2_j1772": 1})              # unreadable counts: a single Level 2 port
        self.assertEqual(r["kw"]["l2"], 0.0)
        self.assertEqual(bg._osm_kw("7200 W"), 7.2)
        self.assertEqual(bg._osm_kw("7;22 kW"), 22.0)


class Merge(unittest.TestCase):
    def merged(self, afdc, osm):
        return [r["id"] for r in bg.osm_chargers(afdc, osm)]

    def test_duplicates(self):
        afdc = [dict(lon=-100.0, lat=40.0, network="eVgo Network"), dict(lon=-101.0, lat=40.0, network="Tesla")]
        osm = [
            dict(id="n1", lon=-100.002, lat=40.0, tags={"brand": "ChargePoint"}),   # 170 m from AFDC: same site
            dict(id="n2", lon=-100.01, lat=40.0, tags={"brand": "EVgo"}),           # 850 m, same network
            dict(id="n3", lon=-100.01, lat=40.0, tags={"brand": "Blink"}),          # 850 m, another network
            dict(id="n4", lon=-101.01, lat=40.0, tags={"name": "Supercharger"}),    # 850 m from AFDC Tesla
            dict(id="n5", lon=-102.0, lat=40.0, tags={"capacity": "1"}),
            dict(id="n6", lon=-102.0003, lat=40.0, tags={"capacity": "3"}),         # 26 m from n5: one site
        ]
        self.assertEqual(self.merged(afdc, osm), ["osm:charging_station:n6", "osm:charging_station:n3"])


def ocm(conns, **kw):
    p = dict(ID=7, DataProviderID=1, OperatorID=5, UsageTypeID=1, StatusTypeID=50,
             AddressInfo=dict(Title="Inn", Town="Salmon", StateOrProvince="ID", Latitude=45.0, Longitude=-113.9),
             Connections=[dict(zip(("ConnectionTypeID", "LevelID", "PowerKW", "Quantity"), c)) for c in conns])
    p.update(kw)
    return bg.ocm_station_record(p, {"1": dict(title="Open Charge Map Contributors", license="CC BY 4.0")},
                                 {"5": "EVgo", "1": "(Unknown Operator)"})


class OcmRecord(unittest.TestCase):
    def test_connections(self):
        r = ocm([(32, 3, 350, 4), (2, 3, 50, None), (1, 2, 7.2, 2), (1, 1, 1.4, 1), (11, 2, None, 1)])
        self.assertEqual(ports(r), {"dc_ccs": 4, "dc_chademo": 1, "l2_j1772": 2, "l1": 1, "l2_nema": 1})
        self.assertEqual(r["kw"], {"dc": 350.0, "l2": 7.2})
        self.assertEqual((r["id"], r["kind"], r["network"], r["src"], r["city"]),
                         ("ocm:7", "ocm", "EVgo", "Open Charge Map Contributors", "Salmon"))

    def test_tesla_connectors(self):
        self.assertEqual(ports(ocm([(30, 2, 14, 1)])), {"l2_nacs": 1})          # destination charger
        self.assertEqual(ports(ocm([(27, 3, 250, 8)])), {"dc_nacs": 8})         # Supercharger
        self.assertEqual(ports(ocm([(27, None, None, 4)])), {"dc_nacs": 4})
        self.assertEqual(ports(ocm([(30, None, None, 2)])), {"l2_nacs": 2})

    def test_left_out(self):
        self.assertIsNone(ocm([(25, 2, 22, 2)]))                                # Type 2 only
        self.assertIsNone(ocm([(32, 3, 50, 1)], StatusTypeID=200))              # removed
        self.assertIsNone(ocm([(32, 3, 50, 1)], DataProviderID=15))             # provider without a license
        self.assertIsNone(ocm([(32, 3, 50, 1)], AddressInfo=dict(Latitude="x", Longitude=1)))

    def test_access_and_status(self):
        self.assertEqual(ocm([(1, 2, 7, 1)], UsageTypeID=2)["access"], "private")
        self.assertEqual(ocm([(1, 2, 7, 1)], UsageTypeID=6)["access"], "restricted")
        self.assertEqual(ocm([(1, 2, 7, 1)], StatusTypeID=30)["status"], "T")
        self.assertEqual(ocm([(1, 2, 7, 1)], OperatorID=1)["network"], "")


if __name__ == "__main__":
    unittest.main()
