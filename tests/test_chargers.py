"""Which chargers count: by level (the DC / L2 / L1 switches) or by power (a minimum kW)."""
import types
import unittest

from evmap.model import Model
from evmap.scenario import validate
from tests.test_scenario import good


def station(kind="afdc", dc=0, l2=0, l1=0, dc_kw=0.0, l2_kw=0.0):
    return dict(node=0, status="E", access="public", kind=kind, kw={"dc": dc_kw, "l2": l2_kw},
                ports=dict(dc_ccs=dc, dc_nacs=0, dc_chademo=0, l2_j1772=0 if kind == "rv" else l2,
                           l2_nacs=0, l2_nema=l2 if kind == "rv" else 0, l1=l1))


STATIONS = [
    station(dc=2, dc_kw=350),          # 0: fast DC
    station(dc=2, dc_kw=62.5),         # 1: older DC
    station(dc=1, dc_kw=0),            # 2: DC with no listed power (counts as 50 kW)
    station(l2=4, l2_kw=19.2),         # 3: fast Level 2
    station(l2=2, l2_kw=6.6),          # 4: Level 2
    station(l2=2, l2_kw=0),            # 5: Level 2 with no listed power (counts as 7.2 kW)
    station(l1=2),                     # 6: 120 V only
    station(kind="rv", l2=1, l2_kw=9.6),   # 7: RV park
]


def counted(**chargers):
    raw = good()
    raw["chargers"].update(exclude=[], **chargers)
    sc = validate(raw, len(STATIONS))
    fake = types.SimpleNamespace(stations=STATIONS)
    return {i: level for i, level, _ in Model._active_stations(fake, sc)}


class ByLevel(unittest.TestCase):
    def test_switches_decide(self):
        self.assertEqual(counted(by="level", dc=True, l2=False, l1=False), {0: "dc", 1: "dc", 2: "dc"})
        self.assertEqual(counted(by="level", dc=False, l2=True, l1=True), {3: "l2", 4: "l2", 5: "l2", 6: "l1"})

    def test_min_kw_ignored(self):
        self.assertEqual(counted(by="level", min_kw=350, dc=True, l2=False), {0: "dc", 1: "dc", 2: "dc"})

    def test_rv_needs_both_switches(self):
        self.assertEqual(counted(by="level", dc=False, l2=True, rv=True)[7], "rv")
        self.assertNotIn(7, counted(by="level", dc=False, l2=False, rv=True))


class ByPower(unittest.TestCase):
    def test_threshold(self):
        self.assertEqual(set(counted(by="power", min_kw=150)), {0})
        self.assertEqual(set(counted(by="power", min_kw=50)), {0, 1, 2})
        self.assertEqual(set(counted(by="power", min_kw=19)), {0, 1, 2, 3})
        self.assertEqual(set(counted(by="power", min_kw=7)), {0, 1, 2, 3, 5})
        self.assertEqual(set(counted(by="power", min_kw=1)), {0, 1, 2, 3, 4, 5, 6})

    def test_level_switches_ignored(self):
        self.assertEqual(set(counted(by="power", min_kw=50, dc=False, l2=False)), {0, 1, 2})

    def test_rv_switch_still_applies(self):
        self.assertNotIn(7, counted(by="power", min_kw=7, rv=False))
        self.assertEqual(counted(by="power", min_kw=7, rv=True)[7], "rv")
        self.assertNotIn(7, counted(by="power", min_kw=11, rv=True))


if __name__ == "__main__":
    unittest.main()
