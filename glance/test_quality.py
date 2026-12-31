"""Static test-quality guardrails (deterministic, no LLM judgment).

This complements mutation testing: it catches obviously hollow tests/smells.
Surviving mutants should still be fed back as structured errors by the harness.
"""
from __future__ import annotations

import ast
import pathlib
import re
from typing import Any


def _problems() -> list[dict[str, Any]]:
    return []


def _add(problems: list[dict[str, Any]], file: str, line: int, kind: str, name: str, what: str) -> None:
    problems.append({"file": file, "line": line, "kind": kind, "name": name, "what": what, "tool": "test-quality"})


def analyze_python_test(path: str | pathlib.Path, source: str | None = None) -> list[dict[str, Any]]:
    p = pathlib.Path(path)
    rel = str(p)
    text = source if source is not None else p.read_text(errors="ignore")
    problems: list[dict[str, Any]] = []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return problems

    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test"):
            asserts = [n for n in ast.walk(node) if isinstance(n, ast.Assert)]
            if not asserts:
                # allow tests that call helper/assert methods or pytest.raises context
                has_call_assert = any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr.startswith("assert") for n in ast.walk(node))
                has_raise = any(isinstance(n, ast.With) for n in ast.walk(node))
                if not has_call_assert and not has_raise:
                    _add(problems, rel, node.lineno, "test-no-assertion", node.name, "test has no assertion; verify a concrete outcome")
            for a in asserts:
                test = a.test
                if isinstance(test, ast.Constant) and test.value is True:
                    _add(problems, rel, a.lineno, "test-weak-assertion", node.name, "assert True is hollow")
                if isinstance(test, ast.Compare) and isinstance(test.left, ast.Constant) and len(test.comparators) == 1 and isinstance(test.comparators[0], ast.Constant):
                    _add(problems, rel, a.lineno, "test-weak-assertion", node.name, "assertion compares constants only")
            for n in ast.walk(node):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "assertIsNotNone":
                    _add(problems, rel, n.lineno, "test-weak-assertion", node.name, "assertIsNotNone checks presence only; assert the expected value/shape")
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "sleep":
                    _add(problems, rel, n.lineno, "test-flaky-sleep", node.name, "sleep in test can make it flaky/slow; poll or fake time")

    return problems


def analyze_js_test_text(path: str, text: str) -> list[dict[str, Any]]:
    problems: list[dict[str, Any]] = []
    for i, line in enumerate(text.splitlines(), 1):
        if re.search(r'\bexpect\s*\(\s*true\s*\)\s*\.toBe\s*\(\s*true\s*\)', line):
            _add(problems, path, i, "test-weak-assertion", "expect", "tautological assertion")
        if re.search(r'\bsetTimeout\s*\(|\bsleep\s*\(', line) and re.search(r'\b(it|test)\b', text):
            pass
    return problems


def surviving_mutant_feedback(mutant: dict[str, Any]) -> dict[str, Any]:
    """Structured feedback object for a surviving mutant (execution-feedback loop)."""
    return {
        "kind": "surviving-mutant",
        "file": mutant.get("file", ""),
        "line": mutant.get("line"),
        "mutator": mutant.get("mutator", ""),
        "message": mutant.get("message", "mutant survived; add a test that fails for this change"),
        "hint": mutant.get("hint", "Write a test that asserts the specific behavior this mutation breaks."),
    }
