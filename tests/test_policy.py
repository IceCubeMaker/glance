import pathlib
import tempfile
import unittest

from glance import policy


class Policy(unittest.TestCase):
    def test_hash_and_lock(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            p = root / "a.txt"
            p.write_text("hello")
            lock = policy.build_lock([p], root=root)
            self.assertEqual(lock["files"][0]["path"], "a.txt")
            self.assertEqual(policy.verify_lock(lock, root=root), [])
            p.write_text("changed")
            probs = policy.verify_lock(lock, root=root)
            self.assertEqual(probs[0]["kind"], "changed")

    def test_permission_deny_wins(self):
        rules = {"allow": ["src/**"], "deny": ["src/secret/**"]}
        ok, _ = policy.check_permission("src/app.py", rules)
        self.assertTrue(ok)
        ok, _ = policy.check_permission("src/secret/key.txt", rules)
        self.assertFalse(ok)
        ok, _ = policy.check_permission("tests/test.py", rules)
        self.assertFalse(ok)

    def test_import_layers(self):
        rules = [{"from": "src/ui/**", "deny_import": "src/db/**", "what": "ui may not import db"}]
        probs = policy.check_import_layers([{"file": "src/ui/a.py", "imports": "src/db/x"}], rules)
        self.assertEqual(probs[0]["kind"], "layer-violation")
        self.assertEqual(policy.check_import_layers([{"file": "src/ui/a.py", "imports": "src/ui/b"}], rules), [])


if __name__ == "__main__":
    unittest.main()
