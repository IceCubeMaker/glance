import unittest

from glance import test_quality


class TestQuality(unittest.TestCase):
    def test_weak_assert_true(self):
        src = "def test_x():\n    assert True\n"
        probs = test_quality.analyze_python_test("t.py", src)
        self.assertTrue(any(p["kind"] == "test-weak-assertion" for p in probs))

    def test_no_assertion(self):
        src = "def test_x():\n    x = 1\n"
        probs = test_quality.analyze_python_test("t.py", src)
        self.assertTrue(any(p["kind"] == "test-no-assertion" for p in probs))

    def test_surviving_mutant_feedback(self):
        fb = test_quality.surviving_mutant_feedback({"file": "a.py", "line": 3, "mutator": "negate"})
        self.assertEqual(fb["kind"], "surviving-mutant")


if __name__ == "__main__":
    unittest.main()
