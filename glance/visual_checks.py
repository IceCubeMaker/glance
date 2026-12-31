"""External visual guard runners (deterministic tools, when available).

Runs configured commands (boxcheck/renderlint/gdviz/spriteproof/etc.) and parses
JSON output into structured findings. Missing tools => skipped, not false pass claims.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from typing import Any


def _run(cmd: str, cwd: str, timeout: int = 300) -> tuple[str, int]:
    try:
        p = subprocess.run(["bash", "-lc", cmd], cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return (p.stdout or "") + (("\n" + p.stderr) if p.stderr else ""), p.returncode
    except subprocess.TimeoutExpired as e:
        out = ((e.stdout or "") + "\n" + (e.stderr or "")).strip()
        return out + f"\n[visual-check] timed out after {timeout}s", 124
    except Exception as e:
        return f"[visual-check] {e}", 1


def _parse_json(text: str) -> Any:
    raw = text.strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception as e:
        parse_error = str(e)
        print(f"[visual-check] top-level json parse failed: {parse_error}", flush=True)
    # last JSON object/array line
    for line in reversed(raw.splitlines()):
        candidate = line.strip()
        if candidate.startswith("{") or candidate.startswith("["):
            try:
                return json.loads(candidate)
            except Exception:
                continue
    return None


def run_visual_check(check: dict[str, Any], cwd: str) -> dict[str, Any]:
    name = str(check.get("name") or "visual-check")
    cmd = check.get("command")
    if not isinstance(cmd, str) or not cmd.strip():
        return {"ok": True, "skipped": [f"{name}: missing command"], "name": name, "findings": []}
    require = check.get("requires")
    if isinstance(require, str):
        require = [require]
    for exe in require or []:
        if isinstance(exe, str) and exe and not shutil.which(exe):
            return {"ok": True, "skipped": [f"{name}: {exe} not installed"], "name": name, "findings": []}
    out, code = _run(cmd, cwd=cwd, timeout=int(check.get("timeout", 300)))
    data = _parse_json(out)
    findings: list[dict[str, Any]] = []
    if isinstance(data, list):
        findings = [x for x in data if isinstance(x, dict)]
    elif isinstance(data, dict):
        # common shapes
        for key in ("findings", "issues", "violations", "problems", "errors"):
            v = data.get(key)
            if isinstance(v, list):
                findings = [x for x in v if isinstance(x, dict)]
                break
        if not findings and data.get("ok") is False:
            findings = [data]
    # determine pass/fail
    ok = True
    if isinstance(data, dict) and isinstance(data.get("ok"), bool):
        ok = data["ok"]
    elif code != 0:
        ok = False
    if findings:
        # if findings look like errors/warnings marked fail
        hard = [f for f in findings if str(f.get("severity", "")).lower() in ("error", "fail", "high", "critical") or f.get("ok") is False]
        if hard:
            ok = False
        elif code != 0:
            ok = False
    return {"ok": ok, "name": name, "findings": findings, "output": out[-4000:], "exit_code": code}


def format_visual_result(result: dict[str, Any], limit: int = 40) -> str:
    findings = result.get("findings") or []
    lines = []
    for f in findings[:limit]:
        kind = f.get("kind") or f.get("rule") or f.get("type") or "finding"
        where = f.get("selector") or f.get("file") or f.get("path") or f.get("name") or ""
        msg = f.get("message") or f.get("what") or f.get("description") or ""
        lines.append(f"[{kind}] {where} {msg}".strip())
    if not lines:
        out = (result.get("output") or "").strip()
        return out[-2000:] if out else "visual check failed"
    if len(findings) > limit:
        lines.append(f"... ({len(findings)-limit} more)")
    return "\n".join(lines)
