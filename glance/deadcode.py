"""Dead-code and syntax checker for glance projects.

check(root, paths=None) -> {"problems": [...], "skipped": [...]}
format(result) -> human-readable text

Checkers (external, when on PATH): vulture, ruff, node, eslint, bash, nix-instantiate, deadnix.
Results are cached per (file, mtime, size, checker) in memory.
"""

import ast
import json
import os
import pathlib
import re
import shutil
import subprocess
import time

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "result", "dist", "build", "vendor"}
SKIP_FILES = set()
TIMEOUT = 120

# (path, mtime_ns, size, checker) -> (problems, skipped)
_CACHE = {}

def _stat_key(path):
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None

def _cache_get(path, checker):
    key = (str(path),) + (_stat_key(path) or (None, None)) + (checker,)
    return _CACHE.get(key)

def _cache_put(path, checker, value):
    key = (str(path),) + (_stat_key(path) or (None, None)) + (checker,)
    _CACHE[key] = value
    # cap cache size
    if len(_CACHE) > 5000:
        for k in list(_CACHE)[:1000]:
            _CACHE.pop(k, None)

def _which(name):
    return shutil.which(name)

def _run(cmd, cwd=None, timeout=TIMEOUT):
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout or "", r.stderr or ""
    except FileNotFoundError:
        return None, "", ""
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or "") if isinstance(e.stdout, str) else (e.stdout or b"").decode(errors="replace")
        err = (e.stderr or "") if isinstance(e.stderr, str) else (e.stderr or b"").decode(errors="replace")
        return -1, out, err + "\n(timeout)"

def _rel(root, path):
    try:
        return str(pathlib.Path(path).resolve().relative_to(pathlib.Path(root).resolve()))
    except Exception:
        return str(path)

def _is_test_file(rel):
    parts = pathlib.PurePosixPath(rel.replace(os.sep, "/")).parts
    name = parts[-1] if parts else rel
    return "tests" in parts or name.startswith("test_") or name.endswith("_test.py")

def _load_keep(root):
    keep = set()  # entries as ('name', name) or ('path', rel, name)
    p = pathlib.Path(root) / ".glance-keep"
    try:
        text = p.read_text(errors="replace")
    except OSError:
        return keep
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" in line:
            path, name = line.rsplit(":", 1)
            keep.add(("path", path.strip().replace("\\", "/"), name.strip()))
        else:
            keep.add(("name", line))
    return keep

def _kept(keep, rel, name):
    rel = rel.replace(os.sep, "/")
    if ("name", name) in keep:
        return True
    if ("path", rel, name) in keep:
        return True
    # also allow basename match for path:name
    for k in keep:
        if k[0] == "path" and k[2] == name:
            # match if endswith
            if rel == k[1] or rel.endswith("/" + k[1]) or k[1].endswith("/" + rel):
                return True
    return False

def _collect_all_names(py_path):
    names = set()
    try:
        src = pathlib.Path(py_path).read_text(errors="replace")
        tree = ast.parse(src)
    except Exception:
        return names
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                if isinstance(t, ast.Name) and t.id == "__all__":
                    val = node.value if isinstance(node, (ast.Assign, ast.AnnAssign)) else None
                    if isinstance(val, (ast.List, ast.Tuple, ast.Set)):
                        for elt in val.elts:
                            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                names.add(elt.value)
    return names

def _iter_files(root, paths=None):
    root = pathlib.Path(root)
    if paths:
        for p in paths:
            p = pathlib.Path(p)
            if not p.is_absolute():
                p = root / p
            if p.is_file():
                yield p
        return
    for dirpath, dirnames, filenames in os.walk(root):
        # prune
        rel_dir = os.path.relpath(dirpath, root).replace(os.sep, "/")
        parts = set(rel_dir.split("/"))
        dirnames[:] = sorted([d for d in dirnames if d not in SKIP_DIRS and not (d == "vendor" and "web" in parts)])
        # skip web/vendor explicitly
        for fn in sorted(filenames):
            p = pathlib.Path(dirpath) / fn
            rel = os.path.relpath(p, root).replace(os.sep, "/")
            if rel.startswith("web/vendor/") or "/web/vendor/" in ("/" + rel):
                continue
            yield p

def _file_kind(path):
    name = path.name
    suf = path.suffix
    if suf == ".py":
        return "python"
    if suf in (".js", ".mjs"):
        return "js"
    if suf == ".nix":
        return "nix"
    if suf == ".sh":
        return "shell"
    # shebang check for shell
    try:
        with open(path, "rb") as f:
            first = f.readline(256)
        if first.startswith(b"#!") and (b"bash" in first or b"/sh" in first or b"env sh" in first):
            return "shell"
    except OSError:
        pass
    return None

def _py_syntax(root, files):
    problems = []
    for p in files:
        cached = _cache_get(p, "py_syntax")
        if cached is not None:
            problems.extend(cached)
            continue
        res = []
        try:
            src = p.read_text(errors="replace")
            ast.parse(src, filename=str(p))
        except SyntaxError as e:
            rel = _rel(root, p)
            line = e.lineno or 1
            msg = e.msg or "syntax error"
            res.append({"file": rel, "line": line, "kind": "syntax", "name": "<syntax>", "what": msg, "tool": "ast.parse"})
        except Exception:
            pass
        _cache_put(p, "py_syntax", res)
        problems.extend(res)
    return problems

_VULTURE_RE = re.compile(r"^(?P<file>.+?):(?P<line>\d+): (?P<what>.+?) \((?P<conf>\d+)% confidence\)$")

def _vulture_name(what):
    # "unused function 'foo'" / "unused import 'os'" / "unused variable 'x'" / "unreachable code after 'return'"
    m = re.search(r"'([^']+)'", what)
    if m:
        return m.group(1)
    if what.lower().startswith("unreachable code"):
        return "<unreachable>"
    return what.split()[0] if what else "<unknown>"

def _py_vulture(root, files):
    if not files:
        return [], []
    exe = _which("vulture")
    if not exe:
        return [], ["vulture not installed: Python dead code not checked"]
    # batch all files in one run for speed
    key = ("__batch__", tuple(str(p) for p in files), tuple(_stat_key(p) for p in files))
    cached = _CACHE.get(("vulture_batch",) + key[1:])
    if cached is not None:
        return cached, []
    cmd = [exe, "--min-confidence", "60"] + [str(p) for p in files]
    code, out, err = _run(cmd, cwd=str(root), timeout=TIMEOUT)
    problems = []
    if code is None:
        return [], ["vulture not installed: Python dead code not checked"]
    # vulture exits 0 when no dead code, 3 when dead code found, others for errors
    for line in (out + "\n" + err).splitlines():
        m = _VULTURE_RE.match(line.strip())
        if not m:
            continue
        fpath = m.group("file")
        rel = _rel(root, fpath)
        what = m.group("what").strip()
        name = _vulture_name(what)
        problems.append({"file": rel, "line": int(m.group("line")), "kind": "dead", "name": name, "what": what, "tool": "vulture"})
    # cache per file
    by_file = {}
    for p in problems:
        by_file.setdefault(p["file"], []).append(p)
    for p in files:
        rel = _rel(root, p)
        _cache_put(p, "vulture", by_file.get(rel, []))
    _CACHE[("vulture_batch",) + key[1:]] = problems
    return problems, []

def _ruff_name(code, message):
    # F401: `os` imported but unused; `os.path` imported but unused
    # F841: Local variable `x` is assigned to but never used
    # F811: Redefinition of unused `name` from line N
    m = re.search(r"`([^`]+)`", message or "")
    if m:
        name = m.group(1)
        # for imports like os.path, report the imported name as vulture would? keep full
        return name
    return code or "<unused>"

def _py_ruff(root, files):
    if not files:
        return [], []
    exe = _which("ruff")
    if not exe:
        return [], ["ruff not installed: Python unused-import/var checks not run"]
    key = tuple((str(p),) + (_stat_key(p) or (None, None)) for p in files)
    cached = _CACHE.get(("ruff_batch",) + key)
    if cached is not None:
        return cached, []
    cmd = [exe, "check", "--select", "F401,F811,F841", "--output-format", "json", "--no-fix"] + [str(p) for p in files]
    code, out, err = _run(cmd, cwd=str(root), timeout=TIMEOUT)
    if code is None:
        return [], ["ruff not installed: Python unused-import/var checks not run"]
    problems = []
    try:
        items = json.loads(out) if out.strip() else []
    except Exception:
        items = []
    for it in items:
        fname = it.get("filename") or ""
        rel = _rel(root, fname)
        row = (it.get("location") or {}).get("row") or 1
        code_name = it.get("code") or "ruff"
        msg = it.get("message") or code_name
        name = _ruff_name(code_name, msg)
        problems.append({"file": rel, "line": int(row), "kind": "dead", "name": name, "what": msg, "tool": "ruff"})
    by_file = {}
    for p in problems:
        by_file.setdefault(p["file"], []).append(p)
    for p in files:
        rel = _rel(root, p)
        _cache_put(p, "ruff", by_file.get(rel, []))
    _CACHE[("ruff_batch",) + key] = problems
    return problems, []

def _js_syntax(root, files):
    problems = []
    exe = _which("node")
    if not exe:
        return [], ["node not installed: JS syntax not checked"]
    for p in files:
        cached = _cache_get(p, "js_syntax")
        if cached is not None:
            problems.extend(cached)
            continue
        res = []
        code, out, err = _run([exe, "--check", str(p)], cwd=str(root), timeout=TIMEOUT)
        if code not in (0, None):
            # parse line from stderr: "/path/file.js:LINE"
            msg = (err or out).strip().splitlines()
            line = 1
            what = "syntax error"
            for ln in msg:
                m = re.search(r":(\d+)(?::\d+)?\)?$", ln) or re.search(r":(\d+):", ln)
                if m:
                    try:
                        line = int(m.group(1))
                    except Exception:
                        pass
                    break
            # grab a meaningful message
            for ln in msg:
                if ln.strip() and not ln.strip().startswith("at "):
                    what = ln.strip()
                    break
            res.append({"file": _rel(root, p), "line": line, "kind": "syntax", "name": "<syntax>", "what": what[:300], "tool": "node --check"})
        _cache_put(p, "js_syntax", res)
        problems.extend(res)
    return problems, []

def _eslint_name(msg):
    m = re.search(r"'([^']+)'", msg or "")
    return m.group(1) if m else "<unused>"

def _js_eslint(root, files):
    if not files:
        return [], []
    exe = _which("eslint")
    if not exe:
        return [], ["eslint not installed: JS unused-variable checks not run"]
    problems = []
    # run per file to respect module type? easier batch; use parser options for modules
    # split by extension
    for p in files:
        cached = _cache_get(p, "eslint")
        if cached is not None:
            problems.extend(cached)
            continue
        res = []
        cmd = [exe, "--no-config-lookup",
               "--rule", '{"no-unused-vars":["error",{"args":"none","caughtErrors":"none"}]}',
               "--parser-options", '{"ecmaVersion":"latest","sourceType":"module"}',
               "--format", "json", str(p)]
        code, out, err = _run(cmd, cwd=str(root), timeout=TIMEOUT)
        if code is None:
            return problems, ["eslint not installed: JS unused-variable checks not run"]
        try:
            items = json.loads(out) if out.strip() else []
        except Exception:
            items = []
        for it in items:
            for m in it.get("messages") or []:
                if m.get("ruleId") != "no-unused-vars":
                    continue
                msg = m.get("message") or "unused variable"
                res.append({"file": _rel(root, p), "line": int(m.get("line") or 1), "kind": "dead",
                            "name": _eslint_name(msg), "what": msg, "tool": "eslint"})
        _cache_put(p, "eslint", res)
        problems.extend(res)
    return problems, []

def _shell_syntax(root, files):
    problems = []
    exe = _which("bash")
    if not exe:
        return [], ["bash not installed: shell syntax not checked"]
    for p in files:
        cached = _cache_get(p, "bash_n")
        if cached is not None:
            problems.extend(cached)
            continue
        res = []
        code, out, err = _run([exe, "-n", str(p)], cwd=str(root), timeout=TIMEOUT)
        if code not in (0, None):
            msg = (err or out).strip().splitlines()
            line = 1
            what = "syntax error"
            for ln in msg:
                m = re.search(r": line (\d+): (.*)", ln)
                if m:
                    line = int(m.group(1))
                    what = m.group(2).strip() or what
                    break
                m2 = re.search(r":(\d+): (.*)", ln)
                if m2:
                    line = int(m2.group(1))
                    what = m2.group(2).strip() or what
                    break
            if not any(re.search(r"line \d+", ln) for ln in msg) and msg:
                what = msg[0].strip()
            res.append({"file": _rel(root, p), "line": line, "kind": "syntax", "name": "<syntax>", "what": what[:300], "tool": "bash -n"})
        _cache_put(p, "bash_n", res)
        problems.extend(res)
    return problems, []

def _nix_syntax(root, files):
    problems = []
    exe = _which("nix-instantiate")
    if not exe:
        return [], ["nix-instantiate not installed: Nix syntax not checked"]
    for p in files:
        cached = _cache_get(p, "nix_parse")
        if cached is not None:
            problems.extend(cached)
            continue
        res = []
        code, out, err = _run([exe, "--parse", str(p)], cwd=str(root), timeout=TIMEOUT)
        if code not in (0, None):
            msg = (err or out).strip().splitlines()
            line = 1
            what = "syntax error"
            for ln in msg:
                m = re.search(r":(\d+):(\d+)", ln)
                if m:
                    line = int(m.group(1))
                    what = ln.strip()
                    break
            if what == "syntax error" and msg:
                what = msg[0].strip()[:300]
            res.append({"file": _rel(root, p), "line": line, "kind": "syntax", "name": "<syntax>", "what": what[:300], "tool": "nix-instantiate --parse"})
        _cache_put(p, "nix_parse", res)
        problems.extend(res)
    return problems, []

def _deadnix_name(msg):
    # "Unused lambda pattern: x" / "Unused let binding: foo"
    m = re.search(r":\s*([A-Za-z_][A-Za-z0-9_'-]*)\s*$", msg or "")
    if m:
        return m.group(1)
    m = re.search(r"`([^`]+)`", msg or "")
    return m.group(1) if m else "<unused>"

def _nix_deadnix(root, files):
    if not files:
        return [], []
    exe = _which("deadnix")
    if not exe:
        return [], ["deadnix not installed: Nix dead-code not checked"]
    problems = []
    for p in files:
        cached = _cache_get(p, "deadnix")
        if cached is not None:
            problems.extend(cached)
            continue
        res = []
        code, out, err = _run([exe, "--output-format", "json", str(p)], cwd=str(root), timeout=TIMEOUT)
        if code is None:
            return problems, ["deadnix not installed: Nix dead-code not checked"]
        text = (out or "").strip()
        items = []
        if text:
            try:
                obj = json.loads(text)
                if isinstance(obj, dict) and "results" in obj:
                    # single file format {"file":..., "results":[...]}
                    items = [(obj.get("file") or str(p), obj.get("results") or [])]
                elif isinstance(obj, dict) and "file" in obj and "message" in obj:
                    items = [(obj.get("file") or str(p), [obj])]
                elif isinstance(obj, list):
                    # could be list of results or list of file objects
                    for it in obj:
                        if isinstance(it, dict) and "results" in it:
                            items.append((it.get("file") or str(p), it.get("results") or []))
                        elif isinstance(it, dict):
                            items.append((it.get("file") or str(p), [it]))
            except Exception:
                items = []
        for fname, results in items:
            for r in results:
                if not isinstance(r, dict):
                    continue
                msg = r.get("message") or "unused binding"
                line = int(r.get("line") or 1)
                res.append({"file": _rel(root, fname), "line": line, "kind": "dead",
                            "name": _deadnix_name(msg), "what": msg, "tool": "deadnix"})
        _cache_put(p, "deadnix", res)
        problems.extend(res)
    return problems, []

def check(root, paths=None):
    root = pathlib.Path(root)
    keep = _load_keep(root)
    problems = []
    skipped = []
    py_files, js_files, sh_files, nix_files = [], [], [], []
    for p in _iter_files(root, paths=paths):
        kind = _file_kind(p)
        if kind == "python":
            py_files.append(p)
        elif kind == "js":
            js_files.append(p)
        elif kind == "shell":
            sh_files.append(p)
        elif kind == "nix":
            nix_files.append(p)

    # Python
    problems.extend(_py_syntax(root, py_files))
    # only run dead-code checkers on files that parsed? (syntax errors still reported)
    py_ok = []
    bad = {p["file"] for p in problems if p["kind"] == "syntax"}
    for p in py_files:
        if _rel(root, p) not in bad:
            py_ok.append(p)
    v_probs, v_skip = _py_vulture(root, py_ok)
    problems.extend(v_probs); skipped.extend(v_skip)
    r_probs, r_skip = _py_ruff(root, py_ok)
    problems.extend(r_probs); skipped.extend(r_skip)

    # JS
    js_syn, js_syn_skip = _js_syntax(root, js_files)
    problems.extend(js_syn); skipped.extend(js_syn_skip)
    js_ok = []
    bad_js = {p["file"] for p in problems if p["kind"] == "syntax" and p["tool"] == "node --check"}
    for p in js_files:
        if _rel(root, p) not in bad_js:
            js_ok.append(p)
    es_probs, es_skip = _js_eslint(root, js_ok)
    problems.extend(es_probs); skipped.extend(es_skip)

    # Shell
    sh_probs, sh_skip = _shell_syntax(root, sh_files)
    problems.extend(sh_probs); skipped.extend(sh_skip)

    # Nix
    nx_probs, nx_skip = _nix_syntax(root, nix_files)
    problems.extend(nx_probs); skipped.extend(nx_skip)
    nix_ok = []
    bad_nix = {p["file"] for p in problems if p["kind"] == "syntax" and p["tool"] == "nix-instantiate --parse"}
    for p in nix_files:
        if _rel(root, p) not in bad_nix:
            nix_ok.append(p)
    dn_probs, dn_skip = _nix_deadnix(root, nix_ok)
    problems.extend(dn_probs); skipped.extend(dn_skip)

    # dedupe same file+line+name
    seen = set()
    deduped = []
    for p in problems:
        k = (p.get("file"), p.get("line"), p.get("name"), p.get("kind"))
        if k in seen:
            continue
        seen.add(k)
        deduped.append(p)
    problems = deduped

    # filter __all__ and test_* in tests
    all_cache = {}
    filtered = []
    for p in problems:
        name = p.get("name") or ""
        rel = (p.get("file") or "").replace(os.sep, "/")
        if name.startswith("test_") and _is_test_file(rel):
            continue
        if name == "<syntax>" or name == "<unreachable>":
            pass
        else:
            # __all__ names never reported
            if rel.endswith(".py"):
                fpath = str((root / rel).resolve())
                if fpath not in all_cache:
                    all_cache[fpath] = _collect_all_names(fpath)
                if name in all_cache[fpath]:
                    continue
        if _kept(keep, rel, name):
            continue
        filtered.append(p)
    problems = filtered

    # stable order
    problems.sort(key=lambda p: (p.get("file") or "", int(p.get("line") or 0), p.get("name") or "", p.get("tool") or ""))
    # unique skipped
    seen_s = set()
    sk = []
    for s in skipped:
        if s not in seen_s:
            seen_s.add(s); sk.append(s)
    return {"problems": problems, "skipped": sk}


def format(result, limit=60):
    problems = result.get("problems") or []
    skipped = result.get("skipped") or []
    lines = []
    by_file = {}
    for p in problems:
        by_file.setdefault(p.get("file") or "?", []).append(p)
    shown = 0
    for fname in sorted(by_file):
        for p in by_file[fname]:
            if shown >= limit:
                break
            name = p.get("name") or ""
            what = p.get("what") or ""
            tool = p.get("tool") or ""
            kind = p.get("kind") or ""
            line = p.get("line") or 0
            lines.append(f"{fname}:{line}  {kind}  {name}  ({what}, {tool})")
            shown += 1
        if shown >= limit:
            break
    if len(problems) > limit:
        lines.append(f"... and {len(problems) - limit} more problems")
    if not problems:
        lines.append("no syntax errors or dead code found")
    for s in skipped:
        lines.append(f"skipped: {s}")
    return "\n".join(lines)

GATE_KINDS = {"test", "rebuild", "run"}

def gate_enabled(session_meta, project):
    # either False turns it off
    if session_meta and session_meta.get("dead_code_gate") is False:
        return False
    if isinstance(project, dict) and project.get("dead_code_gate") is False:
        return False
    return True

def project_root(project, fallback):
    if isinstance(project, dict):
        r = (project.get("root") or "").strip()
        if r:
            return r
    return str(fallback) if fallback else None

def gate_message(result, limit=60):
    total = len(result.get("problems") or [])
    body = format(result, limit=limit)
    head = ("Refused: the code has syntax errors or dead code. Remove the dead code (do not add it to .glance-keep: only the user "
            "edits that), fix the syntax, then run again.\n")
    if total > limit:
        # format already adds "... and N more problems" but ensure
        pass
    return head + body

def keep_write_refusal():
    return "only the user edits the keep-list (.glance-keep)"

def touches_keep(cmd):
    # refuse commands that mention .glance-keep with a redirection or sed -i / tee / mv / cp onto it
    if ".glance-keep" not in (cmd or ""):
        return False
    s = cmd
    # redirection to the file
    if re.search(r'[>&]+\s*\S*\.glance-keep\b', s):
        return True
    if re.search(r'\btee\b[^\n|;]*\.glance-keep\b', s):
        return True
    if re.search(r'\bsed\b[^\n;|]*\s-i\b[^\n;|]*\.glance-keep\b', s):
        return True
    # mv/cp ... .glance-keep
    if re.search(r'\b(mv|cp|install)\b[^\n;|]*\.glance-keep\b', s):
        return True
    # cat/printf/echo > handled by redirection; also touch? not writing content but touches; better be safe
    # dd of=
    if re.search(r'\bdd\b[^\n;|]*\bof=\S*\.glance-keep\b', s):
        return True
    return False
