import unittest

from glance import mutation


class Mutation(unittest.TestCase):
    def test_parse_mutmut_results(self):
        text = "src/a.py:10: survived\nSURVIVED src/b.py:20\n"
        got = mutation._parse_mutmut_results(text)
        self.assertEqual(got[0]["file"], "src/a.py")
        self.assertEqual(got[1]["line"], 20)

    def test_parse_mutmut_v3_name(self):
        text = "    calc.x_is_positive__mutmut_1: survived\n"
        got = mutation._parse_mutmut_results(text)
        self.assertEqual(got[0]["mutator"], "calc.x_is_positive__mutmut_1")

    def test_result_below_threshold(self):
        r = mutation._result(0.5, 0.8, [{"file": "a.py", "line": 1, "mutator": "negate", "message": "survived"}], "out")
        self.assertFalse(r["ok"])
        self.assertEqual(r["feedback"][0]["kind"], "surviving-mutant")

    def test_gate_skips_when_unconfigured(self):
        r = mutation.mutation_gate(".", {})
        self.assertTrue(r["ok"])
        self.assertTrue(any("not configured" in s for s in r["skipped"]))


if __name__ == "__main__":
    unittest.main()
