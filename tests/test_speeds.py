"""Speed-limit parsing for US and Canadian OSM extracts (pipeline/extract_osm.parse_mph), and which roads
are drivable (extract_osm.passable)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pipeline"))
from extract_osm import CLASSES, parse_mph, passable  # noqa: E402


class ParseMph(unittest.TestCase):
    def test_explicit_units(self):
        for metric in (False, True):
            self.assertEqual(parse_mph("55 mph", metric), 55)
            self.assertEqual(parse_mph("60mph", metric), 60)
            self.assertEqual(parse_mph("100 km/h", metric), 62)

    def test_bare_number_in_canada_is_kmh(self):
        self.assertEqual(parse_mph("80", metric=True), 50)
        self.assertEqual(parse_mph("50", metric=True), 31)
        self.assertEqual(parse_mph("110", metric=True), 68)

    def test_bare_number_in_us_is_mph_unless_implausible(self):
        self.assertEqual(parse_mph("65"), 65)
        self.assertEqual(parse_mph("80"), 80)
        self.assertEqual(parse_mph("100"), 62)

    def test_unusable_values(self):
        for s in (None, "", "CA:ON:urban", "signals", "none", "2", "300"):
            self.assertIsNone(parse_mph(s, metric=True), s)


class Passable(unittest.TestCase):
    def ok(self, **t):
        return passable(t, CLASSES[t["highway"]])

    def test_construction(self):
        # US-64 north of Guymon, OK: a bridge on an open highway tagged construction=minor
        self.assertTrue(self.ok(highway="trunk", construction="minor", bridge="yes"))
        self.assertTrue(self.ok(highway="primary", construction="no"))
        self.assertFalse(self.ok(highway="primary", construction="yes"))
        self.assertFalse(self.ok(highway="secondary", construction="secondary"))

    def test_access(self):
        self.assertFalse(self.ok(highway="road", access="private"))
        self.assertTrue(self.ok(highway="road", access="private", motor_vehicle="yes"))


if __name__ == "__main__":
    unittest.main()
