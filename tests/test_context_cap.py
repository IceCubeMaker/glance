import os
import tempfile
import unittest

from glance import context_cap


class ContextCap(unittest.TestCase):
    def test_configured_limit_min(self):
        r = context_cap.resolve_context_window({"limit": {"context": 65536, "output": 8192}})
        self.assertEqual(r["window"], 8192)
        self.assertEqual(r["source"], "configured")
        self.assertEqual(r["cap"], int(8192 * context_cap.UTILIZATION))

    def test_configured_num_ctx(self):
        r = context_cap.resolve_context_window({"num_ctx": 32768})
        self.assertEqual(r["window"], 32768)
        self.assertEqual(r["source"], "configured")

    def test_fallback_when_unknown(self):
        r = context_cap.resolve_context_window({})
        self.assertEqual(r["window"], context_cap.FALLBACK_WINDOW)
        self.assertEqual(r["source"], "fallback")
        self.assertGreater(r["cap"], 0)
        self.assertLessEqual(r["cap"], r["window"])

    def test_detect_llama_cpp_props(self):
        class FakeResp:
            def read(self):
                return b'{"default_generation_settings":{"n_ctx":131072}}'
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
        real = context_cap.urllib.request.urlopen
        try:
            context_cap.urllib.request.urlopen = lambda req, timeout=2.0: FakeResp()
            r = context_cap.resolve_context_window({}, base_url="http://127.0.0.1:8080")
            self.assertEqual(r["window"], 131072)
            self.assertEqual(r["source"], "detected")
        finally:
            context_cap.urllib.request.urlopen = real


if __name__ == "__main__":
    unittest.main()
