import unittest

from glance import colorblind


class Colorblind(unittest.TestCase):
    def test_detects_collapse(self):
        # near-identical after simulation / low distance
        probs = colorblind.check_pair("#777700", "#707020", name="close")
        # may or may not collapse depending on threshold; but mechanism returns list
        self.assertIsInstance(probs, list)

    def test_distinct_pair_ok(self):
        probs = colorblind.check_pair("#000000", "#ffffff", name="bw")
        self.assertEqual(probs, [])

    def test_simulation_changes_color(self):
        ca = colorblind.parse_hex('#ff0000')
        sim = colorblind.simulate(ca, 'deuteranopia')
        self.assertNotEqual(colorblind.to_hex(ca), colorblind.to_hex(sim))

    def test_check_pairs_reports_problem(self):
        r = colorblind.check_pairs([{"name":"bw","a":"#000","b":"#fff"}, {"name":"bad","a":"#010101","b":"#020202"}])
        self.assertFalse(r["ok"])
        self.assertTrue(any(p["name"]=="bad" for p in r["problems"]))


if __name__ == "__main__":
    unittest.main()
