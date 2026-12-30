"""Small-model guardrails: rescued and repaired tool calls, precise argument errors, context-sized results, loops."""
import unittest

from glance import repair, tools

NAMES = {s["name"] for s in tools.SPECS}
SPEC = {s["name"]: s for s in tools.SPECS}


class RepairJson(unittest.TestCase):
    CASES = [
        ('{"path": "a.py"}', {"path": "a.py"}),
        ('```json\n{"path": "a.py"}\n```', {"path": "a.py"}),
        ("{'path': 'a.py'}", {"path": "a.py"}),
        ('{"path": "a.py",}', {"path": "a.py"}),
        ('{"replace_all": True, "x": None}', {"replace_all": True, "x": None}),
        ('"{\\"path\\": \\"a.py\\"}"', {"path": "a.py"}),          # double-encoded
        ('Sure! {"path": "a.py"} there', {"path": "a.py"}),
        ("", {}),
        ("not json at all", None),
    ]

    def test_cases(self):
        for raw, want in self.CASES:
            with self.subTest(raw=raw):
                self.assertEqual(repair.repair_json(raw), want)

    def test_apostrophes_in_double_quoted_json_survive(self):
        self.assertEqual(repair.repair_json('{"content": "it\'s fine",}'), {"content": "it's fine"})


class Rescue(unittest.TestCase):
    def test_forms_small_models_write(self):
        cases = [
            '```json\n{"name": "read_file", "arguments": {"path": "a.py"}}\n```',
            '<tool_call>{"name": "read", "arguments": {"path": "a.py"}}</tool_call>',
            'I will read it: {"tool": "read", "args": {"path": "a.py"}}',
            '{"type": "function", "function": {"name": "read", "arguments": "{\\"path\\": \\"a.py\\"}"}}',
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(repair.rescue_calls(text, NAMES), [{"name": "read", "args": {"path": "a.py"}}])

    def test_several_and_none(self):
        two = '<tool_call>{"name": "read", "arguments": {"path": "a"}}</tool_call><tool_call>{"name": "bash", "arguments": {"command": "ls"}}</tool_call>'
        self.assertEqual([c["name"] for c in repair.rescue_calls(two, NAMES)], ["read", "bash"])
        for text in ("All done, the tests pass.", '{"answer": 42}', '{"name": "teleport", "arguments": {}}', ""):
            self.assertEqual(repair.rescue_calls(text, NAMES), [], text)


class Normalise(unittest.TestCase):
    def test_names_args_and_types(self):
        call, notes = repair.normalise({"id": "c", "name": "Read_File", "args": {"file_path": "a.py", "offset": "10"}}, tools.SPECS)
        self.assertEqual(call, {"id": "c", "name": "read", "args": {"path": "a.py", "offset": 10}})
        self.assertEqual(len(notes), 2)
        call, _ = repair.normalise({"id": "c", "name": "str_replace", "args": {"path": "a", "old_str": "x", "new_str": "", "replace_all": "true"}}, tools.SPECS)
        self.assertEqual(call["name"], "edit")
        self.assertEqual(call["args"], {"path": "a", "old": "x", "new": "", "replace_all": True})
        call, notes = repair.normalise({"id": "c", "name": "bash", "args": {"_invalid_json": "{'command': 'ls',}"}}, tools.SPECS)
        self.assertEqual(call["args"], {"command": "ls"})
        self.assertIn("not valid JSON", notes[0])

    def test_clean_calls_are_left_alone(self):
        clean = {"id": "c", "name": "write", "args": {"path": "a", "content": ""}}
        self.assertEqual(repair.normalise(clean, tools.SPECS), (clean, []))
        unknown = {"id": "c", "name": "teleport", "args": {"x": 1}}
        self.assertEqual(repair.normalise(unknown, tools.SPECS)[0], unknown)

    def test_a_real_argument_is_never_overwritten(self):
        call, _ = repair.normalise({"id": "c", "name": "write", "args": {"path": "a", "file_path": "b", "content": "x"}}, tools.SPECS)
        self.assertEqual(call["args"]["path"], "a")


class Problems(unittest.TestCase):
    def test_precise_messages(self):
        msg = repair.problems("read", {"offset": 3}, SPEC["read"])
        self.assertIn("missing path", msg)
        self.assertIn("read(path*: str", msg)
        self.assertIn('"path": "src/main.py"', msg)
        self.assertIn("state must be one of", repair.problems("tasks", {"number": 1, "state": "finished"}, SPEC["tasks"]))
        self.assertIn("number must be a whole number", repair.problems("tasks", {"number": "one", "state": "done"}, SPEC["tasks"]))
        self.assertIsNone(repair.problems("write", {"path": "a", "content": ""}, SPEC["write"]))

    def test_through_the_tool_runner(self):
        text, err = tools.run(None, "read", {})
        self.assertTrue(err)
        self.assertIn("missing path", text)
        text, err = tools.run(None, "bash", {"_invalid_json": "{nope"})
        self.assertTrue(err)
        self.assertIn("bash(command*: str", text)
        text, err = tools.run(None, "raed", {})
        self.assertIn("Did you mean read?", text)


class Fit(unittest.TestCase):
    def test_cut_to_the_context(self):
        long = "a" * 5000 + "MIDDLE" + "z" * 5000
        out = repair.fit(long, context=8000)   # 15% of 8000 tokens = 4800 characters
        self.assertLess(len(out), 5200)
        self.assertTrue(out.startswith("aaa") and out.endswith("zzz"))
        self.assertIn("characters left out", out)
        self.assertEqual(repair.fit("short", 8000), "short")
        self.assertEqual(repair.fit(long, 1_000_000), long)   # big models: only the hard cap


class LoopGuard(unittest.TestCase):
    def test_third_identical_call(self):
        lp = repair.Loops()
        self.assertEqual([lp.see("read", {"path": "a"}, "x") for _ in range(4)], [False, False, True, True])
        self.assertFalse(lp.see("read", {"path": "a"}, "changed"))   # a different result is progress
        self.assertFalse(lp.see("read", {"path": "b"}, "changed"))


class Signature(unittest.TestCase):
    def test_compact(self):
        self.assertEqual(repair.signature(SPEC["read"]), "read(path*: str, offset: int, limit: int)")
        self.assertIn("state*: todo|doing|done", repair.signature(SPEC["tasks"]))


if __name__ == "__main__":
    unittest.main()
