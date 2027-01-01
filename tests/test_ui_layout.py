import tempfile
import unittest
from pathlib import Path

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

    def _scan_html(self, html):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "page.html"
            p.write_text(html)
            return ui_layout.playwright_scan(p.as_uri())

    def test_icon_control_centering(self):
        good = (
            "<!doctype html><html lang=en><head><meta charset=utf-8><title>g</title>"
            "<style>.b{width:40px;height:40px;display:inline-flex;align-items:center;"
            "justify-content:center;font-size:18px}</style></head>"
            "<body><button class=b id=g type=button aria-label=close>✕</button></body></html>"
        )
        bad = (
            "<!doctype html><html lang=en><head><meta charset=utf-8><title>b</title>"
            "<style>.b{width:40px;height:40px;padding:0;font-size:18px;line-height:1;"
            "display:flex;align-items:center}</style></head>"
            "<body><button class=b id=b type=button aria-label=close>✕</button></body></html>"
        )
        good_res = self._scan_html(good)
        bad_res = self._scan_html(bad)
        if good_res.get("skipped"):
            self.skipTest(good_res["skipped"][0])
        good_kinds = [f.get("kind") for f in good_res.get("findings", [])]
        self.assertNotIn("icon-control-offcenter", good_kinds)
        self.assertTrue(good_res.get("ok", True))
        bad_kinds = [f.get("kind") for f in bad_res.get("findings", [])]
        self.assertIn("icon-control-offcenter", bad_kinds)
        hit = next(f for f in bad_res["findings"] if f.get("kind") == "icon-control-offcenter")
        self.assertIn("#b", hit.get("selector", ""))
        self.assertFalse(bad_res.get("ok", True))


if __name__ == "__main__":
    unittest.main()
