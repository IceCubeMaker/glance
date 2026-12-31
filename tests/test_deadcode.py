import os
import pathlib
import shutil
import tempfile
import unittest

from glance import deadcode, events, org, tools


def _have(name):
    return shutil.which(name) is not None


class DeadCode(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["GLANCE_STATE"] = os.path.join(self.tmp.name, "state")
        events._sessions.clear()
        self.root = pathlib.Path(self.tmp.name, "p")
        self.root.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def w(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def ctx(self):
        s = events.create({"root": str(self.root)})
        return tools.Ctx(s, "main", self.root)

    def test_python_syntax_error_found(self):
        self.w("bad.py", "def oops(\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "bad.py" and p["kind"] == "syntax"]
        self.assertTrue(probs)
        self.assertEqual(probs[0]["tool"], "ast.parse")
        self.assertIsInstance(probs[0]["line"], int)

    @unittest.skipUnless(_have("vulture") or _have("ruff"), "vulture/ruff not installed")
    def test_unused_function_variable_import_found(self):
        self.w("a.py", "import os\n\ndef unused_func():\n    x = 1\n    return 2\n")
        r = deadcode.check(self.root)
        names = {(p["file"], p["name"]) for p in r["problems"]}
        tools_used = {p["tool"] for p in r["problems"]}
        # at least the unused function is found (vulture) or unused import/var (ruff)
        self.assertTrue(any(p["name"] in ("unused_func", "os", "x") for p in r["problems"]), r)
        self.assertTrue(tools_used & {"vulture", "ruff"})

    @unittest.skipUnless(_have("vulture") or _have("ruff"), "vulture/ruff not installed")
    def test_used_code_not_reported(self):
        self.w("a.py", "def used():\n    return 1\n\nprint(used())\n")
        r = deadcode.check(self.root)
        self.assertFalse([p for p in r["problems"] if p["file"] == "a.py"])

    @unittest.skipUnless(_have("vulture") or _have("ruff"), "vulture/ruff not installed")
    def test_keep_list_drops_name(self):
        # vulture catches unused function; ruff catches unused import
        if _have("vulture"):
            self.w("a.py", "def unused_func():\n    return 1\n")
            name = "unused_func"
        else:
            self.w("a.py", "import os\n")
            name = "os"
        r = deadcode.check(self.root)
        self.assertTrue([p for p in r["problems"] if p["name"] == name], r)
        self.w(".glance-keep", name + "\n")
        r2 = deadcode.check(self.root)
        self.assertFalse([p for p in r2["problems"] if p["name"] == name], r2)

    @unittest.skipUnless(_have("vulture"), "vulture not installed")
    def test_test_methods_not_reported(self):
        (self.root / "tests").mkdir()
        self.w("tests/test_x.py", "class T:\n    def test_thing(self):\n        pass\n")
        r = deadcode.check(self.root)
        self.assertFalse([p for p in r["problems"] if p["name"] == "test_thing"])

    @unittest.skipUnless(_have("node"), "node not installed")
    def test_js_syntax_error(self):
        self.w("bad.js", "function {\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "bad.js" and p["kind"] == "syntax"]
        self.assertTrue(probs)
        self.assertEqual(probs[0]["tool"], "node --check")

    @unittest.skipUnless(_have("node") and _have("eslint"), "node/eslint not installed")
    def test_js_unused_var(self):
        self.w("a.mjs", "const unused = 1;\nexport const y = 2;\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.mjs" and p["name"] == "unused"]
        self.assertTrue(probs, r)

    def test_shell_syntax_error(self):
        self.w("bad.sh", "#!/bin/bash\nif then fi\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "bad.sh" and p["kind"] == "syntax"]
        self.assertTrue(probs)
        self.assertIn("bash", probs[0]["tool"])

    @unittest.skipUnless(_have("deadnix") and _have("nix-instantiate"), "deadnix/nix-instantiate not installed")
    def test_nix_unused_let_binding(self):
        self.w("a.nix", "let unused = 1; in 2\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.nix" and p["kind"] == "dead"]
        self.assertTrue(probs, r)
        self.assertTrue(any(p["name"] == "unused" for p in probs), r)

    def test_missing_checker_skipped_note(self):
        # Python file: vulture/ruff may be missing; ast.parse always runs.
        self.w("a.py", "x = 1\n")
        r = deadcode.check(self.root)
        # When vulture/ruff are missing there must be skipped notes; when present there may be none.
        if not _have("vulture"):
            self.assertTrue(any("vulture not installed" in s for s in r["skipped"]), r)
        if not _have("ruff"):
            self.assertTrue(any("ruff not installed" in s for s in r["skipped"]), r)
        # If both present, at least check returns cleanly
        self.assertIsInstance(r["skipped"], list)

    @unittest.skipUnless(_have("vulture") or _have("ruff"), "vulture/ruff not installed")
    def test_gate_refuses_bash_then_allows_after_fix(self):
        if _have("vulture"):
            self.w("a.py", "def unused_func():\n    return 1\n")
            fixed = "def used_func():\n    return 1\n\nprint(used_func())\n"
        else:
            self.w("a.py", "import os\n")
            fixed = "import os\nprint(os.name)\n"
        ctx = self.ctx()
        text, err = tools.run(ctx, "bash", {"command": "python3 -m unittest"})
        self.assertTrue(err)
        self.assertIn("Refused:", text)
        self.assertIn("dead code", text)
        # fix it
        self.w("a.py", fixed)
        # clear deadcode cache so the fix is seen
        deadcode._CACHE.clear()
        text2, err2 = tools.run(ctx, "bash", {"command": "python3 -m unittest"})
        # command may fail to run actual tests, but it must NOT be refused by the gate
        self.assertNotIn("Refused: the code has syntax errors or dead code.", text2)

    @unittest.skipUnless(_have("vulture") or _have("ruff"), "vulture/ruff not installed")
    def test_gate_off_via_meta(self):
        if _have("vulture"):
            self.w("a.py", "def unused_func():\n    return 1\n")
        else:
            self.w("a.py", "import os\n")
        s = events.create({"root": str(self.root), "dead_code_gate": False})
        ctx = tools.Ctx(s, "main", self.root)
        text, err = tools.run(ctx, "bash", {"command": "python3 -m unittest"})
        self.assertNotIn("Refused: the code has syntax errors or dead code.", text)

    def test_write_glance_keep_refused(self):
        ctx = self.ctx()
        text, err = tools.run(ctx, "write", {"path": ".glance-keep", "content": "x\n"})
        self.assertTrue(err)
        self.assertIn("only the user edits the keep-list", text)

    def test_edit_glance_keep_refused(self):
        self.w(".glance-keep", "old\n")
        ctx = self.ctx()
        text, err = tools.run(ctx, "edit", {"path": ".glance-keep", "old": "old", "new": "new"})
        self.assertTrue(err)
        self.assertIn("only the user edits the keep-list", text)

    def test_bash_touching_keep_refused(self):
        ctx = self.ctx()
        text, err = tools.run(ctx, "bash", {"command": "echo x > .glance-keep"})
        self.assertTrue(err)
        self.assertIn("only the user edits the keep-list", text)

    @unittest.skipUnless(_have("vulture") or _have("ruff"), "vulture/ruff not installed")
    def test_claudecode_decision_refuses_bash_with_dead_code(self):
        from glance import claudecode
        if _have("vulture"):
            self.w("a.py", "def unused_func():\n    return 1\n")
            expect = "unused_func"
        else:
            self.w("a.py", "import os\n")
            expect = "os"
        s = events.create({"root": str(self.root)})
        r = claudecode.ClaudeCodeRunner(s, "claude-code", root=self.root)
        r.grants = lambda: [{"path": str(self.root), "mode": "rw"}]
        reason = r.decision("Bash", {"command": "python3 a.py"}, ag="main", tid="t1")
        self.assertIsInstance(reason, str)
        self.assertIn("Refused:", reason)
        self.assertIn(expect, reason)

    def test_claudecode_decision_refuses_write_keep(self):
        from glance import claudecode
        s = events.create({"root": str(self.root)})
        r = claudecode.ClaudeCodeRunner(s, "claude-code", root=self.root)
        r.grants = lambda: [{"path": str(self.root), "mode": "rw"}]
        reason = r.decision("Write", {"file_path": str(self.root / ".glance-keep"), "content": "x"}, ag="main", tid="t1")
        self.assertIsInstance(reason, str)
        self.assertIn("only the user edits the keep-list", reason)

    def test_dead_code_tool_lists_file_line(self):
        self.w("bad.py", "def oops(\n")
        ctx = self.ctx()
        text, err = tools.run(ctx, "dead_code", {})
        self.assertFalse(err)
        self.assertIn("bad.py:1", text)
        self.assertIn("syntax", text)


if __name__ == "__main__":
    unittest.main()
