import unittest

from glance.ui_registry import validate_selection


class UIRegistry(unittest.TestCase):
    def test_valid_button(self):
        self.assertEqual(validate_selection({"component": "button", "props": {"label": "OK", "kind": "primary"}}), [])

    def test_unknown_component(self):
        probs = validate_selection({"component": "slider", "props": {}})
        self.assertEqual(probs[0]["kind"], "unknown-component")

    def test_missing_required(self):
        probs = validate_selection({"component": "button", "props": {}})
        self.assertTrue(any(p["kind"] == "missing-prop" for p in probs))

    def test_invalid_enum(self):
        probs = validate_selection({"component": "badge", "props": {"label": "x", "tone": "purple"}})
        self.assertTrue(any(p["kind"] == "invalid-prop" for p in probs))


if __name__ == "__main__":
    unittest.main()
