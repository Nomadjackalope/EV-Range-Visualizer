"""Scenario validation: the gate between browser input and the numba kernels.

    .venv\\Scripts\\python -m unittest discover tests
"""
import copy
import json
import unittest

from evmap.scenario import MAX_EXCLUDED, ScenarioError, validate

N_STATIONS = 1000


def good():
    """A scenario exactly as web/app.js sends it."""
    return {
        "vehicle": {"usable_kwh": 65.5, "whpm_hwy": 281, "mass_kg": 1610.25, "heat_pump": False, "dc": "CCS",
                    "supercharger": True, "ac_kw": 11},
        "trip": {"charge_to_pct": 100, "reserve_pct": 10, "speed_pct": 100, "payload_kg": 136.08},
        "weather": {"mode": "avg", "month": 1, "manual_f": 20},
        "chargers": {"by": "level", "min_kw": 50, "dc": True, "l2": True, "l1": False, "rv": False, "restricted": False, "temp_closed": False,
                     "l2_hours": 2, "l1_hours": 12, "min_ports_dc": 1, "min_ports_l2": 1, "exclude": [5, 3, 5]},
        "start": None,
    }


def with_value(path, value):
    sc = good()
    d = sc
    for k in path[:-1]:
        d = d[k]
    d[path[-1]] = value
    return sc


class ValidScenario(unittest.TestCase):
    def test_page_scenario_passes(self):
        sc = validate(good(), N_STATIONS)
        self.assertEqual(sc["vehicle"]["usable_kwh"], 65.5)
        self.assertEqual(sc["weather"], {"mode": "avg", "month": 1})      # manual_f dropped in avg mode
        self.assertEqual(sc["chargers"]["exclude"], [3, 5])                # sorted, deduplicated
        self.assertIsNone(sc["start"])

    def test_result_is_a_fresh_plain_copy(self):
        raw = good()
        raw["vehicle"]["extra"] = {"__proto__": 1}
        raw["evil"] = "x" * 100
        sc = validate(raw, N_STATIONS)
        self.assertNotIn("evil", sc)
        self.assertNotIn("extra", sc["vehicle"])
        json.dumps(sc)                                                     # serializable cache key

    def test_manual_weather_and_start(self):
        raw = with_value(["weather"], {"mode": "manual", "manual_f": -10})
        raw["start"] = {"lon": -114.5, "lat": 42.5, "soc_pct": 80}
        sc = validate(raw, N_STATIONS)
        self.assertEqual(sc["weather"], {"mode": "manual", "manual_f": -10.0})
        self.assertEqual(sc["start"], {"lon": -114.5, "lat": 42.5, "soc_pct": 80.0})

    def test_defaults_for_optional_fields(self):
        raw = good()
        del raw["vehicle"]["ac_kw"], raw["trip"]["payload_kg"], raw["chargers"]["exclude"], raw["start"]
        sc = validate(raw, N_STATIONS)
        self.assertEqual(sc["vehicle"]["ac_kw"], 7.2)
        self.assertEqual(sc["chargers"]["exclude"], [])


class InvalidScenario(unittest.TestCase):
    def rejects(self, raw):
        with self.assertRaises(ScenarioError):
            validate(raw, N_STATIONS)

    def test_not_an_object(self):
        for raw in (None, [], "x", 3, True):
            self.rejects(raw)

    def test_missing_sections(self):
        for k in ("vehicle", "trip", "weather", "chargers"):
            raw = good()
            del raw[k]
            self.rejects(raw)
            self.rejects(with_value([k], "not an object"))

    def test_non_finite_numbers(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            for path in (["vehicle", "usable_kwh"], ["vehicle", "whpm_hwy"], ["trip", "speed_pct"],
                         ["chargers", "l2_hours"]):
                self.rejects(with_value(path, bad))

    def test_wrong_types(self):
        for bad in ("65", True, None, [1], {"a": 1}):
            self.rejects(with_value(["vehicle", "usable_kwh"], bad))
        for bad in (1, "true", None):
            self.rejects(with_value(["vehicle", "heat_pump"], bad))

    def test_out_of_range(self):
        cases = [(["vehicle", "usable_kwh"], 0), (["vehicle", "usable_kwh"], 1e9), (["vehicle", "mass_kg"], -1),
                 (["vehicle", "whpm_hwy"], 1e6), (["trip", "charge_to_pct"], 101), (["trip", "reserve_pct"], -5),
                 (["trip", "payload_kg"], 1e7), (["weather", "month"], 0), (["weather", "month"], 13),
                 (["chargers", "min_ports_dc"], 0), (["chargers", "l1_hours"], 1e5), (["chargers", "min_kw"], -1),
                 (["chargers", "min_kw"], 1e5)]
        for path, bad in cases:
            self.rejects(with_value(path, bad))

    def test_whole_numbers_where_needed(self):
        self.rejects(with_value(["weather", "month"], 1.5))
        self.rejects(with_value(["chargers", "min_ports_l2"], 1.5))

    def test_reserve_below_charge(self):
        raw = good()
        raw["trip"]["reserve_pct"] = raw["trip"]["charge_to_pct"]
        self.rejects(raw)

    def test_choices(self):
        self.rejects(with_value(["vehicle", "dc"], "<script>"))
        self.rejects(with_value(["weather", "mode"], "hot"))
        self.rejects(with_value(["chargers", "by"], "speed"))
        self.rejects(with_value(["chargers", "min_kw"], "50"))

    def test_exclude_list(self):
        for bad in ([-1], [N_STATIONS], [1.5], ["3"], [True], "1,2", {"0": 1}):
            self.rejects(with_value(["chargers", "exclude"], bad))
        self.rejects(with_value(["chargers", "exclude"], list(range(MAX_EXCLUDED + 1))))

    def test_start(self):
        for bad in ({"lon": 0, "lat": 0}, {"lon": -100, "lat": 80}, {"lon": float("nan"), "lat": 40},
                    {"lon": -100}, "here", [1, 2]):
            self.rejects(with_value(["start"], bad))

    def test_deep_nesting(self):
        raw = good()
        deep = []
        for _ in range(50):
            deep = [deep]
        raw["vehicle"]["junk"] = deep
        self.rejects(raw)

    def test_input_not_mutated(self):
        raw = good()
        before = copy.deepcopy(raw)
        validate(raw, N_STATIONS)
        self.assertEqual(raw, before)


if __name__ == "__main__":
    unittest.main()
