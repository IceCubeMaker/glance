"""Bend 2 laws support for glance.

Law author agents write api.bend (function signatures with ?TODO bodies)
and LAWS.bend (imports ./api.bend, states laws) in their own workspace.
glance then copies both into the project; a different builder agent fills
api.bend bodies and writes PROOF.bend.  Laws flow to code only, never back.

The bend CLI (v2.0.41) behaviours used:
  • bend FILE --check-only   → checks without running
  • Law author exit 1 with "SOME PROOFS FAIL\nError: 3 TODOs found.\nThe code is incomplete..."
    when laws are well-typed but open (success for author).
  • Ill-typed law → exit 1 with "Error:\n- expected : ...\nLocation: ..." (failure).
  • Builder: bend PROOF.bend --check-only exits 0 and prints "ALL PROOFS CHECK".
  • Open proofs print "Error: 1 TODO found." with exit 1.
"""

import pathlib
import re
import shutil

from . import events


def law_names(text: str) -> list[str]:
    """Return list of names from lines `law NAME:` (top level, no indent).

    The name is the word after "law ", with trailing colon stripped."""
    names = []
    for line in text.splitlines():
        stripped = line.lstrip()
        # Only top-level (no leading whitespace)
        if line == stripped and stripped.startswith("law "):
            name = stripped[4:].rstrip(":").strip()
            names.append(name)
    return names


def signatures(text: str) -> dict[str, str]:
    """Return dict name -> header line (normalised) for top-level def NAME(...)...: lines,
    even when the header spans several lines."""
    lines = text.splitlines()
    result = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        m = re.match(r"def\s+([A-Za-z_][\w.]*)\s*\(", line)  # top-level only: no indent
        if m:
            name = m.group(1)
            joined, depth = "", 0
            while i < len(lines):   # the header ends at the ":" that closes all brackets
                code = lines[i].split("#", 1)[0]   # a comment never counts towards the header
                joined += "\n" + code
                depth += sum({"(": 1, ")": -1, "[": 1, "]": -1, "{": 1, "}": -1}.get(ch, 0) for ch in code)
                i += 1
                if depth <= 0 and joined.rstrip().endswith(":"):
                    break
            header = re.sub(r"\s+", " ", joined.strip())
            result[name] = re.sub(r"\s*([()\[\]{},])\s*", r"\1", header)   # layout never counts as a change
        else:
            i += 1
    return result


def contract_violations(contract_text: str, real_text: str) -> list[str]:
    """Return human-readable strings for each contract def missing from real,
    or whose header line differs.  Extra defs in real are fine."""
    contract_sigs = signatures(contract_text)
    real_sigs = signatures(real_text)

    violations = []
    for name, header in contract_sigs.items():
        if name not in real_sigs:
            violations.append(f"missing def '{name}' in real")
        elif real_sigs[name] != header:
            violations.append(
                f"header for '{name}' differs: "
                f"contract={header!r}, real={real_sigs[name]!r}"
            )
    return violations


def law_changes(old_text: str, new_text: str) -> dict[str, list[str]]:
    """Compare each law's full text block (from `law NAME:` up to next top-level line).

    Return dict(added=[...], removed=[...], changed=[...]) where each entry
    is a list of law description strings (the full block text)."""
    old_blocks = _split_laws(old_text)
    new_blocks = _split_laws(new_text)

    old_by_name = {name: block for name, block in old_blocks}
    new_by_name = {name: block for name, block in new_blocks}

    added = []
    removed = []
    changed = []

    # Laws in new but not in old → added
    for name in new_by_name:
        if name not in old_by_name:
            added.append(new_by_name[name])
        elif new_by_name[name] != old_by_name[name]:
            changed.append(new_by_name[name])

    # Laws in old but not in new → removed
    for name in old_by_name:
        if name not in new_by_name:
            removed.append(old_by_name[name])

    return {"added": added, "removed": removed, "changed": changed}


def _split_laws(text: str) -> list[tuple[str, str]]:
    """Split text into (name, block) tuples where block starts at `law NAME:`
    (top-level, no indent) and ends just before the next top-level line.

    A top-level line is one where line == lstrip().  Law blocks do not include
    the next top-level line; it becomes the start of the next block."""
    blocks = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.lstrip()
        if stripped.startswith("law ") and line == stripped:
            name = stripped[4:].rstrip(":").strip()
            block_lines = [line]
            i += 1
            # Collect lines until we hit the next top-level line.
            # Top-level means line == lstrip().  When we hit one, we stop
            # (the law block does NOT include it; it starts the next block).
            while i < len(lines):
                next_line = lines[i]
                next_stripped = next_line.lstrip()
                if next_stripped and next_line == next_stripped:
                    # Next line is top-level.  Do not include it in this block.
                    break
                block_lines.append(next_line)
                i += 1
            block = "\n".join(block_lines).rstrip()
            blocks.append((name, block))
        else:
            i += 1
    return blocks


def author_ok(output: str, code: int) -> bool:
    # output = stdout and stderr together: bend reports on stderr
    """True if code == 0, or bend only reports open TODOs (no 'Location:' of a real error)."""
    if code == 0:
        return True
    if re.search(r"Error: \d+ TODOs? found", output) and "Location:" not in output:
        return True
    return False


def proofs_ok(output: str, code: int) -> bool:
    """True if code == 0 and 'ALL PROOFS CHECK' in output."""
    return code == 0 and "ALL PROOFS CHECK" in output


def laws_intact(ws: pathlib.Path, project_root: pathlib.Path) -> list[str]:
    """Return [] if project_root/"LAWS.bend" has exactly the same bytes as
    ws/"LAWS.bend"; otherwise a one-item list saying so
    (also when the project file is missing or is a symlink)."""
    ws_laws = ws / "LAWS.bend"
    project_laws = project_root / "LAWS.bend"
    try:
        ws_bytes = ws_laws.read_bytes()
    except FileNotFoundError:
        return ["LAWS.bend in the project differs from the law author's copy"]
    if project_laws.is_symlink():
        return ["LAWS.bend in the project differs from the law author's copy"]
    if not project_laws.exists():
        return ["LAWS.bend in the project differs from the law author's copy"]
    try:
        project_bytes = project_laws.read_bytes()
    except (FileNotFoundError, OSError):
        return ["LAWS.bend in the project differs from the law author's copy"]
    if ws_bytes == project_bytes:
        return []
    return ["LAWS.bend in the project differs from the law author's copy"]


def gate(
    ws: pathlib.Path, project_root: pathlib.Path, output: str, code: int
) -> list[str]:
    """Return all problems (empty list = task may finish):
    - "proofs do not check" if not proofs_ok(output, code)
    - everything from laws_intact(ws, project_root)
    - everything from contract_violations((ws/"api.bend").read_text(),
      (project_root/"api.bend").read_text()),
      or "api.bend missing in the project" if that file does not exist."""
    problems = []
    if not proofs_ok(output, code):
        problems.append("proofs do not check")
    problems.extend(laws_intact(ws, project_root))
    api_path = project_root / "api.bend"
    if not api_path.exists():
        problems.append("api.bend missing in the project")
    else:
        problems.extend(
            contract_violations((ws / "api.bend").read_text(), api_path.read_text())
        )
    return problems


def workspace(task_id: str) -> pathlib.Path:
    """Return path under events.state_dir()/'laws'/task_id, created.

    Refuse task ids not matching ^[A-Za-z0-9_-]{1,64}$ (ValueError)."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", task_id):
        raise ValueError(f"Invalid task_id: {task_id!r}")
    ws = events.state_dir() / "laws" / task_id
    ws.mkdir(parents=True, exist_ok=True)
    return ws


def handoff(ws: pathlib.Path, project_root: pathlib.Path) -> list[pathlib.Path]:
    """Copy ws/api.bend and ws/LAWS.bend into project_root.

    ValueError if either is missing or is a symlink, or if
    project_root/LAWS.bend already exists with different laws
    (law_changes non-empty removed/changed) — adding laws is allowed.

    api.bend is written only when the project has none: on a later law round the builder's real
    api.bend stays, and contract_violations() reports the new contract defs it still lacks.
    Returns list of written paths."""
    # Validate ws files: check symlinks FIRST, then existence
    for fname in ("api.bend", "LAWS.bend"):
        fpath = ws / fname
        if fpath.is_symlink():
            raise ValueError(f"{fname} is a symlink")
        if not fpath.exists():
            raise ValueError(f"Missing {fname} in workspace")

    # Validate project_root LAWS.bend
    laws_dest = project_root / "LAWS.bend"
    if laws_dest.exists():
        existing_text = laws_dest.read_text()
        new_text = (ws / "LAWS.bend").read_text()
        # Check law_changes for removed/changed
        changes = law_changes(existing_text, new_text)
        if changes["removed"] or changes["changed"]:
            raise ValueError(
                f"project_root/LAWS.bend has different laws (removed/changed): "
                f"{changes}"
            )

    # Copy files (a symlink planted in the project would redirect glance's own, unsandboxed write)
    written = []
    for fname in ("api.bend", "LAWS.bend"):
        src = ws / fname
        dst = project_root / fname
        if dst.is_symlink():
            raise ValueError(f"project {fname} is a symlink")
        if fname == "api.bend" and dst.exists():
            continue
        shutil.copyfile(str(src), str(dst))
        written.append(dst)

    return written


def author_grants(ws: pathlib.Path) -> list[dict]:
    """Return [{"path": str(ws), "mode": "rw"}]."""
    return [{"path": str(ws), "mode": "rw"}]


def builder_grants(project_root: pathlib.Path) -> list[dict]:
    """Return [{"path": str(project_root), "mode": "rw"},
    {"path": str(project_root/"LAWS.bend"), "mode": "ro"}]."""
    return [
        {"path": str(project_root), "mode": "rw"},
        {"path": str(project_root / "LAWS.bend"), "mode": "ro"},
    ]


AUTHOR_CHECK = "bend LAWS.bend --check-only"
PROOF_CHECK = "bend PROOF.bend --check-only"
