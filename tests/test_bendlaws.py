"""Unit tests for glance.bendlaws."""

import os
import pathlib
import shutil
import tempfile
import unittest

from glance.bendlaws import (
    gate,
    laws_intact,
    law_names,
    signatures,
    contract_violations,
    law_changes,
    author_ok,
    proofs_ok,
    workspace,
    handoff,
    laws_intact,
    gate,
    author_grants,
    builder_grants,
    AUTHOR_CHECK,
    PROOF_CHECK,
)


class TestLawNames(unittest.TestCase):
    def test_basic(self):
        text = """law double_zero:
  {Api.double(0n) == 0n : Nat}

law double_add:
  for x: Nat
  {Api.double(x) == Nat.add(x, x) : Nat}"""
        self.assertEqual(law_names(text), ["double_zero", "double_add"])

    def test_no_laws(self):
        self.assertEqual(law_names(""), [])

    def test_indented_ignored(self):
        text = """  law bad_indent:
      something"""
        self.assertEqual(law_names(text), [])

    def test_trailing_space_after_law_name(self):
        self.assertEqual(law_names("law  a:\n  {x}\n"), ["a"])


class TestSignatures(unittest.TestCase):
    def test_basic(self):
        text = """import Base

def double(x: Nat) -> Nat:
  ?TODO

def succ(x: Nat) -> Nat:
  match x:
    case 0n:
      1n"""
        sigs = signatures(text)
        self.assertIn("double", sigs)
        self.assertIn("succ", sigs)

    def test_top_level_only(self):
        text = """  def indented(x: Nat) -> Nat:
      ?TODO"""
        self.assertEqual(signatures(text), {})


class TestContractViolations(unittest.TestCase):
    def test_missing_def(self):
        contract = """def double(x: Nat) -> Nat:
  ?TODO"""
        real = """def triple(x: Nat) -> Nat:
  ?TODO"""
        violations = contract_violations(contract, real)
        self.assertIn("missing def 'double' in real", violations)

    def test_header_differs(self):
        contract = """def double(x: Nat) -> Nat:
  ?TODO"""
        real = """def double(
  x: Bool
) -> Bool:
  ?TODO"""  # also split over lines: the first lines of both headers are equal
        violations = contract_violations(contract, real)
        # Check that the violation message contains the expected text
        self.assertTrue(
            any("header for 'double' differs" in v for v in violations),
            f"Expected 'header for \\x27double\\x27 differs' in {violations}",
        )

    def test_extra_in_real_ok(self):
        contract = """def triple(x: Nat) -> Nat:
  ?TODO"""
        real = """def triple(x: Nat) -> Nat:
  ?TODO
def double(x: Nat) -> Nat:
  ?TODO"""
        violations = contract_violations(contract, real)
        self.assertEqual(violations, [])

    def test_no_violations(self):
        contract = """def double(x: Nat) -> Nat:
  ?TODO"""
        real = """def double(x: Nat) -> Nat:
  ?TODO"""
        self.assertEqual(contract_violations(contract, real), [])

    def test_multiline_contract_with_different_types(self):
        contract = """def double(
  x: Nat
) -> Nat:
  ?TODO"""
        real = """def double(
  x: Bool
) -> Bool:
  ?TODO"""  # also split over lines: the first lines of both headers are equal
        violations = contract_violations(contract, real)
        self.assertTrue(
            any(v for v in violations), f"Expected violations, got {violations!r}"
        )

    def test_multiline_contract_same_on_one_line(self):
        contract = """def double(
  x: Nat
) -> Nat:
  ?TODO"""
        real = """def double(x: Nat) -> Nat:
  ?TODO"""
        self.assertEqual(contract_violations(contract, real), [])


class TestLawChanges(unittest.TestCase):
    def test_added_removed(self):
        old = """law double_zero:
  {Api.double(0n) == 0n : Nat}

law double_add:
  for x: Nat
  {Api.double(x) == Nat.add(x, x) : Nat}"""
        new = """law double_zero:
  {Api.double(0n) == 0n : Nat}

law double_add:
  for x: Nat
  {Api.double(x) == 2 * Api.double(x) : Nat}

law triple_zero:
  {Api.double(0n) + Api.double(0n) == 0n : Nat}"""
        changes = law_changes(old, new)
        self.assertIn(
            "triple_zero",
            changes["added"][0],
            f"Expected 'triple_zero' in added[0]={changes['added'][0]!r}",
        )
        self.assertEqual(len(changes["removed"]), 0)
        self.assertIn(
            "double_add",
            changes["changed"][0],
            f"Expected 'double_add' in changed[0]={changes['changed'][0]!r}",
        )

    def test_removed(self):
        old = """law double_zero:
  {Api.double(0n) == 0n : Nat}

law double_add:
  for x: Nat
  {Api.double(x) == Nat.add(x, x) : Nat}"""
        new = """law double_zero:
  {Api.double(0n) == 0n : Nat}"""
        changes = law_changes(old, new)
        self.assertEqual(len(changes["added"]), 0)
        self.assertIn(
            "double_add",
            changes["removed"][0],
            f"Expected 'double_add' in removed[0]={changes['removed'][0]!r}",
        )

    def test_no_change(self):
        text = """law double_zero:
  {Api.double(0n) == 0n : Nat}"""
        self.assertEqual(
            law_changes(text, text), {"added": [], "removed": [], "changed": []}
        )


class TestAuthorOkProofsOk(unittest.TestCase):
    def test_author_ok_with_todos(self):
        # Law author: exit 1 with "Error: 3 TODOs found" and no Location = success
        output = "SOME PROOFS FAIL\nError: 3 TODOs found.\nThe code is incomplete..."
        self.assertTrue(author_ok(output, 1))

    def test_author_ok_exit_0(self):
        self.assertTrue(author_ok("", 0))

    def test_author_ok_with_location_fails(self):
        output = "Error: 3 TODOs found.\nLocation: some/file.bend:42"
        self.assertFalse(author_ok(output, 1))

    def test_proofs_ok_all_check(self):
        self.assertTrue(proofs_ok("ALL PROOFS CHECK\n", 0))

    def test_proofs_ok_not_all_check(self):
        self.assertFalse(proofs_ok("SOME PROOFS FAIL\n", 0))

    def test_proofs_ok_nonzero(self):
        self.assertFalse(proofs_ok("ALL PROOFS CHECK\n", 1))


class TestWorkspace(unittest.TestCase):
    def test_valid_id(self):
        old_state = os.environ.get("GLANCE_STATE")
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                os.environ["GLANCE_STATE"] = tmpdir
                ws = workspace("test-task-123")
                self.assertIsInstance(ws, pathlib.Path)
                self.assertTrue(ws.exists())
                self.assertIn("laws", str(ws))
                self.assertIn("test-task-123", str(ws))
        finally:
            if old_state:
                os.environ["GLANCE_STATE"] = old_state
            else:
                del os.environ["GLANCE_STATE"]

    def test_invalid_id(self):
        with self.assertRaises(ValueError):
            workspace("bad id with spaces")
        with self.assertRaises(ValueError):
            workspace("a" * 65)  # too long


class TestHandoff(unittest.TestCase):
    def test_handoff_basic(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = pathlib.Path(tmpdir) / "ws"
            ws.mkdir()
            (ws / "api.bend").write_text(
                "import Base\ndef double(x: Nat) -> Nat: ?TODO"
            )
            (ws / "LAWS.bend").write_text(
                "import Base\nimport ./api.bend as Api\nlaw double_zero: {Api.double(0n) == 0n : Nat}"
            )

            project_root = pathlib.Path(tmpdir) / "project"
            project_root.mkdir()

            written = handoff(ws, project_root)
            self.assertIn("api.bend", [p.name for p in written])
            self.assertIn("LAWS.bend", [p.name for p in written])
            self.assertTrue((project_root / "api.bend").exists())
            self.assertTrue((project_root / "LAWS.bend").exists())

    def test_handoff_missing_api(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = pathlib.Path(tmpdir) / "ws"
            ws.mkdir()
            # No api.bend
            (ws / "LAWS.bend").write_text("import Base\nlaw x: {==}")

            project_root = pathlib.Path(tmpdir) / "project"
            project_root.mkdir()

            with self.assertRaises(ValueError) as ctx:
                handoff(ws, project_root)
            self.assertIn("Missing api.bend", str(ctx.exception))

    def test_handoff_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = pathlib.Path(tmpdir) / "ws"
            ws.mkdir()
            (ws / "api.bend").symlink_to("/tmp/nonexistent")
            (ws / "LAWS.bend").write_text("import Base\nlaw x: {==}")

            project_root = pathlib.Path(tmpdir) / "project"
            project_root.mkdir()

            with self.assertRaises(ValueError) as ctx:
                handoff(ws, project_root)
            self.assertIn("is a symlink", str(ctx.exception))

    def test_handoff_weakened_laws_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = pathlib.Path(tmpdir) / "ws"
            ws.mkdir()
            (ws / "api.bend").write_text(
                "import Base\ndef double(x: Nat) -> Nat: ?TODO"
            )
            (ws / "LAWS.bend").write_text(
                "import Base\nimport ./api.bend as Api\nlaw double_zero: {Api.double(0n) == 0n : Nat}"
            )

            project_root = pathlib.Path(tmpdir) / "project"
            project_root.mkdir()

            # First handoff sets the baseline
            written = handoff(ws, project_root)

            # Now modify LAWS.bend in project to weaken a law
            laws_dest = project_root / "LAWS.bend"
            # Change the law to make it different (weaken it)
            weakened = "import Base\nimport ./api.bend as Api\nlaw double_zero: {Api.double(1n) == 0n : Nat}"
            laws_dest.write_text(weakened)

            # Second handoff should reject weakened laws
            with self.assertRaises(ValueError) as ctx:
                handoff(ws, project_root)
            self.assertIn("different laws", str(ctx.exception).lower() or "")

    def test_handoff_adding_laws_allowed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = pathlib.Path(tmpdir) / "ws"
            ws.mkdir()
            (ws / "api.bend").write_text(
                "import Base\ndef double(x: Nat) -> Nat: ?TODO"
            )
            (ws / "LAWS.bend").write_text(
                "import Base\nimport ./api.bend as Api\nlaw double_zero: {Api.double(0n) == 0n : Nat}"
            )

            project_root = pathlib.Path(tmpdir) / "project"
            project_root.mkdir()

            # First handoff
            written = handoff(ws, project_root)

            # Now add a new law to the workspace
            new_laws = (
                ws / "LAWS.bend"
            ).read_text() + "\nlaw triple_zero: {Api.double(0n) == 0n : Nat}"
            (ws / "LAWS.bend").write_text(new_laws)

            # The builder has filled api.bend meanwhile: a later round must keep it
            (project_root / "api.bend").write_text(
                "import Base\ndef double(x: Nat) -> Nat: x"
            )

            # Adding laws should be allowed
            written2 = handoff(ws, project_root)
            self.assertEqual(written2, [project_root / "LAWS.bend"])
            self.assertIn("triple_zero", (project_root / "LAWS.bend").read_text())
            self.assertEqual(
                (project_root / "api.bend").read_text(),
                "import Base\ndef double(x: Nat) -> Nat: x",
            )

    def test_handoff_refuses_symlink_in_project(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = pathlib.Path(tmpdir) / "ws"
            ws.mkdir()
            (ws / "api.bend").write_text("def double(x: Nat) -> Nat: ?TODO")
            (ws / "LAWS.bend").write_text("law z: {0n == 0n : Nat}")
            project_root = pathlib.Path(tmpdir) / "project"
            project_root.mkdir()
            outside = pathlib.Path(tmpdir) / "outside.txt"
            outside.write_text("keep")
            (project_root / "LAWS.bend").symlink_to(outside)
            with self.assertRaises(ValueError):
                handoff(ws, project_root)
            self.assertEqual(outside.read_text(), "keep")


class TestParserEdges(unittest.TestCase):
    def test_return_type_with_spaces_is_still_a_contract_def(self):
        contract = (
            "def merge(xs: List<Nat, A>, ys: List<Nat, A>) -> List<Nat, A>:\n  ?TODO\n"
        )
        real = "def merge(xs: List<Nat, A>) -> List<Nat, A>:\n  xs\n"
        self.assertEqual(list(signatures(contract)), ["merge"])
        self.assertEqual(len(contract_violations(contract, real)), 1)

    def test_comments_in_headers_do_not_count(self):
        contract = "def f(a: Nat) -> Nat:\n  ?TODO\n\ndef g(b: Nat) -> Nat:\n  ?TODO\n"
        real = ("def f(a: Nat) -> Nat: # note (see g\n  a\n\n"
                "def g(  # the input (\n  b: Nat) -> Nat:\n  b\n")
        self.assertEqual(contract_violations(contract, real), [])
        self.assertEqual(len(contract_violations(contract, real.replace("b: Nat)", "b: Bool)"))), 1)

    def test_unclosed_header_fails_closed(self):
        contract = "def f(a: Nat) -> Nat:\n  ?TODO\ndef g(b: Nat) -> Nat:\n  ?TODO\n"
        real = "def f(a: Nat -> Nat:\n  a\ndef g(b: Nat) -> Nat:\n  b\n"
        self.assertIn("missing def 'g' in real", contract_violations(contract, real))

    def test_blank_line_inside_a_law_is_part_of_it(self):
        old = "law a:\n  for x: Nat\n\n  {x == x : Nat}\n"
        new = "law a:\n  for x: Nat\n\n  {True == True : Bool}\n"
        self.assertEqual(len(law_changes(old, new)["changed"]), 1)


FIX = pathlib.Path(__file__).resolve().parent.parent / "fixtures" / "bend"


class TestGate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = pathlib.Path(self.tmp.name) / "ws"
        self.project = pathlib.Path(self.tmp.name) / "project"
        shutil.copytree(FIX / "author", self.ws)
        shutil.copytree(FIX / "build", self.project)

    def tearDown(self):
        self.tmp.cleanup()

    def test_intact_project_passes(self):
        self.assertEqual(laws_intact(self.ws, self.project), [])
        self.assertEqual(gate(self.ws, self.project, "ALL PROOFS CHECK\n", 0), [])

    def test_failing_proofs_block(self):
        self.assertIn(
            "proofs do not check", gate(self.ws, self.project, "SOME PROOFS FAIL\n", 1)
        )

    def test_laws_import_swapped_for_a_fake(self):
        laws = self.project / "LAWS.bend"
        laws.write_text(
            laws.read_text().replace(
                "import ./api.bend as Api", "import ./fake.bend as Api"
            )
        )
        self.assertEqual(len(laws_intact(self.ws, self.project)), 1)
        self.assertTrue(gate(self.ws, self.project, "ALL PROOFS CHECK\n", 0))

    def test_laws_missing_or_symlinked(self):
        laws = self.project / "LAWS.bend"
        laws.unlink()
        self.assertEqual(len(laws_intact(self.ws, self.project)), 1)
        laws.symlink_to(self.ws / "LAWS.bend")  # same bytes behind it, still refused
        self.assertEqual(len(laws_intact(self.ws, self.project)), 1)

    def test_changed_contract_blocks(self):
        api = self.project / "api.bend"
        api.write_text(
            api.read_text().replace(
                "def double(x: Nat) -> Nat:", "def double(x: Nat) -> Bool:"
            )
        )
        self.assertTrue(gate(self.ws, self.project, "ALL PROOFS CHECK\n", 0))
        api.unlink()
        self.assertIn(
            "api.bend missing in the project",
            gate(self.ws, self.project, "ALL PROOFS CHECK\n", 0),
        )

    def test_law_name_spacing(self):
        self.assertEqual(law_names("law  a :\n  {x}\n"), ["a"])


class TestGrants(unittest.TestCase):
    def test_author_grants(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = pathlib.Path(tmpdir) / "ws"
            ws.mkdir()
            grants = author_grants(ws)
            self.assertEqual(grants, [{"path": str(ws), "mode": "rw"}])

    def test_builder_grants(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pr = pathlib.Path(tmpdir) / "project"
            pr.mkdir()
            grants = builder_grants(pr)
            self.assertEqual(
                grants,
                [
                    {"path": str(pr), "mode": "rw"},
                    {"path": str(pr / "LAWS.bend"), "mode": "ro"},
                ],
            )


class TestIntegration(unittest.TestCase):
    """Integration tests that require the `bend` CLI."""

    @unittest.skipUnless(shutil.which("bend"), "bend CLI not found")
    def test_author_ok_fixtures(self):
        """AUTHOR_CHECK in fixtures/bend/author → author_ok True."""
        import subprocess

        os.environ["BEND_NO_TELEMETRY"] = "1"
        result = subprocess.run(
            ["bend", "fixtures/bend/author/LAWS.bend", "--check-only"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.assertTrue(author_ok(result.stdout, result.returncode))

    @unittest.skipUnless(shutil.which("bend"), "bend CLI not found")
    def test_author_bad_fails(self):
        """AUTHOR_CHECK in fixtures/bend/author-bad → author_ok False."""
        import subprocess

        os.environ["BEND_NO_TELEMETRY"] = "1"
        result = subprocess.run(
            ["bend", "fixtures/bend/author-bad/LAWS.bend", "--check-only"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.assertFalse(author_ok(result.stdout, result.returncode))
        self.assertIn(
            "Location:", result.stdout
        )  # a real type error, not just empty output

    @unittest.skipUnless(shutil.which("bend"), "bend CLI not found")
    def test_proofs_ok_build(self):
        """PROOF_CHECK in a temp copy of fixtures/bend/build → proofs_ok True."""
        import subprocess

        os.environ["BEND_NO_TELEMETRY"] = "1"
        src_dir = pathlib.Path("fixtures/bend/build")
        dst_dir = pathlib.Path(tempfile.mkdtemp()) / "build"
        shutil.copytree(src_dir, dst_dir)

        result = subprocess.run(
            ["bend", str(dst_dir / "PROOF.bend"), "--check-only"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.assertTrue(proofs_ok(result.stdout, result.returncode))

    @unittest.skipUnless(shutil.which("bend"), "bend CLI not found")
    def test_proofs_ok_replaced_fails(self):
        """PROOF_CHECK after replacing '2n+double(p)' with '3n+double(p)' → proofs_ok False."""
        import subprocess

        os.environ["BEND_NO_TELEMETRY"] = "1"
        src_dir = pathlib.Path("fixtures/bend/build")
        dst_dir = pathlib.Path(tempfile.mkdtemp()) / "build"
        shutil.copytree(src_dir, dst_dir)

        # Replace api.bend to make a law unproven
        api_path = dst_dir / "api.bend"
        original = api_path.read_text()
        modified = original.replace("2n+double(p)", "3n+double(p)")
        api_path.write_text(modified)

        result = subprocess.run(
            ["bend", str(dst_dir / "PROOF.bend"), "--check-only"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.assertFalse(proofs_ok(result.stdout, result.returncode))
        self.assertIn(
            "expected : {3n+Api.double(p)", result.stdout
        )  # rejected for the bug itself


if __name__ == "__main__":
    unittest.main()
