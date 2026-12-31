"""Mutation-testing gate for the harness.

Deterministic: runs a mutation tool, parses surviving mutants, returns structured
feedback. Surviving mutants are fed back like compiler errors.

Supports:
- project config: {"mutation": {"command": "...", "min_score": 0.8, "format": "mutmut|json|lines"}}
- auto-detect mutmut for Python projects when mutmut is installed.
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
from typing import Any

from glance import test_quality


def _run(cmd, cwd, timeout=600):
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return (p.stdout or "") + (("\n" + p.stderr) if p.stderr else ""), p.returncode
    except subprocess.TimeoutExpired as e:
        out = ((e.stdout or "") + "\n" + (e.stderr or "")).strip()
        return out + f"\n[mutation] timed out after {timeout}s", 124
    except Exception as e:
        return f"[mutation] {e}", 1


def _which(name):
    return shutil.which(name)


def _parse_mutmut_results(text: str) -> list[dict[str, Any]]:
    """Parse mutmut results output (v2/v3-ish). Returns surviving mutants."""
    surviving = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # format: <path>:<line>: survived / <mutant name>
        m = re.match(r'^(.+?\.py):(\d+):\s*(.+)$', line)
        if m and re.search(r'\bsurviv', line, re.I):
            surviving.append({"file": m.group(1), "line": int(m.group(2)), "mutator": "", "message": m.group(3)[:300]})
            continue
        # format: SURVIVED src/foo.py:12
        m = re.search(r'\bSURVIVED\b\s+(.+?\.py):(\d+)', line)
        if m:
            surviving.append({"file": m.group(1), "line": int(m.group(2)), "mutator": "", "message": line[:300]})
            continue
        # mutmut v3: "mutant_name: survived"
        m = re.match(r'^([A-Za-z0-9_.]+__mutmut_\d+)\s*:\s*survived\b', line, re.I)
        if m:
            surviving.append({"file": "", "line": None, "mutator": m.group(1), "message": line[:300]})
            continue
    return surviving


def _parse_json_mutants(text: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(text)
    except Exception as e:
        print(f"[mutation] json parse failed: {e}", flush=True)
        return []
    items = data if isinstance(data, list) else data.get("survived") or data.get("surviving_mutants") or data.get("mutants") or []
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        status = str(it.get("status", "")).lower()
        if status and status not in ("survived", "survivor", "bad_survived"):
            continue
        out.append({
            "file": it.get("file") or it.get("path") or it.get("filename") or "",
            "line": it.get("line") or it.get("line_number"),
            "mutator": it.get("mutator") or it.get("mutation") or it.get("name") or "",
            "message": (it.get("description") or it.get("message") or "mutant survived")[:300],
        })
    return out


def _score(total: int, killed: int) -> float | None:
    if total <= 0:
        return None
    return float(killed) / float(total)


def _enrich_mutmut_survivors(root: pathlib.Path, survivors: list[dict[str, Any]], limit: int = 20) -> list[dict[str, Any]]:
    out = []
    for s in survivors[:limit]:
        item = dict(s)
        name = item.get("mutator") or ""
        if name and not item.get("file"):
            show, _ = _run(["mutmut", "show", name], cwd=str(root), timeout=30)
            m = re.search(r'(?m)^---\s+([^\n]+)', show)
            if m:
                item["file"] = m.group(1).strip().replace("a/", "").replace("b/", "")
            # extract changed line/message from diff
            for line in show.splitlines():
                if line.startswith("+") and not line.startswith("+++"):
                    item["message"] = (item.get("message") or "survived") + f" | mutant: {line[1:].strip()}"
                    break
            if not item.get("message"):
                item["message"] = "mutant survived"
        out.append(item)
    return out


def _mutmut_gate(root: pathlib.Path, test_cmds: list[dict[str, Any]], min_score: float, timeout: int) -> dict[str, Any]:
    if not _which("mutmut"):
        return {"ok": True, "skipped": ["mutmut not installed: mutation gate skipped"], "problems": [], "surviving": [], "score": None}
    # Run tests first command context is assumed already green.
    # mutmut 3 uses `mutmut run` and stores results; `mutmut results` lists survivors.
    cmd = ["mutmut", "run"]
    out, code = _run(cmd, cwd=str(root), timeout=timeout)
    # collect survivors
    res_out, _ = _run(["mutmut", "results"], cwd=str(root), timeout=120)
    survivors = _parse_mutmut_results(res_out)
    if survivors:
        survivors = _enrich_mutmut_survivors(root, survivors)
    # try json summary if available
    j_out, j_code = _run(["mutmut", "export", "json"], cwd=str(root), timeout=120)
    if j_code == 0 and j_out.strip().startswith("{"):
        try:
            data = json.loads(j_out)
            mutants = data.get("mutants", []) if isinstance(data, dict) else []
            total = len(mutants)
            killed = sum(1 for m in mutants if isinstance(m, dict) and str(m.get("status", "")).lower() in ("killed", "timeout", "suspicious"))
            survived = [m for m in mutants if isinstance(m, dict) and str(m.get("status", "")).lower() == "survived"]
            if not survivors and survived:
                survivors = _parse_json_mutants(json.dumps(survived))
            score = _score(total, killed)
            return _result(score, min_score, survivors, out + "\n" + res_out)
        except Exception as e:
            msg = f"[mutation] mutmut export parse failed: {e}"
            print(msg, flush=True)
    # mutmut v3 summary: "N/M  🎉 K ... 🙁 S ..."
    m = re.search(r"(\d+)/(\d+)\s+.*?🎉\s+(\d+).*?🙁\s+(\d+)", out + "\n" + res_out, re.S)
    score = None
    if m:
        total = int(m.group(2))
        killed = int(m.group(3))
        # treat timeout/suspicious as not survived; score based on killed/total
        score = _score(total, killed)
    # fallback: parse counts from output
    if score is None:
        m = re.search(r"(\d+)/(\d+)\s+mutants killed", out + "\n" + res_out, re.I)
        if m:
            killed, total = int(m.group(1)), int(m.group(2))
            score = _score(total, killed)
    return _result(score, min_score, survivors, out + "\n" + res_out)


def _generic_gate(root: pathlib.Path, cfg: dict[str, Any], timeout: int) -> dict[str, Any]:
    cmd = cfg.get("command")
    if not isinstance(cmd, str) or not cmd.strip():
        return {"ok": True, "skipped": ["mutation command missing"], "problems": [], "surviving": [], "score": None}
    min_score = float(cfg.get("min_score", 0.8))
    out, code = _run(["bash", "-lc", cmd], cwd=str(root), timeout=timeout)
    fmt = (cfg.get("format") or "").lower()
    survivors = _parse_json_mutants(out) if "json" in fmt or out.lstrip().startswith(("{", "[")) else _parse_mutmut_results(out)
    if survivors and _which("mutmut"):
        survivors = _enrich_mutmut_survivors(root, survivors)
    score = None
    m = re.search(r"mutation score\s*[:=]\s*([0-9.]+)%?", out, re.I)
    if m:
        v = float(m.group(1))
        score = v / 100.0 if v > 1 else v
    m = re.search(r"(\d+)\s*/\s*(\d+)\s*(?:mutants\s*)?killed", out, re.I)
    if score is None and m:
        score = _score(int(m.group(2)), int(m.group(1)))
    m = re.search(r"(\d+)/(\d+)\s+.*?🎉\s+(\d+).*?🙁\s+(\d+)", out, re.S)
    if score is None and m:
        score = _score(int(m.group(2)), int(m.group(3)))
    if code != 0 and score is None and not survivors:
        return {"ok": False, "skipped": [], "score": None, "surviving": [], "problems": [{"kind": "mutation-error", "name": "mutation", "what": f"mutation command failed (exit {code})", "output": out[-4000:]}], "feedback": []}
    return _result(score, min_score, survivors, out)


def _result(score: float | None, min_score: float, survivors: list[dict[str, Any]], output: str) -> dict[str, Any]:
    feedback = [test_quality.surviving_mutant_feedback(m) for m in survivors[:50]]
    problems = []
    ok = True
    if score is not None and score < min_score:
        ok = False
        problems.append({
            "kind": "mutation-score-low",
            "name": "mutation",
            "what": f"mutation score {score:.2%} below threshold {min_score:.2%} ({len(survivors)} surviving mutants)",
        })
    elif survivors and score is None:
        ok = False
        problems.append({
            "kind": "surviving-mutants",
            "name": "mutation",
            "what": f"{len(survivors)} surviving mutants (score unknown)",
        })
    return {"ok": ok, "score": score, "min_score": min_score, "surviving": survivors[:50], "feedback": feedback, "problems": problems, "skipped": [], "output": output[-4000:]}


def mutation_gate(root: str | pathlib.Path, project: dict[str, Any] | None = None, timeout: int = 600) -> dict[str, Any]:
    """Run mutation gate if configured/available. Safe default: skip when not configured."""
    root = pathlib.Path(root)
    project = project or {}
    cfg = project.get("mutation") if isinstance(project.get("mutation"), dict) else None
    test_cmds = project.get("tests") or []
    if cfg:
        return _generic_gate(root, cfg, timeout=int(cfg.get("timeout", timeout)))
    # auto-detect: only for python projects with mutmut installed
    has_py = any(p.suffix == ".py" for p in root.rglob("*.py") if ".git" not in p.parts)
    if has_py and _which("mutmut") and (root / "setup.cfg").exists() or (root / "pyproject.toml").exists():
        # only auto-run when mutmut config exists, to avoid surprise long runs
        has_mutmut_cfg = False
        for name in ("pyproject.toml", "setup.cfg", "mutmut.ini"):
            p = root / name
            if p.exists():
                try:
                    t = p.read_text(errors="ignore")
                except OSError:
                    t = ""
                if "mutmut" in t.lower():
                    has_mutmut_cfg = True
                    break
        if has_mutmut_cfg:
            min_score = float(project.get("mutation_min_score", 0.8))
            return _mutmut_gate(root, test_cmds, min_score=min_score, timeout=timeout)
    return {"ok": True, "skipped": ["mutation gate not configured"], "problems": [], "surviving": [], "feedback": [], "score": None}
