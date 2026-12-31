"""Config governance: hash-pinned files and tiered path permissions.

Deterministic, executable checks (no LLM judgment).
"""
from __future__ import annotations

import hashlib
import json
import pathlib
from typing import Any


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | pathlib.Path) -> str:
    p = pathlib.Path(path)
    return sha256_bytes(p.read_bytes())


def build_lock(files: list[str | pathlib.Path], root: str | pathlib.Path | None = None) -> dict[str, Any]:
    rootp = pathlib.Path(root) if root else None
    entries = []
    for f in files:
        p = pathlib.Path(f)
        name = str(p.relative_to(rootp)) if rootp else str(p)
        entries.append({"path": name, "sha256": sha256_file(p)})
    return {"version": 1, "files": entries}


def verify_lock(lock: dict[str, Any], root: str | pathlib.Path | None = None) -> list[dict[str, str]]:
    rootp = pathlib.Path(root) if root else pathlib.Path(".")
    problems = []
    for item in lock.get("files", []):
        name = item.get("path", "")
        want = item.get("sha256", "")
        p = rootp / name
        if not p.exists():
            problems.append({"kind": "missing", "path": name, "what": "pinned file is missing"})
            continue
        got = sha256_file(p)
        if got != want:
            problems.append({"kind": "changed", "path": name, "what": "pinned file hash changed", "expected": want, "got": got})
    return problems


# Tiered permissions: simple glob-free prefix rules for deterministic enforcement.
# Example rules: {"allow": ["src/**"], "deny": ["tests/**", ".harness/**"]}

def _match(rule: str, rel: str) -> bool:
    r = rule.replace("\\", "/").rstrip("/")
    p = rel.replace("\\", "/")
    if r.endswith("/**"):
        base = r[:-3]
        return p == base or p.startswith(base + "/")
    if r.endswith("/*"):
        base = r[:-2]
        return pathlib.PurePosixPath(p).parent.as_posix() == base
    return p == r


def check_permission(rel_path: str, rules: dict[str, Any]) -> tuple[bool, str]:
    """Return (allowed, reason). Deny wins."""
    rel = rel_path.replace("\\", "/")
    for rule in rules.get("deny", []) or []:
        if _match(rule, rel):
            return False, f"denied by rule {rule!r}"
    allow = rules.get("allow", []) or []
    if not allow:
        return True, "no allow rules"
    for rule in allow:
        if _match(rule, rel):
            return True, f"allowed by rule {rule!r}"
    return False, "not in allow rules"


def check_import_layers(imports: list[dict[str, str]], rules: list[dict[str, str]]) -> list[dict[str, str]]:
    """Check imports against layer rules.

    imports: [{"file": "src/a.py", "imports": "src.b"}]
    rules: [{"from": "src/ui/**", "deny_import": "src/db/**", "what": "ui may not import db"}]
    """
    problems = []
    for item in imports:
        src = (item.get("file") or "").replace("\\", "/")
        target = (item.get("imports") or "").replace("\\", "/")
        for rule in rules:
            if _match(rule.get("from", ""), src) and _match(rule.get("deny_import", ""), target):
                problems.append({"kind": "layer-violation", "file": src, "imports": target, "what": rule.get("what", "forbidden import")})
    return problems
