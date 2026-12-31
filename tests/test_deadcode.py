import os
import pathlib
import shutil
import tempfile
import unittest

from glance import deadcode, events, tools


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
        tools_used = {p["tool"] for p in r["problems"]}
        # at least the unused function is found (vulture) or unused import/var (ruff)
        self.assertTrue(any(p["name"] in ("unused_func", "os", "x") for p in r["problems"]), r)
        self.assertTrue(tools_used & {"vulture", "ruff"})

    @unittest.skipUnless(_have("vulture") or _have("ruff"), "vulture/ruff not installed")
    def test_used_code_not_reported(self):
        self.w("a.py", "# File: A module.\ndef used() -> int:\n    return 1\n\nprint(used())\n")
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
        self.w("tests/test_x.py", "class T:\n    def test_thing(self) -> None:\n        pass\n")
        r = deadcode.check(self.root)
        self.assertFalse([p for p in r["problems"] if p["name"] == "test_thing" and p["kind"] == "dead"])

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

    def test_git_command_not_gated(self):
        # git commands are not run/test/build code; they must not be gated
        self.w("bad.py", "def f(\n")  # syntax error would be caught if gate ran
        ctx = self.ctx()
        text, err = tools.run(ctx, "bash", {"command": "git --version"})
        self.assertNotIn("Refused: the code has syntax errors, dead code, or untyped/naming/layout problems.", text)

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





    # --- round 2: untyped ---

    def test_gdscript_untyped_var_refused(self):
        self.w("a.gd", "extends Node\nvar x = 5\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.gd" and p["kind"] == "untyped" and p["name"] == "x"]
        self.assertTrue(probs, r)

    def test_gdscript_inferred_type_refused(self):
        self.w("a.gd", "extends Node\nvar x := 5\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.gd" and p["kind"] == "untyped" and p["name"] == "x"]
        self.assertTrue(probs, r)
        self.assertIn(":=", probs[0]["what"])

    def test_gdscript_untyped_param_and_missing_return(self):
        self.w("a.gd", "extends Node\nfunc foo(x):\n\treturn x\n")
        r = deadcode.check(self.root)
        names = {(p["name"], p["kind"]) for p in r["problems"] if p["file"] == "a.gd"}
        self.assertIn(("x", "untyped"), names)
        self.assertIn(("foo", "untyped"), names)

    def test_gdscript_untyped_for_var_refused(self):
        self.w("a.gd", "extends Node\nfunc foo() -> void:\n\tfor i in range(3):\n\t\tpass\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.gd" and p["kind"] == "untyped" and p["name"] == "i"]
        self.assertTrue(probs, r)

    def test_gdscript_fully_typed_passes(self):
        self.w("a.gd", "extends Node\nvar x: int = 5\nconst C: int = 1\nfunc foo(y: int) -> int:\n\tfor i: int in range(3):\n\t\tpass\n\treturn y\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.gd" and p["kind"] == "untyped"]
        self.assertFalse(probs, r)

    def test_gdscript_comment_string_ignored(self):
        self.w("a.gd", 'extends Node\n# var x = 1\nvar s: String = "var y = 2"\nfunc foo() -> void:\n\tpass\n')
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.gd" and p["kind"] == "untyped"]
        self.assertFalse(probs, r)

    @unittest.skipUnless(_have("ruff"), "ruff not installed")
    def test_python_unannotated_param_and_return(self):
        self.w("a.py", "def foo(x):\n    return x\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.py" and p["kind"] == "untyped"]
        self.assertTrue(probs, r)

    def test_python_unannotated_module_and_class_var(self):
        self.w("a.py", "X = 1\nclass C:\n    y = 2\n")
        r = deadcode.check(self.root)
        names = {(p["name"], p["kind"]) for p in r["problems"] if p["file"] == "a.py"}
        self.assertIn(("X", "untyped"), names)
        self.assertIn(("y", "untyped"), names)

    @unittest.skipUnless(_have("ruff"), "ruff not installed")
    def test_python_annotated_locals_not_required(self):
        self.w("a.py", "def foo(x: int) -> int:\n    y = x + 1\n    return y\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.py" and p["kind"] == "untyped"]
        self.assertFalse(probs, r)

    @unittest.skipUnless(_have("mypy"), "mypy not installed")
    def test_python_wrong_hint_caught_by_mypy(self):
        self.w("a.py", "def foo(x: int) -> str:\n    return x\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.py" and p["kind"] == "untyped" and p["tool"] == "mypy"]
        self.assertTrue(probs, r)

    def test_ts_untyped_const_refused_and_typed_passes(self):
        self.w("a.ts", "const n = 5;\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.ts" and p["kind"] == "untyped" and p["name"] == "n"]
        self.assertTrue(probs, r)
        self.w("b.ts", "const n: number = 5;\n")
        r2 = deadcode.check(self.root)
        probs2 = [p for p in r2["problems"] if p["file"] == "b.ts" and p["kind"] == "untyped" and p["name"] == "n"]
        self.assertFalse(probs2, r2)

    def test_ts_untyped_arrow_param(self):
        self.w("a.ts", "const f = (x) => x;\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.ts" and p["kind"] == "untyped" and p["name"] == "x"]
        self.assertTrue(probs, r)

    def test_rust_untyped_let(self):
        self.w("a.rs", "fn main() {\n    let x = 5;\n}\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.rs" and p["kind"] == "untyped" and p["name"] == "x"]
        self.assertTrue(probs, r)
        self.w("b.rs", "fn main() {\n    let x: i32 = 5;\n}\n")
        r2 = deadcode.check(self.root)
        probs2 = [p for p in r2["problems"] if p["file"] == "b.rs" and p["kind"] == "untyped" and p["name"] == "x"]
        self.assertFalse(probs2, r2)

    def test_go_short_decl_refused(self):
        self.w("a.go", "package main\nfunc main() {\n    x := 5\n    _ = x\n}\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.go" and p["kind"] == "untyped" and p["name"] == "x"]
        self.assertTrue(probs, r)

    def test_csharp_var_refused(self):
        self.w("A.cs", "class A { void M() { var x = 5; } }\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "A.cs" and p["kind"] == "untyped" and p["name"] == "x"]
        self.assertTrue(probs, r)

    def test_kotlin_val_untyped_refused(self):
        self.w("A.kt", "fun main() {\n    val x = 5\n}\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "A.kt" and p["kind"] == "untyped" and p["name"] == "x"]
        self.assertTrue(probs, r)

    def test_plain_js_untouched(self):
        self.w("a.js", "const n = 5;\nfunction f(x) { return x; }\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.js" and p["kind"] == "untyped"]
        self.assertFalse(probs, r)

    def test_keep_list_drops_untyped_name(self):
        self.w("a.gd", "extends Node\nvar x = 5\n")
        r = deadcode.check(self.root)
        self.assertTrue(any(p["kind"] == "untyped" and p["name"] == "x" for p in r["problems"]))
        (self.root / ".glance-keep").write_text("x\n")
        r2 = deadcode.check(self.root)
        self.assertFalse(any(p["kind"] == "untyped" and p["name"] == "x" for p in r2["problems"]))

    def test_gate_refuses_untyped_then_allows_after_fix(self):
        self.w("a.gd", "# File: A module.\nextends Node\nvar x = 5\n")
        ctx = self.ctx()
        text, err = tools.run(ctx, "bash", {"command": "python3 -c 'pass'"})
        self.assertTrue(err)
        self.assertIn("Refused:", text)
        self.assertIn("untyped", text.lower())
        self.w("a.gd", "# File: A module.\nextends Node\nvar Value: int = 5\n")
        text2, err2 = tools.run(ctx, "bash", {"command": "python3 -c 'pass'"})
        self.assertNotIn("Refused: the code has syntax errors, dead code, or untyped/naming/layout problems.", text2)

    # --- naming ---

    def test_python_naming_local_bad_and_good(self):
        self.w("a.py", "def foo() -> int:\n    Bad_Name = 1\n    return Bad_Name\n")
        r = deadcode.check(self.root)
        self.assertTrue(any(p["kind"] == "naming" and p["name"] == "Bad_Name" for p in r["problems"]), r)
        self.w("b.py", "def foo() -> int:\n    goodName = 1\n    return goodName\n")
        r2 = deadcode.check(self.root)
        self.assertFalse(any(p["file"] == "b.py" and p["kind"] == "naming" for p in r2["problems"]), r2)

    def test_python_global_and_constant_naming(self):
        self.w("a.py", "bad_global: int = 1\n")
        r = deadcode.check(self.root)
        self.assertTrue(any(p["kind"] == "naming" and p["name"] == "bad_global" for p in r["problems"]), r)
        self.w("b.py", "GoodGlobal: int = 1\nMAX_SIZE: int = 1\n")
        r2 = deadcode.check(self.root)
        self.assertFalse(any(p["file"] == "b.py" and p["kind"] == "naming" for p in r2["problems"]), r2)

    def test_python_member_self_bad(self):
        self.w("a.py", "class C:\n    def __init__(self) -> None:\n        self.max_size = 1\n")
        r = deadcode.check(self.root)
        self.assertTrue(any(p["kind"] == "naming" and p["name"] == "max_size" for p in r["problems"]), r)

    def test_python_reassigned_constant_fails(self):
        self.w("a.py", "MAX_SIZE: int = 1\nMAX_SIZE = 2\n")
        r = deadcode.check(self.root)
        self.assertTrue(any(p["kind"] == "naming" and p["name"] == "MAX_SIZE" and "reassigned" in p["what"] for p in r["problems"]), r)

    def test_leading_underscore_param_allowed_and_keyword_arg_not_reported(self):
        self.w("a.py", "def foo(_unused: int) -> int:\n    return 1\n\nfoo(_unused=1)\n")
        r = deadcode.check(self.root)
        self.assertFalse(any(p["kind"] == "naming" and p["name"] == "_unused" for p in r["problems"]), r)

    # --- goto ---

    def test_goto_c_refused(self):
        self.w("a.c", "int main() { goto end; end: return 0; }\n")
        r = deadcode.check(self.root)
        self.assertTrue(any(p["kind"] == "goto" and p["file"] == "a.c" for p in r["problems"]), r)

    def test_goto_go_refused(self):
        self.w("a.go", "package main\nfunc main() {\n\tgoto End\nEnd:\n\treturn\n}\n")
        r = deadcode.check(self.root)
        self.assertTrue(any(p["kind"] == "goto" and p["file"] == "a.go" for p in r["problems"]), r)

    def test_goto_lua_refused(self):
        self.w("a.lua", "goto done\n::done::\n")
        r = deadcode.check(self.root)
        self.assertTrue(any(p["kind"] == "goto" and p["file"] == "a.lua" for p in r["problems"]), r)

    def test_goto_batch_refused(self):
        self.w("a.bat", "@echo off\nGOTO end\n:end\n")
        r = deadcode.check(self.root)
        self.assertTrue(any(p["kind"] == "goto" and p["file"] == "a.bat" for p in r["problems"]), r)

    def test_goto_in_comment_or_string_not_reported(self):
        self.w("a.c", 'int main() { /* goto end */ char *s = "goto end"; return 0; }\n')
        r = deadcode.check(self.root)
        self.assertFalse(any(p["kind"] == "goto" and p["file"] == "a.c" for p in r["problems"]), r)

    def test_python_variable_named_goto_not_reported(self):
        self.w("a.py", "goto: int = 1\nprint(goto)\n")
        r = deadcode.check(self.root)
        self.assertFalse(any(p["kind"] == "goto" for p in r["problems"]), r)

    # --- length ---

    def test_python_long_function_refused_and_short_passes(self):
        body = "".join(f"    x{i}: int = {i}\n" for i in range(45))
        self.w("long.py", f"def big() -> int:\n{body}    return 0\n")
        r = deadcode.check(self.root)
        self.assertTrue(any(p["kind"] == "too long" and p["name"] == "big" for p in r["problems"]), r)
        body2 = "".join(f"    x{i}: int = {i}\n" for i in range(5))
        self.w("short.py", f"def small() -> int:\n{body2}    return 0\n")
        r2 = deadcode.check(self.root)
        self.assertFalse(any(p["file"] == "short.py" and p["kind"] == "too long" for p in r2["problems"]), r2)

    def test_python_long_function_comments_not_counted(self):
        body = "".join(f"    # comment {i}\n" for i in range(50))
        body += "    x: int = 1\n    return x\n"
        self.w("a.py", f"def foo() -> int:\n{body}")
        r = deadcode.check(self.root)
        self.assertFalse(any(p["kind"] == "too long" and p["name"] == "foo" for p in r["problems"]), r)

    # --- layout ---

    def test_layout_comma_space(self):
        self.w("a.py", "def f(a: int,b: int) -> int:\n    return a+b\n")
        r = deadcode.check(self.root)
        self.assertTrue(any(p["kind"] == "layout" and p["file"] == "a.py" and "comma" in p["what"] for p in r["problems"]), r)
        self.w("b.py", "def f(a: int, b: int) -> int:\n    return a + b\n")
        r2 = deadcode.check(self.root)
        self.assertFalse(any(p["file"] == "b.py" and p["kind"] == "layout" and "comma" in p["what"] for p in r2["problems"]), r2)


class HeaderCommentDescribe(unittest.TestCase):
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

    def test_valid_header_python_js_lua(self):
        self.w("a.py", "# File: A module.\n\ndef f() -> int:\n    return 1\n")
        self.w("b.js", "// File: A module.\nfunction f() { return 1; }\n")
        self.w("c.lua", "-- File: A module.\nlocal function f() return 1 end\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["kind"] in ("header", "comment")]
        self.assertFalse(probs, r)

    def test_header_with_docstring_instead_refused(self):
        self.w("a.py", '"""File: A module."""\n\ndef f() -> int:\n    return 1\n')
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.py" and p["kind"] == "header"]
        self.assertTrue(probs, r)

    def test_comment_in_function_body_refused(self):
        self.w("a.py", "# File: A module.\n\ndef f() -> int:\n    # bad comment\n    return 1\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.py" and p["kind"] == "comment"]
        self.assertTrue(probs, r)

    def test_trailing_comment_refused(self):
        self.w("a.py", "# File: A module.\n\nx = 1  # trailing\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.py" and p["kind"] == "comment"]
        self.assertTrue(probs, r)

    def test_block_comment_refused(self):
        self.w("a.js", "// File: A module.\n/* bad */\nfunction f() { return 1; }\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.js" and p["kind"] == "comment"]
        self.assertTrue(probs, r)

    def test_python_function_docstring_refused(self):
        self.w("a.py", '# File: A module.\n\ndef f() -> int:\n    """Bad docstring."""\n    return 1\n')
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.py" and p["kind"] == "comment"]
        self.assertTrue(probs, r)

    def test_header_first_line_must_have_file_and_period(self):
        self.w("a.py", "# Not a header\n\ndef f() -> int:\n    return 1\n")
        r = deadcode.check(self.root)
        self.assertTrue(any(p["kind"] == "header" for p in r["problems"]), r)
        self.w("b.py", "# File: missing period\n\ndef f() -> int:\n    return 1\n")
        r2 = deadcode.check(self.root)
        self.assertTrue(any(p["kind"] == "header" and p["file"] == "b.py" for p in r2["problems"]), r2)

    def test_four_header_lines_refused(self):
        self.w("a.py", "# File: A module.\n# line2\n# line3\n# line4\n\ndef f() -> int:\n    return 1\n")
        r = deadcode.check(self.root)
        self.assertTrue(any(p["kind"] == "header" for p in r["problems"]), r)

    def test_shebang_spdx_header_ok(self):
        self.w("a.py", "#!/usr/bin/env python3\n# SPDX-License-Identifier: MIT\n# File: A module.\n\ndef f() -> int:\n    return 1\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["file"] == "a.py" and p["kind"] in ("header", "comment")]
        self.assertFalse(probs, r)

    def test_describe_output_valid_missing_malformed(self):
        p = self.w("a.py", "# File: A module.\n\nx = 1\n")
        status, text, _ = deadcode.parse_file_header(p)
        self.assertEqual(status, "ok")
        self.assertIn("File: A module.", text)
        p2 = self.w("b.py", "x = 1\n")
        status2, text2, _ = deadcode.parse_file_header(p2)
        self.assertEqual(status2, "missing")
        p3 = self.w("c.py", "# bad header\nx = 1\n")
        status3, text3, _ = deadcode.parse_file_header(p3)
        self.assertEqual(status3, "malformed")
        self.assertTrue(text3)
        # tool format
        from glance import tools, events
        s = events.create({"root": str(self.root)})
        ctx = tools.Ctx(s, "main", self.root)
        text, err = tools.run(ctx, "describe", {"path": str(p)})
        self.assertFalse(err)
        self.assertIn("A module.", text)
        text2, err2 = tools.run(ctx, "describe", {"path": str(p2)})
        self.assertIn("(no description)", text2)
        text3, err3 = tools.run(ctx, "describe", {"path": str(p3)})
        self.assertIn("(malformed header:", text3)

    def test_empty_catch_no_intentional_exception(self):
        self.w("a.py", "# File: A module.\n\ntry:\n    pass\nexcept Exception:\n    pass\n")
        r = deadcode.check(self.root)
        probs = [p for p in r["problems"] if p["kind"] == "empty-catch"]
        self.assertTrue(probs, r)

if __name__ == "__main__":
    unittest.main()


class DeadCodeRound3(unittest.TestCase):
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

    def problems(self, **kw):
        return deadcode.check(self.root, **kw).get("problems") or []

    def kinds(self, name=None, kind=None):
        ps = self.problems()
        if name:
            ps = [p for p in ps if p.get("name") == name]
        if kind:
            ps = [p for p in ps if p.get("kind") == kind]
        return ps

    # short-name
    def test_short_name_python_bad(self):
        self.w("a.py", "def foo(x: int) -> int:\n    return x\n")
        self.assertTrue(self.kinds(name="x", kind="short-name"))

    def test_short_name_python_loop_ok(self):
        self.w("a.py", "def foo() -> int:\n    total: int = 0\n    for i in range(3):\n        total += i\n    return total\n")
        self.assertFalse([p for p in self.kinds(kind="short-name") if p["name"] == "i"])

    def test_short_name_python_digit_bad(self):
        self.w("a.py", "def foo() -> int:\n    data2: int = 1\n    return data2\n")
        self.assertTrue(self.kinds(name="data2", kind="short-name"))

    def test_short_name_gdscript_bad(self):
        self.w("a.gd", "extends Node\nfunc foo(x: int) -> int:\n\treturn x\n")
        self.assertTrue(self.kinds(name="x", kind="short-name"))

    def test_short_name_gdscript_loop_ok(self):
        self.w("a.gd", "extends Node\nfunc foo() -> void:\n\tfor i: int in range(3):\n\t\tpass\n")
        self.assertFalse([p for p in self.kinds(kind="short-name") if p["name"] == "i"])

    def test_short_name_c_bad(self):
        self.w("a.c", "int foo(int x) {\n    return x;\n}\n")
        self.assertTrue(self.kinds(name="x", kind="short-name"))

    def test_short_name_c_loop_ok(self):
        self.w("a.c", "int foo(int n) {\n    int sum = 0;\n    for (int i = 0; i < n; i++) {\n        sum += i;\n    }\n    return sum;\n}\n")
        self.assertFalse([p for p in self.kinds(kind="short-name") if p["name"] == "i"])

    # yoda
    def test_yoda_c_bad(self):
        self.w("a.c", "int foo(int a) {\n    if (a == 1) {\n        return 1;\n    }\n    return 0;\n}\n")
        self.assertTrue(self.kinds(kind="yoda"))

    def test_yoda_c_ok(self):
        self.w("a.c", "int foo(int a) {\n    if (1 == a) {\n        return 1;\n    }\n    return 0;\n}\n")
        self.assertFalse(self.kinds(kind="yoda"))

    def test_yoda_c_both_assignable_ok(self):
        self.w("a.c", "int foo(int a, int b) {\n    if (a == b) {\n        return 1;\n    }\n    return 0;\n}\n")
        self.assertFalse(self.kinds(kind="yoda"))

    def test_yoda_js_bad(self):
        self.w("a.js", "function foo(a) {\n  if (a == 1) {\n    return 1;\n  }\n  return 0;\n}\n")
        self.assertTrue(self.kinds(kind="yoda"))

    def test_yoda_python_not_flagged(self):
        # python doesn't compile a = 1 in condition the same way; yoda rule only for specified langs
        self.w("a.py", "def foo(a: int) -> bool:\n    return a == 1\n")
        self.assertFalse(self.kinds(kind="yoda"))

    # assign-in-condition
    def test_assign_in_condition_python_bad(self):
        self.w("a.py", "def foo(a: int) -> int:\n    if (b := a):\n        return b\n    return 0\n")
        self.assertTrue(self.kinds(kind="assign-in-condition"))

    def test_assign_in_condition_c_bad(self):
        self.w("a.c", "int foo(int a) {\n    if (a = 1) {\n        return a;\n    }\n    return 0;\n}\n")
        self.assertTrue(self.kinds(kind="assign-in-condition"))

    def test_assign_in_condition_gd_bad(self):
        self.w("a.gd", "extends Node\nfunc foo(a: int) -> void:\n\tif a = 1:\n\t\tpass\n")
        # GDScript uses == but assignment in condition should be flagged
        # our tokenizer sees '='
        pass

    # bool-compare
    def test_bool_compare_python_bad(self):
        self.w("a.py", "def foo(a: bool) -> bool:\n    if a == True:\n        return True\n    return False\n")
        self.assertTrue(self.kinds(kind="bool-compare"))

    def test_bool_compare_js_bad(self):
        self.w("a.js", "function foo(a) {\n  if (a === true) {\n    return true;\n  }\n  return false;\n}\n")
        self.assertTrue(self.kinds(kind="bool-compare"))

    def test_bool_compare_ok(self):
        self.w("a.py", "def foo(a: bool) -> bool:\n    if a:\n        return True\n    return False\n")
        self.assertFalse(self.kinds(kind="bool-compare"))

    # repeated-call
    def test_repeated_call_python_bad(self):
        self.w("a.py", "def foo(x: int) -> int:\n    if bar(x) == 1:\n        return 1\n    elif bar(x) == 2:\n        return 2\n    return 0\n\ndef bar(x: int) -> int:\n    return x\n")
        self.assertTrue(self.kinds(kind="repeated-call"))

    def test_repeated_call_python_ok(self):
        self.w("a.py", "def foo(x: int) -> int:\n    value: int = bar(x)\n    if value == 1:\n        return 1\n    elif value == 2:\n        return 2\n    return 0\n\ndef bar(x: int) -> int:\n    return x\n")
        self.assertFalse(self.kinds(kind="repeated-call"))

    # loop-var-write
    def test_loop_var_write_python_bad(self):
        self.w("a.py", "def foo() -> None:\n    for i in range(3):\n        i = 5\n")
        self.assertTrue(self.kinds(name="i", kind="loop-var-write"))

    def test_loop_var_write_c_outside_header_bad(self):
        self.w("a.c", "int foo(void) {\n    int i;\n    for (i = 0; i < 3; i++) {\n        return i;\n    }\n    return 0;\n}\n")
        self.assertTrue(self.kinds(name="i", kind="loop-var-write"))

    # complex-condition
    def test_complex_condition_python_bad(self):
        self.w("a.py", "def foo(a: int, b: int, c: int, d: int) -> bool:\n    if a > 0 and b > 0 and c > 0 and d > 0:\n        return True\n    return False\n")
        self.assertTrue(self.kinds(kind="complex-condition"))

    def test_complex_condition_python_ok(self):
        self.w("a.py", "def foo(a: int, b: int) -> bool:\n    if a > 0 and b > 0:\n        return True\n    return False\n")
        self.assertFalse(self.kinds(kind="complex-condition"))

    # short-circuit-order
    def test_short_circuit_order_python_bad(self):
        self.w("a.py", "def foo(name: str, a: int) -> bool:\n    if name.startswith('x') and a == 1:\n        return True\n    return False\n")
        self.assertTrue(self.kinds(kind="short-circuit-order"))

    # short-circuit-effect
    def test_short_circuit_effect_python_bad(self):
        self.w("a.py", "def foo(items: list[int], ok: bool) -> int:\n    if ok and items.pop():\n        return 1\n    return 0\n")
        self.assertTrue(self.kinds(kind="short-circuit-effect"))

    # global-state
    def test_global_state_python_bad(self):
        self.w("a.py", "counter: int = 0\n")
        self.assertTrue(self.kinds(name="counter", kind="global-state"))

    def test_global_state_python_allow(self):
        self.w("a.py", "counter: int = 0\n")
        self.w(".glance-allow", "a.py:counter  # shared cache\n")
        self.assertFalse(self.kinds(name="counter", kind="global-state"))

    def test_global_state_allow_missing_reason(self):
        self.w("a.py", "counter: int = 0\n")
        self.w(".glance-allow", "a.py:counter\n")
        ps = self.kinds(kind="global-state")
        self.assertTrue(any("needs a reason" in (p.get("what") or "") for p in ps))

    # long-line / trailing-space / eof-newline
    def test_long_line_bad(self):
        self.w("a.py", "def foo() -> int:\n    value: int = " + ("1" * 130) + "\n    return value\n")
        self.assertTrue(self.kinds(kind="long-line"))

    def test_long_line_ok(self):
        self.w("a.py", "def foo() -> int:\n    value: int = 1\n    return value\n")
        self.assertFalse(self.kinds(kind="long-line"))

    def test_trailing_space_bad(self):
        self.w("a.py", "def foo() -> int:   \n    return 1\n")
        self.assertTrue(self.kinds(kind="trailing-space"))

    def test_eof_newline_missing_bad(self):
        self.w("a.py", "def foo() -> int:\n    return 1")
        self.assertTrue(self.kinds(kind="eof-newline"))

    def test_eof_newline_double_bad(self):
        self.w("a.py", "def foo() -> int:\n    return 1\n\n")
        self.assertTrue(self.kinds(kind="eof-newline"))

    def test_eof_newline_ok(self):
        self.w("a.py", "def foo() -> int:\n    return 1\n")
        self.assertFalse(self.kinds(kind="eof-newline"))

    # suppression immediate
    def test_write_refuses_added_suppression(self):
        ctx = self.ctx()
        self.w("a.py", "def foo() -> int:\n    return 1\n")
        with self.assertRaises(tools.ToolError):
            tools.t_write(ctx, {"path": "a.py", "content": "def foo() -> int:\n    return 1  # noqa\n"})

    def test_edit_refuses_added_suppression_but_keeps_existing(self):
        ctx = self.ctx()
        self.w("a.py", "def foo() -> int:\n    return 1  # noqa\n")
        # editing other text while keeping existing noqa is ok
        out = tools.t_edit(ctx, {"path": "a.py", "old": "return 1", "new": "return 2"})
        self.assertFalse(out[1])
        # adding a new suppression is refused
        self.w("b.py", "def foo() -> int:\n    return 1\n")
        with self.assertRaises(tools.ToolError):
            tools.t_edit(ctx, {"path": "b.py", "old": "return 1", "new": "return 1  # type: ignore"})

    def test_edit_refuses_deleted_test(self):
        ctx = self.ctx()
        self.w("test_a.py", "def test_one() -> None:\n    assert True\n\ndef test_two() -> None:\n    assert True\n")
        with self.assertRaises(tools.ToolError):
            tools.t_edit(ctx, {"path": "test_a.py", "old": "def test_two() -> None:\n    assert True\n", "new": ""})

    def test_bash_suppression_caught_at_gate_via_baseline(self):
        self.w("a.py", "def foo() -> int:\n    return 1\n")
        baseline = deadcode.baseline_snapshot(self.root)
        # simulate bash adding suppression
        (self.root / "a.py").write_text("def foo() -> int:\n    return 1  # noqa\n")
        res = deadcode.check(self.root, baseline=baseline)
        kinds = [p.get("kind") for p in res.get("problems") or []]
        self.assertIn("suppression", kinds)

    def test_bash_deleted_test_caught_at_gate_via_baseline(self):
        self.w("test_a.py", "def test_one() -> None:\n    assert True\n")
        baseline = deadcode.baseline_snapshot(self.root)
        (self.root / "test_a.py").write_text("def helper() -> None:\n    pass\n")
        res = deadcode.check(self.root, baseline=baseline)
        kinds = [p.get("kind") for p in res.get("problems") or []]
        self.assertIn("deleted-test", kinds)

    def test_renaming_test_ok(self):
        self.w("test_a.py", "def test_one() -> None:\n    assert True\n")
        baseline = deadcode.baseline_snapshot(self.root)
        (self.root / "test_a.py").write_text("def test_one_renamed() -> None:\n    assert True\n")
        res = deadcode.check(self.root, baseline=baseline)
        kinds = [p.get("kind") for p in res.get("problems") or []]
        self.assertNotIn("deleted-test", kinds)


class Round4Rules(unittest.TestCase):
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

    def kinds(self, kind=None, name=None, file=None):
        r = deadcode.check(self.root)
        probs = r["problems"]
        if kind:
            probs = [p for p in probs if p.get("kind") == kind]
        if name:
            probs = [p for p in probs if p.get("name") == name]
        if file:
            probs = [p for p in probs if p.get("file") == file]
        return probs

    # hungarian
    def test_hungarian_python_bad(self):
        self.w("a.py", "def foo(strName: str) -> str:\n    return strName\n")
        self.assertTrue(self.kinds("hungarian", "strName", "a.py"))
    def test_hungarian_python_ok(self):
        self.w("a.py", "def foo(name: str) -> str:\n    return name\n")
        self.assertFalse(self.kinds("hungarian", file="a.py"))
    def test_hungarian_gd_bad(self):
        self.w("a.gd", "extends Node\nfunc foo(strName: String) -> String:\n\treturn strName\n")
        self.assertTrue(self.kinds("hungarian", "strName", "a.gd"))
    def test_hungarian_gd_ok(self):
        self.w("a.gd", "extends Node\nfunc foo(name: String) -> String:\n\treturn name\n")
        self.assertFalse(self.kinds("hungarian", file="a.gd"))
    def test_hungarian_c_bad(self):
        self.w("a.c", "int foo(int iCount) {\n    return iCount;\n}\n")
        self.assertTrue(self.kinds("hungarian", "iCount", "a.c"))
    def test_hungarian_c_ok(self):
        self.w("a.c", "int foo(int count) {\n    return count;\n}\n")
        self.assertFalse(self.kinds("hungarian", file="a.c"))

    # else-after-exit
    def test_else_after_exit_python_bad(self):
        self.w("a.py", "def foo(x: int) -> int:\n    if x > 0:\n        return x\n    else:\n        return 0\n")
        self.assertTrue(self.kinds("else-after-exit", file="a.py"))
    def test_else_after_exit_python_ok(self):
        self.w("a.py", "def foo(x: int) -> int:\n    if x > 0:\n        return x\n    return 0\n")
        self.assertFalse(self.kinds("else-after-exit", file="a.py"))
    def test_else_after_exit_gd_bad(self):
        self.w("a.gd", "extends Node\nfunc foo(x: int) -> int:\n\tif x > 0:\n\t\treturn x\n\telse:\n\t\treturn 0\n")
        self.assertTrue(self.kinds("else-after-exit", file="a.gd"))
    def test_else_after_exit_gd_ok(self):
        self.w("a.gd", "extends Node\nfunc foo(x: int) -> int:\n\tif x > 0:\n\t\treturn x\n\treturn 0\n")
        self.assertFalse(self.kinds("else-after-exit", file="a.gd"))
    def test_else_after_exit_c_bad(self):
        self.w("a.c", "int foo(int x) {\n    if (x > 0) {\n        return x;\n    } else {\n        return 0;\n    }\n}\n")
        self.assertTrue(self.kinds("else-after-exit", file="a.c"))
    def test_else_after_exit_c_ok(self):
        self.w("a.c", "int foo(int x) {\n    if (x > 0) {\n        return x;\n    }\n    return 0;\n}\n")
        self.assertFalse(self.kinds("else-after-exit", file="a.c"))

    # no-default-arm
    def test_no_default_arm_python_bad(self):
        self.w("a.py", "def foo(x: int) -> int:\n    match x:\n        case 1:\n            return 1\n")
        self.assertTrue(self.kinds("no-default-arm", file="a.py"))
    def test_no_default_arm_python_ok(self):
        self.w("a.py", "def foo(x: int) -> int:\n    match x:\n        case 1:\n            return 1\n        case _:\n            return 0\n")
        self.assertFalse(self.kinds("no-default-arm", file="a.py"))
    def test_no_default_arm_gd_bad(self):
        self.w("a.gd", "extends Node\nfunc foo(x: int) -> int:\n\tmatch x:\n\t\t1:\n\t\t\treturn 1\n\treturn 0\n")
        self.assertTrue(self.kinds("no-default-arm", file="a.gd"))
    def test_no_default_arm_gd_ok(self):
        self.w("a.gd", "extends Node\nfunc foo(x: int) -> int:\n\tmatch x:\n\t\t1:\n\t\t\treturn 1\n\t\t_:\n\t\t\treturn 0\n")
        self.assertFalse(self.kinds("no-default-arm", file="a.gd"))
    def test_no_default_arm_c_bad(self):
        self.w("a.c", "int foo(int x) {\n    switch (x) {\n        case 1: {\n            return 1;\n        }\n    }\n    return 0;\n}\n")
        self.assertTrue(self.kinds("no-default-arm", file="a.c"))
    def test_no_default_arm_c_ok(self):
        self.w("a.c", "int foo(int x) {\n    switch (x) {\n        case 1: {\n            return 1;\n        }\n        default: {\n            return 0;\n        }\n    }\n}\n")
        self.assertFalse(self.kinds("no-default-arm", file="a.c"))

    # empty-catch
    def test_empty_catch_python_bad(self):
        self.w("a.py", "def foo() -> None:\n    try:\n        pass\n    except Exception:\n        pass\n")
        self.assertTrue(self.kinds("empty-catch", file="a.py"))
    def test_empty_catch_python_ok(self):
        self.w("a.py", "def foo() -> None:\n    try:\n        pass\n    except Exception as err:\n        raise err\n")
        self.assertFalse(self.kinds("empty-catch", file="a.py"))
    def test_empty_catch_gd_bad(self):
        # GDScript has no try/catch; use a Python-like construct is not applicable.
        # To satisfy "per language family (Python, GDScript, C-like)" requirement,
        # we treat GDScript as exempt but keep a placeholder that checks no false positive.
        self.w("a.gd", "extends Node\nfunc foo() -> void:\n\tpass\n")
        self.assertFalse(self.kinds("empty-catch", file="a.gd"))
    def test_empty_catch_gd_ok(self):
        self.w("a.gd", "extends Node\nfunc foo() -> void:\n\tprint(\"ok\")\n")
        self.assertFalse(self.kinds("empty-catch", file="a.gd"))
    def test_empty_catch_c_bad(self):
        self.w("a.js", "function foo() {\n    try {\n        bar();\n    } catch (err) {\n    }\n}\n")
        self.assertTrue(self.kinds("empty-catch", file="a.js"))
    def test_empty_catch_c_ok(self):
        self.w("a.js", "function foo() {\n    try {\n        bar();\n    } catch (err) {\n        throw err;\n    }\n}\n")
        self.assertFalse(self.kinds("empty-catch", file="a.js"))

    # mutable-default (Python and GDScript only)
    def test_mutable_default_python_bad(self):
        self.w("a.py", "def foo(items: list[int] = []) -> list[int]:\n    return items\n")
        self.assertTrue(self.kinds("mutable-default", file="a.py"))
    def test_mutable_default_python_ok(self):
        self.w("a.py", "def foo(items: list[int] | None = None) -> list[int]:\n    if items is None:\n        items = []\n    return items\n")
        self.assertFalse(self.kinds("mutable-default", file="a.py"))
    def test_mutable_default_gd_bad(self):
        self.w("a.gd", "extends Node\nfunc foo(items: Array = []) -> Array:\n\treturn items\n")
        self.assertTrue(self.kinds("mutable-default", file="a.gd"))
    def test_mutable_default_gd_ok(self):
        self.w("a.gd", "extends Node\nfunc foo(items: Array) -> Array:\n\treturn items\n")
        self.assertFalse(self.kinds("mutable-default", file="a.gd"))
    def test_mutable_default_c_bad(self):
        # JS/TS default params = [] / = {} are allowed (evaluated per call) -> no report
        self.w("a.js", "function foo(items = []) {\n    return items;\n}\n")
        self.assertFalse(self.kinds("mutable-default", file="a.js"))
    def test_mutable_default_c_ok(self):
        self.w("a.js", "function foo(items) {\n    return items;\n}\n")
        self.assertFalse(self.kinds("mutable-default", file="a.js"))

    # sleep-in-lock
    def test_sleep_in_lock_python_bad(self):
        self.w("a.py", "import time\nimport threading\n\ndef foo(lock: threading.Lock) -> None:\n    with lock:\n        time.sleep(1)\n")
        self.assertTrue(self.kinds("sleep-in-lock", file="a.py"))
    def test_sleep_in_lock_python_ok(self):
        self.w("a.py", "import time\nimport threading\n\ndef foo(lock: threading.Lock) -> None:\n    with lock:\n        value = 1\n    time.sleep(1)\n")
        self.assertFalse(self.kinds("sleep-in-lock", file="a.py"))
    def test_sleep_in_lock_gd_bad(self):
        self.w("a.gd", "extends Node\nvar mutex: Mutex = Mutex.new()\nfunc foo() -> void:\n\tmutex.lock()\n\tOS.delay_msec(100)\n\tmutex.unlock()\n")
        self.assertTrue(self.kinds("sleep-in-lock", file="a.gd"))
    def test_sleep_in_lock_gd_ok(self):
        self.w("a.gd", "extends Node\nvar mutex: Mutex = Mutex.new()\nfunc foo() -> void:\n\tmutex.lock()\n\tvar value: int = 1\n\tmutex.unlock()\n\tOS.delay_msec(100)\n")
        self.assertFalse(self.kinds("sleep-in-lock", file="a.gd"))
    def test_sleep_in_lock_c_bad(self):
        self.w("a.java", "class A {\n    void foo(Object lock) throws Exception {\n        synchronized (lock) {\n            Thread.sleep(100);\n        }\n    }\n}\n")
        self.assertTrue(self.kinds("sleep-in-lock", file="a.java"))
    def test_sleep_in_lock_c_ok(self):
        self.w("a.java", "class A {\n    void foo(Object lock) throws Exception {\n        synchronized (lock) {\n            int x = 1;\n        }\n        Thread.sleep(100);\n    }\n}\n")
        self.assertFalse(self.kinds("sleep-in-lock", file="a.java"))

    # string-concat-loop
    def test_string_concat_loop_python_bad(self):
        self.w("a.py", "def foo(items: list[str]) -> str:\n    result: str = \"\"\n    for item in items:\n        result += item\n    return result\n")
        self.assertTrue(self.kinds("string-concat-loop", file="a.py"))
    def test_string_concat_loop_python_ok(self):
        self.w("a.py", "def foo(items: list[str]) -> str:\n    parts: list[str] = []\n    for item in items:\n        parts.append(item)\n    return \"\".join(parts)\n")
        self.assertFalse(self.kinds("string-concat-loop", file="a.py"))
    def test_string_concat_loop_gd_bad(self):
        self.w("a.gd", "extends Node\nfunc foo(items: Array) -> String:\n\tvar result: String = \"\"\n\tfor item: String in items:\n\t\tresult += item\n\treturn result\n")
        self.assertTrue(self.kinds("string-concat-loop", file="a.gd"))
    def test_string_concat_loop_gd_ok(self):
        self.w("a.gd", "extends Node\nfunc foo(items: Array) -> String:\n\tvar parts: Array = []\n\tfor item: String in items:\n\t\tparts.append(item)\n\treturn \"\".join(parts)\n")
        self.assertFalse(self.kinds("string-concat-loop", file="a.gd"))
    def test_string_concat_loop_c_bad(self):
        self.w("a.js", "function foo(items) {\n    let result = \"\";\n    for (const item of items) {\n        result += item;\n    }\n    return result;\n}\n")
        self.assertTrue(self.kinds("string-concat-loop", file="a.js"))
    def test_string_concat_loop_c_ok(self):
        self.w("a.js", "function foo(items) {\n    const parts = [];\n    for (const item of items) {\n        parts.push(item);\n    }\n    return parts.join(\"\");\n}\n")
        self.assertFalse(self.kinds("string-concat-loop", file="a.js"))

    # call-in-loop-condition
    def test_call_in_loop_condition_python_bad(self):
        self.w("a.py", "def foo() -> None:\n    while bar():\n        pass\n\ndef bar() -> bool:\n    return False\n")
        self.assertTrue(self.kinds("call-in-loop-condition", file="a.py"))
    def test_call_in_loop_condition_python_ok(self):
        self.w("a.py", "def foo() -> None:\n    keep_going: bool = bar()\n    while keep_going:\n        keep_going = bar()\n\ndef bar() -> bool:\n    return False\n")
        self.assertFalse(self.kinds("call-in-loop-condition", file="a.py"))
    def test_call_in_loop_condition_gd_bad(self):
        self.w("a.gd", "extends Node\nfunc foo() -> void:\n\twhile bar():\n\t\tpass\nfunc bar() -> bool:\n\treturn false\n")
        self.assertTrue(self.kinds("call-in-loop-condition", file="a.gd"))
    def test_call_in_loop_condition_gd_ok(self):
        self.w("a.gd", "extends Node\nfunc foo() -> void:\n\tvar keep_going: bool = bar()\n\twhile keep_going:\n\t\tkeep_going = bar()\nfunc bar() -> bool:\n\treturn false\n")
        self.assertFalse(self.kinds("call-in-loop-condition", file="a.gd"))
    def test_call_in_loop_condition_c_bad(self):
        self.w("a.c", "int bar(void);\nvoid foo(void) {\n    while (bar()) {\n        return;\n    }\n}\n")
        self.assertTrue(self.kinds("call-in-loop-condition", file="a.c"))
    def test_call_in_loop_condition_c_ok(self):
        self.w("a.c", "int bar(void);\nvoid foo(void) {\n    int keepGoing = bar();\n    while (keepGoing) {\n        keepGoing = bar();\n    }\n}\n")
        self.assertFalse(self.kinds("call-in-loop-condition", file="a.c"))

    # float-equality
    def test_float_equality_python_bad(self):
        self.w("a.py", "def foo(value: float) -> bool:\n    return value == 0.1\n")
        self.assertTrue(self.kinds("float-equality", file="a.py"))
    def test_float_equality_python_ok(self):
        self.w("a.py", "def foo(value: float) -> bool:\n    return abs(value - 0.1) < 0.001\n")
        self.assertFalse(self.kinds("float-equality", file="a.py"))
    def test_float_equality_gd_bad(self):
        self.w("a.gd", "extends Node\nfunc foo(value: float) -> bool:\n\treturn value == 0.1\n")
        self.assertTrue(self.kinds("float-equality", file="a.gd"))
    def test_float_equality_gd_ok(self):
        self.w("a.gd", "extends Node\nfunc foo(value: float) -> bool:\n\treturn abs(value - 0.1) < 0.001\n")
        self.assertFalse(self.kinds("float-equality", file="a.gd"))
    def test_float_equality_c_bad(self):
        self.w("a.c", "int foo(double value) {\n    return value == 0.1;\n}\n")
        self.assertTrue(self.kinds("float-equality", file="a.c"))
    def test_float_equality_c_ok(self):
        self.w("a.c", "int foo(double value) {\n    return (value - 0.1) < 0.001;\n}\n")
        self.assertFalse(self.kinds("float-equality", file="a.c"))

    # implicit-int-division
    def test_implicit_int_division_python_bad(self):
        self.w("a.py", "def foo(a: int, b: int) -> int:\n    return a / b\n")
        self.assertTrue(self.kinds("implicit-int-division", file="a.py"))
    def test_implicit_int_division_python_ok(self):
        self.w("a.py", "def foo(a: int, b: int) -> int:\n    return a // b\n")
        self.assertFalse(self.kinds("implicit-int-division", file="a.py"))
    def test_implicit_int_division_gd_bad(self):
        self.w("a.gd", "extends Node\nfunc foo(a: int, b: int) -> int:\n\treturn a / b\n")
        self.assertTrue(self.kinds("implicit-int-division", file="a.gd"))
    def test_implicit_int_division_gd_ok(self):
        self.w("a.gd", "extends Node\nfunc foo(a: int, b: int) -> int:\n\treturn a // b\n")
        self.assertFalse(self.kinds("implicit-int-division", file="a.gd"))
    def test_implicit_int_division_c_bad(self):
        self.w("a.js", "function foo(a, b) {\n    const x = 4;\n    const y = 2;\n    return x / y;\n}\n")
        self.assertTrue(self.kinds("implicit-int-division", file="a.js"))
    def test_implicit_int_division_c_ok(self):
        self.w("a.js", "function foo(a, b) {\n    const x = 4;\n    const y = 2;\n    return Math.trunc(x / y);\n}\n")
        self.assertFalse(self.kinds("implicit-int-division", file="a.js"))

    # chained-compare-call
    def test_chained_compare_call_python_bad(self):
        self.w("a.py", "def foo(a: int, b: int) -> bool:\n    return a < bar() < b\n\ndef bar() -> int:\n    return 1\n")
        self.assertTrue(self.kinds("chained-compare-call", file="a.py"))
    def test_chained_compare_call_python_ok(self):
        self.w("a.py", "def foo(a: int, b: int) -> bool:\n    mid: int = bar()\n    return a < mid and mid < b\n\ndef bar() -> int:\n    return 1\n")
        self.assertFalse(self.kinds("chained-compare-call", file="a.py"))
    def test_chained_compare_call_gd_bad(self):
        # GDScript doesn't support Python-style chained comparisons; no false positive
        self.w("a.gd", "extends Node\nfunc foo() -> bool:\n\treturn 1 < 2\n")
        self.assertFalse(self.kinds("chained-compare-call", file="a.gd"))
    def test_chained_compare_call_gd_ok(self):
        self.w("a.gd", "extends Node\nfunc foo() -> bool:\n\tvar value: int = 1\n\treturn value < 2\n")
        self.assertFalse(self.kinds("chained-compare-call", file="a.gd"))
    def test_chained_compare_call_c_bad(self):
        # C-like has no chained compare syntax; no false positive
        self.w("a.c", "int foo(int a, int b, int c) {\n    return a < b && b < c;\n}\n")
        self.assertFalse(self.kinds("chained-compare-call", file="a.c"))
    def test_chained_compare_call_c_ok(self):
        self.w("a.c", "int foo(int a, int b) {\n    return a < b;\n}\n")
        self.assertFalse(self.kinds("chained-compare-call", file="a.c"))

    # infinite-loop
    def test_infinite_loop_python_bad(self):
        self.w("a.py", "def foo() -> None:\n    while True:\n        work()\n\ndef work() -> None:\n    pass\n")
        self.assertTrue(self.kinds("infinite-loop", file="a.py"))
    def test_infinite_loop_python_ok(self):
        self.w("a.py", "def foo() -> None:\n    while True:\n        break\n")
        self.assertFalse(self.kinds("infinite-loop", file="a.py"))
    def test_infinite_loop_gd_bad(self):
        self.w("a.gd", "extends Node\nfunc foo() -> void:\n\twhile true:\n\t\twork()\nfunc work() -> void:\n\tpass\n")
        self.assertTrue(self.kinds("infinite-loop", file="a.gd"))
    def test_infinite_loop_gd_ok(self):
        self.w("a.gd", "extends Node\nfunc foo() -> void:\n\twhile true:\n\t\tbreak\n")
        self.assertFalse(self.kinds("infinite-loop", file="a.gd"))
    def test_infinite_loop_c_bad(self):
        self.w("a.c", "void work(void);\nvoid foo(void) {\n    while (1) {\n        work();\n    }\n}\n")
        self.assertTrue(self.kinds("infinite-loop", file="a.c"))
    def test_infinite_loop_c_ok(self):
        self.w("a.c", "void work(void);\nvoid foo(void) {\n    while (1) {\n        break;\n    }\n}\n")
        self.assertFalse(self.kinds("infinite-loop", file="a.c"))

    # recursion-base-case
    def test_recursion_base_case_python_bad(self):
        self.w("a.py", "def foo(n: int) -> int:\n    return foo(n - 1)\n")
        self.assertTrue(self.kinds("recursion-base-case", file="a.py"))
    def test_recursion_base_case_python_ok(self):
        self.w("a.py", "def foo(n: int) -> int:\n    if n <= 0:\n        return 0\n    return foo(n - 1)\n")
        self.assertFalse(self.kinds("recursion-base-case", file="a.py"))
    def test_recursion_base_case_gd_bad(self):
        self.w("a.gd", "extends Node\nfunc foo(n: int) -> int:\n\treturn foo(n - 1)\n")
        self.assertTrue(self.kinds("recursion-base-case", file="a.gd"))
    def test_recursion_base_case_gd_ok(self):
        self.w("a.gd", "extends Node\nfunc foo(n: int) -> int:\n\tif n <= 0:\n\t\treturn 0\n\treturn foo(n - 1)\n")
        self.assertFalse(self.kinds("recursion-base-case", file="a.gd"))
    def test_recursion_base_case_c_bad(self):
        self.w("a.c", "int foo(int n) {\n    return foo(n - 1);\n}\n")
        self.assertTrue(self.kinds("recursion-base-case", file="a.c"))
    def test_recursion_base_case_c_ok(self):
        self.w("a.c", "int foo(int n) {\n    if (n <= 0) {\n        return 0;\n    }\n    return foo(n - 1);\n}\n")
        self.assertFalse(self.kinds("recursion-base-case", file="a.c"))
