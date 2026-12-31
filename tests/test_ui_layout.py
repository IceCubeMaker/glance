import unittest

from glance import ui_layout


class UiLayout(unittest.TestCase):
    def test_format_findings(self):
        out = ui_layout.format_findings({"findings":[{"kind":"overlap","viewport":"phone","a":"#a","b":"#b","message":"elements overlap (10x10px)"}]})
        self.assertIn("overlap", out)
        self.assertIn("#a", out)

    def test_scan_no_url_skips(self):
        r = ui_layout.playwright_scan("")
        self.assertTrue(r["ok"])
        self.assertTrue(r["skipped"])


if __name__ == "__main__":
    unittest.main()
